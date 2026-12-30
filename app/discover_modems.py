#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SimGo 3.7 模组自动发现（启动时由 /start.sh 调用，不依赖第三方库）。

识别规则（三重校验，不会把 UPS/U盘/硬盘/Zigbee 等 USB 设备误认成模组）：
  1. 只保留 /sys/class/tty/ttyUSB* 中 USB 设备 idVendor == 2c7c（Quectel）的串口；
  2. 对每个候选串口发 AT 与 AT+CGMI：必须返回 OK，且厂商名含 Quectel（排除 NMEA/GPS/DIAG 等非 AT 口）；
  3. 声卡：/sys/class/sound/card* 沿 USB 父设备匹配同一个 idVendor=2c7c，得到 ALSA 设备 hw:CARD=<id>,DEV=0；
     若 sysfs 匹配不到，再回退解析 /proc/asound/cards 中含 Quectel/EC20 的条目。
结果按 USB 物理路径排序后写入 --out（默认 /run/simgo_modems.env，key=value），同时打印到标准输出（docker logs 可见）。

测试用环境变量：SIMGO_SYS_ROOT（默认 /sys）、SIMGO_DEV_ROOT（默认 /dev）、SIMGO_PROC_ASOUND（默认 /proc/asound/cards）。
"""
import argparse
import glob
import os
import re
import select
import sys
import time

try:
    import termios  # Linux；Windows 上仅用于单测纯逻辑，不需要真实串口
except Exception:  # pragma: no cover
    termios = None

QUECTEL_VID = "2c7c"
LOG_PATH = os.environ.get("SIMGO_DISCOVERY_LOG") or "/var/lib/simgo/discovery.log"


def log(msg):
    """打印到容器 stdout（docker logs），同时追加到 discovery.log 供仪表盘“操作反馈日志”读取。"""
    print(msg, flush=True)
    try:
        d = os.path.dirname(LOG_PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + str(msg) + "\n")
    except Exception:
        pass


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def usb_parent_of(path):
    """从 USB interface / sound card 的 device 路径向上找到含 idVendor 的 USB 设备目录。"""
    try:
        cur = os.path.realpath(path)
    except Exception:
        return None
    for _ in range(10):
        if os.path.isfile(os.path.join(cur, "idVendor")):
            return cur
        nxt = os.path.dirname(cur)
        if nxt == cur:
            break
        cur = nxt
    return None


def find_quectel_usb_ports(sys_root="/sys", dev_root="/dev"):
    """扫描 ttyUSB*，只保留 Quectel(VID 2c7c) 设备；返回按 USB 路径排序的分组列表。"""
    groups = {}
    for link in sorted(glob.glob(os.path.join(sys_root, "class", "tty", "ttyUSB*"))):
        devpath = os.path.join(link, "device")
        if not os.path.exists(devpath):
            continue
        iface = os.path.realpath(devpath)
        usbdir = usb_parent_of(iface)
        if not usbdir:
            continue
        vid = read_text(os.path.join(usbdir, "idVendor")).lower()
        if vid != QUECTEL_VID:
            continue
        ifnum = read_text(os.path.join(iface, "bInterfaceNumber"))
        name = os.path.basename(link)
        groups.setdefault(usbdir, []).append({
            "ifnum": ifnum,
            "name": name,
            "dev": dev_root.rstrip("/") + "/" + name,
        })
    out = []
    for usbdir in sorted(groups.keys(), key=lambda p: os.path.basename(p)):
        ttys = sorted(groups[usbdir], key=lambda x: (x["ifnum"], x["name"]))
        out.append({
            "usbdir": os.path.realpath(usbdir),
            "usb_name": os.path.basename(usbdir),
            "vid": read_text(os.path.join(usbdir, "idVendor")).lower(),
            "pid": read_text(os.path.join(usbdir, "idProduct")).lower(),
            "product": read_text(os.path.join(usbdir, "product")),
            "serial": read_text(os.path.join(usbdir, "serial")),
            "ttys": ttys,
        })
    return out


def find_sound_cards(sys_root="/sys"):
    """返回 /sys/class/sound/card* 列表：[{num, id, usbdir, vid}]，按卡号排序。"""
    cards = []
    paths = glob.glob(os.path.join(sys_root, "class", "sound", "card*"))
    paths.sort(key=lambda p: int(re.sub(r"[^0-9]", "", os.path.basename(p)) or 0))
    for link in paths:
        num = re.sub(r"[^0-9]", "", os.path.basename(link))
        card_id = read_text(os.path.join(link, "id"))
        devlink = os.path.join(link, "device")
        usbdir = usb_parent_of(devlink) if os.path.exists(devlink) else None
        cards.append({
            "num": num,
            "id": card_id,
            "usbdir": os.path.realpath(usbdir) if usbdir else "",
            "vid": read_text(os.path.join(usbdir, "idVendor")).lower() if usbdir else "",
        })
    return cards


def parse_proc_asound_cards(text):
    """解析 /proc/asound/cards 中含 Quectel/EC20 的声卡：[{num, id}]。"""
    cards = []
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^\s*(\d+)\s+\[([^\]]+)\]\s*:\s*(.*)$", line)
        if not m:
            continue
        num, cid, desc = m.group(1), m.group(2).strip(), m.group(3)
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        blob = (desc + " " + nxt).lower()
        if "quectel" in blob or "ec20" in blob or "ec25" in blob:
            cards.append({"num": num, "id": cid.split()[0] if cid else ""})
    return cards


def _at_cmd(fd, cmd, timeout=1.0):
    try:
        os.write(fd, (cmd + "\r\n").encode("ascii"))
    except Exception:
        return ""
    buf = b""
    end = time.time() + timeout
    while time.time() < end:
        remain = max(0.0, end - time.time())
        try:
            r, _, _ = select.select([fd], [], [], min(remain, 0.2))
        except Exception:
            break
        if not r:
            continue
        try:
            chunk = os.read(fd, 4096)
        except Exception:
            break
        if not chunk:
            break
        buf += chunk
        if b"OK" in buf or b"ERROR" in buf:
            time.sleep(0.03)
            try:
                while True:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    buf += chunk
            except Exception:
                pass
            break
    return buf.decode("latin-1", "ignore")


def _open_serial(path):
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        attrs = termios.tcgetattr(fd)
        iflag, oflag, cflag, lflag, _, _, cc = attrs
        cflag &= ~(termios.CSIZE | termios.PARENB | termios.CSTOPB | getattr(termios, "CRTSCTS", 0))
        cflag |= termios.CS8 | termios.CREAD | termios.CLOCAL
        cc = list(cc)
        cc[termios.VMIN] = 0
        cc[termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW,
                          [0, 0, cflag, 0, termios.B115200, termios.B115200, cc])
        termios.tcflush(fd, termios.TCIOFLUSH)
    except Exception:
        os.close(fd)
        raise
    return fd


def probe_at_port(dev_path, timeout=1.0):
    """发 AT / AT+CGMI / AT+GMM，返回 (ok, model, detail)。"""
    if not os.path.exists(dev_path):
        return False, "", "设备节点不存在"
    try:
        fd = _open_serial(dev_path)
    except Exception as exc:
        return False, "", "打开失败: " + str(exc)
    try:
        r1 = _at_cmd(fd, "AT", timeout)
        if "OK" not in r1:
            return False, "", "AT 无 OK 应答"
        r2 = _at_cmd(fd, "AT+CGMI", timeout)
        if "quectel" not in r2.lower():
            return False, "", "AT+CGMI 厂商不是 Quectel"
        model = ""
        r3 = _at_cmd(fd, "AT+GMM", timeout)
        for line in r3.splitlines():
            s = line.strip()
            if s and s.upper() != "OK" and not s.upper().startswith("AT"):
                model = s
                break
        return True, model, "OK"
    finally:
        try:
            os.close(fd)
        except Exception:
            pass


def write_kv(path, values):
    lines = ["# generated by discover_modems.py"]
    for k, v in values:
        lines.append("%s=%s" % (k, v))
    data = "\n".join(lines) + "\n"
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except Exception as exc:
        log("[simgo] 自动识别: 写 %s 失败: %s" % (path, exc))


def run_discovery(out_path, sys_root=None, dev_root=None, asound_path=None, probe=None):
    sys_root = sys_root or os.environ.get("SIMGO_SYS_ROOT") or "/sys"
    dev_root = dev_root or os.environ.get("SIMGO_DEV_ROOT") or "/dev"
    asound_path = asound_path or os.environ.get("SIMGO_PROC_ASOUND") or "/proc/asound/cards"
    probe = probe or probe_at_port
    ports = find_quectel_usb_ports(sys_root, dev_root)
    if not ports:
        log("[simgo] 自动识别: 未发现 Quectel 模组（/sys/class/tty 下没有 VID=2c7c 的 ttyUSB；"
              "请确认 compose 已挂载 /dev:/dev 并放行 cgroup 设备 188/116）")
        write_kv(out_path, [("DISCOVERED_COUNT", 0)])
        return 1
    cards = find_sound_cards(sys_root)
    proc_cards = []
    if os.path.isfile(asound_path):
        proc_cards = parse_proc_asound_cards(read_text(asound_path))
    used_cards = set()
    modems = []
    for p in ports:
        at_dev, model, fails = "", "", []
        for t in p["ttys"]:
            ok, mdl, detail = probe(t["dev"])
            if ok:
                at_dev, model = t["dev"], mdl
                break
            fails.append("%s(%s)" % (t["dev"], detail))
        if not at_dev:
            log("[simgo] 自动识别: USB %s (%s:%s) 的串口都没有响应 Quectel AT: %s"
                % (p["usb_name"], p["vid"], p["pid"], "; ".join(fails) or "无候选串口"))
            continue
        card = None
        for c in cards:
            if c["usbdir"] == p["usbdir"] and c["id"] and c["num"] not in used_cards:
                card = c
                break
        # 回退：sysfs 里完全没有 Quectel 声卡时，才按 /proc/asound/cards 的描述文字匹配（避免抢别的卡的声卡）
        if card is None and not any(c.get("vid") == QUECTEL_VID for c in cards):
            for c in proc_cards:
                if c["num"] in used_cards:
                    continue
                card = {"num": c["num"], "id": c["id"]}
                break
        if card is None:
            log("[simgo] 自动识别: USB %s 找到 AT 口 %s，但没找到对应的 Quectel UAC 声卡（/sys/class/sound 与 %s 均未匹配），已跳过该卡"
                  % (p["usb_name"], at_dev, asound_path))
            continue
        used_cards.add(card["num"])
        alsa = ("hw:CARD=%s,DEV=0" % card["id"]) if card.get("id") else ("hw:%s,0" % card["num"])
        modems.append({"at": at_dev, "alsa": alsa, "usb": p["usb_name"], "model": model or p["product"]})
    if not modems:
        log("[simgo] 自动识别: 找到 Quectel USB 设备但没有任何一张卡同时具备 AT 口与声卡，识别失败")
        write_kv(out_path, [("DISCOVERED_COUNT", 0)])
        return 1
    if len(modems) > 4:
        log("[simgo] 自动识别: 发现 %d 张卡，仅启用前 4 张（quectel0..quectel3）" % len(modems))
        modems = modems[:4]
    kv = [("DISCOVERED_COUNT", len(modems))]
    for i, m in enumerate(modems):
        kv.extend([
            ("MODEM%d_AT" % i, m["at"]),
            ("MODEM%d_ALSA" % i, m["alsa"]),
            ("MODEM%d_USB" % i, m["usb"]),
            ("MODEM%d_MODEL" % i, m["model"] or "Quectel"),
        ])
        log("[simgo] 自动识别: quectel%d ← AT=%s 声卡=%s（%s，USB %s）"
              % (i, m["at"], m["alsa"], m["model"] or "Quectel", m["usb"]))
    log("[simgo] 自动识别完成: 共 %d 张卡" % len(modems))
    write_kv(out_path, kv)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="SimGo 自动发现 Quectel 模组")
    ap.add_argument("--out", default="/run/simgo_modems.env", help="输出 key=value 文件（默认 /run/simgo_modems.env）")
    ap.add_argument("--log", default="", help="自动识别日志文件（默认 /var/lib/simgo/discovery.log，可用 SIMGO_DISCOVERY_LOG 覆盖）")
    args = ap.parse_args(argv)
    if args.log:
        global LOG_PATH
        LOG_PATH = args.log
    try:
        return run_discovery(args.out)
    except Exception as exc:
        log("[simgo] 自动识别异常: %s" % exc)
        write_kv(args.out, [("DISCOVERED_COUNT", 0)])
        return 1


if __name__ == "__main__":
    sys.exit(main())
