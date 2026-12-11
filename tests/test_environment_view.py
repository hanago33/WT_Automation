# encoding: utf-8
"""wt_environment_view 测试：纯模型（本地米换算/覆盖结论/点）+ Tk 冒烟。"""
import math
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mup_environment_plan as mep  # noqa: E402
import wt_environment_view as wev  # noqa: E402


def _summary(**overrides):
    summary = {
        "domain_center_x": "500000",
        "domain_center_y": "3000000",
        "domain_radius_r": "1000",
        "domain_outer_radius": "3000",
    }
    summary.update(overrides)
    return summary


def _big_bounds():
    """明显包住计算域的 WGS84 包围盒（中心点由模块自己换算，这里直接用近域大框）。"""
    return {"west": 116.9, "south": 26.9, "east": 117.1, "north": 27.3}


class EnvironmentViewModelTests(unittest.TestCase):

    def test_domain_geometry_uses_center_as_origin(self):
        model = wev.build_environment_view(_summary(), {}, points=[], epsg=32650)
        self.assertEqual(model["epsg"], 32650)
        self.assertEqual(model["domain"]["inner_circle"]["r_m"], 1000.0)
        square = model["domain"]["square"]
        self.assertIsNotNone(square)
        self.assertEqual(len(square), 4)
        # NW, NE, SE, SW：相对中心 ±3000（外圆半径）
        self.assertAlmostEqual(square[0][0], -3000.0, places=3)
        self.assertAlmostEqual(square[0][1], 3000.0, places=3)
        self.assertAlmostEqual(square[2][0], 3000.0, places=3)
        self.assertAlmostEqual(square[2][1], -3000.0, places=3)
        self.assertGreater(model["frame"]["width_m"], 0)
        self.assertGreater(model["frame"]["height_m"], 0)
        self.assertEqual(model["points"], [])
        self.assertIn("terrain", model["coverage"])
        self.assertIn("roughness", model["coverage"])

    def test_layer_states_follow_environment_plan(self):
        bounds = _big_bounds()
        plan_state = {
            "terrain": [{"kind": "local", "path": "C:/no/such/terrain.tif",
                         "title": "本地地形", "bounds_wgs84": dict(bounds)}],
            "roughness": [{"kind": "library", "selector": "G1", "title": "库内分幅"}],
        }
        model = wev.build_environment_view(_summary(), plan_state, points=[], epsg=32650)
        domain_bbox = mep.domain_bbox(_summary(), 32650)["bbox_wgs84"]
        expected = mep.coverage_state(domain_bbox, [bounds])["state"]
        terrain = [item for item in model["layers"] if item["nature"] == "terrain"][0]
        roughness = [item for item in model["layers"] if item["nature"] == "roughness"][0]
        self.assertEqual(terrain["state"], expected)
        self.assertIsNotNone(terrain["x0_m"])
        self.assertEqual(roughness["state"], "unknown")
        self.assertIsNone(roughness["x0_m"])
        self.assertTrue(model["unknowns"])
        # 有分幅缺包围盒时整体结论必须是未知，不能画成「已覆盖」
        self.assertEqual(model["coverage"]["roughness"]["state"], "unknown")
        self.assertIn("未知", model["coverage"]["roughness"]["text"])

    def test_unsupported_epsg_does_not_raise_and_stays_unknown(self):
        summary = _summary()
        plan_state = {
            "terrain": [{"kind": "local", "path": "C:/no/such/terrain.tif",
                         "title": "本地地形", "bounds_wgs84": _big_bounds()}],
            "roughness": [],
        }
        model = wev.build_environment_view(summary, plan_state, points=[], epsg=999999)
        self.assertEqual(model["coverage"]["terrain"]["state"], "unknown")
        self.assertEqual(model["coverage"]["roughness"]["state"], "unknown")
        self.assertTrue(model["unknowns"])
        self.assertIsNone(model["layers"][0]["x0_m"])

    def test_points_use_local_meters_and_frame_covers_them(self):
        points = [{"name": "WT01", "category": "JWD",
                   "x": 500100, "y": 3000200, "z": 120}]
        model = wev.build_environment_view(
            _summary(), {"terrain": [], "roughness": []},
            points=points, epsg=32650)
        self.assertEqual(len(model["points"]), 1)
        point = model["points"][0]
        self.assertAlmostEqual(point["x_m"], 100.0, places=3)
        self.assertAlmostEqual(point["y_m"], 200.0, places=3)
        self.assertEqual(point["z"], 120.0)
        # frame 是几何外包（含域中心原点），必须能容纳该点
        self.assertGreaterEqual(model["frame"]["width_m"], abs(point["x_m"]))
        self.assertGreaterEqual(model["frame"]["height_m"], abs(point["y_m"]))

    def test_masts_are_merged_without_duplicating_same_name(self):
        center = mep.projected_point_to_wgs84(500050, 3000100, 32650)
        other = mep.projected_point_to_wgs84(500400, 3000500, 32650)
        self.assertIsNotNone(center)
        self.assertIsNotNone(other)
        summary = _summary()
        summary["masts"] = [
            {"mastName": "CFT01", "longitude": str(center["lon"]),
             "latitude": str(center["lat"]), "elevation": "1500",
             "hubHeight": "80"},
            {"mastName": "CFT02", "longitude": str(other["lon"]),
             "latitude": str(other["lat"]), "elevation": "", "hubHeight": ""},
        ]
        points = [{"name": "CFT01", "category": "CFT",
                   "x": 500050, "y": 3000100, "z": 80}]
        model = wev.build_environment_view(
            summary, {"terrain": [], "roughness": []}, points=points, epsg=32650)
        names = [(item["name"], item["category"]) for item in model["points"]]
        self.assertEqual(names.count(("CFT01", "CFT")), 1)
        self.assertIn(("CFT02", "CFT"), names)
        cft01 = [item for item in model["points"]
                 if item["name"] == "CFT01"][0]
        self.assertEqual(cft01["source"], "传入")
        self.assertAlmostEqual(cft01["x_m"], 50.0, places=3)
        cft02 = [item for item in model["points"] if item["name"] == "CFT02"][0]
        self.assertEqual(cft02["source"], "CFT信息")
        self.assertAlmostEqual(cft02["x_m"], 400.0, delta=5.0)
        self.assertAlmostEqual(cft02["y_m"], 500.0, delta=5.0)

    def test_point_without_coordinates_is_reported_not_drawn(self):
        points = [{"name": "NOPOS", "category": "JWD"}]
        model = wev.build_environment_view(
            _summary(), {"terrain": [], "roughness": []},
            points=points, epsg=32650)
        self.assertEqual(model["points"], [])
        self.assertTrue(any("NOPOS" in line for line in model["unknowns"]))

    def test_geographic_epsg_uses_equirectangular_approximation(self):
        summary = {"domain_center_x": "110", "domain_center_y": "30"}
        points = [{"name": "P1", "category": "JWD", "x": 110.01, "y": 30.01}]
        model = wev.build_environment_view(summary, {}, points=points, epsg=4326)
        point = model["points"][0]
        # 0.01° 经度 × cos(30°) × 111320 ≈ 964 m；0.01° 纬度 × 110540 ≈ 1105.4 m
        self.assertAlmostEqual(point["x_m"], 964.0, delta=964.0 * 0.02)
        self.assertAlmostEqual(point["y_m"], 1105.4, delta=1105.4 * 0.02)
        self.assertTrue(any("近似" in line for line in model["unknowns"]))


    def test_geographic_without_domain_center_uses_point_mean_as_origin(self):
        # 没有计算域中心时，退用点位均值作原点；经纬度点必须相对该原点，
        # 不能因为 origin_lonlat 丢失而整体退回 (0,0)。
        points = [{"name": "P1", "category": "JWD", "x": 110.0, "y": 30.0},
                  {"name": "P2", "category": "JWD", "x": 110.02, "y": 30.02}]
        model = wev.build_environment_view({}, {}, points=points, epsg=4326)
        by_name = {item["name"]: item for item in model["points"]}
        self.assertAlmostEqual(by_name["P1"]["x_m"], -964.0, delta=964.0 * 0.02)
        self.assertAlmostEqual(by_name["P1"]["y_m"], -1105.4, delta=1105.4 * 0.02)
        self.assertAlmostEqual(by_name["P2"]["x_m"], 964.0, delta=964.0 * 0.02)
        self.assertAlmostEqual(by_name["P2"]["y_m"], 1105.4, delta=1105.4 * 0.02)

    def test_model_to_lonlat_for_geographic_and_projected_models(self):
        # EPSG:4326 模型：中心 (114.5, 30.5)
        geo_model = wev.build_environment_view(
            {"domain_center_x": "114.5", "domain_center_y": "30.5"},
            {}, points=[], epsg=4326)
        ll_origin = wev.model_to_lonlat(geo_model, 0.0, 0.0)
        self.assertIsNotNone(ll_origin)
        self.assertAlmostEqual(ll_origin["lon"], 114.5, places=6)
        self.assertAlmostEqual(ll_origin["lat"], 30.5, places=6)
        ll_offset = wev.model_to_lonlat(geo_model, 9600.0, 11054.0)
        self.assertIsNotNone(ll_offset)
        self.assertAlmostEqual(ll_offset["lat"], 30.6, delta=1e-4)
        # 数值口径：经度按 M_PER_DEG_LON * cos(lat0) 折算，纬度按 M_PER_DEG_LAT。
        self.assertAlmostEqual(
            ll_offset["lon"],
            114.5 + 9600.0 / (111320.0 * math.cos(math.radians(30.5))),
            delta=1e-6)

        # 投影模型 (EPSG:32650)：本地原点必须精确落在 center_wgs84 上
        proj_model = wev.build_environment_view(_summary(), {}, points=[], epsg=32650)
        center = proj_model["frame"]["center"]
        self.assertIsNotNone(center["lon"])
        self.assertIsNotNone(center["lat"])
        ll_origin_proj = wev.model_to_lonlat(proj_model, 0.0, 0.0)
        self.assertIsNotNone(ll_origin_proj)
        self.assertAlmostEqual(ll_origin_proj["lon"], center["lon"], places=6)
        self.assertAlmostEqual(ll_origin_proj["lat"], center["lat"], places=6)
        ll_proj = wev.model_to_lonlat(proj_model, 1000.0, -1000.0)
        self.assertIsNotNone(ll_proj)
        # 带容差的数值断言：常量写反（用纬度常量算经度）会立刻失败。
        self.assertAlmostEqual(
            ll_proj["lon"],
            center["lon"] + 1000.0 / (
                111320.0 * math.cos(math.radians(center["lat"]))),
            delta=1e-6)
        self.assertAlmostEqual(
            ll_proj["lat"], center["lat"] - 1000.0 / 110540.0, delta=1e-6)

    def test_model_to_lonlat_missing_or_invalid_center_and_format(self):
        empty_model = wev.build_environment_view({}, {}, points=[], epsg=0)
        self.assertIsNone(wev.model_to_lonlat(empty_model, 10.0, 20.0))
        self.assertIsNone(wev.model_to_lonlat(
            {"frame": {"center": {"lon": 114.0, "lat": 90.0}}}, 10.0, 0.0))
        self.assertIsNone(wev.model_to_lonlat(
            {"frame": {"center": {"lon": 114.0, "lat": 30.0}}}, float("nan"), 0.0))
        self.assertEqual(wev.format_lonlat(None), "经纬度未知")
        self.assertEqual(
            wev.format_lonlat({"lon": 114.512344, "lat": 30.512344}),
            "约 经度 114.512°，纬度 30.512°")

    def test_model_admin_uses_frame_center(self):
        expected = {
            "province": "河北省",
            "province_adcode": "130000",
            "city": "石家庄市",
            "city_adcode": "130100",
            "level": "city",
            "display": "河北省 · 石家庄市",
        }
        with mock.patch("china_admin.locate", return_value=expected) as locate:
            model = wev.build_environment_view(
                _summary(), {}, points=[], epsg=32650)
        admin = model["admin"]
        for key, value in expected.items():
            self.assertEqual(admin[key], value)
        self.assertIn("boundary", admin)
        self.assertIsNotNone(admin["boundary"])
        self.assertEqual(locate.call_count, 1)
        center = model["frame"]["center"]
        args = locate.call_args[0]
        self.assertAlmostEqual(args[0], center["lon"], places=6)
        self.assertAlmostEqual(args[1], center["lat"], places=6)

    def test_model_admin_failure_is_none_and_keeps_other_fields(self):
        with mock.patch("china_admin.locate", side_effect=RuntimeError("no data")):
            model = wev.build_environment_view(
                _summary(), {}, points=[], epsg=32650)
        self.assertIn("admin", model)
        self.assertIsNone(model["admin"])
        self.assertEqual(model["epsg"], 32650)
        self.assertIsNotNone(model["domain"]["square"])
        self.assertIn("terrain", model["coverage"])

    def test_admin_boundary_city_distance_and_format(self):
        model = wev.build_environment_view(
            {"domain_center_x": "114.514", "domain_center_y": "38.042"},
            {}, points=[], epsg=4326)
        admin = model["admin"]
        self.assertEqual(admin["display"], "河北省 · 石家庄市")
        boundary = admin["boundary"]
        self.assertEqual(boundary["label"], "市界")
        self.assertEqual(boundary["adcode"], "130100")
        self.assertIsNotNone(boundary["distance_m"])
        self.assertGreater(boundary["distance_m"], 0.0)
        self.assertLess(boundary["distance_m"], 200000.0)
        self.assertTrue(boundary["rings"])
        text = wev.format_admin_location(admin)
        self.assertIn("距市界", text)
        self.assertIn("km", text)

    def test_admin_boundary_municipality_uses_district_label(self):
        model = wev.build_environment_view(
            {"domain_center_x": "116.405", "domain_center_y": "39.905"},
            {}, points=[], epsg=4326)
        boundary = model["admin"]["boundary"]
        self.assertEqual(boundary["label"], "区界")
        self.assertEqual(boundary["adcode"], "110000")
        self.assertIsNotNone(boundary["distance_m"])

    def test_admin_boundary_unavailable_projection_is_none(self):
        class _NoProjectionFrame:
            projection_available = False

        admin = {
            "province": "河北省",
            "province_adcode": "130000",
            "city": "石家庄市",
            "city_adcode": "130100",
            "level": "city",
            "display": "河北省 · 石家庄市",
        }
        self.assertIsNone(wev._build_admin_boundary(
            admin, 114.514, 38.042, _NoProjectionFrame()))

    def test_admin_location_distance_formatting(self):
        admin = {"display": "河北省 · 石家庄市",
                 "boundary": {"label": "市界", "distance_m": 12345.6}}
        self.assertEqual(wev.format_admin_location(admin),
                         "河北省 · 石家庄市（距市界 12.3 km）")
        admin["boundary"]["distance_m"] = 123456.7
        self.assertEqual(wev.format_admin_location(admin),
                         "河北省 · 石家庄市（距市界 123 km）")
        admin["boundary"]["distance_m"] = None
        self.assertEqual(wev.format_admin_location(admin),
                         "河北省 · 石家庄市")


class EnvironmentViewDialogTests(unittest.TestCase):

    def test_dialog_builds_updates_and_destroys(self):
        from _tk_support import shared_tk_root
        tk, root = shared_tk_root()
        model = wev.build_environment_view(_summary(), {}, points=[], epsg=32650)
        dialog = wev.EnvironmentMapDialog(root, model)
        try:
            root.update_idletasks()
            self.assertIsNotNone(dialog.canvas)
            self.assertTrue(dialog.canvas.winfo_exists())
            dialog.update_model(model)
            root.update_idletasks()
            self.assertTrue(dialog.canvas.winfo_exists())
        finally:
            getattr(dialog, "destroy")()
        self.assertIsNone(dialog.window)

    def test_empty_model_draws_placeholder_without_error(self):
        from _tk_support import shared_tk_root
        tk, root = shared_tk_root()
        model = wev.build_environment_view({}, {}, points=[], epsg=0)
        dialog = wev.EnvironmentMapDialog(root, model)
        try:
            root.update_idletasks()
            dialog._redraw()
            root.update_idletasks()
            self.assertFalse(wev._model_has_geometry(model))
        finally:
            getattr(dialog, "destroy")()

    def test_cursor_readout_updates_on_motion_and_clears_on_leave(self):
        from _tk_support import shared_tk_root
        _tk, root = shared_tk_root()
        model = wev.build_environment_view(
            {"domain_center_x": "114.5", "domain_center_y": "30.5",
             "domain_radius_r": "1000", "domain_outer_radius": "3000"},
            {}, points=[], epsg=4326)
        dialog = wev.EnvironmentMapDialog(root, model)
        try:
            root.update_idletasks()
            self.assertEqual(dialog._cursor_var.get(), "鼠标位置：—")
            sx, sy = dialog._to_screen(500.0, 500.0)
            dialog._on_motion(SimpleNamespace(x=sx, y=sy))
            text = dialog._cursor_var.get()
            self.assertIn("约", text)
            self.assertIn("经度", text)
            self.assertIn("纬度", text)
            dialog._on_leave()
            self.assertEqual(dialog._cursor_var.get(), "鼠标位置：—")
            dialog._on_motion(SimpleNamespace(x=sx, y=sy))
            dialog.update_model(wev.build_environment_view({}, {}, points=[], epsg=0))
            self.assertEqual(dialog._cursor_var.get(), "鼠标位置：—")
            dialog._on_motion(SimpleNamespace(x=10, y=10))
            self.assertEqual(dialog._cursor_var.get(), "经纬度未知")
        finally:
            getattr(dialog, "destroy")()


if __name__ == "__main__":
    unittest.main()
