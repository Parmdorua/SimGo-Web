#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SimGo 共享核心（仅依赖 Python 标准库）。

供 server.py / sms_hook.py / notify_cli.py 共同使用：
  - SQLite 数据层（短信、通话记录、设置、通知日志、操作日志）
  - CDR 增量同步（按 linkedid 合并、按设备归卡、关联录音、未接识别）
  - 通知引擎（Bark / Webhook 通道，模板变量，全局规则 + 每卡覆盖）
  - Asterisk CLI 调用与录音文件工具
"""

import base64
import copy
import csv
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

import webpush

# --------------------------------------------------------------------------
# 路径与常量
# --------------------------------------------------------------------------
BASE_DIR = Path(os.environ.get("SIMGO_DATA_DIR") or "/var/lib/simgo")
DB_PATH = BASE_DIR / "simgo.db"
MONITOR_DIR = Path(os.environ.get("SIMGO_MONITOR_DIR") or "/var/spool/asterisk/monitor")
CDR_FILE = Path(os.environ.get("SIMGO_CDR_FILE") or "/var/log/asterisk/cdr-csv/Master.csv")
REC_CACHE_DIR = BASE_DIR / "rec-cache"
# Asterisk CLI 可执行文件（正常为 "asterisk"；本地测试可用环境变量指向假 CLI）
ASTERISK_BIN = os.environ.get("SIMGO_ASTERISK_BIN") or "asterisk"

PLAYABLE_EXTS = {"wav", "mp3", "ogg", "oga", "flac", "m4a", "aac"}

DISPOSITION_TEXT = {
    "ANSWERED": "已接听",
    "NO ANSWER": "未接听",
    "BUSY": "忙线",
    "FAILED": "失败",
    "CONGESTION": "拥塞",
    "UNKNOWN": "未知",
}

REC_RE = re.compile(
    r"^(?P<time>\d{8}-\d{6})_(?:(?P<uid>[0-9]+\.[0-9]+)_)?(?P<dir>in|out)_(?P<rest>.+?)\.(?P<ext>[A-Za-z0-9]+)$"
)
DEVICE_RE = re.compile(r"^quectel\d+$")
QUECTEL_CHAN_RE = re.compile(r"Quectel/(quectel\d+)")

SETTINGS_LOCK = threading.RLock()


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def norm_number(raw):
    """号码归一化：去空格/横线，+86 或 86 开头国内 13 位去掉前缀；保留国际号码的 +。"""
    s = re.sub(r"[^\d+]", "", (raw or "").strip())
    if s.startswith("+86"):
        s = s[3:]
    elif s.startswith("86") and len(re.sub(r"\D", "", s)) == 13:
        s = s[2:]
    return s


def norm_thread_key(raw):
    """会话/短信里的号码键：优先归一化，归一化为空时保留原始非数字发送方（如 unknown、字母 ID）。"""
    n = norm_number(raw)
    if n:
        return n
    return (raw or "").strip()[:64]


def digits_only(s):
    return re.sub(r"\D", "", s or "")


def midnight_ts():
    now = datetime.now()
    return int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def asterisk_cli(command, timeout=5):
    """等价于 `asterisk -rx "<command>"`，返回 stdout+stderr 文本（失败返回空串并打日志）。"""
    try:
        cmdline = shlex.split(ASTERISK_BIN) + ["-rx", command]
        proc = subprocess.run(cmdline, capture_output=True, text=True, timeout=timeout)
        return (proc.stdout or "") + (proc.stderr or "")
    except Exception as exc:
        print(f"[core] asterisk cli failed: {command!r}: {exc!r}", file=sys.stderr, flush=True)
        return ""


def _ts_of(text):
    try:
        return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp())
    except Exception:
        return 0


# --------------------------------------------------------------------------
# SQLite
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS sms (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    direction TEXT NOT NULL,
    number    TEXT NOT NULL,
    body      TEXT NOT NULL,
    ts        INTEGER NOT NULL,
    device    TEXT NOT NULL DEFAULT '',
    status    TEXT NOT NULL DEFAULT '',
    raw       TEXT NOT NULL DEFAULT '',
    read      INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_sms_number_ts ON sms(number, ts);
CREATE INDEX IF NOT EXISTS idx_sms_device_ts ON sms(device, ts);

CREATE TABLE IF NOT EXISTS calls (
    linkedid        TEXT PRIMARY KEY,
    device          TEXT NOT NULL DEFAULT 'quectel0',
    direction       TEXT NOT NULL,
    peer            TEXT NOT NULL DEFAULT '',
    start_ts        INTEGER NOT NULL,
    answer_ts       INTEGER NOT NULL DEFAULT 0,
    end_ts          INTEGER NOT NULL DEFAULT 0,
    duration        INTEGER NOT NULL DEFAULT 0,
    billsec         INTEGER NOT NULL DEFAULT 0,
    disposition     TEXT NOT NULL DEFAULT '',
    uniqueids       TEXT NOT NULL DEFAULT '',
    recording       TEXT NOT NULL DEFAULT '',
    rec_deleted     INTEGER NOT NULL DEFAULT 0,
    seen            INTEGER NOT NULL DEFAULT 1,
    missed_notified INTEGER NOT NULL DEFAULT 0,
    deleted         INTEGER NOT NULL DEFAULT 0,
    synced_ts       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_calls_start ON calls(start_ts);
CREATE INDEX IF NOT EXISTS idx_calls_device ON calls(device, start_ts);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notify_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         INTEGER NOT NULL,
    event      TEXT NOT NULL DEFAULT '',
    device     TEXT NOT NULL DEFAULT '',
    channel    TEXT NOT NULL DEFAULT '',
    title      TEXT NOT NULL DEFAULT '',
    body       TEXT NOT NULL DEFAULT '',
    ok         INTEGER NOT NULL DEFAULT 0,
    error      TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    latency_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_notify_log_ts ON notify_log(ts);

CREATE TABLE IF NOT EXISTS op_log (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     INTEGER NOT NULL,
    device TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    ok     INTEGER NOT NULL DEFAULT 0,
    title  TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_op_log_ts ON op_log(ts);

CREATE TABLE IF NOT EXISTS traffic_samples (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    device TEXT NOT NULL,
    ts     INTEGER NOT NULL,
    sent   INTEGER NOT NULL DEFAULT 0,
    recv   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_traffic_device_ts ON traffic_samples(device, ts);

"""


def db_connect():
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_db():
    conn = db_connect()
    try:
        conn.executescript(SCHEMA)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(sms)").fetchall()]
        if "read" not in cols:
            # 老库升级：补 read 列，历史短信视为已读，新收到的短信由 sms_hook 写 read=0
            conn.execute("ALTER TABLE sms ADD COLUMN read INTEGER NOT NULL DEFAULT 1")
        conn.commit()
    finally:
        conn.close()


def get_setting(key, default=None):
    try:
        conn = db_connect()
        try:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return default
        return json.loads(row["value"])
    except Exception:
        return default


def set_setting(key, value):
    with SETTINGS_LOCK:
        conn = db_connect()
        try:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            conn.commit()
        finally:
            conn.close()


# --------------------------------------------------------------------------
# SIM 配置 / 缓存
# --------------------------------------------------------------------------
def get_sim_config():
    cfg = get_setting("sim_config", {})
    return cfg if isinstance(cfg, dict) else {}


def get_sim_alias(device):
    return ((get_sim_config().get(device) or {}).get("alias") or "").strip()


def set_sim_alias(device, alias):
    alias = (alias or "").strip()[:32]
    with SETTINGS_LOCK:
        cfg = get_sim_config()
        item = cfg.get(device) if isinstance(cfg.get(device), dict) else {}
        item["alias"] = alias
        cfg[device] = item
        set_setting("sim_config", cfg)
    return alias


SIM_CACHE_FIELDS = (
    "number", "provider", "provider_cn",
    "model", "model_reported", "firmware", "manufacturer", "imei", "imsi",
)


def get_sim_cache(device):
    """读取某卡最近一次成功识别的身份/状态（停用驱动后 chan_quectel 会清空型号等字段，靠它回填）。"""
    cache = get_setting("sim_cache", {})
    if not isinstance(cache, dict) or not device:
        return {}
    item = cache.get(device)
    return item if isinstance(item, dict) else {}


def update_sim_cache(device, info):
    """记录每卡最近一次读到的号码/运营商/型号/固件/IMEI/IMSI/信号。
    身份类字段只在新值非空时覆盖（停用驱动后读到空值/未知值不会把已识别信息抹掉）；
    signal 按传入值更新（停用时允许清空）。"""
    with SETTINGS_LOCK:
        cache = get_setting("sim_cache", {})
        if not isinstance(cache, dict):
            cache = {}
        old = cache.get(device) or {}
        if not isinstance(old, dict):
            old = {}
        merged = dict(old)
        for key in SIM_CACHE_FIELDS:
            val = str(info.get(key) or "").strip() if key in info else ""
            if val.upper() in ("UNKNOWN", "NONE", "(NULL)"):
                val = ""
            if val:
                merged[key] = val
            else:
                merged.setdefault(key, "")
        if "signal" in info:
            merged["signal"] = str(info.get("signal") or "")
        else:
            merged.setdefault("signal", "")
        if merged != old:
            cache[device] = merged
            set_setting("sim_cache", cache)


def get_runtime():
    rt = get_setting("sim_runtime", {})
    return rt if isinstance(rt, dict) else {}


def get_power_state():
    st = get_setting("sim_power", {})
    return st if isinstance(st, dict) else {}


def set_power_state(device, on):
    with SETTINGS_LOCK:
        st = get_power_state()
        st[device] = "on" if on else "off"
        set_setting("sim_power", st)


def get_data_state():
    st = get_setting("sim_data", {})
    return st if isinstance(st, dict) else {}


def set_data_state(device, on):
    with SETTINGS_LOCK:
        st = get_data_state()
        st[device] = bool(on)
        set_setting("sim_data", st)


# --------------------------------------------------------------------------
# 操作日志
# --------------------------------------------------------------------------
def log_op(device, action, ok, title, detail):
    try:
        detail = (detail or "")[:12000]
        conn = db_connect()
        try:
            conn.execute(
                "INSERT INTO op_log(ts, device, action, ok, title, detail) VALUES(?,?,?,?,?,?)",
                (int(time.time()), device or "", action or "", 1 if ok else 0, title or "", detail),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print(f"[core] log_op failed: {exc!r}", file=sys.stderr, flush=True)


def get_op_log(device=None, limit=50):
    limit = max(1, min(int(limit or 50), 200))
    conn = db_connect()
    try:
        if device:
            rows = conn.execute(
                "SELECT * FROM op_log WHERE device = ? ORDER BY id DESC LIMIT ?", (device, limit)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM op_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return [
        {
            "id": r["id"],
            "ts": r["ts"],
            "device": r["device"],
            "action": r["action"],
            "ok": bool(r["ok"]),
            "title": r["title"],
            "detail": r["detail"],
        }
        for r in rows
    ]


# --------------------------------------------------------------------------
# 流量统计（AT+QGDCNT?，模组累计发送/接收字节，掉电不清零）
# --------------------------------------------------------------------------
def month_start_ts(now=None):
    now = now or datetime.now()
    return int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())


def add_traffic_sample(device, sent, recv, ts=None, min_interval=30):
    """记录一次 QGDCNT 采样；min_interval 秒内重复采样会被跳过（返回 False）。"""
    if not device:
        return False
    ts = int(ts if ts is not None else time.time())
    try:
        sent = max(0, int(sent))
        recv = max(0, int(recv))
    except (TypeError, ValueError):
        return False
    conn = db_connect()
    try:
        last = conn.execute(
            "SELECT ts FROM traffic_samples WHERE device = ? ORDER BY ts DESC, id DESC LIMIT 1",
            (device,),
        ).fetchone()
        if last is not None and min_interval and 0 <= ts - last["ts"] < min_interval:
            return False
        conn.execute(
            "INSERT INTO traffic_samples(device, ts, sent, recv) VALUES(?,?,?,?)",
            (device, ts, sent, recv),
        )
        # 只保留最近 120 天的采样，避免数据库无限增长
        conn.execute(
            "DELETE FROM traffic_samples WHERE device = ? AND ts < ?",
            (device, ts - 120 * 86400),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def traffic_summary(device):
    """返回该卡的流量统计：累计（模组计数器当前值）、今日、本月。
    今日/本月用区间内采样差值累加（计数器被清零时负差值按 0 处理，不出现负数）。"""
    empty = {
        "available": False,
        "sent": 0, "recv": 0, "total": 0,
        "today": {"sent": 0, "recv": 0, "total": 0},
        "month": {"sent": 0, "recv": 0, "total": 0},
        "ts": 0,
    }
    if not device:
        return empty
    now = datetime.now()
    day_start = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    mon_start = month_start_ts(now)
    conn = db_connect()
    try:
        last = conn.execute(
            "SELECT ts, sent, recv FROM traffic_samples WHERE device = ? ORDER BY ts DESC, id DESC LIMIT 1",
            (device,),
        ).fetchone()
        if last is None:
            return empty

        def usage_since(start_ts):
            # 基线：区间开始前的最后一次采样；若没有，则用区间内第一次采样作基线
            base = conn.execute(
                "SELECT ts, sent, recv FROM traffic_samples WHERE device = ? AND ts < ? "
                "ORDER BY ts DESC, id DESC LIMIT 1",
                (device, start_ts),
            ).fetchone()
            if base is not None:
                rows = conn.execute(
                    "SELECT sent, recv FROM traffic_samples WHERE device = ? AND ts > ? "
                    "ORDER BY ts ASC, id ASC",
                    (device, base["ts"]),
                ).fetchall()
                prev_sent, prev_recv = base["sent"], base["recv"]
            else:
                rows = conn.execute(
                    "SELECT sent, recv FROM traffic_samples WHERE device = ? AND ts >= ? "
                    "ORDER BY ts ASC, id ASC",
                    (device, start_ts),
                ).fetchall()
                if not rows:
                    return {"sent": 0, "recv": 0, "total": 0}
                prev_sent = rows[0]["sent"]
                prev_recv = rows[0]["recv"]
                rows = rows[1:]
            acc_s = acc_r = 0
            for r in rows:
                ds = r["sent"] - prev_sent
                dr = r["recv"] - prev_recv
                if ds > 0:
                    acc_s += ds
                if dr > 0:
                    acc_r += dr
                prev_sent, prev_recv = r["sent"], r["recv"]
            return {"sent": acc_s, "recv": acc_r, "total": acc_s + acc_r}

        today = usage_since(day_start)
        month = usage_since(mon_start)
        return {
            "available": True,
            "sent": int(last["sent"]),
            "recv": int(last["recv"]),
            "total": int(last["sent"]) + int(last["recv"]),
            "today": today,
            "month": month,
            "ts": int(last["ts"]),
        }
    finally:
        conn.close()



# --------------------------------------------------------------------------
def scan_recordings():
    recs = []
    if not MONITOR_DIR.exists():
        return recs
    try:
        entries = list(MONITOR_DIR.iterdir())
    except OSError:
        return recs
    for path in entries:
        try:
            if not path.is_file():
                continue
            m = REC_RE.match(path.name)
            if not m:
                continue
            stamp = m.group("time")
            ext = m.group("ext").lower()
            rest = m.group("rest")
            recs.append({
                "file": path.name,
                "time": f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}",
                "stamp": stamp,
                "uid": m.group("uid") or "",
                "dir": m.group("dir"),
                "rest": rest,
                "digits": digits_only(rest),
                "ext": ext,
                "size": path.stat().st_size,
                "playable": ext in PLAYABLE_EXTS,
            })
        except OSError:
            continue
    recs.sort(key=lambda r: (r["stamp"], r["file"]), reverse=True)
    return recs


def safe_recording_path(name):
    """只允许 MONITOR_DIR 下的直接文件，防目录穿越。"""
    if not name or "/" in name or "\\" in name or ".." in name or "\x00" in name:
        return None
    try:
        base = MONITOR_DIR.resolve()
        path = (MONITOR_DIR / name).resolve()
        if path.parent != base or not path.is_file():
            return None
        return path
    except OSError:
        return None


def convert_recording(src):
    """把 wav49/ulaw 等浏览器不能直接播的录音用 asterisk `file convert` 转成 wav 并缓存。"""
    tmp_src = None
    try:
        REC_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(src.name.encode("utf-8")).hexdigest()
        cache = REC_CACHE_DIR / (digest + ".wav")
        if cache.exists() and cache.stat().st_size > 44 and cache.stat().st_mtime >= src.stat().st_mtime:
            return cache
        if cache.exists():
            try:
                cache.unlink()
            except OSError:
                pass
        # Asterisk CLI 以空格分隔参数，源文件名含空格会被拆成多个参数；先复制成缓存目录下的安全哈希名再转码
        tmp_src = REC_CACHE_DIR / (digest + ".src" + src.suffix.lower())
        shutil.copyfile(src, tmp_src)
        asterisk_cli(f"file convert {tmp_src} {cache}", timeout=20)
        if cache.exists() and cache.stat().st_size > 44:
            return cache
    except Exception as exc:
        print(f"[core] convert recording failed: {src.name}: {exc!r}", file=sys.stderr, flush=True)
    finally:
        if tmp_src is not None:
            try:
                tmp_src.unlink()
            except OSError:
                pass
    return None


def _drop_rec_cache(name):
    try:
        cache = REC_CACHE_DIR / (hashlib.sha1(name.encode("utf-8")).hexdigest() + ".wav")
        if cache.exists():
            cache.unlink()
    except OSError:
        pass


# --------------------------------------------------------------------------
# CDR 解析与同步
# --------------------------------------------------------------------------
def _row(row, idx):
    if idx < len(row) and row[idx] is not None:
        return row[idx].strip()
    return ""


def _int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


PSEUDO_INBOUND_EXTS = {"sms", "ussd", "report"}

# 3.0 拨号计划在 [from-internal] 里 Goto(outbound,1)；Asterisk 的 CDR dst 记录的是
# “拨号计划里最后到达的分机/上下文”，不再是用户拨打的号码，且通话失败时没有 Quectel 对端腿。
# 所以外呼必须优先从 Dial() 的 lastdata（Dial(Quectel/quectel0/10000)）解析号码与卡。
DIAL_QUECTEL_RE = re.compile(r"Quectel/(quectel\d+)/([^,|&)\s\"']+)")
JUNK_PEERS = {
    "outbound", "from-internal", "incoming-mobile", "from-sip", "from-trunk",
    "default", "public", "local", "s", "h", "i", "t", "1", "unknown", "none",
}


def _parse_dial_quectel(lastdata):
    """从 CDR 的 lastdata 解析 (device, number)，如 'Dial(Quectel/quectel0/10000)'。"""
    m = DIAL_QUECTEL_RE.search(lastdata or "")
    if not m:
        return None
    num = (m.group(2) or "").strip().rstrip(")")
    if not num:
        return None
    return m.group(1), num


def _clean_peer(raw, outbound=True):
    """清理呼叫号码：去掉 *N 选卡前缀、过滤拨号计划上下文/分机名之类的脏值。"""
    raw = (raw or "").strip()
    if not raw:
        return ""
    if outbound:
        m = re.match(r"^\*[1-4](\+?\d[\d*#]*)$", raw)
        if m:
            raw = m.group(1)
    if raw.lower() in JUNK_PEERS:
        return ""
    if outbound and not re.search(r"\d", raw):
        return ""
    return norm_number(raw) or raw


def _is_pseudo_leg(leg):
    dst = leg.get("dst") or ""
    if dst not in PSEUDO_INBOUND_EXTS:
        return False
    return leg.get("dcontext") == "incoming-mobile" or (leg.get("channel") or "").startswith("Local/")


def _call_device(legs):
    """从 CDR 腿里提取模组设备（Quectel/quectelN-... 或 Dial(Quectel/quectelN/...)）。"""
    ordered = sorted(legs, key=lambda l: 0 if (l.get("channel") or "").startswith("Quectel/") else 1)
    for leg in ordered:
        for field in ("channel", "dstchannel", "lastdata"):
            m = QUECTEL_CHAN_RE.search(leg.get(field) or "")
            if m:
                return m.group(1)
    for leg in legs:
        uf = (leg.get("userfield") or "").strip()
        if DEVICE_RE.match(uf):
            return uf
    return "quectel0"


def _build_call(key, legs):
    legs = [l for l in legs if not _is_pseudo_leg(l)]
    if not legs:
        return None
    dial = None
    for leg in legs:
        dial = _parse_dial_quectel(leg.get("lastdata"))
        if dial:
            break

    is_incoming = any(l["dcontext"] == "incoming-mobile" for l in legs)
    has_quectel = (
        dial is not None
        or any("Quectel/" in (l.get("lastdata") or "") for l in legs)
        or any((l.get("channel") or "").startswith("Quectel/") for l in legs)
        or any((l.get("dstchannel") or "").startswith("Quectel/") for l in legs)
    )
    if is_incoming:
        direction = "in"
    elif has_quectel:
        direction = "out"
    else:
        direction = "in" if any((l.get("channel") or "").startswith("Quectel/") for l in legs) else "out"

    if direction == "out":
        qleg = next((l for l in legs if (l.get("channel") or "").startswith("Quectel/")), None)
        if dial:
            device, peer_raw = dial
        else:
            device = _call_device(legs)
            # 失败的外呼可能没有 Quectel 腿：优先用对端腿 dst，再用主叫腿 dst（清理脏值）
            cand = []
            if qleg is not None:
                cand.append(qleg.get("dst"))
            for leg in legs:
                if leg is not qleg:
                    cand.append(leg.get("dst"))
            peer_raw = next((c for c in cand if _clean_peer(c, True)), "")
        peer = _clean_peer(peer_raw, True)
    else:
        main = next((l for l in legs if (l.get("channel") or "").startswith("Quectel/")), None)
        if main is None:
            main = legs[0]
        peer_raw = main["src"]
        peer = norm_number(peer_raw) or peer_raw
        device = _call_device(legs)

    starts = sorted(l["start"] for l in legs if l["start"])
    start = starts[0] if starts else ""
    if not start:
        return None
    ends = sorted((l["end"] for l in legs if l["end"]), reverse=True)
    answers = sorted(l["answer"] for l in legs if l["answer"])
    billsec = max((l["billsec"] for l in legs), default=0)
    duration = max((l["duration"] for l in legs), default=0)

    dispositions = [l["disposition"] for l in legs if l["disposition"]]
    if "ANSWERED" in dispositions:
        disposition = "ANSWERED"
    elif dispositions:
        disposition = dispositions[0]
    else:
        disposition = ""

    return {
        "linkedid": key,
        "device": device,
        "dir": direction,
        "peer": peer,
        "start": start,
        "start_ts": _ts_of(start),
        "answer_ts": _ts_of(answers[0]) if answers else 0,
        "end_ts": _ts_of(ends[0]) if ends else 0,
        "duration": duration,
        "billsec": billsec,
        "disposition": disposition,
        "uniqueids": [l["uniqueid"] for l in legs if l["uniqueid"]],
    }


def parse_cdr_calls():
    """解析 Master.csv，按 linkedid 归并同一通电话的各条腿。"""
    if not CDR_FILE.exists():
        return []
    groups = {}
    order = []
    try:
        with CDR_FILE.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.reader(fh):
                if len(row) < 15:
                    continue
                start = _row(row, 9)
                if not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", start):
                    continue
                uniqueid = _row(row, 16)
                linkedid = _row(row, 19) if len(row) >= 20 else ""
                key = linkedid or uniqueid
                if not key:
                    continue
                leg = {
                    "src": _row(row, 1),
                    "dst": _row(row, 2),
                    "dcontext": _row(row, 3),
                    "clid": _row(row, 4),
                    "channel": _row(row, 5),
                    "dstchannel": _row(row, 6),
                    "lastapp": _row(row, 7),
                    "lastdata": _row(row, 8),
                    "start": start,
                    "answer": _row(row, 10),
                    "end": _row(row, 11),
                    "duration": _int(_row(row, 12)),
                    "billsec": _int(_row(row, 13)),
                    "disposition": _row(row, 14),
                    "uniqueid": uniqueid,
                    "userfield": _row(row, 17),
                    "linkedid": linkedid,
                }
                if key not in groups:
                    groups[key] = []
                    order.append(key)
                groups[key].append(leg)
    except OSError:
        return []

    calls = []
    for key in order:
        call = _build_call(key, groups[key])
        if call:
            calls.append(call)
    return calls


def _match_fuzzy(recs, call):
    try:
        call_dt = datetime.strptime(call["start"], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, KeyError):
        return None
    peer_digits = digits_only(call.get("peer") or "")
    best = None
    best_delta = None
    for rec in recs:
        if rec["dir"] != call["dir"]:
            continue
        try:
            rec_dt = datetime.strptime(rec["stamp"], "%Y%m%d-%H%M%S")
        except ValueError:
            continue
        delta = abs((rec_dt - call_dt).total_seconds())
        if delta > 120:
            continue
        if peer_digits and peer_digits not in rec["digits"]:
            continue
        if best is None or delta < best_delta:
            best, best_delta = rec, delta
    return best


def sync_calls(notify_missed=False, dispatcher=None):
    """把 Master.csv 增量导入 calls 表（upsert），并触发新未接来电通知。

    - 用户删除过的记录置 deleted=1，同步时跳过，避免被 CSV 重新导入。
    - notify_missed=False 用于启动后的首次同步：历史未接只入库、不推送。
    """
    calls = parse_cdr_calls()
    recs = scan_recordings()
    by_uid = {r["uid"]: r for r in recs if r["uid"]}
    now = int(time.time())
    pending = []
    conn = db_connect()
    try:
        for call in calls:
            key = call["linkedid"]
            existing = conn.execute("SELECT * FROM calls WHERE linkedid = ?", (key,)).fetchone()
            if existing and existing["deleted"]:
                continue
            missed = 1 if (call["dir"] == "in" and call["disposition"] != "ANSWERED") else 0

            rec_name = ""
            rec_deleted = existing["rec_deleted"] if existing else 0
            if existing and existing["recording"] and (MONITOR_DIR / existing["recording"]).is_file():
                rec_name = existing["recording"]
            elif not rec_deleted:
                rec = None
                for uid in call["uniqueids"]:
                    if uid in by_uid:
                        rec = by_uid[uid]
                        break
                if rec is None and not missed:
                    rec = _match_fuzzy(recs, call)
                rec_name = rec["file"] if rec else ""

            uniqueids = ",".join(call["uniqueids"])
            if not existing:
                conn.execute(
                    "INSERT INTO calls(linkedid, device, direction, peer, start_ts, answer_ts, end_ts, "
                    "duration, billsec, disposition, uniqueids, recording, rec_deleted, seen, missed_notified, "
                    "deleted, synced_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
                    (
                        key, call["device"], call["dir"], call["peer"], call["start_ts"], call["answer_ts"],
                        call["end_ts"], call["duration"], call["billsec"], call["disposition"], uniqueids,
                        rec_name, rec_deleted, 0 if missed else 1,
                        1 if (missed and not notify_missed) else 0, now,
                    ),
                )
            else:
                seen = existing["seen"] if missed else 1
                conn.execute(
                    "UPDATE calls SET device=?, direction=?, peer=?, start_ts=?, answer_ts=?, end_ts=?, "
                    "duration=?, billsec=?, disposition=?, uniqueids=?, recording=?, seen=?, synced_ts=? "
                    "WHERE linkedid=?",
                    (
                        call["device"], call["dir"], call["peer"], call["start_ts"], call["answer_ts"],
                        call["end_ts"], call["duration"], call["billsec"], call["disposition"], uniqueids,
                        rec_name, seen, now, key,
                    ),
                )

        if notify_missed:
            rows = conn.execute(
                "SELECT * FROM calls WHERE missed_notified=0 AND deleted=0 AND direction='in' "
                "AND disposition != 'ANSWERED' AND end_ts > 0 AND end_ts <= ?",
                (now - 4,),
            ).fetchall()
            for r in rows:
                conn.execute("UPDATE calls SET missed_notified=1 WHERE linkedid=?", (r["linkedid"],))
                pending.append(r)
        conn.commit()
    finally:
        conn.close()

    if notify_missed and dispatcher:
        for r in pending:
            try:
                dispatcher("call_missed", r["device"], {
                    "peer": r["peer"],
                    "call_status": DISPOSITION_TEXT.get(r["disposition"], r["disposition"] or "未接听"),
                })
            except Exception:
                traceback.print_exc()
    return len(calls)


def _call_to_dict(r):
    rec = r["recording"] or ""
    if rec and not (MONITOR_DIR / rec).is_file():
        rec = ""
    missed = (r["direction"] == "in" and r["disposition"] != "ANSWERED")
    return {
        "id": r["linkedid"],
        "device": r["device"],
        "dir": r["direction"],
        "peer": r["peer"],
        "start_ts": r["start_ts"],
        "answer_ts": r["answer_ts"] or 0,
        "end_ts": r["end_ts"] or 0,
        "duration": r["duration"],
        "billsec": r["billsec"],
        "disposition": r["disposition"],
        "disposition_text": DISPOSITION_TEXT.get(r["disposition"], r["disposition"] or "未知"),
        "missed": missed,
        "seen": bool(r["seen"]) if missed else True,
        "recording": rec,
        "has_recording": bool(rec),
        "rec_deleted": bool(r["rec_deleted"]),
    }


def list_calls(filt="all", device="", limit=100):
    limit = max(1, min(int(limit or 100), 500))
    where = ["deleted = 0"]
    params = []
    if filt == "missed":
        where.append("direction = 'in' AND disposition != 'ANSWERED'")
    if device:
        where.append("device = ?")
        params.append(device)
    params.append(limit)
    conn = db_connect()
    try:
        rows = conn.execute(
            "SELECT * FROM calls WHERE " + " AND ".join(where) + " ORDER BY start_ts DESC, linkedid DESC LIMIT ?",
            params,
        ).fetchall()
    finally:
        conn.close()
    return [_call_to_dict(r) for r in rows]


def delete_calls(ids):
    ids = [str(i) for i in (ids or []) if i][:500]
    steps = []
    deleted = 0
    recs_deleted = 0
    conn = db_connect()
    try:
        for cid in ids:
            r = conn.execute("SELECT * FROM calls WHERE linkedid = ?", (cid,)).fetchone()
            if not r:
                steps.append(f"- {cid}: 记录不存在（可能已删除）")
                continue
            if r["deleted"]:
                steps.append(f"- {cid}: 记录已删除")
                continue
            if r["recording"]:
                path = safe_recording_path(r["recording"])
                if path is None:
                    steps.append(f"- {cid}: 录音文件 {r['recording']} 已不存在，仅删除记录")
                else:
                    try:
                        path.unlink()
                        recs_deleted += 1
                        _drop_rec_cache(r["recording"])
                        steps.append(f"- {cid}: 已删除录音 {r['recording']}")
                    except OSError as exc:
                        steps.append(f"- {cid}: 删除录音失败 {r['recording']}: {exc!r}（该条记录保留，请检查目录权限）")
                        continue
            else:
                steps.append(f"- {cid}: 已删除记录（无录音）")
            conn.execute("UPDATE calls SET deleted = 1, recording = '', rec_deleted = 1 WHERE linkedid = ?", (cid,))
            deleted += 1
        conn.commit()
    finally:
        conn.close()
    detail = f"删除通话记录 {deleted} 条，同时删除录音文件 {recs_deleted} 个\n" + "\n".join(steps)
    log_op("", "calls_delete", deleted > 0, "删除通话记录", detail)
    return {"deleted": deleted, "recordings_deleted": recs_deleted, "detail": detail}


def delete_recording(call_id):
    call_id = str(call_id or "")
    steps = [f"操作: 删除单条录音（通话 {call_id}）"]
    conn = db_connect()
    try:
        r = conn.execute("SELECT * FROM calls WHERE linkedid = ?", (call_id,)).fetchone()
        if not r:
            raise ApiError(404, "通话记录不存在")
        if r["deleted"]:
            raise ApiError(410, "该通话记录已删除")
        if not r["recording"]:
            if r["rec_deleted"]:
                raise ApiError(410, "该录音已经删除过了")
            raise ApiError(404, "这条通话没有录音")
        path = safe_recording_path(r["recording"])
        if path is None:
            steps.append(f"- 录音文件 {r['recording']} 在磁盘上已不存在，仅清除关联")
        else:
            try:
                path.unlink()
                _drop_rec_cache(r["recording"])
                steps.append(f"- 已删除录音文件: {r['recording']}")
            except OSError as exc:
                steps.append(f"- 删除失败: {exc!r}")
                raise ApiError(500, "删除录音文件失败：" + str(exc))
        conn.execute("UPDATE calls SET recording = '', rec_deleted = 1 WHERE linkedid = ?", (call_id,))
        conn.commit()
    finally:
        conn.close()
    detail = "\n".join(steps)
    log_op("", "recording_delete", True, "删除录音", detail)
    return {"ok": True, "detail": detail}


def mark_calls_seen(ids=None, device=None, all_=False):
    where = ["deleted = 0", "direction = 'in'", "disposition != 'ANSWERED'", "seen = 0"]
    params = []
    if ids:
        ids = [str(i) for i in ids][:500]
        where.append("linkedid IN (" + ",".join("?" * len(ids)) + ")")
        params.extend(ids)
    elif device:
        where.append("device = ?")
        params.append(device)
    elif not all_:
        return 0
    conn = db_connect()
    try:
        cur = conn.execute("UPDATE calls SET seen = 1 WHERE " + " AND ".join(where), params)
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()


def sim_counters(device):
    mid = midnight_ts()
    conn = db_connect()
    try:
        u_all = conn.execute("SELECT COUNT(*) AS c FROM sms WHERE read = 0 AND device = ?", (device,)).fetchone()["c"]
        u_today = conn.execute(
            "SELECT COUNT(*) AS c FROM sms WHERE read = 0 AND device = ? AND ts >= ?", (device, mid)
        ).fetchone()["c"]
        m_all = conn.execute(
            "SELECT COUNT(*) AS c FROM calls WHERE deleted = 0 AND device = ? AND direction = 'in' "
            "AND disposition != 'ANSWERED' AND seen = 0",
            (device,),
        ).fetchone()["c"]
        m_today = conn.execute(
            "SELECT COUNT(*) AS c FROM calls WHERE deleted = 0 AND device = ? AND direction = 'in' "
            "AND disposition != 'ANSWERED' AND seen = 0 AND start_ts >= ?",
            (device, mid),
        ).fetchone()["c"]
    finally:
        conn.close()
    return {
        "unread": {"today": u_today, "all": u_all},
        "missed": {"today": m_today, "all": m_all},
    }


def sim_latest(device):
    conn = db_connect()
    try:
        sms = conn.execute(
            "SELECT direction, number, body, ts FROM sms WHERE device = ? ORDER BY ts DESC, id DESC LIMIT 1",
            (device,),
        ).fetchone()
        call = conn.execute(
            "SELECT direction, peer, disposition, start_ts, duration, billsec FROM calls "
            "WHERE device = ? AND deleted = 0 ORDER BY start_ts DESC, linkedid DESC LIMIT 1",
            (device,),
        ).fetchone()
    finally:
        conn.close()
    items = []
    if sms:
        if sms["direction"] == "out":
            t, cn = "sms_out", "发出短信"
        else:
            t, cn = "sms_in", "收到短信"
        items.append({"type": t, "type_cn": cn, "peer": sms["number"], "text": sms["body"][:160], "ts": sms["ts"]})
    if call:
        if call["direction"] == "in":
            if call["disposition"] == "ANSWERED":
                t, cn = "call_in", "来电"
            else:
                t, cn = "call_missed", "未接来电"
        else:
            t, cn = "call_out", "去电"
        text = DISPOSITION_TEXT.get(call["disposition"], call["disposition"] or "未知")
        if call["duration"]:
            text += f" · {call['duration']} 秒"
        items.append({"type": t, "type_cn": cn, "peer": call["peer"], "text": text, "ts": call["start_ts"]})
    if not items:
        return None
    items.sort(key=lambda x: x["ts"], reverse=True)
    return items[0]


def sim_recent(device):
    """仪表盘小卡用：最近一条未接来电、最近一条未读短信（各自独立）。"""
    conn = db_connect()
    try:
        missed = conn.execute(
            "SELECT peer, disposition, start_ts FROM calls WHERE device = ? AND deleted = 0 "
            "AND direction = 'in' AND disposition != 'ANSWERED' "
            "ORDER BY start_ts DESC, linkedid DESC LIMIT 1",
            (device,),
        ).fetchone()
        sms = conn.execute(
            "SELECT number, body, ts FROM sms WHERE device = ? AND direction = 'in' AND read = 0 "
            "ORDER BY ts DESC, id DESC LIMIT 1",
            (device,),
        ).fetchone()
    finally:
        conn.close()
    out = {"missed": None, "sms": None}
    if missed:
        out["missed"] = {
            "peer": missed["peer"] or "",
            "disposition": missed["disposition"] or "",
            "text": DISPOSITION_TEXT.get(missed["disposition"], missed["disposition"] or "未接"),
            "ts": int(missed["start_ts"] or 0),
        }
    if sms:
        out["sms"] = {
            "peer": sms["number"] or "",
            "text": (sms["body"] or "")[:200],
            "ts": int(sms["ts"] or 0),
        }
    return out


# --------------------------------------------------------------------------
# 短信
# --------------------------------------------------------------------------
def insert_sms_in(number, body, device, raw=""):
    conn = db_connect()
    try:
        cur = conn.execute(
            "INSERT INTO sms(direction, number, body, ts, device, status, raw, read) "
            "VALUES('in', ?, ?, ?, ?, 'received', ?, 0)",
            (number, body, int(time.time()), device or "", raw[:500]),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def list_sms_threads(device=None):
    conn = db_connect()
    try:
        if device:
            rows = conn.execute(
                "SELECT number, COUNT(*) AS c, SUM(CASE WHEN read = 0 THEN 1 ELSE 0 END) AS unread, "
                "MAX(ts) AS last_ts FROM sms WHERE device = ? GROUP BY number ORDER BY last_ts DESC LIMIT 300",
                (device,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT number, COUNT(*) AS c, SUM(CASE WHEN read = 0 THEN 1 ELSE 0 END) AS unread, "
                "MAX(ts) AS last_ts FROM sms GROUP BY number ORDER BY last_ts DESC LIMIT 300"
            ).fetchall()
        out = []
        for r in rows:
            number = r["number"]
            if device:
                last = conn.execute(
                    "SELECT body, direction, ts, device FROM sms WHERE number = ? AND device = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (number, device),
                ).fetchone()
            else:
                last = conn.execute(
                    "SELECT body, direction, ts, device FROM sms WHERE number = ? ORDER BY id DESC LIMIT 1",
                    (number,),
                ).fetchone()
            devs = [x["device"] for x in conn.execute(
                "SELECT DISTINCT device FROM sms WHERE number = ? AND device != '' ORDER BY device", (number,)
            ).fetchall()]
            out.append({
                "number": number,
                "last_body": last["body"] if last else "",
                "last_dir": last["direction"] if last else "",
                "last_ts": last["ts"] if last else r["last_ts"],
                "count": r["c"],
                "unread": r["unread"] or 0,
                "devices": devs,
            })
        return out
    finally:
        conn.close()


def list_sms_messages(number, device=None, limit=500):
    if not number:
        return []
    limit = max(1, min(int(limit or 500), 1000))
    conn = db_connect()
    try:
        if device:
            rows = conn.execute(
                "SELECT id, direction, number, body, ts, device, status, read, raw FROM sms "
                "WHERE number = ? AND device = ? ORDER BY id DESC LIMIT ?",
                (number, device, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, direction, number, body, ts, device, status, read, raw FROM sms "
                "WHERE number = ? ORDER BY id DESC LIMIT ?",
                (number, limit),
            ).fetchall()
    finally:
        conn.close()
    rows = list(reversed(rows))
    return [
        {
            "id": r["id"],
            "direction": r["direction"],
            "number": r["number"],
            "body": r["body"],
            "ts": r["ts"],
            "device": r["device"],
            "status": r["status"],
            "read": bool(r["read"]),
            "raw": r["raw"] or "",
        }
        for r in rows
    ]


def mark_sms_read(number, device=None):
    if not number:
        return 0
    conn = db_connect()
    try:
        if device:
            cur = conn.execute(
                "UPDATE sms SET read = 1 WHERE number = ? AND device = ? AND read = 0 AND direction = 'in'",
                (number, device),
            )
        else:
            cur = conn.execute(
                "UPDATE sms SET read = 1 WHERE number = ? AND read = 0 AND direction = 'in'", (number,)
            )
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()


def send_sms(device, to_raw, text):
    if not isinstance(to_raw, str) or not isinstance(text, str):
        raise ApiError(400, "参数错误")
    device = (device or "").strip()
    if not DEVICE_RE.match(device):
        raise ApiError(400, "请选择用于发送的号码卡（设备名不合法）")
    to = norm_number(to_raw)
    if not re.match(r"^\+?\d{5,20}$", to):
        raise ApiError(400, "号码格式不正确（国内号码填 11 位手机号或 10000 等短号即可）")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ApiError(400, "短信内容不能为空")
    if len(text) > 1000:
        raise ApiError(400, "短信内容过长（最多 1000 字）")
    # 与上游 telegram_bot.py 相同：换行变空格，转义 \ 与 "，避免破坏 Asterisk CLI 参数解析
    msg = text.replace("\n", " ")
    escaped = msg.replace("\\", "\\\\").replace('"', '\\"')
    command = f'quectel sms {device} {to} "{escaped}"'
    output = asterisk_cli(command, timeout=20).strip()
    if "SMS queued" not in output:
        detail = output[-300:] if output else "无返回（Asterisk 可能未就绪或模组未注册）"
        raise ApiError(502, f"模块 {device} 未受理发送：" + detail)
    ts = int(time.time())
    conn = db_connect()
    try:
        cur = conn.execute(
            "INSERT INTO sms(direction, number, body, ts, device, status, raw, read) "
            "VALUES('out', ?, ?, ?, ?, 'queued', ?, 1)",
            (to, text, ts, device, output[:500]),
        )
        conn.commit()
        sid = cur.lastrowid
    finally:
        conn.close()
    return {"ok": True, "id": sid, "number": to, "ts": ts, "device": device}


def delete_sms(ids=None, numbers=None):
    """删除短信：ids（单条/多条消息 id）和/或 numbers（整段会话，按号码删除）。
    返回删除条数。"""
    id_list = []
    for x in (ids or []):
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v > 0:
            id_list.append(v)
    num_list = []
    for x in (numbers or []):
        n = norm_thread_key(str(x or ""))
        if n:
            num_list.append(n)
    if not id_list and not num_list:
        raise ApiError(400, "缺少要删除的短信")
    conn = db_connect()
    try:
        total = 0
        if id_list:
            id_list = list(dict.fromkeys(id_list))[:500]
            marks = ",".join("?" for _ in id_list)
            cur = conn.execute("DELETE FROM sms WHERE id IN (" + marks + ")", id_list)
            total += cur.rowcount or 0
        if num_list:
            num_list = list(dict.fromkeys(num_list))[:300]
            marks = ",".join("?" for _ in num_list)
            cur = conn.execute("DELETE FROM sms WHERE number IN (" + marks + ")", num_list)
            total += cur.rowcount or 0
        conn.commit()
        return total
    finally:
        conn.close()


# --------------------------------------------------------------------------
# 通知引擎
# --------------------------------------------------------------------------
DEFAULT_WEBHOOK_BODY = (
    '{"event":"{{event}}","title":"{{title}}","body":"{{body}}","device":"{{device}}",'
    '"sim":"{{sim_alias}}","peer":"{{peer}}","time":"{{time}}"}'
)

_COMMON_VARS = ["sim_alias", "sim_number", "device", "provider", "signal", "time", "date", "weekday"]
_CALL_VARS = ["peer", "call_status"] + _COMMON_VARS

EVENTS = [
    {
        "key": "sms_in", "cn": "收到短信",
        "desc": "模组收到新短信时推送",
        "default_title": "收到短信 · {{sim_alias}}",
        "default_body": "{{peer}}：{{sms_text}}",
        "vars": ["peer", "sms_text"] + _COMMON_VARS,
    },
    {
        "key": "call_ringing", "cn": "来电提醒（响铃中）",
        "desc": "电话呼入、尚未接听时立即推送；Bark 可勾选持续响铃",
        "default_title": "来电 · {{sim_alias}}",
        "default_body": "{{peer}} 正在来电（本机 {{sim_number}}）",
        "bark_call": True,
        "vars": _CALL_VARS,
    },
    {
        "key": "call_missed", "cn": "未接来电",
        "desc": "来电未接听（无人接听 / 拒接 / 对方挂断 / 忙线）后推送",
        "default_title": "未接来电 · {{sim_alias}}",
        "default_body": "{{peer}} 来电未接（{{call_status}}）",
        "vars": _CALL_VARS,
    },
    {
        "key": "modem_status", "cn": "模组状态变化",
        "desc": "模组离线或恢复在线时推送；离线 / 恢复合并为同一个规则，按实际方向填充 {{action}}",
        "default_title": "模组{{action}} · {{sim_alias}}",
        "default_body": "{{sim_alias}} 模组状态：{{action}}（{{state}}，{{reason}}）",
        "vars": ["action", "state", "reason"] + _COMMON_VARS,
    },
    {
        "key": "power", "cn": "开关机（启用 / 停用）",
        "desc": "在仪表盘启用或停用该卡后推送；开机 / 关机合并为同一个规则，按实际方向填充 {{action}}",
        "default_title": "{{sim_alias}} · {{action}}",
        "default_body": "{{sim_alias}} {{action}}：{{state}}（{{reason}}）",
        "vars": ["action", "state", "reason"] + _COMMON_VARS,
    },
]
EVENT_MAP = {e["key"]: e for e in EVENTS}

# 旧版本用过、现已合并或移除的事件：仅在展示历史通知记录时给出中文名
LEGACY_EVENT_CN = {
    "power_on": "开关机（启用 / 停用）",
    "power_off": "开关机（启用 / 停用）",
    "modem_online": "模组状态变化",
    "modem_offline": "模组状态变化",
    "data_on": "数据流量开启（已移除）",
    "data_off": "数据流量关闭（已移除）",
}
# 旧版本拆成两条的规则 → 现在合并后的 key（旧配置读取时自动合并迁移）
LEGACY_RULE_KEYS = {
    "power": ("power_on", "power_off"),
    "modem_status": ("modem_online", "modem_offline"),
}


def _legacy_merged_rule(rules, key):
    """旧配置里拆开的两个事件（如开机/关机）合并成一条：任一启用即启用，推送通道取并集。"""
    olds = LEGACY_RULE_KEYS.get(key) or ()
    if not isinstance(rules, dict) or not olds:
        return None
    merged = None
    for old in olds:
        r = rules.get(old)
        if not isinstance(r, dict):
            continue
        if merged is None:
            merged = {"enabled": False, "channels": []}
        if r.get("enabled", True):
            merged["enabled"] = True
        for c in (r.get("channels") or []):
            if c and c not in merged["channels"]:
                merged["channels"].append(c)
    return merged

ALL_VARS = [
    {"key": "sim_alias", "desc": "号码卡名称（备注，未设置时为号码或设备名）"},
    {"key": "sim_number", "desc": "本机号码（模组读到 Subscriber Number）"},
    {"key": "device", "desc": "设备名，如 quectel0"},
    {"key": "peer", "desc": "对方号码（来电 / 短信 / 未接）"},
    {"key": "sms_text", "desc": "短信内容"},
    {"key": "call_status", "desc": "通话状态（未接听 / 忙线 / 拥塞 / 失败 / 振铃中）"},
    {"key": "state", "desc": "状态（就绪 / 未连接 / 已关机（飞行模式）等）"},
    {"key": "action", "desc": "事件动作（开机 / 关机 / 离线 / 恢复）"},
    {"key": "reason", "desc": "原因说明"},
    {"key": "provider", "desc": "运营商中文名"},
    {"key": "signal", "desc": "信号强度（RSSI）"},
    {"key": "event_cn", "desc": "事件中文名"},
    {"key": "time", "desc": "时间 HH:mm:ss"},
    {"key": "date", "desc": "日期 YYYY-MM-DD"},
    {"key": "weekday", "desc": "星期几"},
]

SAMPLE_EXTRA = {
    "sms_in": {"peer": "10000", "sms_text": "您本月话费余额为 58.20 元。"},
    "call_ringing": {"peer": "13800138000", "call_status": "振铃中"},
    "call_missed": {"peer": "13800138000", "call_status": "未接听"},
    "modem_status": {"action": "离线", "state": "未连接", "reason": "连续两次检测到模块不可用"},
    "power": {"action": "关机", "state": "已关机（飞行模式）", "reason": "在仪表盘手动停用"},
    "test": {"peer": "10000", "sms_text": "测试短信内容"},
}


def mask_secret(value):
    s = str(value or "")
    if not s:
        return ""
    if len(s) <= 8:
        return "••••••"
    return s[:4] + "••••" + s[-4:]


def _default_rule(ev):
    return {
        "enabled": True,
        "channels": [],
        "title": ev["default_title"],
        "body": ev["default_body"],
        "bark_call": bool(ev.get("bark_call")),
    }


def _merge_rule(base, raw):
    if not isinstance(raw, dict):
        return dict(base)
    chans = raw.get("channels")
    if not isinstance(chans, list):
        chans = base.get("channels") or []
    return {
        "enabled": bool(raw.get("enabled", base.get("enabled", True))),
        "channels": [str(c) for c in chans if c],
        "title": str(raw.get("title", base.get("title", "")))[:200],
        "body": str(raw.get("body", base.get("body", "")))[:2000],
        "bark_call": bool(raw.get("bark_call", base.get("bark_call", False))),
    }


def _default_notify_config():
    return {
        "channels": [],
        "default_rules": {e["key"]: _default_rule(e) for e in EVENTS},
        "sim_rules": {},
    }


def normalize_channel(raw):
    raw = raw if isinstance(raw, dict) else {}
    ctype = raw.get("type")
    cfg = raw.get("config") if isinstance(raw.get("config"), dict) else {}
    ch = {
        "id": str(raw.get("id") or uuid.uuid4().hex[:8]),
        "name": str(raw.get("name") or "").strip()[:40],
        "type": ctype,
        "enabled": bool(raw.get("enabled", True)),
        "config": {},
    }
    if ctype == "bark":
        ch["name"] = ch["name"] or "Bark"
        ch["config"] = {
            "server": str(cfg.get("server") or "https://api.day.app").strip()[:200],
            "key": str(cfg.get("key") or "").strip()[:200],
            "group": str(cfg.get("group") or "SimGo").strip()[:40],
            "sound": str(cfg.get("sound") or "").strip()[:40],
            "level": str(cfg.get("level") or "active").strip()[:20],
            "call": bool(cfg.get("call", False)),
        }
    elif ctype == "webhook":
        ch["name"] = ch["name"] or "Webhook"
        method = str(cfg.get("method") or "POST").upper()
        if method not in ("GET", "POST", "PUT"):
            method = "POST"
        ch["config"] = {
            "url": str(cfg.get("url") or "").strip()[:500],
            "method": method,
            "headers": str(cfg.get("headers") or "")[:2000],
            "body": str(cfg.get("body") or "")[:4000],
        }
    else:
        ch["type"] = ""
    return ch


def get_notify_config():
    raw = get_setting("notify", None)
    cfg = _default_notify_config()
    if not isinstance(raw, dict):
        return cfg
    if isinstance(raw.get("channels"), list):
        for c in raw["channels"]:
            n = normalize_channel(c)
            if n["type"]:
                cfg["channels"].append(n)
    rules = raw.get("default_rules")
    if isinstance(rules, dict):
        for k in cfg["default_rules"]:
            if isinstance(rules.get(k), dict):
                cfg["default_rules"][k] = _merge_rule(cfg["default_rules"][k], rules[k])
            else:
                legacy = _legacy_merged_rule(rules, k)
                if legacy is not None:
                    cfg["default_rules"][k] = _merge_rule(cfg["default_rules"][k], legacy)
    sims = raw.get("sim_rules")
    if isinstance(sims, dict):
        for dev, s in sims.items():
            if not isinstance(s, dict):
                continue
            sr = {"custom": bool(s.get("custom")), "master": bool(s.get("master", True)), "rules": {}}
            rr = s.get("rules")
            if isinstance(rr, dict):
                for k in EVENT_MAP:
                    if isinstance(rr.get(k), dict):
                        sr["rules"][k] = _merge_rule(cfg["default_rules"][k], rr[k])
                    else:
                        legacy = _legacy_merged_rule(rr, k)
                        if legacy is not None:
                            sr["rules"][k] = _merge_rule(cfg["default_rules"][k], legacy)
            cfg["sim_rules"][dev] = sr
    return cfg


def save_notify_config(cfg):
    """清洗并保存通知配置；Bark 的 key 留空 / 脱敏占位表示沿用旧值。"""
    old_cfg = get_notify_config()
    old_map = {c["id"]: c for c in old_cfg["channels"]}
    out = _default_notify_config()

    new_channels = cfg.get("channels") if isinstance(cfg, dict) else None
    if isinstance(new_channels, list):
        for raw in new_channels[:20]:
            ch = normalize_channel(raw)
            if ch["type"] not in ("bark", "webhook"):
                continue
            if ch["type"] == "bark":
                key = (ch["config"].get("key") or "").strip()
                old = old_map.get(ch["id"])
                if (not key or "•" in key) and old and old["type"] == "bark":
                    ch["config"]["key"] = old["config"].get("key", "")
                if not ch["config"]["key"]:
                    raise ApiError(400, f"Bark 通道「{ch['name']}」没有填写设备 Key")
            elif ch["type"] == "webhook":
                url = ch["config"].get("url") or ""
                if url and not re.match(r"^https?://", url, re.I):
                    raise ApiError(400, f"Webhook 通道「{ch['name']}」的地址必须以 http:// 或 https:// 开头")
                raw_h = ch["config"].get("headers") or ""
                if raw_h.strip():
                    try:
                        parsed = json.loads(raw_h)
                    except Exception as exc:
                        raise ApiError(400, f"Webhook 通道「{ch['name']}」的自定义 Headers 不是合法 JSON：{exc}")
                    if not isinstance(parsed, dict):
                        raise ApiError(400, f"Webhook 通道「{ch['name']}」的自定义 Headers 必须是 JSON 对象（键值对）")
            out["channels"].append(ch)

    rules = cfg.get("default_rules") if isinstance(cfg, dict) else None
    if isinstance(rules, dict):
        for k, base in out["default_rules"].items():
            out["default_rules"][k] = _merge_rule(base, rules.get(k) if isinstance(rules.get(k), dict) else None)

    sims = cfg.get("sim_rules") if isinstance(cfg, dict) else None
    if isinstance(sims, dict):
        for dev, s in sims.items():
            if not isinstance(s, dict):
                continue
            sr = {"custom": bool(s.get("custom")), "master": bool(s.get("master", True)), "rules": {}}
            rr = s.get("rules") if isinstance(s.get("rules"), dict) else {}
            for k in EVENT_MAP:
                base = out["default_rules"][k]
                sr["rules"][k] = _merge_rule(base, rr.get(k) if isinstance(rr.get(k), dict) else None)
            out["sim_rules"][dev] = sr

    set_setting("notify", out)
    return out


def masked_notify_config(cfg=None):
    cfg = copy.deepcopy(cfg if cfg is not None else get_notify_config())
    for ch in cfg.get("channels", []):
        if ch["type"] == "bark":
            key = ch["config"].get("key", "")
            ch["config"]["key_masked"] = mask_secret(key)
            ch["config"]["key_set"] = bool(key)
            ch["config"]["key"] = ""
    return cfg


def render_template(tpl, vars_):
    def repl(m):
        key = m.group(1)
        if key in vars_:
            return "" if vars_[key] is None else str(vars_[key])
        return m.group(0)
    return re.sub(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", repl, tpl or "")


def build_vars(event, device="", extra=None):
    now = datetime.now()
    dev = device or ""
    alias = get_sim_alias(dev) if dev else ""
    cache = (get_setting("sim_cache", {}) or {}).get(dev, {}) if dev else {}
    if not isinstance(cache, dict):
        cache = {}
    number = cache.get("number") or ""
    ev = EVENT_MAP.get(event, {})
    v = {
        "event": event,
        "event_cn": ev.get("cn", event or ""),
        "device": dev,
        "sim_alias": alias or number or dev or "未知号码",
        "sim_number": number or alias or dev or "",
        "provider": cache.get("provider_cn") or cache.get("provider") or "",
        "signal": cache.get("signal") or "",
        "time": now.strftime("%H:%M:%S"),
        "date": now.strftime("%Y-%m-%d"),
        "weekday": "星期" + "一二三四五六日"[now.weekday()],
        "peer": "",
        "sms_text": "",
        "call_status": "",
        "state": "",
        "reason": "",
    }
    if isinstance(extra, dict):
        for k, val in extra.items():
            v[k] = "" if val is None else str(val)
    return v


def _post_json(url, payload, timeout=8):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read(3000).decode("utf-8", "replace")


def send_channel(channel, title, body, ctx, force_call=False):
    """发送到单个通道。返回 (ok, error, detail, latency_ms)。任何异常都转成可读日志。"""
    t0 = time.time()
    ctype = channel.get("type")
    cfg = channel.get("config") or {}
    try:
        if ctype == "bark":
            server = (cfg.get("server") or "https://api.day.app").strip().rstrip("/")
            if not re.match(r"^https?://", server, re.I):
                server = "https://" + server
            key = (cfg.get("key") or "").strip()
            if not key:
                return False, "未填写 Bark 设备 Key", "Bark 设备 Key 为空，未发送", 0
            url = server if server.endswith("/push") else server + "/push"
            payload = {"device_key": key, "title": title, "body": body}
            if cfg.get("group"):
                payload["group"] = cfg["group"]
            if cfg.get("sound"):
                payload["sound"] = cfg["sound"]
            level = cfg.get("level") or "active"
            if level:
                payload["level"] = level
            if force_call or cfg.get("call"):
                payload["call"] = "1"
            masked = dict(payload)
            masked["device_key"] = mask_secret(key)
            req_text = json.dumps(masked, ensure_ascii=False)
            try:
                status, text = _post_json(url, payload, timeout=8)
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read(1000).decode("utf-8", "replace")
                except Exception:
                    pass
                detail = (f"POST {url}\n请求体: {req_text}\nHTTP {exc.code}\n响应: {err_body[:500]}\n"
                          f"排查: 检查 Bark 服务地址是否正确、设备 Key 是否有效（Bark App 首页可复制推送 URL）")
                return False, f"Bark 返回 HTTP {exc.code}", detail, int((time.time() - t0) * 1000)
            except Exception as exc:
                detail = (f"POST {url}\n请求体: {req_text}\n异常: {exc!r}\n"
                          f"排查: NAS 到 Bark 服务器网络是否可达（可尝试更换 server，如 https://api.day.app）；"
                          f"若为 DNS/超时，请检查 NAS 的 DNS 与外网出口")
                return False, f"Bark 请求失败: {exc}", detail, int((time.time() - t0) * 1000)
            ms = int((time.time() - t0) * 1000)
            ok = 200 <= status < 300
            code_val = None
            try:
                j = json.loads(text)
                if isinstance(j, dict) and "code" in j:
                    code_val = j.get("code")
                    ok = (code_val == 200)
            except Exception:
                pass
            detail = f"POST {url}\n请求体: {req_text}\nHTTP {status} ({ms}ms)\n响应: {text[:600]}"
            if ok:
                return True, "", detail, ms
            return False, f"Bark 返回失败（code={code_val}）", detail, ms

        if ctype == "webhook":
            url = (cfg.get("url") or "").strip()
            if not re.match(r"^https?://", url, re.I):
                return False, "Webhook 地址必须以 http:// 或 https:// 开头", "Webhook 地址为空或不合法，未发送", 0
            method = (cfg.get("method") or "POST").upper()
            if method not in ("GET", "POST", "PUT"):
                method = "POST"
            headers = {}
            raw_h = (cfg.get("headers") or "").strip()
            if raw_h:
                try:
                    parsed = json.loads(raw_h)
                except Exception as exc:
                    return False, f"自定义 Headers 不是合法 JSON: {exc}", f"Headers 内容: {raw_h[:500]}", 0
                if not isinstance(parsed, dict):
                    return False, "自定义 Headers 必须是 JSON 对象（键值对）", f"Headers 内容: {raw_h[:500]}", 0
                headers = {str(k): str(v) for k, v in parsed.items()}
            body_tpl = cfg.get("body") or DEFAULT_WEBHOOK_BODY
            body_text = render_template(body_tpl, ctx)
            data = None
            if method != "GET":
                data = body_text.encode("utf-8")
                if not any(k.lower() == "content-type" for k in headers):
                    headers["Content-Type"] = "application/json; charset=utf-8"
            try:
                req = urllib.request.Request(url, data=data, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=8) as resp:
                    status = resp.status
                    text = resp.read(1500).decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read(1000).decode("utf-8", "replace")
                except Exception:
                    pass
                ms = int((time.time() - t0) * 1000)
                detail = (f"{method} {url}\n请求体: {body_text[:500]}\nHTTP {exc.code} ({ms}ms)\n响应: {err_body[:500]}\n"
                          f"排查: 检查 URL / 方法 / Headers（鉴权字段）/ 请求体是否符合接收端要求")
                return False, f"Webhook 返回 HTTP {exc.code}", detail, ms
            except Exception as exc:
                ms = int((time.time() - t0) * 1000)
                detail = (f"{method} {url}\n请求体: {body_text[:500]}\n异常: {exc!r}\n"
                          f"排查: NAS 能否访问该地址（内网地址请确认容器为 host 网络模式）；DNS / 端口 / TLS 证书是否正常")
                return False, f"Webhook 请求失败: {exc}", detail, ms
            ms = int((time.time() - t0) * 1000)
            ok = 200 <= status < 300
            detail = f"{method} {url}\n请求体: {body_text[:500]}\nHTTP {status} ({ms}ms)\n响应: {text[:500]}"
            if ok:
                return True, "", detail, ms
            return False, f"Webhook 返回 HTTP {status}", detail, ms

        return False, f"未知通道类型: {ctype!r}", f"通道 type={ctype!r} 不受支持（仅支持 bark / webhook）", 0
    except Exception as exc:
        return False, f"发送异常: {exc}", f"未预期异常:\n{traceback.format_exc()}", int((time.time() - t0) * 1000)


def log_notify(event, device, channel, title, body, ok, error, detail, latency_ms):
    try:
        cname = ""
        if isinstance(channel, dict):
            cname = f"{channel.get('name', '')}（{channel.get('type', '')}）"
        conn = db_connect()
        try:
            conn.execute(
                "INSERT INTO notify_log(ts, event, device, channel, title, body, ok, error, detail, latency_ms) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    int(time.time()), event or "", device or "", cname, (title or "")[:300], (body or "")[:1000],
                    1 if ok else 0, (error or "")[:500], (detail or "")[:8000], int(latency_ms or 0),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print(f"[core] log_notify failed: {exc!r}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# Web App 通知（Web Push：iPhone 主屏幕 Web App / 浏览器系统通知）
# --------------------------------------------------------------------------
WEBPUSH_MAX_SUBS = 20
# 3.19：Apple 拒绝 mailto:...@localhost 的 VAPID sub（403 BadJwtToken），默认改为可接受格式；
# 环境变量 VAPID_SUBJECT 可覆盖（若填了 localhost 等不合规值，发送时仍会自动回退到默认值）
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT") or webpush.DEFAULT_VAPID_SUBJECT


def _clean_webpush_sub(raw):
    """校验并规范化一条 PushSubscription：endpoint 必须 https，p256dh 为 65 字节 P-256 点，auth 16 字节。"""
    if not isinstance(raw, dict):
        return None
    endpoint = str(raw.get("endpoint") or "").strip()
    keys = raw.get("keys") if isinstance(raw.get("keys"), dict) else {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not endpoint.startswith("https://") or len(endpoint) > 2048 or len(endpoint) < 16:
        return None
    try:
        pub = webpush.b64url_decode(p256dh)
        sec = webpush.b64url_decode(auth)
        if len(pub) != 65 or len(sec) != 16:
            return None
        webpush.decode_point(pub)
    except Exception:
        return None
    sub_id = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:12]
    return {
        "id": sub_id,
        "endpoint": endpoint,
        "keys": {"p256dh": p256dh, "auth": auth},
        "ua": str(raw.get("ua") or "")[:200],
        "ts": int(raw.get("ts") or time.time()),
    }


def get_webpush_config():
    raw = get_setting("webpush", None)
    out = {"enabled": False, "subs": []}
    if not isinstance(raw, dict):
        return out
    out["enabled"] = bool(raw.get("enabled"))
    seen = set()
    for item in (raw.get("subs") or [])[:WEBPUSH_MAX_SUBS]:
        sub = _clean_webpush_sub(item)
        if sub and sub["endpoint"] not in seen:
            seen.add(sub["endpoint"])
            out["subs"].append(sub)
    return out


def _save_webpush_config(cfg):
    set_setting("webpush", {
        "enabled": bool(cfg.get("enabled")),
        "subs": [
            {"id": s["id"], "endpoint": s["endpoint"], "keys": s["keys"], "ua": s.get("ua", ""), "ts": s.get("ts", 0)}
            for s in (cfg.get("subs") or [])[:WEBPUSH_MAX_SUBS]
        ],
    })


def get_or_create_vapid_keys():
    """返回 Web Push VAPID 密钥（首次调用生成并持久化到 settings，重启/重建容器沿用同一对密钥）。"""
    raw = get_setting("webpush_vapid", None)
    if isinstance(raw, dict):
        try:
            priv = int(str(raw.get("private") or ""), 16)
            pub = str(raw.get("public") or "")
            pub_bytes = webpush.b64url_decode(pub)
            if 0 < priv < webpush.P256_N and len(pub_bytes) == 65 and webpush._on_curve(webpush.decode_point(pub_bytes)):
                return {"private": priv, "public": pub}
        except Exception:
            pass
    priv, pub_bytes = webpush.generate_keypair()
    pub = webpush.b64url_encode(pub_bytes)
    set_setting("webpush_vapid", {"private": format(priv, "064x"), "public": pub, "created": int(time.time())})
    return {"private": priv, "public": pub}


def set_webpush_enabled(enabled):
    cfg = get_webpush_config()
    cfg["enabled"] = bool(enabled)
    _save_webpush_config(cfg)
    return cfg


def add_webpush_subscription(raw_sub, ua=""):
    data = dict(raw_sub) if isinstance(raw_sub, dict) else {}
    if ua:
        data["ua"] = ua
    sub = _clean_webpush_sub(data)
    if not sub:
        raise ApiError(400, "推送订阅信息不完整或格式不正确（需 endpoint + keys.p256dh + keys.auth）")
    cfg = get_webpush_config()
    cfg["subs"] = [s for s in cfg["subs"] if s["endpoint"] != sub["endpoint"]]
    cfg["subs"].insert(0, sub)
    cfg["subs"] = cfg["subs"][:WEBPUSH_MAX_SUBS]
    _save_webpush_config(cfg)
    return sub


def remove_webpush_subscription(endpoint=None, sub_id=None):
    cfg = get_webpush_config()
    before = len(cfg["subs"])
    if endpoint:
        cfg["subs"] = [s for s in cfg["subs"] if s["endpoint"] != endpoint]
    elif sub_id:
        cfg["subs"] = [s for s in cfg["subs"] if s["id"] != sub_id]
    if len(cfg["subs"]) != before:
        _save_webpush_config(cfg)
    return before - len(cfg["subs"])


def webpush_public_info():
    keys = get_or_create_vapid_keys()
    cfg = get_webpush_config()
    return {
        "enabled": cfg["enabled"],
        "subscriptions": len(cfg["subs"]),
        "vapid_public_key": keys["public"],
    }


def send_webpush(title, body, event="", device="", urgency="normal", ttl=86400):
    """向全部已订阅设备发送一条系统通知。返回 (ok, error, detail, latency_ms, sent, total)。"""
    t0 = time.time()
    cfg = get_webpush_config()
    subs = cfg["subs"]
    if not subs:
        return False, "还没有已订阅的设备", "没有订阅记录：请先在仪表盘「通知设置 → Web App 通知」打开开关并允许通知", 0, 0, 0
    keys = get_or_create_vapid_keys()
    payload = {
        "title": title or "SimGo 通知",
        "body": body or "",
        "icon": "/static/icon-192.png",
        "badge": "/static/icon-192.png",
        "tag": "simgo-%s-%d" % (event or "msg", int(time.time() * 1000)),
        "data": {"url": "/", "event": event or "", "device": device or ""},
    }
    sent, dead, details, errors = 0, [], [], []
    for sub in subs:
        label = (sub.get("ua") or sub["id"])[:48]
        try:
            status, text = webpush.send_push(
                sub["endpoint"], sub["keys"]["p256dh"], sub["keys"]["auth"], payload,
                keys["private"], keys["public"], subject=VAPID_SUBJECT, urgency=urgency, ttl=ttl,
            )
        except Exception as exc:
            errors.append("%s: 网络异常 %s" % (label, exc))
            details.append("[%s] POST 失败: %r" % (label, exc))
            continue
        ok = 200 <= int(status) < 300
        hint = ""
        if not ok and int(status) == 403 and "BadJwtToken" in (text or ""):
            hint = "（Apple 拒绝 VAPID JWT：VAPID_SUBJECT 不能是 localhost，且 NAS 系统时间需准确）"
        details.append("[%s] HTTP %s %s%s" % (label, status, (text or "")[:240], hint))
        if ok:
            sent += 1
        else:
            errors.append("%s: HTTP %s %s%s" % (label, status, (text or "")[:120], hint))
            if webpush.is_gone_status(status):
                dead.append(sub["endpoint"])
    if dead:
        cfg2 = get_webpush_config()
        cfg2["subs"] = [s for s in cfg2["subs"] if s["endpoint"] not in dead]
        _save_webpush_config(cfg2)
    ms = int((time.time() - t0) * 1000)
    ok = sent > 0
    err = "" if ok else ("；".join(errors)[:400] or "发送失败")
    return ok, err, "\n".join(details)[:4000], ms, sent, len(subs)


def test_webpush():
    title = "SimGo 测试通知"
    body = "这是一条来自 SimGo 的 Web App 测试通知，收到即表示系统通知已配置成功。"
    ok, err, detail, ms, sent, total = send_webpush(title, body, event="test", urgency="normal")
    log_notify("test", "", {"name": "Web App 通知", "type": "webpush"}, title, body, ok, err, detail, ms)
    if ok:
        msg = "测试通知已发送（%d/%d 台设备），收到即表示配置正确" % (sent, total)
    else:
        msg = "测试失败：%s" % err
    return {"ok": ok, "message": msg, "detail": detail, "latency_ms": ms, "sent": sent, "total": total}


def dispatch_event(event, device="", extra=None):
    """按规则把事件发送到对应通道（含 Web App 通知）；返回成功发送的通道数。不会抛异常。"""
    try:
        cfg = get_notify_config()
        rule = None
        sim_cfg = cfg["sim_rules"].get(device or "")
        if sim_cfg and sim_cfg.get("custom"):
            if not sim_cfg.get("master", True):
                return 0
            rule = (sim_cfg.get("rules") or {}).get(event) or cfg["default_rules"].get(event)
        else:
            rule = cfg["default_rules"].get(event)
        if not rule or not rule.get("enabled"):
            return 0
        wanted = set(rule.get("channels") or [])
        channels = [c for c in cfg["channels"] if c["id"] in wanted and c.get("enabled", True)]
        wp_cfg = get_webpush_config()
        wp_on = bool(wp_cfg.get("enabled") and wp_cfg.get("subs"))
        if not channels and not wp_on:
            return 0
        ctx = build_vars(event, device or "", extra or {})
        title = render_template(rule.get("title") or "", ctx)
        body = render_template(rule.get("body") or "", ctx)
        ctx["title"] = title
        ctx["body"] = body
        sent = 0
        for ch in channels:
            ok, err, detail, ms = send_channel(ch, title, body, ctx, force_call=bool(rule.get("bark_call")))
            log_notify(event, device, ch, title, body, ok, err, detail, ms)
            if ok:
                sent += 1
        if wp_on:
            # 来电响铃用 high 紧急度 + 短 TTL，减少 iPhone 延迟送达；其它事件普通优先级
            if event == "call_ringing":
                urgency, ttl = "high", 300
            else:
                urgency, ttl = "normal", 86400
            ok, err, detail, ms, _n, _total = send_webpush(
                title, body, event=event, device=device or "", urgency=urgency, ttl=ttl
            )
            log_notify(event, device, {"name": "Web App 通知", "type": "webpush"}, title, body, ok, err, detail, ms)
            if ok:
                sent += 1
        return sent
    except Exception as exc:
        print(f"[notify] dispatch_event({event}) failed: {exc!r}\n{traceback.format_exc()}", file=sys.stderr, flush=True)
        return 0


def test_channel(channel):
    title = "SimGo 测试推送"
    body = "这是一条来自 SimGo 的测试消息，收到即表示推送通道配置正确。"
    ctx = build_vars("test", "", SAMPLE_EXTRA.get("test"))
    ctx["title"] = title
    ctx["body"] = body
    ok, err, detail, ms = send_channel(channel, title, body, ctx, force_call=False)
    log_notify("test", "", channel, title, body, ok, err, detail, ms)
    return {"ok": ok, "message": "测试推送已发送，收到即表示推送通道配置正确" if ok else f"测试失败：{err}", "detail": detail, "latency_ms": ms}


def preview_template(event, device, title, body, bark_call=None):
    ev = EVENT_MAP.get(event) or EVENT_MAP["sms_in"]
    sample = dict(SAMPLE_EXTRA.get(event) or SAMPLE_EXTRA.get("test"))
    ctx = build_vars(event, device or "", sample)
    rendered_title = render_template(title or "", ctx)
    rendered_body = render_template(body or "", ctx)
    return {
        "ok": True,
        "title": rendered_title,
        "body": rendered_body,
        "vars": ctx,
    }


def get_notify_log(limit=50):
    limit = max(1, min(int(limit or 50), 200))
    conn = db_connect()
    try:
        rows = conn.execute("SELECT * FROM notify_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return [
        {
            "id": r["id"],
            "ts": r["ts"],
            "event": r["event"],
            "event_cn": EVENT_MAP.get(r["event"], {}).get("cn") or LEGACY_EVENT_CN.get(r["event"]) or ("测试推送" if r["event"] == "test" else r["event"]),
            "device": r["device"],
            "channel": r["channel"],
            "title": r["title"],
            "body": r["body"],
            "ok": bool(r["ok"]),
            "error": r["error"],
            "detail": r["detail"],
            "latency_ms": r["latency_ms"],
        }
        for r in rows
    ]
