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

    def test_run_lock_disables_and_restores_workdir_button(self):
        self.app._wizard_set_run_lock(True)
        self.assertEqual(str(self.app.btn_wizard_workdir.cget("state")), "disabled")
        self.app._wizard_set_run_lock(False)
        self.assertEqual(str(self.app.btn_wizard_workdir.cget("state")), "normal")

    def test_drawer_toggle_uses_simplified_label(self):
        self.assertEqual(self.app.wizard_drawer_toggle.cget("text"), "▸ 资料库与高级配置")
        self.app._wizard_toggle_library_drawer()
        self.assertEqual(self.app.wizard_drawer_toggle.cget("text"), "▾ 资料库与高级配置")
        self.app._wizard_toggle_library_drawer()
        self.assertEqual(self.app.wizard_drawer_toggle.cget("text"), "▸ 资料库与高级配置")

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


if __name__ == "__main__":
    unittest.main()
