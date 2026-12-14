# -*- coding: utf-8 -*-
"""开始建站向导（2026-11-23 改版）的纯逻辑与面板单测。

覆盖：
  1. 向导 14 个进度行都存在，进度条上限与行数一致；
  2. 目标库默认名 = 连接配置的主库（读不到时退回写者默认库名），不再按项目派生副本库；
  3. 库状态判定：非法 / 未知 / 不存在 / 空壳 / 可用；
  4. [STEP] 日志驱动进度行，不依赖主窗口；
  5. 成功/失败的人话总结包含站点名、失败原因、回滚结论；
  6. 单步数据层“人话摘要”只认稳定键，data 为空时不多说。
"""
import os
import json
import shutil
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import tkinter as tk
from tkinter import ttk

import wt_theme
import wt_wizard_defaults as wwd
import WT_Launcher


class _DummyResult:
    def __init__(self, ok=True, data=None):
        self.ok = ok
        self.message = "OK" if ok else "FAIL"
        self.issues = []
        self.data = data or {}

    def exit_code(self):
        return 0 if self.ok else 1


class WizardPanelHarness(unittest.TestCase):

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
        self.container = tk.Frame(self.root)
        self.container.pack()
        self._db_list_patch = patch.object(
            WT_Launcher.LauncherApp, "_copy_db_list", return_value=[])
        self._db_list_patch.start()
        self.addCleanup(self._db_list_patch.stop)
        self.app._build_wizard_panel(self.container)
        # 预览对话框是共享根下的 Toplevel：断言失败时后面的内联销毁不会执行，
        # 残留窗口会把后续用例的 _preview_buttons() 混入旧按钮（级联失败）。
        self.addCleanup(self._destroy_preview_toplevels)

    def _destroy_preview_toplevels(self):
        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                dialog.grab_release()
            except Exception:  # noqa: BLE001
                pass
            try:
                getattr(dialog, "destroy")()
            except Exception:  # noqa: BLE001
                pass

    def tearDown(self):
        # 共享根窗口不能销毁；只回收本用例自己的容器（守卫测试禁止该字面量）
        container = getattr(self, "container", None)
        if container is not None:
            try:
                getattr(container, "destroy")()
            except Exception:
                pass

    def test_project_folder_button_reflects_selection_and_parse(self):
        """2026-12-07：选中后按钮文字/颜色要变；解析失败给橙色警示。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        self.app.project_work_dir = tmp
        self.app.parsed_project_info = {"turbines": [{"name": "T1"}, {"name": "T2"}]}
        self.app.project_mast_ids = ["M1"]
        self.app._update_project_folder_buttons()
        text = str(self.app.btn_wizard_workdir.cget("text"))
        self.assertIn("已选择", text)
        self.assertEqual(str(self.app.btn_wizard_workdir.cget("bg")),
                         self.app.theme.get("success", "#059669"))
        # 选中但解析失败 → 警示色，不能冒充“已选择”
        self.app.parsed_project_info = None
        self.app.parsed_diag = {"error": "没有可解析的材料"}
        self.app._update_project_folder_buttons()
        self.assertIn("解析失败", str(self.app.btn_wizard_workdir.cget("text")))
        self.assertEqual(str(self.app.btn_wizard_workdir.cget("bg")),
                         self.app.theme.get("warning", "#d97706"))
        # 清除后恢复原按钮
        self.app.project_work_dir = ""
        self.app.parsed_diag = None
        self.app._update_project_folder_buttons()
        self.assertIn("选择项目文件夹", str(self.app.btn_wizard_workdir.cget("text")))

    def test_reparse_project_updates_status_feedback(self):
        """重新解析成功后在状态栏反馈解析到的塔/机位数。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._apply_project_selection = MagicMock()
        self.app.parsed_project_info = {"turbines": [{"name": "T1"}]}
        self.app.project_mast_ids = ["M1", "M2"]
        self.app._wizard_reparse_project()
        status = self.app.wizard_run_status_var.get()
        self.assertIn("已重新读取解析", status)
        self.assertIn("2 个", status)
        self.assertIn("1 个", status)

    def test_all_stages_present(self):
        self.assertEqual(len(self.app._wizard_stage_widgets),
                         len(WT_Launcher.LauncherApp.WIZARD_STAGES))
        self.assertEqual(len(self.app._wizard_stage_widgets), 14)
        self.assertEqual(int(float(self.app.wizard_progress.cget("maximum"))), 14)
        for key, _label in WT_Launcher.LauncherApp.WIZARD_STAGES:
            self.assertIn(key, self.app._wizard_stage_widgets)
        # 键必须与链的真实工作表顺序一致，否则进度行永远等不到报告
        import mup_excel_build
        self.assertEqual(
            [key for key, _label in WT_Launcher.LauncherApp.WIZARD_STAGES],
            list(mup_excel_build.SHEET_ORDER))

    def test_default_db_is_connection_profile_main(self):
        """默认目标库 = 连接配置的主库；无配置时回落到字面量 MUPDB。"""
        with patch.object(WT_Launcher.LauncherApp, "_wizard_active_profile",
                          return_value={"db": {"database": "MAIN_DB"}}):
            self.assertEqual(
                WT_Launcher.LauncherApp._wizard_default_db(r"D:\项目\DEMO"), "MAIN_DB")
            self.assertEqual(WT_Launcher.LauncherApp._wizard_default_db(), "MAIN_DB")
        with patch.object(WT_Launcher.LauncherApp, "_wizard_active_profile",
                          return_value=None):
            default_db = WT_Launcher.LauncherApp._wizard_default_db(r"D:\项目\DEMO")
            self.assertEqual(default_db, "MUPDB")
        # 默认值不再随项目文件夹派生副本库后缀
        self.assertFalse(default_db.lower().endswith(WT_Launcher.LauncherApp.COPY_DB_SUFFIXES))

    def test_db_health_states(self):
        app = self.app
        self.assertEqual(app._wizard_db_health("MUPLocalDb")["state"], "invalid")
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=None):
            self.assertEqual(app._wizard_db_health("MUPLocalDb_x_verify")["state"], "unknown")
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=False):
            self.assertEqual(app._wizard_db_health("MUPLocalDb_x_verify")["state"], "missing")
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=True), \
                patch.object(WT_Launcher.LauncherApp, "_copy_db_identity_count", return_value=0):
            health = app._wizard_db_health("MUPLocalDb_x_verify")
            self.assertEqual(health["state"], "empty")
            self.assertIn("空结构库", health["message"])
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=True), \
                patch.object(WT_Launcher.LauncherApp, "_copy_db_identity_count", return_value=2):
            health = app._wizard_db_health("MUPLocalDb_x_verify")
            self.assertEqual(health["state"], "usable")
            self.assertIn("可用", health["message"])

    def test_step_log_drives_progress(self):
        self.app.wizard_dry_run_var.set(False)
        self.app._wizard_on_log("[STEP] site       rows=2   ok", "info")
        site_status = self.app._wizard_stage_widgets["site"]["status"].cget("text")
        self.assertIn("完成", site_status)
        self.assertIn("2", site_status)
        self.assertEqual(int(float(self.app.wizard_progress.cget("value"))), 1)
        self.app._wizard_on_log("[STEP] cfd        rows=0   failed", "info")
        self.assertEqual(self.app._wizard_stage_widgets["cfd"]["status"].cget("text"), "失败")

    def test_step_start_does_not_count_but_switches_to_determinate(self):
        # 链里「某一步刚开始跑」时，进度条必须切回确定态并停在已完成步数上，
        # 否则整条链跑完之前进度条一直空转（W18-2 的原始现象）。
        self.app._wizard_done_steps = 2
        self.app._wizard_set_progress_indeterminate(True)
        self.app._wizard_on_log("[STEP-START] mapping order=9 total=14", "info")
        self.assertEqual(self.app._wizard_done_steps, 2)
        self.assertFalse(self.app._wizard_progress_indeterminate)
        self.assertEqual(int(float(self.app.wizard_progress.cget("value"))), 2)
        self.assertEqual(
            str(self.app.wizard_progress.cget("mode")), "determinate")
        status = self.app.wizard_run_status_var.get()
        self.assertIn("第 9/14 步", status)
        self.assertIn("绘图 / 计算域", status)
        self.assertIn("已完成 2 步", status)

    def test_step_start_unknown_sheet_falls_back_to_key(self):
        self.app._wizard_on_log("[STEP-START] unknown-sheet order=1 total=14", "info")
        self.assertIn("unknown-sheet", self.app.wizard_run_status_var.get())

    def test_book_generated_status_uses_actual_write_target(self):
        # 2026-11-26 用户反馈：选了主库运行，状态栏仍显示「正在写入副本库…」。
        # 写库口径必须跟本次启动捕获的授权一致，不能写死副本库。
        app = self.app
        app._wizard_last_apply = True
        app._wizard_last_allow_prod = True
        app._wizard_on_log("[OK] 工作簿已生成：x.xlsx（14 个环节）", "info")
        status = app.wizard_run_status_var.get()
        self.assertIn("主库", status)
        self.assertNotIn("副本库", status)

        app._wizard_last_allow_prod = False
        app._wizard_on_log("[OK] 工作簿已生成：x.xlsx（14 个环节）", "info")
        status = app.wizard_run_status_var.get()
        self.assertIn("副本库", status)
        self.assertNotIn("主库", status)

        app._wizard_last_apply = False
        app._wizard_on_log("[OK] 工作簿已生成：x.xlsx（14 个环节）", "info")
        self.assertIn("试运行", app.wizard_run_status_var.get())

    def test_step_start_then_step_advances_during_chain(self):
        # 逐事件回调下进度应当在链执行过程中推进：start 不计数，终态计 1 步。
        self.app._wizard_on_log("[STEP-START] project order=1 total=14", "info")
        self.assertEqual(int(float(self.app.wizard_progress.cget("value"))), 0)
        self.app._wizard_on_log("[STEP] project    rows=1   ok", "info")
        self.assertEqual(self.app._wizard_done_steps, 1)
        self.assertEqual(int(float(self.app.wizard_progress.cget("value"))), 1)

    def test_skipped_step_counts_without_step_start(self):
        # 跳过步没有 [STEP-START]，只有终态事件；它也必须计步并把进度条
        # 从不确定态拉回确定态。
        self.app._wizard_set_progress_indeterminate(True)
        self.app._wizard_on_log("[STEP] terrain    rows=0   skipped", "info")
        self.assertEqual(self.app._wizard_done_steps, 1)
        self.assertFalse(self.app._wizard_progress_indeterminate)
        self.assertEqual(int(float(self.app.wizard_progress.cget("value"))), 1)
        self.assertEqual(
            self.app._wizard_stage_widgets["terrain"]["status"].cget("text"), "跳过")

    def test_compute_card_is_embedded_in_wizard_panel(self):
        # 计算状态卡嵌在向导面板里（不另开窗口）：控件存在且已布局。
        card = getattr(self.app, "wizard_compute_card", None)
        self.assertIsNotNone(card)
        self.assertTrue(card.winfo_ismapped() or card.winfo_manager())
        self.assertIn(card, self.app.wizard_progress.master.winfo_children())

    def test_compute_card_shows_gate_while_wizard_running(self):
        import wt_gate_state
        card = getattr(self.app, "wizard_compute_card", None)
        self.assertIsNotNone(card)
        self.app._wizard_running = True
        self.app._wizard_started_at = time.time()
        gate = {
            "available": True,
            "state": "running",
            "stage": "cfd",
            "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "elapsedSeconds": 742,
            "progress": {"percent": 42},
        }
        with patch.object(wt_gate_state, "load", return_value=gate):
            self.app._update_compute_progress()
        self.assertIn("CFD", card.headline_var.get())
        self.assertIn("已等待 12:22", card.detail_var.get())
        self.assertEqual(card.percent_var.get(), "42%")

    def test_stale_gate_is_not_shown_for_new_run(self):
        import wt_gate_state
        card = getattr(self.app, "wizard_compute_card", None)
        self.app._wizard_running = True
        self.app._wizard_started_at = time.time()
        gate = {
            "available": True,
            "state": "passed",
            "stage": "cfd",
            # 上一轮留下的快照：早于本次启动时刻，不能当成「本次已完成」。
            "startedAt": "2020-01-01T00:00:00",
            "elapsedSeconds": 10,
            "progress": {"percent": 100},
        }
        with patch.object(wt_gate_state, "load", return_value=gate):
            self.app._update_compute_progress()
        self.assertNotIn("CFD", card.headline_var.get())
        self.assertEqual(card.percent_var.get(), "")

    def test_compute_card_falls_back_to_run_activity_without_gate(self):
        import wt_gate_state
        import wt_run_status
        card = getattr(self.app, "wizard_compute_card", None)
        self.app._wizard_running = True
        self.app._wizard_started_at = time.time()
        with patch.object(wt_gate_state, "load",
                          return_value={"available": False}), \
                patch.object(wt_run_status, "load_status",
                             return_value={"activity": "正在写入 CFD 对象"}):
            self.app._update_compute_progress()
        self.assertIn("正在写入 CFD 对象", card.detail_var.get())

    def test_plain_summary_success_names_site_and_mup(self):
        self.app.project_work_dir = r"D:\项目\DEMO"
        self.app.wizard_db_var = tk.StringVar(value="MUPLocalDb_demo_verify")
        self.app.wizard_site_var = tk.StringVar(value="")
        report = {
            "mode": "apply",
            "steps": [
                {"sheet": "site", "status": "ok", "rows": 1},
                {"sheet": "cfd", "status": "ok", "rows": 1},
                {"sheet": "large-park", "status": "skipped", "rows": 0},
            ],
            "warnings": [],
            "rollback_summary": None,
        }
        text = self.app._wizard_plain_summary(0, report)
        self.assertIn("项目构建完成", text)
        self.assertIn("MUPLocalDb_demo_verify", text)
        self.assertIn("DEMO", text)
        self.assertIn("MUP", text)
        self.assertIn("切到该库", text)
        self.assertIn("2 个环节", text)
        self.assertIn("CFD 对象：1 个", text)

    def test_plain_summary_failure_names_step_reason_and_rollback(self):
        self.app.project_work_dir = r"D:\项目\DEMO"
        self.app.wizard_db_var = tk.StringVar(value="MUPLocalDb_demo_verify")
        self.app.wizard_site_var = tk.StringVar(value="")
        report = {
            "mode": "apply",
            "steps": [
                {"sheet": "site", "status": "ok", "rows": 1},
                {"sheet": "element", "status": "failed", "rows": 2,
                 "reason": "找不到站点 DEMO"},
            ],
            "rollback_summary": {"ok": True, "segments": []},
            "stopped": None,
        }
        text = self.app._wizard_plain_summary(3, report)
        self.assertIn("项目构建没有完成", text)
        self.assertIn("元素", text)
        self.assertIn("找不到站点 DEMO", text)
        self.assertIn("自动回滚", text)
        # 序号按真实板块次序算（element 是第 7 行），不是“成功数 +1”
        self.assertIn("第 7 步「元素」", text)

    def test_plain_summary_renders_each_skip_reason_and_kind(self):
        """2026-11-26：跳过不再是一句「没有该页或页为空」，逐条渲染 skip_kind+reason。"""
        self.app.project_work_dir = r"D:\项目\DEMO"
        self.app.wizard_db_var = tk.StringVar(value="MUPLocalDb_demo_verify")
        report = {
            "mode": "dry-run",
            "steps": [
                {"sheet": "site", "status": "ok", "rows": 1},
                {"sheet": "config", "status": "skipped", "rows": 0,
                 "skip_kind": "not_declared",
                 "reason": "本工作簿未声明自定义元素配置（未声明该页）：本步无需执行。"},
                {"sheet": "curtailment", "status": "skipped", "rows": 0,
                 "skip_kind": "not_generated_by_fill",
                 "reason": "当前阶段限功率需在 MUP GUI 或数据层单独录入。"},
                {"sheet": "large-park", "status": "skipped", "rows": 0,
                 "skip_kind": "not_generated_by_fill",
                 "reason": "当前阶段大风场需在 MUP GUI 或数据层单独录入。"},
                {"sheet": "export-result", "status": "skipped", "rows": 0,
                 "skip_kind": "precheck_blocked",
                 "reason": "导出前置预检未通过：vault 不可达；本次不导出。"},
            ],
            "warnings": [],
        }
        text = self.app._wizard_plain_summary(0, report)
        self.assertIn("没有执行的环节（逐条原因）", text)
        self.assertIn("【本工作簿未声明】", text)
        self.assertIn("【本阶段不自动生成】", text)
        self.assertIn("【前置预检未通过】", text)
        self.assertIn("MUP GUI 或数据层单独录入", text)
        self.assertIn("未声明自定义元素配置", text)
        self.assertIn("vault 不可达", text)
        self.assertNotIn("工作簿里没有该页或页为空", text)

    def test_plain_summary_dry_run_never_claims_write(self):
        self.app.project_work_dir = r"D:\项目\DEMO"
        self.app.wizard_db_var = tk.StringVar(value="MUPLocalDb_demo_verify")
        self.app.wizard_dry_run_var = tk.BooleanVar(value=True)
        report = {
            "mode": "dry-run",
            "steps": [{"sheet": "site", "status": "expected-dry-run", "rows": 0}],
            "warnings": [],
        }
        text = self.app._wizard_plain_summary(0, report)
        self.assertIn("试运行完成", text)
        self.assertIn("没有写目标库", text)
        self.assertIn("校验行数", text)
        self.assertNotIn("已写入副本库", text)
        self.assertNotIn("已写入主库", text)
        self.assertNotIn("在 MUP 里可见", text)

    def test_stage_text_never_marks_dry_run_ok_as_written(self):
        label, tone = WT_Launcher.LauncherApp._wizard_stage_text("ok", 5, True)
        self.assertIn("试运行", label)
        self.assertEqual(tone, "info")
        label, tone = WT_Launcher.LauncherApp._wizard_stage_text("ok", 5, False)
        self.assertIn("完成", label)
        self.assertEqual(tone, "success")

    def test_plain_summary_uses_captured_db_not_live_widget(self):
        self.app.project_work_dir = r"D:\项目\DEMO"
        self.app.wizard_db_var = tk.StringVar(value="NEW_verify")
        self.app._wizard_last_db = "OLD_verify"
        report = {
            "mode": "apply",
            "steps": [{"sheet": "site", "status": "ok", "rows": 1}],
            "warnings": [],
        }
        text = self.app._wizard_plain_summary(0, report)
        self.assertIn("OLD_verify", text)
        self.assertNotIn("NEW_verify", text)

    def test_plain_summary_apply_without_site_step_does_not_claim_visibility(self):
        self.app.project_work_dir = r"D:\项目\DEMO"
        self.app.wizard_db_var = tk.StringVar(value="MUPLocalDb_demo_verify")
        self.app.wizard_dry_run_var = tk.BooleanVar(value=False)
        report = {
            "mode": "apply",
            "steps": [{"sheet": "project", "status": "ok", "rows": 1}],
            "warnings": [],
        }
        text = self.app._wizard_plain_summary(0, report)
        self.assertIn("项目构建完成", text)
        self.assertIn("不会出现新站点", text)
        self.assertNotIn("现在在 MUP 里可见", text)

    def test_refresh_auto_updates_db_when_untouched(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        work = os.path.join(tmp, "DEMO")
        os.makedirs(work)
        base = self.app._copy_db_default_name()
        self.app.wizard_db_var.set(base)
        self.app._wizard_db_auto_value = base
        self.app.project_work_dir = work
        self.app._wizard_refresh()
        self.assertEqual(self.app.wizard_db_var.get(),
                         WT_Launcher.LauncherApp._wizard_default_db(work))

    def test_refresh_keeps_user_edited_db_name(self):
        self.app.wizard_db_var.set("MY_DB_sandbox")
        self.app.project_work_dir = r"D:\项目\DEMO"
        self.app._wizard_refresh()
        self.assertEqual(self.app.wizard_db_var.get(), "MY_DB_sandbox")

    def test_drop_workbook_sheet_removes_named_sheet(self):
        import openpyxl
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "w.xlsx")
        wb = openpyxl.Workbook()
        wb.active.title = "site"
        wb.create_sheet("synthesis")
        wb.save(path)
        dropped, error = WT_Launcher.LauncherApp._drop_workbook_sheet(path, "synthesis")
        self.assertTrue(dropped)
        self.assertEqual(error, "")
        names = openpyxl.load_workbook(path).sheetnames
        self.assertIn("site", names)
        self.assertNotIn("synthesis", names)
        # 没有该页时是“无需删除”，不是错误
        self.assertEqual(
            WT_Launcher.LauncherApp._drop_workbook_sheet(path, "synthesis"),
            (False, ""))

    def test_plain_summary_names_precheck_blocker_and_next_step(self):
        self.app.project_work_dir = r"D:\项目\DEMO"
        self.app.wizard_db_var = tk.StringVar(value="MUPLocalDb_demo_verify")
        self.app._wizard_last_blocker = (
            "[WARN] [预检-blocking] 板块「新建综合计算对象（不发送计算）」的输入前置："
            "同 Case 既有综合卡在库中查不到。已知边界：断点 D1。")
        report = {"mode": "apply", "steps": [],
                  "stopped": "全链预检 blocking（1 项）——见 errors/warnings 逐条边界",
                  "warnings": [], "errors": ["x"]}
        text = self.app._wizard_plain_summary(3, report)
        self.assertIn("卡住的预检项", text)
        # 2026-12-07：blocking 全文展示（只截第一句会丢掉「哪个元素缺高程」等修复点）。
        self.assertIn("已知边界：断点 D1", text)
        # 2026-11-25：零综合从零建已是支持路径（首种子 + PCM 键源），总结不再说
        # 「这是已知边界/无法从零创建」，而是给出补齐高程/键源与替代路径。
        self.assertIn("零综合首种子需要 PCM 键源", text)
        self.assertIn("先完成其余环节", text)

    def test_vault_choice_possible_only_for_pure_vault_conflicts(self):
        app = WT_Launcher.LauncherApp
        report = {"failure_stage": "preflight", "vault_collisions": {"targets": [
            {"kind": "terrain", "exists": True, "skip_ok": True,
             "db_conflicts": []}]}}
        self.assertTrue(app._wizard_vault_choice_possible(report))
        report["vault_collisions"]["targets"][0]["db_conflicts"] = [
            "Files.Path 已存在"]
        self.assertFalse(app._wizard_vault_choice_possible(report))
        self.assertFalse(app._wizard_vault_choice_possible(
            {"vault_collisions": {"targets": []}}))

    def test_vault_choice_possible_covers_config_collisions(self):
        app = WT_Launcher.LauncherApp
        report = {"config_collisions": {"targets": [{
            "config_name": "Mapping", "row": 3, "existing_ids": ["cfg-1"],
            "skip_ok": True, "replace_ok": True,
            "existing_diff": {"old_count": 2, "new_count": 2}}]}}
        self.assertTrue(app._wizard_vault_choice_possible(report))
        report["config_collisions"]["targets"][0]["skip_ok"] = False
        self.assertTrue(app._wizard_vault_choice_possible(report))
        report["config_collisions"]["targets"][0]["replace_ok"] = False
        self.assertFalse(app._wizard_vault_choice_possible(report))

    def test_vault_choice_possible_covers_config_plus_object_collisions(self):
        """配置冲突与库内同名站点同在一份报告时，仍可从对话框选处置。"""
        app = WT_Launcher.LauncherApp
        report = {
            "config_collisions": {"targets": [{
                "config_name": "Mapping", "row": 3, "existing_ids": ["cfg-1"],
                "skip_ok": True, "replace_ok": True,
                "existing_diff": {"old_count": 2, "new_count": 2}}]},
            "object_collisions": {"targets": [{
                "kind": "site", "name": "S1", "checked": True, "exists": True,
                "duplicate": False, "id": "site-1", "skip_ok": True}]},
        }
        self.assertTrue(app._wizard_vault_choice_possible(report))
        report["object_collisions"]["targets"][0]["skip_ok"] = False
        self.assertFalse(app._wizard_vault_choice_possible(report))

    def test_preflight_rows_include_config_collision(self):
        rows = WT_Launcher.LauncherApp._wizard_preflight_rows(
            {"targets": []}, config_collisions={"targets": [{
                "config_name": "Mapping", "row": 3, "site": "S1",
                "case": "WT", "existing_ids": ["cfg-1"],
                "skip_ok": True, "replace_ok": True,
                "existing_diff": {"old_count": 2, "new_count": 2}}]})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "库内同名（元素配置）")
        self.assertIn("可沿用", rows[0]["existing"])
        self.assertTrue(rows[0]["skip_ok"])

    def test_config_policy_dialog_offers_skip_and_returns_choice(self):
        def _drive():
            for dialog in [w for w in self.root.winfo_children()
                           if isinstance(w, tk.Toplevel) and w.winfo_exists()]:
                buttons = []

                def _walk(widget):
                    for child in widget.winfo_children():
                        if isinstance(child, tk.Button):
                            buttons.append(child)
                        _walk(child)

                _walk(dialog)
                for button in buttons:
                    if "跳过" in str(button.cget("text")):
                        button.invoke()
                        return
            self.root.after(30, _drive)

        self.root.after(30, _drive)
        policy = self.app._wizard_ask_vault_policy(
            "全链构建", "MUPLocalDb_demo_verify", {"targets": []},
            config_collisions={"targets": [{
                "config_name": "Mapping", "row": 3, "site": "S1",
                "case": "WT", "existing_ids": ["cfg-1"],
                "skip_ok": True, "replace_ok": True,
                "existing_diff": {"old_count": 2, "new_count": 2}}]})
        self.assertEqual(policy, "skip")

    def test_policy_dialog_is_centered_on_main_window(self):
        """2026-12-02 用户反馈：Toplevel 缺省落在左上角，应按主窗口居中。"""

        class _Root:
            def winfo_width(self): return 1200
            def winfo_height(self): return 800
            def winfo_x(self): return 100
            def winfo_y(self): return 50

        class _Dialog:
            def __init__(self):
                self.positions = []
            def update_idletasks(self): pass
            def winfo_width(self): return 600
            def winfo_height(self): return 400
            def winfo_screenwidth(self): return 1920
            def winfo_screenheight(self): return 1080
            def geometry(self, value): self.positions.append(value)

        app = type("App", (), {"root": _Root()})()
        dialog = _Dialog()
        WT_Launcher.LauncherApp._wizard_center_dialog(app, dialog)
        self.assertEqual(dialog.positions, ["+400+250"])

    def test_policy_dialog_falls_back_to_screen_center(self):
        class _Root:
            def winfo_width(self): return 1
            def winfo_height(self): return 1
            def winfo_x(self): return 0
            def winfo_y(self): return 0

        class _Dialog:
            def __init__(self):
                self.positions = []
            def update_idletasks(self): pass
            def winfo_width(self): return 600
            def winfo_height(self): return 400
            def winfo_screenwidth(self): return 1920
            def winfo_screenheight(self): return 1080
            def geometry(self, value): self.positions.append(value)

        app = type("App", (), {"root": _Root()})()
        dialog = _Dialog()
        WT_Launcher.LauncherApp._wizard_center_dialog(app, dialog)
        self.assertEqual(dialog.positions, ["+660+340"])

    def test_vault_policy_dialog_offers_skip_and_returns_choice(self):
        collisions = {"targets": [{
            "kind": "terrain", "title": "地形A", "uri": r"C:\vault\dem.tif",
            "exists": True, "skip_ok": True, "size_matches": True}]}

        def _drive():
            for dialog in [w for w in self.root.winfo_children()
                           if isinstance(w, tk.Toplevel) and w.winfo_exists()]:
                buttons = []

                def _walk(widget):
                    for child in widget.winfo_children():
                        if isinstance(child, tk.Button):
                            buttons.append(child)
                        _walk(child)

                _walk(dialog)
                for button in buttons:
                    if "跳过" in str(button.cget("text")):
                        button.invoke()
                        return
            self.root.after(30, _drive)

        self.root.after(30, _drive)
        policy = self.app._wizard_ask_vault_policy(
            "全链构建", "MUPLocalDb_demo_verify", collisions)
        self.assertEqual(policy, "skip")

    def test_vault_choice_possible_covers_turbine_collisions(self):
        app = WT_Launcher.LauncherApp
        facts = {"name": "WT6250D220-Test", "checked": True, "exists": True,
                 "skip_ok": True, "duplicate": False, "id": "old-id",
                 "version_count": 1, "power_curve_rows": 1, "thrust_curve_rows": 1}
        report = {"turbine_collisions": {"targets": [dict(facts)]}}
        self.assertTrue(app._wizard_vault_choice_possible(report))
        report["turbine_collisions"]["targets"][0]["duplicate"] = True
        self.assertFalse(app._wizard_vault_choice_possible(report))

    def test_turbine_policy_dialog_offers_skip_and_returns_choice(self):
        facts = {"name": "WT6250D220-Test", "checked": True, "exists": True,
                 "skip_ok": True, "duplicate": False, "id": "old-id",
                 "version_count": 1, "power_curve_rows": 1, "thrust_curve_rows": 1}

        def _drive():
            for dialog in [w for w in self.root.winfo_children()
                           if isinstance(w, tk.Toplevel) and w.winfo_exists()]:
                buttons = []

                def _walk(widget):
                    for child in widget.winfo_children():
                        if isinstance(child, tk.Button):
                            buttons.append(child)
                        _walk(child)

                _walk(dialog)
                for button in buttons:
                    if "跳过" in str(button.cget("text")):
                        button.invoke()
                        return
            self.root.after(30, _drive)

        self.root.after(30, _drive)
        policy = self.app._wizard_ask_vault_policy(
            "全链构建", "MUPLocalDb_demo_verify", {},
            turbine_collisions={"targets": [facts]})
        self.assertEqual(policy, "skip")

    def test_policy_dialog_sections_and_compute_status_are_visible(self):
        """预检对话框升级为表格决策卡，并仍展示计算现状。

        计算现状只是提示：跳过按钮仍然可用，返回值不变。
        """
        collisions = {"targets": [{
            "kind": "terrain", "title": "地形A", "uri": r"C:\vault\dem.tif",
            "exists": True, "skip_ok": True, "size_matches": True}]}
        object_collisions = {"targets": [{
            "kind": "site", "name": "样例站", "checked": True, "exists": True,
            "skip_ok": True, "id": "site-1", "owner_login": "op1"}]}
        turbine_facts = {"name": "WT6250D220", "checked": True, "exists": True,
                         "skip_ok": True, "duplicate": False, "id": "wt-1",
                         "version_count": 2, "power_curve_rows": 9,
                         "thrust_curve_rows": 3}
        compute_status = {"checked": True, "groups": [{
            "site": "样例站", "case": "WT", "cfdExpected": 16, "cfdAuto": False,
            "synthesisExpected": 4,
            "status": {"ok": True, "caseId": "c", "caseName": "WT",
                       "cfd": {"objects": 16, "status": "completed",
                               "counts": {"done": 16, "total": 16}},
                       "synthesis": {"objects": 0, "status": "none",
                                     "counts": {"total": 0}}}}]}
        captured = {}

        def _drive():
            for dialog in [w for w in self.root.winfo_children()
                           if isinstance(w, tk.Toplevel) and w.winfo_exists()]:
                texts, labels, buttons = [], [], []

                def _walk(widget):
                    for child in widget.winfo_children():
                        if isinstance(child, tk.Text):
                            texts.append(child.get("1.0", tk.END))
                        elif isinstance(child, tk.Label):
                            labels.append(str(child.cget("text")))
                        elif isinstance(child, tk.Button):
                            buttons.append(child)
                        _walk(child)

                _walk(dialog)
                captured["body"] = "\n".join(texts + labels)
                for button in buttons:
                    if "跳过" in str(button.cget("text")):
                        captured["skip_state"] = str(button.cget("state"))
                        button.invoke()
                        return
            self.root.after(30, _drive)

        self.root.after(30, _drive)
        policy = self.app._wizard_ask_vault_policy(
            "全链构建", "MUPLocalDb_demo_verify", collisions,
            turbine_collisions={"targets": [dict(turbine_facts)]},
            object_collisions=object_collisions,
            compute_status=compute_status)
        self.assertEqual(policy, "skip")
        body = captured.get("body") or ""
        # 表格列头（决策卡七列）与合计行
        for header in ("对象", "类型", "来源", "本次文件", "既有文件",
                       "建议动作", "处置（单选）"):
            self.assertIn(header, body)
        self.assertIn("合计：库内同名对象 1 个、vault 同名文件 1 个、库内同名机型 1 个",
                      body)
        # 计算现状仍是只读提示节
        self.assertIn("四、计算对象现状", body)
        self.assertIn("CFD 库内已建 16 个（已算完 16）", body)
        self.assertIn("综合 库内尚未建立", body)
        self.assertEqual(captured.get("skip_state"), "normal")

    def test_plain_summary_notes_synthesis_skipped(self):
        self.app.project_work_dir = r"D:\项目\DEMO"
        self.app.wizard_db_var = tk.StringVar(value="MUPLocalDb_demo_verify")
        self.app._wizard_last_skip_synthesis = True
        report = {"mode": "apply",
                  "steps": [{"sheet": "site", "status": "ok", "rows": 1}],
                  "warnings": []}
        text = self.app._wizard_plain_summary(0, report)
        self.assertIn("综合分析：按设置跳过", text)

    def test_project_actions_require_a_selected_folder(self):
        """未选项目时参数设置按钮及「更多」菜单前两项禁用；选中真实目录后启用。"""
        self.assertEqual(str(self.app.btn_wizard_preview.cget("state")), "disabled")
        self.assertEqual(str(self.app.wizard_more_menu.entrycget(0, "state")), "disabled")
        self.assertEqual(str(self.app.wizard_more_menu.entrycget(1, "state")), "disabled")
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app._wizard_refresh()
        self.assertEqual(str(self.app.btn_wizard_preview.cget("state")), "normal")
        self.assertEqual(str(self.app.wizard_more_menu.entrycget(0, "state")), "normal")
        self.assertEqual(str(self.app.wizard_more_menu.entrycget(1, "state")), "normal")

    def test_reparse_rescans_and_keeps_saved_overrides(self):
        """「重新读取解析」= 用当前项目文件夹重跑解析，内存里的覆盖值不清掉。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {"cfdThreads": "8"}
        calls = {}

        def fake_apply(work_dir, project_params=None):
            calls["work_dir"] = work_dir
            calls["params"] = project_params
            self.app.parsed_project_info = {"turbines": [{"name": "J1"}, {"name": "J2"}]}
            self.app.project_mast_ids = ["M1"]

        self.app._apply_project_selection = fake_apply
        self.app._wizard_set_status = MagicMock()
        self.app._wizard_reparse_project()
        self.assertEqual(calls["work_dir"], tmp)
        self.assertEqual(calls["params"], {"cfdThreads": "8"})
        text, tone = self.app._wizard_set_status.call_args[0][:2]
        self.assertIn("重新读取解析", text)
        self.assertIn("机位 2", text)
        self.assertEqual(tone, "info")

    def test_reparse_without_folder_is_refused(self):
        self.app.project_work_dir = ""
        self.app._apply_project_selection = MagicMock()
        self.app._wizard_set_status = MagicMock()
        self.app._wizard_reparse_project()
        self.app._apply_project_selection.assert_not_called()
        self.assertEqual(self.app._wizard_set_status.call_args[0][1], "warning")

    def test_preview_has_reparse_button_that_rescans(self):
        """参数预览弹窗里有「重新读取解析」：点了就重扫并重开窗口显示新结果。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._apply_project_selection = MagicMock()
        self.app._wizard_open_project_preview()
        buttons = [b for b in self._preview_buttons()
                   if "重新读取解析" in str(b.cget("text"))]
        self.assertTrue(buttons, [b.cget("text") for b in self._preview_buttons()])
        buttons[0].invoke()
        self.assertTrue(self.app._apply_project_selection.called,
                        "按钮必须真的重跑解析，而不是只关窗口")

    def test_reset_project_selection_clears_all_derived_state(self):
        self.app.project_work_dir = r"D:\项目\DEMO"
        self.app.project_params = {"cfdThreads": "8"}
        self.app.project_mast_ids = ["M1"]
        self.app.parsed_project_info = {"x": 1}
        self.app.parsed_diag = {"hints": ["x"]}
        self.app._reset_project_selection()
        self.assertEqual(self.app.project_work_dir, "")
        self.assertEqual(self.app.project_params, {})
        self.assertEqual(self.app.project_mast_ids, [])
        self.assertIsNone(self.app.parsed_project_info)
        self.assertIsNone(self.app.parsed_diag)

    def test_param_overrides_map_saved_values(self):
        overrides = WT_Launcher.LauncherApp._wizard_param_overrides({
            "cfdThreads": "8",
            "synthesisParallelCore": "4",
            "roughnessSource": "WC10_2020",
            "roughnessIndexFile": "ESA2020.txt",
            "mappingStep": "100",
            "unrelated": "x",
        })
        self.assertEqual(overrides, {
            "cfd_threads": "8",
            "synthesis_parallel_core": "4",
            "roughness_source": "WC10_2020",
            "roughness_index": "ESA2020.txt",
            "mapping_step": "100",
        })

    def test_param_overrides_ignores_blank_values(self):
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_param_overrides(
                {"cfdThreads": " ", "roughnessSource": None}), {})
        self.assertEqual(WT_Launcher.LauncherApp._wizard_param_overrides(None), {})

    def test_param_overrides_map_parsed_value_overrides(self):
        # 预览⑤：地形名称/EPSG/机型/Cp 版本的人工覆盖必须转发给工作簿生成器。
        overrides = WT_Launcher.LauncherApp._wizard_param_overrides({
            "terrainName": "北区地形",
            "targetEpsg": "4531",
            "turbineType": "WT5000D220",
            "cpVersion": "A.4-Cp0.409",
        })
        self.assertEqual(overrides, {
            "terrain_name": "北区地形",
            "target_epsg": "4531",
            "turbine_type": "WT5000D220",
            "cp_version": "A.4-Cp0.409",
        })

    def test_param_overrides_map_detailed_cfd_synthesis_and_extreme_wind(self):
        """详细设置子弹窗的键必须逐项映射到工作簿生成器的 snake_case overrides。"""
        overrides = WT_Launcher.LauncherApp._wizard_param_overrides({
            "cfdDirections": "22,45",
            "cfdStability": "4",
            "cfdMinHRes": "25",
            "cfdExpCoefV": "1.2",
            "cfdSet": "DAS_ZSkyMax=8000",
            "synthesisLayoutStandard": "true",
            "synthesisNomappingConfig": "Nomapping",
            "synthesisMappingConfig": "Mapping",
            "synthesisMappingLabel": "Mapping(1)",
            "synthesisWohlerList": "1,4,10",
            "synthesisMappingWohler": "1",
            "synthesisWtTypeVersion": "华润-0.429",
            "synthesisExtremeWindReference": "M1",
            "synthesisExtremeWindType": "0",
            "synthesisExtremeWindSpeed": "37.5",
            "synthesisExtremeWindSpeed100": "42",
        })
        self.assertEqual(overrides["cfd_directions"], "22,45")
        self.assertEqual(overrides["cfd_stability"], "4")
        self.assertEqual(overrides["cfd_min_h_res"], "25")
        self.assertEqual(overrides["cfd_exp_coef_v"], "1.2")
        self.assertEqual(overrides["cfd_set"], "DAS_ZSkyMax=8000")
        self.assertEqual(overrides["synthesis_layout_standard"], "true")
        self.assertEqual(overrides["synthesis_nomapping_config"], "Nomapping")
        self.assertEqual(overrides["synthesis_mapping_config"], "Mapping")
        self.assertEqual(overrides["synthesis_mapping_label"], "Mapping(1)")
        self.assertEqual(overrides["synthesis_wohler_list"], "1,4,10")
        self.assertEqual(overrides["synthesis_mapping_wohler"], "1")
        self.assertEqual(overrides["synthesis_wt_type_version"], "华润-0.429")
        self.assertEqual(overrides["synthesis_extreme_wind_reference"], "M1")
        self.assertEqual(overrides["synthesis_extreme_wind_type"], "0")
        self.assertEqual(overrides["synthesis_extreme_wind_speed"], "37.5")
        self.assertEqual(overrides["synthesis_extreme_wind_speed_100"], "42")

    def test_param_overrides_pass_library_selections_as_lists(self):
        overrides = WT_Launcher.LauncherApp._wizard_param_overrides({
            "terrainSelections": ["g-tile-a", {"id": "g-tile-b"}],
            "roughnessSelections": ["ROUGH_TILE_1"],
            "libraryVaultRoot": r"D:\MUPSQLFTP",
        })
        self.assertEqual(overrides["terrain_selections"],
                         ["g-tile-a", {"id": "g-tile-b"}])
        self.assertEqual(overrides["roughness_selections"], ["ROUGH_TILE_1"])
        self.assertNotIn("libraryVaultRoot", overrides)
        # 空列表不传，避免覆盖下层默认
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_param_overrides(
                {"terrainSelections": []}), {})

    def test_param_overrides_pass_ordered_layer_plans(self):
        """预览② 的有序挂载计划（terrainLayers/roughnessLayers）必须映射到 overrides。"""
        rough = [
            {"kind": "local", "path": r"D:\p\03-WT输入\粗糙度\lc.tif", "title": "lc"},
            {"kind": "library", "selector": "g-rough-1", "title": "TILE"},
        ]
        terrain = [{"kind": "local", "path": r"D:\p\t.tif", "title": "t"}]
        overrides = WT_Launcher.LauncherApp._wizard_param_overrides({
            "roughnessLayers": rough,
            "terrainLayers": terrain,
        })
        # ordered_layers 会追加 file-order-index/stack（顺序即挂载顺序）
        got = overrides["roughness_layers"]
        self.assertEqual([layer["kind"] for layer in got], ["local", "library"])
        self.assertEqual(got[0]["path"], rough[0]["path"])
        self.assertEqual(got[1]["selector"], "g-rough-1")
        self.assertEqual([layer["file-order-index"] for layer in got], [0, 1])
        self.assertEqual([layer["stack"] for layer in got], [False, True])
        self.assertEqual([layer["kind"] for layer in overrides["terrain_layers"]],
                         ["local"])
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_param_overrides(
                {"roughnessLayers": []}), {})

    def test_launch_chain_passes_saved_overrides(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {"cfdThreads": "8", "synthesisParallelCore": "4"}
        self.app.wizard_site_var.set("")
        self.app.wizard_dry_run_var.set(False)
        self.app.wizard_skip_synthesis_var.set(True)
        self.app._wizard_launch_chain("MUPLocalDb_demo_verify")
        params = self.app._excel_chain_start.call_args[0][1]
        self.assertEqual(params["cfd_threads"], "8")
        self.assertEqual(params["synthesis_parallel_core"], "4")

    def test_preview_plan_save_keeps_bounds_and_refreshes_mat_card(self):
        """扫描得到的覆盖边界必须随计划落盘；步骤 1 体检卡保存后直接给出已覆盖。

        内网 2026-12-08：预览②扫描后能判覆盖，但保存只写 kind/path/selector/
        title，步骤 1 仍显示“未知”。这里锁住“落盘保留 + 保存后立即刷新”。
        """
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        tile = {"west": 118.0, "south": 35.0, "east": 119.5, "north": 36.5}
        summary = self._preview_summary(tmp)
        summary.update({
            "utm_x": "40390100", "utm_y": "3960000",
            "domain_center_x": "40390100", "domain_center_y": "3960000",
            "domain_radius_r": "5000", "domain_outer_radius": "10500",
            "terrain_epsg": 4326, "terrain_selection": None,
        })
        self.app.project_work_dir = tmp
        self.app.wizard_db_var.set("")
        self.app.project_params = {
            "terrainLayers": [{"kind": "library", "selector": "G1",
                               "title": "NASADEM N35E117",
                               "bounds_wgs84": dict(tile)}],
            "roughnessLayers": [{"kind": "library", "selector": "G2",
                                 "title": "ESA N36E117",
                                 "bounds_wgs84": dict(tile)}],
        }
        self.app._wizard_project_summary_or_none = MagicMock(return_value=summary)
        self.app._wizard_open_project_preview()
        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        self.assertTrue(save)
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params["terrainLayers"][0]["bounds_wgs84"], tile)
        self.assertEqual(params["roughnessLayers"][0]["bounds_wgs84"], tile)
        self.assertIn("已覆盖", self.app.wizard_mat_coverage_var.get())
        self._close_dialogs()

    def test_preview_library_roughness_does_not_prefill_default_index(self):
        """库内粗糙度层：预览⑤不能把未落盘的 ESA2020 默认值显示成有效值。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        summary = self._preview_summary(tmp)
        summary["roughness_index"] = "ESA2020.txt"
        self.app.project_work_dir = tmp
        self.app.project_params = {
            "roughnessLayers": [{"kind": "library", "selector": "G2",
                                 "title": "ESA N36E117"}],
        }
        self.app._wizard_project_summary_or_none = MagicMock(return_value=summary)
        self.app._wizard_open_project_preview()
        shown = [str(entry.get() or "") for entry in self._dialog_widgets(tk.Entry)]
        self.assertNotIn("ESA2020.txt", shown)
        labels = [str(label.cget("text"))
                  for label in self._dialog_widgets(tk.Label)]
        self.assertTrue(any("文件型" in text for text in labels), labels)
        self._close_dialogs()

    def test_mat_card_marks_library_terrain_as_ready(self):
        """挂载服务器库地形后，材料卡不能还显示「地形 DEM: 未识别」。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        summary = self._preview_summary(tmp)
        summary.pop("terrain_file", None)
        self.app.project_work_dir = tmp
        self.app.project_params = {
            "terrainLayers": [{"kind": "library", "selector": "G1",
                               "title": "分幅1"}],
            "roughnessLayers": [{"kind": "library", "selector": "G2",
                                 "title": "分幅2"}],
        }
        self.app.environment_plan = None
        self.app._wizard_update_mat_card(tmp, summary=summary)
        terrain_text = self.app.wizard_mat_terrain_var.get()
        self.assertIn("资料库 1 层", terrain_text)
        self.assertNotIn("未识别", terrain_text)
        self.assertEqual(
            str(self.app.wizard_mat_terrain_label.cget("fg")),
            self.app.theme.get("success_text", "#065f46"))
        # 顶部摘要文本用同一口径，不再一处已就绪、一处未识别
        text = self.app._wizard_project_summary_text(tmp, summary=summary)
        self.assertIn("地形：资料库 1 层", text)

    def test_mat_card_keeps_unknown_without_terrain_or_layers(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        summary = self._preview_summary(tmp)
        summary.pop("terrain_file", None)
        self.app.project_work_dir = tmp
        self.app.project_params = {"roughnessLayers": [{"kind": "library",
                                                        "selector": "G2"}]}
        self.app.environment_plan = None
        self.app._wizard_update_mat_card(tmp, summary=summary)
        self.assertIn("未识别", self.app.wizard_mat_terrain_var.get())

    def test_preview_file_type_library_shows_one_click_default_index(self):
        """文件型库内层：显示「一键填入项目默认」，点了把默认/已存值写进格子。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        summary = self._preview_summary(tmp)
        summary["roughness_index"] = "ESA2020.txt"
        self.app.project_work_dir = tmp
        self.app.project_params = {
            "roughnessLayers": [{"kind": "library", "selector": "G2",
                                 "title": "文件型分幅", "file_kind": "file"}],
        }
        self.app._wizard_project_summary_or_none = MagicMock(return_value=summary)
        self.app._wizard_open_project_preview()
        fills = [button for button in self._preview_buttons()
                 if "一键填入" in str(button.cget("text"))]
        self.assertTrue(fills, [b.cget("text") for b in self._preview_buttons()])
        self.assertNotEqual(fills[0].winfo_manager(), "",
                            "文件型库内层必须显示一键填入按钮")
        fills[0].invoke()
        shown = [str(entry.get() or "") for entry in self._dialog_widgets(tk.Entry)]
        self.assertIn("ESA2020.txt", shown)
        self._close_dialogs()

    def test_preview_ogc_library_hides_one_click_default_index(self):
        """OGC 源由官方 ini 自动配对：不显示一键填入（避免误导必须填索引）。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        summary = self._preview_summary(tmp)
        self.app.project_work_dir = tmp
        self.app.project_params = {
            "roughnessLayers": [{"kind": "library", "selector": "G3",
                                 "title": "OGC 分幅", "file_kind": "ogc"}],
        }
        self.app._wizard_project_summary_or_none = MagicMock(return_value=summary)
        self.app._wizard_open_project_preview()
        fills = [button for button in self._preview_buttons()
                 if "一键填入" in str(button.cget("text"))]
        self.assertTrue(fills, [b.cget("text") for b in self._preview_buttons()])
        self.assertEqual(fills[0].winfo_manager(), "",
                         "OGC 层不得显示一键填入按钮")
        self._close_dialogs()

    def test_preview_dialog_builds_from_summary(self):
        """预览窗口能真实建起来（Tk 选项/布局错误在这一层就暴露）。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        summary = {
            "project_name": "DEMO",
            "work_dir": tmp,
            "terrain_file": os.path.join(tmp, "terrain.tif"),
            "terrain_selection": "crs_4531",
            "cft_info_file": os.path.join(tmp, "CFT信息.txt"),
            "masts": [{"mastName": "M1"}],
            "mast_data": [{"mastName": "M1", "tim": "m1-tim.txt"}],
            "turbines": [{"name": "J1"}],
            "turbine_curve": "wtg.wtg",
            # 绘图高度预填源：.wtg 的 SuggestedHeights（轮毂高），不是测风塔测量高
            "turbine_curves": [{"wtg": "wtg.wtg", "model": "WT5000D220",
                                "version": "A.4-Cp0.409", "hub_height": "140",
                                "air_density": "1.225"}],
            "roughness_source": "builtin",
            "roughness_index": "ESA2020.txt",
            "utm_x": "1", "utm_y": "2", "domain_radius_r": "3",
        }
        self.app._wizard_project_summary_or_none = MagicMock(return_value=summary)
        self.app._wizard_open_project_preview()
        dialogs = [w for w in self.root.winfo_children()
                   if isinstance(w, tk.Toplevel)]
        self.assertTrue(dialogs)
        for dialog in dialogs:
            try:
                dialog.grab_release()
            except Exception:
                pass
            # 守卫测试禁止字面量销毁调用（防误销毁共享根）；这里销毁的是本用例自己
            # 创建的 Toplevel，仍按既有约定用 getattr 取方法。
            getattr(dialog, "destroy")()

    def _preview_summary(self, tmp):
        return {
            "project_name": "DEMO",
            "work_dir": tmp,
            "terrain_file": os.path.join(tmp, "terrain.tif"),
            "terrain_selection": "crs_4531",
            "cft_info_file": os.path.join(tmp, "CFT信息.txt"),
            "masts": [{"mastName": "M1"}],
            "mast_data": [{"mastName": "M1", "tim": "m1-tim.txt"}],
            "turbines": [{"name": "J1"}],
            "turbine_curve": "wtg.wtg",
            # 绘图高度预填源：.wtg 的 SuggestedHeights（轮毂高），不是测风塔测量高
            "turbine_curves": [{"wtg": "wtg.wtg", "model": "WT5000D220",
                                "version": "A.4-Cp0.409", "hub_height": "140",
                                "air_density": "1.225"}],
            "roughness_source": "builtin",
            "roughness_index": "ESA2020.txt",
            "utm_x": "1", "utm_y": "2", "domain_radius_r": "3",
        }

    def _preview_buttons(self):
        buttons = []

        def walk(widget):
            for child in widget.winfo_children():
                if isinstance(child, tk.Button):
                    buttons.append(child)
                walk(child)

        for widget in self.root.winfo_children():
            if isinstance(widget, tk.Toplevel):
                walk(widget)
        return buttons

    def test_preview_has_add_local_files_button(self):
        """挂载计划旁必须有「添加本地文件…」按钮（浏览 .tif/.tiff）。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._wizard_open_project_preview()
        labels = [str(button.cget("text")) for button in self._preview_buttons()]
        self.assertTrue(any("添加本地文件" in text for text in labels), labels)
        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                dialog.grab_release()
            except Exception:
                pass
            getattr(dialog, "destroy")()

    def test_preview_has_search_box_per_nature(self):
        """预览②地形/粗糙度各一个检索框（含清空按钮），并在标题显示计数。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._wizard_open_project_preview()
        labels = []

        def walk(widget):
            for child in widget.winfo_children():
                if isinstance(child, tk.Label):
                    labels.append(str(child.cget("text")))
                walk(child)

        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            walk(dialog)
        # 「清空」按钮由 _preview_buttons 覆盖；这里断言检索标签与计数标签。
        self.assertGreaterEqual(labels.count("检索"), 2, labels)
        clear = [str(button.cget("text")) for button in self._preview_buttons()]
        self.assertGreaterEqual(clear.count("清空"), 2, clear)
        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                dialog.grab_release()
            except Exception:
                pass
            getattr(dialog, "destroy")()

    def test_preview_search_filters_rows_and_keeps_mapping(self):
        """Listbox 渲染 helper：可见行与索引一一对应，空结果给占位行。"""
        box = tk.Listbox(self.container)
        rows = [
            {"selector": "G1", "label": "[文件]地形 Alpha · a.tif", "hit": True},
            {"selector": "G2", "label": "[文件]地形 Beta · b.tif", "hit": False},
        ]
        count = tk.StringVar(value="")
        visible = WT_Launcher._render_library_candidates(
            box, rows, "alpha", False, center_known=True, count_var=count)
        self.assertEqual([row["selector"] for row in visible], ["G1"])
        self.assertEqual(list(box.get(0, tk.END)),
                         ["[文件]地形 Alpha · a.tif"])
        self.assertEqual(count.get(), "显示 1 / 共 2 条")

        visible = WT_Launcher._render_library_candidates(
            box, rows, "", True, center_known=True, count_var=count)
        self.assertEqual([row["selector"] for row in visible], ["G1"])
        self.assertEqual(list(box.get(0, tk.END)),
                         ["[文件]地形 Alpha · a.tif"])

        visible = WT_Launcher._render_library_candidates(
            box, rows, "zzz-不存在", False, center_known=True, count_var=count)
        self.assertEqual(visible, [])
        self.assertEqual(len(box.get(0, tk.END)), 1)
        self.assertIn("无匹配（共 2 条，已隐藏 2 条）", str(box.get(0)))
        self.assertEqual(count.get(), "显示 0 / 共 2 条")

        visible = WT_Launcher._render_library_candidates(
            box, [], "", False, center_known=True, count_var=count)
        self.assertEqual(visible, [])
        self.assertIn("尚未扫描", str(box.get(0)))

    def test_preview_unknown_center_warns_even_with_visible_rows(self):
        """中心/投影未知时保留候选，但计数必须常显「空间过滤未启用」。"""
        box = tk.Listbox(self.container)
        rows = [
            {"selector": "G1", "label": "[文件]地形 Alpha · a.tif", "hit": None},
            {"selector": "G2", "label": "[文件]地形 Beta · b.tif", "hit": None},
        ]
        count = tk.StringVar(value="")
        visible = WT_Launcher._render_library_candidates(
            box, rows, "", True, center_known=False, count_var=count)
        self.assertEqual([row["selector"] for row in visible], ["G1", "G2"])
        self.assertEqual(list(box.get(0, tk.END)),
                         [row["label"] for row in rows])
        self.assertEqual(
            count.get(),
            "显示 2 / 共 2 条 · 区域过滤未启用（中心/投影未知）")

    def test_preview_detailed_settings_dialog_saves_project_params(self):
        """预览⑤的详细设置：三页 Notebook 能真实建起来，保存后落 project.params.json。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        self.assertTrue(advanced, "预览⑤必须提供「详细设置」入口")
        advanced[0].invoke()

        notebooks = []

        def walk(widget):
            for child in widget.winfo_children():
                if "Notebook" in child.winfo_class():
                    notebooks.append(child)
                walk(child)

        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            walk(dialog)
        self.assertTrue(notebooks, "详细设置必须是 Notebook 多页布局")
        # 预览弹窗本身也是页签（参数与材料 / 混排机型/版本），按首标签挑出详细设置那本。
        settings = [notebook for notebook in notebooks
                    if notebook.tab(0, "text") == "CFD 设置"]
        self.assertEqual(len(settings), 1,
                         [notebook.tab(0, "text") for notebook in notebooks])
        tabs = [settings[0].tab(index, "text")
                for index in range(settings[0].index("end"))]
        self.assertEqual(tabs, ["CFD 设置", "综合设置", "极风设置"])

        save = [button for button in self._preview_buttons()
                if "保存详细设置" in str(button.cget("text"))]
        self.assertTrue(save)
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params["cfdStability"], "2")
        self.assertEqual(params["synthesisLayoutStandard"], "true")
        self.assertEqual(params["synthesisWohlerList"], "1,4,10")
        self.assertEqual(self.app.project_params["cfdStability"], "2")
        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                dialog.grab_release()
            except Exception:
                pass
            getattr(dialog, "destroy")()

    def _open_detailed_settings_for_extreme(self, tmp, project_params,
                                            mast_data):
        """打开详细设置，返回极风页（取值方式下拉, 50 年风速输入框, 标签文本）。"""
        summary = self._preview_summary(tmp)
        summary["masts"] = [{"mastName": item.get("mastName", "")}
                            for item in mast_data]
        summary["mast_data"] = [dict(item) for item in mast_data]
        self.app.project_work_dir = tmp
        self.app.project_params = dict(project_params or {})
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=summary)
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        self.assertTrue(advanced, "预览⑤必须提供「详细设置」入口")
        advanced[0].invoke()

        notebooks = []

        def walk(widget):
            for child in widget.winfo_children():
                if "Notebook" in child.winfo_class():
                    notebooks.append(child)
                walk(child)

        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            walk(dialog)
        settings = [notebook for notebook in notebooks
                    if notebook.tab(0, "text") == "CFD 设置"][0]
        extreme_tab = self.root.nametowidget(settings.tabs()[2])

        widgets = []

        def descendants(widget):
            for child in widget.winfo_children():
                widgets.append(child)
                descendants(child)

        descendants(extreme_tab)
        method_combo = [
            widget for widget in widgets
            if "Combobox" in widget.winfo_class()
            and "五倍风速法（按测风数据）" in [
                str(value) for value in widget.cget("values")]][0]
        speed_entry = None
        for row in widgets:
            if not isinstance(row, tk.Frame):
                continue
            labels = [child for child in row.winfo_children()
                      if isinstance(child, tk.Label)]
            if labels and str(labels[0].cget("text")) == "50 年回归风速（m/s）":
                found = [child for child in row.winfo_children()
                         if isinstance(child, tk.Entry)]
                if found:
                    speed_entry = found[0]
                    break
        return method_combo, speed_entry, extreme_tab

    def test_extreme_wind_defaults_to_five_times_max_from_tim(self):
        """极风设置默认五倍风速法，并按测风塔 TIM 评估最大值自动填入。"""
        import wt_extreme_wind as wew

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        tim_path = os.path.join(tmp, "M1-180m-tim.txt")
        lines = ["Created 2026/12/14", "",
                 "Date/Time\tSpeed 180 m Test [m/s]"]
        for index in range(600):
            lines.append("2024/01/01 00:00\t{:.2f}".format(3.0 + index * 0.02))
        with open(tim_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")

        summary = self._preview_summary(tmp)
        summary["masts"] = [{"mastName": "M1"}]
        summary["mast_data"] = [{"mastName": "M1", "tim": tim_path}]
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=summary)
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        self.assertTrue(advanced, "预览⑤必须提供「详细设置」入口")
        advanced[0].invoke()

        notebooks = []

        def walk(widget):
            for child in widget.winfo_children():
                if "Notebook" in child.winfo_class():
                    notebooks.append(child)
                walk(child)

        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            walk(dialog)
        settings = [notebook for notebook in notebooks
                    if notebook.tab(0, "text") == "CFD 设置"][0]
        extreme_tab = self.root.nametowidget(settings.tabs()[2])

        def descendants(widget):
            out = []
            for child in widget.winfo_children():
                out.append(child)
                out.extend(descendants(child))
            return out

        widgets = descendants(extreme_tab)
        method_combo = [
            widget for widget in widgets
            if "Combobox" in widget.winfo_class()
            and "五倍风速法（按测风数据）" in [
                str(value) for value in widget.cget("values")]]
        self.assertEqual(len(method_combo), 1)
        method_combo = method_combo[0]
        self.assertEqual(str(method_combo.get()), "五倍风速法（按测风数据）")

        def _row_entry(label_text):
            for row in widgets:
                if not isinstance(row, tk.Frame):
                    continue
                labels = [child for child in row.winfo_children()
                          if isinstance(child, tk.Label)]
                if labels and str(labels[0].cget("text")) == label_text:
                    found = [child for child in row.winfo_children()
                             if isinstance(child, tk.Entry)]
                    if found:
                        return found[0]
            return None

        speed_entry = _row_entry("50 年回归风速（m/s）")
        self.assertIsNotNone(speed_entry)
        result = wew.evaluate_project([{"mastName": "M1", "tim": tim_path}])
        expected = wew.method_value(result, "five_times", gust=False)
        self.assertEqual(str(speed_entry.get()), "{:.1f}".format(expected))
        self.assertEqual(str(speed_entry.cget("state")), "readonly")

        method_combo.set("一年一遇法（按测风数据）")
        method_combo.event_generate("<<ComboboxSelected>>")
        expected_one = wew.method_value(result, "one_year", gust=False)
        self.assertEqual(str(speed_entry.get()), "{:.1f}".format(expected_one))

        method_combo.set("手动输入")
        method_combo.event_generate("<<ComboboxSelected>>")
        self.assertEqual(str(speed_entry.cget("state")), "normal")
        texts = [str(widget.cget("text")) for widget in widgets
                 if isinstance(widget, tk.Label)]
        self.assertTrue(any("取最大值" in text for text in texts), texts)

    def test_extreme_wind_existing_project_with_saved_speed_defaults_manual(self):
        """旧项目已保存人工 50 年风速：默认手动输入，不被五倍法新默认覆盖。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        tim_path = os.path.join(tmp, "M1-180m-tim.txt")
        lines = ["Created 2026/12/14", "",
                 "Date/Time\tSpeed 180 m Test [m/s]"]
        for index in range(600):
            lines.append("2024/01/01 00:00\t{:.2f}".format(3.0 + index * 0.02))
        with open(tim_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")

        method, speed_entry, _tab = self._open_detailed_settings_for_extreme(
            tmp, {"synthesisExtremeWindSpeed": "36.5"},
            [{"mastName": "M1", "tim": tim_path}])
        self.assertEqual(str(method.get()), "手动输入")
        self.assertEqual(str(speed_entry.get()), "36.5")
        self.assertEqual(str(speed_entry.cget("state")), "normal")

    def test_extreme_wind_method_switch_without_data_stays_selected(self):
        """无 TIM 数据时切到五倍法：保持选择、输入框可编辑，不静默弹回手动。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        method, speed_entry, extreme_tab = (
            self._open_detailed_settings_for_extreme(
                tmp, {}, [{"mastName": "M1", "tim": ""}]))
        self.assertEqual(str(method.get()), "手动输入")
        method.set("五倍风速法（按测风数据）")
        method.event_generate("<<ComboboxSelected>>")
        self.assertEqual(str(method.get()), "五倍风速法（按测风数据）")
        self.assertEqual(str(speed_entry.cget("state")), "normal")
        texts = []

        def collect(widget):
            for child in widget.winfo_children():
                if isinstance(child, tk.Label):
                    texts.append(str(child.cget("text")))
                collect(child)

        collect(extreme_tab)
        self.assertTrue(any("未找到可用的测风塔" in text for text in texts),
                        texts)

    def test_detailed_settings_hints_follow_global_notes_switch(self):
        """详细设置页的解释小字默认隐藏，开启总开关后才显示。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        _method, _entry, extreme_tab = (
            self._open_detailed_settings_for_extreme(
                tmp, {}, [{"mastName": "M1", "tim": ""}]))

        def hint_labels(tab):
            labels = []

            def walk(widget):
                for child in widget.winfo_children():
                    if isinstance(child, tk.Label):
                        labels.append(child)
                    walk(child)

            walk(tab)
            return [label for label in labels
                    if "支持小数（如 38.7）" in str(label.cget("text"))
                    or "未找到可用的测风塔" in str(label.cget("text"))]

        hidden = hint_labels(extreme_tab)
        self.assertTrue(hidden, "详细设置页应创建解释小字控件")
        for label in hidden:
            self.assertEqual(str(label.winfo_manager()), "",
                             str(label.cget("text")))

        self._destroy_preview_toplevels()
        self.app._ui_notes_visible = True
        _method, _entry, extreme_tab = (
            self._open_detailed_settings_for_extreme(
                tmp, {}, [{"mastName": "M1", "tim": ""}]))
        shown = hint_labels(extreme_tab)
        self.assertTrue(shown)
        for label in shown:
            self.assertEqual(str(label.winfo_manager()), "pack",
                             str(label.cget("text")))

    def _open_detailed_settings_for_wake(self, tmp, project_params):
        """打开详细设置并返回综合设置页里「计算尾流」下拉。"""
        summary = self._preview_summary(tmp)
        self.app.project_work_dir = tmp
        self.app.project_params = dict(project_params or {})
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=summary)
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        self.assertTrue(advanced, "预览⑤必须提供「详细设置」入口")
        advanced[0].invoke()

        notebooks = []

        def walk(widget):
            for child in widget.winfo_children():
                if "Notebook" in child.winfo_class():
                    notebooks.append(child)
                walk(child)

        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            walk(dialog)
        settings = [notebook for notebook in notebooks
                    if notebook.tab(0, "text") == "CFD 设置"][0]
        syn_tab = self.root.nametowidget(settings.tabs()[1])
        combos = []

        def collect(widget):
            for child in widget.winfo_children():
                if "Combobox" in child.winfo_class():
                    combos.append(child)
                collect(child)

        collect(syn_tab)
        wake = [combo for combo in combos
                if "计算尾流：计算" in [str(v) for v in combo.cget("values")]]
        self.assertEqual(len(wake), 1)
        return wake[0]

    def test_wake_default_compute_migrates_legacy_saved_false(self):
        """旧版默认落盘的 false 不再压住新默认：打开即显示「计算」。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        wake = self._open_detailed_settings_for_wake(
            tmp, {"synthesisComputeWake": "false"})
        self.assertEqual(str(wake.get()), "计算尾流：计算")

        save = [button for button in self._preview_buttons()
                if "保存详细设置" in str(button.cget("text"))]
        self.assertTrue(save)
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("synthesisComputeWake"), "true")
        self.assertNotIn("synthesisComputeWakeExplicit", params)

    def test_wake_explicit_off_is_respected_and_marked(self):
        """用户主动选「不计算」：保存 false + 显式标记，再次打开仍是不计算。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        wake = self._open_detailed_settings_for_wake(tmp, {})
        self.assertEqual(str(wake.get()), "计算尾流：计算")
        wake.set("计算尾流：不计算")
        wake.event_generate("<<ComboboxSelected>>")

        save = [button for button in self._preview_buttons()
                if "保存详细设置" in str(button.cget("text"))]
        self.assertTrue(save)
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("synthesisComputeWake"), "false")
        self.assertEqual(params.get("synthesisComputeWakeExplicit"), "1")

        # 带显式标记的 false 再次打开时保持「不计算」。
        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                dialog.grab_release()
            except Exception:  # noqa: BLE001
                pass
            getattr(dialog, "destroy")()
        wake = self._open_detailed_settings_for_wake(
            tmp, {"synthesisComputeWake": "false",
                  "synthesisComputeWakeExplicit": "1"})
        self.assertEqual(str(wake.get()), "计算尾流：不计算")

    def test_preview_dialog_is_notebook_with_mixed_type_tab(self):
        """P1-4：预览弹窗=页签式，第二个页签是「混排机型/版本」。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._wizard_open_project_preview()
        notebooks = []

        def walk(widget):
            for child in widget.winfo_children():
                if "Notebook" in child.winfo_class():
                    notebooks.append(child)
                walk(child)

        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            walk(dialog)
        preview = [notebook for notebook in notebooks
                   if notebook.tab(0, "text") == "参数与材料"]
        self.assertEqual(len(preview), 1,
                         [notebook.tab(0, "text") for notebook in notebooks])
        tabs = [preview[0].tab(index, "text")
                for index in range(preview[0].index("end"))]
        self.assertEqual(tabs, ["参数与材料", "🛠 详细设置", "混排机型/版本"])

    def test_detailed_tab_embeds_settings_without_popup(self):
        """「🛠 详细设置」页签直接内嵌 CFD/综合/极风，不再弹第二个窗口。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._wizard_open_project_preview()

        notebooks = []

        def walk(widget):
            for child in widget.winfo_children():
                if "Notebook" in child.winfo_class():
                    notebooks.append(child)
                walk(child)

        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            walk(dialog)
        preview = [nb for nb in notebooks if nb.tab(0, "text") == "参数与材料"][0]
        tab_detailed = self.root.nametowidget(preview.tabs()[1])

        nested = []
        buttons = []

        def collect(widget):
            for child in widget.winfo_children():
                if "Notebook" in child.winfo_class():
                    nested.append(child)
                if isinstance(child, tk.Button):
                    buttons.append(str(child.cget("text")))
                collect(child)

        collect(tab_detailed)
        self.assertEqual(len(nested), 1)
        self.assertEqual(
            [nested[0].tab(i, "text") for i in range(nested[0].index("end"))],
            ["CFD 设置", "综合设置", "极风设置"])
        self.assertIn("保存详细设置", buttons)
        self.assertNotIn("再次打开详细设置…", buttons)

        def _adv_dialogs():
            out = []
            for w in self.root.winfo_children():
                if isinstance(w, tk.Toplevel):
                    try:
                        if "详细设置 — CFD / 综合 / 极风" in str(w.title()):
                            out.append(w)
                    except Exception:
                        pass
            return out

        # 切到该页签只是展示内嵌内容，不再弹 Toplevel
        preview.select(1)
        self.root.update()
        self.assertEqual(_adv_dialogs(), [])

    def test_outer_save_persists_embedded_advanced_edits_in_one_click(self):
        """内嵌详细设置与外层保存同窗：只点「保存并用于构建」也要落详细设置。

        2026-12-10 反馈：页签里改了详细设置后，还要先点页签内「保存详细设置」、
        再点外层「保存并用于构建」，等于两次保存。外层保存现在一并收集页签值。
        """
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.wizard_db_var.set("")
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._wizard_open_project_preview()

        # 在「CFD 设置」页把「天空顶高度 ZSkyMax」改成 999，但**不点**页签内的
        # 「保存详细设置」，直接点外层「保存并用于构建」。
        entry = None
        for label in self._dialog_widgets(tk.Label):
            if str(label.cget("text")) == "天空顶高度 ZSkyMax":
                for child in label.master.winfo_children():
                    if isinstance(child, tk.Entry):
                        entry = child
                        break
        self.assertIsNotNone(entry)
        entry.delete(0, tk.END)
        entry.insert(0, "999")

        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        self.assertEqual(len(save), 1)
        save[0].invoke()

        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("cfdSkyMax"), "999")
        self._close_dialogs()

    def test_advanced_dialog_rebuilds_when_project_changes(self):
        """详细设置窗只复用同一项目；换项目必须重建，避免保存写进上一个工程。"""
        first = tempfile.mkdtemp()
        second = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, first, True)
        self.addCleanup(shutil.rmtree, second, True)
        summary = self._preview_summary(first)

        def _adv_dialogs():
            out = []
            for w in self.root.winfo_children():
                if isinstance(w, tk.Toplevel):
                    try:
                        if "详细设置 — CFD / 综合 / 极风" in str(w.title()):
                            out.append(w)
                    except Exception:
                        pass
            return out

        first_dialog = self.app._wizard_open_advanced_settings(first, summary, {})
        self.root.update()
        self.assertEqual(len(_adv_dialogs()), 1)
        self.assertIs(
            self.app._wizard_open_advanced_settings(first, summary, {}),
            first_dialog)

        second_dialog = self.app._wizard_open_advanced_settings(second, summary, {})
        self.root.update()
        self.assertIsNot(second_dialog, first_dialog)
        self.assertFalse(bool(first_dialog.winfo_exists()))
        self.assertEqual(len(_adv_dialogs()), 1)

        getattr(second_dialog, "destroy")()
        self.root.update()
        self.assertIsNone(getattr(self.app, "_wizard_advanced_dialog", None))
        self.assertIsNone(
            getattr(self.app, "_wizard_advanced_dialog_work_dir", None))

    def test_mixed_tab_hides_writer_contract_note_when_ui_notes_off(self):
        """uiNotesVisible=False（默认）时混排页签不出现「写者契约」小字；开启后出现。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))

        def _find_contract_labels():
            found = []

            def walk(widget):
                for child in widget.winfo_children():
                    if isinstance(child, tk.Label) and "写者契约" in str(child.cget("text")):
                        found.append(child)
                    walk(child)

            for dialog in [w for w in self.root.winfo_children()
                           if isinstance(w, tk.Toplevel)]:
                walk(dialog)
            return found

        self.app._ui_notes_visible = False
        self.app._wizard_open_project_preview()
        self.assertEqual(_find_contract_labels(), [])
        self._destroy_preview_toplevels()

        self.app._ui_notes_visible = True
        self.app._wizard_open_project_preview()
        self.assertEqual(len(_find_contract_labels()), 1)

    def test_advanced_settings_clears_stale_extreme_reference(self):
        """旧 params 里的极风参照塔不在本项目：打开弹窗即清除并显式告警，保存回落第一塔。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {"synthesisExtremeWindReference": "W2512960"}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        self.assertTrue(advanced)
        advanced[0].invoke()
        labels = []

        def walk(widget):
            for child in widget.winfo_children():
                if "Label" in child.winfo_class():
                    labels.append(str(child.cget("text")))
                walk(child)

        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            walk(dialog)
        self.assertTrue(any("W2512960" in text and "已清除" in text for text in labels),
                        labels)
        save = [button for button in self._preview_buttons()
                if "保存详细设置" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("synthesisExtremeWindReference"), "M1")
        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                dialog.grab_release()
            except Exception:
                pass
            getattr(dialog, "destroy")()

    def test_param_overrides_forward_element_config_lists(self):
        """元素配置人工清单 → 工作簿 override：列表原样转发，空清单不传（=默认全量）。"""
        overrides = self.app._wizard_param_overrides({
            "synthesisNomappingElements": ["M1", "J1"],
            "synthesisMappingElements": ["M1", "J1", "Mapping(1)"],
        })
        self.assertEqual(overrides["synthesis_nomapping_elements"], ["M1", "J1"])
        self.assertEqual(overrides["synthesis_mapping_elements"],
                         ["M1", "J1", "Mapping(1)"])
        empty = self.app._wizard_param_overrides({
            "synthesisNomappingElements": [], "synthesisMappingElements": [],
        })
        self.assertNotIn("synthesis_nomapping_elements", empty)
        self.assertNotIn("synthesis_mapping_elements", empty)

    def test_advanced_settings_element_picker_writes_config_lists(self):
        """详细设置 → 综合 → 选择元素：清单落 project.params.json（Mapping 带绘图 label）。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        points = [{"name": "M1", "category": "CFT"},
                  {"name": "J1", "category": "JWD"}]
        with patch.object(wp, "collect_points", return_value=points):
            self.app._wizard_open_project_preview()
            advanced = [button for button in self._preview_buttons()
                        if "详细设置" in str(button.cget("text"))]
            self.assertTrue(advanced)
            advanced[0].invoke()
            pick = [button for button in self._preview_buttons()
                    if "选择元素" in str(button.cget("text"))]
            self.assertTrue(pick, "详细设置 → 综合设置应有「选择元素…」")
            pick[0].invoke()
            listboxes = []

            def walk(widget):
                for child in widget.winfo_children():
                    if isinstance(child, tk.Listbox):
                        listboxes.append(child)
                    walk(child)

            pickers = []

            def find_toplevels(widget):
                for child in widget.winfo_children():
                    if isinstance(child, tk.Toplevel):
                        pickers.append(child)
                    find_toplevels(child)

            for widget in self.root.winfo_children():
                find_toplevels(widget)
            pickers = [w for w in pickers if "元素配置" in str(w.title())]
            self.assertEqual(len(pickers), 1)
            walk(pickers[0])
            self.assertEqual(len(listboxes), 2)
            nom_list, map_list = listboxes
            nom_list.selection_clear(0, tk.END)
            nom_list.selection_set(0)            # M1
            map_list.selection_clear(0, tk.END)
            map_list.selection_set(0)            # M1
            map_list.selection_set(2)            # Mapping(1)（绘图元素）
            confirm = [button for button in self._preview_buttons()
                       if str(button.cget("text")) == "确定"]
            self.assertTrue(confirm)
            confirm[0].invoke()
            save = [button for button in self._preview_buttons()
                    if "保存详细设置" in str(button.cget("text"))]
            save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("synthesisNomappingElements"), ["M1"])
        self.assertEqual(params.get("synthesisMappingElements"),
                         ["M1", "Mapping(1)"])
        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                dialog.grab_release()
            except Exception:
                pass
            getattr(dialog, "destroy")()

    def test_preview_scan_without_db_only_prompts(self):
        """没填目标库时点扫描：只提示，不起扫描线程、不碰库。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app.wizard_db_var.set("")
        self.app._wizard_open_project_preview()
        scan = [button for button in self._preview_buttons()
                if "扫描资料库" in str(button.cget("text"))]
        self.assertTrue(scan)
        scan[0].invoke()
        kinds = [call.args[0] for call in self.app._datalayer_dlg.call_args_list]
        self.assertIn("showinfo", kinds)
        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                dialog.grab_release()
            except Exception:
                pass
            getattr(dialog, "destroy")()

    def test_wizard_goto_fix_maps_sheet_to_simple_section(self):
        self.app._wizard_last_failed_sheet = "roughness"
        self.app._wizard_goto_fix()
        self.app._switch_ui_mode.assert_called_once_with(
            "simple", focus_section="terrain")

    def test_resume_dispatch_state_reads_previous_manifest(self):
        """续跑只认 manifest 里真实派发过的作业（cfd/wra 分开）。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "excel_build_manifest.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"compute": {"jobs": {"cfd": {"1": {}}}}}, fh)
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_resume_dispatch_state(tmp), (True, False))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"compute": {"jobs": {"cfd": {"1": {}}, "wra": {"2": {}}}}}, fh)
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_resume_dispatch_state(tmp), (True, True))
        # 跳过等待 Mapping 时后台作业记在 jobs.mapping：也算综合已派发，续跑不重发。
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"compute": {"jobs": {"mapping": {"3": {}}}}}, fh)
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_resume_dispatch_state(tmp), (False, True))
        # 没有 manifest / 坏 JSON / 空目录 → 按未派发处理，不误跳过发送。
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_resume_dispatch_state(
                os.path.join(tmp, "nope")), (False, False))
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_resume_dispatch_state(""), (False, False))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_resume_dispatch_state(tmp), (False, False))

    def test_out_dir_defaults_to_project_04wt_and_keeps_manual(self):
        """高级选项输出目录：自动落到 <项目>/04-WT输出；手填路径不被覆盖。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app._wizard_out_auto_value = ""
        self.app.wizard_out_var.set("")
        self.app._wizard_sync_out_dir_default()
        self.assertEqual(self.app.wizard_out_var.get(),
                         os.path.join(tmp, "04-WT输出"))
        # 自动值跟随项目切换
        tmp2 = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp2, True)
        self.app.project_work_dir = tmp2
        self.app._wizard_sync_out_dir_default()
        self.assertEqual(self.app.wizard_out_var.get(),
                         os.path.join(tmp2, "04-WT输出"))
        # 人工路径保持不变
        manual = os.path.join(tmp, "my-output")
        self.app.wizard_out_var.set(manual)
        self.app._wizard_sync_out_dir_default()
        self.assertEqual(self.app.wizard_out_var.get(), manual)
        # 清除项目：自动值归零，人工值保留
        self.app.project_work_dir = ""
        self.app._wizard_out_auto_value = os.path.join(tmp2, "04-WT输出")
        self.app.wizard_out_var.set(os.path.join(tmp2, "04-WT输出"))
        self.app._wizard_sync_out_dir_default()
        self.assertEqual(self.app.wizard_out_var.get(), "")
        self.app.wizard_out_var.set(manual)
        self.app._wizard_sync_out_dir_default()
        self.assertEqual(self.app.wizard_out_var.get(), manual)

    def test_resume_after_failure_reuses_skip_and_dispatch_state(self):
        """失败后续跑：同库/同产物目录、vault/turbine=skip、已派发作业不重发。"""
        from pathlib import Path

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        (Path(tmp) / "excel_build_manifest.json").write_text(
            json.dumps({"compute": {"jobs": {"cfd": {"1": {}}}}}), encoding="utf-8")
        self.app.project_work_dir = tmp
        self.app._wizard_last_db = "MUPLocalDb_x_verify"
        self.app._wizard_last_out_dir = tmp
        self.app._wizard_last_allow_prod = False
        self.app._excel_chain_running = False
        self.app._wizard_preparing = False
        self.app._wizard_launch_chain = MagicMock()
        self.app._wizard_resume_after_failure()
        self.app._wizard_launch_chain.assert_called_once_with(
            "MUPLocalDb_x_verify", allow_prod=False,
            vault_on_existing="skip", turbine_on_existing="skip",
            resume=True, resume_skip_cfd=True, resume_skip_wra=False)
        self.assertEqual(self.app.wizard_out_var.get(), tmp)

    def test_resume_with_internal_dir_layout_restores_deliver_root(self):
        """2026-12-08 文件隔离：manifest 在 `<交付目录>/_链路中间` 时，续跑要把
        wizard_out_var 还原成交付目录，不能把 `_链路中间` 当交付目录再套一层。"""
        from pathlib import Path

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        internal = Path(tmp) / WT_Launcher.LauncherApp.CHAIN_INTERNAL_DIRNAME
        internal.mkdir()
        (internal / "excel_build_manifest.json").write_text(
            json.dumps({"compute": {"jobs": {"cfd": {"1": {}}}}}), encoding="utf-8")
        self.app.project_work_dir = tmp
        self.app._wizard_last_db = "MUPLocalDb_x_verify"
        self.app._wizard_last_out_dir = str(internal)
        self.app._wizard_last_deliver_dir = ""
        self.app._wizard_last_allow_prod = False
        self.app._excel_chain_running = False
        self.app._wizard_preparing = False
        self.app._wizard_launch_chain = MagicMock()
        self.app._wizard_resume_after_failure()
        self.assertEqual(self.app.wizard_out_var.get(), tmp)
        self.app._wizard_launch_chain.assert_called_once()
        self.assertTrue(self.app._wizard_launch_chain.call_args.kwargs["resume_skip_cfd"])

    def test_resume_without_previous_run_prompts_and_does_not_start(self):
        self.app._wizard_last_db = ""
        self.app._wizard_launch_chain = MagicMock()
        self.app._wizard_resume_after_failure()
        self.app._wizard_launch_chain.assert_not_called()
        self.assertIn("showinfo",
                      [call.args[0] for call in self.app._datalayer_dlg.call_args_list])

    def test_simple_chain_prod_prepare_requires_usable_and_confirmed(self):
        """分步/高级参数链写主库：库不可用拒绝且不弹确认；可用则逐字确认一次。"""
        app = self.app
        app._wizard_db_health = MagicMock(
            return_value={"state": "missing", "message": "主库不存在"})
        app._wizard_confirm_prod_write = MagicMock(return_value=True)
        app.wizard_dry_run_var.set(False)
        self.assertFalse(app._simple_chain_prod_prepare("t", "MUPLocalDb"))
        app._wizard_confirm_prod_write.assert_not_called()

        app._wizard_db_health = MagicMock(return_value={"state": "usable"})
        app._wizard_prod_session_grant_for = MagicMock(return_value=None)
        app._wizard_grant_prod_session = MagicMock()
        self.assertTrue(app._simple_chain_prod_prepare("t", "MUPLocalDb"))
        app._wizard_confirm_prod_write.assert_called_once()
        app._wizard_grant_prod_session.assert_called_once_with("MUPLocalDb")
        self.assertEqual(app._wizard_prod_confirmed_for, "MUPLocalDb")

        # 试运行（apply 未勾选）不写库：可用即放行，不要求逐字确认、不记确认标记。
        app._wizard_confirm_prod_write.reset_mock()
        app._wizard_prod_confirmed_for = ""
        self.assertTrue(app._simple_chain_prod_prepare(
            "t", "MUPLocalDb", dry_run=True))
        app._wizard_confirm_prod_write.assert_not_called()
        self.assertEqual(app._wizard_prod_confirmed_for, "")

    def test_after_health_empty_db_never_starts(self):
        self.app._wizard_create_then_start = MagicMock()
        self.app._wizard_launch_chain = MagicMock()
        self.app._wizard_after_health("x_verify", {"state": "empty", "message": "空壳"})
        self.app._wizard_create_then_start.assert_not_called()
        self.app._wizard_launch_chain.assert_not_called()

    def test_after_health_usable_starts_chain(self):
        self.app._wizard_create_then_start = MagicMock()
        self.app._wizard_launch_chain = MagicMock()
        self.app._excel_chain_running = False
        self.app._wizard_after_health("x_verify", {"state": "usable", "message": "可用"})
        self.app._wizard_launch_chain.assert_called_once_with("x_verify")

    def test_after_health_missing_declined_creates_nothing(self):
        self.app._wizard_create_then_start = MagicMock()
        self.app._wizard_launch_chain = MagicMock()
        self.app._datalayer_dlg = MagicMock(return_value=False)
        self.app._wizard_after_health("x_verify", {"state": "missing", "message": "不存在"})
        self.app._wizard_create_then_start.assert_not_called()
        self.app._wizard_launch_chain.assert_not_called()

    def test_db_health_prod_requires_explicit_switch(self):
        app = self.app
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=True), \
                patch.object(WT_Launcher.LauncherApp, "_copy_db_identity_count", return_value=3):
            blocked = app._wizard_db_health("MUPLocalDb")
            allowed = app._wizard_db_health("MUPLocalDb", allow_prod=True)
        self.assertEqual(blocked["state"], "invalid")
        self.assertTrue(blocked["prod"])
        self.assertIn("允许写入主库", blocked["message"])
        self.assertEqual(allowed["state"], "usable")
        self.assertTrue(allowed["prod"])
        self.assertIn("主库", allowed["message"])

    def test_after_health_prod_missing_never_creates(self):
        self.app._wizard_create_then_start = MagicMock()
        self.app._wizard_launch_chain = MagicMock()
        self.app._excel_chain_running = False
        self.app._wizard_after_health(
            "MUPLocalDb", {"state": "missing", "message": "不存在", "prod": True},
            allow_prod=True)
        self.app._wizard_create_then_start.assert_not_called()
        self.app._wizard_launch_chain.assert_not_called()

    def _prep_prod_launch(self, tmp):
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app.wizard_site_var.set("")
        self.app.wizard_out_var.set("")
        self.app.wizard_vault_var.set("")
        self.app.wizard_dry_run_var.set(False)
        self.app.wizard_skip_synthesis_var.set(True)
        self.app._wizard_prod_confirmed_for = ""

    def test_launch_chain_prod_requires_confirmation_token(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self._prep_prod_launch(tmp)
        self.app.wizard_vault_var.set(tmp)
        self.app._wizard_launch_chain("MUPLocalDb", allow_prod=True)
        self.app._excel_chain_start.assert_not_called()
        self.assertTrue(any(call.args[0] == "showerror"
                            for call in self.app._datalayer_dlg.call_args_list))

    def test_launch_chain_prod_requires_existing_vault(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self._prep_prod_launch(tmp)
        self.app._wizard_prod_confirmed_for = "MUPLocalDb"
        missing_vault = os.path.join(tmp, "missing-vault")
        self.app.wizard_vault_var.set(missing_vault)
        with patch("mup_paths.production_vault_root", return_value=""):
            self.app._wizard_launch_chain("MUPLocalDb", allow_prod=True)
        self.app._excel_chain_start.assert_not_called()
        self.assertFalse(os.path.isdir(missing_vault))

    def test_launch_chain_prod_passes_allow_prod_and_vault(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self._prep_prod_launch(tmp)
        self.app._wizard_prod_confirmed_for = "MUPLocalDb"
        self.app.wizard_vault_var.set(tmp)
        self.app._wizard_launch_chain("MUPLocalDb", allow_prod=True)
        self.app._excel_chain_start.assert_called_once()
        params = self.app._excel_chain_start.call_args[0][1]
        self.assertTrue(params["allow_prod"])
        self.assertTrue(params["apply"])
        self.assertEqual(params["vault_root"], tmp)

    def test_chain_worker_prod_never_creates_vault(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        xlsx = os.path.join(tmp, "book.xlsx")
        with open(xlsx, "wb") as stream:
            stream.write(b"x")
        missing_vault = os.path.join(tmp, "vault")
        logs = []
        with patch("mup_excel_build.run_chain") as run:
            code, _manifest = self.app._excel_chain_worker(
                {"xlsx": xlsx, "mode": "run", "db": "MUPLocalDb",
                 "out_dir": os.path.join(tmp, "out"), "apply": True,
                 "allow_prod": True, "vault_root": missing_vault},
                lambda message, tag=None: logs.append((message, tag)))
        run.assert_not_called()
        self.assertEqual(code, 2)
        self.assertFalse(os.path.isdir(missing_vault))
        self.assertTrue(any("不会自动创建" in message for message, _ in logs), logs)

    def test_chain_worker_passes_allow_prod(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        xlsx = os.path.join(tmp, "book.xlsx")
        with open(xlsx, "wb") as stream:
            stream.write(b"x")
        with patch("mup_excel_build.run_chain",
                   return_value={"ok": True, "steps": []}) as run:
            code, _manifest = self.app._excel_chain_worker(
                {"xlsx": xlsx, "mode": "run", "db": "MUPLocalDb",
                 "out_dir": os.path.join(tmp, "out"), "apply": True,
                 "allow_prod": True, "vault_root": tmp},
                lambda message, tag=None: None)
        self.assertEqual(code, 0)
        self.assertTrue(run.call_args.kwargs["allow_prod"])

    def test_chain_worker_forwards_export_output_dir_as_deliver_dir(self):
        """2026-12-08 文件隔离：生成工作簿时导出行 output-dir 固定为交付目录，
        与 run_chain 的链路中间件目录（out_dir）分开，避免与 m1/m4/m10 混放。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        xlsx = os.path.join(tmp, "_链路中间", "book.xlsx")
        os.makedirs(os.path.dirname(xlsx))
        with open(xlsx, "wb") as stream:
            stream.write(b"x")
        deliver = os.path.join(tmp, "04-WT输出")
        os.makedirs(deliver)
        fill_result = MagicMock(ok=True, warnings=[], missing=[], errors=[],
                                rows={}, workbook_path=xlsx)
        with patch("mup_project_excel_fill.build_workbook",
                   return_value=fill_result) as build, \
                patch("mup_excel_build.run_chain",
                      return_value={"ok": True, "steps": []}):
            code, _manifest = self.app._excel_chain_worker(
                {"xlsx": xlsx, "mode": "build", "db": "MUPLocalDb_x_verify",
                 "out_dir": os.path.dirname(xlsx), "deliver_dir": deliver,
                 "work_dir": tmp, "template": os.path.join(tmp, "t.xlsx"),
                 "apply": False, "send_synthesis": True},
                lambda message, tag=None: None)
        self.assertEqual(code, 0)
        overrides = build.call_args.kwargs["overrides"]
        self.assertEqual(overrides["export_output_dir"], deliver)

    def test_copy_db_build_refuses_production_name(self):
        ok, message = WT_Launcher.LauncherApp._copy_db_build("MUPLocalDb")
        self.assertFalse(ok)
        self.assertIn("拒绝建库", message)
        self.assertIn("MUPLocalDb", message)

    def test_excel_chain_start_refuses_concurrent_chain(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app._excel_chain_running = True
        app._append_log = MagicMock()
        app._datalayer_dlg = MagicMock()
        self.assertFalse(app._excel_chain_start("t", {}))
        app._datalayer_dlg.assert_called_once()

    def test_datalayer_plain_site_summary(self):
        res = _DummyResult(True, {"plan": {"name": "DEMO", "case_id": "1234567890"}})
        text = self.app._datalayer_plain_summary("_site_import_running", res)
        self.assertIn("站点「DEMO」", text)
        self.assertIn("1 个工况", text)
        self.assertIn("MUP", text)

    def test_datalayer_plain_empty_data_is_silent(self):
        self.assertEqual(
            self.app._datalayer_plain_summary("_element_import_running", _DummyResult(True, {})),
            "")

    # ── W15-B：预览⑤有效值 / 详细设置默认值 / 风向步长 ──────────────
    def _dialog_widgets(self, widget_type):
        found = []

        def walk(widget):
            for child in widget.winfo_children():
                if isinstance(child, widget_type):
                    found.append(child)
                walk(child)

        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            walk(dialog)
        return found

    def _close_dialogs(self):
        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                dialog.grab_release()
            except Exception:
                pass
            getattr(dialog, "destroy")()

    def _summary_with_turbine(self, tmp, **extra):
        summary = self._preview_summary(tmp)
        summary.update(extra)
        return summary

    def test_preview_editable_defaults_are_effective_values(self):
        """预览⑤输入框直接填解析值/默认值；保存只落操作项，解析值保持动态。

        解析值（粗糙度 source/索引、地形名、EPSG、机型、Cp）预填只是展示：
        写进 project.params.json 会冻结本次解析，换 tif/补放本地粗糙度栅格后
        旧值会压住新识别结果。
        """
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        summary = self._summary_with_turbine(
            tmp, roughness_index="ROUGH_IDX.txt", terrain_name="北区地形",
            terrain_epsg="4532", turbine_type="WT5000D220",
            cp_version="A.4-Cp0.409")
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(return_value=summary)
        self.app._wizard_open_project_preview()
        shown = [str(entry.get() or "") for entry in self._dialog_widgets(tk.Entry)]
        for expected in ("4", "1", "100", "ROUGH_IDX.txt", "北区地形",
                         "4532", "WT5000D220", "A.4-Cp0.409"):
            self.assertIn(expected, shown)
        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        self.assertTrue(save)
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("cfdThreads"), "4")
        self.assertEqual(params.get("synthesisParallelCore"), "1")
        self.assertEqual(params.get("mappingStep"), "100")
        for key in ("roughnessSource", "roughnessIndexFile", "terrainName",
                    "targetEpsg", "turbineType", "cpVersion"):
            self.assertNotIn(key, params)
        self._close_dialogs()

    def test_preview_file_type_library_roughness_defaults_esa2020_and_persists(self):
        """库内文件型粗糙度：默认显示 ESA2020.txt，保存时必须显式落盘。

        填充器的库内分支只认显式 index-file（不套解析默认值）；如果界面显示但
        未落盘，运行时会报“未给 index-file”（内网 2026-12-10 实测）。
        """
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.wizard_db_var.set("")
        self.app.project_params = {
            "roughnessLayers": [{
                "kind": "library", "selector": "CLC100m_2018",
                "title": "CLC100m 2018", "file_kind": "file",
            }],
        }
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._wizard_open_project_preview()

        shown = [str(entry.get() or "") for entry in self._dialog_widgets(tk.Entry)]
        self.assertIn("ESA2020.txt", shown)

        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("roughnessIndexFile"), "ESA2020.txt")
        self.assertEqual(params["roughnessLayers"][0]["selector"], "CLC100m_2018")
        self._close_dialogs()

    def test_preview_library_index_selection_persists_even_if_equals_default(self):
        """库内索引选择框回填后保存 → 显式落盘（即使名字等于默认 ESA2020.txt）。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.wizard_db_var.set("")
        self.app.project_params = {
            "roughnessLayers": [{
                "kind": "library", "selector": "CLC100m_2018",
                "title": "CLC100m 2018", "file_kind": "file",
            }],
        }
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._wizard_open_project_preview()

        index_entries = [entry for entry in self._dialog_widgets(tk.Entry)
                         if str(entry.get() or "").strip() == "ESA2020.txt"]
        self.assertTrue(index_entries)
        index_entries[0].delete(0, tk.END)
        index_entries[0].insert(0, "CLC2018.txt")

        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("roughnessIndexFile"), "CLC2018.txt")
        self._close_dialogs()

    def test_preview_ogc_only_library_roughness_keeps_index_empty(self):
        """OGC 流库内层由官方 ini 自动配对：不强制写索引，保持可留空。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.wizard_db_var.set("")
        self.app.project_params = {
            "roughnessLayers": [{
                "kind": "library", "selector": "OGC_ROUGH",
                "title": "OGC 粗糙度", "file_kind": "ogc",
            }],
        }
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._preview_summary(tmp))
        self.app._wizard_open_project_preview()

        saved = [button for button in self._preview_buttons()
                 if "保存并用于构建" in str(button.cget("text"))]
        saved[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertNotIn("roughnessIndexFile", params)
        self._close_dialogs()

    def test_preview_edited_parsed_value_persists(self):
        """人工改解析值字段才写覆盖；清空则删键回到解析。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        summary = self._summary_with_turbine(tmp, terrain_name="北区地形")
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(return_value=summary)
        self.app._wizard_open_project_preview()
        entries = [entry for entry in self._dialog_widgets(tk.Entry)
                   if str(entry.get() or "").strip() == "北区地形"]
        self.assertTrue(entries, "地形名称输入框应预填解析值")
        entries[0].delete(0, tk.END)
        entries[0].insert(0, "人工地形")
        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("terrainName"), "人工地形")
        self._close_dialogs()

    def test_preview_blank_entry_save_deletes_override(self):
        """清空某格再保存 = 删除该覆盖，回到解析值/默认值。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {"cfdThreads": "8", "turbineType": "OVERRIDE"}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp))
        self.app._wizard_open_project_preview()
        entries = [entry for entry in self._dialog_widgets(tk.Entry)
                   if str(entry.get() or "").strip() == "8"]
        self.assertTrue(entries, "CFD 核数输入框应预填已保存的 8")
        entries[0].delete(0, tk.END)
        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertNotIn("cfdThreads", params)
        self.assertEqual(params.get("turbineType"), "OVERRIDE")
        self._close_dialogs()

    def test_preview_has_turbine_library_picker(self):
        """W19：预览⑤机型库是「机型 → 版本」两级列表 + 检索 + 清除选择。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp))
        self.app._wizard_open_project_preview()
        listboxes = self._dialog_widgets(tk.Listbox)
        self.assertGreaterEqual(len(listboxes), 2, "机型/版本两级列表都应存在")
        button_texts = [str(button.cget("text")) for button in self._preview_buttons()]
        self.assertTrue(any("清除选择（回到 .wtg）" in text for text in button_texts),
                        button_texts)
        self.assertTrue(any(text.strip() == "检索" for text in button_texts), button_texts)
        self._close_dialogs()

    def test_preview_library_selection_persists_source_and_ids(self):
        """W19：机型库两级列表选定后保存 → 机型/版本名 + 来源标记与 Id 一起落盘。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(
                tmp, turbine_type="WT5000D220", cp_version="A.4-Cp0.409"))
        self.app._wizard_open_project_preview()
        # 真实路径是 Listbox 回调「写状态 + 填两个输入框 + 提示」；这里复现同一结果
        # （只给状态不给输入框 = 页面文字与所选不一致，保存会按手改覆盖处理）。
        self.app._wizard_library_selection = wwd.library_selection_params(
            "WT6250D220-Test", "Cp0.429", db="MUPLocalDb_verify",
            type_id="type-1", version_id="ver-1")
        for old, new in (("WT5000D220", "WT6250D220-Test"),
                         ("A.4-Cp0.409", "Cp0.429")):
            field = [entry for entry in self._dialog_widgets(tk.Entry)
                     if str(entry.get() or "").strip() == old]
            self.assertTrue(field, "输入框应预填 {} 供回填".format(old))
            field[0].delete(0, tk.END)
            field[0].insert(0, new)
        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("turbineSource"), "library")
        self.assertEqual(params.get("turbineType"), "WT6250D220-Test")
        self.assertEqual(params.get("cpVersion"), "Cp0.429")
        self.assertEqual(params.get("turbineTypeId"), "type-1")
        self.assertEqual(params.get("turbineVersionId"), "ver-1")
        self.assertEqual(params.get("turbineSourceDb"), "MUPLocalDb_verify")
        overrides = WT_Launcher.LauncherApp._wizard_param_overrides(params)
        self.assertEqual(overrides["turbine_source"], "library")
        self.assertEqual(overrides["turbine_type_id"], "type-1")
        self.assertEqual(overrides["turbine_version_id"], "ver-1")
        self._close_dialogs()

    def test_preview_library_selection_persists_when_names_equal_wtg_baseline(self):
        """库内机型名/版本与 .wtg 解析值相同时，保存仍必须整组落盘。

        与粗糙度索引不是同一条路径：机型库选择由 ``_wizard_library_selection``
        在保存时整组 ``update``，不经过 ``preview_override_values`` 的“与基线
        相同 = 未改”判定。本测试锁住这一点，防止以后改回按覆盖值保存而静默丢键。
        """
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(
                tmp, turbine_type="WT5000D220", cp_version="A.4-Cp0.409"))
        self.app._wizard_open_project_preview()
        # 选中库内同名机型/版本：输入框内容与解析基线完全一致、不做任何编辑。
        self.app._wizard_library_selection = wwd.library_selection_params(
            "WT5000D220", "A.4-Cp0.409", db="MUPLocalDb_verify",
            type_id="type-1", version_id="ver-1")
        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("turbineSource"), "library")
        self.assertEqual(params.get("turbineType"), "WT5000D220")
        self.assertEqual(params.get("cpVersion"), "A.4-Cp0.409")
        self.assertEqual(params.get("turbineTypeId"), "type-1")
        self.assertEqual(params.get("turbineVersionId"), "ver-1")
        self._close_dialogs()

    def test_preview_clear_library_selection_removes_whole_group(self):
        """清除库内选择 → 整组键删除（含机型/版本名），回到 .wtg 解析。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {
            "turbineSource": "library", "turbineType": "LIB-T",
            "cpVersion": "v1", "turbineTypeId": "t-1",
            "turbineVersionId": "ver-1", "turbineSourceDb": "db_verify",
        }
        self.assertTrue(wwd.library_selection_active(self.app.project_params))
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(
                tmp, turbine_type="WT5000D220", cp_version="A.4-Cp0.409"))
        self.app._wizard_open_project_preview()
        # 预览打开时已记住库内选择（保存不动它就必须原样保留）
        self.assertIsNotNone(getattr(self.app, "_wizard_library_selection", None))
        # 模拟「清除选择（回到 .wtg）」按钮：清状态（真实按钮还会把输入框复位）
        self.app._wizard_library_selection = None
        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        for key in wwd.TURBINE_LIBRARY_KEYS:
            self.assertNotIn(key, params, key)
        self._close_dialogs()

    def test_preview_apply_button_persists_library_selection_immediately(self):
        """「应用选择」立即写 project.params.json，不必再点保存/关窗口。"""
        import mup_turbine_library as mtl
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app.wizard_db_var.set("MUPLocalDb_demo_verify")
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(
                tmp, turbine_type="WT5000D220", cp_version="A.4-Cp0.409"))
        entry = mtl.TurbineEntry(
            id="type-9", name="WT10000D230C5",
            versions=[mtl.TurbineVersion(
                name="A.5-Cp0.429", id="ver-9", curve_rows=1,
                thrust_rows=1, has_version_row=True)])
        result = MagicMock()
        result.ok = True
        result.message = "OK"
        result.data = {"db": "MUPLocalDb_demo_verify", "entries": [entry]}

        class _InlineThread:
            def __init__(self, *args, target=None, **kwargs):
                self._target = target

            def start(self):
                if self._target is not None:
                    self._target()

        with patch.object(mtl, "scan", return_value=result), \
                patch("WT_Launcher.threading.Thread", _InlineThread):
            self.app._wizard_open_project_preview()
            self.root.update()
            listboxes = self._dialog_widgets(tk.Listbox)
            library_lists = [
                lb for lb in listboxes
                if {"机型", "版本"} <= {
                    str(child.cget("text"))
                    for child in lb.master.winfo_children()
                    if isinstance(child, tk.Label)}]
            self.assertEqual(len(library_lists), 2, "机型/版本两级列表应成对")
            type_list, version_list = library_lists
            self.assertEqual(type_list.size(), 1)
            type_list.selection_set(0)
            type_list.event_generate("<<ListboxSelect>>", when="now")
            self.root.update()
            self.assertEqual(version_list.size(), 1)
            version_list.selection_set(0)
            version_list.event_generate("<<ListboxSelect>>", when="now")
            self.root.update()
            self.assertEqual(version_list.curselection(), (0,))
            apply_btn = [button for button in self._preview_buttons()
                         if "应用选择" in str(button.cget("text"))]
            self.assertTrue(apply_btn)
            apply_btn[0].invoke()
            self.root.update()
            texts = [str(widget.cget("text")) for widget in
                     self._dialog_widgets(tk.Label)]
            self.assertFalse([text for text in texts if text.startswith("先在列表")],
                             [text for text in texts if text][-12:])
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("turbineSource"), "library")
        self.assertEqual(params.get("turbineType"), "WT10000D230C5")
        self.assertEqual(params.get("cpVersion"), "A.5-Cp0.429")
        self.assertEqual(params.get("turbineTypeId"), "type-9")
        self.assertEqual(params.get("turbineVersionId"), "ver-9")
        # 内存也同步：用户马上点「开始全链构建」时走同一份参数。
        self.assertEqual(self.app.project_params.get("turbineType"),
                         "WT10000D230C5")
        self._close_dialogs()

    def test_preview_clear_button_restores_parsed_values_immediately(self):
        """「清除选择」必须立刻把机型/Cp 版本退到 .wtg 解析值并落盘。

        旧实现用 defaults 复位：defaults 会优先取已保存的库内机型名，点清除后
        名字看起来没变。这里直接点真实按钮，核对输入框与 project.params.json。
        """
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {
            "turbineSource": "library", "turbineType": "LIB-T",
            "cpVersion": "LIB-V1", "turbineTypeId": "t-1",
            "turbineVersionId": "ver-1", "turbineSourceDb": "db_verify",
        }
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(
                tmp, turbine_type="WT5000D220", cp_version="A.4-Cp0.409"))
        self.app._wizard_open_project_preview()
        buttons = [button for button in self._preview_buttons()
                   if "清除选择（回到 .wtg）" in str(button.cget("text"))]
        self.assertTrue(buttons)
        buttons[0].invoke()
        values = [str(entry.get() or "") for entry in
                  self._dialog_widgets(tk.Entry)]
        self.assertIn("WT5000D220", values)
        self.assertIn("A.4-Cp0.409", values)
        self.assertNotIn("LIB-T", values)
        self.assertNotIn("LIB-V1", values)
        params = wp.load_project_params_from_work_dir(tmp)
        for key in wwd.TURBINE_LIBRARY_KEYS:
            self.assertNotIn(key, params, key)
        self._close_dialogs()

    def test_preview_library_selection_survives_save_without_touching(self):
        """打开预览后直接保存：已保存的库内选择不能被当成「未编辑」而丢掉。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {
            "turbineSource": "library", "turbineType": "LIB-T",
            "cpVersion": "v1", "turbineTypeId": "t-1",
            "turbineVersionId": "ver-1", "turbineSourceDb": "db_verify",
        }
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp))
        self.app._wizard_open_project_preview()
        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("turbineSource"), "library")
        self.assertEqual(params.get("turbineType"), "LIB-T")
        self.assertEqual(params.get("cpVersion"), "v1")
        self.assertEqual(params.get("turbineVersionId"), "ver-1")
        self._close_dialogs()

    def test_preview_library_selection_edited_name_drops_ids_keeps_text(self):
        """选定库内机型后手改名字：以页面文字为准，库内引用整组失效（不静默回退）。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {
            "turbineSource": "library", "turbineType": "LIB-T",
            "cpVersion": "v1", "turbineTypeId": "t-1",
            "turbineVersionId": "ver-1", "turbineSourceDb": "db_verify",
        }
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp))
        self.app._wizard_open_project_preview()
        fields = [entry for entry in self._dialog_widgets(tk.Entry)
                  if str(entry.get() or "").strip() == "LIB-T"]
        self.assertTrue(fields, "机型输入框应预填已保存的库内机型")
        fields[0].delete(0, tk.END)
        fields[0].insert(0, "MANUAL-T")
        save = [button for button in self._preview_buttons()
                if "保存并用于构建" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("turbineType"), "MANUAL-T")
        self.assertEqual(params.get("cpVersion"), "v1")
        for key in ("turbineSource", "turbineTypeId", "turbineVersionId",
                    "turbineSourceDb"):
            self.assertNotIn(key, params, key)
        self._close_dialogs()

    def test_advanced_defaults_prefill_mup_values(self):
        """详细设置不再留空：CFD/综合/极风的 MUP 默认值全部预填并可保存。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp, turbine_type="WT5000D220"))
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        self.assertTrue(advanced)
        advanced[0].invoke()
        save = [button for button in self._preview_buttons()
                if "保存详细设置" in str(button.cget("text"))]
        self.assertTrue(save)
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        expected = {
            "cfdStability": "2",
            "cfdMinHRes": "25",
            "cfdMinVRes": "4",
            "cfdExpCoefH": "1.1",
            "cfdExpCoefV": "1.2",
            "cfdCellsPerAxis": "0",
            "cfdSkyMax": "230",
            "cfdConvergenceThreshold": "95",
            "cfdIterations": "25",
            "cfdTurbulenceModel": "KL",
            "cfdMesoMicroCoupling": "None",
            "synthesisStability": "2",
            "synthesisDensity": "1.225",
            "synthesisAltitude": "0",
            "synthesisSectorStep": "22.5",
            "synthesisComputeProfiles": "false",
            "synthesisComputeWake": "true",
            "synthesisComputeCurtailment": "false",
            "synthesisComputeTemporal": "false",
            "synthesisComputeIec": "1",
            "synthesisComputeExtremeWind": "0",
            "synthesisExtremeWindReference": "M1",
            "synthesisExtremeWindType": "0",
            "synthesisLayoutStandard": "true",
            "synthesisWohlerList": "1,4,10",
        }
        for key, value in expected.items():
            self.assertEqual(params.get(key), value, key)
        # cfdCellsPerAxis=0 不再被界面校验拦下（保存成功本身就是证明）
        self.assertEqual(
            params.get("cfdDirections"),
            wwd.format_sector_directions(wwd.generate_sector_directions(22.5)))
        self._close_dialogs()

    def test_advanced_numeric_enums_are_labeled_and_decimal_speed_saves(self):
        """数值枚举显示中文标签（不摆 0/1）；50 年风速接受小数 38.7。

        旧项目里保存的是裸数值（"4"/"1"/"false"），打开时映射成标签显示，
        保存时映射回写者数值——界面只出现业务含义，落盘口径不变。
        """
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {
            "cfdStability": "4",
            "synthesisExtremeWindType": "1",
            "synthesisLayoutStandard": "false",
        }
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp, turbine_type="WT5000D220"))
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        advanced[0].invoke()

        def field_widget(label_text):
            def walk(widget):
                for child in widget.winfo_children():
                    if isinstance(child, tk.Frame):
                        kids = child.winfo_children()
                        if (len(kids) >= 2 and isinstance(kids[0], tk.Label)
                                and str(kids[0].cget("text")) == label_text):
                            return kids[1]
                    found = walk(child)
                    if found is not None:
                        return found
                return None
            for dialog in [w for w in self.root.winfo_children()
                           if isinstance(w, tk.Toplevel)]:
                found = walk(dialog)
                if found is not None:
                    return found
            return None

        stability = field_widget("热稳定度")
        self.assertIsInstance(stability, ttk.Combobox)
        self.assertEqual(stability.get(), "近稳定（4）")
        self.assertIn("近稳定（4）", tuple(stability.cget("values")))
        self.assertEqual(field_widget("极风类型").get(), "阵风（3 秒）")
        self.assertEqual(field_widget("标准版式").get(),
                         "单张综合（旧兼容，无元素配置）")

        speed = field_widget("50 年回归风速（m/s）")
        self.assertIsInstance(speed, tk.Entry)
        speed.insert(0, "38.7")
        self.assertEqual(field_widget("计算极风").get(), "计算（1）")

        save = [button for button in self._preview_buttons()
                if "保存详细设置" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("synthesisExtremeWindSpeed"), "38.7")
        self.assertEqual(params.get("synthesisComputeExtremeWind"), "1")
        self.assertEqual(params.get("cfdStability"), "4")
        self.assertEqual(params.get("synthesisExtremeWindType"), "1")
        self.assertEqual(params.get("synthesisLayoutStandard"), "false")
        self._close_dialogs()

    def test_advanced_measured_sectors_fill_directions(self):
        """参考塔 tim 能解析出扇区时，默认选「参考塔实测」并填实测列表。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp))
        with patch("mup_project_excel_fill.tim_sector_directions",
                   return_value=[22, 45, 90]):
            self.app._wizard_open_project_preview()
            advanced = [button for button in self._preview_buttons()
                        if "详细设置" in str(button.cget("text"))]
            advanced[0].invoke()
            modes = [combo for combo in self._dialog_widgets(ttk.Combobox)
                     if wwd.WIND_MODE_MEASURED in tuple(combo.cget("values") or ())]
            self.assertTrue(modes)
            self.assertEqual(modes[0].get(), wwd.WIND_MODE_MEASURED)
            directions = [entry for entry in self._dialog_widgets(tk.Entry)
                          if str(entry.get() or "").strip() == "22,45,90"]
            self.assertTrue(directions)
            save = [button for button in self._preview_buttons()
                    if "保存详细设置" in str(button.cget("text"))]
            save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("cfdDirections"), "22,45,90")
        self._close_dialogs()

    def test_advanced_step_change_regenerates_directions(self):
        """步长改 30° → 立即重算为 12 个整数方向并保存。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp))
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        advanced[0].invoke()
        steps = [combo for combo in self._dialog_widgets(ttk.Combobox)
                 if tuple(combo.cget("values") or ()) == wwd.SECTOR_STEP_CHOICES]
        self.assertTrue(steps)
        steps[0].set("30")
        self.root.update_idletasks()
        expected = wwd.format_sector_directions(wwd.generate_sector_directions(30))
        directions = [entry for entry in self._dialog_widgets(tk.Entry)
                      if str(entry.get() or "").strip() == expected]
        self.assertTrue(directions, expected)
        save = [button for button in self._preview_buttons()
                if "保存详细设置" in str(button.cget("text"))]
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("cfdDirections"), expected)
        self.assertEqual(len(expected.split(",")), 12)
        self._close_dialogs()

    def test_param_overrides_map_synthesis_detailed_settings(self):
        """2026-11-28 综合详细设置：6 个键逐项映射到 snake_case overrides。"""
        overrides = WT_Launcher.LauncherApp._wizard_param_overrides({
            "synthesisWakeMappingComputation": "1",
            "synthesisWakeLargePark": "1",
            "synthesisStrongWindThreshold": "12.5",
            "synthesisRewsRotorSegments": "12",
            "synthesisLargeParkZ0": "0.08",
            "synthesisIecTurbulenceCurtailmentCoeff": "0.15",
        })
        self.assertEqual(overrides, {
            "synthesis_wake_mapping_computation": "1",
            "synthesis_wake_large_park_computation": "1",
            "synthesis_strong_wind_threshold": "12.5",
            "synthesis_rews_rotor_segments": "12",
            "synthesis_large_park_z0": "0.08",
            "synthesis_iec_turbulence_curtailment_coeff": "0.15",
        })

    def test_build_override_whitelist_has_detailed_settings(self):
        """_excel_chain_worker 的转发白名单必须包含综合详细设置键，否则映射了也不生效。"""
        for key in ("synthesis_wake_mapping_computation",
                    "synthesis_wake_large_park_computation",
                    "synthesis_strong_wind_threshold",
                    "synthesis_rews_rotor_segments",
                    "synthesis_large_park_z0",
                    "synthesis_iec_turbulence_curtailment_coeff",
                    # item4：混排页签的「应用于绘图的风机类型/版本」也要贯通到生成器
                    "mapping_types", "mapping_versions"):
            self.assertIn(key, WT_Launcher.WIZARD_BUILD_OVERRIDE_KEYS)

    def test_param_overrides_map_drawing_mapping(self):
        """mappingTypes/mappingVersions（绘图元素）与 elementTypes 分开转发。"""
        overrides = WT_Launcher.LauncherApp._wizard_param_overrides({
            "elementTypes": {"W1": "WT_A"},
            "mappingTypes": {"Mapping(1)": "WT_B"},
            "mappingVersions": {"Mapping(1)": "v2"},
        })
        self.assertEqual(overrides["element_types"], {"W1": "WT_A"})
        self.assertEqual(overrides["mapping_types"], {"Mapping(1)": "WT_B"})
        self.assertEqual(overrides["mapping_versions"], {"Mapping(1)": "v2"})

    def test_advanced_detailed_settings_save_and_reload(self):
        """综合页 5 个新字段：界面填写 → 保存 → project.params.json 原样落盘。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp))
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        self.assertTrue(advanced)
        advanced[0].invoke()

        def field_widget(label_text):
            def walk(widget):
                for child in widget.winfo_children():
                    if isinstance(child, tk.Frame):
                        kids = child.winfo_children()
                        if (len(kids) >= 2 and isinstance(kids[0], tk.Label)
                                and str(kids[0].cget("text")) == label_text):
                            return kids[1]
                    found = walk(child)
                    if found is not None:
                        return found
                return None
            for dialog in [w for w in self.root.winfo_children()
                           if isinstance(w, tk.Toplevel)]:
                found = walk(dialog)
                if found is not None:
                    return found
            return None

        wake_map = field_widget("计算绘图尾流响应")
        self.assertIsInstance(wake_map, tk.Checkbutton)
        wake_map.invoke()
        wake = field_widget("大风场尾流计算")
        self.assertIsInstance(wake, ttk.Combobox)
        wake.set("计算（1）")
        strong = field_widget("强风阈值（m/s）")
        self.assertIsInstance(strong, tk.Entry)
        strong.insert(0, "12.5")
        rews = field_widget("REWS 转子分段数")
        self.assertIsInstance(rews, tk.Entry)
        rews.insert(0, "12")
        z0 = field_widget("大风场 Z0")
        self.assertIsInstance(z0, tk.Entry)
        z0.insert(0, "0.08")
        coeff = field_widget("IEC 限功率湍流系数")
        self.assertIsInstance(coeff, tk.Entry)
        coeff.insert(0, "0.15")

        save = [button for button in self._preview_buttons()
                if "保存详细设置" in str(button.cget("text"))]
        self.assertTrue(save)
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("synthesisWakeMappingComputation"), "1")
        self.assertEqual(params.get("synthesisWakeLargePark"), "1")
        self.assertEqual(params.get("synthesisStrongWindThreshold"), "12.5")
        self.assertEqual(params.get("synthesisRewsRotorSegments"), "12")
        self.assertEqual(params.get("synthesisLargeParkZ0"), "0.08")
        self.assertEqual(params.get("synthesisIecTurbulenceCurtailmentCoeff"), "0.15")
        self._close_dialogs()

    def test_wake_mapping_unchecked_by_default_and_not_saved(self):
        """「计算绘图尾流响应」默认不勾选，保存时不写入覆盖键。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp))
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        self.assertTrue(advanced)
        advanced[0].invoke()
        save = [button for button in self._preview_buttons()
                if "保存详细设置" in str(button.cget("text"))]
        self.assertTrue(save)
        save[0].invoke()
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertNotIn("synthesisWakeMappingComputation", params)
        self._close_dialogs()

    def test_simple_project_params_syncs_density_and_altitude_and_advanced_overrides(self):
        """项目计算参数保存时同步 synthesisDensity/Altitude；详细设置优先级更高且留空删除。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app.project_mast_ids = ["M1"]
        self.app._simple_save_state = MagicMock()
        self.app._simple_set_status = MagicMock()
        self.app._simple_edit_project_params()

        dialogs = [w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)]
        self.assertTrue(dialogs)
        dlg = dialogs[-1]

        def find_entry_by_label(root_widget, label_text):
            for child in root_widget.winfo_children():
                if isinstance(child, tk.Label) and str(child.cget("text")) == label_text:
                    grid_info = child.grid_info()
                    row_idx = grid_info.get("row")
                    col_idx = int(grid_info.get("column", 0)) + 1
                    for sibling in root_widget.winfo_children():
                        s_info = sibling.grid_info()
                        if s_info.get("row") == row_idx and int(s_info.get("column", -1)) == col_idx:
                            for kid in sibling.winfo_children():
                                if isinstance(kid, tk.Entry):
                                    return kid
                found = find_entry_by_label(child, label_text)
                if found is not None:
                    return found
            return None

        density_entry = find_entry_by_label(dlg, "空气密度")
        elev_entry = find_entry_by_label(dlg, "海拔高度")
        self.assertIsNotNone(density_entry)
        self.assertIsNotNone(elev_entry)
        density_entry.delete(0, tk.END)
        density_entry.insert(0, "1.18")
        elev_entry.delete(0, tk.END)
        elev_entry.insert(0, "350")

        save_btn = [w for w in self._dialog_widgets(tk.Button)
                    if "保存" in str(w.cget("text"))]
        self.assertTrue(save_btn)
        save_btn[0].invoke()

        params = wp.load_project_params_from_work_dir(tmp)
        self.assertEqual(params.get("airDensity"), "1.18")
        self.assertEqual(params.get("elevation"), "350")
        self.assertEqual(params.get("synthesisDensity"), "1.18")
        self.assertEqual(params.get("synthesisAltitude"), "350")
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_param_overrides(params).get("synthesis_density"),
            "1.18")
        self.assertEqual(
            WT_Launcher.LauncherApp._wizard_param_overrides(params).get("synthesis_altitude"),
            "350")

        # 详细设置留空 → 删掉 synthesisDensity/synthesisAltitude，但保留 airDensity/elevation
        self.app.project_params = dict(params)
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp))
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        advanced[0].invoke()

        def adv_entry(label_text):
            def walk(widget):
                for child in widget.winfo_children():
                    if isinstance(child, tk.Frame):
                        kids = child.winfo_children()
                        if (len(kids) >= 2 and isinstance(kids[0], tk.Label)
                                and str(kids[0].cget("text")) == label_text):
                            return kids[1]
                    found = walk(child)
                    if found is not None:
                        return found
                return None
            for d in [w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)]:
                found = walk(d)
                if found is not None:
                    return found
            return None

        syn_d = adv_entry("参考空气密度")
        syn_a = adv_entry("参考密度海拔")
        self.assertEqual(syn_d.get(), "1.18")
        self.assertEqual(syn_a.get(), "350")
        syn_d.delete(0, tk.END)
        syn_a.delete(0, tk.END)
        save_adv = [button for button in self._preview_buttons()
                    if "保存详细设置" in str(button.cget("text"))]
        save_adv[0].invoke()

        params_after = wp.load_project_params_from_work_dir(tmp)
        self.assertNotIn("synthesisDensity", params_after)
        self.assertNotIn("synthesisAltitude", params_after)
        self.assertEqual(params_after.get("airDensity"), "1.18")
        self.assertEqual(params_after.get("elevation"), "350")
        self._close_dialogs()

    def test_advanced_detailed_settings_invalid_is_rejected(self):
        """非法值 fail-closed：强风阈值 -1 → 弹 showerror 且不落盘。"""
        import wt_project_workdir_parser as wp

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app.project_params = {}
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary_with_turbine(tmp))
        self.app._wizard_open_project_preview()
        advanced = [button for button in self._preview_buttons()
                    if "详细设置" in str(button.cget("text"))]
        self.assertTrue(advanced)
        advanced[0].invoke()

        def field_widget(label_text):
            def walk(widget):
                for child in widget.winfo_children():
                    if isinstance(child, tk.Frame):
                        kids = child.winfo_children()
                        if (len(kids) >= 2 and isinstance(kids[0], tk.Label)
                                and str(kids[0].cget("text")) == label_text):
                            return kids[1]
                    found = walk(child)
                    if found is not None:
                        return found
                return None
            for dialog in [w for w in self.root.winfo_children()
                           if isinstance(w, tk.Toplevel)]:
                found = walk(dialog)
                if found is not None:
                    return found
            return None

        strong = field_widget("强风阈值（m/s）")
        self.assertIsInstance(strong, tk.Entry)
        strong.insert(0, "-1")
        save = [button for button in self._preview_buttons()
                if "保存详细设置" in str(button.cget("text"))]
        self.assertTrue(save)
        save[0].invoke()
        kinds = [call.args[0] for call in self.app._datalayer_dlg.call_args_list]
        self.assertIn("showerror", kinds)
        params = wp.load_project_params_from_work_dir(tmp)
        self.assertNotIn("synthesisStrongWindThreshold", params)
        self._close_dialogs()

    # ── W15-B：目标库 / vault 候选与门禁 ───────────────────────────
    def test_db_candidates_show_main_first_and_hint(self):
        rows = [
            {"name": "MUPLocalDb", "kind": "main"},
            {"name": "A_verify", "kind": "copy"},
            {"name": "OtherDB", "kind": "user"},
        ]
        with patch.object(WT_Launcher.LauncherApp, "_target_db_rows",
                          return_value=rows):
            self.app._wizard_refresh_db_list()
        self.assertEqual(list(self.app.wizard_db_combo.cget("values")),
                         ["MUPLocalDb", "A_verify", "OtherDB"])
        self.assertIn("主库 MUPLocalDb", self.app.wizard_db_hint_var.get())

    def test_profile_switch_refreshes_db_and_vault_candidates(self):
        self.app._wizard_refresh_db_list_async = MagicMock()
        self.app._wizard_refresh_vault_candidates = MagicMock()
        self.app._on_mup_profile_applied(
            {"name": "内网", "db": {"database": "MUPLocalDb"}})
        self.app._wizard_refresh_db_list_async.assert_called_once_with(force=True)
        self.app._wizard_refresh_vault_candidates.assert_called_once()

    def _find_wizard_button(self, text):
        stack = [self.container]
        while stack:
            widget = stack.pop()
            for child in widget.winfo_children():
                if isinstance(child, tk.Button) and text in str(child.cget("text")):
                    return child
                stack.append(child)
        return None

    def test_refresh_button_uses_async_refresh(self):
        """P0-1：「刷新列表」按钮不得再同步查库。"""
        button = self._find_wizard_button("刷新列表")
        self.assertIsNotNone(button)
        self.app._wizard_refresh_db_list_async = MagicMock()
        button.invoke()
        self.app._wizard_refresh_db_list_async.assert_called_once_with(force=True)

    def test_wizard_refresh_parses_project_dir_once(self):
        """P0-2：摘要文本与材料卡共用一次项目目录解析。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app._wizard_refresh_vault_candidates = MagicMock()
        summary = {"project_name": "示例项目", "mast_ids": ["M1"], "turbines": [1, 2]}
        with patch.object(WT_Launcher.wt_project_workdir_parser,
                          "summarize_project_work_dir",
                          return_value=summary) as summarize:
            self.app._wizard_refresh()
        summarize.assert_called_once()

    def test_mat_card_reuses_preparsed_summary_without_reparse(self):
        """P0-2：调用方传入 summary（含解析失败 None）时不再重复扫盘。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        with patch.object(WT_Launcher.wt_project_workdir_parser,
                          "summarize_project_work_dir",
                          return_value={"mast_ids": [], "turbines": []}) as summarize:
            self.app._wizard_update_mat_card(
                tmp, summary={"mast_ids": [], "turbines": [], "terrain_file": ""})
            self.app._wizard_update_mat_card(tmp, summary=None)
        summarize.assert_not_called()

    def test_db_health_treats_profile_declared_main_as_main(self):
        profile = {"name": "内网", "db": {"database": "PROD_PARK",
                                          "prodDbNames": ["PROD_PARK"]},
                   "vault": {}}
        with patch("mup_profiles.active_profile", return_value=profile), \
                patch.object(WT_Launcher.LauncherApp, "_copy_db_exists",
                             return_value=True), \
                patch.object(WT_Launcher.LauncherApp, "_copy_db_identity_count",
                             return_value=3):
            blocked = self.app._wizard_db_health("PROD_PARK")
            allowed = self.app._wizard_db_health("PROD_PARK", allow_prod=True)
        self.assertEqual(blocked["state"], "invalid")
        self.assertTrue(blocked["prod"])
        self.assertIn("允许写入主库", blocked["message"])
        self.assertEqual(allowed["state"], "usable")
        self.assertIn("主库（连接配置）", allowed["message"])

    def test_db_health_treats_active_database_as_main_even_unlisted(self):
        profile = {"name": "内网", "db": {"database": "PARK_MAIN",
                                          "prodDbNames": ["OTHER"]},
                   "vault": {}}
        with patch("mup_profiles.active_profile", return_value=profile), \
                patch.object(WT_Launcher.LauncherApp, "_copy_db_exists",
                             return_value=True), \
                patch.object(WT_Launcher.LauncherApp, "_copy_db_identity_count",
                             return_value=2):
            health = self.app._wizard_db_health("PARK_MAIN", allow_prod=True)
        self.assertEqual(health["state"], "usable")
        self.assertTrue(health["prod"])
        self.assertIn("主库（连接配置）", health["message"])

    def test_vault_candidates_fill_combo(self):
        rows = [
            {"value": r"D:\vaults\prod", "label": "当前连接配置（内网）", "ftp": False},
            {"value": r"D:\fallback", "label": "生产 vault（主库用）", "ftp": False},
        ]
        with patch.object(WT_Launcher.LauncherApp, "_wizard_vault_rows",
                          return_value=rows), \
                patch.object(WT_Launcher.LauncherApp, "_wizard_apply_vault_for_db",
                             MagicMock()):
            self.app._wizard_refresh_vault_candidates()
        self.assertEqual(list(self.app.wizard_vault_combo.cget("values")),
                         [r"D:\vaults\prod", r"D:\fallback"])

    def test_vault_auto_follows_target_db(self):
        profile = {"name": "P", "db": {"database": "MUPLocalDb",
                                       "prodDbNames": ["MUPLocalDb"]},
                   "vault": {"kind": "local", "root": r"D:\vaults\prod"}}
        self.app._wizard_profiles_cache = [profile]
        self.app._wizard_prod_vault_root = r"D:\prod-fallback"
        with patch.object(WT_Launcher.LauncherApp, "_wizard_active_profile",
                          return_value=profile), \
                patch.object(WT_Launcher.LauncherApp, "_wizard_db_is_prod",
                             return_value=True):
            self.app._wizard_apply_vault_for_db("MUPLocalDb")
        self.assertEqual(self.app.wizard_vault_var.get(), r"D:\vaults\prod")

        # 副本库：用户手选的 vault 保留
        self.app._wizard_set_vault(r"D:\manual", auto=False)
        with patch.object(WT_Launcher.LauncherApp, "_wizard_db_is_prod",
                          return_value=False):
            self.app._wizard_apply_vault_for_db("DEMO_verify")
        self.assertEqual(self.app.wizard_vault_var.get(), r"D:\manual")

        # 副本库：上一次是自动值（主库来的）则清空，回到副本默认
        self.app._wizard_set_vault(r"D:\auto", auto=True)
        with patch.object(WT_Launcher.LauncherApp, "_wizard_db_is_prod",
                          return_value=False):
            self.app._wizard_apply_vault_for_db("DEMO_verify")
        self.assertEqual(self.app.wizard_vault_var.get(), "")

    def test_vault_auto_pairs_copy_db_with_shared_ftp_vault(self):
        """主副库共用：生产 vault 是 FTP 时副本库也自动选它（2026-11-26 口径）。"""
        profile = {"name": "内网", "db": {"database": "MUPDB"},
                   "vault": {"kind": "ftp", "uri": "ftp://svc@10.102.96.50:21"}}
        self.app._wizard_profiles_cache = [profile]
        self.app._wizard_prod_vault_root = "ftp://svc@10.102.96.50:21"
        self.app._wizard_set_vault(r"D:\manual", auto=False)   # 手选值也要被共享 FTP 覆盖
        with patch.object(WT_Launcher.LauncherApp, "_wizard_active_profile",
                          return_value=profile), \
                patch.object(WT_Launcher.LauncherApp, "_wizard_db_is_prod",
                             return_value=False):
            self.app._wizard_apply_vault_for_db("DEMO_verify")
        self.assertEqual(self.app.wizard_vault_var.get(),
                         "ftp://svc@10.102.96.50:21")

    def test_vault_auto_uses_prod_root_when_profile_has_none(self):
        profile = {"name": "E", "db": {"database": "PROD_PARK",
                                       "prodDbNames": []}, "vault": {}}
        self.app._wizard_profiles_cache = [profile]
        self.app._wizard_prod_vault_root = r"D:\prod-fallback"
        with patch.object(WT_Launcher.LauncherApp, "_wizard_active_profile",
                          return_value=profile), \
                patch.object(WT_Launcher.LauncherApp, "_wizard_db_is_prod",
                             return_value=True):
            self.app._wizard_apply_vault_for_db("PROD_PARK")
        self.assertEqual(self.app.wizard_vault_var.get(), r"D:\prod-fallback")

    def test_launch_chain_prod_accepts_ftp_vault(self):
        """线路 C：主库 + FTP vault 不再被 Launcher 拦；URI 原样传给链。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self._prep_prod_launch(tmp)
        self.app._wizard_prod_confirmed_for = "MUPLocalDb"
        uri = "ftp://svc@ftp.example:21"
        self.app.wizard_vault_var.set(uri)
        self.app._wizard_launch_chain("MUPLocalDb", allow_prod=True)
        self.app._excel_chain_start.assert_called_once()
        params = self.app._excel_chain_start.call_args[0][1]
        self.assertEqual(params["vault_root"], uri)
        self.assertTrue(params["allow_prod"])

    def test_launch_chain_copy_db_accepts_ftp_vault(self):
        """副本库也允许 FTP vault（内网只有一个 FTP），不再回落成本地目录。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self._prep_prod_launch(tmp)
        uri = "ftp://svc@ftp.example:21"
        self.app.wizard_vault_var.set(uri)
        self.app._wizard_launch_chain("DEMO_verify", allow_prod=False)
        self.app._excel_chain_start.assert_called_once()
        params = self.app._excel_chain_start.call_args[0][1]
        self.assertEqual(params["vault_root"], uri)
        self.assertFalse(params["allow_prod"])

    def test_chain_worker_accepts_ftp_vault(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        xlsx = os.path.join(tmp, "book.xlsx")
        with open(xlsx, "wb") as stream:
            stream.write(b"x")
        logs = []
        uri = "ftp://svc@ftp.example:21"
        with patch("mup_excel_build.run_chain") as run:
            run.return_value = {"ok": True, "steps": [], "warnings": []}
            code, _manifest = self.app._excel_chain_worker(
                {"xlsx": xlsx, "mode": "run", "db": "MUPLocalDb",
                 "out_dir": os.path.join(tmp, "out"), "apply": True,
                 "allow_prod": True, "vault_root": uri},
                lambda message, tag=None: logs.append((message, tag)))
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs.get("vault_root"), uri)
        self.assertEqual(code, 0)
        self.assertFalse(any(tag == "error" for _message, tag in logs), logs)

    def test_prod_db_env_scope_adds_and_restores(self):
        with patch.dict(os.environ, {"MUP_PROD_DBS": "MUPLocalDb"}, clear=False):
            with WT_Launcher.LauncherApp._prod_db_env_scope("PROD_PARK", True) as changed:
                self.assertTrue(changed)
                self.assertIn("PROD_PARK", os.environ["MUP_PROD_DBS"])
            self.assertEqual(os.environ["MUP_PROD_DBS"], "MUPLocalDb")
            # 副本库不并入生产名单
            with WT_Launcher.LauncherApp._prod_db_env_scope("X_verify", True) as changed:
                self.assertFalse(changed)

    # ── 全链构建进度条（自绘 Canvas 适配器）──────────────────────────────
    def test_progress_bar_shows_step_and_percent(self):
        """进度行推进后，自绘条中央文字必须给出「第 n/14 步」与百分比。"""
        self.app._wizard_advance_progress()
        self.app._wizard_advance_progress()
        self.assertEqual(int(float(self.app.wizard_progress.cget("value"))), 2)
        text = self.app.wizard_progress.display_text()
        self.assertIn("第 2/14 步", text)
        self.assertIn("%", text)

    def test_finish_sets_success_tone_at_full_progress(self):
        """全链完成（14/14 步）→ 成功色 + 100%；不再停在 indeterminate 扫光。"""
        self.app.wizard_dry_run_var = tk.BooleanVar(value=False)
        self.app._wizard_set_busy = MagicMock()
        self.app._wizard_reset_stages = MagicMock()
        self.app._wizard_plain_summary = MagicMock(return_value="完成")
        self.app._excel_chain_last_report = {
            "mode": "apply",
            "steps": [{"sheet": key, "status": "ok", "rows": 1}
                      for key, _label in WT_Launcher.LauncherApp.WIZARD_STAGES],
        }
        self.app._wizard_on_finish("全链构建", 0, None)
        self.assertEqual(self.app.wizard_progress.cget("mode"), "determinate")
        self.assertEqual(int(float(self.app.wizard_progress.cget("value"))), 14)
        self.assertEqual(self.app.wizard_progress._tone, "success")
        self.assertIn("100%", self.app.wizard_progress.display_text())

    def test_finish_sets_danger_tone_on_failure(self):
        """失败 → 危险色；进度停在报告里真实完成的步数（不伪装 100%）。"""
        self.app.wizard_dry_run_var = tk.BooleanVar(value=False)
        self.app._wizard_set_busy = MagicMock()
        self.app._wizard_reset_stages = MagicMock()
        self.app._wizard_plain_summary = MagicMock(return_value="失败")
        self.app._excel_chain_last_report = {
            "mode": "apply",
            "steps": [{"sheet": "site", "status": "ok", "rows": 1},
                      {"sheet": "element", "status": "failed", "rows": 0}],
        }
        self.app._wizard_on_finish("全链构建", 3, None)
        self.assertEqual(self.app.wizard_progress._tone, "danger")
        self.assertEqual(int(float(self.app.wizard_progress.cget("value"))), 2)


def _write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fobj:
        fobj.write(text)


def _make_project_folder(base, name, mast_id="C1831", terrain="terrain.tif"):
    """构造一个能被 wt_project_workdir_parser 解析的最小项目文件夹。"""
    root = os.path.join(base, name)
    coords = os.path.join(root, "03-WT输入", "01-测风塔及机位点坐标")
    _write_text(os.path.join(coords, "CFT信息.txt"),
                "{} 120.5 40.5 99 125 43555698 5145316\n".format(mast_id))
    _write_text(os.path.join(coords, "CFT_Project_CGCS2000 43.txt"),
                "{} 43555698.0 5145316.0 99.0\n".format(mast_id))
    _write_text(os.path.join(coords, "JWD_Project_CGCS2000 43.txt"),
                "JWD1 43555800.0 5145400.0 125.0\n")
    terrain_dir = os.path.join(root, "03-WT输入", "02-地形图")
    os.makedirs(terrain_dir, exist_ok=True)
    with open(os.path.join(terrain_dir, terrain), "wb") as fobj:
        fobj.write(b"II*\x00")
    os.makedirs(os.path.join(root, "04-WT输出"), exist_ok=True)
    return root


class WizardProjectSelectionBoundaryTests(unittest.TestCase):
    """项目选择/清除边界：A → 清除 → B 后，所有派生状态必须来自 B。

    覆盖缺陷根因：清除与重选曾各刷一半（向导只刷向导、工具栏只刷工具栏），
    另一半界面和 launcher_state 继续留着旧项目；project.params.json 的本地
    挂载层也从不校验存在性。
    """

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.theme = wt_theme.get_palette()
        app.project_work_dir = ""
        app.project_params = {}
        app.project_mast_ids = []
        app.parsed_project_info = None
        app.parsed_diag = None
        app._project_layer_notice = ""
        app._wizard_site_auto_value = ""
        app.mup_profile_var = tk.StringVar(value="")
        app._datalayer_dlg = MagicMock()
        app._append_log = MagicMock()
        app._log_input_preflight = MagicMock()
        app._simple_set_status = MagicMock()
        app._simple_save_state = MagicMock()
        app._wizard_set_status = MagicMock()
        app._copy_db_list = MagicMock(return_value=[])
        app._wizard_refresh_db_list_async = MagicMock()
        app._wizard_refresh_vault_candidates = MagicMock()
        app.simple_workdir_label = tk.Label(self.root, text="")
        app.btn_simple_params = tk.Button(self.root)
        app.btn_simple_clear_workdir = tk.Button(self.root)
        self.container = tk.Frame(self.root)
        self.container.pack()
        self.app = app
        app._build_wizard_panel(self.container)
        self._tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmp, True)
        self.addCleanup(self._destroy_toplevels)

    def _destroy_toplevels(self):
        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            try:
                dialog.grab_release()
            except Exception:  # noqa: BLE001
                pass
            getattr(dialog, "destroy")()
        if getattr(self, "container", None) is not None:
            getattr(self.container, "destroy")()

    def _select(self, path):
        self.app._simple_pick_directory = MagicMock(return_value=path)
        self.app._simple_select_work_dir()

    def _clear_from_wizard(self):
        with patch.object(WT_Launcher.messagebox, "askyesno", return_value=True):
            self.app._wizard_clear_project_selection()

    def _clear_from_toolbar(self):
        with patch.object(WT_Launcher.messagebox, "askyesno", return_value=True):
            self.app._simple_clear_work_dir()

    def test_clear_from_wizard_refreshes_toolbar_and_persists(self):
        """向导里清除后：工具栏回显/按钮/持久化一起归零，不只是内存字段。"""
        project_a = _make_project_folder(self._tmp, "PROJA", "C1831", "A_terrain.tif")
        self._select(project_a)
        self.assertIn("PROJA", self.app.simple_workdir_label.cget("text"))
        self.app._simple_save_state.reset_mock()

        self._clear_from_wizard()
        self.assertEqual(self.app.project_work_dir, "")
        self.assertEqual(self.app.project_params, {})
        self.assertEqual(self.app.project_mast_ids, [])
        self.assertIsNone(self.app.parsed_project_info)
        self.assertIn("未指定", self.app.simple_workdir_label.cget("text"))
        self.assertEqual(str(self.app.btn_simple_clear_workdir.cget("state")), "disabled")
        self.assertIn("尚未选择", self.app.wizard_project_summary_var.get())
        # 清除必须落盘（否则重启又从 launcher_state 恢复旧文件夹）
        self.assertTrue(self.app._simple_save_state.called)

    def test_reselect_from_toolbar_refreshes_wizard_views(self):
        """从工具栏直接换到 B：向导摘要/工作目录/按钮/站点名也必须跟着 B。"""
        project_a = _make_project_folder(self._tmp, "PROJA", "C1831", "A_terrain.tif")
        project_b = _make_project_folder(self._tmp, "PROJB", "C2001", "B_terrain.tif")
        self._select(project_a)
        self._select(project_b)

        self.assertEqual(self.app.project_work_dir, project_b)
        self.assertIn("PROJB", self.app.wizard_project_summary_var.get())
        self.assertIn("B_terrain.tif", self.app.wizard_project_summary_var.get())
        self.assertEqual(self.app.wizard_workdir_var.get(), project_b)
        self.assertEqual(self.app.project_mast_ids, ["C2001"])
        self.assertEqual(self.app.parsed_project_info.get("project_name"), "PROJB")
        self.assertEqual(self.app.wizard_site_var.get(), "PROJB")
        self.assertEqual(str(self.app.btn_wizard_preview.cget("state")), "normal")
        self.assertIn("PROJB", self.app.simple_workdir_label.cget("text"))

    def test_clear_then_reselect_reads_only_new_project_params(self):
        """A（无参数文件）→ 清除 → B（有 project.params.json）：参数只能来自 B。"""
        project_a = _make_project_folder(self._tmp, "PROJA", "C1831", "A_terrain.tif")
        project_b = _make_project_folder(self._tmp, "PROJB", "C2001", "B_terrain.tif")
        _write_text(os.path.join(project_b, "project.params.json"),
                    '{"cfdThreads": "8", "cpVersion": "B-Cp"}')
        self._select(project_a)
        self.assertEqual(self.app.project_params, {})
        self._clear_from_toolbar()
        self._select(project_b)
        self.assertEqual(self.app.project_params.get("cfdThreads"), "8")
        self.assertEqual(self.app.project_params.get("cpVersion"), "B-Cp")

    def test_reselect_drops_invalid_local_layers_and_keeps_library(self):
        """B 的挂载计划里指向 A 的本地层被丢弃，库内层保留，摘要给出人话提示。"""
        project_a = _make_project_folder(self._tmp, "PROJA", "C1831", "A_terrain.tif")
        project_b = _make_project_folder(self._tmp, "PROJB", "C2001", "B_terrain.tif")
        missing_terrain = os.path.join(
            project_a, "03-WT输入", "02-地形图", "A_gone.tif")
        missing_roughness = os.path.join(
            project_a, "03-WT输入", "粗糙度", "gone.tif")
        existing_roughness = os.path.join(project_b, "03-WT输入", "粗糙度", "keep.tif")
        os.makedirs(os.path.dirname(existing_roughness), exist_ok=True)
        with open(existing_roughness, "wb") as fobj:
            fobj.write(b"II*\x00")
        _write_text(os.path.join(project_b, "project.params.json"), json.dumps({
            "terrainLayers": [
                {"kind": "local", "path": missing_terrain, "title": "A_terrain.tif"},
                {"kind": "library", "selector": "g-tile-b", "title": "g-tile-b"},
            ],
            "roughnessLayers": [
                {"kind": "local", "path": missing_roughness, "title": "gone.tif"},
                {"kind": "local", "path": existing_roughness, "title": "keep.tif"},
            ],
        }, ensure_ascii=False))

        self._select(project_a)
        self._select(project_b)

        self.assertEqual(self.app.project_params["terrainLayers"],
                         [{"kind": "library", "selector": "g-tile-b", "title": "g-tile-b"}])
        self.assertEqual([layer["path"] for layer in self.app.project_params["roughnessLayers"]],
                         [existing_roughness])
        self.assertIn("已忽略 2 个失效的本地层", self.app._project_layer_notice)
        self.assertIn("已忽略 2 个失效的本地层",
                      self.app.wizard_project_summary_var.get())

    def test_site_name_auto_value_follows_folder_until_hand_edited(self):
        """站点名：自动值跟随文件夹；手改后保留；清除后回到空，B 重新带出。"""
        project_a = _make_project_folder(self._tmp, "PROJA", "C1831", "A_terrain.tif")
        project_b = _make_project_folder(self._tmp, "PROJB", "C2001", "B_terrain.tif")
        self._select(project_a)
        self.assertEqual(self.app.wizard_site_var.get(), "PROJA")
        self.app.wizard_site_var.set("手填站名")
        self._select(project_b)
        self.assertEqual(self.app.wizard_site_var.get(), "手填站名")
        self._clear_from_wizard()
        self.assertEqual(self.app.wizard_site_var.get(), "")
        self._select(project_b)
        self.assertEqual(self.app.wizard_site_var.get(), "PROJB")

    def test_reselect_same_folder_keeps_manual_params(self):
        """同一目录再选一次不能把手填参数清空（既有语义）。"""
        project_a = _make_project_folder(self._tmp, "PROJA", "C1831", "A_terrain.tif")
        self._select(project_a)
        self.app.project_params = {"cfdThreads": "8"}
        self._select(project_a)
        self.assertEqual(self.app.project_params.get("cfdThreads"), "8")

    def test_missing_work_dir_clears_selection_instead_of_keeping_params(self):
        """目标目录已不存在：按未选择处理，不保留指向旧目录的参数。"""
        project_a = _make_project_folder(self._tmp, "PROJA", "C1831", "A_terrain.tif")
        self._select(project_a)
        gone = os.path.join(self._tmp, "PROJA-GONE")
        self.app._apply_project_selection(gone)
        self.assertEqual(self.app.project_work_dir, "")
        self.assertEqual(self.app.project_params, {})
        self.assertIn("尚未选择", self.app.wizard_project_summary_var.get())

    def test_preview_reports_ignored_invalid_local_layers(self):
        """预览②：失效的本地层不进挂载清单，并在窗口里说明「已忽略 N 个」。"""
        project_b = _make_project_folder(self._tmp, "PROJB", "C2001", "B_terrain.tif")
        missing = os.path.join(self._tmp, "PROJA", "03-WT输入", "02-地形图", "A_terrain.tif")
        self.app.project_work_dir = project_b
        self.app.project_params = {
            "terrainLayers": [
                {"kind": "local", "path": missing, "title": "A_terrain.tif"},
                {"kind": "library", "selector": "g-tile-b", "title": "g-tile-b"},
            ],
        }
        # owner 已剔除时的提示为空：这里验证预览自己也会校验（双层防线）
        self.app._project_layer_notice = ""
        self.app._wizard_project_summary_or_none = MagicMock(return_value={
            "project_name": "PROJB",
            "work_dir": project_b,
            "terrain_file": os.path.join(project_b, "03-WT输入", "02-地形图", "B_terrain.tif"),
            "terrain_selection": "crs_4531",
            "cft_info_file": "",
            "masts": [{"mastName": "C2001"}],
            "mast_data": [],
            "turbines": [{"name": "J1"}],
            "turbine_curve": "wtg.wtg",
            # 绘图高度预填源：.wtg 的 SuggestedHeights（轮毂高），不是测风塔测量高
            "turbine_curves": [{"wtg": "wtg.wtg", "model": "WT5000D220",
                                "version": "A.4-Cp0.409", "hub_height": "140",
                                "air_density": "1.225"}],
            "roughness_source": "builtin",
            "roughness_index": "ESA2020.txt",
            "utm_x": "1", "utm_y": "2", "domain_radius_r": "3",
        })
        self.app._wizard_open_project_preview()

        listboxes = []

        def walk(widget):
            for child in widget.winfo_children():
                if isinstance(child, tk.Listbox):
                    listboxes.append(child)
                walk(child)

        for dialog in [w for w in self.root.winfo_children()
                       if isinstance(w, tk.Toplevel)]:
            walk(dialog)
        texts = _toplevel_texts(self.root)
        self.assertTrue(any("已忽略 1 个失效的本地层" in text for text in texts),
                        texts)
        # 挂载计划里不再出现旧项目的文件
        plan_lines = [listbox.get(index) for listbox in listboxes
                      for index in range(listbox.size())]
        self.assertFalse(any("A_terrain.tif" in line for line in plan_lines),
                         plan_lines)
        self.assertTrue(any("g-tile-b" in line for line in plan_lines), plan_lines)


def _toplevel_texts(root):
    """收集当前所有 Toplevel 内 Label 的显示文本（含 textvariable 求值）。"""
    texts = []

    def walk(widget):
        for child in widget.winfo_children():
            if isinstance(child, tk.Label):
                text = ""
                try:
                    text = str(child.cget("text"))
                except Exception:  # noqa: BLE001
                    text = ""
                if not text:
                    try:
                        var_name = str(child.cget("textvariable") or "")
                        if var_name:
                            text = str(child.getvar(var_name))
                    except Exception:  # noqa: BLE001
                        text = ""
                if text:
                    texts.append(text)
            walk(child)

    for dialog in [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]:
        walk(dialog)
    return texts


class WizardProgressBarAdapterTests(unittest.TestCase):
    """_WizardProgressBar：ttk.Progressbar 兼容面 + 动画收尾 + 销毁无回调噪音。"""

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        # 离屏 Toplevel：让 Canvas 真的拿到尺寸，又不在用户屏幕上闪窗
        self.top = self.tk.Toplevel(self.root)
        self.top.geometry("420x60+4000+4000")
        self.bar = WT_Launcher._WizardProgressBar(
            self.top, theme=wt_theme.get_palette(), maximum=14, value=0)
        self.bar.pack(fill=self.tk.X, padx=10, pady=10)
        self.top.update()

    def tearDown(self):
        try:
            # 守卫测试禁止字面量销毁调用（防误销毁共享根）；这里销毁的是本用例
            # 自己创建的离屏 Toplevel，仍按既有约定用 getattr 取方法。
            getattr(self.top, "destroy")()
        except Exception:  # noqa: BLE001
            pass

    def _pump(self, predicate, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.top.update()
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def test_value_animates_to_target_and_renders(self):
        self.bar.config(value=5)
        self.assertEqual(int(float(self.bar.cget("value"))), 5)
        self.assertTrue(self._pump(lambda: abs(self.bar._shown - 5) < 1e-9))
        # 动画结束后不再排帧（没有空转的 after）
        self.assertIsNone(self.bar._timer_id)
        self.assertTrue(self.bar.find_all(), "画布上应有轨道/填充/文字")
        self.assertIn("第 5/14 步", self.bar.display_text())
        self.assertIn("36%", self.bar.display_text())

    def test_maximum_and_value_options_stay_ttk_compatible(self):
        self.bar.config(maximum=10, value=3)
        self.assertEqual(int(float(self.bar.cget("maximum"))), 10)
        self.assertEqual(int(float(self.bar.cget("value"))), 3)
        # 上限调小后 value 不允许越界
        self.bar.config(maximum=2)
        self.assertEqual(int(float(self.bar.cget("value"))), 2)

    def test_start_stop_idempotent_and_mode_readable(self):
        self.bar.start(12)
        self.bar.start(12)
        self.assertEqual(self.bar.cget("mode"), "indeterminate")
        self.assertIn("构建中", self.bar.display_text())
        self.bar.stop()
        self.bar.stop()
        self.assertEqual(self.bar.cget("mode"), "determinate")
        self.bar.config(value=14)
        self.assertTrue(self._pump(
            lambda: self.bar._timer_id is None and abs(self.bar._shown - 14) < 1e-9))
        self.assertIn("100%", self.bar.display_text())

    def test_wizard_indeterminate_call_sequence(self):
        """复刻 _wizard_set_progress_indeterminate 的调用顺序，不得抛异常。"""
        self.bar.config(maximum=14, value=0)
        self.bar.config(mode="indeterminate")
        self.bar.start(12)
        self.assertTrue(self._pump(lambda: self.bar._phase > 0, timeout=1.0))
        self.bar.stop()
        self.bar.config(mode="determinate")
        self.assertEqual(self.bar.cget("mode"), "determinate")

    def test_destroy_cancels_after_callbacks(self):
        self.bar.start()
        self.top.update()
        getattr(self.bar, "destroy")()
        self.assertIsNone(self.bar._timer_id)
        # 已排的 after 若残留，触发时也不能抛 TclError
        self.top.update()
        self.top.update()

    def test_tones_use_theme_semantic_colors(self):
        palette = wt_theme.get_palette()
        self.bar.set_tone("danger")
        self.assertEqual(self.bar._tone_color(), palette["danger"])
        self.bar.set_tone("success")
        self.assertEqual(self.bar._tone_color(), palette["success"])
        self.bar.set_tone("progress")
        self.assertEqual(self.bar._tone_color(), palette["info"])


class RecentLogHeaderTests(unittest.TestCase):
    """启动时载入历史日志的头部必须给出真实时间范围，不能谎称「最近一次」。"""

    def test_header_reports_time_range_and_does_not_claim_last_run(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app._log_all_lines = []
        captured = []
        app._append_log = lambda message, tag="info": captured.append(str(message))
        fd, path = tempfile.mkstemp(suffix=".log", text=True)
        os.close(fd)
        try:
            with open(path, "w", encoding="utf-8") as fobj:
                fobj.write("[2026-11-15 14:34:29.117] [INFO ] old-line\n")
                fobj.write("[2026-11-16 12:47:24.714] [INFO ] newer-line\n")
            with patch.object(WT_Launcher, "LOG_FILE", path):
                WT_Launcher.LauncherApp._load_recent_log(app)
        finally:
            os.remove(path)
        self.assertTrue(captured)
        header = captured[0]
        self.assertIn("2026-11-15 14:34:29", header)
        self.assertIn("2026-11-16 12:47:24", header)
        self.assertIn("2 行", header)
        self.assertNotIn("最近一次", header)
        self.assertIn("old-line", captured[1])
        self.assertIn("newer-line", captured[2])


class LogFilePersistenceTests(unittest.TestCase):
    """界面运行日志必须落盘：打开日志看到本次运行，而不是旧 RPA 遗留文件。"""

    def _app(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app._log_all_lines = []
        app._persist_ui_log = True
        return app

    def _temp_log(self):
        fd, path = tempfile.mkstemp(suffix=".log", text=True)
        os.close(fd)
        os.remove(path)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    def test_append_log_writes_timestamped_lines_with_level(self):
        path = self._temp_log()
        app = self._app()
        with patch.object(WT_Launcher, "LOG_FILE", path):
            app._append_log("第 1 步开始", tag="system")
            app._append_log("示例告警", tag="warning")
        with open(path, encoding="utf-8") as fobj:
            content = fobj.read()
        self.assertRegex(
            content,
            r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}\] \[INFO \] 第 1 步开始")
        self.assertIn("[WARN ] 示例告警", content)

    def test_history_reload_is_not_written_back(self):
        fd, path = tempfile.mkstemp(suffix=".log", text=True)
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        with open(path, "w", encoding="utf-8") as fobj:
            fobj.write("[2026-10-30 10:00:00.000] [INFO ] old-line\n")
        app = self._app()
        with patch.object(WT_Launcher, "LOG_FILE", path):
            app._load_recent_log()
            app._append_log("本次新行", tag="info")
        with open(path, encoding="utf-8") as fobj:
            content = fobj.read()
        self.assertEqual(content.count("old-line"), 1, "历史行不得重复落盘")
        self.assertIn("本次新行", content)
        self.assertFalse(app._log_reloading)

    def test_reset_run_log_file_clears_previous_run(self):
        fd, path = tempfile.mkstemp(suffix=".log", text=True)
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        with open(path, "w", encoding="utf-8") as fobj:
            fobj.write("[2026-10-30 10:00:00.000] [INFO ] stale\n")
        app = self._app()
        with patch.object(WT_Launcher, "LOG_FILE", path):
            app._reset_run_log_file()
        self.assertFalse(os.path.exists(path))


class LibrarySelectionHelperTests(unittest.TestCase):
    """项目参数预览②的资料库选择 helper（纯逻辑，不开真窗口）。

    覆盖：id/标题两种匹配、旧参数标题式选择能勾回、vault 条目不可选、
    已保存但没扫到的选择补占位行、本地路径去重、保存前逐条解析的
    「拦住 / 只提示」分流。
    """

    def _entry(self, entry_id, title, kind="file"):
        class _Entry:
            def __init__(self, entry_id, title, kind):
                self.id = entry_id
                self.title = title
                self.kind = kind

            def label(self):
                return "[{}]地形 {} · x.tif".format(
                    {"file": "文件", "ogc": "在线", "vault": "仓库"}.get(
                        self.kind, "未知"), self.title)
        return _Entry(entry_id, title, kind)

    def test_match_by_id_case_insensitive(self):
        rows = [("G1", "[文件]地形 实测地形 · a.tif"),
                ("G2", "[在线]地形 ESA · b")]
        self.assertEqual(WT_Launcher._match_saved_selection_indices(rows, ["g1"]), {0})

    def test_match_by_title_from_label(self):
        rows = [("G1", "[文件]地形 实测地形 · a.tif"),
                ("G2", "[在线]地形 ESA · b")]
        self.assertEqual(
            WT_Launcher._match_saved_selection_indices(rows, ["实测地形"]), {0})

    def test_match_by_explicit_title_column(self):
        rows = [("G1", "任意标签", "实测地形")]
        self.assertEqual(
            WT_Launcher._match_saved_selection_indices(rows, ["实测地形"]), {0})

    def test_exact_title_with_separator_is_matched(self):
        """P2-5：Title 里带 ` · ` 的条目必须按精确 title 勾中（标签反推会被截断）。"""
        rows = [("G1", "[文件]地形 地形分幅A · 组B · a.tif · EPSG:4531",
                 "地形分幅A · 组B")]
        self.assertEqual(
            WT_Launcher._match_saved_selection_indices(rows, ["地形分幅A · 组B"]),
            {0})
        # 旧兜底（从标签里切）确实会截断——这正是不能拿它做新登记回勾的原因。
        self.assertEqual(
            WT_Launcher._library_label_title(rows[0][1]), "地形分幅A")  # 截掉 " · 组B"

    def test_no_match_returns_empty(self):
        rows = [("G1", "[文件]地形 实测地形 · a.tif")]
        self.assertEqual(WT_Launcher._match_saved_selection_indices(rows, ["别的"]), set())

    def test_label_title_extraction(self):
        self.assertEqual(
            WT_Launcher._library_label_title("[文件]地形 实测地形 · a.tif · EPSG:4321"),
            "实测地形")
        self.assertEqual(
            WT_Launcher._library_label_title("[已保存] 旧选择"), "旧选择")
        self.assertEqual(WT_Launcher._library_label_title(""), "")

    def test_build_library_rows_skips_vault_and_keeps_saved(self):
        entries = [self._entry("G1", "实测地形", "file"),
                   self._entry("V1", "仓库里的文件", "vault")]
        rows = WT_Launcher._build_library_rows(entries, ["G1", "旧条目"])
        selectors = [row[0] for row in rows]
        self.assertEqual(selectors, ["G1", "旧条目"])
        self.assertIn("当前扫描未找到", rows[1][1])
        # 新扫到的行带精确 title（第三列）；占位行没有 title（旧数据走标签兜底）。
        self.assertEqual(rows[0][2], "实测地形")

    def test_build_library_rows_only_takes_ogc_and_file(self):
        """可选列表只收 kind in (ogc, file)：vault 未入库、unknown 无来源都不可选。"""
        entries = [self._entry("G1", "实测地形", "file"),
                   self._entry("G2", "在线地形", "ogc"),
                   self._entry("V1", "仓库里的文件", "vault"),
                   self._entry("U1", "无来源条目", "unknown")]
        rows = WT_Launcher._build_library_rows(entries, [])
        self.assertEqual([row[0] for row in rows], ["G1", "G2"])

    def test_scan_notes_report_vault_limit(self):
        """vault 扫描达到上限时，状态栏必须说「只显示前 N 个」。"""

        class _Vault:
            kind = "vault"
            note = "vault 中已存在但 GeoData 目录未登记（需先在 MUP 资料库导入）；" \
                   "扫描只显示前 500 个文件"

        class _Plain:
            kind = "file"
            note = ""

        text = WT_Launcher._library_scan_notes([_Plain()], [_Vault()])
        self.assertIn("仅显示前 500 个文件", text)
        self.assertIn("其余未列出", text)
        # 没达到上限时不说这句
        text = WT_Launcher._library_scan_notes([_Plain()], [])
        self.assertNotIn("仅显示前", text)

    def test_excel_chain_worker_forwards_library_selection_lists(self):
        """P0：预览②勾的库内分幅/本地分幅必须原样进 build_workbook 的 overrides。

        漏掉这三个键的后果很隐蔽：工作簿静默走本地 tif，用户以为挂的是库内分幅。
        """
        import mup_excel_build
        import mup_project_excel_fill

        captured = {}

        class _FakeResult:
            ok = True
            warnings = []
            missing = []
            errors = []
            workbook_path = "fake.xlsx"
            rows = {}

        def _fake_build_workbook(work_dir, out_xlsx, template=None, overrides=None):
            captured["overrides"] = overrides
            # worker 会按运行选项删页（导出页/综合页）：路径必须是真工作簿。
            import openpyxl
            workbook = openpyxl.Workbook()
            workbook.active.title = "project"
            workbook.save(str(out_xlsx))
            return _FakeResult()

        app = object.__new__(WT_Launcher.LauncherApp)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        params = {
            "work_dir": tmp,
            "mode": "build",
            "template": "",
            "xlsx": os.path.join(tmp, "out.xlsx"),
            "db": "MUPLocalDb_demo_verify",
            "out_dir": os.path.join(tmp, "out"),
            "vault_root": "",
            "site_name": "S",
            "synthesis_name": "",
            "skip_synthesis": False,
            "apply": False,
            "terrain_selections": ["g-tile-a", {"id": "g-tile-b"}],
            "roughness_selections": ["ROUGH_1"],
            "terrain_files": [r"D:\tiles\1.tif"],
        }
        with patch.object(mup_project_excel_fill, "build_workbook",
                          _fake_build_workbook), \
                patch.object(mup_excel_build, "run_chain", return_value={
                    "ok": True, "warnings": [], "steps": [], "errors": [],
                    "stopped": None, "rollback_summary": None}):
            code, _manifest = app._excel_chain_worker(
                params, lambda *args, **kwargs: None)
        self.assertEqual(code, 0)
        overrides = captured["overrides"]
        self.assertEqual(overrides["terrain_selections"],
                         ["g-tile-a", {"id": "g-tile-b"}])
        self.assertEqual(overrides["roughness_selections"], ["ROUGH_1"])
        self.assertEqual(overrides["terrain_files"], [r"D:\tiles\1.tif"])
        # 原样转发：不能被字符串化、不能被清空
        self.assertIsInstance(overrides["terrain_selections"], list)
        self.assertIsInstance(overrides["terrain_files"], list)

    def test_excel_chain_worker_forwards_turbine_library_selection(self):
        """机型库直接选用必须原样进 build_workbook overrides。

        漏转发这四个键时，工作簿仍按 .wtg 建型；库里已有同名机型就会在 validate
        阶段失败（内网 2026-12-07「同名机型/同密度出现 2 次」）。单独回归，
        防止 _wizard_param_overrides 映射了却在白名单处被丢掉。
        """
        import mup_excel_build
        import mup_project_excel_fill

        captured = {}

        class _FakeResult:
            ok = True
            warnings = []
            missing = []
            errors = []
            workbook_path = "fake.xlsx"
            rows = {}

        def _fake_build_workbook(work_dir, out_xlsx, template=None, overrides=None):
            captured["overrides"] = overrides
            import openpyxl
            workbook = openpyxl.Workbook()
            workbook.active.title = "project"
            workbook.save(str(out_xlsx))
            return _FakeResult()

        app = object.__new__(WT_Launcher.LauncherApp)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        params = {
            "work_dir": tmp,
            "mode": "build",
            "template": "",
            "xlsx": os.path.join(tmp, "out.xlsx"),
            "db": "MUPLocalDb_demo_verify",
            "out_dir": os.path.join(tmp, "out"),
            "vault_root": "",
            "site_name": "S",
            "synthesis_name": "",
            "skip_synthesis": False,
            "apply": False,
            "turbine_source": "library",
            "turbine_type": "WT10000D230C5",
            "cp_version": "A.5-Cp0.429",
            "turbine_type_id": "type-9",
            "turbine_version_id": "ver-9",
            "turbine_source_db": "MUPLocalDb_demo_verify",
        }
        with patch.object(mup_project_excel_fill, "build_workbook",
                          _fake_build_workbook), \
                patch.object(mup_excel_build, "run_chain", return_value={
                    "ok": True, "warnings": [], "steps": [], "errors": [],
                    "stopped": None, "rollback_summary": None}):
            code, _manifest = app._excel_chain_worker(
                params, lambda *args, **kwargs: None)
        self.assertEqual(code, 0)
        overrides = captured["overrides"]
        self.assertEqual(overrides["turbine_source"], "library")
        self.assertEqual(overrides["turbine_type"], "WT10000D230C5")
        self.assertEqual(overrides["cp_version"], "A.5-Cp0.429")
        self.assertEqual(overrides["turbine_type_id"], "type-9")
        self.assertEqual(overrides["turbine_version_id"], "ver-9")
        self.assertEqual(overrides["turbine_source_db"], "MUPLocalDb_demo_verify")

    def test_merge_local_paths_dedupes_and_keeps_order(self):
        merged = WT_Launcher._merge_local_paths(
            [r"D:\a\1.tif"], [r"D:\a\1.tif", r"D:\a\2.tif"])
        self.assertEqual(merged, [r"D:\a\1.tif", r"D:\a\2.tif"])

    def test_excel_chain_worker_forwards_synthesis_wt_type_version(self):
        """W14：「详细设置 → 综合设置 → 机型版本」必须原样进 build_workbook overrides。"""
        import mup_excel_build
        import mup_project_excel_fill

        captured = {}

        class _FakeResult:
            ok = True
            warnings = []
            missing = []
            errors = []
            workbook_path = "fake.xlsx"
            rows = {}

        def _fake_build_workbook(work_dir, out_xlsx, template=None, overrides=None):
            captured["overrides"] = overrides
            # worker 会按运行选项删页（导出页/综合页）：路径必须是真工作簿。
            import openpyxl
            workbook = openpyxl.Workbook()
            workbook.active.title = "project"
            workbook.save(str(out_xlsx))
            return _FakeResult()

        app = object.__new__(WT_Launcher.LauncherApp)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        params = {
            "work_dir": tmp, "mode": "build", "template": "",
            "xlsx": os.path.join(tmp, "out.xlsx"),
            "db": "MUPLocalDb_demo_verify", "out_dir": os.path.join(tmp, "out"),
            "vault_root": "", "site_name": "S", "synthesis_name": "",
            "skip_synthesis": False, "apply": False,
            "synthesis_wt_type_version": "华润-0.429",
        }
        with patch.object(mup_project_excel_fill, "build_workbook",
                          _fake_build_workbook), \
                patch.object(mup_excel_build, "run_chain", return_value={
                    "ok": True, "warnings": [], "steps": [], "errors": [],
                    "stopped": None, "rollback_summary": None}):
            code, _manifest = app._excel_chain_worker(
                params, lambda *args, **kwargs: None)
        self.assertEqual(code, 0)
        self.assertEqual(captured["overrides"]["synthesis_wt_type_version"],
                         "华润-0.429")

    def test_validate_selection_rows_ok(self):
        errors, warnings = WT_Launcher._validate_selection_rows(
            {"terrain": ["G1"]}, lambda kind, selector: {"id": selector})
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_validate_selection_rows_blocks_missing_entry(self):
        import mup_environment_library as mel
        import mup_weather_import as mw

        def resolve(kind, selector):
            raise mel.LibraryError(
                mw.ImportCode.PRECONDITION, "库内没有地形条目 {}".format(selector))

        errors, warnings = WT_Launcher._validate_selection_rows(
            {"terrain": ["G1"]}, resolve,
            db_guard_code=mw.ImportCode.DB_GUARD)
        self.assertEqual(len(errors), 1)
        self.assertIn("库内没有地形条目", errors[0])
        self.assertEqual(warnings, [])

    def test_validate_selection_rows_warns_when_db_unreachable(self):
        import mup_environment_library as mel
        import mup_weather_import as mw

        def resolve(kind, selector):
            raise mel.LibraryError(
                mw.ImportCode.DB_GUARD,
                "无法读取 MUPLocalDb_x_verify.dbo.GeoData: "
                "Login failed for user 'mup': Password=secret")

        errors, warnings = WT_Launcher._validate_selection_rows(
            {"terrain": ["G1"]}, resolve,
            db_guard_code=mw.ImportCode.DB_GUARD)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("资料库不可达", warnings[0])
        self.assertNotIn("secret", warnings[0])
        self.assertIn("<REDACTED>", warnings[0])

    def test_validate_selection_rows_reports_each_selector(self):
        def resolve(kind, selector):
            if selector == "bad":
                raise RuntimeError("条目不可用")
            return {"id": selector}

        errors, _warnings = WT_Launcher._validate_selection_rows(
            {"terrain": ["G1", "bad"], "roughness": ["R1"]}, resolve)
        self.assertEqual(len(errors), 1)
        self.assertIn("bad", errors[0])

    def test_redact_credentials_masks_password(self):
        text = WT_Launcher._redact_credentials(
            "Login failed: Password=hunter2; Server=db01")
        self.assertNotIn("hunter2", text)
        self.assertIn("<REDACTED>", text)

    def test_prune_old_chain_workbooks_keeps_current_and_foreign_files(self):
        """只删同名项目旧的自动产物；本次文件、其它项目与手改名的文件都保留。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        deliver = os.path.join(tmp, "04-WT输出")
        internal = os.path.join(deliver, "_链路中间")
        os.makedirs(internal)
        old1 = os.path.join(internal, "DEMO_全链_20260101_010101.xlsx")
        old2 = os.path.join(internal, "DEMO_全链_20260102_010101.xlsx")
        current = os.path.join(internal, "DEMO_全链_20260103_010101.xlsx")
        other_project = os.path.join(internal, "OTHER_全链_20260101_010101.xlsx")
        manual = os.path.join(internal, "DEMO_全链_最终版.xlsx")
        legacy = os.path.join(deliver, "DEMO_全链_20251231_010101.xlsx")
        for path in (old1, old2, current, other_project, manual, legacy):
            with open(path, "wb") as fh:
                fh.write(b"x")

        removed, failures = WT_Launcher.LauncherApp._prune_old_chain_workbooks(
            current, extra_dirs=(deliver,))
        self.assertEqual(failures, [])
        self.assertEqual(sorted(removed), sorted([old1, old2, legacy]))
        self.assertTrue(os.path.isfile(current))
        self.assertTrue(os.path.isfile(other_project))
        self.assertTrue(os.path.isfile(manual))

    def test_prune_old_chain_workbooks_ignores_custom_workbook_path(self):
        """用户自选/改名的当前工作簿不触发清理（没有可信的自动产物身份）。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        old = os.path.join(tmp, "DEMO_全链_20260101_010101.xlsx")
        current = os.path.join(tmp, "my_report.xlsx")
        for path in (old, current):
            with open(path, "wb") as fh:
                fh.write(b"x")
        removed, failures = WT_Launcher.LauncherApp._prune_old_chain_workbooks(current)
        self.assertEqual((removed, failures), ([], []))
        self.assertTrue(os.path.isfile(old))

    def test_excel_chain_worker_prunes_previous_generated_workbooks(self):
        """每次生成新工作簿后清掉同名项目旧工作簿（含 04-WT输出 根的历史遗留）。"""
        import mup_excel_build
        import mup_project_excel_fill

        app = object.__new__(WT_Launcher.LauncherApp)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        deliver = os.path.join(tmp, "04-WT输出")
        internal = os.path.join(deliver, "_链路中间")
        os.makedirs(internal)
        old = os.path.join(internal, "DEMO_全链_20260101_010101.xlsx")
        legacy = os.path.join(deliver, "DEMO_全链_20251231_010101.xlsx")
        for path in (old, legacy):
            with open(path, "wb") as fh:
                fh.write(b"old")
        xlsx = os.path.join(internal, "DEMO_全链_20260102_010101.xlsx")

        class _FakeResult:
            ok = True
            warnings = []
            missing = []
            errors = []
            rows = {}

        def _fake_build_workbook(work_dir, out_xlsx, template=None, overrides=None):
            import openpyxl
            workbook = openpyxl.Workbook()
            workbook.active.title = "project"
            workbook.save(str(out_xlsx))
            result = _FakeResult()
            result.workbook_path = str(out_xlsx)
            return result

        params = {
            "work_dir": tmp, "mode": "build", "template": "",
            "xlsx": xlsx, "db": "MUPLocalDb_demo_verify",
            "out_dir": os.path.join(deliver, "excel_chain_x"),
            "deliver_dir": deliver, "vault_root": "",
            "site_name": "S", "synthesis_name": "",
            "skip_synthesis": False, "apply": False,
        }
        with patch.object(mup_project_excel_fill, "build_workbook",
                          _fake_build_workbook), \
                patch.object(mup_excel_build, "run_chain", return_value={
                    "ok": True, "warnings": [], "steps": [], "errors": [],
                    "stopped": None, "rollback_summary": None}):
            code, _manifest = app._excel_chain_worker(
                params, lambda *args, **kwargs: None)

        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(xlsx))
        self.assertFalse(os.path.exists(old))
        self.assertFalse(os.path.exists(legacy))


class _SyncStartThread:
    """把 threading.Thread(...).start() 变成同步执行（测试里不启真线程）。"""

    def __init__(self, target=None, daemon=None, **kwargs):
        self._target = target

    def start(self):
        if self._target is not None:
            self._target()


class WizardProdSessionGrantTests(unittest.TestCase):
    """主库写入确认：本会话同库只问一次。

    用户反馈（2026-11-25）：每次点「开始全链构建」都要手输 MUPDB。现在首次确认
    成功后，授权只留在进程内存；换目标库 / 切换「允许写入主库」/ 重启都重新询问。
    覆盖：
      a) 首次确认 → 第二次同库不再弹窗且直接进入执行；
      b) 目标库变化后重新要求确认；
      c) 切换「允许写入主库」后重新要求确认；
      d) dry-run 从不弹窗，也不留会话授权；
      e) 未确认时 _wizard_launch_chain 的启动守卫仍拒绝；
      f) 跳过弹窗时状态栏有可见提示（不静默）。
    """

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = self.root
        self.app.theme = wt_theme.get_palette()
        self.app.project_work_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.app.project_work_dir, True)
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
        # 起链本身另有用例覆盖；这里只验证「确认门 + 是否放行到起链」。
        self.app._wizard_launch_chain = MagicMock()
        self.app._wizard_db_health = MagicMock(return_value={
            "state": "usable", "exists": True, "identity_count": 1, "prod": True,
            "message": "主库可用。",
        })
        self._db_list_patch = patch.object(
            WT_Launcher.LauncherApp, "_copy_db_list", return_value=[])
        self._db_list_patch.start()
        self.addCleanup(self._db_list_patch.stop)
        self.container = tk.Frame(self.root)
        self.container.pack()
        self.addCleanup(self.container.destroy)
        self.app._build_wizard_panel(self.container)
        self.app.wizard_site_var.set("")
        self.app.wizard_out_var.set("")
        self.app.wizard_vault_var.set("")
        self.app.wizard_skip_synthesis_var.set(True)
        self.app.wizard_dry_run_var.set(False)

    def _select_prod_db(self, db="MUPLocalDb", allow_prod=True):
        # set() 会同步触发 wizard_db_var 的 trace → _wizard_db_text_changed。
        self.app.wizard_db_var.set(db)
        self.app.wizard_prod_var.set(bool(allow_prod))

    def _start(self, ask, typed="MUPLocalDb"):
        """点一次「开始全链构建」：对话桩 + 同步线程（库检查不连 SQL）。"""
        mock_instance = MagicMock()
        mock_instance.show.return_value = (typed is not None and str(typed).strip().lower() in ("muplocaldb", "mupdb"))
        ask.return_value = mock_instance
        # 主库确认按 PySide6 优先；本用例替身的是 Tk 对话框，必须显式关掉 Qt 分支。
        with patch("wt_wizard_dialogs.DangerConfirmDialog", ask), \
                patch("wt_wizard_dialogs_qt.is_qt_available", return_value=False), \
                patch.object(WT_Launcher.threading, "Thread", _SyncStartThread):
            self.app._wizard_start()
            self.root.update()
            # 真实运行里链结束才会重新开放按钮；桩里起链是 no-op，这里显式复位，
            # 否则第二次 _wizard_start 会被「正在运行」守卫挡掉。
            self.app._wizard_set_busy(False)

    def test_same_db_asks_once_per_session(self):
        """a) 首次手输库名，第二次同库直接执行，只弹一次。"""
        self._select_prod_db()
        ask = MagicMock()
        self._start(ask)
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(self.app._wizard_launch_chain.call_count, 1)
        call_kwargs = ask.call_args.kwargs
        call_args = ask.call_args.args
        note = call_kwargs.get("note") or (call_args[3] if len(call_args) > 3 else "")
        self.assertIn("本会话内对同一目标库不再重复询问", note)
        self._start(ask)
        self.assertEqual(ask.call_count, 1)          # 第二次不再弹窗
        self.assertEqual(self.app._wizard_launch_chain.call_count, 2)
        self.assertEqual(self.app._wizard_prod_confirmed_for, "MUPLocalDb")

    def test_db_change_asks_again(self):
        """b) 换目标库 → 旧授权作废，重新手输库名。"""
        self._select_prod_db()
        ask = MagicMock()
        self._start(ask)
        self.assertEqual(ask.call_count, 1)
        self._select_prod_db("MUPDB")
        self.assertIsNone(self.app._wizard_prod_session_grant_for("MUPDB"))
        self._start(ask, typed="MUPDB")
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(self.app._wizard_prod_confirmed_for, "MUPDB")
        self.assertEqual(self.app._wizard_launch_chain.call_args.args[0], "MUPDB")

    def test_toggling_prod_write_asks_again(self):
        """c) 取消再重新勾选「允许写入主库」→ 授权作废，重新手输库名。"""
        self._select_prod_db()
        ask = MagicMock()
        self._start(ask)
        self.assertEqual(ask.call_count, 1)
        # 取消勾选：控件 command 回调（与用户点击同一入口）
        self.app.wizard_prod_var.set(False)
        self.app._wizard_db_text_changed()
        self.assertIsNone(self.app._wizard_prod_session_grant_for("MUPLocalDb"))
        # 重新勾选
        self.app.wizard_prod_var.set(True)
        self.app._wizard_db_text_changed()
        self._start(ask)
        self.assertEqual(ask.call_count, 2)

    def test_dry_run_never_prompts_and_keeps_no_grant(self):
        """d) dry-run 不弹窗，也不留下会话授权（之后真实写入仍要确认）。"""
        self._select_prod_db()
        self.app.wizard_dry_run_var.set(True)
        ask = MagicMock()
        self._start(ask)
        self.assertEqual(ask.call_count, 0)
        self.assertIsNone(self.app._wizard_prod_session_grant_for("MUPLocalDb"))
        self.app.wizard_dry_run_var.set(False)
        self._start(ask)
        self.assertEqual(ask.call_count, 1)

    def test_unconfirmed_prod_launch_is_still_refused(self):
        """e) 取消确认后不带「本次已确认」直接启动 → 守卫拒绝，不起链。"""
        self._select_prod_db()
        ask = MagicMock()
        self._start(ask, typed=None)                 # 用户在弹窗里取消
        self.assertEqual(ask.call_count, 1)
        self.app._wizard_launch_chain.assert_not_called()
        self.assertEqual(self.app._wizard_prod_confirmed_for, "")
        self.assertIsNone(self.app._wizard_prod_session_grant_for("MUPLocalDb"))
        # 即使内存里留着该库的会话授权，没有本次确认的启动一律拒绝
        del self.app._wizard_launch_chain
        self.app._wizard_prod_session_grant = {"db": "muplocaldb", "at": "10:00"}
        self.app._wizard_launch_chain("MUPLocalDb", allow_prod=True)
        self.app._excel_chain_start.assert_not_called()
        self.assertTrue(any(
            call.args[0] == "showerror" and "未经过本次库名确认" in str(call.args[2])
            for call in self.app._datalayer_dlg.call_args_list))

    def test_skipped_prompt_leaves_visible_status_note(self):
        """f) 跳过弹窗不静默：状态栏出现「本会话已确认写入（HH:MM）」。"""
        self._select_prod_db()
        ask = MagicMock()
        self._start(ask)
        self._start(ask)
        status = self.app.wizard_run_status_var.get()
        self.assertIn("本会话已确认写入", status)
        self.assertIn("本次不再询问", status)
        self.assertRegex(status, r"\d{2}:\d{2}")

    def test_launch_status_keeps_session_note_visible(self):
        """起链状态栏也带「本会话已确认写入」：整条链运行期间都看得见。"""
        self._select_prod_db()
        self._start(MagicMock())              # 首次手输确认，留下会话授权
        del self.app._wizard_launch_chain     # 用真实起链方法（_excel_chain_start 仍是桩）
        self.app._wizard_prod_confirmed_for = "MUPLocalDb"
        self.app.wizard_vault_var.set(self.app.project_work_dir)
        self.app._wizard_launch_chain("MUPLocalDb", allow_prod=True)
        self.app._excel_chain_start.assert_called_once()
        status = self.app.wizard_run_status_var.get()
        self.assertIn("写入主库（危险）", status)
        self.assertIn("本会话已确认写入", status)

    def test_grant_matches_db_name_case_insensitively(self):
        self.app._wizard_prod_session_grant = {"db": "muplocaldb", "at": "09:05"}
        self.assertIsNotNone(
            self.app._wizard_prod_session_grant_for("  MUPLocalDb "))
        self.assertIsNone(self.app._wizard_prod_session_grant_for("MUPDB"))

    def test_register_gate_keeps_its_own_prompt(self):
        """资料库登记复用同一道门，但不享受会话授权、文案也不带免问承诺。"""
        self._select_prod_db()
        mock_dlg_cls = MagicMock()
        mock_instance = MagicMock()
        mock_instance.show.return_value = True
        mock_dlg_cls.return_value = mock_instance
        with patch("wt_wizard_dialogs.DangerConfirmDialog", mock_dlg_cls), \
                patch("wt_wizard_dialogs_qt.is_qt_available", return_value=False):
            ok = self.app._wizard_confirm_prod_write(
                "MUPLocalDb", detail="本次会把选中的 vault 文件登记行写入主库。")
        self.assertTrue(ok)
        self.assertEqual(mock_dlg_cls.call_count, 1)
        kwargs = mock_dlg_cls.call_args.kwargs
        args = mock_dlg_cls.call_args.args
        detail = kwargs.get("detail") or (args[2] if len(args) > 2 else "")
        note = kwargs.get("note") or (args[3] if len(args) > 3 else "")
        self.assertIn("登记行写入主库", detail)
        self.assertNotIn("本会话内对同一目标库不再重复询问", note)
        self.assertIsNone(self.app._wizard_prod_session_grant_for("MUPLocalDb"))

    def test_prod_confirm_prefers_qt_dialog(self):
        """有 PySide6 时主库确认走 Qt；Tk 对话框不得再弹（双弹=重复确认）。"""
        with patch("wt_wizard_dialogs_qt.is_qt_available", return_value=True), \
                patch("wt_wizard_dialogs_qt.open_danger_confirm_qt",
                      return_value=True) as qt, \
                patch("wt_wizard_dialogs.DangerConfirmDialog") as tk:
            ok = self.app._wizard_confirm_prod_write(
                "MUPLocalDb", detail="本次链写主库。", note="会话免问")
        self.assertTrue(ok)
        self.assertEqual(qt.call_count, 1)
        tk.assert_not_called()
        args, kwargs = qt.call_args
        self.assertEqual(args[1], "MUPLocalDb")
        self.assertEqual(kwargs.get("detail"), "本次链写主库。")
        self.assertEqual(kwargs.get("note"), "会话免问")

    def test_prod_confirm_qt_cancel_does_not_reopen_tk(self):
        """Qt 里点取消就是取消，不能回退 Tk 再问一次。"""
        with patch("wt_wizard_dialogs_qt.is_qt_available", return_value=True), \
                patch("wt_wizard_dialogs_qt.open_danger_confirm_qt",
                      return_value=False), \
                patch("wt_wizard_dialogs.DangerConfirmDialog") as tk:
            ok = self.app._wizard_confirm_prod_write("MUPLocalDb")
        self.assertFalse(ok)
        tk.assert_not_called()

    def test_prod_confirm_falls_back_to_tk_when_qt_raises(self):
        """Qt 初始化/执行异常时回退同一道 Tk 门（仍须逐字输入库名）。"""
        tk_cls = MagicMock()
        tk_cls.return_value.show.return_value = True
        with patch("wt_wizard_dialogs_qt.is_qt_available", return_value=True), \
                patch("wt_wizard_dialogs_qt.open_danger_confirm_qt",
                      side_effect=RuntimeError("qt boom")), \
                patch("wt_wizard_dialogs.DangerConfirmDialog", tk_cls):
            ok = self.app._wizard_confirm_prod_write("MUPLocalDb")
        self.assertTrue(ok)
        self.assertEqual(tk_cls.call_count, 1)


class SimpleModeChainSyncTests(unittest.TestCase):
    """分步执行 ↔ 全链构建的静态同步口径（2026-11-28 方案 B）。

    覆盖：
      1. SHEET_TO_SIMPLE_SECTION 覆盖 CHAIN 全部 14 个 sheet 键 + 2 个发送步，
         且每个落点都是存在的 SIMPLE_SECTIONS 卡片键（config 曾漏映射致修复跳转落空）；
      2. CARD_CHAIN_STEPS 与 SHEET_TO_SIMPLE_SECTION 互相咬合（chips 不漏不漂）；
      3. chips 词表与全链进度行同源（WIZARD_STAGE_LABELS / EXTRA_STAGE_LABELS）；
      4. chips 控件按同词表渲染。
    """
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def _bare_app(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.theme = wt_theme.get_palette()
        return app

    def test_sheet_to_simple_section_covers_full_chain(self):
        import mup_excel_build
        simple_keys = {sec["key"] for sec in WT_Launcher.LauncherApp.SIMPLE_SECTIONS}
        chain_keys = list(mup_excel_build.SHEET_ORDER) + ["send-cfd", "send-synthesis"]
        for key in chain_keys:
            target = WT_Launcher.LauncherApp.SHEET_TO_SIMPLE_SECTION.get(key)
            self.assertIn(
                target, simple_keys,
                msg="链步骤 {} 的修复落点 {} 不是存在的分步卡片".format(key, target))
        self.assertIn("config", WT_Launcher.LauncherApp.SHEET_TO_SIMPLE_SECTION)

    def test_card_chain_steps_bijection_with_sheet_map(self):
        import mup_excel_build
        app_cls = WT_Launcher.LauncherApp
        chain_keys = set(mup_excel_build.SHEET_ORDER) | {"send-cfd", "send-synthesis"}
        covered = []
        for card_key, steps in app_cls.CARD_CHAIN_STEPS.items():
            for step in steps:
                covered.append(step)
                self.assertEqual(
                    app_cls.SHEET_TO_SIMPLE_SECTION.get(step), card_key,
                    msg="chips 说 {} 属于 {} 卡，修复映射却是 {}".format(
                        step, card_key, app_cls.SHEET_TO_SIMPLE_SECTION.get(step)))
        self.assertEqual(
            set(covered), chain_keys,
            msg="chips 覆盖与链步骤集合不一致：缺 {} 多 {}".format(
                chain_keys - set(covered), set(covered) - chain_keys))

    def test_card_chain_step_labels_use_wizard_vocabulary(self):
        app_cls = WT_Launcher.LauncherApp
        vocabulary = dict(app_cls.WIZARD_STAGE_LABELS)
        vocabulary.update(app_cls.EXTRA_STAGE_LABELS)
        for card_key, steps in app_cls.CARD_CHAIN_STEPS.items():
            labels = app_cls._card_chain_step_labels(card_key)
            self.assertEqual(len(labels), len(steps), msg=card_key)
            for step, label in zip(steps, labels):
                self.assertEqual(label, vocabulary[step], msg=card_key)

    def test_card_chain_chips_render_labels(self):
        app = self._bare_app()
        row = app._build_card_chain_chips(tk.Frame(self.root), "element")
        texts = [c.cget("text") for c in row.winfo_children()
                 if isinstance(c, tk.Label)]
        # 第一个 Label 是「链步骤:」前缀，其余是 chips
        self.assertEqual(texts[0], "链步骤:")
        self.assertEqual(
            tuple(texts[1:]),
            ("元素", "绘图 / 计算域", "元素配置"),
            msg="元素卡 chips 应与全链页词表逐字一致")


class TestWizardP0Enhancements(unittest.TestCase):
    """P0-A 全链向导增强测试集。

    覆盖：
      1. 主 CTA 软门禁三态：空目录/空库名 disabled；二者非空 normal，即使未检查库；
      2. 生产主库视觉分流与会话授权条：警告盒显隐、授权条显隐、撤销授权只清内存且提示；
      3. 步骤 3 长说明折叠：默认隐藏、展开后原文可见；
      4. 运行选项完整性：所有 Checkbutton 变量与默认值保持不变；
      5. 失败卡呈现：失败时展开显示 failed_sheet、根因摘要与建议，点击「到分步修复」仍调用 _wizard_goto_fix。
    """
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = self.root
        self.app.theme = wt_theme.get_palette()
        self.app.project_work_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.app.project_work_dir, True)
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
        self.app._wizard_launch_chain = MagicMock()
        self.app._wizard_db_health = MagicMock(return_value={
            "state": "usable", "exists": True, "identity_count": 1, "prod": False,
            "message": "副本库可用。",
        })
        self._db_list_patch = patch.object(
            WT_Launcher.LauncherApp, "_copy_db_list", return_value=[])
        self._db_list_patch.start()
        self.addCleanup(self._db_list_patch.stop)
        self.container = tk.Frame(self.root)
        self.container.pack()
        self.addCleanup(self.container.destroy)
        self.app._build_wizard_panel(self.container)

    def test_cta_soft_gate_states(self):
        # 1. 初始状态：work_dir 有效，db 有默认值 -> NORMAL
        self.app.wizard_db_var.set("test_db")
        self.app._wizard_update_cta_state()
        self.assertEqual(self.app.btn_wizard_start.cget("state"), tk.NORMAL)

        # 2. 库名为空 -> DISABLED
        self.app.wizard_db_var.set("")
        self.app._wizard_update_cta_state()
        self.assertEqual(self.app.btn_wizard_start.cget("state"), tk.DISABLED)

        # 3. 库名非空但项目文件夹为空 -> DISABLED
        self.app.wizard_db_var.set("test_db")
        self.app.project_work_dir = ""
        self.app._wizard_update_cta_state()
        self.assertEqual(self.app.btn_wizard_start.cget("state"), tk.DISABLED)

        # 4. 目录不存在 -> DISABLED
        self.app.project_work_dir = r"Z:\non_existent_folder_9999"
        self.app._wizard_update_cta_state()
        self.assertEqual(self.app.btn_wizard_start.cget("state"), tk.DISABLED)

    def test_prod_warning_box_and_grant_bar_revoke(self):
        # 普通副本库：警告盒与授权条隐藏
        self.app.wizard_db_var.set("MUPLocalDb_verify")
        self.app._wizard_db_text_changed()
        self.assertFalse(self.app.wizard_prod_warning_box.winfo_manager())
        self.assertFalse(self.app.wizard_prod_grant_bar.winfo_manager())

        # 切换为主库：警告盒显示，但尚未授权所以授权条隐藏
        self.app.wizard_db_var.set("MUPLocalDb")
        self.app._wizard_db_text_changed()
        self.assertEqual(self.app.wizard_prod_warning_box.winfo_manager(), "pack")
        self.assertFalse(self.app.wizard_prod_grant_bar.winfo_manager())

        # 模拟获得授权：授权条显示
        self.app._wizard_grant_prod_session("MUPLocalDb")
        self.assertEqual(self.app.wizard_prod_grant_bar.winfo_manager(), "pack")
        self.assertIn("生产主库", self.app.wizard_prod_grant_label.cget("text"))

        # 点击撤销授权：授权被清空，授权条隐藏，状态栏提示
        self.app._wizard_revoke_prod_grant()
        self.assertIsNone(self.app._wizard_prod_session_grant)
        self.assertEqual(self.app._wizard_prod_confirmed_for, "")
        self.assertFalse(self.app.wizard_prod_grant_bar.winfo_manager())
        self.assertIn("已撤销主库写入授权", self.app.wizard_run_status_var.get())

    def test_notes_toggle_and_variables_preserved(self):
        # 运行选项变量仍在
        self.assertIsInstance(self.app.wizard_dry_run_var, tk.BooleanVar)
        self.assertIsInstance(self.app.wizard_vault_preflight_var, tk.BooleanVar)
        self.assertIsInstance(self.app.wizard_skip_synthesis_var, tk.BooleanVar)
        self.assertIsInstance(self.app.wizard_send_cfd_var, tk.BooleanVar)
        self.assertIsInstance(self.app.wizard_send_synthesis_var, tk.BooleanVar)

        # 默认折叠隐藏
        self.assertFalse(self.app.wizard_notes_collapsible.winfo_manager())
        self.assertIn("▸", self.app.wizard_notes_toggle.cget("text"))

        # 点击展开
        self.app._wizard_toggle_notes()
        self.assertEqual(self.app.wizard_notes_collapsible.winfo_manager(), "pack")
        self.assertIn("▾", self.app.wizard_notes_toggle.cget("text"))
        note = self.app.wizard_notes_label.cget("text")
        self.assertIn("说明：新站点从零建综合", note)
        # 现行版式：-m1 与 -Mapping 各走一次 seed，-m4/-m10 克隆 -m1。
        self.assertIn("-m4/-m10 克隆 -m1", note)
        self.assertNotIn("其余 3 张", note)

        # 再次点击收起
        self.app._wizard_toggle_notes()
        self.assertFalse(self.app.wizard_notes_collapsible.winfo_manager())

    def test_failure_reason_card_displays_and_invokes_goto_fix(self):
        # 模拟全链失败
        report = {
            "steps": [
                {"sheet": "project", "status": "ok", "rows": 1},
                {"sheet": "cfd", "status": "failed", "message": "CFD 网格剖分失败"},
            ],
            "failure_stage": "cfd",
        }
        self.app._excel_chain_last_report = report
        self.app._wizard_last_error = "CFD 错误"
        self.app._wizard_on_finish("全链构建", 1, report)

        self.assertEqual(self.app._wizard_last_failed_sheet, "cfd")
        self.assertEqual(self.app.wizard_fail_reason_card.winfo_manager(), "pack")
        self.assertIn("CFD 对象", self.app.wizard_fail_stage_label.cget("text"))
        self.assertIn("CFD 错误", self.app.wizard_fail_reason_label.cget("text"))
        self.assertIn("分步修复", self.app.wizard_fail_next_label.cget("text"))

        # 点击「到分步执行修复」
        self.app._wizard_goto_fix()
        self.app._switch_ui_mode.assert_called_once_with("simple", focus_section="cfd")

        # 再次成功运行则隐藏失败卡
        success_report = {"steps": [{"sheet": "project", "status": "ok", "rows": 1}]}
        self.app._excel_chain_last_report = success_report
        self.app._wizard_on_finish("全链构建", 0, success_report)
        self.assertFalse(self.app.wizard_fail_reason_card.winfo_manager())

    def test_timeline_keys_match_wizard_stages_strictly(self):
        # 验证时间线容器存在
        self.assertIsInstance(self.app.wizard_timeline_frame, tk.Frame)
        # 验证时间线注册的 stage keys 列表严格对齐 [s[0] for s in WT_Launcher.WIZARD_STAGES]
        expected_keys = [s[0] for s in WT_Launcher.LauncherApp.WIZARD_STAGES]
        self.assertEqual(list(self.app.wizard_timeline_items.keys()), expected_keys)
        # 验证不存在 mast，且包含 weather 与 large-park
        self.assertNotIn("mast", self.app.wizard_timeline_items)
        self.assertIn("weather", self.app.wizard_timeline_items)
        self.assertIn("large-park", self.app.wizard_timeline_items)
        self.assertEqual(len(self.app.wizard_timeline_items), 14)
        self.assertIs(self.app.wizard_timeline_items, self.app._wizard_stage_widgets)

        # 验证合成步状态条存在且响应设置变动（不计入 14 步分子）
        self.assertIsInstance(self.app.wizard_extra_steps_bar, tk.Frame)
        self.app.wizard_send_cfd_var.set(True)
        self.assertIn("已启用", self.app.wizard_chip_send_cfd.cget("text"))
        self.app.wizard_send_cfd_var.set(False)
        self.assertIn("未启用", self.app.wizard_chip_send_cfd.cget("text"))

        self.app.wizard_send_synthesis_var.set(True)
        self.assertIn("已启用", self.app.wizard_chip_send_synthesis.cget("text"))
        self.app.wizard_send_synthesis_var.set(False)
        self.assertIn("未启用", self.app.wizard_chip_send_synthesis.cget("text"))

    def test_skip_synthesis_disables_send_and_mapping_options(self):
        """跳过综合 = 不建综合、不导出：发送综合/跳过 Mapping 必须联动失效。"""
        self.app.wizard_send_synthesis_var.set(True)
        self.app.wizard_skip_mapping_wait_var.set(True)
        self.app.wizard_skip_synthesis_var.set(True)
        self.assertFalse(self.app.wizard_send_synthesis_var.get())
        self.assertFalse(self.app.wizard_skip_mapping_wait_var.get())
        self.assertEqual(self.app.wizard_cb_send_synthesis.cget("state"),
                         tk.DISABLED)
        self.assertEqual(self.app.wizard_cb_skip_mapping_wait.cget("state"),
                         tk.DISABLED)

        self.app.wizard_skip_synthesis_var.set(False)
        self.assertEqual(self.app.wizard_cb_send_synthesis.cget("state"),
                         tk.NORMAL)
        # 未勾发送综合时，跳过 Mapping 仍无意义，保持禁用。
        self.assertEqual(self.app.wizard_cb_skip_mapping_wait.cget("state"),
                         tk.DISABLED)
        self.app.wizard_send_synthesis_var.set(True)
        self.assertEqual(self.app.wizard_cb_skip_mapping_wait.cget("state"),
                         tk.NORMAL)

    def test_wizard_mat_card_and_sub_actions_structure(self):
        # 验证主操作行与「⋯ 更多」菜单结构、路径位于按钮行下方
        self.assertIsInstance(self.app.wizard_action_row, tk.Frame)
        self.assertIn(self.app.btn_wizard_preview, self.app.wizard_action_row.winfo_children())
        self.assertIn(self.app.btn_wizard_env, self.app.wizard_action_row.winfo_children())
        self.assertIn(self.app.btn_wizard_more, self.app.btn_wizard_workdir.master.winfo_children())
        self.assertIsInstance(self.app.wizard_more_menu, tk.Menu)
        slaves = list(self.app.wizard_workdir_label.master.pack_slaves())
        self.assertLess(
            slaves.index(self.app.btn_wizard_workdir.master),
            slaves.index(self.app.wizard_workdir_label),
        )

        # 验证材料就绪卡片及 6 个指标存在
        self.assertIsInstance(self.app.wizard_mat_card, tk.Frame)
        self.assertIn("站点工程", self.app.wizard_mat_site_var.get())
        self.assertIn("地形 DEM", self.app.wizard_mat_terrain_var.get())
        self.assertIn("机组排布", self.app.wizard_mat_turbines_var.get())
        self.assertIn("测风塔", self.app.wizard_mat_masts_var.get())
        self.assertIn("中心半径", self.app.wizard_mat_domain_var.get())
        self.assertIn("计算域覆盖", self.app.wizard_mat_coverage_var.get())

        # 模拟有效项目解析并刷新卡片
        mock_summary = {
            "project_name": "TestWindProject",
            "utm_x": "500000",
            "utm_y": "4000000",
            "domain_radius_r": "15000",
            "terrain_file": "DEM_test.tif",
            "mast_ids": ["M01", "M02"],
            "turbines": [{"name": "WT01"}, {"name": "WT02"}, {"name": "WT03"}],
        }
        self.app._wizard_project_summary_or_none = MagicMock(return_value=mock_summary)
        self.app._wizard_update_mat_card(self.app.project_work_dir)
        self.assertIn("TestWindProject", self.app.wizard_mat_site_var.get())
        self.assertIn("DEM_test.tif", self.app.wizard_mat_terrain_var.get())
        self.assertIn("3 台", self.app.wizard_mat_turbines_var.get())
        self.assertIn("2 座", self.app.wizard_mat_masts_var.get())
        self.assertIn("在“项目参数设置”里查看", self.app.wizard_mat_coverage_var.get())

    def test_danger_confirm_dialog_input_validation(self):
        from wt_wizard_dialogs import DangerConfirmDialog

        def _descendants(w, out=None):
            out = [] if out is None else out
            for c in w.winfo_children():
                out.append(c)
                _descendants(c, out)
            return out

        # 1. 错误库名 -> 确认按钮 disabled，点击取消 -> False
        dlg = DangerConfirmDialog(self.root, "MUPLocalDb")
        killed = [False]

        def _watchdog(top):
            killed[0] = True
            destroy_fn = getattr(top, "destroy", None)
            if callable(destroy_fn):
                destroy_fn()

        def _simulate_wrong():
            try:
                top = next(c for c in self.root.winfo_children()
                           if isinstance(c, tk.Toplevel) and c.title() == "确认写入主库")
            except StopIteration:
                return
            dog_id = self.root.after(3000, lambda: _watchdog(top))
            widgets = _descendants(top)
            for w in widgets:
                if isinstance(w, tk.Entry):
                    w.delete(0, tk.END)
                    w.insert(0, "WrongName")
            for w in widgets:
                if isinstance(w, tk.Button) and "确认写入" in w.cget("text"):
                    self.assertEqual(w.cget("state"), tk.DISABLED)
                if isinstance(w, tk.Button) and "取消" in w.cget("text"):
                    self.root.after_cancel(dog_id)
                    w.invoke()
                    return

        self.root.after(40, _simulate_wrong)
        self.assertFalse(dlg.show())
        self.assertFalse(killed[0], "对话框 3 秒内未被驱动关闭，测试遍历逻辑失效")

        # 2. 正确输入 -> 激活并返回 True
        dlg_ok = DangerConfirmDialog(self.root, "MUPLocalDb")
        killed_ok = [False]

        def _watchdog_ok(top):
            killed_ok[0] = True
            destroy_fn = getattr(top, "destroy", None)
            if callable(destroy_fn):
                destroy_fn()

        def _simulate_correct():
            try:
                top = next(c for c in self.root.winfo_children()
                           if isinstance(c, tk.Toplevel) and c.title() == "确认写入主库")
            except StopIteration:
                return
            dog_id = self.root.after(3000, lambda: _watchdog_ok(top))
            widgets = _descendants(top)
            for w in widgets:
                if isinstance(w, tk.Entry):
                    w.delete(0, tk.END)
                    w.insert(0, "MUPLocalDb")
            for w in widgets:
                if isinstance(w, tk.Button) and "确认写入" in w.cget("text"):
                    self.assertEqual(w.cget("state"), tk.NORMAL)
                    self.root.after_cancel(dog_id)
                    w.invoke()
                    return

        self.root.after(40, _simulate_correct)
        self.assertTrue(dlg_ok.show())
        self.assertFalse(killed_ok[0], "对话框 3 秒内未被驱动关闭，测试遍历逻辑失效")


class ElevationRefSelectorTests(unittest.TestCase):
    """资料库地形只读参考：只挑 library 层，旧项目回落到 terrain_selections。"""

    def test_only_library_layers_deduped_in_order(self):
        params = {"terrain_layers": [
            {"kind": "local", "path": "a.tif"},
            {"kind": "library", "selector": "geo-1"},
            {"kind": "library", "selector": "geo-2"},
            {"kind": "library", "selector": "geo-1"},
        ]}
        self.assertEqual(
            WT_Launcher._elevation_ref_selectors(params), ["geo-1", "geo-2"])

    def test_falls_back_to_legacy_selections(self):
        params = {"terrain_layers": [], "terrain_selections": ["geo-3", "geo-3"]}
        self.assertEqual(WT_Launcher._elevation_ref_selectors(params), ["geo-3"])

    def test_no_library_terrain_returns_empty(self):
        self.assertEqual(WT_Launcher._elevation_ref_selectors({}), [])
        self.assertEqual(WT_Launcher._elevation_ref_selectors(
            {"terrain_layers": [{"kind": "local", "path": "a.tif"}]}), [])


if __name__ == "__main__":
    unittest.main()
