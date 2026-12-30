#!/bin/bash
set -e

# 必填环境变量检查：缺失时直接报错退出，避免渲染出空配置
# 3.7 起 AT_PORT / ALSA_DEV 改为可选项：启动时由 /app/discover_modems.py 自动识别，识别不到才回退到这两个变量
for v in PJSIP_EXTEN PJSIP_SECRET LOCAL_NET EXTERNAL_MEDIA_ADDRESS WEB_PASSWORD; do
    if [ -z "${!v}" ]; then
        echo "[simgo] ERROR: 缺少环境变量 $v（请在 .env 或容器环境变量里提供）" >&2
        exit 1
    fi
done

WEB_PORT="${WEB_PORT:-8088}"
WEB_USER="${WEB_USER:-admin}"
export WEB_PORT WEB_USER

# 清理上次异常停止（docker restart/断电）可能残留的串口锁文件：
# chan_quectel 的锁文件记录的是上次的 PID，容器重启后 PID 被复用会误判"已被占用"，
# 导致一直刷 "already used by process N" 而无法打开串口。容器内是单实例，直接清掉安全。
rm -f /var/lock/LCK..ttyUSB* 2>/dev/null || true

# 运行时数据目录（Web 控制台 SQLite 数据库、录音转码缓存；compose 挂载 ./data 到这里）
mkdir -p /var/lib/simgo /var/log/asterisk/cdr-csv /var/spool/asterisk/monitor

# TLS 证书：镜像内不带私钥；首次启动时按 EXTERNAL_MEDIA_ADDRESS 现场生成「本地 CA + 服务器证书」：
#   ca.pem / ca.key         本地根 CA（CA:TRUE，仅用于签发；iPhone 信任这张，/simgo-ca.cer 下载的也是它）
#   asterisk.pem / .key     服务器证书（CA:FALSE，EKU serverAuth，SAN 含外部地址，825 天），Asterisk 使用
# 若挂载了外部正规 CA 签发的证书（asterisk.pem + asterisk.key，CA:FALSE）且未过期、含 serverAuth 与 SAN，
# 则原样使用，不会覆盖；证书过期或缺失时自动用本地 CA 重签（旧文件备份为 .bak-时间戳）。
# 旧版自签证书（CA:TRUE + serverAuth）会自动转为本地 CA 并重签服务器证书，iPhone 已安装的信任继续有效。
CERT_DIR="${SIMGO_CERT_DIR:-/etc/asterisk/certs}"
mkdir -p "$CERT_DIR"
ADDR="${EXTERNAL_MEDIA_ADDRESS}"
case "$ADDR" in
    *[!0-9.]*) SAN="DNS:$ADDR,DNS:localhost"; SAN_GREP="DNS:$ADDR" ;;
    *)         SAN="IP:$ADDR,DNS:localhost"; SAN_GREP="IP Address:$ADDR" ;;
esac

CA_PEM="$CERT_DIR/ca.pem"
CA_KEY="$CERT_DIR/ca.key"
CERT_PEM="$CERT_DIR/asterisk.pem"
CERT_KEY="$CERT_DIR/asterisk.key"

cert_key_match() {
    [ -s "$1" ] && [ -s "$2" ] || return 1
    local pub_a pub_b
    pub_a="$(openssl x509 -in "$1" -noout -pubkey 2>/dev/null)" || return 1
    pub_b="$(openssl pkey -in "$2" -pubout 2>/dev/null)" || return 1
    [ -n "$pub_a" ] && [ "$pub_a" = "$pub_b" ]
}

cert_alive() {
    [ -s "$1" ] || return 1
    openssl x509 -in "$1" -noout -checkend 0 >/dev/null 2>&1
}

cert_is_ca() {
    local txt
    txt="$(openssl x509 -in "$1" -noout -text 2>/dev/null)" || return 1
    printf '%s\n' "$txt" | grep -q "CA:TRUE"
}

ca_ready() {
    cert_alive "$CA_PEM" || return 1
    cert_is_ca "$CA_PEM" || return 1
    cert_key_match "$CA_PEM" "$CA_KEY" || return 1
}

# 旧版 SimGo 自签证书：自签名、CA:TRUE、未过期且私钥匹配，可作为本地 CA 继续沿用
# （同一张根证书，iPhone 上已开启的“完全信任”不受影响，不需要重新安装描述文件）
can_adopt_as_ca() {
    cert_alive "$1" || return 1
    cert_is_ca "$1" || return 1
    cert_key_match "$1" "$2" || return 1
    local subj iss
    subj="$(openssl x509 -in "$1" -noout -subject 2>/dev/null)" || return 1
    iss="$(openssl x509 -in "$1" -noout -issuer 2>/dev/null)" || return 1
    subj="${subj#subject=}"
    iss="${iss#issuer=}"
    [ -n "$subj" ] && [ "$subj" = "$iss" ]
}

# 服务器证书就绪：未过期、私钥匹配、含 serverAuth 与 SAN，且不是 CA 证书
# （外部正规 CA 签发的证书 CA:FALSE，原样接受，不会被覆盖；旧版自签证书 CA:TRUE 会迁为本地 CA）
leaf_ready() {
    cert_alive "$CERT_PEM" || return 1
    cert_key_match "$CERT_PEM" "$CERT_KEY" || return 1
    cert_is_ca "$CERT_PEM" && return 1
    local txt
    txt="$(openssl x509 -in "$CERT_PEM" -noout -text 2>/dev/null)" || return 1
    printf '%s\n' "$txt" | grep -q "TLS Web Server Authentication" || return 1
    printf '%s\n' "$txt" | grep -qF "$SAN_GREP" || return 1
    return 0
}

backup_cert_file() {
    if [ -s "$1" ]; then
        cp -f "$1" "$1.bak-$(date +%Y%m%d%H%M%S)" 2>/dev/null || true
    fi
}

if ! leaf_ready; then
    if ! ca_ready; then
        if [ -s "$CERT_PEM" ] && can_adopt_as_ca "$CERT_PEM" "$CERT_KEY"; then
            cp -f "$CERT_PEM" "$CA_PEM"
            cp -f "$CERT_KEY" "$CA_KEY"
            chmod 600 "$CA_KEY" 2>/dev/null || true
            echo "[simgo] 检测到旧版自签证书，已转为本地 CA（保留已有信任，无需重新安装）"
        else
            backup_cert_file "$CA_PEM"
            backup_cert_file "$CA_KEY"
            openssl req -x509 -newkey rsa:2048 -nodes \
                -keyout "$CA_KEY" -out "$CA_PEM" \
                -days 3650 -sha256 -subj "/CN=SimGo Local CA" \
                -addext "basicConstraints=critical,CA:TRUE" \
                -addext "keyUsage=critical,keyCertSign,cRLSign" \
                -addext "subjectKeyIdentifier=hash" >/dev/null 2>&1
            chmod 600 "$CA_KEY" 2>/dev/null || true
        fi
    fi

    # 旧服务器证书/密钥先备份（挂载目录时可在宿主机看到 .bak-时间戳 文件）
    backup_cert_file "$CERT_PEM"
    backup_cert_file "$CERT_KEY"

    CERT_TMP="$(mktemp -d "${TMPDIR:-/tmp}/simgo-cert.XXXXXX")"
    cat > "$CERT_TMP/ext.cnf" <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=$SAN
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer
EOF
    openssl req -new -newkey rsa:2048 -nodes \
        -keyout "$CERT_TMP/leaf.key" -out "$CERT_TMP/leaf.csr" \
        -subj "/CN=$ADDR" >/dev/null 2>&1
    openssl x509 -req -in "$CERT_TMP/leaf.csr" \
        -CA "$CA_PEM" -CAkey "$CA_KEY" -CAserial "$CERT_TMP/ca.srl" -CAcreateserial \
        -out "$CERT_TMP/leaf.pem" -days 825 -sha256 -extfile "$CERT_TMP/ext.cnf" >/dev/null 2>&1
    cp -f "$CERT_TMP/leaf.pem" "$CERT_PEM"
    cp -f "$CERT_TMP/leaf.key" "$CERT_KEY"
    chmod 600 "$CERT_KEY" 2>/dev/null || true
    rm -rf "$CERT_TMP"
    echo "[simgo] 已按 $ADDR 生成自签 TLS 证书（本地 CA 签发，含 serverAuth 扩展，有效期 825 天，兼容 iOS）"
fi

if [ "${SIMGO_CERT_ONLY:-0}" = "1" ]; then
    exit 0
fi

exec /start.sh
