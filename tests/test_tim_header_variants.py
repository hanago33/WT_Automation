# -*- coding: utf-8 -*-
"""tim 表头变体：测量高度/风向识别必须与 mup_tim_convert 同一口径。

2026-12-07 内网第二套项目（CS1802）：同一导出的表头写成
``Speed 180 m Synthesized Revised [m/s]`` / ``Direction 180 m ... [°]``，
项目表生成器当时只认 ``Ch2_Anem_180.00m_`` 连写，导致
「tim 表头没有可识别的测量高度」直接拦下全链构建。
"""
import os
import shutil
import tempfile
import unittest

import mup_tim_convert as timc
import mup_project_excel_fill as fill


def _readable_tim(height="180 m"):
    lines = [
        "Windographer file export",
        "Latitude = 40.000000",
        "Longitude = 95.000000",
        "Elevation = 1500.0",
        "Mast = CS1802",
        "Measurement height = %s" % height,
        "Units: m/s, deg",
        "Site = CS1802",
        "Project = test",
        "Client = test",
        "Export date = 2024-03-01",
        "Time zone = UTC+8",
        "Date/Time\tSector\tSpeed %s Synthesized Revised [m/s]\t"
        "Direction %s Synthesized Revised [°]" % (height, height),
        "2024-03-01 00:00\t0\t5.2\t95",
        "2024-03-01 01:00\t0\t6.1\t100",
        "2024-03-01 02:00\t1\t7.3\t110",
        "2024-03-01 03:00\t2\t8.0\t120",
    ]
    return "\n".join(lines) + "\n"


def _write(tmp, name, text):
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return path


class TimMeasureHeightTests(unittest.TestCase):
    def test_readable_header_with_space_before_m(self):
        self.assertEqual(timc.parse_measure_height(_readable_tim()), 180.0)

    def test_concat_windographer_channel_still_recognised(self):
        text = ("Date/TimeCh2_Anem_180.00m_SE_Avg_m/s [m/s]"
                "Ch13_Vane_180.00m_N_Avg_Deg []\n")
        self.assertEqual(timc.parse_measure_height(text), 180.0)

    def test_temperature_height_is_not_used(self):
        text = ("Date/Time\tTemp 2 m Avg [Deg C]\t"
                "Speed 120 m Synthesized Revised [m/s]\n")
        self.assertEqual(timc.parse_measure_height(text), 120.0)

    def test_no_height_token_returns_none(self):
        text = ("Date/Time\tSpeed Synthesized Revised [m/s]\t"
                "Direction Synthesized Revised [°]\n")
        self.assertIsNone(timc.parse_measure_height(text))

    def test_readable_header_with_semicolon_separator(self):
        text = ("Date/Time;Speed 140 m Avg [m/s];Direction 140 m Avg [°]\n"
                "2024-03-01 00:00;5.2;95\n")
        self.assertEqual(timc.parse_measure_height(text), 140.0)

    def test_excel_fill_uses_shared_parser(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = _write(tmp, "CS1802-20240301-20250301-180m-tim.txt",
                      _readable_tim())
        self.assertEqual(fill._tim_measure_height(path), 180.0)

    def test_excel_fill_sector_directions_reads_readable_header(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = _write(tmp, "CS1802-tim.txt", _readable_tim())
        # 95/100/110° 落在第 5 扇区（终点 112°），120° 落在第 6 扇区（终点 135°）
        self.assertEqual(fill._tim_sector_directions(path), [112, 135])


class TimDirectionRecognitionTests(unittest.TestCase):
    def test_full_direction_word_is_wind_direction(self):
        self.assertIsNotNone(
            timc._DIR_RE.search("Direction 180 m Synthesized Revised [°]"))

    def test_temperature_deg_c_is_not_direction_in_auto_path(self):
        # 自动识别路径里温度列由 _IGNORE_FAMILIES 归为忽略，不会进 92。
        self.assertIsNone(timc._DIR_RE.search("Temp 50 m Avg [Deg C]"))
        self.assertEqual(timc._ignore_family("Temp 50 m Avg [Deg C]"), "温度")


if __name__ == "__main__":
    unittest.main()
