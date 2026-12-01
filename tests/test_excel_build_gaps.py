# encoding: utf-8
"""excel 编排器剩余缺口收口（G2/G3/G4/G5 数据层）契约测试。

全程 mock：接口调用走注入的 runner，探针读通道走注入的 query_rows，
回滚执行通道走注入的 sql_runner——**不连库、不起子进程、不触 GUI/HASP、不实跑计算**。

四组缺口（2026-11-06 侧审 antigravity §3.2-§3.5，本轮收口）：
  G2 核心容器 sheet 空 + 下游有行 → 静态校验期 fail-closed，不得 skipped 放行；
  G3 每一次接口调用的 rollback.sql 路径全记进 manifest，`--rollback-manifest`
     逆序级联执行；缺文件/执行失败如实报错，不静默；
  G4 mapping 板块在 chain_manifest 里有契约（放 excelOnlySections，理由见该键说明），
     CHAIN 的 section 指过去，既有七步链的预检/降级语义不回归；
  G5 样例工作簿补齐 cfd/synthesis 行：九步全跑、两步写后探针 ready。
"""
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402
import mup_input_contract as nic  # noqa: E402
import mup_section_readiness as sr  # noqa: E402

HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}
SAMPLE_SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]
SAMPLE_PROJECT = ["PROJ_P3", "private", 39.9042, 116.4074, False]
SAMPLE_TERRAIN = ["样例站", "NASADEM30m", None, None, None, None, None, None, None,
                  None, None, None, None, None, None]
SAMPLE_ELEMENT_MAST = ["mast", "M1", 1.0, 2.0, 80.0, "样例站", None, None, None, None,
                       None, None, None]
SAMPLE_WEATHER = ["M1", None, "testMESO", None, None, None, 80.0, 39.9, 116.4, 50.0,
                  "private", None, None]


def _write_book(sheets: dict) -> Path:
    """sheets: {sheet: [row, ...]}；给 [] = 该 sheet 存在但只有表头（G2 的主场景）。"""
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
    """回滚执行桩：自动回滚路径不得连真实库。"""
    return {"ok": True, "exit_code": 0, "message": ""}


def _rows_by_marker(mapping, default=1):
    def _query_rows(db, sql):
        for needle, value in mapping.items():
            if needle in sql:
                return [[str(value)]]
        return [[str(default)]]
    return _query_rows


def _rollback_runner(calls: list, fail_sheet: str = "", written_sheets=()):
    """假接口：成功，并按真接口的习惯把 rollback.sql 落进 work_dir。

    written_sheets 里的 sheet 才「真写了库」（其余是 dry-run 面），rollback.sql 正文
    带 sheet 名，方便回滚侧按内容辨认执行序。fail_sheet 命中的接口返回失败（停链）。
    """
    def _runner(script, command, work_dir):
        calls.append((script, list(command), Path(work_dir)))
        sheet = next((name for name in eb.SHEET_ORDER if name in script), "")
        if fail_sheet and fail_sheet in script:
            return {"exit_code": 3, "ok": False, "message": "接口内部失败（桩）",
                    "code": "verify", "issues": [], "data": {}}
        work_dir.mkdir(parents=True, exist_ok=True)
        if not written_sheets or sheet in written_sheets:
            (work_dir / "rollback.sql").write_text(
                "SET NOCOUNT ON; BEGIN TRANSACTION;\n-- rollback of %s\nDELETE x;\nCOMMIT;\n"
                % sheet, encoding="utf-8")
        return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                "code": "ok", "issues": [], "data": {}}
    return _runner


def _dump_manifest(report: dict, name: str = "excel_build_manifest.json") -> Path:
    """把 run_chain 负载落成磁盘上的 excel_build_manifest.json（--rollback-manifest 的输入）。"""
    out = Path(tempfile.mkdtemp())
    path = out / name
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class TestG2CoreContainerFailClosed(unittest.TestCase):
    """G2：核心容器空位必须在静态校验期拦住，不许 skipped 放行到接口里崩。"""

    def test_empty_project_sheet_with_element_rows_blocks(self):
        path = _write_book({"project": [], "element": [SAMPLE_ELEMENT_MAST]})
        tables, _, base_dirs = eb.parse_workbook(path)
        self.assertIn("project", tables.empty_sheets)
        errors, _ = eb.validate_tables(tables, base_dirs, query_rows=None, db=None)
        hits = [e for e in errors if "核心容器" in e and "project" in e]
        self.assertEqual(len(hits), 1, errors)
        self.assertIn("skipped", hits[0], "报文要把「为什么会放行」说清")

    def test_empty_site_sheet_with_terrain_rows_blocks(self):
        path = _write_book({"site": [], "terrain": [SAMPLE_TERRAIN]})
        tables, _, base_dirs = eb.parse_workbook(path)
        self.assertIn("site", tables.empty_sheets)
        errors, _ = eb.validate_tables(tables, base_dirs, query_rows=None, db=None)
        self.assertTrue([e for e in errors if "核心容器" in e and "site" in e], errors)

    def test_chain_stops_before_any_interface_call(self):
        """fail-closed 的位置：校验期。任何接口子进程都不该被起来（探针也不参与判定）。"""
        calls = []
        path = _write_book({"project": [], "site": [SAMPLE_SITE],
                            "element": [SAMPLE_ELEMENT_MAST]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(9), runner=_rollback_runner(calls))
        self.assertFalse(report["ok"])
        self.assertIn("校验失败", report["stopped"])
        self.assertEqual(calls, [], "校验失败却已经调了接口")
        self.assertTrue([e for e in report["errors"] if "核心容器" in e], report["errors"])
        self.assertEqual(report["rollback_plan"], [])

    def test_site_container_error_names_the_real_crash_point(self):
        """站点容器空 + element 有行：报文要说真崩溃点（接口解析不到 Sites/Cases）。"""
        path = _write_book({"site": [], "element": [SAMPLE_ELEMENT_MAST]})
        tables, _, base_dirs = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, base_dirs, query_rows=None, db=None)
        hits = [e for e in errors if "核心容器" in e]
        self.assertEqual(len(hits), 1, errors)
        self.assertIn("Sites/Cases", hits[0])
        self.assertIn("skipped", hits[0])

    def test_empty_project_sheet_does_not_blame_rows_that_need_nothing(self):
        """空 project sheet 只该出一条「半声明意图」，不该冒充下游崩溃点。

        链上没有接口读 dbo.Projects（mup_site_import.py:10 记「Projects 在本机金样里
        为 0 行，建站不需要」），weather/turbine 也不挂任何容器。把它们写成「要写
        project 板块、不到接口里不崩」就是凭空造出来的假依赖。
        """
        path = _write_book({"project": [], "site": [], "weather": [SAMPLE_WEATHER]})
        tables, _, base_dirs = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, base_dirs, query_rows=None, db=None)
        hits = [e for e in errors if "核心容器" in e]
        self.assertEqual(len(hits), 1, errors)
        self.assertIn("不会产出工程容器", hits[0])
        self.assertIn("本次有行的板块：weather", hits[0])

    def test_absent_container_sheet_still_targets_library_objects(self):
        """sheet 整张缺失 ≠ 空 sheet：只补写库里既有站点的某一步是合法用法。

        侧审 §3.2 的修法不能顺手把既有「单板块补写」用法也拦掉：cfd-only 工作簿
        显式引用库内 DEMO 站（探针 ready）时，链照跑。
        """
        calls = []
        cfd_row = dict(zip(HEADERS["cfd"], ["DEMO"] + [None] * 25))
        cfd_row["directions"] = "10"
        path = _write_book({"cfd": [list(cfd_row.values())]})
        tables, _, base_dirs = eb.parse_workbook(path)
        self.assertEqual(tables.empty_sheets, set())
        errors, _ = eb.validate_tables(tables, base_dirs, query_rows=_fake_rows(2),
                                      db="X_verify")
        self.assertEqual([e for e in errors if "核心容器" in e], [], errors)
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(2), runner=_rollback_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        self.assertIn("mup_cfd_import.py", [script for script, _, _ in calls])

    def test_tif_global_terrain_does_not_need_site_container(self):
        """纯 --tif 全局地形不挂站点：空 site sheet 不该拦它（拦了就是凭空造门）。"""
        with tempfile.TemporaryDirectory() as tmp:
            tif = Path(tmp) / "dem.tif"
            tif.write_bytes(b"II*\x00")
            row = [None, None, str(tif), "地形A", None, None, None, None, None,
                   None, None, None, None, None, None]
            path = _write_book({"site": [], "terrain": [row]})
            tables, _, base_dirs = eb.parse_workbook(path)
            errors, _ = eb.validate_tables(tables, base_dirs, query_rows=None, db=None)
            self.assertEqual([e for e in errors if "核心容器" in e], [], errors)

    def test_all_empty_workbook_adds_no_container_error(self):
        """全空（全部 skipped）：G2 一项都不加。

        既有契约「workbook 没有任何数据行」是独立的一条输入错误（零副作用的簿子
        不该起跑），由 tests/test_project_import_excel.py 钉住；本轮不放宽它，
        G2 也不在上面叠加重复报错。
        """
        path = _write_book({sheet: [] for sheet in eb.SHEET_ORDER})
        tables, _, base_dirs = eb.parse_workbook(path)
        self.assertEqual(tables.empty_sheets, set(eb.SHEET_ORDER))
        errors, _ = eb.validate_tables(tables, base_dirs, query_rows=None, db=None)
        self.assertEqual([e for e in errors if "核心容器" in e], [], errors)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("没有任何数据行", errors[0])

    def test_only_container_rows_run_fine(self):
        """容器自己跑（下游全空）是正常空跑：project+site 两步 ok，其余 skipped。"""
        calls = []
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1),
                              runner=_rollback_runner(calls, written_sheets=("project",
                                                                            "site")))
        self.assertTrue(report["ok"], report["stopped"])
        status = {s["sheet"]: s["status"] for s in report["steps"]}
        self.assertEqual(status["terrain"], "skipped")
        self.assertEqual(status["element"], "skipped")


class TestG3RollbackPlan(unittest.TestCase):
    """G3①：manifest 必须把每一次写库调用的 rollback.sql 路径记全（含 project/site）。"""

    def _three_step_manifest(self, fail_sheet="weather"):
        calls = []
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE],
                            "terrain": [SAMPLE_TERRAIN], "weather": [SAMPLE_WEATHER]})
        out_dir = Path(tempfile.mkdtemp())
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
                              query_rows=_fake_rows(1),
                              runner=_rollback_runner(calls, fail_sheet=fail_sheet),
                              sql_runner=_ok_sql)
        return report, out_dir, calls

    def test_every_completed_call_records_rollback_path(self):
        """前三步成功、第四步失败：三段 rollback.sql 路径按执行顺序在 rollback_plan 里。

        project/site 两个接口的成功负载只报 out_dir、不报 rollback——G3 之前
        manifest 里就是缺的；现在按 out_dir/--out-dir 兜底推导补上。
        """
        report, _out_dir, calls = self._three_step_manifest()
        self.assertFalse(report["ok"])
        self.assertIn("weather", report["stopped"])
        self.assertIn("--rollback-manifest", report["stopped"], "停链报文要指到清理入口")
        plan = report["rollback_plan"]
        # manifest 面：每次调用都留痕（含失败那次，路径如实为 None）
        self.assertEqual([item["sheet"] for item in plan],
                         ["project", "site", "terrain", "weather"], plan)
        for item in plan:
            self.assertEqual(item["mode"], "apply")
            self.assertEqual(item["db"], "MUPLocalDb_x_verify")
            if item["interface_ok"]:
                self.assertTrue(item["sql_path"], item)
                self.assertTrue(Path(item["sql_path"]).is_file(), item)
        self.assertEqual([item["order"] for item in plan], [1, 2, 3, 4], plan)
        self.assertEqual(report["rollback_gaps"], [])
        # 执行面：失败的调用没写库 → 不进逆序序列（否则清理会卡在空路径上）
        segments, gaps = eb.rollback_sequence(report)
        self.assertEqual([item["sheet"] for item in segments],
                         ["project", "site", "terrain"], segments)
        self.assertEqual(gaps, [])
        # 逆序跑三段（第 4 次调用失败，没有可撤的东西）
        seen = []
        result = eb.run_rollback(_dump_manifest(report), sql_runner=lambda db, sql: (
            seen.append(sql), {"ok": True, "exit_code": 0, "message": ""})[1])
        self.assertTrue(result["ok"], result)
        self.assertEqual([item["sheet"] for item in result["segments"]],
                         ["terrain", "site", "project"], result["segments"])
        # steps[].calls 里同步可见（人工读 manifest 的入口不变）
        for step in report["steps"]:
            for call in step.get("calls") or []:
                self.assertIn("rollback", call)

    def test_missing_rollback_artifact_is_recorded_not_silent(self):
        """接口什么都没留下（真出问题时就这样）：如实记 gap，不静默当成可回滚。"""
        calls = []

        def _bare_runner(script, command, work_dir):
            calls.append((script, list(command), Path(work_dir)))
            return {"exit_code": 0, "ok": True, "message": "ok", "code": "ok",
                    "issues": [], "data": {}}
        path = _write_book({"project": [SAMPLE_PROJECT]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=_bare_runner)
        self.assertTrue(report["ok"], report["stopped"])
        self.assertEqual(report["rollback_plan"][0]["sql_path"], None)
        self.assertEqual(len(report["rollback_gaps"]), 1, report["rollback_gaps"])
        self.assertIn("--rollback-manifest", report["rollback_gaps"][0])

    def test_dry_run_calls_record_no_gap(self):
        """dry-run 不写库：没有 rollback.sql 不算缺口（缺口清单只在 apply 模式有意义）。"""
        def _bare_runner(script, command, work_dir):
            return {"exit_code": 0, "ok": True, "message": "dry-run", "code": "ok",
                    "issues": [], "data": {}}
        path = _write_book({"project": [SAMPLE_PROJECT]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=_bare_runner)
        self.assertEqual(report["rollback_gaps"], [])
        self.assertEqual(report["rollback_plan"][0]["mode"], "dry-run")


class TestG3CascadeRollback(unittest.TestCase):
    """G3②：--rollback-manifest 逆序级联执行；缺文件/失败如实报错。"""

    def _write_manifest(self, report, name="excel_build_manifest.json"):
        out = Path(tempfile.mkdtemp())
        path = out / name
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def _plan_report(self, sheets, sqls):
        """构造一份「已按序写库」的 manifest 负载，rollback.sql 内容按 sheet 可辨。"""
        out = Path(tempfile.mkdtemp())
        plan = []
        for order, sheet in enumerate(sheets, start=1):
            work = out / "apply" / "{}-{}".format(sheet, order)
            work.mkdir(parents=True, exist_ok=True)
            sql_path = work / "rollback.sql"
            sql_path.write_text(sqls[sheet], encoding="utf-8")
            plan.append({"order": order, "sheet": sheet, "section": sheet,
                         "mode": "apply", "db": "MUPLocalDb_x_verify",
                         "sql_path": str(sql_path), "exists": True,
                         "interface_ok": True, "auto_rollback": None})
        return {"ok": False, "mode": "apply", "db": "MUPLocalDb_x_verify",
                "excel": "x.xlsx", "errors": [], "warnings": [],
                "steps": [], "stopped": "步骤 {} 失败".format(sheets[-1]),
                "rollback_plan": plan, "rollback_gaps": []}

    def test_rollback_runs_segments_in_reverse_order(self):
        report = self._plan_report(
            ["project", "site", "terrain"],
            {"project": "DELETE FROM dbo.Projects; -- PROJ",
             "site": "DELETE FROM dbo.Cases; -- SITE",
             "terrain": "DELETE FROM dbo.EnvironmentData; -- TERRAIN"})
        seen = []

        def _sql_runner(db, sql):
            seen.append((db, sql))
            return {"ok": True, "exit_code": 0, "message": "(2 rows affected)"}
        result = eb.run_rollback(self._write_manifest(report), sql_runner=_sql_runner)
        self.assertTrue(result["ok"], result)
        marks = [next(mark for mark in ("PROJ", "SITE", "TERRAIN") if mark in sql)
                 for _, sql in seen]
        self.assertEqual(marks, ["TERRAIN", "SITE", "PROJ"],
                         "级联回滚必须逆序（后建的先撤）")
        self.assertEqual([db for db, _ in seen], ["MUPLocalDb_x_verify"] * 3)
        self.assertEqual([item["status"] for item in result["segments"]], ["ok"] * 3)
        self.assertEqual([item["order"] for item in result["segments"]], [3, 2, 1])

    def test_missing_sql_path_reported_honestly(self):
        """写了库却没有 rollback.sql 记录：不进序列（免得卡住后面的段），转成如实 gaps。"""
        report = self._plan_report(["project", "site"],
                                   {"project": "DELETE FROM dbo.Projects; -- PROJ",
                                    "site": "DELETE FROM dbo.Cases; -- SITE"})
        report["rollback_plan"][1]["sql_path"] = None
        report["rollback_plan"][1]["exists"] = False
        seen = []
        result = eb.run_rollback(
            self._write_manifest(report),
            sql_runner=lambda db, sql: seen.append(sql) or
            {"ok": True, "exit_code": 0, "message": ""})
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["gaps"]), 1, result["gaps"])
        self.assertTrue(any("rollback.sql" in gap for gap in result["gaps"]), result["gaps"])
        self.assertEqual([item["order"] for item in result["segments"]], [1],
                         "缺路径的那段不进序列，能撤的那段照样按逆序撤掉")
        self.assertEqual(len(seen), 1)
        self.assertIn("PROJ", seen[0])

    def test_execution_failure_stops_chain_and_marks_not_run(self):
        """首段执行失败：如实 failed，剩下的段落标 not-run，绝不报「已清理干净」。"""
        report = self._plan_report(
            ["project", "site", "terrain"],
            {"project": "DELETE FROM dbo.Projects; -- PROJ",
             "site": "DELETE FROM dbo.Cases; -- SITE",
             "terrain": "DELETE FROM dbo.EnvironmentData; -- TERRAIN"})

        def _sql_runner(db, sql):
            if "TERRAIN" in sql:
                return {"ok": False, "exit_code": 1,
                        "message": "Msg 547: FOREIGN KEY constraint refused"}
            return {"ok": True, "exit_code": 0, "message": ""}
        result = eb.run_rollback(self._write_manifest(report), sql_runner=_sql_runner)
        self.assertFalse(result["ok"])
        statuses = [item["status"] for item in result["segments"]]
        self.assertEqual(statuses[0], "failed")
        self.assertEqual(statuses[1:], ["not-run", "not-run"], result["segments"])
        self.assertIn("FOREIGN KEY", result["segments"][0]["message"])
        self.assertTrue(result["errors"])

    def test_empty_sql_file_counted_as_no_action_not_failure(self):
        report = self._plan_report(["project"], {"project": "   \n"})
        seen = []
        result = eb.run_rollback(
            self._write_manifest(report),
            sql_runner=lambda db, sql: seen.append(sql) or
            {"ok": True, "exit_code": 0, "message": ""})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["segments"][0]["status"], "empty")
        self.assertEqual(seen, [])

    def test_dry_run_segments_are_not_rolled_back(self):
        """dry-run 段落不进回滚序列：跑它的 DELETE 会把库里既有对象删掉，那是新事故。"""
        report = self._plan_report(["project"], {"project": "DELETE -- PROJ"})
        for item in report["rollback_plan"]:
            item["mode"] = "dry-run"
        seen = []
        result = eb.run_rollback(
            self._write_manifest(report),
            sql_runner=lambda db, sql: seen.append(sql) or
            {"ok": True, "exit_code": 0, "message": ""})
        self.assertEqual(result["segments"], [])
        self.assertEqual(seen, [])
        self.assertTrue(result["ok"])

    def test_legacy_manifest_falls_back_to_step_calls(self):
        """G3 之前的老 manifest（没有 rollback_plan）：退回 steps[].calls[].rollback。"""
        out = Path(tempfile.mkdtemp())
        sql_a = out / "a" / "rollback.sql"
        sql_b = out / "b" / "rollback.sql"
        sql_a.parent.mkdir(parents=True, exist_ok=True)
        sql_b.parent.mkdir(parents=True, exist_ok=True)
        sql_a.write_text("DELETE -- SITE", encoding="utf-8")
        sql_b.write_text("DELETE -- TERRAIN", encoding="utf-8")
        legacy = {"ok": False, "mode": "apply", "db": "MUPLocalDb_x_verify",
                  "steps": [{"sheet": "site", "calls": [{"rollback": str(sql_a)}]},
                            {"sheet": "terrain", "calls": [{"rollback": str(sql_b)}]}]}
        seen = []
        result = eb.run_rollback(
            self._write_manifest(legacy),
            sql_runner=lambda db, sql: seen.append(sql) or
            {"ok": True, "exit_code": 0, "message": ""})
        self.assertTrue(result["ok"], result)
        self.assertEqual(seen, ["DELETE -- TERRAIN", "DELETE -- SITE"])

    def test_legacy_dry_run_manifest_rolls_back_nothing(self):
        """老 manifest 没有 per-call mode：顶层 mode=dry-run 时一段都不许撤。

        dry-run 也会落 rollback.sql（接口自产的撤销面），但库里什么都没写。
        把它当 apply 段落逆序执行，等于凭空删掉目标库的既有对象——那是比 G3
        要修的问题更糟的新事故，所以这条口径必须被测试钉住。
        """
        out = Path(tempfile.mkdtemp())
        sql = out / "rollback.sql"
        sql.write_text("DELETE -- PROJECT", encoding="utf-8")
        legacy = {"ok": True, "mode": "dry-run", "db": "MUPLocalDb_x_verify",
                  "steps": [{"sheet": "project",
                             "calls": [{"rollback": str(sql), "ok": True}]}]}
        seen = []
        result = eb.run_rollback(
            self._write_manifest(legacy),
            sql_runner=lambda db, sql: seen.append(sql) or
            {"ok": True, "exit_code": 0, "message": ""})
        self.assertEqual(seen, [], "dry-run 负载不该执行任何 SQL")
        self.assertEqual(result["segments"], [])
        self.assertTrue(result["ok"], result)

    def test_guards_reject_prod_and_off_whitelist(self):
        """回滚也是写：生产库硬拒 + 白名单两道守卫照吃，且不起任何 SQL。"""
        seen = []
        runner = lambda db, sql: seen.append(sql) or {"ok": True, "exit_code": 0,
                                                      "message": ""}  # noqa: E731
        for db in ("MUPLocalDb", "muplocaldb"):
            report = self._plan_report(["project"], {"project": "DELETE -- PROJ"})
            report["db"] = db
            result = eb.run_rollback(self._write_manifest(report), sql_runner=runner)
            self.assertFalse(result["ok"], db)
            self.assertIn("生产库", result["errors"][0])
        report = self._plan_report(["project"], {"project": "DELETE -- PROJ"})
        report["db"] = "MUPLocalDb_copycat"
        result = eb.run_rollback(self._write_manifest(report), sql_runner=runner)
        self.assertFalse(result["ok"])
        self.assertIn("白名单", result["errors"][0])
        self.assertEqual(seen, [], "守卫不通过却执行了 SQL")

    def test_cli_default_lists_plan_without_writing(self):
        """CLI 面：--rollback-manifest 默认只列序列，加 --apply 才执行（与主链同口径）。"""
        report = self._plan_report(["project", "site"],
                                   {"project": "DELETE -- PROJ", "site": "DELETE -- SITE"})
        manifest = self._write_manifest(report)
        seen = []
        original = eb.default_sql_runner
        eb.default_sql_runner = (lambda db, sql: seen.append(sql) or
                                 {"ok": True, "exit_code": 0, "message": ""})
        try:
            self.assertEqual(eb.main(["--rollback-manifest", str(manifest),
                                      "--db", "MUPLocalDb_x_verify"]), eb.EXIT_OK)
            self.assertEqual(seen, [], "默认不该执行回滚")
            self.assertEqual(eb.main(["--rollback-manifest", str(manifest),
                                      "--db", "MUPLocalDb_x_verify", "--apply"]),
                             eb.EXIT_OK)
            self.assertEqual(len(seen), 2, seen)
            self.assertIn("SITE", seen[0])  # 逆序：先撤 site
            self.assertIn("PROJ", seen[1])
        finally:
            eb.default_sql_runner = original

    def test_cli_json_payload_is_parseable_and_reverse_ordered(self):
        """`--rollback-manifest --json` 与主链同口径：stdout 只有一个 JSON 负载。

        脚本化清理（副本库实测驱动、CI 里的回归步骤）吃这个负载判断逆序执行序，
        所以序列必须能从 JSON 读到，而不是只活在人读的 [INFO] 文本行里。
        """
        report = self._plan_report(["project", "site", "terrain"],
                                   {"project": "DELETE -- PROJ",
                                    "site": "DELETE -- SITE",
                                    "terrain": "DELETE -- TERRAIN"})
        manifest = self._write_manifest(report)
        seen = []
        original = eb.default_sql_runner
        eb.default_sql_runner = (lambda db, sql: seen.append(sql) or
                                 {"ok": True, "exit_code": 0, "message": ""})
        try:
            buffer = StringIO()
            with redirect_stdout(buffer):
                code = eb.main(["--rollback-manifest", str(manifest),
                                "--db", "MUPLocalDb_x_verify", "--json"])
            self.assertEqual(code, eb.EXIT_OK)
            plan = json.loads(buffer.getvalue())
            self.assertEqual(plan["mode"], "rollback")
            self.assertTrue(plan["dry_run"], "默认口径不执行回滚")
            self.assertEqual([s["sheet"] for s in plan["segments"]],
                             ["terrain", "site", "project"])
            self.assertEqual([s["order"] for s in plan["segments"]], [3, 2, 1])
            self.assertEqual(seen, [], "--json 只列序列时不该执行 SQL")

            buffer = StringIO()
            with redirect_stdout(buffer):
                code = eb.main(["--rollback-manifest", str(manifest),
                                "--db", "MUPLocalDb_x_verify", "--apply", "--json"])
            self.assertEqual(code, eb.EXIT_OK)
            ran = json.loads(buffer.getvalue())
            self.assertTrue(ran["ok"], ran)
            self.assertFalse(ran.get("dry_run"))
            self.assertEqual([s["sheet"] for s in ran["segments"]],
                             ["terrain", "site", "project"])
            self.assertEqual([s["status"] for s in ran["segments"]], ["ok"] * 3)
            self.assertTrue(Path(ran["report_path"]).is_file(),
                            "报告落盘路径要在负载里可寻")
            self.assertEqual(len(seen), 3, seen)
        finally:
            eb.default_sql_runner = original

    def test_cli_json_with_gaps_but_no_segments_is_pure_json_and_nonzero(self):
        """回归：无 apply 段落但有 rollback_gaps 时，--json 的 stdout 仍只能是 JSON，
        且退出码必须非 0（不能一边报 ok=false 一边返回成功）。"""
        report = self._plan_report(["project"], {"project": "DELETE -- PROJ"})
        report["rollback_plan"] = []
        report["rollback_gaps"] = ["第 1 段（sheet=project）写了库却没有 rollback.sql 路径"]
        manifest = self._write_manifest(report)
        buffer = StringIO()
        with redirect_stdout(buffer):
            code = eb.main(["--rollback-manifest", str(manifest),
                            "--db", "MUPLocalDb_x_verify", "--json"])
        self.assertNotEqual(code, eb.EXIT_OK)
        payload = json.loads(buffer.getvalue())  # 有非 JSON 行会在这里炸
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["segments"], [])
        self.assertEqual(payload["gaps"], report["rollback_gaps"])

    def test_cli_rejects_prod_db_from_manifest(self):
        report = self._plan_report(["project"], {"project": "DELETE -- PROJ"})
        report["db"] = "MUPLocalDb"
        manifest = self._write_manifest(report)
        self.assertEqual(eb.main(["--rollback-manifest", str(manifest), "--apply"]),
                         eb.EXIT_INPUT)

    def test_rollback_largepark_file_cleanup_three_states_and_exit_code(self):
        """测试 P1-2：大风场回滚删文件的三态 (removed, already_absent, failed) 与退出码。"""
        # 1. removed: 文件在场且成功删除（本次新建）
        with tempfile.TemporaryDirectory() as td:
            dummy_file = Path(td) / "lp_test_largePark.json"
            dummy_file.write_text("{}", encoding="utf-8")
            report = self._plan_report(["large-park"], {"large-park": "DELETE -- LP"})
            report["rollback_plan"][0]["file_path"] = str(dummy_file)
            report["rollback_plan"][0]["file_id"] = "lp-uuid"
            report["rollback_plan"][0]["file_created"] = True
            manifest = self._write_manifest(report)

            res_removed = eb.run_rollback(manifest, sql_runner=lambda db, sql: {"ok": True, "exit_code": 0, "message": ""})
            self.assertTrue(res_removed["ok"])
            seg_removed = res_removed["segments"][0]
            self.assertEqual(seg_removed["file_cleanup"], "removed")
            self.assertEqual(seg_removed["status"], "ok")
            self.assertFalse(dummy_file.exists(), "文件应被成功删除")

        # 2. already_absent: 回滚时文件已不存在，视为成功
        with tempfile.TemporaryDirectory() as td:
            absent_file = Path(td) / "lp_non_existent.json"
            report = self._plan_report(["large-park"], {"large-park": "DELETE -- LP"})
            report["rollback_plan"][0]["file_path"] = str(absent_file)
            report["rollback_plan"][0]["file_created"] = True
            manifest = self._write_manifest(report)

            res_absent = eb.run_rollback(manifest, sql_runner=lambda db, sql: {"ok": True, "exit_code": 0, "message": ""})
            self.assertTrue(res_absent["ok"])
            seg_absent = res_absent["segments"][0]
            self.assertEqual(seg_absent["file_cleanup"], "already_absent")
            self.assertEqual(seg_absent["status"], "ok")
            self.assertIn("已不存在", seg_absent.get("file_message", ""))

        # 3. failed: 模拟删除抛错，必须 status=failed, ok=false, 退出码非 0
        with tempfile.TemporaryDirectory() as td:
            locked_file = Path(td) / "lp_locked_largePark.json"
            locked_file.write_text("{}", encoding="utf-8")
            report = self._plan_report(["large-park"], {"large-park": "DELETE -- LP"})
            report["rollback_plan"][0]["file_path"] = str(locked_file)
            report["rollback_plan"][0]["file_created"] = True
            manifest = self._write_manifest(report)

            # mock Path.unlink 抛出 OSError
            with patch.object(Path, "unlink", side_effect=OSError("Permission denied")):
                res_failed = eb.run_rollback(manifest, sql_runner=lambda db, sql: {"ok": True, "exit_code": 0, "message": ""})
                self.assertFalse(res_failed["ok"], "删文件失败整体必须 ok=false")
                seg_failed = res_failed["segments"][0]
                self.assertEqual(seg_failed["file_cleanup"], "failed")
                self.assertEqual(seg_failed["status"], "failed")
                self.assertIn("Permission denied", seg_failed.get("file_error", ""))
                self.assertIsNotNone(res_failed.get("stopped"))
                self.assertTrue(any("大风场文件删除失败" in err for err in res_failed["errors"]))

                # 验证 CLI 入口返回非 0 退出码 (EXIT_CHAIN)。CLI 用真实 sql_runner，
                # 这里替身成成功，才能走到删文件失败那一步。
                buffer = StringIO()
                with patch.object(eb, "default_sql_runner",
                                  return_value={"ok": True, "exit_code": 0, "message": ""}), \
                     redirect_stdout(buffer):
                    cli_code = eb.main(["--rollback-manifest", str(manifest),
                                        "--db", "MUPLocalDb_x_verify", "--apply", "--json"])
                self.assertEqual(cli_code, eb.EXIT_CHAIN, "删文件失败必须非 0 退出 (EXIT_CHAIN)")
                cli_payload = json.loads(buffer.getvalue())
                self.assertFalse(cli_payload["ok"])
                self.assertEqual(cli_payload["segments"][0]["file_cleanup"], "failed")

    def test_rollback_keeps_update_branch_file(self):
        """UPDATE/覆盖分支：库回滚后仍引用该文件，清理方绝不能删。"""
        with tempfile.TemporaryDirectory() as td:
            existing = Path(td) / "lp_existing_largePark.json"
            existing.write_text("OLD", encoding="utf-8")
            report = self._plan_report(["large-park"], {"large-park": "UPDATE -- LP"})
            report["rollback_plan"][0]["file_path"] = str(existing)
            report["rollback_plan"][0]["file_created"] = False
            manifest = self._write_manifest(report)

            res = eb.run_rollback(manifest, sql_runner=lambda db, sql: {"ok": True, "exit_code": 0, "message": ""})
            self.assertTrue(res["ok"])
            seg = res["segments"][0]
            self.assertEqual(seg["file_cleanup"], "kept_referenced")
            self.assertTrue(existing.exists(), "被库引用的旧文件必须保留")
            self.assertEqual(existing.read_text(encoding="utf-8"), "OLD")

    def test_rollback_missing_file_created_flag_keeps_file(self):
        """旧 manifest 没记 file_created：宁可保留待人工确认，不能误删。"""
        with tempfile.TemporaryDirectory() as td:
            unknown = Path(td) / "lp_unknown_largePark.json"
            unknown.write_text("{}", encoding="utf-8")
            report = self._plan_report(["large-park"], {"large-park": "DELETE -- LP"})
            report["rollback_plan"][0]["file_path"] = str(unknown)
            manifest = self._write_manifest(report)

            res = eb.run_rollback(manifest, sql_runner=lambda db, sql: {"ok": True, "exit_code": 0, "message": ""})
            self.assertTrue(res["ok"])
            self.assertEqual(res["segments"][0]["file_cleanup"], "kept_unknown")
            self.assertTrue(unknown.exists())

    def test_rollback_sql_failure_keeps_file(self):
        """回滚 SQL 失败时必须先停，不能先把文件删了。"""
        with tempfile.TemporaryDirectory() as td:
            created = Path(td) / "lp_created_largePark.json"
            created.write_text("{}", encoding="utf-8")
            report = self._plan_report(["large-park"], {"large-park": "DELETE -- LP"})
            report["rollback_plan"][0]["file_path"] = str(created)
            report["rollback_plan"][0]["file_created"] = True
            manifest = self._write_manifest(report)

            res = eb.run_rollback(manifest, sql_runner=lambda db, sql: {
                "ok": False, "exit_code": 3, "message": "boom"})
            self.assertFalse(res["ok"])
            self.assertTrue(created.exists(), "SQL 失败时文件不得被删除")
            self.assertNotIn("file_cleanup", res["segments"][0])

    def test_cli_needs_excel_and_db_for_chain_runs(self):
        """--excel/--db 从 required=True 降级成「跑链时必填」：漏了必须报错，不能默默跑空。"""
        with self.assertRaises(SystemExit) as caught:
            eb.main([])
        self.assertNotEqual(caught.exception.code, 0)


class TestG4MappingSectionContract(unittest.TestCase):
    """G4：mapping 板块在 chain_manifest 里有契约，CHAIN 的 section 指过去。"""

    def test_manifest_declares_mapping_contract(self):
        manifest = eb._load_manifest()
        spec = manifest["sections"]["mapping"]
        self.assertEqual(spec["dependsOn"], ["project", "element"])
        self.assertEqual(spec["outputProbe"], "mapping_element_rows")
        for probe in (spec["readyProbe"], spec["outputProbe"]):
            self.assertTrue(probe in eb.sr.PROBES or probe in eb.sr.COMPOSITE_PROBES,
                            probe)
        for dep in spec["dependsOn"]:
            self.assertIn(dep, manifest["sections"], dep)

    def test_chain_wires_mapping_sheet_to_section(self):
        entry = next(item for item in eb.CHAIN if item[0] == "mapping")
        self.assertEqual(entry[1], "mapping")
        self.assertEqual(entry[2], "mapping_element_rows")
        # 2026-11-10：curtailment / large-park 两步是数据层独有（GUI 没有对应板块键、
        # chain_manifest 是数据文件本轮不改）⇒ section=None 是**显式契约**，不是 G4 说的
        # 那种悬空。2026-11-24：config 步同理（元素页的「配置」按钮产出的用户自定义
        # 配置，不是独立板块）。除这三步外每一步都必须有板块归属，且第三列探针名必须
        # 真在注册表里（不许 None、不许编名字）。
        data_layer_only = {item[0] for item in eb.CHAIN if item[1] is None}
        self.assertEqual(data_layer_only, {"config", "curtailment", "large-park"})
        for sheet, section, probe in eb.CHAIN:
            if sheet not in data_layer_only:
                self.assertTrue(section, sheet)
            self.assertTrue(sr.probe_spec(probe) or probe in sr.COMPOSITE_PROBES,
                            "sheet「{}」的 outputProbe {!r} 不在注册表".format(sheet, probe))

    def test_mapping_participates_in_step_preflight(self):
        """mapping 步入场要过自己的预检：库里没有默认配置 → 拦，且不调接口。"""
        calls = []
        site_row = list(SAMPLE_SITE)
        mapping_row = dict(zip(HEADERS["mapping"],
                               ["样例站", 1.0, 2.0, 3.0, 4.0, None, None, None, None,
                                125.0, 100.0, "Map1", None, None, None, None]))
        path = _write_book({"site": [site_row], "mapping": [list(mapping_row.values())]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_rows_by_marker({"dbo.Configurations": 0}),
                              runner=_rollback_runner(calls, written_sheets=("site",)),
                              sql_runner=_ok_sql)
        self.assertFalse(report["ok"])
        mapping_step = next(s for s in report["steps"] if s["sheet"] == "mapping")
        self.assertEqual(mapping_step["section"], "mapping")
        self.assertEqual(mapping_step["status"], "failed")
        self.assertIn("configuration_rows", mapping_step["reason"])
        self.assertNotIn("mup_mapping_import.py", [script for script, _, _ in calls])

    def test_full_chain_semantics_unchanged(self):
        """既有七步链行为不变：元素/地形缺块在生产者更早的队列里仍只提示，不拦。"""
        calls = []
        mapping_row = dict(zip(HEADERS["mapping"],
                               ["样例站", 1.0, 2.0, 3.0, 4.0, None, None, None, None,
                                125.0, 100.0, "Map1", None, None, None, None]))
        element_row = list(SAMPLE_ELEMENT_MAST)
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE],
                            "terrain": [SAMPLE_TERRAIN], "weather": [SAMPLE_WEATHER],
                            "element": [element_row],
                            "mapping": [list(mapping_row.values())]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_rows_by_marker({"dbo.Configurations": 0}),
                              runner=_rollback_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        warnings = " ".join(report["warnings"])
        self.assertIn("[预检-提示]", warnings)
        self.assertIn("configuration_rows", warnings)
        self.assertIn("更早的板块", warnings, "mapping 的前者在队列里会更早跑：只提示，不拦")
        self.assertNotIn("blocking", warnings)
        order = [script for script, _, _ in calls]
        self.assertEqual(order, ["mup_project_import.py", "mup_site_import.py",
                                 "mup_terrain_import.py", "mup_weather_import.py",
                                 "mup_element_import.py", "mup_mapping_import.py"],
                         "G4 之后链序不变：mapping 有板块了，但不该多调或少调任何接口")

    def test_gui_binding_contract_not_polluted(self):
        """磁盘上的 manifest 形状不能让 GUI 绑定契约报致命「未知板块」（G4 的落点选择）。"""
        raw = json.loads(eb.MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertNotIn("mapping", raw["sections"],
                         "mapping 进 sections 会让 WT_Launcher._chain_problem_is_fatal "
                         "把它判成致命未知板块 → 弹窗阻止运行")
        self.assertIn("mapping", raw["excelOnlySections"])
        gui_keys = ["terrain", "project", "weather", "turbine", "element", "cfd",
                    "comprehensive", "export_result"]
        problems = nic.validate_chain_manifest(raw, str(eb.BASE_DIR), section_keys=gui_keys)
        self.assertEqual(problems, [], problems)


class TestG5SampleCarriesCfdAndSynthesisRows(unittest.TestCase):
    """G5（数据层部分）：样例工作簿补齐 cfd/synthesis 行，九步全跑、写后探针 ready。"""

    SAMPLE = Path(eb.BASE_DIR) / "samples" / "excel_build_sample.xlsx"

    def _sample_tables(self):
        return eb.parse_workbook(self.SAMPLE)

    def test_sample_has_cfd_and_synthesis_rows(self):
        tables, _, base_dirs = self._sample_tables()
        self.assertEqual(tables.empty_sheets, set(),
                         "样例里再没有空 sheet（G5 前 cfd/synthesis 只有表头）")
        self.assertEqual(len(tables["cfd"]), 1)
        self.assertEqual(len(tables["synthesis"]), 1)
        errors, warnings = eb.validate_tables(tables, base_dirs, query_rows=_fake_rows(5),
                                              db="MUPLocalDb_x_verify")
        self.assertEqual(errors, [], errors)

    def test_cfd_row_parameters_are_the_ones_the_interface_accepts(self):
        tables, _, _ = self._sample_tables()
        row = tables["cfd"][0]
        self.assertTrue(row["site"], "cfd 行必须自己说清挂在哪个站点")
        self.assertTrue(row["directions"], "风向必须显式：零风向扇区的自动解析要风频矩阵")
        self.assertTrue(all(0 <= float(part) <= 360 for part in
                            str(row["directions"]).replace("，", ",").split(",")
                            if part.strip()), row["directions"])

    def test_synthesis_row_uses_a_channel_the_interface_can_actually_run(self):
        """样例综合行走克隆通道：零综合的新 case 拿不到 ComputationId 键映射（D1），
        --seed 在那种库态下必失败，所以样例必须指向既有综合——这是数据层闭环的真实边界。"""
        tables, _, _ = self._sample_tables()
        row = tables["synthesis"][0]
        self.assertFalse(row["seed"])
        self.assertTrue(row["clone-from"])
        self.assertTrue(row["configuration"])

    def test_nine_step_chain_calls_cfd_and_synthesis_with_ready_probes(self):
        calls = []
        tables, _, _ = self._sample_tables()
        out_dir = Path(tempfile.mkdtemp())
        written = ("project", "site", "terrain", "weather", "turbine", "element",
                   "mapping", "cfd", "synthesis")
        report = eb.run_chain(self.SAMPLE, "MUPLocalDb_x_verify", apply=True,
                              out_dir=out_dir, query_rows=_fake_rows(1),
                              runner=_rollback_runner(calls, written_sheets=written))
        self.assertTrue(report["ok"], report["stopped"])
        scripts = [script for script, _, _ in calls]
        self.assertIn("mup_cfd_import.py", scripts)
        self.assertIn("mup_synthesis_import.py", scripts)
        status = {s["sheet"]: s for s in report["steps"]}
        # 2026-11-19（顺序依赖波 T2/T3）：cfd 步写后探针接成复合 cfd_outputs、
        # synthesis 步接成复合 synthesis_outputs（成员见 mup_section_readiness.
        # COMPOSITE_PROBES）。此前 cfd_outputs_rows 是「已注册但未接线」的死探针。
        for sheet, probes in (("cfd", {"cfd_object_rows", "cfd_outputs_rows",
                                       "cfd_computed_objects"}),
                              ("synthesis", {"synthesis_seed_rows",
                                             "synthesis_cfd_links_rows",
                                             "synthesis_mapping_input_rows",
                                             "synthesis_mapping_type_rows"})):
            step = status[sheet]
            self.assertEqual(step["status"], "ok", step)
            outputs = step["probes"]["output"]
            self.assertTrue(outputs, sheet)
            self.assertEqual({o["probe"] for o in outputs}, probes)
            # 三条综合侧新探针的 SQL 数的是**不合判据的卡**（坏计数），假读通道恒回 1
            # ⇒ 语义反转后是 soft missing（不拦，步仍 ok）。其余成员必须 ready。
            for o in outputs:
                if o["probe"] in ("synthesis_cfd_links_rows",
                                  "synthesis_mapping_input_rows",
                                  "synthesis_mapping_type_rows"):
                    self.assertEqual(o["status"], "missing", o)
                    continue
                self.assertEqual(o["status"], "ready", o)
        # 十四步都在链上（2026-11-11 roughness 插在 terrain 与 weather 之间；
        # 2026-11-26 元素配置顺序波把 config 挪到 mapping **之后**——样例没有
        # config/roughness 行、也没有 curtailment/large-park/export-result 行 →
        # skipped 是合法语义，既有九个 sheet 全有行全 ok）
        self.assertEqual([s["status"] for s in report["steps"]],
                         ["ok", "ok", "ok", "skipped",
                          "ok", "ok", "ok", "ok", "skipped",
                          "ok", "ok"] + ["skipped"] * 3)
        self.assertEqual([s["sheet"] for s in report["steps"]][-3:],
                         ["curtailment", "large-park", "export-result"])
        # G3：九步的 rollback.sql 路径也全记下了（清理入口拿得到完整序列；
        # export_result 步样例里没跑，不产生 no_db_writes 段）
        self.assertEqual(len(report["rollback_plan"]), len(calls))
        self.assertTrue(all(item["sql_path"] for item in report["rollback_plan"]))
        self.assertEqual(report["rollback_gaps"], [])
        self.assertNotIn("--danger-write-prod", str([argv for _, argv, _ in calls]))


class TestG5PreflightSiteRetarget(unittest.TestCase):
    """G5 附带修正：链级预检不能拿「本队列要造的站点」去问库内既有站点的前置。

    样例工作簿同时做两件事：造一个新站（site sheet），又把综合行落在库里已有综合的
    DEMO 工况上（D1：零综合的新 case 起不了首张卡）。链级预检只按 default_site 问一次，
    于是 synthesis_seed_rows 按新站查=0 → 整条链被拦在起跑线。这不是「缺前置」，
    是问错了对象。
    """

    def _book(self, synthesis_site: str):
        synthesis_row = {
            "site": synthesis_site, "case": "WT", "clone-from": "综合5",
            "configuration": "不带绘图"}
        values = [None] * len(HEADERS["synthesis"])
        headers = HEADERS["synthesis"]
        for key, value in synthesis_row.items():
            values[headers.index(key)] = value
        return _write_book({"site": [SAMPLE_SITE], "synthesis": [values]})

    def _rows(self):
        """读通道按站点字面量路由：DEMO 有既有综合（ready），要造的新站没有（0）。"""
        new_hex = "0x" + "样例站".encode("utf-16-le").hex().upper()

        def _query_rows(db, sql):
            if "dbo.WRAAnalysis" in sql:
                if "N'DEMO'" in sql:
                    return [["3"]]
                if new_hex in sql:
                    return [["0"]]
            return [["1"]]
        return _query_rows

    def test_library_site_reference_is_reasked_and_released(self):
        calls = []
        path = self._book("DEMO")
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=self._rows(), runner=_rollback_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        warnings = " ".join(report["warnings"])
        self.assertIn("重问已 ready", warnings, report["warnings"])
        self.assertIn("mup_synthesis_import.py", [script for script, _, _ in calls])

    def test_site_the_chain_itself_creates_stays_fail_closed(self):
        """反面对照：综合行落在本队列要造的新站上 → D1 硬前置照拦，不许被洗白。"""
        calls = []
        path = self._book("样例站")
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=self._rows(), runner=_rollback_runner(calls))
        self.assertFalse(report["ok"])
        self.assertIn("全链预检 blocking", report["stopped"])
        # P1 #5：预检拦截是**失败原因**，errors 必须非空——此前只有 warnings 有文本，
        # 调用方读到 {ok:false, steps:[], errors:[]} 无从知道为什么没起跑。
        self.assertTrue(report["errors"], "预检 blocking 却 errors 为空，失败原因丢了")
        self.assertIn("synthesis_seed_rows", " ".join(report["errors"]))
        self.assertEqual(calls, [], "被拦住了却还起了接口")


class TestOrderDependencyWaveWiring(unittest.TestCase):
    """2026-11-19 顺序依赖波（codex 工作区）：标题 / 探针接线 / 静态校验文案。

    这三条都是**文案与接线**级别的收口，不改任何闸门的 fail 语义：
      · cfd / comprehensive 板块标题从「发送…」改成「新建…（不发送计算）」——
        Excel 链只建对象，发送是链外运行期动作；
      · 写后探针接成复合（cfd_outputs / synthesis_outputs），terrain 换成站点作用域；
      · validate_tables 把「本步依赖库内已算 CFD」「气象同名纽带」两条写清楚。
    """

    def _row(self, sheet: str, values: dict) -> list:
        headers = HEADERS[sheet]
        cells = [None] * len(headers)
        for key, value in values.items():
            cells[headers.index(key)] = value
        return cells

    def _validate(self, sheets: dict):
        book = _write_book(sheets)
        tables, _, base_dirs = eb.parse_workbook(book)
        return eb.validate_tables(tables, base_dirs, query_rows=_fake_rows(5),
                                 db="MUPLocalDb_x_verify")

    def test_manifest_titles_say_build_only(self):
        manifest = eb._load_manifest()
        self.assertEqual(manifest["sections"]["cfd"]["title"],
                         "新建 CFD 计算对象（不发送计算）")
        self.assertEqual(manifest["sections"]["comprehensive"]["title"],
                         "新建综合计算对象（不发送计算）")
        # 板块键不变（GUI 绑定契约靠它）
        self.assertIn("cfd", manifest["sections"])
        self.assertIn("comprehensive", manifest["sections"])

    def test_manifest_and_chain_output_probes_are_wired(self):
        manifest = eb._load_manifest()
        self.assertEqual(manifest["sections"]["terrain"]["outputProbe"],
                         "terrain_mounted")
        self.assertEqual(manifest["sections"]["cfd"]["outputProbe"], "cfd_outputs")
        self.assertEqual(manifest["sections"]["comprehensive"]["outputProbe"],
                         "synthesis_outputs")
        chain = {item[0]: item[2] for item in eb.CHAIN}
        self.assertEqual(chain["terrain"], "terrain_mounted")
        self.assertEqual(chain["cfd"], "cfd_outputs")
        self.assertEqual(chain["synthesis"], "synthesis_outputs")
        # manifest 与 CHAIN 两处必须一致（探针名是这两处唯一的对接面）
        for sheet, section in (("terrain", "terrain"), ("cfd", "cfd"),
                               ("synthesis", "comprehensive")):
            self.assertEqual(chain[sheet],
                             manifest["sections"][section]["outputProbe"], sheet)

    def test_synthesis_without_exemption_warns_about_cfd_result_precondition(self):
        errors, warnings = self._validate({"synthesis": [self._row("synthesis", {
            "site": "样例站", "case": "WT", "name": "综合A",
            "clone-from": "综合1", "configuration": "不带绘图"})]})
        self.assertEqual(errors, [], errors)
        hit = [item for item in warnings if "9 族齐套 CFD 结果" in item]
        self.assertTrue(hit, warnings)
        self.assertIn("exit 7", hit[0])
        self.assertIn("allow-no-cfd-result=true", hit[0])

    def test_synthesis_with_exemption_warns_that_placeholder_is_unusable(self):
        errors, warnings = self._validate({"synthesis": [self._row("synthesis", {
            "site": "样例站", "case": "WT", "name": "综合A",
            "clone-from": "综合1", "configuration": "不带绘图",
            "allow-no-cfd-result": True})]})
        self.assertEqual(errors, [], errors)
        hit = [item for item in warnings if "刻意建占位综合" in item]
        self.assertTrue(hit, warnings)
        self.assertIn("运行期发送/计算不可用", hit[0])
        # 豁免行不再重复「本步要求库内已有 9 族齐套」那条
        self.assertFalse([item for item in warnings if "9 族齐套 CFD 结果" in item],
                         warnings)

    def test_cfd_row_without_directions_and_climatology_warns_about_same_name_rule(self):
        errors, warnings = self._validate({"cfd": [self._row("cfd", {
            "site": "样例站", "case": "WT"})]})
        self.assertEqual(errors, [], errors)
        hit = [item for item in warnings if "测风塔 label 相同" in item]
        self.assertTrue(hit, warnings)
        self.assertIn("exit 7", hit[0])

    def test_cfd_row_with_foreign_climatology_mentions_mast_label_rule(self):
        errors, warnings = self._validate({"cfd": [self._row("cfd", {
            "site": "样例站", "case": "WT", "climatology": "不在本表的气象"})]})
        self.assertEqual(errors, [], errors)
        hit = [item for item in warnings if "不在 weather sheet" in item]
        self.assertTrue(hit, warnings)
        self.assertIn("名称还须与某座测风塔 label 相同", hit[0])


class TestInterruptRecovery(unittest.TestCase):
    """P2 收口（2026-11-11）：直接跑 --apply 被 Ctrl-C 时必须留下可撤销面并自动回滚。

    事故原路径：11:24/11:28 两次 apply 被中断，manifest 没写、rollback_plan 没记，
    结果库里/工作区里留下孤儿。修法不是「下次记得手工清」，而是：
      · 发起调用前记 in_flight；
      · large-park 写者在写库/写盘前落 journal（含 rollback_sql 与目标文件路径）；
      · 中断后把恢复到的段落补进 rollback_plan，main 按 manifest 自动级联回滚。
    """

    def test_interrupted_call_recovers_written_rollback_sql(self):
        def interrupting_runner(script, command, work_dir):
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "rollback.sql").write_text("-- rollback project\n", encoding="utf-8")
            raise KeyboardInterrupt()

        path = _write_book({"project": [SAMPLE_PROJECT]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=interrupting_runner,
                              sql_runner=_ok_sql)

        self.assertTrue(report["interrupted"])
        self.assertFalse(report["ok"])
        self.assertEqual(len(report["rollback_plan"]), 1, report["rollback_plan"])
        item = report["rollback_plan"][0]
        self.assertEqual(item["sheet"], "project")
        self.assertTrue(item["interrupted"])
        self.assertTrue(item["sql_path"])
        self.assertTrue(Path(item["sql_path"]).is_file())
        # steps 里也要能看见被打断的那次调用，而不是整段消失。
        calls = [c for step in report["steps"] for c in (step.get("calls") or [])]
        self.assertEqual([c["code"] for c in calls], ["interrupted"])

    def test_recover_interrupted_artifact_reads_largepark_journal(self):
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            journal = work_dir / "largepark_plan.json"
            journal.write_text(json.dumps({
                "ok": True, "mode": "apply",
                "data": {"plan": {
                    "rollback_sql": "DELETE FROM dbo.Files WHERE Id='f-1';",
                    "file_plan": {"target_path": str(work_dir / "f-1_largePark.json")},
                }},
            }, ensure_ascii=False), encoding="utf-8")
            sql_path, file_path, file_created = eb._recover_interrupted_artifact({
                "sheet": "large-park", "work_dir": work_dir,
                "prior_journal": None, "prior_rollback": None,
            })
            self.assertTrue(sql_path and Path(sql_path).is_file())
            self.assertIn("DELETE FROM dbo.Files", Path(sql_path).read_text(encoding="utf-8"))
            self.assertEqual(file_path, str(work_dir / "f-1_largePark.json"))
            self.assertIsNone(file_created, "旧 journal 没有 file_created 时必须保持 unknown")

    def test_recover_ignores_stale_journal_from_previous_run(self):
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            journal = work_dir / "largepark_plan.json"
            journal.write_text(json.dumps({"data": {"plan": {"rollback_sql": "-- old"}}}),
                               encoding="utf-8")
            stale_stamp = eb._file_stamp(journal)
            sql_path, file_path, file_created = eb._recover_interrupted_artifact({
                "sheet": "large-park", "work_dir": work_dir,
                "prior_journal": stale_stamp, "prior_rollback": None,
            })
            self.assertIsNone(sql_path)
            self.assertIsNone(file_path)
            self.assertIsNone(file_created)

    def test_interrupted_without_recoverable_sql_records_gap(self):
        """中断且拿不到撤销面时，必须进 rollback_gaps，不能报「无遗留」。"""
        def bare_interrupt(script, command, work_dir):
            raise KeyboardInterrupt()

        path = _write_book({"project": [SAMPLE_PROJECT]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=bare_interrupt)
        self.assertTrue(report["interrupted"])
        self.assertTrue(report["rollback_gaps"], report["rollback_gaps"])
        self.assertIn("没有可恢复的 rollback.sql", report["rollback_gaps"][0])
        res = eb.run_rollback(_dump_manifest(report),
                              sql_runner=lambda db, sql: {"ok": True, "exit_code": 0, "message": ""})
        self.assertFalse(res["ok"], "有中断缺口时不得报回滚成功")
        self.assertEqual(len(res["gaps"]), 1)

    def test_main_auto_rolls_back_after_interrupt(self):
        path = _write_book({"project": [SAMPLE_PROJECT]})
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            leftover = Path(td) / "orphan_largePark.json"
            leftover.write_text("{}", encoding="utf-8")
            report = {
                "ok": False, "mode": "apply", "db": "MUPLocalDb_x_verify",
                "errors": [], "warnings": [], "steps": [],
                "stopped": "全链 Apply 被用户中断 (KeyboardInterrupt)",
                "interrupted": True, "rollback_gaps": [],
                "rollback_plan": [{"order": 1, "sheet": "large-park",
                                   "section": "comprehensive", "mode": "apply",
                                   "db": "MUPLocalDb_x_verify", "sql_path": None,
                                   "exists": False, "interface_ok": False,
                                   "interrupted": True,
                                   "file_path": str(leftover)}],
            }
            rollback_calls = []

            def fake_rollback(manifest_path, db=None, allow_prod=False):
                rollback_calls.append((Path(manifest_path), db, allow_prod))
                return {"ok": True, "mode": "rollback", "segments": [],
                        "errors": [], "gaps": [], "stopped": None}

            with patch.object(eb, "run_chain", return_value=report), \
                 patch.object(eb, "run_rollback", side_effect=fake_rollback), \
                 redirect_stdout(StringIO()):
                rc = eb.main(["--excel", str(path), "--db", "MUPLocalDb_x_verify",
                              "--apply", "--out-dir", str(out_dir), "--json"])

            self.assertEqual(rc, eb.EXIT_CHAIN)
            self.assertEqual(len(rollback_calls), 1)
            manifest = json.loads((out_dir / "excel_build_manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["interrupt_rollback"]["ok"])
            self.assertEqual(manifest["leftover_files"], [str(leftover)])
            # 孤儿文件仍存在 → 如实列出，不假装已清理。
            self.assertTrue(leftover.exists())

    def test_main_reports_interrupt_rollback_failure(self):
        path = _write_book({"project": [SAMPLE_PROJECT]})
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            report = {
                "ok": False, "mode": "apply", "db": "MUPLocalDb_x_verify",
                "errors": [], "warnings": [], "steps": [],
                "stopped": "interrupted", "interrupted": True,
                "rollback_gaps": [], "rollback_plan": [],
            }
            with patch.object(eb, "run_chain", return_value=report), \
                 patch.object(eb, "run_rollback", return_value={
                     "ok": False, "mode": "rollback", "segments": [],
                     "errors": ["boom"], "gaps": [], "stopped": "第 1 段失败"}), \
                 redirect_stdout(StringIO()) as out:
                rc = eb.main(["--excel", str(path), "--db", "MUPLocalDb_x_verify",
                              "--apply", "--out-dir", str(out_dir)])
            self.assertEqual(rc, eb.EXIT_CHAIN)
            self.assertIn("中断后回滚未完全成功", out.getvalue())


class TestG6CurtailmentPerRuleBind(unittest.TestCase):
    """G6（P1-1）：curtailment 的 `rule-bind` 列 —— 逐规则绑定与组级 bind 的关系。

    `bind` 仍是组级默认（组内必须一致），`rule-bind` 只作用于本行这条规则、留空继承
    组级 bind。两者在 `curtailment_payloads` 里的落点是：组级 → 顶层 `bind_elements`，
    规则级 → `rules[].bind_elements`（留空则不写键，让写者继承）。
    """

    def test_rule_bind_column_is_in_schema_between_bind_and_name(self):
        columns = list(eb.SHEET_COLUMNS["curtailment"])
        self.assertIn("rule-bind", columns)
        self.assertEqual(columns.index("rule-bind"), columns.index("bind") + 1)
        # 非必填：旧工作簿（没有这一列）必须照旧通过解析
        self.assertFalse(eb.SHEET_COLUMNS["curtailment"]["rule-bind"]["required"])

    def test_rule_bind_lands_in_rules_not_top_level(self):
        payloads = eb.curtailment_payloads([
            {"analysis": "综合1", "name": "R1", "mode": "shutdown",
             "bind": "WT-A", "rule-bind": "WT-B"},
            {"analysis": "综合1", "name": "R2", "mode": "shutdown", "bind": "WT-A"},
        ])
        self.assertEqual(payloads[0]["bind_elements"], "WT-A", "组级 bind 不受 rule-bind 影响")
        self.assertEqual(payloads[0]["rules"][0]["bind_elements"], "WT-B")
        self.assertNotIn("bind_elements", payloads[0]["rules"][1])

    def test_group_bind_conflict_still_fails_closed(self):
        with self.assertRaises(eb.BuildError) as ctx:
            eb.curtailment_payloads([
                {"analysis": "综合1", "name": "R1", "bind": "WT-A", "rule-bind": "WT-X"},
                {"analysis": "综合1", "name": "R2", "bind": "WT-C", "rule-bind": "WT-X"},
            ])
        self.assertIn("冲突", str(ctx.exception))
        self.assertIn("rule-bind", str(ctx.exception))

    def test_workbook_with_rule_bind_reaches_the_payload(self):
        """整链：rule-bind 列 → parse_workbook 归一后的行 → payload 的 rules[].bind_elements。"""
        headers = HEADERS["curtailment"]
        row_a = [None] * len(headers)
        row_a[headers.index("analysis")] = "综合1"
        row_a[headers.index("bind")] = "WT-A"
        row_a[headers.index("rule-bind")] = "WT-B"
        row_a[headers.index("name")] = "R1"
        row_a[headers.index("mode")] = "shutdown"
        row_b = list(row_a)
        row_b[headers.index("rule-bind")] = None
        row_b[headers.index("name")] = "R2"
        path = _write_book({"curtailment": [row_a, row_b]})
        tables, warnings, _ = eb.parse_workbook(path)
        self.assertEqual(warnings, [])
        payload = eb.curtailment_payloads(tables["curtailment"])[0]
        self.assertEqual(payload["bind_elements"], "WT-A", "组级 bind 取首行")
        self.assertEqual(payload["rules"][0]["bind_elements"], "WT-B")
        self.assertNotIn("bind_elements", payload["rules"][1], "留空=继承，不写键")


class TestAtomicRollbackWrite(unittest.TestCase):
    """回滚 SQL 必须原子落盘：中断不能留下截断文件被当成撤销面执行。"""

    def test_failed_replace_leaves_previous_content_and_no_temp(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "rollback.sql"
            target.write_text("-- previous", encoding="utf-8")
            with patch.object(eb.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    eb._write_text_atomic(target, "DELETE FROM T;")
            self.assertEqual(target.read_text(encoding="utf-8"), "-- previous")
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

    def test_success_replaces_content(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "rollback.sql"
            target.write_text("-- previous", encoding="utf-8")
            eb._write_text_atomic(target, "DELETE FROM T;")
            self.assertEqual(target.read_text(encoding="utf-8"), "DELETE FROM T;")
            self.assertEqual(list(Path(td).glob("*.tmp")), [])


class TestExcelFlagWiringP2(unittest.TestCase):
    """2026-11-15 P2 收口：turbine owner-id / roughness allow-info-mismatch 列 → argv。"""

    def setUp(self):
        self.tmpd = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpd.cleanup)

    def test_turbine_owner_id_forwards_to_argv(self):
        row = {"wtg": "a.wtg", "name": "WT1", "version-name": "v1",
               "owner-id": "OWN-1", "_row": 2}
        argv = eb.build_argv("turbine", [row], "MUPLocalDb_x_verify", False, "s",
                             [Path.cwd()], None, None)[0]
        self.assertIn("--owner-id", argv)
        self.assertEqual(argv[argv.index("--owner-id") + 1], "OWN-1")

    def test_turbine_owner_id_empty_does_not_forward(self):
        row = {"wtg": "a.wtg", "name": "WT1", "version-name": "v1", "_row": 2}
        argv = eb.build_argv("turbine", [row], "MUPLocalDb_x_verify", False, "s",
                             [Path.cwd()], None, None)[0]
        self.assertNotIn("--owner-id", argv)

    def test_turbine_group_takes_owner_id_from_first_row(self):
        """同版本多行（多密度）= 一次 --curves-json；机型本体列取首行。"""
        rows = [{"wtg": "a.wtg", "name": "WT1", "version-name": "v1",
                 "air-density": 1.225, "owner-id": "OWN-1", "_row": 2},
                {"wtg": "b.wtg", "name": "WT1", "version-name": "v1",
                 "air-density": 1.15, "owner-id": "OWN-1", "_row": 3}]
        argv = eb.build_argv("turbine", rows, "MUPLocalDb_x_verify", False, "s",
                             [Path.cwd()], None, None,
                             payload_dir=Path(self.tmpd.name))[0]
        self.assertIn("--curves-json", argv)
        self.assertIn("--owner-id", argv)
        self.assertEqual(argv[argv.index("--owner-id") + 1], "OWN-1")

    def test_turbine_multi_version_rows_split_into_create_then_add_version(self):
        """W19：同名不同版本 = 行序建型后逐版本 add-version（每行一次调用）。"""
        rows = [{"wtg": "a.wtg", "name": "WT1", "version-name": "v1",
                 "air-density": 1.225, "_row": 2},
                {"wtg": "b.wtg", "name": "WT1", "version-name": "v2",
                 "air-density": 1.15, "_row": 3},
                {"wtg": "c.wtg", "name": "WT1", "version-name": "v2",
                 "air-density": 1.10, "_row": 4}]
        calls = eb.build_argv("turbine", rows, "MUPLocalDb_x_verify", False, "s",
                              [Path.cwd()], None, None,
                              payload_dir=Path(self.tmpd.name),
                              turbine_on_existing="replace")
        self.assertEqual(len(calls), 2)
        first, second = calls
        self.assertEqual(first[first.index("--version-name") + 1], "v1")
        self.assertEqual(first[first.index("--on-existing") + 1], "replace")
        self.assertIn("--wtg", first)
        self.assertEqual(second[second.index("--version-name") + 1], "v2")
        self.assertEqual(second[second.index("--on-existing") + 1], "add-version")
        self.assertIn("--curves-json", second)   # 同版本两行密度

    def test_turbine_skip_policy_reuses_existing_versions_on_add_version(self):
        """链级沿用 + 多版本重跑：首版本被 skip，后续 add-version 必须保留既有
        版本曲线（--version-on-existing skip），不能默认 fail 卡在中段。"""
        rows = [{"wtg": "a.wtg", "name": "WT1", "version-name": "v1", "_row": 2},
                {"wtg": "b.wtg", "name": "WT1", "version-name": "v2", "_row": 3}]
        calls = eb.build_argv("turbine", rows, "db", True, None, [Path.cwd()], None,
                              None, payload_dir=Path(self.tmpd.name),
                              turbine_on_existing="skip")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--version-on-existing", calls[0])
        second = calls[1]
        self.assertEqual(second[second.index("--on-existing") + 1], "add-version")
        self.assertEqual(second[second.index("--version-on-existing") + 1], "skip")

    def test_turbine_skip_policy_keeps_row_version_on_existing(self):
        rows = [{"wtg": "a.wtg", "name": "WT1", "version-name": "v1", "_row": 2},
                {"wtg": "b.wtg", "name": "WT1", "version-name": "v2",
                 "version-on-existing": "fail", "_row": 3}]
        calls = eb.build_argv("turbine", rows, "db", True, None, [Path.cwd()], None,
                              None, payload_dir=Path(self.tmpd.name),
                              turbine_on_existing="skip")
        second = calls[1]
        self.assertEqual(second[second.index("--version-on-existing") + 1], "fail")

    def test_turbine_row_on_existing_column_wins_over_chain_policy(self):
        rows = [{"wtg": "a.wtg", "name": "WT1", "version-name": "v1",
                 "on-existing": "add-version", "_row": 2}]
        argv = eb.build_argv("turbine", rows, "db", True, None,
                             [Path.cwd()], None, None,
                             turbine_on_existing="replace")[0]
        self.assertEqual(argv[argv.index("--on-existing") + 1], "add-version")

    def test_turbine_second_version_cannot_override_policy(self):
        rows = [{"wtg": "a.wtg", "name": "WT1", "version-name": "v1", "_row": 2},
                {"wtg": "b.wtg", "name": "WT1", "version-name": "v2",
                 "on-existing": "replace", "_row": 3}]
        with self.assertRaises(eb.BuildError):
            eb.build_argv("turbine", rows, "db", True, None, [Path.cwd()], None, None,
                          payload_dir=Path(self.tmpd.name))

    def test_turbine_first_version_policy_column_alone_is_not_a_conflict(self):
        """W19：on-existing 只写在首版本行是合法版式（它不属于机型本体一致性列）。"""
        rows = [{"wtg": "a.wtg", "name": "WT1", "version-name": "v1",
                 "on-existing": "replace", "_row": 2},
                {"wtg": "b.wtg", "name": "WT1", "version-name": "v2", "_row": 3}]
        self.assertEqual(eb._turbine_group_conflicts("WT1", rows), [])
        calls = eb.build_argv("turbine", rows, "db", True, None, [Path.cwd()], None,
                              None, payload_dir=Path(self.tmpd.name))
        self.assertEqual(calls[0][calls[0].index("--on-existing") + 1], "replace")
        self.assertEqual(calls[1][calls[1].index("--on-existing") + 1], "add-version")

    def test_turbine_first_version_policy_conflict_is_build_error(self):
        rows = [{"wtg": "a.wtg", "name": "WT1", "version-name": "v1",
                 "on-existing": "replace", "_row": 2},
                {"wtg": "b.wtg", "name": "WT1", "version-name": "v1",
                 "air-density": 1.1, "on-existing": "skip", "_row": 3}]
        with self.assertRaises(eb.BuildError):
            eb.build_argv("turbine", rows, "db", True, None, [Path.cwd()], None, None,
                          payload_dir=Path(self.tmpd.name))

    def test_turbine_reference_row_emits_verify_existing_only(self):
        row = {"name": "WT1", "version-name": "v1", "existing-type": "WT-Lib",
               "existing-version": "v9", "existing-type-id": "type-9",
               "_row": 2}
        argv = eb.build_argv("turbine", [row], "db", True, None,
                             [Path.cwd()], None, None)[0]
        self.assertIn("--verify-existing", argv)
        self.assertNotIn("--wtg", argv)
        self.assertNotIn("--on-existing", argv)
        self.assertEqual(argv[argv.index("--existing-type") + 1], "WT-Lib")
        self.assertEqual(argv[argv.index("--existing-version") + 1], "v9")
        self.assertEqual(argv[argv.index("--existing-type-id") + 1], "type-9")

    def test_turbine_row_requires_wtg_or_existing_type(self):
        rows = [{"name": "WT1", "version-name": "v1", "_row": 2}]
        errors, _warnings = eb.validate_tables({"turbine": rows}, [Path.cwd()])
        joined = "；".join(errors)
        self.assertIn("缺 wtg", joined)

    def test_turbine_group_owner_id_conflict_is_build_error(self):
        rows = [{"wtg": "a.wtg", "name": "WT1", "version-name": "v1",
                 "air-density": 1.225, "owner-id": "OWN-1", "_row": 2},
                {"wtg": "b.wtg", "name": "WT1", "version-name": "v2",
                 "air-density": 1.15, "owner-id": "OWN-2", "_row": 3}]
        with self.assertRaises(eb.BuildError):
            eb.build_argv("turbine", rows, "MUPLocalDb_x_verify", False, "s",
                          [Path.cwd()], None, None,
                          payload_dir=Path(self.tmpd.name))

    def test_roughness_allow_info_mismatch_forwards_to_argv(self):
        row = {"source": "ESA10m_2020", "allow-info-mismatch": True, "_row": 2}
        argv = eb.build_argv("roughness", [row], "MUPLocalDb_x_verify", False, "s",
                             [Path.cwd()], None, None)[0]
        self.assertIn("--allow-info-mismatch", argv)

    def test_roughness_allow_info_mismatch_empty_does_not_forward(self):
        row = {"source": "ESA10m_2020", "_row": 2}
        argv = eb.build_argv("roughness", [row], "MUPLocalDb_x_verify", False, "s",
                             [Path.cwd()], None, None)[0]
        self.assertNotIn("--allow-info-mismatch", argv)

    def test_roughness_geodata_replace_policy_forwards_replace(self):
        # 链级「覆盖（重建）」：geodata 行没有 --on-existing 通道，必须转成写者的
        # --replace，否则既有站点挂载会让写者继续报 CONFLICT。
        row = {"geodata": "ESA_WorldCover_10m_2020", "_row": 2}
        argv = eb.build_argv("roughness", [row], "MUPLocalDb_x_verify", False, "s",
                             [Path.cwd()], None, None,
                             vault_on_existing="replace")[0]
        self.assertIn("--replace", argv)

    def test_roughness_geodata_skip_policy_does_not_forward_replace(self):
        row = {"geodata": "ESA_WorldCover_10m_2020", "_row": 2}
        argv = eb.build_argv("roughness", [row], "MUPLocalDb_x_verify", False, "s",
                             [Path.cwd()], None, None,
                             vault_on_existing="skip")[0]
        self.assertNotIn("--replace", argv)

    def test_roughness_stack_row_is_not_overridden_by_replace_policy(self):
        row = {"geodata": "ESA_WorldCover_10m_2020", "stack": True, "_row": 2}
        argv = eb.build_argv("roughness", [row], "MUPLocalDb_x_verify", False, "s",
                             [Path.cwd()], None, None,
                             vault_on_existing="replace")[0]
        self.assertIn("--stack", argv)
        self.assertNotIn("--replace", argv)


class TestTerrainProbePerSourceMode(unittest.TestCase):
    """P1 #3（2026-11-17）：terrain 写后探针必须按**行上声明的来源**取判据。

    两种模式在库里留下的对象不是同一批：
      · `--mount-stream` 只写挂载三行（EnvironmentData + DataSource +
        Case_EnvironmentDatas），**不写** dbo.GeoData / dbo.Files；
      · `--tif` 一定写全局库两行（Files + GeoData），不带 site/mount-site 时没有挂载行。

    此前 terrain 的 outputProbe 恒为 `terrain_mounted`：tif 全局导入必被记
    「写后探针 missing」判失败。反过来若统一改成 `terrain_geodata_rows`，
    mount-stream 又会被同样误杀。两个方向各钉一条，缺一不可。
    """

    def _run(self, sheets, marker_rows):
        calls = []
        path = _write_book(sheets)
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_rows_by_marker(marker_rows),
                              runner=_rollback_runner(calls), sql_runner=_ok_sql)
        step = next(s for s in report["steps"] if s["sheet"] == "terrain")
        return report, step, calls

    def test_mount_stream_row_asserts_mount_not_geodata(self):
        """mount-stream 行：GeoData=0（本来就该是 0）不得判失败，判据是挂载行。"""
        report, step, calls = self._run(
            {"site": [SAMPLE_SITE], "terrain": [SAMPLE_TERRAIN]},
            {"MTDSiteOrographyData": 1, "dbo.GeoData": 0})

        self.assertTrue(report["ok"], report["stopped"])
        self.assertEqual(step["status"], "ok", step.get("reason"))
        probes = [item["probe"] for item in step["probes"]["output"]]
        self.assertEqual(probes, ["terrain_mounted"], probes)
        self.assertIn("--mount-stream", next(c for c in calls if "terrain" in c[0])[1])

    def test_tif_row_asserts_geodata_not_mount(self):
        """tif 全局行：没有挂载行（MTDSiteOrographyData=0）不得判失败，判据是 GeoData。"""
        with tempfile.TemporaryDirectory() as tmp:
            tif = Path(tmp) / "dem.tif"
            tif.write_bytes(b"II*\x00")
            # 列序见 TERRAIN_COLUMNS：site, mount-stream, tif, terrain-name, ...
            row = [None, None, str(tif), "地形A", None, None, None, None, None,
                   None, None, None, None, None, None]
            report, step, calls = self._run(
                {"site": [SAMPLE_SITE], "terrain": [row]},
                {"MTDSiteOrographyData": 0, "dbo.GeoData": 1})

        self.assertTrue(report["ok"], report["stopped"])
        self.assertEqual(step["status"], "ok", step.get("reason"))
        probes = [item["probe"] for item in step["probes"]["output"]]
        self.assertEqual(probes, ["terrain_geodata_rows"], probes)
        self.assertIn("--tif", next(c for c in calls if "terrain" in c[0])[1])

    def test_tiles_only_row_runs_no_output_probe(self):
        """只声明分幅的行本轮不产出调用 ⇒ 也没有写后断言可做（不是「必然 missing」）。"""
        row = [None, None, None, None, None, None, None, None, None,
               None, None, None, None, None, None, None, None, "N39E116", None, None]
        calls = []
        path = _write_book({"terrain": [row]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_rows_by_marker({}), runner=_rollback_runner(calls),
                              sql_runner=_ok_sql)
        step = next(s for s in report["steps"] if s["sheet"] == "terrain")
        self.assertEqual(step["status"], "ok", step.get("reason"))
        self.assertEqual(step["calls"], [])
        # 闸门照跑，但目标清单为空 ⇒ 一条断言都没发（不是发了一条必然 missing 的）。
        self.assertEqual(step["probes"]["output"], [])
        self.assertIn("deferred", step)


class TestQueueLevelExceptionDiagnostics(unittest.TestCase):
    """P1 #5（2026-11-17）：队列级异常不得留下「报了失败却没有原因」的报告。

    事故原路径：接口通道/预检/build_argv 自身抛错时异常直接冒到 main，落盘 manifest
    停在 running，报告是 {ok:false, steps:[], errors:[]}——调用方无从知道为什么失败，
    也看不到那次已发起调用的撤销面。修法：异常收敛成一次失败运行（原因进 errors、
    在飞调用按中断同口径补进 rollback_plan），随后照常自动回滚 + 落终态 manifest。
    """

    def test_exception_mid_call_is_reported_and_rolled_back(self):
        def exploding_runner(script, command, work_dir):
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "rollback.sql").write_text("-- rollback project\nDELETE x;\n",
                                                   encoding="utf-8")
            raise RuntimeError("通道炸了\n第二行细节")

        sql_seen = []

        def _sql(db, sql):
            sql_seen.append(sql)
            return {"ok": True, "exit_code": 0, "message": ""}

        path = _write_book({"project": [SAMPLE_PROJECT]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=exploding_runner,
                              sql_runner=_sql)

        self.assertFalse(report["ok"])
        self.assertFalse(report["interrupted"], "队列级异常不是用户中断，两者不能混记")
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failure_stage"], "chain")
        self.assertEqual(report["errors"], ["RuntimeError: 通道炸了"], report["errors"])
        self.assertIn("队列级异常中止", report["stopped"])
        # 已发起未返回的那次调用必须在撤销面里，且撤销面真跑过。
        item = next(i for i in report["rollback_plan"] if i["sheet"] == "project")
        self.assertTrue(item["interrupted"])
        self.assertFalse(item["interface_ok"])
        self.assertTrue(item["sql_path"] and Path(item["sql_path"]).is_file())
        self.assertEqual(len(sql_seen), 1, sql_seen)
        self.assertIn("rollback project", sql_seen[0])
        self.assertTrue(report["rollback_summary"]["ok"], report["rollback_summary"])
        calls = [c for step in report["steps"] for c in (step.get("calls") or [])]
        self.assertEqual([c["code"] for c in calls], ["exception"])

    def test_main_returns_chain_exit_and_persists_the_reason(self):
        """main 必须把这类失败当运行期失败（EXIT_CHAIN），并把原因写进 manifest。"""
        path = _write_book({"project": [SAMPLE_PROJECT]})
        report = {
            "ok": False, "mode": "apply", "db": "MUPLocalDb_x_verify",
            "errors": ["RuntimeError: 通道炸了"], "warnings": [], "steps": [],
            "stopped": "队列级异常中止", "interrupted": False,
            "failure_stage": "chain", "rollback_gaps": [], "rollback_plan": [],
            "rollback_summary": {"ok": True, "mode": "rollback", "segments": [],
                                 "errors": [], "gaps": [], "stopped": None},
        }
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            with patch.object(eb, "run_chain", return_value=report), \
                    redirect_stdout(StringIO()):
                rc = eb.main(["--excel", str(path), "--db", "MUPLocalDb_x_verify",
                              "--apply", "--out-dir", str(out_dir), "--json"])
            self.assertEqual(rc, eb.EXIT_CHAIN)
            manifest = json.loads(
                (out_dir / "excel_build_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["errors"], ["RuntimeError: 通道炸了"])
            self.assertEqual(manifest["failure_stage"], "chain")


class TestVerifyEntryPayload(unittest.TestCase):
    """写后校验证据进 manifest：成功留 verify，失败留 verify_checks。"""

    def test_success_keeps_verify_detail(self):
        payload = eb._verify_entry_payload({
            "ok": True, "data": {"verify": {"checks": [{"target": "EnvironmentData"}]}},
        })
        self.assertIn("verify", payload)
        self.assertNotIn("verify_checks", payload)

    def test_failure_keeps_checks_for_postmortem(self):
        checks = [{"mismatch": "Density", "want": "2", "got": "3"}]
        payload = eb._verify_entry_payload({
            "ok": False, "data": {"checks": checks,
                                 "auto_rollback": {"ok": True, "executed": True}},
        })
        self.assertEqual(payload["verify_checks"], checks)
        self.assertNotIn("verify", payload)

    def test_empty_data_is_silent(self):
        self.assertEqual(eb._verify_entry_payload({"ok": True, "data": {}}), {})


class TestWriterCallWarnings(unittest.TestCase):
    """weather 的 mast-txt 转换提示要进链级 warnings 与调用条目（成功路径也不静默）。"""

    def test_extracts_and_filters_conversion_warnings(self):
        self.assertEqual(
            eb._writer_call_warnings({"mast_txt_conversion": {
                "warnings": ["不是 UTF-8", "  ", "按 gb18030 解码"]}}),
            ["不是 UTF-8", "按 gb18030 解码"])
        self.assertEqual(eb._writer_call_warnings({}), [])
        self.assertEqual(eb._writer_call_warnings(None), [])

    def test_surfaces_structured_writer_warnings(self):
        """data.warnings（成功路径降级提示）进链级 warnings；无 message 的条目跳过。"""
        self.assertEqual(
            eb._writer_call_warnings({"warnings": [
                {"message": "已自动按 UseTurbulence=0 写入"},
                {"code": "no_message"},
                "字符串告警",
                "字符串告警",
            ]}),
            ["已自动按 UseTurbulence=0 写入", "字符串告警"])
        self.assertEqual(eb._writer_call_warnings({"warnings": "x"}), [])

    def test_surfaces_writer_notes_without_duplicating(self):
        # 大风场把「非密度推力曲线 GUI 显示为空」写进 data.notes 与 plan.notes；
        # 两处同一句只报一次（链级 warnings 不该被重复刷屏）。
        note = "推力曲线 X 的类型不是 MUPWindTurbineTypeAirDensityCurve"
        self.assertEqual(
            eb._writer_call_warnings({"notes": [note, " "],
                                      "plan": {"notes": [note]}}),
            [note])
        # CFD 的 skip 沿用说明只在 plan.notes 里。
        self.assertEqual(
            eb._writer_call_warnings({"plan": {"notes": ["沿用已有 CFD 风向 270"]}}),
            ["沿用已有 CFD 风向 270"])
        # 形状不对的 notes 一律忽略，不抛。
        self.assertEqual(eb._writer_call_warnings({"notes": "x", "plan": {"notes": "y"}}), [])
        self.assertEqual(eb._writer_call_warnings({"notes": None, "plan": []}), [])

    def test_chain_report_surfaces_weather_conversion_warning(self):
        calls = []
        base = _rollback_runner(calls)

        def runner(script, command, work_dir):
            result = base(script, command, work_dir)
            if script == "mup_weather_import.py":
                result = dict(result)
                result["data"] = {"mast_txt_conversion": {
                    "warnings": ["文件不是 UTF-8，已按 gb18030 解码"]}}
            return result

        mapping_row = dict(zip(HEADERS["mapping"],
                               ["样例站", 1.0, 2.0, 3.0, 4.0, None, None, None, None,
                                125.0, 100.0, "Map1", None, None, None, None]))
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE],
                            "terrain": [SAMPLE_TERRAIN], "weather": [SAMPLE_WEATHER],
                            "element": [list(SAMPLE_ELEMENT_MAST)],
                            "mapping": [list(mapping_row.values())]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_rows_by_marker({"dbo.Configurations": 0}),
                              runner=runner)
        self.assertTrue(report["ok"], report["stopped"])
        hits = [w for w in report["warnings"] if "gb18030" in w]
        self.assertTrue(hits, report["warnings"])
        weather_step = next(s for s in report["steps"] if s["sheet"] == "weather")
        self.assertTrue(weather_step["calls"][0]["warnings"])


class TestVaultPreflight(unittest.TestCase):
    """运行前 vault 预检：命中即停链（不调任何接口），policy 由调用方决定后重跑。"""

    SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]

    def _book(self, tmp: Path, tif: Path) -> Path:
        terrain = ["样例站", None, str(tif), "地形A", 4531, None, None, None,
                   None, None, None, None, None, None, 0, None, None, None,
                   None, None, None]
        return _write_book({"site": [self.SITE], "terrain": [terrain]})

    def _vault_with(self, tmp: Path, name: str, payload: bytes) -> Path:
        vault = tmp / "vault"
        target = vault / "DATAFILES" / "OROGRAPHY" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return vault

    def test_existing_target_blocks_before_any_call(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tif = tmp / "dem.tif"
            tif.write_bytes(b"TIFFDATA")
            vault = self._vault_with(tmp, "dem.tif", b"TIFFDATA")
            calls = []

            def _runner(script, command, work_dir):
                calls.append(command)
                return {"exit_code": 0, "ok": True, "message": "ok",
                        "code": "ok", "issues": [], "data": {}}

            with patch.object(eb.mw, "_query_rows", return_value=[]):
                report = eb.run_chain(
                    self._book(tmp, tif), "MUPLocalDb_x_verify", apply=True,
                    out_dir=tmp / "out", vault_root=str(vault),
                    query_rows=_fake_rows(1), runner=_runner,
                    vault_preflight=True)
            self.assertFalse(report["ok"])
            self.assertEqual(report["failure_stage"], "preflight")
            self.assertEqual(calls, [])
            self.assertEqual(report["steps"], [])
            target = report["vault_collisions"]["targets"][0]
            self.assertTrue(target["exists"])
            self.assertTrue(target["skip_ok"])
            self.assertTrue(any("已有同名文件" in e for e in report["errors"]))

    def test_skip_policy_forwards_on_existing_to_writer(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tif = tmp / "dem.tif"
            tif.write_bytes(b"TIFFDATA")
            vault = self._vault_with(tmp, "dem.tif", b"TIFFDATA")
            calls = []

            def _runner(script, command, work_dir):
                calls.append(command)
                return {"exit_code": 0, "ok": True, "message": "ok",
                        "code": "ok", "issues": [], "data": {}}

            with patch.object(eb.mw, "_query_rows", return_value=[]):
                report = eb.run_chain(
                    self._book(tmp, tif), "MUPLocalDb_x_verify", apply=True,
                    out_dir=tmp / "out", vault_root=str(vault),
                    query_rows=_fake_rows(1), runner=_runner,
                    vault_preflight=True, vault_on_existing="skip")
            self.assertTrue(report["ok"], report["stopped"])
            terrain_calls = [c for c in calls if "mup_terrain_import.py" in str(c)]
            self.assertEqual(len(terrain_calls), 1)
            command = terrain_calls[0]
            idx = command.index("--on-existing")
            self.assertEqual(command[idx + 1], "skip")
            self.assertTrue(any("跳过上传" in w for w in report["warnings"]))
            self.assertTrue(report["vault_preflight"]["checked"])

    def test_skip_policy_blocks_when_size_differs(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tif = tmp / "dem.tif"
            tif.write_bytes(b"TIFFDATA")
            vault = self._vault_with(tmp, "dem.tif", b"OTHER-SIZE")
            with patch.object(eb.mw, "_query_rows", return_value=[]):
                report = eb.run_chain(
                    self._book(tmp, tif), "MUPLocalDb_x_verify", apply=True,
                    out_dir=tmp / "out", vault_root=str(vault),
                    query_rows=_fake_rows(1),
                    runner=lambda *a: self.fail("不得调接口"),
                    vault_preflight=True, vault_on_existing="skip")
            self.assertFalse(report["ok"])
            self.assertTrue(any("大小不一致" in e for e in report["errors"]))

    def test_db_conflict_replace_blocks_when_facts_unverified(self):
        """replace 只在既有登记事实可核（linked_ok）时放行；读通道形状异常必须停链。

        2026-11-27：库内同名登记不再一律拦 replace——能确认「同一行、同一文件」时允许
        就地刷新；但事实无法核验（这里假读通道返回 1 列）必须 fail-closed，不得带病覆盖。
        """
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tif = tmp / "dem.tif"
            tif.write_bytes(b"TIFFDATA")
            vault = self._vault_with(tmp, "dem.tif", b"TIFFDATA")
            with patch.object(eb.mw, "_query_rows", return_value=[["row"]]):
                report = eb.run_chain(
                    self._book(tmp, tif), "MUPLocalDb_x_verify", apply=True,
                    out_dir=tmp / "out", vault_root=str(vault),
                    query_rows=_fake_rows(1),
                    runner=lambda *a: self.fail("不得调接口"),
                    vault_preflight=True, vault_on_existing="replace")
            self.assertFalse(report["ok"])
            self.assertEqual(report["failure_stage"], "preflight")
            self.assertEqual(report["steps"], [])
            self.assertTrue(any("既有登记不能安全覆盖" in e for e in report["errors"]),
                            report["errors"])

    def test_weather_is_reported_as_non_colliding_note(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            vault = tmp / "vault"
            vault.mkdir()
            tables = {"weather": [{"name": "M1"}]}
            report = eb._preflight_vault_targets(tables, "MUPLocalDb_x_verify", vault, [tmp])
            target = report["targets"][0]
            self.assertEqual(target["kind"], "weather")
            self.assertFalse(target["checked"])
            self.assertIn("GUID", target["reason"])
            blocking, _warnings = eb._evaluate_vault_preflight(report, "fail")
            self.assertEqual(blocking, [])

    def test_probe_failure_blocks_even_when_checked_false(self):
        """探测没得出行论也必须停链：checked=False 不是「无需检查」。

        回归（2026-11-25 内网）：FTP 预检失败被 `target.get("checked", True)` 当
        不适用放过，链照常走到 terrain 步，写者随后在同一个 FTP 上裸崩。
        """
        report = {
            "checked": True, "requires_vault": True,
            "targets": [{"kind": "terrain", "title": "dem", "checked": False,
                         "exists": False,
                         "error": "FTP 存在性检查失败：<连接被拒>"}],
        }
        blocking, warnings_out = eb._evaluate_vault_preflight(report, "fail")
        self.assertEqual(warnings_out, [])
        self.assertTrue(any("探测失败" in e and "连接被拒" in e for e in blocking))


class TestTurbinePreflight(unittest.TestCase):
    """W18-3：机型同名纳入运行前预检（与 vault 同名同一个「写前停链」闸）。"""

    @staticmethod
    def _row(name="WT6250D220-Test"):
        row = [None] * len(HEADERS["turbine"])
        row[0] = str(Path(eb.BASE_DIR) / "samples" / "excel_build_sample.wtg")
        row[1] = name
        row[2] = "Cp0.429"
        return row

    def _facts(self, **overrides):
        facts = {"name": "WT6250D220-Test", "checked": True, "exists": True,
                 "duplicate": False, "skip_ok": True, "reason": "", "id": "old-id",
                 "version_count": 1, "power_curve_rows": 1, "thrust_curve_rows": 1,
                 "versions": [{"name": "Cp0.429", "id": "version-1"}]}
        facts.update(overrides)
        return facts

    def test_existing_name_blocks_before_any_call(self):
        path = _write_book({"turbine": [self._row()]})
        with patch.object(eb.turbine_io, "probe_existing_type",
                          return_value=self._facts()):
            report = eb.run_chain(
                path, "MUPLocalDb_x_verify", apply=False,
                out_dir=Path(tempfile.mkdtemp()),
                runner=lambda *a: self.fail("不得调接口"),
                vault_preflight=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["failure_stage"], "preflight")
        self.assertEqual(report["steps"], [])
        self.assertTrue(any("同名机型" in e for e in report["errors"]), report["errors"])
        target = report["turbine_collisions"]["targets"][0]
        self.assertEqual(target["name"], "WT6250D220-Test")
        self.assertTrue(target["exists"])

    def test_skip_forwarded_to_writer_on_existing(self):
        row = {"_row": 2, "wtg": str(Path(eb.BASE_DIR) / "samples" / "excel_build_sample.wtg"),
               "name": "WT6250D220-Test", "version-name": "Cp0.429"}
        argv = eb.build_argv("turbine", [row], "db", True, None,
                             [Path(eb.BASE_DIR)], None, None,
                             turbine_on_existing="skip")[0]
        idx = argv.index("--on-existing")
        self.assertEqual(argv[idx + 1], "skip")
        # 缺省 fail 不传，保持既有 argv 形状逐字不变。
        base = eb.build_argv("turbine", [row], "db", True, None,
                             [Path(eb.BASE_DIR)], None, None)[0]
        self.assertNotIn("--on-existing", base)

    def test_evaluate_matrix(self):
        report = {"targets": [self._facts()]}
        blocking, warnings_out = eb._evaluate_turbine_preflight(report, "fail")
        self.assertTrue(any("同名机型" in e for e in blocking))
        self.assertEqual(warnings_out, [])

        blocking, warnings_out = eb._evaluate_turbine_preflight(report, "skip")
        self.assertEqual(blocking, [])
        self.assertTrue(any("跳过导入" in w for w in warnings_out))

        blocking, _ = eb._evaluate_turbine_preflight(
            {"targets": [self._facts(skip_ok=False, reason="缺设计")]}, "skip")
        self.assertTrue(any("不能直接沿用" in e for e in blocking))

        blocking, warnings_out = eb._evaluate_turbine_preflight(report, "replace")
        self.assertEqual(blocking, [])
        self.assertTrue(any("改名归档" in w for w in warnings_out))

        blocking, _ = eb._evaluate_turbine_preflight(
            {"targets": [self._facts(duplicate=True, reason="同名行不唯一")]},
            "replace")
        self.assertTrue(any("不唯一" in e for e in blocking))

        blocking, _ = eb._evaluate_turbine_preflight(
            {"targets": [self._facts(checked=False, exists=False, error="boom")]},
            "skip")
        self.assertTrue(any("同名预检失败" in e for e in blocking))

        blocking, _ = eb._evaluate_turbine_preflight(report, "bogus")
        self.assertTrue(any("turbine-on-existing" in e for e in blocking))

    # ── W19：多版本 / 机型库引用 的预检口径 ──

    def test_preflight_report_collects_planned_versions_and_curve_facts(self):
        rows = [{"_row": 2, "wtg": "a.wtg", "name": "WT1", "version-name": "v1"},
                {"_row": 3, "wtg": "b.wtg", "name": "WT1", "version-name": "v2"}]
        with patch.object(eb.turbine_io, "probe_existing_type",
                          return_value=self._facts(name="WT1", power="p-1",
                                                   thrust="t-1")), \
                patch.object(eb.turbine_io, "probe_curve_versions",
                             return_value={"versions": ["v1"]}) as probe:
            report = eb._preflight_turbine_targets({"turbine": rows}, "db")
        target = report["targets"][0]
        self.assertEqual([item["version"] for item in target["planned_versions"]],
                         ["v1", "v2"])
        self.assertEqual(target["curve_versions"], ["v1"])
        probe.assert_called_once_with("db", "p-1", "t-1")

    def test_multi_version_add_version_is_not_blocked_but_warns_clash(self):
        report = {"targets": [self._facts(
            planned_versions=[{"version": "Cp0.429", "reference": False, "rows": [2]},
                              {"version": "Cp0.500", "reference": False, "rows": [3]}],
            curve_versions=["Cp0.429"])]}
        blocking, warnings = eb._evaluate_turbine_preflight(report, "add-version")
        self.assertEqual(blocking, [])
        self.assertTrue(any("追加版本 Cp0.429、Cp0.500" in w for w in warnings), warnings)
        self.assertTrue(any("已存在同名曲线版本（Cp0.429）" in w for w in warnings), warnings)

    def test_reference_mode_passes_when_version_has_curves(self):
        report = {"targets": [self._facts(
            planned_versions=[{"version": "Cp0.429", "reference": True, "rows": [2]}],
            curve_versions=["Cp0.429"])]}
        blocking, warnings = eb._evaluate_turbine_preflight(report, "fail")
        self.assertEqual(blocking, [])
        self.assertTrue(any("直接选用库内机型" in w for w in warnings), warnings)

    def test_reference_mode_blocks_when_type_missing(self):
        report = {"targets": [self._facts(
            exists=False, skip_ok=False,
            planned_versions=[{"version": "Cp0.429", "reference": True, "rows": [2]}],
            curve_versions=[])]}
        blocking, _ = eb._evaluate_turbine_preflight(report, "fail")
        self.assertTrue(any("引用模式要求库内已有" in e for e in blocking), blocking)

    def test_reference_mode_blocks_when_version_lacks_curves(self):
        report = {"targets": [self._facts(
            planned_versions=[{"version": "Cp0.500", "reference": True, "rows": [2]}],
            curve_versions=["Cp0.429"])]}
        blocking, _ = eb._evaluate_turbine_preflight(report, "fail")
        self.assertTrue(any("在曲线侧不存在" in e for e in blocking), blocking)


class TestObjectPreflightReuse(unittest.TestCase):
    """容器对象（project/site/weather）同名时的容错语义。

    内网 2026-11-27：重跑第一步就撞上旧运行留下的工程/站点/气象行。预检必须
    给出「跳过＝沿用并接管归属」的可执行路径，而不是只报冲突；混排（有既有行
    又有新行）超出写者能力时要在写库之前讲清楚。
    """

    DB = "MUPLocalDb_object_reuse_verify"

    @staticmethod
    def _target(kind, name, **kw):
        base = {"kind": kind, "name": name, "checked": True, "exists": True,
                "duplicate": False, "id": name + "-id",
                "owner_id": "old-owner", "owner_login": "old-login",
                "access_level": 2, "skip_ok": True, "replace_ok": False,
                "reason": ""}
        base.update(kw)
        return base

    def test_skip_builds_owner_and_value_takeover_with_rollback(self):
        tables = {
            "project": [{"name": "工程A", "latitude": 40.1, "longitude": 116.2}],
            "site": [{"name": "站点A", "epsg": 4531}],
            "weather": [{"name": "气象A"}],
        }
        report = {"checked": True, "targets": [
            self._target("project", "工程A", latitude=39.0, longitude=115.0),
            self._target("site", "站点A", projection=""),
            # 气象已归当前账号：不该再发 OwnerId UPDATE
            self._target("weather", "气象A", owner_id="new-owner",
                         owner_login="当前登录"),
        ]}
        steps = eb._build_reuse_steps(
            tables, self.DB, "skip", "new-owner", "当前登录",
            report, {"targets": []}, None)
        self.assertEqual(set(steps), {"project", "site", "weather"})
        project_sql = "\n".join(steps["project"]["stmts"])
        self.assertIn("UPDATE dbo.Projects SET OwnerId=N'new-owner'", project_sql)
        self.assertIn("UPDATE dbo.Projects SET Latitude=40.1,Longitude=116.2",
                      project_sql)
        project_rb = "\n".join(steps["project"]["rollback"])
        self.assertIn("OwnerId=N'old-owner'", project_rb)
        self.assertIn("Latitude=39.0,Longitude=115.0", project_rb)
        site_sql = "\n".join(steps["site"]["stmts"])
        self.assertIn("UPDATE dbo.Sites SET OwnerId=N'new-owner'", site_sql)
        self.assertIn("UPDATE dbo.Sites SET Projection=", site_sql)
        self.assertIn("SET Projection=NULL", "\n".join(steps["site"]["rollback"]))
        self.assertEqual(steps["weather"]["stmts"], [])

    def test_replace_is_delegated_only_when_rebuild_is_safe(self):
        tables = {"project": [{"name": "工程A"}]}
        report = {"checked": True, "targets": [
            self._target("project", "工程A", replace_ok=True)]}
        steps = eb._build_reuse_steps(
            tables, self.DB, "replace", "new-owner", "当前登录",
            report, {"targets": []}, None)
        self.assertNotIn("project", steps)

    def test_mixed_rows_block_before_any_write(self):
        tables = {"project": [{"name": "工程A"}, {"name": "工程B"}]}
        report = {"checked": True, "targets": [
            self._target("project", "工程A")]}
        gaps = eb._object_reuse_gaps(tables, report, "skip", {})
        self.assertTrue(any("混排" in g for g in gaps), gaps)

    def test_mixed_is_allowed_when_chain_reuse_covers_the_sheet(self):
        tables = {"project": [{"name": "工程A"}]}
        report = {"checked": True, "targets": [
            self._target("project", "工程A")]}
        gaps = eb._object_reuse_gaps(
            tables, report, "skip", {"project": {"stmts": [], "rollback": [],
                                                "reason": "沿用"}})
        self.assertEqual(gaps, [])

    def test_replace_with_safe_rebuilds_needs_no_reuse_step(self):
        tables = {"project": [{"name": "工程A"}]}
        report = {"checked": True, "targets": [
            self._target("project", "工程A", replace_ok=True)]}
        self.assertEqual(eb._object_reuse_gaps(tables, report, "replace", {}), [])

    def test_turbine_skip_takeover_updates_owner(self):
        report = {"targets": [
            self._target("turbine", "WT5000D220CS", owner_id="old-owner",
                         owner_login="旧账号", skip_ok=True, id="wt-id")]}
        takeover = eb._turbine_takeover(report, "new-owner", "当前登录")
        self.assertIsNotNone(takeover)
        self.assertEqual(takeover["stmts"],
                         ["UPDATE dbo.WTType SET OwnerId=N'new-owner' WHERE Id=N'wt-id';"])
        self.assertEqual(takeover["rollback"],
                         ["UPDATE dbo.WTType SET OwnerId=N'old-owner' WHERE Id=N'wt-id';"])
        self.assertTrue(any("接管" in w for w in takeover["warnings"]))

    def test_turbine_takeover_is_noop_when_owner_matches(self):
        report = {"targets": [
            self._target("turbine", "WT", owner_id="new-owner",
                         owner_login="当前登录")]}
        self.assertIsNone(eb._turbine_takeover(report, "new-owner", "当前登录"))

    def test_skip_requires_skip_ok(self):
        report = {"checked": True, "targets": [
            self._target("weather", "气象A", skip_ok=False,
                         reason="既有气象对象没有 ClimatologyHeights 层")]}
        blocking, _ = eb._evaluate_object_preflight(report, "skip", "当前登录")
        self.assertTrue(any("不能直接沿用" in e for e in blocking), blocking)

    def test_roughness_geodata_reuse_skips_when_same_mount(self):
        """内网 2026-12-01：工作簿 --geodata + --index-file 与站点既有挂载同源时，
        链级沿用必须跳过该步，不能再撞写者的「站点已有粗糙度挂载」冲突闸门。"""
        tables = {"roughness": [{"geodata": "83db0140",
                                 "index-file": "ESA2020.txt",
                                 "site": "站点A", "info-type": "index"}]}
        probe = {"checked": True, "equivalent": True, "mounted": True,
                 "env_id": "env-1", "geodata_id": "g-1",
                 "geodata_title": "ESA_WorldCover_10m_2020",
                 "owner_id": "old-owner", "owner_login": "", "note": ""}
        with mock.patch.object(eb.roughness_io, "existing_geodata_mount",
                               return_value=probe):
            steps = eb._build_reuse_steps(
                tables, self.DB, "skip", "new-owner", "当前登录",
                {"targets": []}, {"targets": []}, "站点A")
        self.assertIn("roughness", steps)
        self.assertIn("同源", steps["roughness"]["reason"])
        self.assertEqual(steps["roughness"]["stmts"],
                         ["UPDATE dbo.GeoData SET OwnerId=N'new-owner' WHERE Id=N'g-1';"])
        self.assertEqual(steps["roughness"]["rollback"],
                         ["UPDATE dbo.GeoData SET OwnerId=N'old-owner' WHERE Id=N'g-1';"])

    def test_roughness_geodata_not_reused_when_probe_says_different(self):
        tables = {"roughness": [{"geodata": "83db0140",
                                 "index-file": "ESA2020.txt",
                                 "site": "站点A"}]}
        probe = {"checked": True, "equivalent": False, "mounted": True,
                 "reason": "对照表不一致（既有 corr-old / 本次 corr-1）"}
        blockers: list[str] = []
        with mock.patch.object(eb.roughness_io, "existing_geodata_mount",
                               return_value=probe):
            steps = eb._build_reuse_steps(
                tables, self.DB, "skip", "new-owner", "当前登录",
                {"targets": []}, {"targets": []}, "站点A", blockers=blockers)
        self.assertNotIn("roughness", steps)
        # 已有挂载但不同源：预检期停链，不让链跑到粗糙度步才撞写者冲突闸门。
        self.assertEqual(len(blockers), 1)
        self.assertIn("无法确认同源", blockers[0])
        self.assertIn("对照表不一致", blockers[0])

    def test_roughness_geodata_other_mount_blocks_skip(self):
        # 写者冲突闸门按站点判：站点挂着其它粗糙度文件，skip 也会被拒；
        # 预检期就要停链（不能等链跑到粗糙度步）。
        tables = {"roughness": [{"geodata": "83db0140", "site": "站点A"}]}
        probe = {"checked": True, "equivalent": False, "mounted": False,
                 "site_has_mount": True,
                 "reason": "站点已有 1 条其它粗糙度挂载（EnvironmentData=env-9）"}
        blockers: list[str] = []
        with mock.patch.object(eb.roughness_io, "existing_geodata_mount",
                               return_value=probe):
            steps = eb._build_reuse_steps(
                tables, self.DB, "skip", "new-owner", "当前登录",
                {"targets": []}, {"targets": []}, "站点A", blockers=blockers)
        self.assertNotIn("roughness", steps)
        self.assertEqual(len(blockers), 1)
        self.assertIn("其它粗糙度挂载", blockers[0])

    def test_roughness_geodata_first_mount_is_not_blocked(self):
        tables = {"roughness": [{"geodata": "83db0140",
                                 "index-file": "ESA2020.txt",
                                 "site": "站点A"}]}
        probe = {"checked": True, "equivalent": False, "mounted": False,
                 "reason": "站点未挂载这条粗糙度文件"}
        blockers: list[str] = []
        with mock.patch.object(eb.roughness_io, "existing_geodata_mount",
                               return_value=probe):
            steps = eb._build_reuse_steps(
                tables, self.DB, "skip", "new-owner", "当前登录",
                {"targets": []}, {"targets": []}, "站点A", blockers=blockers)
        self.assertNotIn("roughness", steps)
        self.assertEqual(blockers, [])

    def test_roughness_geodata_probe_failure_blocks_skip(self):
        tables = {"roughness": [{"geodata": "83db0140", "site": "站点A"}]}
        probe = {"checked": False, "equivalent": False,
                 "reason": "读取站点粗糙度挂载失败：timeout"}
        blockers: list[str] = []
        with mock.patch.object(eb.roughness_io, "existing_geodata_mount",
                               return_value=probe):
            steps = eb._build_reuse_steps(
                tables, self.DB, "skip", "new-owner", "当前登录",
                {"targets": []}, {"targets": []}, "站点A", blockers=blockers)
        self.assertNotIn("roughness", steps)
        self.assertEqual(len(blockers), 1)
        self.assertIn("挂载探测失败", blockers[0])

    def test_roughness_tif_reuse_still_works(self):
        tables = {"roughness": [{"tif": "C:/p/rough.tif", "title": "rough",
                                 "site": "站点A"}]}
        vault_report = {"targets": [{
            "kind": "roughness", "title": "rough", "existing_exists": True,
            "existing_skip_ok": True, "existing_file_id": "f-1",
            "existing_geodata_id": "g-1", "existing_owner_id": "old-owner",
            "existing_owner_login": "old-login"}]}
        with mock.patch.object(eb.roughness_io, "existing_file_mount",
                               return_value={"checked": True, "mounted": True,
                                             "env_id": "env-1"}), \
                mock.patch.object(eb.roughness_io,
                                  "existing_geodata_mount") as geo_probe:
            steps = eb._build_reuse_steps(
                tables, self.DB, "skip", "new-owner", "当前登录",
                {"targets": []}, vault_report, "站点A")
        self.assertIn("roughness", steps)
        geo_probe.assert_not_called()

    def test_roughness_tif_unlinked_mount_blocks_skip(self):
        tables = {"roughness": [{"tif": "C:/p/rough.tif", "title": "rough",
                                 "site": "站点A"}]}
        vault_report = {"targets": [{
            "kind": "roughness", "title": "rough", "existing_exists": True,
            "existing_skip_ok": True, "existing_file_id": "f-1",
            "existing_geodata_id": "g-1", "existing_owner_id": "old-owner",
            "existing_owner_login": "old-login"}]}
        blockers: list[str] = []
        with mock.patch.object(eb.roughness_io, "existing_file_mount",
                               return_value={"checked": True, "mounted": False,
                                             "site_has_mount": True,
                                             "reason": "既有挂载未挂到本 Case"}), \
                mock.patch.object(eb.roughness_io, "existing_geodata_mount"):
            steps = eb._build_reuse_steps(
                tables, self.DB, "skip", "new-owner", "当前登录",
                {"targets": []}, vault_report, "站点A", blockers=blockers)
        self.assertNotIn("roughness", steps)
        self.assertEqual(len(blockers), 1)
        self.assertIn("未通过本 Case", blockers[0])

    def test_roughness_tif_unmounted_registered_file_is_not_blocked(self):
        # 已登记、站点尚无任何挂载：写者 skip 登记后补挂载是合法路径，不预检拦。
        tables = {"roughness": [{"tif": "C:/p/rough.tif", "title": "rough",
                                 "site": "站点A"}]}
        vault_report = {"targets": [{
            "kind": "roughness", "title": "rough", "existing_exists": True,
            "existing_skip_ok": True, "existing_file_id": "f-1",
            "existing_geodata_id": "g-1", "existing_owner_id": "old-owner",
            "existing_owner_login": "old-login"}]}
        blockers: list[str] = []
        with mock.patch.object(eb.roughness_io, "existing_file_mount",
                               return_value={"checked": True, "mounted": False,
                                             "site_has_mount": False,
                                             "reason": ""}), \
                mock.patch.object(eb.roughness_io, "existing_geodata_mount"):
            steps = eb._build_reuse_steps(
                tables, self.DB, "skip", "new-owner", "当前登录",
                {"targets": []}, vault_report, "站点A", blockers=blockers)
        self.assertNotIn("roughness", steps)
        self.assertEqual(blockers, [])


class TestSeedMultimastClimatologyPrecheck(unittest.TestCase):
    """2026-12-01 内网综合步失败：seed 行配置多塔但 element-climatology 为空。

    写者 fail-closed 的判据（一塔一气象）提前到 validate_tables：工作簿自己声明了
    配置的测风塔清单（config.elements ∩ element.kind=mast）时才拦；清单用元素 Id、
    元素页缺塔等离线对不上的情况只告警，由写者按库内配置复核。
    """

    def _tables(self, synthesis: dict, *, config="Nomapping"):
        tables = {key: [] for key in eb.SHEET_COLUMNS}
        tables["site"] = [{"name": "样例站", "case-name": "WT", "_row": 2}]
        tables["element"] = [
            {"kind": "mast", "label": "CS2512960", "x": 1.0, "y": 2.0,
             "z": 80.0, "site": "样例站", "_row": 2},
            {"kind": "mast", "label": "CS2536", "x": 3.0, "y": 4.0,
             "z": 80.0, "site": "样例站", "_row": 3},
            {"kind": "turbine", "label": "WT1", "x": 5.0, "y": 6.0,
             "z": 90.0, "site": "样例站", "_row": 4},
        ]
        tables["config"] = [{"site": "样例站", "name": config,
                             "elements": "CS2512960,CS2536,WT1", "_row": 2}]
        row = {"site": "样例站", "name": "WT自动化测试", "seed": True,
               "configuration": config, "reference-climatology": "M1", "_row": 2}
        row.update(synthesis)
        tables["synthesis"] = [row]
        return tables

    def _gaps(self, synthesis: dict, **kwargs):
        errors, warnings = eb.validate_tables(self._tables(synthesis, **kwargs), [])
        return ([item for item in errors if "element-climatology" in item],
                [item for item in warnings
                 if "element-climatology" in item or "reference-element" in item])

    def test_empty_mapping_blocks_at_validate(self):
        errors, _ = self._gaps({})
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("逐塔指定气象", errors[0])
        self.assertIn("CS2512960、CS2536", errors[0])

    def test_covering_every_tower_without_reference_element_blocks(self):
        """写者要求未给 reference-element 时恰好省略一座（该座取参考气象）。"""
        errors, _ = self._gaps({"element-climatology": "CS2512960=A;CS2536=B"})
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("恰好省略一座", errors[0])

    def test_one_omitted_tower_is_the_reference_and_passes(self):
        errors, _ = self._gaps({"element-climatology": "CS2512960=A"})
        self.assertEqual(errors, [])

    def test_explicit_reference_element_requires_other_towers(self):
        errors, _ = self._gaps({"element-climatology": "CS2512960=A",
                                "reference-element": "CS2536"})
        self.assertEqual(errors, [])
        errors, _ = self._gaps({"element-climatology": "",
                                "reference-element": "CS2536"})
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("CS2512960", errors[0])

    def test_element_id_keys_are_only_warned(self):
        """键可能是元素 Id（工作簿只有 label）：离线判不了，不能拦。"""
        errors, warnings = self._gaps({"element-climatology": "id-1=A;id-2=B"})
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("离线无法判定", warnings[0])

    def test_clone_row_is_not_checked(self):
        errors, _ = self._gaps({"seed": None, "clone-from": "WT自动化测试",
                                "element-climatology": None})
        self.assertEqual(errors, [])

    def test_seed_and_clone_from_conflict_resolves_to_clone(self):
        """2026-12-01 内网 -m4 行的真实形态：seed=true 与 clone-from 同时填。

        旧版生成器把模板第 2 行（样例 seed 行）的 seed=TRUE / reference-climatology=M1 /
        height=80 继承进克隆行。seed-only 映射全空 ⇒ 按 clone-from 判克隆：validate
        只告警（列出行号与被忽略的值），argv 发 --clone-from、不发 seed-only 列。
        """
        tables = self._tables({"clone-from": "WT自动化测试",
                               "reference-climatology": "M1",
                               "wind-turbine-type": "WT6250D220-Sample",
                               "height": 80})
        errors, warnings = eb.validate_tables(tables, [])
        conflict = [item for item in warnings if "判为克隆" in item]
        self.assertEqual(len(conflict), 1, warnings)
        self.assertIn("synthesis 第 2 行", conflict[0])
        self.assertIn("reference-climatology='M1'", conflict[0])
        self.assertIn("height=80", conflict[0])
        # 该行不再按种子报「多塔必须逐塔指定气象」。
        self.assertEqual([item for item in errors if "element-climatology" in item], [])
        argv = eb.build_argv("synthesis", tables["synthesis"], "MUPLocalDb_x_verify",
                             False, "样例站", [], None, None)[0]
        self.assertIn("--clone-from", argv)
        self.assertNotIn("--seed", argv)
        for flag in ("--reference-climatology", "--wind-turbine-type", "--height"):
            self.assertNotIn(flag, argv)

    def test_seed_and_clone_from_conflict_with_seed_mapping_keeps_seed(self):
        """9 个 seed-only 映射列有值时，冲突判种子（用户按种子行填了映射）。"""
        tables = self._tables({"clone-from": "WT自动化测试",
                               "element-climatology": "CS2512960=A"})
        errors, warnings = eb.validate_tables(tables, [])
        conflict = [item for item in warnings if "判为种子" in item]
        self.assertEqual(len(conflict), 1, warnings)
        self.assertIn("synthesis 第 2 行", conflict[0])
        self.assertEqual([item for item in errors if "element-climatology" in item], [])
        argv = eb.build_argv("synthesis", tables["synthesis"], "MUPLocalDb_x_verify",
                             False, "样例站", [], None, None)[0]
        self.assertIn("--seed", argv)
        self.assertNotIn("--clone-from", argv)
        self.assertIn("--element-climatology", argv)

    def test_conflict_clone_aligns_configuration_to_workbook_source(self):
        """2026-12-01 内网第二处失败：克隆行继承模板 configuration=CEC（含绘图），
        克隆源（Nomapping 种子）快照覆盖不了 → 写者「元素快照未覆盖所选配置」。

        克隆源在同一工作簿时，链按源行把 configuration 与 wake-mapping-computation
        对齐（第 1–3 个综合都不带绘图）；旧工作簿无需手改。
        """
        tables = self._tables({})          # 第一条 Nomapping 种子（m=1）
        source = tables["synthesis"][0]
        source["wake-mapping-computation"] = 0
        clone = {"site": "样例站", "name": "WT自动化测试-m4", "_row": 3,
                 "seed": True, "clone-from": "WT自动化测试",
                 "configuration": "CaseElementConfiguration",
                 "reference-climatology": "M1", "height": 80,
                 "wake-mapping-computation": 1}
        tables["synthesis"] = [source, clone]
        _errors, warnings = eb.validate_tables(tables, [])
        conflict = [item for item in warnings if "判为克隆" in item]
        self.assertEqual(len(conflict), 1, warnings)
        self.assertIn("对齐（Nomapping）", conflict[0])
        argvs = eb.build_argv("synthesis", tables["synthesis"], "MUPLocalDb_x_verify",
                              False, "样例站", [], None, None)
        clone_argv = next(item for item in argvs if "WT自动化测试-m4" in item)
        self.assertNotIn("--seed", clone_argv)
        self.assertIn("--clone-from", clone_argv)
        config = clone_argv[clone_argv.index("--configuration") + 1]
        self.assertEqual(config, "Nomapping")
        wake = clone_argv[clone_argv.index("--wake-mapping-computation") + 1]
        self.assertEqual(wake, "0")

    def test_cleared_seed_clone_row_default_config_aligns_to_source(self):
        """手清 seed 后仍是默认配置的克隆行：按同工作簿源对齐（告警，不静默）。"""
        tables = self._tables({})
        source = tables["synthesis"][0]
        source["wake-mapping-computation"] = 0
        clone = {"site": "样例站", "name": "WT自动化测试-m4", "_row": 3,
                 "seed": None, "clone-from": "WT自动化测试",
                 "configuration": None, "wake-mapping-computation": 1}
        tables["synthesis"] = [source, clone]
        errors, warnings = eb.validate_tables(tables, [])
        self.assertEqual([item for item in errors if "克隆" in item], [])
        hit = [item for item in warnings if "已按同工作簿克隆源对齐" in item]
        self.assertEqual(len(hit), 1, warnings)
        argvs = eb.build_argv("synthesis", tables["synthesis"], "MUPLocalDb_x_verify",
                              False, "样例站", [], None, None)
        clone_argv = next(item for item in argvs if "WT自动化测试-m4" in item)
        self.assertEqual(clone_argv[clone_argv.index("--configuration") + 1],
                         "Nomapping")
        self.assertEqual(
            clone_argv[clone_argv.index("--wake-mapping-computation") + 1], "0")

    def test_clone_row_explicit_config_mismatch_blocks_before_chain(self):
        """显式选了克隆源覆盖不了的配置：validate 按 config 页元素清单报缺项。

        默认配置名（CaseElementConfiguration）的行由链按源对齐（见上一条）；这里用
        自定义配置名，证明「覆盖不了」在 validate 阶段就报，而不是综合步才失败。
        """
        tables = self._tables({})
        source = tables["synthesis"][0]
        tables["config"].append({"site": "样例站", "name": "WithDrawing",
                                 "elements": "CS2512960,CS2536,WT1,Mapping1",
                                 "_row": 3})
        clone = {"site": "样例站", "name": "WT自动化测试-m4", "_row": 3,
                 "seed": None, "clone-from": "WT自动化测试",
                 "configuration": "WithDrawing"}
        tables["synthesis"] = [source, clone]
        errors, _warnings = eb.validate_tables(tables, [])
        hit = [item for item in errors if "超出克隆源" in item]
        self.assertEqual(len(hit), 1, errors)
        self.assertIn("缺 1 个元素", hit[0])
        self.assertIn("Mapping1", hit[0])


if __name__ == "__main__":
    unittest.main()
