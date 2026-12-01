# -*- coding: utf-8 -*-
"""P1-1：滚动容器合帧与顶层模式惰性构建回归测试。

验收口径（docs/04-调研与对标/UI交互与流畅度优化提案_20261130.md P1-1）：
- 启动仅构造默认模式面板；
- 连续触发 20 次 <Configure>，bbox("all") 仅执行 1 次。
"""
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import WT_Launcher
import wt_dpi
import wt_theme
from _tk_support import shared_tk_root


class TestScrollregionScheduler(unittest.TestCase):
    def test_twenty_configure_events_coalesce_to_one_bbox(self):
        canvas = MagicMock()
        schedule = WT_Launcher.make_scrollregion_scheduler(canvas)

        for _ in range(20):
            schedule()

        # 风暴期间只排一次 after_idle，尚未执行 bbox
        canvas.after_idle.assert_called_once()
        canvas.bbox.assert_not_called()
        canvas.configure.assert_not_called()

        # 队列排空执行：恰好一次 bbox("all") 与 scrollregion 配置
        pending = canvas.after_idle.call_args[0][0]
        pending()
        canvas.bbox.assert_called_once_with("all")
        canvas.configure.assert_called_once()

        # 下一次风暴可以再次排程（合帧状态已复位）
        for _ in range(20):
            schedule()
        self.assertEqual(canvas.after_idle.call_count, 2)


class TestLazyModeBuild(unittest.TestCase):
    def _make_app(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app._built_ui_modes = set()
        app.wizard_frame = MagicMock()
        app.simple_frame = MagicMock()
        app.advanced_frame = MagicMock()
        app._build_wizard_panel = MagicMock()
        app._build_simple_panel = MagicMock()
        app._build_advanced_panel = MagicMock()
        return app

    def test_show_mode_builds_only_visible_panel(self):
        app = self._make_app()
        app._show_ui_mode("wizard")

        app._build_wizard_panel.assert_called_once_with(app.wizard_frame)
        app._build_simple_panel.assert_not_called()
        app._build_advanced_panel.assert_not_called()
        app.wizard_frame.grid.assert_called_once_with()
        app.simple_frame.grid_remove.assert_called_once_with()
        app.advanced_frame.grid_remove.assert_called_once_with()

    def test_each_panel_builds_once_across_switches(self):
        app = self._make_app()
        app._show_ui_mode("wizard")
        app._show_ui_mode("simple")
        app._show_ui_mode("advanced")
        app._show_ui_mode("wizard")
        app._show_ui_mode("simple")
        app._show_ui_mode("advanced")

        app._build_wizard_panel.assert_called_once_with(app.wizard_frame)
        app._build_simple_panel.assert_called_once_with(app.simple_frame)
        app._build_advanced_panel.assert_called_once_with(app.advanced_frame)
        self.assertEqual(app._built_ui_modes, {"wizard", "simple", "advanced"})


class TestAdvancedStartupRefreshDeferral(unittest.TestCase):
    def test_refresh_runs_only_after_advanced_built_and_only_once(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app._built_ui_modes = set()
        for name in (
            "_refresh_api_entry_mode",
            "_refresh_model_history_options",
            "_refresh_config_summary",
            "_refresh_template_library_summary",
            "_render_log_view",
            "_refresh_run_report_view",
            "_render_flow_step_list",
            "_render_flow_package_list",
            "_update_step_selection_count",
        ):
            setattr(app, name, MagicMock())

        # 首屏不是专家模式：整体跳过
        app._refresh_advanced_startup_views()
        app._render_log_view.assert_not_called()

        # 首次构建专家模式后补齐一次
        app._built_ui_modes.add("advanced")
        app._refresh_advanced_startup_views()
        app._refresh_api_entry_mode.assert_called_once_with()
        app._refresh_model_history_options.assert_called_once_with(select_current=True)
        app._render_log_view.assert_called_once_with()
        app._refresh_run_report_view.assert_called_once_with()
        app._render_flow_step_list.assert_called_once_with()
        app._update_step_selection_count.assert_called_once_with()

        # 之后再次切换不重复刷新
        app._refresh_advanced_startup_views()
        app._render_log_view.assert_called_once_with()


class TestRunReportViewDeferred(unittest.TestCase):
    def test_refresh_keeps_report_without_advanced_tree(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        report = {"status": "success", "stepResults": []}
        app._load_last_run_report = MagicMock(return_value=(report, None))
        app.run_report_step_items = []

        # 不应抛 AttributeError（run_report_tree/摘要变量都还不存在）
        app._refresh_run_report_view()

        self.assertIs(app.current_run_report, report)
        self.assertEqual(app.run_report_step_items, [])


class TestLauncherRealLazyBuildAndStyles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()
        wt_dpi.compute_scale(cls.root, override=1.0)
        wt_theme.get_theme_manager().init_theme(cls.root)

    def _make_real_app(self, tmpdir):
        win = self.tk.Toplevel(self.root)
        win.withdraw()
        self.addCleanup(win.destroy)
        state_file = os.path.join(tmpdir, "launcher_state.json")
        patcher = patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", state_file)
        patcher.start()
        self.addCleanup(patcher.stop)
        app = WT_Launcher.LauncherApp(win)
        return app

    def test_init_builds_only_wizard_and_switches_build_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._make_real_app(tmp)
            self.assertEqual(app._built_ui_modes, {"wizard"})
            self.assertEqual(app.simple_frame.winfo_children(), [])
            self.assertEqual(app.advanced_frame.winfo_children(), [])
            self.assertTrue(app._wizard_inner.bind("<Configure>"))

            with patch.object(
                app, "_build_simple_panel", wraps=app._build_simple_panel
            ) as build_simple, patch.object(
                app, "_build_advanced_panel", wraps=app._build_advanced_panel
            ) as build_adv:
                app._switch_ui_mode("simple")
                self.assertEqual(app._built_ui_modes, {"wizard", "simple"})
                self.assertTrue(hasattr(app, "simple_section_vars"))
                build_simple.assert_called_once()

                app._switch_ui_mode("advanced")
                self.assertEqual(app._built_ui_modes, {"wizard", "simple", "advanced"})
                self.assertTrue(hasattr(app, "log_text"))
                self.assertTrue(hasattr(app, "start_button"))
                build_adv.assert_called_once()

                # 再次切回不再重复构建
                app._switch_ui_mode("simple")
                app._switch_ui_mode("advanced")
                build_simple.assert_called_once()
                build_adv.assert_called_once()

    def test_lazy_attribute_access_ensures_mode_without_attribute_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._make_real_app(tmp)
            self.assertEqual(app._built_ui_modes, {"wizard"})

            # 直接访问未构建模式的属性应自动按需构建，不抛 AttributeError
            log_widget = app.log_text
            self.assertIsNotNone(log_widget)
            self.assertIn("advanced", app._built_ui_modes)

            sec_vars = app.simple_section_vars
            self.assertIsInstance(sec_vars, dict)
            self.assertIn("simple", app._built_ui_modes)

    def test_build_failure_shows_visible_error_and_does_not_swallow(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._make_real_app(tmp)
            with patch.object(
                app, "_build_simple_panel", side_effect=RuntimeError("mock build boom")
            ):
                with self.assertRaises(RuntimeError):
                    app._switch_ui_mode("simple")
            self.assertNotIn("simple", app._built_ui_modes)
            self.assertEqual(app.ui_mode_var.get(), "wizard")
            self.assertIn("失败", app.status_var.get())
            self.assertTrue(
                any("mock build boom" in line for line, _tag in app._log_all_lines)
            )

    def test_wizard_and_simple_scrollbars_use_modern_flat_style(self):
        pal = wt_theme.get_palette()
        with tempfile.TemporaryDirectory() as tmp:
            app = self._make_real_app(tmp)
            app._switch_ui_mode("simple")

            def _collect_scrollbars(widget):
                out = []
                for child in widget.winfo_children():
                    if isinstance(child, self.tk.Scrollbar):
                        out.append(child)
                    out.extend(_collect_scrollbars(child))
                return out

            for container in (app.wizard_frame, app.simple_frame):
                bars = _collect_scrollbars(container)
                self.assertTrue(bars, f"{container} 应包含现代滚动条")
                for sb in bars:
                    self.assertEqual(str(sb.cget("relief")), self.tk.FLAT)
                    self.assertEqual(int(sb.cget("bd")), 0)
                    self.assertEqual(sb.cget("bg"), pal["toolbar"])
                    self.assertEqual(sb.cget("troughcolor"), pal["bg"])

    def test_modern_scrollbar_width_scales_with_dpi(self):
        orig_scale = wt_dpi.get_scale()
        try:
            for factor, expected in ((1.0, 12), (1.5, 18), (2.0, 24)):
                wt_dpi.compute_scale(self.root, override=factor)
                sb = wt_theme.create_modern_scrollbar(self.root)
                self.addCleanup(sb.destroy)
                self.assertEqual(int(sb.cget("width")), expected)
        finally:
            wt_dpi.compute_scale(self.root, override=orig_scale)


if __name__ == "__main__":
    unittest.main()