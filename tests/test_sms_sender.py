# -*- coding: utf-8 -*-
"""短信发送方传递（4.3）：Base64 编码后经白名单进入 shell，Python 侧解码还原。

背景：10001 等自动回复的发送方可能不是纯数字（如中文/字母 ID）。若在拨号计划里直接用
FILTER 过滤原始 CALLERID(num)，非白名单字符会被删空，最终显示成 unknown。
"""
import base64
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import importlib.util
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")


def _load_module(name, path, stub_core=False, stub_requests=False):
    saved = {}
    if stub_core:
        saved["core"] = sys.modules.get("core")
        sys.modules["core"] = types.ModuleType("core")
    if stub_requests and "requests" not in sys.modules:
        saved["requests"] = None
        sys.modules["requests"] = types.ModuleType("requests")
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for key, old in saved.items():
            if old is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = old


class SmsSenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "config", "extensions_custom.conf"), encoding="utf-8") as fh:
            cls.dp = fh.read()
        cls.hook = _load_module("sms_hook_t", os.path.join(APP, "sms_hook.py"), stub_core=True)
        cls.notify = _load_module(
            "sms_notify_t", os.path.join(ROOT, "scripts", "sms_notify.py"), stub_requests=True)

    def b64(self, s):
        return "b64:" + base64.b64encode(s.encode("utf-8")).decode("ascii")

    def test_dialplan_encodes_sender_before_filter(self):
        dp = self.dp
        self.assertIn(
            "Set(SMS_FROM_B64=${FILTER(0-9A-Za-z+/=,${BASE64_ENCODE(${CALLERID(num)})})})", dp)
        self.assertIn(
            'System(/usr/bin/python3 /app/sms_hook.py "b64:${SMS_FROM_B64}" "${SMS_B64}" "${SMS_DEV}" &)', dp)
        self.assertIn(
            'System(/usr/bin/python3 /etc/asterisk/scripts/sms_notify.py "b64:${SMS_FROM_B64}" "${SMS_B64}" "${SMS_DEV}" &)', dp)
        # 不再把原始 CALLERID 直接拼进 SYSTEM 参数
        bad = [ln for ln in dp.splitlines()
               if "System(" in ln and "${CALLERID(num)}" in ln]
        self.assertEqual(bad, [])

    def test_decode_numeric_and_non_ascii(self):
        for mod in (self.hook, self.notify):
            self.assertEqual(mod.decode_caller_arg(self.b64("10001")), "10001")
            self.assertEqual(mod.decode_caller_arg(self.b64("小知")), "小知")
            self.assertEqual(mod.decode_caller_arg(self.b64("+8610001")), "+8610001")
            self.assertEqual(mod.decode_caller_arg("10005"), "10005")  # 兼容旧明文参数
            self.assertEqual(mod.decode_caller_arg("b64:@@@"), "")  # 非法编码回退为空
            self.assertEqual(mod.decode_caller_arg("b64:" + base64.b64encode(b"a\nb").decode()), "ab")

    def test_hook_writes_database_with_sender(self):
        tmp = tempfile.mkdtemp(prefix="simgo_sms_")
        try:
            env = os.environ.copy()
            env["SIMGO_DATA_DIR"] = tmp
            cases = [
                (self.b64("10001"), "数字发送方", "10001", "10001"),
                (self.b64("小知"), "中文发送方", "小知", "小知"),
                (self.b64("+8610001"), "带国际前缀", "10001", "+8610001"),
            ]
            for arg, body, want_number, want_raw in cases:
                b64_body = base64.b64encode(body.encode("utf-8")).decode("ascii")
                proc = subprocess.run(
                    [sys.executable, os.path.join(APP, "sms_hook.py"), arg, b64_body, "quectel0"],
                    capture_output=True, text=True, timeout=30, env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                conn = sqlite3.connect(os.path.join(tmp, "simgo.db"))
                try:
                    row = conn.execute(
                        "SELECT number, body, raw FROM sms ORDER BY id DESC LIMIT 1").fetchone()
                finally:
                    conn.close()
                self.assertEqual(row, (want_number, body, want_raw))
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_core_thread_key_allows_non_numeric_sender(self):
        """unknown / 中文等非数字发送方会话也能打开、标已读、整段删除（4.4）。"""
        tmp = tempfile.mkdtemp(prefix="simgo_sms_")
        old_env = os.environ.get("SIMGO_DATA_DIR")
        saved_core = sys.modules.pop("core", None)
        try:
            os.environ["SIMGO_DATA_DIR"] = tmp
            core = _load_module("core_sms_t", os.path.join(APP, "core.py"))
            core.init_db()
            core.insert_sms_in("unknown", "旧 unknown 短信", "quectel0", raw="unknown")
            core.insert_sms_in("小知", "中文发送方", "quectel0", raw="小知")
            core.insert_sms_in("10001", "正常号码", "quectel0", raw="+8610001")
            self.assertEqual(core.norm_thread_key("unknown"), "unknown")
            self.assertEqual(core.norm_thread_key("小知"), "小知")
            self.assertEqual(core.norm_thread_key("+8610001"), "10001")
            self.assertEqual(core.norm_thread_key("  "), "")
            self.assertEqual(len(core.list_sms_messages("unknown")), 1)
            self.assertEqual(core.delete_sms(numbers=["unknown"]), 1)
            self.assertEqual(core.list_sms_messages("unknown"), [])
            self.assertEqual(core.delete_sms(numbers=["小知"]), 1)
            self.assertEqual(core.delete_sms(numbers=["+86 10001"]), 1)
            with self.assertRaises(core.ApiError):
                core.delete_sms(numbers=["   "])
        finally:
            sys.modules.pop("core_sms_t", None)
            if saved_core is not None:
                sys.modules["core"] = saved_core
            if old_env is None:
                os.environ.pop("SIMGO_DATA_DIR", None)
            else:
                os.environ["SIMGO_DATA_DIR"] = old_env
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
