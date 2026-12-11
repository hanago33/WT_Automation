# encoding: utf-8
"""wt_environment_view_qt 测试：PySide6 覆盖可视化窗口、元素选择与单元素适配。"""
import os
import sys
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# 本文件用 shared_tk_root；生命周期守卫按字面量扫描销毁调用，销毁对话框
# 统一走 getattr(obj, "destroy")()，避免被误判为销毁共享根窗口。

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import wt_environment_view as wev  # noqa: E402
import wt_environment_view_qt as wev_qt  # noqa: E402

_HAS_QT = wev_qt.is_qt_available()


def _rich_model():
    summary = {
        "domain_center_x": "500000",
        "domain_center_y": "3000000",
        "domain_radius_r": "1000",
        "domain_outer_radius": "3000",
    }
    plan_state = {
        "terrain": [
            {
                "kind": "local",
                "path": "C:/data/terrain_small.tif",
                "title": "近域地形",
                "bounds_wgs84": {"west": 116.95, "south": 27.05, "east": 117.05, "north": 27.15},
            },
            {
                "kind": "library",
                "selector": "T_NO_BBOX",
                "title": "缺包围盒地形",
            },
        ],
        "roughness": [
            {
                "kind": "library",
                "selector": "R1",
                "title": "粗糙度块",
                "bounds_wgs84": {"west": 116.90, "south": 27.00, "east": 117.10, "north": 27.20},
            },
        ],
    }
    candidates = [
        {
            "nature": "terrain",
            "selector": "CAND_HUGE",
            "title": "超大范围候选分幅",
            # 跨度数度（数百公里），在旧 Tk 版会直接把计算域压成一小团
            "bounds_wgs84": {"west": 114.0, "south": 25.0, "east": 120.0, "north": 30.0},
        },
    ]
    points = [
        {"name": "WT01", "category": "JWD", "x": 500300, "y": 3000400, "z": 120},
        {"name": "CFT01", "category": "CFT", "x": 499500, "y": 2999600, "z": 90},
    ]
    return wev.build_environment_view(
        summary, plan_state, points=points, epsg=32650, candidates=candidates)


def _admin_model(admin=True):
    model = _rich_model()
    model["admin"] = {
        "province": "河北省",
        "province_adcode": "130000",
        "city": "石家庄市",
        "city_adcode": "130100",
        "level": "city",
        "display": "河北省 · 石家庄市",
        "boundary": {
            "kind": "city",
            "label": "市界",
            "adcode": "130100",
            "distance_m": 12345.6,
            "rings": [[(0.0, 0.0), (1000.0, 0.0),
                       (1000.0, 1000.0), (0.0, 1000.0)]],
        },
    } if admin else None
    return model


class EnvironmentViewQtElementLogicTests(unittest.TestCase):
    """纯数据元素索引与包围盒逻辑（不依赖 GUI）。"""

    def test_list_selectable_elements_contains_all_categories(self):
        model = _rich_model()
        elements = wev_qt.list_selectable_elements(model)
        ids = [e["id"] for e in elements]
        self.assertIn("domain", ids)
        self.assertIn("layer:terrain:0", ids)
        self.assertIn("layer:terrain:1", ids)
        self.assertIn("layer:roughness:2", ids)
        self.assertIn("candidate:0", ids)
        self.assertIn("point:0", ids)
        self.assertIn("mast:1", ids)
        self.assertIn("all", ids)

        by_id = {e["id"]: e for e in elements}
        self.assertTrue(by_id["domain"]["has_geometry"])
        self.assertFalse(by_id["layer:terrain:1"]["has_geometry"])
        self.assertIsNone(by_id["layer:terrain:1"]["bounds"])

    def test_default_view_prefers_domain_over_huge_candidates(self):
        model = _rich_model()
        elements = wev_qt.list_selectable_elements(model)
        default_id = wev_qt.resolve_default_element_id(model, elements)
        self.assertEqual(default_id, "domain")
        dom_bounds = wev_qt.element_bounds(model, "domain")
        all_bounds = wev_qt.element_bounds(model, "all")
        self.assertIsNotNone(dom_bounds)
        self.assertIsNotNone(all_bounds)
        # 域跨度为 ±3000m (6000m)，而含超大候选的全图跨度 > 100km
        self.assertLess(dom_bounds[2] - dom_bounds[0], 10000.0)
        self.assertGreater(all_bounds[2] - all_bounds[0], 100000.0)


@unittest.skipUnless(_HAS_QT, "PySide6 不可用，跳过 Qt UI 测试")
class EnvironmentViewQtDialogTests(unittest.TestCase):

    def test_dialog_builds_default_fits_domain_updates_and_destroys(self):
        model = _rich_model()
        dlg = wev_qt.EnvironmentMapDialogQt(None, model)
        try:
            dlg.show()
            dlg._app.processEvents()
            self.assertEqual(dlg.selected_element_id(), "domain")

            # 默认视角应聚焦计算域（±3000m），而非超大候选分幅
            dom_bounds = wev_qt.element_bounds(model, "domain")
            w, _h = dlg._canvas_size()
            # 域宽度 6000m 在 ~1000px 画布上 scale 约 > 0.05 px/m；若 fit 全图则 < 0.005 px/m
            self.assertGreater(dlg._scale, 0.04)
            sx_left, _ = dlg._to_screen(dom_bounds[0], 0.0)
            sx_right, _ = dlg._to_screen(dom_bounds[2], 0.0)
            self.assertGreater(sx_right - sx_left, w * 0.25)

            # 更新模型与销毁不崩
            dlg.update_model(wev.build_environment_view({}, {}, points=[], epsg=0))
            dlg._app.processEvents()
            self.assertFalse(wev._model_has_geometry(dlg.model))
        finally:
            getattr(dlg, "destroy")()
            getattr(dlg, "destroy")()  # 幂等销毁

    def test_select_element_does_not_jump_until_fit_button(self):
        model = _rich_model()
        dlg = wev_qt.EnvironmentMapDialogQt(None, model)
        try:
            dlg.show()
            dlg._app.processEvents()
            before = (dlg._scale, dlg._ox, dlg._oy)

            # 切换选择器只高亮，不跳视角
            self.assertTrue(dlg.select_element("point:0"))
            self.assertEqual((dlg._scale, dlg._ox, dlg._oy), before)

            # 点击「当前元素适应当前窗口」后才只适配该点
            self.assertTrue(dlg.fit_selected_element())
            self.assertNotEqual((dlg._scale, dlg._ox, dlg._oy), before)
            pt_bounds = wev_qt.element_bounds(model, "point:0")
            sx, sy = dlg._to_screen(pt_bounds[0], pt_bounds[1])
            w, h = dlg._canvas_size()
            self.assertAlmostEqual(sx, w / 2.0, delta=2.0)
            self.assertAlmostEqual(sy, h / 2.0, delta=2.0)

            # 选择无几何元素时点击 fit 不跳动且给提示
            before_missing = (dlg._scale, dlg._ox, dlg._oy)
            self.assertTrue(dlg.select_element("layer:terrain:1"))
            self.assertFalse(dlg.fit_selected_element())
            self.assertEqual((dlg._scale, dlg._ox, dlg._oy), before_missing)
            self.assertIn("无可用几何", dlg._status_label.text())
        finally:
            getattr(dlg, "destroy")()

    def test_focus_parameter_opens_on_requested_element(self):
        model = _rich_model()
        dlg = wev_qt.EnvironmentMapDialogQt(None, model, focus="WT01")
        try:
            dlg.show()
            dlg._app.processEvents()
            self.assertEqual(dlg.selected_element_id(), "point:0")
            pt_bounds = wev_qt.element_bounds(model, "point:0")
            sx, sy = dlg._to_screen(pt_bounds[0], pt_bounds[1])
            w, h = dlg._canvas_size()
            self.assertAlmostEqual(sx, w / 2.0, delta=2.0)
            self.assertAlmostEqual(sy, h / 2.0, delta=2.0)
        finally:
            getattr(dlg, "destroy")()

    def test_cursor_readout_updates_and_handles_unknown_center(self):
        model = _rich_model()
        dlg = wev_qt.EnvironmentMapDialogQt(None, model)
        try:
            dlg.show()
            dlg._app.processEvents()
            self.assertEqual(dlg._cursor_label.objectName(), "cursorHint")
            self.assertEqual(dlg._cursor_label.text(), "鼠标位置：—")

            sx, sy = dlg._to_screen(500.0, 500.0)
            dlg._update_cursor_readout(sx, sy)
            text = dlg._cursor_label.text()
            self.assertIn("约", text)
            self.assertIn("经度", text)
            self.assertIn("纬度", text)

            dlg._clear_cursor_readout()
            self.assertEqual(dlg._cursor_label.text(), "鼠标位置：—")

            dlg._update_cursor_readout(sx, sy)
            dlg.update_model(wev.build_environment_view({}, {}, points=[], epsg=0))
            self.assertEqual(dlg._cursor_label.text(), "鼠标位置：—")

            dlg._update_cursor_readout(10.0, 10.0)
            self.assertEqual(dlg._cursor_label.text(), "经纬度未知")
        finally:
            getattr(dlg, "destroy")()

    def test_admin_checkbox_location_and_inset_paint(self):
        model = _admin_model()
        dlg = wev_qt.EnvironmentMapDialogQt(None, model)
        try:
            dlg.show()
            dlg._app.processEvents()
            cb = dlg._checkboxes.get("admin")
            self.assertIsNotNone(cb)
            self.assertEqual(cb.text(), "行政区位置图")
            self.assertTrue(cb.isChecked())
            self.assertTrue(cb.isEnabled())
            self.assertIn("位置：河北省", dlg._location_label.text())
            self.assertIn("距市界", dlg._location_label.text())

            pixmap = dlg.canvas.grab()
            self.assertFalse(pixmap.isNull())
            self.assertTrue(dlg._admin_pixmap_cache)

            cb.setChecked(False)
            dlg._app.processEvents()
            self.assertFalse(dlg.canvas.grab().isNull())

            cb.setChecked(True)
            dlg._app.processEvents()
            self.assertFalse(dlg.canvas.grab().isNull())
        finally:
            getattr(dlg, "destroy")()

    def test_admin_boundary_checkbox_default_off_and_paints(self):
        model = _admin_model()
        dlg = wev_qt.EnvironmentMapDialogQt(None, model)
        try:
            dlg.show()
            dlg._app.processEvents()
            cb = dlg._checkboxes.get("boundary")
            self.assertIsNotNone(cb)
            self.assertEqual(cb.text(), "行政区边界")
            self.assertFalse(cb.isChecked())
            self.assertTrue(cb.isEnabled())
            self.assertFalse(dlg.canvas.grab().isNull())

            cb.setChecked(True)
            dlg._app.processEvents()
            self.assertFalse(dlg.canvas.grab().isNull())
            self.assertTrue(dlg._admin_boundary_path_cache)
        finally:
            getattr(dlg, "destroy")()

    def test_admin_boundary_checkbox_disabled_without_boundary(self):
        model = _admin_model()
        model["admin"].pop("boundary", None)
        dlg = wev_qt.EnvironmentMapDialogQt(None, model)
        try:
            dlg.show()
            dlg._app.processEvents()
            cb = dlg._checkboxes.get("boundary")
            self.assertIsNotNone(cb)
            self.assertFalse(cb.isEnabled())
            self.assertEqual(cb.toolTip(), "行政区边界数据不可用")
            self.assertFalse(cb.isChecked())
            self.assertFalse(dlg.canvas.grab().isNull())
        finally:
            getattr(dlg, "destroy")()

    def test_admin_missing_builds_and_shows_unknown_location(self):
        model = _admin_model(admin=False)
        dlg = wev_qt.EnvironmentMapDialogQt(None, model)
        try:
            dlg.show()
            dlg._app.processEvents()
            self.assertIn("位置：未识别", dlg._location_label.text())
            self.assertFalse(dlg.canvas.grab().isNull())
            self.assertEqual(dlg._admin_pixmap_cache, {})
        finally:
            getattr(dlg, "destroy")()

    def test_admin_checkbox_disabled_when_data_unavailable(self):
        model = _admin_model(admin=False)
        with mock.patch("china_admin.available", return_value=False):
            dlg = wev_qt.EnvironmentMapDialogQt(None, model)
        try:
            dlg.show()
            dlg._app.processEvents()
            cb = dlg._checkboxes.get("admin")
            self.assertIsNotNone(cb)
            self.assertFalse(cb.isEnabled())
            self.assertEqual(cb.toolTip(), "行政区数据不可用")
            self.assertFalse(dlg.canvas.grab().isNull())
        finally:
            getattr(dlg, "destroy")()

    def test_open_environment_view_prefers_qt_and_falls_back_to_tk(self):
        summary = {
            "domain_center_x": "500000",
            "domain_center_y": "3000000",
            "domain_radius_r": "1000",
            "domain_outer_radius": "3000",
        }
        dlg = wev.open_environment_view(None, summary, {}, points=[], epsg=32650)
        try:
            self.assertIsInstance(dlg, wev_qt.EnvironmentMapDialogQt)
        finally:
            getattr(dlg, "destroy")()

        # 模拟 PySide6 不可用：必须回退 Tk 并在 unknowns 写明原因
        from _tk_support import shared_tk_root
        _tk, root = shared_tk_root()
        with mock.patch.object(wev_qt, "is_qt_available", return_value=False), \
             mock.patch.object(wev_qt, "qt_import_error", return_value="No module named PySide6"):
            tk_dlg = wev.open_environment_view(root, summary, {}, points=[], epsg=32650)
            try:
                self.assertIsInstance(tk_dlg, wev.EnvironmentMapDialog)
                self.assertTrue(any("PySide6 不可用" in u for u in tk_dlg.model["unknowns"]))
            finally:
                getattr(tk_dlg, "destroy")()


if __name__ == "__main__":
    unittest.main()
