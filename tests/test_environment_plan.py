# encoding: utf-8
"""mup_environment_plan 纯逻辑测试 + 输入根别名 + 资料库 footprint 解析。

覆盖：本地层优先/去重/排序、计算域→WGS84、覆盖比例、缺口推荐、
FootprintJSON 解析边界、`03-WT输入文件` 变体输入根识别。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mup_environment_library as mel  # noqa: E402
import mup_environment_plan as mep  # noqa: E402
import wt_project_workdir_parser as wp  # noqa: E402


class LayerOrderTests(unittest.TestCase):

    def test_normalize_local_and_library(self):
        local = mep.normalize_layer({"kind": "local", "path": r"D:\t\a.tif"})
        self.assertEqual(local["kind"], "local")
        self.assertEqual(local["origin"], "project")
        self.assertEqual(local["title"], "a.tif")
        library = mep.normalize_layer({"kind": "library", "selector": "G1",
                                       "title": "分幅1"})
        self.assertEqual(library["selector"], "G1")
        # 旧式 {id/title} 条目按资料库选择处理
        legacy = mep.normalize_layer({"id": "G2", "title": "旧选择"})
        self.assertEqual(legacy["kind"], "library")
        self.assertEqual(legacy["selector"], "G2")
        self.assertIsNone(mep.normalize_layer({"kind": "local", "path": ""}))
        self.assertIsNone(mep.normalize_layer(None))

    def test_build_plan_local_first_and_dedupe(self):
        local = [{"kind": "local", "path": r"D:\t\a.tif"},
                 {"kind": "local", "path": r"D:\t\A.TIF"}]   # 同路径大小写不同
        libs = [{"kind": "library", "selector": "G1"},
                {"kind": "local", "path": r"D:\t\a.tif"}]   # 与本地重复 → 丢弃
        plan = mep.build_plan(local, libs)
        self.assertEqual([layer["kind"] for layer in plan], ["local", "library"])
        self.assertEqual(len(plan), 2)

    def test_ordered_layers_assigns_contiguous_index_and_stack(self):
        ordered = mep.ordered_layers([
            {"kind": "local", "path": r"D:\t\a.tif"},
            {"kind": "library", "selector": "G1"},
            {"kind": "library", "selector": "G2"},
        ])
        self.assertEqual([item["file-order-index"] for item in ordered], [0, 1, 2])
        self.assertEqual([item["stack"] for item in ordered], [False, True, True])

    def test_add_local_layers_goes_first_and_dedupes(self):
        plan = [{"kind": "library", "selector": "G1", "title": "库内"}]
        out = mep.add_local_layers(
            plan, [r"D:\t\new2.tif", r"D:\t\new1.tif", r"D:\t\NEW2.tif"])
        self.assertEqual([layer["kind"] for layer in out],
                         ["local", "local", "library"])
        self.assertEqual([layer["title"] for layer in out[:2]],
                         ["new2.tif", "new1.tif"])
        # 已在计划里的本地层不重复追加，且顺序不变
        again = mep.add_local_layers(out, [r"D:\t\new1.tif"])
        self.assertEqual([layer["title"] for layer in again],
                         ["new2.tif", "new1.tif", "库内"])

    def test_move_remove(self):
        layers = [{"kind": "library", "selector": name} for name in ("A", "B", "C")]
        self.assertEqual([x["selector"] for x in mep.move_layer(layers, 2, -1)],
                         ["A", "C", "B"])
        self.assertEqual([x["selector"] for x in mep.move_layer(layers, 0, -1)],
                         ["A", "B", "C"])
        self.assertEqual([x["selector"] for x in mep.remove_layer(layers, 1)],
                         ["A", "C"])
        self.assertEqual(mep.remove_layer(layers, 9), layers)


class CoverageTests(unittest.TestCase):

    DOMAIN = {"west": 120.0, "south": 30.0, "east": 120.1, "north": 30.1}

    def test_full_partial_outside(self):
        full = {"west": 119.9, "south": 29.9, "east": 120.2, "north": 30.2}
        self.assertEqual(mep.coverage_state(self.DOMAIN, [full])["state"], "covers")
        half = {"west": 119.9, "south": 29.9, "east": 120.05, "north": 30.2}
        state = mep.coverage_state(self.DOMAIN, [half])
        self.assertEqual(state["state"], "partial")
        self.assertAlmostEqual(state["ratio"], 0.5, delta=0.06)
        outside = {"west": 121.0, "south": 31.0, "east": 121.1, "north": 31.1}
        self.assertEqual(mep.coverage_state(self.DOMAIN, [outside])["state"], "outside")
        self.assertEqual(mep.coverage_state(None, [full])["state"], "unknown")
        self.assertEqual(mep.coverage_state(self.DOMAIN, [None])["state"], "outside")

    def test_unknown_bounds_do_not_count_as_covered(self):
        boxes = [None, {"west": 120.0, "south": 30.0, "east": 120.05, "north": 30.1}]
        self.assertLess(mep.coverage_ratio(self.DOMAIN, boxes), 1.0)

    def test_recommend_only_additive_tiles(self):
        good_left = {"west": 119.9, "south": 29.9, "east": 120.05, "north": 30.2}
        good_right = {"west": 120.05, "south": 29.9, "east": 120.2, "north": 30.2}
        outside = {"west": 121.0, "south": 31.0, "east": 121.1, "north": 31.1}
        candidates = [
            {"selector": "G1", "title": "左", "bounds_wgs84": good_left},
            {"selector": "G2", "title": "右", "bounds_wgs84": good_right},
            {"selector": "G3", "title": "场外", "bounds_wgs84": outside},
            {"selector": "G4", "title": "无边界", "bounds_wgs84": None},
        ]
        picked = mep.recommend_layers(candidates, self.DOMAIN)
        # 两块分幅的边际收益相同，顺序由标题决胜 → 只断言「都选中、不选场外/无边界的」
        self.assertEqual({item["selector"] for item in picked}, {"G1", "G2"})
        self.assertEqual(len(picked), 2)
        # 已加入的条目不重复推荐
        picked = mep.recommend_layers(candidates, self.DOMAIN,
                                      existing_keys={"library:g1"})
        self.assertEqual([item["selector"] for item in picked], ["G2"])
        # 目标未知 → 不推荐
        self.assertEqual(mep.recommend_layers(candidates, None), [])

    def test_coverage_text(self):
        self.assertIn("已覆盖", mep.coverage_text(
            "地形", self.DOMAIN,
            [{"west": 119, "south": 29, "east": 121, "north": 31}]))
        self.assertIn("未知", mep.coverage_text("地形", None, []))
        self.assertIn("不相交", mep.coverage_text("地形", self.DOMAIN, []))


class DomainTests(unittest.TestCase):

    def test_missing_coordinates_are_unknown(self):
        domain = mep.domain_bbox({}, 4531)
        self.assertIsNone(domain["bbox_wgs84"])
        self.assertIn("缺少", domain["note"])

    def test_unsupported_epsg_is_unknown(self):
        summary = {"domain_center_x": "500000", "domain_center_y": "3400000",
                   "domain_outer_radius": "3000"}
        domain = mep.domain_bbox(summary, 99999)
        self.assertIsNone(domain["bbox_wgs84"])
        self.assertIn("未知", domain["note"])

    def test_cgcs2000_domain_converts_to_wgs84(self):
        summary = {"domain_center_x": "43500000", "domain_center_y": "5150000",
                   "domain_outer_radius": "3000"}
        domain = mep.domain_bbox(summary, 4531)
        bounds = domain["bbox_wgs84"]
        self.assertIsNotNone(bounds)
        self.assertTrue(125 <= bounds["west"] <= 135, bounds)
        self.assertTrue(40 <= bounds["south"] <= 50, bounds)

    def test_local_raster_bounds_from_synthetic_tiff(self):
        from test_terrain_import import _write_tif
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        path = Path(tmp) / "tile.tif"
        _write_tif(path, width=20, height=20, sx=15.0, sy=15.0,
                   user_defined=False, projected_epsg=4531)
        bounds = mep.local_raster_bounds(str(path), 4531)
        self.assertIsNotNone(bounds)
        self.assertTrue(125 <= bounds["west"] <= 135, bounds)
        self.assertTrue(40 <= bounds["south"] <= 50, bounds)
        self.assertIsNone(mep.local_raster_bounds(str(Path(tmp) / "missing.tif"), 4531))

    def test_local_raster_bounds_prefers_file_epsg_over_project_default(self):
        """tif 自己的 EPSG 优先：项目默认投影不得改写一份不同投影的分幅。"""
        import mup_terrain_import as mti
        from test_terrain_import import _write_tif
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        path = Path(tmp) / "tile_4547.tif"
        _write_tif(path, width=8, height=8, sx=15.0, sy=15.0,
                   user_defined=False, projected_epsg=4547)
        seen = {}

        def fake_footprint(meta, epsg=None):
            seen["epsg"] = epsg
            return mti.ImportResult(True, mti.ImportCode.OK, "ok",
                                    data={"corners": [(0, 0), (0, 1), (1, 1), (1, 0)]})

        with mock.patch.object(mti, "footprint_corners", side_effect=fake_footprint):
            mep.local_raster_bounds(str(path), 4531)
        self.assertEqual(seen["epsg"], 4547)

    def test_local_raster_bounds_falls_back_to_default_for_user_defined(self):
        """user-defined(32767) 没有可用 EPSG：才用项目/预览口径兜底。"""
        import mup_terrain_import as mti
        from test_terrain_import import _write_tif
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        path = Path(tmp) / "tile_ud.tif"
        _write_tif(path, width=8, height=8, sx=15.0, sy=15.0,
                   user_defined=True)
        seen = {}

        def fake_footprint(meta, epsg=None):
            seen["epsg"] = epsg
            return mti.ImportResult(True, mti.ImportCode.OK, "ok",
                                    data={"corners": [(0, 0), (0, 1), (1, 1), (1, 0)]})

        with mock.patch.object(mti, "footprint_corners", side_effect=fake_footprint):
            mep.local_raster_bounds(str(path), 4531)
        self.assertEqual(seen["epsg"], 4531)


class FootprintParseTests(unittest.TestCase):

    def test_polygon_and_multipolygon(self):
        polygon = {"type": "Polygon", "coordinates": [[
            [120.0, 30.0], [120.2, 30.0], [120.2, 30.4], [120.0, 30.4], [120.0, 30.0]]]}
        bounds = mel.parse_wgs84_bounds(json.dumps(polygon))
        self.assertEqual(bounds, {"west": 120.0, "south": 30.0,
                                  "east": 120.2, "north": 30.4})
        multi = {"type": "MultiPolygon", "coordinates": [
            [[[120.0, 30.0], [120.1, 30.0], [120.1, 30.1], [120.0, 30.0]]],
            [[[121.0, 31.0], [121.2, 31.0], [121.2, 31.2], [121.0, 31.0]]],
        ]}
        bounds = mel.parse_wgs84_bounds(json.dumps(multi))
        self.assertEqual(bounds["west"], 120.0)
        self.assertEqual(bounds["east"], 121.2)

    def test_projected_or_garbage_is_unknown(self):
        projected = {"type": "Polygon", "coordinates": [[
            [43500000, 5150000], [43501000, 5150000],
            [43501000, 5151000], [43500000, 5151000]]]}
        self.assertIsNone(mel.parse_wgs84_bounds(json.dumps(projected)))
        self.assertIsNone(mel.parse_wgs84_bounds("not json"))
        self.assertIsNone(mel.parse_wgs84_bounds(""))
        self.assertIsNone(mel.parse_wgs84_bounds(json.dumps({"type": "Point",
                                                             "coordinates": [1, 2]})))

    def test_scan_db_reads_footprint_column(self):
        footprint = json.dumps({"type": "Polygon", "coordinates": [[
            [120.0, 30.0], [120.1, 30.0], [120.1, 30.1], [120.0, 30.0]]]})
        row = ["g1", "TILE", "1", "tile.tif", "5", "4531", "MTDGeoDataFile",
               "f1", "", r"DATAFILES\OROGRAPHY\tile.tif", "tile.tif",
               "MTDFileOrography", "", "", "100", footprint]
        import mup_weather_import as mw
        from unittest import mock

        def _fake(db, sql, timeout=120, var_width=None):
            return [row]

        with mock.patch.object(mw, "_query_rows", side_effect=_fake):
            entries = mel.scan_db("DB_verify", mel.NATURE_TERRAIN)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].bounds_wgs84["east"], 120.1)
        self.assertIn("bounds_wgs84", entries[0].to_dict())


class InputRootAliasTests(unittest.TestCase):

    def _project(self, folder_name):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        root = os.path.join(tmp, folder_name)
        os.makedirs(os.path.join(root, "粗糙度"))
        Path(os.path.join(root, "粗糙度", "rough1.tif")).write_bytes(b"II*\x00")
        return tmp

    def test_alias_folder_is_recognized(self):
        tmp = self._project("03-WT输入文件")
        summary = wp.summarize_project_work_dir(tmp)
        self.assertTrue(summary["input_root_alias"])
        self.assertEqual(os.path.basename(summary["input_root"]), "03-WT输入文件")
        rasters = [os.path.basename(p) for p in summary["roughness_raster_files"]]
        self.assertEqual(rasters, ["rough1.tif"])

    def test_canonical_folder_wins_over_alias(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        os.makedirs(os.path.join(tmp, "03-WT输入", "粗糙度"))
        os.makedirs(os.path.join(tmp, "03-WT输入文件"))
        Path(os.path.join(tmp, "03-WT输入", "粗糙度", "rough1.tif")).write_bytes(b"II*\x00")
        summary = wp.summarize_project_work_dir(tmp)
        self.assertFalse(summary["input_root_alias"])
        self.assertEqual(os.path.basename(summary["input_root"]), "03-WT输入")

    def test_natural_order_of_roughness_tiles(self):
        tmp = self._project("03-WT输入")
        root = os.path.join(tmp, "03-WT输入", "粗糙度")
        os.remove(os.path.join(root, "rough1.tif"))
        for name in ("分幅10.tif", "分幅2.tif", "分幅1.tif"):
            Path(os.path.join(root, name)).write_bytes(b"II*\x00")
        summary = wp.summarize_project_work_dir(tmp)
        names = [os.path.basename(p) for p in summary["roughness_raster_files"]]
        self.assertEqual(names, ["分幅1.tif", "分幅2.tif", "分幅10.tif"])


if __name__ == "__main__":
    unittest.main()
