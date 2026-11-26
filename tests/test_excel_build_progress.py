# encoding: utf-8
"""run_chain 逐事件进度回调（on_step_start / on_step）契约测试。

背景（2026-11-25 用户实测）：全链向导的进度条整段停在 0/14，直到链跑完才跳到
3/14——原因是 run_chain 只在**返回之后**由调用方一次性打印 [STEP]，链执行过程中
没有任何逐步事件。这里钉住新契约：

  · 每步真正开始执行前回调一次 on_step_start(sheet, order, total)，order 从 1 起、
    total 恒等于链长；
  · 每一步进入终态（ok / failed / skipped / expected-dry-run）回调一次 on_step，
    **skipped 也要回调**，且顺序与报告 steps 一致；
  · 回调拿到的是纯 JSON 可序列化的副本，改它不会污染真实 step；
  · 回调抛异常不得影响 run_chain 的返回值与 steps（进度面不卡业务链）。

全程 mock：接口调用走注入 runner，探针走注入 query_rows，不连库、不起子进程。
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
CHAIN_LEN = len(eb.CHAIN)


def _write_book(sheets):
    """sheets: {sheet: [row, ...]}；[] = 该页只有表头（→ 该步 skipped）。"""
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


def _runner(calls, fail_sheet=""):
    """假接口：成功（或对 fail_sheet 返回失败），并把 rollback.sql 落进 work_dir。"""
    def _run(script, command, work_dir):
        calls.append((script, list(command), Path(work_dir)))
        sheet = next((name for name in eb.SHEET_ORDER if name in script), "")
        if fail_sheet and fail_sheet in script:
            return {"exit_code": 3, "ok": False, "message": "接口内部失败（桩）",
                    "code": "verify", "issues": [], "data": {}}
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "rollback.sql").write_text(
            "SET NOCOUNT ON;\n-- rollback of %s\nDELETE x;\n" % sheet, encoding="utf-8")
        return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                "code": "ok", "issues": [], "data": {}}
    return _run


class _Recorder:
    def __init__(self):
        self.starts = []
        self.steps = []

    def on_step_start(self, sheet, order, total):
        self.starts.append((sheet, order, total))

    def on_step(self, step):
        self.steps.append(step)


class TestStepStartEvents(unittest.TestCase):
    """on_step_start：order 是 1-based 的链内序号，total 是链长。"""

    def test_order_and_total_follow_chain(self):
        rec = _Recorder()
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
            runner=_runner([]), sql_runner=_ok_sql,
            on_step_start=rec.on_step_start, on_step=rec.on_step)
        self.assertTrue(report["ok"], report.get("stopped"))
        # 只有 project/site 有行，其余 skipped：start 事件只覆盖有行的两步
        self.assertEqual([item[0] for item in rec.starts], ["project", "site"])
        self.assertEqual([item[1] for item in rec.starts], [1, 2])
        self.assertEqual([item[2] for item in rec.starts], [CHAIN_LEN, CHAIN_LEN])

    def test_start_precedes_step_terminal_event(self):
        """同一 sheet 的 start 必须早于它的终态事件（向导靠这个顺序显示「执行中」）。"""
        order = []
        path = _write_book({"project": [SAMPLE_PROJECT]})
        eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
            runner=_runner([]), sql_runner=_ok_sql,
            on_step_start=lambda sheet, idx, total: order.append(("start", sheet)),
            on_step=lambda step: order.append(("step", step.get("sheet"))))
        self.assertEqual(order[0], ("start", "project"))
        self.assertEqual(order[1], ("step", "project"))


class TestStepTerminalEvents(unittest.TestCase):
    """on_step：每步终态恰好一次，含 skipped；顺序与报告 steps 一致。"""

    def test_skipped_steps_also_call_back(self):
        rec = _Recorder()
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
            runner=_runner([]), sql_runner=_ok_sql,
            on_step_start=rec.on_step_start, on_step=rec.on_step)
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(rec.steps), CHAIN_LEN,
                         "整条链 14 步（含 skipped）都该各回调一次")
        self.assertEqual([step["sheet"] for step in rec.steps],
                         [step["sheet"] for step in report["steps"]])
        skipped = [step["sheet"] for step in rec.steps if step["status"] == "skipped"]
        self.assertIn("terrain", skipped)
        self.assertEqual(len(skipped), CHAIN_LEN - 2)

    def test_failed_step_calls_back_once_and_stops(self):
        rec = _Recorder()
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE],
                            "terrain": [["样例站", "NASADEM30m", None, None, None, None,
                                         None, None, None, None, None, None, None,
                                         None, None]]})
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
            runner=_runner([], fail_sheet="terrain"), sql_runner=_ok_sql,
            on_step_start=rec.on_step_start, on_step=rec.on_step)
        self.assertFalse(report["ok"])
        failed = [step for step in rec.steps if step["status"] == "failed"]
        self.assertEqual(len(failed), 1, rec.steps)
        self.assertEqual(failed[0]["sheet"], "terrain")
        # 停链：失败步之后不再有终态事件（后续步骤根本没执行）
        self.assertEqual(rec.steps[-1]["sheet"], "terrain")
        self.assertEqual([step["sheet"] for step in rec.steps],
                         [step["sheet"] for step in report["steps"]])

    def test_failed_call_keeps_stderr_tail_in_manifest(self):
        """接口裸崩时，manifest 的调用条目必须保留 stderr 尾部（可自诊断）。

        回归（2026-11-25 内网）：terrain 子进程 traceback 只进了 stderr，manifest
        里没有任何痕迹，用户只看到「接口退出码 1：」。
        """
        def runner(script, command, work_dir):
            return {"exit_code": 1, "ok": False,
                    "message": "VaultWriteError: FTP exists check failed",
                    "code": "", "issues": [], "data": {},
                    "stderr": "Traceback (most recent call last):\n"
                              "VaultWriteError: FTP exists check failed\n"}

        path = _write_book({"project": [SAMPLE_PROJECT]})
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
            runner=runner, sql_runner=_ok_sql)
        self.assertFalse(report["ok"])
        step = report["steps"][0]
        self.assertEqual(step["status"], "failed")
        self.assertIn("VaultWriteError", step["reason"])
        entry = step["calls"][0]
        self.assertIn("VaultWriteError", entry["stderr_tail"])
        json.dumps(entry)  # manifest 的调用条目必须可 JSON 序列化

    def test_callback_payload_is_json_serializable_copy(self):
        seen = []

        def _on_step(step):
            seen.append(step)
            # 回调改字段不得影响真实 step（否则报告/回滚面会被观测面污染）
            step["status"] = "tampered"
            step["rows"] = -1

        path = _write_book({"project": [SAMPLE_PROJECT]})
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
            runner=_runner([]), sql_runner=_ok_sql, on_step=_on_step)
        self.assertTrue(report["ok"], report.get("stopped"))
        for step in seen:
            json.dumps(step)  # 必须是纯 JSON 可序列化负载
        real = {step["sheet"]: step for step in report["steps"]}
        self.assertEqual(real["project"]["status"], "ok")
        self.assertEqual(real["project"]["rows"], 1)


class TestCallbackFailuresAreSwallowed(unittest.TestCase):
    """回调异常只影响进度显示，不得改变链的结果。"""

    def test_raising_callbacks_do_not_break_chain(self):
        def _boom(*args, **kwargs):
            raise RuntimeError("进度面炸了")

        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
            runner=_runner([]), sql_runner=_ok_sql,
            on_step_start=_boom, on_step=_boom)
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(report["steps"]), CHAIN_LEN)
        self.assertEqual([step["status"] for step in report["steps"][:2]], ["ok", "ok"])

    def test_without_callbacks_behaviour_unchanged(self):
        """不传回调时报告形状不变（既有调用方零影响）。"""
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
            runner=_runner([]), sql_runner=_ok_sql)
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(report["steps"]), CHAIN_LEN)
        self.assertEqual(report["steps"][0]["sheet"], "project")
        self.assertEqual(report["steps"][0]["status"], "ok")


class MupDirAuditEntryTest(unittest.TestCase):
    """气象步回执里的 mup_dir 必须进 manifest 的调用条目（换机排障用）。"""

    def test_weather_call_records_resolved_mup_dir(self):
        weather_row = ["气象A", None, "C1831", None, None, None, 50.0, 45.0,
                       120.0, 0.0, "private", None, None, None, None, None,
                       None, None, None, None, None]

        def runner(script, command, work_dir):
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "rollback.sql").write_text(
                "SET NOCOUNT ON;\nDELETE x;\n", encoding="utf-8")
            data = {}
            if "weather" in script:
                data = {"mup_dir": r"C:\Program Files\MUP",
                        "mup_dir_source": "candidate"}
            return {"exit_code": 0, "ok": True, "message": "（桩）",
                    "code": "ok", "issues": [], "data": data}

        path = _write_book({"project": [SAMPLE_PROJECT], "weather": [weather_row]})
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
            runner=runner, sql_runner=_ok_sql)
        self.assertTrue(report["ok"], report.get("stopped"))
        weather = next(step for step in report["steps"] if step["sheet"] == "weather")
        entry = weather["calls"][0]
        self.assertEqual(entry["mup_dir"], r"C:\Program Files\MUP")
        self.assertEqual(entry["mup_dir_source"], "candidate")
        json.dumps(entry)


if __name__ == "__main__":
    unittest.main()
