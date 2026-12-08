# encoding: utf-8
"""mup_roughness_import 纯函数 + 假库测试（不连库、不写库、不起 GUI）。

挂载行形态与列值口径全部取自 2026-11-05 生产库只读取证（两站点各一组）；
枚举数值取自 MUP 自身程序集反射（LengthUnit / ForestDensity / TypeValue）。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_roughness_import as r  # noqa: E402
import mup_weather_import as mw  # noqa: E402

SITE_DEMO = "323235aa-bc89-45cd-9c3a-6757e3a1f469"
CASE_DEMO = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
FILE_ESA2021 = "c7d985e3-edb7-433e-b816-a8f9d706622b"
STREAM_WC10_2021 = "6f4e5bf9-2fd9-40e3-8542-b143e0398397"
ENV_EXISTING = "5cb0e921-fe3a-4db9-a278-eea5cfc90bd9"
DS_EXISTING = "1b1d5dd8-ea81-4d2b-8382-654686ea6189"


def fake_db(rows_by_marker):
    """按 SQL 片段路由的假 _query_rows；命中不了就报错（不静默回空列表）。"""
    def _fake(db, sql, timeout=120, var_width=None):
        for marker, out in rows_by_marker.items():
            if marker in sql:
                return out(sql) if callable(out) else out
        raise AssertionError("假库没有为这段 SQL 准备数据:\n" + sql)
    return _fake


def cases_rows(all_rows):
    """假 dbo.Cases：带 --case 的查询里有 'AND (Id='，据此按选择器过滤行。"""
    def _select(sql):
        if "AND (Id=" not in sql:
            return all_rows
        return [row for row in all_rows if f"'{row[1]}'" in sql or f"'{row[0]}'" in sql]
    return _select


# dbo.GeoData 目录条目（列序同 mup_environment_library.scan_db 的 SELECT）：
# Id, Title, Nature, FileName, FileExtension, Epsg, Discriminator, File_Id, OGCStream_Id,
# Files.Path, Files.DisplayName, Files.Discriminator, OgcStream.IdOgcData,
# OgcStream.DisplayName, Size, Description
GEO_ROUGH_OGC = ["g-rough-ogc", "ESA10m_2020", "2", "", "", "0", "MTDGeoDataOGC", "",
                 "stream-esa-2020", "", "", "", "rough:WC10_2020", "ESA10m_2020", "0", ""]
GEO_ROUGH_FILE = ["g-rough-file", "ROUGH_TILE_1", "2", "rough1.tif", "5", "0",
                  "MTDGeoDataFile", "f-rough-source", "",
                  r"DATAFILES\ROUGHNESS\rough1.tif", "rough1.tif", "MTDFileRoughness",
                  "", "", "100", ""]

BASE_ROWS = {
    "FROM dbo.Sites": [[SITE_DEMO, "DEMO"]],
    "FROM dbo.Cases WHERE Parent_Id": [[CASE_DEMO, "WT"]],
    "FROM dbo.OgcStream WHERE Discriminator": [
        [STREAM_WC10_2021, "rough:WC10_2021", "ESA10m_2021"],
        ["16dc64d8-b2cd-429d-84c5-c6e736447402", "rough:WC10_2020", "ESA10m_2020"],
    ],
    "FROM dbo.Files WHERE DisplayName": [[FILE_ESA2021,
                                         r.DISC_FILE_INDEX, "ESA2021.txt",
                                         r"DATA\TOPOGRAPHY_CORRESPONDENCE\ESA2021.txt", "98"]],
    "FROM dbo.GeoData g": [GEO_ROUGH_OGC, GEO_ROUGH_FILE],
    "FROM dbo.EnvironmentData WHERE Parent_Id": [],   # 默认：站点还没有粗糙度挂载
}


def spec(**kw):
    base = dict(site="DEMO", source="rough:WC10_2021")
    base.update(kw)
    return r.RoughnessSpec(**base)


class TestPureFunctions(unittest.TestCase):
    def test_apply_ok_delegates_to_shared_whitelist(self):
        self.assertTrue(r.apply_ok("MUPLocalDb_roughness_qoder_verify"))
        self.assertTrue(r.apply_ok("x_test"))
        self.assertFalse(r.apply_ok("MUPLocalDb"))
        self.assertFalse(r.apply_ok("muplocaldb"))

    def test_enum_alias_tables_match_mup_assemblies(self):
        # 数值来自 MUP 程序集反射：LengthUnit / ForestDensity / MTDSiteRoughnessData+TypeValue
        self.assertEqual(r.LENGTH_UNITS["meter"], 10000)
        self.assertEqual(r.LENGTH_UNITS["米"], 10000)
        self.assertEqual(r.LENGTH_UNITS["feet"], 3048)
        self.assertEqual(r.FOREST_DENSITIES["normal"], 2)
        self.assertEqual(r.FOREST_DENSITIES["中"], 2)
        self.assertEqual(r.FOREST_DENSITIES["high"], 3)
        self.assertEqual(r.VALUE_INFORMATION["index"], 3)
        self.assertEqual(r.VALUE_INFORMATION["rgb"], 4)
        self.assertEqual(r.INFO_TO_FILE_FAMILY[3], r.DISC_FILE_INDEX)

    def test_alias_int_accepts_names_and_numbers(self):
        self.assertEqual(r._alias_int("meter", r.LENGTH_UNITS, "单位"), 10000)
        self.assertEqual(r._alias_int("2", r.FOREST_DENSITIES, "森林密度"), 2)
        with self.assertRaises(SystemExit):
            r._alias_int("furlong", r.LENGTH_UNITS, "单位")

    def test_spec_validate_rejects_bad_enums(self):
        self.assertEqual(spec().validate(), [])
        bad = r.RoughnessSpec(site="", source="", unit=7, density=9, info_type=42)
        codes = {i.code for i in bad.validate()}
        self.assertEqual(codes, {r.ImportCode.INPUT})
        self.assertGreaterEqual(len(bad.validate()), 5)

    def test_num_normalises_sqlcmd_float_rendering(self):
        self.assertEqual(r._num("0.000000000000000e+000"), "0")
        self.assertEqual(r._num("10000"), "10000")
        self.assertEqual(r._num(" 2 "), "2")
        self.assertEqual(r._num("MTDSiteRoughnessDataWithDatabase"),
                         "MTDSiteRoughnessDataWithDatabase")

    def test_official_pairs_keeps_duplicate_section_values(self):
        """官方 Config_5 并列两组：共享模块会丢 WC10_2020，本模块必须两条都在。"""
        pairs, notes = r.official_pairs()
        if not pairs:
            self.skipTest("本机未安装 MUP，官方源↔索引文件配对无法取证")
        self.assertEqual(notes, [])
        got = {s.lower(): f for s, f in pairs}
        self.assertEqual(got.get("rough:wc10_2020"), "ESA2020.txt")
        self.assertEqual(got.get("rough:wc10_2021"), "ESA2021.txt")
        self.assertEqual(got.get("rough:glc100_2019"), "Copernicus2019.txt")
        self.assertEqual(got.get("rough:globalcover"), "ESA2010_Rough.txt")
        self.assertEqual(len(pairs), 8, "官方 8 组配对必须一条不丢")

    def test_official_pairs_missing_install_dir_degrades_not_crashes(self):
        pairs, notes = r.official_pairs(install_dir=r"Z:\\no\\such\\dir")
        self.assertEqual(pairs, [])
        self.assertTrue(notes)


class TestListIndexFiles(unittest.TestCase):
    """预览⑤下拉：库内粗糙度对照表候选清单（只读、去重、显式未知）。"""

    def test_lists_index_family_rows_with_minimal_facts(self):
        rows = [
            [FILE_ESA2021, r.DISC_FILE_INDEX, "ESA2021.txt",
             r"DATA\TOPOGRAPHY_CORRESPONDENCE\ESA2021.txt", "98"],
            ["f2", r.DISC_FILE_INDEX, "ESA2020.txt",
             r"DATA\TOPOGRAPHY_CORRESPONDENCE\ESA2020.txt", "90"],
        ]
        with mock.patch.object(r, "_rows", return_value=rows) as patched:
            items = r.list_index_files("MUPDB_sandbox")
        sql = patched.call_args[0][1]
        self.assertIn(r.DISC_FILE_INDEX, sql)
        self.assertNotIn(r.DISC_FILE_RGB, sql)   # 缺省只列 Index 家族
        self.assertEqual([item["display_name"] for item in items],
                         ["ESA2021.txt", "ESA2020.txt"])
        self.assertEqual(items[0]["family"], r.INDEX_FILE_FAMILY_LABELS[r.DISC_FILE_INDEX])
        self.assertEqual(items[0]["path"],
                         r"DATA\TOPOGRAPHY_CORRESPONDENCE\ESA2021.txt")
        self.assertEqual(items[0]["size"], "98")
        self.assertNotIn("duplicate_names", items[0])

    def test_duplicate_display_name_marks_first_row_explicitly(self):
        rows = [
            ["id1", r.DISC_FILE_INDEX, "ESA2021.txt", "A", "1"],
            ["id2", r.DISC_FILE_INDEX, "ESA2021.txt", "B", "2"],
        ]
        with mock.patch.object(r, "_rows", return_value=rows):
            items = r.list_index_files("MUPDB_sandbox")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "id1")
        self.assertEqual(items[0]["duplicate_names"], "1")

    def test_blank_display_name_is_not_offered(self):
        rows = [["id1", r.DISC_FILE_INDEX, "  ", "A", "1"],
                ["id2", r.DISC_FILE_INDEX, "ESA2021.txt", "B", "2"]]
        with mock.patch.object(r, "_rows", return_value=rows):
            items = r.list_index_files("MUPDB_sandbox")
        self.assertEqual([item["display_name"] for item in items], ["ESA2021.txt"])

    def test_unknown_family_is_rejected_before_sql(self):
        with self.assertRaises(ValueError):
            r.list_index_files("MUPDB_sandbox", families=("NotAFamily",))

    def test_db_failure_is_typed_error_not_empty_list(self):
        with mock.patch.object(r, "_rows", side_effect=RuntimeError("boom")):
            with self.assertRaises(r.IndexFileListError) as caught:
                r.list_index_files("MUPDB_sandbox")
        self.assertEqual(caught.exception.code, r.ImportCode.DB_GUARD)
        self.assertIn("dbo.Files", caught.exception.message)


class TestBuildPlan(unittest.TestCase):
    def test_three_row_plan_matches_golden_shape(self):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            out = r.build_plan(spec(), "MUPLocalDb_roughness_qoder_verify")
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan"]
        self.assertEqual(plan["site_id"], SITE_DEMO)
        self.assertEqual(plan["case_id"], CASE_DEMO)
        self.assertEqual(plan["ogc_stream_id"], STREAM_WC10_2021)
        self.assertEqual(plan["correspondence_file_id"], FILE_ESA2021)
        self.assertEqual(plan["form_values"],
                         {"Unit": 10000, "Density": 2, "ValueInformation": 3,
                          "FileOrderIndex": 0, "UseRasterization": 0})
        sql = out.data["plan_obj"].sql
        # 三行、顺序 ENV -> DS -> CED（FK 依赖顺序）
        self.assertEqual(sql.count("INSERT INTO"), 3)
        self.assertLess(sql.index("INSERT INTO dbo.EnvironmentData"),
                        sql.index("INSERT INTO dbo.DataSource"))
        self.assertLess(sql.index("INSERT INTO dbo.DataSource"),
                        sql.index("INSERT INTO dbo.Case_EnvironmentDatas"))
        self.assertIn("N'MTDSiteRoughnessDataWithDatabase'", sql)
        self.assertIn("N'MTDSiteEnvironmentOgcStreamDataSource'", sql)
        self.assertIn("10000,NULL,N'',0,NULL,2,3", sql)      # Unit/ParentName/Tags/…/Density/Info
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("COMMIT", sql)
        # 回滚逆序，且不残留任何站点级 UPDATE
        rb = out.data["plan_obj"].rollback_sql
        self.assertEqual(rb.count("DELETE FROM dbo.Case_EnvironmentDatas"), 1)
        self.assertEqual(rb.count("DELETE FROM dbo.DataSource"), 1)
        self.assertEqual(rb.count("DELETE FROM dbo.EnvironmentData"), 1)
        self.assertNotIn("UPDATE dbo.Sites", rb)
        self.assertNotIn("UPDATE dbo.Cases", rb)

    def test_source_accepts_three_spellings(self):
        for text in ("rough:WC10_2021", "WC10_2021", "ESA10m_2021"):
            with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
                out = r.build_plan(spec(source=text), "MUPLocalDb_roughness_qoder_verify")
            self.assertTrue(out.ok, "%s -> %s" % (text, out.message))
            self.assertEqual(out.data["plan"]["ogc_stream_id"], STREAM_WC10_2021)

    def test_missing_site_is_precondition_not_conflict(self):
        rows = dict(BASE_ROWS)
        rows["FROM dbo.Sites"] = []
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r.build_plan(spec(), "MUPLocalDb_roughness_qoder_verify")
        self.assertEqual(out.code, r.ImportCode.PRECONDITION)
        self.assertEqual(out.exit_code(), 7)

    def test_unknown_source_lists_available_sources(self):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            out = r.build_plan(spec(source="rough:NOPE"), "MUPLocalDb_roughness_qoder_verify")
        self.assertEqual(out.code, r.ImportCode.PRECONDITION)
        self.assertIn("rough:WC10_2021", out.message)

    def test_site_without_case_is_precondition(self):
        rows = dict(BASE_ROWS)
        rows["FROM dbo.Cases WHERE Parent_Id"] = []
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r.build_plan(spec(), "MUPLocalDb_roughness_qoder_verify")
        self.assertEqual(out.code, r.ImportCode.PRECONDITION)
        self.assertIn("Case", out.message)

    def test_multiple_cases_require_explicit_case_selector(self):
        rows = dict(BASE_ROWS)
        rows["FROM dbo.Cases WHERE Parent_Id"] = cases_rows(
            [[CASE_DEMO, "WT"], ["other-case-id", "WT2"]])
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            blocked = r.build_plan(spec(), "MUPLocalDb_roughness_qoder_verify")
            self.assertEqual(blocked.code, r.ImportCode.INPUT)
            picked = r.build_plan(spec(case="WT2"), "MUPLocalDb_roughness_qoder_verify")
        self.assertTrue(picked.ok, picked.message)
        self.assertEqual(picked.data["plan"]["case_name"], "WT2")

    def test_case_selector_accepts_case_id(self):
        rows = dict(BASE_ROWS)
        rows["FROM dbo.Cases WHERE Parent_Id"] = cases_rows(
            [[CASE_DEMO, "WT"], ["other-case-id", "WT2"]])
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            picked = r.build_plan(spec(case="other-case-id"),
                                  "MUPLocalDb_roughness_qoder_verify")
        self.assertTrue(picked.ok, picked.message)
        self.assertEqual(picked.data["plan"]["case_id"], "other-case-id")

    def test_unknown_case_selector_is_precondition(self):
        rows = dict(BASE_ROWS)
        rows["FROM dbo.Cases WHERE Parent_Id"] = cases_rows([[CASE_DEMO, "WT"]])
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r.build_plan(spec(case="NOPE"), "MUPLocalDb_roughness_qoder_verify")
        self.assertEqual(out.code, r.ImportCode.PRECONDITION)
        self.assertEqual(out.exit_code(), 7)
        self.assertIn("NOPE", out.message)

    def test_existing_mount_is_conflict_and_replace_is_opt_in(self):
        rows = dict(BASE_ROWS)
        rows["FROM dbo.EnvironmentData WHERE Parent_Id"] = [[ENV_EXISTING, FILE_ESA2021,
                                                            r.DISC_ENV_ROUGHNESS_DB]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r.build_plan(spec(), "MUPLocalDb_roughness_qoder_verify")
        self.assertEqual(out.code, r.ImportCode.CONFLICT)
        self.assertEqual(out.exit_code(), 6)
        self.assertIn("--replace", out.message)

    def test_replace_snapshots_retired_row_and_restores_it_on_rollback(self):
        rows = dict(BASE_ROWS)
        rows["FROM dbo.EnvironmentData WHERE Parent_Id"] = [[ENV_EXISTING, FILE_ESA2021,
                                                            r.DISC_ENV_ROUGHNESS_DB]]
        snap = [ENV_EXISTING, "10000", r.NULL_SENTINEL, "", "0", r.NULL_SENTINEL, "2", "3",
                r.DISC_ENV_ROUGHNESS_DB, FILE_ESA2021, SITE_DEMO, "0", "0", "0", "0", "0"]
        rows["ISNULL(CAST([Id] AS nvarchar(max))"] = [snap]
        rows["FROM dbo.DataSource WHERE EnvironmentData_Id"] = [
            [DS_EXISTING, r.DISC_DS_OGC, "", STREAM_WC10_2021]]
        rows["FROM dbo.Case_EnvironmentDatas WHERE EnvironmentDataId"] = [[CASE_DEMO]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r.build_plan(spec(replace=True), "MUPLocalDb_roughness_qoder_verify")
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan_obj"]
        # apply 先摘旧三行，再写新三行
        self.assertEqual(plan.sql.count("DELETE FROM"), 3)
        self.assertEqual(plan.sql.count("INSERT INTO"), 3)
        # rollback 还原旧行：字面量逐列来自快照
        self.assertIn("INSERT INTO dbo.EnvironmentData", plan.rollback_sql)
        self.assertIn(ENV_EXISTING, plan.rollback_sql)
        self.assertIn(FILE_ESA2021, plan.rollback_sql)
        self.assertIn(DS_EXISTING, plan.rollback_sql)
        self.assertEqual(plan.rollback_sql.count("INSERT INTO"), 3)
        # 还原顺序即依赖顺序：ENV -> DS -> CED
        self.assertLess(plan.rollback_sql.index("INSERT INTO dbo.EnvironmentData"),
                        plan.rollback_sql.index("INSERT INTO dbo.DataSource"))
        self.assertLess(plan.rollback_sql.index("INSERT INTO dbo.DataSource"),
                        plan.rollback_sql.index("INSERT INTO dbo.Case_EnvironmentDatas"))
        self.assertNotIn("N'NULL'", plan.rollback_sql)  # File_Id 的 NULL 不能写成字符串

    def test_replace_refused_when_retired_row_has_unknown_columns(self):
        rows = dict(BASE_ROWS)
        rows["FROM dbo.EnvironmentData WHERE Parent_Id"] = [[ENV_EXISTING, FILE_ESA2021,
                                                            r.DISC_ENV_ROUGHNESS_DB]]
        snap = [ENV_EXISTING, "10000", r.NULL_SENTINEL, "", "0", r.NULL_SENTINEL, "2", "3",
                r.DISC_ENV_ROUGHNESS_DB, FILE_ESA2021, SITE_DEMO, "0", "0", "0", "0", "3"]
        rows["ISNULL(CAST([Id] AS nvarchar(max))"] = [snap]   # 末列 = 额外非 NULL 列计数
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r.build_plan(spec(replace=True), "MUPLocalDb_roughness_qoder_verify")
        self.assertEqual(out.code, r.ImportCode.INPUT)
        self.assertIn("无法安全让位还原", out.message)

    def test_replace_retires_all_data_sources_of_one_env(self):
        """一个 ENV 挂 2+ 条 DataSource：快照/删除/回滚都必须覆盖全部子行。"""
        rows = dict(BASE_ROWS)
        rows["FROM dbo.EnvironmentData WHERE Parent_Id"] = [[ENV_EXISTING, FILE_ESA2021,
                                                            r.DISC_ENV_ROUGHNESS_DB]]
        snap = [ENV_EXISTING, "10000", r.NULL_SENTINEL, "", "0", r.NULL_SENTINEL, "2", "3",
                r.DISC_ENV_ROUGHNESS_DB, FILE_ESA2021, SITE_DEMO, "0", "0", "0", "0", "0"]
        rows["ISNULL(CAST([Id] AS nvarchar(max))"] = [snap]
        ds_a, ds_b = "ds-old-a", "ds-old-b"
        rows["FROM dbo.DataSource WHERE EnvironmentData_Id"] = [
            [ds_a, r.DISC_DS_OGC, "", STREAM_WC10_2021],
            [ds_b, r.DISC_DS_FILE, "file-old", ""],
        ]
        rows["FROM dbo.Case_EnvironmentDatas WHERE EnvironmentDataId"] = [[CASE_DEMO]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r.build_plan(spec(replace=True), "MUPLocalDb_roughness_qoder_verify")
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan_obj"]
        self.assertEqual(len(plan.retired[0]["data_sources"]), 2)
        self.assertIn(ds_a, plan.sql)
        self.assertIn(ds_b, plan.sql)
        self.assertEqual(plan.sql.count("DELETE FROM dbo.DataSource"), 2)
        rb = plan.rollback_sql
        self.assertEqual(rb.count("INSERT INTO dbo.DataSource"), 2)
        self.assertLess(rb.index("INSERT INTO dbo.EnvironmentData"),
                        rb.index("INSERT INTO dbo.DataSource"))
        self.assertLess(rb.index(ds_b), rb.index(ds_a))
        self.assertLess(rb.index(ds_a), rb.index("INSERT INTO dbo.Case_EnvironmentDatas"))
        self.assertIn("N'file-old'", rb)
        self.assertNotIn("N'NULL'", rb)

    def test_replace_fails_closed_when_retired_env_has_no_data_source(self):
        """0 条 DataSource 属异常形态：不猜缺失子行，明确失败并指出该 ENV。"""
        rows = dict(BASE_ROWS)
        rows["FROM dbo.EnvironmentData WHERE Parent_Id"] = [[ENV_EXISTING, FILE_ESA2021,
                                                            r.DISC_ENV_ROUGHNESS_DB]]
        snap = [ENV_EXISTING, "10000", r.NULL_SENTINEL, "", "0", r.NULL_SENTINEL, "2", "3",
                r.DISC_ENV_ROUGHNESS_DB, FILE_ESA2021, SITE_DEMO, "0", "0", "0", "0", "0"]
        rows["ISNULL(CAST([Id] AS nvarchar(max))"] = [snap]
        rows["FROM dbo.DataSource WHERE EnvironmentData_Id"] = []
        rows["FROM dbo.Case_EnvironmentDatas WHERE EnvironmentDataId"] = [[CASE_DEMO]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r.build_plan(spec(replace=True), "MUPLocalDb_roughness_qoder_verify")
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.INPUT)
        self.assertIn(ENV_EXISTING, out.message)
        self.assertIn("没有 DataSource", out.message)
        self.assertIn("人工检查", out.message)

    def test_missing_index_file_row_is_precondition(self):
        rows = dict(BASE_ROWS)
        rows["FROM dbo.Files WHERE DisplayName"] = []
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r.build_plan(spec(), "MUPLocalDb_roughness_qoder_verify")
        self.assertEqual(out.code, r.ImportCode.PRECONDITION)

    def test_info_type_and_file_family_must_match(self):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            strict = r.build_plan(spec(info_type=4), "MUPLocalDb_roughness_qoder_verify")
        self.assertEqual(strict.code, r.ImportCode.INPUT)
        self.assertIn("MTDFileRoughnessCorrespondenceRGB", strict.message)
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            loose = r.build_plan(spec(info_type=4, allow_info_mismatch=True),
                                 "MUPLocalDb_roughness_qoder_verify")
        self.assertTrue(loose.ok, loose.message)

    def test_db_read_failure_is_db_guard_not_empty_plan(self):
        def boom(db, sql, timeout=120, var_width=None):
            if "FROM dbo.Sites" in sql:
                raise RuntimeError("sqlcmd: login failed")
            return fake_db(BASE_ROWS)(db, sql)
        with mock.patch.object(mw, "_query_rows", side_effect=boom):
            out = r.build_plan(spec(), "MUPLocalDb_roughness_qoder_verify")
        self.assertEqual(out.code, r.ImportCode.DB_GUARD)
        self.assertEqual(out.exit_code(), 4)


class TestGeodataLibrarySource(unittest.TestCase):
    """资料库扫描/选择：GeoData 条目（OGC 或已登记文件）→ 站点三行挂载。"""

    DBV = "MUPLocalDb_roughness_qoder_verify"

    def _build(self, rows=None, **kw):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows or BASE_ROWS)):
            return r.build_plan(spec(**kw), self.DBV)

    def test_geodata_ogc_entry_mounts_stream(self):
        out = self._build(source="", geodata="ESA10m_2020", index_file="ESA2021.txt")
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan"]
        self.assertEqual(plan["source_kind"], "ogc")
        self.assertEqual(plan["ogc_stream_id"], "stream-esa-2020")
        self.assertEqual(plan["geodata_id"], "g-rough-ogc")
        self.assertEqual(plan["geodata_title"], "ESA10m_2020")
        sql = out.data["plan_obj"].sql
        self.assertIn(r.DISC_DS_OGC, sql)
        self.assertNotIn(r.DISC_DS_FILE, sql)

    def test_geodata_file_roughvalue_uses_base_type_and_file_data_source(self):
        out = self._build(source="", geodata="ROUGH_TILE_1", info_type=0)
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan"]
        self.assertEqual(plan["source_kind"], "file")
        self.assertEqual(plan["env_discriminator"], r.DISC_ENV_ROUGHNESS)
        self.assertEqual(plan["data_file_id"], "f-rough-source")
        self.assertEqual(plan["data_file_discriminator"], "MTDFileRoughness")
        self.assertEqual(plan["correspondence_file_id"], "")   # 无对照表
        sql = out.data["plan_obj"].sql
        self.assertIn(r.DISC_DS_FILE, sql)
        self.assertIn("f-rough-source", sql)
        self.assertNotIn(r.DISC_DS_OGC, sql)
        self.assertIn("N'MTDSiteRoughnessData'", sql)
        self.assertNotIn("MTDSiteRoughnessDataWithDatabase", sql)

    def test_geodata_file_index_value_requires_explicit_correspondence(self):
        out = self._build(source="", geodata="ROUGH_TILE_1")     # info_type 默认 3
        self.assertEqual(out.code, r.ImportCode.INPUT)
        self.assertIn("--index-file", out.message)

    def test_geodata_file_with_correspondence_upgrades_to_withdatabase(self):
        out = self._build(source="", geodata="ROUGH_TILE_1", index_file="ESA2021.txt")
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan"]
        self.assertEqual(plan["env_discriminator"], r.DISC_ENV_ROUGHNESS_DB)
        self.assertEqual(plan["correspondence_file_id"], FILE_ESA2021)
        self.assertEqual(plan["source_kind"], "file")
        sql = out.data["plan_obj"].sql
        self.assertIn("N'MTDSiteRoughnessDataWithDatabase'", sql)
        self.assertIn(FILE_ESA2021, sql)

    def test_geodata_unknown_title_is_precondition(self):
        out = self._build(source="", geodata="NO_SUCH_TILE", info_type=0)
        self.assertEqual(out.code, r.ImportCode.PRECONDITION)
        self.assertIn("ROUGH_TILE_1", out.message)

    def test_stack_requires_free_order_and_expects_existing_plus_one(self):
        rows = {k: v for k, v in BASE_ROWS.items()
                if k != "FROM dbo.EnvironmentData WHERE Parent_Id"}
        rows["SELECT Id, ISNULL(FileOrderIndex,0) FROM dbo.EnvironmentData WHERE Parent_Id"] = [
            [ENV_EXISTING, "0"]]
        rows["FROM dbo.EnvironmentData WHERE Parent_Id"] = [
            [ENV_EXISTING, FILE_ESA2021, r.DISC_ENV_ROUGHNESS_DB]]
        dup = self._build(rows=rows, stack=True, file_order_index=0)
        self.assertEqual(dup.code, r.ImportCode.INPUT)
        self.assertIn("FileOrderIndex=0", dup.message)
        ok = self._build(rows=rows, stack=True, file_order_index=1)
        self.assertTrue(ok.ok, ok.message)
        self.assertEqual(ok.data["plan"]["expected_roughness_rows"], 2)
        self.assertEqual(ok.data["plan"]["form_values"]["FileOrderIndex"], 1)
        # stack 不删既有行
        self.assertEqual(ok.data["plan_obj"].sql.count("DELETE FROM"), 0)


class TestGuards(unittest.TestCase):
    def test_run_refuses_prod_db_without_flag(self):
        out = r.run(spec(), "MUPLocalDb", apply=True)
        self.assertEqual(out.code, r.ImportCode.DB_GUARD)
        self.assertEqual(out.exit_code(), 4)

    def test_run_refuses_lowercase_prod_db(self):
        # SQL Server 库名不区分大小写：小写 muplocaldb 也必须被拦
        out = r.run(spec(), "muplocaldb", apply=True)
        self.assertEqual(out.code, r.ImportCode.DB_GUARD)

    def test_run_refuses_non_whitelisted_db(self):
        out = r.run(spec(), "MUPLocalDb_sandbox_but_wrong", apply=True)
        self.assertEqual(out.code, r.ImportCode.DB_GUARD)

    def test_apply_plan_refuses_prod_and_non_whitelist(self):
        plan = r.WritePlan(spec=spec(), env_id="e", ds_id="d", site_id=SITE_DEMO,
                           site_name="DEMO", case_id=CASE_DEMO, case_name="WT",
                           ogc_stream_id=STREAM_WC10_2021, ogc_id_data="rough:WC10_2021",
                           ogc_display_name="ESA10m_2021", file_id=FILE_ESA2021,
                           file_display_name="ESA2021.txt",
                           file_discriminator=r.DISC_FILE_INDEX)
        self.assertEqual(r.apply_plan("MUPLocalDb", plan).code, r.ImportCode.DB_GUARD)
        self.assertEqual(r.apply_plan("randomdb", plan).code, r.ImportCode.DB_GUARD)

    def test_mount_path_has_no_vault_or_file_writes(self):
        """红线：挂载通路零 Vault 写入。apply_plan 只调 SQL 通道，不碰文件 API。"""
        src = Path(r.__file__).read_text(encoding="utf-8")
        mount = src.split("def apply_plan(")[1].split("\ndef ")[0]
        self.assertNotIn("shutil", mount)
        self.assertNotIn("DATAFILES", mount)
        self.assertNotIn("copyfile", mount)
        self.assertIn("零 Vault", src)

    def test_register_path_is_the_only_one_writing_files(self):
        """登记通路（--register-file）才允许写文件，且只写进显式给的 vault 根。"""
        src = Path(r.__file__).read_text(encoding="utf-8")
        register = src.split("def apply_register_plan(")[1].split("\ndef ")[0]
        # 写文件口收口到 mup_vault_write（本地复制 / FTP 上传二选一）：
        # 本函数只经 journaled_write_file 写，不再直接调 shutil。
        self.assertIn("journaled_write_file", register)
        self.assertIn("vault_root", register)
        self.assertNotIn("shutil.copyfile", register)
        # 挂载通路的 run() 不得碰文件
        mount_run = src.split("def run(spec: RoughnessSpec")[1].split("\ndef ")[0]
        self.assertNotIn("shutil", mount_run)
        self.assertNotIn("copyfile", mount_run)


class TestVerify(unittest.TestCase):
    def _plan(self):
        return r.WritePlan(spec=spec(), env_id="new-env", ds_id="new-ds", site_id=SITE_DEMO,
                           site_name="DEMO", case_id=CASE_DEMO, case_name="WT",
                           ogc_stream_id=STREAM_WC10_2021, ogc_id_data="rough:WC10_2021",
                           ogc_display_name="ESA10m_2021", file_id=FILE_ESA2021,
                           file_display_name="ESA2021.txt",
                           file_discriminator=r.DISC_FILE_INDEX)

    def _good_rows(self):
        return {
            "FROM dbo.EnvironmentData WHERE Id": [[
                "10000", "2", "3", r.DISC_ENV_ROUGHNESS_DB, SITE_DEMO, FILE_ESA2021,
                "0", "0.000000000000000e+000", "0.000000000000000e+000",
                "0.000000000000000e+000", "0", "0", "NULL", "NULL"]],
            "FROM dbo.DataSource WHERE Id": [[r.DISC_DS_OGC, "NULL", STREAM_WC10_2021, "new-env"]],
            "FROM dbo.Case_EnvironmentDatas WHERE EnvironmentDataId": [[CASE_DEMO]],
            "ORPHAN": [["0", "0", "0", "0", "0"]],
            "GROUP BY Discriminator": [[r.DISC_ENV_ROUGHNESS_DB, "1"],
                                       [r.DISC_ENV_OROGRAPHY, "1"]],
        }

    def test_verify_uses_shared_sql_null_sentinel(self):
        """P2-C：TopographyStream_Id 的 NULL 在 SELECT 内收敛到 SQL_NULL_SENTINEL。"""
        rows = self._good_rows()
        rows["SELECT (SELECT COUNT(*) FROM dbo.DataSource d WHERE"] = [["0", "0", "0", "0", "0"]]
        captured: list[str] = []
        routed = fake_db(rows)

        def recording(db, sql, timeout=120, var_width=None):
            captured.append(sql)
            return routed(db, sql, timeout, var_width)

        with mock.patch.object(mw, "_query_rows", side_effect=recording):
            out = r._verify("MUPLocalDb_roughness_qoder_verify", self._plan())
        self.assertTrue(out.ok, out.data)
        ds_sql = next(sql for sql in captured if "FROM dbo.DataSource WHERE Id" in sql)
        self.assertIn("ISNULL(DataSource.TopographyStream_Id,'"
                      + r.SQL_NULL_SENTINEL + "')", ds_sql)
        self.assertEqual(r.SQL_NULL_SENTINEL, "NULL")

    def test_verify_passes_on_golden_shape(self):
        rows = self._good_rows()
        # 把 ORPHAN 占位换成真实 SQL 片段标记
        rows["NOT EXISTS (SELECT 1 FROM dbo.OgcStream o"] = [["0"]]
        rows["NOT EXISTS (SELECT 1 FROM dbo.Files f"] = [["0"]]
        rows["NOT EXISTS (SELECT 1 FROM dbo.Cases k"] = [["0"]]
        # 单条 SELECT 里三个子查询：整行返回 "0|0|0"
        rows["SELECT (SELECT COUNT(*) FROM dbo.DataSource d WHERE"] = [["0", "0", "0", "0", "0"]]
        for k in ("NOT EXISTS (SELECT 1 FROM dbo.OgcStream o",
                  "NOT EXISTS (SELECT 1 FROM dbo.Files f",
                  "NOT EXISTS (SELECT 1 FROM dbo.Cases k"):
            rows.pop(k, None)
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r._verify("MUPLocalDb_roughness_qoder_verify", self._plan())
        self.assertTrue(out.ok, out.data)

    def test_verify_catches_wrong_density(self):
        rows = self._good_rows()
        rows["SELECT (SELECT COUNT(*) FROM dbo.DataSource d WHERE"] = [["0", "0", "0", "0", "0"]]
        env = list(rows["FROM dbo.EnvironmentData WHERE Id"][0])
        env[1] = "3"      # Density 被写错
        rows["FROM dbo.EnvironmentData WHERE Id"] = [env]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r._verify("MUPLocalDb_roughness_qoder_verify", self._plan())
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.VERIFY)
        self.assertIn("Density", str(out.data["checks"]))
        # message 必须能单独看懂：链路/界面只显示 message，不能只给一句“未通过”
        self.assertIn("Density", out.message)
        self.assertIn("期望 2", out.message)
        self.assertIn("实际 3", out.message)

    def test_verify_catches_missing_case_mount(self):
        rows = self._good_rows()
        rows["SELECT (SELECT COUNT(*) FROM dbo.DataSource d WHERE"] = [["0", "0", "0", "0", "0"]]
        rows["FROM dbo.Case_EnvironmentDatas WHERE EnvironmentDataId"] = []
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r._verify("MUPLocalDb_roughness_qoder_verify", self._plan())
        self.assertFalse(out.ok)
        self.assertIn("Case_EnvironmentDatas", str(out.data["checks"]))

    def test_verify_catches_orphan_data_source(self):
        rows = self._good_rows()
        rows["SELECT (SELECT COUNT(*) FROM dbo.DataSource d WHERE"] = [["1", "0", "0", "0", "0"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r._verify("MUPLocalDb_roughness_qoder_verify", self._plan())
        self.assertFalse(out.ok)
        self.assertIn("FK_orphans", str(out.data["checks"]))

    def test_verify_accepts_file_data_source_without_correspondence(self):
        plan = r.WritePlan(
            spec=spec(source="", geodata="ROUGH_TILE_1", info_type=0),
            env_id="new-env", ds_id="new-ds", site_id=SITE_DEMO,
            site_name="DEMO", case_id=CASE_DEMO, case_name="WT",
            ogc_stream_id="", ogc_id_data="", ogc_display_name="",
            file_id="", file_display_name="", file_discriminator="",
            source_kind="file", env_discriminator=r.DISC_ENV_ROUGHNESS,
            data_file_id="f-rough-source", expected_roughness_rows=1)
        rows = {
            "FROM dbo.EnvironmentData WHERE Id": [[
                "10000", "2", "0", r.DISC_ENV_ROUGHNESS, SITE_DEMO, "",
                "0", "0.000000000000000e+000", "0.000000000000000e+000",
                "0.000000000000000e+000", "0", "0", "NULL", "NULL"]],
            "FROM dbo.DataSource WHERE Id": [[r.DISC_DS_FILE, "f-rough-source",
                                              r.SQL_NULL_SENTINEL, "new-env"]],
            "FROM dbo.Case_EnvironmentDatas WHERE EnvironmentDataId": [[CASE_DEMO]],
            "SELECT (SELECT COUNT(*) FROM dbo.DataSource d WHERE": [["0", "0", "0", "0", "0"]],
            "GROUP BY Discriminator": [[r.DISC_ENV_ROUGHNESS, "1"],
                                       [r.DISC_ENV_OROGRAPHY, "1"]],
        }
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r._verify("MUPLocalDb_roughness_qoder_verify", plan)
        self.assertTrue(out.ok, out.data)


class TestSqlTextRoughnessBatchB(unittest.TestCase):
    """批次B：roughness 面中文名 hex 形状钉死——读侧（站点按名解析、Case 选择器、
    索引文件 DisplayName），ASCII 维持 N'...'（计划形状零变化）。"""

    @staticmethod
    def _hex_of(text):
        return "CONVERT(nvarchar(max), 0x%s)" % text.encode("utf-16-le").hex().upper()

    def test_chinese_site_name_uses_hex_name_branch(self):
        captured: list[str] = []

        def fake(db, sql, timeout=120, var_width=None):
            captured.append(sql)
            for marker, out in BASE_ROWS.items():
                if marker in sql:
                    return out
            raise AssertionError("假库没有为这段 SQL 准备数据:\n" + sql)

        with mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = r.build_plan(spec(site="样例站"), "MUPLocalDb_zh_verify")
        self.assertTrue(res.ok, res.message)
        sites_sql = next(s for s in captured if "FROM dbo.Sites" in s)
        self.assertIn("WHERE Name=" + self._hex_of("样例站"), sites_sql)
        # 非 ASCII 选择器不带 Id 分支（N'中文' 在 GBK stdin 通道会炸批次）
        self.assertNotIn(" OR Id=", sites_sql)

    def test_ascii_site_name_keeps_plain_n_literal_shape(self):
        captured: list[str] = []

        def fake(db, sql, timeout=120, var_width=None):
            captured.append(sql)
            for marker, out in BASE_ROWS.items():
                if marker in sql:
                    return out
            raise AssertionError("假库没有为这段 SQL 准备数据:\n" + sql)

        with mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = r.build_plan(spec(), "MUPLocalDb_zh_verify")
        self.assertTrue(res.ok, res.message)
        sites_sql = next(s for s in captured if "FROM dbo.Sites" in s)
        self.assertIn("WHERE Name=N'DEMO' OR Id=N'DEMO'", sites_sql)
        self.assertNotIn("CONVERT(nvarchar", sites_sql)

    def test_chinese_case_selector_uses_hex_name_branch(self):
        captured: list[str] = []

        def fake(db, sql, timeout=120, var_width=None):
            captured.append(sql)
            for marker, out in BASE_ROWS.items():
                if marker in sql:
                    return out(sql) if callable(out) else out
            raise AssertionError("假库没有为这段 SQL 准备数据:\n" + sql)

        rows = dict(BASE_ROWS)
        rows["FROM dbo.Cases WHERE Parent_Id"] = cases_rows([[CASE_DEMO, "工况甲"]])
        with mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = r.build_plan(spec(case="工况甲"), "MUPLocalDb_zh_verify")
        self.assertTrue(res.ok, res.message)
        cases_sql = next(s for s in captured if "AND (Name=" in s)
        self.assertIn("AND (Name=" + self._hex_of("工况甲"), cases_sql)
        self.assertNotIn(" AND (Id=", cases_sql)   # 非 ASCII 选择器不带 Id 分支

    def test_chinese_index_file_uses_hex_display_name_lookup(self):
        captured: list[str] = []

        def fake(db, sql, timeout=120, var_width=None):
            captured.append(sql)
            return [[FILE_ESA2021, r.DISC_FILE_INDEX, "索引文件.txt",
                     r"DATA\TOPOGRAPHY_CORRESPONDENCE\索引文件.txt", "98"]]

        with mock.patch.object(mw, "_query_rows", side_effect=fake):
            found, err, notes = r._resolve_index_file("MUPLocalDb_zh_verify",
                                                      "rough:WC10_2021", "索引文件.txt")
        self.assertIsNone(err)
        self.assertEqual(found["id"], FILE_ESA2021)
        self.assertTrue(any("WHERE DisplayName=" + self._hex_of("索引文件.txt") in s
                            for s in captured), captured)


class TestExistingRegistrationReuse(unittest.TestCase):
    """库内既有粗糙度登记：链级沿用前必须证明「同一份字节」。

    链级 skip 不调用写者，apply 阶段没有第二次写后校验；预检若只比大小，同名
    另一份 tif 会被静默沿用。这里钉住 MD5 比对与挂载确认两条判据。
    """

    DB = "MUPLocalDb_rough_reuse_verify"

    def test_probe_hashes_source_before_offering_reuse(self):
        import hashlib
        import tempfile

        payload = b"rough-bytes"
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "rough.tif"
            src.write_bytes(payload)
            facts = {"checked": True, "exists": True, "duplicate": False,
                     "file_id": "f-1", "geodata_id": "g-1", "linked_ok": True,
                     "skip_ok": True, "reason": "", "owner_id": "o-1",
                     "owner_login": "old-login", "access_level": 2}
            issue = mw.ImportIssue(mw.ImportCode.CONFLICT, "GeoData.Title 已存在")
            with mock.patch.object(r.mvw, "probe_file",
                                   return_value={"exists": True, "size": len(payload),
                                                 "source_size": len(payload),
                                                 "size_matches": True}), \
                    mock.patch.object(r, "_register_conflicts", return_value=[issue]), \
                    mock.patch.object(r, "existing_registration",
                                      return_value=facts) as reg:
                out = r.probe_copy_target(self.DB, src, "粗粗", backend=None)
        self.assertTrue(out["reuse_ok"])
        self.assertEqual(reg.call_args[0][3], len(payload))
        self.assertEqual(reg.call_args[0][4], hashlib.md5(payload).digest())

    def test_registration_requires_matching_hash(self):
        import hashlib

        def fake(db, sql, timeout=120, var_width=None):
            up = " ".join(sql.split()).upper()
            if "SELECT (SELECT COUNT(*)" in up:
                return [["1", "1"]]
            if "FROM DBO.GEODATA G WHERE G.TITLE=" in up:
                return [["g-1", "f-1", "11", "0", "o-1", "2",
                         r.DISC_GEODATA_FILE, str(r.NATURE_ROUGHNESS)]]
            if "FROM DBO.FILES F WHERE F.PATH=" in up:
                return [["f-1", "11", "16", "00" * 16, r.DISC_FILE_ROUGHNESS]]
            if "MUPUSEROBJECT" in up:
                return [["some-login"]]
            raise AssertionError(sql)

        with mock.patch.object(mw, "_query_rows", side_effect=fake):
            facts = r.existing_registration(
                self.DB, "粗粗", r"DATA\TOPOGRAPHY_ROUGHNESS\rough.tif",
                11, hashlib.md5(b"rough-bytes").digest())
        self.assertTrue(facts["linked_ok"])
        self.assertFalse(facts["skip_ok"])
        self.assertIn("MD5", facts["reason"])

    def test_mount_check_reports_mounted_and_unmounted(self):
        def mounted(db, sql, timeout=120, var_width=None):
            return [["env-1", r.DISC_ENV_ROUGHNESS]]

        with mock.patch.object(mw, "_query_rows", side_effect=mounted):
            out = r.existing_file_mount(self.DB, "f-1", "样例站")
        self.assertTrue(out["checked"])
        self.assertTrue(out["mounted"])
        self.assertEqual(out["env_id"], "env-1")
        with mock.patch.object(mw, "_query_rows", return_value=[]):
            out = r.existing_file_mount(self.DB, "f-1", "样例站")
        self.assertTrue(out["checked"])
        self.assertFalse(out["mounted"])

    @staticmethod
    def _case_mount_fake(case_link="1", cases=None):
        cases = cases if cases is not None else [["case-1", "工况甲"]]

        def fake(db, sql, timeout=120, var_width=None):
            up = " ".join(sql.split()).upper()
            if "FROM DBO.CASE_ENVIRONMENTDATAS" in up:
                return [[case_link]]
            if "FROM DBO.CASES" in up:
                return cases
            if "FROM DBO.DATASOURCE" in up:
                return [["env-1", r.DISC_ENV_ROUGHNESS, "site-1"]]
            raise AssertionError(sql)

        return fake

    def test_file_mount_verify_case_accepts_linked_mount(self):
        with mock.patch.object(mw, "_query_rows",
                               side_effect=self._case_mount_fake("1")):
            out = r.existing_file_mount(self.DB, "f-1", "样例站",
                                        case="工况甲", verify_case=True)
        self.assertTrue(out["checked"])
        self.assertTrue(out["mounted"])
        self.assertEqual(out["env_id"], "env-1")

    def test_file_mount_verify_case_rejects_unlinked_mount(self):
        with mock.patch.object(mw, "_query_rows",
                               side_effect=self._case_mount_fake("0")):
            out = r.existing_file_mount(self.DB, "f-1", "样例站",
                                        case="工况甲", verify_case=True)
        self.assertTrue(out["checked"])
        self.assertFalse(out["mounted"])
        self.assertIn("未挂到本 Case", out["reason"])

    def test_file_mount_verify_case_requires_unambiguous_case(self):
        cases = [["case-1", "工况甲"], ["case-2", "工况乙"]]
        with mock.patch.object(mw, "_query_rows",
                               side_effect=self._case_mount_fake("1", cases)):
            out = r.existing_file_mount(self.DB, "f-1", "样例站",
                                        verify_case=True)
        self.assertFalse(out["mounted"])
        self.assertIn("无法确定本次 Case", out["reason"])


class ExistingGeodataMountReuseTests(unittest.TestCase):
    """--geodata 行（库内已登记条目）的链级沿用判据。

    内网 2026-12-01：所选「跳过/沿用既有文件」只对 vault 文件生效，粗糙度
    在 --geodata 挂载模式仍被写者冲突闸门拒绝；工作簿的 geodata/index-file
    与站点既有挂载本就同源，链级却只认 --tif 行。这里钉住同源判据：数据文件+
    对照表+单位/密度/数值信息全部一致才可沿用，任何明确不一致继续 fail-closed。
    """

    DB = "MUPLocalDb_rough_reuse_verify"

    @staticmethod
    def _entry(kind="file", file_id="f-rough",
               file_name="ESA_WorldCover_10m_2020.tif"):
        return r.mel.LibraryEntry(
            id="g-1", title="ESA_WorldCover_10m_2020",
            nature=r.mel.NATURE_ROUGHNESS, kind=kind,
            file_id=file_id, file_name=file_name)

    def _call(self, mount_rows, entry=None, index_file="ESA2020.txt",
              index_result=None, requested=None, case_link="1", case_sql_error=False):
        index_result = index_result or (
            {"id": "corr-1", "discriminator": r.DISC_FILE_INDEX,
             "display_name": "ESA2020.txt"}, None, [])
        entry = entry or self._entry()

        def fake(db, sql, timeout=120, var_width=None):
            up = " ".join(sql.split()).upper()
            if "FROM DBO.CASE_ENVIRONMENTDATAS" in up:
                return [[case_link]]
            if "FROM DBO.CASES" in up:
                if case_sql_error:
                    raise RuntimeError("cases boom")
                return [["case-1", "工况甲"]]
            if "FROM DBO.SITES" in up:
                return [["site-1", "样例站"]]
            if "FROM DBO.ENVIRONMENTDATA" in up:
                return mount_rows
            if "FROM DBO.GEODATA" in up:
                return [["owner-1"]]
            raise AssertionError(sql)

        kwargs = requested or {}
        with mock.patch.object(r.mel, "resolve_entry", return_value=entry), \
                mock.patch.object(r, "_resolve_index_file", return_value=index_result), \
                mock.patch.object(mw, "_query_rows", side_effect=fake):
            return r.existing_geodata_mount(
                self.DB, "g-1", index_file, "样例站", **kwargs)

    def test_same_source_mount_is_reusable(self):
        out = self._call([["env-1", "corr-1", "10000", "2", "3",
                           "f-rough", "ESA_WorldCover_10m_2020.tif"]])
        self.assertTrue(out["checked"])
        self.assertTrue(out["mounted"])
        self.assertTrue(out["equivalent"])
        self.assertEqual(out["env_id"], "env-1")
        self.assertEqual(out["owner_id"], "owner-1")
        self.assertIn("同源", out["reason"])

    def test_mount_without_case_link_is_not_reused(self):
        # 站点级 EnvironmentData 存在但没挂到本次 Case：跳过后本 Case 仍看不到
        # 粗糙度，不能算「已建好」。
        out = self._call([["env-1", "corr-1", "10000", "2", "3",
                           "f-rough", "ESA_WorldCover_10m_2020.tif"]],
                         case_link="0")
        self.assertTrue(out["mounted"])
        self.assertFalse(out["equivalent"])
        self.assertIn("未挂到本 Case", out["reason"])

    def test_case_link_query_failure_is_not_reused(self):
        out = self._call([], case_sql_error=True)
        self.assertTrue(out["checked"])
        self.assertFalse(out["equivalent"])
        self.assertIn("无法确定本次 Case", out["reason"])

    def test_different_correspondence_file_is_not_reused(self):
        out = self._call([["env-1", "corr-old", "10000", "2", "3",
                           "f-rough", "ESA_WorldCover_10m_2020.tif"]])
        self.assertTrue(out["mounted"])
        self.assertFalse(out["equivalent"])
        self.assertIn("对照表不一致", out["reason"])

    def test_different_unit_or_density_is_not_reused(self):
        out = self._call([["env-1", "corr-1", "3048", "3", "3",
                           "f-rough", "ESA_WorldCover_10m_2020.tif"]])
        self.assertFalse(out["equivalent"])
        self.assertIn("单位不一致", out["reason"])
        self.assertIn("密度不一致", out["reason"])

    def test_unknown_unit_values_do_not_block_reuse(self):
        # 既有行未填单位/密度（NULL）不构成「明确不一致」。
        out = self._call([["env-1", "corr-1", "NULL", "NULL", "3",
                           "f-rough", "ESA_WorldCover_10m_2020.tif"]])
        self.assertTrue(out["equivalent"])

    def test_other_roughness_mount_on_site_is_reported(self):
        # 写者冲突闸门按站点判：站点挂着其它粗糙度文件时，skip 也会被拒。
        # 探测要把这一事实报出来（mounted=False 但 site_has_mount=True）。
        out = self._call([["env-9", "corr-9", "10000", "2", "3",
                           "f-other", "other_roughness.tif"]])
        self.assertTrue(out["checked"])
        self.assertFalse(out["mounted"])
        self.assertFalse(out["equivalent"])
        self.assertTrue(out["site_has_mount"])
        self.assertIn("其它粗糙度挂载", out["reason"])

    def test_ogc_entry_is_out_of_chain_reuse_scope(self):
        out = self._call([], entry=self._entry(kind="ogc", file_id="", file_name=""))
        self.assertTrue(out["checked"])
        self.assertFalse(out["equivalent"])
        self.assertIn("只覆盖文件型", out["reason"])

    def test_file_source_with_index_info_requires_index_file(self):
        out = self._call([], index_file=None)
        self.assertFalse(out["equivalent"])
        self.assertIn("--index-file", out["reason"])

    def test_index_family_mismatch_is_not_reused(self):
        out = self._call(
            [], index_result=({"id": "corr-1",
                               "discriminator": r.DISC_FILE_RGB,
                               "display_name": "RGB2020.txt"}, None, []))
        self.assertFalse(out["equivalent"])
        self.assertIn("期望索引文件族", out["reason"])


if __name__ == "__main__":
    unittest.main()
