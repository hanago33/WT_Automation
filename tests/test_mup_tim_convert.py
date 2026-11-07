# encoding: utf-8
"""mup_tim_convert 纯函数测试：字节形状（金样实测）、值口径、fail-closed、多高度。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_tim_convert as tc


def fmt_half_up(text):
    s = format(Decimal(text).quantize(Decimal("0.01"), ROUND_HALF_UP), "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


class TestBinaryWriterShape(unittest.TestCase):
    """金样实测的字节契约：0x0B 头 + 每行 7-bit 长度前缀（含 CRLF）。"""

    def test_version_header_bytes_match_golden(self):
        # 生产金样 2082c7d4.tim 前 12 字节（2026-11-08 只读实测）
        self.assertEqual(tc.bw_string("VERSION2.0\n"), b"\x0bVERSION2.0\n")
        self.assertEqual(tc._VERSION_HEADER, b"\x0bVERSION2.0\n")

    def test_record_prefix_is_length_plus_crlf(self):
        # 金样行首字节 = 记录字符数 + 2（CRLF），非有效性 flag
        payload = tc.render_tim([(638159904000000000, [(44, "3.99"), (92, "122.6")])])
        line = b"638159904000000000;44$3.99;92$122.6;\r\n"
        self.assertEqual(payload, b"\x0bVERSION2.0\n" + bytes([len(line)]) + line)

    def test_seven_bit_prefix_multibyte_over_127(self):
        # .NET BinaryWriter 规范：长度 ≥128 用多字节 7-bit 组（金样无长行，按规范实现）
        long_val = "1" * 120
        payload = tc.render_tim([(1, [(44, long_val)])])
        line = b"1;44$" + long_val.encode() + b";\r\n"
        n = len(line)                      # = 128 → 前缀两字节 0x80 0x01
        self.assertEqual(n, 128)
        self.assertEqual(payload[12:13], bytes([n & 0x7F | 0x80]))
        self.assertEqual(payload[13:14], bytes([n >> 7]))
        self.assertEqual(payload[14:], line)
        self.assertEqual(tc.parse_tim(payload), [(1, [(44, long_val)])])

    def test_render_parse_roundtrip(self):
        records = [(638159904000000000, [(44, "3.99"), (92, "122.6")]),
                   (638159910000000000, [(44, "4"), (92, "0.3")])]
        self.assertEqual(tc.parse_tim(tc.render_tim(records)), records)

    def test_parse_rejects_plain_text_version_header(self):
        with self.assertRaises(tc.ConvertError):
            tc.parse_tim(b"VERSION2.0\n*630822816000000000;44$1;\r\n")

    def test_golden_measured_tick_for_known_time(self):
        # 金样首行 ticks ↔ 源 txt 首行 '2023/04/02 00:00'（60335 行零差异）
        dt = datetime(2023, 4, 2, 0, 0)
        want = (dt - datetime(1, 1, 1))
        self.assertEqual((want.days * 86400 + want.seconds) * 10_000_000 + want.microseconds * 10,
                         638159904000000000)


class TestValueFormatting(unittest.TestCase):
    """值口径 = 文本十进制 half-up 2 位 + 去尾零（金样实测最优近似）。"""

    def test_measured_golden_cases(self):
        for text, want in (("3.991", "3.99"), ("4.344", "4.34"), ("4.275", "4.28"),
                           ("122.6", "122.6"), ("2", "2"), ("0.3", "0.3"),
                           ("4.0", "4"), ("260", "260")):
            self.assertEqual(tc._fmt_value(text, 0, "h"), want, text)

    def test_half_up_on_text_not_float(self):
        # 2.885 的二进制 double 低于中点（float round 给 2.88），金样是 2.89 → 用文本 half-up
        self.assertEqual(tc._fmt_value("2.885", 0, "h"), "2.89")
        self.assertEqual(tc._fmt_value("1.285", 0, "h"), "1.29")

    def test_known_residual_midpoint(self):
        # 金样在 4.975 上舍到 4.97（上游精度不可恢复）；我们的规则给 4.98，
        # 属已计量的 326/120670 残余（报告 §1 UNKNOWN）
        self.assertEqual(tc._fmt_value("4.975", 0, "h"), "4.98")
        self.assertEqual(fmt_half_up("4.975"), "4.98")

    def test_negative_zero_normalized(self):
        self.assertEqual(tc._fmt_value("-0.001", 0, "h"), "0")

    def test_fail_closed_on_garbage_nan_overflow(self):
        for text in ("abc", "", "NaN", "1e30", "Infinity"):
            with self.assertRaises(tc.ConvertError, msg=text):
                tc._fmt_value(text, 0, "h")


def _write(tmp, name, text, encoding="ascii"):
    p = Path(tmp) / name
    p.write_bytes(text.encode(encoding))
    return p


def _txt(rows, header="Date/Time\tAnem_50m_Avg [m/s]\tVane_50m_Avg [Deg]\t"):
    return ("Created by Windographer\r\n\r\nLatitude = N 46.3\r\n\r\n"
            + header + "\r\n" + "".join(r + "\r\n" for r in rows))


class TestAutoDetection(unittest.TestCase):
    def test_no_xml_maps_datetime_speed_direction(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t122.6"]))
            out = Path(tmp) / "a.tim"
            rep = tc.convert(src, out)
            recs = tc.parse_tim(out.read_bytes())
        self.assertEqual(rep["columns"][0]["data_sens"], 44)
        self.assertEqual(rep["columns"][1]["data_sens"], 92)
        self.assertEqual(rep["date_format"], "%Y/%m/%d %H:%M")
        self.assertEqual(recs[0][1], [(44, "3.99"), (92, "122.6")])

    def test_multi_speed_columns_group_by_header_height_token(self):
        rows = ["2023/04/02 00:00\t1.5\t2.5\t110"]
        header = "Date/Time\tAnem_40m_Avg [m/s]\tAnem_60m_Avg [m/s]\tVane_60m_Avg [Deg]\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "m.txt", _txt(rows, header))
            rep = tc.convert(src, None, out_dir=tmp)
            paths = {o["height"]: o["path"] for o in rep["outputs"]}
            r40 = tc.parse_tim(Path(paths[40.0]).read_bytes())
            r60 = tc.parse_tim(Path(paths[60.0]).read_bytes())
        self.assertEqual(rep["heights"], [40.0, 60.0])
        self.assertEqual(r40[0][1], [(44, "1.5")])
        self.assertEqual(r60[0][1], [(44, "2.5"), (92, "110")])

    def test_multi_speed_without_height_token_fails_closed(self):
        header = "Date/Time\tAnem_Avg [m/s]\tAnem_60m_Avg [m/s]\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "m.txt", _txt(["2023/04/02 00:00\t1.5\t2.5"], header))
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "x.tim")
        self.assertIn("高度记号", str(ctx.exception))


class TestXmlMapping(unittest.TestCase):
    XML = """<?xml version="1.0"?>
<XMLSettings>
  <Separator>4</Separator> <HeaderLineNumber>3</HeaderLineNumber> <FirstDataLineNumber>4</FirstDataLineNumber>
  <SelectedEncoding>US-ASCII</SelectedEncoding> <DoesDateAndTimeShareColumn>true</DoesDateAndTimeShareColumn>
  <DefaultHeight>50</DefaultHeight> <DateTimeFormat>yyyy/MM/dd HH:mm</DateTimeFormat>
  <Columns>
    <ColumnsSettings><Header>Date/Time</Header><DataSens>107</DataSens><Height /></ColumnsSettings>
    <ColumnsSettings><Header>Spd [m/s]</Header><DataSens>44</DataSens><Height>50</Height></ColumnsSettings>
    <ColumnsSettings><Header>Dir [Deg]</Header><DataSens>92</DataSens><Height /></ColumnsSettings>
    <ColumnsSettings><Header>Sig []</Header><DataSens>104</DataSens><Height>50</Height></ColumnsSettings>
    <ColumnsSettings><Header>_</Header><DataSens>0</DataSens><Height /></ColumnsSettings>
  </Columns>
</XMLSettings>"""

    def _case(self, tmp):
        src = _write(tmp, "x.txt",
                     "Created\r\n\r\nDate/Time\tSpd [m/s]\tDir [Deg]\tSig []\t\r\n"
                     "2023/04/02 00:00\t1.234\t45.6\t0.2\t\r\n")
        xml = _write(tmp, "x.xml", self.XML, "utf-8")
        return src, xml

    def test_xml_maps_columns_heights_and_dotnet_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, xml = self._case(tmp)
            out = Path(tmp) / "x.tim"
            rep = tc.convert(src, out, config_xml=xml)
            recs = tc.parse_tim(out.read_bytes())
        by_sens = {c["data_sens"]: c for c in rep["columns"]}
        self.assertEqual(by_sens[44]["height"], 50.0)
        self.assertEqual(by_sens[92]["height"], 50.0)     # 空 Height → DefaultHeight
        self.assertEqual(by_sens[104]["height"], 50.0)    # 未知码透传
        self.assertEqual(recs[0][1], [(44, "1.23"), (92, "45.6"), (104, "0.2")])
        self.assertEqual(rep["date_format"], "%Y/%m/%d %H:%M")

    def test_unknown_separator_code_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, xml = self._case(tmp)
            bad = _write(tmp, "bad.xml", self.XML.replace("<Separator>4", "<Separator>7"), "utf-8")
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "x.tim", config_xml=bad)
        self.assertIn("Separator", str(ctx.exception))

    def test_split_date_time_columns_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, xml = self._case(tmp)
            bad = _write(tmp, "bad.xml", self.XML.replace(
                '<DoesDateAndTimeShareColumn>true', '<DoesDateAndTimeShareColumn>false'), "utf-8")
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "x.tim", config_xml=bad)
        self.assertIn("分列", str(ctx.exception))

    def test_active_column_missing_in_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, xml = self._case(tmp)
            bad = _write(tmp, "bad.xml", self.XML.replace("Sig []", "Nope []"), "utf-8")
            with self.assertRaises(tc.ConvertError):
                tc.convert(src, Path(tmp) / "x.tim", config_xml=bad)

    def test_unmatched_nonempty_file_header_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, xml = self._case(tmp)
            extra = _write(tmp, "e.txt",
                           "Created\r\n\r\nDate/Time\tSpd [m/s]\tDir [Deg]\tSig []\tGhost\t\r\n"
                           "2023/04/02 00:00\t1.234\t45.6\t0.2\t9\t\r\n")
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(extra, Path(tmp) / "x.tim", config_xml=xml)
        self.assertIn("Ghost", str(ctx.exception))


class TestMissingPolicy(unittest.TestCase):
    def test_missing_fails_closed_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t",
                                             "2023/04/02 00:10\t3.532\t113.6"]))
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim")
        self.assertIn("缺测", str(ctx.exception))

    def test_missing_skip_record_drops_whole_record_and_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t",
                                             "2023/04/02 00:10\t3.532\t113.6"]))
            rep = tc.convert(src, Path(tmp) / "a.tim", missing="skip-record")
        self.assertEqual(rep["missing"], {"policy": "skip-record", "skipped_records": 1})
        self.assertEqual(rep["records_total"], 1)


class TestFailClosed(unittest.TestCase):
    def test_duplicate_timestamp_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t1\t2",
                                             "2023/04/02 00:00\t3\t4"]))
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim")
        self.assertIn("重复", str(ctx.exception))

    def test_bad_date_rejected_with_line_number(self):
        # _txt 固定样例：表头 1-based 第 5 行，数据从第 6 行起 → 坏行是第 7 行
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t1\t2",
                                             "not-a-date\t1\t2"]))
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim", date_format="%Y/%m/%d %H:%M")
        self.assertIn("第 7 行", str(ctx.exception))

    def test_ambiguous_date_format_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["05/06/2023 00:00\t1\t2",
                                             "06/05/2023 00:10\t3\t4"]))
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim")
        self.assertIn("--date-format", str(ctx.exception))

    def test_explicit_date_format_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["02/04/2023 00:00\t1\t2"]))
            rep = tc.convert(src, Path(tmp) / "a.tim", date_format="%d/%m/%Y %H:%M")
        dt = datetime(2023, 4, 2)
        delta = dt - datetime(1, 1, 1)
        self.assertEqual(rep["outputs"][0]["first_ticks"],
                         (delta.days * 86400 + delta.seconds) * 10_000_000)

    def test_timezone_argument_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t1\t2"]))
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim", timezone="UTC+8")
        self.assertIn("禁止猜", str(ctx.exception))

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t1\t2"]))
            rep = tc.convert(src, None, dry_run=True)
            self.assertEqual(list(Path(tmp).glob("*.tim")), [])
        self.assertFalse(rep["outputs"][0].get("path"))

    def test_report_carries_provenance_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t1\t2"]))
            rep = tc.convert(src, Path(tmp) / "a.tim")
        prov = rep["provenance"]
        self.assertIn("MEASURED", prov["flag_semantics"])
        self.assertIn("INFERRED", prov["value_rounding"])
        self.assertIn("UNKNOWN", prov["missing_value_encoding"])

    def test_height_select_unknown_group_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t1\t2"]))
            with self.assertRaises(tc.ConvertError):
                tc.convert(src, Path(tmp) / "a.tim", height=80.0)


class TestCli(unittest.TestCase):
    def test_cli_json_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t1\t2"]))
            out = Path(tmp) / "a.tim"
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            proc = subprocess.run(
                [sys.executable, os.path.join(root, "mup_tim_convert.py"),
                 "--input", str(src), "--output", str(out), "--json"],
                capture_output=True, text=True, timeout=60, cwd=root)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertTrue(report["ok"])
            self.assertEqual(report["outputs"][0]["records"], 1)
            self.assertTrue(out.is_file())
            self.assertEqual(out.read_bytes()[:12], b"\x0bVERSION2.0\n")

    def test_cli_failure_exit_code_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", "no header here\r\n")
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            proc = subprocess.run(
                [sys.executable, os.path.join(root, "mup_tim_convert.py"),
                 "--input", str(src), "--output", str(Path(tmp) / "x.tim"), "--json"],
                capture_output=True, text=True, timeout=60, cwd=root)
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(json.loads(proc.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
