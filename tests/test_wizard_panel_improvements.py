# encoding: utf-8
"""全链构建界面优化与查漏补缺专项验证测试。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _tk_support import shared_tk_root  # noqa: E402
from WT_Launcher import LauncherApp  # noqa: E402


class TestWizardPanelImprovements(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self._tmp_state_dir = tempfile.TemporaryDirectory(prefix="wt_wiz_imp_")
        self.addCleanup(self._tmp_state_dir.cleanup)
        patcher = mock.patch(
            "WT_Launcher.LAUNCHER_STATE_FILE",
            os.path.join(self._tmp_state_dir.name, "launcher_state.json"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = LauncherApp(self.root)
        self.app._switch_ui_mode("wizard")

    def tearDown(self):
        try:
            self.app._wizard_cancel_timers_if_any = getattr(
                self.app, "_wizard_db_check_after_id", None)
            if self.app._wizard_cancel_timers_if_any is not None:
                self.root.after_cancel(self.app._wizard_cancel_timers_if_any)
        except Exception:
            pass

    def test_send_priority_combo_defaults_to_medium_and_maps_values(self):
        """发送优先级下拉：默认 MEDIUM，显示中文、转发枚举名，认不出回落 MEDIUM。"""
        self.assertEqual(self.app.wizard_send_priority_var.get(), "中（MEDIUM，默认）")
        values = list(self.app.wizard_send_priority_combo.cget("values"))
        self.assertEqual(len(values), 5)
        self.assertEqual(self.app._send_priority_value("高（HIGH）"), "HIGH")
        self.assertEqual(self.app._send_priority_value("CRITICAL"), "CRITICAL")
        self.assertEqual(self.app._send_priority_value("乱填"), "MEDIUM")
        self.assertEqual(self.app._send_priority_label("CRITICAL"), "最高（CRITICAL）")
        self.assertEqual(self.app._send_priority_label(None), "中（MEDIUM，默认）")

    def test_run_lock_disables_and_restores_workdir_button(self):
        self.app._wizard_set_run_lock(True)
        self.assertEqual(str(self.app.btn_wizard_workdir.cget("state")), "disabled")
        self.app._wizard_set_run_lock(False)
        self.assertEqual(str(self.app.btn_wizard_workdir.cget("state")), "normal")

    def test_more_menu_toggle_updates_advanced_label(self):
        self.assertEqual(self.app.btn_wizard_more.cget("text"), "⋯ 更多")
        self.assertIn("高级选项", self.app.wizard_more_menu.entrycget(3, "label"))
        self.app._wizard_toggle_advanced()
        self.assertIn("收起高级选项", self.app.wizard_more_menu.entrycget(3, "label"))
        self.app._wizard_toggle_advanced()
        self.assertIn("高级选项", self.app.wizard_more_menu.entrycget(3, "label"))

    def test_timeline_uses_two_column_grid_and_duplicate_summary_hidden(self):
        cols = {
            item["cell"].grid_info().get("column")
            for item in self.app._wizard_stage_widgets.values()
        }
        self.assertEqual(cols, {0, 1})
        self.assertEqual(self.app.wizard_project_summary_label.winfo_manager(), "")

    def test_mat_card_colors_status_and_updates_coverage_when_plan_present(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            summary = {
                "project_name": "ProjX",
                "utm_x": "500000",
                "utm_y": "3000000",
                "domain_center_x": "500000",
                "domain_center_y": "3000000",
                "domain_radius_r": "1000",
                "domain_outer_radius": "3000",
                "terrain_file": os.path.join(tmpdir, "dem.tif"),
                "terrain_epsg": 32650,
                "mast_ids": ["M1"],
                "turbines": [{"name": "T1"}],
            }
            self.app.environment_plan = {
                "terrain": [{"bounds_wgs84": {"west": 116.8, "south": 26.8, "east": 117.2, "north": 27.4}}],
                "roughness": [{"bounds_wgs84": {"west": 116.8, "south": 26.8, "east": 117.2, "north": 27.4}}],
            }
            self.app._wizard_update_mat_card(tmpdir, summary=summary)
            self.assertEqual(
                str(self.app.wizard_mat_site_label.cget("fg")),
                self.app.theme.get("success_text", "#065f46"),
            )
            self.assertIn("已覆盖", self.app.wizard_mat_coverage_var.get())

    def test_auto_db_check_debounces_repeated_changes(self):
        with mock.patch.object(self.app, "_wizard_check_db") as mocked_check:
            self.app.wizard_db_var.set("MUPLocalDb_a_verify")
            first_id = self.app._wizard_db_check_after_id
            self.assertIsNotNone(first_id)
            self.app.wizard_db_var.set("MUPLocalDb_b_verify")
            second_id = self.app._wizard_db_check_after_id
            self.assertIsNotNone(second_id)
            self.assertNotEqual(first_id, second_id)
            # 尚未到 400ms 时不会同步阻塞调用
            mocked_check.assert_not_called()

    def test_mat_card_marks_missing_bounds_as_unknown_not_outside(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            summary = {
                "project_name": "ProjU",
                "utm_x": "500000",
                "utm_y": "3000000",
                "domain_center_x": "500000",
                "domain_center_y": "3000000",
                "domain_radius_r": "1000",
                "domain_outer_radius": "3000",
                "terrain_file": os.path.join(tmpdir, "dem.tif"),
                "terrain_epsg": 32650,
                "mast_ids": ["M1"],
                "turbines": [{"name": "T1"}],
            }
            self.app.environment_plan = {
                "terrain": [{"kind": "library", "selector": "G1"}],  # 无 bounds_wgs84
                "roughness": [],
            }
            self.app._wizard_update_mat_card(tmpdir, summary=summary)
            cov = self.app.wizard_mat_coverage_var.get()
            self.assertIn("未知", cov)
            self.assertNotIn("未覆盖", cov)

    def test_launcher_qt_entrypoints_wire_end_to_end(self):
        import wt_wizard_dialogs_qt as wdqt
        with mock.patch.object(wdqt, "open_text_report_qt") as m_rep:
            self.app._show_text_report_dialog("T", "S", "D")
            m_rep.assert_called_once()

        self.app.flow_steps = [
            {"id": "s1", "name": "步1"},
            {"id": "s2", "name": "步2"},
        ]
        self.app.step_check_vars = {
            "s1": self.tk.BooleanVar(value=False),
            "s2": self.tk.BooleanVar(value=False),
        }
        with mock.patch.object(wdqt, "open_step_range_selector_qt", return_value=(0, 1, "replace")):
            self.app.open_step_range_selector_dialog()
        self.assertTrue(self.app.step_check_vars["s1"].get())
        self.assertTrue(self.app.step_check_vars["s2"].get())

        with tempfile.TemporaryDirectory() as tmpdir:
            tpl = os.path.join(tmpdir, "tpl.xlsx")
            with open(tpl, "wb") as f:
                f.write(b"x")
            self.app.project_work_dir = tmpdir
            self.app.project_params = {}

            def _fake_ask(_root, defaults, validator=None, theme=None):
                raw = dict(defaults)
                raw["template"] = tpl
                raw["db"] = "MUPLocalDb_verify"
                raw["site_name"] = "S_OK"
                err = validator(raw)
                self.assertIsNone(err)
                return raw

            with mock.patch.object(wdqt, "open_excel_chain_ask_qt", side_effect=_fake_ask):
                res = self.app._excel_chain_ask("全链构建")
            self.assertIsNotNone(res)
            self.assertEqual(res["site_name"], "S_OK")
            self.assertEqual(res["db"], "MUPLocalDb_verify")

    def test_mat_card_and_preview_domain_text_resolve_4528_for_4326_terrain_and_zone40_x(self):
        """内网 2026-12-08 实测：4326 地形 + 40 带 X=40390100，体检卡显示已覆盖，预览域含 4528 与 4326 说明。"""
        covering_tile = {"west": 118.0, "south": 35.0, "east": 119.5, "north": 36.5}
        with tempfile.TemporaryDirectory() as tmpdir:
            summary = {
                "project_name": "大清河项目自动化测试",
                "utm_x": "40390100",
                "utm_y": "3960000",
                "domain_center_x": "40390100",
                "domain_center_y": "3960000",
                "domain_radius_r": "5000",
                "domain_outer_radius": "10500",
                "terrain_file": os.path.join(tmpdir, "n35_e115_nasadem.tif"),
                "terrain_epsg": 4326,
                "mast_ids": ["M1"],
                "turbines": [{"name": "T1"}],
            }
            self.app.project_work_dir = tmpdir
            self.app.environment_plan = None
            self.app.project_params = {
                "targetEpsg": "",
                "terrainLayers": [{"kind": "library", "bounds_wgs84": covering_tile}],
                "roughnessLayers": [{"kind": "library", "bounds_wgs84": covering_tile}],
            }
            self.app._wizard_update_mat_card(tmpdir, summary=summary)
            cov = self.app.wizard_mat_coverage_var.get()
            self.assertIn("已覆盖", cov)
            self.assertNotIn("未知", cov)

            with mock.patch.object(self.app, "_wizard_project_summary_or_none", return_value=summary):
                self.app._wizard_open_project_preview()
            dialogs = [w for w in self.app.root.winfo_children()
                       if isinstance(w, self.tk.Toplevel)]
            self.assertTrue(dialogs)
            dlg = dialogs[-1]
            self.addCleanup(
                lambda: getattr(dlg, "destroy")() if dlg.winfo_exists() else None)

            labels = []
            stack = [dlg]
            while stack:
                w = stack.pop()
                if isinstance(w, self.tk.Label):
                    labels.append(str(w.cget("text")))
                stack.extend(w.winfo_children())
            domain_labels = [t for t in labels if "计算域：中心" in t]
            self.assertTrue(domain_labels, labels)
            domain_text = domain_labels[0]
            self.assertIn("4528", domain_text)
            self.assertIn("4326", domain_text)
            self.assertIn("仅用于地形/采样", domain_text)
            self.assertNotIn("覆盖结论按未知处理", domain_text)


if __name__ == "__main__":
    unittest.main()
