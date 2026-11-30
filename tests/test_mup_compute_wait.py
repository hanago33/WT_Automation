# encoding: utf-8
"""mup_compute_wait（DB 状态面计算完成等待器）+ Excel 链两道等待门 契约测试。

全程零真实库、零真实 sleep、零子进程：等待器的 query/clock/sleep 全部注入替身，
链侧 wait_runner 也是替身。生产 SQL 形状只在假读通道里断言字符串，不连 LocalDB。

覆盖：
  · 逐对象分类：错误列优先（status=2 + 1000#Cancelled 是实库形态）、9 族齐套、
    0/多行 Outputs 坏对象 fail-closed、Unknown/Running/Pending；
  · 聚合优先级与 --allow-gaps；
  · 身份解析 fail-closed：GUID 直通、站点名必须唯一 Case、空令牌/找不到即 error；
  · SQL 口径：CFD 目标 = 综合写者链接口径（DASCFDObject + 可选 Stability）、
    综合读 WROutputs 且列名是真实拼写 WRAnalysis_Id；
  · 等待循环：未完成继续轮询、pending→done、超时带逐对象状态、failed/cancelled 立即停、
    --once 只盘点一次、error 的原因不被通用文案覆盖；
  · CLI 退出码（0/2/3/4）与 --timeout-min 换算；
  · Excel 链接线：synthesis 行 wait-cfd-* 在写者前等 CFD；export-result 行
    wait-synthesis-* 在导出前等综合；dry-run 只记 skipped 不空等；等待失败/异常停链
    且不触接口；等待列值域与「目标 Case 无法确定」在静态校验期报告。
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_compute_wait as cw  # noqa: E402
import mup_excel_build as eb  # noqa: E402

CASE_ID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
CFD_ID = "11111111-2222-3333-4444-555555555555"
SYN_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


# ---------------------------------------------------------------------------
# 测试替身：假库 / 假时钟
# ---------------------------------------------------------------------------
class FakeDB(object):
    """按 SQL 形状路由的只读假库。行格式与 mup_weather_import._query_rows 一致（list[str]）。"""

    def __init__(self, case_rows=None, cfd_rows=None, synthesis_rows=None,
                 cfd_id_rows=None):
        self.case_rows = [[CASE_ID]] if case_rows is None else case_rows
        self.cfd_rows = [] if cfd_rows is None else cfd_rows
        self.synthesis_rows = [] if synthesis_rows is None else synthesis_rows
        self.cfd_id_rows = [] if cfd_id_rows is None else cfd_id_rows
        self.sqls = []

    def query(self, db, sql):
        self.sqls.append(sql)
        if "dbo.Sites" in sql or "FROM dbo.Cases WHERE Id=" in sql:
            rows = self.case_rows
        elif "SELECT co.Id FROM dbo.ComputationObject" in sql:
            rows = self.cfd_id_rows
        elif "JOIN dbo.CFD cfd" in sql:
            rows = self.cfd_rows
        elif "FROM dbo.WRAAnalysis a" in sql:
            rows = self.synthesis_rows
        else:
            raise AssertionError("未预期的 SQL：{}".format(sql))
        return rows() if callable(rows) else list(rows)


class FakeClock(object):
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _cfd_row(direction="0", stability="0", outputs="1", status="2", error="",
             families=str(cw.FAMILY_COUNT), cid=CFD_ID):
    return [cid, direction, stability, outputs, status, error, families]


def _syn_row(exec_status="2", error="", outputs="1", wid=SYN_ID,
             name="综合1", number="1"):
    return [wid, name, number, outputs, exec_status, error]


def _waiter(db, clock=None):
    clock = clock or FakeClock()
    return cw.ComputeWaiter(query=db.query, clock=clock, sleep=clock.sleep), clock


def _frame(**kw):
    base = {"ok": True, "kind": "cfd", "status": "completed", "reason": "（桩）",
            "db": "MUPLocalDb_x_verify", "caseToken": CASE_ID, "caseId": CASE_ID,
            "counts": {"total": 1, "done": 1}, "targets": [], "problems": [],
            "elapsedSeconds": 0.0, "pollCount": 0}
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# 分类与聚合
# ---------------------------------------------------------------------------
class TestClassification(unittest.TestCase):
    def test_cfd_states(self):
        cases = [
            # outputs, status, error, families, expected
            ("1", "2", "", str(cw.FAMILY_COUNT), "done"),
            ("1", "2", "", str(cw.FAMILY_COUNT - 1), "gaps"),
            ("1", "2", "1000#Cancelled", str(cw.FAMILY_COUNT), "cancelled"),
            ("1", "2", "Timeout", str(cw.FAMILY_COUNT), "failed"),
            ("0", "0", "", "0", "bad_outputs"),
            ("2", "2", "", str(cw.FAMILY_COUNT), "bad_outputs"),
            ("1", "1", "", "0", "running"),
            ("1", "0", "", "0", "pending"),
            ("1", "-1", "", "0", "unknown"),
        ]
        for outputs, status, error, families, expected in cases:
            with self.subTest(outputs=outputs, status=status, error=error):
                self.assertEqual(
                    cw.classify_cfd(outputs, status, error, families), expected)

    def test_error_column_wins_over_status(self):
        """实库形态：取消可以是 status=2 + ErrorCode='1000#Cancelled'。
        只看 ExecutionStatus 会把「被取消」误判成「算完」。"""
        self.assertEqual(cw.classify_cfd("1", "2", "1000#Cancelled", "9"), "cancelled")
        self.assertEqual(cw.classify_synthesis("1", "2", "1000#Cancelled"), "cancelled")

    def test_synthesis_states(self):
        self.assertEqual(cw.classify_synthesis("1", "2", ""), "done")
        self.assertEqual(cw.classify_synthesis("1", "1", ""), "running")
        self.assertEqual(cw.classify_synthesis("1", "0", ""), "pending")
        self.assertEqual(cw.classify_synthesis("0", "2", ""), "bad_outputs")
        self.assertEqual(cw.classify_synthesis("2", "2", ""), "bad_outputs")
        self.assertEqual(cw.classify_synthesis("1", "2", "OOM"), "failed")
        self.assertEqual(cw.classify_synthesis("1", "-1", ""), "unknown")

    def test_aggregate_precedence_and_gaps(self):
        self.assertEqual(cw._aggregate([], False)[0], "waiting")
        self.assertEqual(cw._aggregate([], True)[0], "waiting")
        self.assertEqual(cw._aggregate(["done", "done"], False)[0], "completed")
        self.assertEqual(cw._aggregate(["done", "gaps"], False)[0], "waiting")
        self.assertEqual(cw._aggregate(["done", "gaps"], True)[0],
                         "completed_with_gaps")
        self.assertEqual(cw._aggregate(["cancelled", "failed"], False)[0], "cancelled")
        self.assertEqual(cw._aggregate(["failed", "done"], False)[0], "failed")
        self.assertEqual(cw._aggregate(["bad_outputs", "done"], False)[0], "failed")
        self.assertEqual(cw._aggregate(["running", "pending"], False)[0], "waiting")


# ---------------------------------------------------------------------------
# 身份解析与 SQL 口径
# ---------------------------------------------------------------------------
class TestTargetResolution(unittest.TestCase):
    def test_guid_resolves_directly(self):
        db = FakeDB()
        self.assertEqual(cw.resolve_case_id(db.query, "DB", CASE_ID), CASE_ID)
        self.assertIn("FROM dbo.Cases", db.sqls[0])
        self.assertIn(CASE_ID, db.sqls[0])

    def test_site_name_must_map_to_exactly_one_case(self):
        db = FakeDB(case_rows=[[CASE_ID]])
        self.assertEqual(cw.resolve_case_id(db.query, "DB", "DEMO"), CASE_ID)
        self.assertIn("dbo.Sites", db.sqls[0])
        for rows, needle in (([["a"], ["b"]], "无法唯一确定"),
                             ([], "站点不存在")):
            with self.subTest(rows=rows):
                db = FakeDB(case_rows=rows)
                with self.assertRaises(cw.WaitInputError) as cm:
                    cw.resolve_case_id(db.query, "DB", "DEMO")
                self.assertIn(needle, str(cm.exception))

    def test_blank_token_is_input_error(self):
        with self.assertRaises(cw.WaitInputError):
            cw.resolve_case_id(FakeDB().query, "DB", "   ")

    def test_list_case_cfd_ids_is_case_and_discriminator_scoped(self):
        """审计 U3 的基线接口：只列本 Case 的 DASCFDObject Id，空行剔除。"""
        other = "99999999-9999-9999-9999-999999999999"
        db = FakeDB(cfd_id_rows=[[CFD_ID], [""], [None], [other]])
        ids = cw.list_case_cfd_ids("DB", CASE_ID, query=db.query)
        self.assertEqual(ids, [CFD_ID, other])
        sql = db.sqls[-1]
        self.assertIn("co.Parent_Id=N'{}'".format(CASE_ID), sql)
        self.assertIn("co.Discriminator=N'DASCFDObject'", sql)

    def test_list_case_cfd_ids_read_failure_propagates(self):
        """读库失败不得伪装成空集合（空集合会被当成「本轮无新增」）。"""
        def _boom(_db, _sql):
            raise RuntimeError("network down")
        with self.assertRaises(RuntimeError):
            cw.list_case_cfd_ids("DB", CASE_ID, query=_boom)

    def test_cfd_sql_matches_writer_link_scope(self):
        db = FakeDB(cfd_rows=[_cfd_row()])
        cw._cfd_targets(db.query, "DB", CASE_ID, stability=3, cfd_ids=[CFD_ID])
        sql = db.sqls[-1]
        self.assertIn("co.Discriminator=N'DASCFDObject'", sql)
        self.assertIn("co.Parent_Id=N'{}'".format(CASE_ID), sql)
        self.assertIn("cfd.Stability=3", sql, "行 stability 必须成为目标过滤口径")
        self.assertIn("co.Id IN (N'{}')".format(CFD_ID), sql)
        self.assertIn("dbo.CFDOutputs", sql)
        self.assertIn("dbo.CFDResultFiles", sql)

    def test_cfd_sql_without_filters_waits_all_case_cfds(self):
        db = FakeDB(cfd_rows=[_cfd_row()])
        cw._cfd_targets(db.query, "DB", CASE_ID)
        sql = db.sqls[-1]
        self.assertNotIn("Stability=", sql)
        self.assertNotIn(" IN (", sql)
        self.assertIn("ORDER BY cfd.Direction", sql)

    def test_cfd_id_must_be_guid(self):
        with self.assertRaises(cw.WaitInputError):
            cw._cfd_targets(FakeDB().query, "DB", CASE_ID, cfd_ids=["not-a-guid"])

    def test_synthesis_sql_uses_real_column_spelling(self):
        """WROutputs 的列是 WRAnalysis_Id（没有 W 与下划线之间的分隔）——拼错会静默 0 行。"""
        for selector, needle in (("7", "a.SynthesisNumber=7"),
                                 (SYN_ID, "a.Id=N'{}'".format(SYN_ID)),
                                 ("综合1", "CONVERT(nvarchar(max), 0x")):
            with self.subTest(selector=selector):
                db = FakeDB(synthesis_rows=[_syn_row()])
                cw._synthesis_targets(db.query, "DB", CASE_ID, selector)
                sql = db.sqls[-1]
                self.assertIn("dbo.WROutputs", sql)
                self.assertIn("WRAnalysis_Id=a.Id", sql)
                self.assertIn(needle, sql)
                if selector == "综合1":
                    self.assertNotIn("综合1", sql,
                                     "非 ASCII 文本必须走 UTF-16LE hex，不能原样拼进 SQL")

    def test_synthesis_not_found_is_input_error(self):
        with self.assertRaises(cw.WaitInputError):
            cw._synthesis_targets(FakeDB(synthesis_rows=[]).query, "DB", CASE_ID, "综合9")


# ---------------------------------------------------------------------------
# 预检摘要：Case 下 CFD / 综合 的建立与完成现状（只读提示面）
# ---------------------------------------------------------------------------
class TestCaseStatusSnapshot(unittest.TestCase):
    """运行前预检的「计算对象现状」：与等待器同一套分类口径，读不到只作提示。"""

    def _patch_site(self, site_info=None, message="站点有 2 个工况，请用 --case 指定: A(x), B(y)"):
        import mup_cfd_import as cfd_io

        if site_info is not None:
            return mock.patch.object(
                cfd_io, "_site_and_case",
                return_value=(site_info, cfd_io.mw.ImportResult(True, cfd_io.mw.ImportCode.OK, "ok")))
        return mock.patch.object(
            cfd_io, "_site_and_case",
            return_value=(None, cfd_io.mw.ImportResult(
                False, cfd_io.mw.ImportCode.PRECONDITION, message)))

    def test_reports_built_and_completed_counts_per_kind(self):
        db = FakeDB(cfd_rows=[_cfd_row("0"), _cfd_row("90"),
                              _cfd_row("180", status="0", families="0")],
                    synthesis_rows=[_syn_row(), _syn_row(wid="x", number="2")])
        site = {"id": "site-1", "name": "样例站", "case_id": CASE_ID, "case_name": "WT"}
        with self._patch_site(site):
            report = cw.case_status_snapshot("DB", "样例站", query=db.query)
        self.assertTrue(report["ok"], report.get("reason"))
        self.assertEqual(report["caseId"], CASE_ID)
        cfd = report["cfd"]
        self.assertEqual(cfd["objects"], 3)
        self.assertEqual(cfd["counts"]["done"], 2)
        self.assertEqual(cfd["counts"]["pending"], 1)
        self.assertEqual(cfd["status"], "waiting")
        syn = report["synthesis"]
        self.assertEqual(syn["objects"], 2)
        self.assertEqual(syn["counts"]["done"], 2)
        self.assertEqual(syn["status"], "completed")
        self.assertTrue(any("WRAAnalysis a" in sql and "1=1" in sql for sql in db.sqls),
                        "综合现状必须列出 Case 下全部综合（不靠选择器）")

    def test_empty_case_reports_none_not_error(self):
        db = FakeDB(cfd_rows=[], synthesis_rows=[])
        site = {"id": "site-1", "name": "样例站", "case_id": CASE_ID, "case_name": "WT"}
        with self._patch_site(site):
            report = cw.case_status_snapshot("DB", "样例站", query=db.query)
        self.assertTrue(report["ok"])
        self.assertEqual(report["cfd"]["objects"], 0)
        self.assertEqual(report["cfd"]["status"], "none")
        self.assertEqual(report["synthesis"]["status"], "none")

    def test_site_resolution_failure_is_reported_not_raised(self):
        with self._patch_site(None):
            report = cw.case_status_snapshot("DB", "样例站", query=FakeDB().query)
        self.assertFalse(report["ok"])
        self.assertIn("2 个工况", report["reason"])
        self.assertNotIn("cfd", report)

    def test_query_failure_keeps_other_kind(self):
        """一类读失败不得让另一类也变成「没有对象」。"""
        import mup_cfd_import as cfd_io
        site = {"id": "site-1", "name": "样例站", "case_id": CASE_ID, "case_name": "WT"}

        def query(_db, sql):
            if "JOIN dbo.CFD cfd" in sql:
                raise RuntimeError("network down")
            return [[SYN_ID, "综合1", "1", "1", "2", ""]]

        with mock.patch.object(
                cfd_io, "_site_and_case",
                return_value=(site, cfd_io.mw.ImportResult(True, cfd_io.mw.ImportCode.OK, "ok"))):
            report = cw.case_status_snapshot("DB", "样例站", query=query)
        self.assertEqual(report["cfd"]["status"], "error")
        self.assertIn("network down", report["cfd"]["reason"])
        self.assertEqual(report["synthesis"]["counts"]["done"], 1)


# ---------------------------------------------------------------------------
# CFD 等待循环
# ---------------------------------------------------------------------------
class TestWaitCfd(unittest.TestCase):
    def test_all_done_completes_first_poll(self):
        db = FakeDB(cfd_rows=[_cfd_row("0"), _cfd_row("90")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
        self.assertTrue(frame["ok"])
        self.assertEqual(frame["status"], "completed")
        self.assertEqual(frame["counts"]["done"], 2)
        self.assertEqual(frame["counts"]["total"], 2)
        self.assertEqual(frame["pollCount"], 0)
        self.assertEqual(clock.sleeps, [])
        self.assertIn("全部完成 2/2", frame["reason"])
        self.assertEqual(frame["problems"], [])
        # 证据列进 frame（内网排障不靠猜）
        self.assertEqual(frame["targets"][0]["families"], cw.FAMILY_COUNT)
        self.assertEqual(frame["targets"][0]["executionStatus"], 2)

    def test_pending_then_done_polls_until_terminal(self):
        done = [_cfd_row(status="2")]
        running = [_cfd_row(status="1")]
        pending = [_cfd_row(status="0")]
        sequence = iter([pending, running, done])
        db = FakeDB(cfd_rows=lambda: next(sequence))
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID,
                            timeout_seconds=120, poll_seconds=10)
        self.assertTrue(frame["ok"])
        self.assertEqual(frame["status"], "completed")
        self.assertEqual(frame["pollCount"], 2)
        self.assertEqual(clock.sleeps, [10.0, 10.0])

    def test_running_until_timeout_reports_each_target(self):
        db = FakeDB(cfd_rows=[_cfd_row(status="1", families="0")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID,
                            timeout_seconds=30, poll_seconds=10)
        self.assertFalse(frame["ok"])
        self.assertEqual(frame["status"], "timeout")
        self.assertEqual(frame["elapsedSeconds"], 30.0)
        self.assertEqual(clock.sleeps, [10.0, 10.0, 10.0])
        self.assertIn("等待超时", frame["reason"])
        self.assertIn("running", frame["reason"])
        self.assertEqual([t["state"] for t in frame["problems"]], ["running"])

    def test_failed_stops_immediately_without_sleeping(self):
        db = FakeDB(cfd_rows=[_cfd_row(status="1", error="SolverBoom", families="0")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID,
                            timeout_seconds=3600, poll_seconds=30)
        self.assertFalse(frame["ok"])
        self.assertEqual(frame["status"], "failed")
        self.assertEqual(clock.sleeps, [], "失败是终态：不能空等超时")
        self.assertIn("SolverBoom", frame["reason"])
        self.assertEqual(frame["targets"][0]["state"], "failed")

    def test_cancelled_literal_is_terminal(self):
        db = FakeDB(cfd_rows=[_cfd_row(status="2", error="1000#Cancelled")])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
        self.assertEqual(frame["status"], "cancelled")
        self.assertFalse(frame["ok"])
        self.assertIn("被取消", frame["reason"])

    def test_gaps_keep_waiting_then_timeout(self):
        db = FakeDB(cfd_rows=[_cfd_row(status="2", families="3")])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID,
                            timeout_seconds=60, poll_seconds=60)
        self.assertEqual(frame["status"], "timeout")
        self.assertEqual(frame["targets"][0]["state"], "gaps")
        self.assertIn("gaps", frame["reason"])

    def test_allow_gaps_accepts_completed_with_gaps_and_lists_problem(self):
        db = FakeDB(cfd_rows=[_cfd_row(status="2", families="3"),
                              _cfd_row(direction="90")])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID, allow_gaps=True)
        self.assertTrue(frame["ok"])
        self.assertEqual(frame["status"], "completed_with_gaps")
        self.assertTrue(frame["allowGaps"])
        self.assertEqual([t["state"] for t in frame["problems"]], ["gaps"])

    def test_bad_outputs_rows_fail_closed(self):
        for outputs in ("0", "2"):
            with self.subTest(outputs=outputs):
                db = FakeDB(cfd_rows=[_cfd_row(outputs=outputs, status="2")])
                waiter, clock = _waiter(db)
                frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
                self.assertEqual(frame["status"], "failed")
                self.assertFalse(frame["ok"])
                self.assertEqual(clock.sleeps, [])
                self.assertIn("bad_outputs", frame["reason"])

    def test_empty_target_set_is_input_error_with_copy_db_hint(self):
        db = FakeDB(cfd_rows=[])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
        self.assertEqual(frame["status"], "error")
        self.assertFalse(frame["ok"])
        self.assertIn("没有 CFD 对象", frame["reason"])
        self.assertIn("副本库", frame["reason"])
        self.assertEqual(clock.sleeps, [])

    def test_input_error_reason_is_not_overwritten_by_waiting_text(self):
        db = FakeDB(case_rows=[])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, "不存在的站", once=True)
        self.assertEqual(frame["status"], "error")
        self.assertIn("站点不存在", frame["reason"])
        self.assertNotIn("等待中", frame["reason"])

    def test_read_failure_is_error_not_waiting(self):
        def _boom(db, sql):
            raise RuntimeError("网络中断")
        waiter = cw.ComputeWaiter(query=_boom, clock=FakeClock(),
                                  sleep=lambda s: None)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
        self.assertEqual(frame["status"], "error")
        self.assertIn("读库失败", frame["reason"])
        self.assertIn("网络中断", frame["reason"])

    def test_once_reports_current_state_without_waiting(self):
        db = FakeDB(cfd_rows=[_cfd_row(status="1", families="0")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID, once=True)
        self.assertEqual(frame["status"], "waiting")
        self.assertFalse(frame["ok"])
        self.assertEqual(clock.sleeps, [])


# ---------------------------------------------------------------------------
# 综合等待循环
# ---------------------------------------------------------------------------
class TestWaitSynthesis(unittest.TestCase):
    def test_done(self):
        db = FakeDB(synthesis_rows=[_syn_row()])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID, synthesis="综合1")
        self.assertTrue(frame["ok"])
        self.assertEqual(frame["status"], "completed")
        self.assertIn("全部完成", frame["reason"])
        self.assertIn("WROutputs", db.sqls[-1])

    def test_cancelled_status_two_with_error_code(self):
        db = FakeDB(synthesis_rows=[_syn_row(exec_status="2",
                                             error="1000#Cancelled")])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID, synthesis="1")
        self.assertEqual(frame["status"], "cancelled")
        self.assertIn("被取消", frame["reason"])

    def test_pending_once_is_waiting(self):
        db = FakeDB(synthesis_rows=[_syn_row(exec_status="0")])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID, synthesis="1",
                            once=True)
        self.assertEqual(frame["status"], "waiting")
        self.assertFalse(frame["ok"])

    def test_ambiguous_selector_is_error(self):
        db = FakeDB(synthesis_rows=[_syn_row(wid=SYN_ID, name="同名"),
                                    _syn_row(wid="x" * 36, name="同名", number="2")])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID, synthesis="同名")
        self.assertEqual(frame["status"], "error")
        self.assertIn("多个综合", frame["reason"])

    def test_missing_synthesis_is_error(self):
        db = FakeDB(synthesis_rows=[])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID, synthesis="综合9")
        self.assertEqual(frame["status"], "error")
        self.assertIn("找不到综合对象", frame["reason"])

    def test_multi_numbers_all_done(self):
        db = FakeDB(synthesis_rows=[_syn_row(wid="w" * 36, number="2"),
                                    _syn_row(wid="x" * 36, number="3")])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis_numbers=[2, 3], once=True)
        self.assertTrue(frame["ok"])
        self.assertEqual(frame["status"], "completed")
        self.assertEqual(frame["counts"]["total"], 2)
        self.assertIn("a.SynthesisNumber IN (2,3)", db.sqls[-1])

    def test_multi_numbers_missing_card_is_pending_not_error(self):
        """发送进程退出与建卡落库有秒级先后；未建卡 = 继续等，不是 error。"""
        db = FakeDB(synthesis_rows=[_syn_row(wid="w" * 36, number="2")])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis_numbers=[2, 3], once=True)
        self.assertEqual(frame["status"], "waiting")
        self.assertFalse(frame["ok"])
        missing = [t for t in frame["targets"] if t["synthesisNumber"] == 3]
        self.assertEqual(missing[0]["state"], "pending")

    def test_multi_numbers_wait_until_card_appears(self):
        rows = iter([[], [_syn_row(wid="w" * 36, number="2"),
                          _syn_row(wid="x" * 36, number="3")]])
        db = FakeDB(synthesis_rows=lambda: next(rows))
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis_numbers=[2, 3],
                            timeout_seconds=60, poll_seconds=30)
        self.assertTrue(frame["ok"])
        self.assertEqual(frame["status"], "completed")
        self.assertEqual(clock.sleeps, [30.0])

    def test_selector_and_numbers_are_mutually_exclusive(self):
        db = FakeDB(synthesis_rows=[_syn_row()])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis="综合1", synthesis_numbers=[1], once=True)
        self.assertEqual(frame["status"], "error")
        self.assertIn("二选一", frame["reason"])

    def test_invalid_inputs_return_error_frame(self):
        db = FakeDB(synthesis_rows=[_syn_row()])
        waiter, _clock = _waiter(db)
        # 非整数综合号
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis_numbers=["abc"], once=True)
        self.assertEqual(frame["status"], "error")
        self.assertIn("整数", frame["reason"])
        # 不可迭代综合号
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis_numbers=42, once=True)
        self.assertEqual(frame["status"], "error")
        # 未知 kind
        frame = waiter.snapshot("DB", "bogus", CASE_ID)
        self.assertEqual(frame["status"], "error")
        self.assertIn("未知等待类型", frame["reason"])

    def test_empty_targets_returns_error_frame(self):
        db = FakeDB(cfd_rows=[["c1", 0, 0, 1, 2, "", 9]])
        waiter, _clock = _waiter(db)
        with mock.patch.object(cw, "_targets_frame", return_value=[]):
            frame = waiter.snapshot("DB", cw.KIND_CFD, CASE_ID)
        self.assertEqual(frame["status"], "error")
        self.assertIn("为空", frame["reason"])

    def test_reason_text_bad_outputs_includes_rows(self):
        target = {
            "label": "D=0", "state": "bad_outputs",
            "outputsRows": 0, "errorCode": "",
        }
        text = cw._reason_text("failed", cw.KIND_CFD, {"total": 1, "done": 0},
                               [target], False, 1.0)
        self.assertIn("输出行=0", text)


# ---------------------------------------------------------------------------
# run_wait 默认值 / CLI
# ---------------------------------------------------------------------------
class _RecordingWaiter(object):
    def __init__(self, frame=None):
        self.frame = frame or _frame()
        self.kwargs = None

    def wait(self, **kwargs):
        self.kwargs = kwargs
        return dict(self.frame)


class TestRunWaitAndCli(unittest.TestCase):
    def test_run_wait_defaults_poll_and_forwards_fields(self):
        stub = _RecordingWaiter()
        frame = cw.run_wait("DB", cw.KIND_CFD, CASE_ID, waiter=stub)
        self.assertTrue(frame["ok"])
        self.assertEqual(stub.kwargs["poll_seconds"], cw.DEFAULT_POLL_SECONDS)
        self.assertEqual(stub.kwargs["timeout_seconds"], cw.DEFAULT_TIMEOUT_SECONDS)
        self.assertEqual(stub.kwargs["db"], "DB")

    def _run_main(self, argv, frame):
        with mock.patch.object(cw, "ComputeWaiter", lambda: _RecordingWaiter(frame)):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = cw.main(argv)
        return code, out.getvalue()

    def test_exit_codes(self):
        cases = [
            ("completed", cw.EXIT_OK),
            ("completed_with_gaps", cw.EXIT_OK),
            ("error", cw.EXIT_INPUT),
            ("failed", cw.EXIT_FAILED),
            ("cancelled", cw.EXIT_FAILED),
            ("timeout", cw.EXIT_TIMEOUT),
            ("waiting", cw.EXIT_TIMEOUT),
        ]
        for status, expected in cases:
            with self.subTest(status=status):
                frame = _frame(status=status, ok=status in ("completed",
                                                            "completed_with_gaps"))
                code, _out = self._run_main(
                    ["cfd", "--db", "DB", "--case", CASE_ID, "--once"], frame)
                self.assertEqual(code, expected)

    def test_timeout_min_is_converted_to_seconds_and_poll_is_forwarded(self):
        stub = _RecordingWaiter()
        with mock.patch.object(cw, "ComputeWaiter", lambda: stub):
            with contextlib.redirect_stdout(io.StringIO()):
                cw.main(["synthesis", "--db", "DB", "--case", CASE_ID,
                         "--synthesis", "综合1", "--timeout-min", "1.5",
                         "--poll-seconds", "7"])
        self.assertEqual(stub.kwargs["timeout_seconds"], 90.0)
        self.assertEqual(stub.kwargs["poll_seconds"], 7.0)
        self.assertEqual(stub.kwargs["kind"], cw.KIND_SYNTHESIS)
        self.assertEqual(stub.kwargs["synthesis"], "综合1")

    def test_json_mode_prints_the_frame(self):
        frame = _frame(status="completed", ok=True, caseId=CASE_ID)
        code, out = self._run_main(
            ["cfd", "--db", "DB", "--case", CASE_ID, "--once", "--json"], frame)
        self.assertEqual(code, cw.EXIT_OK)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["caseId"], CASE_ID)

    def test_cli_synthesis_numbers_are_forwarded(self):
        stub = _RecordingWaiter()
        with mock.patch.object(cw, "ComputeWaiter", lambda: stub):
            with contextlib.redirect_stdout(io.StringIO()):
                cw.main(["synthesis", "--db", "DB", "--case", CASE_ID,
                         "--synthesis-number", "2", "--synthesis-number", "3"])
        self.assertEqual(stub.kwargs["synthesis_numbers"], [2, 3])
        self.assertIsNone(stub.kwargs["synthesis"])

    def test_cli_synthesis_needs_a_target(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cw.main(["synthesis", "--db", "DB", "--case", CASE_ID])

    def test_cli_non_copy_db_warns_on_stderr(self):
        stub = _RecordingWaiter()
        with mock.patch.object(cw, "ComputeWaiter", lambda: stub):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                with contextlib.redirect_stdout(io.StringIO()):
                    cw.main(["cfd", "--db", "MUPLocalDb", "--case", CASE_ID, "--once"])
            self.assertIn("副本库白名单", err.getvalue())

            with contextlib.redirect_stderr(io.StringIO()) as err:
                with contextlib.redirect_stdout(io.StringIO()):
                    cw.main(["cfd", "--db", "X_verify", "--case", CASE_ID, "--once"])
            self.assertNotIn("副本库白名单", err.getvalue())

    def test_cli_synthesis_mutually_exclusive_error_message(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                cw.main(["synthesis", "--db", "X_verify", "--case", CASE_ID,
                         "--synthesis", "综合1", "--synthesis-number", "2"])
        self.assertIn("显式删掉", err.getvalue())


# ---------------------------------------------------------------------------
# Excel 链接线（synthesis 前的 CFD 等待 / export 前的综合等待）
# ---------------------------------------------------------------------------
HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}
SAMPLE_SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]
SAMPLE_SITE_B = ["站B", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]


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


def _row(sheet, **values):
    row = [None] * len(HEADERS[sheet])
    for key, value in values.items():
        row[HEADERS[sheet].index(key.replace("_", "-"))] = value
    return row


def _fake_rows(count=1):
    def _query_rows(db, sql):
        return [[str(count)]]
    return _query_rows


def _ok_sql(db, sql):
    return {"ok": True, "exit_code": 0, "message": ""}


def _record_interface(events, written_sheets=()):
    """假接口：记录调用顺序并在 work_dir 落 rollback.sql（真接口习惯）。"""
    def _runner(script, command, work_dir):
        events.append(("iface", script))
        work_dir.mkdir(parents=True, exist_ok=True)
        sheet = next((name for name in eb.SHEET_ORDER if name in script), "")
        if not written_sheets or sheet in written_sheets:
            (work_dir / "rollback.sql").write_text(
                "SET NOCOUNT ON;\n-- rollback of {}\nCOMMIT;\n".format(sheet),
                encoding="utf-8")
        return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                "code": "ok", "issues": [], "data": {}}
    return _runner


class TestSynthesisCfdWaitGate(unittest.TestCase):
    def _synthesis_row(self, **kw):
        values = {"case": "WT", "clone-from": "综合5"}
        values.update(kw)
        return _row("synthesis", **values)

    def test_wait_runs_before_writer_and_records_frame(self):
        events = []

        def wait_runner(**kwargs):
            events.append(("wait", kwargs))
            return _frame(status="completed", ok=True, kind=kwargs["kind"],
                          reason="CFD：全部完成 1/1（0s）")

        path = _write_book({
            "site": [SAMPLE_SITE],
            "synthesis": [self._synthesis_row(wait_cfd_timeout_min=30,
                                              wait_cfd_poll_seconds=5)],
        })
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1),
                              runner=_record_interface(events),
                              sql_runner=_ok_sql, wait_runner=wait_runner)
        self.assertTrue(report["ok"], report["stopped"])
        waits = [kw for kind, kw in events if kind == "wait"]
        self.assertEqual(len(waits), 1)
        self.assertEqual(waits[0]["db"], "MUPLocalDb_x_verify")
        self.assertEqual(waits[0]["kind"], cw.KIND_CFD)
        self.assertEqual(waits[0]["case_token"], "WT")
        self.assertIsNone(waits[0]["stability"])
        self.assertEqual(waits[0]["timeout_seconds"], 30 * 60.0)
        self.assertEqual(waits[0]["poll_seconds"], 5.0)
        # 先等后写：等待必须发生在综合写者调用之前
        first_wait = next(i for i, item in enumerate(events) if item[0] == "wait")
        first_writer = next(i for i, item in enumerate(events)
                            if item[0] == "iface" and "mup_synthesis_import.py" in item[1])
        self.assertLess(first_wait, first_writer)
        step = next(s for s in report["steps"] if s["sheet"] == "synthesis")
        self.assertEqual(step["status"], "ok", step.get("reason"))
        self.assertEqual(len(step["waits"]), 1)
        self.assertEqual(step["waits"][0]["status"], "completed")
        self.assertEqual(step["waits"][0]["timeout_seconds"], 30 * 60.0)

    def test_wait_timeout_stops_chain_before_writer(self):
        events = []

        def wait_runner(**kwargs):
            events.append(("wait", kwargs))
            return _frame(status="timeout", ok=False, kind=kwargs["kind"],
                          reason="CFD：等待超时（1800s），0/1 完成；未完成：Direction=0(running)")

        path = _write_book({
            "site": [SAMPLE_SITE],
            "synthesis": [self._synthesis_row(wait_cfd_timeout_min=30)],
        })
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1),
                              runner=_record_interface(events),
                              sql_runner=_ok_sql, wait_runner=wait_runner)
        self.assertFalse(report["ok"])
        self.assertIn("等待 CFD 计算完成未通过", report["stopped"])
        self.assertNotIn("mup_synthesis_import.py",
                         [script for kind, script in events if kind == "iface"])
        step = next(s for s in report["steps"] if s["sheet"] == "synthesis")
        self.assertEqual(step["status"], "failed")
        self.assertIn("CFD：等待超时", step["reason"])
        self.assertEqual(step["waits"][0]["status"], "timeout")

    def test_wait_exception_stops_chain_with_reason(self):
        events = []

        def wait_runner(**kwargs):
            raise RuntimeError("读库通道不可用")

        path = _write_book({
            "site": [SAMPLE_SITE],
            "synthesis": [self._synthesis_row(wait_cfd_timeout_min=30)],
        })
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1),
                              runner=_record_interface(events),
                              sql_runner=_ok_sql, wait_runner=wait_runner)
        self.assertFalse(report["ok"])
        self.assertIn("等待 CFD 计算完成失败", report["stopped"])
        self.assertNotIn("mup_synthesis_import.py",
                         [script for kind, script in events if kind == "iface"])
        step = next(s for s in report["steps"] if s["sheet"] == "synthesis")
        self.assertIn("读库通道不可用", step["reason"])

    def test_dry_run_skips_wait_but_records_it(self):
        events = []

        def wait_runner(**kwargs):
            events.append(("wait", kwargs))
            return _frame()

        path = _write_book({
            "site": [SAMPLE_SITE],
            "synthesis": [self._synthesis_row(wait_cfd_timeout_min=30)],
        })
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1),
                              runner=_record_interface(events),
                              sql_runner=_ok_sql, wait_runner=wait_runner)
        self.assertTrue(report["ok"], report["stopped"])
        self.assertEqual([item for item in events if item[0] == "wait"], [],
                         "dry-run 不空等")
        step = next(s for s in report["steps"] if s["sheet"] == "synthesis")
        self.assertEqual(step["waits"][0]["skipped"], "dry-run（等待只在 apply 生效）")

    def test_wait_specs_dedupe_and_take_longest_timeout(self):
        rows = [
            {"case": "WT", "site": "样例站", "stability": 1,
             "wait-cfd-timeout-min": 10.0, "wait-cfd-poll-seconds": 5},
            {"case": "WT", "site": "样例站", "stability": 1,
             "wait-cfd-timeout-min": 30.0, "wait-cfd-poll-seconds": 15},
            {"case": None, "site": None, "stability": 1,
             "wait-cfd-timeout-min": 20.0, "wait-cfd-poll-seconds": None},
            {"case": None, "site": None, "stability": 2,
             "wait-cfd-timeout-min": None, "wait-cfd-poll-seconds": None},
        ]
        specs = eb._synthesis_wait_specs(rows, default_site="兜底站")
        self.assertEqual(len(specs), 2, specs)
        by_token = {spec["case_token"]: spec for spec in specs}
        self.assertEqual(by_token["WT"]["timeout_seconds"], 30 * 60.0)
        self.assertEqual(by_token["WT"]["poll_seconds"], 15.0)
        self.assertEqual(by_token["兜底站"]["timeout_seconds"], 20 * 60.0)
        self.assertIsNone(by_token["兜底站"]["poll_seconds"])


class TestWaitColumnValidation(unittest.TestCase):
    def _validate(self, sheets):
        path = _write_book(sheets)
        tables, _, base_dirs = eb.parse_workbook(path)
        return eb.validate_tables(tables, base_dirs, query_rows=None, db=None)

    def _synthesis_row(self, **kw):
        values = {"case": "WT", "clone-from": "综合5"}
        values.update(kw)
        return _row("synthesis", **values)

    def test_negative_timeout_and_zero_poll_are_errors(self):
        errors, _ = self._validate({
            "site": [SAMPLE_SITE],
            "synthesis": [self._synthesis_row(wait_cfd_timeout_min=-1,
                                              wait_cfd_poll_seconds=0)],
        })
        self.assertTrue([e for e in errors if "wait-cfd-timeout-min" in e
                         and "不能为负" in e], errors)
        self.assertTrue([e for e in errors if "wait-cfd-poll-seconds" in e
                         and "必须 ≥1" in e], errors)

    def test_wait_without_any_case_token_is_static_error(self):
        errors, _ = self._validate({
            "site": [SAMPLE_SITE, SAMPLE_SITE_B],
            "synthesis": [self._synthesis_row(site=None, case=None,
                                              wait_cfd_timeout_min=30)],
        })
        self.assertTrue([e for e in errors if "目标 Case 无法确定" in e], errors)

    def test_export_wait_value_ranges(self):
        row = _row("export-result", case=CASE_ID, synthesis=2,
                   output_dir="out",
                   **{"wait-synthesis-timeout-min": -0.5,
                      "wait-synthesis-poll-seconds": 0})
        errors, _ = self._validate({"site": [SAMPLE_SITE],
                                    "export-result": [row]})
        self.assertTrue([e for e in errors if "wait-synthesis-timeout-min" in e
                         and "不能为负" in e], errors)
        self.assertTrue([e for e in errors if "wait-synthesis-poll-seconds" in e
                         and "必须 ≥1" in e], errors)


if __name__ == "__main__":
    unittest.main()
