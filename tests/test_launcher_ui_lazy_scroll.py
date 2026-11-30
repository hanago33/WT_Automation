# -*- coding: utf-8 -*-
"""P1-1：滚动容器合帧与顶层模式惰性构建回归测试。

验收口径（docs/04-调研与对标/UI交互与流畅度优化提案_20261130.md P1-1）：
- 启动仅构造默认模式面板；
- 连续触发 20 次 <Configure>，bbox("all") 仅执行 1 次。
"""
import unittest
from unittest.mock import MagicMock

import WT_Launcher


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


if __name__ == "__main__":
    unittest.main()