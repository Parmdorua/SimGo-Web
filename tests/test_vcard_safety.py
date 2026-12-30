# -*- coding: utf-8 -*-
"""vCard 联系人名清洗：防止路径穿越与 CSV 列注入。"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "vcard_to_csv.py")

spec = importlib.util.spec_from_file_location("vcard_to_csv", SCRIPT)
vcard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vcard)


class SafeContactNameTest(unittest.TestCase):
    def test_normal_name_unchanged(self):
        self.assertEqual(vcard.safe_contact_name("李四"), "李四")

    def test_path_traversal_removed(self):
        name = vcard.safe_contact_name("张三/../../etc/passwd")
        self.assertNotIn("/", name)
        self.assertNotIn("..", name)

    def test_comma_does_not_break_csv(self):
        self.assertEqual(vcard.safe_contact_name("A,B"), "A、B")

    def test_bad_chars_and_controls_removed(self):
        dirty = 'a\\b:c*d?e"f<g>h|i\x01\n'
        name = vcard.safe_contact_name(dirty)
        for ch in '\\/:*?"<>|\x01\n':
            self.assertNotIn(ch, name)

    def test_empty_falls_back(self):
        self.assertEqual(vcard.safe_contact_name(""), "未知")
        self.assertEqual(vcard.safe_contact_name(" .. "), "未知")

    def test_length_limited(self):
        self.assertEqual(len(vcard.safe_contact_name("x" * 200)), 64)

    def test_cli_import_outputs_safe_csv(self):
        with tempfile.TemporaryDirectory() as td:
            vcf = os.path.join(td, "in.vcf")
            csv_out = os.path.join(td, "contacts.csv")
            with open(vcf, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("BEGIN:VCARD\nVERSION:3.0\nFN:bad/../name\n"
                         "TEL;TYPE=CELL:13800138000\nEND:VCARD\n")
            r = subprocess.run([sys.executable, SCRIPT, vcf, csv_out],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(csv_out, encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn("13800138000", text)
            self.assertNotIn("/", text)
            self.assertNotIn("..", text)


if __name__ == "__main__":
    unittest.main()
