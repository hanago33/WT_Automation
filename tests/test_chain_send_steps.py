# encoding: utf-8
"""链内全自动：run_chain 的发送步（send-cfd / send-synthesis）契约测试。

背景（2026-11-27 内网全链）：14 步全链只建 CFD 对象、从不发送，第 11 步「综合分析」
被写者的「CFD 没有结果」闸拦死（exit 7）。用户裁定「链内全自动」后，run_chain 在
建完 CFD 后（进入 synthesis 之前）与建完综合后（export-result 之前）各发一批到集群，
复用内网已验收的 MupSendHost.exe 通路（mup_send_host.run_send_batch）。

这里钉住的契约：
  · 发送步是**合成步**（step["synthetic"]=True），带自己的 sheet 名，插在对应
    真实步骤之前；发送失败即停链，后续步骤不执行；
  · 一次发送 = 一个宿主进程 + 全部对象（subjects 原样传，batch env 由
    run_send_batch 负责），mode/login/timeout/poll 原样转发；
  · 已有结果的对象由 run_send_batch 跳过（红线 10d），这里只验证主体清单来自
    本链真正建出的对象（cfd 写者 plan 的 computation_ids / 综合 plan 的
    computation_object_id）；
  · 只要派发过作业，链失败时**不得**自动回滚（撤库对象会让作业失去归属）；
  · dry-run 一律不发（试运行只读）；
  · 发送进度经 on_compute 回调投影（状态卡与 [COMPUTE] 日志同一份 payload）；
  · 发送完成后按 DB 面复核一次（wait_runner once=True），复核失败按发送失败处理。

全程 mock：接口调用/发送/复核/读库全部注入替身，不连库、不起子进程。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402

HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}
SAMPLE_SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]
SITE_NAME = "样例站"
CASE_ID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
CFD_1 = "11111111-2222-3333-4444-555555555555"
CFD_2 = "22222222-3333-4444-5555-666666666666"
CFD_ATLAS = "33333333-4444-5555-6666-777777777777"
WRA_COMP = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
WRA_ANALYSIS = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"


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


def _cfd_row(directions="10", site=SITE_NAME):
    row = dict(zip(HEADERS["cfd"], [site] + [None] * (len(HEADERS["cfd"]) - 1)))
    row["directions"] = directions
    return list(row.values())


def _synthesis_row(**kw):
    values = {"case": "WT", "clone-from": "综合5"}
    values.update(kw)
    return _row("synthesis", **values)


def _iface_runner(calls, *, fail_sheets=(), plans=None):
    """假接口：成功（或对 fail_sheets 返回失败），并落一份 rollback.sql。

    plans 的值可以是单个 plan dict，也可以是按调用顺序消费的 list（多综合步用）。
    """
    plans = plans or {}
    plan_cursor = {}

    def _run(script, command, work_dir):
        sheet = next((name for name, base in eb.INTERFACE_SCRIPTS.items()
                      if base == os.path.basename(script)), "")
        calls.append(("iface", sheet))
        if sheet in fail_sheets:
            return {"exit_code": 3, "ok": False, "message": "接口内部失败（桩）",
                    "code": "verify", "issues": [], "data": {}}
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "rollback.sql").write_text(
            "SET NOCOUNT ON;\n-- rollback of {}\nDELETE x;\n".format(sheet),
            encoding="utf-8")
        data = {}
        plan = plans.get(sheet)
        if isinstance(plan, list):
            index = plan_cursor.get(sheet, 0)
            plan = plan[index] if index < len(plan) else None
            plan_cursor[sheet] = index + 1
        if plan is not None:
            data["plan"] = plan
        return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                "code": "ok", "issues": [], "data": data}
    return _run


def _send_ok(capture, *, sent=None, on_event=None):
    sent = list(sent or [])

    def _runner(**kwargs):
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
    return _runner


CFD_PLAN = {"case_id": CASE_ID, "computation_ids": [CFD_1, CFD_2],
            "atlas_computation_ids": [CFD_ATLAS]}
WRA_PLAN = {"case_id": CASE_ID, "computation_object_id": WRA_COMP,
            "analysis_id": WRA_ANALYSIS, "synthesis_number": 3}


def _verify_ok(**kwargs):
    """发送后的 DB 面复核替身：默认全部落库（个别用例自己注入失败版）。"""
    return {"ok": True, "status": "completed", "reason": "全部完成",
            "counts": {"done": len(kwargs.get("cfd_ids") or []) or 1}}


def _targets(states):
    """DB 复核 frame 的 targets（id,state）；ok 仅在全部 done。"""
    targets = [{"id": sid, "label": sid, "state": state, "errorCode": ""}
               for sid, state in states]
    ok = all(state == "done" for _, state in states)
    return {"ok": ok, "status": "completed" if ok else "failed",
            "reason": "全部完成" if ok else "有失败对象", "targets": targets}


def _wait_sequence(frames):
    seq = list(frames)
    state = {"n": 0}

    def _wait(**kwargs):
        index = min(state["n"], len(seq) - 1)
        state["n"] += 1
        return seq[index]
    return _wait


def _run(sheets, *, send_cfd=False, send_synthesis=False, send_runner=None,
         wait_runner=None, apply=True, on_step=None, on_compute=None,
         on_step_start=None, runner=None, plans=None, fail_sheets=(),
         skip_mapping_wait=False, query_rows=None, out_dir=None,
         send_priority=None, send_retry_max=1, send_retry_backoff_seconds=0.0):
    calls = []
    path = _write_book(sheets)
    report = eb.run_chain(
        path, "MUPLocalDb_x_verify", apply=apply,
        out_dir=out_dir or Path(tempfile.mkdtemp()),
        query_rows=query_rows or _fake_rows(1),
        runner=runner or _iface_runner(calls, fail_sheets=fail_sheets, plans=plans),
        sql_runner=_ok_sql, send_cfd=send_cfd, send_synthesis=send_synthesis,
        skip_mapping_wait=skip_mapping_wait,
        send_runner=send_runner, send_login="tester",
        send_timeout_min=5, send_poll_seconds=1,
        send_priority=send_priority,
        send_retry_max=send_retry_max,
        send_retry_backoff_seconds=send_retry_backoff_seconds,
        wait_runner=wait_runner or _verify_ok,
        on_step=on_step, on_compute=on_compute, on_step_start=on_step_start)
    return report, calls


def _synthetic(report, sheet):
    return [step for step in report["steps"]
            if step.get("sheet") == sheet and step.get("synthetic")]


class TestSendCfdStep(unittest.TestCase):
    def test_fires_once_between_cfd_and_synthesis(self):
        sent_calls = []
        report, calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN},
            send_runner=_send_ok(sent_calls, sent=[CFD_1, CFD_2]))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(sent_calls), 1, sent_calls)
        call = sent_calls[0]
        self.assertEqual(call["kind"], "cfd")
        self.assertEqual(call["subjects"], [CFD_1, CFD_2],
                         "只发 DASCFDObject 的计算 id（Atlas 是 DASAtlasObject，"
                         "宿主预检解析不了，混进去会整批 fail-closed）")
        self.assertEqual(call["case"], CASE_ID)
        self.assertEqual(call["mode"], "apply")
        self.assertEqual(call["login"], "tester")
        self.assertEqual(call["timeout_min"], 5)
        self.assertEqual(call["poll_seconds"], 1)
        # 步序：cfd → send-cfd → synthesis（synthesis 本工作簿没有行 → skipped）
        sheets = [step["sheet"] for step in report["steps"]]
        self.assertEqual(sheets.index("send-cfd"), sheets.index("synthesis") - 1)
        step = _synthetic(report, "send-cfd")[0]
        self.assertEqual(step["status"], "ok")
        self.assertEqual(step["rows"], 2)
        self.assertTrue(step["synthetic"])
        self.assertFalse(_synthetic(report, "send-synthesis"))
        # 报告面事实：已派发 + 对象 id（Atlas 单独记，不混进发送清单）
        self.assertTrue(report["compute"]["dispatched"])
        self.assertEqual(report["compute"]["cfdIds"], [CFD_1, CFD_2])
        self.assertEqual(report["compute"]["atlasIds"], [CFD_ATLAS])
        self.assertIn("Atlas 计算本次没有发送",
                      "\n".join(report["warnings"]))
        # 综合写者还是要跑（发送不代替写者）
        self.assertIn(("iface", "cfd"), calls)

    def test_selected_priority_reaches_send_runner(self):
        """优先级下拉选择必须透传到宿主 kwargs；未选时不能注入（老测试替身无此参数）。"""
        sent_calls = []
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN}, send_priority="HIGH",
            send_runner=_send_ok(sent_calls, sent=[CFD_1, CFD_2]))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(sent_calls[0]["priority"], "HIGH")

    def test_default_priority_is_not_forced_into_runner(self):
        sent_calls = []
        _run({"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
             send_cfd=True, plans={"cfd": CFD_PLAN},
             send_runner=_send_ok(sent_calls, sent=[CFD_1, CFD_2]))
        self.assertNotIn("priority", sent_calls[0],
                         "未选择时应沿用 mup_send_host 的默认 MEDIUM，而不是替身参数")

    def test_atlas_objects_not_in_send_list(self):
        """Atlas（DASAtlasObject）不进发送清单：否则整批 preflight 失败停链。"""
        sent_calls = []
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN},
            send_runner=_send_ok(sent_calls, sent=[CFD_1, CFD_2]))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertNotIn(CFD_ATLAS, sent_calls[0]["subjects"])
        atlas_warnings = [w for w in report["warnings"] if "Atlas" in w]
        self.assertEqual(len(atlas_warnings), 1, report["warnings"])

    def test_failure_stops_chain_and_reports(self):
        def _failing(**kwargs):
            return {"ok": False, "exitCode": 4, "reason": "add_threw",
                    "sent": [CFD_1, CFD_2], "skipped": [], "events": []}

        report, calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN}, send_runner=_failing)
        self.assertFalse(report["ok"])
        self.assertIn("send-cfd", report["stopped"])
        step = _synthetic(report, "send-cfd")[0]
        self.assertEqual(step["status"], "failed")
        self.assertEqual(report["steps"][-1]["sheet"], "send-cfd",
                         "发送失败必须停链：后面一步都不执行")
        self.assertNotIn(("iface", "synthesis"),
                         [item for item in calls if item[0] == "iface"])
        self.assertTrue(report["compute"]["dispatched"])

    def test_preflight_failure_names_the_object_and_check(self):
        """发送失败的人话必须能定位：哪个对象、哪道预检。"""

        def _failing(**kwargs):
            return {
                "ok": False, "exitCode": 2, "reason": "preflight_failed",
                "sent": [], "skipped": [], "events": [],
                "preflight": {"ok": False, "checks": [
                    {"subject": CFD_2, "ok": False, "checks": [
                        {"name": "cfd_outputs_row", "ok": False, "value": "0",
                         "detail": "CFDOutputs 应恰 1 行"},
                    ]},
                ]},
            }

        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN}, send_runner=_failing)
        step = _synthetic(report, "send-cfd")[0]
        self.assertIn("preflight_failed", step["reason"])
        self.assertIn(CFD_2, step["reason"])
        self.assertIn("cfd_outputs_row", step["reason"])
        self.assertIn("CFDOutputs 应恰 1 行", step["reason"])

    def test_dry_run_never_sends(self):
        sent_calls = []
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, apply=False, plans={"cfd": CFD_PLAN},
            send_runner=_send_ok(sent_calls, sent=[CFD_1]))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(sent_calls, [])
        self.assertFalse(_synthetic(report, "send-cfd"))
        self.assertFalse(report["compute"]["dispatched"])

    def test_no_new_cfd_only_warns(self):
        report, _calls = _run({"project": [_row("project", name="PROJ_P3",
                                                 latitude=39.9, longitude=116.4)],
                               "site": [SAMPLE_SITE]},
                              send_cfd=True, send_synthesis=True)
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertFalse(_synthetic(report, "send-cfd"))
        joined = "\n".join(report["warnings"])
        self.assertIn("本链没有新建 CFD 对象", joined)
        self.assertIn("本链没有新建综合对象", joined)

    def test_on_compute_projects_states(self):
        seen = []
        sent_calls = []
        _run({"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
             send_cfd=True, plans={"cfd": CFD_PLAN},
             send_runner=_send_ok(sent_calls, sent=[CFD_1, CFD_2]),
             on_compute=lambda stage, payload: seen.append((stage, payload)))
        self.assertTrue(seen, "发送进度必须经 on_compute 投影（[COMPUTE] 日志/状态卡同源）")
        self.assertEqual(seen[0][0], "cfd")
        final = seen[-1][1]
        self.assertEqual(final["states"], {CFD_1: "done", CFD_2: "done"})
        self.assertEqual(final["percent"], 100)
        self.assertEqual(final["jobs"], {CFD_1: 900, CFD_2: 901})

    def test_db_verify_runs_once_after_send(self):
        sent_calls = []
        verified = []

        def _wait_runner(**kwargs):
            verified.append(kwargs)
            return {"ok": True, "status": "completed", "reason": "全部完成",
                    "counts": {"done": 2, "total": 2}}

        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN},
            send_runner=_send_ok(sent_calls, sent=[CFD_1, CFD_2]),
            wait_runner=_wait_runner)
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(verified), 1, verified)
        self.assertEqual(verified[0]["kind"], "cfd")
        self.assertEqual(verified[0]["cfd_ids"], [CFD_1, CFD_2])
        self.assertEqual(verified[0]["db"], "MUPLocalDb_x_verify")
        self.assertTrue(verified[0]["once"])
        self.assertTrue(verified[0]["allow_gaps"])
        step = _synthetic(report, "send-cfd")[0]
        self.assertTrue(step["calls"][0]["verify"]["ok"])

    def test_db_verify_failure_fails_step(self):
        sent_calls = []

        def _wait_runner(**kwargs):
            return {"ok": False, "status": "gaps",
                    "reason": "ExecutionStatus 未全部写回（2/3）", "counts": {}}

        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN},
            send_runner=_send_ok(sent_calls, sent=[CFD_1, CFD_2]),
            wait_runner=_wait_runner)
        self.assertFalse(report["ok"])
        step = _synthetic(report, "send-cfd")[0]
        self.assertEqual(step["status"], "failed")
        self.assertIn("DB 复核未通过", step["reason"])

    def test_failed_cfd_objects_are_resent_only(self):
        """2026-12-08 兜底：只重发 DB 复核为 failed 的 CFD，其余对象不重发。"""
        sends = []

        def _runner(**kwargs):
            sends.append(kwargs)
            attempt = len(sends)
            sent = [CFD_1, CFD_2] if attempt == 1 else list(kwargs["subjects"])
            event = kwargs.get("on_event")
            if callable(event):
                for index, subject in enumerate(sent):
                    event({"event": "start", "subjectId": subject,
                           "hpcJobId": (900 if attempt == 1 else 910) + index})
            if attempt == 1:
                return {"ok": False, "exitCode": 4, "reason": "compute_failed",
                        "dispatched": True, "sent": sent, "skipped": [],
                        "events": [], "jobs": {CFD_1: 900, CFD_2: 901}}
            return {"ok": True, "exitCode": 0, "reason": "success",
                    "dispatched": True, "sent": sent, "skipped": [],
                    "events": [], "jobs": {CFD_2: 910}}

        wait = _wait_sequence([
            _targets([(CFD_1, "done"), (CFD_2, "failed")]),
            _targets([(CFD_1, "done"), (CFD_2, "done")]),
        ])
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN},
            send_runner=_runner, wait_runner=wait)
        self.assertTrue(report["ok"], report.get("stopped"))
        step = _synthetic(report, "send-cfd")[0]
        self.assertEqual(step["status"], "ok")
        self.assertEqual(step["attempts"], 2)
        self.assertEqual(len(step["calls"]), 2)
        self.assertEqual(step["calls"][1]["subjects"], [CFD_2],
                         "只重发 failed 对象，done 的对象不得重发")
        self.assertTrue(step["calls"][1]["retryMode"])
        self.assertNotIn("retry_mode", sends[0], "首次尝试不得带重发模式")
        self.assertTrue(sends[1]["retry_mode"])
        # 重发换新作业号：两次尝试的作业号都要留证据（不能覆盖）。
        self.assertEqual(report["compute"]["jobs"]["cfd"][CFD_1], 900)
        self.assertEqual(report["compute"]["jobs"]["cfd"][CFD_2], 910)
        self.assertEqual(report["compute"]["retry"],
                         {"max": 1, "backoffSeconds": 0.0},
                         "报告要记录本轮兜底策略（审计口径）")

    def test_cancelled_objects_are_not_resent(self):
        sends = []

        def _runner(**kwargs):
            sends.append(kwargs)
            return {"ok": False, "exitCode": 4, "reason": "cancelled_job",
                    "dispatched": True, "sent": [CFD_1, CFD_2], "skipped": [],
                    "events": []}

        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN}, send_runner=_runner,
            wait_runner=_wait_sequence([
                _targets([(CFD_1, "done"), (CFD_2, "cancelled")])]))
        self.assertFalse(report["ok"])
        self.assertEqual(len(sends), 1, "cancelled 状态可能来自用户/集群取消，不重发")
        step = _synthetic(report, "send-cfd")[0]
        self.assertEqual(step["attempts"], 1)
        self.assertIn("cancelled", step["reason"])

    def test_retry_is_bounded_and_reports_remaining(self):
        sends = []

        def _runner(**kwargs):
            sends.append(kwargs)
            return {"ok": False, "exitCode": 4, "reason": "compute_failed",
                    "dispatched": True, "sent": list(kwargs["subjects"]),
                    "skipped": [], "events": []}

        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN}, send_runner=_runner,
            send_retry_max=2,
            wait_runner=_wait_sequence([
                _targets([(CFD_1, "done"), (CFD_2, "failed")])]))
        self.assertFalse(report["ok"])
        self.assertEqual(len(sends), 3, "1 次首发 + 2 次重发")
        step = _synthetic(report, "send-cfd")[0]
        self.assertEqual(step["attempts"], 3)
        self.assertIn("累计尝试 3 次（重发 2 次）", step["reason"])
        self.assertIn("failed", step["reason"])

    def test_retry_can_be_disabled(self):
        sends = []

        def _runner(**kwargs):
            sends.append(kwargs)
            return {"ok": False, "exitCode": 4, "reason": "compute_failed",
                    "dispatched": True, "sent": [CFD_1, CFD_2], "skipped": [],
                    "events": []}

        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN}, send_runner=_runner,
            send_retry_max=0,
            wait_runner=_wait_sequence([
                _targets([(CFD_1, "done"), (CFD_2, "failed")])]))
        self.assertFalse(report["ok"])
        self.assertEqual(len(sends), 1, "send_retry_max=0 = 旧版一次发送失败即停链")

    def test_step_start_event_uses_following_step_order(self):
        starts = []
        _run({"site": [SAMPLE_SITE], "cfd": [_cfd_row()]},
             send_cfd=True, plans={"cfd": CFD_PLAN},
             send_runner=_send_ok([], sent=[CFD_1]),
             on_step_start=lambda sheet, order, total: starts.append((sheet, order, total)))
        entry = next(item for item in starts if item[0] == "send-cfd")
        self.assertEqual(entry[1], eb.SHEET_ORDER.index("synthesis") + 1)
        self.assertEqual(entry[2], len(eb.CHAIN))


class TestSendSynthesisStep(unittest.TestCase):
    def test_fires_before_export_result(self):
        sent_calls = []
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "synthesis": [_synthesis_row()]},
            send_synthesis=True, plans={"synthesis": WRA_PLAN},
            send_runner=_send_ok(sent_calls, sent=[WRA_COMP]))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(sent_calls), 1, sent_calls)
        call = sent_calls[0]
        self.assertEqual(call["kind"], "wra")
        self.assertEqual(call["subjects"], [WRA_COMP],
                         "一个综合只发一个主体（ComputationObject_Id）：两个 id 指向"
                         "同一综合，同批进清单会让宿主重复 Add")
        self.assertEqual(call["case"], CASE_ID)
        sheets = [step["sheet"] for step in report["steps"]]
        self.assertLess(sheets.index("large-park"), sheets.index("send-synthesis"))
        self.assertEqual(sheets.index("send-synthesis"),
                         sheets.index("export-result") - 1)
        self.assertEqual(report["compute"]["synthesisNumbers"], [3])

    def test_preflight_problem_is_warning_not_block_in_foreground_batch(self):
        """前台批量语义=操作员一次发完：预检问题只告警并说明后果，不撤名单。"""
        sent_calls = []
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "synthesis": [_synthesis_row(name="综合-mapping")]},
            send_synthesis=True, plans={"synthesis": WRA_PLAN},
            send_runner=_send_ok(sent_calls, sent=[WRA_COMP]),
            query_rows=_readiness_query(
                mapping_rows=[_mapping_element_row()],
                cfd_rows=[_first_cfd_row()],
                surf_names=[_engine_surf("some-other-element")]))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(sent_calls[0]["subjects"], [WRA_COMP],
                         "预检不改变前台派发名单")
        joined = "\n".join(report["warnings"])
        self.assertIn("参数名: source", joined)
        self.assertIn("前台批量仍按名单发送", joined)
        step = _synthetic(report, "send-synthesis")[0]
        self.assertTrue(step["probes"]["mapping_readiness"]["checked"])

    def test_no_new_synthesis_skips(self):
        report, _calls = _run({"site": [SAMPLE_SITE]}, send_synthesis=True)
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertFalse(_synthetic(report, "send-synthesis"))

    def test_db_verify_uses_wait_kind_synthesis(self):
        """发送侧 kind=wra，复核等待侧必须是 synthesis（2026-12-02 内网回归）。"""
        verified = []

        def _wait_runner(**kwargs):
            verified.append(kwargs)
            return {"ok": True, "status": "completed", "reason": "全部完成",
                    "counts": {"done": 1, "total": 1}}

        sent_calls = []
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "synthesis": [_synthesis_row()]},
            send_synthesis=True, plans={"synthesis": WRA_PLAN},
            send_runner=_send_ok(sent_calls, sent=[WRA_COMP]),
            wait_runner=_wait_runner)
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(verified), 1, verified)
        self.assertEqual(verified[0]["kind"], "synthesis")
        self.assertEqual(verified[0]["synthesis_numbers"], [3])

    def test_failed_synthesis_retried_via_analysis_id_mapping(self):
        """WRA 复核 targets.id 是 WRAAnalysis.Id，重发主体是 ComputationObject_Id：
        必须按 wra_meta 反查，不能把分析 Id 当发送主体、也不能不重发。"""
        sends = []

        def _runner(**kwargs):
            sends.append(kwargs)
            attempt = len(sends)
            if attempt == 1:
                return {"ok": False, "exitCode": 4, "reason": "compute_failed",
                        "dispatched": True, "sent": [WRA_COMP], "skipped": [],
                        "events": []}
            return {"ok": True, "exitCode": 0, "reason": "success",
                    "dispatched": True, "sent": [WRA_COMP], "skipped": [],
                    "events": []}

        report, _calls = _run(
            {"site": [SAMPLE_SITE], "synthesis": [_synthesis_row()]},
            send_synthesis=True, plans={"synthesis": WRA_PLAN},
            send_runner=_runner,
            wait_runner=_wait_sequence([
                {"ok": False, "status": "failed", "reason": "综合失败",
                 "targets": [{"id": WRA_ANALYSIS, "label": "综合1",
                              "state": "failed", "synthesisNumber": 3,
                              "errorCode": "HPCSolverError"}]},
                {"ok": True, "status": "completed", "reason": "全部完成",
                 "targets": [{"id": WRA_ANALYSIS, "label": "综合1",
                              "state": "done", "synthesisNumber": 3,
                              "errorCode": ""}]},
            ]))
        self.assertTrue(report["ok"], report.get("stopped"))
        step = _synthetic(report, "send-synthesis")[0]
        self.assertEqual(step["attempts"], 2)
        self.assertEqual(step["calls"][1]["subjects"], [WRA_COMP],
                         "重发主体必须是 ComputationObject_Id")
        self.assertTrue(sends[1]["retry_mode"])
        status = step["calls"][0]["subjectsStatus"][0]
        self.assertEqual(status["subject"], WRA_COMP)
        self.assertEqual(status["errorCode"], "HPCSolverError")

    def test_skipped_receipt_records_name_and_actual_number(self):
        """Case 已有综合时写者从 max+1 编号；skip 回执也必须给出名称→实际号。"""
        calls = []
        base = _iface_runner(calls)

        def runner(script, command, work_dir):
            sheet = next((name for name, script_base in eb.INTERFACE_SCRIPTS.items()
                          if script_base == os.path.basename(script)), "")
            if sheet == "synthesis":
                calls.append(("iface", sheet))
                work_dir.mkdir(parents=True, exist_ok=True)
                (work_dir / "rollback.sql").write_text(
                    "SET NOCOUNT ON;\n-- rollback of synthesis\nDELETE x;\n",
                    encoding="utf-8")
                return {"exit_code": 0, "ok": True, "message": "同名综合已存在（桩）",
                        "code": "skipped", "issues": [],
                        "data": {"skipped": True, "synthesis_number": 5,
                                 "name": "X-m1", "case_id": CASE_ID,
                                 "analysis_id": "analysis-5",
                                 "computation_object_id": "comp-5"}}
            return base(script, command, work_dir)

        report, _ = _run(
            {"site": [SAMPLE_SITE], "synthesis": [_synthesis_row(name="X-m1")]},
            runner=runner)
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(report["compute"]["synthesisByName"], {"X-m1": 5})
        # skip 回执没有 plan：沿用对象的 id 也必须进发送名单，否则续跑勾选
        # 「发送综合计算」会漏发已有综合（导出随后找不到 .wrp）。
        self.assertEqual(report["compute"]["synthesisIds"], ["comp-5"])
        self.assertEqual(report["compute"]["synthesisNumbers"], [5])

    def test_skipped_existing_synthesis_is_sent_when_requested(self):
        """续跑/重跑沿用已有综合：勾选发送时必须把这批对象交给宿主。"""
        calls = []
        base = _iface_runner(calls)

        def runner(script, command, work_dir):
            sheet = next((name for name, script_base in eb.INTERFACE_SCRIPTS.items()
                          if script_base == os.path.basename(script)), "")
            if sheet == "synthesis":
                calls.append(("iface", sheet))
                work_dir.mkdir(parents=True, exist_ok=True)
                (work_dir / "rollback.sql").write_text(
                    "SET NOCOUNT ON;\n-- rollback of synthesis\nDELETE x;\n",
                    encoding="utf-8")
                return {"exit_code": 0, "ok": True, "message": "同名综合已存在（桩）",
                        "code": "skipped", "issues": [],
                        "data": {"skipped": True, "synthesis_number": 5,
                                 "name": "X-m1", "case_id": CASE_ID,
                                 "analysis_id": "analysis-5",
                                 "computation_object_id": "comp-5"}}
            return base(script, command, work_dir)

        sent_calls = []
        report, _ = _run(
            {"site": [SAMPLE_SITE], "synthesis": [_synthesis_row(name="X-m1")]},
            runner=runner, send_synthesis=True,
            send_runner=_send_ok(sent_calls, sent=["comp-5"]))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(sent_calls), 1, sent_calls)
        self.assertEqual(sent_calls[0]["kind"], "wra")
        self.assertEqual(sent_calls[0]["subjects"], ["comp-5"])
        self.assertEqual(sent_calls[0]["case"], CASE_ID,
                         "skip 回执必须带 case_id，否则发送退回站点名")


WRA_M1 = "11111111-aaaa-bbbb-cccc-111111111111"
WRA_M4 = "22222222-aaaa-bbbb-cccc-222222222222"
WRA_MAP = "44444444-aaaa-bbbb-cccc-444444444444"


def _three_synthesis_plans(names=("综合-m1", "综合-m4", "综合-mapping")):
    comps = [WRA_M1, WRA_M4, WRA_MAP]
    return {"synthesis": [
        {"case_id": CASE_ID, "computation_object_id": comp,
         "analysis_id": "analysis-" + str(index + 1),
         "synthesis_number": index + 1, "name": name}
        for index, (comp, name) in enumerate(zip(comps, names))
    ]}


def _status_query(synthesis_status="NO_ROW", error_flag="0"):
    """读库替身：WROutputs 状态按参数回答，其余计数一律 1（沿用旧夹具口径）。

    绘图数据面预检（mup_mapping_readiness）的「综合里有哪些绘图元素」查询回空：
    这些用例考的是发送/状态闸门，不打算顺带考 Surf 对齐。
    """
    def _query(_db, sql):
        if "WROutputs" in sql and "ExecutionStatus" in sql:
            return [[synthesis_status, error_flag]]
        if "FROM dbo.WRAAnalysisElements e" in sql:
            return []
        return [["1"]]
    return _query


MAP_ELEMENT = "2d459fd9-c918-418a-8e7f-52d9e7b4db8f"


def _mapping_quad_row(element=MAP_ELEMENT, origin_x=0.0, origin_y=0.0,
                      nb_x=104, step_x=100.0, nb_y=104, step_y=100.0):
    """与 mup_mapping_import._EXISTING_QUAD_COLUMNS 同形（16 列 + 配置连接数）。"""
    return [element, "1", "1", origin_x, origin_y, 100.0,
            1.0, 0.0, 0.0, nb_x, step_x, 0.0, 1.0, 0.0, nb_y, step_y, 0]


def _mapping_site_row(site="site-1", cx=0.0, cy=0.0, radius=100000.0):
    return [site, "SITE", cx, cy, radius, 0]


def _readiness_query(mapping_rows=None, cfd_rows=None, surf_names=None,
                     dirmap="0", synthesis_status="NO_ROW", error_flag="0",
                     quad_row=None, site_row=None, post_cfd_row=None,
                     raise_on=None):
    """读库替身：按 SQL 特征回答绘图数据面预检 + WROutputs 状态。

    几何/Surf 元数据/PostCFD 默认给「通过」形状，避免无关用例被 warning 干扰；
    需要验证 warning 的用例显式传 margin<step 的 quad/site 或 PostCFD 未完成行。
    """
    quad_row = _mapping_quad_row() if quad_row is None else quad_row
    site_row = _mapping_site_row() if site_row is None else site_row
    post_cfd_row = ["2", "0", ""] if post_cfd_row is None else post_cfd_row

    def _query(_db, sql):
        if raise_on and raise_on in sql:
            raise RuntimeError("network unreachable")
        if "WROutputs" in sql and "ExecutionStatus" in sql:
            return [[synthesis_status, error_flag]]
        if "Quad_HZCoordType" in sql:
            return [quad_row]
        if "FROM dbo.Sites" in sql:
            return [site_row]
        if "PostCFDOutputs" in sql:
            return [post_cfd_row]
        if "FROM dbo.WRAAnalysisElements e" in sql:
            return mapping_rows if mapping_rows is not None else []
        if "FROM dbo.WRAAnalysis_CFDs r" in sql:
            return cfd_rows if cfd_rows is not None else []
        if "MTDFileCFDResultSurf" in sql:
            if "f.Path" in sql:
                return [[name, "SYNTHESIS_FILES/" + name, "1"]
                        for name in (surf_names or [])]
            return [[name] for name in (surf_names or [])]
        if "MTDFileCFDResultDirmap" in sql:
            return [[dirmap]]
        return [["1"]]
    return _query


def _mapping_element_row(element=MAP_ELEMENT, disc="MTDElementMapping"):
    """WRAAnalysisElements × Elements 左连接的一行（6 列，与预检 SQL 对齐）。"""
    return [element, disc, "site-1", "surface-zone-1", "wtt-1", "Mapping(1)"]


def _first_cfd_row(cfd="7d915a5a-da9d-461d-9015-eecab3be9b8a"):
    return [cfd, "22", "2", "f3acb5bc-0689-45c5-b550-924bed45710d"]


def _engine_surf(element=MAP_ELEMENT, case=CASE_ID, code="0222"):
    return "{}_{}_{}.surf".format(case, element, code)


def _spawn_recorder(spawned):
    """记录派发参数并返回「已拉起」记录：spawn_detached 真身必须返回 dict。"""
    def _spawn(kind, **kwargs):
        spawned.append(dict(kwargs, kind=kind))
        return _spawn_record()
    return _spawn


def _spawn_record(pid=4242):
    return {"pid": pid, "log": "mapping-host.log", "receipt": "mapping-receipt.json",
            "stdout": "mapping-stdout.log", "started_at": "2026-12-01T00:00:00Z"}


class TestSkipMappingWait(unittest.TestCase):
    def test_sends_first_three_and_backgrounds_mapping(self):
        sent_calls = []
        verified = []
        spawned = []

        def _wait_runner(**kwargs):
            verified.append(kwargs)
            return _verify_ok(**kwargs)

        def _spawn(kind, **kwargs):
            spawned.append(dict(kwargs, kind=kind))
            return _spawn_record()

        with mock.patch("mup_send_host.spawn_detached", side_effect=_spawn):
            report, _calls = _run(
                {"site": [SAMPLE_SITE],
                 "synthesis": [_synthesis_row(name="综合-m1"),
                               _synthesis_row(name="综合-m4"),
                               _synthesis_row(name="综合-mapping")]},
                send_synthesis=True, skip_mapping_wait=True,
                plans=_three_synthesis_plans(),
                send_runner=_send_ok(sent_calls, sent=[WRA_M1, WRA_M4]),
                wait_runner=_wait_runner, query_rows=_status_query("NO_ROW"))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(sent_calls), 1, sent_calls)
        self.assertEqual(sent_calls[0]["subjects"], [WRA_M1, WRA_M4],
                         "前台只发综合 1–3；Mapping 不进阻塞批次")
        self.assertEqual(verified[-1]["synthesis_numbers"], [1, 2],
                         "DB 复核只等综合 1–3")
        self.assertEqual(len(spawned), 1, spawned)
        self.assertEqual(spawned[0]["subject"], WRA_MAP)
        self.assertEqual(spawned[0]["kind"], "wra")
        self.assertEqual(spawned[0]["login"], "tester")
        step = _synthetic(report, "send-mapping")[0]
        self.assertEqual(step["status"], "ok")
        self.assertIn("本链不等待", step["reason"])
        # 后台派发记录不是发送调用回执；进 calls 时必须补齐 ok/message，
        # 否则 GUI/CLI 会把它渲染成「[FAIL] None」（内网 2026-12-08 实测）。
        call = step["calls"][0]
        self.assertTrue(call["ok"])
        self.assertIn("后台宿主发送", call["message"])
        self.assertEqual(call["pid"], 4242)
        self.assertEqual(report["compute"]["mappingSend"][WRA_MAP]["pid"], 4242)
        self.assertTrue(report["compute"]["dispatched"])

    def test_unknown_names_fall_back_to_whole_batch(self):
        sent_calls = []
        spawned = []
        with mock.patch("mup_send_host.spawn_detached",
                        side_effect=lambda kind, **kwargs: spawned.append(dict(kwargs, kind=kind))):
            report, _calls = _run(
                {"site": [SAMPLE_SITE],
                 "synthesis": [_synthesis_row(name="综合A"),
                               _synthesis_row(name="综合B"),
                               _synthesis_row(name="综合C")]},
                send_synthesis=True, skip_mapping_wait=True,
                plans=_three_synthesis_plans(("综合A", "综合B", "综合C")),
                send_runner=_send_ok(sent_calls, sent=[WRA_M1, WRA_M4, WRA_MAP]),
                query_rows=_status_query("NO_ROW"))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(sent_calls[0]["subjects"], [WRA_M1, WRA_M4, WRA_MAP])
        self.assertEqual(spawned, [])
        self.assertIn("退回原有的整批", "\n".join(report["warnings"]))
        self.assertFalse(_synthetic(report, "send-mapping"))

    def test_mapping_already_running_is_not_resent(self):
        sent_calls = []
        spawned = []
        with mock.patch("mup_send_host.spawn_detached",
                        side_effect=lambda kind, **kwargs: spawned.append(dict(kwargs, kind=kind))):
            report, _calls = _run(
                {"site": [SAMPLE_SITE],
                 "synthesis": [_synthesis_row(name="综合-m1"),
                               _synthesis_row(name="综合-m4"),
                               _synthesis_row(name="综合-mapping")]},
                send_synthesis=True, skip_mapping_wait=True,
                plans=_three_synthesis_plans(),
                send_runner=_send_ok(sent_calls, sent=[WRA_M1, WRA_M4]),
                query_rows=_status_query("1"))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(spawned, [], "ExecutionStatus=1 不允许重复 Add")
        step = _synthetic(report, "send-mapping")[0]
        self.assertEqual(step["status"], "skipped")
        self.assertIn("已在计算中", step["reason"])

    def test_spawn_immediate_exit_is_not_recorded_as_dispatched(self):
        """Popen 成功≠作业已发：秒退只记 warning，不写 mappingSend/jobs。"""
        sent_calls = []
        record = dict(_spawn_record(), status="exited", exit_code=2)
        with mock.patch("mup_send_host.spawn_detached", return_value=record):
            report, _calls = _run(
                {"site": [SAMPLE_SITE],
                 "synthesis": [_synthesis_row(name="综合-m1"),
                               _synthesis_row(name="综合-m4"),
                               _synthesis_row(name="综合-mapping")]},
                send_synthesis=True, skip_mapping_wait=True,
                plans=_three_synthesis_plans(),
                send_runner=_send_ok(sent_calls, sent=[WRA_M1, WRA_M4]),
                query_rows=_status_query("NO_ROW"))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(report["compute"]["mappingSend"], {},
                         "秒退进程没有回执/作业号，不能冒充已派发")
        self.assertNotIn("mapping", report["compute"]["jobs"])
        step = _synthetic(report, "send-mapping")[0]
        self.assertEqual(step["status"], "skipped")
        self.assertIn("立即退出", step["reason"])
        self.assertIn("未确认派发", "\n".join(report["warnings"]))

    def test_mapping_finished_with_error_is_not_resent(self):
        """ExecutionStatus=2 + ErrorCode 非空 = 上次计算被终止，不冒充「已有结果」重发。"""
        sent_calls = []
        spawned = []
        with mock.patch("mup_send_host.spawn_detached",
                        side_effect=lambda kind, **kwargs: spawned.append(dict(kwargs, kind=kind))):
            report, _calls = _run(
                {"site": [SAMPLE_SITE],
                 "synthesis": [_synthesis_row(name="综合-m1"),
                               _synthesis_row(name="综合-m4"),
                               _synthesis_row(name="综合-mapping")]},
                send_synthesis=True, skip_mapping_wait=True,
                plans=_three_synthesis_plans(),
                send_runner=_send_ok(sent_calls, sent=[WRA_M1, WRA_M4]),
                query_rows=_status_query("2", "1"))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(spawned, [], "上次已终止的 Mapping 不在本链自动重发")
        step = _synthetic(report, "send-mapping")[0]
        self.assertEqual(step["status"], "skipped")
        self.assertIn("上次计算已终止", step["reason"])

    def test_preflight_problem_blocks_dispatch_with_evidence(self):
        """Surf 里没有当前绘图元素 Id 且无 Dirmap → 引擎必崩，本链不派发但继续导出。"""
        sent_calls = []
        spawned = []
        with mock.patch("mup_send_host.spawn_detached",
                        side_effect=_spawn_recorder(spawned)):
            report, _calls = _run(
                {"site": [SAMPLE_SITE],
                 "synthesis": [_synthesis_row(name="综合-m1"),
                               _synthesis_row(name="综合-m4"),
                               _synthesis_row(name="综合-mapping")]},
                send_synthesis=True, skip_mapping_wait=True,
                plans=_three_synthesis_plans(),
                send_runner=_send_ok(sent_calls, sent=[WRA_M1, WRA_M4]),
                query_rows=_readiness_query(
                    mapping_rows=[_mapping_element_row()],
                    cfd_rows=[_first_cfd_row()],
                    surf_names=[_engine_surf("some-other-element")], dirmap="0"))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(spawned, [], "预检判必崩的综合不得派发")
        step = _synthetic(report, "send-mapping")[0]
        self.assertEqual(step["status"], "skipped")
        self.assertIn("参数名: source", step["reason"])
        self.assertIn("本次不派发", step["reason"])
        self.assertIn("参数名: source", "\n".join(report["warnings"]))
        facts = step["probes"]["mapping_readiness"]
        self.assertFalse(facts["ok"])
        self.assertEqual(facts["checked"], 1)
        self.assertEqual(facts["syntheses"][WRA_MAP]["surf_element_ids"],
                         ["some-other-element"])
        self.assertEqual(facts["syntheses"][WRA_MAP]["first_cfd"]["id"],
                         "7d915a5a-da9d-461d-9015-eecab3be9b8a")

    def test_preflight_pass_keeps_background_dispatch(self):
        """Surf 文件名带当前绘图元素 Id → 预检通过，后台派发语义不变。"""
        sent_calls = []
        spawned = []
        with mock.patch("mup_send_host.spawn_detached",
                        side_effect=_spawn_recorder(spawned)):
            report, _calls = _run(
                {"site": [SAMPLE_SITE],
                 "synthesis": [_synthesis_row(name="综合-m1"),
                               _synthesis_row(name="综合-m4"),
                               _synthesis_row(name="综合-mapping")]},
                send_synthesis=True, skip_mapping_wait=True,
                plans=_three_synthesis_plans(),
                send_runner=_send_ok(sent_calls, sent=[WRA_M1, WRA_M4]),
                query_rows=_readiness_query(
                    mapping_rows=[_mapping_element_row()],
                    cfd_rows=[_first_cfd_row()],
                    surf_names=[_engine_surf()]))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(spawned), 1, spawned)
        self.assertEqual(spawned[0]["subject"], WRA_MAP)
        step = _synthetic(report, "send-mapping")[0]
        self.assertEqual(step["status"], "ok")
        facts = step["probes"]["mapping_readiness"]
        self.assertTrue(facts["ok"])
        self.assertEqual(facts["syntheses"][WRA_MAP]["surf_element_ids"], [MAP_ELEMENT])

    def test_margin_and_postcfd_warnings_do_not_block_dispatch(self):
        """R1/R2 证据面只进 warning：margin<step、PostCFD 未完成仍照常派发。"""
        sent_calls = []
        spawned = []
        with mock.patch("mup_send_host.spawn_detached",
                        side_effect=_spawn_recorder(spawned)):
            report, _calls = _run(
                {"site": [SAMPLE_SITE],
                 "synthesis": [_synthesis_row(name="综合-m1"),
                               _synthesis_row(name="综合-m4"),
                               _synthesis_row(name="综合-mapping")]},
                send_synthesis=True, skip_mapping_wait=True,
                plans=_three_synthesis_plans(),
                send_runner=_send_ok(sent_calls, sent=[WRA_M1, WRA_M4]),
                query_rows=_readiness_query(
                    mapping_rows=[_mapping_element_row()],
                    cfd_rows=[_first_cfd_row()],
                    surf_names=[_engine_surf()],
                    quad_row=_mapping_quad_row(
                        origin_x=40528000, origin_y=4966060,
                        nb_x=104, step_x=100, nb_y=104, step_y=100),
                    site_row=_mapping_site_row(
                        cx=40533200, cy=4971260, radius=7372.9105243400945),
                    post_cfd_row=["0", "0", ""]))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(spawned), 1, "warning 不得改变派发名单")
        step = _synthetic(report, "send-mapping")[0]
        self.assertEqual(step["status"], "ok")
        self.assertTrue(step["probes"]["mapping_readiness"]["ok"],
                        "B4 blocking 判据保持原样")
        geom = step["probes"]["mapping_readiness"]["syntheses"][WRA_MAP][
            "mapping_elements"][0]["geometry"]
        self.assertEqual(geom["margin_m"], 19.0)
        self.assertEqual(geom["margin_steps"], 0.19)
        step_warnings = "\n".join(step.get("warnings") or [])
        self.assertIn("几何余量仅", step_warnings)
        self.assertIn("PostCFD 未完成", step_warnings)
        joined = "\n".join(report["warnings"])
        self.assertIn("几何余量仅", joined)
        self.assertIn("PostCFD 未完成", joined)
        self.assertIn("LocalFile", joined)

    def test_preflight_read_failure_blocks_dispatch(self):
        """预检读库失败 → 不猜：本次不派发，理由进步终态与 warning。"""
        sent_calls = []
        spawned = []
        with mock.patch("mup_send_host.spawn_detached",
                        side_effect=_spawn_recorder(spawned)):
            report, _calls = _run(
                {"site": [SAMPLE_SITE],
                 "synthesis": [_synthesis_row(name="综合-m1"),
                               _synthesis_row(name="综合-m4"),
                               _synthesis_row(name="综合-mapping")]},
                send_synthesis=True, skip_mapping_wait=True,
                plans=_three_synthesis_plans(),
                send_runner=_send_ok(sent_calls, sent=[WRA_M1, WRA_M4]),
                query_rows=_readiness_query(
                    raise_on="FROM dbo.WRAAnalysisElements e"))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(spawned, [], "读不到绘图数据面时不得盲派")
        step = _synthetic(report, "send-mapping")[0]
        self.assertEqual(step["status"], "skipped")
        self.assertIn("预检读库失败", step["reason"])
        self.assertIn("network unreachable", step["reason"])

    def test_spawn_failure_does_not_block_export(self):
        sent_calls = []
        with mock.patch("mup_send_host.spawn_detached",
                        side_effect=OSError("cannot spawn")):
            report, _calls = _run(
                {"site": [SAMPLE_SITE],
                 "synthesis": [_synthesis_row(name="综合-m1"),
                               _synthesis_row(name="综合-m4"),
                               _synthesis_row(name="综合-mapping")]},
                send_synthesis=True, skip_mapping_wait=True,
                plans=_three_synthesis_plans(),
                send_runner=_send_ok(sent_calls, sent=[WRA_M1, WRA_M4]),
                query_rows=_status_query("NO_ROW"))
        self.assertTrue(report["ok"], report.get("stopped"))
        step = _synthetic(report, "send-mapping")[0]
        self.assertEqual(step["status"], "skipped")
        self.assertIn("后台发送未拉起", step["reason"])
        self.assertIn("后台发送未拉起", "\n".join(report["warnings"]))


class TestRollbackSuppression(unittest.TestCase):
    def test_no_auto_rollback_after_dispatch(self):
        sent_calls = []
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()],
             "synthesis": [_synthesis_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN},
            send_runner=_send_ok(sent_calls, sent=[CFD_1]),
            fail_sheets=("synthesis",))
        self.assertFalse(report["ok"])
        self.assertNotIn("rollback_summary", report,
                         "派发过作业后不得自动回滚（会让作业失去归属）")
        joined = "\n".join(report["warnings"])
        self.assertIn("不做链级自动回滚", joined)
        self.assertTrue(report["compute"]["dispatched"])

    def test_auto_rollback_still_runs_when_nothing_dispatched(self):
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "synthesis": [_synthesis_row()]},
            fail_sheets=("synthesis",))
        self.assertFalse(report["ok"])
        self.assertIn("rollback_summary", report,
                      "没有任何作业派发时，链级回滚语义不变")
        self.assertFalse(report["compute"]["dispatched"])

    def test_prior_manifest_dispatch_suppresses_rollback_on_resume(self):
        """续跑不重发时，上一轮派发的作业仍在集群上：红线不能只看本轮 compute。"""
        import json
        out = Path(tempfile.mkdtemp())
        (out / "excel_build_manifest.json").write_text(json.dumps({
            "status": "failed", "db": "MUPLocalDb_x_verify",
            "compute": {"jobs": {"wra": {"sid-1": 101}}},
        }), encoding="utf-8")
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "synthesis": [_synthesis_row()]},
            fail_sheets=("synthesis",), out_dir=out)
        self.assertFalse(report["ok"])
        self.assertNotIn("rollback_summary", report,
                         "上一轮已派发作业 → 本轮失败也不得自动回滚")
        self.assertFalse(report["compute"]["dispatched"])
        self.assertTrue(report["compute"]["priorDispatched"]["wra"])
        joined = "\n".join(report["warnings"])
        self.assertIn("上一轮 manifest", joined)
        self.assertIn("不做链级自动回滚", joined)

    def test_prior_manifest_for_other_db_is_ignored(self):
        """旧 manifest 指向别的库时不当成「本链已派发」：回滚语义不变。"""
        import json
        out = Path(tempfile.mkdtemp())
        (out / "excel_build_manifest.json").write_text(json.dumps({
            "status": "failed", "db": "OTHER_DB_verify",
            "compute": {"jobs": {"wra": {"sid-1": 101}}},
        }), encoding="utf-8")
        report, _calls = _run(
            {"site": [SAMPLE_SITE], "synthesis": [_synthesis_row()]},
            fail_sheets=("synthesis",), out_dir=out)
        self.assertFalse(report["ok"])
        self.assertIn("rollback_summary", report)
        self.assertFalse(report["compute"]["priorDispatched"]["wra"])

    def test_all_objects_skipped_keeps_auto_rollback(self):
        """全部对象已有结果（nothing_to_send）= 宿主没起，不算派发。"""

        def _nothing(**kwargs):
            return {"ok": True, "exitCode": 0, "reason": "nothing_to_send",
                    "sent": [], "skipped": list(kwargs.get("subjects") or []),
                    "events": []}

        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()],
             "synthesis": [_synthesis_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN},
            send_runner=_nothing, fail_sheets=("synthesis",))
        self.assertFalse(report["ok"])
        step = _synthetic(report, "send-cfd")[0]
        self.assertEqual(step["status"], "ok")
        self.assertFalse(report["compute"]["dispatched"])
        self.assertIn("rollback_summary", report)


class TestManifest(unittest.TestCase):
    def test_manifest_records_compute_facts(self):
        sent_calls = []
        out_dir = Path(tempfile.mkdtemp())
        path = _write_book({"site": [SAMPLE_SITE], "cfd": [_cfd_row()]})
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_iface_runner([], plans={"cfd": CFD_PLAN}),
            sql_runner=_ok_sql, send_cfd=True, send_login="tester",
            send_runner=_send_ok(sent_calls, sent=[CFD_1, CFD_2]),
            wait_runner=_verify_ok,
            send_timeout_min=5, send_poll_seconds=1)
        self.assertTrue(report["ok"], report.get("stopped"))
        manifest = json.loads(
            (out_dir / "excel_build_manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["compute"]["dispatched"])
        self.assertEqual(manifest["compute"]["cfdIds"], [CFD_1, CFD_2])
        self.assertEqual(manifest["compute"]["jobs"],
                         {"cfd": {CFD_1: 900, CFD_2: 901}})
        synthetic = [step for step in manifest["steps"] if step.get("synthetic")]
        self.assertEqual([step["sheet"] for step in synthetic], ["send-cfd"])
        # 逐对象事件流不进 manifest（太大），只留概要与作业号
        entry = synthetic[0]["calls"][0]
        self.assertNotIn("events", entry)
        self.assertEqual(entry["jobs"], {CFD_1: 900, CFD_2: 901})
        self.assertEqual(entry["counts"]["sent"], 2)


class TestTlsBlockedSend(unittest.TestCase):
    """HPC 自签证书被拦：一个作业都没派发，链级自动回滚照常执行。"""

    def test_tls_untrusted_rolls_back_and_says_how_to_fix(self):
        def _tls_fail(**kwargs):
            return {"ok": False, "exitCode": 2, "reason": "tls_untrusted",
                    "dispatched": False, "sent": [], "skipped": [],
                    "host": {"startedAt": None,
                             "tls": {"applicable": True, "trusted": False,
                                     "detail": "self-signed certificate"}},
                    "events": []}

        report, _calls = _run(
            {"site": [SAMPLE_SITE], "cfd": [_cfd_row()],
             "synthesis": [_synthesis_row()]},
            send_cfd=True, plans={"cfd": CFD_PLAN}, send_runner=_tls_fail)
        self.assertFalse(report["ok"])
        step = _synthetic(report, "send-cfd")[0]
        self.assertEqual(step["status"], "failed")
        self.assertIn("跳过 TLS 校验", step["reason"])
        self.assertIn("self-signed certificate", step["reason"])
        self.assertFalse(report["compute"]["dispatched"])
        self.assertIn("rollback_summary", report,
                      "宿主没起过，链级自动回滚必须照旧执行")


class TestSendStepMessage(unittest.TestCase):
    def test_terminal_failure_quotes_host_error(self):
        text = eb._send_step_message("cfd", {
            "ok": False, "reason": "terminal_failure", "sent": [],
            "host": {"errors": ["Start failed: System.Net.WebException: SSL/TLS 信任关系"]}})
        self.assertIn("terminal_failure", text)
        self.assertIn("SSL/TLS 信任关系", text)

    def test_tls_hint_mentions_connection_profile(self):
        text = eb._send_step_message("wra", {
            "ok": False, "reason": "tls_untrusted",
            "host": {"tls": {"detail": "unable to get local issuer certificate"}}})
        self.assertIn("跳过 TLS 校验", text)
        self.assertIn("unable to get local issuer certificate", text)


class TestRetryPlan(unittest.TestCase):
    """`_retry_plan`：重发名单只来自库面 failed，且必须能归属到发送主体。"""

    def test_only_failed_subjects_are_selected(self):
        frame = _targets([(CFD_1, "done"), (CFD_2, "failed"),
                          ("33333333-4444-5555-6666-777777777777", "cancelled")])
        retry, statuses, unresolved = eb._retry_plan(
            "cfd", frame, [CFD_1, CFD_2])
        self.assertEqual(retry, [CFD_2])
        self.assertEqual(unresolved, [])
        self.assertEqual([row["state"] for row in statuses],
                         ["done", "failed", "cancelled"])

    def test_frame_without_targets_disables_retry(self):
        self.assertEqual(eb._retry_plan("cfd", {"ok": False}, [CFD_1]),
                         ([], [], []))
        self.assertEqual(eb._retry_plan("cfd", None, [CFD_1]), ([], [], []))

    def test_synthesis_analysis_id_maps_to_computation_object_id(self):
        frame = {"ok": False, "targets": [
            {"id": WRA_ANALYSIS, "label": "综合1", "state": "failed",
             "synthesisNumber": 3},
            {"id": "", "label": "综合号 9（尚未建卡）", "state": "pending",
             "synthesisNumber": 9},
        ]}
        retry, statuses, unresolved = eb._retry_plan(
            "wra", frame, [WRA_COMP],
            {WRA_COMP: {"analysis_id": WRA_ANALYSIS, "number": 3}})
        self.assertEqual(retry, [WRA_COMP])
        self.assertEqual(unresolved, [])

    def test_unmappable_failed_target_is_reported_not_guessed(self):
        frame = {"ok": False, "targets": [
            {"id": "deadbeef-0000-0000-0000-000000000000", "label": "未知综合",
             "state": "failed", "synthesisNumber": 9}]}
        retry, _statuses, unresolved = eb._retry_plan("wra", frame, [WRA_COMP], {})
        self.assertEqual(retry, [])
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0]["label"], "未知综合")

    def test_retry_follows_requested_order_and_dedupes(self):
        frame = {"ok": False, "targets": [
            {"id": CFD_2, "label": "b", "state": "failed"},
            {"id": CFD_1, "label": "a", "state": "failed"},
        ]}
        retry, _statuses, _unresolved = eb._retry_plan(
            "cfd", frame, [CFD_1, CFD_2])
        self.assertEqual(retry, [CFD_1, CFD_2])


if __name__ == "__main__":
    unittest.main()
