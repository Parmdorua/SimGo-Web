# -*- coding: utf-8 -*-
"""拨号计划与辅助脚本的注入防护静态检查。"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


class DialplanSecurityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dp = read("config/extensions_custom.conf")

    def test_sms_variables_are_filtered(self):
        dp = self.dp
        self.assertIn(
            "Set(SMS_FROM_B64=${FILTER(0-9A-Za-z+/=,${BASE64_ENCODE(${CALLERID(num)})})})", dp)
        self.assertIn("Set(SMS_B64=${FILTER(0-9A-Za-z+/=,${SMS_BASE64})})", dp)
        self.assertIn("Set(SMS_DEV=${FILTER(0-9a-z,${QUECTELNAME})})", dp)
        self.assertIn(
            'System(/usr/bin/python3 /app/sms_hook.py "b64:${SMS_FROM_B64}" "${SMS_B64}" "${SMS_DEV}" &)', dp)
        self.assertIn(
            'System(/usr/bin/python3 /etc/asterisk/scripts/sms_notify.py "b64:${SMS_FROM_B64}" "${SMS_B64}" "${SMS_DEV}" &)', dp)

    def test_incoming_caller_is_filtered(self):
        dp = self.dp
        self.assertIn("Set(CALLER_SAFE=${FILTER(0-9A-Za-z+,${CALLERID(num)})})", dp)
        self.assertIn('notify_cli.py call_ringing "${CHANNEL}" "${CALLER_SAFE}"', dp)
        bad = [ln for ln in dp.splitlines()
               if ("System(" in ln or "MixMonitor(" in ln) and "${CALLERID(num)}" in ln]
        self.assertEqual(bad, [])

    def test_recording_path_is_sanitized(self):
        dp = self.dp
        self.assertIn("${REPLACE(REC_NAME,..,_)}", dp)
        self.assertIn("${REPLACE(REC_NAME,/,_)}", dp)
        self.assertIn("${REPLACE(REC_NAME, ,_)}", dp)
        self.assertIn("RECNUM=${IF($[${LEN(${RECNUM})}=0]?unknown:${RECNUM})}", dp)
        # ${LEN(X)=0} 会把 "=0" 算进 LEN 参数（恒为真），必须写成 ${LEN(X)}=0
        self.assertNotIn(")=0}]", dp)
        self.assertIn("Set(CALLER_SAFE=${IF($[${LEN(${CALLER_SAFE})}=0]?unknown:${CALLER_SAFE})})", dp)

    def test_archive_script_checks_inotifywait(self):
        arch = read("scripts/archive-recordings.sh")
        self.assertIn("command -v inotifywait", arch)
        self.assertIn("inotify-tools", arch)

    def test_cert_script_requirements(self):
        init = read("init-ec20.sh")
        for needle in ("-checkend 0", "-noout -pubkey", "pkey -in", "-pubout",
                       "TLS Web Server Authentication", "basicConstraints=critical,CA:FALSE",
                       "basicConstraints=critical,CA:TRUE", "-days 825"):
            self.assertIn(needle, init)


if __name__ == "__main__":
    unittest.main()
