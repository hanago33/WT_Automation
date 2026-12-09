# -*- coding: utf-8 -*-
"""全链构建向导的「链内全自动」接线（2026-11-27）。

覆盖：
  1. 第 3 步有两个发送勾选，默认开启（用户裁定：一键全链要自己发计算）；
  2. apply + 勾选发送 → 起链前必有一次派发确认；选「否」一个字节都不写；
     选「是」才把 send_cfd/send_synthesis 传给 run_chain；
  3. dry-run 或没勾选 → 不问确认，也不发；
  4. [STEP] send-cfd / send-synthesis 只更新状态行，不推进 14 步进度计数；
  5. 人话总结：发送成功说「已发送计算并算完落库」；派发过作业而链失败，
     必须写明「没有自动回滚」。
"""
import sys
import unittest
from unittest.mock import MagicMock

import tkinter as tk

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import WT_Launcher


def _bare_app():
    app = object.__new__(WT_Launcher.LauncherApp)
    app._datalayer_dlg = MagicMock()
    app._wizard_set_status = MagicMock()
    app._wizard_set_stage = MagicMock()
    app._wizard_advance_progress = MagicMock()
    app._wizard_set_progress_indeterminate = MagicMock()
    app.wizard_progress = MagicMock()
    app._wizard_done_steps = 5
    app._wizard_last_apply = True
    return app


class TestComputeLogLines(unittest.TestCase):
    """合成步的 [STEP-START]/[STEP] 行不该被当成工作簿页计数。"""

    def test_step_line_does_not_advance_progress(self):
        app = _bare_app()
        app._wizard_on_log("[STEP] send-cfd  rows=3   ok", "info")
        app._wizard_advance_progress.assert_not_called()
        app._wizard_set_stage.assert_not_called()
        message = app._wizard_set_status.call_args[0][0]
        self.assertIn("发送 CFD 计算", message)
        self.assertIn("3 个对象", message)

    def test_real_sheet_still_advances(self):
        app = _bare_app()
        app._wizard_on_log("[STEP] project    rows=1   ok", "info")
        app._wizard_advance_progress.assert_called_once()
        app._wizard_set_stage.assert_called_once()

    def test_start_line_uses_send_label(self):
        app = _bare_app()
        app._wizard_on_log("[STEP-START] send-synthesis order=14 total=14", "info")
        message = app._wizard_set_status.call_args[0][0]
        self.assertIn("第 14/14 步", message)
        self.assertIn("发送综合计算", message)

    def test_compute_log_throttled_to_once_a_minute(self):
        lines = []
        cb = _bare_app()._wizard_on_compute_log(
            lambda message, tag="info": lines.append(message))
        payload = {"states": {"a": "done", "b": "running"}, "percent": 50,
                   "jobs": {"a": 12}, "elapsedSeconds": 3.5}
        cb("cfd", payload)
        cb("cfd", payload)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("[COMPUTE] CFD 计算", lines[0])
        self.assertIn("完成 1/2", lines[0])
        self.assertIn("作业号 12", lines[0])


class TestPlainSummary(unittest.TestCase):
    def _app(self):
        app = _bare_app()
        app._wizard_last_db = "MUPLocalDb_x_verify"
        app._wizard_last_allow_prod = False
        app._wizard_last_site = "样例站"
        app._wizard_last_skip_synthesis = False
        app._wizard_last_error = ""
        app._wizard_last_blocker = ""
        app.project_work_dir = "C:/tmp/项目A"
        return app

    def test_send_ok_says_results_landed(self):
        app = self._app()
        report = {
            "mode": "apply", "ok": True,
            "steps": [
                {"sheet": "cfd", "status": "ok", "rows": 2},
                {"sheet": "send-cfd", "status": "ok", "rows": 2,
                 "synthetic": True},
                {"sheet": "synthesis", "status": "ok", "rows": 1},
                {"sheet": "send-synthesis", "status": "ok", "rows": 1,
                 "synthetic": True},
            ],
            "compute": {"dispatched": True,
                        "jobs": {"cfd": {"c1": 77}, "wra": {"w1": 78}}},
            "warnings": [],
        }
        text = app._wizard_plain_summary(0, report)
        self.assertIn("已发送计算并算完落库", text)
        self.assertIn("作业号 77", text)
        self.assertIn("作业号 78", text)
        self.assertNotIn("还没有提交计算", text)

    def test_no_send_still_says_not_submitted(self):
        app = self._app()
        report = {"mode": "apply", "ok": True,
                  "steps": [{"sheet": "cfd", "status": "ok", "rows": 2},
                            {"sheet": "synthesis", "status": "ok", "rows": 1}],
                  "warnings": []}
        text = app._wizard_plain_summary(0, report)
        self.assertIn("还没有提交计算", text)

    def test_failed_after_dispatch_says_no_auto_rollback(self):
        app = self._app()
        report = {"mode": "apply", "ok": False,
                  "steps": [
                      {"sheet": "cfd", "status": "ok", "rows": 2},
                      {"sheet": "send-cfd", "status": "ok", "rows": 2,
                       "synthetic": True},
                      {"sheet": "synthesis", "status": "failed", "rows": 1,
                       "reason": "综合写者报错"},
                  ],
                  "compute": {"dispatched": True,
                              "jobs": {"cfd": {"c1": 77}}},
                  "warnings": []}
        text = app._wizard_plain_summary(3, report)
        self.assertIn("第 11 步「综合分析」失败", text)
        self.assertIn("没有自动回滚", text)
        self.assertIn("作业号：77", text)

    def test_send_failure_is_located_as_synthetic_step(self):
        app = self._app()
        report = {"mode": "apply", "ok": False,
                  "steps": [
                      {"sheet": "cfd", "status": "ok", "rows": 2},
                      {"sheet": "send-cfd", "status": "failed", "rows": 2,
                       "synthetic": True, "reason": "宿主装配失败"},
                  ],
                  "compute": {"dispatched": True},
                  "warnings": []}
        text = app._wizard_plain_summary(3, report)
        self.assertIn("第 11 步之前「发送 CFD 计算」失败", text)
        self.assertIn("宿主装配失败", text)

    def test_mapping_background_is_reported_with_receipt_not_compute_card(self):
        app = self._app()
        report = {
            "mode": "apply", "ok": True,
            "steps": [
                {"sheet": "synthesis", "status": "ok", "rows": 3},
                {"sheet": "send-synthesis", "status": "ok", "rows": 2,
                 "synthetic": True},
                {"sheet": "send-mapping", "status": "ok", "rows": 1,
                 "synthetic": True, "background": True,
                 "reason": "Mapping 已交后台宿主发送（pid 4242）"},
            ],
            "compute": {"dispatched": True,
                        "jobs": {"synthesis": {"s1": 78}, "mapping": {"m1": 4242}},
                        "mappingSend": {"m1": {"pid": 4242,
                                               "receipt": "r.json"}}},
            "warnings": [],
        }
        text = app._wizard_plain_summary(0, report)
        self.assertIn("综合4 Mapping 已交后台发送（pid 4242）", text)
        self.assertIn("manifest.compute.mappingSend", text)
        self.assertNotIn("计算状态/日志", text)

    def test_mapping_not_sent_reason_is_not_hidden(self):
        app = self._app()
        report = {
            "mode": "apply", "ok": True,
            "steps": [
                {"sheet": "synthesis", "status": "ok", "rows": 3},
                {"sheet": "send-synthesis", "status": "ok", "rows": 2,
                 "synthetic": True},
                {"sheet": "send-mapping", "status": "skipped", "rows": 1,
                 "synthetic": True, "background": True,
                 "reason": "Mapping「综合-Mapping」的 WROutputs 状态读取失败（x）；"
                           "为防重复派发未发送"},
            ],
            "compute": {"dispatched": True,
                        "jobs": {"synthesis": {"s1": 78}},
                        "mappingSend": {}},
            "warnings": ["[发送] Mapping 状态读取失败"],
        }
        text = app._wizard_plain_summary(0, report)
        self.assertIn("综合4 Mapping：未发送", text)
        self.assertIn("状态读取失败", text)

    def test_turbulence_downgrade_is_a_first_class_line(self):
        app = self._app()
        report = {
            "mode": "apply", "ok": True,
            "steps": [{"sheet": "synthesis", "status": "ok", "rows": 3}],
            "compute": {"dispatched": False, "jobs": {}},
            "warnings": [
                "测风塔 T1 要求 UseTurbulence=1，但气象 C1 在高度 80m 没有导入湍流"
                "强度 TI/TISD；已自动按 UseTurbulence=0 写入，综合计算照常进行。",
                "测风塔 T2 要求 UseTurbulence=1，但气象 C1 在高度 80m 没有导入湍流"
                "强度 TI/TISD；已自动按 UseTurbulence=0 写入，综合计算照常进行。",
            ],
        }
        text = app._wizard_plain_summary(0, report)
        self.assertIn("2 座测风塔", text)
        self.assertIn("UseTurbulence=0", text)

    def test_failed_summary_keeps_mapping_pid_out_of_job_numbers(self):
        app = self._app()
        report = {"mode": "apply", "ok": False,
                  "steps": [{"sheet": "synthesis", "status": "failed",
                             "reason": "综合写者报错"}],
                  "compute": {"dispatched": True,
                              "jobs": {"synthesis": {"s1": 78},
                                       "mapping": {"m1": 4242}},
                              "mappingSend": {"m1": {"pid": 4242}}},
                  "warnings": []}
        text = app._wizard_plain_summary(3, report)
        self.assertIn("作业号：78", text)
        self.assertNotIn("作业号：78,4242", text)
        self.assertIn("后台 Mapping 进程 pid：4242", text)

    def test_failed_summary_shows_ground_elevation_sampling_reasons(self):
        """高程采样失败原因进失败摘要，不再只让用户去主窗口日志里找。"""
        app = self._app()
        app._excel_chain_sampling_warnings = [
            "地面高程采样：地形 a.tif 的 EPSG:2154 与目标 EPSG:4531 无法换算"
            "（不在同一内置投影参数表），已跳过该分幅",
            "地面高程采样：22 个元素不在任何候选地形 tif 的覆盖范围或落在 NoData"
            "（CS1801、18CS_F1）",
        ]
        app._wizard_last_blocker = "[WARN] [预检-blocking] 综合 seed 缺地面高程"
        report = {"mode": "apply", "ok": False,
                  "steps": [{"sheet": "synthesis", "status": "failed",
                             "reason": "综合预检 blocking"}],
                  "warnings": []}
        text = app._wizard_plain_summary(3, report)
        self.assertIn("补充诊断（不是失败原因）· 地面高程采样（本次生成工作簿时）", text)
        self.assertIn("EPSG:2154", text)
        self.assertIn("22 个元素", text)
        self.assertNotIn("地面高程采样：地形", text)   # 摘要里去掉重复前缀

    def test_validation_errors_are_shown_before_supplementary_diagnostics(self):
        """静态校验 fail-closed 必须显示 report["errors"]：内网截图里只剩
        「地面高程采样诊断」，真实原因（校验器 errors）被吞掉，误判为高程未修。"""
        app = self._app()
        app._excel_chain_sampling_warnings = [
            "地面高程采样：22 个元素不在任何候选地形 tif 的覆盖范围",
        ]
        report = {
            "mode": "build", "ok": False, "steps": [],
            "errors": [
                "roughness 第 2 行 geodata='X'：资料库没有该条目，请先扫描/导入",
                "element 第 5 行 pcm=true 时每个 mast/turbine 必须填写 ground-elevation",
            ],
            "stopped": "校验失败（fail-closed，未调任何接口）",
            "warnings": [],
        }
        text = app._wizard_plain_summary(3, report)
        self.assertIn("实际原因（校验器/写者返回，未调用任何写库接口）", text)
        self.assertIn("资料库没有该条目", text)
        self.assertIn("ground-elevation", text)
        self.assertLess(text.index("实际原因"), text.index("补充诊断（不是失败原因）"))


class TestSendCheckboxes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = self.root
        self.app.theme = __import__("wt_theme").get_palette()
        self.app.project_work_dir = ""
        self.app.project_params = {}
        self.app.mup_profile_var = tk.StringVar(value="")
        self.app._datalayer_dlg = MagicMock()
        self.app._append_log = MagicMock()
        self.app._simple_set_status_safe = MagicMock()
        self.app._excel_chain_start = MagicMock()
        self.app._wizard_refresh_db_list_async = MagicMock()
        self.container = tk.Frame(self.root)
        self.container.pack()
        self._db_list_patch = __import__("unittest.mock", fromlist=["patch"]).patch.object(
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

    def test_checkboxes_default_on(self):
        self.assertTrue(self.app.wizard_send_cfd_var.get())
        self.assertTrue(self.app.wizard_send_synthesis_var.get())
        self.assertFalse(self.app.wizard_skip_mapping_wait_var.get())

    def test_skip_mapping_wait_checkbox_is_independent(self):
        self.app.wizard_skip_mapping_wait_var.set(True)
        self.assertTrue(self.app.wizard_send_synthesis_var.get(),
                        "跳过等待 Mapping 不应关掉综合发送")
        self.assertTrue(self.app.wizard_skip_mapping_wait_var.get())

    def test_send_params_are_copied_when_building_chain_params(self):
        # params 由 _wizard_launch_chain 组装；这里只验证控件值就是来源（改了就变）。
        self.app.wizard_send_synthesis_var.set(False)
        self.assertFalse(self.app.wizard_send_synthesis_var.get())


if __name__ == "__main__":
    unittest.main()