# -*- coding: utf-8 -*-
"""Excel 全链对主库（生产库 MUPLocalDb）执行的显式授权契约。

缺省不变：主库连 dry-run 都拒，任何接口进程都不起。显式 --danger-write-prod 后：
  · run_chain / main / --rollback-manifest 放行；
  · 同一授权透传给每一步写者（argv 带 --danger-write-prod）；
  · 链失败时自动回滚同样放行；
  · 主库的 --vault-root 不得指向本次产物目录下的副本 vault。
全程 mock：接口调用走注入 runner、探针走注入 query_rows、回滚 SQL 走注入 sql_runner。
"""
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402
import mup_paths  # noqa: E402

HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}
PROD = "MUPLocalDb"
SAMPLE_PROJECT = ["PROJ_P3", "private", 39.9042, 116.4074, False]
SAMPLE_SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]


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


def _runner(calls, fail_script=""):
    def _run(script, command, work_dir):
        calls.append((script, list(command), Path(work_dir)))
        if fail_script and fail_script in script:
            return {"exit_code": 3, "ok": False, "message": "接口内部失败（桩）",
                    "code": "verify", "issues": [], "data": {}}
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "rollback.sql").write_text(
            "SET NOCOUNT ON; BEGIN TRANSACTION;\nDELETE x;\nCOMMIT;\n", encoding="utf-8")
        return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                "code": "ok", "issues": [], "data": {}}
    return _run


def _cfd_only_book():
    row = dict(zip(HEADERS["cfd"], ["DEMO"] + [None] * (len(HEADERS["cfd"]) - 1)))
    row["directions"] = "10"
    return _write_book({"cfd": [list(row.values())]})


class ProdChainGuardTests(unittest.TestCase):

    def test_prod_default_refused_before_any_interface(self):
        calls = []
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        for apply in (False, True):
            report = eb.run_chain(
                path, PROD, apply=apply, out_dir=Path(tempfile.mkdtemp()),
                query_rows=_fake_rows(1), runner=_runner(calls))
            self.assertFalse(report["ok"])
            self.assertEqual(report["failure_stage"], "input")
            self.assertIn("生产库", report["stopped"])
            self.assertIn("--danger-write-prod", report["stopped"])
        self.assertEqual(calls, [], "默认拒绝却调用了接口")

    def test_prod_dry_run_with_flag_propagates_to_every_writer(self):
        calls = []
        report = eb.run_chain(
            _cfd_only_book(), PROD, apply=False, allow_prod=True,
            out_dir=Path(tempfile.mkdtemp()),
            query_rows=_fake_rows(2), runner=_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        self.assertTrue(calls)
        for script, argv, _ in calls:
            self.assertIn("--danger-write-prod", argv, script)
            self.assertNotIn("--apply", argv, script)

    def test_replica_argv_stays_byte_identical(self):
        """allow_prod=True 但不指向生产库时，argv 不得多出 danger 开关。"""
        calls = []
        report = eb.run_chain(
            _cfd_only_book(), "MUPLocalDb_x_verify", apply=False, allow_prod=True,
            out_dir=Path(tempfile.mkdtemp()),
            query_rows=_fake_rows(2), runner=_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        self.assertTrue(calls)
        for _, argv, _ in calls:
            self.assertNotIn("--danger-write-prod", argv)

    def test_prod_failure_auto_rolls_back_under_same_authorization(self):
        """主库链失败：显式授权也覆盖自动回滚，否则半成品会留在主库。"""
        calls = []
        sql_seen = []

        def _sql_runner(db, sql):
            sql_seen.append((db, sql))
            return {"ok": True, "exit_code": 0, "message": ""}

        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        report = eb.run_chain(
            path, PROD, apply=True, allow_prod=True,
            out_dir=Path(tempfile.mkdtemp()),
            query_rows=_fake_rows(1), runner=_runner(calls, fail_script="mup_site_import"),
            sql_runner=_sql_runner)
        self.assertFalse(report["ok"])
        summary = report.get("rollback_summary") or {}
        self.assertTrue(summary.get("ok"), summary)
        self.assertTrue(summary.get("segments"), summary)
        self.assertEqual([db for db, _ in sql_seen], [PROD])

    def test_prod_apply_rejects_copy_vault_inside_out_dir(self):
        calls = []
        out_dir = Path(tempfile.mkdtemp())
        report = eb.run_chain(
            _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]}),
            PROD, apply=True, allow_prod=True, out_dir=out_dir,
            vault_root=str(out_dir / "vault"),
            query_rows=_fake_rows(1), runner=_runner(calls))
        self.assertFalse(report["ok"])
        self.assertEqual(report["failure_stage"], "input")
        self.assertIn("副本 vault", report["stopped"])
        self.assertEqual(calls, [], "vault 配错却调用了接口")

    def test_prod_apply_accepts_external_vault(self):
        calls = []
        out_dir = Path(tempfile.mkdtemp())
        vault = tempfile.mkdtemp()
        with patch.dict(os.environ, {mup_paths.PROD_VAULT_ENV: ""}):
            report = eb.run_chain(
                _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]}),
                PROD, apply=True, allow_prod=True, out_dir=out_dir,
                vault_root=vault, query_rows=_fake_rows(1), runner=_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        self.assertTrue(calls)
        self.assertTrue(all("--danger-write-prod" in argv for _, argv, _ in calls))
        self.assertTrue(all("--apply" in argv for _, argv, _ in calls))

    def test_prod_explicit_vault_root_mismatch_refused(self):
        out_dir = Path(tempfile.mkdtemp())
        with patch.dict(
                os.environ, {mup_paths.PROD_VAULT_ENV: r"D:\MUPSQLFTP"}):
            report = eb.run_chain(
                _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]}),
                PROD, apply=True, allow_prod=True, out_dir=out_dir,
                vault_root=tempfile.mkdtemp(), query_rows=_fake_rows(1),
                runner=_runner([]))
        self.assertFalse(report["ok"])
        self.assertIn("MUP_PROD_VAULT_ROOT", report["stopped"])

    def test_prod_vault_guard_without_out_dir_skips_copy_vault_check(self):
        """登记面板没有产物目录：out_dir=None 时仍做 MUP_PROD_VAULT_ROOT 比对。"""
        vault = tempfile.mkdtemp()
        with patch.dict(os.environ, {mup_paths.PROD_VAULT_ENV: ""}):
            self.assertIsNone(eb._prod_vault_guard(PROD, vault, None))
        with patch.dict(os.environ, {mup_paths.PROD_VAULT_ENV: r"D:\MUPSQLFTP"}):
            message = eb._prod_vault_guard(PROD, vault, None)
        self.assertIn("MUP_PROD_VAULT_ROOT", message)

    def test_main_requires_the_explicit_flag(self):
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        out = StringIO()
        with redirect_stdout(out):
            code = eb.main(["--excel", str(path), "--db", PROD])
        self.assertEqual(code, eb.EXIT_INPUT)
        self.assertIn("--danger-write-prod", out.getvalue())

        # 带开关后守卫放行；接下来的失败是 Excel 不存在，而不是生产库拒绝。
        out = StringIO()
        with redirect_stdout(out):
            code = eb.main(["--excel", str(Path(tempfile.mkdtemp()) / "missing.xlsx"),
                            "--db", PROD, "--danger-write-prod"])
        self.assertEqual(code, eb.EXIT_INPUT)
        self.assertIn("Excel 不存在", out.getvalue())


class ProdRollbackGuardTests(unittest.TestCase):

    def _manifest(self):
        out = Path(tempfile.mkdtemp())
        work = out / "apply" / "project-1"
        work.mkdir(parents=True, exist_ok=True)
        sql_path = work / "rollback.sql"
        sql_path.write_text("DELETE FROM dbo.Projects; -- PROJ", encoding="utf-8")
        report = {"ok": False, "mode": "apply", "db": PROD, "excel": "x.xlsx",
                  "errors": [], "warnings": [], "steps": [], "stopped": "失败",
                  "rollback_plan": [{"order": 1, "sheet": "project",
                                     "section": "project", "mode": "apply",
                                     "db": PROD, "sql_path": str(sql_path),
                                     "exists": True, "interface_ok": True,
                                     "auto_rollback": None}],
                  "rollback_gaps": []}
        path = out / "excel_build_manifest.json"
        path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        return path

    def test_run_rollback_prod_default_refused(self):
        seen = []
        result = eb.run_rollback(
            self._manifest(),
            sql_runner=lambda db, sql: seen.append(sql) or
            {"ok": True, "exit_code": 0, "message": ""})
        self.assertFalse(result["ok"])
        self.assertIn("生产库", result["errors"][0])
        self.assertEqual(seen, [])

    def test_run_rollback_prod_allowed_with_flag(self):
        seen = []
        result = eb.run_rollback(
            self._manifest(), allow_prod=True,
            sql_runner=lambda db, sql: seen.append((db, sql)) or
            {"ok": True, "exit_code": 0, "message": ""})
        self.assertTrue(result["ok"], result)
        self.assertEqual([db for db, _ in seen], [PROD])

    def test_cli_rollback_prod_allowed_with_flag(self):
        seen = []
        original = eb.default_sql_runner
        eb.default_sql_runner = (
            lambda db, sql: seen.append(sql) or
            {"ok": True, "exit_code": 0, "message": ""})
        try:
            code = eb.main(["--rollback-manifest", str(self._manifest()),
                            "--db", PROD, "--apply", "--danger-write-prod"])
        finally:
            eb.default_sql_runner = original
        self.assertEqual(code, eb.EXIT_OK)
        self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
