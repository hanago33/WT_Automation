# encoding: utf-8
"""投影带号（2026-11-27 内网错带）：WKT 模板族 / 坐标带校验 / 带号推断。

这些纯函数是「工程投影必须来自数据」的唯一 owner：
  - build_prefixed_gk_wkt：按 EPSG 生成 MUP 目录同款 WKT（4531 逐字节锚证）；
  - coordinate_band_problem：坐标 X ↔ 投影带号一致性（错带 fail-closed）；
  - prefixed_epsg_from_easting：解析不到 EPSG 时按坐标前缀兜底（40 带 → 4528）。

不连库、不读 tif、不启 GUI。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_terrain_import as mti


class TestWktTemplate(unittest.TestCase):
    def test_4531_template_matches_official_text_byte_for_byte(self):
        # 官方 4531 WKT 是 MUP 目录文本的锚样：模板族生成的文本必须逐字节相同，
        # 否则 MBASiteViewModel 的字符串相等判定会把站点当成「目录里没有」。
        self.assertEqual(mti.build_prefixed_gk_wkt(4531), mti.OFFICIAL_WKT_4531)

    def test_zone40_epsg4528_template(self):
        wkt = mti.build_prefixed_gk_wkt(4528)
        self.assertIsNotNone(wkt)
        self.assertIn('zone 40', wkt)
        self.assertIn('PARAMETER["central_meridian", 120]', wkt)
        self.assertIn('PARAMETER["false_easting", 40500000]', wkt)
        self.assertIn('AUTHORITY["EPSG", "4528"]', wkt)
        self.assertEqual(mti.wkt_epsg_number(wkt), 4528)
        self.assertEqual(mti.wkt_false_easting(wkt), 40500000.0)

    def test_six_degree_prefixed_series(self):
        # 6° 带系 13 带 = EPSG:4491，中央经线 75（6×13−3），假东 13500000
        wkt = mti.build_prefixed_gk_wkt(4491)
        self.assertIsNotNone(wkt)
        self.assertIn("6-degree Gauss-Kruger zone 13", wkt)
        self.assertIn('PARAMETER["central_meridian", 75]', wkt)
        self.assertIn('PARAMETER["false_easting", 13500000]', wkt)

    def test_non_prefixed_and_geographic_epsg_are_unsupported(self):
        # 非前缀版（假东 50 万）与地理坐标系不在模板族：调用方转 --wkt-file
        for epsg in (4547, 4326, 4555, 0):
            self.assertIsNone(mti.build_prefixed_gk_wkt(epsg), epsg)


class TestBandProblem(unittest.TestCase):
    def test_matching_band_passes(self):
        self.assertIsNone(mti.coordinate_band_problem(43552948.938, 4531))
        self.assertIsNone(mti.coordinate_band_problem(40533190.0, 4528))

    def test_zone43_projection_with_zone40_coordinate_is_flagged(self):
        problem = mti.coordinate_band_problem(40533190.0, 4531)
        self.assertIsNotNone(problem)
        self.assertIn("投影带号与坐标不一致", problem)
        self.assertIn("40", problem)

    def test_zone40_projection_with_zone43_coordinate_is_flagged(self):
        problem = mti.coordinate_band_problem(43552948.938, 4528)
        self.assertIsNotNone(problem)
        self.assertIn("43", problem)

    def test_non_prefixed_projection_rejects_prefixed_coordinate(self):
        # 假东 50 万的 EPSG（CM 命名版）配带前缀坐标同样是错带
        self.assertIsNotNone(mti.coordinate_band_problem(43552948.938, 4547))

    def test_unknown_projection_has_no_band_rule(self):
        self.assertIsNone(mti.coordinate_band_problem(43552948.938, 4326))


class TestEpsgInference(unittest.TestCase):
    def test_zone_prefix_maps_to_epsg(self):
        self.assertEqual(mti.prefixed_epsg_from_easting(40533190.0), 4528)
        self.assertEqual(mti.prefixed_epsg_from_easting(43552948.938), 4531)
        self.assertEqual(mti.prefixed_epsg_from_easting(39533190.0), 4527)

    def test_six_degree_series_inference(self):
        self.assertEqual(mti.prefixed_epsg_from_easting(13500000.0), 4491)
        self.assertEqual(mti.prefixed_epsg_from_easting(19500000.0), 4497)

    def test_unprefixed_or_non_numeric_returns_none(self):
        for value in (0, 533190.0, None, "abc"):
            self.assertIsNone(mti.prefixed_epsg_from_easting(value), value)

    def test_round_trip_through_band_check(self):
        # 推断出来的 EPSG 必须能通过同一条带校验（唯一 owner，不自相矛盾）
        for x in (40533190.0, 43552948.938, 13500000.0):
            epsg = mti.prefixed_epsg_from_easting(x)
            self.assertIsNotNone(epsg)
            self.assertIsNone(mti.coordinate_band_problem(x, epsg))


if __name__ == "__main__":
    unittest.main()