# encoding: utf-8
"""china_admin 离线行政区定位测试。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import china_admin  # noqa: E402


class ChinaAdminDataTests(unittest.TestCase):

    def test_dataset_exists_and_is_available(self):
        self.assertTrue(china_admin.available())
        self.assertTrue(os.path.isfile(os.path.join(
            china_admin.DATA_DIR, "country.json")))
        self.assertTrue(os.path.isfile(os.path.join(
            china_admin.DATA_DIR, "index.json")))
        index = china_admin.load_index()
        self.assertEqual(index.get("source"),
                         "https://geo.datav.aliyun.com/areas_v3/bound/")
        features = china_admin.country_features()
        self.assertGreaterEqual(len(features), 34)
        self.assertEqual(len(china_admin.province_features("130000")), 11)

    def test_locate_known_points(self):
        cases = [
            (116.405, 39.905, "北京市", "北京市"),
            (114.514, 38.042, "河北省", "河北省 · 石家庄市"),
            (87.617, 43.793, "新疆维吾尔自治区",
             "新疆维吾尔自治区 · 乌鲁木齐市"),
            (121.473, 31.230, "上海市", "上海市"),
            (113.264, 23.129, "广东省", "广东省 · 广州市"),
            (104.066, 30.573, "四川省", "四川省 · 成都市"),
            (126.535, 45.803, "黑龙江省", "黑龙江省 · 哈尔滨市"),
            (91.140, 29.645, "西藏自治区", "西藏自治区 · 拉萨市"),
        ]
        for lon, lat, province, display in cases:
            with self.subTest(lon=lon, lat=lat):
                result = china_admin.locate(lon, lat)
                self.assertIsNotNone(result)
                self.assertEqual(result["province"], province)
                self.assertEqual(result["display"], display)
                self.assertTrue(result["province_adcode"].isdigit())

    def test_outside_china_returns_none(self):
        self.assertIsNone(china_admin.locate(0.0, 0.0))
        self.assertIsNone(china_admin.locate(139.7, 35.7))

    def test_municipality_display_does_not_include_district(self):
        beijing = china_admin.locate(116.405, 39.905)
        shanghai = china_admin.locate(121.473, 31.230)
        self.assertIsNotNone(beijing)
        self.assertIsNotNone(shanghai)
        self.assertEqual(beijing["display"], "北京市")
        self.assertEqual(shanghai["display"], "上海市")
        self.assertNotIn("区", beijing["display"])
        self.assertNotIn("区", shanghai["display"])

    def test_missing_data_dir_returns_none_without_raising(self):
        missing = os.path.join(tempfile.gettempdir(),
                               "_china_admin_missing_for_test")
        with mock.patch.object(china_admin, "DATA_DIR", missing):
            self.assertFalse(china_admin.available())
            self.assertEqual(china_admin.country_features(), [])
            self.assertEqual(china_admin.province_features("130000"), [])
            self.assertEqual(china_admin.boundary_rings("130100"), [])
            self.assertIsNone(china_admin.locate(114.514, 38.042))

    def test_corrupt_json_returns_none_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "country.json"), "w",
                      encoding="utf-8") as handle:
                handle.write("{not-json")
            with open(os.path.join(tmp, "index.json"), "w",
                      encoding="utf-8") as handle:
                handle.write("{}")
            with mock.patch.object(china_admin, "DATA_DIR", tmp):
                self.assertIsNone(china_admin.locate(114.514, 38.042))

    def test_point_in_polygon_respects_holes(self):
        outer = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
        hole = [(4.0, 4.0), (6.0, 4.0), (6.0, 6.0), (4.0, 6.0)]
        polygon = [outer, hole]
        self.assertTrue(china_admin._point_in_polygon(1.0, 1.0, polygon))
        self.assertFalse(china_admin._point_in_polygon(5.0, 5.0, polygon))
        self.assertFalse(china_admin._point_in_polygon(11.0, 5.0, polygon))

    def test_data_files_are_utf8_without_bom(self):
        paths = [os.path.join(china_admin.DATA_DIR, "country.json"),
                 os.path.join(china_admin.DATA_DIR, "index.json")]
        for path in paths:
            with open(path, "rb") as handle:
                self.assertNotEqual(handle.read(3), b"\xef\xbb\xbf", path)
        with open(paths[0], "r", encoding="utf-8") as handle:
            json.load(handle)

    def test_boundary_rings_for_city_and_province(self):
        city = china_admin.boundary_rings("130100")
        province = china_admin.boundary_rings("130000")
        self.assertTrue(city)
        self.assertTrue(province)
        self.assertTrue(all(len(ring) >= 3 for ring in city))
        self.assertGreater(sum(len(ring) for ring in city), 0)

    def test_municipality_adcodes(self):
        codes = china_admin.municipality_adcodes()
        self.assertIn("110000", codes)
        self.assertIn("500000", codes)
        self.assertIn("810000", codes)
        self.assertIn("820000", codes)


if __name__ == "__main__":
    unittest.main()
