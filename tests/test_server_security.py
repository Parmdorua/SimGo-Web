# -*- coding: utf-8 -*-
"""Web 控制台安全逻辑测试：登录限速、会话密码指纹、/ws 鉴权、Range 健壮性、证书下载优先级。"""
import atexit
import base64
import http.client
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
TMP = tempfile.mkdtemp(prefix="simgo_test_")
MON = os.path.join(TMP, "monitor")
DATA = os.path.join(TMP, "data")
CERTDIR = os.path.join(TMP, "certs")
for _d in (MON, DATA, CERTDIR):
    os.makedirs(_d, exist_ok=True)

os.environ.update({
    "SIMGO_DATA_DIR": DATA,
    "SIMGO_MONITOR_DIR": MON,
    "SIMGO_CDR_FILE": os.path.join(TMP, "Master.csv"),
    "SIMGO_CERT_DIR": CERTDIR,
    "WEB_PORT": "18990",
    "WEB_HTTPS_PORT": "18490",
    "WEB_USER": "admin",
    "WEB_PASSWORD": "init-pass",
    "PJSIP_EXTEN": "101",
    "PJSIP_SECRET": "unit-secret",
    "QUECTEL_DEVICE": "quectel0",
})
sys.path.insert(0, APP)

import server  # noqa: E402


def _cleanup_tmp():
    shutil.rmtree(TMP, ignore_errors=True)


atexit.register(_cleanup_tmp)


class UnitSecurityTest(unittest.TestCase):
    def test_login_backoff(self):
        ip = "10.0.0.9"
        server._clear_login_failures(ip)
        now = 1000.0
        self.assertEqual([server._record_login_failure(ip, now=now) for _ in range(4)],
                         [0, 0, 0, 0])
        self.assertEqual(server._record_login_failure(ip, now=now), 30)
        self.assertEqual(server._login_retry_after(ip, now=now + 10), 20)
        self.assertEqual(server._record_login_failure(ip, now=now), 60)
        self.assertEqual(server._record_login_failure(ip, now=now), 120)
        self.assertEqual(server._record_login_failure(ip, now=now), 240)
        self.assertEqual(server._record_login_failure(ip, now=now), 300)
        self.assertEqual(server._record_login_failure(ip, now=now), 300)
        self.assertEqual(server._login_retry_after(ip, now=now + 301), 0)
        self.assertEqual(server._record_login_failure(ip, now=now + 700), 0)
        server._clear_login_failures(ip)

    def test_session_bound_to_password(self):
        old = server.WEB_PASSWORD
        try:
            server.WEB_PASSWORD = "pw-A"
            token = server.session_token()
            self.assertTrue(server.verify_session_token(token))
            server.WEB_PASSWORD = "pw-B"
            self.assertFalse(server.verify_session_token(token))
            token_b = server.session_token()
            self.assertTrue(server.verify_session_token(token_b))
            bad = token_b[:-1] + ("0" if token_b[-1] != "0" else "1")
            self.assertFalse(server.verify_session_token(bad))
            expired = server.session_token(now=time.time() - server.SESSION_TTL - 10)
            self.assertFalse(server.verify_session_token(expired))
        finally:
            server.WEB_PASSWORD = old


class HttpSecurityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old_pw = server.WEB_PASSWORD
        server.WEB_USER = "admin"
        server.WEB_PASSWORD = "test-&|\\pass"
        cls.password = server.WEB_PASSWORD
        server._clear_login_failures("127.0.0.1")
        with open(os.path.join(MON, "test rec.wav"), "wb") as fh:
            fh.write(b"RIFF" + b"\x00" * 96)
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.basic = "Basic " + base64.b64encode(
            ("admin:" + cls.password).encode()).decode()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server.WEB_PASSWORD = cls._old_pw
        server._clear_login_failures("127.0.0.1")

    def req(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    # ---- /ws ----
    def test_ws_requires_auth(self):
        st, _, data = self.req("GET", "/ws")
        self.assertEqual(st, 401)
        self.assertFalse(json.loads(data).get("ok"))

    def test_ws_rejects_bad_handshake_headers(self):
        base = {"Authorization": self.basic, "Upgrade": "websocket", "Connection": "Upgrade",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", "Sec-WebSocket-Version": "13"}
        cases = [
            dict(base, **{"Sec-WebSocket-Key": "bad key!!"}),
            dict(base, **{"Sec-WebSocket-Version": "8"}),
            dict(base, **{"Sec-WebSocket-Protocol": "bad proto"}),
        ]
        for hdrs in cases:
            st, _, data = self.req("GET", "/ws", hdrs)
            self.assertEqual(st, 400, (hdrs, data[:120]))
        no_upgrade = {"Authorization": self.basic, "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                      "Sec-WebSocket-Version": "13"}
        st, _, _ = self.req("GET", "/ws", no_upgrade)
        self.assertEqual(st, 400)

    # ---- Range ----
    def test_audio_range(self):
        path = "/api/recordings/audio/test%20rec.wav"
        st, _, data = self.req("GET", path, {"Authorization": self.basic})
        self.assertEqual((st, len(data)), (200, 100))
        st, hdrs, data = self.req("GET", path, {"Authorization": self.basic, "Range": "bytes=0-9"})
        self.assertEqual((st, len(data)), (206, 10))
        self.assertEqual(hdrs.get("Content-Range"), "bytes 0-9/100")
        st, _, data = self.req("GET", path, {"Authorization": self.basic, "Range": "bytes=90-"})
        self.assertEqual((st, len(data)), (206, 10))
        st, _, data = self.req("GET", path, {"Authorization": self.basic,
                                             "Range": "bytes=" + "9" * 5000 + "-"})
        self.assertEqual((st, len(data)), (200, 100))
        st, _, data = self.req("GET", path, {"Authorization": self.basic, "Range": "bytes=abc"})
        self.assertEqual((st, len(data)), (200, 100))
        st, _, _ = self.req("GET", path, {"Authorization": self.basic, "Range": "bytes=200-300"})
        self.assertEqual(st, 416)

    # ---- login / session ----
    def _login(self, password):
        body = json.dumps({"username": "admin", "password": password}).encode()
        return self.req("POST", "/api/login", {"Content-Type": "application/json"}, body)

    def test_login_rate_limit_and_session_cookie(self):
        server._clear_login_failures("127.0.0.1")
        for _ in range(5):
            st, _, _ = self._login("wrong")
            self.assertEqual(st, 401)
        st, _, data = self._login(self.password)
        self.assertEqual(st, 429)
        self.assertIn("秒后再试", json.loads(data).get("error", ""))
        server._clear_login_failures("127.0.0.1")
        st, hdrs, _ = self._login(self.password)
        self.assertEqual(st, 200)
        cookie = hdrs.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie)
        token = cookie.split("simgo_session=", 1)[1].split(";", 1)[0]
        self.assertTrue(server.verify_session_token(token))
        st, _, data = self.req("GET", "/api/session", {"Cookie": "simgo_session=" + token})
        self.assertTrue(json.loads(data).get("authenticated"))
        # 修改密码后旧 Cookie 立即失效
        try:
            server.WEB_PASSWORD = "changed-pass"
            st, _, data = self.req("GET", "/api/session", {"Cookie": "simgo_session=" + token})
            self.assertFalse(json.loads(data).get("authenticated"))
        finally:
            server.WEB_PASSWORD = self.password

    @unittest.skipUnless(shutil.which("openssl"), "需要 openssl")
    def test_cert_download_prefers_ca(self):
        def make_cert(path, cn):
            subprocess.run([shutil.which("openssl"), "req", "-x509", "-newkey", "rsa:2048",
                            "-nodes", "-keyout", path + ".key", "-out", path, "-days", "10",
                            "-subj", "/CN=" + cn], capture_output=True, timeout=60, check=True)

        cert_dir = os.path.join(TMP, "certprio")
        os.makedirs(cert_dir, exist_ok=True)
        ca_p = os.path.join(cert_dir, "ca.pem")
        leaf_p = os.path.join(cert_dir, "asterisk.pem")
        make_cert(ca_p, "Test CA")
        make_cert(leaf_p, "Test Leaf")
        old = server.CERT_DIR
        try:
            server.CERT_DIR = Path(cert_dir)
            st, _, data = self.req("GET", "/simgo-ca.cer")
            with open(ca_p, encoding="ascii") as fh:
                want_ca = ssl.PEM_cert_to_DER_cert(fh.read())
            self.assertEqual(st, 200)
            self.assertEqual(data, want_ca)
            os.remove(ca_p)
            st, _, data = self.req("GET", "/simgo-ca.cer")
            with open(leaf_p, encoding="ascii") as fh:
                want_leaf = ssl.PEM_cert_to_DER_cert(fh.read())
            self.assertEqual(st, 200)
            self.assertEqual(data, want_leaf)
        finally:
            server.CERT_DIR = old


if __name__ == "__main__":
    unittest.main()
