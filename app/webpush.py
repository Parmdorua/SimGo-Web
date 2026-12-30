#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SimGo Web Push 发送模块（仅依赖 Python 标准库，容器内无需安装任何第三方包）。

用于把 SimGo 的通知（短信 / 来电 / 未接 / 开关机 / 模组状态）推送到浏览器的 Web Push 服务，
iPhone 16.4+ 把网页「添加到主屏幕」后即可像 App 一样收到系统通知（Apple 推送网关
https://web.push.apple.com）。协议实现：

  - RFC 8292 VAPID：P-256 ECDSA 签名 ES256 JWT（Authorization: vapid t=..., k=...）
  - RFC 8291 消息加密：P-256 ECDH + HKDF-SHA256 派生密钥 + AES-128-GCM
  - RFC 8188 aes128gcm 内容编码：单记录（record size 4096，keyid = 临时公钥）
  - RFC 8030 推送投递：HTTPS POST，带 TTL / Urgency 头

说明：P-256 曲线运算、AES-128-GCM、HKDF 都用 Python 标准库（hashlib/hmac/secrets）实现，
单条消息加密耗时在毫秒级，足够通知场景使用。
"""

import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
import urllib.error
import urllib.parse
import urllib.request

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------
P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
P256_A = P256_P - 3
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
P256_G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)

# 测试时可替换为不校验证书的 SSLContext（仅用于本地自签测试服务器）
SSL_CONTEXT = None


# --------------------------------------------------------------------------
# 编码工具
# --------------------------------------------------------------------------
def b64url_encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text):
    s = str(text or "").strip()
    if not s:
        return b""
    if any(c in s for c in "+/="):
        raise ValueError("不是合法的 base64url 字符串")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# --------------------------------------------------------------------------
# P-256 椭圆曲线（仿射坐标）
# --------------------------------------------------------------------------
def _inv(x):
    return pow(x, P256_P - 2, P256_P)


def _point_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % P256_P == 0:
            return None
        lam = (3 * x1 * x1 + P256_A) * _inv(2 * y1) % P256_P
    else:
        lam = (y2 - y1) * _inv(x2 - x1) % P256_P
    x3 = (lam * lam - x1 - x2) % P256_P
    y3 = (lam * (x1 - x3) - y1) % P256_P
    return (x3, y3)


def _scalar_mult(k, point):
    k = int(k) % P256_N
    if k == 0 or point is None:
        return None
    result = None
    addend = point
    while k:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return result


def _on_curve(pt):
    if pt is None:
        return False
    x, y = pt
    if not (0 <= x < P256_P and 0 <= y < P256_P):
        return False
    return (y * y - (x * x * x + P256_A * x + P256_B)) % P256_P == 0


def encode_point(pt):
    x, y = pt
    return b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")


def decode_point(data):
    data = bytes(data)
    if len(data) == 65 and data[0] == 4:
        pt = (int.from_bytes(data[1:33], "big"), int.from_bytes(data[33:65], "big"))
    elif len(data) == 64:
        pt = (int.from_bytes(data[:32], "big"), int.from_bytes(data[32:], "big"))
    else:
        raise ValueError("公钥长度不正确（需 65 字节非压缩 P-256 点）")
    if not _on_curve(pt):
        raise ValueError("公钥不在 P-256 曲线上")
    return pt


def generate_keypair():
    """生成 P-256 密钥对：返回 (私钥整数, 公钥 65 字节非压缩点)。"""
    priv = secrets.randbelow(P256_N - 1) + 1
    return priv, encode_point(_scalar_mult(priv, P256_G))


def ecdh_shared(priv, peer_point):
    """ECDH：返回 32 字节共享秘密（x 坐标）。"""
    pt = _scalar_mult(priv, peer_point)
    if pt is None:
        raise ValueError("ECDH 结果为空")
    return pt[0].to_bytes(32, "big")


def ecdsa_sign_raw(priv, msg_hash):
    """P-256 ECDSA 签名，返回 JWS 需要的 64 字节 r||s（低 s 规范化）。"""
    z = int.from_bytes(msg_hash, "big")
    if z.bit_length() > 256:
        z >>= (z.bit_length() - 256)
    while True:
        k = secrets.randbelow(P256_N - 1) + 1
        pt = _scalar_mult(k, P256_G)
        if pt is None:
            continue
        r = pt[0] % P256_N
        if r == 0:
            continue
        s = (pow(k, -1, P256_N) * (z + r * priv)) % P256_N
        if s == 0:
            continue
        if s > P256_N // 2:
            s = P256_N - s
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


# --------------------------------------------------------------------------
# HKDF-SHA256
# --------------------------------------------------------------------------
def hkdf_extract(salt, ikm):
    if not salt:
        salt = b"\x00" * 32
    return hmac.new(salt, ikm, hashlib.sha256).digest()


def hkdf_expand(prk, info, length):
    out = b""
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


# --------------------------------------------------------------------------
# AES-128（FIPS 197）与 AES-128-GCM
# --------------------------------------------------------------------------
def _gmul(a, b):
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p


def _build_sbox():
    box = [0] * 256
    for i in range(256):
        inv = 0
        if i:
            r = 1
            base = i
            e = 254
            while e:
                if e & 1:
                    r = _gmul(r, base)
                base = _gmul(base, base)
                e >>= 1
            inv = r
        s = inv
        for shift in (1, 2, 3, 4):
            s ^= ((inv << shift) | (inv >> (8 - shift))) & 0xFF
        box[i] = s ^ 0x63
    return box


_SBOX = _build_sbox()
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _aes_expand_key(key):
    if len(key) != 16:
        raise ValueError("AES-128 需要 16 字节密钥")
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(w[i - 1])
        if i % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // 4 - 1]
        w.append([w[i - 4][j] ^ temp[j] for j in range(4)])
    return w


def _aes_encrypt_block(rk, block):
    s = list(block)
    for c in range(4):
        w = rk[c]
        for r in range(4):
            s[r + 4 * c] ^= w[r]
    for rnd in range(1, 11):
        s = [_SBOX[b] for b in s]
        t = list(s)
        for r in range(1, 4):
            for c in range(4):
                t[r + 4 * c] = s[r + 4 * ((c + r) % 4)]
        s = t
        if rnd != 10:
            t = list(s)
            for c in range(4):
                a0, a1, a2, a3 = s[4 * c:4 * c + 4]
                t[4 * c] = _gmul(a0, 2) ^ _gmul(a1, 3) ^ a2 ^ a3
                t[4 * c + 1] = a0 ^ _gmul(a1, 2) ^ _gmul(a2, 3) ^ a3
                t[4 * c + 2] = a0 ^ a1 ^ _gmul(a2, 2) ^ _gmul(a3, 3)
                t[4 * c + 3] = _gmul(a0, 3) ^ a1 ^ a2 ^ _gmul(a3, 2)
            s = t
        w = rk[4 * rnd:4 * rnd + 4]
        for c in range(4):
            wc = w[c]
            for r in range(4):
                s[r + 4 * c] ^= wc[r]
    return bytes(s)


def _ghash_mul(x, y):
    z = 0
    v = y
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ 0xE1000000000000000000000000000000
        else:
            v >>= 1
    return z


def _ghash(h_int, data):
    y = 0
    for i in range(0, len(data), 16):
        block = data[i:i + 16]
        if len(block) < 16:
            block = block + b"\x00" * (16 - len(block))
        y = _ghash_mul(y ^ int.from_bytes(block, "big"), h_int)
    return y


def aes128_gcm_encrypt(key, nonce, plaintext, aad=b""):
    """AES-128-GCM 加密，返回密文 || 16 字节 tag（12 字节 nonce）。"""
    if len(nonce) != 12:
        raise ValueError("GCM nonce 需为 12 字节")
    rk = _aes_expand_key(key)
    h_int = int.from_bytes(_aes_encrypt_block(rk, b"\x00" * 16), "big")
    j0 = nonce + b"\x00\x00\x00\x01"
    ct = bytearray()
    counter = 2
    for i in range(0, len(plaintext), 16):
        ks = _aes_encrypt_block(rk, nonce + (counter & 0xFFFFFFFF).to_bytes(4, "big"))
        chunk = plaintext[i:i + 16]
        ct += bytes(a ^ b for a, b in zip(chunk, ks))
        counter += 1
    ct = bytes(ct)

    def pad16(data):
        rem = len(data) % 16
        return data if rem == 0 else data + b"\x00" * (16 - rem)

    ghash_in = (
        pad16(bytes(aad)) + pad16(ct)
        + (len(aad) * 8).to_bytes(8, "big")
        + (len(ct) * 8).to_bytes(8, "big")
    )
    s = _ghash(h_int, ghash_in)
    e_j0 = int.from_bytes(_aes_encrypt_block(rk, j0), "big")
    tag = (s ^ e_j0).to_bytes(16, "big")
    return ct + tag


# --------------------------------------------------------------------------
# RFC 8291 消息加密（单记录 aes128gcm）
# --------------------------------------------------------------------------
CONTENT_ENCODING = "aes128gcm"
RECORD_SIZE = 4096


def encrypt_push(payload, ua_public_b64, auth_secret_b64, as_private=None, as_public=None, salt=None):
    """把明文 payload 加密成可发给 push endpoint 的 aes128gcm 请求体。

    ua_public_b64 / auth_secret_b64 来自浏览器 PushSubscription.keys（p256dh / auth）。
    返回 (body, as_public_bytes)。
    """
    ua_pub_bytes = b64url_decode(ua_public_b64)
    ua_point = decode_point(ua_pub_bytes)
    auth_secret = b64url_decode(auth_secret_b64)
    if len(auth_secret) != 16:
        raise ValueError("订阅的 auth 密钥长度不正确（需 16 字节）")
    if as_private is None or as_public is None:
        as_private, as_pub_bytes = generate_keypair()
    else:
        as_pub_bytes = encode_point(as_public) if isinstance(as_public, tuple) else bytes(as_public)
    salt = bytes(salt) if salt is not None else secrets.token_bytes(16)
    if len(salt) != 16:
        raise ValueError("salt 需为 16 字节")

    shared = ecdh_shared(as_private, ua_point)
    prk_key = hkdf_extract(auth_secret, shared)
    key_info = b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes
    ikm = hkdf_expand(prk_key, key_info, 32)
    prk = hkdf_extract(salt, ikm)
    cek = hkdf_expand(prk, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = hkdf_expand(prk, b"Content-Encoding: nonce\x00", 12)

    ciphertext = aes128_gcm_encrypt(cek, nonce, payload + b"\x02")
    header = (
        salt
        + struct.pack(">IB", RECORD_SIZE, len(as_pub_bytes))
        + as_pub_bytes
    )
    return header + ciphertext, as_pub_bytes


# --------------------------------------------------------------------------
# VAPID（RFC 8292）
# --------------------------------------------------------------------------
# Apple 推送网关（web.push.apple.com）对 JWT 的 sub 校验比 FCM/Mozilla 严格：
# 使用 mailto:xxx@localhost 这类不可路由的占位地址会被拒绝，返回 403 {"reason":"BadJwtToken"}。
# 因此默认使用带真实域名格式的 mailto（example.com 为 IANA 保留示例域名），并允许 VAPID_SUBJECT 覆盖。
DEFAULT_VAPID_SUBJECT = "mailto:simgo@example.com"


def is_acceptable_vapid_subject(subject):
    """检查 VAPID sub 是否为 Apple 可接受的 https: URL 或 mailto: 邮箱（拒绝 localhost/回环地址）。"""
    s = str(subject or "").strip()
    if not s:
        return False
    low = s.lower()
    for bad in ("localhost", "127.0.0.1", "[::1]", "0.0.0.0"):
        if bad in low:
            return False
    if low.startswith("mailto:"):
        addr = s[7:].strip()
        if not addr or any(c in addr for c in " <>\"'\t\r\n"):
            return False
        if addr.count("@") != 1:
            return False
        local, _, domain = addr.partition("@")
        return bool(local) and "." in domain and not domain.startswith(".") and not domain.endswith(".")
    if low.startswith("https://"):
        try:
            host = urllib.parse.urlsplit(s).hostname or ""
        except ValueError:
            return False
        return bool(host) and "." in host and not host.startswith(".") and not host.endswith(".")
    return False


def normalize_vapid_subject(subject):
    """不合规（如含 localhost）的 VAPID sub 统一替换为默认值，避免整个 JWT 被推送服务拒绝。"""
    return str(subject).strip() if is_acceptable_vapid_subject(subject) else DEFAULT_VAPID_SUBJECT


def vapid_authorization(endpoint, private_key, public_key_b64, subject, now=None, lifetime=12 * 3600):
    """生成 Authorization: vapid t=<ES256 JWT>, k=<公钥> 头。"""
    parsed = urllib.parse.urlsplit(endpoint)
    audience = f"{parsed.scheme}://{parsed.netloc}"
    header = {"typ": "JWT", "alg": "ES256"}
    claims = {
        "aud": audience,
        "exp": int(now if now is not None else time.time()) + int(lifetime),
        "sub": normalize_vapid_subject(subject),
    }
    h_part = b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    c_part = b64url_encode(json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signing_input = (h_part + "." + c_part).encode("ascii")
    sig = ecdsa_sign_raw(int(private_key), hashlib.sha256(signing_input).digest())
    jwt = h_part + "." + c_part + "." + b64url_encode(sig)
    return "vapid t=" + jwt + ", k=" + public_key_b64


# --------------------------------------------------------------------------
# 发送（RFC 8030）
# --------------------------------------------------------------------------
def send_push(endpoint, p256dh, auth_secret, payload, vapid_private, vapid_public_b64,
              subject=DEFAULT_VAPID_SUBJECT, urgency="normal", ttl=86400, timeout=10):
    """向一个订阅 endpoint 发送加密推送。返回 (http_status, response_text)。网络异常向上抛出。"""
    raw = payload if isinstance(payload, (bytes, bytearray)) else json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    body, _ = encrypt_push(bytes(raw), p256dh, auth_secret)
    headers = {
        "TTL": str(int(ttl)),
        "Urgency": urgency if urgency in ("very-low", "low", "normal", "high") else "normal",
        "Content-Type": "application/octet-stream",
        "Content-Encoding": CONTENT_ENCODING,
        "Authorization": vapid_authorization(endpoint, vapid_private, vapid_public_b64, subject),
        "Content-Length": str(len(body)),
    }
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
            return resp.status, resp.read(600).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        text = ""
        try:
            text = exc.read(600).decode("utf-8", "replace")
        except Exception:
            pass
        return exc.code, text


def is_gone_status(status):
    """订阅已失效（浏览器取消订阅 / 令牌过期），应从订阅列表中移除。"""
    return int(status) in (404, 410)
