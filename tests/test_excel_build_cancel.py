# encoding: utf-8
"""run_chain 协作式取消（P0-3「停止全链构建」）契约测试。

语义（用户已拍板，不可改）：
  · 取消只在**步边界**与**发送等待轮询**生效；正在执行的接口调用不可抢占；
  · 取消不是失败：``cancelled=True``、``ok=False``、``status="cancelled"``；
  · 回滚沿用既有红线：未派发作业 → 既有自动回滚照跑；已派发作业（包括发送
    等待中被停止）→ 绝不自动回滚，只在 warnings/manifest 如实写明；
  · 不传 cancel_check 时行为与现状完全一致。

全程 mock：接口调用/发送/复核/读库全部注入替身，不连库、不起子进程。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402

HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}
SAMPLE_SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]
SAMPLE_PROJECT = ["PROJ_P3", "private", 39.9042, 116.4074, False]
CASE_ID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
CFD_1 = "11111111-2222-3333-4444-555555555555"
CFD_2 = "22222222-3333-4444-5555-666666666666"
CFD_PLAN = {"case_id": CASE_ID, "computation_ids": [CFD_1, CFD_2]}


def _write_book(sheets):
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, rows in sheets.items():
        ws = book.create_sheet(title=sheet)
        ws.append(HEADERS[sheet])
        for row in rows:
            ws.append(row)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    return Path(handle.name)


def _fake_rows(count=1):
    def _query_rows(db, sql):
        return [[str(count)]]
    return _query_rows


def _ok_sql(db, sql):
    return {"ok": True, "exit_code": 0, "message": ""}


def _cfd_row(directions="10", site="样例站"):
    row = dict(zip(HEADERS["cfd"], [site] + [None] * (len(HEADERS["cfd"]) - 1)))
    row["directions"] = directions
    return list(row.values())


def _iface_runner(calls, *, plans=None):
    plans = plans or {}

    def _run(script, command, work_dir):
        sheet = next((name for name, base in eb.INTERFACE_SCRIPTS.items()
                      if base == os.path.basename(script)), "")
        calls.append(("iface", sheet))
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "rollback.sql").write_text(
            "SET NOCOUNT ON;\n-- rollback of {}\nDELETE x;\n".format(sheet),
            encoding="utf-8")
        data = {}
        if sheet in plans:
            data["plan"] = plans[sheet]
        return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                "code": "ok", "issues": [], "data": data}
    return _run


def _run(sheets, *, cancel_check=None, apply=True, send_cfd=False,
         send_runner=None, plans=None, wait_runner=None, runner=None):
    calls = []
    path = _write_book(sheets)
    out_dir = Path(tempfile.mkdtemp())
    report = eb.run_chain(
        path, "MUPLocalDb_x_verify", apply=apply, out_dir=out_dir,
        query_rows=_fake_rows(1),
        runner=runner or _iface_runner(calls, plans=plans),
        sql_runner=_ok_sql,
        send_cfd=send_cfd, send_runner=send_runner,
        send_login="tester", send_timeout_min=5, send_poll_seconds=1,
        wait_runner=wait_runner or (lambda **kwargs: {"ok": True, "status": "completed"}),
        cancel_check=cancel_check)
    return report, calls, out_dir


class TestCancelAtStepBoundary(unittest.TestCase):
    def test_cancel_before_first_step(self):
        """第一步开始前就取消：一个接口都不调，报告是 cancelled 不是 failed。"""
        calls = []
        report, calls, out_dir = _run(
            {"project": [SAMPLE_PROJECT]}, cancel_check=lambda: True)
        self.assertTrue(report["cancelled"])
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "cancelled")
        self.assertEqual(report["steps"], [])
        self.assertEqual(calls, [], "取消后不得再调用任何写者")
        self.assertIn("用户停止", report["stopped"])
        manifest = json.loads(
            (out_dir / "excel_build_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "cancelled")
        self.assertTrue(manifest["cancelled"])

    def test_cancel_after_first_step_keeps_completed_step(self):
        """第一步跑完后取消：该步留 ok，后续步一个都不开始。"""
        state = {"cancelled": False}

        def _runner(script, command, work_dir):
            sheet = next((name for name, base in eb.INTERFACE_SCRIPTS.items()
                          if base == os.path.basename(script)), "")
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "rollback.sql").write_text(
                "SET NOCOUNT ON;\nDELETE x;\n", encoding="utf-8")
            # 模拟用户在第一步执行完、第二步开始前点了停止。
            state["cancelled"] = True
            return {"exit_code": 0, "ok": True, "message": "ok",
                    "code": "ok", "issues": [], "data": {}}

        report, _calls, _out = _run(
            {"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]},
            runner=_runner, cancel_check=lambda: state["cancelled"])
        self.assertTrue(report["cancelled"])
        self.assertFalse(report["ok"])
        self.assertEqual(len(report["steps"]), 1, report["steps"])
        self.assertEqual(report["steps"][0]["sheet"], "project")
        self.assertEqual(report["steps"][0]["status"], "ok")
        self.assertIn("用户停止", report["stopped"])

    def test_without_cancel_check_behaves_as_before(self):
        """不传 cancel_check：回归——正常跑完，报告字段与现状一致。"""
        report, calls, _out = _run(
            {"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertFalse(report["cancelled"])
        self.assertEqual(report["status"], "completed")
        self.assertEqual([item[0] for item in calls], ["iface", "iface"])


class TestCancelDuringSendWait(unittest.TestCase):
    def test_dispatched_redline_no_auto_rollback(self):
        """发送等待中被停止：已派发作业 → 不做链级自动回滚（红线）。"""
        state = {"cancelled": False}
        sent_calls = []

        def _cancelled_send(**kwargs):
            sent_calls.append(kwargs)
            # 用户正是在等待宿主时点的停止：探针此刻置位，宿主返回 cancelled。
            state["cancelled"] = True
            return {
                "ok": False, "exitCode": None, "reason": "cancelled_by_user",
                "cancelled": True, "dispatched": True,
                "sent": [CFD_1, CFD_2], "skipped": [], "events": [],
                "warnings": ["用户停止：MUP 发送宿主已终止"],
            }

        report, _calls, out_dir = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN},
            send_runner=_cancelled_send,
            cancel_check=lambda: state["cancelled"])
        self.assertTrue(report["cancelled"])
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "cancelled")
        self.assertTrue(report["compute"]["dispatched"])
        # 交给发送的 cancel_check 就是用户的停止探针
        self.assertIn("cancel_check", sent_calls[0])
        joined = "\n".join(report["warnings"])
        self.assertIn("不做链级自动回滚", joined)
        self.assertNotIn("rollback_summary", report,
                         "已派发作业时不得执行链级自动回滚")
        manifest = json.loads(
            (out_dir / "excel_build_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "cancelled")
        self.assertTrue(manifest["cancelled"])
        self.assertTrue(manifest["compute"]["dispatched"])


if __name__ == "__main__":
    unittest.main()
