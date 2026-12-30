#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收短信钩子：由 Asterisk 拨号计划 [incoming-mobile] 的 sms 分支调用。

用法：sms_hook.py "<发送方>" "<SMS_BASE64>" "<设备名>"
  发送方推荐传 "b64:<base64>"（拨号计划用 BASE64_ENCODE 编码，避免中文/字母发送方被白名单误删）；
  也兼容旧的明文发送方。参数先解码清洗后再入库与通知，shell 侧不会接触原始内容。
1) 把收到的短信写入 SQLite（未读 read=0，与 Web 控制台共用同一个库）
2) 触发通知事件 sms_in（Bark / Webhook，按 SQLite 中的通知配置）
在拨号计划里用 `&` 放后台执行，不阻塞短信流程。
"""

import base64
import sys

import core


def decode_caller_arg(value):
    """解码发送方参数：'b64:<base64>' 按 Base64(UTF-8) 还原，其余按字面值。
    仅去除控制字符并截断到 64 字符，保留中文/字母发送方 ID。"""
    v = (value or "").strip()
    if v.startswith("b64:"):
        try:
            v = base64.b64decode(v[4:], validate=True).decode("utf-8", errors="replace")
        except Exception:
            v = ""
    v = "".join(ch for ch in v if ch.isprintable())
    return v.strip()[:64]


def decode_sms(b64_content):
    raw = base64.b64decode((b64_content or "").strip())
    for encoding in ("utf-8", "utf-16"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def main():
    if len(sys.argv) < 3:
        print("Usage: sms_hook.py <caller|b64:base64> <base64_message> [device]", file=sys.stderr)
        return 1
    caller = decode_caller_arg(sys.argv[1])
    b64_content = sys.argv[2]
    device = (sys.argv[3] if len(sys.argv) > 3 else "").strip() or "quectel0"
    try:
        body = decode_sms(b64_content).strip()
    except Exception as exc:
        print(f"[sms_hook] decode failed: {exc}", file=sys.stderr)
        return 1
    number = core.norm_number(caller) or caller or "unknown"
    try:
        core.init_db()
        core.insert_sms_in(number, body, device, raw=caller)
    except Exception as exc:
        print(f"[sms_hook] insert failed: {exc}", file=sys.stderr)
        return 1
    print(f"[sms_hook] saved sms from {number} ({len(body)} chars) device={device}", flush=True)
    try:
        core.dispatch_event("sms_in", device, {"peer": number, "sms_text": body})
    except Exception as exc:
        print(f"[sms_hook] notify failed: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
