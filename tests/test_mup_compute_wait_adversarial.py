# encoding: utf-8
"""对抗性审计：DB 状态面计算等待（`mup_compute_wait`）+ 状态栏文案
（`wt_gate_state.format_wait_hint`）。

2026-11-22 对抗性审计交付。全程零真实库、零真实 sleep、零网络、零真实
MUP/Vault：等待器的 query/clock/sleep 全部注入替身；`wt_gate_state` 只调纯
函数 `format_wait_hint`；Launcher 契约只读源码锚点，不 import GUI。

攻击面（与审计任务逐条对应）：
  1. CFD：`CFDOutputs` 0/2 行、`ExecutionStatus` 0/1/2、`ErrorCode`
     空/`1000#Cancelled`/其它错误、结果族 <9 与 >=9、按 Stability 过滤、
     Case 无 CFD、坏对象、超时与 `--once`；
  2. 综合：`WROutputs` 0/2 行、status=2 + Cancelled（实库形态）、期望综合号
     尚未建卡（pending 而非 error）、多号聚合、`--allow-gaps`、错误列优先；
  3. 聚合优先级：cancelled > failed > error > waiting > completed_with_gaps >
     completed；终态坏结果必须**立即**返回，不空等；
  4. `wt_gate_state.format_wait_hint`：CFD 百分比/状态、综合 states 计数、
     缺字段不编数字、旧快照回退、**DB 面词表**（回归）；
  5. 与 WT_Launcher 的调用契约（只读）：库面开关、超时、取消、心跳、
     进度快照字段（回归）。
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_compute_wait as cw  # noqa: E402
import wt_gate_state as gs  # noqa: E402

CASE_ID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
CFD_ID = "11111111-2222-3333-4444-555555555555"
SYN_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
LAUNCHER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "WT_Launcher.py")


# ---------------------------------------------------------------------------
# 测试替身：假库（按 SQL 形状路由）/ 假时钟
# ---------------------------------------------------------------------------
class FakeDB(object):
    """只读假库：行格式与 `mup_weather_import._query_rows` 一致（list[list[str]]）。"""

    def __init__(self, case_rows=None, cfd_rows=None, synthesis_rows=None):
        self.case_rows = [[CASE_ID]] if case_rows is None else case_rows
        self.cfd_rows = [] if cfd_rows is None else cfd_rows
        self.synthesis_rows = [] if synthesis_rows is None else synthesis_rows
        self.sqls = []

    def query(self, db, sql):
        self.sqls.append(sql)
        if "dbo.Sites" in sql or "FROM dbo.Cases WHERE Id=" in sql:
            rows = self.case_rows
        elif "JOIN dbo.CFD cfd" in sql:
            rows = self.cfd_rows
        elif "FROM dbo.WRAAnalysis a" in sql:
            rows = self.synthesis_rows
        else:
            raise AssertionError("未预期的 SQL：{}".format(sql))
        return rows() if callable(rows) else list(rows)


class FakeClock(object):
    def __init__(self, start=0.0):
        self.now = float(start)
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _cfd_row(direction="0", stability="0", outputs="1", status="2", error="",
             families=None, cid=CFD_ID):
    if families is None:
        families = str(cw.FAMILY_COUNT)
    return [cid, direction, stability, outputs, status, error, families]


def _syn_row(exec_status="2", error="", outputs="1", wid=SYN_ID, name="综合1",
             number="1"):
    return [wid, name, number, outputs, exec_status, error]


def _waiter(db, clock=None):
    clock = clock or FakeClock()
    return cw.ComputeWaiter(query=db.query, clock=clock, sleep=clock.sleep), clock


# ---------------------------------------------------------------------------
# 1. CFD 分类与边界
# ---------------------------------------------------------------------------
class TestCfdClassificationBoundaries(unittest.TestCase):
    def test_outputs_row_count_invariant(self):
        """`CFDOutputs` 恰 1 行是创建期不变量：0 行 / 多行都是坏对象。"""
        self.assertEqual(cw.classify_cfd("0", "0", "", "0"), "bad_outputs")
        self.assertEqual(cw.classify_cfd("2", "2", "", "9"), "bad_outputs")
        self.assertEqual(cw.classify_cfd("3", "1", "", "9"), "bad_outputs")
        self.assertEqual(cw.classify_cfd("1", "2", "", "9"), "done")

    def test_execution_status_0_1_2(self):
        self.assertEqual(cw.classify_cfd("1", "0", "", "0"), "pending")
        self.assertEqual(cw.classify_cfd("1", "1", "", "0"), "running")
        self.assertEqual(cw.classify_cfd("1", "2", "", "9"), "done")

    def test_execution_status_out_of_enum_is_unknown_not_done(self):
        """枚举外的状态值不能当成算完（也不能当成失败）：继续等，超时定论。"""
        for status in ("-1", "3", "99"):
            with self.subTest(status=status):
                self.assertEqual(cw.classify_cfd("1", status, "", "9"), "unknown")

    def test_family_count_boundary_9(self):
        """金样 9 族齐套：<9 = gaps（继续等），>=9 = done。"""
        self.assertEqual(cw.classify_cfd("1", "2", "", "8"), "gaps")
        self.assertEqual(cw.classify_cfd("1", "2", "", "0"), "gaps")
        self.assertEqual(cw.classify_cfd("1", "2", "", "9"), "done")
        self.assertEqual(cw.classify_cfd("1", "2", "", "12"), "done")
        self.assertEqual(cw.FAMILY_COUNT, 9)

    def test_running_with_nine_families_is_not_done(self):
        """状态未落 2 就不能判 done（登记可能早于状态回写）。"""
        self.assertEqual(cw.classify_cfd("1", "1", "", "9"), "running")
        self.assertEqual(cw.classify_cfd("1", "0", "", "9"), "pending")

    def test_error_column_wins_over_status_column(self):
        """实库形态：取消 = status=2 + ErrorCode='1000#Cancelled'。
        只看 ExecutionStatus 会把「被取消」误判成「算完」。"""
        self.assertEqual(cw.classify_cfd("1", "2", "1000#Cancelled", "9"), "cancelled")
        self.assertEqual(cw.classify_cfd("1", "2", "SolverBoom", "9"), "failed")
        self.assertEqual(cw.classify_synthesis("1", "2", "1000#Cancelled"), "cancelled")
        self.assertEqual(cw.classify_synthesis("1", "2", "OOM"), "failed")

    def test_cancel_marker_variants(self):
        """取消标记的大小写/空白/单 l 写法都要认出来。"""
        for text in ("1000#Cancelled", "1000#CANCELLED", " 1000#Cancelled ",
                     "1000#Canceled", "job cancelled by scheduler"):
            with self.subTest(text=text):
                self.assertEqual(cw.classify_cfd("1", "2", text, "9"), "cancelled")

    def test_corrupt_object_with_error_never_reports_done(self):
        """坏对象（Outputs 多行）即便同时带 ErrorCode，也绝不能落到 done/waiting：
        无论归因成 cancelled 还是 failed，聚合都必须是终态失败。"""
        for error in ("", "1000#Cancelled", "SolverBoom"):
            with self.subTest(error=error):
                db = FakeDB(cfd_rows=[_cfd_row(outputs="2", error=error)])
                waiter, clock = _waiter(db)
                frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
                self.assertNotIn(frame["targets"][0]["state"], ("done", "gaps"))
                self.assertIn(frame["status"], ("failed", "cancelled"))
                self.assertFalse(frame["ok"])
                self.assertEqual(clock.sleeps, [], "终态坏结果必须立即返回，不空等")

    def test_bad_object_fails_closed_without_sleeping(self):
        for outputs in ("0", "2"):
            with self.subTest(outputs=outputs):
                db = FakeDB(cfd_rows=[_cfd_row(outputs=outputs)])
                waiter, clock = _waiter(db)
                frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
                self.assertEqual(frame["status"], "failed")
                self.assertEqual(frame["targets"][0]["state"], "bad_outputs")
                self.assertEqual(clock.sleeps, [])
                self.assertEqual(frame["counts"]["bad_outputs"], 1)


class TestCfdTargetScope(unittest.TestCase):
    def test_case_without_cfd_is_input_error(self):
        db = FakeDB(cfd_rows=[])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
        self.assertEqual(frame["status"], "error")
        self.assertIn("没有 CFD 对象", frame["reason"])
        self.assertIn("副本库", frame["reason"])
        self.assertEqual(clock.sleeps, [])

    def test_stability_filter_reaches_the_sql(self):
        """按 Stability 过滤必须进 WHERE（与综合写者选 CFD 链接口径一致）。"""
        db = FakeDB(cfd_rows=[_cfd_row(stability="2")])
        waiter, _clock = _waiter(db)
        waiter.wait("DB", cw.KIND_CFD, CASE_ID, stability=2, once=True)
        sql = db.sqls[-1]
        self.assertIn("cfd.Stability=2", sql)
        self.assertIn("co.Discriminator=N'DASCFDObject'", sql)
        self.assertIn("co.Parent_Id=N'{}'".format(CASE_ID), sql)

    def test_stability_filter_is_optional_and_means_all(self):
        db = FakeDB(cfd_rows=[_cfd_row()])
        waiter, _clock = _waiter(db)
        waiter.wait("DB", cw.KIND_CFD, CASE_ID, once=True)
        self.assertNotIn("Stability=", db.sqls[-1])

    def test_cfd_id_filter_uses_computation_object_id(self):
        db = FakeDB(cfd_rows=[_cfd_row()])
        waiter, _clock = _waiter(db)
        waiter.wait("DB", cw.KIND_CFD, CASE_ID, cfd_ids=[CFD_ID], once=True)
        self.assertIn("co.Id IN (N'{}')".format(CFD_ID), db.sqls[-1])

    def test_sql_uses_real_foreign_keys(self):
        """CFDOutputs.CFD_Id → CFD.Id；CFDResultFiles.CFDId → CFD.Id（拼错会静默 0 行）。"""
        db = FakeDB(cfd_rows=[_cfd_row()])
        waiter, _clock = _waiter(db)
        waiter.wait("DB", cw.KIND_CFD, CASE_ID, once=True)
        sql = db.sqls[-1]
        self.assertIn("FROM dbo.CFDOutputs o WHERE o.CFD_Id=cfd.Id", sql)
        self.assertIn("FROM dbo.CFDResultFiles crf", sql)
        self.assertIn("WHERE crf.CFDId=cfd.Id", sql)
        self.assertIn("COUNT(DISTINCT f.Discriminator)", sql)


# ---------------------------------------------------------------------------
# 2. 综合（DB 状态面）边界
# ---------------------------------------------------------------------------
class TestSynthesisBoundaries(unittest.TestCase):
    def test_outputs_row_count_invariant(self):
        self.assertEqual(cw.classify_synthesis("0", "2", ""), "bad_outputs")
        self.assertEqual(cw.classify_synthesis("2", "2", ""), "bad_outputs")
        self.assertEqual(cw.classify_synthesis("1", "2", ""), "done")

    def test_cancelled_with_status_two(self):
        """实库形态（DEMO 综合1）：status=2 + ErrorCode='1000#Cancelled'。"""
        db = FakeDB(synthesis_rows=[_syn_row(exec_status="2",
                                             error="1000#Cancelled")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID, synthesis="1")
        self.assertEqual(frame["status"], "cancelled")
        self.assertFalse(frame["ok"])
        self.assertIn("被取消", frame["reason"])
        self.assertEqual(clock.sleeps, [])

    def test_zero_outputs_row_is_terminal_failure_not_waiting(self):
        db = FakeDB(synthesis_rows=[_syn_row(outputs="0", exec_status="2")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID, synthesis="1")
        self.assertEqual(frame["status"], "failed")
        self.assertEqual(frame["targets"][0]["state"], "bad_outputs")
        self.assertEqual(clock.sleeps, [])

    def test_missing_card_is_pending_not_error(self):
        """发送进程退出与建卡落库有秒级先后：未建卡 = 继续等，不是 error。"""
        db = FakeDB(synthesis_rows=[_syn_row(wid="w" * 36, number="2")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis_numbers=[2, 3], once=True)
        self.assertEqual(frame["status"], "waiting")
        self.assertFalse(frame["ok"])
        missing = [t for t in frame["targets"] if t["synthesisNumber"] == 3]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["state"], "pending")
        self.assertEqual(missing[0]["outputsRows"], 0)
        self.assertEqual(clock.sleeps, [])

    def test_missing_card_only_number_is_pending(self):
        """全部号都还没建卡时，也必须是 pending（不能是 error，也不能是 completed）。"""
        db = FakeDB(synthesis_rows=[])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis_numbers=[7, 8], once=True)
        self.assertEqual(frame["status"], "waiting")
        self.assertEqual(frame["counts"]["pending"], 2)
        self.assertEqual(frame["counts"]["total"], 2)

    def test_single_number_selector_missing_card_is_input_error(self):
        """与「一组号」路径的差异：单号选择器选不中 → error（已记录的行为不一致）。"""
        db = FakeDB(synthesis_rows=[])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID, synthesis="3",
                            once=True)
        self.assertEqual(frame["status"], "error")
        self.assertIn("找不到综合对象", frame["reason"])

    def test_multi_number_aggregation(self):
        rows = [_syn_row(wid="w" * 36, number="2"),
                _syn_row(wid="x" * 36, number="3")]
        db = FakeDB(synthesis_rows=rows)
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis_numbers=[2, 3], once=True)
        self.assertEqual(frame["status"], "completed")
        self.assertTrue(frame["ok"])
        self.assertEqual(frame["counts"]["total"], 2)
        self.assertIn("a.SynthesisNumber IN (2,3)", db.sqls[-1])

    def test_multi_number_partial_is_waiting(self):
        rows = [_syn_row(wid="w" * 36, number="2", exec_status="1"),
                _syn_row(wid="x" * 36, number="3")]
        db = FakeDB(synthesis_rows=rows)
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis_numbers=[2, 3], once=True)
        self.assertEqual(frame["status"], "waiting")
        self.assertEqual(frame["counts"]["done"], 1)
        self.assertEqual(frame["counts"]["running"], 1)

    def test_allow_gaps_only_applies_to_cfd(self):
        """综合没有族数判据，classify_synthesis 不产生 gaps；--allow-gaps 对综合是空操作。"""
        rows = [_syn_row(wid="w" * 36, number="2")]
        db = FakeDB(synthesis_rows=rows)
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_SYNTHESIS, CASE_ID,
                            synthesis_numbers=[2], allow_gaps=True, once=True)
        self.assertEqual(frame["status"], "completed")
        self.assertEqual(frame["counts"].get("gaps", 0), 0)

    def test_allow_gaps_on_cfd(self):
        db = FakeDB(cfd_rows=[_cfd_row(families="3"), _cfd_row(direction="90")])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID, allow_gaps=True)
        self.assertEqual(frame["status"], "completed_with_gaps")
        self.assertTrue(frame["ok"])
        self.assertEqual([t["state"] for t in frame["problems"]], ["gaps"])

    def test_gaps_without_allow_gaps_waits_until_timeout(self):
        db = FakeDB(cfd_rows=[_cfd_row(families="3")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID,
                            timeout_seconds=60, poll_seconds=60)
        self.assertEqual(frame["status"], "timeout")
        self.assertEqual(frame["targets"][0]["state"], "gaps")
        self.assertEqual(clock.sleeps, [60.0])


# ---------------------------------------------------------------------------
# 3. 聚合优先级与「终态立即返回」
# ---------------------------------------------------------------------------
class TestAggregationPriority(unittest.TestCase):
    def test_documented_precedence(self):
        """cancelled > failed > error > waiting > completed_with_gaps > completed。"""
        self.assertEqual(cw._aggregate(["cancelled", "failed", "done"], False)[0],
                         "cancelled")
        self.assertEqual(cw._aggregate(["failed", "done"], False)[0], "failed")
        self.assertEqual(cw._aggregate(["bad_outputs", "done"], False)[0], "failed")
        self.assertEqual(cw._aggregate(["done", "done"], False)[0], "completed")
        self.assertEqual(cw._aggregate(["done", "gaps"], False)[0], "waiting")
        self.assertEqual(cw._aggregate(["done", "gaps"], True)[0],
                         "completed_with_gaps")
        self.assertEqual(cw._aggregate(["running", "pending"], False)[0], "waiting")

    def test_terminal_bad_result_returns_immediately(self):
        """终态坏结果必须立即返回，不空等到超时。"""
        for error in ("1000#Cancelled", "SolverBoom"):
            with self.subTest(error=error):
                db = FakeDB(cfd_rows=[_cfd_row(status="1", error=error)])
                waiter, clock = _waiter(db)
                frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID,
                                    timeout_seconds=3600, poll_seconds=30)
                self.assertIn(frame["status"], ("failed", "cancelled"))
                self.assertEqual(clock.sleeps, [])
                self.assertEqual(frame["pollCount"], 0)

    def test_one_bad_object_among_done_objects_fails_the_batch(self):
        db = FakeDB(cfd_rows=[_cfd_row(direction="0"),
                              _cfd_row(direction="90", error="SolverBoom"),
                              _cfd_row(direction="180")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
        self.assertEqual(frame["status"], "failed")
        self.assertEqual(frame["counts"]["done"], 2)
        self.assertEqual(clock.sleeps, [])

    def test_counts_expose_per_state_evidence(self):
        db = FakeDB(cfd_rows=[_cfd_row(direction="0"),
                              _cfd_row(direction="90", status="1"),
                              _cfd_row(direction="180", error="SolverBoom")])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
        counts = frame["counts"]
        self.assertEqual(counts["total"], 3)
        self.assertEqual(counts["done"], 1)
        self.assertEqual(counts["running"], 1)
        self.assertEqual(counts["failed"], 1)


# ---------------------------------------------------------------------------
# 4. 超时与 --once
# ---------------------------------------------------------------------------
class TestTimeoutAndOnce(unittest.TestCase):
    def test_timeout_reports_every_pending_target(self):
        db = FakeDB(cfd_rows=[_cfd_row(direction="0", status="1", families="0"),
                              _cfd_row(direction="90", status="0", families="0")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID,
                            timeout_seconds=30, poll_seconds=10)
        self.assertEqual(frame["status"], "timeout")
        self.assertFalse(frame["ok"])
        self.assertIn("等待超时", frame["reason"])
        self.assertEqual(sorted(t["state"] for t in frame["problems"]),
                         ["pending", "running"])

    def test_timeout_is_a_hard_cap_not_amplified_by_poll_interval(self):
        """回归：--timeout-min 是硬上限，不能被 --poll-seconds 放大。
        修复前（timeout=10s / poll=30s）实际等待 30s。"""
        db = FakeDB(cfd_rows=[_cfd_row(status="1", families="0")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID,
                            timeout_seconds=10, poll_seconds=30)
        self.assertEqual(frame["status"], "timeout")
        self.assertLessEqual(frame["elapsedSeconds"], 10.0)
        self.assertEqual(clock.sleeps, [10.0])

    def test_zero_timeout_times_out_after_first_poll(self):
        db = FakeDB(cfd_rows=[_cfd_row(status="1", families="0")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID, timeout_seconds=0)
        self.assertEqual(frame["status"], "timeout")
        self.assertEqual(clock.sleeps, [])

    def test_once_does_not_sleep_and_does_not_report_timeout(self):
        db = FakeDB(cfd_rows=[_cfd_row(status="1", families="0")])
        waiter, clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID, once=True,
                            timeout_seconds=0)
        self.assertEqual(frame["status"], "waiting")
        self.assertFalse(frame["ok"])
        self.assertEqual(clock.sleeps, [])

    def test_read_failure_is_error_not_waiting(self):
        def _boom(db, sql):
            raise RuntimeError("网络中断")

        waiter = cw.ComputeWaiter(query=_boom, clock=FakeClock(),
                                  sleep=lambda s: None)
        frame = waiter.wait("DB", cw.KIND_CFD, CASE_ID)
        self.assertEqual(frame["status"], "error")
        self.assertIn("读库失败", frame["reason"])

    def test_input_error_reason_is_preserved(self):
        db = FakeDB(case_rows=[])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, "不存在的站", once=True)
        self.assertEqual(frame["status"], "error")
        self.assertIn("站点不存在", frame["reason"])
        self.assertNotIn("等待中", frame["reason"])

    def test_site_name_with_multiple_cases_is_input_error(self):
        db = FakeDB(case_rows=[["a-guid"], ["b-guid"]])
        waiter, _clock = _waiter(db)
        frame = waiter.wait("DB", cw.KIND_CFD, "DEMO", once=True)
        self.assertEqual(frame["status"], "error")
        self.assertIn("无法唯一确定", frame["reason"])

    def test_on_event_fires_on_signature_change_only(self):
        db = FakeDB(cfd_rows=[_cfd_row(status="1", families="0")])
        waiter, _clock = _waiter(db)
        events = []
        waiter.wait("DB", cw.KIND_CFD, CASE_ID, timeout_seconds=60,
                    poll_seconds=10,
                    on_event=lambda frame: events.append(frame["status"]))
        self.assertTrue(events)
        self.assertEqual(set(events), {"waiting"})


# ---------------------------------------------------------------------------
# 5. wt_gate_state.format_wait_hint
# ---------------------------------------------------------------------------
class TestFormatWaitHint(unittest.TestCase):
    def test_cfd_percent_and_state(self):
        hint = gs.format_wait_hint(12, {
            "stage": "cfd", "target": {"cfdId": 7},
            "progress": {"state": "computing", "percent": 42,
                         "timePassed": "12mn 03sec"}})
        self.assertIn("CFD 计算中", hint)
        self.assertIn("cfdId=7", hint)
        self.assertIn("42%", hint)
        self.assertIn("12mn 03sec", hint)

    def test_cfd_without_percent_invents_nothing(self):
        hint = gs.format_wait_hint(5, {
            "stage": "cfd", "target": {"cfdId": 3}, "progress": {}})
        self.assertIn("cfdId=3", hint)
        self.assertNotIn("%", hint)

    def test_comprehensive_states_count(self):
        hint = gs.format_wait_hint(9, {
            "stage": "comprehensive", "target": {"expectedNs": [2, 3, 4]},
            "progress": {"casesDone": 1, "casesTotal": 3, "phase": "running",
                         "states": {"2": "completed", "3": "computing",
                                    "4": "setting"}}})
        self.assertIn("计算完成 1", hint)
        self.assertIn("计算中 1", hint)
        self.assertIn("设置中 1", hint)
        self.assertNotIn("完成 1/3 号", hint)
        self.assertNotIn("%", hint)

    def test_comprehensive_legacy_snapshot_fallback(self):
        """旧快照没有 states：退回号级完成数（不编百分比）。"""
        hint = gs.format_wait_hint(30, {
            "stage": "comprehensive", "target": {"expectedNs": [2, 3]},
            "progress": {"casesDone": 1, "casesTotal": 2, "phase": "running"}})
        self.assertIn("完成 1/2 号", hint)
        self.assertNotIn("%", hint)
        idle = gs.format_wait_hint(3, {
            "stage": "comprehensive", "target": {"expectedNs": [2]},
            "progress": {"casesDone": 0, "casesTotal": 1,
                         "phase": "not_started"}})
        self.assertIn("尚未起算", idle)

    def test_missing_snapshot_is_bare_hint(self):
        self.assertEqual(gs.format_wait_hint(3, None),
                         "⏳ 完成门等待中，已等待 3 分钟")

    # -- 回归：DB 面（库面完成门）词表必须也能读 --------------------------
    def test_db_face_comprehensive_states_are_not_reported_as_unknown(self):
        """回归：库面完成门把 DB 逐对象状态原样塞进 progress.states
        （done/running/pending/...）。修复前这些词一个都不认，
        状态栏恒显示「综合：状态未知」。"""
        hint = gs.format_wait_hint(5, {
            "stage": "comprehensive", "target": {"casePrefix": CASE_ID},
            "progress": {"states": {"2": "done", "3": "running",
                                    "4": "pending"}}})
        self.assertNotIn("状态未知", hint)
        self.assertIn("计算完成 1", hint)
        self.assertIn("计算中 1", hint)
        self.assertIn("设置中 1", hint)
        self.assertNotIn("%", hint)

    def test_db_face_cfd_states_are_summarised(self):
        """回归：库面 CFD 只给逐对象 states（无单值 state、无 percent）。
        修复前恒显示「CFD 计算中」，连失败/取消都看不出来。"""
        hint = gs.format_wait_hint(5, {
            "stage": "cfd", "target": {"casePrefix": CASE_ID},
            "progress": {"states": {"a": "done", "b": "running"}}})
        self.assertIn("CFD 计算中", hint)
        self.assertIn("完成 1/2", hint)
        self.assertNotIn("%", hint)

        failed = gs.format_wait_hint(5, {
            "stage": "cfd", "target": {"casePrefix": CASE_ID},
            "progress": {"states": {"a": "failed"}}})
        self.assertIn("CFD 计算失败", failed)

        cancelled = gs.format_wait_hint(5, {
            "stage": "cfd", "target": {"casePrefix": CASE_ID},
            "progress": {"states": {"a": "cancelled"}}})
        self.assertIn("CFD 已取消", cancelled)

    def test_db_face_all_done_is_reported_as_completed(self):
        hint = gs.format_wait_hint(5, {
            "stage": "cfd", "target": {"casePrefix": CASE_ID},
            "progress": {"states": {"a": "done", "b": "done"}}})
        self.assertIn("CFD 计算完成", hint)
        self.assertIn("完成 2/2", hint)

    def test_unknown_vocabulary_is_reported_as_unknown_not_as_progress(self):
        """认不出的词只能进「状态未知」，不能被当成完成/计算中。"""
        hint = gs.format_wait_hint(5, {
            "stage": "comprehensive", "target": {},
            "progress": {"states": {"2": "???"}}})
        self.assertIn("状态未知 1", hint)
        self.assertNotIn("计算完成", hint)
        self.assertNotIn("计算中", hint)


# ---------------------------------------------------------------------------
# 6. 与 WT_Launcher 的调用契约（只读源码锚点）
# ---------------------------------------------------------------------------
def _launcher_source():
    with open(LAUNCHER, "r", encoding="utf-8") as handle:
        return handle.read()


def _launcher_function(name):
    """截取 WT_Launcher 里某个方法体的源码文本（只读）。"""
    source = _launcher_source()
    match = re.search(r"\n    def {}\(.*?\n(?=    def |\nclass )".format(
        re.escape(name)), source, re.S)
    if not match:
        raise AssertionError("WT_Launcher.py 里找不到方法 {}".format(name))
    return match.group(0)


class TestLauncherContract(unittest.TestCase):
    def test_db_face_progress_snapshot_shape_is_understood_by_the_hint(self):
        """契约锚点：库面完成门的进度快照形状（progress.states = 逐对象 DB 状态）
        必须能被 wt_gate_state.format_wait_hint 消费——
        这是 D1 缺陷的根因（词表不匹配）。"""
        body = _launcher_function("_simple_gate_wait_section_db")
        self.assertIn('"states"', body)
        self.assertIn('t.get("state")', body)

    def test_db_face_is_opt_in_and_has_its_own_timeout(self):
        """库面完成门是开关控制的旁路：默认关（simple_gate_db_var=False），
        走 Vault 文件面；开启后走库面且有独立超时。"""
        source = _launcher_source()
        self.assertIn("_simple_gate_db_face_enabled", source)
        self.assertIn("_GATE_CFD_TIMEOUT_SECONDS = 3600.0", source)
        self.assertIn("_GATE_COMPREHENSIVE_TIMEOUT_SECONDS = 3600.0", source)
        self.assertIn("wait_mod.KIND_CFD", source)
        self.assertIn("wait_mod.KIND_SYNTHESIS", source)

    def test_db_face_wait_is_cancellable_and_heartbeat_driven(self):
        """取消/心跳契约：库面等待复用 _simple_gate_sleep（可被「停止排队」打断，
        并每 30s 回写一次等待提示）。"""
        body = _launcher_function("_simple_gate_wait_section_db")
        self.assertIn("sleep=self._simple_gate_sleep", body)
        sleep_body = _launcher_function("_simple_gate_sleep")
        self.assertIn("_SimpleGateCancelled", sleep_body)
        self.assertIn("_simple_gate_wait_hint", sleep_body)


if __name__ == "__main__":
    unittest.main()

