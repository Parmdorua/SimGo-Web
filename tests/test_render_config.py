# -*- coding: utf-8 -*-
"""render_config：占位符按字面量替换，密码/Token 里的 & | \\ 等字符不会破坏配置。"""
import importlib.util
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

spec = importlib.util.spec_from_file_location(
    "render_config", os.path.join(ROOT, "app", "render_config.py"))
render_config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(render_config)


class RenderConfigTest(unittest.TestCase):
    def test_placeholder_count(self):
        self.assertEqual(len(render_config.PLACEHOLDERS), 15)

    def test_literal_replacement_keeps_special_chars(self):
        secret = "p&ss|w\\rd$1\\n;inject"
        out = render_config.render_text(
            "secret=__PJSIP_SECRET__\nnet=__LOCAL_NET__\n",
            env={"PJSIP_SECRET": secret, "LOCAL_NET": "192.168.1.0/24"})
        self.assertIn("secret=" + secret + "\n", out)
        self.assertIn("net=192.168.1.0/24", out)
        self.assertNotIn("__", out)

    def test_missing_env_becomes_empty(self):
        self.assertEqual(render_config.render_text("x=__TG_BOT_TOKEN__;", env={}), "x=;")

    def test_render_file(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "tpl.conf")
            dst = os.path.join(td, "out.conf")
            with open(src, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("exten=__PJSIP_EXTEN__\nsecret=__PJSIP_SECRET__\n")
            render_config.render_file(src, dst, env={"PJSIP_EXTEN": "101", "PJSIP_SECRET": "a&b|c\\d"})
            with open(dst, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "exten=101\nsecret=a&b|c\\d\n")


if __name__ == "__main__":
    unittest.main()
