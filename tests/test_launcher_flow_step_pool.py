# -*- coding: utf-8 -*-
"""P1-2：专家模式步骤列表控件池复用 + 搜索去抖回归测试。

验收口径（docs/04-调研与对标/UI交互与流畅度优化提案_20261130.md P1-2）：
- 同一流程切换过滤条件时 Checkbutton 实例复用率 100%（不触发 destroy 重建）；
- 连续输入只在停顿后渲染一次（150ms 去抖），期间取消上一次挂起的 after。
"""
import tkinter as tk
import unittest
from unittest.mock import MagicMock

import wt_theme
import WT_Launcher


STEPS = [
    {"id": "step_alpha", "name": "导入地形"},
    {"id": "step_beta", "name": "建立机位"},
    {"id": "step_gamma", "name": "生成综合"},
]


def make_harness(root):
    app = object.__new__(WT_Launcher.LauncherApp)
    app.root = root
    app.theme = wt_theme.get_palette()
    app.steps_inner = tk.Frame(root)
    app.step_filter_var = tk.StringVar(master=root, value="")
    app.step_only_selected_var = tk.BooleanVar(master=root, value=False)
    app.step_selection_count_var = tk.StringVar(master=root, value="")
    app.step_check_vars = {}
    app.flow_steps = list(STEPS)
    app.flow_step_display_map = {}
    app._flow_step_widgets = {}
    app._flow_step_visible_ids = []
    app._flow_step_empty_label = None
    app._flow_step_render_after_id = None
    app._load_last_run_report = MagicMock(return_value=({}, ""))
    return app


class TestFlowStepWidgetPool(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tk.Tk()
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def _packed_order(self, app):
        by_widget = {id(widget): sid for sid, widget in app._flow_step_widgets.items()}
        order = []
        for slave in app.steps_inner.pack_slaves():
            sid = by_widget.get(id(slave))
            if sid is not None:
                order.append(sid)
        return order

    def test_filter_switch_reuses_instances_without_destroy(self):
        app = make_harness(self.root)
        app._render_flow_step_list()
        first = dict(app._flow_step_widgets)
        self.assertEqual(sorted(first), ["step_alpha", "step_beta", "step_gamma"])
        self.assertEqual(self._packed_order(app),
                         ["step_alpha", "step_beta", "step_gamma"])

        # 过滤为子集：只隐藏不匹配项，实例保持同一对象
        app.step_filter_var.set("导入")
        app._render_flow_step_list()
        self.assertEqual(app._flow_step_visible_ids, ["step_alpha"])
        for sid, widget in first.items():
            self.assertIs(app._flow_step_widgets[sid], widget,
                          "过滤切换不得重建 Checkbutton：{}".format(sid))
        self.assertEqual(self._packed_order(app), ["step_alpha"])

        # 放宽过滤：隐藏项重新显示且顺序正确
        app.step_filter_var.set("")
        app._render_flow_step_list()
        for sid, widget in first.items():
            self.assertIs(app._flow_step_widgets[sid], widget,
                          "恢复过滤不得重建 Checkbutton：{}".format(sid))
        self.assertEqual(self._packed_order(app),
                         ["step_alpha", "step_beta", "step_gamma"])

    def test_no_match_shows_single_reused_empty_label(self):
        app = make_harness(self.root)
        app._render_flow_step_list()
        app.step_filter_var.set("不存在的关键字")
        app._render_flow_step_list()
        self.assertEqual(app._flow_step_visible_ids, [])
        label = app._flow_step_empty_label
        self.assertIsNotNone(label)
        self.assertTrue(label.winfo_manager())

        # 再次无匹配：不重复创建空状态标签
        app._render_flow_step_list()
        self.assertIs(app._flow_step_empty_label, label)
        self.assertTrue(label.winfo_manager())

        # 恢复匹配：空状态标签收起
        app.step_filter_var.set("")
        app._render_flow_step_list()
        self.assertFalse(label.winfo_manager())
        self.assertEqual(self._packed_order(app),
                         ["step_alpha", "step_beta", "step_gamma"])

    def test_step_order_change_repacks_existing_widgets(self):
        app = make_harness(self.root)
        app._render_flow_step_list()
        first = dict(app._flow_step_widgets)

        # 模拟“上移/下移步骤”后的顺序变化
        app.flow_steps = [STEPS[2], STEPS[0], STEPS[1]]
        app._render_flow_step_list()
        for sid, widget in first.items():
            self.assertIs(app._flow_step_widgets[sid], widget)
        self.assertEqual(self._packed_order(app),
                         ["step_gamma", "step_alpha", "step_beta"])

    def test_removed_step_widget_is_destroyed(self):
        app = make_harness(self.root)
        app._render_flow_step_list()
        widget_beta = app._flow_step_widgets["step_beta"]

        app.flow_steps = [STEPS[0], STEPS[2]]
        app._render_flow_step_list()
        self.assertNotIn("step_beta", app._flow_step_widgets)
        self.assertNotIn("step_beta", app._flow_step_visible_ids)
        self.assertFalse(widget_beta.winfo_exists())
        self.assertEqual(self._packed_order(app), ["step_alpha", "step_gamma"])


class TestFlowStepRenderDebounce(unittest.TestCase):
    def test_schedule_coalesces_and_cancels_previous_after(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = MagicMock()
        app.root.after.side_effect = ["after-1", "after-2"]
        app._flow_step_render_after_id = None
        app._render_flow_step_list = MagicMock()

        app._schedule_flow_step_render()
        first_id = app._flow_step_render_after_id
        app._schedule_flow_step_render()
        second_id = app._flow_step_render_after_id

        app.root.after_cancel.assert_called_once_with("after-1")
        app.root.after.assert_called_with(
            WT_Launcher.FLOW_STEP_FILTER_DEBOUNCE_MS, app._flush_flow_step_render)
        self.assertEqual((first_id, second_id), ("after-1", "after-2"))
        app._render_flow_step_list.assert_not_called()

        app._flush_flow_step_render()
        self.assertIsNone(app._flow_step_render_after_id)
        app._render_flow_step_list.assert_called_once_with()

    def test_debounce_constant_is_150ms(self):
        self.assertEqual(WT_Launcher.FLOW_STEP_FILTER_DEBOUNCE_MS, 150)


if __name__ == "__main__":
    unittest.main()