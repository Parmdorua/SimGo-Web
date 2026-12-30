#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SimGo Web 控制台后端（仅依赖 Python 标准库）。

SimGo 3.0：多卡 + 通知中心 + 操作日志 + 四标签前端。
  - /api/status            每张卡完整状态（运营商/信号/型号/固件/IMEI/IMSI/在线时长/未读未接计数/最近记录）
  - /api/calls*            通话记录（SQLite，来自 CDR 同步；支持筛选、删除、录音删除、未接已读）
  - /api/sms*              短信会话/消息/发送（可指定发送卡）/已读
  - /api/sim/power|data    开关机（停用/启用）与数据流量开关，返回逐步操作的详细日志
  - /api/notify/*          通知通道（Bark / Webhook）、全局与每卡模板、测试、预览、记录
  - /api/webrtc/config     网页电话 SIP 配置（密码运行时派生，不落盘）
  - /ws                    网页电话 WebSocket 反向代理（→ Asterisk http.conf 的 127.0.0.1:52061/ws）
  - /api/oplog             操作日志
"""

import base64
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import select
import socket
import ssl
import sys
import threading
import time
import traceback
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import core
from core import ApiError, asterisk_cli

# --------------------------------------------------------------------------
# 配置（全部来自环境变量，由 .env 传入；不含任何硬编码密钥）
# --------------------------------------------------------------------------
WEB_USER = os.environ.get("WEB_USER") or "admin"
WEB_PASSWORD = os.environ.get("WEB_PASSWORD") or ""
WEB_PORT = int(os.environ.get("WEB_PORT") or "8088")
WEB_HTTPS_PORT = int(os.environ.get("WEB_HTTPS_PORT") or "8443")
CERT_DIR = Path(os.environ.get("SIMGO_CERT_DIR") or "/etc/asterisk/certs")
STATIC_DIR = Path(__file__).resolve().parent / "static"
WS_BACKEND_HOST = os.environ.get("WS_BACKEND_HOST") or "127.0.0.1"
WS_BACKEND_PORT = int(os.environ.get("WS_BACKEND_PORT") or "52061")
PJSIP_EXTEN = os.environ.get("PJSIP_EXTEN") or ""
PJSIP_WEB_EXTEN = (PJSIP_EXTEN + "-web") if PJSIP_EXTEN else ""
_PJSIP_SECRET_RAW = os.environ.get("PJSIP_SECRET") or ""
# 网页 WebRTC 分机的 SIP 密码：由 PJSIP_SECRET 单向派生（与 start.sh 的 sha256 算法一致）
WEB_SIP_SECRET = (
    hashlib.sha256((_PJSIP_SECRET_RAW + ":webrtc").encode("utf-8")).hexdigest()[:32]
    if _PJSIP_SECRET_RAW else ""
)
DEFAULT_DEVICE = os.environ.get("QUECTEL_DEVICE") or "quectel0"
APP_VERSION = "4.4"
DISCOVERY_LOG = core.BASE_DIR / "discovery.log"

# 登录会话（页内登录页 + 签名 Cookie；同时兼容 API 脚本使用的 HTTP Basic）
SESSION_COOKIE = "simgo_session"
SESSION_TTL = 30 * 86400
_SESSION_SECRET_CACHE = {"key": None}

# 登录失败限速：同一来源 IP 在 10 分钟内连续失败 5 次后锁定 30s，继续失败翻倍，最长 300s
LOGIN_FAIL_LOCK = threading.Lock()
LOGIN_FAILS = {}
LOGIN_WINDOW = 600
LOGIN_FREE_FAILS = 5
LOGIN_BASE_LOCK = 30
LOGIN_MAX_LOCK = 300

AUDIO_TYPES = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "flac": "audio/flac",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
}

# 运营商代码/英文名 → 中文名
PROVIDER_CN = {
    "CHN-CT": "中国电信", "CHINA TELECOM": "中国电信", "CHINATELECOM": "中国电信", "CTCC": "中国电信", "CT": "中国电信",
    "CHN-UNICOM": "中国联通", "CHINA UNICOM": "中国联通", "UNICOM": "中国联通", "CUCC": "中国联通", "CHN-CU": "中国联通",
    "CHN-CMCC": "中国移动", "CHINA MOBILE": "中国移动", "CMCC": "中国移动", "CHINAMOBILE": "中国移动",
    "CHN-BV": "中国广电", "CBN": "中国广电", "CHINA BROADNET": "中国广电",
    "46011": "中国电信", "46001": "中国联通", "46006": "中国联通",
    "46000": "中国移动", "46002": "中国移动", "46004": "中国移动", "46007": "中国移动", "46008": "中国移动",
    "46015": "中国广电",
}

# 模组状态（chan_quectel 的 pvt_str_state_ex 首词）→ 中文
STATE_CN = {
    "Stopped": "已停用",
    "Not connected": "未连接",
    "Not initialized": "未初始化",
    "GSM not registered": "未注册网络",
    "Ready": "就绪（待机）",
    "Free": "就绪（待机）",
    "Active": "通话中",
    "Ring": "来电振铃",
    "Waiting": "等待中",
    "Dialing": "拨号中",
    "Unknown": "未知",
}
ONLINE_STATES = {"Ready", "Free", "Active", "Ring", "Waiting", "Dialing"}
STATE_BASES = [
    "Stopped", "Not connected", "Not initialized", "GSM not registered",
    "Ready", "Free", "Active", "Ring", "Waiting", "Dialing", "Unknown",
]

# 手动开关机后的一小段时间内不再推送模组状态变化（modem_status 由 power 事件覆盖）
MANUAL_POWER_TS = {}

STATUS_CACHE_LOCK = threading.Lock()
STATUS_CACHE = {"ts": 0.0, "data": None}

SIGNAL_PROBE_LOCK = threading.Lock()
SIGNAL_PROBE = {}  # device -> (ts, rssi)：AT+CSQ 定时采样缓存
SIGNAL_BACKOFF = {}  # device -> 退避截止时间戳：采样失败（含超时/无效值）后静默一段时间
SIGNAL_REFRESH_SEC = 30  # 在线卡信号刷新周期（秒）
SIGNAL_BACKOFF_SEC = 120  # 采样失败后的静默退避（秒），避免模组繁忙时连续发 AT 触发驱动重连
# 仅空闲在线状态才做后台 AT 采样；通话中/振铃/等待/拨号中 AT 队列繁忙，此时注入用户 AT 容易排队超时，
# chan_quectel 会把用户 AT 超时当成通道故障并断开重连，导致号卡短暂离线。
SAMPLING_STATES = {"Ready", "Free"}
# 后端所有通过 `quectel at` 注入的用户 AT 命令串行执行（信号采样 / 流量采样 / 开关机 / 状态补采互不并发）
AT_LOCK = threading.Lock()


def invalidate_status_cache():
    with STATUS_CACHE_LOCK:
        STATUS_CACHE["ts"] = 0.0
        STATUS_CACHE["data"] = None


def _clear_signal_state(device):
    """清除某设备的信号采样缓存与失败退避（停用/离线/未注册时）。"""
    with SIGNAL_PROBE_LOCK:
        SIGNAL_PROBE.pop(device, None)
        SIGNAL_BACKOFF.pop(device, None)


def _probe_csq(device, force=False, urgent=False, timeout_ms=2000):
    """直接发 AT+CSQ 采样信号强度（返回 1~31 的有效 RSSI，失败返回 0）。

    chan_quectel 只在驱动初始化时查一次 AT+CSQ（之后仅靠 ^RSSI/+CSQ URC 更新，EC20 基本不上报），
    因此驱动通道里的 RSSI 不会随时间变化（重启驱动时初始化早于注册还会一直停在 99）。
    这里由 signal_worker 每 30 秒对空闲在线卡发一次 AT+CSQ，状态接口优先用采样值；
    有效结果缓存 30 秒，无效结果 10 秒后重试。
    失败（超时或无效值）后该设备进入 SIGNAL_BACKOFF_SEC 静默期，期间不再采样（urgent=True 除外），
    避免模组繁忙时连续发用户 AT 超时、被驱动当成通道故障而断开重连。"""
    now = time.time()
    if not force:
        with SIGNAL_PROBE_LOCK:
            ent = SIGNAL_PROBE.get(device)
        if ent:
            age = now - ent[0]
            if ent[1] and age < SIGNAL_REFRESH_SEC:
                return ent[1]
            if not ent[1] and age < 10:
                return 0
    with SIGNAL_PROBE_LOCK:
        until = SIGNAL_BACKOFF.get(device, 0.0)
        ent = SIGNAL_PROBE.get(device)
    if not urgent and until > now:
        return ent[1] if ent else 0
    rssi = 0
    try:
        resp, _ok, _to = _at_quick(device, "AT+CSQ", timeout_ms)
        m = re.search(r"\+CSQ:\s*(\d+)", resp or "")
        if m:
            val = int(m.group(1))
            if 1 <= val <= 31:
                rssi = val
    except Exception:
        rssi = 0
    now2 = time.time()
    with SIGNAL_PROBE_LOCK:
        SIGNAL_PROBE[device] = (now2, rssi)
        if rssi:
            SIGNAL_BACKOFF.pop(device, None)
        else:
            SIGNAL_BACKOFF[device] = now2 + SIGNAL_BACKOFF_SEC
    return rssi


# --------------------------------------------------------------------------
# 设备状态解析
# --------------------------------------------------------------------------
DEVICE_WIDTHS = [12, 5, 10, 4, 4, 7, 14, 10, 17, 16, 16, 14]
DEVICE_KEYS = [
    "id", "group", "state", "rssi", "mode", "submode",
    "provider", "model", "firmware", "imei", "imsi", "number",
]


def parse_devices(text):
    """按 chan_quectel cli.c 的 FORMAT 固定列宽解析 `quectel show devices`。"""
    devices = []
    for raw in (text or "").splitlines():
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        if line[:12].strip() == "ID":
            continue
        if not line.startswith("quectel"):
            continue
        padded = line.ljust(sum(DEVICE_WIDTHS) + len(DEVICE_WIDTHS))
        cols = []
        pos = 0
        for width in DEVICE_WIDTHS:
            cols.append(padded[pos:pos + width].strip())
            pos += width + 1
        devices.append(dict(zip(DEVICE_KEYS, cols)))
    return devices


def parse_device_detail(text):
    """解析 `quectel show device state <id>` 的 "  Key : Value" 文本（字段不截断）。"""
    info = {}
    for raw in (text or "").splitlines():
        m = re.match(r"^\s{2,}([A-Za-z][A-Za-z0-9 /]*?)\s*:\s*(.*?)\s*$", raw.rstrip("\r\n"))
        if not m:
            continue
        key = re.sub(r"\s+", " ", m.group(1).strip().lower())
        if key and key not in info:
            info[key] = m.group(2).strip()
    return info


def provider_cn(name):
    raw = (name or "").strip().strip('"').strip()
    if not raw or raw.upper() in ("NONE", "UNKNOWN", "(NULL)"):
        return ""
    key = re.sub(r"\s+", " ", raw.upper()).strip()
    if key in PROVIDER_CN:
        return PROVIDER_CN[key]
    compact = re.sub(r"[\s\-_]", "", key)
    for code, label in PROVIDER_CN.items():
        if re.sub(r"[\s\-_]", "", code) == compact:
            return label
    if "TELECOM" in key:
        return "中国电信"
    if "UNICOM" in key:
        return "中国联通"
    if "MOBILE" in key or "CMCC" in key:
        return "中国移动"
    if "BROADNET" in key or "CBN" in key:
        return "中国广电"
    return ""


def derive_full_model(model, firmware):
    """AT+CGMM 对 EC20 系列只回系列名（EC20F），完整产品编码在固件串前缀里：
    AT+CGMR 的 EC20CEFALGR08A01M4G → 完整型号 EC20CEFALG（R08A01M4G 是版本号）。"""
    model = (model or "").strip().strip('"')
    fw = (firmware or "").strip().strip('"')
    if not fw:
        return ""
    fw = re.sub(r"^\s*(?:Revision|Version)\s*[:：]\s*", "", fw, flags=re.I)
    m = re.match(r"^([A-Za-z][A-Za-z0-9-]{3,}?)R\d{2}[A-Z0-9]", fw)
    if not m:
        return ""
    full = m.group(1)
    if model:
        root = re.match(r"([A-Za-z]+\d+)", model)
        if root and not full.upper().startswith(root.group(1).upper()):
            return ""
        if len(full) <= len(model) or full.upper() == model.upper():
            return ""
    return full


def _detail_val(detail, key):
    val = (detail.get(key) or "").strip().strip('"').strip()
    if not val or val.upper() in ("UNKNOWN", "(NULL)", "NONE"):
        return ""
    return val


def _state_base(raw):
    raw = (raw or "").strip()
    for b in STATE_BASES:
        if raw.startswith(b):
            return b
    for b in STATE_BASES:
        if b in raw:
            return b
    return raw or "Unknown"


def https_available():
    try:
        return (CERT_DIR / "asterisk.pem").is_file() and (CERT_DIR / "asterisk.key").is_file()
    except OSError:
        return False


def parse_sip_contacts():
    """解析 `pjsip show contacts`，统计软电话 / 网页电话分机当前在线终端数。

    注意：AOR 未配置 qualify_frequency 时，注册成功但未做 OPTIONS 探测的 contact
    状态是 NonQual（Asterisk 仍视为可用、可拨通），必须和 Avail 一样算在线，
    否则会把已注册分机误判为离线。Unavail / Unknown 不算在线。
    """
    sip = {"ext": PJSIP_EXTEN, "online": False, "count": 0}
    web = {"ext": PJSIP_WEB_EXTEN, "online": False, "count": 0}
    if not PJSIP_EXTEN:
        return sip, web
    try:
        text = asterisk_cli("pjsip show contacts", timeout=4)
    except Exception:
        return sip, web
    online_re = re.compile(r"\b(?:Avail|NonQual)\b")
    sip_re = re.compile(r"(?<![\w-])" + re.escape(PJSIP_EXTEN) + r"(?![\w-])")
    web_re = re.compile(r"(?<![\w-])" + re.escape(PJSIP_WEB_EXTEN) + r"(?![\w-])") if PJSIP_WEB_EXTEN else None
    for line in text.splitlines():
        if not online_re.search(line):
            continue
        if web_re and web_re.search(line):
            web["count"] += 1
        elif sip_re.search(line):
            sip["count"] += 1
    sip["online"] = sip["count"] > 0
    web["online"] = web["count"] > 0
    return sip, web


def _collect_sim(row, power_map, data_map, runtime):
    device = row.get("id") or ""
    info = dict(row)
    try:
        detail = parse_device_detail(asterisk_cli(f"quectel show device state {device}", timeout=4))
    except Exception:
        detail = {}
    for key, field in (
        ("model", "model"),
        ("firmware", "firmware"),
        ("imei", "imei"),
        ("imsi", "imsi"),
        ("provider name", "provider"),
        ("subscriber number", "number"),
        ("manufacturer", "manufacturer"),
        ("mode", "mode"),
        ("submode", "submode"),
    ):
        val = _detail_val(detail, key)
        if val:
            info[field] = val

    raw_state = _detail_val(detail, "state") or info.get("state") or ""
    state = _state_base(raw_state)
    online = state in ONLINE_STATES and state != "Stopped"

    # 信号强度：驱动通道的 RSSI 只在初始化/URC 时更新，不会随时间变化；
    # 在线卡优先用 AT+CSQ 采样值（每 30 秒刷新一次，见 signal_worker），采样失败或无采样时
    # 回退驱动通道的值；0/99 等无效值一律归零显示“—”，不再原样显示 99。
    rssi_val = 0
    raw_rssi = (detail.get("rssi") or info.get("rssi") or "").strip()
    m2 = re.match(r"^\s*(\d+)", raw_rssi)
    if m2:
        try:
            rssi_val = int(m2.group(1))
        except ValueError:
            rssi_val = 0
    if not (1 <= rssi_val <= 31):
        rssi_val = 0
    if online:
        probed = _probe_csq(device)
        if probed:
            rssi_val = probed
    rssi_dbm = (-113 + 2 * rssi_val) if rssi_val else None

    # 身份信息：停用驱动后 chan_quectel 会清空型号/固件/IMEI/IMSI/号码、运营商变 NONE，
    # 但模组仍插在 USB 口上，这些信息并没有变 → 用 sim_cache 里最近一次成功识别的结果回填。
    live_number = (info.get("number") or "").strip()
    if live_number.lower() in ("unknown", "(null)", "none"):
        live_number = ""
    live_provider = (info.get("provider") or "").strip()
    if live_provider.upper() in ("NONE", "UNKNOWN", "(NULL)"):
        live_provider = ""
    live_provider_cn = provider_cn(live_provider)
    live_reported = (info.get("model") or "").strip()
    live_firmware = (info.get("firmware") or "").strip()
    live_imei = (info.get("imei") or "").strip()
    live_imsi = (info.get("imsi") or "").strip()
    live_mfr = (info.get("manufacturer") or "").strip()
    live_full_model = derive_full_model(live_reported, live_firmware) or live_reported

    cache = core.get_sim_cache(device)
    number = live_number or (cache.get("number") or "")
    provider = live_provider or (cache.get("provider") or "")
    p_cn = live_provider_cn or (cache.get("provider_cn") or "")
    reported_model = live_reported or (cache.get("model_reported") or "")
    firmware = live_firmware or (cache.get("firmware") or "")
    model = live_full_model or (cache.get("model") or "") or reported_model
    imei = live_imei or (cache.get("imei") or "")
    imsi = live_imsi or (cache.get("imsi") or "")
    manufacturer = live_mfr or (cache.get("manufacturer") or "")
    signal_text = f"{rssi_dbm} dBm" if rssi_dbm is not None else ""

    alias = core.get_sim_alias(device)
    try:
        core.update_sim_cache(device, {
            "number": live_number,
            "provider": live_provider,
            "provider_cn": live_provider_cn,
            "model": live_full_model,
            "model_reported": live_reported,
            "firmware": live_firmware,
            "manufacturer": live_mfr,
            "imei": live_imei,
            "imsi": live_imsi,
            "signal": signal_text,
        })
    except Exception:
        pass

    counters = core.sim_counters(device)
    latest = core.sim_latest(device)
    try:
        recent = core.sim_recent(device)
    except Exception:
        recent = {"missed": None, "sms": None}
    try:
        traffic = core.traffic_summary(device)
    except Exception:
        traffic = {"available": False}
    rec = runtime.get(device) if isinstance(runtime.get(device), dict) else {}
    online_since = rec.get("online_since") or 0 if online else 0
    power = power_map.get(device, "on")
    data_state = data_map.get(device) if device in data_map else None

    return {
        "device": device,
        "alias": alias,
        "name": alias or number or device,
        "number": number,
        "provider": provider,
        "provider_cn": p_cn,
        "state": state,
        "state_raw": raw_state,
        "state_cn": STATE_CN.get(state, state),
        "online": online,
        "stopped": state == "Stopped",
        "enabled": power != "off",
        "data_enabled": data_state,
        "rssi": rssi_val,
        "rssi_dbm": rssi_dbm,
        "signal": signal_text,
        "mode": info.get("mode") or "",
        "submode": info.get("submode") or "",
        "model": model,
        "model_reported": reported_model,
        "firmware": firmware,
        "manufacturer": manufacturer,
        "imei": imei,
        "imsi": imsi,
        "online_since": online_since,
        "unread": counters["unread"],
        "missed": counters["missed"],
        "latest": latest,
        "recent": recent,
        "traffic": traffic,
    }


def _build_status():
    power_map = core.get_power_state()
    data_map = core.get_data_state()
    runtime = core.get_runtime()
    sims = []
    try:
        rows = parse_devices(asterisk_cli("quectel show devices", timeout=4))
        if not rows and DEFAULT_DEVICE:
            # 驱动未加载/命令无输出时，至少把已知设备列出来（离线/已停用），避免前端空白
            rows = [{"id": DEFAULT_DEVICE, "state": "Unknown"}]
        for row in rows:
            try:
                sims.append(_collect_sim(row, power_map, data_map, runtime))
            except Exception as exc:
                print(f"[web] collect sim {row.get('id')} failed: {exc!r}", file=sys.stderr, flush=True)
    except Exception as exc:
        print(f"[web] status devices failed: {exc!r}", file=sys.stderr, flush=True)

    sip, web_sip = parse_sip_contacts()
    uptime = ""
    try:
        m = re.search(r"System uptime:\s*(.+)", asterisk_cli("core show uptime", timeout=4))
        if m:
            uptime = m.group(1).strip()
    except Exception:
        pass

    return {
        "ok": True,
        "asterisk_ok": bool(sims) or bool(uptime),
        "sims": sims,
        "sip": sip,
        "web_sip": web_sip,
        "uptime": uptime,
        "web_port": WEB_PORT,
        "web_https_port": WEB_HTTPS_PORT,
        "https_available": https_available(),
        "server_ts": int(time.time()),
        "version": APP_VERSION,
    }


def api_status():
    with STATUS_CACHE_LOCK:
        if STATUS_CACHE["data"] is not None and time.time() - STATUS_CACHE["ts"] < 1.2:
            return STATUS_CACHE["data"]
    data = _build_status()
    with STATUS_CACHE_LOCK:
        STATUS_CACHE["ts"] = time.time()
        STATUS_CACHE["data"] = data
    return data


def api_webrtc_config():
    enabled = bool(PJSIP_WEB_EXTEN and WEB_SIP_SECRET and (STATIC_DIR / "sip.min.js").is_file())
    return {
        "ok": True,
        "enabled": enabled,
        "username": PJSIP_WEB_EXTEN if enabled else "",
        "password": WEB_SIP_SECRET if enabled else "",
        "ws_path": "/ws",
        "https_port": WEB_HTTPS_PORT,
        "https_available": https_available(),
    }


# --------------------------------------------------------------------------
# 后台线程：CDR 同步 / 通知队列 / 模块监控
# --------------------------------------------------------------------------
NOTIFY_QUEUE = queue.Queue()


def enqueue_event(event, device="", extra=None):
    try:
        NOTIFY_QUEUE.put((event, device or "", extra or {}))
    except Exception:
        pass


def notify_worker():
    while True:
        event, device, extra = NOTIFY_QUEUE.get()
        try:
            core.dispatch_event(event, device, extra)
        except Exception:
            print("[web] notify worker failed:\n" + traceback.format_exc(), file=sys.stderr, flush=True)
        finally:
            NOTIFY_QUEUE.task_done()


def cdr_sync_worker():
    first = True
    while True:
        try:
            core.sync_calls(notify_missed=not first, dispatcher=enqueue_event)
            first = False
        except Exception:
            print("[web] cdr sync failed:\n" + traceback.format_exc(), file=sys.stderr, flush=True)
        time.sleep(3)


def monitor_worker():
    prev = {}
    mismatch = {}
    power_restored = False
    while True:
        try:
            if not power_restored:
                power_restored = True
                try:
                    for dev, st in core.get_power_state().items():
                        if st == "off" and core.DEVICE_RE.match(dev):
                            out = asterisk_cli(f"quectel stop now {dev}", timeout=8)
                            core.log_op(
                                dev, "restore_power", True, "容器启动恢复停用状态",
                                f"数据库记录该卡为停用，自动执行 quectel stop now {dev}\n返回:\n{out[:800]}",
                            )
                            invalidate_status_cache()
                except Exception:
                    traceback.print_exc()

            rows = parse_devices(asterisk_cli("quectel show devices", timeout=5))
            runtime = core.get_runtime()
            power = core.get_power_state()
            changed = False
            for row in rows:
                dev = row.get("id") or ""
                if not dev:
                    continue
                detail = parse_device_detail(asterisk_cli(f"quectel show device state {dev}", timeout=5))
                raw_state = _detail_val(detail, "state") or row.get("state") or ""
                state = _state_base(raw_state)
                online = state in ONLINE_STATES and state != "Stopped"

                rec = runtime.get(dev) if isinstance(runtime.get(dev), dict) else {}
                if online:
                    if not rec.get("online") or not rec.get("online_since"):
                        rec = {"online": True, "online_since": int(time.time())}
                        changed = True
                else:
                    if rec.get("online") or rec.get("online_since"):
                        rec = {"online": False, "online_since": 0}
                        changed = True
                runtime[dev] = rec

                if dev not in prev:
                    prev[dev] = online
                    mismatch[dev] = 0
                    continue
                if online != prev[dev]:
                    mismatch[dev] = mismatch.get(dev, 0) + 1
                    if mismatch[dev] >= 2:
                        old = prev[dev]
                        prev[dev] = online
                        mismatch[dev] = 0
                        manual_off = power.get(dev) == "off"
                        manual_recent = (time.time() - MANUAL_POWER_TS.get(dev, 0)) < 60
                        state_cn = STATE_CN.get(state, state)
                        if manual_off or manual_recent or state == "Stopped":
                            pass
                        elif online:
                            enqueue_event("modem_status", dev, {
                                "action": "恢复", "state": state_cn, "reason": "连续两次检测到模块恢复在线",
                            })
                        else:
                            enqueue_event("modem_status", dev, {
                                "action": "离线", "state": state_cn, "reason": "连续两次检测到模块不可用",
                            })
                else:
                    mismatch[dev] = 0

            if changed:
                core.set_setting("sim_runtime", runtime)
        except Exception:
            print("[web] monitor loop failed:\n" + traceback.format_exc(), file=sys.stderr, flush=True)
        time.sleep(8)


# --------------------------------------------------------------------------
# 开关机 / 数据流量操作（逐步日志，全部写入 op_log 并返回给页面）
# --------------------------------------------------------------------------
def _new_steps(device, title):
    return [
        f"操作: {title}",
        f"设备: {device}",
        f"时间: {datetime.now():%Y-%m-%d %H:%M:%S}",
    ]


def _finish_op(device, action, ok, title, steps, message):
    detail = "\n".join(steps)
    try:
        core.log_op(device, action, ok, title, detail)
    except Exception:
        pass
    invalidate_status_cache()
    return {"ok": ok, "message": message, "detail": detail, "device": device}


def _op_step(steps, title, command, timeout=8, note=None, shown=None, lock=None):
    steps.append("")
    steps.append(f">> {title}")
    if command:
        disp = shown if shown is not None else '"' + command + '"'
        steps.append(f"   命令: asterisk -rx {disp}")
    if note:
        steps.append(f"   说明: {note}")
    t0 = time.time()
    if command:
        if lock is not None:
            with lock:
                out = asterisk_cli(command, timeout=timeout)
        else:
            out = asterisk_cli(command, timeout=timeout)
    else:
        out = ""
    ms = int((time.time() - t0) * 1000)
    out_s = (out or "").strip()
    if out_s:
        lines = out_s.splitlines()
        if len(lines) > 30:
            lines = lines[:30] + [f"...（省略 {len(lines) - 30} 行）"]
        steps.append(f"   返回 ({ms}ms):")
        steps.extend("     " + l for l in lines)
    else:
        steps.append(f"   返回 ({ms}ms): (空 —— Asterisk 未响应、命令无输出或设备不存在)")
    return out or ""


def _read_device_state(steps, device, label):
    raw = _op_step(steps, label, f"quectel show device state {device}", 6)
    detail = parse_device_detail(raw)
    dstate = _detail_val(detail, "state") or ""
    state = _state_base(dstate) if dstate else "Unknown"
    steps.append(f"   解析: state={state!r}（原始 State: {dstate!r}）")
    return state, dstate, raw


def _quectel_state(device, timeout=5):
    """读取一次设备状态，返回 (基础状态, 原始 State 字符串)。"""
    raw = asterisk_cli(f"quectel show device state {device}", timeout=timeout)
    det = parse_device_detail(raw)
    ds = _detail_val(det, "state") or ""
    return (_state_base(ds) if ds else "Unknown"), ds


def _at_cfun(steps, device, mode):
    """发送 AT+CFUN=<mode> 并用 AT+CFUN? 复核。返回 True 表示确认已切到目标值。
    mode=4 飞行模式（关闭射频并注销网络），mode=1 正常全功能（恢复射频与注册）。"""
    labels = {4: "飞行模式（关闭射频并注销网络）", 1: "正常全功能（退出飞行模式、恢复网络注册）"}
    cmd = f"AT+CFUN={mode}"
    _, ok, _ = _at_raw(
        steps, device, cmd, f"发送 {cmd}（{labels.get(mode, str(mode))}）", 5000,
        note="关闭射频并注销网络" if mode == 4 else "恢复射频并重新注册网络",
    )
    if not ok:
        return False
    for attempt in range(1, 4):
        time.sleep(0.8)
        resp2, _, _ = _at_raw(
            steps, device, "AT+CFUN?", f"复核 CFUN 状态（AT+CFUN?，第 {attempt} 次）", 3000,
            note=f"期望返回 +CFUN: {mode}",
        )
        m = re.search(r"\+CFUN:\s*(\d+)", resp2 or "")
        if m:
            steps.append(f"   解析: CFUN={m.group(1)}（期望 {mode}）")
            if int(m.group(1)) == int(mode):
                return True
    return False


def api_sim_power(device, on):
    """启用（开机）/ 停用（关机）。
    统一语义：停用 = 先给模组发 AT+CFUN=4（飞行模式，真实注销网络），再停驱动释放串口/声卡；
    启用 = 启动驱动并释放飞行模式（AT+CFUN=1），等待重新注册网络。"""
    device = str(device or "").strip()
    on = bool(on)
    action = "power_on" if on else "power_off"
    title = f"{'启用（开机）' if on else '停用（关机）'} {device}"
    steps = _new_steps(device, title)

    if not core.DEVICE_RE.match(device):
        steps.append(f"\n错误: 设备名不合法: {device!r}（应形如 quectel0）")
        return _finish_op(device, action, False, title, steps, "设备名不合法")

    ver = _op_step(steps, "步骤 1 检查 Asterisk 是否运行", "core show version", 6)
    if not ver.strip():
        steps.append(
            "\n错误: Asterisk CLI 无响应。可能原因：\n"
            "  - 容器刚启动还没就绪（等 10 秒再试）\n"
            "  - Asterisk 已退出 / 正在重启，可执行 sudo docker logs --tail 60 simgo 查看\n"
            "  - 容器未运行，可执行 sudo docker ps 查看"
        )
        return _finish_op(device, action, False, title, steps, "Asterisk 未响应")

    ids = [d["id"] for d in parse_devices(asterisk_cli("quectel show devices", timeout=5))]
    steps.append("")
    steps.append(">> 步骤 2 校验设备是否存在")
    steps.append(f"   当前设备列表: {', '.join(ids) if ids else '(空)'}")
    if device not in ids:
        steps.append(
            f"\n错误: 设备 {device} 不在 quectel 设备列表中。可能原因：\n"
            "  - quectel.conf 里没有该设备的 [quectelN] 配置（检查 .env 的 AT_PORT / ALSA_DEV 与 docker-compose 的 devices 映射）\n"
            "  - 驱动未加载或初始化失败（查看 sudo docker logs --tail 80 simgo 中 quectel 相关日志）\n"
            "  - 设备已被 quectel remove 移除（容器重启可恢复）"
        )
        return _finish_op(device, action, False, title, steps, f"设备 {device} 不存在")

    state, dstate, _ = _read_device_state(steps, device, "步骤 3 读取当前状态")

    # ---------------- 启用（开机） ----------------
    if on:
        if state != "Stopped":
            # 驱动仍在运行：只可能是“只发了飞行模式、没停驱动”或外部操作，先查 CFUN 再决定
            steps.append("")
            steps.append(">> 步骤 4 检查模组是否处于飞行模式（AT+CFUN?）")
            resp, _, _ = _at_raw(steps, device, "AT+CFUN?", "查询当前 CFUN 状态", 3000,
                                 note="4 = 飞行模式；1 = 正常全功能")
            m = re.search(r"\+CFUN:\s*(\d+)", resp or "")
            cfun = int(m.group(1)) if m else None
            steps.append(f"   解析: CFUN={cfun if cfun is not None else '未知'}")
            if cfun != 4:
                steps.append(f"\n结论: 设备当前状态为 {state}（未停用），无需重复启用。")
                core.set_power_state(device, True)
                return _finish_op(device, action, True, title, steps, "设备已处于启用状态")
            steps.append("   说明: 模组处于飞行模式（CFUN=4），驱动仍在运行；发送 AT+CFUN=1 恢复网络。")
            steps.append("")
            steps.append(">> 步骤 5 退出飞行模式（AT+CFUN=1）")
            if not _at_cfun(steps, device, 1):
                steps.append("\n错误: 发送 AT+CFUN=1 后未能确认退出飞行模式（见上方原始返回）。")
                return _finish_op(device, action, False, title, steps, "退出飞行模式失败")
            steps.append("")
            steps.append(">> 步骤 6 等待模组重新注册网络")
            final_state, final_raw = state, dstate
            deadline = time.time() + 36
            while time.time() < deadline:
                time.sleep(2)
                final_state, final_raw = _quectel_state(device)
                steps.append(f"   [等待] State={final_raw or '(空)'}")
                if final_state in ONLINE_STATES:
                    break
            _op_step(steps, "步骤 7 复核最终状态", f"quectel show device state {device}", 6)
            core.set_power_state(device, True)
            MANUAL_POWER_TS[device] = time.time()
            state_cn = STATE_CN.get(final_state, final_state)
            enqueue_event("power", device, {"action": "开机", "state": state_cn, "reason": "在仪表盘手动启用"})
            msg = "已启用，设备在线" if final_state in ONLINE_STATES else f"已启用，当前状态：{state_cn}（注册网络可能还需要几秒，稍后刷新）"
            steps.append("\n结论: " + msg)
            return _finish_op(device, action, True, title, steps, msg)

        out = _op_step(steps, "步骤 4 发送启用命令（启动驱动并重新接管串口/声卡）", f"quectel start {device}", 8)
        low = out.lower()
        if "not found" in low or "usage" in low or "invalid" in low:
            steps.append("\n错误: 启用命令未被驱动接受（见上方返回）。可能：设备名不存在或驱动版本不支持该命令。")
            return _finish_op(device, action, False, title, steps, "启用命令未被接受")
        steps.append("   说明: 驱动的 discovery 线程按 quectel.conf 的 interval=15 秒轮询，启用可能需要等待 15~40 秒；下面每 2 秒复查一次。")
        deadline = time.time() + 44
        final_state, final_raw = state, dstate
        polls = 0
        while time.time() < deadline:
            time.sleep(2)
            polls += 1
            final_state, final_raw = _quectel_state(device)
            steps.append(f"   [等待 {polls * 2}s] State={final_raw or '(空)'}")
            if final_state != "Stopped" and "scheduled" not in (final_raw or "").lower():
                break
        if final_state == "Stopped":
            steps.append(
                "\n错误: 等待 44 秒后设备仍为 Stopped。可能原因：\n"
                "  - discovery 线程未运行或间隔更长\n"
                "  - 串口仍被占用（宿主机 ModemManager 等）\n"
                "  - 模组无响应\n"
                f"可尝试在 NAS 执行: sudo docker exec simgo asterisk -rx \"quectel restart now {device}\"，"
                "并查看 sudo docker logs --tail 80 simgo；请把本日志发给开发者诊断。"
            )
            return _finish_op(device, action, False, title, steps, "启用超时：设备仍处于停用状态")

        steps.append("")
        steps.append(">> 步骤 5 退出飞行模式（AT+CFUN=1）")
        if not _at_cfun(steps, device, 1):
            steps.append("   警告: AT+CFUN=1 未确认成功（驱动初始化时可能已把模组恢复到 CFUN=1）；继续观察是否完成注册。")
        steps.append("")
        steps.append(">> 步骤 6 等待模组重新注册网络")
        deadline = time.time() + 40
        while time.time() < deadline:
            time.sleep(2)
            final_state, final_raw = _quectel_state(device)
            steps.append(f"   [等待] State={final_raw or '(空)'}")
            if final_state in ONLINE_STATES:
                break
        _op_step(steps, "步骤 7 复核最终状态", f"quectel show device state {device}", 6)
        core.set_power_state(device, True)
        if final_state in ONLINE_STATES:
            # 驱动刚初始化时 AT+CSQ 可能早于注册而拿到 99，这里立即补采一次真实信号（urgent 忽略退避）
            _probe_csq(device, force=True, urgent=True)
        MANUAL_POWER_TS[device] = time.time()
        state_cn = STATE_CN.get(final_state, final_state)
        enqueue_event("power", device, {"action": "开机", "state": state_cn, "reason": "在仪表盘手动启用"})
        msg = "已启用，设备在线" if final_state in ONLINE_STATES else f"已启用，当前状态：{state_cn}（注册网络可能还需要几秒，稍后刷新）"
        steps.append("\n结论: " + msg)
        return _finish_op(device, action, True, title, steps, msg)

    # ---------------- 停用（关机） ----------------
    if state == "Stopped":
        steps.append("\n结论: 设备已经是停用状态，无需重复停用。")
        core.set_power_state(device, False)
        _clear_signal_state(device)
        return _finish_op(device, action, True, title, steps, "设备已是停用状态")

    steps.append("")
    steps.append(">> 步骤 4 发送飞行模式指令（AT+CFUN=4，让模组真正关机）")
    if not _at_cfun(steps, device, 4):
        steps.append(
            "\n错误: 未能让模组进入飞行模式（见上方原始返回），已中止停用、未停止驱动。\n"
            "  - 常见原因：模组正在通话/收发短信、AT 口繁忙或模组无响应\n"
            "  - 请稍后重试；若持续失败，可查看 sudo docker logs --tail 80 simgo 排查"
        )
        return _finish_op(device, action, False, title, steps, "发送飞行模式失败，未停用")

    out = _op_step(steps, "步骤 5 发送停用命令（停止驱动并释放串口/声卡）", f"quectel stop now {device}", 8)
    low = out.lower()
    if "not found" in low or "usage" in low or "invalid" in low:
        steps.append("\n错误: 停用命令未被驱动接受（见上方返回）。可能：设备名不存在或驱动版本不支持该命令。")
        return _finish_op(device, action, False, title, steps, "停用命令未被接受")
    steps.append("   说明: 驱动的 discovery 线程每 15 秒轮询一次；若设备正在通话/收发短信，会等任务结束后才停用。下面每 2 秒复查一次。")
    deadline = time.time() + 38
    final_state, final_raw = state, dstate
    polls = 0
    while time.time() < deadline:
        time.sleep(2)
        polls += 1
        final_state, final_raw = _quectel_state(device)
        steps.append(f"   [等待 {polls * 2}s] State={final_raw or '(空)'}")
        if final_state == "Stopped":
            break
    if final_state != "Stopped":
        steps.append(
            "\n错误: 等待 38 秒后设备仍未进入 Stopped。可能原因：\n"
            "  - 设备正在通话或执行短信任务，驱动等待任务结束后才停用（请挂断后重试）\n"
            "  - discovery 线程未处理该命令\n"
            f"可查看 sudo docker logs --tail 80 simgo | grep -i '{device}'；请把本日志发给开发者诊断。"
        )
        return _finish_op(device, action, False, title, steps,
                          f"停用未完成，当前状态：{STATE_CN.get(final_state, final_state)}")
    _op_step(steps, "步骤 6 复核最终状态", f"quectel show device state {device}", 6)
    core.set_power_state(device, False)
    _clear_signal_state(device)
    MANUAL_POWER_TS[device] = time.time()
    enqueue_event("power", device, {"action": "关机", "state": "已关机（飞行模式）", "reason": "在仪表盘手动停用"})
    steps.append(
        "\n结论: 设备已停用并进入飞行模式（模组已关闭射频、注销网络；驱动已停止，串口与声卡已释放；页面显示为已关机）。\n"
        "说明: 外部来电会听到关机/无法接通类提示；恢复请点「启用」，系统会自动启动驱动并发送 AT+CFUN=1。"
    )
    return _finish_op(device, action, True, title, steps, "已停用（飞行模式）")


def _at_cli_escape(cmd):
    """Asterisk CLI 的 parse_args() 会把双引号当作参数引号吞掉，只有 \\" 才会原样还原成 "。
    因此带引号的 AT 指令（如 AT+QCFG="usbnet"）必须转义后再交给 asterisk -rx。"""
    return str(cmd).replace("\\", "\\\\").replace('"', '\\"')


def _at_cli_line(device, cmd, timeout_ms):
    return f"quectel at {device} {_at_cli_escape(cmd)} {timeout_ms}"


def _at_cli_shown(line):
    """日志里展示可直接复制执行的 `asterisk -rx ...` 参数；含引号/反斜杠时用单引号包裹。"""
    if '"' in line or "\\" in line:
        return "'" + line.replace("'", "'\\''") + "'"
    return '"' + line + '"'


def _at_command(command, timeout_ms=3000):
    with AT_LOCK:
        return asterisk_cli(_at_cli_escape(f"quectel at {command} {timeout_ms}"),
                            timeout=int(timeout_ms / 1000) + 5)


def _at_response(out):
    """从 `quectel at` 输出中提取 "Response for AT command:" 之后的内容。"""
    resp = []
    capture = False
    for line in (out or "").splitlines():
        if "Response for AT command" in line:
            capture = True
            tail = line.split("Response for AT command:", 1)[1].strip()
            if tail:
                resp.append(tail)
            continue
        if capture:
            resp.append(line.rstrip())
    return "\n".join(resp).strip()


def _parse_qnetdevctl(resp):
    m = re.search(r"\+QNETDEVCTL:\s*([0-9,\s]+)", resp or "")
    if not m:
        return None
    nums = [int(x) for x in re.findall(r"\d+", m.group(1))]
    if not nums:
        return None
    out = {"raw": nums, "mode": nums[0], "cid": None, "urc": None, "status": None}
    if len(nums) >= 2:
        out["cid"] = nums[1]
    if len(nums) >= 3:
        out["urc"] = nums[2]
    if len(nums) >= 4:
        out["status"] = nums[3]
    return out


def _qnet_connected(info):
    if not info:
        return None
    if info.get("status") is not None:
        return info["status"] == 1
    return info.get("mode") in (1, 3)


# ---------- 数据开关：能力探测与多策略回退 ----------
# 不同 EC20 固件 / usbnet 模式下，AT+QNETDEVCTL 的支持情况不同：
#   - 有的固件支持查询 AT+QNETDEVCTL?，有的只支持设置 AT+QNETDEVCTL=<op>,<cid>,<urc>；
#   - RMNET/QMI 模式下数据由主机侧 quectel-CM 管理，模组侧 AT 开关可能无效；
#   - 老固件/特殊模式连 AT+QNETDEVCTL=? 都返回 ERROR。
# 因此这里先只读探测，再依次尝试多种写法，最后用 AT+CGACT? / AT+CGCONTRDP 复核，
# 整个探测与尝试过程都写进操作反馈日志，方便直接复制给开发者诊断。

_USBNET_CN = {
    0: "QMI/RMNET，由主机侧 quectel-CM/QMI 拨号",
    1: "ECM，模组侧自动拨号",
    2: "MBIM",
    3: "RNDIS，模组侧拨号",
    4: "NCM",
}


def _at_raw(steps, device, cmd, title=None, timeout_ms=3000, note=None):
    """发送一条 AT 指令并记录原始返回。返回 (resp, ok, timed_out)。"""
    line = _at_cli_line(device, cmd, timeout_ms)
    out = _op_step(steps, title or f"发送 {cmd}", line,
                   max(6, int(timeout_ms / 1000) + 5), note=note, shown=_at_cli_shown(line), lock=AT_LOCK)
    resp = _at_response(out)
    low_all = ((out or "") + "\n" + resp).lower()
    timed_out = ("timeout waiting for response" in low_all) or ("timed out" in low_all)
    resp_low = resp.lower()
    ok = bool(resp) and (not timed_out) and ("error" not in resp_low) and ("ok" in resp_low)
    steps.append("   解析响应:")
    steps.extend("     " + l for l in (resp.splitlines() or ["(空)"]))
    if timed_out:
        steps.append("   判定: 超时（模组未在限定时间内响应）")
    else:
        steps.append("   判定: " + ("OK（命令被接受）" if ok else "ERROR / 未被接受"))
    return resp, ok, timed_out


def _at_quick(device, cmd, timeout_ms=2500):
    """静默发送 AT 指令（不写日志，用于命令被接受后的状态轮询采样）。返回 (resp, ok, timed_out)。
    与其它 quectel at 命令共用 AT_LOCK 串行执行：多个后台线程/请求同时注入用户 AT 会互相抢
    驱动的同步用户命令槽（同一时刻只允许一个），并让 AT 队列拥塞，超时后驱动会断开重连。"""
    with AT_LOCK:
        out = asterisk_cli(_at_cli_line(device, cmd, timeout_ms),
                           timeout=max(5, int(timeout_ms / 1000) + 5))
    resp = _at_response(out)
    low_all = ((out or "") + "\n" + resp).lower()
    timed_out = ("timeout waiting for response" in low_all) or ("timed out" in low_all)
    resp_low = resp.lower()
    ok = bool(resp) and (not timed_out) and ("error" not in resp_low) and ("ok" in resp_low)
    return resp, ok, timed_out


def _parse_qgdcnt(resp):
    m = re.search(r"\+QGDCNT:\s*(\d+)\s*,\s*(\d+)", resp or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def sample_traffic(device, force=False, timeout_ms=2500):
    """读取一次 AT+QGDCNT? 并写入采样表；返回 (ok, summary, detail)。"""
    device = str(device or "").strip()
    if not core.DEVICE_RE.match(device):
        return False, core.traffic_summary(device), "设备名不合法"
    resp, ok, timed_out = _at_quick(device, "AT+QGDCNT?", timeout_ms)
    parsed = _parse_qgdcnt(resp)
    if not parsed:
        detail = resp or ("AT 超时" if timed_out else "无响应")
        return False, core.traffic_summary(device), "读取 AT+QGDCNT? 失败：" + detail[-200:]
    sent, recv = parsed
    core.add_traffic_sample(device, sent, recv, min_interval=0 if force else 30)
    return True, core.traffic_summary(device), f"sent={sent}, recv={recv}"


def reset_traffic_counter(device, timeout_ms=2500):
    """AT+QGDCNT=0 清零模组流量计数；本地采样记录同步归零。"""
    device = str(device or "").strip()
    if not core.DEVICE_RE.match(device):
        return False, core.traffic_summary(device), "设备名不合法"
    resp, ok, timed_out = _at_quick(device, "AT+QGDCNT=0", timeout_ms)
    low = (resp or "").lower()
    accepted = ok or ("ok" in low and "error" not in low)
    if not accepted:
        detail = resp or ("AT 超时" if timed_out else "无响应")
        core.log_op(device, "traffic_reset", False, "清零流量统计", "AT+QGDCNT=0 返回: " + detail[:500])
        return False, core.traffic_summary(device), "清零失败：" + detail[-200:]
    now = int(time.time())
    conn = core.db_connect()
    try:
        conn.execute("DELETE FROM traffic_samples WHERE device = ?", (device,))
        conn.commit()
    finally:
        conn.close()
    core.add_traffic_sample(device, 0, 0, ts=now, min_interval=0)
    core.log_op(device, "traffic_reset", True, "清零流量统计",
                "AT+QGDCNT=0 已执行，模组与本地流量计数已归零\n返回: " + (resp or "")[:500])
    invalidate_status_cache()
    return True, core.traffic_summary(device), "流量统计已清零"


def traffic_worker():
    """每 ~55 秒采样一次各卡 AT+QGDCNT?（AT+QGDCNT? 返回模组累计发送/接收字节）。
    只对空闲在线卡（SAMPLING_STATES）采样：通话/振铃/拨号中 AT 队列繁忙，注入用户 AT 容易排队超时，
    驱动会把用户 AT 超时当成通道故障而断开重连；与信号采样错峰 25 秒启动。"""
    time.sleep(25)
    while True:
        try:
            rows = parse_devices(asterisk_cli("quectel show devices", timeout=5))
            for row in rows:
                dev = row.get("id") or ""
                st = _state_base(row.get("state") or "")
                if dev and st in SAMPLING_STATES:
                    try:
                        sample_traffic(dev, force=False)
                    except Exception:
                        pass
        except Exception:
            print("[web] traffic sampler failed:", traceback.format_exc(), file=sys.stderr, flush=True)
        time.sleep(55)


def refresh_all_signals():
    """对空闲在线卡（SAMPLING_STATES）发一次 AT+CSQ 采样并更新缓存；停用/离线卡清除缓存，
    通话中/振铃/拨号中跳过采样（保留上次值，挂断后的下一轮立即刷新）。返回采样结果 {dev: rssi}。"""
    out = {}
    rows = parse_devices(asterisk_cli("quectel show devices", timeout=5))
    for row in rows:
        dev = row.get("id") or ""
        if not dev:
            continue
        st = _state_base(row.get("state") or "")
        if st not in ONLINE_STATES or st == "Stopped":
            _clear_signal_state(dev)
            continue
        if st not in SAMPLING_STATES:
            continue
        try:
            out[dev] = _probe_csq(dev, force=True)
        except Exception:
            out[dev] = 0
    return out


def signal_worker():
    """在线卡每 30 秒发一次 AT+CSQ 定时刷新信号强度（驱动通道 RSSI 不会自行变化）。"""
    time.sleep(10)  # 等容器启动 / 驱动初始化稳定
    while True:
        try:
            refresh_all_signals()
        except Exception:
            print("[web] signal sampler failed:", traceback.format_exc(), file=sys.stderr, flush=True)
        time.sleep(SIGNAL_REFRESH_SEC)


def _discovery_log_entry():
    """读取自动识别设备的启动日志（discover_modems.py 写入 /var/lib/simgo/discovery.log）。"""
    try:
        st = DISCOVERY_LOG.stat()
        text = DISCOVERY_LOG.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text:
        return None
    return {
        "id": "discovery",
        "ts": int(st.st_mtime),
        "device": "",
        "action": "discover",
        "ok": True,
        "title": "自动识别设备",
        "detail": text[-12000:],
        "source": "discovery",
    }


def _parse_cgact(resp):
    items = {}
    for m in re.finditer(r"\+CGACT:\s*(\d+)\s*,\s*(\d+)", resp or ""):
        items[int(m.group(1))] = int(m.group(2))
    return items


def _parse_cgdcont(resp):
    items = []
    for m in re.finditer(r'\+CGDCONT:\s*(\d+)\s*,\s*"([^"]*)"\s*,\s*"([^"]*)"', resp or ""):
        items.append({"cid": int(m.group(1)), "type": m.group(2), "apn": m.group(3)})
    return items


def _parse_cgcontrdp(resp):
    cids = []
    for line in (resp or "").splitlines():
        m = re.match(r"\s*\+CGCONTRDP:\s*(\d+)\s*,", line)
        if m:
            cids.append(int(m.group(1)))
    return cids


def _parse_usbnet(resp):
    m = re.search(r'\+QCFG:\s*"usbnet"\s*,\s*(\d+)', resp or "")
    return int(m.group(1)) if m else None


def _probe_data_capability(steps, device):
    """只读探测：固件支持哪些数据指令、当前 usbnet 模式、PDP 上下文与连接状态。"""
    steps.append("")
    steps.append(">> 步骤 3/6 探测模组的数据指令支持情况（只读查询，不修改任何状态）")
    steps.append("   说明: EC20 等模组在不同固件 / usbnet 模式下支持的指令不同（部分固件不支持用 AT+QNETDEVCTL? 查询）。")
    cap = {
        "qnet_query_ok": False, "qnet_info": None,
        "qnet_test_ok": False,
        "cgact_ok": False, "cgact": {},
        "cgdcont_ok": False, "cgdcont": [],
        "cgcontrdp_ok": False, "cgcontrdp": [],
        "cgatt_ok": False, "cgatt": None,
        "usbnet": None, "cid": 1,
    }
    resp, ok, to = _at_raw(steps, device, "AT+QNETDEVCTL?", "探测 1: AT+QNETDEVCTL?（查询数据连接状态）", 2500)
    info = _parse_qnetdevctl(resp) if ok else None
    if info:
        cap["qnet_query_ok"] = True
        cap["qnet_info"] = info
        if isinstance(info.get("cid"), int) and 1 <= info["cid"] <= 15:
            cap["cid"] = info["cid"]
        steps.append(f"   解析结果: {info}")
        return cap
    if ok:
        steps.append("   解析结果: 返回 OK 但缺少 +QNETDEVCTL 字段，按“不支持查询”继续")
    else:
        steps.append("   解读: 该固件不支持用 AT+QNETDEVCTL? 查询（或当前模式下不可用）→ 继续探测其他查询方式")

    resp_t, ok_t, to_t = _at_raw(steps, device, "AT+QNETDEVCTL=?", "探测 2: AT+QNETDEVCTL=?（测试指令支持的参数）", 2500)
    cap["qnet_test_ok"] = ok_t
    if ok_t:
        steps.append("   解读: 固件认识 AT+QNETDEVCTL（至少支持测试指令）；即使 ? 查询报 ERROR，设置指令 (=1,cid,1 / =0,cid,1) 仍可能可用")
    elif not to_t:
        steps.append("   解读: 测试指令也返回 ERROR；仍会直接尝试设置指令（部分固件只支持 = 设置）")

    resp_u, ok_u, _ = _at_raw(steps, device, 'AT+QCFG="usbnet"', '探测 3: AT+QCFG="usbnet"（查看 USB 网卡模式）', 2500)
    if ok_u:
        mode = _parse_usbnet(resp_u)
        cap["usbnet"] = mode
        if mode is not None:
            steps.append(f"   解读: 当前 usbnet={mode} → {_USBNET_CN.get(mode, '未知模式')}")

    resp_a, ok_a, _ = _at_raw(steps, device, "AT+CGACT?", "探测 4: AT+CGACT?（查看 PDP 上下文激活状态）", 2500)
    if ok_a:
        cap["cgact_ok"] = True
        cap["cgact"] = _parse_cgact(resp_a)
        steps.append("   解读: 各 CID 激活状态: " + (str(cap["cgact"]) if cap["cgact"] else "(无已激活上下文)"))

    resp_d, ok_d, _ = _at_raw(steps, device, "AT+CGDCONT?", "探测 5: AT+CGDCONT?（查看已定义的 PDP 上下文/APN）", 2500)
    if ok_d:
        cap["cgdcont_ok"] = True
        cap["cgdcont"] = _parse_cgdcont(resp_d)
        steps.append("   解读: 已定义上下文: " + (", ".join(
            f"cid{c['cid']}={c['apn'] or '(空APN)'}" for c in cap["cgdcont"]) or "(无)"))

    resp_r, ok_r, _ = _at_raw(steps, device, "AT+CGCONTRDP", "探测 6: AT+CGCONTRDP（查看当前已建立的数据连接/地址）", 3000)
    if ok_r:
        cap["cgcontrdp_ok"] = True
        cap["cgcontrdp"] = _parse_cgcontrdp(resp_r)
        steps.append("   解读: 当前已建立数据连接的 CID: " + (str(cap["cgcontrdp"]) if cap["cgcontrdp"] else "(无)"))

    resp_g, ok_g, _ = _at_raw(steps, device, "AT+CGATT?", "探测 7: AT+CGATT?（查看 PS 数据附着状态）", 2500)
    if ok_g:
        m = re.search(r"\+CGATT:\s*(\d)", resp_g or "")
        if m:
            cap["cgatt_ok"] = True
            cap["cgatt"] = int(m.group(1))
            steps.append("   解读: PS 域附着状态 = " + ("已附着（+CGATT: 1）" if cap["cgatt"] == 1 else "未附着（+CGATT: 0）"))

    # 选定用于开关与校验的 CID：优先数据类上下文（排除 ims / ims.*），没有则用 1
    cid = None
    qinfo = cap.get("qnet_info") or {}
    if isinstance(qinfo.get("cid"), int) and 1 <= qinfo["cid"] <= 15:
        cid = qinfo["cid"]
    apn_map = {c["cid"]: (c["apn"] or "") for c in cap["cgdcont"]}
    data_cids = sorted(c for c, a in apn_map.items() if not a.lower().startswith("ims"))
    if cid is None and data_cids:
        active_data = [c for c in data_cids if cap["cgact"].get(c) == 1 or c in cap["cgcontrdp"]]
        cid = (active_data or data_cids)[0]
    if cid is None:
        active_cids = [c for c, st in sorted(cap["cgact"].items())
                       if st == 1 and not apn_map.get(c, "").lower().startswith("ims")]
        cid = active_cids[0] if active_cids else 1
    cap["cid"] = cid if isinstance(cid, int) and 1 <= cid <= 15 else 1
    return cap


def _data_state_initial(cap):
    """由探测结果推断当前数据连接状态：True 已连接 / False 未连接 / None 无法判断。"""
    if cap.get("qnet_query_ok") and cap.get("qnet_info"):
        return _qnet_connected(cap["qnet_info"]), "AT+QNETDEVCTL?"
    cid = cap.get("cid") or 1
    if cap.get("cgact_ok"):
        if cap["cgact"]:
            return (cap["cgact"].get(cid) == 1), f"AT+CGACT?（cid={cid}）"
        return False, "AT+CGACT?（无已激活上下文）"
    if cap.get("cgcontrdp_ok"):
        return (cid in cap["cgcontrdp"]), "AT+CGCONTRDP"
    return None, "无可用查询指令"


def _data_candidates(on, cid):
    if on:
        return [
            (f"AT+QNETDEVCTL=1,{cid},1", "QNETDEVCTL 连接，3 参数"),
            (f"AT+QNETDEVCTL=1,{cid},0", "QNETDEVCTL 连接，URC 关闭"),
            (f"AT+QNETDEVCTL=1,{cid}", "QNETDEVCTL 连接，2 参数"),
            (f"AT+CGACT=1,{cid}", "CGACT 激活 PDP"),
        ]
    return [
        (f"AT+QNETDEVCTL=0,{cid},1", "QNETDEVCTL 断开，3 参数"),
        (f"AT+QNETDEVCTL=0,{cid},0", "QNETDEVCTL 断开，URC 关闭"),
        (f"AT+QNETDEVCTL=0,{cid}", "QNETDEVCTL 断开，2 参数"),
        (f"AT+CGACT=0,{cid}", "CGACT 去激活 PDP"),
        (f"AT+QIDEACT={cid}", "QIDEACT 去激活 PDP（EC20 传统数据指令）"),
    ]


# 命令被接受后观察状态变化的时长（秒）：需要覆盖“异步生效”和“生效后又被自动重拨恢复”两种固件行为。
DATA_OBSERVE_SECONDS = 8.0
DATA_STABLE_SECONDS = 2.0
DATA_POLL_INTERVAL = 1.0


def _sample_data_state(device, cap, cid):
    """静默采样一次当前数据连接状态（轮询观察用）。返回 (state, desc)：
    state: True 已连接 / False 未连接 / None 无法判断。"""
    if cap.get("qnet_query_ok"):
        resp, ok, _ = _at_quick(device, "AT+QNETDEVCTL?", 2500)
        info = _parse_qnetdevctl(resp) if ok else None
        if info:
            return _qnet_connected(info), f"QNETDEVCTL={info}"
        return None, "AT+QNETDEVCTL? 无有效返回"
    if not (cap.get("cgact_ok") or cap.get("cgcontrdp_ok")):
        return None, "无可用状态查询指令"

    cg_state = None
    rdp_state = None
    parts = []
    if cap.get("cgact_ok"):
        resp, ok, _ = _at_quick(device, "AT+CGACT?", 2500)
        if ok:
            cg = _parse_cgact(resp)
            cg_state = (cg.get(cid) == 1) if cg else False
            active = [c for c, v in sorted(cg.items()) if v == 1]
            parts.append("CGACT 已激活 CID " + (str(active) if active else "(无)"))
        else:
            parts.append("AT+CGACT? 查询失败")
    if cap.get("cgcontrdp_ok"):
        resp, ok, _ = _at_quick(device, "AT+CGCONTRDP", 3000)
        if ok:
            cids = _parse_cgcontrdp(resp)
            rdp_state = (cid in cids) if cids else False
            parts.append("CGCONTRDP 已建立 CID " + (str(cids) if cids else "(无)"))
        else:
            parts.append("AT+CGCONTRDP 查询失败")
    flags = [x for x in (cg_state, rdp_state) if x is not None]
    state = any(flags) if flags else None
    return state, "；".join(parts)


def _poll_data_state(steps, device, cap, cid, target,
                     wait_seconds=None, stable_seconds=None):
    """发送切换命令后轮询观察状态：
    - 首次看到目标状态后还需稳定 stable_seconds 才算生效（防止“刚关掉又被自动重拨”）；
    - 若目标状态曾出现又恢复，会记录 reverted=True 并继续观察到 wait_seconds 结束。"""
    wait_seconds = DATA_OBSERVE_SECONDS if wait_seconds is None else wait_seconds
    stable_seconds = DATA_STABLE_SECONDS if stable_seconds is None else stable_seconds
    t0 = time.time()
    target_at = None
    seen_target = False
    reverted = False
    last = None
    desc = ""
    stable_done = False

    if not (cap.get("qnet_query_ok") or cap.get("cgact_ok") or cap.get("cgcontrdp_ok")):
        return {"state": None, "hit": False, "stable": False, "reverted": False,
                "seen_target": False, "elapsed": 0.0}

    while True:
        state, desc = _sample_data_state(device, cap, cid)
        elapsed = time.time() - t0
        if state is not None:
            last = state
        state_cn = "已连接" if last is True else "未连接" if last is False else "未知"
        steps.append(f"   [{elapsed:4.1f}s] {desc} → cid={cid} {state_cn}")
        if last is target:
            seen_target = True
            if target_at is None:
                target_at = elapsed
            elif elapsed - target_at >= stable_seconds:
                stable_done = True
                break
        elif target_at is not None:
            reverted = True
            target_at = None
            steps.append("   ↑ 目标状态刚出现又被恢复，继续观察并判定该写法是否被自动重拨…")
        if elapsed >= wait_seconds:
            break
        time.sleep(DATA_POLL_INTERVAL)

    return {
        "state": last,
        "hit": last is target,
        "stable": stable_done,
        "reverted": reverted,
        "seen_target": seen_target,
        "elapsed": time.time() - t0,
    }


# ---------- 主机侧网络诊断（容器 network_mode: host，与 NAS 共用网络命名空间） ----------
_WWAN_DRIVERS = {"qmi_wwan", "cdc_ether", "rndis_host", "cdc_ncm", "huawei_cdc_ncm", "cdc_mbim"}
_VIRT_PREFIXES = ("docker", "br-", "veth", "virbr", "tun", "tap", "zt", "tailscale", "wg")


def _iface_ipv4(name):
    """用标准库 ioctl 读取网卡 IPv4（仅 Linux；失败返回 None）。"""
    try:
        import fcntl
        import struct
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            req = struct.pack("256s", name[:15].encode("utf-8", "ignore"))
            res = fcntl.ioctl(s.fileno(), 0x8915, req)  # SIOCGIFADDR
            return socket.inet_ntoa(res[20:24])
        finally:
            s.close()
    except Exception:
        return None


def _iface_ipv6(name):
    """读取 /proc/net/if_inet6，返回网卡上的非 link-local / 非回环 IPv6 地址列表。"""
    addrs = []
    try:
        with open("/proc/net/if_inet6", "r") as fh:
            for line in fh:
                cols = line.split()
                if len(cols) < 6 or cols[5] != name:
                    continue
                try:
                    ip = socket.inet_ntop(socket.AF_INET6, bytes.fromhex(cols[0]))
                except Exception:
                    continue
                low = ip.lower()
                if low.startswith("fe80:") or low == "::1":
                    continue
                addrs.append(ip)
    except Exception:
        pass
    return addrs


def _read_sys_text(path):
    try:
        with open(path, "r") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def _read_sys_int(path):
    try:
        return int(_read_sys_text(path))
    except Exception:
        return None


def _fmt_bytes(n):
    if n is None:
        return "?"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KiB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MiB"
    return f"{n / (1024 * 1024 * 1024):.2f} GiB"


def _read_uptime():
    try:
        with open("/proc/uptime", "r") as fh:
            return float(fh.read().split()[0])
    except Exception:
        return None


def _fmt_uptime(sec):
    if not sec or sec <= 0:
        return "未知"
    s = int(sec)
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d} 天 {h} 小时"
    if h:
        return f"{h} 小时 {m} 分"
    return f"{m} 分钟"


def _fmt_age(sec):
    sec = int(sec or 0)
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        return f"{sec // 60} 分 {sec % 60} 秒"
    if sec < 86400:
        return f"{sec // 3600} 小时 {(sec % 3600) // 60} 分"
    return f"{sec // 86400} 天 {(sec % 86400) // 3600} 小时"


def _parse_ipv6_default_route(text):
    """从 /proc/net/ipv6_route 文本解析 IPv6 默认出口网卡名；跳过 lo 上的不可达/本地占位路由。"""
    for line in (text or "").splitlines():
        cols = line.split()
        if len(cols) >= 10 and cols[0] == "0" * 32 and cols[1] == "00" and cols[9] != "lo":
            return cols[9]
    return ""


def _host_net_snapshot():
    """读取当前网络命名空间（host 模式 = NAS 宿主机）的网卡/IP/收发计数/默认路由/QMI 设备节点。"""
    snap = {"ifaces": [], "default_route": "", "default_route6": "", "usbmisc": [], "uptime": None, "ok": False}
    base = "/sys/class/net"
    if not os.path.isdir(base):
        return snap
    snap["ok"] = True
    snap["uptime"] = _read_uptime()
    try:
        names = sorted(os.listdir(base))
    except Exception:
        names = []
    for name in names:
        if name == "lo" or name.startswith(_VIRT_PREFIXES):
            continue
        p = os.path.join(base, name)
        try:
            state = _read_sys_text(os.path.join(p, "operstate")) or "?"
        except Exception:
            state = "?"
        driver = ""
        try:
            drv = os.path.realpath(os.path.join(p, "device", "driver"))
            if drv and drv != "/":
                driver = os.path.basename(drv)
        except Exception:
            pass
        flags = None
        flags_raw = _read_sys_text(os.path.join(p, "flags"))
        if flags_raw:
            try:
                flags = int(flags_raw, 16)
            except Exception:
                flags = None
        snap["ifaces"].append({
            "name": name, "state": state, "driver": driver,
            "ipv4": _iface_ipv4(name), "ipv6": _iface_ipv6(name),
            "flags": flags,
            "carrier": _read_sys_int(os.path.join(p, "carrier")),
            "rx_bytes": _read_sys_int(os.path.join(p, "statistics", "rx_bytes")),
            "tx_bytes": _read_sys_int(os.path.join(p, "statistics", "tx_bytes")),
        })
    try:
        with open("/proc/net/route", "r") as fh:
            for line in fh.read().splitlines()[1:]:
                cols = line.split()
                if len(cols) > 2 and cols[1] == "00000000":
                    snap["default_route"] = cols[0]
                    break
    except Exception:
        pass
    try:
        snap["default_route6"] = _parse_ipv6_default_route(_read_sys_text("/proc/net/ipv6_route"))
    except Exception:
        pass
    try:
        snap["usbmisc"] = sorted(os.listdir("/sys/class/usbmisc"))
    except Exception:
        pass
    return snap


def _is_wwan_iface(iface):
    name = (iface.get("name") or "").lower()
    drv = (iface.get("driver") or "").lower()
    return drv in _WWAN_DRIVERS or name.startswith(("wwan", "rmnet", "usb", "ww"))


# 蜂窝网卡流量观察：每次失败诊断时做一次短时实时采样 + 与上次诊断的计数器对比（落盘在数据目录）
_HOST_TRAFFIC_STATE = "host_net_traffic.json"
_HOST_TRAFFIC_WAIT = 3.0
_HOST_TRAFFIC_LOCK = threading.Lock()


def _load_host_traffic_prev():
    try:
        p = core.BASE_DIR / _HOST_TRAFFIC_STATE
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("ifaces"), dict) and data.get("ts"):
            return data
    except Exception:
        pass
    return None


def _save_host_traffic_snapshot(snap, ts):
    try:
        core.BASE_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "ts": ts,
            "ifaces": {
                i.get("name"): {"rx": i.get("rx_bytes"), "tx": i.get("tx_bytes")}
                for i in (snap.get("ifaces") or [])
                if _is_wwan_iface(i)
            },
        }
        p = core.BASE_DIR / _HOST_TRAFFIC_STATE
        tmp = p.with_name(p.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(str(tmp), str(p))
        return True
    except Exception:
        return False


def _counter_delta(a, b):
    if a is None or b is None:
        return None
    try:
        return int(b) - int(a)
    except Exception:
        return None


def _fmt_delta(v):
    if v is None:
        return "?"
    if v == 0:
        return "+0 B"
    return ("+" if v > 0 else "-") + _fmt_bytes(abs(v))


def _host_net_traffic(snap, live_wait=None):
    """对蜂窝网卡做实时短时采样，并与上一次诊断记录的计数器对比。

    返回 None（非 Linux / 无蜂窝网卡）或 dict:
      {"live_sec", "live": {name: (drx, dtx)}, "prev_ts", "prev_age", "prev": {name: (drx, dtx)}, "saved"}
    """
    if not snap or not snap.get("ok"):
        return None
    wwan = [i for i in (snap.get("ifaces") or []) if _is_wwan_iface(i)]
    if not wwan:
        return None
    wait = _HOST_TRAFFIC_WAIT if live_wait is None else float(live_wait)
    out = {"live_sec": 0.0, "live": {}, "prev_ts": None, "prev_age": None, "prev": {}, "saved": False}
    t0 = time.time()
    with _HOST_TRAFFIC_LOCK:
        prev = _load_host_traffic_prev()
        if wait > 0:
            time.sleep(wait)
        snap2 = _host_net_snapshot()
        t1 = time.time()
        wwan2 = {}
        if snap2.get("ok"):
            wwan2 = {i.get("name"): i for i in (snap2.get("ifaces") or []) if _is_wwan_iface(i)}
        for i in wwan:
            name = i.get("name")
            cur = wwan2.get(name) or i
            out["live"][name] = (_counter_delta(i.get("rx_bytes"), cur.get("rx_bytes")),
                                 _counter_delta(i.get("tx_bytes"), cur.get("tx_bytes")))
        out["live_sec"] = max(0.0, t1 - t0)
        if prev:
            try:
                out["prev_ts"] = float(prev.get("ts"))
                out["prev_age"] = max(0.0, t1 - out["prev_ts"])
            except Exception:
                out["prev_ts"] = None
            for i in wwan:
                name = i.get("name")
                pinfo = prev["ifaces"].get(name)
                cur = wwan2.get(name) or i
                if isinstance(pinfo, dict):
                    out["prev"][name] = (_counter_delta(pinfo.get("rx"), cur.get("rx_bytes")),
                                         _counter_delta(pinfo.get("tx"), cur.get("tx_bytes")))
                else:
                    out["prev"][name] = (None, None)
        out["saved"] = _save_host_traffic_snapshot(snap2, t1)
    return out


def _iface_addr_text(i):
    v4 = i.get("ipv4")
    v6 = i.get("ipv6") or []
    parts = []
    if v4:
        parts.append(str(v4))
    if v6:
        shown = ", ".join(v6[:2]) + (" 等" if len(v6) > 2 else "")
        parts.append("IPv6 " + shown)
    return " / ".join(parts) if parts else "无IPv4/IPv6"


def _host_net_diag_lines(snap, traffic=None):
    """把主机网络快照格式化为操作日志行；返回 (lines, 是否有蜂窝网卡持有 IP)。"""
    lines = ["", ">> 主机网络诊断（容器为 host 网络模式，看到的是 NAS 宿主机网络命名空间）"]
    if not snap.get("ok"):
        lines.append("   无法读取 /sys/class/net（当前环境不是 Linux/未共享主机网络），跳过主机侧网卡诊断。")
        return lines, False
    ifaces = snap.get("ifaces") or []
    if ifaces:
        parts = []
        for i in ifaces:
            extra = []
            flags = i.get("flags")
            if isinstance(flags, int):
                ud = "UP" if (flags & 0x1) else "DOWN"
                if flags & 0x40:
                    ud += "/RUNNING"
                extra.append(ud)
            if i.get("carrier") is not None:
                extra.append(f"carrier={i['carrier']}")
            if i.get("rx_bytes") is not None or i.get("tx_bytes") is not None:
                extra.append(f"收{_fmt_bytes(i.get('rx_bytes'))}/发{_fmt_bytes(i.get('tx_bytes'))}")
            if i.get("driver"):
                extra.append(i["driver"])
            tail = (", " + ", ".join(extra)) if extra else ""
            parts.append(f"{i['name']}({i.get('state') or '?'}, {_iface_addr_text(i)}{tail})")
        lines.append("   宿主机网卡: " + " | ".join(parts))
    else:
        lines.append("   宿主机网卡: (未发现非虚拟网卡)")
    usbmisc = snap.get("usbmisc") or []
    lines.append("   QMI 字符设备(/sys/class/usbmisc): " + (", ".join(usbmisc) if usbmisc else "(无)"))
    route_txt = snap.get("default_route") or "(未发现)"
    if snap.get("default_route6"):
        route_txt += f"（IPv6 默认出口: {snap['default_route6']}）"
    lines.append("   默认路由出口: " + route_txt)
    wwan = [i for i in ifaces if _is_wwan_iface(i)]
    if wwan and traffic:
        lines.append(f"   蜂窝网卡流量观察（NAS 已开机 {_fmt_uptime(snap.get('uptime'))}，累计计数自开机起）:")
        for i in wwan:
            avg = ""
            if i.get("tx_bytes") is not None and snap.get("uptime"):
                avg = f"，平均约 {_fmt_bytes(int(i['tx_bytes'] / max(1.0, snap['uptime'] / 60.0)))}/分钟"
            lines.append(f"     · {i['name']} 累计: 收 {_fmt_bytes(i.get('rx_bytes'))} / 发 {_fmt_bytes(i.get('tx_bytes'))}{avg}")
        live = traffic.get("live") or {}
        if live:
            parts = [f"{name} 收 {_fmt_delta(d[0])} / 发 {_fmt_delta(d[1])}" for name, d in live.items()]
            growing = any((d[0] or 0) > 0 or (d[1] or 0) > 0 for d in live.values())
            verdict = "采样期间仍在增长（有程序在持续发包）" if growing else "采样期间没有新增收发"
            lines.append(f"     · 实时 {traffic.get('live_sec') or 0:.1f} 秒采样: " + "；".join(parts) + f" → {verdict}")
        if traffic.get("prev_ts"):
            parts = [f"{name} 收 {_fmt_delta(d[0])} / 发 {_fmt_delta(d[1])}" for name, d in (traffic.get("prev") or {}).items()]
            lines.append(f"     · 与上次检查（约 {_fmt_age(traffic.get('prev_age'))}前）相比: " + "；".join(parts))
        elif traffic.get("saved"):
            lines.append("     · 已记录本次计数作为基线，下次点击「关闭数据流量」时可对比这段时间的增量。")
    dialed = [i for i in wwan if i.get("ipv4") or i.get("ipv6")]
    if dialed:
        desc = "、".join(f"{i['name']}={_iface_addr_text(i)}" for i in dialed)
        lines.append(f"   判定: 主机侧蜂窝网卡已持有 IP（{desc}）→ 主机侧拨号程序（NetworkManager / ModemManager / quectel-CM 等）已接管数据呼叫。")
        lines.append("         这条 QMI 呼叫不受模组 AT 端口控制，需先停掉主机侧拨号程序，本页的「关闭数据流量」才会生效。")
        return lines, True
    if wwan:
        desc = "、".join(f"{i['name']}({i.get('state') or '?'}, {i.get('driver') or '未知驱动'})" for i in wwan)
        tx_pos = [i for i in wwan if (i.get("tx_bytes") or 0) > 0]
        tx_known = [i for i in wwan if i.get("tx_bytes") is not None]
        if tx_pos:
            tdesc = "、".join(f"{i['name']} 收 {_fmt_bytes(i.get('rx_bytes'))} / 发 {_fmt_bytes(i.get('tx_bytes'))}" for i in tx_pos)
            lines.append(f"   判定: 发现蜂窝网卡（{desc}），当前没有 IPv4/IPv6 地址、也不是默认出口 → 主机侧没有建立有效的 QMI 数据连接；")
            lines.append(f"         但发送计数不为 0（{tdesc}）→ 主机上有程序在往蜂窝网卡发包，而接收为 0（没有任何回包）。")
            lines.append("         最常见的是主机网络管理程序（NetworkManager / ModemManager / systemd-networkd / NAS 自带网络设置）")
            lines.append("         把 wwan0 当成普通有线网卡 up 起来并反复 DHCP / IPv6 探测（wwan0 处于 UP、carrier=1 正是被管理的迹象）。")
            lines.append("         这些探测包通常到不了互联网（没有 IP、没有有效数据通路），但建议在 NAS 上停掉对这张网卡的自动管理，见下方建议。")
        else:
            lines.append(f"   判定: 发现蜂窝网卡（{desc}），但当前没有 IPv4/IPv6 地址 → 主机侧没有在用这条 QMI 数据连接；")
            if tx_known:
                lines.append("         且蜂窝网卡的发送计数为 0（发 0 B）→ NAS 主机从未通过这张卡发送过数据；")
            lines.append("         当前已激活的 PDP 上下文是 LTE 驻网所需的默认承载/IMS 承载，由网络在 PS 附着时自动维持，不是主机拨号。")
    else:
        lines.append("   判定: 未发现 wwan/rmnet/usb 类蜂窝网卡 → 主机侧没有 QMI 拨号接管；当前连接由模组内部/LTE 网络维持。")
    return lines, False


def _lte_default_bearer(cap):
    """识别“LTE 默认承载常开”场景（不是主机拨号占用）：
    usbnet=0、PS 已附着、cid1 的数据上下文激活且存在 IMS 上下文。
    返回 {cid, apn, active, ims} 或 None。"""
    if cap.get("usbnet") != 0 or cap.get("cgatt") != 1:
        return None
    apn_map = {c["cid"]: (c.get("apn") or "") for c in (cap.get("cgdcont") or [])}

    def _apn_low(c):
        return apn_map.get(c, "").lower()

    active = sorted(c for c, v in (cap.get("cgact") or {}).items() if v == 1)
    if not active or 1 not in active:
        return None
    if cap.get("cid") not in (None, 1):
        return None
    if _apn_low(1).startswith("ims"):
        return None
    ims = [c for c in active if _apn_low(c).startswith("ims")]
    return {"cid": 1, "apn": apn_map.get(1, ""), "active": active, "ims": ims}


def _data_fail_advice(device, cid, cap, on=False, accepted=False, net_dialed=False, snap=None):
    mode = cap.get("usbnet")
    cid = cid or 1
    bearer = _lte_default_bearer(cap)
    lines = ["", "可能原因与处理建议:"]
    if accepted:
        lines.append("  - 模组对命令返回了 OK，但随后状态没有变化或被自动恢复：")
    if mode == 0:
        lines.append('  - 当前 usbnet=0（AT+QCFG="usbnet" 查询结果，QMI/RMNET 模式）：EC20 此模式下数据呼叫由主机侧 QMI 拨号程序管理，')
        lines.append("    AT 端口（AT+QNETDEVCTL / AT+CGACT / AT+QIDEACT）不能接管或断开 LTE 默认承载 / QMI 建立的呼叫：")
        lines.append("    AT+CGACT 可能返回 ERROR 或 OK 但不生效，AT+QIDEACT 返回 OK 也不生效——与本次日志一致。")
        if net_dialed:
            lines.append("  - 【已定位】上面主机诊断显示 NAS 的蜂窝网卡已拿到 IP，说明主机侧有拨号程序持有数据呼叫。处理步骤（在 NAS 上执行一次）：")
            lines.append("      1) 查是谁在拨号: ps -eo pid,cmd | grep -Ei 'quectel-CM|ModemManager|qmi-proxy'")
            lines.append("      2) 有 ModemManager: sudo systemctl disable --now ModemManager")
            lines.append("         有 quectel-CM: sudo pkill -f quectel-CM（或停掉它的 systemd 服务）")
            lines.append("      3) 有 NetworkManager 的 wwan 连接: nmcli -t con show --active")
            lines.append('         然后 sudo nmcli con mod "<连接名>" connection.autoconnect no && sudo nmcli con down "<连接名>"')
            lines.append("      4) 完成后回到本页再点一次「关闭数据流量」。")
        elif bearer:
            ims_txt = "、".join(f"cid{c}=ims" for c in bearer["ims"]) if bearer["ims"] else "IMS 上下文"
            lines.append("  - 【已定位】本次是 LTE 默认承载常开，不是主机拨号占用，也不是本页指令写错：")
            lines.append(f"      · 当前 cid1（APN={bearer['apn'] or 'CTNET'}）是 LTE 驻网必需的默认承载，{ims_txt} 是 VoLTE 的 IMS 承载；")
            lines.append("        LTE 在 PS 域附着（AT+CGATT: 1）时由网络自动建立默认承载，模组不允许用 AT+CGACT=0 / AT+QIDEACT 去激活 cid1")
            lines.append("        （移远技术支持明确说明：PDP1 不可去激活，是模组注网必须；EC20 此模式下 AT 也无法断开 QMI 呼叫）。")
            wwan_list = [i for i in ((snap or {}).get("ifaces") or []) if _is_wwan_iface(i)]
            tx_pos = [i for i in wwan_list if (i.get("tx_bytes") or 0) > 0]
            if tx_pos:
                txdesc = "、".join(f"{i['name']} 累计收 {_fmt_bytes(i.get('rx_bytes'))} / 发 {_fmt_bytes(i.get('tx_bytes'))}" for i in tx_pos)
                lines.append(f"      · 主机诊断显示蜂窝网卡没有 IPv4/IPv6（没有建立有效数据通路、也不是默认出口），但发送计数不为 0（{txdesc}）：")
                lines.append("        说明 NAS 主机上有程序在往 wwan0 发包（最常见是 NetworkManager / ModemManager / networkd / NAS 自带网络设置")
                lines.append("        把 wwan0 当成普通网卡 up 起来后反复做 DHCP / IPv6 探测；没有 IP、没有回包，包通常在主机或模组 USB 侧就被丢弃，")
                lines.append("        不会有正常的业务流量，但会让 wwan0 的发送计数慢慢增长，也可能产生极少量上行信令）。")
                lines.append("        建议在 NAS 上停掉主机对 wwan0 的自动管理（不影响语音/短信与其他网卡）：")
                lines.append("          ip -s link show wwan0        # 隔 30 秒看两次，确认 tx 是否还在涨")
                lines.append("          tcpdump -ni wwan0 -c 20      # 看包类型（多为 DHCP / IPv6 RS / ARP）")
                lines.append("          nmcli -t dev status          # 若 wwan0 由 NetworkManager 管理：")
                lines.append("          sudo nmcli device set wwan0 managed no")
                lines.append("          sudo ip link set wwan0 down  # 立即停发（可逆：sudo ip link set wwan0 up）")
                lines.append("          ps -eo pid,cmd | grep -Ei 'NetworkManager|ModemManager|networkd|dhclient|dhcpcd|udhcpc|quectel-CM'")
            elif wwan_list:
                lines.append("      · 主机诊断显示 NAS 的蜂窝网卡没有 IPv4/IPv6，且发送计数为 0（发 0 B）→ NAS 主机从未通过这张卡发送过数据；")
                lines.append("        所有已激活的 PDP 上下文只是 LTE 驻网所需的默认承载与 IMS 承载，本页「数据流量」开关在这张卡上无法在模组侧关闭，也不需要关闭。")
            else:
                lines.append("      · 主机诊断显示 NAS 没有发现蜂窝网卡（或当前环境无法读取）→ 主机没有通过这张卡收发数据；")
                lines.append("        模组只是保持驻网所需的默认承载与 IMS 承载，本页「数据流量」开关在这张卡上无法在模组侧关闭，也不需要关闭。")
            lines.append("      · 上面主机诊断的「蜂窝网卡流量观察」已给出累计 / 实时采样 / 与上次检查的增量：")
            lines.append("        实时采样显示「没有新增收发」且与上次相比增量为 0 → 可确认当前没有主机数据流量；")
            lines.append("        若实时采样仍在增长 → 优先按上面的命令排查是哪个主机程序在发包。")
            lines.append("  - ⚠️ 只有确实要在模组侧“绝对断开数据”时才考虑断开 PS 域（不建议在需要接打电话的语音卡上使用）：")
            lines.append("      AT+CGATT=0 会同时断开 cid1 默认承载和 cid5 IMS，VoLTE 语音/IMS 相关业务可能随之不可用；恢复用 AT+CGATT=1。")
            lines.append("      请仅在无通话时段手动尝试，并在 1 分钟内回拨本机验证电话仍可用（不要在通话中执行）：")
            lines.append(f'        sudo docker exec simgo asterisk -rx "quectel at {device} AT+CGATT=0 5000"')
            lines.append(f'        sudo docker exec simgo asterisk -rx "quectel at {device} AT+CGATT=1 5000"')
            lines.append("      若拨测发现电话无法呼出/呼入，请不要再使用该方式，保持默认承载常开即可。")
            lines.append("  - 若希望运营商层面彻底停掉数据业务（最彻底，不影响语音/短信和本页功能）：联系运营商关闭该 SIM 卡的数据功能。")
        else:
            lines.append("  - 若主机侧有拨号程序（例如 NAS 用这张卡上网）：需先停掉它（在 NAS 上执行一次）：")
            lines.append("      ps -eo pid,cmd | grep -Ei 'quectel-CM|ModemManager|qmi-proxy'")
            lines.append("      sudo systemctl disable --now ModemManager  或  sudo pkill -f quectel-CM")
            lines.append("      nmcli -t con show --active → 找到 wwan 连接后关闭 autoconnect 并 down")
            lines.append("  - 若主机侧没有拨号程序（上面诊断显示蜂窝网卡无 IPv4/IPv6）：当前 cid1 通常是 LTE 驻网必需的默认承载")
            lines.append("    （PS 附着时由网络自动建立，AT 无法去激活）；NAS 主机没有拿到 IP 时不会产生正常的业务数据流量。")
            lines.append("  - 如确需在模组侧断开全部 PS 数据，只能尝试 AT+CGATT=0（同时断开 IMS，语音可能受影响；恢复用 AT+CGATT=1），")
            lines.append("    不建议直接执行；可联系运营商关闭该卡的数据功能。")
        lines.append("  - 说明：切 ECM/RNDIS 也不能用 AT 断数据（移远官方说明），不建议为了开关数据去切 usbnet 模式。")
    elif mode in (1, 3):
        lines.append(f"  - 当前 usbnet={mode}（{_USBNET_CN.get(mode, '未知模式')}）：该模式下模组侧会自己维持数据连接。")
        lines.append("    移远官方说明：EC20 在 RNDIS 模式下无法用 AT 断开已建立的数据连接；部分 ECM 固件也会在断开后自动重拨，")
        lines.append("    典型现象就是 AT+CGACT=0,1 返回 OK 后 1~2 秒又被恢复（上面采样记录可以看到这一过程）。")
        lines.append('  - 可选处理：把模组切到 QMI/RMNET（AT+QCFG="usbnet",0 → AT+CFUN=1,1；该模式模组不会自己拨号，')
        lines.append("    “关闭数据”会保持关闭）。⚠️ 切换会导致模组重启约 30~60 秒，期间语音/短信中断，且 USB 设备可能重新枚举；")
        lines.append("    如不确定，先不要执行，把本日志发给开发者确认指令与风险后再操作。")
        lines.append("  - 应急方式：AT+CFUN=4 进入飞行模式可立即断掉数据，但会同时关闭语音和短信（恢复用 AT+CFUN=1），不建议在需要接打电话时使用。")
    elif mode == 2:
        lines.append("  - 当前 usbnet=2（MBIM 模式）：数据连接通常由主机侧 ModemManager / umbim 管理，AT 侧开关可能被自动重拨覆盖。")
        lines.append("    建议先在 NAS 停掉 ModemManager / MBIM 拨号服务后再试。")
    elif mode == 4:
        lines.append("  - 当前 usbnet=4（NCM 模式）：模组侧可能自动维持数据连接，AT 开关可能被自动恢复。")
    else:
        lines.append("  - 未能读取 usbnet 模式：该固件可能只支持有限的数据指令。")
        lines.append("  - 移远官方说明：EC20 在 RNDIS 模式下无法用 AT 断开数据；建议使用 QMI/RMNET（usbnet=0）或 ECM（usbnet=1）。")
    if not on and not accepted:
        lines.append("  - 另外 EC20 为老款固件（不支持 AT+QNETDEVCTL，该指令仅较新的 EC200U/EC200A/RG200U 等支持）；")
        lines.append("    上述登录、探测与每次尝试的原始返回都已记录，请整段复制发给开发者继续诊断。")
    else:
        lines.append("  - 本页已把全部探测、尝试与状态采样记录在操作日志中，请整段复制发给开发者继续诊断。")
    return "\n".join(lines)


def api_sim_data(device, on):
    device = str(device or "").strip()
    on = bool(on)
    action = "data_on" if on else "data_off"
    title = f"{'开启' if on else '关闭'}数据流量 {device}"
    steps = _new_steps(device, title)

    if not core.DEVICE_RE.match(device):
        steps.append(f"\n错误: 设备名不合法: {device!r}（应形如 quectel0）")
        return _finish_op(device, action, False, title, steps, "设备名不合法")

    ver = _op_step(steps, "步骤 1/6 检查 Asterisk 是否运行", "core show version", 6)
    if not ver.strip():
        steps.append("\n错误: Asterisk CLI 无响应（容器未就绪/Asterisk 已退出）。请稍后重试或查看 sudo docker logs --tail 60 simgo。")
        return _finish_op(device, action, False, title, steps, "Asterisk 未响应")

    ids = [d["id"] for d in parse_devices(asterisk_cli("quectel show devices", timeout=5))]
    steps.append("")
    steps.append(">> 步骤 2/6 校验设备状态")
    steps.append(f"   当前设备列表: {', '.join(ids) if ids else '(空)'}")
    if device not in ids:
        steps.append(f"\n错误: 设备 {device} 不存在（检查 quectel.conf / 容器日志）。")
        return _finish_op(device, action, False, title, steps, f"设备 {device} 不存在")

    state, _, _ = _read_device_state(steps, device, "步骤 2/6 读取设备状态")
    if state == "Stopped":
        steps.append("\n错误: 设备已停用（State=Stopped），无法操作数据开关。请先在仪表盘点击「启用」后再试。")
        return _finish_op(device, action, False, title, steps, "设备已停用，请先启用")
    if state not in ONLINE_STATES:
        steps.append(
            f"\n错误: 设备当前状态为「{STATE_CN.get(state, state)}」，尚未正常驻网，无法操作数据开关。\n"
            "请等待模组注册网络（状态变为「就绪（待机）」）后再试；若长时间未注册，请检查 SIM 卡与信号。"
        )
        return _finish_op(device, action, False, title, steps, f"设备未就绪（{STATE_CN.get(state, state)}）")

    cap = _probe_data_capability(steps, device)
    cid = cap["cid"]
    cur, cur_src = _data_state_initial(cap)

    steps.append("")
    steps.append(">> 能力汇总")
    steps.append(f"   - AT+QNETDEVCTL? 查询: {'支持' if cap['qnet_query_ok'] else '不支持（返回 ERROR）'}")
    if not cap["qnet_query_ok"]:
        steps.append(f"   - AT+QNETDEVCTL=? 测试: {'支持' if cap['qnet_test_ok'] else '不支持（返回 ERROR），将直接尝试设置指令'}")
        if cap["usbnet"] is not None:
            steps.append(f"   - usbnet 模式: {cap['usbnet']}（{_USBNET_CN.get(cap['usbnet'], '未知模式')}）")
        steps.append(f"   - AT+CGACT? 查询: {'支持' if cap['cgact_ok'] else '不支持'}")
        steps.append(f"   - AT+CGCONTRDP 查询: {'支持' if cap['cgcontrdp_ok'] else '不支持'}")
        if cap["cgatt_ok"]:
            steps.append("   - PS 域附着: " + ("已附着（AT+CGATT: 1）" if cap["cgatt"] == 1 else "未附着（AT+CGATT: 0）"))
    steps.append(f"   - 使用 PDP 上下文 CID: {cid}")
    steps.append("   - 当前数据连接: " + (
        "已连接" if cur is True else "未连接" if cur is False else "无法判断") + f"（依据: {cur_src}）")

    if cur is not None and cur == on:
        core.set_data_state(device, on)
        steps.append(f"\n结论: 数据连接已处于{'开启' if on else '关闭'}状态，无需重复操作。")
        return _finish_op(device, action, True, title, steps,
                          "数据流量已是" + ("开启" if on else "关闭") + "状态")

    steps.append("")
    steps.append(
        f">> 步骤 4/6 切换数据连接（{'开启' if on else '关闭'}）：依次尝试不同写法；"
        f"每条返回 OK 的命令都会观察 {DATA_OBSERVE_SECONDS:.0f} 秒（目标状态需稳定 {DATA_STABLE_SECONDS:.0f} 秒），确认生效才停止"
    )
    chosen = None
    chosen_desc = ""
    accepted_cmds = []
    for idx, (cmd, desc) in enumerate(_data_candidates(on, cid), 1):
        note = None
        if cap.get("usbnet") == 0 and cmd.startswith("AT+QNETDEVCTL"):
            note = "当前为 QMI/RMNET 模式（usbnet=0），数据由主机侧拨号管理，此指令可能无效"
        resp, ok, to = _at_raw(steps, device, cmd, f"尝试 {idx}: {cmd}（{desc}）", 5000, note=note)
        if not ok:
            if to:
                steps.append("   结果: 超时，停止继续尝试（避免阻塞 AT 指令队列）")
                break
            steps.append("   结果: 该写法返回 ERROR，换下一种写法…")
            continue
        accepted_cmds.append(cmd)
        steps.append(f"   结果: 模组接受 {cmd}（返回 OK），开始轮询观察数据连接状态…")
        obs = _poll_data_state(steps, device, cap, cid, on)
        if obs["hit"]:
            chosen, chosen_desc = cmd, desc
            steps.append(
                f"   结果: 数据连接已变为目标状态（{'已连接' if on else '未连接'}），共观察 {obs['elapsed']:.1f} 秒" +
                ("（期间曾出现一次自动恢复，但最终稳定在目标状态）" if obs["reverted"] else "") + "。"
            )
            break
        if obs["state"] is None:
            steps.append("   结果: 命令已接受，但没有任何可用的状态查询指令，无法确认是否生效。")
            break
        if obs["seen_target"] and obs["reverted"]:
            steps.append(
                f"   结果: 状态曾短暂变为目标值，但随后被自动恢复为{'已连接' if obs['state'] else '未连接'}"
                "（典型为固件自动重拨）→ 该写法无效，继续尝试下一种…"
            )
        else:
            steps.append(
                f"   结果: 已观察 {obs['elapsed']:.1f} 秒，状态仍为{'已连接' if obs['state'] else '未连接'}"
                "（未变为目标值）→ 该写法无效，继续尝试下一种…"
            )

    if not chosen:
        steps.append("")
        snap = _host_net_snapshot()
        try:
            traffic = _host_net_traffic(snap)
        except Exception:
            traffic = None
        net_lines, net_dialed = _host_net_diag_lines(snap, traffic)
        if accepted_cmds:
            steps.append(
                "错误: 模组接受了命令（" + "、".join(accepted_cmds) + " 返回 OK），"
                "但数据连接状态没有按预期" + ("开启" if on else "关闭") + "（未变化或被自动恢复）。"
            )
            steps.extend(net_lines)
            steps.append(_data_fail_advice(device, cid, cap, on=on, accepted=True, net_dialed=net_dialed, snap=snap))
            return _finish_op(device, action, False, title, steps, "命令被接受但未生效（状态未变化/被自动恢复）")
        steps.append("错误: 所有可用的数据开关写法均被模组拒绝（全部返回 ERROR 或超时）。")
        steps.extend(net_lines)
        steps.append(_data_fail_advice(device, cid, cap, on=on, accepted=False, net_dialed=net_dialed, snap=snap))
        return _finish_op(device, action, False, title, steps, "模组拒绝了所有数据开关指令")

    steps.append("")
    steps.append(">> 步骤 5/6 复核最终状态（读取原始返回）")
    after = None
    verify_src = ""
    if cap["qnet_query_ok"]:
        resp3, ok3, _ = _at_raw(steps, device, "AT+QNETDEVCTL?", "复核 1: AT+QNETDEVCTL?", 2500)
        info3 = _parse_qnetdevctl(resp3) if ok3 else None
        if info3:
            after = _qnet_connected(info3)
            verify_src = "AT+QNETDEVCTL?"
            steps.append(f"   解析结果: {info3}")
    else:
        cg_state = None
        rdp_state = None
        if cap["cgact_ok"]:
            resp_a, ok_a, _ = _at_raw(steps, device, "AT+CGACT?", "复核 1: AT+CGACT?（PDP 上下文激活状态）", 2500)
            if ok_a:
                cg = _parse_cgact(resp_a)
                cg_state = (cg.get(cid) == 1) if cg else False
                active = [c for c, v in sorted(cg.items()) if v == 1]
                steps.append(f"   解析: 已激活 CID: {active if active else '(无)'}；cid={cid} → {'已连接' if cg_state else '未连接'}")
        if cap["cgcontrdp_ok"]:
            resp_r, ok_r, _ = _at_raw(steps, device, "AT+CGCONTRDP", "复核 2: AT+CGCONTRDP（当前数据连接/地址）", 3000)
            if ok_r:
                cids = _parse_cgcontrdp(resp_r)
                rdp_state = (cid in cids) if cids else False
                steps.append(f"   解析: 已建立数据连接的 CID: {cids if cids else '(无)'}；cid={cid} → {'已连接' if rdp_state else '未连接'}")
        flags = [x for x in (cg_state, rdp_state) if x is not None]
        if flags:
            after = any(flags)
            srcs = []
            if cg_state is not None:
                srcs.append("AT+CGACT?")
            if rdp_state is not None:
                srcs.append("AT+CGCONTRDP")
            verify_src = " + ".join(srcs)

    if after is None:
        steps.append(
            "\n错误: 命令已被接受，但复核时没有任何可用的查询指令（AT+QNETDEVCTL? / AT+CGACT? / AT+CGCONTRDP 均不可用），"
            "无法确认数据开关是否生效。\n"
            "说明: 操作已发送但结果未知；请刷新页面后观察模组数据网卡（NAS 上 ip addr）是否有变化，并把本日志发给开发者诊断。"
        )
        return _finish_op(device, action, False, title, steps, "命令已发送但无法确认结果")

    steps.append(f"   复核结论: 当前数据连接 = {'已连接' if after else '未连接'}（依据: {verify_src}）")
    if bool(after) != on:
        steps.append(
            f"\n错误: 命令 {chosen} 返回 OK 且观察期间曾达到目标状态，但最终复核仍为{'已连接' if after else '未连接'}"
            "（可能刚被自动重拨恢复）。"
        )
        snap = _host_net_snapshot()
        try:
            traffic = _host_net_traffic(snap)
        except Exception:
            traffic = None
        net_lines, net_dialed = _host_net_diag_lines(snap, traffic)
        steps.extend(net_lines)
        steps.append(_data_fail_advice(device, cid, cap, on=on, accepted=True, net_dialed=net_dialed, snap=snap))
        return _finish_op(device, action, False, title, steps, "复核时状态被自动恢复")

    core.set_data_state(device, on)
    note = "" if cap["qnet_query_ok"] else f"；本机固件不支持 AT+QNETDEVCTL? 查询，已用 {chosen} 切换并用 {verify_src} 复核"
    steps.append(
        "\n结论: 数据流量已" + ("开启" if on else "关闭") + f"（{chosen_desc}：{chosen}{note}）。\n"
        "说明: 仅切换模组数据连接；数据开关不影响本容器的短信/通话，但关闭后模组对应数据网卡会断开；"
        "若发现语音/VoLTE 异常，请先点回开启并把日志发给开发者。"
    )
    return _finish_op(device, action, True, title, steps, "数据流量已" + ("开启" if on else "关闭"))


# --------------------------------------------------------------------------
# 通知中心接口
# --------------------------------------------------------------------------
def api_notify_get():
    cfg = core.get_notify_config()
    return {
        "ok": True,
        "config": core.masked_notify_config(cfg),
        "events": core.EVENTS,
        "vars": core.ALL_VARS,
        "default_webhook_body": core.DEFAULT_WEBHOOK_BODY,
    }


def api_notify_save(data):
    cfg = core.save_notify_config(data)
    return {"ok": True, "config": core.masked_notify_config(cfg)}


def api_notify_test(data):
    cfg = core.get_notify_config()
    cid = str(data.get("channel_id") or "")
    ch = None
    if cid:
        ch = next((c for c in cfg["channels"] if c["id"] == cid), None)
        if ch is None:
            raise ApiError(404, "通道不存在（可能已被删除）")
    elif isinstance(data.get("channel"), dict):
        ch = core.normalize_channel(data["channel"])
        if ch["type"] not in ("bark", "webhook"):
            raise ApiError(400, "通道类型不支持")
        if ch["type"] == "bark":
            key = (ch["config"].get("key") or "").strip()
            if not key or "•" in key:
                old = next((c for c in cfg["channels"] if c["id"] == ch["id"]), None)
                if old and old["type"] == "bark":
                    ch["config"]["key"] = old["config"].get("key", "")
            if not ch["config"].get("key"):
                raise ApiError(400, "请先填写 Bark 设备 Key 再测试")
        if ch["type"] == "webhook":
            url = ch["config"].get("url") or ""
            if not re.match(r"^https?://", url, re.I):
                raise ApiError(400, "Webhook 地址必须以 http:// 或 https:// 开头")
            raw_h = (ch["config"].get("headers") or "").strip()
            if raw_h:
                try:
                    if not isinstance(json.loads(raw_h), dict):
                        raise ValueError("not object")
                except Exception as exc:
                    raise ApiError(400, "自定义 Headers 不是合法的 JSON 对象：" + str(exc))
    else:
        raise ApiError(400, "缺少要测试的通道")
    res = core.test_channel(ch)
    return {"ok": res["ok"], "message": res["message"], "detail": res["detail"], "latency_ms": res["latency_ms"]}


# --------------------------------------------------------------------------
# Web App 通知（Web Push）接口：开关 / 订阅 / 测试
# --------------------------------------------------------------------------
def _push_state():
    info = core.webpush_public_info()
    return {
        "enabled": info["enabled"],
        "subscriptions": info["subscriptions"],
        "vapid_public_key": info["vapid_public_key"],
    }


def api_push_get():
    return {"ok": True, **_push_state()}


def api_push_config(data):
    enabled = bool(data.get("enabled"))
    core.set_webpush_enabled(enabled)
    state = _push_state()
    msg = ""
    if enabled and not state["subscriptions"]:
        msg = "已开启，但还没有已订阅的设备：请在手机上重新打开开关并允许通知"
    return {"ok": True, "message": msg, **state}


def api_push_subscribe(data):
    sub = data.get("subscription")
    if not isinstance(sub, dict):
        raise ApiError(400, "缺少推送订阅信息")
    saved = core.add_webpush_subscription(sub, str(data.get("ua") or ""))
    return {"ok": True, "id": saved["id"], **_push_state()}


def api_push_unsubscribe(data):
    endpoint = str(data.get("endpoint") or "").strip()
    removed = core.remove_webpush_subscription(endpoint=endpoint) if endpoint else 0
    return {"ok": True, "removed": removed, **_push_state()}


def api_push_test(data):
    return core.test_webpush()


# --------------------------------------------------------------------------
# HTTP Handler
# --------------------------------------------------------------------------
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


# --------------------------------------------------------------------------
# 会话 / 登录（3.18）：页内登录页替代浏览器 Basic 弹窗
# --------------------------------------------------------------------------
def _session_secret():
    """会话签名密钥：优先环境变量 WEB_SESSION_SECRET，否则持久化在数据目录 session.key（重启沿用）。"""
    if _SESSION_SECRET_CACHE["key"]:
        return _SESSION_SECRET_CACHE["key"]
    env_key = (os.environ.get("WEB_SESSION_SECRET") or "").strip()
    key = env_key.encode("utf-8")
    if not key:
        path = core.BASE_DIR / "session.key"
        try:
            if path.is_file():
                text = path.read_text(encoding="utf-8").strip()
                if text:
                    key = text.encode("utf-8")
        except OSError:
            key = b""
        if not key:
            key = secrets.token_hex(32).encode("ascii")
            try:
                core.BASE_DIR.mkdir(parents=True, exist_ok=True)
                path.write_text(key.decode("ascii"), encoding="utf-8")
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
            except OSError as exc:
                print(f"[web] 无法写入会话密钥文件（重启后需重新登录）: {exc!r}", file=sys.stderr, flush=True)
    _SESSION_SECRET_CACHE["key"] = key
    return key


def _session_pw_tag():
    """密码指纹（只进 HMAC 消息，不落盘）：修改 WEB_PASSWORD 后旧会话立即失效。"""
    return hashlib.sha256(("simgo-session-pw|" + WEB_PASSWORD).encode("utf-8")).hexdigest()[:16]


def _session_sig(exp):
    msg = (WEB_USER + "|" + str(int(exp)) + "|" + _session_pw_tag()).encode("utf-8")
    return hmac.new(_session_secret(), msg, hashlib.sha256).hexdigest()


def session_token(now=None):
    exp = int(now if now is not None else time.time()) + SESSION_TTL
    return "%d.%s" % (exp, _session_sig(exp))


def verify_session_token(token, now=None):
    if not token or "." not in token:
        return False
    exp_s, _, sig = token.partition(".")
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < int(now if now is not None else time.time()):
        return False
    return hmac.compare_digest(sig, _session_sig(exp))


def _login_retry_after(ip, now=None):
    now = time.time() if now is None else now
    with LOGIN_FAIL_LOCK:
        st = LOGIN_FAILS.get(ip)
        if not st:
            return 0
        if st.get("until", 0) > now:
            return max(1, int(st["until"] - now))
        return 0


def _record_login_failure(ip, now=None):
    """记录失败；达到阈值后设置锁定截止时间并返回剩余秒数（0 表示未锁定）。"""
    now = time.time() if now is None else now
    with LOGIN_FAIL_LOCK:
        st = LOGIN_FAILS.get(ip)
        if not st or now - st.get("first", 0) > LOGIN_WINDOW:
            st = {"count": 0, "first": now, "until": 0}
            LOGIN_FAILS[ip] = st
        st["count"] += 1
        if st["count"] >= LOGIN_FREE_FAILS:
            step = min(st["count"] - LOGIN_FREE_FAILS, 4)
            st["until"] = now + min(LOGIN_MAX_LOCK, LOGIN_BASE_LOCK * (2 ** step))
        if len(LOGIN_FAILS) > 1000:
            cutoff = now - LOGIN_WINDOW
            for k in [k for k, v in LOGIN_FAILS.items() if v.get("first", 0) < cutoff and v.get("until", 0) <= now]:
                LOGIN_FAILS.pop(k, None)
        return max(0, int(st.get("until", 0) - now))


def _clear_login_failures(ip):
    with LOGIN_FAIL_LOCK:
        LOGIN_FAILS.pop(ip, None)


def api_session(authenticated):
    required = bool(WEB_PASSWORD)
    return {
        "ok": True,
        "auth_required": required,
        "authenticated": bool(authenticated or not required),
        "user": WEB_USER if required else "",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "SimGoWeb/3.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ---------------- 响应辅助 ----------------
    def _send_bytes(self, status, body, ctype, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_json(self, obj, status=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        headers = {"Cache-Control": "no-store"}
        if extra_headers:
            headers.update(extra_headers)
        self._send_bytes(status, body, "application/json; charset=utf-8", headers)

    def _send_error_json(self, status, message):
        self._send_json({"ok": False, "error": message}, status)

    # ---------------- 鉴权 ----------------
    # 页内登录使用 HttpOnly 签名 Cookie（simgo_session）；API 脚本/测试仍可用 HTTP Basic。
    def _cookie_value(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            key, sep, value = part.strip().partition("=")
            if sep and key == name:
                return value.strip().strip('"')
        return ""

    def _basic_valid(self):
        if not WEB_PASSWORD:
            return True
        header = self.headers.get("Authorization") or ""
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:].strip()).decode("utf-8")
        except Exception:
            return False
        user, sep, password = raw.partition(":")
        if not sep:
            return False
        return hmac.compare_digest(user, WEB_USER) and hmac.compare_digest(password, WEB_PASSWORD)

    def _session_valid(self):
        if not WEB_PASSWORD:
            return True
        return verify_session_token(self._cookie_value(SESSION_COOKIE))

    def _check_auth(self):
        return self._session_valid() or self._basic_valid()

    def _is_secure_request(self):
        if isinstance(self.connection, ssl.SSLSocket):
            return True
        return (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"

    def _session_cookie_header(self, token, max_age=SESSION_TTL):
        parts = [
            "%s=%s" % (SESSION_COOKIE, token),
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            "Max-Age=%d" % int(max_age),
        ]
        if self._is_secure_request():
            parts.append("Secure")
        return "; ".join(parts)

    def _require_auth(self):
        # 注意：不返回 WWW-Authenticate，避免浏览器弹出原生账号密码对话框；登录由页内登录页完成
        if self._check_auth():
            return True
        self._send_error_json(401, "需要登录")
        return False

    def _client_ip(self):
        try:
            return self.client_address[0]
        except Exception:
            return ""

    def _handle_login(self):
        if not WEB_PASSWORD:
            return self._send_json({"ok": True, "user": WEB_USER, "auth_required": False})
        ip = self._client_ip()
        retry = _login_retry_after(ip)
        if retry:
            self._discard_body()
            return self._send_json(
                {"ok": False, "error": "登录尝试过于频繁，请 %d 秒后再试" % retry}, 429)
        data = self._read_json(limit=4096)
        if data is None:
            return
        user = str(data.get("username") or "")
        password = str(data.get("password") or "")
        ok_user = hmac.compare_digest(user, WEB_USER)
        ok_pass = hmac.compare_digest(password, WEB_PASSWORD)
        if not (ok_user and ok_pass):
            _record_login_failure(ip)
            time.sleep(0.4)  # 轻微延时，降低暴力尝试速度
            return self._send_error_json(401, "用户名或密码不正确")
        _clear_login_failures(ip)
        return self._send_json(
            {"ok": True, "user": WEB_USER, "auth_required": True},
            extra_headers={"Set-Cookie": self._session_cookie_header(session_token())},
        )

    def _discard_body(self):
        """丢弃尚未读取的请求体：HTTP/1.1 长连接下若不读完，残留字节会污染下一个请求（如 logout 的 '{}' 与后续 GET 粘连）。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if 0 < length <= 1048576:
            try:
                self.rfile.read(length)
            except Exception:
                self.close_connection = True
        elif length > 1048576:
            self.close_connection = True

    def _handle_logout(self):
        self._discard_body()
        return self._send_json({"ok": True}, extra_headers={"Set-Cookie": self._session_cookie_header("", 0)})

    def _read_json(self, limit=262144):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > limit:
            self._send_error_json(400, "请求体为空或过大")
            return None
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not an object")
            return data
        except Exception:
            self._send_error_json(400, "JSON 解析失败")
            return None

    # ---------------- WebSocket 代理 ----------------
    def _ws_proxy(self):
        """把浏览器的 WebSocket 握手与后续帧双向转发给 Asterisk 内置 HTTP 服务的 /ws。

        入口已由 do_GET 做登录鉴权；这里再对转发给上游的握手字段做白名单校验，
        避免把含 CR/LF 或其他控制字符的值拼进上游 HTTP 请求头。
        """
        key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
        upgrade = (self.headers.get("Upgrade") or "").lower()
        version = (self.headers.get("Sec-WebSocket-Version") or "13").strip() or "13"
        proto = (self.headers.get("Sec-WebSocket-Protocol") or "").split(",")[0].strip()
        if not key or upgrade != "websocket":
            return self._send_error_json(400, "WebSocket upgrade required")
        if not re.fullmatch(r"[A-Za-z0-9+/=]{16,128}", key):
            return self._send_error_json(400, "Sec-WebSocket-Key 格式非法")
        if version != "13":
            return self._send_error_json(400, "仅支持 WebSocket 版本 13")
        if proto and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", proto):
            return self._send_error_json(400, "Sec-WebSocket-Protocol 格式非法")
        client = self.connection
        self.close_connection = True
        upstream = None
        handshook = False
        try:
            upstream = socket.create_connection((WS_BACKEND_HOST, WS_BACKEND_PORT), timeout=5)
            upstream.settimeout(5)
            req_lines = [
                "GET /ws HTTP/1.1",
                "Host: %s:%d" % (WS_BACKEND_HOST, WS_BACKEND_PORT),
                "Upgrade: websocket",
                "Connection: Upgrade",
                "Sec-WebSocket-Key: " + key,
                "Sec-WebSocket-Version: " + version,
            ]
            if proto:
                req_lines.append("Sec-WebSocket-Protocol: " + proto)
            upstream.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("latin1"))
            head = b""
            while b"\r\n\r\n" not in head and len(head) < 65536:
                chunk = upstream.recv(4096)
                if not chunk:
                    break
                head += chunk
            if b"\r\n\r\n" not in head:
                return self._send_error_json(502, "语音信令握手失败")
            head, leftover = head.split(b"\r\n\r\n", 1)
            if b" 101 " not in head.split(b"\r\n")[0]:
                return self._send_error_json(502, "语音信令拒绝升级")
            client.sendall(head + b"\r\n\r\n")
            handshook = True
            if leftover:
                client.sendall(leftover)
            upstream.settimeout(None)
            client.setblocking(False)
            upstream.setblocking(False)
            last = time.time()
            socks = [client, upstream]
            while True:
                pending = []
                for s in socks:
                    try:
                        if s.pending() > 0:
                            pending.append(s)
                    except (AttributeError, OSError):
                        pass
                if pending:
                    ready = pending
                else:
                    ready, _, _ = select.select(socks, [], [], 30)
                if not ready:
                    if time.time() - last > 900:
                        break
                    continue
                for s in ready:
                    other = upstream if s is client else client
                    try:
                        data = s.recv(65536)
                    except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                        continue
                    except OSError:
                        return
                    if not data:
                        return
                    last = time.time()
                    view = memoryview(data)
                    while view:
                        try:
                            sent = other.send(view)
                            view = view[sent:]
                        except (BlockingIOError, ssl.SSLWantWriteError, ssl.SSLWantReadError):
                            try:
                                select.select([], [other], [], 5)
                            except OSError:
                                return
                        except OSError:
                            return
        except OSError:
            if not handshook:
                try:
                    self._send_error_json(503, "语音信令端口未就绪（Asterisk WebSocket 未启动）")
                except OSError:
                    pass
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass

    # ---------------- GET ----------------
    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        if path == "/ws":
            # 网页电话信令代理必须先登录（同源 WebSocket 握手会带上会话 Cookie；API 脚本可用 Basic）
            if not self._require_auth():
                return
            return self._ws_proxy()
        if path in ("/simgo-ca.cer", "/simgo-ca.crt", "/simgo-ca.pem"):
            return self._serve_cert()
        # 登录页外壳、静态资源、Service Worker、manifest、会话状态：无需登录即可获取（不含任何敏感数据）
        if path in ("/", "/index.html"):
            return self._serve_static("index.html")
        if path.startswith("/static/"):
            return self._serve_static(path[len("/static/"):])
        if path == "/sw.js":
            return self._serve_static("sw.js", {"Service-Worker-Allowed": "/"})
        if path in ("/manifest.webmanifest", "/manifest.json"):
            return self._serve_static("manifest.webmanifest")
        if path == "/api/session":
            return self._send_json(api_session(self._check_auth()))
        if path == "/favicon.ico":
            return self._serve_static("icon-192.png")
        if not self._require_auth():
            return
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/api/status":
                return self._send_json(api_status())
            if path == "/api/webrtc/config":
                return self._send_json(api_webrtc_config())
            if path == "/api/calls":
                try:
                    limit = int((query.get("limit") or ["100"])[0])
                except ValueError:
                    limit = 100
                filt = (query.get("filter") or ["all"])[0]
                device = (query.get("device") or [""])[0].strip()
                device = device if core.DEVICE_RE.match(device) else ""
                return self._send_json({"ok": True, "calls": core.list_calls(filt, device, limit)})
            if path.startswith("/api/recordings/audio/"):
                return self._serve_audio(path[len("/api/recordings/audio/"):])
            if path == "/api/sms/threads":
                device = (query.get("device") or [""])[0].strip()
                device = device if core.DEVICE_RE.match(device) else None
                return self._send_json({"ok": True, "threads": core.list_sms_threads(device)})
            if path == "/api/sms/messages":
                number = core.norm_thread_key((query.get("number") or [""])[0])
                device = (query.get("device") or [""])[0].strip()
                device = device if core.DEVICE_RE.match(device) else None
                return self._send_json({
                    "ok": True, "number": number, "messages": core.list_sms_messages(number, device),
                })
            if path == "/api/notify/config":
                return self._send_json(api_notify_get())
            if path == "/api/notify/log":
                try:
                    limit = int((query.get("limit") or ["50"])[0])
                except ValueError:
                    limit = 50
                return self._send_json({"ok": True, "logs": core.get_notify_log(limit)})
            if path == "/api/push/config":
                return self._send_json(api_push_get())
            if path == "/api/oplog":
                device = (query.get("device") or [""])[0].strip()
                try:
                    limit = int((query.get("limit") or ["50"])[0])
                except ValueError:
                    limit = 50
                limit = max(1, min(limit, 200))
                if device == "discovery":
                    ent = _discovery_log_entry()
                    logs = [ent] if ent else []
                else:
                    logs = core.get_op_log(device or None, limit)
                    for lg in logs:
                        lg["source"] = "op"
                    if not device:
                        ent = _discovery_log_entry()
                        if ent:
                            logs.append(ent)
                            logs.sort(key=lambda x: x.get("ts", 0), reverse=True)
                            logs = logs[:limit]
                return self._send_json({"ok": True, "logs": logs})
            return self._send_error_json(404, "not found")
        except ApiError as exc:
            return self._send_error_json(exc.status, exc.message)
        except Exception as exc:
            print(f"[web] GET {self.path} failed: {exc!r}\n{traceback.format_exc()}", file=sys.stderr, flush=True)
            return self._send_error_json(500, "服务器内部错误")

    # ---------------- POST ----------------
    def do_POST(self):
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if path == "/api/login":
            return self._handle_login()
        if path == "/api/logout":
            return self._handle_logout()
        if not self._require_auth():
            self._discard_body()
            return
        data = self._read_json()
        if data is None:
            return
        try:
            if path == "/api/push/config":
                return self._send_json(api_push_config(data))
            if path == "/api/push/subscribe":
                return self._send_json(api_push_subscribe(data))
            if path == "/api/push/unsubscribe":
                return self._send_json(api_push_unsubscribe(data))
            if path == "/api/push/test":
                return self._send_json(api_push_test(data))
            if path == "/api/sms/send":
                device = str(data.get("device") or "").strip()
                if not core.DEVICE_RE.match(device):
                    raise ApiError(400, "请选择用于发送的号码卡（设备名不合法）")
                ids = [d["id"] for d in parse_devices(asterisk_cli("quectel show devices", timeout=4))]
                if device not in ids:
                    raise ApiError(400, f"号码卡 {device} 不存在（当前设备: {', '.join(ids) if ids else '无'}）")
                return self._send_json(core.send_sms(device, data.get("to", ""), data.get("text", "")))
            if path == "/api/sms/read":
                number = core.norm_thread_key(str(data.get("number") or ""))
                if not number:
                    raise ApiError(400, "缺少号码")
                updated = core.mark_sms_read(number)
                return self._send_json({"ok": True, "updated": updated})
            if path == "/api/sms/delete":
                ids = data.get("ids") if isinstance(data.get("ids"), list) else []
                numbers = data.get("numbers") if isinstance(data.get("numbers"), list) else []
                if not ids and data.get("id") is not None:
                    ids = [data.get("id")]
                if not numbers and data.get("number"):
                    numbers = [data.get("number")]
                deleted = core.delete_sms(ids=ids, numbers=numbers)
                return self._send_json({"ok": True, "deleted": deleted})
            if path == "/api/calls/delete":
                ids = data.get("ids")
                if not isinstance(ids, list) or not ids:
                    raise ApiError(400, "缺少要删除的记录")
                res = core.delete_calls(ids)
                res["ok"] = True
                return self._send_json(res)
            if path == "/api/calls/seen":
                ids = data.get("ids") if isinstance(data.get("ids"), list) else None
                device = str(data.get("device") or "").strip() or None
                updated = core.mark_calls_seen(ids=ids, device=device, all_=bool(data.get("all")))
                return self._send_json({"ok": True, "updated": updated})
            if path == "/api/recordings/delete":
                return self._send_json(core.delete_recording(data.get("call_id")))
            if path == "/api/sim/power":
                res = api_sim_power(data.get("device"), bool(data.get("on")))
                return self._send_json(res)
            if path == "/api/sim/data":
                res = api_sim_data(data.get("device"), bool(data.get("on")))
                return self._send_json(res)
            if path == "/api/sim/traffic/sample":
                device = str(data.get("device") or "").strip()
                ok, summary, detail = sample_traffic(device, force=True)
                invalidate_status_cache()
                return self._send_json({"ok": ok, "message": detail, "traffic": summary, "device": device})
            if path == "/api/sim/traffic/reset":
                device = str(data.get("device") or "").strip()
                ok, summary, detail = reset_traffic_counter(device)
                return self._send_json({"ok": ok, "message": detail, "traffic": summary, "device": device})
            if path == "/api/sim/alias":
                device = str(data.get("device") or "").strip()
                if not core.DEVICE_RE.match(device):
                    raise ApiError(400, "设备名不合法")
                alias = core.set_sim_alias(device, str(data.get("alias") or ""))
                invalidate_status_cache()
                return self._send_json({"ok": True, "alias": alias})
            if path == "/api/notify/config":
                return self._send_json(api_notify_save(data))
            if path == "/api/notify/test":
                return self._send_json(api_notify_test(data))
            if path == "/api/notify/preview":
                res = core.preview_template(
                    str(data.get("event") or "sms_in"),
                    str(data.get("device") or ""),
                    str(data.get("title") or ""),
                    str(data.get("body") or ""),
                )
                return self._send_json(res)
            return self._send_error_json(404, "not found")
        except ApiError as exc:
            return self._send_error_json(exc.status, exc.message)
        except Exception as exc:
            print(f"[web] POST {self.path} failed: {exc!r}\n{traceback.format_exc()}", file=sys.stderr, flush=True)
            return self._send_error_json(500, "服务器内部错误")

    # ---------------- 静态文件 / 录音 ----------------
    def _serve_cert(self):
        """下载本机 TLS 证书（公钥证书，无需登录），供手机安装并信任：
        iPhone 用 HTTP 入口打开 http://<NAS>:8088/simgo-ca.cer，iOS 会提示下载描述文件。
        返回 DER 编码、application/x-x509-ca-cert，旧版 iOS 也能直接识别安装。"""
        try:
            # 4.2 起自签模式为「本地 CA (ca.pem) + 服务器证书 (asterisk.pem)」，下载 CA 给手机安装信任；
            # 兼容旧目录或用户挂载的外部证书：没有 ca.pem 时退回 asterisk.pem。
            cert_file = CERT_DIR / "ca.pem"
            if not cert_file.is_file():
                cert_file = CERT_DIR / "asterisk.pem"
            pem = cert_file.read_text(encoding="ascii")
            der = ssl.PEM_cert_to_DER_cert(pem)
        except Exception:
            return self._send_error_json(404, "未找到 TLS 证书")
        self._send_bytes(200, der, "application/x-x509-ca-cert", {
            "Content-Disposition": 'inline; filename="simgo-ca.cer"',
            "Cache-Control": "no-store",
        })

    def _serve_static(self, rel, extra_headers=None):
        if not rel or "/" in rel or "\\" in rel or ".." in rel:
            return self._send_error_json(404, "not found")
        try:
            base = STATIC_DIR.resolve()
            path = (STATIC_DIR / rel).resolve()
            if path.parent != base or not path.is_file():
                return self._send_error_json(404, "not found")
            body = path.read_bytes()
        except OSError:
            return self._send_error_json(404, "not found")
        ctype = STATIC_TYPES.get(path.suffix.lower(), "application/octet-stream")
        headers = {"Cache-Control": "no-cache"}
        if extra_headers:
            headers.update(extra_headers)
        self._send_bytes(200, body, ctype, headers)

    def _serve_audio(self, name):
        name = urllib.parse.unquote(name)
        src = core.safe_recording_path(name)
        if src is None:
            return self._send_error_json(404, "录音不存在或已被删除")
        path = src
        ext = src.suffix.lower().lstrip(".")
        if ext not in core.PLAYABLE_EXTS:
            converted = core.convert_recording(src)
            if converted is None:
                return self._send_error_json(
                    415,
                    f"该录音为 {ext} 格式，浏览器无法直接播放（请把 .env 的 REC_FORMAT 改为 wav 后重新录音，或下载后本地转码）",
                )
            path = converted
        ctype = AUDIO_TYPES.get(path.suffix.lower().lstrip("."), "application/octet-stream")
        try:
            size = path.stat().st_size
            handle = path.open("rb")
        except OSError:
            return self._send_error_json(404, "录音读取失败")

        with handle:
            start, end = 0, max(size - 1, 0)
            status = 200
            range_header = self.headers.get("Range")
            if range_header:
                m = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip())
                if m:
                    try:
                        first, last = m.group(1), m.group(2)
                        if first == "" and last:
                            length = int(last)
                            start = max(0, size - length)
                            end = size - 1
                        else:
                            start = int(first) if first else 0
                            end = int(last) if last else size - 1
                    except (ValueError, OverflowError):
                        # 超长数字等异常 Range：忽略该头，按完整文件 200 返回
                        start, end, status = 0, max(size - 1, 0), 200
                    else:
                        if start > end or start >= size:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        end = min(end, size - 1)
                        status = 206
            length = (end - start + 1) if size else 0
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass


def _serve_https():
    cert = CERT_DIR / "asterisk.pem"
    key = CERT_DIR / "asterisk.key"
    if not https_available():
        print("[web] 未找到 TLS 证书，HTTPS 网页电话入口未启用", flush=True)
        return
    try:
        httpd = ThreadingHTTPServer(("0.0.0.0", WEB_HTTPS_PORT), Handler)
        httpd.daemon_threads = True
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    except Exception as exc:
        print(f"[web] HTTPS 启动失败: {exc!r}", file=sys.stderr, flush=True)
        return
    print(f"[web] SimGo 控制台 HTTPS 已启动: https://0.0.0.0:{WEB_HTTPS_PORT} （网页电话请用此入口）", flush=True)
    try:
        httpd.serve_forever()
    except Exception as exc:
        print(f"[web] HTTPS 服务异常退出: {exc!r}", file=sys.stderr, flush=True)


def main():
    core.init_db()
    for name, target in (
        ("simgo-https", _serve_https),
        ("simgo-notify", notify_worker),
        ("simgo-cdr", cdr_sync_worker),
        ("simgo-monitor", monitor_worker),
        ("simgo-traffic", traffic_worker),
        ("simgo-signal", signal_worker),
    ):
        try:
            threading.Thread(target=target, name=name, daemon=True).start()
        except Exception as exc:
            print(f"[web] 线程 {name} 启动失败: {exc!r}", file=sys.stderr, flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), Handler)
    server.daemon_threads = True
    print(f"[web] SimGo 控制台已启动: http://0.0.0.0:{WEB_PORT} （用户 {WEB_USER}）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
