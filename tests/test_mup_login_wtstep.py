# encoding: utf-8
"""WT 节点定位接线（mup_login_auto 第三步）的纯逻辑单测。

不启动 GUI、不连接 MUP：用假 UIA 窗口验证 automation_id / name / point
三种定位器，以及占位空值时的挂起与绿色弧兜底分支。
"""
import os
import sys
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import mup_login_auto as mla


class _Rect:
    def __init__(self, left, top, right, bottom):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom


class _Info:
    def __init__(self, automation_id, is_offscreen=False, visible=True):
        self.automation_id = automation_id
        self.is_offscreen = is_offscreen
        self.visible = visible


class _Element:
    def __init__(self, automation_id="", text="", rect=None, is_offscreen=False, visible=True):
        self.element_info = _Info(automation_id, is_offscreen=is_offscreen, visible=visible)
        self._text = text
        self._rect = rect or _Rect(0, 0, 0, 0)
        self._is_offscreen = is_offscreen
        self._visible = visible

    def window_text(self):
        return self._text

    def rectangle(self):
        return self._rect

    def is_offscreen(self):
        return self._is_offscreen

    def is_visible(self):
        return self._visible


class _Window:
    def __init__(self, elements):
        self._elements = elements

    def descendants(self):
        return self._elements


class _App:
    def __init__(self, window):
        self._window = window

    def windows(self):
        return [self._window]


class _TypeKeysRaises(_Window):
    """模拟冷启动竞态：控件矩形已能取到，但 type_keys 时元素还不可见。

    ``exc`` 为 None 表示"第 fail_times 次之后恢复正常"，用于验证重试路径；
    给异常实例则每次都抛，用于验证超时后 fail-closed 而不是崩出去。
    """

    def __init__(self, elements, exc, fail_times=None):
        super().__init__(elements)
        self._exc = exc
        self._fail_times = fail_times
        self.type_keys_calls = 0

    def set_focus(self):
        return self

    def type_keys(self, *args, **kwargs):
        self.type_keys_calls += 1
        if self._fail_times is not None and self.type_keys_calls > self._fail_times:
            return None
        raise self._exc


WT_RECT = _Rect(1200, 560, 1260, 620)


class WtNodeLocatorTests(unittest.TestCase):
    def test_automation_id_resolves_center(self):
        w = _Window([_Element("MainPage_Button_Central"),
                     _Element("WT_Node", rect=WT_RECT)])
        locator = mla.WtNodeLocator("automation_id", "WT_Node")
        self.assertEqual(mla.resolve_wt_target(w, locator), (1230, 590))

    def test_name_locator_resolves_center(self):
        w = _Window([_Element(text="WT", rect=WT_RECT)])
        locator = mla.WtNodeLocator("name", "WT")
        self.assertEqual(mla.resolve_wt_target(w, locator), (1230, 590))

    def test_point_locator_passthrough(self):
        locator = mla.WtNodeLocator("point", (10, 20))
        self.assertEqual(mla.resolve_wt_target(_Window([]), locator), (10, 20))

    def test_empty_placeholder_is_suspended(self):
        w = _Window([_Element("WT_Node", rect=WT_RECT)])
        self.assertIsNone(mla.resolve_wt_target(w, mla.WtNodeLocator("automation_id", "")))

    def test_missing_id_returns_none(self):
        w = _Window([_Element("Other")])
        self.assertIsNone(mla.resolve_wt_target(w, mla.WtNodeLocator("automation_id", "WT_Node")))

    def test_unknown_kind_rejected(self):
        with self.assertRaises(ValueError):
            mla.WtNodeLocator("color", "green")

    def test_bad_point_rejected(self):
        with self.assertRaises(ValueError):
            mla.WtNodeLocator("point", "1326,595")

    def test_bad_offset_rejected(self):
        with self.assertRaises(ValueError):
            mla.WtNodeLocator("automation_id", "WT_Node", offset="88,24")

    def test_bad_clicks_rejected(self):
        with self.assertRaises(ValueError):
            mla.WtNodeLocator("automation_id", "WT_Node", clicks=0)
        with self.assertRaises(ValueError):
            mla.WtNodeLocator("automation_id", "WT_Node", clicks=-1)
        with self.assertRaises(ValueError):
            mla.WtNodeLocator("automation_id", "WT_Node", clicks=False)

    def test_offset_applied_to_center(self):
        w = _Window([_Element("WT_Node", rect=WT_RECT)])
        locator = mla.WtNodeLocator("automation_id", "WT_Node", offset=(10, -5))
        # WT_RECT 中心为 (1230, 590)，偏移 (10, -5) -> (1240, 585)
        self.assertEqual(mla.resolve_wt_target(w, locator), (1240, 585))


class VisibilityAndOffscreenTests(unittest.TestCase):
    """卡片离屏与空矩形防护测试：杜绝静默盲点无效/离屏坐标。"""

    def test_offscreen_card_resolves_to_none_with_status_offscreen(self):
        w = _Window([_Element("WT_Node", rect=WT_RECT, is_offscreen=True)])
        locator = mla.WtNodeLocator("automation_id", "WT_Node")
        target, status = mla.resolve_wt_target_detail(w, locator)
        self.assertIsNone(target)
        self.assertEqual(status, "offscreen")
        self.assertIsNone(mla.resolve_wt_target(w, locator))

    def test_invisible_card_resolves_to_none_with_status_offscreen(self):
        w = _Window([_Element("WT_Node", rect=WT_RECT, visible=False)])
        locator = mla.WtNodeLocator("automation_id", "WT_Node")
        target, status = mla.resolve_wt_target_detail(w, locator)
        self.assertIsNone(target)
        self.assertEqual(status, "offscreen")

    def test_empty_rect_resolves_to_none_with_status_empty_rect(self):
        empty_rect = _Rect(100, 100, 100, 100)
        w = _Window([_Element("WT_Node", rect=empty_rect)])
        locator = mla.WtNodeLocator("automation_id", "WT_Node")
        target, status = mla.resolve_wt_target_detail(w, locator)
        self.assertIsNone(target)
        self.assertEqual(status, "empty_rect")
        self.assertIsNone(mla.resolve_wt_target(w, locator))

    def test_enter_dashboard_offscreen_card_returns_false_without_green(self):
        w = _Window([_Element("WT_Node", rect=WT_RECT, is_offscreen=True)])
        locator = mla.WtNodeLocator("automation_id", "WT_Node")
        with mock.patch.object(mla, "_click_and_wait_dashboard") as click:
            with mock.patch.object(mla, "_green_node_center") as green:
                ok = mla.enter_dashboard(_App(w), timeout=1, wt_locator=locator)
                self.assertFalse(ok)
                click.assert_not_called()
                green.assert_not_called()

    def test_enter_dashboard_empty_rect_returns_false_without_green(self):
        empty_rect = _Rect(200, 200, 200, 200)
        w = _Window([_Element("WT_Node", rect=empty_rect)])
        locator = mla.WtNodeLocator("automation_id", "WT_Node")
        with mock.patch.object(mla, "_click_and_wait_dashboard") as click:
            with mock.patch.object(mla, "_green_node_center") as green:
                ok = mla.enter_dashboard(_App(w), timeout=1, wt_locator=locator)
                self.assertFalse(ok)
                click.assert_not_called()
                green.assert_not_called()

    def test_configured_locator_click_failure_does_not_use_green(self):
        # 已经点过定位器后，页面可能已经变了；再做像素兜底会把页面带偏（实测点到 GeoData）。
        w = _Window([_Element("WT_Node", rect=WT_RECT)])
        locator = mla.WtNodeLocator("automation_id", "WT_Node")
        with mock.patch.object(mla, "_click_and_wait_dashboard", return_value=False) as click:
            with mock.patch.object(mla, "_green_node_center") as green:
                ok = mla.enter_dashboard(_App(w), timeout=1, wt_locator=locator)
                self.assertFalse(ok)
                click.assert_called_once()
                green.assert_not_called()

    def test_module_root_counts_as_entered_without_click(self):
        # WT 卡片打开的是模块，可能恢复上次页签；模块根可见即算已进入。
        w = _Window([_Element("MicroScaleMainView_View_Main", rect=WT_RECT)])
        with mock.patch.object(mla, "_click_and_wait_dashboard") as click:
            with mock.patch.object(mla, "_green_node_center") as green:
                self.assertTrue(mla.enter_dashboard(_App(w), timeout=1))
                click.assert_not_called()
                green.assert_not_called()


class ShippedLocatorTests(unittest.TestCase):
    """出厂配置必须钉在已观测的 WT 模块卡片锚点上。

    锚点证据：flow_packages/flow_definition_创建一个新建模.json step_1「点击-WT」
    （automationId=MainPage_Button_Microscale，uiPath=Window_Main > MUPHomePageMainView > OpenModule）。
    """

    def test_shipped_locator_pins_microscale_module_card(self):
        self.assertEqual(mla.WT_NODE_LOCATOR.kind, "automation_id")
        self.assertEqual(mla.WT_NODE_LOCATOR.value, "MainPage_Button_Microscale")
        self.assertEqual(mla.WT_NODE_LOCATOR.clicks, 1)

    def test_shipped_locator_resolves_card_center(self):
        # 实测包围盒 [l=1447,t=743,r=1867,b=1034]
        w = _Window([_Element("DashboardView_Button_Refresh"),
                     _Element("MainPage_Button_Microscale",
                              rect=_Rect(1447, 743, 1867, 1034))])
        self.assertEqual(mla.resolve_wt_target(w), (1657, 888))

    def test_shipped_locator_with_step1_offset_resolves_textblock_center(self):
        # 验证 step_1 证据记录中 offset=(88, 24) 精确对应 TextBlock 中心 (1745, 912)
        w = _Window([_Element("MainPage_Button_Microscale",
                              rect=_Rect(1447, 743, 1867, 1034))])
        step1_locator = mla.WtNodeLocator(
            kind="automation_id",
            value="MainPage_Button_Microscale",
            offset=(88, 24),
            clicks=2,
        )
        self.assertEqual(mla.resolve_wt_target(w, step1_locator), (1745, 912))


class ClickDispatchTests(unittest.TestCase):
    """单击与双击分发测试：钉住底层 mouse 调用行为与次数。"""

    def test_single_click_calls_mouse_click_once(self):
        mock_win = mock.Mock()
        mock_app = mock.Mock()
        mock_app.windows.return_value = [mock_win]
        with mock.patch.object(mla, "mouse") as mock_mouse:
            with mock.patch.object(mla, "_dashboard_ready", return_value=True):
                ok = mla._click_and_wait_dashboard(mock_app, (500, 300), timeout=0.1, clicks=1)
                self.assertTrue(ok)
                mock_mouse.click.assert_called_once_with(button="left", coords=(500, 300))
                mock_mouse.double_click.assert_not_called()

    def test_double_click_calls_mouse_double_click_once(self):
        mock_win = mock.Mock()
        mock_app = mock.Mock()
        mock_app.windows.return_value = [mock_win]
        with mock.patch.object(mla, "mouse") as mock_mouse:
            with mock.patch.object(mla, "_dashboard_ready", return_value=True):
                ok = mla._click_and_wait_dashboard(mock_app, (500, 300), timeout=0.1, clicks=2)
                self.assertTrue(ok)
                mock_mouse.double_click.assert_called_once_with(button="left", coords=(500, 300))
                mock_mouse.click.assert_not_called()

    def test_enter_dashboard_dispatches_double_click_when_configured(self):
        w = _Window([_Element("WT_Node", rect=WT_RECT)])
        locator = mla.WtNodeLocator("automation_id", "WT_Node", clicks=2)
        with mock.patch.object(mla, "_click_and_wait_dashboard", return_value=True) as click:
            self.assertTrue(mla.enter_dashboard(_App(w), timeout=1, wt_locator=locator))
            click.assert_called_once_with(mock.ANY, (1230, 590), 1, clicks=2)


class EnterDashboardWiringTests(unittest.TestCase):
    def test_already_on_dashboard_returns_true_without_click(self):
        w = _Window([_Element("DashboardView_Button_Refresh")])
        with mock.patch.object(mla, "_click_and_wait_dashboard") as click:
            self.assertTrue(mla.enter_dashboard(_App(w), timeout=1))
            click.assert_not_called()

    def test_placeholder_uses_green_fallback(self):
        w = _Window([])
        placeholder = mla.WtNodeLocator("automation_id", "")
        with mock.patch.object(mla, "WT_NODE_LOCATOR", placeholder):
            with mock.patch.object(mla, "_green_node_center", return_value=(11, 22)):
                with mock.patch.object(mla, "_click_and_wait_dashboard", return_value=True) as click:
                    self.assertTrue(mla.enter_dashboard(_App(w), timeout=1))
                    click.assert_called_once_with(mock.ANY, (11, 22), 1)

    def test_configured_locator_is_used_before_fallback(self):
        w = _Window([_Element("WT_Node", rect=WT_RECT)])
        locator = mla.WtNodeLocator("automation_id", "WT_Node")
        with mock.patch.object(mla, "_green_node_center") as green:
            with mock.patch.object(mla, "_click_and_wait_dashboard", return_value=True) as click:
                self.assertTrue(mla.enter_dashboard(_App(w), timeout=1, wt_locator=locator))
                click.assert_called_once_with(mock.ANY, (1230, 590), 1)
                green.assert_not_called()


def _fake_clock(step: float = 1.0):
    state = {"now": 0.0}

    def _now():
        state["now"] += step
        return state["now"]

    return _now


class MainWindowReadyTests(unittest.TestCase):
    """2026-11-14：登录成功只认主界面正证据（模块枢纽/主视图），不再用「登录页消失」。"""

    def test_module_hub_card_is_positive_evidence(self):
        self.assertTrue(mla._main_window_ready(
            _Window([_Element("MainPage_Button_Microscale")])))

    def test_main_view_is_positive_evidence(self):
        for aid in ("MainView_View_Main", "DashboardView_Button_Refresh",
                    "MicroScaleMainView_View_Main"):
            self.assertTrue(mla._main_window_ready(_Window([_Element(aid)])), aid)

    def test_login_page_controls_are_not_evidence(self):
        w = _Window([_Element(text="用户名"), _Element(text="密码"), _Element(text="登录")])
        self.assertFalse(mla._main_window_ready(w))

    def test_empty_tree_is_not_evidence(self):
        self.assertFalse(mla._main_window_ready(_Window([])))

    def test_invisible_anchor_is_not_evidence(self):
        self.assertFalse(mla._main_window_ready(
            _Window([_Element("MainPage_Button_Microscale", visible=False)])))


class LoginSuccessCriterionTests(unittest.TestCase):
    """切库工具的 logged_in 误报回归：登录页控件找不到 ≠ 已登录。"""

    def _login(self, window, timeout=5):
        app = _App(window)
        fake_app = mock.Mock()
        fake_app.connect.return_value = app
        with mock.patch.object(mla, "Application", return_value=fake_app), \
                mock.patch.object(mla, "_mup_pids", return_value=[1234]), \
                mock.patch.object(mla.time, "time", side_effect=_fake_clock()), \
                mock.patch.object(mla.time, "sleep", lambda _s: None):
            return mla.login(timeout=timeout, password="pw", dashboard=False)

    def test_no_false_positive_when_only_login_page_is_missing(self):
        # UIA 还没渲染出任何控件：旧实现会立刻 return True；现在必须等超时后 False。
        self.assertFalse(self._login(_Window([])))

    def test_success_requires_main_window(self):
        self.assertTrue(self._login(
            _Window([_Element("MainPage_Button_Microscale")])))


class ColdStartNotReadyRetryTests(unittest.TestCase):
    """2026-11-17 实测回归：登录页控件已在 UIA 树里但还没翻成可操作。

    ``type_keys`` 的 ``verify_actionable()`` 会抛 ``ElementNotVisible`` 等，
    它们是 ``RuntimeError`` 子类且 ``str()`` 为空——旧实现直接上抛，切库工具打印出
    ``[FAIL] 启动/登录失败: `` 后面一片空白，看起来像未知故障，实际登录是成功的。
    现在必须在 deadline 内重试；真超时则返回 False（fail-closed），不是崩出去。
    """

    LOGIN_PAGE = [_Element(text="用户名"), _Element(text="密码"), _Element(text="登录")]

    def _login(self, window, timeout=5):
        app = _App(window)
        fake_app = mock.Mock()
        fake_app.connect.return_value = app
        with mock.patch.object(mla, "Application", return_value=fake_app), \
                mock.patch.object(mla, "_mup_pids", return_value=[1234]), \
                mock.patch.object(mla, "mouse"), \
                mock.patch.object(mla.time, "time", side_effect=_fake_clock()), \
                mock.patch.object(mla.time, "sleep", lambda _s: None):
            return mla.login(timeout=timeout, password="pw", dashboard=False)

    def test_not_visible_is_retried_until_ready(self):
        # 第一轮 type_keys 抛 ElementNotVisible()，第二轮恢复正常 -> 登录应当成功。
        w = _TypeKeysRaises(
            self.LOGIN_PAGE + [_Element("MainPage_Button_Microscale")],
            mla.ElementNotVisible(), fail_times=1)
        self.assertTrue(self._login(w))
        self.assertGreater(w.type_keys_calls, 1)

    def test_not_enabled_is_retried_until_ready(self):
        w = _TypeKeysRaises(
            self.LOGIN_PAGE + [_Element("MainPage_Button_Microscale")],
            mla.ElementNotEnabled(), fail_times=1)
        self.assertTrue(self._login(w))

    def test_persistent_not_ready_fails_closed_after_deadline(self):
        # 一直不可操作：必须耗尽 deadline 后返回 False，而不是把空消息异常抛给调用方。
        w = _TypeKeysRaises(
            self.LOGIN_PAGE + [_Element("MainPage_Button_Microscale")],
            mla.ElementNotVisible())
        self.assertFalse(self._login(w, timeout=5))
        self.assertGreater(w.type_keys_calls, 1)

    def test_other_errors_are_not_swallowed(self):
        # 只吞「元素还没就绪」这三类；其它异常照常上抛，不掩盖真缺陷。
        w = _TypeKeysRaises(
            self.LOGIN_PAGE + [_Element("MainPage_Button_Microscale")],
            RuntimeError("boom"), fail_times=1)
        with self.assertRaises(RuntimeError):
            self._login(w)
        self.assertEqual(w.type_keys_calls, 1)


if __name__ == "__main__":
    unittest.main()

