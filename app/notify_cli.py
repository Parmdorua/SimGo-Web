#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""来电振铃通知 CLI（由 Asterisk 拨号计划 [incoming-mobile] 的 s 分支调用）。

用法：notify_cli.py call_ringing "<通道名>" "<主叫号码>"
把事件交给共享通知引擎（core.dispatch_event），按 SQLite 中的通知配置推送到 Bark / Webhook。
在拨号计划里用 `&` 放到后台执行，不阻塞来电振铃流程。
"""

import re
import sys

import core


def main():
    if len(sys.argv) < 4:
        print("Usage: notify_cli.py call_ringing <channel> <caller>", file=sys.stderr)
        return 1
    event = sys.argv[1]
    channel = sys.argv[2]
    caller = sys.argv[3]
    m = re.search(r"Quectel/(quectel\d+)", channel or "")
    device = m.group(1) if m else ""
    peer = core.norm_number(caller) or (caller or "").strip()
    try:
        core.dispatch_event(event, device, {"peer": peer, "call_status": "振铃中"})
    except Exception as exc:  # dispatch_event 内部已兜底，这里仅防御
        print(f"[notify_cli] failed: {exc!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
