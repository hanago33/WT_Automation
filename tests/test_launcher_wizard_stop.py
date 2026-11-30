# encoding: utf-8
"""全链向导「停止构建」两阶段停止契约测试（headless Tk）。

用户已拍板的两阶段语义：
  1. 准备阶段（库检查 / 建库）：点停止不弹确认，立即置取消信号；BACKUP/RESTORE
     是单条同步 SQL，取消在语句结束后生效——UI 必须如实这样说。
  2. 进链之后：点停止先弹风险确认，确认后在下一个步边界停止；正在执行的写者
     调用不可打断。
  3. 取消 ≠ 失败：结果卡走 warning 语义，不弹 showerror，只 showinfo 告知已停止。

共享 root 由 tests/_tk_support 提供：本文件只回收自己的容器，绝不销毁共享根
（仓库有守卫测试会扫描该字面量，回收一律走 getattr(w, "destroy") 形式）。
"""
import os
import sys
import threading
import unittest
from unittest.mock import MagicMock, patch

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import tkinter as tk

import wt_theme
import WT_Launcher

_LOCKED_BUTTONS = (
    "btn_wizard_profile", "btn_wizard_preview", "btn_wizard_reparse",
    "btn_wizard_clear", "btn_wizard_check_db", "btn_wizard_refresh_db",
    "btn_wizard_pick_vault",
)


class WizardStopHarness(unittest.TestCase):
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
        self.app._excel_chain_start = MagicMock(return_value=True)
        self.app._wizard_refresh_db_list_async = MagicMock()
        self.container = tk.Frame(self.root)
        self.container.pack()
        self._db_list_patch = patch.object(
            WT_Launcher.LauncherApp, "_copy_db_list", return_value=[])
        self._db_list_patch.start()
        self.addCleanup(self._db_list_patch.stop)
        self.app._build_wizard_panel(self.container)

    def tearDown(self):
        container = getattr(self, "container", None)
        if container is not None:
            try:
                getattr(container, "destroy")()
            except Exception:  # noqa: BLE001
                pass

    def _dlg_kinds(self):
        return [call[0][0] for call in self.app._datalayer_dlg.call_args_list]


class TestStopButtonLock(WizardStopHarness):
    def test_idle_disabled_busy_normal_locks_inputs(self):
        self.assertEqual(str(self.app.btn_wizard_stop.cget("state")), "disabled")
        self.app._wizard_set_busy(True)
        self.assertEqual(str(self.app.btn_wizard_stop.cget("state")), "normal")
        for name in _LOCKED_BUTTONS:
            widget = getattr(self.app, name)
            self.assertEqual(str(widget.cget("state")), "disabled", name)
        self.assertEqual(str(self.app.wizard_db_combo.cget("state")), "disabled")
        self.assertEqual(str(self.app.wizard_vault_combo.cget("state")), "disabled")
        self.assertEqual(str(self.app.wizard_prod_check.cget("state")), "disabled")
        # 复位：停止按钮回 DISABLED，步骤 1/2 控件恢复可用
        self.app._wizard_set_busy(False)
        self.assertEqual(str(self.app.btn_wizard_stop.cget("state")), "disabled")
        for name in _LOCKED_BUTTONS:
            widget = getattr(self.app, name)
            self.assertEqual(str(widget.cget("state")), "normal", name)
        self.assertEqual(str(self.app.wizard_db_combo.cget("state")), "normal")
        self.assertEqual(str(self.app.wizard_vault_combo.cget("state")), "normal")
        self.assertEqual(str(self.app.wizard_prod_check.cget("state")), "normal")


class TestStopDuringPreparing(WizardStopHarness):
    def test_no_confirm_and_status_is_honest(self):
        self.app._wizard_running = True
        self.app._wizard_preparing = True
        self.app._excel_chain_running = False
        self.app._wizard_cancel_event = threading.Event()
        self.app._wizard_stop_clicked()
        self.app._datalayer_dlg.assert_not_called()
        self.assertTrue(self.app._wizard_cancel_event.is_set())
        status = self.app.wizard_run_status_var.get()
        self.assertIn("正在停止", status)
        self.assertIn("建库语句完成后停止", status)
        self.assertIn("正在停止", self.app.btn_wizard_stop.cget("text"))
        self.assertEqual(str(self.app.btn_wizard_stop.cget("state")), "disabled")

    def test_creates_event_if_missing(self):
        self.app._wizard_running = True
        self.app._wizard_preparing = True
        self.app._excel_chain_running = False
        self.app._wizard_cancel_event = None
        self.app._wizard_stop_clicked()
        self.assertIsNotNone(self.app._wizard_cancel_event)
        self.assertTrue(self.app._wizard_cancel_event.is_set())


class TestStopDuringChain(WizardStopHarness):
    def _chain_state(self):
        self.app._wizard_running = True
        self.app._wizard_preparing = False
        self.app._excel_chain_running = True
        self.app._wizard_cancel_event = threading.Event()

    def test_confirm_declined_leaves_event_unset(self):
        self._chain_state()
        self.app._datalayer_dlg.return_value = False
        self.app._wizard_stop_clicked()
        self.app._datalayer_dlg.assert_called_once()
        args = self.app._datalayer_dlg.call_args[0]
        self.assertEqual(args[0], "askyesno")
        self.assertEqual(args[1], "停止全链构建")
        message = args[2]
        for phrase in ("当前步骤会跑完", "下一步开始前停止", "自动撤销",
                       "已派发计算作业", "链级自动回滚不会执行", "集群"):
            self.assertIn(phrase, message)
        self.assertFalse(self.app._wizard_cancel_event.is_set())
        self.assertEqual(self.app.wizard_run_status_var.get(), "等待开始。",
                         "取消确认后什么都不改")

    def test_confirm_accepted_sets_event(self):
        self._chain_state()
        self.app._datalayer_dlg.return_value = True
        self.app._wizard_stop_clicked()
        self.assertTrue(self.app._wizard_cancel_event.is_set())
        status = self.app.wizard_run_status_var.get()
        self.assertIn("正在停止", status)
        self.assertIn("下一步边界停止", status)


class TestCancelBranches(WizardStopHarness):
    def test_after_health_cancel_does_not_launch(self):
        self.app._wizard_cancel_event = threading.Event()
        self.app._wizard_cancel_event.set()
        self.app._wizard_set_busy = MagicMock()
        self.app._wizard_apply_db_health = MagicMock()
        self.app._wizard_launch_chain = MagicMock()
        self.app._wizard_create_then_start = MagicMock()
        self.app._wizard_after_health("MUPLocalDb_x_verify", {"state": "ready"})
        self.app._wizard_launch_chain.assert_not_called()
        self.app._wizard_create_then_start.assert_not_called()
        self.assertEqual(self._dlg_kinds(), [])
        self.app._wizard_set_busy.assert_called_once_with(False)
        self.assertIn("已停止", self.app.wizard_run_status_var.get())

    def test_after_create_cancel_does_not_launch_or_showerror(self):
        self.app._wizard_cancel_event = threading.Event()
        self.app._wizard_cancel_event.set()
        self.app._wizard_set_busy = MagicMock()
        self.app._wizard_launch_chain = MagicMock()
        self.app._wizard_after_create(
            "MUPLocalDb_x_verify", False,
            "已取消：用户停止建库（未执行 RESTORE，副本库未创建）")
        self.app._wizard_launch_chain.assert_not_called()
        self.assertNotIn("showerror", self._dlg_kinds())
        self.app._wizard_set_busy.assert_called_once_with(False)
        self.assertIn("已停止", self.app.wizard_run_status_var.get())

    def test_on_finish_cancelled_uses_warning_semantics(self):
        self.app._excel_chain_last_report = None
        self.app._wizard_reset_stages = MagicMock()
        self.app._wizard_update_compute_card = MagicMock()
        self.app._wizard_plain_summary = MagicMock(return_value="不应走到这里")
        report = {
            "mode": "apply",
            "cancelled": True,
            "stopped": "用户停止：在第 3 步（cfd）开始前停止；后续步骤未执行",
            "steps": [],
            "warnings": [],
            "compute": {"dispatched": False},
            "rollback_summary": {"ok": True, "segments": []},
        }
        self.app._wizard_on_finish("全链构建", 4, report)
        self.app._wizard_plain_summary.assert_not_called()
        self.assertEqual(self.app.wizard_run_status_var.get(), "构建已停止。")
        self.assertEqual(self.app.wizard_result_frame.cget("bg"),
                         self.app.theme["warning_soft"])
        self.assertEqual(self.app.wizard_result_label.cget("bg"),
                         self.app.theme["warning_soft"])
        self.assertEqual(self.app.btn_wizard_resume.winfo_manager(), "pack")
        self.assertEqual(self.app.btn_wizard_goto_fix.winfo_manager(), "pack")
        self.assertFalse(self.app.wizard_fail_reason_card.winfo_manager())
        text = self.app.wizard_result_var.get()
        self.assertIn("已停止：用户停止", text)
        self.assertIn("停止前没有写库", text)
        self.assertNotIn("showerror", self._dlg_kinds())
        self.assertEqual(self._dlg_kinds(), ["showinfo"])

    def test_on_finish_cancelled_reports_dispatched_redline(self):
        self.app._excel_chain_last_report = None
        self.app._wizard_reset_stages = MagicMock()
        self.app._wizard_update_compute_card = MagicMock()
        report = {
            "mode": "apply",
            "cancelled": True,
            "stopped": "用户停止：发送/等待计算阶段被终止",
            "steps": [],
            "warnings": ["[回滚] 已向集群派发计算任务：本次不做链级自动回滚"],
            "compute": {"dispatched": True},
        }
        self.app._wizard_on_finish("全链构建", 4, report)
        text = self.app.wizard_result_var.get()
        self.assertIn("已派发计算作业", text)
        self.assertIn("链级自动回滚未执行", text)
        self.assertNotIn("showerror", self._dlg_kinds())


if __name__ == "__main__":
    unittest.main()
