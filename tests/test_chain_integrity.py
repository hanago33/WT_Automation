# encoding: utf-8
"""链路可信度：限功率开关三道门 + E2E 样例表头对齐（不连库、不跑 MUP）。"""
from __future__ import annotations

import io
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import openpyxl

import mup_excel_build as eb
import mup_section_readiness as sr

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "samples" / "e2e_fullchain_sample.xlsx"
E2E_SOURCE = ROOT / "tools" / "verify_fullchain_e2e.py"
HEADERS = {sheet: list(columns) for sheet, columns in eb.SHEET_COLUMNS.items()}


def _row(sheet: str, **values) -> list:
    row = [None] * len(HEADERS[sheet])
    for key, value in values.items():
        row[HEADERS[sheet].index(key.replace("_", "-"))] = value
    return row


def _book(sheets: dict) -> Path:
    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, rows in sheets.items():
        ws = book.create_sheet(title=sheet)
        ws.append(HEADERS[sheet])
        for row in rows:
            ws.append(row)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    book.close()
    return Path(handle.name)


def _validate_result(sheets: dict, assume_curtailment_enabled: bool = False):
    path = _book(sheets)
    tables, _, base_dirs = eb.parse_workbook(path)
    return eb.validate_tables(
        tables, base_dirs, query_rows=None, db=None,
        assume_curtailment_enabled=assume_curtailment_enabled)


def _validate(sheets: dict, assume_curtailment_enabled: bool = False) -> list[str]:
    errors, _ = _validate_result(sheets, assume_curtailment_enabled)
    return errors


class TestSampleWorkbookHeaders(unittest.TestCase):
    def test_existing_sheets_match_current_schema(self):
        """样例每张实际 sheet 的表头是 schema 子集，且 required 列全部在场。"""
        book = openpyxl.load_workbook(SAMPLE, read_only=True, data_only=True)
        try:
            sheets = {}
            for name in book.sheetnames:
                key = eb._norm_header(name)
                self.assertIn(key, eb.SHEET_COLUMNS, name)
                headers = [eb._norm_header(cell) for cell in
                           next(book[name].iter_rows(values_only=True))]
                sheets[key] = headers
        finally:
            book.close()

        self.assertIn("roughness", sheets)
        self.assertNotIn("export-result", sheets,
                         "全链样例新建站点没有 .wrp，不伪造 export-result 行")
        for sheet, headers in sheets.items():
            known = HEADERS[sheet]
            unknown = [column for column in headers if column and column not in known]
            self.assertEqual(unknown, [], "{} 有 schema 外列".format(sheet))
            missing = [column for column, spec in eb.SHEET_COLUMNS[sheet].items()
                       if spec["required"] and column not in headers]
            self.assertEqual(missing, [], "{} 缺必填列".format(sheet))
            # 新增列不得静默丢失：样例显式带齐当前 schema 的全部表头。
            # 例外：synthesis 的每塔映射列（2026-11-13 接线）只在 --seed 路径被写者
            # 消费，样例的 synthesis 行走克隆通道用不到，样例 xlsx 不带它们；
            # 显式豁免而不是悄悄放宽成「子集即过」。W14 的 wt-type-version 也属
            # seed-only，但样例表头已按新 schema 补齐（值留空），不豁免。
            exempt = (set() if sheet != "synthesis"
                      else set(eb.SEED_ONLY_MAPPING_COLUMNS) - {"wt-type-version"})
            self.assertEqual(set(known) - set(headers) - exempt, set(),
                             "{} 表头落后于 schema".format(sheet))

    def test_sample_synthesis_lacks_seed_only_columns(self):
        """样例 xlsx 保留原形状：每塔 seed-only 映射列（含 mapping-types）都不在表头，
        靠 `SEED_ONLY_MAPPING_COLUMNS` 豁免对齐而不是静默放宽成子集。

        W14 的 wt-type-version 例外：它已进样例表头（值留空），见下一测试。"""
        self.assertIn("mapping-types", eb.SEED_ONLY_MAPPING_COLUMNS)
        book = openpyxl.load_workbook(SAMPLE, read_only=True, data_only=True)
        try:
            headers = [eb._norm_header(cell) for cell in
                       next(book["synthesis"].iter_rows(values_only=True))]
        finally:
            book.close()
        for column in set(eb.SEED_ONLY_MAPPING_COLUMNS) - {"wt-type-version"}:
            self.assertNotIn(column, headers, column)

    def test_sample_synthesis_carries_wt_type_version_empty(self):
        """W14：wt-type-version 进样例表头、值留空 → argv 不发 flag（payload 不变）。"""
        book = openpyxl.load_workbook(SAMPLE, read_only=True, data_only=True)
        try:
            headers = [eb._norm_header(cell) for cell in
                       next(book["synthesis"].iter_rows(values_only=True))]
        finally:
            book.close()
        self.assertIn("wt-type-version", headers)
        tables, warnings, base_dirs = eb.parse_workbook(SAMPLE)
        self.assertEqual(warnings, [])
        row = tables["synthesis"][0]
        self.assertIsNone(row["wt-type-version"])
        argv = eb.build_argv("synthesis", [row], "MUPLocalDb_x_verify", False, "E2E站",
                             base_dirs, None, None)[0]
        self.assertNotIn("--wt-type-version", argv)

    def test_sample_synthesis_carries_new_wiring_columns_empty(self):
        """P1-5/P1-4 的 4 列已进样例表头且值留空 → argv 不含对应 flag（payload 不变）。"""
        book = openpyxl.load_workbook(SAMPLE, read_only=True, data_only=True)
        try:
            headers = [eb._norm_header(cell) for cell in
                       next(book["synthesis"].iter_rows(values_only=True))]
        finally:
            book.close()
        new_columns = ("extreme-wind-ignore-dirs", "weighting-zone-name",
                       "weighting-zone-weights", "weighting-zone-elements")
        for column in new_columns:
            self.assertIn(column, headers)
        tables, warnings, base_dirs = eb.parse_workbook(SAMPLE)
        self.assertEqual(warnings, [])
        row = tables["synthesis"][0]
        for column in new_columns:
            self.assertIsNone(row[column])
        argv = eb.build_argv("synthesis", [row], "MUPLocalDb_x_verify", False, "E2E站",
                             base_dirs, None, None)[0]
        for column in new_columns:
            self.assertNotIn("--" + column, argv)

    def test_sample_synthesis_carries_allow_no_cfd_result_empty(self):
        """2026-11-16：结果文件门禁逃生口已进样例表头，值留空 → 不发 flag。

        2026-11-19：等待列（wait-cfd-*）按 schema 顺序追加在它之后，原「末列」
        断言改为「仍在表头中」；值留空与不发 flag 的语义不变。
        """
        book = openpyxl.load_workbook(SAMPLE, read_only=True, data_only=True)
        try:
            headers = [eb._norm_header(cell) for cell in
                       next(book["synthesis"].iter_rows(values_only=True))]
        finally:
            book.close()
        self.assertIn("allow-no-cfd-result", headers)
        tables, warnings, base_dirs = eb.parse_workbook(SAMPLE)
        self.assertEqual(warnings, [])
        row = tables["synthesis"][0]
        self.assertIsNone(row["allow-no-cfd-result"])
        argv = eb.build_argv("synthesis", [row], "MUPLocalDb_x_verify", False, "E2E站",
                             base_dirs, None, None)[0]
        self.assertNotIn("--allow-no-cfd-result", argv)

    def test_roughness_and_curtailment_switch_are_real_rows(self):
        tables, warnings, base_dirs = eb.parse_workbook(SAMPLE)
        self.assertEqual(warnings, [])
        errors, _ = eb.validate_tables(tables, base_dirs, query_rows=None, db=None)
        self.assertEqual(errors, [], errors)
        self.assertEqual(len(tables["roughness"]), 1)
        self.assertEqual(tables["roughness"][0]["source"], "ESA10m_2020")
        self.assertIs(tables["synthesis"][0]["compute-curtailment"], True)
        self.assertEqual(tables["curtailment"][0]["analysis"],
                         tables["synthesis"][0]["name"])
        rough_argv = eb.build_argv("roughness", tables["roughness"],
                                   "MUPLocalDb_x_verify", False, "E2E站",
                                   base_dirs, None, None, None)
        self.assertIn("--source", rough_argv[0])
        self.assertIn("ESA10m_2020", rough_argv[0])
        self.assertNotIn("H:\\", str(rough_argv))

    def test_fullchain_e2e_describes_export_result_as_separate_sample(self):
        source = E2E_SOURCE.read_text(encoding="utf-8")
        self.assertIn("已有真实 .wrp", source)
        self.assertIn("export-result", source)


class TestCurtailmentStaticHardGate(unittest.TestCase):
    RULES = [_row("curtailment", analysis="E2E_SYNTHESIS", name="Rule_A")]

    def _sheets(self, value=None, name="E2E_SYNTHESIS"):
        synthesis = _row("synthesis", name=name, compute_curtailment=value,
                         seed=True, reference_climatology="M1")
        return {"site": [_row("site", name="E2E站")],
                "synthesis": [synthesis], "curtailment": self.RULES}

    def test_switch_off_and_blank_are_rejected_with_current_value(self):
        for value in (False, 0, "FALSE", "no", None):
            with self.subTest(value=value):
                errors = _validate(self._sheets(value))
                hits = [error for error in errors if "compute-curtailment" in error]
                self.assertEqual(len(hits), 1, errors)
                self.assertIn("E2E_SYNTHESIS", hits[0])
                self.assertIn("当前值", hits[0])
                if value is False:
                    self.assertIn("false", hits[0])

    def test_explicit_true_forms_pass(self):
        for value in (True, 1, "TRUE", "yes", "Y", "是"):
            with self.subTest(value=value):
                self.assertEqual(_validate(self._sheets(value)), [])

    def test_missing_synthesis_row_is_rejected(self):
        errors = _validate({"site": [_row("site", name="E2E站")],
                            "curtailment": self.RULES})
        hits = [error for error in errors if "缺 synthesis 对应行" in error]
        self.assertEqual(len(hits), 1, errors)
        self.assertIn("E2E_SYNTHESIS", hits[0])
        self.assertIn("--assume-curtailment-enabled", hits[0],
                      "报错必须给出可执行的出路，而不是让用户补一行会 CONFLICT 的综合")

    def test_assume_existing_analysis_allows_missing_synthesis_row(self):
        """显式 opt-in：指向库内既有综合、工作簿不带 synthesis 行 → 告警放行。"""
        errors, warnings = _validate_result(
            {"site": [_row("site", name="E2E站")], "curtailment": self.RULES},
            assume_curtailment_enabled=True)
        self.assertEqual(errors, [])
        hits = [warning for warning in warnings if "既有综合" in warning]
        self.assertEqual(len(hits), 1, warnings)
        self.assertIn("E2E_SYNTHESIS", hits[0])
        self.assertIn("写后探针", hits[0])

    def test_assume_flag_does_not_override_explicit_false_or_duplicate(self):
        """opt-in 只补「缺行」，不覆盖工作簿里的显式 false / 重复行。"""
        false_errors = _validate(self._sheets(False), assume_curtailment_enabled=True)
        self.assertEqual(len([e for e in false_errors
                              if "compute-curtailment" in e]), 1, false_errors)

        # 两行同值会撞行内重复校验；直接调门确认「不唯一」分支不被 opt-in 吞掉。
        errors, _ = eb.curtailment_switch_gaps(
            {"synthesis": [{"name": "E2E_SYNTHESIS", "compute-curtailment": True},
                           {"name": "E2E_SYNTHESIS", "compute-curtailment": True}],
             "curtailment": [{"analysis": "E2E_SYNTHESIS"}]},
            assume_existing_analysis=True)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("不唯一", errors[0])

    def test_every_analysis_is_reported(self):
        rules = [_row("curtailment", analysis="A", name="R_A"),
                 _row("curtailment", analysis="B", name="R_B")]
        synthesis = [_row("synthesis", name="A", compute_curtailment=True,
                          seed=True, reference_climatology="M1")]
        errors = _validate({"site": [_row("site", name="E2E站")],
                            "synthesis": synthesis, "curtailment": rules})
        hits = [error for error in errors if "缺 synthesis 对应行" in error]
        self.assertEqual(len(hits), 1, errors)
        self.assertIn("「B」", hits[0])
        self.assertNotIn("「A」", hits[0])

        synthesis.append(_row("synthesis", name="B", compute_curtailment=0,
                              seed=True, reference_climatology="M1"))
        errors = _validate({"site": [_row("site", name="E2E站")],
                            "synthesis": synthesis, "curtailment": rules})
        self.assertEqual(len([e for e in errors if "compute-curtailment" in e]), 1,
                         errors)
        errors, warnings = eb.curtailment_switch_gaps({
            "synthesis": [{"name": "A", "compute-curtailment": False, "_row": 2},
                          {"name": "B", "compute-curtailment": False, "_row": 3}],
            "curtailment": [{"analysis": "A", "_row": 2},
                            {"analysis": "B", "_row": 3}],
        })
        self.assertEqual(len(errors), 2, errors)
        self.assertEqual(warnings, [])

    def test_main_returns_exit_input_before_any_interface(self):
        calls = []
        path = _book(self._sheets(False))
        original = eb.run_chain

        def _runner(*args, **kwargs):
            calls.append(args)
            return original(*args, **kwargs)

        with mock.patch.object(eb, "run_chain", side_effect=_runner), \
             mock.patch("sys.stdout", new_callable=io.StringIO):
            rc = eb.main(["--excel", str(path), "--db", "MUPLocalDb_x_verify",
                          "--out-dir", str(Path(tempfile.mkdtemp()))])
        self.assertEqual(rc, eb.EXIT_INPUT)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], path)

    def test_main_forwards_assume_flag_to_run_chain(self):
        seen = {}
        path = _book({"site": [_row("site", name="E2E站")],
                      "curtailment": self.RULES})

        def _runner(*args, **kwargs):
            seen.update(kwargs)
            return {"ok": True, "mode": "dry-run", "db": args[1],
                    "excel": str(args[0]), "errors": [], "warnings": [],
                    "steps": [], "stopped": None, "rollback_plan": [],
                    "rollback_gaps": []}

        with mock.patch.object(eb, "run_chain", side_effect=_runner), \
             mock.patch("sys.stdout", new_callable=io.StringIO):
            rc = eb.main(["--excel", str(path), "--db", "MUPLocalDb_x_verify",
                          "--out-dir", str(Path(tempfile.mkdtemp())),
                          "--assume-curtailment-enabled"])
        self.assertEqual(rc, eb.EXIT_OK)
        self.assertIs(seen.get("assume_curtailment_enabled"), True)


class TestCurtailmentReadinessProbe(unittest.TestCase):
    def _probe(self, count):
        seen = []

        def rows(_db, sql):
            seen.append(sql)
            return [[str(count)]]

        result = sr.run_probe(rows, "MUPLocalDb_x_verify",
                              "curtailment_constraint_rows", None,
                              params={"analysis": "E2E_SYNTHESIS"})[0]
        return result, seen[0]

    def test_switch_off_is_missing_with_explicit_reason(self):
        result, sql = self._probe(2)
        self.assertEqual(result["status"], sr.STATUS_MISSING)
        self.assertIn("规则已写但未启用计算", result["boundary"])
        self.assertIn("Global_ComputeCurtailment", result["boundary"])
        self.assertIn("Global_ComputeCurtailment=1", sql)
        self.assertIn("ISNULL(MAX(state), 0)", sql,
                      "UNION 指示位必须用 MAX，不能用 COUNT 压成统一行数")
        self.assertNotRegex(sql.upper(), r"\b(INSERT|UPDATE|DELETE|DROP)\b")

    def test_switch_on_is_ready_and_no_rules_keeps_existing_status(self):
        ready, _ = self._probe(1)
        self.assertEqual(ready["status"], sr.STATUS_READY)
        no_rules, _ = self._probe(0)
        self.assertEqual(no_rules["status"], sr.STATUS_MISSING)
        self.assertNotIn("规则已写但未启用计算", no_rules["boundary"])


class TestE2EAssertions(unittest.TestCase):
    def test_source_has_switch_and_excel_rule_count_assertions(self):
        source = E2E_SOURCE.read_text(encoding="utf-8")
        self.assertIn("Global_ComputeCurtailment=1", source)
        self.assertIn("SELECT Global_ComputeCurtailment FROM dbo.WRAAnalysisParameters",
                      source)
        self.assertIn("规则行数与 Excel curtailment 行数一致", source)
        self.assertIn("excel_rule_rows", source)
        self.assertIn("len(curt_rows) == excel_rule_rows", source)
        self.assertIn("4.10 CurtailmentConstraints 限功率规则匹配", source)


if __name__ == "__main__":
    unittest.main()
