#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Asterisk 配置模板渲染：按占位符做字面量替换（仅标准库）。

用法：render_config.py <模板路径> <输出路径>

值全部从环境变量读取，使用 str.replace 而不是外部 sed：
密码 / Token 里的 &、|、\\、换行等字符不会被 sed 当作特殊语法，
既不会破坏生成的配置，也不会把额外行注入 Asterisk 配置。
"""

import os
import sys

# 占位符 -> 环境变量名
PLACEHOLDERS = (
    ("__PJSIP_EXTEN__", "PJSIP_EXTEN"),
    ("__PJSIP_WEB_EXTEN__", "PJSIP_WEB_EXTEN"),
    ("__WEB_SIP_SECRET__", "WEB_SIP_SECRET"),
    ("__PJSIP_SECRET__", "PJSIP_SECRET"),
    ("__LOCAL_NET__", "LOCAL_NET"),
    ("__EXTERNAL_MEDIA_ADDRESS__", "EXTERNAL_MEDIA_ADDRESS"),
    ("__AT_PORT__", "AT_PORT"),
    ("__ALSA_DEV__", "ALSA_DEV"),
    ("__TG_BOT_TOKEN__", "TG_BOT_TOKEN"),
    ("__TG_CHAT_ID__", "TG_CHAT_ID"),
    ("__TG_SOCKS5_PROXY__", "TG_SOCKS5_PROXY"),
    ("__WECHAT_WORK_API__", "WECHAT_WORK_API"),
    ("__WECHAT_WORK_TOKEN__", "WECHAT_WORK_TOKEN"),
    ("__WECHAT_WORK_TO__", "WECHAT_WORK_TO"),
    ("__REC_FORMAT__", "REC_FORMAT"),
)


def render_text(text, env=None):
    """把 text 中的占位符替换为 env 中对应环境变量的值（缺失按空串处理）。"""
    source = os.environ if env is None else env
    for placeholder, env_name in PLACEHOLDERS:
        text = text.replace(placeholder, source.get(env_name, "") or "")
    return text


def render_file(src, dst, env=None):
    with open(src, "r", encoding="utf-8") as fh:
        text = fh.read()
    out = render_text(text, env=env)
    with open(dst, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(out)
    return out


def main(argv):
    if len(argv) != 3:
        print("用法: render_config.py <模板路径> <输出路径>", file=sys.stderr)
        return 2
    render_file(argv[1], argv[2])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
