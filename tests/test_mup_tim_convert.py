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

    def test_scientific_notation_truly_rejected(self):
        # 复审 P3-2：报告宣称「科学计数法拒绝」→ 用形状白名单真拒绝（旧实现 1E5→100000）
        for text in ("1E5", "1e2", "2.5E-2", "1e30", "0.5e1"):
            with self.assertRaises(tc.ConvertError, msg=text):
                tc._fmt_value(text, 0, "h")
        # 普通十进制不受影响
        for text, want in (("1.5", "1.5"), ("-12.30", "-12.3"), ("100000", "100000")):
            self.assertEqual(tc._fmt_value(text, 0, "h"), want, text)

    def test_explicit_gb18030_encoding(self):
        # 复审 P2-2 支撑：中文 Windographer 常见 GB18030 源，显式 --encoding 可转
        header = "Date/Time\t风速_50m_Avg\t风向_50m_Avg\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t122.6"], header),
                         encoding="gb18030")
            rep = tc.convert(src, Path(tmp) / "a.tim", encoding="gb18030")
            recs = tc.parse_tim((Path(tmp) / "a.tim").read_bytes())
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44, 92])
        self.assertEqual(recs[0][1], [(44, "3.99"), (92, "122.6")])

    def test_auto_detects_gb18030_without_explicit_encoding(self):
        # 用户 dry-run 报错场景：中文 Windows 导出的 GBK 文本，未给 --encoding
        header = "Date/Time\t风速_50m_Avg\t风向_50m_Avg\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "gbk.txt", _txt(["2023/04/02 00:00\t3.991\t122.6"], header),
                         encoding="gb18030")
            rep = tc.convert(src, None, dry_run=True)
        self.assertEqual(rep["encoding"], "gb18030")
        self.assertTrue(any("gb18030" in w for w in rep["warnings"]), rep["warnings"])
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44, 92])

    def test_explicit_utf8_still_rejects_gb18030_input(self):
        # 显式编码是权威口径：不能悄悄回退，否则用户指定的口径被无视
        header = "Date/Time\t风速_50m_Avg\t风向_50m_Avg\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "gbk.txt", _txt(["2023/04/02 00:00\t3.991\t122.6"], header),
                         encoding="gb18030")
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim", encoding="utf-8", dry_run=True)
        self.assertIn("utf-8", ctx.exception.message)
        self.assertIn("gb18030", ctx.exception.message)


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


class TestAutoFailClosed(unittest.TestCase):
    """复审 P1-1：无 XML 自动识别把非风速/风向列错归类 → 明确识别的不进时序、其余 fail-closed。"""

    def test_temp_deg_c_column_is_ignored_with_per_column_warning(self):
        # 复审实测复现：[Deg C] 曾命中旧 _DIR_RE 的 \bdeg → 温度被当成风向 92。
        # 现在改为「识别为温度 → 忽略(0) + 逐列告警」，但绝不能变成 92。
        header = "Date/Time\tAnem_50m_Avg [m/s]\tTemp_50m_Avg [Deg C]\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t-12.3"], header))
            out = Path(tmp) / "a.tim"
            rep = tc.convert(src, out)
            recs = tc.parse_tim(out.read_bytes())
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44])
        self.assertEqual([c["header"] for c in rep["columns"]], ["Anem_50m_Avg [m/s]"])
        self.assertEqual(recs[0][1], [(44, "3.99")])       # 温度列不在时序里，更不是 92
        self.assertEqual(rep["ignored_columns"],
                         [{"position": 3, "header": "Temp_50m_Avg [Deg C]",
                           "family": "温度"}])
        self.assertTrue(any("Temp_50m_Avg" in text and "忽略" in text
                            for text in rep["warnings"]), rep["warnings"])

    def test_temp_2m_column_creates_no_fake_height_group(self):
        # 复审实测：Temp_2m_Avg 的 2m 曾命中高度记号 → 造出假高度组、错误指向数量不一致。
        # 忽略列不参与高度分组，所以 2m 不会再变成一个层。
        header = "Date/Time\tAnem_50m_Avg [m/s]\tTemp_2m_Avg [Deg C]\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t-12.3"], header))
            rep = tc.convert(src, Path(tmp) / "a.tim")
        self.assertEqual(rep["heights"], [50.0])            # 没有 2m 假层
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44])

    def test_known_non_wind_families_are_all_ignored(self):
        # 内网「测风数据」常把温度/气压/湿度/降水/电池/TI 一起导出：逐列识别 → 忽略 + 告警
        header = ("Date/Time\tAnem_50m_Avg [m/s]\tVane_50m_Avg [Deg]"
                  "\tTemp_2m_Avg [Deg C]\tBarometric_Avg [hPa]\tRH_2m_Avg [%]"
                  "\tPrecip_Sum [mm]\tBatt_Avg [V]\tTI_50m_Avg []\t")
        row = ("2023/04/02 00:00\t3.991\t122.6\t-12.3\t980.5\t61\t0.2\t12.8\t0.11\t")
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt([row], header))
            rep = tc.convert(src, Path(tmp) / "a.tim")
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44, 92])
        self.assertEqual([c["family"] for c in rep["ignored_columns"]],
                         ["温度", "气压", "湿度", "降水", "电池/电压", "湍流强度"])
        # 逐列一条告警（不是一条笼统告警）
        for header_text in ("Temp_2m_Avg", "Barometric_Avg", "RH_2m_Avg",
                            "Precip_Sum", "Batt_Avg", "TI_50m_Avg"):
            self.assertTrue(any(header_text in text and "忽略" in text
                                for text in rep["warnings"]), header_text)

    def test_unknown_column_still_fails_closed(self):
        # 识别不出的列（Sig=风速标准差，无 DataSens 证据）必须继续 fail-closed
        header = "Date/Time\tAnem_50m_Avg [m/s]\tSig_50m_Avg []\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t0.42"], header))
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim")
        msg = str(ctx.exception)
        self.assertIn("Sig_50m_Avg", msg)
        self.assertIn("--config-xml", msg)

    def test_self_contradictory_wind_unit_with_temp_name_fails_closed(self):
        # 「Temp_50m [m/s]」同时含非风族名与风速单位：不静默丢数据，交给人判
        header = "Date/Time\tAnem_50m_Avg [m/s]\tTemp_50m [m/s]\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t9.9"], header))
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim")
        self.assertIn("Temp_50m", str(ctx.exception))

    def test_ws_wd_naming_is_recognized(self):
        # 内网 C2536 实测列名口径：WS_140m_... [m/s] / WD_138m_... [°]（见该塔配置 XML）
        header = "Date/Time\tWS_140m_Avg_Revised [m/s]\tWD_138m_Avg_Revised [°]\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t122.6"], header),
                         encoding="utf-8")
            rep = tc.convert(src, Path(tmp) / "a.tim", dry_run=True)
        self.assertEqual([(c["data_sens"], c["height"]) for c in rep["columns"]],
                         [(44, 140.0), (92, 140.0)])
        self.assertEqual(rep["heights"], [140.0])

    def test_single_speed_single_dir_mismatched_token_attaches_to_speed_layer(self):
        # 内网 C2536 形状：表头风速 140m、风向 138m，而配置 XML 把风向 Height 定成 140。
        # 单风速单风向时只有一个层位可挂 → 按风速层归组，但必须响亮告警（不许静默）。
        header = "Date/Time\tWS_140m_Avg_Revised [m/s]\tWD_138m_Avg_Revised [°]\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t122.6"], header),
                         encoding="utf-8")
            rep = tc.convert(src, Path(tmp) / "a.tim", dry_run=True)
        warn = [t for t in rep["warnings"] if "138" in t and "140" in t]
        self.assertEqual(len(warn), 1, rep["warnings"])
        self.assertIn("不一致", warn[0])
        self.assertIn("传感器物理高度", warn[0])
        self.assertIn("--config-xml", warn[0])

    def test_dir_token_without_speed_token_keeps_single_layer(self):
        # 反向形状：风速列没高度记号、风向列有 → 也不能拆出「只有风向」的层
        header = "Date/Time\tAnem_Avg [m/s]\tWD_140m_Avg [°]\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t122.6"], header),
                         encoding="utf-8")
            rep = tc.convert(src, Path(tmp) / "a.tim", dry_run=True)
        self.assertEqual(rep["heights"], [0.0])              # 单层，高度由 --height 定
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44, 92])
        self.assertTrue(any("风速列没有" in text for text in rep["warnings"]),
                        rep["warnings"])

    def test_multi_channel_dir_only_layer_fails_closed_and_points_at_xml(self):
        # 真歧义：两个风速层 + 一个 55m 的风向（谁也不对应）→ 55m 层没有风速，
        # 无法计算风频，无 XML 时不许猜它属于哪层。
        header = ("Date/Time\tAnem_40m_Avg [m/s]\tAnem_60m_Avg [m/s]"
                  "\tWD_55m_Avg [°]\t")
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t1.5\t2.5\t110"], header),
                         encoding="utf-8")
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim")
        msg = str(ctx.exception)
        self.assertIn("55", msg)
        self.assertIn("--config-xml", msg)
        self.assertIn("WD_55m_Avg", msg)

    def test_gust_same_height_duplicate_sens_fails_closed(self):
        # 复审 P3-4：Gust_50m [m/s] 与 Anem_50m 同高 → 组内两个 44 → fail-closed
        header = "Date/Time\tAnem_50m_Avg [m/s]\tGust_50m [m/s]\tVane_50m_Avg [Deg]\t"
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.9\t5.1\t122.6"], header))
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim")
        msg = str(ctx.exception)
        self.assertIn("重复", msg)
        self.assertIn("Gust_50m", msg)

    def test_out_of_order_timestamps_fail_closed(self):
        # 复审 P3-5：金样时序 ticks 严格递增，乱序输入 → fail-closed
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:10\t3.5\t113.6",
                                             "2023/04/02 00:00\t3.9\t122.6"]))
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim")
        self.assertIn("乱序", str(ctx.exception))

    def test_normal_two_channel_still_passes_with_trailing_empty(self):
        # 收紧后正常两通道（含行尾空名尾列）仍通过
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt", _txt(["2023/04/02 00:00\t3.991\t122.6"]))
            rep = tc.convert(src, Path(tmp) / "a.tim")
        self.assertEqual(rep["columns"][0]["data_sens"], 44)
        self.assertEqual(rep["columns"][1]["data_sens"], 92)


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

    def test_gbk_config_xml_without_declaration_is_decoded(self):
        # 按塔 XML 也可能是 GBK（中文列名）：声明缺失时不能直接判「配置 XML 解析失败」
        xml_text = """<XMLSettings>
  <Separator>4</Separator> <HeaderLineNumber>3</HeaderLineNumber> <FirstDataLineNumber>4</FirstDataLineNumber>
  <SelectedEncoding>GBK</SelectedEncoding> <DoesDateAndTimeShareColumn>true</DoesDateAndTimeShareColumn>
  <DefaultHeight>50</DefaultHeight> <DateTimeFormat>yyyy/MM/dd HH:mm</DateTimeFormat>
  <Columns>
    <ColumnsSettings><Header>Date/Time</Header><DataSens>107</DataSens><Height /></ColumnsSettings>
    <ColumnsSettings><Header>风速_50m</Header><DataSens>44</DataSens><Height>50</Height></ColumnsSettings>
    <ColumnsSettings><Header>风向_50m</Header><DataSens>92</DataSens><Height /></ColumnsSettings>
  </Columns>
</XMLSettings>"""
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "g.txt",
                         "Created\r\n\r\nDate/Time\t风速_50m\t风向_50m\t\r\n"
                         "2023/04/02 00:00\t1.234\t45.6\t\r\n",
                         encoding="gb18030")
            xml = Path(tmp) / "g.xml"
            xml.write_bytes(xml_text.encode("gb18030"))
            rep = tc.convert(src, Path(tmp) / "g.tim", config_xml=xml)
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44, 92])
        self.assertEqual(rep["encoding"], "GBK")

    def test_xml_us_ascii_falls_back_to_actual_encoding(self):
        # 生成的按塔 XML 固定 SelectedEncoding=US-ASCII；GBK 文本（含中文元信息行）
        # 不能被这个模板值卡死：按文件实际编码读取，并在 warnings 写明 XML 声明不符。
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "g.txt",
                         "创建：Windographer 导出\r\n\r\n"
                         "Date/Time\tSpd [m/s]\tDir [Deg]\tSig []\t\r\n"
                         "2023/04/02 00:00\t1.234\t45.6\t0.2\t\r\n",
                         encoding="gb18030")
            xml = _write(tmp, "x.xml", self.XML, "utf-8")
            rep = tc.convert(src, None, config_xml=xml, dry_run=True)
        self.assertEqual(rep["encoding"], "gb18030")
        self.assertTrue(any("SelectedEncoding" in w for w in rep["warnings"]),
                        rep["warnings"])
        self.assertEqual(rep["columns"][0]["data_sens"], 44)

    def test_us_ascii_xml_with_latin1_degree_header_is_decoded(self):
        # 内网 2026-11-26：tim 表头 `... [°]` 的 ° 是单字节 0xB0；GB18030 会把
        # 0xB0 0x5D 组成「癞」，列名对映 fail-closed。解码层应先认 Latin-1。
        xml_text = """<XMLSettings>
  <Separator>4</Separator> <HeaderLineNumber>3</HeaderLineNumber> <FirstDataLineNumber>4</FirstDataLineNumber>
  <SelectedEncoding>US-ASCII</SelectedEncoding> <DoesDateAndTimeShareColumn>true</DoesDateAndTimeShareColumn>
  <DefaultHeight>50</DefaultHeight> <DateTimeFormat>yyyy/MM/dd HH:mm</DateTimeFormat>
  <Columns>
    <ColumnsSettings><Header>Date/Time</Header><DataSens>107</DataSens><Height /></ColumnsSettings>
    <ColumnsSettings><Header>Spd [m/s]</Header><DataSens>44</DataSens><Height>50</Height></ColumnsSettings>
    <ColumnsSettings><Header>Dir [°]</Header><DataSens>92</DataSens><Height /></ColumnsSettings>
  </Columns>
</XMLSettings>"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "x.txt"
            src.write_bytes(
                "Created\r\n\r\nDate/Time\tSpd [m/s]\tDir [°]\t\r\n"
                "2023/04/02 00:00\t1.234\t45.6\t\r\n".encode("latin-1"))
            xml = _write(tmp, "x.xml", xml_text, "utf-8")
            rep = tc.convert(src, Path(tmp) / "x.tim", config_xml=xml)
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44, 92])
        self.assertIn(rep["encoding"], ("cp1252", "latin-1"))
        joined = "\n".join(rep["warnings"])
        self.assertIn("SelectedEncoding", joined)
        self.assertIn("Latin-1", joined)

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

    def test_datasens_zero_column_present_in_file_is_skipped(self):
        # 复审 P3-3：XML 里 DataSens=0（忽略）的列（此 XML 的占位名 "_"）真实存在于
        # 表头 → 允许但跳过不进时序，不再报「没有对映」
        with tempfile.TemporaryDirectory() as tmp:
            src, xml = self._case(tmp)
            present = _write(tmp, "p.txt",
                             "Created\r\n\r\nDate/Time\tSpd [m/s]\tDir [Deg]\tSig []\t_\t\r\n"
                             "2023/04/02 00:00\t1.234\t45.6\t0.2\t9\t\r\n")
            rep = tc.convert(present, Path(tmp) / "p.tim", config_xml=xml)
            recs = tc.parse_tim((Path(tmp) / "p.tim").read_bytes())
        # 9（_ 列的值）没有进入 .tim；告警说明按 DataSens=0 跳过
        self.assertEqual(recs[0][1], [(44, "1.23"), (92, "45.6"), (104, "0.2")])
        self.assertTrue(any("'_'" in w and "DataSens=0" in w for w in rep["warnings"]))

    # --- 2026-11-25 内网回归：XML 与 tim.txt 表头的「同列不同写法」----------------
    # 内网 W2512960 配置信息.xml 由 Windographer 插件写出风向列 ``[°]``，而同一塔
    # 的 tim.txt 文本表头写 ``[]``（Windographer 的“无单位”写法）；转换器此前要求
    # 原文严格同名，第 5 步报「配置 XML 激活列 ...Rivesed [°] 在文件表头里找不到」，
    # 整链回滚。归一化/去单位基名对映即为该回归的修复口径（两侧原文仍写进 warning）。
    INTRANET_XML = """<?xml version="1.0"?>
<XMLSettings>
  <Separator>4</Separator> <HeaderLineNumber>3</HeaderLineNumber> <FirstDataLineNumber>4</FirstDataLineNumber>
  <SelectedEncoding>US-ASCII</SelectedEncoding> <DoesDateAndTimeShareColumn>true</DoesDateAndTimeShareColumn>
  <DefaultHeight>140</DefaultHeight> <DateTimeFormat>yyyy/MM/dd HH:mm</DateTimeFormat>
  <Columns>
    <ColumnsSettings><Header>Date/Time</Header><DataSens>107</DataSens><Height /></ColumnsSettings>
    <ColumnsSettings><Header>Ch1_Anem_140m_Avg_Rivesed [m/s]</Header><DataSens>44</DataSens><Height /></ColumnsSettings>
    <ColumnsSettings><Header>Ch13_Vane_138m_N_Avg_Rivesed [°]</Header><DataSens>92</DataSens><Height /></ColumnsSettings>
    <ColumnsSettings><Header>_</Header><DataSens>0</DataSens><Height /></ColumnsSettings>
  </Columns>
</XMLSettings>"""

    @staticmethod
    def _intranet_case(tmp, direction_unit):
        body = ("Created\r\n\r\n"
                "Date/Time\tCh1_Anem_140m_Avg_Rivesed [m/s]"
                "\tCh13_Vane_138m_N_Avg_Rivesed " + direction_unit + "\t\r\n"
                "2023/04/02 00:00\t1.234\t45.6\t\r\n")
        src = _write(tmp, "w.txt", body, encoding="utf-8")
        xml = _write(tmp, "w.xml", TestXmlMapping.INTRANET_XML, "utf-8")
        return src, xml

    def test_intranet_degree_unit_vs_empty_brackets_maps_by_base_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, xml = self._intranet_case(tmp, "[]")
            rep = tc.convert(src, Path(tmp) / "w.tim", config_xml=xml)
            recs = tc.parse_tim((Path(tmp) / "w.tim").read_bytes())
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44, 92])
        self.assertEqual([c["height"] for c in rep["columns"]], [140.0, 140.0])
        self.assertEqual(recs[0][1], [(44, "1.23"), (92, "45.6")])
        self.assertTrue(
            any("Ch13_Vane_138m_N_Avg_Rivesed [°]" in w and "单位" in w
                for w in rep["warnings"]), rep["warnings"])

    def test_quoted_empty_unit_maps_by_base_name(self):
        # 内网日志里出现过 ``['']`` 形状的单位串（与 XML 的 [°] 同列不同写法）
        with tempfile.TemporaryDirectory() as tmp:
            src, xml = self._intranet_case(tmp, "['']")
            rep = tc.convert(src, Path(tmp) / "w.tim", config_xml=xml, dry_run=True)
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44, 92])
        self.assertTrue(any("基名" in w for w in rep["warnings"]), rep["warnings"])

    def test_degree_variants_and_fullwidth_brackets_map_by_normalized_key(self):
        # º（U+00BA）、全角 ［］/Ｍ／Ｓ：NFKC + 度符号归一后是同一列
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "k.txt",
                         "Created\r\n\r\n"
                         "Date/Time\tCh1_Anem_140m_Avg_Rivesed ［Ｍ／Ｓ］"
                         "\tCh13_Vane_138m_N_Avg_Rivesed [º]\t\r\n"
                         "2023/04/02 00:00\t1.234\t45.6\t\r\n", encoding="utf-8")
            xml = _write(tmp, "k.xml", self.INTRANET_XML, "utf-8")
            rep = tc.convert(src, Path(tmp) / "k.tim", config_xml=xml, dry_run=True)
        self.assertEqual([c["data_sens"] for c in rep["columns"]], [44, 92])
        self.assertTrue(any("归一化" in w for w in rep["warnings"]), rep["warnings"])

    def test_ambiguous_base_name_fails_closed(self):
        # 文件里两列去掉单位后同名（[] 与 [°]）→ 不静默二选一
        with tempfile.TemporaryDirectory() as tmp:
            src = _write(tmp, "a.txt",
                         "Created\r\n\r\n"
                         "Date/Time\tCh1_Anem_140m_Avg_Rivesed [m/s]"
                         "\tCh13_Vane_138m_N_Avg_Rivesed []"
                         "\tCh13_Vane_138m_N_Avg_Rivesed [°]\t\r\n"
                         "2023/04/02 00:00\t1.234\t45.6\t90.1\t\r\n", encoding="utf-8")
            xml = _write(tmp, "a.xml", self.INTRANET_XML.replace(
                "Ch13_Vane_138m_N_Avg_Rivesed [°]", "Ch13_Vane_138m_N_Avg_Rivesed [deg]"), "utf-8")
            with self.assertRaises(tc.ConvertError) as ctx:
                tc.convert(src, Path(tmp) / "a.tim", config_xml=xml)
        self.assertIn("无法无歧义", str(ctx.exception))

    def test_dotnet_fraction_format_fails_closed(self):
        # 复审 P3-6：.NET f 记号（定宽秒小数）与 strptime %f（变宽）语义有歧义 → fail-closed
        with self.assertRaises(tc.ConvertError) as ctx:
            tc._dotnet_dateformat_to_strptime("yyyy-MM-dd HH:mm:ss.fff")
        self.assertIn("f", str(ctx.exception))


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
