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

    def test_normalize_keeps_valid_coverage_bounds_and_drops_bad_ones(self):
        """扫描/读头得到的覆盖边界随计划存活（步骤 1 体检卡不再一律“未知”）。"""
        bounds = {"west": 116.8, "south": 26.8, "east": 117.2, "north": 27.4}
        library = mep.normalize_layer({"kind": "library", "selector": "G1",
                                       "bounds_wgs84": bounds})
        self.assertEqual(library["bounds_wgs84"], bounds)
        local = mep.normalize_layer({"kind": "local", "path": r"D:\t\a.tif",
                                     "bounds_wgs84": dict(bounds)})
        self.assertEqual(local["bounds_wgs84"], bounds)
        # 去重保留边界（预览加载已保存计划走这条）
        deduped = mep.dedupe_layers([
            {"kind": "library", "selector": "G1", "bounds_wgs84": bounds},
            {"kind": "library", "selector": "g1", "bounds_wgs84": {}},
        ])
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]["bounds_wgs84"], bounds)
        # 坏框（缺键/反向/非数字）一律丢弃，展示层不拿脏几何下结论
        for bad in ({"west": 1, "south": 2, "east": 3},
                    {"west": 4, "south": 2, "east": 3, "north": 5},
                    {"west": "x", "south": 2, "east": 3, "north": 5},
                    None, "not-a-box"):
            self.assertNotIn("bounds_wgs84", mep.normalize_layer(
                {"kind": "library", "selector": "G2", "bounds_wgs84": bad}))

    def test_normalize_keeps_library_file_kind_and_drops_unknown(self):
        """文件型/OGC 分类随计划存活：预览⑤靠它决定是否显示「一键填入索引」。"""
        for kind in ("file", "ogc", "FILE"):
            layer = mep.normalize_layer({"kind": "library", "selector": "G1",
                                         "file_kind": kind})
            self.assertEqual(layer["file_kind"], kind.lower())
        # 未知/脏值不得当成 OGC 放行（否则文件型层会漏掉必需的索引提示）
        for bad in ("", "unknown", None, "ogc-stream"):
            layer = mep.normalize_layer({"kind": "library", "selector": "G1",
                                         "file_kind": bad})
            self.assertNotIn("file_kind", layer)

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
        self.assertIsNone(domain["center_wgs84"])
        self.assertIn("未知", domain["note"])

    def test_cgcs2000_domain_converts_to_wgs84(self):
        summary = {"domain_center_x": "43500000", "domain_center_y": "5150000",
                   "domain_outer_radius": "3000"}
        domain = mep.domain_bbox(summary, 4531)
        bounds = domain["bbox_wgs84"]
        self.assertIsNotNone(bounds)
        self.assertIsNotNone(domain["center_wgs84"])
        self.assertTrue(bounds["west"] <= domain["center_wgs84"]["lon"] <= bounds["east"])
        self.assertTrue(bounds["south"] <= domain["center_wgs84"]["lat"] <= bounds["north"])
        self.assertTrue(125 <= bounds["west"] <= 135, bounds)
        self.assertTrue(40 <= bounds["south"] <= 50, bounds)

    def test_nasadem_4326_terrain_with_zone40_center_resolves_to_4528_and_covers(self):
        """内网 2026-12-08 实测：4326 分幅 + 40 带 X=40390100 必须按 4528 判覆盖。"""
        import mup_project_excel_fill as mpef

        summary = {
            "domain_center_x": 40390100,
            "domain_center_y": 3960000,
            "domain_outer_radius": 10500,
            "terrain_epsg": 4326,
        }
        epsg, basis, warnings = mpef.resolve_project_epsg(summary)
        self.assertEqual(epsg, 4528)
        self.assertEqual(basis, "inferred_from_center_x")
        self.assertTrue(any("4326" in w and "4528" in w for w in warnings), warnings)

        domain = mep.domain_bbox(summary, epsg)
        bounds = domain["bbox_wgs84"]
        self.assertIsNotNone(bounds)
        # 40 带中心 40390100, 3960000 在北纬 35°、东经 118.7° 左右，被 n35_e118 分幅覆盖
        tile = {"west": 118.0, "south": 35.0, "east": 119.5, "north": 36.5}
        self.assertEqual(mep.coverage_state(bounds, [tile])["state"], "covers")

        # 对照：直接把 4326 当工程投影传给 domain_bbox 会越界返回 None（旧 bug 根因）
        old_domain = mep.domain_bbox(summary, 4326)
        self.assertIsNone(old_domain["bbox_wgs84"])
        self.assertIn("未知", old_domain["note"])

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
        # 真实几何也要保留（MUP 用 Contains，不是外包框相交）。
        self.assertEqual(len(entries[0].footprint_wgs84), 1)
        self.assertEqual(len(entries[0].footprint_wgs84[0]["exterior"]), 4)
        self.assertIn("footprint_wgs84", entries[0].to_dict())

    def test_parse_footprint_keeps_holes_and_multipolygon(self):
        donut = {"type": "Polygon", "coordinates": [
            [[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]],
            [[1, 1], [3, 1], [3, 3], [1, 3], [1, 1]],
        ]}
        footprint = mel.parse_wgs84_footprint(json.dumps(donut))
        self.assertEqual(len(footprint), 1)
        self.assertEqual(len(footprint[0]["exterior"]), 5)
        self.assertEqual(len(footprint[0]["holes"]), 1)
        multi = {"type": "MultiPolygon", "coordinates": [
            [[[0, 0], [1, 0], [1, 1], [0, 0]]],
            [[[5, 5], [6, 5], [6, 6], [5, 5]]],
        ]}
        self.assertEqual(len(mel.parse_wgs84_footprint(json.dumps(multi))), 2)
        self.assertIsNone(mel.parse_wgs84_footprint("not json"))
        self.assertIsNone(mel.parse_wgs84_footprint(json.dumps(
            {"type": "Point", "coordinates": [1, 2]})))
        self.assertIsNone(mel.parse_wgs84_footprint(json.dumps(
            {"type": "Polygon", "coordinates": [[
                [43500000, 5150000], [43501000, 5150000],
                [43501000, 5151000], [43500000, 5151000]]]})))


def _polygon(exterior, holes=()):
    return [{"exterior": list(exterior),
             "holes": [list(hole) for hole in holes]}]


class FootprintContainsTests(unittest.TestCase):
    """对齐 MUP `Footprint.Contains(case center)` 的纯几何谓词。"""

    SQUARE = _polygon([(120.0, 30.0), (120.2, 30.0),
                       (120.2, 30.2), (120.0, 30.2), (120.0, 30.0)])

    def test_inside_outside_and_boundary(self):
        self.assertTrue(mep.footprint_contains(self.SQUARE, 120.1, 30.1))
        self.assertFalse(mep.footprint_contains(self.SQUARE, 121.0, 31.0))
        # NetTopologySuite Contains 是边界排除：边上的点不算包含。
        self.assertFalse(mep.footprint_contains(self.SQUARE, 120.0, 30.1))
        self.assertFalse(mep.footprint_contains(self.SQUARE, 120.1, 30.2))

    def test_concave_polygon_and_hole(self):
        concave = _polygon([(0.0, 0.0), (2.0, 0.0), (2.0, 2.0),
                            (1.0, 0.5), (0.0, 2.0), (0.0, 0.0)])
        # 凹口正中的点在多边形外，外包框判断会误判为内。
        self.assertFalse(mep.footprint_contains(concave, 1.0, 1.8))
        self.assertTrue(mep.footprint_contains(concave, 0.5, 0.5))
        donut = _polygon([(0.0, 0.0), (4.0, 0.0), (4.0, 4.0),
                          (0.0, 4.0), (0.0, 0.0)],
                         holes=[[(1.0, 1.0), (3.0, 1.0), (3.0, 3.0),
                                 (1.0, 3.0), (1.0, 1.0)]])
        self.assertFalse(mep.footprint_contains(donut, 2.0, 2.0))
        self.assertTrue(mep.footprint_contains(donut, 0.5, 0.5))

    def test_multipolygon_any_part_contains(self):
        multi = (_polygon([(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 0.0)])
                 + _polygon([(5.0, 5.0), (6.0, 5.0), (6.0, 6.0), (5.0, 5.0)]))
        # (5.2, 5.2) 正好落在三角形斜边上（边界不算包含），取内部点。
        self.assertTrue(mep.footprint_contains(multi, 5.7, 5.2))
        self.assertFalse(mep.footprint_contains(multi, 3.0, 3.0))
        self.assertFalse(mep.footprint_contains(None, 0.5, 0.5))
        self.assertFalse(mep.footprint_contains([], 0.5, 0.5))

    def test_sliver_crossing_domain_but_not_center(self):
        """MUP 用中心点包含，不用外包框相交：跨过计算域但不含中心点的分幅不算可用。"""
        sliver = _polygon([(119.99, 30.09), (120.21, 30.09),
                           (120.21, 30.11), (119.99, 30.09)])
        center = {"lon": 120.1, "lat": 30.1}
        self.assertTrue(mep.point_in_bounds(
            center["lon"], center["lat"],
            {"west": 119.99, "south": 30.09, "east": 120.21, "north": 30.11}))
        self.assertFalse(mep.footprint_contains(sliver, center["lon"], center["lat"]))
        self.assertFalse(mep.library_row_hit(center, sliver))

    def test_library_row_hit_unknown_cases(self):
        center = {"lon": 120.1, "lat": 30.1}
        self.assertTrue(mep.library_row_hit(center, self.SQUARE))
        # 缺中心点或缺 footprint → None（未知，调用方不能当成场外）
        self.assertIsNone(mep.library_row_hit(None, self.SQUARE))
        self.assertIsNone(mep.library_row_hit(center, None))


class LibraryRowFilterTests(unittest.TestCase):
    """预览②左栏候选过滤：文本子串 + 中心点命中，保持插入顺序。"""

    ROWS = [
        {"selector": "G1", "label": "[文件]地形 Alpha · a.tif", "hit": True},
        {"selector": "G2", "label": "[文件]地形 beta · B.TIF", "hit": False},
        {"selector": "G3", "label": "[在线]地形 Gamma", "hit": None},
    ]

    def test_empty_text_matches_all(self):
        for text in ("", "   ", None):
            self.assertEqual(
                [row["selector"] for row in mep.filter_library_rows(self.ROWS, text)],
                ["G1", "G2", "G3"])

    def test_case_insensitive_substring(self):
        for text in ("alpha", "ALPHA", "a.tif", ".TIF"):
            got = [row["selector"] for row in
                   mep.filter_library_rows(self.ROWS, text)]
            self.assertTrue(got, text)
        self.assertEqual(
            [row["selector"] for row in mep.filter_library_rows(self.ROWS, "gamma")],
            ["G3"])
        self.assertEqual(
            [row["selector"] for row in mep.filter_library_rows(self.ROWS, "地形 beta")],
            ["G2"])

    def test_combined_with_only_hit(self):
        self.assertEqual(
            [row["selector"] for row in
             mep.filter_library_rows(self.ROWS, "", only_hit=True)],
            ["G1"])
        self.assertEqual(
            [row["selector"] for row in
             mep.filter_library_rows(self.ROWS, "beta", only_hit=True)],
            [])
        # 计算域中心/投影未知时不做空间过滤，文本过滤照常生效。
        self.assertEqual(
            [row["selector"] for row in
             mep.filter_library_rows(self.ROWS, "", only_hit=True,
                                     center_known=False)],
            ["G1", "G2", "G3"])

    def test_empty_result_preserves_order_and_does_not_mutate(self):
        original = [dict(row) for row in self.ROWS]
        self.assertEqual(mep.filter_library_rows(self.ROWS, "不存在"), [])
        self.assertEqual(self.ROWS, original)
        got = mep.filter_library_rows(self.ROWS, "地形")
        self.assertEqual([row["selector"] for row in got], ["G1", "G2", "G3"])
        self.assertIs(got[0], self.ROWS[0])

    def test_legacy_rows_without_hit_use_state(self):
        rows = [{"label": "A", "state": "covers"},
                {"label": "B", "state": "partial"},
                {"label": "C", "state": "outside"},
                {"label": "D", "state": "unknown"}]
        self.assertEqual(
            [row["label"] for row in
             mep.filter_library_rows(rows, "", only_hit=True)],
            ["A", "B"])

    def test_visible_mapping_matches_listbox_rows(self):
        """lib_visible 必须与 Listbox 插入行一一对应（加入选中按同一索引取行）。"""
        rendered = mep.filter_library_rows(self.ROWS, "地形", only_hit=True)
        self.assertEqual([row["label"] for row in rendered],
                         ["[文件]地形 Alpha · a.tif"])
        self.assertEqual(len(rendered), 1)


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
