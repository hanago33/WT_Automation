# -*- coding: utf-8 -*-
"""运行日志 / 运行报告 / 步骤耗时 三块面板的同步回归测试。

现场问题：流程未成功时（启动被拦、子进程崩溃未落盘报告、远程任务），
日志页显示本次失败，报告页却仍显示上一次成功结果、步骤看板停在“待启动”。
这些测试固定“三块面板共用同一运行会话”的语义。
"""

import unittest
from unittest.mock import MagicMock, patch

import WT_Launcher


class FakeVar:
    def __init__(self, value=""):
        self._value = value

    def get(self):
        return self._value

    def set(self, value):
        self._value = value


def _make_timeline():
    bar = object.__new__(WT_Launcher.StepTimelineBar)
    bar.theme = {}
    bar.steps = []
    bar.active_step_id = None
    bar.step_start_time = None
    bar._timer_id = None
    bar.run_state = "idle"
    bar.run_started_at = None
    bar.run_note = ""
    bar.run_exit_code = None
    bar.canvas = MagicMock()
    bar.canvas.winfo_width.return_value = 600
    bar.summary_var = FakeVar("")
    bar.timer_var = FakeVar("")
    bar.after = MagicMock(return_value="timer")
    bar.after_cancel = MagicMock()
    return bar


class TestStepTimelineRunState(unittest.TestCase):
    def test_begin_run_without_steps_enters_running_state(self):
        bar = _make_timeline()
        bar.begin_run()
        self.assertEqual(bar.run_state, "running")
        self.assertIn("执行中", bar.summary_var.get())

    def test_begin_run_then_set_steps_reports_waiting_first_step(self):
        bar = _make_timeline()
        bar.begin_run()
        bar.set_steps([{"id": "step_01", "name": "第1步"}])
        self.assertIn("已启动", bar.summary_var.get())
        self.assertIn("等待第一步", bar.summary_var.get())

    def test_abort_run_is_explicit(self):
        bar = _make_timeline()
        bar.abort_run("流程链路配置有误")
        self.assertEqual(bar.run_state, "aborted")
        self.assertIn("未启动", bar.summary_var.get())
        self.assertIn("流程链路配置有误", bar.summary_var.get())

    def test_finish_without_any_step_reports_failure(self):
        bar = _make_timeline()
        bar.begin_run()
        bar.finish_all(return_code=2)
        self.assertIn("运行失败", bar.summary_var.get())
        self.assertIn("2", bar.summary_var.get())

    def test_remote_run_clears_previous_local_steps(self):
        bar = _make_timeline()
        bar.set_steps([{"id": "step_01", "name": "第1步"}])
        bar.begin_remote(3)
        self.assertEqual(bar.steps, [])
        self.assertIn("远程任务执行中", bar.summary_var.get())
        self.assertIn("3", bar.summary_var.get())

        bar.finish_remote(2, 1)
        self.assertEqual(bar.run_state, "remote_finished")
        self.assertIn("成功 2 / 失败 1", bar.summary_var.get())


class TestReportFreshness(unittest.TestCase):
    def _app(self, report_mtime):
        app = object.__new__(WT_Launcher.LauncherApp)
        app._run_session = {"report_mtime": report_mtime}
        return app

    def test_fresh_when_report_rewritten(self):
        app = self._app(100.0)
        with patch("WT_Launcher.os.path.getmtime", return_value=100.5):
            self.assertTrue(app._session_report_is_fresh())

    def test_stale_when_report_untouched(self):
        app = self._app(100.0)
        with patch("WT_Launcher.os.path.getmtime", return_value=100.0):
            self.assertFalse(app._session_report_is_fresh())

    def test_stale_when_report_missing(self):
        app = self._app(100.0)
        with patch("WT_Launcher.os.path.getmtime", side_effect=OSError("missing")):
            self.assertFalse(app._session_report_is_fresh())


class TestRunReportViewStale(unittest.TestCase):
    REPORT = {
        "runId": "wt_run_x",
        "status": "success",
        "startedAt": "2026-10-30T21:19:00",
        "endedAt": "2026-10-30T21:20:00",
        "summary": {"requestedCount": 2, "executedCount": 2, "successCount": 2,
                    "failedCount": 0, "skippedCount": 0, "totalElapsedSeconds": 12.0},
        "stepResults": [
            {"stepId": "step_01", "stepName": "第1步", "status": "success", "elapsedSeconds": 6.0},
            {"stepId": "step_02", "stepName": "第2步", "status": "success", "elapsedSeconds": 6.0},
        ],
    }

    def _app(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.current_run_report = None
        app.run_report_step_items = []
        app.run_report_tree = MagicMock()
        app.run_report_tree.get_children.return_value = ()
        app.run_report_summary_var = FakeVar("")
        app.run_report_meta_var = FakeVar("")
        app.run_report_note_var = FakeVar("")
        app.run_report_note_lbl = MagicMock()
        app.run_report_note_lbl.winfo_manager.return_value = ""
        app.run_report_summary_frame = MagicMock()
        app.run_report_steps_frame = MagicMock()
        app._set_run_report_detail_text = MagicMock()
        app._on_run_report_step_select = MagicMock()
        app._load_last_run_report = MagicMock(return_value=(dict(self.REPORT), None))
        return app

    def test_stale_report_is_labelled_as_previous_run(self):
        app = self._app()
        app._refresh_run_report_view(report_is_fresh=False, return_code=7)
        self.assertIn("本次未生成运行报告", app.run_report_summary_var.get())
        self.assertIn("7", app.run_report_summary_var.get())
        self.assertIn("上一次运行", app.run_report_meta_var.get())
        self.assertIn("上一次运行", app.run_report_steps_frame.config.call_args.kwargs["text"])

    def test_abort_note_is_used_when_preflight_blocked(self):
        app = self._app()
        app._refresh_run_report_view(
            report_is_fresh=False, note="本次未启动：流程链路配置有误（2 项）"
        )
        self.assertIn("本次未启动", app.run_report_summary_var.get())
        self.assertIn("流程链路配置有误", app.run_report_summary_var.get())

    def test_fresh_report_restores_normal_view(self):
        app = self._app()
        app._refresh_run_report_view(report_is_fresh=True)
        self.assertIn("运行状态：success", app.run_report_summary_var.get())
        self.assertIn("开始：2026-10-30T21:19:00", app.run_report_meta_var.get())
        self.assertEqual(app.run_report_steps_frame.config.call_args.kwargs["text"], "  步骤结果  ")


class TestSessionHooks(unittest.TestCase):
    def _app(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.step_timeline = MagicMock()
        app.run_report_note_var = FakeVar("")
        app.run_report_note_lbl = MagicMock()
        app.run_report_note_lbl.winfo_manager.return_value = ""
        app.run_report_summary_frame = MagicMock()
        app._refresh_run_report_view = MagicMock()
        return app

    def test_abort_session_drives_timeline_and_report(self):
        app = self._app()
        app._abort_run_session("流程链路配置有误")
        app.step_timeline.abort_run.assert_called_once_with("流程链路配置有误")
        self.assertEqual(app._run_session["state"], "aborted")
        self.assertFalse(app._refresh_run_report_view.call_args.kwargs["report_is_fresh"])

    def test_remote_state_marks_timeline_and_note(self):
        app = self._app()
        app._mark_remote_run_state("running", 3)
        app.step_timeline.begin_remote.assert_called_once_with(3)
        self.assertIn("远程任务", app.run_report_note_var.get())

        app._mark_remote_run_state("finished", 3, 2, 1, "成功 2 / 失败 1")
        app.step_timeline.finish_remote.assert_called_once_with(2, 1, "成功 2 / 失败 1")
        self.assertIn("成功 2 / 失败 1", app.run_report_note_var.get())


if __name__ == "__main__":
    unittest.main()
