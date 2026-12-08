# encoding: utf-8
"""mup_send_host（MUP 发送宿主 Python 封装）契约测试。

全程零真实库、零真实 MUP、零真实宿主：预检 SQL 走按形状路由的假读通道，
宿主用 ``tests/fixtures/mup_send_host/fake_host.py``（经
``host_cmd=[sys.executable, fake_host.py]`` 注入）按环境变量输出 EVT 行并返回
指定退出码。生产 SQL 形状只在假读通道里断言字符串，不连 LocalDB。

覆盖：
  · 事件解析：EVT JSONL、最后一条 result 为准、坏 JSON/非 EVT 行降级为 warning；
  · 退出码映射（0/1/2/3/4/5/7/8）与 reason/ok 判定；进程超时 → 7 + timeout；
  · 事件与退出码不一致 → 以退出码为准并写 warning；
  · receipt 结构（固定键名）与脱敏（Password= / vault URI userinfo / 口令字面量，
    包括宿主事件里被"回显"的口令）；
  · WRA 预检失败族（缺参数行、ParallelCore=0、IEC NULL、CFD 链接空/坏、
    限功率无规则、综合号重复、元素悬空、参考气象配置非元素级/不在链接集合、
    链接集合有无元素配置/元素级配置缺 CPM 计算点行/SelectedHeight 不命中气象高度、
    链接配置缺 Climatology_Id/UseTurbulence=1 但无 TI-TISD、PostCFD 入口、
    WROutputs 缺行、综合已有结果）→ exitCode 2 + 不调用宿主；
  · CFD --apply 已有结果 → 拒绝（红线 10d）；--nosubmit 允许已有结果；
  · CFD 无结果但有 CFDInputFiles 关联行（复位残留）→ 拒绝重发；
    已算完的 CFD 带输入行不判残留；
  · --dry-run 不调用宿主；--nosubmit 注入 MUP_SEND_NOSUBMIT=1；
  · 等 CFD 的 waiter 超时 → fail-closed 不调宿主；完成 → 正常调用；
    waiter 收到的 cfd_ids 与预算断言；
  · 中文综合名走 CONVERT hex（代码页无关），不产生裸 N'中文'；
  · CLI：--json 输出 receipt、--receipt 落盘、生产库醒目警告。
"""
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_send_host as msh  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
FAKE_HOST = REPO / "tests" / "fixtures" / "mup_send_host" / "fake_host.py"

CASE_ID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
COMP_ID = "11111111-2222-3333-4444-555555555555"
CFD_SUB_ID = "22222222-3333-4444-5555-666666666666"
ANALYSIS_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
ANALYSIS_COMP_ID = "cccccccc-dddd-eeee-ffff-000000000001"
DB_NAME = "MUPLocalDb_verify"
SECRET = "fake-hpc-pw-9x2vd6pw"

HOST_ENV = {
    "MUP_SEND_VAULT_URI": "https://vault.example.com/air",
    "MUP_SEND_HPC_URL": "http://hpc.example.com",  # 真发前的 TLS 探测只在 https 时启用
    "MUP_SEND_HPC_LOGIN": "hpcadmin",
    "MUP_HPC_PW": SECRET,
}


# ---------------------------------------------------------------------------
# 测试替身：假库 / 假等待器
# ---------------------------------------------------------------------------
_SELECT_ONLY = re.compile(r"\b(insert|update|delete|merge|grant|alter|drop)\b",
                          re.IGNORECASE)


class FakeDB(object):
    """按 SQL 形状路由的只读假库。行格式与 mup_weather_import._query_rows 一致。"""

    def __init__(self, rows=None):
        self.rows = dict(rows or {})
        self.sqls = []

    def query(self, db, sql):
        self.sqls.append(sql)
        if _SELECT_ONLY.search(sql):
            raise AssertionError("假库只接受只读 SELECT，收到了写语句: {}".format(sql))
        for key, rows in self.rows.items():
            if key in sql:
                return [list(r) for r in rows]
        raise AssertionError("未预期的 SQL：{}".format(sql[:200]))


def _wra_rows(over=None):
    """综合 happy-path 的假库行。键 = SQL 形状路由子串。"""
    rows = {
        # 查重 SQL 与综合解析 SQL 都含 "FROM dbo.WRAAnalysis a JOIN ..."，必须先路由
        "a.Id<>": [["0"]],
        "ISNULL(Name,'') FROM dbo.Cases": [["复现站甲"]],
        "SELECT Id FROM dbo.Cases": [[CASE_ID]],
        "FROM dbo.WRAAnalysis a JOIN dbo.ComputationObject": [
            [ANALYSIS_ID, "综合1", "1", ANALYSIS_COMP_ID]],
        # 2026-12-02：参数预检多读一列 Wake_LargeParkComputation（证据面 +
        # 大风场激活前置），行形状为 count/core/iec/curtailment/largePark。
        # 2026-12-03：再追加 directionStep（引擎方向网格只支持 1°）。
        "dbo.WRAAnalysisParameters": [["1", "8", "0", "0", "0", "1", "360"]],
        "dbo.WRAAnalysis_CFDs": [[COMP_ID, "1", "DASCFDObject", "1"]],
        # 参考气象配置形状：存在 / Element_Id 非空 / 在链接集合
        "c.Id=a.ReferenceClimatology_Id": [["1", "1", "1"]],
        # 链接集合装配：0 行无元素链接 / 0 行元素级配置缺 CPM 计算点
        "m.ComputationId=c.ComputationId": [["0", "0"]],
        # 高度/湍流装配：0 行缺 Climatology_Id / 0 行高度不命中 / 0 行缺 TI-TISD
        "AS null_clim": [["0", "0", "0"]],
        # 默认等待器（ComputeWaiter）的 CFD 盘点 SQL：一行已完成（9 族齐套）
        "FROM dbo.ComputationObject co JOIN dbo.CFD cfd": [
            [COMP_ID, "45", "2", "1", "2", "", "9"]],
        "dbo.CurtailmentConstraints": [["0"]],
        "LEFT JOIN dbo.Elements el": [["0"]],
        "IsFromPostCFD=1": [["0"]],
        "dbo.WROutputs": [["1", "0", "0", "0"]],
    }
    rows.update(over or {})
    return rows


def _cfd_rows(over=None):
    """CFD happy-path 的假库行。"""
    rows = {
        "ISNULL(Name,'') FROM dbo.Cases": [["测试站"]],
        "SELECT Id FROM dbo.Cases": [[CASE_ID]],
        "FROM dbo.ComputationObject co JOIN dbo.CFD cfd": [
            [COMP_ID, "CFD 45度", "45", "2", CFD_SUB_ID]],
        "FROM dbo.CFD WHERE Id=": [["1"]],
        "FROM dbo.CFDOutputs": [["1", "0"]],
        "FROM dbo.CFDInputFiles": [["0"]],
    }
    rows.update(over or {})
    return rows


def _fake_waiter(status="completed", capture=None):
    def _wait(**kwargs):
        if capture is not None:
            capture.update(kwargs)
        ok = status in ("completed", "completed_with_gaps")
        return {"status": status,
                "reason": "全部完成" if ok else "等待超时",
                "counts": {}}
    return _wait


def _run(kind, rows, *, mode=msh.MODE_APPLY, waiter=None, host_cmd=None,
         env_extra=None, subject=None, timeout_min=msh.DEFAULT_TIMEOUT_MIN,
         process_grace_sec=msh.PROCESS_GRACE_SECONDS, **kwargs):
    db = FakeDB(rows)
    host_cmd = host_cmd if host_cmd is not None else \
        [sys.executable, str(FAKE_HOST)]
    # WRA 一律注入假等待器：绝不让测试走真实 DB 读通道（dry-run 也一样）。
    if kind == msh.KIND_WRA and waiter is None:
        waiter = _fake_waiter()
    merged_env = dict(HOST_ENV)
    merged_env.update(env_extra or {})
    receipt = msh.run_send(
        kind, db=DB_NAME, case=CASE_ID,
        subject=subject or (COMP_ID if kind == msh.KIND_CFD else "综合1"),
        login="admin", mode=mode, query=db.query, waiter=waiter,
        host_cmd=host_cmd, env_extra=merged_env,
        timeout_min=timeout_min, process_grace_sec=process_grace_sec, **kwargs)
    return receipt, db


def _check(receipt, name):
    for entry in receipt["preflight"]["checks"]:
        if entry["name"] == name:
            return entry
    raise AssertionError("缺检查项: {}".format(name))


class _HostCalled(Exception):
    """哨兵宿主：真被拉起就说明 fail-closed 失效。"""


# ---------------------------------------------------------------------------
# 事件解析
# ---------------------------------------------------------------------------
class TestEventParsing(unittest.TestCase):
    def test_parse_and_last_result_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            events = [
                {"event": "stage", "ok": True},
                {"event": "start", "ok": True, "hpcJobId": "j1"},
                {"event": "result", "ok": True, "exitCode": 0, "finalStatus": "Completed"},
                {"event": "result", "ok": False, "exitCode": 8,
                 "finalStatus": "Failed", "reason": "cancelled"},
            ]
            path.write_text(
                "not an evt line\n"
                + "\n".join("EVT " + json.dumps(e) for e in events)
                + "\nEVT {bad json}\n",
                encoding="utf-8")
            parsed, warnings = msh.parse_events_file(path)
            self.assertEqual(len(parsed), 4)
            result = msh.extract_result(parsed)
            self.assertEqual(result["exitCode"], 8)      # 最后一条 result 为准
            self.assertFalse(result["ok"])
            self.assertEqual(len(warnings), 1)           # 坏 JSON 行降级为 warning
            self.assertIn("不是合法 JSON", warnings[0])

    def test_missing_file_degrades(self):
        parsed, warnings = msh.parse_events_file(
            Path(tempfile.gettempdir()) / "mup_send_host_no_such_file.jsonl")
        self.assertEqual(parsed, [])
        self.assertEqual(len(warnings), 1)


# ---------------------------------------------------------------------------
# 退出码映射 / 超时 / 事件冲突
# ---------------------------------------------------------------------------
class TestExitCodeMapping(unittest.TestCase):
    CASES = (
        (0, "success", True),
        (1, "host_error", False),
        (2, "config_error", False),
        (3, "no_controller", False),
        (4, "add_threw", False),
        (5, "nosubmit", True),
        (8, "terminal_failure", False),
    )

    def test_exit_codes(self):
        for code, reason, ok in self.CASES:
            with self.subTest(code=code):
                env_extra = {
                    "FAKE_EXIT": str(code),
                    "FAKE_RESULT": json.dumps(
                        {"exitCode": code, "ok": code in msh.OK_EXITS}),
                }
                receipt, _ = _run(msh.KIND_CFD, _cfd_rows(),
                                  env_extra=env_extra)
                self.assertEqual(receipt["exitCode"], code)
                self.assertEqual(receipt["reason"], reason)
                self.assertEqual(receipt["ok"], ok)
                self.assertEqual(receipt["kind"], msh.KIND_CFD)

    def test_process_timeout_marks_timeout(self):
        # FAKE_SLEEP 5s > 预算 0.6+0.2s → 进程被杀 → exitCode 7 / timeout。
        receipt, _ = _run(msh.KIND_CFD, _cfd_rows(),
                          env_extra={"FAKE_SLEEP": "5"},
                          timeout_min=0.01, process_grace_sec=0.2)
        self.assertEqual(receipt["exitCode"], 7)
        self.assertEqual(receipt["reason"], "timeout")
        self.assertFalse(receipt["ok"])
        self.assertTrue(any("已终止" in w for w in receipt["warnings"]))
        # result 事件仍解析得到（假宿主先发事件再睡）→ 与退出码不一致告警在。
        self.assertTrue(any("以退出码为准" in w for w in receipt["warnings"]))

    def test_event_exit_mismatch_exit_wins(self):
        # 假宿主自称成功（result ok/exitCode=0）但进程退出码 8 → 以退出码为准。
        receipt, _ = _run(msh.KIND_CFD, _cfd_rows(),
                          env_extra={"FAKE_EXIT": "8",
                                     "FAKE_RESULT": json.dumps({"ok": True,
                                                                "exitCode": 0})})
        self.assertEqual(receipt["exitCode"], 8)
        self.assertEqual(receipt["reason"], "terminal_failure")
        self.assertFalse(receipt["ok"])
        self.assertTrue(any("不一致，以退出码为准" in w for w in receipt["warnings"]))


# ---------------------------------------------------------------------------
# receipt 结构与脱敏
# ---------------------------------------------------------------------------
class TestReceiptAndRedaction(unittest.TestCase):
    def test_receipt_structure_and_no_secret_leak(self):
        # 宿主事件里故意"回显"口令与带 userinfo 的 vault URI：receipt 必须脱敏。
        leaked = {"event": "poll", "ok": True,
                  "detail": "auth token {} used".format(SECRET),
                  "uri": "https://alice:fake-vault-pw-1vqrs8ky@vault.example.com/air"}
        receipt, _ = _run(msh.KIND_CFD, _cfd_rows(),
                          env_extra={"FAKE_EVENTS": json.dumps([leaked])})
        expected_keys = {"schema", "kind", "ok", "dispatched", "exitCode", "reason", "db",
                         "case", "subject", "preflight", "host", "jobs",
                         "events", "warnings", "redacted", "priority"}
        self.assertEqual(set(receipt.keys()), expected_keys)
        self.assertEqual(receipt["schema"], "mup-send-receipt/1")
        self.assertEqual(receipt["priority"], "MEDIUM")
        self.assertTrue(receipt["redacted"])
        self.assertEqual(receipt["case"]["id"], CASE_ID)
        self.assertEqual(receipt["case"]["name"], "测试站")
        self.assertEqual(receipt["subject"]["compId"], COMP_ID)
        self.assertEqual(receipt["subject"]["direction"], 45)
        self.assertEqual(receipt["subject"]["stability"], 2)
        self.assertEqual(receipt["jobs"], {"elevation": None, "target": None})
        dump = json.dumps(receipt, ensure_ascii=False)
        self.assertNotIn(SECRET, dump)
        self.assertNotIn("alice:fake-vault-pw-1vqrs8ky", dump)
        self.assertIn("token {} used".format(msh.REDACTED), dump)
        self.assertIn("https://{}@vault.example.com/air".format(msh.REDACTED), dump)

    def test_redact_text_patterns(self):
        conn = "Server=s;Database=d;User ID=u;Password=abc123!;Other=1"
        self.assertEqual(msh.redact_text(conn),
                         "Server=s;Database=d;User ID=u;Password={};Other=1".format(
                             msh.REDACTED))
        self.assertEqual(
            msh.redact_text("https://alice:fake-vault-pw-1vqrs8ky@vault.example.com/air"),
            "https://{}@vault.example.com/air".format(msh.REDACTED))
        # 无内嵌口令的 userinfo 也要脱（与 C# Redact.UserInfoRx 同口径）。
        self.assertEqual(msh.redact_text("ftp://user@host:21"),
                         "ftp://{}@host:21".format(msh.REDACTED))
        self.assertEqual(msh.redact_text("token SuperSecret99 here",
                                         secrets=("SuperSecret99",)),
                         "token {} here".format(msh.REDACTED))
        # 过短口令不做字面量替换（避免误伤普通文本）
        self.assertEqual(msh.redact_text("ab cd", secrets=("ab",)), "ab cd")

    def test_redact_value_recursive(self):
        value = {"a": "Password=x1", "b": ["https://u:p@h", 3, None],
                 "c": {"d": "pwd=zz"}}
        out = msh.redact_value(value, secrets=())
        self.assertEqual(out["a"], "Password={}".format(msh.REDACTED))
        self.assertEqual(out["b"][0], "https://{}@h".format(msh.REDACTED))
        self.assertEqual(out["b"][1], 3)
        self.assertIsNone(out["b"][2])
        self.assertEqual(out["c"]["d"], "pwd={}".format(msh.REDACTED))


# ---------------------------------------------------------------------------
# 模式语义：dry-run / nosubmit / apply 红线
# ---------------------------------------------------------------------------
class TestModes(unittest.TestCase):
    def test_dry_run_does_not_call_host(self):
        sentinel = [sys.executable, "-c", "raise SystemExit(99)"]
        receipt, db = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_DRY_RUN,
                           host_cmd=sentinel)
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(receipt["reason"], "success")
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["events"], [])          # 宿主没被调用
        self.assertIsNone(receipt["host"]["startedAt"])

    def test_cfd_apply_with_existing_results_rejected(self):
        # 红线 10d：已有结果的 CFD，--apply 拒绝，且绝不调宿主。
        sentinel = [sys.executable, "-c", "raise SystemExit(99)"]
        receipt, db = _run(msh.KIND_CFD, _cfd_rows({"FROM dbo.CFDOutputs": [["1", "3"]]}),
                           mode=msh.MODE_APPLY, host_cmd=sentinel)
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], msh.REASON_PREFLIGHT_FAILED)
        self.assertEqual(receipt["events"], [])
        check = _check(receipt, "cfd_result_files")
        self.assertFalse(check["ok"])
        self.assertIn("红线 10d", check["detail"])
        self.assertTrue(receipt["subject"]["compId"])    # 预检链路走到了

    def test_cfd_nosubmit_allows_existing_results(self):
        receipt, db = _run(msh.KIND_CFD,
                           _cfd_rows({"FROM dbo.CFDOutputs": [["1", "3"]]}),
                           mode=msh.MODE_NOSUBMIT,
                           env_extra={"FAKE_EXIT": "5"})
        self.assertEqual(receipt["exitCode"], 5)
        self.assertEqual(receipt["reason"], "nosubmit")
        self.assertTrue(receipt["ok"])
        check = _check(receipt, "cfd_result_files")
        self.assertTrue(check["ok"])
        self.assertIn("已有结果", check["detail"])

    def test_nosubmit_env_injected_and_argv_clean(self):
        receipt, _ = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_NOSUBMIT,
                          env_extra={"FAKE_EXIT": "5"})
        stage = receipt["events"][0]
        self.assertTrue(stage["envSeen"]["MUP_SEND_NOSUBMIT"])
        self.assertTrue(stage["envSeen"]["MUP_SEND_HPC_PASSWORD"])
        self.assertTrue(stage["envSeen"]["MUP_SEND_VAULT_URI"])
        self.assertFalse(stage["envSeen"].get("MUP_SEND_INSECURE_TLS", False))
        # 口令不进 argv：假宿主回显的 argv 里不得出现口令。
        self.assertNotIn(SECRET, " ".join(stage["argv"]))

    def test_apply_no_nosubmit_env(self):
        receipt, _ = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_APPLY)
        stage = receipt["events"][0]
        self.assertFalse(stage["envSeen"]["MUP_SEND_NOSUBMIT"])

    def test_insecure_tls_flag_passthrough(self):
        receipt, _ = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_NOSUBMIT,
                          insecure_tls=True)
        self.assertTrue(receipt["events"][0]["envSeen"]["MUP_SEND_INSECURE_TLS"])

    def test_connection_profile_insecure_tls_env_is_effective(self):
        # 连接配置（mup_profiles.apply_profile）把「跳过 TLS 校验」写成
        # MUP_SEND_INSECURE_TLS=1；run_send 的显式参数默认 False 时也必须生效，
        # 否则 GUI 开关在整条发送链上等于没勾（build_host_env 会 pop 掉继承值）。
        receipt, _ = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_NOSUBMIT,
                          env_extra={"FAKE_EXIT": "5",
                                     "MUP_SEND_INSECURE_TLS": "1"})
        stage = receipt["events"][0]
        self.assertTrue(stage["envSeen"]["MUP_SEND_INSECURE_TLS"])
        self.assertTrue(any("MUP_SEND_INSECURE_TLS" in w for w in receipt["warnings"]),
                        receipt["warnings"])

    def test_priority_defaults_to_medium_in_env_and_receipt(self):
        receipt, _ = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_NOSUBMIT,
                          env_extra={"FAKE_EXIT": "5"})
        self.assertEqual(receipt["priority"], "MEDIUM")
        self.assertTrue(receipt["events"][0]["envSeen"]["MUP_SEND_PRIORITY"])

    def test_priority_selection_reaches_host_env(self):
        for value, expected in (("high", "HIGH"), ("中", "MEDIUM"),
                                ("VERYLOW", "VERYLOW"), ("CRITICAL", "CRITICAL")):
            receipt, _ = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_NOSUBMIT,
                              priority=value,
                              env_extra={"FAKE_EXIT": "5"})
            self.assertEqual(receipt["priority"], expected)
            self.assertTrue(receipt["events"][0]["envSeen"]["MUP_SEND_PRIORITY"])

    def test_priority_rejects_unknown_value(self):
        with self.assertRaises(ValueError):
            msh.normalize_priority("SUPERHIGH")
        self.assertEqual(msh.normalize_priority(None), "MEDIUM")
        self.assertEqual(msh.normalize_priority("very-low"), "VERYLOW")


# ---------------------------------------------------------------------------
# CFD 预检
# ---------------------------------------------------------------------------
class TestCfdPreflight(unittest.TestCase):
    def test_subject_must_be_guid(self):
        sentinel = [sys.executable, "-c", "raise SystemExit(99)"]
        receipt, db = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_APPLY,
                           host_cmd=sentinel, subject="45")
        self.assertEqual(receipt["exitCode"], 2)
        check = _check(receipt, "subject_resolve")
        self.assertFalse(check["ok"])
        self.assertIn("ComputationObject.Id", check["detail"])

    def test_subject_not_in_case_fails(self):
        sentinel = [sys.executable, "-c", "raise SystemExit(99)"]
        receipt, db = _run(msh.KIND_CFD, _cfd_rows(
            {"FROM dbo.ComputationObject co JOIN dbo.CFD cfd": []}),
            mode=msh.MODE_APPLY, host_cmd=sentinel)
        self.assertEqual(receipt["exitCode"], 2)
        self.assertFalse(_check(receipt, "subject_resolve")["ok"])

    def test_missing_outputs_row_fails(self):
        sentinel = [sys.executable, "-c", "raise SystemExit(99)"]
        receipt, db = _run(msh.KIND_CFD,
                           _cfd_rows({"FROM dbo.CFDOutputs": [["0", "0"]]}),
                           mode=msh.MODE_APPLY, host_cmd=sentinel)
        self.assertEqual(receipt["exitCode"], 2)
        check = _check(receipt, "cfd_outputs_row")
        self.assertFalse(check["ok"])
        self.assertIn("恰 1 行", check["detail"])

    def test_input_files_residual_blocks_resend(self):
        # 内网待办A 59157 前根因：复位只清 Outputs，CFDInputFiles 残留 3 行，
        # 重发时 EF Attach 重复主键。无结果 + 有输入关联 = 残留形态，fail-closed。
        sentinel = [sys.executable, "-c", "raise SystemExit(99)"]
        receipt, _ = _run(msh.KIND_CFD,
                          _cfd_rows({"FROM dbo.CFDInputFiles": [["3"]]}),
                          mode=msh.MODE_APPLY, host_cmd=sentinel)
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["events"], [])
        check = _check(receipt, "cfd_input_files_residual")
        self.assertFalse(check["ok"])
        self.assertIn("CFDInputFiles", check["detail"])

    def test_completed_cfd_inputs_are_not_residual(self):
        # 已算完的 CFD 正常带输入文件关联行（59157：结果 10 + 输入 3），不判残留。
        receipt, _ = _run(msh.KIND_CFD,
                          _cfd_rows({"FROM dbo.CFDOutputs": [["1", "10"]],
                                     "FROM dbo.CFDInputFiles": [["3"]]}),
                          mode=msh.MODE_NOSUBMIT,
                          env_extra={"FAKE_EXIT": "5"})
        self.assertEqual(receipt["exitCode"], 5)
        self.assertTrue(_check(receipt, "cfd_input_files_residual")["ok"])

    def test_retry_mode_downgrades_residual_inputs(self):
        """2026-12-08 失败重发：库面已证明 failed 的对象，CFDInputFiles 残留告警放行。

        依据（IL 实测）：新宿主进程 Add → PrepareCFD → TryCleanFiles 清理文件关联
        并删盘文件；同一进程手工复位后重发才会 EF Attach 重复主键（59157）。
        """
        subject = msh.cfd_preflight(
            FakeDB(_cfd_rows({"FROM dbo.CFDInputFiles": [["3"]]})).query,
            DB_NAME, CASE_ID, COMP_ID, apply=True,
            allow_residual_inputs=True)
        self.assertTrue(subject["ok"], subject["checks"])
        check = _check({"preflight": {"checks": subject["checks"]}},
                       "cfd_input_files_residual")
        self.assertTrue(check["ok"])
        self.assertIn("重发模式", check["detail"])
        self.assertTrue(any("CFDInputFiles 残留" in text
                            for text in subject["warnings"]), subject["warnings"])

    def test_retry_mode_never_relaxes_result_files_redline(self):
        # 红线 10d 不因重发模式放宽：已有结果文件的 CFD 一律拒绝。
        subject = msh.cfd_preflight(
            FakeDB(_cfd_rows({"FROM dbo.CFDOutputs": [["1", "2"]]})).query,
            DB_NAME, CASE_ID, COMP_ID, apply=True,
            allow_residual_inputs=True)
        self.assertFalse(subject["ok"])
        self.assertFalse(_check({"preflight": {"checks": subject["checks"]}},
                                "cfd_result_files")["ok"])

    def test_happy_path_report_values(self):
        receipt, db = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_DRY_RUN)
        self.assertTrue(receipt["preflight"]["ok"])
        self.assertEqual(_check(receipt, "cfd_datacontainer")["value"], CFD_SUB_ID)
        self.assertEqual(_check(receipt, "cfd_result_files")["value"], "0")
        self.assertFalse(receipt["preflight"]["alreadyHasResults"])
        self.assertEqual(receipt["subject"]["direction"], 45)
        # 预检 SQL 全是 SELECT（FakeDB 自身会拒绝写语句）。
        # 回归（2026-11-22 真库实测）：dbo.ComputationObject 没有 Name 列，
        # 对象说明必须取 dbo.CFD.Description —— SQL 形状在此固化防回退。
        subject_sqls = [sql for sql in db.sqls
                        if "FROM dbo.ComputationObject co JOIN dbo.CFD cfd" in sql
                        and "co.Id=" in sql]
        self.assertEqual(len(subject_sqls), 1)
        self.assertNotIn("co.Name", subject_sqls[0])
        self.assertIn("cfd.Description", subject_sqls[0])

    def test_dry_run_reports_already_has_results(self):
        # receipt.preflight.alreadyHasResults 是机器可判定字段（手册 §0 口径）。
        receipt, db = _run(msh.KIND_CFD,
                           _cfd_rows({"FROM dbo.CFDOutputs": [["1", "9"]]}),
                           mode=msh.MODE_DRY_RUN)
        self.assertTrue(receipt["preflight"]["ok"])
        self.assertTrue(receipt["preflight"]["alreadyHasResults"])
        self.assertEqual(_check(receipt, "cfd_result_files")["value"], "9")


# ---------------------------------------------------------------------------
# WRA 预检失败族 → 不调用宿主
# ---------------------------------------------------------------------------
class TestWraPreflightFailures(unittest.TestCase):
    SENTINEL = [sys.executable, "-c", "raise SystemExit(99)"]

    def _assert_no_host(self, receipt):
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], msh.REASON_PREFLIGHT_FAILED)
        self.assertEqual(receipt["events"], [])

    def test_params_row_missing(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"dbo.WRAAnalysisParameters": [["0", "NO_ROW", "NO_ROW", "NO_ROW", "NO_ROW",
                                            "NO_ROW", "NO_ROW"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertFalse(_check(receipt, "params_row")["ok"])

    def test_parallel_core_zero(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"dbo.WRAAnalysisParameters": [["1", "0", "0", "0", "0", "1", "360"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertFalse(_check(receipt, "parallel_core")["ok"])

    def test_compute_iec_null(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"dbo.WRAAnalysisParameters": [["1", "8", "NULL", "0", "0", "1", "360"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertFalse(_check(receipt, "compute_iec")["ok"])

    def test_cfd_links_empty(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"dbo.WRAAnalysis_CFDs": []}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        check = _check(receipt, "cfd_links")
        self.assertFalse(check["ok"])
        self.assertIn("0", check["detail"])

    def test_cfd_link_wrong_discriminator(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"dbo.WRAAnalysis_CFDs": [[COMP_ID, "1", "MTDManifestObject", "1"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertFalse(_check(receipt, "cfd_links")["ok"])

    def test_cfd_link_second_hop_missing(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"dbo.WRAAnalysis_CFDs": [[COMP_ID, "1", "DASCFDObject", "0"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertIn("未指向 dbo.CFD", _check(receipt, "cfd_links")["detail"])

    def test_curtailment_on_without_rules(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"dbo.WRAAnalysisParameters": [["1", "8", "0", "1", "0", "1", "360"]],
             "dbo.CurtailmentConstraints": [["0"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        check = _check(receipt, "curtailment_rules")
        self.assertFalse(check["ok"])
        self.assertIn("规则行", check["detail"])

    def test_synthesis_number_duplicated(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows({"a.Id<>": [["2"]]}),
                          mode=msh.MODE_APPLY, host_cmd=self.SENTINEL,
                          waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertFalse(_check(receipt, "synthesis_number_unique")["ok"])

    def test_dangling_elements(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows({"LEFT JOIN dbo.Elements el": [["3"]]}),
                          mode=msh.MODE_APPLY, host_cmd=self.SENTINEL,
                          waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertFalse(_check(receipt, "elements_no_dangling")["ok"])

    def test_reference_config_null_element(self):
        # 内网 59313 形态：Element_Id=NULL 的综合级参考行（外网真库 0 例）。
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"c.Id=a.ReferenceClimatology_Id": [["1", "0", "1"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        check = _check(receipt, "synthesis_reference_element")
        self.assertFalse(check["ok"])
        self.assertIn("Element_Id", check["detail"])

    def test_reference_config_not_linked(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"c.Id=a.ReferenceClimatology_Id": [["1", "1", "0"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertFalse(_check(receipt, "synthesis_reference_in_links")["ok"])

    def test_climatology_link_without_element(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"m.ComputationId=c.ComputationId": [["1", "0"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        check = _check(receipt, "synthesis_climatology_links_element")
        self.assertFalse(check["ok"])
        self.assertIn("链接", check["detail"])

    def test_climatology_config_without_cpm(self):
        # 内网测试综合只补了元素级气象配置、未见 CPM 计算点行（待回传核实）。
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"m.ComputationId=c.ComputationId": [["0", "2"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        check = _check(receipt, "synthesis_climatology_cpm")
        self.assertFalse(check["ok"])
        self.assertIn("CPM", check["detail"])

    def test_climatology_height_not_in_climatology(self):
        # 内网参考行是 seed 探针盲设的 100m（气象名 ..._120m）；SelectedHeight
        # 取不到对应高度时 get_Item 返回 null → HasTurbulence NRE（推导）。
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"AS null_clim": [["0", "1", "0"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        check = _check(receipt, "synthesis_height_matches_climatology")
        self.assertFalse(check["ok"])
        self.assertIn("ClimatologyHeights", check["detail"])

    def test_climatology_config_without_climatology_id(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"AS null_clim": [["1", "0", "0"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        check = _check(receipt, "synthesis_climatology_climatology_id")
        self.assertFalse(check["ok"])
        self.assertIn("Climatology_Id", check["detail"])

    def test_turbulence_without_ti_tisd(self):
        # 内网参考行 UseTurbulence=True 也是盲设；该高度无 TI/TISD 时不应勾选。
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"AS null_clim": [["0", "0", "1"]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        check = _check(receipt, "synthesis_turbulence_data")
        self.assertFalse(check["ok"])
        self.assertIn("TI/TISD", check["detail"])

    def test_postcfd_entry_elements(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows({"IsFromPostCFD=1": [["1"]]}),
                          mode=msh.MODE_APPLY, host_cmd=self.SENTINEL,
                          waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertFalse(_check(receipt, "no_postcfd_entry_elements")["ok"])

    def test_wr_outputs_row_missing(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows({"dbo.WROutputs": [["0", "NO_ROW", "0", "0"]]}),
                          mode=msh.MODE_APPLY, host_cmd=self.SENTINEL,
                          waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertFalse(_check(receipt, "wr_outputs_row")["ok"])

    def test_wra_apply_with_existing_results(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows({"dbo.WROutputs": [["1", "2", "0", "0"]]}),
                          mode=msh.MODE_APPLY, host_cmd=self.SENTINEL,
                          waiter=_fake_waiter())
        self._assert_no_host(receipt)
        check = _check(receipt, "synthesis_results_empty")
        self.assertFalse(check["ok"])
        self.assertIn("ExecutionStatus=2", check["detail"])
        self.assertTrue(receipt["preflight"]["alreadyHasResults"])

    def _wra_preflight(self, outs_row, *, retry):
        return msh.wra_preflight(
            FakeDB(_wra_rows({"dbo.WROutputs": [outs_row]})).query,
            DB_NAME, CASE_ID, "综合1", apply=True, waiter=_fake_waiter(),
            allow_failed_rerun=retry)

    def test_retry_mode_allows_failed_rerun_without_result_files(self):
        """WROutputs=2 + ErrorCode 非空 + 无结果文件 = MUP 失败收尾形态，允许重发。

        依据（IL 实测）：WRAAnalysisController.ComputationFinish 错误分支
        set_ErrorCode + FinalStatus=6 后调用 TryCleanFiles 清结果文件。
        """
        subject = self._wra_preflight(["1", "2", "1", "0"], retry=True)
        self.assertTrue(subject["ok"], subject["checks"])
        self.assertTrue(subject["failedRerun"])
        self.assertFalse(subject["alreadyHasResults"],
                         "失败重发不是已有结果，批量不得归入 skipped")
        check = _check({"preflight": {"checks": subject["checks"]}},
                       "synthesis_results_empty")
        self.assertTrue(check["ok"])
        self.assertIn("重发模式", check["detail"])
        self.assertTrue(any("上次计算已失败" in text
                            for text in subject["warnings"]), subject["warnings"])

    def test_retry_mode_refuses_when_result_files_exist(self):
        subject = self._wra_preflight(["1", "2", "1", "2"], retry=True)
        self.assertFalse(subject["ok"])
        self.assertFalse(subject["failedRerun"])
        check = _check({"preflight": {"checks": subject["checks"]}},
                       "synthesis_results_empty")
        self.assertFalse(check["ok"])
        self.assertIn("结果文件", check["detail"])

    def test_retry_mode_refuses_status2_without_error_code(self):
        # status=2 且 ErrorCode 空 = 真正算完；重发模式也不得放行。
        subject = self._wra_preflight(["1", "2", "0", "0"], retry=True)
        self.assertFalse(subject["ok"])
        self.assertFalse(subject["failedRerun"])

    def test_failed_shape_still_refused_without_retry_mode(self):
        subject = self._wra_preflight(["1", "2", "1", "0"], retry=False)
        self.assertFalse(subject["ok"])
        self.assertFalse(_check({"preflight": {"checks": subject["checks"]}},
                                "synthesis_results_empty")["ok"])

    def test_subject_multi_match_fails(self):
        receipt, _ = _run(msh.KIND_WRA, _wra_rows(
            {"FROM dbo.WRAAnalysis a JOIN dbo.ComputationObject": [
                [ANALYSIS_ID, "综合1", "1", ANALYSIS_COMP_ID],
                ["bbbbbbbb-1111-2222-3333-444444444444", "综合1b", "2",
                 ANALYSIS_COMP_ID]]}),
            mode=msh.MODE_APPLY, host_cmd=self.SENTINEL, waiter=_fake_waiter())
        self._assert_no_host(receipt)
        self.assertIn("唯一定位", _check(receipt, "subject_resolve")["detail"])


# ---------------------------------------------------------------------------
# WRA：等 CFD 算完（fail-closed）→ 正常发送
# ---------------------------------------------------------------------------
class TestWraWait(unittest.TestCase):
    def test_wait_timeout_fail_closed(self):
        sentinel = [sys.executable, "-c", "raise SystemExit(99)"]
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_APPLY,
                           host_cmd=sentinel, waiter=_fake_waiter("timeout"))
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["events"], [])
        check = _check(receipt, "cfd_wait")
        self.assertFalse(check["ok"])
        self.assertEqual(check["value"], "timeout")

    def test_wait_completed_then_host_called(self):
        capture = {}
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_APPLY,
                           waiter=_fake_waiter("completed", capture))
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(receipt["reason"], "success")
        self.assertTrue(receipt["ok"])
        self.assertFalse(receipt["preflight"]["alreadyHasResults"])
        # 传给等待器的 cfd_ids = WRAAnalysis_CFDs 链接（ComputationObject.Id）。
        self.assertEqual(capture["cfd_ids"], [COMP_ID])
        self.assertEqual(capture["kind"], "cfd")
        self.assertEqual(capture["case_token"], CASE_ID)
        # 综合路径传给宿主的 subject = ComputationObject_Id（先解析成 compId）。
        self.assertEqual(receipt["subject"]["compId"], ANALYSIS_COMP_ID)
        stage = receipt["events"][0]
        self.assertEqual(stage["envSeen"]["MUP_SEND_KIND"], True)

    def test_wait_gaps_accepted_with_flag(self):
        capture = {}
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_APPLY,
                           waiter=_fake_waiter("completed_with_gaps", capture),
                           allow_gaps=True)
        self.assertEqual(receipt["exitCode"], 0)
        self.assertTrue(capture["allow_gaps"])

    def test_allow_gaps_false_by_default(self):
        capture = {}
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_APPLY,
                           waiter=_fake_waiter("completed", capture))
        self.assertEqual(receipt["exitCode"], 0)
        self.assertFalse(capture["allow_gaps"])

    def test_waiter_receives_timeout_budget(self):
        capture = {}
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_APPLY,
                           waiter=_fake_waiter("completed", capture),
                           timeout_min=2.0, poll_seconds=7)
        self.assertEqual(capture["timeout_seconds"], 120.0)
        self.assertEqual(capture["poll_seconds"], 7)

    def test_dry_run_snapshots_cfd_state_without_blocking(self):
        capture = {}
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_DRY_RUN,
                           waiter=_fake_waiter("completed", capture))
        self.assertTrue(capture["once"])
        self.assertEqual(receipt["exitCode"], 0)

    def test_nosubmit_snapshots_cfd_state_by_default(self):
        capture = {}
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_NOSUBMIT,
                           waiter=_fake_waiter("completed", capture),
                           env_extra={"FAKE_EXIT": "5"})
        self.assertTrue(capture["once"])
        self.assertEqual(receipt["exitCode"], 5)

    def test_apply_always_fully_waits(self):
        capture = {}
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_APPLY,
                           waiter=_fake_waiter("completed", capture))
        self.assertFalse(capture["once"])

    def test_wait_cfds_opt_in_for_non_apply(self):
        capture = {}
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_DRY_RUN,
                           waiter=_fake_waiter("completed", capture),
                           wait_cfds=True)
        self.assertFalse(capture["once"])
        self.assertEqual(receipt["exitCode"], 0)

    def test_dry_run_pending_cfd_fails_closed_with_snapshot_note(self):
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_DRY_RUN,
                           waiter=_fake_waiter("pending"))
        self.assertEqual(receipt["exitCode"], 2)
        check = _check(receipt, "cfd_wait")
        self.assertFalse(check["ok"])
        self.assertIn("快照", check["detail"])


# ---------------------------------------------------------------------------
# 中文综合名解析（代码页无关）
# ---------------------------------------------------------------------------
class TestSubjectResolution(unittest.TestCase):
    def test_chinese_name_uses_hex_literal(self):
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_DRY_RUN,
                           subject="综合甲")
        self.assertTrue(receipt["preflight"]["ok"])
        subject_sqls = [s for s in db.sqls
                        if "FROM dbo.WRAAnalysis a JOIN" in s
                        and "CONVERT(nvarchar(36), a.ComputationObject_Id)" in s]
        self.assertEqual(len(subject_sqls), 1)
        self.assertIn("CONVERT(nvarchar(max), 0x", subject_sqls[0])
        self.assertNotIn("N'综合甲'", subject_sqls[0])

    def test_analysis_id_selector(self):
        receipt, db = _run(msh.KIND_WRA, _wra_rows(), mode=msh.MODE_DRY_RUN,
                           subject=ANALYSIS_ID)
        self.assertTrue(receipt["preflight"]["ok"])
        self.assertEqual(receipt["subject"]["analysisId"], ANALYSIS_ID)
        self.assertEqual(receipt["subject"]["synthesisNumber"], 1)


# ---------------------------------------------------------------------------
# 凭据解析（口令不进 argv）
# ---------------------------------------------------------------------------
class TestCredentialResolution(unittest.TestCase):
    def test_conn_override_wins(self):
        conn, secrets = msh.resolve_db_conn(DB_NAME, {"MUP_SEND_CONN": "Server=x;Database=y;"})
        self.assertEqual(conn, "Server=x;Database=y;")
        self.assertEqual(secrets, [])

    def test_sb_conn_fallback(self):
        conn, _ = msh.resolve_db_conn(DB_NAME, {"MUP_SB_CONN": "Server=sb;"})
        self.assertEqual(conn, "Server=sb;")

    def test_assembled_with_user_and_password_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            pwd_file = Path(tmp) / "pw.txt"
            file_pw = "fake-file-pw-2k7hmq1z"
            pwd_file.write_text(file_pw + chr(10), encoding="utf-8")
            env = {"MUP_SQL_USER": "mup_login",
                   "MUP_SQL_PASSWORD_FILE": str(pwd_file)}
            conn, secrets = msh.resolve_db_conn(DB_NAME, env)
            self.assertIn("User ID=mup_login;", conn)
            self.assertIn("Password=" + file_pw + ";", conn)
            self.assertIn("Server=", conn)
            self.assertIn("Database=" + DB_NAME + ";", conn)
            self.assertEqual(secrets, [file_pw])
            # 组装出的连接串必须能被脱敏到无明文。
            self.assertNotIn(file_pw, msh.redact_text(conn, secrets))
    def test_assembled_integrated_security_without_user(self):
        env = {"MUP_SQL_USER": "", "MUP_SQL_PASSWORD_FILE": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("MUP_SQL_USER", None)
            os.environ.pop("MUP_SQL_PASSWORD_FILE", None)
            conn, secrets = msh.resolve_db_conn(DB_NAME, {})
            self.assertIn("Integrated Security=True;", conn)
            self.assertEqual(secrets, [])

    def test_user_without_password_file_fails_closed(self):
        with mock.patch.dict(os.environ, {"MUP_SQL_USER": "u"}, clear=False):
            os.environ.pop("MUP_SQL_PASSWORD_FILE", None)
            with self.assertRaises(RuntimeError):
                msh.resolve_db_conn(DB_NAME)

    def test_hpc_password_inline_then_file(self):
        env = {"MUP_HPC_PW": "inline-secret-9"}
        self.assertEqual(msh.resolve_hpc_password(env), "inline-secret-9")
        with tempfile.TemporaryDirectory() as tmp:
            pwd_file = Path(tmp) / "hpcpw.txt"
            file_pw = "fake-file-pw-2k7hmq1z"
            pwd_file.write_text(file_pw + chr(10), encoding="utf-8")
            env = {"MUP_HPC_PW": "", "MUP_HPC_PW_FILE": str(pwd_file)}
            self.assertEqual(msh.resolve_hpc_password(env), file_pw)
        self.assertEqual(msh.resolve_hpc_password({}), "")
    def test_vault_uri_sources(self):
        self.assertEqual(msh.resolve_vault_uri({"MUP_SEND_VAULT_URI": "v1"}), "v1")
        self.assertEqual(msh.resolve_vault_uri({"MUP_VAULT_URI": "v2"}), "v2")
        self.assertEqual(msh.resolve_vault_uri(
            {"MUP_SEND_VAULT_URI": "v1", "MUP_VAULT_URI": "v2"}), "v1")
        self.assertEqual(msh.resolve_vault_uri({}), "")

    def test_build_host_env_contract(self):
        env = msh.build_host_env(
            {"KEEP": "1"}, kind="wra", db_conn="Server=s;", case_id=CASE_ID,
            subject_id=ANALYSIS_COMP_ID, login="admin", mode=msh.MODE_NOSUBMIT,
            vault_uri="https://v", hpc_url="https://h", hpc_login="hl",
            hpc_password=SECRET, timeout_min=30, poll_seconds=15,
            events_path="e.jsonl", log_path="h.log", mup_dir="C:\\MUP",
            settings="C:\\MUP\\PROD_MUPSmartClient.ini", insecure_tls=True)
        self.assertEqual(env["KEEP"], "1")
        self.assertEqual(env["MUP_SEND_KIND"], "wra")
        self.assertEqual(env["MUP_SEND_DB_CONN"], "Server=s;")
        self.assertEqual(env["MUP_SEND_CASE"], CASE_ID)
        self.assertEqual(env["MUP_SEND_SUBJECT"], ANALYSIS_COMP_ID)
        self.assertEqual(env["MUP_SEND_LOGIN"], "admin")
        self.assertEqual(env["MUP_SEND_VAULT_URI"], "https://v")
        self.assertEqual(env["MUP_SEND_HPC_PASSWORD"], SECRET)
        self.assertEqual(env["MUP_SEND_NOSUBMIT"], "1")
        self.assertEqual(env["MUP_SEND_INSECURE_TLS"], "1")
        self.assertEqual(env["MUP_SEND_TIMEOUT_MIN"], "30")
        self.assertEqual(env["MUP_SEND_POLL_SEC"], "15")
        self.assertEqual(env["MUP_SEND_HPC_TEMPLATE"], "MTDJobs")
        self.assertEqual(env["MUP_SEND_HPC_VERSION"], "HPC_2019")
        self.assertEqual(env["MUP_SEND_HPC_API_MODE"], "MICROSOFT")
        apply_env = msh.build_host_env(
            {}, kind="cfd", db_conn="", case_id="", subject_id="", login="",
            mode=msh.MODE_APPLY, vault_uri="", hpc_url="", hpc_login="",
            hpc_password="", timeout_min=240, poll_seconds=20,
            events_path="", log_path="")
        self.assertNotIn("MUP_SEND_NOSUBMIT", apply_env)
        self.assertNotIn("MUP_SEND_INSECURE_TLS", apply_env)
        self.assertEqual(apply_env["MUP_SEND_TIMEOUT_MIN"], "240")

    def test_build_host_env_ftp_password(self):
        env_with_pw = msh.build_host_env(
            {}, kind="fetch", db_conn="", case_id="", subject_id="", login="",
            mode=msh.MODE_APPLY, vault_uri="ftp://v", hpc_url="", hpc_login="",
            hpc_password="", timeout_min=1, poll_seconds=1,
            events_path="", log_path="", ftp_password="s3cret")
        self.assertEqual(env_with_pw.get("MUP_SEND_FTP_PASSWORD"), "s3cret")

        env_none_pw = msh.build_host_env(
            {"MUP_SEND_FTP_PASSWORD": "old"}, kind="fetch", db_conn="",
            case_id="", subject_id="", login="", mode=msh.MODE_APPLY,
            vault_uri="ftp://v", hpc_url="", hpc_login="", hpc_password="",
            timeout_min=1, poll_seconds=1, events_path="", log_path="",
            ftp_password=None)
        self.assertNotIn("MUP_SEND_FTP_PASSWORD", env_none_pw)

    def test_build_host_env_ftp_user(self):
        env_with_user = msh.build_host_env(
            {}, kind="fetch", db_conn="", case_id="", subject_id="", login="",
            mode=msh.MODE_APPLY, vault_uri="ftp://host:21", hpc_url="",
            hpc_login="", hpc_password="", timeout_min=1, poll_seconds=1,
            events_path="", log_path="", ftp_user="sandboxftp")
        self.assertEqual(env_with_user.get("MUP_SEND_FTP_USER"), "sandboxftp")

        env_none_user = msh.build_host_env(
            {"MUP_SEND_FTP_USER": "old"}, kind="fetch", db_conn="",
            case_id="", subject_id="", login="", mode=msh.MODE_APPLY,
            vault_uri="ftp://v", hpc_url="", hpc_login="", hpc_password="",
            timeout_min=1, poll_seconds=1, events_path="", log_path="",
            ftp_user=None)
        self.assertNotIn("MUP_SEND_FTP_USER", env_none_user)


# ---------------------------------------------------------------------------
# 配置缺失 → config_error，不调宿主
# ---------------------------------------------------------------------------
class TestConfigErrors(unittest.TestCase):
    def test_missing_host_exe(self):
        db = FakeDB(_cfd_rows())
        receipt = msh.run_send(
            msh.KIND_CFD, db=DB_NAME, case=CASE_ID, subject=COMP_ID,
            login="admin", mode=msh.MODE_APPLY, query=db.query,
            host_cmd=None, host_exe="Z:/no/such/MupSendHost.exe",
            env_extra=HOST_ENV)
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], "config_error")
        self.assertEqual(receipt["events"], [])
        self.assertTrue(any("宿主可执行" in w for w in receipt["warnings"]))

    def test_missing_hpc_and_vault(self):
        receipt, db = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_APPLY,
                           host_cmd=[sys.executable, str(FAKE_HOST)],
                           env_extra={"MUP_SEND_VAULT_URI": "",
                                      "MUP_SEND_HPC_URL": "",
                                      "MUP_SEND_HPC_LOGIN": "",
                                      "MUP_HPC_PW": ""})
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], "config_error")
        joined = "; ".join(receipt["warnings"])
        self.assertIn("MUP_SEND_VAULT_URI", joined)
        self.assertIn("MUP_HPC_PW", joined)

    def test_prod_db_warning(self):
        receipt, db = _run(msh.KIND_CFD, _cfd_rows(), mode=msh.MODE_DRY_RUN,
                           env_extra={}, subject=COMP_ID)
        receipt["db"] = "MUPLocalDb"  # 默认生产库名单必含
        # 直接走 run_send 再验证一次真实命中路径：
        db2 = FakeDB(_cfd_rows())
        receipt2 = msh.run_send(
            msh.KIND_CFD, db="MUPLocalDb", case=CASE_ID, subject=COMP_ID,
            login="admin", mode=msh.MODE_DRY_RUN, query=db2.query)
        self.assertTrue(any("生产库名单" in w for w in receipt2["warnings"]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            msh._print_report(receipt2, json_mode=False)
        out = buf.getvalue()
        self.assertIn("!!", out)
        self.assertIn("生产库名单", out)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
class TestCli(unittest.TestCase):
    def test_main_dry_run_json_and_receipt_file(self):
        db = FakeDB(_cfd_rows())
        with tempfile.TemporaryDirectory() as tmp:
            receipt_path = Path(tmp) / "nested" / "receipt.json"
            buf = io.StringIO()
            err = io.StringIO()
            with mock.patch.object(msh, "_default_query", db.query), \
                    mock.patch.dict(os.environ, HOST_ENV, clear=False), \
                    contextlib.redirect_stdout(buf), \
                    contextlib.redirect_stderr(err):
                code = msh.main(["cfd", "--db", DB_NAME, "--case", CASE_ID,
                                 "--subject", COMP_ID, "--login", "admin",
                                 "--dry-run", "--json",
                                 "--receipt", str(receipt_path)])
            self.assertEqual(code, 0)
            # --json 的 stdout 必须是纯 JSON（落盘提示已改走 stderr）。
            out = json.loads(buf.getvalue())
            self.assertEqual(out["schema"], "mup-send-receipt/1")
            self.assertIn("receipt 已写入", err.getvalue())
            self.assertTrue(out["preflight"]["ok"])
            saved = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["exitCode"], 0)

    def test_main_receipt_write_failure_keeps_send_exit_code(self):
        # receipt 落盘失败不能改变发送结果；只提示 stderr，退出码仍是宿主/预检的。
        db = FakeDB(_cfd_rows())
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            receipt_path = blocker / "receipt.json"
            buf = io.StringIO()
            err = io.StringIO()
            with mock.patch.object(msh, "_default_query", db.query), \
                    mock.patch.dict(os.environ, HOST_ENV, clear=False), \
                    contextlib.redirect_stdout(buf), \
                    contextlib.redirect_stderr(err):
                code = msh.main(["cfd", "--db", DB_NAME, "--case", CASE_ID,
                                 "--subject", COMP_ID, "--login", "admin",
                                 "--dry-run", "--json",
                                 "--receipt", str(receipt_path)])
            self.assertEqual(code, 0)
            self.assertIn("receipt 写入失败", err.getvalue())
            self.assertEqual(json.loads(buf.getvalue())["exitCode"], 0)

    def test_main_wra_human_report(self):
        db = FakeDB(_wra_rows())
        buf = io.StringIO()
        with mock.patch.object(msh, "_default_query", db.query), \
                contextlib.redirect_stdout(buf):
            code = msh.main(["wra", "--db", DB_NAME, "--case", CASE_ID,
                             "--subject", "综合1", "--login", "admin",
                             "--dry-run"])
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("[send-wra]", out)
        self.assertIn("[OK] case_resolve", out)
        self.assertIn("[OK] cfd_wait", out)


# ---------------------------------------------------------------------------
# 批量发送（链内全自动的唯一通路：一个进程、每对象一次 Add）
# ---------------------------------------------------------------------------
CFD2_COMP_ID = "33333333-4444-5555-5555-555555555555"
CFD2_SUB_ID = "44444444-5555-6666-6666-666666666666"


def _two_cfd_query(files_by_cfd):
    """两个 CFD 的假库：CFDResultFiles 行数按 cfd id 路由。"""
    base = _cfd_rows()

    def _query(db, sql):
        if "FROM dbo.CFDOutputs" in sql:
            for cfd_id, files in files_by_cfd.items():
                if cfd_id in sql:
                    return [["1", str(files)]]
            return [["1", "0"]]
        if "FROM dbo.ComputationObject co JOIN dbo.CFD cfd" in sql:
            if CFD2_COMP_ID in sql:
                return [[CFD2_COMP_ID, "CFD 90度", "90", "2", CFD2_SUB_ID]]
            return [[COMP_ID, "CFD 45度", "45", "2", CFD_SUB_ID]]
        for key, rows in base.items():
            if key in sql:
                return [list(r) for r in rows]
        raise AssertionError("未预期的 SQL：{}".format(sql[:200]))
    return _query


def _run_batch(subjects, *, query=None, mode=msh.MODE_APPLY, host_cmd=None,
               env_extra=None, on_event=None, cancel_check=None):
    host_cmd = host_cmd if host_cmd is not None else \
        [sys.executable, str(FAKE_HOST)]
    merged_env = dict(HOST_ENV)
    merged_env.update(env_extra or {})
    return msh.run_send_batch(
        msh.KIND_CFD, db=DB_NAME, case=CASE_ID, subjects=subjects,
        login="admin", mode=mode,
        query=query or _two_cfd_query({}),
        host_cmd=host_cmd, env_extra=merged_env,
        timeout_min=1, poll_seconds=0.1, on_event=on_event,
        cancel_check=cancel_check)


class TestBatchRetryModeWiring(unittest.TestCase):
    """2026-12-08 失败重发：retry_mode 只放宽预检，且必须在 receipt 留痕。"""

    @staticmethod
    def _failed_preflight(**kwargs):
        return {"ok": False, "checks": [], "warnings": [], "case": {},
                "subject": {}, "alreadyHasResults": False}

    def test_cfd_preflight_gets_allow_residual_inputs(self):
        seen = {}

        def _pre(query, db, case, token, apply, allow_residual_inputs=False):
            seen["allow"] = allow_residual_inputs
            return self._failed_preflight()

        with mock.patch.object(msh, "cfd_preflight", _pre):
            receipt = msh.run_send_batch(
                msh.KIND_CFD, db=DB_NAME, case=CASE_ID, subjects=[COMP_ID],
                login="admin", mode=msh.MODE_APPLY,
                query=lambda db, sql: [["0"]], retry_mode=True)
        self.assertTrue(seen["allow"])
        self.assertTrue(receipt["retryMode"])
        self.assertFalse(receipt["ok"])

    def test_wra_preflight_gets_allow_failed_rerun(self):
        seen = {}

        def _pre(query, db, case, token, apply, **kwargs):
            seen.update(kwargs)
            return self._failed_preflight()

        with mock.patch.object(msh, "wra_preflight", _pre):
            receipt = msh.run_send_batch(
                msh.KIND_WRA, db=DB_NAME, case=CASE_ID,
                subjects=[ANALYSIS_COMP_ID], login="admin",
                mode=msh.MODE_APPLY, query=lambda db, sql: [["0"]],
                retry_mode=True)
        self.assertTrue(seen.get("allow_failed_rerun"))
        self.assertTrue(receipt["retryMode"])
        self.assertFalse(receipt["ok"])

    def test_default_mode_keeps_flags_off_and_receipt_false(self):
        seen = {}

        def _pre(query, db, case, token, apply, allow_residual_inputs=False):
            seen["allow"] = allow_residual_inputs
            return self._failed_preflight()

        with mock.patch.object(msh, "cfd_preflight", _pre):
            receipt = msh.run_send_batch(
                msh.KIND_CFD, db=DB_NAME, case=CASE_ID, subjects=[COMP_ID],
                login="admin", mode=msh.MODE_APPLY,
                query=lambda db, sql: [["0"]])
        self.assertFalse(seen["allow"])
        self.assertFalse(receipt["retryMode"])


class TestBatchEnv(unittest.TestCase):
    """MUP_SEND_SUBJECTS 契约：批量只写复数变量，旧宿主必须 fail closed。"""

    def _env(self, **kwargs):
        base = dict(kind=msh.KIND_CFD, db_conn="Server=x", case_id=CASE_ID,
                    subject_id=COMP_ID, login="admin", mode=msh.MODE_APPLY,
                    vault_uri="https://vault", hpc_url="https://hpc",
                    hpc_login="hpcadmin", hpc_password="pw",
                    timeout_min=1, poll_seconds=1, events_path="e.jsonl",
                    log_path="l.log")
        base.update(kwargs)
        return msh.build_host_env({}, **base)

    def test_subject_ids_sets_batch_var_and_drops_single(self):
        env = self._env(subject_ids=[COMP_ID, CFD2_COMP_ID])
        self.assertEqual(env["MUP_SEND_SUBJECTS"], COMP_ID + ";" + CFD2_COMP_ID)
        self.assertNotIn("MUP_SEND_SUBJECT", env,
                         "批量模式不得同时写单数变量：旧宿主会只发第一个对象")

    def test_single_id_also_uses_batch_var(self):
        """批量通路一律用复数变量（含只有一个对象）：旧宿主缺变量即 fail closed。"""
        env = self._env(subject_ids=[COMP_ID])
        self.assertEqual(env["MUP_SEND_SUBJECTS"], COMP_ID)
        self.assertNotIn("MUP_SEND_SUBJECT", env)

    def test_blank_ids_fall_back_to_legacy(self):
        env = self._env(subject_ids=["", "   "])
        self.assertEqual(env["MUP_SEND_SUBJECT"], COMP_ID)
        self.assertNotIn("MUP_SEND_SUBJECTS", env)

    def test_priority_written_to_batch_env(self):
        self.assertEqual(self._env(priority="high")["MUP_SEND_PRIORITY"], "HIGH")
        self.assertEqual(self._env()["MUP_SEND_PRIORITY"], "MEDIUM")


class TestBatchFlow(unittest.TestCase):
    """run_send_batch：逐对象预检、红线 10d 跳过、fail-closed、一个宿主进程。"""

    def test_one_host_process_for_all_subjects(self):
        events = []
        receipt = _run_batch([COMP_ID, CFD2_COMP_ID],
                             on_event=lambda payload: events.append(payload))
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(receipt["reason"], "success")
        self.assertEqual(receipt["requested"], [COMP_ID, CFD2_COMP_ID])
        self.assertEqual(receipt["sent"], [COMP_ID, CFD2_COMP_ID])
        rows = receipt["subjects"]
        self.assertEqual([row["subjectId"] for row in rows],
                         [COMP_ID, CFD2_COMP_ID],
                         "result 事件必须逐对象回报（状态卡按 subjectId 上色）")
        self.assertEqual(receipt["elevation"]["ok"], True,
                         "同一 Case 的 CFD 共享一个高程父对象")
        # 批量变量真的传给了宿主：subject 事件带 index/subjectId
        subjects = [ev for ev in events if ev.get("event") == "subject"]
        self.assertEqual([ev.get("subjectId") for ev in subjects],
                         [COMP_ID, CFD2_COMP_ID])
        stage = [ev for ev in events if ev.get("event") == "stage"][0]
        self.assertTrue(stage["envSeen"]["MUP_SEND_SUBJECTS"])
        self.assertFalse(stage["envSeen"]["MUP_SEND_SUBJECT"])

    def test_already_has_results_is_skipped_not_error(self):
        receipt = _run_batch(
            [COMP_ID, CFD2_COMP_ID],
            query=_two_cfd_query({CFD2_SUB_ID: 3}))
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["sent"], [COMP_ID])
        self.assertEqual(receipt["skipped"],
                         [{"subject": CFD2_COMP_ID,
                           "reason": "already_has_results"}])
        self.assertEqual([row["subjectId"] for row in receipt["subjects"]],
                         [COMP_ID])

    def test_all_already_has_results_nothing_to_send(self):
        receipt = _run_batch(
            [COMP_ID, CFD2_COMP_ID],
            query=_two_cfd_query({CFD_SUB_ID: 1, CFD2_SUB_ID: 1}),
            host_cmd=[sys.executable, "-c", "raise SystemExit(99)"])
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["reason"], "nothing_to_send")
        self.assertEqual(receipt["sent"], [])
        self.assertEqual(len(receipt["skipped"]), 2)
        self.assertIsNone(receipt["host"]["logPath"],
                          "全部跳过时不得拉起宿主进程")

    def test_one_preflight_failure_sends_nothing(self):
        def _query(db, sql):
            if "FROM dbo.ComputationObject co JOIN dbo.CFD cfd" in sql:
                if CFD2_COMP_ID in sql:
                    return []          # 第二个对象不在该 Case 下
                return [[COMP_ID, "CFD 45度", "45", "2", CFD_SUB_ID]]
            return _two_cfd_query({})(db, sql)

        receipt = _run_batch([COMP_ID, CFD2_COMP_ID], query=_query,
                             host_cmd=[sys.executable, "-c", "raise SystemExit(99)"])
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["reason"], "preflight_failed")
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["sent"], [],
                         "任一对象预检失败必须整体 fail-closed（一个 Add 都不做）")
        self.assertIsNone(receipt["host"]["logPath"])

    def test_dry_run_reports_without_host(self):
        receipt = _run_batch([COMP_ID, CFD2_COMP_ID], mode=msh.MODE_DRY_RUN,
                             host_cmd=[sys.executable, "-c", "raise SystemExit(99)"])
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["reason"], "success")
        self.assertIsNone(receipt["host"]["logPath"])

    def test_subjects_deduplicated_case_insensitively(self):
        receipt = _run_batch([COMP_ID, COMP_ID.upper(), CFD2_COMP_ID],
                             mode=msh.MODE_DRY_RUN)
        self.assertEqual(receipt["requested"], [COMP_ID, CFD2_COMP_ID])

    def test_empty_subjects_rejected(self):
        with self.assertRaises(ValueError):
            _run_batch(["", "  "])

    def test_failed_subject_makes_receipt_not_ok(self):
        receipt = _run_batch(
            [COMP_ID, CFD2_COMP_ID],
            env_extra={"FAKE_RESULT": json.dumps({
                "subjects": [
                    {"subjectId": COMP_ID, "ok": True, "finalStatus": 9},
                    {"subjectId": CFD2_COMP_ID, "ok": False, "finalStatus": 6},
                ]})})
        self.assertFalse(receipt["ok"])
        self.assertTrue(receipt["warnings"], receipt)

class TestHostSourceContracts(unittest.TestCase):
    """MUP 1.10.1 的反射契约：错了内网就静默退化（这里用源码钉住，跑不了真 DLL）。"""

    def setUp(self):
        with io.open(msh._HOST_SRC, encoding="utf-8") as f:
            self.src = f.read()

    def test_credentials_setter_uses_non_public_setter(self):
        # MTDFileModel.dll: set_Credentials 是 internal（mdAssem=True），
        # 无参 GetSetMethod() 只找 public setter，会返回 null。
        self.assertIn("GetSetMethod(true)", self.src)
        self.assertNotIn("credProp.SetValue", self.src)

    def test_reads_split_ftp_user_variable(self):
        # MUP 原生 vault URI 只有 protocol://host[:port]，用户名分开给。
        self.assertIn('"MUP_SEND_FTP_USER"', self.src)

    def test_option_gate_accepts_separate_ftp_user(self):
        # LoadOptions 的预检必须先认 MUP_SEND_FTP_USER；否则纯 host URI 在
        # 进 BuildVault 之前就以 ConfigError 退出（真机复现过）。
        flat = " ".join(self.src.split())
        self.assertIn(
            "String.IsNullOrEmpty(v.UserInfo) && String.IsNullOrEmpty(_o.FtpUser)",
            flat)

    def test_wra_unfinished_check_treats_empty_error_code_as_success(self):
        # 内网 2026-11-30：实库算完的 CFD 是 ExecutionStatus=2 + ErrorCode=''（空串）。
        # 旧谓词 `o.ErrorCode IS NOT NULL` 把空串当错误 → 16/16 全判未完成 →
        # 「发送综合」被宿主前置检查整单挡下。空串必须按无错误处理（与 Python
        # mup_compute_wait._error_state 的 strip 口径一致）。
        flat = " ".join(self.src.split())
        self.assertIn("NULLIF(LTRIM(RTRIM(o.ErrorCode)),N'') IS NOT NULL", flat)
        self.assertNotIn("o.ExecutionStatus<>2 OR o.ErrorCode IS NOT NULL", flat)


class TestHostBuild(unittest.TestCase):
    """宿主 exe 与 MupSendHost.cs 同版：旧 exe 会让批量发送在运行期神秘失败。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="msh_build_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _paths(self, exe_old=False, make_exe=True):
        src = os.path.join(self.tmp, "Host.cs")
        bat = os.path.join(self.tmp, "build.bat")
        exe = os.path.join(self.tmp, "Host.exe")
        self._write(src, "class X { class Y { } }")
        self._write(bat, "@copy /y \"{}\" \"{}\" >nul".format(src, exe))
        if make_exe:
            self._write(exe, "old")
        if exe_old:
            past = time.time() - 3600
            os.utime(exe, (past, past))
        return exe, src, bat

    @staticmethod
    def _write(path, text):
        with io.open(path, "w", encoding="utf-8") as f:
            f.write(text + "\n")

    def test_up_to_date_skips_build(self):
        exe, src, bat = self._paths(exe_old=True)
        os.utime(exe, None)  # 比源码新
        rec = msh._ensure_host_exe(exe, src, bat)
        self.assertFalse(rec["rebuilt"])
        self.assertEqual(rec["reason"], "up_to_date")

    def test_missing_exe_is_built(self):
        exe, src, bat = self._paths(make_exe=False)
        rec = msh._ensure_host_exe(exe, src, bat)
        self.assertTrue(rec["rebuilt"], rec)
        self.assertTrue(os.path.isfile(exe))

    def test_old_exe_is_rebuilt(self):
        exe, src, bat = self._paths(exe_old=True)
        rec = msh._ensure_host_exe(exe, src, bat)
        self.assertTrue(rec["rebuilt"], rec)
        with io.open(exe, encoding="utf-8") as f:
            self.assertIn("class X", f.read())

    def test_missing_source_does_not_build(self):
        rec = msh._ensure_host_exe(os.path.join(self.tmp, "nope.exe"),
                                   os.path.join(self.tmp, "nope.cs"),
                                   os.path.join(self.tmp, "nope.bat"))
        self.assertFalse(rec["rebuilt"])
        self.assertEqual(rec["reason"], "source_missing")

    def test_custom_host_exe_is_trusted_as_is(self):
        rec = msh.ensure_host_exe(os.path.join(self.tmp, "custom.exe"))
        self.assertFalse(rec["rebuilt"])
        self.assertEqual(rec["reason"], "custom_path")

    def test_build_failure_is_reported_not_swallowed(self):
        exe, src, bat = self._paths(exe_old=True)
        self._write(bat, "@echo csc exploded\nexit /b 1")
        with self.assertRaises(RuntimeError) as ctx:
            msh._ensure_host_exe(exe, src, bat)
        self.assertIn("宿主编译失败", str(ctx.exception))

    def test_prepare_host_cmd_reports_build_failure(self):
        receipt = {"host": {"exe": None}, "warnings": []}
        warnings = []
        boom = RuntimeError("宿主编译失败（build.bat）：csc exploded")
        with mock.patch.object(msh, "ensure_host_exe", side_effect=boom):
            cmd, error = msh._prepare_host_cmd(None, os.path.join(self.tmp, "x.exe"),
                                               receipt, warnings)
        self.assertIsNone(cmd)
        self.assertIn("csc exploded", error)
        self.assertEqual(receipt["reason"], "host_build_failed")
        self.assertIn("csc exploded", warnings[0])


class TestHpcTlsGate(unittest.TestCase):
    """内网自签 HPC 证书：真发前拦下，别让整批对象提交后才全灭。"""

    def _conn(self):
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        return conn

    def test_non_https_is_not_probed(self):
        result = msh.probe_hpc_tls("http://hpc.example.com")
        self.assertFalse(result["applicable"])
        self.assertIsNone(result["trusted"])

    def test_missing_hostname_is_inconclusive(self):
        result = msh.probe_hpc_tls("https://")
        self.assertTrue(result["applicable"])
        self.assertIsNone(result["trusted"])

    def test_self_signed_is_untrusted(self):
        import ssl
        ctx = mock.MagicMock()
        bad = ssl.SSLCertVerificationError(1, "certificate verify failed")
        bad.verify_message = "self-signed certificate"
        ctx.wrap_socket.side_effect = bad
        with mock.patch("ssl.create_default_context", return_value=ctx), \
                mock.patch("socket.create_connection", return_value=self._conn()):
            result = msh.probe_hpc_tls("https://10.102.96.64")
        self.assertTrue(result["applicable"])
        self.assertFalse(result["trusted"])
        self.assertIn("self-signed", result["detail"])

    def test_trusted_certificate_passes(self):
        ctx = mock.MagicMock()
        with mock.patch("ssl.create_default_context", return_value=ctx), \
                mock.patch("socket.create_connection", return_value=self._conn()):
            result = msh.probe_hpc_tls("https://hpc.example.com")
        self.assertTrue(result["applicable"])
        self.assertTrue(result["trusted"])

    def test_unreachable_is_inconclusive(self):
        with mock.patch("socket.create_connection", side_effect=OSError("no route")):
            result = msh.probe_hpc_tls("https://hpc.example.com")
        self.assertTrue(result["applicable"])
        self.assertIsNone(result["trusted"])
        self.assertIn("探测未完成", result["detail"])

    def test_untrusted_fails_closed_before_host_starts(self):
        fake = {"applicable": True, "trusted": False,
                "detail": "self-signed certificate"}
        with mock.patch.object(msh, "probe_hpc_tls", return_value=fake):
            receipt = _run_batch([COMP_ID],
                                 host_cmd=[sys.executable, "-c", "raise SystemExit(99)"])
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], "tls_untrusted")
        self.assertFalse(receipt["ok"])
        self.assertFalse(receipt["dispatched"], "没拉起宿主就不算派发（可自动回滚）")
        self.assertIsNone(receipt["host"]["startedAt"], "宿主不得被拉起")
        self.assertFalse(receipt["host"].get("build"), "也不该走到编译宿主")
        self.assertTrue(any("跳过 TLS 校验" in w for w in receipt["warnings"]))

    def test_trusted_proceeds_to_host(self):
        fake = {"applicable": True, "trusted": True, "detail": "证书被本机信任"}
        with mock.patch.object(msh, "probe_hpc_tls", return_value=fake):
            receipt = _run_batch([COMP_ID])
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(receipt["host"]["tls"]["trusted"])

    def test_insecure_tls_skips_probe(self):
        with mock.patch.object(msh, "probe_hpc_tls",
                               side_effect=AssertionError("不应探测")):
            receipt = _run_batch([COMP_ID],
                                 env_extra={"MUP_SEND_INSECURE_TLS": "1"})
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(receipt["host"]["tls"]["skipped"])

    def test_dry_run_does_not_probe(self):
        with mock.patch.object(msh, "probe_hpc_tls",
                               side_effect=AssertionError("只读模式不应探测")):
            receipt = _run_batch([COMP_ID], mode=msh.MODE_DRY_RUN)
        self.assertTrue(receipt["ok"])


class TestHostErrorExcerpt(unittest.TestCase):
    def test_picks_tls_lines_from_host_log(self):
        tmp = tempfile.mkdtemp(prefix="msh_log_")
        try:
            path = os.path.join(tmp, "host.log")
            with io.open(path, "w", encoding="utf-8") as f:
                f.write("start[0] target=elevation ok=True\n")
                f.write("poll status=2\n")
                f.write("Start failed: System.Net.WebException: 未能为 SSL/TLS "
                        "安全通道建立信任关系\n")
                f.write("TERMINAL FAILURE: 16 of 16 subject(s) did not finish Ok\n")
                f.write("unrelated tail line\n")
            excerpt = msh._host_error_excerpt(path)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertTrue(any("SSL/TLS" in line for line in excerpt))
        self.assertTrue(any("TERMINAL FAILURE" in line for line in excerpt))
        self.assertFalse(any("unrelated" in line for line in excerpt))

    def test_missing_log_is_empty(self):
        self.assertEqual(msh._host_error_excerpt(os.path.join("Z:/nope", "x.log")), [])
        self.assertEqual(msh._host_error_excerpt(None), [])


# ---------------------------------------------------------------------------
# P0-3：等待宿主期间可取消（「停止全链构建」）
# ---------------------------------------------------------------------------
class TestSpawnDetached(unittest.TestCase):
    """跳过等待 Mapping 的后台派发：独立进程、口令不进 argv、立即返回。"""

    def test_cli_argv_carries_no_secret_and_returns_pid(self):
        captured = {}

        class _Proc:
            pid = 4321

        def _popen(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            captured["kwargs"] = kwargs
            return _Proc()

        tmp = tempfile.mkdtemp(prefix="msh_detach_")
        try:
            with mock.patch.object(msh.subprocess, "Popen", side_effect=_popen):
                record = msh.spawn_detached(
                    "wra", db="MUPLocalDb_x_verify", case="CASE-GUID",
                    subject="SUBJECT-GUID", login="tester",
                    log_path=os.path.join(tmp, "host.log"),
                    receipt_path=os.path.join(tmp, "receipt.json"),
                    timeout_min=5, poll_seconds=2, insecure_tls=True,
                    grace_seconds=0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(record["pid"], 4321)
        self.assertEqual(record["receipt"],
                         os.path.join(tmp, "receipt.json"))
        cmd = captured["cmd"]
        self.assertEqual(cmd[2], "wra", "CLI 用子命令，不是 --kind")
        self.assertIn("--apply", cmd)
        self.assertIn("--receipt", cmd)
        self.assertIn("--insecure-tls", cmd)
        joined = " ".join(cmd).lower()
        for word in ("password", "pwd", "secret"):
            self.assertNotIn(word, joined)
        env = captured["kwargs"]["env"]
        self.assertIsInstance(env, dict)
        self.assertIsNotNone(captured["kwargs"]["stdout"])

    def _spawn_with_wait(self, wait_side_effect):
        class _Proc:
            pid = 4321

            def wait(self, timeout=None):
                if isinstance(wait_side_effect, Exception):
                    raise wait_side_effect
                return wait_side_effect

        tmp = tempfile.mkdtemp(prefix="msh_detach_")
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.object(msh.subprocess, "Popen", return_value=_Proc()):
            return msh.spawn_detached(
                "wra", db="MUPLocalDb_x_verify", case="CASE-GUID",
                subject="SUBJECT-GUID", login="tester",
                log_path=os.path.join(tmp, "host.log"),
                receipt_path=os.path.join(tmp, "receipt.json"),
                grace_seconds=2)

    def test_immediate_nonzero_exit_is_reported_as_exited(self):
        """拉起成功 ≠ 已派发：秒退必须如实交回，调用方不能记 dispatched。"""
        record = self._spawn_with_wait(2)
        self.assertEqual(record["status"], "exited")
        self.assertEqual(record["exit_code"], 2)

    def test_surviving_grace_window_has_no_exit_status(self):
        record = self._spawn_with_wait(msh.subprocess.TimeoutExpired("x", 2))
        self.assertNotIn("status", record)
        self.assertNotIn("exit_code", record)


class TestSpawnHostCancel(unittest.TestCase):
    def test_default_behavior_unchanged(self):
        tmp = tempfile.mkdtemp(prefix="msh_spawn_")
        try:
            code, timed_out = msh._spawn_host(
                [sys.executable, "-c", "raise SystemExit(5)"],
                dict(os.environ), os.path.join(tmp, "h.log"), 20)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(code, 5)
        self.assertFalse(timed_out)

    def test_cancel_terminates_process_and_reports(self):
        """cancel_check 命中 → 立即 terminate，返回 (None, False) 且 box 标记取消。"""
        event = threading.Event()
        box = {}
        timer = threading.Timer(0.3, event.set)
        tmp = tempfile.mkdtemp(prefix="msh_cancel_")
        try:
            timer.start()
            started = time.monotonic()
            code, timed_out = msh._spawn_host(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                dict(os.environ), os.path.join(tmp, "h.log"), 20,
                cancel_check=event.is_set, cancel_box=box)
            elapsed = time.monotonic() - started
        finally:
            timer.cancel()
            event.set()
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIsNone(code)
        self.assertFalse(timed_out, "用户取消不能被误报成超时")
        self.assertTrue(box.get("cancelled"))
        self.assertLess(elapsed, 5.0, "取消后必须在数秒内终止子进程（sleep 30 本会超时）")


class TestBatchCancel(unittest.TestCase):
    def test_cancel_during_host_wait_builds_cancelled_receipt(self):
        event = threading.Event()
        timer = threading.Timer(0.3, event.set)
        try:
            timer.start()
            receipt = _run_batch([COMP_ID], env_extra={"FAKE_SLEEP": "30"},
                                 cancel_check=event.is_set)
        finally:
            timer.cancel()
            event.set()
        self.assertTrue(receipt.get("cancelled"))
        self.assertFalse(receipt["ok"])
        self.assertIsNone(receipt["exitCode"])
        self.assertEqual(receipt["reason"], "cancelled_by_user")
        # 进程确实拉起过：已提交作业可能仍在集群运行，不能当成「未派发」去回滚。
        self.assertTrue(receipt["dispatched"])
        self.assertTrue(any("用户停止" in w for w in receipt["warnings"]))
        self.assertTrue(any("可能仍在集群运行" in w for w in receipt["warnings"]))
        # 已产生的 subject 事件照常保留（事实不因取消而丢）。
        self.assertTrue(receipt["subjects"])


if __name__ == "__main__":
    unittest.main()
