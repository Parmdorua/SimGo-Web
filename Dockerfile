# =====================================================================
# SimGo Dockerfile（参考构建：基于上游 SimGo 2.0 镜像叠加本仓库文件）
#
# 基础镜像 ghcr.io/myleo1/simgo:2.0 提供 Asterisk 20 + chan_quectel-lts（含 UAC/ALSA 支持）。
# 上游源码与基础镜像：https://github.com/myleo1/SimGo（GPL-2.0）
#
# 若上游镜像不可用，可直接使用 Release 提供的 simgo-ec20-4.4.tar，无需自行构建。
#
# 叠加内容：Web 控制台（拨号/通话/录音/短信/仪表盘）、网页 WebRTC 电话、PWA + Web Push、
#           页内登录、模组自动识别与多卡、本地 CA + 服务器证书自动生成、通知脚本与配置模板。
# =====================================================================
FROM ghcr.io/myleo1/simgo:2.0

# 通知脚本（scripts/telegram_bot.py 等）依赖系统包 python3-requests（上游基础镜像已带，这里显式声明以免被精简掉）
RUN apt-get update && apt-get install -y --no-install-recommends python3-requests && rm -rf /var/lib/apt/lists/*
# Web 控制台与网页电话（仅 Python 标准库，无额外 pip 依赖）
COPY app/ /app/
# Asterisk 配置模板（拨号计划、PJSIP/WebRTC 分机、CDR、Quectel 驱动配置等）
COPY config/cdr.conf config/contacts.csv.example config/extensions.conf config/extensions_custom.conf \
     config/modules.conf config/pjsip.conf config/quectel.conf config/rtp.conf \
     /etc/asterisk/templates/
# Asterisk 内置 HTTP/WebSocket 服务（承载 PJSIP 网页电话的 WS，仅 127.0.0.1:52061）
COPY config/http.conf /etc/asterisk/http.conf
# 通知与维护脚本（Telegram、Bark/Webhook、录音归档、看门狗等）
COPY scripts/ /etc/asterisk/scripts/
# 启动脚本（渲染配置、启动 Web 控制台与 Asterisk）
COPY start.sh /start.sh
COPY init-ec20.sh /init-ec20.sh

RUN chmod +x /init-ec20.sh /start.sh \
        /app/server.py /app/core.py /app/webpush.py /app/sms_hook.py /app/notify_cli.py /app/discover_modems.py /app/render_config.py \
        /etc/asterisk/scripts/*.sh /etc/asterisk/scripts/*.py && \
    mkdir -p /var/lib/simgo /etc/asterisk/certs

ENTRYPOINT ["/init-ec20.sh"]
