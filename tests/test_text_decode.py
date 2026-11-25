# encoding: utf-8
"""mup_text_decode：项目输入文本解码唯一 owner 的口径测试。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_text_decode as mtd


class TestDecodeBytesAuto(unittest.TestCase):
    def test_utf8_plain(self):
        text, encoding, warning = mtd.decode_bytes_auto("风速 10m".encode("utf-8"))
        self.assertEqual(text, "风速 10m")
        self.assertEqual(encoding, "utf-8")
        self.assertIsNone(warning)

    def test_utf8_bom_is_stripped(self):
        text, encoding, warning = mtd.decode_bytes_auto(b"\xef\xbb\xbfDate/Time\tSpd")
        self.assertEqual(text, "Date/Time\tSpd")
        self.assertEqual(encoding, "utf-8")
        self.assertIsNone(warning)

    def test_gb18030_fallback_returns_warning(self):
        # 用户 dry-run 报错场景：0xb0 开头的 GBK 字节
        raw = "风速_50m_Avg".encode("gb18030")
        self.assertEqual(raw[0], 0xB7)
        text, encoding, warning = mtd.decode_bytes_auto(raw)
        self.assertEqual(text, "风速_50m_Avg")
        self.assertEqual(encoding, "gb18030")
        self.assertIn("gb18030", warning)

    def test_utf16_bom(self):
        text, encoding, _warning = mtd.decode_bytes_auto("风向".encode("utf-16"))
        self.assertEqual(text, "风向")
        self.assertEqual(encoding, "utf-16")

    def test_explicit_encoding_is_authoritative(self):
        raw = "风速".encode("gb18030")
        text, encoding, warning = mtd.decode_bytes_auto(raw, "gb18030")
        self.assertEqual(text, "风速")
        self.assertEqual(encoding, "gb18030")
        self.assertIsNone(warning)
        with self.assertRaises(mtd.TextDecodeError) as ctx:
            mtd.decode_bytes_auto(raw, "utf-8")
        self.assertEqual(ctx.exception.explicit, "utf-8")
        self.assertIn("utf-8", ctx.exception.message)

    def test_undecodable_bytes_report_tried_encodings(self):
        with self.assertRaises(mtd.TextDecodeError) as ctx:
            mtd.decode_bytes_auto(b"\xff\xff\xff")
        self.assertEqual(ctx.exception.tried, mtd.AUTO_ENCODINGS)
        self.assertIn("gb18030", ctx.exception.message)

    def test_ascii_explicit_on_bom_file_uses_utf8(self):
        # 旧口径兼容：有 UTF-8 BOM 时显式 ascii 实际按 UTF-8 读
        text, encoding, _warning = mtd.decode_bytes_auto(b"\xef\xbb\xbfabc", "ascii")
        self.assertEqual(text, "abc")
        self.assertEqual(encoding, "utf-8")


class TestReadTextAuto(unittest.TestCase):
    def test_reads_gbk_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "CFT信息.txt"
            path.write_bytes("# 测风塔坐标\nC1831 116.4 39.9 50 125".encode("gb18030"))
            text, encoding, warning = mtd.read_text_auto(path)
        self.assertEqual(encoding, "gb18030")
        self.assertIn("C1831", text)
        self.assertTrue(warning)

    def test_max_bytes_tolerates_split_multibyte_char(self):
        # 前缀读取可能在多字节字符中间截断；不应因此报「无法识别编码」
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "head.txt"
            raw = "Date/Time\t风速".encode("utf-8")
            limit = raw.index("风".encode("utf-8")) + 1  # 切在「风」的字节中间
            path.write_bytes(raw)
            text, encoding, _warning = mtd.read_text_auto(path, max_bytes=limit)
        self.assertEqual(encoding, "utf-8")
        self.assertTrue(text.startswith("Date/Time\t"))

    def test_missing_file_raises_oserror_like_open(self):
        with self.assertRaises(OSError):
            mtd.read_text_auto(Path("definitely-not-there.txt"))


if __name__ == "__main__":
    unittest.main()
