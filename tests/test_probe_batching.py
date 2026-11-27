# encoding: utf-8
"""run_sql_many / run_probes_batched：合并只读探针的进程开销，语义与逐条完全一致。"""

from __future__ import annotations

import subprocess as _subprocess
import tempfile
from pathlib import Path
from unittest import mock

import openpyxl
import pytest

import mup_excel_build as eb
import mup_sql
import mup_section_readiness as sr


class _FakeProc:
    def __init__(self, stdout=b"", stderr=b"", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _sqlcmd_backend(monkeypatch):
    monkeypatch.delenv("MUP_SQL_BACKEND", raising=False)
    monkeypatch.setattr(mup_sql, "sqlcmd_path", lambda: "sqlcmd.exe")


class TestRunSqlMany:
    def test_batch_payload_has_lock_timeout_and_sentinels(self, monkeypatch):
        _sqlcmd_backend(monkeypatch)
        seen = {}

        def fake_run(command, **kwargs):
            payload = kwargs["input"].decode("utf-8")
            seen["payload"] = payload
            token = payload.split("N'", 1)[1].split("-0'", 1)[0]
            # 真实 sqlcmd 顺序：本语句的结果行在前，哨兵在后
            lines = ["5", "%s-0" % token, "0", "%s-1" % token]
            return _FakeProc(stdout="\r\n".join(lines).encode("utf-8"))

        with mock.patch.object(_subprocess, "run", side_effect=fake_run):
            ok, outs, err = mup_sql.run_sql_many("MUPLocalDb_verify",
                                                 ["SELECT COUNT(*) FROM A;",
                                                  "SELECT COUNT(*) FROM B;"])
        assert ok and err == ""
        assert outs == ["5", "0"]
        payload = seen["payload"]
        assert payload.startswith("SET LOCK_TIMEOUT")
        assert "SET NOCOUNT ON;" in payload
        assert payload.count("MUPBATCH") == 2, "每条语句后各一个哨兵"
        assert "SELECT COUNT(*) FROM A;" in payload
        assert "SELECT COUNT(*) FROM B;" in payload

    def test_rows_before_sentinel_belong_to_that_statement(self, monkeypatch):
        """钉住真实 sqlcmd 的输出顺序：行在哨兵前；哨兵 i 之后开始第 i+1 条。

        2026-11-27 真机跑出的 off-by-one：把 current 设为 index（而不是 index+1）
        会把下一条的计数记到上一条名下，探针会拿错计数判 ready/missing。
        """
        _sqlcmd_backend(monkeypatch)

        def fake_run(command, **kwargs):
            payload = kwargs["input"].decode("utf-8")
            token = payload.split("N'", 1)[1].split("-0'", 1)[0]
            stdout = "A1\r\nA2\r\n%s-0\r\nB1\r\n%s-1\r\n" % (token, token)
            return _FakeProc(stdout=stdout.encode("utf-8"))

        with mock.patch.object(_subprocess, "run", side_effect=fake_run):
            ok, outs, err = mup_sql.run_sql_many(
                "MUPLocalDb_verify", ["SELECT a;", "SELECT b;"])
        assert ok and err == ""
        assert outs == ["A1\nA2", "B1"]

    def test_aborted_batch_reports_failure_not_empty_results(self, monkeypatch):
        # -b 在第二条出错处中止：第一条的结果与它的哨兵已输出、第二条没有哨兵
        # ⇒ 整体 ok=False，不能把「没跑到」当成空计数交给探针。
        _sqlcmd_backend(monkeypatch)

        def fake_run(command, **kwargs):
            payload = kwargs["input"].decode("utf-8")
            token = payload.split("N'", 1)[1].split("-", 1)[0]
            return _FakeProc(stdout=("5\r\nMUPBATCH" + token.split("MUPBATCH")[-1]
                                     + "-0\r\n").encode("utf-8"),
                             stderr=b"Msg 208, Level 16, Invalid object name",
                             returncode=1)

        with mock.patch.object(_subprocess, "run", side_effect=fake_run):
            ok, outs, err = mup_sql.run_sql_many(
                "MUPLocalDb_verify", ["SELECT 1;", "SELECT * FROM Missing;"])
        assert not ok
        assert outs[0] == "5"
        assert outs[1] == ""
        assert "Invalid object name" in err

    def test_dotnet_backend_falls_back_to_one_process_per_statement(self, monkeypatch):
        monkeypatch.setenv("MUP_SQL_BACKEND", "dotnet")
        calls = []

        def fake_run(command, **kwargs):
            calls.append(kwargs["input"].decode("utf-8"))
            return _FakeProc(stdout=("\n%d" % len(calls)).encode("utf-8"))

        with mock.patch.object(_subprocess, "run", side_effect=fake_run):
            ok, outs, err = mup_sql.run_sql_many("MUPLocalDb_verify",
                                                 ["SELECT 1;", "SELECT 2;"])
        assert ok and err == ""
        assert len(calls) == 2, "dotnet 只读第一个结果集 ⇒ 退化为逐条"
        assert outs == ["1", "2"]

    def test_empty_statement_list_needs_no_process(self, monkeypatch):
        def explode(*_args, **_kwargs):
            raise AssertionError("空批不应启动子进程")

        with mock.patch.object(_subprocess, "run", side_effect=explode):
            ok, outs, err = mup_sql.run_sql_many("MUPLocalDb_verify", [])
        assert ok and outs == [] and err == ""

    def test_row_that_looks_like_sentinel_prefix_is_kept(self, monkeypatch):
        # 只有 "<token>-<十进制>" 才是哨兵；数据行里的相似文本必须原样保留
        _sqlcmd_backend(monkeypatch)
        captured = {}

        def fake_run(command, **kwargs):
            payload = kwargs["input"].decode("utf-8")
            token = payload.split("N'", 1)[1].split("-0'", 1)[0]
            stdout = "%s-0x not a sentinel\r\n7\r\n%s-0\r\n" % (token, token)
            captured["token"] = token
            return _FakeProc(stdout=stdout.encode("utf-8"))

        with mock.patch.object(_subprocess, "run", side_effect=fake_run):
            ok, outs, err = mup_sql.run_sql_many("MUPLocalDb_verify", ["SELECT 1;"])
        assert ok
        assert outs[0].splitlines() == ["%s-0x not a sentinel" % captured["token"], "7"]


class TestRunProbesBatched:
    @staticmethod
    def _install_probe(monkeypatch, name="fake_site_count"):
        spec = sr._atomic("假计数", "test", "SELECT COUNT(*) FROM T WHERE Name={site};",
                          scope="site")
        monkeypatch.setitem(sr.PROBES, name, spec)
        return name

    def test_results_match_sequential_and_one_batch_call(self, monkeypatch):
        name = self._install_probe(monkeypatch)
        targets = [(name, "A", None), (name, "B", None), (name, "A", None)]

        def query_rows(_db, sql):
            return [["5"]] if "N'A'" in sql else [["0"]]

        batch_calls = []

        def query_many(_db, statements):
            batch_calls.append(list(statements))
            return [query_rows(_db, sql) for sql in statements]

        sequential = [sr.run_probe(query_rows, "db", n, s, params=p)
                      for n, s, p in targets]
        batched = sr.run_probes_batched(query_rows, query_many, "db", targets)
        assert [[r["status"] for r in group] for group in sequential] == \
               [[r["status"] for r in group] for group in batched]
        assert [[r["count"] for r in group] for group in sequential] == \
               [[r["count"] for r in group] for group in batched]
        assert len(batch_calls) == 1, "全部探针只应触发一次批量执行"
        assert len(batch_calls[0]) == 2, "A/B 两条不同 SQL；重复的 A 目标去重"

    def test_batch_failure_falls_back_to_sequential_reads(self, monkeypatch):
        name = self._install_probe(monkeypatch)
        targets = [(name, "A", None), (name, "B", None)]
        reads = []

        def query_rows(_db, sql):
            reads.append(sql)
            return [["5"]] if "N'A'" in sql else [["0"]]

        def query_many(_db, _statements):
            raise RuntimeError("批量通道不可用")

        groups = sr.run_probes_batched(query_rows, query_many, "db", targets)
        assert [g[0]["status"] for g in groups] == ["ready", "missing"]
        assert len(reads) == 2, "回退后每个目标各读一次"

    def test_unknown_probe_and_none_scope_do_not_need_sql(self, monkeypatch):
        # 未知探针名 / scope="none" 在两次遍历里都应得到同一结果，且不触发批量 SQL
        monkeypatch.setitem(sr.PROBES, "fake_noop", sr._atomic("无操作", "test", None,
                                                               scope="none"))

        def query_rows(*_args):
            raise AssertionError("这些探针不需要读库")

        queries = []

        def query_many(_db, statements):
            queries.append(list(statements))
            return []

        targets = [("fake_noop", None, None), ("not_a_probe", None, None)]
        groups = sr.run_probes_batched(query_rows, query_many, "db", targets)
        assert [g[0]["status"] for g in groups] == ["ready", "unknown"]
        assert queries == []

    def test_file_probe_uses_params_and_never_hits_sql(self, monkeypatch):
        monkeypatch.setitem(sr.PROBES, "fake_files", {
            "label": "文件", "owner": "test", "sql": None, "scope": "none",
            "boundary": "", "gui_only": False, "soft": False, "kind": "files",
            "check": lambda params: ("ready", 6, ""), "params_required": (),
            "check_counter": None, "count_is_bad": False})

        def query_many(_db, statements):
            raise AssertionError("文件探针不应进批量 SQL")

        targets = [("fake_files", None, {"x": 1}) for _ in range(3)]
        groups = sr.run_probes_batched(lambda *_: [], query_many, "db", targets)
        assert [[r["status"] for r in g] for g in groups] == [["ready"]] * 3

    def test_preflight_uses_one_batch_and_matches_sequential_exactly(self, monkeypatch):
        """preflight 的全部探针只走一次批量，结果与逐条路径逐字相同。"""
        monkeypatch.setitem(sr.PROBES, "batch_dep_rows", sr._atomic(
            "前置对象", "dep", "SELECT COUNT(*) FROM Dep WHERE Name={site};",
            scope="site", boundary="dep-boundary"))
        monkeypatch.setitem(sr.PROBES, "batch_ready_rows", sr._atomic(
            "输入对象", "ready", "SELECT COUNT(*) FROM Ready WHERE Name={site};",
            scope="site", boundary="ready-boundary"))
        monkeypatch.setitem(sr.PROBES, "batch_soft_rows", sr._atomic(
            "软判据", "soft", "SELECT COUNT(*) FROM Soft WHERE Name={site};",
            scope="site", soft=True, boundary="soft-boundary"))
        monkeypatch.setitem(sr.PROBES, "batch_global_rows", sr._atomic(
            "全局对象", "global", "SELECT COUNT(*) FROM GlobalTable;"))
        monkeypatch.setitem(sr.PROBES, "batch_files_ready", {
            "label": "文件", "owner": "file", "sql": None, "scope": "none",
            "boundary": "", "gui_only": False, "soft": False, "kind": "files",
            "check": lambda _params: ("ready", 1, ""), "params_required": (),
            "check_counter": None, "count_is_bad": False})
        monkeypatch.setitem(sr.PROBES, "batch_missing_params", sr._atomic(
            "缺参", "params", "SELECT COUNT(*) FROM Params WHERE Name={analysis};",
            scope="params", params_required=("analysis",)))
        monkeypatch.setitem(sr.COMPOSITE_PROBES, "batch_composite", [
            "batch_global_rows", "batch_soft_rows"])
        monkeypatch.setitem(sr.COMPOSITE_PROBES, "batch_repeated", [
            "batch_ready_rows", "batch_global_rows"])

        manifest = {"sections": {
            "dep": {"title": "依赖板块", "outputProbe": "batch_dep_rows"},
            "ready": {"title": "就绪板块", "outputProbe": "batch_ready_rows",
                      "readyProbe": "batch_ready_rows"},
            "soft": {"title": "软板块", "readyProbe": "batch_soft_rows"},
            "global": {"title": "全局板块", "readyProbe": "batch_global_rows"},
            "unknown": {"title": "未知探针板块", "readyProbe": "not_a_probe"},
            "files": {"title": "文件板块", "readyProbe": "batch_files_ready"},
            "params": {"title": "缺参板块", "readyProbe": "batch_missing_params"},
            "downstream": {
                "title": "下游板块",
                "dependsOn": ["dep", "global", "missing_section"],
                "readyProbe": "batch_composite",
            },
            "repeat": {
                "title": "重复板块",
                "dependsOn": ["ready"],
                "readyProbe": "batch_repeated",
            },
        }}
        keys = ["repeat", "downstream", "dep", "ready", "soft", "global",
                "unknown", "files", "params"]
        titles = {key: spec["title"] for key, spec in manifest["sections"].items()}
        values = {
            "Dep": {"A": 1, "B": 0},
            "Ready": {"A": 0, "B": 2},
            "Soft": {"A": 0, "B": 1},
            "GlobalTable": {"A": 0, "B": 1},
        }

        def query_rows(_db, sql):
            table = next(name for name in values if name in sql)
            site = "B" if "N'B'" in sql else "A"
            return [[str(values[table][site])]]

        batch_calls = []

        def query_many(_db, statements):
            batch_calls.append(list(statements))
            return [query_rows(_db, sql) for sql in statements]

        sequential = sr.preflight_sections(
            manifest, keys, "db", "A", query_rows, titles=titles)
        batched = sr.preflight_sections(
            manifest, keys, "db", "A", query_rows, titles=titles,
            query_many=query_many)
        assert batched == sequential
        assert len(batch_calls) == 1
        statements = batch_calls[0]
        assert statements == list(dict.fromkeys(statements)), "批量语句不得重复"

        sequential_sql = []

        def recording_rows(_db, sql):
            sequential_sql.append(sql)
            return query_rows(_db, sql)

        sr.preflight_sections(
            manifest, keys, "db", "A", recording_rows, titles=titles)
        assert len(sequential_sql) == 9
        assert len(statements) == 4
        assert statements == list(dict.fromkeys(sequential_sql))

    def test_preflight_batch_failure_falls_back_in_original_order(self, monkeypatch):
        monkeypatch.setitem(sr.PROBES, "batch_a_rows", sr._atomic(
            "A", "a", "SELECT COUNT(*) FROM A WHERE Name={site};", scope="site"))
        monkeypatch.setitem(sr.PROBES, "batch_b_rows", sr._atomic(
            "B", "b", "SELECT COUNT(*) FROM B WHERE Name={site};", scope="site"))
        manifest = {"sections": {
            "a": {"title": "A", "outputProbe": "batch_a_rows"},
            "b": {"title": "B", "dependsOn": ["a"], "readyProbe": "batch_b_rows"},
        }}
        reads = []

        def query_rows(_db, sql):
            reads.append(sql)
            return [["1" if "FROM A" in sql else "0"]]

        def query_many(_db, _statements):
            raise RuntimeError("批量通道不可用")

        sequential = sr.preflight_sections(
            manifest, ["b"], "db", "S", query_rows)
        batched = sr.preflight_sections(
            manifest, ["b"], "db", "S", query_rows, query_many=query_many)
        assert batched == sequential
        assert len(reads) == 4
        assert reads == [reads[0], reads[1], reads[0], reads[1]], \
            "回退后应按原目标顺序逐条重跑"

    def test_preflight_without_sql_never_calls_query_many(self, monkeypatch):
        monkeypatch.setitem(sr.PROBES, "batch_files_ready", {
            "label": "文件", "owner": "file", "sql": None, "scope": "none",
            "boundary": "", "gui_only": False, "soft": False, "kind": "files",
            "check": lambda _params: ("ready", 1, ""), "params_required": (),
            "check_counter": None, "count_is_bad": False})
        monkeypatch.setitem(sr.PROBES, "batch_missing_params", sr._atomic(
            "缺参", "params", "SELECT COUNT(*) FROM T WHERE Name={analysis};",
            scope="params", params_required=("analysis",)))
        manifest = {"sections": {
            "noop": {"title": "空", "readyProbe": "none"},
            "unknown": {"title": "未知", "readyProbe": "not_a_probe"},
            "files": {"title": "文件", "readyProbe": "batch_files_ready"},
            "params": {"title": "缺参", "readyProbe": "batch_missing_params"},
        }}

        def query_rows(*_args):
            raise AssertionError("这些检查不应读库")

        def query_many(*_args):
            raise AssertionError("零 SQL 不应调用批量通道")

        blocking, advisories = sr.preflight_sections(
            manifest, ["noop", "unknown", "files", "params"], "db", "S",
            query_rows, query_many=query_many)
        assert blocking == []
        assert advisories


def _write_minimal_workbook() -> Path:
    headers = {sheet: list(columns) for sheet, columns in eb.SHEET_COLUMNS.items()}
    rows = {
        "project": ["PROJ_BATCH", "private", 39.9042, 116.4074, False],
        "site": ["批次测试站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None],
    }
    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, values in rows.items():
        ws = book.create_sheet(title=sheet)
        ws.append(headers[sheet])
        ws.append(values)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    book.close()
    return Path(handle.name)


def test_run_chain_with_injected_reader_never_uses_default_query_many(monkeypatch):
    """注入读通道是测试/自定义面：生产批量通道绝不能绕过它。"""
    path = _write_minimal_workbook()
    out_dir = Path(tempfile.mkdtemp())
    calls = []

    def explode(*_args, **_kwargs):
        raise AssertionError("注入 query_rows 时不应调用 sr.default_query_many")

    def query_rows(_db, _sql):
        return [["1"]]

    def runner(script, command, work_dir):
        calls.append((script, list(command), Path(work_dir)))
        return {"exit_code": 0, "ok": True, "message": "ok", "code": "ok",
                "issues": [], "data": {}}

    monkeypatch.setattr(sr, "default_query_many", explode)
    try:
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=False, out_dir=out_dir,
            query_rows=query_rows, runner=runner,
            sql_runner=lambda _db, _sql: {"ok": True, "exit_code": 0, "message": ""})
        assert report["ok"], report.get("stopped")
        assert [script for script, _command, _work_dir in calls] == [
            "mup_project_import.py", "mup_site_import.py"]
    finally:
        path.unlink(missing_ok=True)


def test_run_preflight_forwards_optional_batch_channel(monkeypatch):
    """WT_Launcher 的薄封装透传 query_many；缺省仍走逐条通道。"""
    calls = []
    monkeypatch.setitem(sr.PROBES, "run_preflight_rows", sr._atomic(
        "薄封装探针", "test", "SELECT COUNT(*) FROM Thin;"))
    manifest = {"sections": {"thin": {"title": "薄封装",
                                      "readyProbe": "run_preflight_rows"}}}

    def query_rows(_db, _sql):
        calls.append(("rows", _sql))
        return [["0"]]

    def query_many(_db, statements):
        calls.append(("many", list(statements)))
        return [[["0"]] for _ in statements]

    blocking, _advisories = sr.run_preflight(
        manifest, ["thin"], "db", "S", query_rows=query_rows,
        query_many=query_many)
    assert calls == [("many", ["SELECT COUNT(*) FROM Thin;"])]
    assert blocking[0]["probe"] == "run_preflight_rows"

    calls.clear()
    sr.run_preflight(manifest, ["thin"], "db", "S", query_rows=query_rows)
    assert calls == [("rows", "SELECT COUNT(*) FROM Thin;")]
