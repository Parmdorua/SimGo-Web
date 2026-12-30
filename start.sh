#!/bin/bash
set -e

TEMPLATE_DIR="/etc/asterisk/templates"
CONFIG_DIR="/etc/asterisk"
SCRIPT_DIR="/etc/asterisk/scripts"

# 1. 初始化目录和文件
mkdir -p /var/log/asterisk/cdr-csv
mkdir -p /var/spool/asterisk/monitor
mkdir -p /var/lib/simgo

# 录音格式（wav49 默认，推荐在 .env 里设 REC_FORMAT=wav 以便浏览器直接播放）
REC_FORMAT="${REC_FORMAT:-wav49}"
# 自动录音总开关（.env 里配置，关闭时移除拨号计划中的录音区间）
RECORDING_ENABLED="${RECORDING_ENABLED:-yes}"

# 网页 WebRTC 分机的 SIP 密码：由 PJSIP_SECRET 单向派生（与 /app/server.py 的算法一致），
# 不额外写进 .env、不落盘、不进镜像；只渲染进运行时的 pjsip.conf。
WEB_SIP_SECRET=$(printf '%s' "${PJSIP_SECRET}:webrtc" | sha256sum | cut -c1-32)

# 1.5 自动识别 Quectel 模组（3.7）：
#   容器挂载 /dev + cgroup 放行 188/116 后，自动扫描所有 ttyUSB（按 USB VID=2c7c + AT/AT+CGMI 应答确认 AT 口）
#   并匹配 UAC 声卡，得到 AT 端口与 ALSA 设备；无需在 .env/compose 里写死 ttyUSB 编号。
#   AUTO_DISCOVER_MODEMS=0 可关闭自动识别（回到 .env 的 AT_PORT/ALSA_DEV 旧方式）。
AUTO_DISCOVER_MODEMS="${AUTO_DISCOVER_MODEMS:-1}"
MODEM_AT=()
MODEM_ALSA=()
if [ "$AUTO_DISCOVER_MODEMS" != "0" ] && [ -f /app/discover_modems.py ]; then
    # 清掉可能存在的旧结果，避免读到上次启动的残留
    rm -f /run/simgo_modems.env
    if python3 -u /app/discover_modems.py --out /run/simgo_modems.env; then
        # shellcheck disable=SC1091
        . /run/simgo_modems.env
        if [ "${DISCOVERED_COUNT:-0}" -ge 1 ] 2>/dev/null; then
            for i in 0 1 2 3; do
                vname="MODEM${i}_AT"
                sname="MODEM${i}_ALSA"
                vval="${!vname}"
                sval="${!sname}"
                if [ -n "$vval" ] && [ -n "$sval" ]; then
                    MODEM_AT[$i]="$vval"
                    MODEM_ALSA[$i]="$sval"
                fi
            done
        fi
    else
        echo "[simgo] 自动识别未找到可用模组，尝试回退到 .env 的 AT_PORT/ALSA_DEV（如已填写）"
    fi
fi
if [ "$AUTO_DISCOVER_MODEMS" = "0" ]; then
    echo "[simgo] AUTO_DISCOVER_MODEMS=0：跳过自动识别，使用 .env 的 AT_PORT/ALSA_DEV"
fi
# 未被自动识别到的卡按 .env 旧写法补齐（兼容旧配置；自动识别已有结果的卡以识别结果为准）
if [ -z "${MODEM_AT[0]:-}" ] && [ -n "${AT_PORT:-}" ] && [ -n "${ALSA_DEV:-}" ]; then
    MODEM_AT[0]="$AT_PORT"
    MODEM_ALSA[0]="$ALSA_DEV"
fi
for idx in 1 2 3; do
    pv="AT_PORT_${idx}"
    av="ALSA_DEV_${idx}"
    pval="${!pv}"
    aval="${!av}"
    if [ -z "${MODEM_AT[$idx]:-}" ] && [ -n "$pval" ] && [ -n "$aval" ]; then
        MODEM_AT[$idx]="$pval"
        MODEM_ALSA[$idx]="$aval"
    fi
done
if [ -z "${MODEM_AT[0]:-}" ] || [ -z "${MODEM_ALSA[0]:-}" ]; then
    echo "[simgo] ERROR: 没有识别到 Quectel 模组（AT 口 + UAC 声卡），.env 也没有可用的 AT_PORT/ALSA_DEV。" >&2
    echo "[simgo] 排查: 1) docker logs simgo 看 [simgo] 自动识别 开头的日志；" >&2
    echo "[simgo]       2) 确认 compose 里有 /dev:/dev 挂载与 device_cgroup_rules（188/116）；" >&2
    echo "[simgo]       3) 宿主机 ls /dev/ttyUSB* 与 cat /proc/asound/cards 是否存在 EC20 的串口与声卡。" >&2
    exit 1
fi
AT_PORT="${MODEM_AT[0]}"
ALSA_DEV="${MODEM_ALSA[0]}"
echo "[simgo] 将使用: quectel0 AT=${MODEM_AT[0]} ALSA=${MODEM_ALSA[0]}"
for idx in 1 2 3; do
    if [ -n "${MODEM_AT[$idx]:-}" ] && [ -n "${MODEM_ALSA[$idx]:-}" ]; then
        echo "[simgo] 将使用: quectel${idx} AT=${MODEM_AT[$idx]} ALSA=${MODEM_ALSA[$idx]}"
    fi
done

# 2. 渲染配置模板（/app/render_config.py 做字面量替换，避免 sed 把密码/Token 里的 & | \\ 等字符当特殊语法）
export PJSIP_EXTEN PJSIP_SECRET LOCAL_NET EXTERNAL_MEDIA_ADDRESS AT_PORT ALSA_DEV REC_FORMAT
export TG_BOT_TOKEN TG_CHAT_ID TG_SOCKS5_PROXY WECHAT_WORK_API WECHAT_WORK_TOKEN WECHAT_WORK_TO
export WEB_SIP_SECRET
PJSIP_WEB_EXTEN="${PJSIP_EXTEN}-web"
export PJSIP_WEB_EXTEN
render_config() {
    python3 /app/render_config.py "${TEMPLATE_DIR}/$1" "${CONFIG_DIR}/$2"
}

render_config pjsip.conf pjsip.conf
render_config extensions.conf extensions.conf
render_config extensions_custom.conf extensions_custom.conf
render_config quectel.conf quectel.conf
# 多卡：第 1 张（[quectel0]）已用 AT_PORT / ALSA_DEV 渲染；quectel1..3 按自动识别结果（或 .env 的
# AT_PORT_1/ALSA_DEV_1 …）追加对应的 [quectelN] 配置节；没有的卡跳过。
for idx in 1 2 3; do
    if [ -n "${MODEM_AT[$idx]:-}" ] && [ -n "${MODEM_ALSA[$idx]:-}" ]; then
        cat >> "${CONFIG_DIR}/quectel.conf" <<EOF

[quectel${idx}]
data=${MODEM_AT[$idx]}
quec_uac=1
alsadev=${MODEM_ALSA[$idx]}
EOF
    fi
done
render_config modules.conf modules.conf
render_config rtp.conf rtp.conf
render_config cdr.conf cdr.conf

# 自动录音关闭时，删除拨号计划中的录音区间（含标记注释行）
if [ "${RECORDING_ENABLED}" != "yes" ]; then
    sed -i '/; SIMGO_REC_OUT_BEGIN/,/; SIMGO_REC_OUT_END/d' "${CONFIG_DIR}/extensions_custom.conf"
    sed -i '/; SIMGO_REC_IN_BEGIN/,/; SIMGO_REC_IN_END/d' "${CONFIG_DIR}/extensions_custom.conf"
fi

# bot.conf 模板在 scripts/ 目录，渲染到 /etc/asterisk/bot.conf
python3 /app/render_config.py "${SCRIPT_DIR}/bot.conf" "${CONFIG_DIR}/bot.conf"

# 动态追加企业微信配置到 bot.conf（未填写则跳过）
if [ -n "${WECHAT_WORK_API}" ] && [ -n "${WECHAT_WORK_TOKEN}" ] && [ -n "${WECHAT_WORK_TO}" ]; then
    cat >> "${CONFIG_DIR}/bot.conf" <<EOF

WECHAT_WORK_API=${WECHAT_WORK_API}
WECHAT_WORK_TOKEN=${WECHAT_WORK_TOKEN}
WECHAT_WORK_TO=${WECHAT_WORK_TO}
EOF
fi

# 3. 启动 Web 控制台（后台，端口由 .env 的 WEB_PORT 决定，默认 8088）
python3 -u /app/server.py &

# 4. 启动 Telegram Bot（后台，仅在配置了 TG_BOT_TOKEN 时）
if [ -n "${TG_BOT_TOKEN}" ]; then
    python3 "${SCRIPT_DIR}/telegram_bot.py" &
fi

# 5. 启动 Asterisk（前台，作为主进程）
asterisk -f -vvv
