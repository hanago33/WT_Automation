# -*- coding: utf-8 -*-
"""全链构建向导结构改造与键盘无障碍的专属用例。

覆盖三块：
  1. P1「资料库与高级配置」抽屉：默认收起、开合不写配置、原控件原命令不变；
  2. P2 预检同名冲突的表格化决策卡：逐行单选、全局一键、混选 fail-closed、
     不可跳过/不可覆盖的行照旧禁用（不放宽任何写库门禁）；
  3. P4 键盘闭环：Enter 触发主操作但不抢输入框、Esc 只收抽屉、
     DangerConfirmDialog 禁用态绕不过「逐字输入库名」。
"""
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

try:
    from tests._tk_support import shared_tk_root
except ImportError:  # pragma: no cover - 直接以 tests 目录为根时
    from _tk_support import shared_tk_root

import tkinter as tk

import WT_Launcher
import wt_wizard_dialogs
import wt_theme


def _walk(widget, out=None):
    """深度优先列出所有子孙控件（不含自身）。"""
    out = [] if out is None else out
    for child in widget.winfo_children():
        out.append(child)
        _walk(child, out)
    return out


def _find_toplevel(root, title):
    for window in root.winfo_children():
        if not isinstance(window, tk.Toplevel):
            continue
        try:
            if window.winfo_exists() and window.title() == title:
                return window
        except tk.TclError:  # pragma: no cover - 正在销毁
            continue
    return None


class _WizardPanelBase(unittest.TestCase):
    """按 `object.__new__` 惯例装一个最小 LauncherApp，再建向导面板。"""

    WIZARD_START_MOCK = False

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = self.root
        self.app.theme = wt_theme.get_palette()
        self.app.project_work_dir = ""
        self.app.project_params = {}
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
        if self.WIZARD_START_MOCK:
            self.app._wizard_start = MagicMock()
        self._db_list_patch = patch.object(
            WT_Launcher.LauncherApp, "_copy_db_list", return_value=[])
        self._db_list_patch.start()
        self.addCleanup(self._db_list_patch.stop)
        self.container = tk.Frame(self.root)
        self.container.pack()
        self.addCleanup(self._cleanup_widgets)
        self.app._build_wizard_panel(self.container)

    def _cleanup_widgets(self):
        # 共享根不能销毁（SharedTkRootGuardTests 守卫禁止该字面量），只回收本用例的容器。
        for window in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                window.grab_release()
            except Exception:  # noqa: BLE001
                pass
            getattr(window, "destroy", lambda: None)()
        container = getattr(self, "container", None)
        if container is not None:
            getattr(container, "destroy", lambda: None)()

    def make_project_dir(self):
        path = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, path, True)
        return path


class WizardLibraryDrawerTests(_WizardPanelBase):
    """P1：次级操作收进步骤 1 的内嵌折叠抽屉。"""

    def test_drawer_is_collapsed_by_default_and_toggles(self):
        self.assertFalse(self.app.wizard_library_drawer.winfo_manager())
        self.assertIn("▸", self.app.wizard_drawer_toggle.cget("text"))

        self.app._wizard_toggle_library_drawer()
        self.assertEqual(self.app.wizard_library_drawer.winfo_manager(), "pack")
        self.assertIn("▾", self.app.wizard_drawer_toggle.cget("text"))

        self.app._wizard_toggle_library_drawer()
        self.assertFalse(self.app.wizard_library_drawer.winfo_manager())
        self.assertIn("▸", self.app.wizard_drawer_toggle.cget("text"))

    def test_force_close_only_closes(self):
        self.app._wizard_toggle_library_drawer(force_close=True)
        self.assertFalse(self.app.wizard_library_drawer.winfo_manager())
        self.app._wizard_toggle_library_drawer()
        self.app._wizard_toggle_library_drawer(force_close=True)
        self.assertFalse(self.app.wizard_library_drawer.winfo_manager())

    def test_drawer_hosts_existing_controls_with_commands_intact(self):
        # 既有次级按钮仍挂在 wizard_sub_actions_frame 下；参数设置与覆盖可视化突出在 wizard_action_row
        children = self.app.wizard_sub_actions_frame.winfo_children()
        for button in (self.app.btn_wizard_reparse, self.app.btn_wizard_clear):
            self.assertIn(button, children)
        action_children = self.app.wizard_action_row.winfo_children()
        for button in (self.app.btn_wizard_preview, self.app.btn_wizard_env):
            self.assertIn(button, action_children)
        # 抽屉整体在步骤 1 卡片内，且详细设置/高级选项也收进来了
        self.assertIn(self.app.wizard_library_drawer,
                      _walk(self.app._wizard_step1_card))
        self.assertIn(self.app.btn_wizard_detailed,
                      _walk(self.app.wizard_library_drawer))
        self.assertIn(self.app.btn_wizard_advanced,
                      _walk(self.app.wizard_library_drawer))
        self.assertIn(self.app.wizard_advanced_frame,
                      _walk(self.app.wizard_library_drawer))

    def test_toggle_does_not_write_config_or_touch_params(self):
        before = dict(self.app.project_params)
        self.app._wizard_toggle_library_drawer()
        self.app._wizard_toggle_library_drawer()
        self.assertEqual(self.app.project_params, before)
        # 开合状态只活在内存：收起后没有任何持久化痕迹
        self.assertFalse(getattr(self.app, "_wizard_drawer_visible"))
        self.assertIsNone(getattr(self.app, "_wizard_drawer_saved", None))

    def test_drawer_buttons_follow_project_selection(self):
        self.assertEqual(str(self.app.btn_wizard_detailed.cget("state")), "disabled")
        work_dir = self.make_project_dir()
        self.app.project_work_dir = work_dir
        self.app._wizard_refresh()
        self.assertEqual(str(self.app.btn_wizard_detailed.cget("state")), "normal")
        self.assertEqual(str(self.app.btn_wizard_preview.cget("state")), "normal")

    def test_detailed_settings_entry_reuses_fix_params_path(self):
        calls = []
        self.app._wizard_fix_params_after_failure = lambda: calls.append(1)
        self.app.btn_wizard_detailed.config(state=tk.NORMAL)
        self.app.btn_wizard_detailed.invoke()
        self.assertEqual(calls, [1])


class WizardPanelModuleTests(_WizardPanelBase):
    """P2：向导面板抽离成 wt_wizard_panel 后，方法与行为保持一字不变。"""

    def test_build_panel_delegates_to_module(self):
        import wt_wizard_panel

        captured = {}

        def _fake(app, parent, **kwargs):
            captured["app"] = app
            captured["parent"] = parent
            captured.update(kwargs)
            return "ok"

        with patch.object(wt_wizard_panel, "build_wizard_panel", _fake):
            result = self.app._build_wizard_panel(self.container)
        self.assertEqual(result, "ok")
        self.assertIs(captured["app"], self.app)
        self.assertIs(captured["parent"], self.container)
        for key in ("progress_bar", "wheel_router", "summary_unset",
                    "scrollregion_scheduler"):
            self.assertIn(key, captured)

    def test_card_and_adv_entry_helpers_delegate(self):
        import wt_wizard_panel

        card, body = self.app._wizard_card(
            self.app._wizard_step1_card, "9", "标题", "副标题")
        self.assertIsInstance(card, tk.Frame)
        self.assertIsInstance(body, tk.Frame)
        self.assertTrue(callable(wt_wizard_panel.wizard_adv_entry))

    def test_panel_attributes_survive_the_move(self):
        # 移动前就存在的属性名一个都不能少（外部与单测按名取用）
        for name in ("_wizard_canvas", "_wizard_inner", "wizard_drawer_toggle",
                     "wizard_library_drawer", "wizard_sub_actions_frame",
                     "wizard_mat_card", "wizard_db_combo", "wizard_vault_combo",
                     "wizard_notes_toggle", "wizard_notes_collapsible",
                     "wizard_timeline_frame", "wizard_extra_steps_bar",
                     "wizard_prod_warning_box", "wizard_prod_grant_bar",
                     "wizard_advanced_frame", "btn_wizard_advanced",
                     "btn_wizard_start", "btn_wizard_stop", "btn_wizard_detailed",
                     "wizard_result_frame", "wizard_fail_reason_card"):
            self.assertTrue(hasattr(self.app, name), name)


class PreflightDecisionCardTests(_WizardPanelBase):
    """P2：预检同名冲突 → 表格化决策卡（逐行单选 + 全局一键）。"""

    VAULT = {"targets": [{
        "kind": "terrain", "title": "地形A", "uri": r"C:\vault\dem.tif",
        "exists": True, "skip_ok": True, "size_matches": True,
        "size": 1024, "source_size": 1024}]}
    TURBINE = {"targets": [{
        "name": "WT6250D220", "checked": True, "exists": True, "skip_ok": True,
        "duplicate": False, "id": "wt-1", "version_count": 2,
        "power_curve_rows": 9, "thrust_curve_rows": 3}]}

    def _ask(self, driver, collisions=None, **kwargs):
        """打开决策卡，由 driver 驱动；超时兜底关闭，避免挂死整轮测试。"""
        state = {"attempts": 0, "timeout": False}

        def _drive():
            window = _find_toplevel(self.root, "全链构建")
            if window is None:
                state["attempts"] += 1
                if state["attempts"] > 200:
                    state["timeout"] = True
                    return
                self.root.after(20, _drive)
                return
            try:
                driver(window)
            finally:
                # 断言失败也必须关窗，否则 wait_window 会把整轮测试挂死。
                try:
                    if window.winfo_exists():
                        _click_cancel(window)
                except Exception:  # noqa: BLE001
                    pass

        self.root.after(20, _drive)
        policy = self.app._wizard_ask_vault_policy(
            "全链构建", "MUPLocalDb_demo_verify",
            self.VAULT if collisions is None else collisions, **kwargs)
        self.assertFalse(state["timeout"], "决策卡没有被驱动关闭，测试驱动失效")
        return policy

    def test_table_lists_every_collision_with_per_row_choices(self):
        captured = {}

        def _driver(window):
            widgets = _walk(window)
            captured["labels"] = [str(w.cget("text")) for w in widgets
                                  if isinstance(w, tk.Label)]
            captured["radios"] = [w for w in widgets if isinstance(w, tk.Radiobutton)]
            _click_cancel(window)

        self._ask(_driver, turbine_collisions=self.TURBINE)
        labels = "\n".join(captured["labels"])
        for header in ("对象", "类型", "来源", "本次文件", "既有文件",
                       "建议动作", "处置（单选）"):
            self.assertIn(header, labels)
        self.assertIn("vault 同名（地形）", labels)
        self.assertIn("库内同名（机型）", labels)
        # 两行冲突 → 每行两个单选（跳过 / 覆盖）
        self.assertEqual(len(captured["radios"]), 4)

    def test_uniform_skip_via_per_row_radios(self):
        def _driver(window):
            for radio in [w for w in _walk(window) if isinstance(w, tk.Radiobutton)]:
                if str(radio.cget("text")) == "跳过":
                    radio.invoke()
            confirm = _find_button(window, "确认")
            self.assertEqual(str(confirm.cget("state")), "normal")
            confirm.invoke()

        self.assertEqual(self._ask(_driver, turbine_collisions=self.TURBINE), "skip")

    def test_global_replace_button_returns_replace(self):
        def _driver(window):
            _find_button(window, "全部覆盖").invoke()

        self.assertEqual(self._ask(_driver, turbine_collisions=self.TURBINE),
                         "replace")

    def test_mixed_row_choice_is_fail_closed(self):
        captured = {}

        def _driver(window):
            radios = [w for w in _walk(window) if isinstance(w, tk.Radiobutton)]
            radios[0].invoke()   # 第一行：跳过
            radios[3].invoke()   # 第二行：覆盖 → 混选
            confirm = _find_button(window, "确认")
            captured["state"] = str(confirm.cget("state"))
            captured["body"] = "\n".join(
                str(w.cget("text")) for w in _walk(window) if isinstance(w, tk.Label))
            confirm.invoke()     # 置灰时点击不应有返回
            _click_cancel(window)

        policy = self._ask(_driver, turbine_collisions=self.TURBINE)
        self.assertEqual(policy, "")
        self.assertEqual(captured["state"], "disabled")
        self.assertIn("不一致", captured["body"])

    def test_row_that_cannot_be_skipped_disables_skip_everywhere(self):
        collisions = {"targets": [{
            "kind": "terrain", "title": "地形A", "uri": r"C:\vault\dem.tif",
            "exists": True, "skip_ok": False, "size_matches": False,
            "size": 2048, "source_size": 1024}]}
        captured = {}

        def _driver(window):
            radios = [w for w in _walk(window) if isinstance(w, tk.Radiobutton)]
            captured["skip_state"] = str(radios[0].cget("state"))
            captured["global_skip"] = str(
                _find_button(window, "全部跳过").cget("state"))
            _find_button(window, "全部覆盖").invoke()

        policy = self._ask(_driver, collisions=collisions)
        self.assertEqual(policy, "replace")
        self.assertEqual(captured["skip_state"], "disabled")
        self.assertEqual(captured["global_skip"], "disabled")

    def test_cancel_returns_empty(self):
        self.assertEqual(self._ask(_click_cancel, turbine_collisions=self.TURBINE), "")

    def test_headless_fallback_still_uses_text_prompt(self):
        app = self.app
        app.root = None
        app._datalayer_dlg = MagicMock(return_value=True)
        self.assertEqual(
            app._wizard_ask_vault_policy("全链构建", "db_verify", self.VAULT),
            "skip")
        app._datalayer_dlg.assert_called_once()


class WizardKeyboardTests(_WizardPanelBase):
    """P4：Enter / Esc 键盘闭环（不改变鼠标路径）。"""

    WIZARD_START_MOCK = True

    def test_enter_invokes_primary_cta_when_ready(self):
        work_dir = self.make_project_dir()
        self.app.project_work_dir = work_dir
        self.app.wizard_db_var.set("MUPLocalDb_demo_verify")
        self.app._wizard_update_cta_state()
        self.assertEqual(str(self.app.btn_wizard_start.cget("state")), "normal")

        # 根窗口已挂 <Return> 绑定（真实按键走这里），处理器本身可直接断言
        self.assertTrue(self.root.bind("<Return>"))
        self.assertEqual(self.app._wizard_handle_return(), "break")
        self.app._wizard_start.assert_called_once_with()

    def test_enter_does_nothing_while_cta_disabled(self):
        self.app.project_work_dir = ""
        self.app._wizard_update_cta_state()
        self.assertEqual(str(self.app.btn_wizard_start.cget("state")), "disabled")
        self.assertIsNone(self.app._wizard_handle_return())
        self.app._wizard_start.assert_not_called()

    def test_enter_in_entry_is_left_to_the_widget(self):
        entry = tk.Entry(self.root)
        entry.pack()
        self.addCleanup(entry.pack_forget)
        original_focus_get = self.root.focus_get
        self.root.focus_get = lambda: entry
        self.addCleanup(setattr, self.root, "focus_get", original_focus_get)
        self.app.project_work_dir = self.make_project_dir()
        self.app.wizard_db_var.set("MUPLocalDb_demo_verify")
        self.app._wizard_update_cta_state()

        self.assertIsNone(self.app._wizard_handle_return())
        self.app._wizard_start.assert_not_called()

    def test_enter_on_secondary_button_invokes_that_button(self):
        calls = []
        self.app._wizard_open_detailed_settings = lambda: calls.append("detailed")
        self.app.btn_wizard_detailed.config(
            state=tk.NORMAL, command=self.app._wizard_open_detailed_settings)
        original_focus_get = self.root.focus_get
        self.root.focus_get = lambda: self.app.btn_wizard_detailed
        self.addCleanup(setattr, self.root, "focus_get", original_focus_get)

        self.assertEqual(self.app._wizard_handle_return(), "break")
        self.assertEqual(calls, ["detailed"])
        self.app._wizard_start.assert_not_called()

    def test_enter_on_checkbutton_does_not_start_chain(self):
        # 焦点在「允许写入主库」这类复选框上按 Enter，绝不能落到主操作：
        # 否则一个回车就可能带着主库授权启动整条链。
        check = tk.Checkbutton(self.root, text="允许写入主库（危险）")
        check.pack()
        self.addCleanup(check.pack_forget)
        original_focus_get = self.root.focus_get
        self.root.focus_get = lambda: check
        self.addCleanup(setattr, self.root, "focus_get", original_focus_get)
        self.app.project_work_dir = self.make_project_dir()
        self.app.wizard_db_var.set("MUPLocalDb_demo_verify")
        self.app._wizard_update_cta_state()
        self.assertEqual(str(self.app.btn_wizard_start.cget("state")), "normal")

        self.assertIsNone(self.app._wizard_handle_return())
        self.app._wizard_start.assert_not_called()

    def test_escape_closes_drawer_only(self):
        self.app._wizard_toggle_library_drawer()
        self.assertEqual(self.app.wizard_library_drawer.winfo_manager(), "pack")
        self.assertEqual(self.app._wizard_handle_escape(), "break")
        self.assertFalse(self.app.wizard_library_drawer.winfo_manager())
        # 再按一次不会有副作用（不会误触发主操作）
        self.assertIsNone(self.app._wizard_handle_escape())
        self.app._wizard_start.assert_not_called()

    def test_escape_does_not_fire_on_other_pages(self):
        self.app.ui_mode_var = tk.StringVar(value="simple")
        self.app._wizard_toggle_library_drawer()
        self.assertIsNone(self.app._wizard_handle_escape())
        self.assertIsNone(self.app._wizard_handle_return())
        self.assertEqual(self.app.wizard_library_drawer.winfo_manager(), "pack")
        self.app._wizard_start.assert_not_called()

    def test_key_widgets_are_tab_reachable(self):
        for widget in (self.app.wizard_drawer_toggle, self.app.btn_wizard_start,
                       self.app.btn_wizard_stop, self.app.btn_wizard_preview,
                       self.app.wizard_db_combo, self.app.wizard_vault_combo):
            self.assertNotEqual(str(widget.cget("takefocus")), "0")

    def test_focus_ring_is_installed_and_visible(self):
        button = self.app.btn_wizard_start
        self.assertEqual(int(button.cget("highlightthickness")), 2)
        self.assertTrue(button.bind("<FocusIn>"))
        self.assertTrue(button.bind("<FocusOut>"))
        self.assertEqual(button.cget("highlightbackground"),
                         self.app.theme.get("border"))
        self.app._wizard_apply_focus_ring(button, True)
        self.assertEqual(button.cget("highlightbackground"),
                         self.app.theme.get("border_focus"))
        self.app._wizard_apply_focus_ring(button, False)
        self.assertEqual(button.cget("highlightbackground"),
                         self.app.theme.get("border"))


class DangerConfirmKeyboardTests(unittest.TestCase):
    """P4：危险确认框的键盘路径不能绕过「逐字输入库名」。"""

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def _drive(self, dialog, actions):
        """在 wait_window 的事件循环里驱动对话框；断言失败也保证关闭，避免挂死。"""
        state = {"attempts": 0}

        def _run():
            top = _find_toplevel(self.root, "确认写入主库")
            if top is None:
                state["attempts"] += 1
                if state["attempts"] > 200:
                    return
                self.root.after(20, _run)
                return
            try:
                actions(top)
            finally:
                try:
                    if top.winfo_exists() and not dialog._done["flag"]:
                        getattr(top, "destroy", lambda: None)()
                except Exception:  # noqa: BLE001
                    pass

        self.root.after(20, _run)

    def test_enter_with_wrong_name_does_not_confirm(self):
        dialog = wt_wizard_dialogs.DangerConfirmDialog(self.root, "MUPLocalDb")
        captured = {}

        def _actions(_top):
            dialog._entry_var.set("WrongName")
            captured["state"] = str(dialog._btn_confirm.cget("state"))
            self.assertFalse(dialog.confirm_enabled())
            # Enter 只认「按钮已点亮」：禁用态按 Enter 不能确认
            self.assertEqual(dialog._request_confirm(), "break")
            captured["still_open"] = bool(dialog._win.winfo_exists())
            captured["result"] = dialog.result

        self._drive(dialog, _actions)
        self.assertFalse(dialog.show())
        self.assertEqual(captured.get("state"), "disabled")
        self.assertTrue(captured.get("still_open"))

    def test_enter_with_exact_name_confirms(self):
        dialog = wt_wizard_dialogs.DangerConfirmDialog(self.root, "MUPLocalDb")

        def _actions(_top):
            dialog._entry_var.set("MUPLocalDb")
            self.assertTrue(dialog.confirm_enabled())
            dialog._request_confirm()

        self._drive(dialog, _actions)
        self.assertTrue(dialog.show())


def _find_button(window, text):
    for widget in _walk(window):
        if isinstance(widget, tk.Button) and text in str(widget.cget("text")):
            return widget
    raise AssertionError("找不到含「{}」的按钮".format(text))


def _click_cancel(window):
    _find_button(window, "取消").invoke()


if __name__ == "__main__":
    unittest.main()
