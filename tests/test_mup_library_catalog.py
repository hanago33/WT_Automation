# -*- coding: utf-8 -*-
"""mup_library_catalog 单元测试：目录扫描、曲线 NRBF 解码、引用检查与写前安全护栏。"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import mup_dataset as mds
import mup_environment_library as mel
import mup_library_catalog as mlc
import mup_sql
import mup_turbine_library as mtl
import mup_weather_import as mw
import wt_library_cache as wlc


def _rows_to_pipe(rows: list[list[str]]) -> str:
    return "\n".join("|".join(r) for r in rows)


class TestMupLibraryCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="wt_cat_test_")
        self.addCleanup(self.tmp.cleanup)

    def test_weather_catalog_and_detail(self) -> None:
        seen_sqls: list[str] = []
        batch_calls: list[list[str]] = []

        def fake_run_sql_many(db, statements, timeout=120, var_width=None):
            batch_calls.append(list(statements))
            outs = []
            for sql in statements:
                if "FROM dbo.Climatologies c LEFT JOIN dbo.Identities" in sql:
                    outs.append(_rows_to_pipe([
                        ["c1", "Mast_A", "MTDClimatologyMast", "测风塔A", "31.2", "121.4", "150.0",
                         "2024-01-01 00:00:00", "2024-12-31 00:00:00", "2025-01-01 10:00:00", "u1", "2", "1", "20251080"],
                        ["c0", "Builtin_W", "MTDClimatologyMast", "", "0", "0", "", "", "", "", "", "0", "0", ""],
                    ]))
                elif "FROM dbo.ClimatologyHeights h LEFT JOIN freq_h" in sql:
                    outs.append(_rows_to_pipe([
                        ["c1", "100.0", "1", "1", "1", "1"],
                        ["c1", "125.0", "1", "1", "0", "0"],
                        ["c0", "80.0", "1", "1", "0", "0"],
                    ]))
                elif "WITH refs AS (" in sql and "WRAAnalysisClimatologyConfiguration" in sql:
                    outs.append(_rows_to_pipe([["hard", "c1", "2"], ["soft", "c1", "1"]]))
                else:
                    outs.append("")
            return True, outs, ""

        def fake_query(db, sql, timeout=120, var_width=None):
            seen_sqls.append(sql)
            if "JOIN dbo.Climatologies c ON c.Id = h.Climatology_Id" in sql:
                if "N'c_empty'" in sql:
                    return []
                return [["h1", "100.0", "MTDClimatologyHeight", "1", "1", "1", "1", "1", "0", "Mast_A"]]
            if "SELECT TOP 1" in sql and "FROM dbo.Climatologies" in sql:
                return [["Mast_Empty"]]
            if "LEFT JOIN dbo.WRAAnalysis_ClimatologyConfiguration" in sql:
                return [["wra1", "综合1", "SiteA"]]
            if "ReferenceClimatology_Id" in sql:
                return []
            if "FROM dbo.Elements e LEFT JOIN dbo.Sites" in sql:
                return [["e1", "Mast_A", "SiteA"]]
            return []

        with patch("mup_sql.run_sql_many", side_effect=fake_run_sql_many), \
             patch("mup_weather_import._query_rows", side_effect=fake_query):
            items = mlc.list_weather_catalog("MUPLocalDb_verify")
            # 正常路径：1 次 run_sql_many 批量（3 条语句），不走逐条 _query_rows
            self.assertEqual(len(batch_calls), 1)
            self.assertEqual(len(batch_calls[0]), 3)
            self.assertEqual(len(seen_sqls), 0)
            self.assertEqual(len(items), 2)
            c1 = items[0]
            self.assertEqual(c1.name, "Mast_A")
            self.assertEqual(c1.heights, [100.0, 125.0])
            self.assertTrue(c1.is_complete)
            self.assertEqual(c1.ref_count, 2)
            self.assertEqual(c1.soft_ref_count, 1)
            self.assertEqual(c1.owner_login, "20251080")
            self.assertTrue(items[1].is_builtin)

            # get_weather_detail 有高度行时：1 次集合化 CTE + JOIN Climatologies 拿名称，不再额外查 TOP 1 Name
            detail = mlc.get_weather_detail("MUPLocalDb_verify", "c1")
            self.assertEqual(detail["name"], "Mast_A")
            self.assertEqual(len(detail["heights"]), 1)
            self.assertEqual(len(detail["references"]), 2)
            self.assertTrue(detail["references"][0].hard)
            self.assertFalse(detail["references"][1].hard)
            self.assertFalse(any("SELECT TOP 1" in s and "FROM dbo.Climatologies" in s for s in seen_sqls))
            detail_sql = seen_sqls[0]
            self.assertIn("WITH stab_h AS", detail_sql)
            self.assertIn("GROUP BY", detail_sql)
            self.assertIn("JOIN dbo.Climatologies c ON c.Id = h.Climatology_Id", detail_sql)

            # 无高度行时才补一条名称查询
            seen_sqls.clear()
            detail_empty = mlc.get_weather_detail("MUPLocalDb_verify", "c_empty")
            self.assertEqual(detail_empty["heights"], [])
            self.assertEqual(detail_empty["name"], "Mast_Empty")
            self.assertTrue(any("SELECT TOP 1" in s and "FROM dbo.Climatologies" in s for s in seen_sqls))

    def test_geodata_catalog_and_statistics(self) -> None:
        fp_json = '{"type":"Polygon","coordinates":[[[110.0,30.0],[111.0,30.0],[111.0,31.0],[110.0,31.0],[110.0,30.0]]]}'
        seen_sqls: list[str] = []
        batch_calls: list[list[str]] = []

        def fake_run_sql_many(db, statements, timeout=120, var_width=None):
            batch_calls.append(list(statements))
            outs = []
            for sql in statements:
                if "FROM dbo.GeoData g LEFT JOIN dbo.Files f" in sql:
                    outs.append(_rows_to_pipe([
                        ["g1", "DEM_1", "1", "a.tif", "0", "4527", "MTDGeoDataFile", "f1", "",
                         "DATAFILES\\OROGRAPHY\\a.tif", "a.tif", "MUPFile", "", "",
                         str(2048 * 1024), fp_json, "u1", "2", "2026-01-01 00:00:00", "地形A", "20251080"],
                        ["g2", "Rough_Builtin", "2", "", "0", "4326", "MTDGeoDataOGC", "", "s1",
                         "", "", "", "GlobCover", "GlobCover",
                         "0", "", "", "0", "", "全球粗糙度", ""],
                    ]))
                elif "WITH refs AS (" in sql and "TopographyStream_Id" in sql:
                    outs.append(_rows_to_pipe([["stream", "s1", "1"]]))
                else:
                    outs.append("")
            return True, outs, ""

        def fake_query(db, sql, timeout=120, var_width=None):
            seen_sqls.append(sql)
            if "FROM dbo.Files f" in sql:
                return [["4"]]
            return []

        with patch("mup_environment_library.scan_db", side_effect=AssertionError("不应按 nature 循环调 scan_db")), \
             patch("mup_sql.run_sql_many", side_effect=fake_run_sql_many), \
             patch("mup_weather_import._query_rows", side_effect=fake_query):
            geo = mlc.list_geodata_catalog("MUPLocalDb_verify")
            # 正常路径：1 次 run_sql_many 批量（GeoData 主查询 + 引用 CTE）
            self.assertEqual(len(batch_calls), 1)
            self.assertEqual(len(batch_calls[0]), 2)
            self.assertEqual(len(seen_sqls), 0)
            self.assertEqual(len(geo), 2)
            self.assertEqual(geo[0].ref_count, 0)
            self.assertEqual(geo[0].owner_login, "20251080")
            self.assertEqual(geo[0].description, "地形A")
            self.assertEqual(geo[1].ref_count, 1)
            self.assertTrue(geo[1].is_builtin)

            stats = mlc.compute_catalog_statistics(
                "MUPLocalDb_verify", weather=[], geodata=geo, turbines=[],
            )
            self.assertEqual(stats.terrain_count, 1)
            self.assertEqual(stats.roughness_count, 1)
            self.assertEqual(stats.geo_with_footprint_count, 1)
            self.assertEqual(stats.geo_unreferenced_count, 1)
            self.assertEqual(stats.orphan_file_count, 4)

    def test_turbine_curve_nrbf_decode_roundtrip(self) -> None:
        # 构造真实 NRBF 二进制（功率单位库内 MW，Ct 无量纲），验证解码与 MW->kW 换算
        p_blob = mds.serialize_dataset(
            mds.DatasetSpec(
                "curvevalues",
                (mds.ColumnSpec("bin", "single"), mds.ColumnSpec("value", "single")),
                ((3.0, 0.1), (10.0, 6.25)),
            )
        )
        c_blob = mds.serialize_dataset(
            mds.DatasetSpec(
                "curvevalues",
                (mds.ColumnSpec("bin", "single"), mds.ColumnSpec("value", "single")),
                ((3.0, 0.82), (10.0, 0.41)),
            )
        )
        p_hex = p_blob.hex().upper()
        c_hex = c_blob.hex().upper()

        def fake_query(db, sql, timeout=120, var_width=None):
            import re
            if "SELECT ISNULL(PowerCurves_Id" in sql:
                return [["pc1", "tc1"]]
            if "CASE WHEN PersistedValues IS NULL" in sql:
                return [
                    ["cv1", "pc1", "V1", "1.225000", "0.100000", "MUPWindTurbineTypeAirDensityCurve", str(len(p_blob))],
                    ["cv2", "tc1", "V1", "1.225000", "0.100000", "MUPWindTurbineTypeAirDensityCurve", str(len(c_blob))],
                ]
            if "SUBSTRING(PersistedValues" in sql:
                m = re.search(r"SUBSTRING\(PersistedValues,\s*(\d+),\s*(\d+)\)", sql)
                off = int(m.group(1)) - 1
                ln = int(m.group(2))
                return [
                    ["cv1", p_blob[off:off + ln].hex().upper()],
                    ["cv2", c_blob[off:off + ln].hex().upper()],
                ]
            if "ISNULL(MAX(DATALENGTH(PersistedValues))" in sql:
                return [[str(max(len(p_blob), len(c_blob)))]]
            if "ISNULL(CONVERT(varchar(max), PersistedValues, 2)" in sql:
                return [["cv1", p_hex], ["cv2", c_hex]]
            return []

        with patch("mup_weather_import._query_rows", side_effect=fake_query):
            series = mlc.get_turbine_curve_series("MUPLocalDb_verify", "wt1")
            self.assertEqual(len(series), 2)
            p_item = next(s for s in series if s["mode"] == "power")
            t_item = next(s for s in series if s["mode"] == "thrust")
            self.assertAlmostEqual(p_item["points"][0][1], 100.0, places=2)  # 0.1 MW -> 100 kW
            self.assertAlmostEqual(p_item["points"][1][1], 6250.0, places=2)
            self.assertAlmostEqual(t_item["points"][1][1], 0.41, places=3)

    def test_rename_metadata_guards_and_rollback(self) -> None:
        out_dir = Path(self.tmp.name) / "audit"

        # 1. 内置 AccessLevel=0 禁止修改
        with patch("mup_weather_import._query_rows", return_value=[["c0", "0", "Builtin"]]):
            r_ro = mlc.rename_or_update_metadata(
                "MUPLocalDb_verify", "weather", "c0", {"name": "NewName"}, out_dir=out_dir,
            )
            self.assertFalse(r_ro.ok)
            self.assertEqual(r_ro.code, "READONLY")

        # 2. 主库 MUPLocalDb apply=True allow_prod=False 拒绝
        r_prod = mlc.rename_or_update_metadata(
            "MUPLocalDb", "weather", "c1", {"name": "X"}, apply=True, allow_prod=False, out_dir=out_dir,
        )
        self.assertFalse(r_prod.ok)
        self.assertEqual(r_prod.code, "DB_GUARD")

        old_name_hex = "OldName".encode("utf-16-le").hex().upper()
        old_desc_hex = "OldDesc".encode("utf-16-le").hex().upper()

        # 3. 重名检测
        def fake_dup(db, sql, timeout=120, var_width=None):
            if "Id <>" in sql:
                return [["c2"]]
            return [["c1", "2", old_name_hex, old_desc_hex]]

        with patch("mup_weather_import._query_rows", side_effect=fake_dup):
            r_dup = mlc.rename_or_update_metadata(
                "MUPLocalDb_verify", "weather", "c1", {"name": "TakenName"}, out_dir=out_dir,
            )
            self.assertFalse(r_dup.ok)
            self.assertEqual(r_dup.code, "DUPLICATE")

        # 4. dry-run 与 apply 成功生成回滚 SQL
        def fake_ok(db, sql, timeout=120, var_width=None):
            if "Id <>" in sql:
                return []
            if "FROM dbo.GeoData" in sql:
                # extra_cols = ["Nature", "Title"]：Nature 数值列保持明文，Title 为 hex token
                return [["g1", "2", "1", "OldGeo".encode("utf-16-le").hex().upper()]]
            return [["c1", "2", old_name_hex, old_desc_hex]]

        with patch("mup_weather_import._query_rows", side_effect=fake_ok), \
             patch("mup_weather_import._run_sql", return_value=(True, "", "")) as mock_run:
            r_dry = mlc.rename_or_update_metadata(
                "MUPLocalDb_verify", "weather", "c1",
                {"name": "Mast_New", "description": "新备注"},
                apply=False, out_dir=out_dir,
            )
            self.assertTrue(r_dry.ok)
            self.assertEqual(r_dry.code, "DRY_RUN")
            mock_run.assert_not_called()
            self.assertTrue(Path(r_dry.rollback_sql).is_file())
            rb_txt = Path(r_dry.rollback_sql).read_text(encoding="utf-8")
            self.assertIn("N'OldName'", rb_txt)
            self.assertIn("N'OldDesc'", rb_txt)

            r_geo = mlc.rename_or_update_metadata(
                "MUPLocalDb_verify", "geodata", "g1", {"name": "Geo_New"},
                apply=False, out_dir=out_dir,
            )
            self.assertTrue(r_geo.ok)
            self.assertIn("N'OldGeo'", Path(r_geo.rollback_sql).read_text(encoding="utf-8"))

            r_app = mlc.rename_or_update_metadata(
                "MUPLocalDb_verify", "weather", "c1",
                {"name": "Mast_New"},
                apply=True, out_dir=out_dir,
            )
            self.assertTrue(r_app.ok)
            self.assertEqual(r_app.code, "OK")
            mock_run.assert_called_once()

    def test_rename_chinese_text_uses_hex_literal(self) -> None:
        out_dir = Path(self.tmp.name) / "audit_zh"
        old_hex = "OldName".encode("utf-16-le").hex().upper()
        zh_hex = "旧名".encode("utf-16-le").hex().upper()
        seen_sqls: list[str] = []

        def fake_query(db, sql, timeout=120, var_width=None):
            seen_sqls.append(sql)
            if "Id <>" in sql:
                return []
            return [["c1", "2", old_hex]]

        with patch("mup_weather_import._query_rows", side_effect=fake_query):
            res = mlc.rename_or_update_metadata(
                "MUPLocalDb_verify", "weather", "c1", {"name": "旧名"},
                apply=False, out_dir=out_dir,
            )
        self.assertTrue(res.ok)
        apply_txt = Path(res.apply_sql).read_text(encoding="utf-8")
        self.assertIn(f"CONVERT(nvarchar(max), 0x{zh_hex})", apply_txt)
        dup_sqls = [s for s in seen_sqls if "Id <>" in s]
        self.assertTrue(dup_sqls and f"CONVERT(nvarchar(max), 0x{zh_hex})" in dup_sqls[0])

    def test_rename_readback_preserves_pipe_and_newline(self) -> None:
        out_dir = Path(self.tmp.name) / "audit_fidelity"
        raw_old = "a|b\n中文"
        raw_old_hex = raw_old.encode("utf-16-le").hex().upper()

        def fake_query(db, sql, timeout=120, var_width=None):
            if "Id <>" in sql:
                return []
            return [["c1", "2", raw_old_hex]]

        with patch("mup_weather_import._query_rows", side_effect=fake_query):
            res = mlc.rename_or_update_metadata(
                "MUPLocalDb_verify", "weather", "c1", {"name": "Mast_Safe"},
                apply=False, out_dir=out_dir,
            )
        self.assertTrue(res.ok)
        plan = json.loads(Path(res.plan_json).read_text(encoding="utf-8"))
        self.assertEqual(plan["old_values"]["Name"], raw_old)
        rb_txt = Path(res.rollback_sql).read_text(encoding="utf-8")
        self.assertIn(f"CONVERT(nvarchar(max), 0x{raw_old_hex})", rb_txt)
        self.assertNotIn("¦", rb_txt)

    def test_rename_rejects_nul(self) -> None:
        out_dir = Path(self.tmp.name) / "audit_nul"
        res = mlc.rename_or_update_metadata(
            "MUPLocalDb_verify", "weather", "c1", {"name": "a\x00b"},
            apply=False, out_dir=out_dir,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "INPUT")

    def test_guard_rejects_copy_db_outside_allowlist(self) -> None:
        out_dir = Path(self.tmp.name) / "audit_guard"
        r1 = mlc.rename_or_update_metadata(
            "MUPLocalDb_copy", "weather", "c1", {"name": "X"},
            apply=True, out_dir=out_dir,
        )
        self.assertFalse(r1.ok)
        self.assertEqual(r1.code, "DB_GUARD")

        r2 = mlc.safe_delete_item(
            "MUPLocalDb_copy", "weather", "c1",
            apply=True, out_dir=out_dir,
        )
        self.assertFalse(r2.ok)
        self.assertEqual(r2.code, "DB_GUARD")

    def test_guard_allows_verify_test_sandbox(self) -> None:
        for db in ("MUPLocalDb_verify", "MUPLocalDb_test", "MUPLocalDb_sandbox"):
            with self.subTest(db=db):
                self.assertIsNone(mlc._check_prod_guard(db, allow_prod=False))
                self.assertIsNone(mlc._check_prod_guard(db, allow_prod=True))
        for prod_db in ("MUPLocalDb", "MUPDB"):
            with self.subTest(prod_db=prod_db):
                self.assertIsNotNone(mlc._check_prod_guard(prod_db, allow_prod=False))
                self.assertIsNone(mlc._check_prod_guard(prod_db, allow_prod=True))

    def test_all_write_sql_batches_set_xact_abort(self) -> None:
        out_dir = Path(self.tmp.name) / "audit_tx"
        old_hex = "OldName".encode("utf-16-le").hex().upper()

        def fake_query(db, sql, timeout=120, var_width=None):
            if "Id <>" in sql:
                return []
            return [["c1", "2", old_hex]]

        with patch("mup_weather_import._query_rows", side_effect=fake_query):
            res = mlc.rename_or_update_metadata(
                "MUPLocalDb_verify", "weather", "c1", {"name": "NewName"},
                apply=False, out_dir=out_dir,
            )
        batches = [
            Path(res.apply_sql).read_text(encoding="utf-8"),
            Path(res.rollback_sql).read_text(encoding="utf-8"),
            mlc._build_weather_delete_sql("MUPLocalDb_verify", "c1"),
            mlc._build_geodata_delete_sql("MUPLocalDb_verify", "g1", "f1"),
            mlc._build_turbine_delete_sql("t1", "d1", "pc1", "tc1", "hc1"),
        ]
        for sql in batches:
            self.assertTrue(sql.startswith("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;"), sql[:120])
            self.assertEqual(sql.count("BEGIN TRANSACTION"), 1)

    @unittest.skipUnless(os.environ.get("WT_SQL_LIVE") == "1", "需要真库：设 WT_SQL_LIVE=1")
    def test_xact_abort_live_tempdb_atomicity(self) -> None:
        setup_sql = (
            "DROP TABLE IF EXISTS dbo.xa_c;\n"
            "DROP TABLE IF EXISTS dbo.xa_p;\n"
            "CREATE TABLE dbo.xa_p (id INT PRIMARY KEY);\n"
            "CREATE TABLE dbo.xa_c (id INT PRIMARY KEY, pid INT NOT NULL "
            "CONSTRAINT FK_xa_c_p FOREIGN KEY REFERENCES dbo.xa_p(id) ON DELETE NO ACTION);\n"
            "INSERT INTO dbo.xa_p(id) VALUES (1);\n"
            "INSERT INTO dbo.xa_c(id, pid) VALUES (10, 1), (11, 1);\n"
        )
        cleanup_sql = "DROP TABLE IF EXISTS dbo.xa_c;\nDROP TABLE IF EXISTS dbo.xa_p;\n"
        try:
            ok_init, out_init, err_init = mw._run_sql("tempdb", setup_sql)
            self.assertTrue(ok_init, err_init or out_init)

            # 1. 有 SET XACT_ABORT ON：第二句 FK 547 失败，整批回滚 -> 两行都还在 (1|1)
            tx_abort_sql = (
                "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                "DELETE FROM dbo.xa_c WHERE id = 10;\n"
                "DELETE FROM dbo.xa_p WHERE id = 1;\n"
                "COMMIT;\n"
            )
            ok_tx, _, _ = mw._run_sql("tempdb", tx_abort_sql)
            self.assertFalse(ok_tx)
            rows_after_abort = mw._query_rows(
                "tempdb",
                "SELECT (SELECT COUNT(*) FROM dbo.xa_c WHERE id = 10), "
                "(SELECT COUNT(*) FROM dbo.xa_p WHERE id = 1);",
            )
            self.assertEqual(rows_after_abort, [["1", "1"]])

            # 2. 无 XACT_ABORT 对照组：第二句 FK 547 失败但前句已提交 -> 部分提交 (0|1)
            tx_noabort_sql = (
                "SET NOCOUNT ON; SET XACT_ABORT OFF; BEGIN TRANSACTION;\n"
                "DELETE FROM dbo.xa_c WHERE id = 10;\n"
                "DELETE FROM dbo.xa_p WHERE id = 1;\n"
                "COMMIT;\n"
            )
            ok_ctrl, _, _ = mw._run_sql("tempdb", tx_noabort_sql)
            self.assertFalse(ok_ctrl)
            rows_after_ctrl = mw._query_rows(
                "tempdb",
                "SELECT (SELECT COUNT(*) FROM dbo.xa_c WHERE id = 10), "
                "(SELECT COUNT(*) FROM dbo.xa_p WHERE id = 1);",
            )
            self.assertEqual(rows_after_ctrl, [["0", "1"]])
        finally:
            mw._run_sql("tempdb", cleanup_sql)

    def test_safe_delete_blocks_referenced_and_allows_unreferenced(self) -> None:
        out_dir = Path(self.tmp.name) / "del_audit"

        # 1. 有 WRAWTType 引用时 fail-closed 拦截删除
        def fake_ref_queries(db, sql, timeout=120, var_width=None):
            if "Certification_Id" in sql and "AccessLevel" in sql:
                return [["WT_Used", "2", "d1", "pc1", "tc1", "hc1", "cert1", "doc1", "img1", "nfc1", "nwc1"]]
            if "FROM dbo.WTType WHERE Id" in sql:
                return [["pc1", "tc1", "d1", "hc1", "cert1", "nfc1", "nwc1"]]
            if "SELECT COUNT(*)" in sql:
                return [["0"]]
            if "FROM dbo.WRAWTType" in sql:
                return [["rw1", "V1", "综合1"]]
            if "FROM dbo.OPTWTLWTType" in sql:
                return []
            return []

        with patch("mup_weather_import._query_rows", side_effect=fake_ref_queries), \
             patch("mup_weather_import._run_sql") as mock_run:
            res = mlc.safe_delete_item("MUPLocalDb_verify", "turbine", "WT_Used", apply=True, out_dir=out_dir)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, "REFERENCED")
            self.assertEqual(len(res.references), 1)
            mock_run.assert_not_called()

        # 2. 无硬引用的地理条目允许 dry-run / apply 删除，且生成只删库不删磁盘的 SQL
        def fake_geo_free(db, sql, timeout=120, var_width=None):
            if "SELECT TOP 1" in sql and "FROM dbo.GeoData" in sql:
                return [["FreeDEM", "2", "f99", ""]]
            if "SELECT TOP 1 ISNULL(File_Id" in sql:
                return [["f99", ""]]
            if "FROM dbo.DataSource ds" in sql:
                return []
            if "SELECT COUNT(*) FROM dbo." in sql:
                return [["0"]]
            if "FROM dbo.WTType WHERE Image_Id" in sql:
                return []
            if "AND Id <>" in sql:
                return []
            return []

        with patch("mup_weather_import._query_rows", side_effect=fake_geo_free), \
             patch("mup_weather_import._run_sql", return_value=(True, "", "")) as mock_run:
            res_app = mlc.safe_delete_item("MUPLocalDb_verify", "geodata", "g99", apply=True, out_dir=out_dir)
            self.assertTrue(res_app.ok)
            self.assertEqual(res_app.code, "OK")
            sql_sent = mock_run.call_args[0][1]
            self.assertIn("DELETE FROM dbo.GeoData WHERE Id = N'g99';", sql_sent)
            self.assertIn("DELETE FROM dbo.Files WHERE Id = N'f99';", sql_sent)

    def test_turbine_delete_sql_covers_writer_rollback_tables(self) -> None:
        sql = mlc._build_turbine_delete_sql(
            "t1", "d1", "pc1", "tc1", "hc1",
            cert_id="c1", doc_id="doc1", image_id="img1",
            nfreq_id="nfc1", nws_id="nwc1",
        )
        for token in (
            "WTTypeManufacturerProductivity",
            "WTTypeFactoryProductivity",
            "WTTypeCertification",
            "WTTypeDocumentCollection",
            "DocumentCollection_Files",
            "NoisesFrequencyCurves_Id",
            "NoisesWindSpeedCurves_Id",
            "DELETE FROM dbo.Files WHERE Id = N'img1';",
        ):
            self.assertIn(token, sql)
        idx_ver = sql.index("DELETE FROM dbo.WTTypeVersion")
        idx_mfg = sql.index("DELETE FROM dbo.WTTypeManufacturerProductivity")
        idx_fac = sql.index("DELETE FROM dbo.WTTypeFactoryProductivity")
        idx_wt = sql.index("DELETE FROM dbo.WTType WHERE")
        self.assertLess(idx_ver, idx_wt)
        self.assertLess(idx_mfg, idx_wt)
        self.assertLess(idx_fac, idx_wt)
        self.assertLess(
            sql.index("DELETE FROM dbo.DocumentCollection_Files"),
            sql.index("DELETE FROM dbo.WTTypeDocumentCollection"),
        )

    def test_turbine_delete_sql_guards_shared_collections(self) -> None:
        sql = mlc._build_turbine_delete_sql(
            "t1", "d1", "pc1", "tc1", "hc1",
            cert_id="c1", doc_id="doc1", image_id="img1",
            nfreq_id="nfc1", nws_id="nwc1",
        )
        guarded_lines = [
            ln for ln in sql.splitlines()
            if any(
                tbl in ln
                for tbl in (
                    "WTTypeCurveCollection",
                    "WTTypeDesign",
                    "WTTypeCertification",
                    "WTTypeHubCollection",
                    "WTTypeDocumentCollection",
                    "dbo.Files",
                )
            )
        ]
        self.assertEqual(len(guarded_lines), 9)  # 4 curve + design + cert + hub + doc + image
        for ln in guarded_lines:
            self.assertTrue(ln.startswith("IF NOT EXISTS (SELECT 1 FROM dbo.WTType "), ln)
        curve_lines = [ln for ln in guarded_lines if "WTTypeCurveCollection" in ln]
        self.assertEqual(len(curve_lines), 4)
        for ln in curve_lines:
            for col in (
                "PowerCurves_Id",
                "ThrustCurves_Id",
                "NoisesFrequencyCurves_Id",
                "NoisesWindSpeedCurves_Id",
            ):
                self.assertIn(col, ln)

    def test_geodata_references_cover_document_image_parent_and_shared_stream(self) -> None:
        wt_name_hex = "WT_含中文".encode("utf-16-le").hex().upper()
        stream_title_hex = "共流DEM".encode("utf-16-le").hex().upper()

        def fake_query(db, sql, timeout=120, var_width=None):
            if "SELECT TOP 1 ISNULL(File_Id" in sql:
                return [["f1", "s1"]]
            if "FROM dbo.DocumentCollection_Files" in sql:
                return [["2"]]
            if "FROM dbo.WTType WHERE Image_Id" in sql:
                return [["wt_img_1", wt_name_hex]]
            if "FROM dbo.Files WHERE ParentFile_Id" in sql:
                return [["3"]]
            if "FROM dbo.GeoData WHERE OGCStream_Id" in sql:
                return [["g_other", stream_title_hex]]
            if "SELECT COUNT(*) FROM dbo." in sql:
                return [["0"]]
            return []

        with patch("mup_weather_import._query_rows", side_effect=fake_query):
            refs = mlc.check_geodata_references("MUPLocalDb_verify", "g1")

        by_table_note = {(r.table, r.note): r for r in refs}
        self.assertIn(("DocumentCollection_Files", "文档集合链接"), by_table_note)
        self.assertIn(("WTType", "风机机型图片"), by_table_note)
        self.assertIn(("Files", "其它 Files 行的父文件"), by_table_note)
        self.assertIn(("GeoData", "其它地理条目共用同一在线流"), by_table_note)
        self.assertEqual(by_table_note[("WTType", "风机机型图片")].label, "WT_含中文")
        self.assertEqual(by_table_note[("GeoData", "其它地理条目共用同一在线流")].label, "共流DEM")
        for ref in by_table_note.values():
            self.assertTrue(ref.hard)

    def test_files_delete_guard_covers_all_fk_tables(self) -> None:
        sql = mlc._build_geodata_delete_sql("MUPLocalDb_verify", "g1", "f1")
        for tbl, col in mlc._FILES_REF_TABLES:
            if tbl == "GeoData":
                self.assertIn(
                    f"NOT EXISTS (SELECT 1 FROM dbo.GeoData WHERE {col} = N'f1' AND Id <> N'g1')",
                    sql,
                )
            else:
                self.assertIn(
                    f"NOT EXISTS (SELECT 1 FROM dbo.{tbl} WHERE {col} = N'f1')",
                    sql,
                )

    def test_safe_delete_item_name_readback_via_hex(self) -> None:
        out_dir = Path(self.tmp.name) / "del_hex"
        hex_name = "旧|名".encode("utf-16-le").hex().upper()

        for kind in ("weather", "geodata", "turbine"):
            with self.subTest(kind=kind):
                def fake_query(db, sql, timeout=120, var_width=None, _kind=kind):
                    if _kind == "weather" and "FROM dbo.Climatologies WHERE Id" in sql:
                        return [[hex_name, "2"]]
                    if _kind == "geodata" and "SELECT TOP 1" in sql and "FROM dbo.GeoData WHERE Id" in sql:
                        return [[hex_name, "2", "", ""]]
                    if _kind == "turbine" and "AccessLevel" in sql and "FROM dbo.WTType WHERE Id" in sql:
                        return [[hex_name, "2", "", "", "", "", "", "", "", "", ""]]
                    if "SELECT TOP 1 ISNULL(File_Id" in sql:
                        return [["", ""]]
                    if "SELECT COUNT(*) FROM dbo." in sql:
                        return [["0"]]
                    return []

                with patch("mup_weather_import._query_rows", side_effect=fake_query):
                    res = mlc.safe_delete_item("MUPLocalDb_verify", kind, "id1", apply=False, out_dir=out_dir)
                self.assertTrue(res.ok, res.message)
                plan = json.loads(Path(res.plan_json).read_text(encoding="utf-8"))
                self.assertEqual(plan["item_name"], "旧|名")

    def test_turbine_references_report_shared_collections_as_soft(self) -> None:
        def fake_query(db, sql, timeout=120, var_width=None):
            if "WHERE r.WindTurbineTypeId =" in sql:
                return [["rw1", "V1", "综合1"]]
            if "FROM dbo.OPTWTLWTType WHERE WindTurbineTypeId =" in sql:
                return []
            if "FROM dbo.WTType WHERE Id =" in sql:
                return [["pc1", "tc1", "d1", "hc1", "cert1", "nfc1", "nwc1"]]
            if "FROM dbo.WRAWTType" in sql and "PowerCurves_Id" in sql and "N'pc1'" in sql:
                return [["2"]]
            if "FROM dbo.WRAWTType" in sql and "Design_Id" in sql:
                return [["1"]]
            if "FROM dbo.OPTWTLWTType" in sql and "WTTypeHubCollection_Id" in sql:
                return [["3"]]
            if "SELECT COUNT(*)" in sql:
                return [["0"]]
            return []

        with patch("mup_weather_import._query_rows", side_effect=fake_query):
            refs = mlc.check_turbine_references("MUPLocalDb_verify", "t1")

        hard = [r for r in refs if r.hard]
        soft = [r for r in refs if not r.hard]
        self.assertEqual(len(hard), 1)
        self.assertEqual(hard[0].source_type, "wra_turbine")
        soft_types = {r.source_type for r in soft}
        self.assertEqual(soft_types, {"wra_shared_curves", "wra_shared_design", "opt_shared_hub"})
        for r in soft:
            self.assertFalse(r.hard)
            self.assertIn("共享集合仍被", r.note)
            self.assertIn("其它快照使用，删除时保留不删", r.note)

    def test_export_catalog_csv(self) -> None:
        csv_path = Path(self.tmp.name) / "report.csv"
        stats = mlc.CatalogStatistics(db="MUPLocalDb_verify", weather_count=1, terrain_count=1, turbine_count=1)
        weather = [mlc.WeatherCatalogEntry(id="w1", name="Mast1", heights=[100.0], has_freq=True, has_ti=True)]
        geo = [mlc.GeoCatalogEntry(id="g1", title="DEM1", nature=1, kind="file", epsg=4527, bounds_wgs84=(110.0, 30.0, 111.0, 31.0))]
        turb = [mlc.TurbineCatalogEntry(id="t1", name="WT1", rotor_diameter=200.0, rated_power_mw=5.0, hub_heights=[120.0])]
        saved = mlc.export_catalog_csv(csv_path, statistics=stats, weather=weather, geodata=geo, turbines=turb)
        self.assertTrue(os.path.isfile(saved))
        text = Path(saved).read_text(encoding="utf-8-sig")
        self.assertIn("Mast1", text)
        self.assertIn("DEM1", text)
        self.assertIn("WT1", text)

    def test_catalog_cache_hit_invalidation_and_large_scale(self) -> None:
        cache_root = Path(self.tmp.name) / "wt_cache_root"
        # 构造 10k+ Files 指纹 + 1200+ 条目，验证缓存命中 < 1s 与失效重算
        state = {
            "files_count": 10500,
            "weather_n": 400,
            "geo_n": 500,
            "turb_n": 300,
            "max_geo_id": "g-499",
            "full_scan_calls": 0,
            "orphan_calls": 0,
        }

        def fake_query(db, sql, timeout=120, var_width=None):
            if "FROM dbo.Climatologies" in sql and "UNION ALL" in sql:
                return [
                    ["Climatologies", str(state["weather_n"]), f"w-{state['weather_n']-1}", "2026-12-09T01:00:00"],
                    ["ClimatologyHeights", str(state["weather_n"] * 2), "h-99", ""],
                    ["GeoData", str(state["geo_n"]), state["max_geo_id"], ""],
                    ["WTType", str(state["turb_n"]), f"t-{state['turb_n']-1}", "2026-12-09T01:00:00"],
                    ["WTTypeVersion", str(state["turb_n"]), "v-1", ""],
                    ["WRAAnalysis", "12", "a-12", ""],
                    ["WRAAnalysisClimatologyConfiguration", "20", "cfg-20", ""],
                    ["DataSource", "30", "ds-30", ""],
                    ["Files", str(state["files_count"]), "f-10500", ""],
                    ["WRAWTType", "15", "wt-15", ""],
                    ["OPTWTLWTType", "5", "opt-5", ""],
                    ["Elements", "40", "el-40", ""],
                ]
            if "FROM dbo.Files f" in sql:
                state["orphan_calls"] += 1
                return [["321"]]
            return []

        def fake_weather(db, *, include_refs=True):
            state["full_scan_calls"] += 1
            return [
                mlc.WeatherCatalogEntry(
                    id=f"w-{i}", name=f"Mast_{i}", heights=[100.0],
                    has_freq=True, has_ti=True, ref_count=i % 2, access_level=2,
                )
                for i in range(state["weather_n"])
            ]

        def fake_geo(db, nature=None, *, include_refs=True):
            return [
                mlc.GeoCatalogEntry(
                    id=f"g-{i}", title=f"DEM_{i}", nature=1 if i % 2 == 0 else 2,
                    kind="file", epsg=4527, bounds_wgs84=(110.0, 30.0, 111.0, 31.0),
                    size=1024, ref_count=0, access_level=2,
                )
                for i in range(state["geo_n"])
            ]

        def fake_turb(db, *, include_refs=True):
            return [
                mlc.TurbineCatalogEntry(
                    id=f"t-{i}", name=f"WT_{i}", turbine_model="M5",
                    versions=[mtl.TurbineVersion(name="V1", id=f"v-{i}", type=0, curve_rows=20, thrust_rows=20, has_curve_rows=True, has_version_row=True)],
                    ref_count=0, access_level=2,
                )
                for i in range(state["turb_n"])
            ]

        with patch.dict(os.environ, {"WU_CACHE_ROOT": str(cache_root)}), \
             patch("mup_weather_import._query_rows", side_effect=fake_query), \
             patch("mup_library_catalog.list_weather_catalog", side_effect=fake_weather), \
             patch("mup_library_catalog.list_geodata_catalog", side_effect=fake_geo), \
             patch("mup_library_catalog.list_turbine_catalog", side_effect=fake_turb):
            # 1) 首次读取：缓存 miss，走全量并发聚合，且默认不阻塞 _count_orphan_files
            snap1 = mlc.load_catalog_snapshot("MUPLocalDb_verify")
            self.assertFalse(snap1.from_cache)
            self.assertEqual(state["full_scan_calls"], 1)
            self.assertEqual(state["orphan_calls"], 0)
            self.assertIsNone(snap1.statistics.orphan_file_count)
            self.assertEqual(snap1.statistics.weather_count, 400)
            self.assertEqual(snap1.statistics.terrain_count + snap1.statistics.roughness_count, 500)
            self.assertEqual(snap1.statistics.turbine_count, 300)

            cache_file = wlc.catalog_cache_path("MUPLocalDb_verify")
            self.assertTrue(cache_file.is_file())
            self.assertIn(f"library_catalog__{wlc.SCHEMA_VERSION}__", cache_file.name)

            # 2) 第二次读取：指纹一致 -> 缓存命中，< 1s，不再触发全量 SQL
            t0 = time.perf_counter()
            snap2 = mlc.load_catalog_snapshot("MUPLocalDb_verify")
            elapsed = time.perf_counter() - t0
            self.assertTrue(snap2.from_cache)
            self.assertLess(elapsed, 1.0)
            self.assertEqual(state["full_scan_calls"], 1)
            self.assertEqual(len(snap2.weather), 400)
            self.assertEqual(len(snap2.geodata), 500)
            self.assertEqual(len(snap2.turbines), 300)
            self.assertEqual(snap2.geodata[0].bounds_wgs84, (110.0, 30.0, 111.0, 31.0))

            # 3) 库内新增一行 -> 模拟超过 30s TTL 后指纹变更 -> 缓存失效并重算
            state["geo_n"] = 501
            state["max_geo_id"] = "g-500"
            wlc.clear_fingerprint_cache()
            snap3 = mlc.load_catalog_snapshot("MUPLocalDb_verify")
            self.assertFalse(snap3.from_cache)
            self.assertEqual(state["full_scan_calls"], 2)
            self.assertEqual(len(snap3.geodata), 501)

            # 4) 损坏缓存文件 -> 视为 miss 并安全回退全量路径
            cache_file.write_text("{broken json", encoding="utf-8")
            snap4 = mlc.load_catalog_snapshot("MUPLocalDb_verify")
            self.assertFalse(snap4.from_cache)
            self.assertEqual(state["full_scan_calls"], 3)

            # 5) 写路径（rename apply=True）成功后主动失效缓存
            def fake_rename_query(db, sql, timeout=120, var_width=None):
                if "Id <>" in sql:
                    return []
                return [["c1", "2", "OldName".encode("utf-16-le").hex().upper()]]

            self.assertTrue(cache_file.is_file())
            with patch("mup_weather_import._query_rows", side_effect=fake_rename_query), \
                 patch("mup_weather_import._run_sql", return_value=(True, "", "")):
                res_edit = mlc.rename_or_update_metadata(
                    "MUPLocalDb_verify", "weather", "c1", {"name": "NewName"},
                    apply=True, out_dir=Path(self.tmp.name) / "audit_inv",
                )
                self.assertTrue(res_edit.ok)
            self.assertFalse(cache_file.is_file())

    def test_project_tree_cache_hit_and_invalidation(self) -> None:
        cache_root = Path(self.tmp.name) / "wt_tree_cache"
        state = {"cases": 10, "read_calls": 0}

        def fake_query(db, sql, timeout=120, var_width=None):
            if "FROM dbo.Projects" in sql and "UNION ALL" in sql:
                return [
                    ["Projects", "1", "p1", "2026-12-09T01:00:00"],
                    ["Sites", "2", "s2", "2026-12-09T01:00:00"],
                    ["Cases", str(state["cases"]), f"c-{state['cases']}", ""],
                ]
            return []

        def fake_tree(db):
            state["read_calls"] += 1
            return mw.ImportResult(
                True, mw.ImportCode.OK, "ok",
                data={
                    "projects": [{"id": "p1", "name": "Demo"}],
                    "sites": [{"id": "s1", "name": "Site1", "cases": [{"id": f"c{i}", "name": f"C{i}"} for i in range(state["cases"])]}],
                    "orphan_cases": [],
                },
            )

        with patch.dict(os.environ, {"WU_CACHE_ROOT": str(cache_root)}), \
             patch("mup_weather_import._query_rows", side_effect=fake_query), \
             patch("mup_project_readback.read_project_tree", side_effect=fake_tree):
            r1, hit1 = wlc.read_project_tree_cached("MUPLocalDb_verify")
            self.assertTrue(r1.ok)
            self.assertFalse(hit1)
            self.assertEqual(state["read_calls"], 1)

            r2, hit2 = wlc.read_project_tree_cached("MUPLocalDb_verify")
            self.assertTrue(r2.ok)
            self.assertTrue(hit2)
            self.assertEqual(state["read_calls"], 1)

            state["cases"] = 11
            wlc.clear_fingerprint_cache()
            r3, hit3 = wlc.read_project_tree_cached("MUPLocalDb_verify")
            self.assertTrue(r3.ok)
            self.assertFalse(hit3)
            self.assertEqual(state["read_calls"], 2)

    def test_query_rows_many_parsing_and_error(self) -> None:
        with patch("mup_sql.run_sql_many", return_value=(True, [" a | b \n\n c | d ", "  1 | 2  "], "")):
            res = mw._query_rows_many("MUPLocalDb_verify", ["SELECT 1;", "SELECT 2;"])
        self.assertEqual(res, [[["a", "b"], ["c", "d"]], [["1", "2"]]])

        with patch("mup_sql.run_sql_many", return_value=(False, ["", ""], "Msg 208 Invalid object")):
            with self.assertRaises(RuntimeError) as ctx:
                mw._query_rows_many("MUPLocalDb_verify", ["SELECT 1;", "SELECT 2;"])
            self.assertIn("Msg 208", str(ctx.exception))

    def test_cold_scan_batch_paths_and_fallback(self) -> None:
        batch_calls: list[tuple[str, int]] = []

        def fake_run_sql_many(db, statements, timeout=120, var_width=None):
            outs = []
            domain_tag = "unknown"
            for sql in statements:
                if "FROM dbo.Climatologies c LEFT JOIN dbo.Identities" in sql:
                    domain_tag = "weather"
                    outs.append(_rows_to_pipe([
                        ["c1", "Mast_1", "MTDClimatologyMast", "", "31.0", "121.0", "100.0",
                         "2025-01-01", "2025-06-01", "2025-06-02", "u1", "2", "0", "user1"],
                    ]))
                elif "FROM dbo.ClimatologyHeights h" in sql:
                    outs.append(_rows_to_pipe([["c1", "100.0", "1", "1", "0", "0"]]))
                elif "WRAAnalysisClimatologyConfiguration" in sql:
                    outs.append(_rows_to_pipe([["hard", "c1", "3"]]))
                elif "FROM dbo.GeoData g" in sql:
                    domain_tag = "geodata"
                    outs.append(_rows_to_pipe([
                        ["g1", "DEM_1", "1", "a.tif", "0", "4527", "MTDGeoDataFile", "f1", "",
                         "a.tif", "a.tif", "MUPFile", "", "", "1024", "", "u1", "2", "", "", "user1"],
                    ]))
                elif "TopographyStream_Id" in sql:
                    outs.append(_rows_to_pipe([["file", "f1", "2"]]))
                elif "FROM dbo.WTType t" in sql:
                    domain_tag = "turbine"
                    outs.append(_rows_to_pipe([
                        ["t1", "CN", "u1", "2", "2025-01-01", "hc1", "3.0", "25.0", "11.0", "user1"],
                    ]))
                elif "FROM dbo.WTTypeHub" in sql:
                    outs.append(_rows_to_pipe([["hc1", "120.0"]]))
                elif "FROM dbo.WRAWTType" in sql:
                    outs.append(_rows_to_pipe([["t1", "4"]]))
                else:
                    outs.append("")
            batch_calls.append((domain_tag, len(statements)))
            return True, outs, ""

        fake_turb_scan = mw.ImportResult(
            True, mw.ImportCode.OK, "ok",
            data={"entries": [mtl.TurbineEntry(id="t1", name="WT5000", turbine_model="M5")]},
        )

        # 1) 正常路径：每个域恰好 1 次 run_sql_many 批量（weather 3 条、geodata 2 条、turbine 3 条）
        with patch("mup_sql.run_sql_many", side_effect=fake_run_sql_many), \
             patch("mup_turbine_library.scan", return_value=fake_turb_scan):
            snap = mlc.load_catalog_snapshot("MUPLocalDb_verify", use_cache=False)
        self.assertEqual(sorted(batch_calls), [("geodata", 2), ("turbine", 3), ("weather", 3)])
        self.assertEqual(snap.weather[0].ref_count, 3)
        self.assertEqual(snap.geodata[0].ref_count, 2)
        self.assertEqual(snap.turbines[0].ref_count, 4)
        self.assertEqual(snap.turbines[0].hub_heights, [120.0])

        # 2) 批量失败回退逐条，且引用计数失败时容忍为空映射（不炸掉目录）
        def fallback_query(db, sql, timeout=120, var_width=None):
            if "FROM dbo.Climatologies c LEFT JOIN dbo.Identities" in sql:
                return [["c1", "Mast_1", "MTDClimatologyMast", "", "31.0", "121.0", "100.0",
                         "", "", "", "u1", "2", "0", "user1"]]
            if "FROM dbo.ClimatologyHeights h LEFT JOIN freq_h" in sql:
                return [["c1", "100.0", "1", "1", "0", "0"]]
            if "FROM dbo.GeoData g LEFT JOIN dbo.Files f" in sql:
                return [["g1", "DEM_1", "1", "a.tif", "0", "4527", "MTDGeoDataFile", "f1", "",
                         "a.tif", "a.tif", "MUPFile", "", "", "1024", "", "u1", "2", "", "", "user1"]]
            if "FROM dbo.WTType t" in sql:
                return [["t1", "CN", "u1", "2", "2025-01-01", "hc1", "3.0", "25.0", "11.0", "user1"]]
            if "FROM dbo.WTTypeHub" in sql:
                return [["hc1", "140.0"]]
            if "WITH refs AS (" in sql:
                raise RuntimeError("refs query failed")
            return []

        with patch("mup_sql.run_sql_many", return_value=(False, [], "batch down")), \
             patch("mup_weather_import._query_rows", side_effect=fallback_query), \
             patch("mup_turbine_library.scan", return_value=fake_turb_scan):
            w = mlc.list_weather_catalog("MUPLocalDb_verify")
            g = mlc.list_geodata_catalog("MUPLocalDb_verify")
            t = mlc.list_turbine_catalog("MUPLocalDb_verify")
        self.assertEqual(len(w), 1)
        self.assertEqual(w[0].ref_count, 0)
        self.assertEqual(w[0].soft_ref_count, 0)
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0].ref_count, 0)
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0].ref_count, 0)
        self.assertEqual(t[0].hub_heights, [140.0])

        # 3) 批量失败回退后，气象/地理主查询失败仍致命抛异常
        with patch("mup_sql.run_sql_many", return_value=(False, [], "batch down")), \
             patch("mup_weather_import._query_rows", side_effect=RuntimeError("main down")):
            with self.assertRaises(RuntimeError):
                mlc.list_weather_catalog("MUPLocalDb_verify")
            with self.assertRaises(mel.LibraryError):
                mlc.list_geodata_catalog("MUPLocalDb_verify")

    def test_load_catalog_snapshot_progress_callback(self) -> None:
        events: list[str] = []
        with patch("mup_library_catalog.list_weather_catalog", return_value=[]), \
             patch("mup_library_catalog.list_geodata_catalog", return_value=[]), \
             patch("mup_library_catalog.list_turbine_catalog", return_value=[]):
            snap = mlc.load_catalog_snapshot(
                "MUPLocalDb_verify",
                use_cache=False,
                progress=events.append,
            )
        self.assertFalse(snap.from_cache)
        self.assertEqual(len(events), 3)
        joined = "\n".join(events)
        self.assertIn("气象", joined)
        self.assertIn("地理信息", joined)
        self.assertIn("风机机型", joined)
        self.assertIn("(1/3)".replace("(", "（").replace(")", "）"), joined)
        self.assertIn("3/3", joined)


if __name__ == "__main__":
    unittest.main()
