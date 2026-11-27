# encoding: utf-8
"""mup_excel_build.run_chain 真实墙钟耗时（duration_ms）契约测试。

契约（2026-11-28 观测波）：
  1. 报告顶层有 duration_ms (int, >=0)；
  2. steps 中每一步都有 duration_ms (int, >=0)，包括 skipped 步、failed 步、沿用步、合成步；
  3. steps[].calls 中每次由 _run_interface 产生的调用条目都有 duration_ms (int, >=0)；
  4. 当 runner 产生真实延迟（如 time.sleep(0.02)）时，对应 step 与 call 的 duration_ms >= 15ms，
     证明是实测墙钟而非恒 0；
  5. 没有任何私有计时键（如以 _started 开头）泄漏到 report、steps 或 _serialize_steps_for_manifest；
  6. 失败链/停链用例中，失败 step 与各调用条目亦有合法 duration_ms，原有断言不变；
  7. 链内发送合成步（send-cfd / send-synthesis）作为独立步亦有 duration_ms (int, >=0)；
  8. 中断/异常收口路径（aborted step）无可靠起点时按契约补 0；
  9. on_step 回调载荷包含合法 duration_ms，且原有业务字段不变。
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb

HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}
SAMPLE_SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]
SAMPLE_PROJECT = ["PROJ_P3", "private", 39.9042, 116.4074, False]
SITE_NAME = "样例站"
CASE_ID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
CFD_1 = "11111111-2222-3333-4444-555555555555"
CFD_2 = "22222222-3333-4444-5555-666666666666"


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


def _runner(calls=None, fail_sheet="", sleep_sec=0.0):
    calls = calls if calls is not None else []

    def _run(script, command, work_dir):
        calls.append((script, list(command), Path(work_dir)))
        if sleep_sec > 0:
            time.sleep(sleep_sec)
        sheet = next((name for name in eb.SHEET_ORDER if name in script), "")
        if fail_sheet and fail_sheet in script:
            return {"exit_code": 3, "ok": False, "message": "接口内部失败（桩）",
                    "code": "verify", "issues": [], "data": {}}
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "rollback.sql").write_text(
            "SET NOCOUNT ON;\n-- rollback of %s\nDELETE x;\n" % sheet, encoding="utf-8")
        return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                "code": "ok", "issues": [], "data": {}}
    return _run


def _cfd_row(directions="10", site=SITE_NAME):
    row = dict(zip(HEADERS["cfd"], [site] + [None] * (len(HEADERS["cfd"]) - 1)))
    row["directions"] = directions
    return list(row.values())


def _send_ok(capture, *, sent=None):
    sent = list(sent or [])

    def _send_runner(**kwargs):
        capture.append(kwargs)
        event = kwargs.get("on_event")
        if callable(event):
            for index, subject in enumerate(sent):
                event({"event": "subject", "index": index, "subjectId": subject})
                event({"event": "poll", "index": index, "subjectId": subject,
                       "status": 9, "finalStatus": 9, "hpcJobId": 900 + index})
            event({"event": "result", "ok": True, "count": len(sent),
                   "subjects": [{"subjectId": subject, "ok": True,
                                 "finalStatus": 9, "hpcJobId": 900 + index}
                                for index, subject in enumerate(sent)]})
        return {"ok": True, "exitCode": 0, "reason": "success",
                "dispatched": bool(sent), "sent": sent, "skipped": [], "events": []}
    return _send_runner


def _verify_ok(**kwargs):
    return {"ok": True, "status": "completed", "reason": "全部完成",
            "counts": {"done": len(kwargs.get("cfd_ids") or []) or 1}}


class TestChainTiming(unittest.TestCase):
    """测试 mup_excel_build.run_chain 的 duration_ms 契约。"""

    def test_minimal_dry_run_timing(self):
        """最小 dry-run 链：顶层有 duration_ms，steps 每步都有 duration_ms（含 skipped）。

        无任何 _started 私有键泄漏。
        """
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        out_dir = Path(tempfile.mkdtemp())
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=False,
            out_dir=out_dir, query_rows=_fake_rows(1),
            runner=_runner())

        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertIn("duration_ms", report)
        self.assertIsInstance(report["duration_ms"], int)
        self.assertGreaterEqual(report["duration_ms"], 0)

        # 检查每个 step
        self.assertGreater(len(report["steps"]), 0)
        for s in report["steps"]:
            self.assertIn("duration_ms", s, f"Step {s.get('sheet')} 缺少 duration_ms")
            self.assertIsInstance(s["duration_ms"], int)
            self.assertGreaterEqual(s["duration_ms"], 0)
            # 校验无私有计时键
            for k in s:
                self.assertFalse(k.startswith("_started"), f"Step 含有私有计时键: {k}")

            # 若有 calls，检查每个 call 条目
            for call in s.get("calls", []):
                self.assertIn("duration_ms", call, f"Call in {s.get('sheet')} 缺少 duration_ms")
                self.assertIsInstance(call["duration_ms"], int)
                self.assertGreaterEqual(call["duration_ms"], 0)
                for ck in call:
                    self.assertFalse(ck.startswith("_started"), f"Call 含有私有计时键: {ck}")

        # 检查 _serialize_steps_for_manifest
        serialized = eb._serialize_steps_for_manifest(report["steps"])
        for s in serialized:
            self.assertIn("duration_ms", s)
            self.assertIsInstance(s["duration_ms"], int)
            self.assertGreaterEqual(s["duration_ms"], 0)
            for k in s:
                self.assertFalse(k.startswith("_started"))

    def test_real_monotonic_timing_with_sleep(self):
        """假 runner 睡眠 0.05s 时，step 与 call 的 duration_ms >= 15，证明非恒 0。

        Windows 的 sleep 分辨率为 ~15.6ms：0.02s 实测会落成 14–15ms，距 15ms 阈值
        太近（本机已复现 14ms 失败）。用 0.05s 留出真实余量，阈值仍按规格取 15。
        """
        path = _write_book({"project": [SAMPLE_PROJECT]})
        out_dir = Path(tempfile.mkdtemp())
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=False,
            out_dir=out_dir, query_rows=_fake_rows(1),
            runner=_runner(sleep_sec=0.05))

        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertGreaterEqual(report["duration_ms"], 15)

        proj_step = next(s for s in report["steps"] if s["sheet"] == "project")
        self.assertGreaterEqual(proj_step["duration_ms"], 15)
        self.assertGreaterEqual(len(proj_step["calls"]), 1)
        self.assertGreaterEqual(proj_step["calls"][0]["duration_ms"], 15)

    def test_failed_chain_timing(self):
        """失败停链：失败 step 亦有 duration_ms，原有 status/reason/calls 保持不变。"""
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        out_dir = Path(tempfile.mkdtemp())
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=out_dir, query_rows=_fake_rows(1),
            runner=_runner(fail_sheet="site"), sql_runner=_ok_sql)

        self.assertFalse(report["ok"])
        self.assertIn("duration_ms", report)
        self.assertIsInstance(report["duration_ms"], int)
        self.assertGreaterEqual(report["duration_ms"], 0)

        site_step = next(s for s in report["steps"] if s["sheet"] == "site")
        self.assertEqual(site_step["status"], "failed")
        self.assertIn("接口内部失败", site_step["reason"])
        self.assertIn("duration_ms", site_step)
        self.assertIsInstance(site_step["duration_ms"], int)
        self.assertGreaterEqual(site_step["duration_ms"], 0)
        self.assertGreaterEqual(len(site_step["calls"]), 1)
        self.assertIn("duration_ms", site_step["calls"][0])
        self.assertIsInstance(site_step["calls"][0]["duration_ms"], int)
        self.assertGreaterEqual(site_step["calls"][0]["duration_ms"], 0)

    def test_send_synthetic_step_timing(self):
        """链内发送合成步（send-cfd）作为独立步，带有 duration_ms。"""
        sent_calls = []
        path = _write_book({"site": [SAMPLE_SITE], "cfd": [_cfd_row()]})
        out_dir = Path(tempfile.mkdtemp())
        cfd_plan = {"case_id": CASE_ID, "computation_ids": [CFD_1, CFD_2]}

        def _iface_runner(script, command, work_dir):
            work_dir = Path(work_dir)
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "rollback.sql").write_text("SET NOCOUNT ON;\n", encoding="utf-8")
            data = {"plan": cfd_plan} if "cfd" in script else {}
            return {"exit_code": 0, "ok": True, "message": "ok",
                    "code": "ok", "issues": [], "data": data}

        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=out_dir, query_rows=_fake_rows(1),
            runner=_iface_runner, sql_runner=_ok_sql,
            send_cfd=True, send_runner=_send_ok(sent_calls, sent=[CFD_1, CFD_2]),
            send_login="tester", send_timeout_min=5, send_poll_seconds=1,
            wait_runner=_verify_ok)

        self.assertTrue(report["ok"], report.get("stopped"))
        send_step = next(s for s in report["steps"] if s.get("sheet") == "send-cfd")
        self.assertTrue(send_step["synthetic"])
        self.assertIn("duration_ms", send_step)
        self.assertIsInstance(send_step["duration_ms"], int)
        self.assertGreaterEqual(send_step["duration_ms"], 0)

    def test_on_step_callback_has_duration_ms(self):
        """回归：on_step 回调载荷包含合法 duration_ms，原有键值不变。"""
        captured = []

        def _on_step(payload):
            captured.append(payload)

        path = _write_book({"project": [SAMPLE_PROJECT]})
        out_dir = Path(tempfile.mkdtemp())
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=out_dir, query_rows=_fake_rows(1),
            runner=_runner(), sql_runner=_ok_sql, on_step=_on_step)

        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertGreater(len(captured), 0)
        for s in captured:
            self.assertIn("duration_ms", s)
            self.assertIsInstance(s["duration_ms"], int)
            self.assertGreaterEqual(s["duration_ms"], 0)
            # 原有核心键未丢失
            self.assertIn("sheet", s)
            self.assertIn("status", s)
            self.assertIn("rows", s)

    def test_manifest_on_disk_contains_duration_ms(self):
        """apply 模式落盘的 manifest JSON 顶层和各步均包含 duration_ms。"""
        path = _write_book({"project": [SAMPLE_PROJECT]})
        out_dir = Path(tempfile.mkdtemp())
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=out_dir, query_rows=_fake_rows(1),
            runner=_runner(), sql_runner=_ok_sql)

        self.assertTrue(report["ok"], report.get("stopped"))
        manifest_file = out_dir / "excel_build_manifest.json"
        self.assertTrue(manifest_file.is_file())
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertIn("duration_ms", data)
        self.assertIsInstance(data["duration_ms"], int)
        self.assertGreaterEqual(data["duration_ms"], 0)
        for s in data["steps"]:
            self.assertIn("duration_ms", s)
            self.assertIsInstance(s["duration_ms"], int)
            self.assertGreaterEqual(s["duration_ms"], 0)
            for k in s:
                self.assertFalse(k.startswith("_started"))

    def test_interrupted_chain_timing_aborted_step_zero(self):
        """用户中断（KeyboardInterrupt）：aborted step 与 call 按契约 duration_ms 为 0。"""
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        out_dir = Path(tempfile.mkdtemp())

        def _interrupting_runner(script, command, work_dir):
            if "site" in script:
                raise KeyboardInterrupt()
            work_dir = Path(work_dir)
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "rollback.sql").write_text("SET NOCOUNT ON;\n", encoding="utf-8")
            return {"exit_code": 0, "ok": True, "message": "ok",
                    "code": "ok", "issues": [], "data": {}}

        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=out_dir, query_rows=_fake_rows(1),
            runner=_interrupting_runner, sql_runner=_ok_sql)

        self.assertTrue(report["interrupted"])
        self.assertIn("duration_ms", report)
        self.assertIsInstance(report["duration_ms"], int)
        self.assertGreaterEqual(report["duration_ms"], 0)
        site_step = next(s for s in report["steps"] if s["sheet"] == "site")
        self.assertEqual(site_step["duration_ms"], 0)
        self.assertEqual(site_step["status"], "failed")
        self.assertEqual(len(site_step["calls"]), 1)
        self.assertEqual(site_step["calls"][0]["duration_ms"], 0)

    def test_step_with_multiple_calls_timing(self):
        """同一 step 多次调用各自记 duration_ms，step 的 duration_ms 覆盖总执行时间。"""
        proj_1 = ["PROJ_1", "private", 39.9, 116.4, False]
        proj_2 = ["PROJ_2", "private", 40.0, 116.5, False]
        path = _write_book({"project": [proj_1, proj_2]})
        out_dir = Path(tempfile.mkdtemp())

        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=False,
            out_dir=out_dir, query_rows=_fake_rows(1),
            runner=_runner(sleep_sec=0.015))

        self.assertTrue(report["ok"], report.get("stopped"))
        proj_step = next(s for s in report["steps"] if s["sheet"] == "project")
        self.assertEqual(len(proj_step["calls"]), 2)
        c0 = proj_step["calls"][0]
        c1 = proj_step["calls"][1]
        self.assertIn("duration_ms", c0)
        self.assertIn("duration_ms", c1)
        self.assertIsInstance(c0["duration_ms"], int)
        self.assertIsInstance(c1["duration_ms"], int)
        self.assertGreaterEqual(c0["duration_ms"], 10)
        self.assertGreaterEqual(c1["duration_ms"], 10)
        self.assertGreaterEqual(proj_step["duration_ms"], c0["duration_ms"] + c1["duration_ms"])


if __name__ == "__main__":
    unittest.main()


