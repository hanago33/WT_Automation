# -*- coding: utf-8 -*-
"""分步执行卡内结果区（P1-6）与站点/工况候选降级（P1-9）的语义测试。"""
import unittest
from unittest import mock
from unittest.mock import MagicMock, patch

import tkinter as tk

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import wt_theme
import WT_Launcher
import mup_weather_import as mw


class _Result:
    def __init__(self, ok=True, message="OK", data=None):
        self.ok = ok
        self.message = message
        self.issues = []
        self.data = data or {}

    def exit_code(self):
        return 0 if self.ok else 1


class DatalayerResultAreaTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def _make_app(self, with_widgets=True):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.theme = wt_theme.get_palette()
        app._append_log = MagicMock()
        app._set_datalayer_status = MagicMock()
        app._datalayer_dlg = MagicMock()
        app._datalayer_result_text = MagicMock(return_value="payload")
        app._datalayer_plain_summary = MagicMock(return_value="")
        app._simple_section_widgets = {}
        if with_widgets:
            app._simple_section_widgets["element"] = self._widgets()
        return app

    def _widgets(self):
        tk = self.tk
        card = tk.Frame(self.root)
        frame = tk.Frame(card)
        toggle = tk.Button(frame, text="▸ 单步修复")
        result = tk.Frame(frame)
        box = tk.Text(result, height=6)
        return {
            "datalayer_frame": frame,
            "datalayer_toggle": toggle,
            "datalayer_visible": False,
            "datalayer_result": result,
            "datalayer_result_text": box,
            "datalayer_result_shown": False,
        }

    def test_show_result_writes_text_and_expands(self):
        app = self._make_app()
        text = app._datalayer_show_result("element", "元素写入完成")
        self.assertTrue(text)
        widgets = app._simple_section_widgets["element"]
        self.assertTrue(widgets["datalayer_visible"])
        self.assertTrue(widgets["datalayer_result_shown"])
        box = widgets["datalayer_result_text"]
        self.assertEqual(box.get("1.0", "end-1c"), "元素写入完成")
        self.assertEqual(str(box.cget("state")), "disabled")

    def test_success_updates_area_without_popup(self):
        app = self._make_app()
        app._datalayer_finish("_element_import_running", "元素写入",
                              _Result(ok=True), None)
        app._datalayer_dlg.assert_not_called()
        box = app._simple_section_widgets["element"]["datalayer_result_text"]
        self.assertIn("元素写入完成", box.get("1.0", "end-1c"))

    def test_rollback_failure_still_pops(self):
        app = self._make_app()
        res = _Result(ok=True, data={"rollback": {"executed": True, "ok": False}})
        app._datalayer_finish("_element_import_running", "元素写入", res, None)
        app._datalayer_dlg.assert_called_once()
        self.assertEqual(app._datalayer_dlg.call_args[0][0], "showinfo")

    def test_failure_writes_area_and_pops_error(self):
        app = self._make_app()
        app._datalayer_finish("_element_import_running", "元素写入",
                              _Result(ok=False), None)
        app._datalayer_dlg.assert_called_once()
        self.assertEqual(app._datalayer_dlg.call_args[0][0], "showerror")
        box = app._simple_section_widgets["element"]["datalayer_result_text"]
        self.assertIn("元素写入失败", box.get("1.0", "end-1c"))

    def test_no_result_widgets_falls_back_to_popup(self):
        app = self._make_app(with_widgets=False)
        app._datalayer_finish("_element_import_running", "元素写入",
                              _Result(ok=True), None)
        app._datalayer_dlg.assert_called_once()
        self.assertEqual(app._datalayer_dlg.call_args[0][0], "showinfo")

    def test_crash_writes_area_and_pops(self):
        app = self._make_app()
        app._datalayer_finish("_element_import_running", "元素写入", None, "boom")
        app._datalayer_dlg.assert_called_once()
        self.assertEqual(app._datalayer_dlg.call_args[0][0], "showerror")
        box = app._simple_section_widgets["element"]["datalayer_result_text"]
        self.assertIn("boom", box.get("1.0", "end-1c"))


class SiteCaseCandidateTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def _make_app(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.theme = wt_theme.get_palette()
        app._append_log = MagicMock()
        return app

    def test_site_names_query_and_dedup(self):
        app = self._make_app()
        with patch.object(WT_Launcher.mup_sql, "run_sql",
                          return_value=(True, "DEMO\nA站\nA站\nNULL", "")) as run:
            names = app._datalayer_site_names("MUPLocalDb_x_verify")
        self.assertEqual(names, ["DEMO", "A站"])
        self.assertIn("dbo.Sites", run.call_args[0][1])
        self.assertEqual(run.call_args[0][0], "MUPLocalDb_x_verify")

    def test_site_query_failure_degrades_to_empty(self):
        app = self._make_app()
        with patch.object(WT_Launcher.mup_sql, "run_sql",
                          return_value=(False, "", "login failed")):
            names = app._datalayer_site_names("MUPLocalDb_x_verify")
        self.assertEqual(names, [])
        self.assertTrue(app._append_log.called)
        self.assertIn("warning", app._append_log.call_args[1]["tag"])

    def test_case_names_scope_to_site(self):
        app = self._make_app()
        with patch.object(WT_Launcher.mup_sql, "run_sql",
                          return_value=(True, "caseA\ncaseB", "")) as run:
            names = app._datalayer_case_names("db", "A'站")
        self.assertEqual(names, ["caseA", "caseB"])
        sql = run.call_args[0][1]
        self.assertIn("dbo.Cases", sql)
        self.assertIn("dbo.Sites", sql)
        self.assertIn(mw._sql_text("A'站"), sql)
        self.assertNotIn("N'A''站'", sql)

    def test_ask_site_headless_keeps_prompt_and_default(self):
        app = self._make_app()
        app.root = MagicMock()  # 无头：不得走自绘模态
        with patch.object(WT_Launcher.simpledialog, "askstring",
                          return_value="") as ask:
            value = app._datalayer_ask_site("元素数据层写入", r"E:\proj\DEMO")
        self.assertEqual(value, "DEMO")
        self.assertIn("站点名", ask.call_args[0][1])
        self.assertEqual(ask.call_args[1]["initialvalue"], "DEMO")

    def test_site_candidates_feed_modal_only_when_ready(self):
        app = self._make_app()
        app._datalayer_modal_ready = lambda: True
        app._datalayer_site_names = MagicMock(return_value=["DEMO", "A站"])
        app._datalayer_ask_editable = MagicMock(return_value="A站")
        value = app._datalayer_ask_site("元素数据层写入", r"E:\proj\DEMO", db="db")
        self.assertEqual(value, "A站")
        self.assertEqual(app._datalayer_ask_editable.call_args[0][2], ["DEMO", "A站"])

    def test_site_query_skipped_without_modal(self):
        app = self._make_app()
        app._datalayer_modal_ready = lambda: False
        app._datalayer_site_names = MagicMock()
        app._datalayer_ask_editable = MagicMock(return_value="DEMO")
        app._datalayer_ask_site("元素数据层写入", r"E:\proj\DEMO", db="db")
        app._datalayer_site_names.assert_not_called()

    def test_ask_case_uses_candidates_when_modal(self):
        app = self._make_app()
        app._datalayer_modal_ready = lambda: True
        app._datalayer_case_names = MagicMock(return_value=["CaseA"])
        app._datalayer_ask_editable = MagicMock(return_value="CaseA")
        value = app._datalayer_ask_case("CFD数据层写入", "db", "DEMO")
        self.assertEqual(value, "CaseA")
        self.assertEqual(app._datalayer_ask_editable.call_args[0][2], ["CaseA"])

    def test_ask_case_headless_returns_none_on_cancel(self):
        app = self._make_app()
        app.root = MagicMock()
        app._datalayer_case_names = MagicMock(return_value=[])
        with patch.object(WT_Launcher.simpledialog, "askstring", return_value=None):
            value = app._datalayer_ask_case(
                "CFD数据层写入", "db", "DEMO", prompt="工况名：")
        self.assertIsNone(value)

    def test_ask_case_headless_returns_typed_value(self):
        app = self._make_app()
        app.root = MagicMock()
        app._datalayer_case_names = MagicMock(return_value=[])
        with patch.object(WT_Launcher.simpledialog, "askstring", return_value=" CaseA "):
            value = app._datalayer_ask_case("CFD数据层写入", "db", "DEMO")
        self.assertEqual(value, "CaseA")


class SynthesisChoiceTests(unittest.TestCase):

    def _make_app(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = MagicMock()
        return app

    def test_empty_candidates_keeps_askinteger(self):
        app = self._make_app()
        with patch.object(WT_Launcher.simpledialog, "askinteger",
                          return_value=2) as ask:
            value = app._datalayer_ask_synthesis_number([])
        self.assertEqual(value, 2)
        self.assertIn("综合号", ask.call_args[0][1])

    def test_candidates_use_single_select(self):
        app = self._make_app()
        app._datalayer_modal_ready = lambda: True
        app._datalayer_ask_select = MagicMock(return_value="3")
        rows = [{"n": 2, "date": "2026-11-30 10:00", "hour": "10", "error": ""},
                {"n": 3, "date": "2026-12-01 09:00", "hour": "9", "error": ""}]
        value = app._datalayer_ask_synthesis_number([2, 3, 2], rows)
        self.assertEqual(value, 3)
        choices = app._datalayer_ask_select.call_args[0][2]
        self.assertEqual([value for value, _text in choices], ["2", "3"])
        self.assertEqual(app._datalayer_ask_select.call_args[1]["initial"], "2")

    def test_cancel_returns_none(self):
        app = self._make_app()
        app._datalayer_modal_ready = lambda: True
        app._datalayer_ask_select = MagicMock(return_value=None)
        self.assertIsNone(app._datalayer_ask_synthesis_number([4]))