# -*- coding: utf-8 -*-
"""总控台自动模式 UI：滑动开关、遮罩锁定、blocked 续跑按钮与连接配置页签。"""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import tkinter as tk

import WT_Launcher
import wt_auto_mode
import wt_mup_profile_dialog as profile_dialog
import wt_theme
import wt_wizard_panel


class AutoModeUiHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = self.root
        self.app.theme = wt_theme.get_palette()
        self.app.project_work_dir = ""
        self.app.project_params = {}
        self.app.auto_mode_enabled = False
        self.app.mup_profile_var = tk.StringVar(value="")
        self.app._datalayer_dlg = MagicMock()
        self.app._append_log = MagicMock()
        self.app._simple_set_status_safe = MagicMock()
        self.app.open_mup_profile_dialog = MagicMock()
        self.app._simple_select_work_dir = MagicMock()
        self.app._simple_pick_directory = MagicMock(return_value="")
        self.app._switch_ui_mode = MagicMock()
        self.app._excel_chain_start = MagicMock()
        self.app._wizard_refresh_db_list_async = MagicMock()
        self.container = tk.Frame(self.root)
        self.container.pack()
        self._db_list_patch = patch.object(
            WT_Launcher.LauncherApp, "_copy_db_list", return_value=[])
        self._db_list_patch.start()
        self.addCleanup(self._db_list_patch.stop)
        self.app._build_wizard_panel(self.container)
        self.addCleanup(self._destroy_container)

    def _destroy_container(self):
        container = getattr(self, "container", None)
        if container is not None:
            try:
                getattr(container, "destroy")()
            except Exception:  # noqa: BLE001
                pass


class AutoModeWizardTests(AutoModeUiHarness):
    def test_sliding_switch_and_mask_follow_auto_mode(self):
        app = self.app
        app._auto_mode_update_status = MagicMock()
        self.assertIsInstance(app.auto_mode_switch, wt_wizard_panel.AutoModeSwitch)
        self.assertFalse(app.auto_mode_switch.enabled())
        self.assertEqual(str(app._wizard_auto_mask.winfo_manager()), "")
        manual_btn = app.btn_wizard_workdir
        original_takefocus = str(manual_btn.cget("takefocus"))

        app.auto_mode_enabled = True
        app._auto_mode_paint_toggle()
        self.assertTrue(app.auto_mode_switch.enabled())
        self.assertTrue(bool(app.auto_mode_var.get()))
        self.assertEqual(str(app._wizard_auto_mask.winfo_manager()), "place")
        self.assertEqual(str(manual_btn.cget("takefocus")), "0")

        app.auto_mode_enabled = False
        app._auto_mode_paint_toggle()
        self.assertFalse(app.auto_mode_switch.enabled())
        self.assertFalse(bool(app.auto_mode_var.get()))
        self.assertEqual(str(app._wizard_auto_mask.winfo_manager()), "")
        self.assertEqual(str(manual_btn.cget("takefocus")), original_takefocus)

    def test_switch_click_toggles_mode(self):
        app = self.app
        app._auto_mode_switch = MagicMock()
        app.auto_mode_enabled = False
        app.auto_mode_switch._on_toggle()
        app._auto_mode_switch.assert_called_once_with(True)
        app.auto_mode_enabled = True
        app.auto_mode_switch._on_toggle()
        app._auto_mode_switch.assert_called_with(False)

    def test_resume_button_only_visible_when_blocked(self):
        app = self.app
        app.auto_mode_enabled = True
        app._auto_mode_controller = MagicMock()
        app._auto_mode_schedule_refresh = MagicMock()
        self.assertEqual(str(app.btn_auto_resume.winfo_manager()), "")

        app._auto_mode_update_status({
            "running": True,
            "latest": {"taskId": "t1", "status": "blocked",
                       "message": "待补充材料"},
            "submitUrl": "http://127.0.0.1:8770",
        })
        self.assertEqual(str(app.btn_auto_resume.winfo_manager()), "pack")
        self.assertIn("待人工", str(app.auto_mode_status_var.get()))

        app._auto_mode_update_status({
            "running": True,
            "latest": {"taskId": "t1", "status": "success", "message": "完成"},
            "submitUrl": "http://127.0.0.1:8770",
        })
        self.assertEqual(str(app.btn_auto_resume.winfo_manager()), "")
        self.assertIn("已完成", str(app.auto_mode_status_var.get()))

    def test_open_settings_targets_connection_dialog_auto_tab(self):
        app = self.app
        app.open_mup_profile_dialog = MagicMock()
        app._auto_mode_open_settings(error="启动失败：缺配置")
        app.open_mup_profile_dialog.assert_called_once_with(
            tab="auto", auto_error="启动失败：缺配置")


class AutoModeProfileDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def test_profile_dialog_has_auto_mode_tab_and_builds_panel(self):
        fake_app = object.__new__(WT_Launcher.LauncherApp)
        fake_app.root = self.root
        fake_app.theme = wt_theme.get_palette()
        fake_app.auto_mode_enabled = False
        fake_app._save_launcher_state = MagicMock()
        fake_app._auto_mode_paint_toggle = MagicMock()
        fake_app._append_log = MagicMock()
        fake_app._simple_pick_directory = MagicMock(return_value="")
        ctrl = SimpleNamespace(
            config=wt_auto_mode.AutoModeConfig(), running=False)
        fake_app._auto_mode_controller = lambda: ctrl

        def _build_auto(page):
            from wt_auto_mode_panel import build_auto_mode_tab
            build_auto_mode_tab(fake_app, page, error="演示错误")

        with patch.object(profile_dialog.mp, "effective_profiles", return_value=[]), \
                patch.object(profile_dialog.mp, "active_profile", return_value={}), \
                patch.object(profile_dialog.mp, "known_mup_logins", return_value=[]):
            dialog = profile_dialog.open_dialog(
                self.root, theme=fake_app.theme,
                extra_tabs=[("🤖 自动模式", _build_auto)], initial_tab=1)
        self.assertIsNotNone(dialog)

        def _cleanup():
            try:
                dialog.grab_release()
            except Exception:  # noqa: BLE001
                pass
            try:
                getattr(dialog, "destroy")()
            except Exception:  # noqa: BLE001
                pass

        self.addCleanup(_cleanup)
        self.assertEqual(int(dialog.notebook.index("end")), 2)
        self.assertEqual(int(dialog.notebook.index(dialog.notebook.select())), 1)
        vars_ = getattr(fake_app, "_auto_mode_settings_vars", {})
        self.assertIn("workspace", vars_)
        self.assertIn("db", vars_)
        self.assertIn("vault", vars_)
        self.assertIn("host", vars_)
        self.assertIn("port", vars_)
        self.assertIn("simple_key", vars_)
        self.assertIn("platform_base_url", vars_)
        self.assertIn("platform_api_key", vars_)
        self.assertIn("notify_token", vars_)
        self.assertEqual(vars_["host"].get(), "0.0.0.0")


if __name__ == "__main__":
    unittest.main()
