# encoding: utf-8
"""mup_terrain_import 的站点地形挂载测试（--mount-stream / --mount-site）。

纯函数 + 假库：不连库、不写库、不触 GUI/计算/HASP。

挂载行形态与列值口径取自 2026-11-05 生产库只读取证
（99_synthesis/2026-11-05-formfill-d1d2-remodel-zcode.md §1.3 + 本轮 FOR JSON 全列转储）：
金样 = DEMO 站 323235aa / 工况 WT ea368c7f / EnvironmentData 378c4759
（Unit=10000=米、Tags_SerializedValue=空串、Density/ValueInformation/
CorrespondenceFile_Id/ParentName/AttributName=NULL、X/Y/ZOffset=0、UseRasterization=0）
/ DataSource f3cc611e（MTDSiteEnvironmentOgcStreamDataSource -> OgcStream e57b962b
= NASADEM30m = oro:NASADEM）。
"""
import importlib.util
import inspect
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_terrain_import as t        # noqa: E402
import mup_weather_import as mw       # noqa: E402

SITE_DEMO = "323235aa-bc89-45cd-9c3a-6757e3a1f469"
CASE_DEMO = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
ENV_GOLDEN = "378c4759-85d6-40fb-8540-513938ce9772"
DS_GOLDEN = "f3cc611e-7502-436f-bf78-fd824617e43a"
STREAM_NASADEM = "e57b962b-92c0-49ca-b008-604a3c9f352a"
STREAM_SRTM30 = "36ff4451-7f1b-449c-83d4-cf8409753e91"
STREAM_SRTM90 = "18912e2f-f0db-4d96-bdb8-cc239149bd72"
ROUGH_STREAM = "6f4e5bf9-2fd9-40e3-8542-b143e0398397"

DB = "MUPLocalDb_terrain_mount_qoder_verify"
NULL = t.NULL_SENTINEL
ZERO = "0.000000000000000e+000"          # sqlcmd 对 float 0 的渲染

# 金样地形流目录（生产实测 3 条 orography）
ORO_STREAMS = [
    [STREAM_NASADEM, "oro:NASADEM", "NASADEM30m"],
    [STREAM_SRTM30, "oro:SRTM_1arcSec", "SRTM30m"],
    [STREAM_SRTM90, "oro:SRTM_3arcSec", "SRTM90m_Meteodyn"],
]
ROUGH_STREAMS = [[ROUGH_STREAM, "rough:WC10_2021", "ESA10m_2021"]]

# dbo.GeoData 目录条目（列序同 mup_environment_library.scan_db 的 SELECT）
GEO_ORO_OGC = ["g-oro-ogc", "NASADEM30m", "1", "", "", "0", "MTDGeoDataOGC", "",
               STREAM_NASADEM, "", "", "", "oro:NASADEM", "NASADEM30m", "0", ""]
GEO_ORO_FILE = ["g-oro-file", "TILE_A", "1", "tile_a.tif", "5", "4531", "MTDGeoDataFile",
                "file-oro-1", "", r"DATAFILES\OROGRAPHY\tile_a.tif", "tile_a.tif",
                "MTDFileOrography", "", "", "999", ""]

# _verify_stream 读回的骨架行（列序必须与该函数的 SELECT 列序一致）
GOLD_ENV_ROW = ["10000", t.DISC_ENV_OROGRAPHY, SITE_DEMO, "0",
                "NULL", "NULL", "NULL", "NULL", "NULL", ZERO, ZERO, ZERO, "0", "0"]

# 假库路由标记（取各函数 SQL 里的唯一片段，_verify_stream 的在前）
M_ENV_ROW = "SELECT Unit, Discriminator, Parent_Id, FileOrderIndex"
M_DS_ROW = ("SELECT Discriminator, ISNULL(File_Id,'NULL'), "
            "ISNULL(DataSource.TopographyStream_Id,'NULL')")
M_ORPHAN = "SELECT (SELECT COUNT(*) FROM dbo.DataSource d WHERE d.Id"
M_PEER = "GROUP BY Discriminator"
M_SNAP = "ISNULL(CAST([Id] AS nvarchar(max))"
M_EXIST = "SELECT Id FROM dbo.EnvironmentData WHERE Parent_Id"
M_ORDERS = "SELECT Id, ISNULL(FileOrderIndex,0) FROM dbo.EnvironmentData WHERE Parent_Id"
M_RET_DS = "FROM dbo.DataSource WHERE EnvironmentData_Id"
M_CED = "FROM dbo.Case_EnvironmentDatas WHERE EnvironmentDataId"
M_SITES = "FROM dbo.Sites WHERE Name"
M_CASES = "FROM dbo.Cases WHERE Parent_Id"
M_ORO = "FROM dbo.OgcStream WHERE Discriminator=" + t._lit(t.DISC_OGC_OROGRAPHY)
M_ROUGH = "FROM dbo.OgcStream WHERE Discriminator=" + t._lit(t.DISC_OGC_ROUGHNESS)
M_GEODATA = "FROM dbo.GeoData g"


def fake_db(rows_by_marker):
    """按 SQL 片段路由的假 _query_rows；命中不了就报错（不静默回空列表）。"""
    def _fake(db, sql, timeout=120, var_width=None):
        for marker, out in rows_by_marker.items():
            if marker in sql:
                return out(sql) if callable(out) else out
        raise AssertionError("假库没有为这段 SQL 准备数据:\n" + sql)
    return _fake


def cases_rows(all_rows):
    """假 dbo.Cases：带 --case 的查询含 'AND (Id='，据此按选择器过滤行。"""
    def _select(sql):
        if "AND (Id=" not in sql:
            return all_rows
        return [r for r in all_rows if ("'" + r[1] + "'") in sql or ("'" + r[0] + "'") in sql]
    return _select


BASE_ROWS = {
    M_ENV_ROW: [GOLD_ENV_ROW],
    M_DS_ROW: [[t.DISC_DS_OGC, "NULL", STREAM_NASADEM, "new-env"]],
    M_ORPHAN: [["0", "0", "0", "0", "0"]],
    M_PEER: [[t.DISC_ENV_OROGRAPHY, "1"], [t.DISC_ENV_ROUGHNESS_DB, "1"]],
    M_SITES: [[SITE_DEMO, "DEMO"]],
    M_CASES: [[CASE_DEMO, "WT"]],
    M_ORO: ORO_STREAMS,
    M_ROUGH: ROUGH_STREAMS,
    M_GEODATA: [GEO_ORO_OGC, GEO_ORO_FILE],
    M_EXIST: [],                                    # 默认：站点还没有地形挂载
    M_RET_DS: [],
    M_CED: [[CASE_DEMO]],
}


def sspec(**kw):
    base = dict(site="DEMO", stream="NASADEM30m")
    base.update(kw)
    return t.StreamMountSpec(**base)


def gold_plan(**kw):
    spec = kw.pop("spec", None) or sspec()
    return t.StreamMountPlan(
        spec=spec, env_id="new-env", ds_id="new-ds", site_id=SITE_DEMO, site_name="DEMO",
        case_id=CASE_DEMO, case_name="WT", ogc_stream_id=STREAM_NASADEM,
        ogc_idogc="oro:NASADEM", ogc_display_name="NASADEM30m", **kw)


class TestStreamMountPlan(unittest.TestCase):
    def test_chinese_site_name_resolves_with_hex_name_branch(self):
        """批次B：流挂载按名解析的站点名是用户可输中文文本，Name 分支走 _sql_text
        （hex）——这是 excel 链 terrain 步退出码 7「站点不存在：ExcelP0样例站」的根因
        修复点；Id 分支维持 _lit（GUID 通道）。"""
        captured: list[str] = []

        def fake(db, sql, timeout=120, var_width=None):
            captured.append(sql)
            for marker, out in BASE_ROWS.items():
                if marker in sql:
                    return out
            raise AssertionError("假库没有为这段 SQL 准备数据:\n" + sql)

        with mock.patch.object(mw, "_query_rows", side_effect=fake):
            out = t.build_stream_mount_plan(sspec(site="样例站"), DB)
        self.assertTrue(out.ok, out.message)
        sites_sql = next(s for s in captured if "FROM dbo.Sites WHERE Name" in s)
        self.assertIn("WHERE Name=CONVERT(nvarchar(max), 0x%s)"
                      % "样例站".encode("utf-16-le").hex().upper(), sites_sql)
        # 非 ASCII 选择器不带 Id 分支（N'中文' 在 GBK stdin 通道会改写甚至吞引号
        # 炸批次，实测 Msg 105；这是 excel 链 terrain 步退出码 7 的根因修复点）
        self.assertNotIn(" OR Id=", sites_sql)

    def test_three_row_plan_matches_golden_shape(self):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            out = t.build_stream_mount_plan(sspec(), DB)
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan"]
        self.assertEqual(plan["site_id"], SITE_DEMO)
        self.assertEqual(plan["case_id"], CASE_DEMO)
        self.assertEqual(plan["ogc_stream_id"], STREAM_NASADEM)
        self.assertEqual(plan["ogc_idogc"], "oro:NASADEM")
        self.assertEqual(plan["ogc_display_name"], "NASADEM30m")
        # 表单口径：单位=米（10000，唯一观测值）、FileOrderIndex=0、UseRasterization=0
        self.assertEqual(plan["form_values"],
                         {"Unit": 10000, "FileOrderIndex": 0, "UseRasterization": 0})
        sql = out.data["plan_obj"].sql
        self.assertEqual(sql.count("INSERT INTO"), 3)
        self.assertEqual(sql.count("DELETE FROM"), 0)
        self.assertNotIn("UPDATE dbo.Sites", sql)        # 流挂载不联动投影（最小 3 行）
        self.assertNotIn("UPDATE dbo.Cases", sql)
        self.assertIn("N'MTDSiteOrographyData'", sql)
        self.assertIn("N'MTDSiteEnvironmentOgcStreamDataSource'", sql)
        # 骨架行逐列：Unit=10000 / ParentName=NULL / Tags=N'' / 其余 NULL / 偏移 0
        self.assertIn(",10000,NULL,N'',0,NULL,NULL,NULL,N'MTDSiteOrographyData',NULL,", sql)
        self.assertIn(",0,0,0,0);", sql)
        self.assertIn(",NULL," + t._lit(STREAM_NASADEM) + ",", sql)     # DS: File_Id=NULL
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("SET XACT_ABORT ON", sql)
        self.assertIn("COMMIT", sql)

    def test_fk_order_children_after_parents_then_reverse_in_rollback(self):
        """写入序 父->子（ENV -> DS -> CED），回滚序 子->父（CED -> DS -> ENV）。"""
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            sql = t.build_stream_mount_plan(sspec(), DB).data["plan_obj"].sql
            rb = t.build_stream_mount_plan(sspec(), DB).data["plan_obj"].rollback_sql
        self.assertLess(sql.index("INSERT INTO dbo.EnvironmentData"),
                        sql.index("INSERT INTO dbo.DataSource"))
        self.assertLess(sql.index("INSERT INTO dbo.DataSource"),
                        sql.index("INSERT INTO dbo.Case_EnvironmentDatas"))
        self.assertLess(rb.index("DELETE FROM dbo.Case_EnvironmentDatas"),
                        rb.index("DELETE FROM dbo.DataSource"))
        self.assertLess(rb.index("DELETE FROM dbo.DataSource"),
                        rb.index("DELETE FROM dbo.EnvironmentData"))
        # Parent_Id 是 CASCADE 外键：绝不许出现删站点行的语句
        self.assertNotIn("DELETE FROM dbo.Sites", rb)
        self.assertNotIn("DELETE FROM dbo.Cases", rb)
        self.assertEqual(rb.count("DELETE FROM dbo.EnvironmentData"), 1)

    def test_stream_accepts_three_spellings(self):
        for text, want_id in (("NASADEM30m", STREAM_NASADEM),
                              ("oro:NASADEM", STREAM_NASADEM),
                              ("NASADEM", STREAM_NASADEM),
                              ("SRTM30m", STREAM_SRTM30),
                              ("oro:SRTM_3arcSec", STREAM_SRTM90)):
            with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
                out = t.build_stream_mount_plan(sspec(stream=text), DB)
            self.assertTrue(out.ok, "%s -> %s" % (text, out.message))
            self.assertEqual(out.data["plan"]["ogc_stream_id"], want_id)

    def test_roughness_stream_is_refused_fail_closed(self):
        """粗糙度流（8 条 rough:*）不属本入口：INPUT 拒绝并指路 mup_roughness_import。"""
        for text in ("ESA10m_2021", "rough:WC10_2021"):
            with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
                out = t.build_stream_mount_plan(sspec(stream=text), DB)
            self.assertEqual(out.code, t.ImportCode.INPUT, text)
            self.assertEqual(out.exit_code(), 2)
            self.assertIn("mup_roughness_import", out.message)
            self.assertIn(t.DISC_OGC_ROUGHNESS, out.message)
        # 裸名（无 oro: 前缀的粗糙度源名）在地形目录里查不到：PRECONDITION，绝不悄悄挂错域
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            out = t.build_stream_mount_plan(sspec(stream="WC10_2021"), DB)
        self.assertEqual(out.code, t.ImportCode.PRECONDITION)
        self.assertIn("oro:NASADEM", out.message)

    def test_unknown_stream_lists_available_orography_streams(self):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            out = t.build_stream_mount_plan(sspec(stream="oro:NOPE"), DB)
        self.assertEqual(out.code, t.ImportCode.PRECONDITION)
        self.assertEqual(out.exit_code(), 7)
        self.assertIn("oro:NASADEM", out.message)

    def test_no_orography_streams_is_precondition(self):
        rows = dict(BASE_ROWS)
        rows[M_ORO] = []
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(), DB)
        self.assertEqual(out.code, t.ImportCode.PRECONDITION)

    def test_unit_constant_is_meter_only(self):
        """本轮 Unit 固定 10000（米）：别的值 fail-closed 拒（金样只有这一个观测值）。"""
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            out = t.build_stream_mount_plan(sspec(unit=3048), DB)
        self.assertEqual(out.code, t.ImportCode.INPUT)
        self.assertIn("10000", out.issues[0].message)
        self.assertEqual(len(out.issues), 1)

    def test_spec_validate_rejects_blank_inputs(self):
        self.assertEqual(sspec().validate(), [])
        bad = t.StreamMountSpec(site="", stream="", unit=1, use_rasterization=7)
        self.assertEqual(len(bad.validate()), 4)
        self.assertEqual({i.code for i in bad.validate()}, {t.ImportCode.INPUT})

    def test_missing_site_is_precondition_not_conflict(self):
        rows = dict(BASE_ROWS)
        rows[M_SITES] = []
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(), DB)
        self.assertEqual(out.code, t.ImportCode.PRECONDITION)
        self.assertEqual(out.exit_code(), 7)

    def test_ambiguous_site_name_asked_for_id(self):
        rows = dict(BASE_ROWS)
        rows[M_SITES] = [[SITE_DEMO, "DEMO"], ["other-site", "DEMO"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(), DB)
        self.assertEqual(out.code, t.ImportCode.INPUT)

    def test_site_without_case_is_precondition(self):
        rows = dict(BASE_ROWS)
        rows[M_CASES] = []
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(), DB)
        self.assertEqual(out.code, t.ImportCode.PRECONDITION)
        self.assertIn("Case_EnvironmentDatas", out.message)

    def test_multiple_cases_require_explicit_case_selector(self):
        rows = dict(BASE_ROWS)
        rows[M_CASES] = cases_rows([[CASE_DEMO, "WT"], ["other-case", "WT2"]])
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            blocked = t.build_stream_mount_plan(sspec(), DB)
            self.assertEqual(blocked.code, t.ImportCode.INPUT)
            by_name = t.build_stream_mount_plan(sspec(case="WT2"), DB)
            by_id = t.build_stream_mount_plan(sspec(case="other-case"), DB)
        self.assertTrue(by_name.ok, by_name.message)
        self.assertEqual(by_name.data["plan"]["case_name"], "WT2")
        self.assertEqual(by_id.data["plan"]["case_id"], "other-case")

    def test_unknown_case_selector_is_precondition(self):
        rows = dict(BASE_ROWS)
        rows[M_CASES] = cases_rows([[CASE_DEMO, "WT"]])
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(case="NOPE"), DB)
        self.assertEqual(out.code, t.ImportCode.PRECONDITION)
        self.assertIn("NOPE", out.message)

    def test_existing_mount_is_conflict_and_replace_is_opt_in(self):
        rows = dict(BASE_ROWS)
        rows[M_EXIST] = [[ENV_GOLDEN]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(), DB)
        self.assertEqual(out.code, t.ImportCode.CONFLICT)
        self.assertEqual(out.exit_code(), 6)
        self.assertIn("--replace", out.message)
        self.assertIn("--stack", out.message)      # 叠加的出路必须写进拒绝信息
        self.assertIn(ENV_GOLDEN, out.message)

    def test_stack_adds_second_layer_without_deleting_existing_rows(self):
        """--stack：在既有 1 行之外**再挂一层**（新 env + DS + CED），绝不删既有行。

        厂商口径（05 期问题 2）：实测地形与在线地形同时挂载、实测在上/在线在下。
        库结构上一层 = 一行 EnvironmentData（DataSource 是 1:N，EnvironmentData_Id 无唯一约束）。
        """
        rows = dict(BASE_ROWS)
        rows[M_EXIST] = [[ENV_GOLDEN]]
        rows[M_ORDERS] = [[ENV_GOLDEN, "0"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(stack=True, file_order_index=1), DB)
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan_obj"]
        self.assertEqual(plan.sql.count("DELETE FROM"), 0)         # 既有层一行都不删
        self.assertEqual(plan.sql.count("INSERT INTO"), 3)        # 新层三行
        self.assertEqual(plan.sql.count("INSERT INTO dbo.EnvironmentData"), 1)
        # FileOrderIndex 是骨架行第 5 列、第 5 个值（列序见 _env_skeleton_insert）
        self.assertIn(",10000,NULL,N'',1,NULL,NULL,NULL,N'MTDSiteOrographyData',NULL,", plan.sql)
        self.assertEqual(out.data["plan"]["replaced"], [])
        self.assertTrue(out.data["plan"]["stack"])
        self.assertEqual(out.data["plan"]["form_values"]["FileOrderIndex"], 1)
        # 回滚只撤新三行；既有行的快照没有进来（它从未被动过）
        self.assertEqual(plan.rollback_sql.count("INSERT INTO"), 0)
        self.assertEqual(plan.rollback_sql.count("DELETE FROM"), 3)

    def test_stack_order_conflict_is_input_unless_allowed(self):
        """默认拒绝与既有层同 FileOrderIndex（同序叠加无意义）；显式放行才可叠。"""
        rows = dict(BASE_ROWS)
        rows[M_EXIST] = [[ENV_GOLDEN]]
        rows[M_ORDERS] = [[ENV_GOLDEN, "0"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            blocked = t.build_stream_mount_plan(sspec(stack=True, file_order_index=0), DB)
            allowed = t.build_stream_mount_plan(
                sspec(stack=True, file_order_index=0, allow_duplicate_order=True), DB)
        self.assertEqual(blocked.code, t.ImportCode.INPUT)
        self.assertIn("--allow-duplicate-order", blocked.message)
        self.assertTrue(allowed.ok, allowed.message)

    def test_replace_and_stack_are_mutually_exclusive(self):
        rows = dict(BASE_ROWS)
        rows[M_EXIST] = [[ENV_GOLDEN]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(replace=True, stack=True), DB)
        self.assertEqual(out.code, t.ImportCode.INPUT)
        self.assertIn("互斥", " ".join(i.message for i in out.issues))

    def test_stack_without_existing_rows_also_works(self):
        """站点空着时 --stack 与普通挂载等价（新三行），不因 stack 多拦一道。"""
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            out = t.build_stream_mount_plan(sspec(stack=True, file_order_index=1), DB)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(out.data["plan_obj"].sql.count("INSERT INTO"), 3)

    def test_replace_retires_old_three_rows_and_restores_them_on_rollback(self):
        rows = dict(BASE_ROWS)
        rows[M_EXIST] = [[ENV_GOLDEN]]
        rows[M_SNAP] = [[ENV_GOLDEN, "10000", NULL, "", "0", NULL, NULL, NULL,
                         t.DISC_ENV_OROGRAPHY, NULL, SITE_DEMO, "0", "0", "0", "0", "0"]]
        rows[M_RET_DS] = [[DS_GOLDEN, t.DISC_DS_OGC, "", STREAM_NASADEM]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(replace=True), DB)
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan_obj"]
        self.assertEqual(plan.sql.count("DELETE FROM"), 3)     # 旧三行先摘
        self.assertEqual(plan.sql.count("INSERT INTO"), 3)     # 新三行后写
        self.assertLess(plan.sql.index("DELETE FROM dbo.EnvironmentData"),
                        plan.sql.index("INSERT INTO dbo.EnvironmentData"))
        rb = plan.rollback_sql
        self.assertEqual(rb.count("INSERT INTO"), 3)
        self.assertIn(ENV_GOLDEN, rb)
        self.assertIn(DS_GOLDEN, rb)
        # 还原序即依赖序：ENV -> DS -> CED；NULL 列必须还原成 NULL 关键字而不是 N'NULL'
        self.assertLess(rb.index("INSERT INTO dbo.EnvironmentData"),
                        rb.index("INSERT INTO dbo.DataSource"))
        self.assertLess(rb.index("INSERT INTO dbo.DataSource"),
                        rb.index("INSERT INTO dbo.Case_EnvironmentDatas"))
        self.assertNotIn("N'NULL'", rb)
        self.assertIn("N'',", rb)                              # Tags_SerializedValue 空串
        self.assertEqual(out.data["plan"]["replaced"][0]["environment_data_id"], ENV_GOLDEN)

    def test_replace_refused_when_retired_row_has_unknown_columns(self):
        """旧行带 MesoMicro/稳定性等非地形列 -> 回滚还原不了 -> fail-closed 拒绝让位。"""
        rows = dict(BASE_ROWS)
        rows[M_EXIST] = [[ENV_GOLDEN]]
        rows[M_SNAP] = [[ENV_GOLDEN, "10000", NULL, "", "0", NULL, NULL, NULL,
                         t.DISC_ENV_OROGRAPHY, NULL, SITE_DEMO, "0", "0", "0", "0", "3"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(replace=True), DB)
        self.assertEqual(out.code, t.ImportCode.INPUT)
        self.assertIn("无法安全让位还原", out.message)

    def test_replace_retires_all_data_sources_of_one_env(self):
        """一个 ENV 挂 2+ 条 DataSource：快照/删除/回滚都必须覆盖全部子行。

        旧缺陷只取 ds[0]，第二条既不删也不进回滚 → 删 ENV 触发 FK，整事务失败。
        """
        rows = dict(BASE_ROWS)
        rows[M_EXIST] = [[ENV_GOLDEN]]
        rows[M_SNAP] = [[ENV_GOLDEN, "10000", NULL, "", "0", NULL, NULL, NULL,
                         t.DISC_ENV_OROGRAPHY, NULL, SITE_DEMO, "0", "0", "0", "0", "0"]]
        ds_a, ds_b = "ds-old-a", "ds-old-b"
        rows[M_RET_DS] = [[ds_a, t.DISC_DS_OGC, "", STREAM_NASADEM],
                          [ds_b, t.DISC_DS_FILE, "file-old", ""]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(replace=True), DB)
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan_obj"]
        self.assertEqual(len(plan.retired[0]["data_sources"]), 2)
        self.assertIn(ds_a, plan.sql)
        self.assertIn(ds_b, plan.sql)
        self.assertEqual(plan.sql.count("DELETE FROM dbo.DataSource"), 2)
        # 回滚按逆序恢复：ENV 先、两条 DS 逆序（b → a）、最后 CED
        rb = plan.rollback_sql
        self.assertEqual(rb.count("INSERT INTO dbo.DataSource"), 2)
        self.assertLess(rb.index("INSERT INTO dbo.EnvironmentData"),
                        rb.index("INSERT INTO dbo.DataSource"))
        self.assertLess(rb.index(ds_b), rb.index(ds_a))
        self.assertLess(rb.index(ds_a), rb.index("INSERT INTO dbo.Case_EnvironmentDatas"))
        # 第二条是文件型子行：File_Id 保留、TopographyStream_Id 还原成 NULL 关键字
        self.assertIn("N'file-old'", rb)
        self.assertNotIn("N'NULL'", rb)

    def test_replace_fails_closed_when_retired_env_has_no_data_source(self):
        """0 条 DataSource 属异常形态：不猜缺失子行，明确失败并指出该 ENV。"""
        rows = dict(BASE_ROWS)
        rows[M_EXIST] = [[ENV_GOLDEN]]
        rows[M_SNAP] = [[ENV_GOLDEN, "10000", NULL, "", "0", NULL, NULL, NULL,
                         t.DISC_ENV_OROGRAPHY, NULL, SITE_DEMO, "0", "0", "0", "0", "0"]]
        rows[M_RET_DS] = []
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t.build_stream_mount_plan(sspec(replace=True), DB)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, t.ImportCode.INPUT)
        self.assertIn(ENV_GOLDEN, out.message)
        self.assertIn("没有 DataSource", out.message)
        self.assertIn("人工检查", out.message)

    def test_snapshot_column_count_must_match(self):
        rows = dict(BASE_ROWS)
        rows[M_SNAP] = [[ENV_GOLDEN, "10000"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            snap, err = t._snapshot_env_row(DB, ENV_GOLDEN)
        self.assertEqual(snap, {})
        self.assertEqual(err.code, t.ImportCode.DB_GUARD)

    def test_db_read_failure_is_db_guard_not_empty_plan(self):
        def boom(db, sql, timeout=120, var_width=None):
            if M_SITES in sql:
                raise RuntimeError("sqlcmd: login failed")
            return fake_db(BASE_ROWS)(db, sql)
        with mock.patch.object(mw, "_query_rows", side_effect=boom):
            out = t.build_stream_mount_plan(sspec(), DB)
        self.assertEqual(out.code, t.ImportCode.DB_GUARD)
        self.assertEqual(out.exit_code(), 4)


class TestStreamMountVerify(unittest.TestCase):
    def _rows(self):
        return dict(BASE_ROWS)

    def test_verify_uses_shared_sql_null_sentinel(self):
        """P2-C：TopographyStream_Id 的 NULL 在 SELECT 内收敛到 SQL_NULL_SENTINEL。"""
        captured: list[str] = []
        routed = fake_db(self._rows())

        def recording(db, sql, timeout=120, var_width=None):
            captured.append(sql)
            return routed(db, sql, timeout, var_width)

        with mock.patch.object(mw, "_query_rows", side_effect=recording):
            out = t._verify_stream(DB, gold_plan())
        self.assertTrue(out.ok, out.data)
        ds_sql = next(sql for sql in captured if "FROM dbo.DataSource WHERE Id" in sql)
        self.assertIn("ISNULL(DataSource.TopographyStream_Id,'"
                      + t.SQL_NULL_SENTINEL + "')", ds_sql)
        self.assertEqual(t.SQL_NULL_SENTINEL, "NULL")

    def test_verify_passes_on_golden_shape(self):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(self._rows())):
            out = t._verify_stream(DB, gold_plan())
        self.assertTrue(out.ok, out.data)
        self.assertEqual(out.data["warnings"], [])

    def test_verify_catches_wrong_unit(self):
        rows = self._rows()
        env = list(GOLD_ENV_ROW)
        env[0] = "3048"                          # Unit 被写错（英尺）
        rows[M_ENV_ROW] = [env]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t._verify_stream(DB, gold_plan())
        self.assertFalse(out.ok)
        self.assertEqual(out.code, t.ImportCode.VERIFY)
        self.assertIn("EnvironmentData.Unit", str(out.data["checks"]))

    def test_verify_catches_correspondence_file_leak(self):
        """地形骨架行的 CorrespondenceFile_Id 必须 NULL（那是粗糙度表单专用列）。"""
        rows = self._rows()
        env = list(GOLD_ENV_ROW)
        env[4] = "some-file-id"
        rows[M_ENV_ROW] = [env]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t._verify_stream(DB, gold_plan())
        self.assertFalse(out.ok)
        self.assertIn("CorrespondenceFile_Id", str(out.data["checks"]))

    def test_verify_catches_null_tags_serialized_value(self):
        """金样 Tags_SerializedValue 是空串 N''；NULL（DATALENGTH=-1）必须判失败。"""
        rows = self._rows()
        env = list(GOLD_ENV_ROW)
        env[13] = "-1"
        rows[M_ENV_ROW] = [env]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t._verify_stream(DB, gold_plan())
        self.assertFalse(out.ok)
        self.assertIn("TagsLen", str(out.data["checks"]))

    def test_verify_catches_missing_ced_row(self):
        rows = self._rows()
        rows[M_CED] = []
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t._verify_stream(DB, gold_plan())
        self.assertFalse(out.ok)
        self.assertIn("Case_EnvironmentDatas", str(out.data["checks"]))

    def test_verify_catches_fk_orphan(self):
        rows = self._rows()
        rows[M_ORPHAN] = [["1", "0", "0", "0", "0"]]     # DataSource -> OgcStream 孤儿
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t._verify_stream(DB, gold_plan())
        self.assertFalse(out.ok)
        self.assertIn("FK_orphans", str(out.data["checks"]))

    def test_verify_accepts_stacked_second_orography_row(self):
        """多层叠加（实测在上 / 在线在下）：同站点 2 行地形是合法终态，不再是冲突。"""
        rows = self._rows()
        rows[M_PEER] = [[t.DISC_ENV_OROGRAPHY, "2"], [t.DISC_ENV_ROUGHNESS_DB, "1"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t._verify_stream(DB, gold_plan(spec=sspec(stack=True)))
        self.assertTrue(out.ok, out.data)
        peer_check = next(c for c in out.data["checks"]
                          if c.get("target") == "peer_with_roughness")
        self.assertEqual(peer_check["orography_rows"], 2)

    def test_verify_fails_when_site_has_no_orography_row(self):
        """校验仍是 fail-closed：站点一行地形都数不到 → VERIFY（不是「恰好 1 行」）。"""
        rows = self._rows()
        rows[M_PEER] = [[t.DISC_ENV_ROUGHNESS_DB, "1"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = t._verify_stream(DB, gold_plan())
        self.assertFalse(out.ok)
        self.assertEqual(out.code, t.ImportCode.VERIFY)
        self.assertIn("peer_with_roughness", str(out.data["checks"]))

    def test_missing_roughness_peer_warns_unless_required(self):
        """与粗糙度并列：默认只告警（首挂站点不该被兄弟类目卡住），--require-peer 才致命。"""
        rows = self._rows()
        rows[M_PEER] = [[t.DISC_ENV_OROGRAPHY, "1"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            loose = t._verify_stream(DB, gold_plan())
            strict = t._verify_stream(DB, gold_plan(spec=sspec(require_peer=True)))
        self.assertTrue(loose.ok, loose.data)
        self.assertTrue(any("粗糙度" in w for w in loose.data["warnings"]), loose.data)
        self.assertFalse(strict.ok)
        self.assertEqual(strict.code, t.ImportCode.VERIFY)


class TestStreamMountApplyAndGuards(unittest.TestCase):
    def test_run_refuses_prod_db_without_flag(self):
        out = t.run_stream_mount(sspec(), "MUPLocalDb", apply=True)
        self.assertEqual(out.code, t.ImportCode.DB_GUARD)
        self.assertEqual(out.exit_code(), 4)

    def test_run_refuses_lowercase_prod_db(self):
        """SQL Server 库名不分大小写：muplocaldb 也必须拦（回归 P1 旁路）。"""
        out = t.run_stream_mount(sspec(), "muplocaldb", apply=True)
        self.assertEqual(out.code, t.ImportCode.DB_GUARD)
        self.assertEqual(t.apply_stream_plan("muplocaldb", gold_plan()).code,
                         t.ImportCode.DB_GUARD)

    def test_run_refuses_non_whitelisted_db(self):
        for name in ("MUPLocalDb_terrain_poc", "randomdb", "MUPLocalDb_backup"):
            self.assertEqual(t.run_stream_mount(sspec(), name, apply=True).code,
                             t.ImportCode.DB_GUARD, name)
            self.assertEqual(t.apply_stream_plan(name, gold_plan()).code,
                             t.ImportCode.DB_GUARD, name)

    def test_dry_run_writes_artifacts_and_never_touches_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)), \
                    mock.patch.object(mw, "_run_sql", side_effect=AssertionError("不该写库")):
                out = t.run_stream_mount(sspec(), DB, apply=False, out_dir=Path(tmp) / "out")
            self.assertTrue(out.ok, out.message)
            work = Path(out.data["out_dir"])
            for name in ("plan.json", "apply.sql", "rollback.sql"):
                self.assertTrue((work / name).is_file(), name)
            payload = json.loads((work / "plan.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["plan"]["ogc_display_name"], "NASADEM30m")
            self.assertIn("零 Vault", payload["note"])
            self.assertEqual(len(payload["spec"]), 11)   # StreamMountSpec 字段全集（含 geodata/stack）

    def test_apply_writes_single_transaction_then_verifies(self):
        calls = []

        def fake_run_sql(db, sql, timeout=120, var_width=None):
            calls.append(sql)
            return True, "", ""
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)), \
                mock.patch.object(mw, "_run_sql", side_effect=fake_run_sql), \
                mock.patch("uuid.uuid4", new=lambda: "new-env"):
            out = t.run_stream_mount(sspec(), DB, apply=True,
                                     out_dir=Path(tempfile.mkdtemp()))
        self.assertTrue(out.ok, out.data)
        self.assertEqual(len(calls), 1)
        self.assertIn("BEGIN TRANSACTION", calls[0])
        self.assertIn("SET XACT_ABORT ON", calls[0])
        self.assertEqual(calls[0].count("INSERT INTO"), 3)
        self.assertEqual(out.data["verify"]["checks"][0]["target"], "EnvironmentData")

    def test_apply_auto_rolls_back_when_verify_fails(self):
        calls = []

        def fake_run_sql(db, sql, timeout=120, var_width=None):
            calls.append(sql)
            return True, "", ""
        rows = dict(BASE_ROWS)
        rows[M_ORPHAN] = [["0", "1", "0", "0", "0"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)), \
                mock.patch.object(mw, "_run_sql", side_effect=fake_run_sql):
            out = t.run_stream_mount(sspec(), DB, apply=True,
                                     out_dir=Path(tempfile.mkdtemp()))
        self.assertFalse(out.ok)
        self.assertEqual(out.code, t.ImportCode.VERIFY)
        self.assertEqual(len(calls), 2)                    # 写 + 自动回滚
        self.assertIn("DELETE FROM dbo.Case_EnvironmentDatas", calls[1])
        self.assertTrue(out.data["auto_rollback"]["ok"])
        # P1-1/P2-1：已执行的 DB 回滚必须带 executed 标记并提升到顶层，
        # 否则编排器会把本段当成「未回滚」再跑一次还原 INSERT。
        self.assertTrue(out.data["db_rollback"]["executed"])
        self.assertTrue(out.data["db_rollback"]["ok"])

    def test_write_failure_reports_rollback_hint(self):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)), \
                mock.patch.object(mw, "_run_sql", return_value=(False, "", "boom")):
            out = t.apply_stream_plan(DB, gold_plan())
        self.assertEqual(out.code, t.ImportCode.DB_WRITE)
        self.assertIn("rollback.sql", str(out.data["rollback_hint"]))

    def test_stream_mount_path_writes_no_files_and_no_vault(self):
        """红线：流挂载零 Vault / 零文件写入（地形数据在 Geoserver 侧）。"""
        src = "".join(inspect.getsource(fn) for fn in (
            t.build_stream_mount_plan, t.apply_stream_plan, t.run_stream_mount))
        for forbidden in ("shutil", "vault_root", "copyfile", "md5", "GeoTiff", "write_bytes"):
            self.assertNotIn(forbidden, src, forbidden)
        self.assertIn("零 Vault", src)
        self.assertIn("零 Vault", src)


class TestRoughnessPeerFamily(unittest.TestCase):
    """P1-2：--require-peer 的「并列粗糙度」判定必须两族一起认。

    粗糙度挂载行有两族（族表唯一口径 = mup_environment_library.ROUGHNESS_ENV_DISCRIMINATORS）：
    基类 MTDSiteRoughnessData（文件型源、无对照表）+ 带对照表子类
    MTDSiteRoughnessDataWithDatabase（OGC/Index 口径）。旧判据只认子类且要求「恰好 1 行」：
    文件型基类行 ⇒ 假失败（--require-peer 把已写好的地形行自动回滚）；
    多层叠加的 2 行 ⇒ 同样假失败。
    """

    def _verify(self, peer_rows, **spec_kw):
        """peer 假库按 SQL 里**真的**判别值列表过滤（模拟 DB 的过滤语义）：

        旧口径的 peer SQL 只列了带对照表子类 ⇒ 文件型基类行根本不会出现在结果里，
        假库必须跟着 SQL 过滤，才能如实复现旧缺陷。
        """
        rows = dict(BASE_ROWS)
        rows[M_PEER] = lambda sql: [[d, c] for d, c in peer_rows if t._lit(d) in sql]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            return t._verify_stream(DB, gold_plan(spec=sspec(**spec_kw)))

    def _peer_check(self, out):
        return [c for c in out.data["checks"]
                if c.get("target") == "peer_with_roughness"][0]

    def test_base_class_roughness_row_counts_as_peer(self):
        out = self._verify([[t.DISC_ENV_OROGRAPHY, "1"], [t.DISC_ENV_ROUGHNESS, "1"]])
        self.assertTrue(out.ok, out.data)
        self.assertEqual(out.data["warnings"], [])
        self.assertEqual(self._peer_check(out)["roughness_rows"], 1)

    def test_require_peer_accepts_base_class_row(self):
        """基类行在库里时 --require-peer 必须放行（旧口径在这里假失败并自动回滚）。"""
        out = self._verify([[t.DISC_ENV_OROGRAPHY, "1"], [t.DISC_ENV_ROUGHNESS, "1"]],
                           require_peer=True)
        self.assertTrue(out.ok, out.data)
        self.assertEqual(out.data["warnings"], [])

    def test_require_peer_still_fails_without_any_roughness_row(self):
        out = self._verify([[t.DISC_ENV_OROGRAPHY, "1"]], require_peer=True)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, t.ImportCode.VERIFY)
        self.assertTrue(any(c.get("reason") == "--require-peer"
                            for c in out.data["checks"]))

    def test_stacked_roughness_rows_still_count_as_peer(self):
        """多层叠加（stack）后站点有 2 行粗糙度：旧口径「恰好 1 行」会假失败。"""
        out = self._verify([[t.DISC_ENV_OROGRAPHY, "1"], [t.DISC_ENV_ROUGHNESS_DB, "2"]])
        self.assertTrue(out.ok, out.data)
        self.assertEqual(out.data["warnings"], [])
        self.assertEqual(self._peer_check(out)["roughness_rows"], 2)

    def test_peer_query_covers_both_roughness_discriminators(self):
        captured = []
        base_fake = fake_db(BASE_ROWS)

        def _fake(db, sql, timeout=120, var_width=None):
            captured.append(sql)
            return base_fake(db, sql, timeout=timeout, var_width=var_width)

        with mock.patch.object(mw, "_query_rows", side_effect=_fake):
            t._verify_stream(DB, gold_plan())
        peer_sql = next(s for s in captured if "GROUP BY Discriminator" in s)
        self.assertIn(t._lit(t.DISC_ENV_ROUGHNESS) + ",", peer_sql)
        self.assertIn(t._lit(t.DISC_ENV_ROUGHNESS_DB), peer_sql)


class TestGeodataMount(unittest.TestCase):
    """资料库扫描/选择：--mount-geodata 指向 dbo.GeoData（OGC 或已登记文件）。"""

    def _build(self, **kw):
        base = dict(site="DEMO", stream="")
        base.update(kw)
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
            return t.build_stream_mount_plan(t.StreamMountSpec(**base), DB)

    def test_mount_geodata_ogc_entry_uses_stream_data_source(self):
        out = self._build(geodata="g-oro-ogc")
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan"]
        self.assertEqual(plan["source_kind"], "ogc")
        self.assertEqual(plan["ogc_stream_id"], STREAM_NASADEM)
        self.assertEqual(plan["geodata_title"], "NASADEM30m")
        sql = out.data["plan_obj"].sql
        self.assertIn(t.DISC_DS_OGC, sql)
        self.assertNotIn(t.DISC_DS_FILE, sql)

    def test_mount_geodata_file_entry_uses_file_data_source(self):
        out = self._build(geodata="TILE_A")
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan"]
        self.assertEqual(plan["source_kind"], "file")
        self.assertEqual(plan["data_file_id"], "file-oro-1")
        self.assertEqual(plan["data_file_discriminator"], "MTDFileOrography")
        self.assertEqual(plan["ogc_stream_id"], "")
        sql = out.data["plan_obj"].sql
        self.assertIn(t.DISC_DS_FILE, sql)
        self.assertIn("file-oro-1", sql)
        self.assertNotIn(t.DISC_DS_OGC, sql)
        # 文件型 DataSource：File_Id 有值、TopographyStream_Id 必须 NULL
        self.assertIn(f"{t._lit(t.DISC_DS_FILE)},{t._lit('file-oro-1')},NULL", sql)

    def test_verify_accepts_file_data_source(self):
        out = self._build(geodata="TILE_A")
        plan = out.data["plan_obj"]
        rows = dict(BASE_ROWS)
        rows[M_DS_ROW] = [[t.DISC_DS_FILE, "file-oro-1", "NULL", plan.env_id]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            ver = t._verify_stream(DB, plan)
        self.assertTrue(ver.ok, ver.data)

    def test_verify_rejects_stream_data_source_for_file_plan(self):
        out = self._build(geodata="TILE_A")
        plan = out.data["plan_obj"]
        rows = dict(BASE_ROWS)
        rows[M_DS_ROW] = [[t.DISC_DS_OGC, "NULL", STREAM_NASADEM, plan.env_id]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            ver = t._verify_stream(DB, plan)
        self.assertFalse(ver.ok)
        self.assertIn("DataSource.Discriminator", str(ver.data["checks"]))

    def test_mount_geodata_unknown_title_is_precondition(self):
        out = self._build(geodata="NO_SUCH_TILE")
        self.assertEqual(out.code, t.ImportCode.PRECONDITION)
        self.assertIn("TILE_A", out.message)

    def test_cli_rejects_stream_and_geodata_together(self):
        args = t._build_parser().parse_args(
            ["--db", DB, "--site", "DEMO",
             "--mount-stream", "NASADEM30m", "--mount-geodata", "TILE_A"])
        out = t.dispatch(args)
        self.assertEqual(out.code, t.ImportCode.INPUT)
        self.assertIn("互斥", out.message)

    def test_cli_rejects_file_import_flags_with_mount_geodata(self):
        args = t._build_parser().parse_args(
            ["--db", DB, "--site", "DEMO", "--mount-geodata", "TILE_A",
             "--tif", "x.tif"])
        out = t.dispatch(args)
        self.assertEqual(out.code, t.ImportCode.INPUT)
        self.assertIn("--tif", out.message)

    def test_cli_dry_run_writes_plan_and_never_touches_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = t._build_parser().parse_args(
                ["--db", DB, "--site", "DEMO", "--mount-geodata", "TILE_A",
                 "--out-dir", str(Path(tmp) / "out")])
            with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)), \
                    mock.patch.object(mw, "_run_sql",
                                      side_effect=AssertionError("dry-run 不能写库")):
                out = t.dispatch(args)
            self.assertTrue(out.ok, out.message)
            work = Path(out.data["out_dir"])
            payload = json.loads((work / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["plan"]["source_kind"], "file")
        self.assertEqual(payload["plan"]["data_file_id"], "file-oro-1")

    def test_payload_note_follows_source_kind(self):
        """回归 F1：plan.json 的 note 必须**按来源分支**，不许把文件型来源写成 OGC 流。

        2026-11-23 W2 e2e 发现：--mount-geodata 指向已登记文件条目（source_kind=file）
        时，载荷 note 仍写「地形数据来自 Geoserver OGC 流」——文件在 dbo.Files 里，
        不在 Geoserver 侧，说明与事实不符（写库本身正确，仅文案错）。
        """
        cases = (
            ("g-oro-ogc", "ogc", "Geoserver OGC 流", "已登记的 GeoData 文件条目"),
            ("TILE_A", "file", "已登记的 GeoData 文件条目", "Geoserver OGC 流"),
        )
        for geodata, kind, expect, forbid in cases:
            with self.subTest(geodata=geodata):
                with tempfile.TemporaryDirectory() as tmp:
                    args = t._build_parser().parse_args(
                        ["--db", DB, "--site", "DEMO", "--mount-geodata", geodata,
                         "--out-dir", str(Path(tmp) / "out")])
                    with mock.patch.object(mw, "_query_rows",
                                           side_effect=fake_db(BASE_ROWS)), \
                            mock.patch.object(mw, "_run_sql",
                                              side_effect=AssertionError("dry-run 不能写库")):
                        out = t.dispatch(args)
                    self.assertTrue(out.ok, out.message)
                    work = Path(out.data["out_dir"])
                    payload = json.loads((work / "plan.json").read_text(encoding="utf-8"))
                self.assertEqual(payload["plan"]["source_kind"], kind)
                self.assertIn(expect, payload["note"])
                self.assertNotIn(forbid, payload["note"])


def _load_tif_helper():
    """复用 tests/test_terrain_import.py 的合成 GeoTIFF 生成器（不重复发明）。"""
    path = Path(__file__).with_name("test_terrain_import.py")
    spec = importlib.util.spec_from_file_location("terrain_tif_factory", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod._write_tif


def site_fake(env_rows, cases=None, mount_skeleton_rows=None):
    """--tif + --site 路径的假库：站点有/无地形骨架行两种形态。"""
    rows = {
        "FROM DBO.GEODATA WHERE TITLE": [],
        "FROM DBO.FILES WHERE PATH": [],
        "MUPUSEROBJECT": [["owner-1"]],
        "FROM DBO.SITES WHERE": [["site-1", "DEMO", 38560818.0, 3164215.0, 8000.0, "NULL"]],
        "FROM DBO.ENVIRONMENTDATA WHERE PARENT_ID": env_rows,
        "MTDSITEENVIRONMENTFILEDATASOURCE": [],
        "MTDSITEENVIRONMENTOGCSTREAMDATASOURCE": [],
        "FROM DBO.CASES WHERE PARENT_ID": cases if cases is not None
        else [["case-1", "WT", 38560818.0, 3164215.0]],
    }
    rows.update(mount_skeleton_rows or {})

    def _query(db, sql):
        s = sql.upper()
        for marker, out in rows.items():
            if marker in s:
                return out
        raise AssertionError("未预期的查询: " + sql)
    return _query


class TestMountSiteSkeleton(unittest.TestCase):
    """--mount-site：站点缺地形骨架行时同事务自建，再走原文件挂载。"""

    def _meta(self, tmp):
        write_tif = _load_tif_helper()
        p = write_tif(Path(tmp) / "s.tif", width=4, height=4, tie=(43550906.0, 5144221.0))
        return t.parse_geotiff(p).data["meta_obj"]

    def test_missing_skeleton_without_flag_still_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            with mock.patch.object(t.mw, "_query_rows", side_effect=site_fake([])):
                out = t.build_plan(t.TerrainSpec(terrain_name="S"), meta, DB, site="DEMO")
            self.assertEqual(out.code, t.ImportCode.INPUT)
            self.assertIn("--mount-site", out.message)      # 给出可操作的出路

    def test_mount_site_creates_skeleton_in_same_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            with mock.patch.object(t.mw, "_query_rows", side_effect=site_fake([])):
                out = t.build_plan(t.TerrainSpec(terrain_name="S"), meta, DB, site="DEMO",
                                   mount_site=True)
            self.assertTrue(out.ok, out.message)
            plan = out.data["plan_obj"]
            self.assertTrue(plan.site.created_env)
            self.assertEqual(plan.site.env_unit, t.UNIT_METER)
            self.assertEqual(plan.site.mount_case_id, "case-1")
            sql = plan.sql
            # 文件两行 + 骨架 ENV + 文件 DS + CED = 5 条 INSERT，且 FK 序合法
            self.assertEqual(sql.count("INSERT INTO"), 5)
            self.assertIn("INSERT INTO dbo.EnvironmentData", sql)
            self.assertIn(",10000,NULL,N'',0,NULL,NULL,NULL,N'MTDSiteOrographyData',NULL,", sql)
            self.assertLess(sql.index("INSERT INTO dbo.EnvironmentData"),
                            sql.index("INSERT INTO dbo.DataSource (Id,Discriminator"))
            self.assertLess(sql.index("INSERT INTO dbo.DataSource (Id,Discriminator"),
                            sql.index("INSERT INTO dbo.Case_EnvironmentDatas"))
            rb = plan.rollback_sql
            self.assertIn("DELETE FROM dbo.Case_EnvironmentDatas", rb)
            self.assertIn("DELETE FROM dbo.EnvironmentData", rb)
            self.assertLess(rb.index("DELETE FROM dbo.Case_EnvironmentDatas"),
                            rb.index("DELETE FROM dbo.DataSource"))
            self.assertLess(rb.index("DELETE FROM dbo.DataSource"),
                            rb.index("DELETE FROM dbo.EnvironmentData"))
            # 地形两行删除仍排在站点行之后（DataSource.File_Id -> Files 的 FK）
            self.assertLess(rb.index("DELETE FROM dbo.EnvironmentData"),
                            rb.index("DELETE FROM dbo.GeoData"))
            self.assertNotIn("DELETE FROM dbo.Sites", rb)

    def test_tif_mount_never_relocates_site_or_case_center(self):
        """2026-11-16 用户报「WT 坐标偏差」的回归：地形挂载只写投影。

        旧实现无条件 `UPDATE dbo.Sites SET Projection=…, CenterX=<DEM bbox 中心>,
        CenterY=…` 并逐工况改 `dbo.Cases` 的中心，把 mup_site_import 按项目范围
        推导的原点替换成 DEM 四角中心 → 绘图区被推出内圆计算域。
        中心归 mup_site_import 所有；本入口只读快照，写后校验它没变。
        """
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            with mock.patch.object(t.mw, "_query_rows", side_effect=site_fake([["env-1"]])):
                out = t.build_plan(t.TerrainSpec(terrain_name="S"), meta, DB, site="DEMO")
            self.assertTrue(out.ok, out.message)
            plan = out.data["plan_obj"]
            sql = plan.sql
            self.assertIn("UPDATE dbo.Sites SET Projection=", sql)
            self.assertNotIn("CenterX", sql)                 # 站点中心不得被挂载重定位
            self.assertNotIn("CenterY", sql)
            self.assertNotIn("UPDATE dbo.Cases", sql)        # 工况中心同样不归本入口
            self.assertNotIn("CenterX", plan.rollback_sql)
            self.assertNotIn("CenterY", plan.rollback_sql)
            # 快照只用于「未改动」校验，且值来自库里的站点行
            self.assertAlmostEqual(plan.site.center_old_x, 38560818.0)
            self.assertAlmostEqual(plan.site.center_old_y, 3164215.0)

    def test_skeleton_row_present_behaves_exactly_as_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            with mock.patch.object(t.mw, "_query_rows", side_effect=site_fake([["env-1"]])):
                out = t.build_plan(t.TerrainSpec(terrain_name="S"), meta, DB, site="DEMO",
                                   mount_site=True)
            self.assertTrue(out.ok, out.message)
            plan = out.data["plan_obj"]
            self.assertFalse(plan.site.created_env)
            self.assertEqual(plan.site.env_id, "env-1")
            sql = plan.sql
            self.assertEqual(sql.count("INSERT INTO dbo.EnvironmentData"), 0)
            self.assertEqual(sql.count("INSERT INTO dbo.Case_EnvironmentDatas"), 0)
            self.assertEqual(sql.count("INSERT INTO"), 3)     # Files + GeoData + DataSource

    def test_stack_creates_second_skeleton_row_and_keeps_existing(self):
        """--tif --site --mount-site --stack：在既有 env 行之外再建一行，FileOrderIndex 落入 SQL。

        列序断言是位置性的：_env_skeleton_insert 的第 5 列 FileOrderIndex 对第 5 个值
        （`,10000,NULL,N'',<order>,NULL,...`）——只断言「有 INSERT」会漏掉 order 丢包的回归。
        """
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            with mock.patch.object(t.mw, "_query_rows",
                                   side_effect=site_fake([["env-1", "0"]])):
                out = t.build_plan(
                    t.TerrainSpec(terrain_name="S", file_order_index=3, stack=True),
                    meta, DB, site="DEMO", mount_site=True)
            self.assertTrue(out.ok, out.message)
            plan = out.data["plan_obj"]
            self.assertTrue(plan.site.created_env)                  # 叠加一律新建骨架行
            self.assertNotEqual(plan.site.env_id, "env-1")          # 不复用既有行
            self.assertEqual(plan.site.env_file_order_index, 3)
            sql = plan.sql
            self.assertEqual(sql.count("INSERT INTO dbo.EnvironmentData"), 1)
            self.assertEqual(sql.count("DELETE FROM dbo.EnvironmentData"), 0)   # 不删既有层
            self.assertEqual(sql.count("INSERT INTO"), 5)           # 地形两行 + 新层三行
            self.assertIn(",10000,NULL,N'',3,NULL,NULL,NULL,N'MTDSiteOrographyData',NULL,"
                          + t._lit("site-1") + ",0,0,0,0);", sql)
            # 回滚只撤本轮新增（新层 CED/DS/ENV），不含既有 env 的还原 INSERT
            rb = plan.rollback_sql
            self.assertEqual(rb.count("INSERT INTO dbo.EnvironmentData"), 0)
            self.assertLess(rb.index("DELETE FROM dbo.Case_EnvironmentDatas"),
                            rb.index("DELETE FROM dbo.DataSource"))

    def test_tif_stack_requires_mount_site(self):
        """--stack 必须配 --mount-site：叠加层总是新建骨架行，没有它就没有落地路径。"""
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            with mock.patch.object(t.mw, "_query_rows",
                                   side_effect=site_fake([["env-1", "0"]])):
                out = t.build_plan(t.TerrainSpec(terrain_name="S", stack=True),
                                   meta, DB, site="DEMO")
            self.assertEqual(out.code, t.ImportCode.INPUT)
            self.assertIn("--mount-site", out.message)

    def test_tif_stack_order_conflict_rejected_unless_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            with mock.patch.object(t.mw, "_query_rows",
                                   side_effect=site_fake([["env-1", "0"]])):
                blocked = t.build_plan(
                    t.TerrainSpec(terrain_name="S", stack=True),
                    meta, DB, site="DEMO", mount_site=True)
                allowed = t.build_plan(
                    t.TerrainSpec(terrain_name="S", stack=True, allow_duplicate_order=True),
                    meta, DB, site="DEMO", mount_site=True)
        self.assertEqual(blocked.code, t.ImportCode.INPUT)
        self.assertIn("--allow-duplicate-order", blocked.message)
        self.assertTrue(allowed.ok, allowed.message)

    def test_non_stack_multiple_layers_still_refused_with_stack_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            with mock.patch.object(t.mw, "_query_rows",
                                   side_effect=site_fake([["env-1", "0"], ["env-2", "1"]])):
                out = t.build_plan(t.TerrainSpec(terrain_name="S"), meta, DB, site="DEMO",
                                   mount_site=True)
        self.assertEqual(out.code, t.ImportCode.INPUT)
        self.assertIn("--stack", out.message)

    def test_mount_site_multiple_cases_requires_case(self):
        rows = {"FROM DBO.CASES WHERE PARENT_ID": [["case-1", "WT", 1.0, 2.0],
                                                   ["case-2", "WT2", 3.0, 4.0]]}
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            fake = site_fake([], mount_skeleton_rows=rows)
            with mock.patch.object(t.mw, "_query_rows", side_effect=fake):
                blocked = t.build_plan(t.TerrainSpec(terrain_name="S"), meta, DB,
                                       site="DEMO", mount_site=True)
            self.assertEqual(blocked.code, t.ImportCode.INPUT)
            self.assertIn("--case", blocked.message)

    def test_verify_checks_created_skeleton_rows(self):
        """首挂自建骨架后，写后校验必须数到新 ENV 骨架行与新 Case_EnvironmentDatas 行。"""
        vault = Path(tempfile.mkdtemp())
        (vault / "p").write_bytes(b"x")            # vault_rel_path="p"
        digest = hashlib.md5(b"x").digest()
        mount = t.SiteMount(site_selector="DEMO", site_id="site-1", site_name="DEMO",
                            env_id="env-new", ds_id="ds-new", projection_wkt="PROJCS[X]",
                            projection_old=None, center_old_x=1.0, center_old_y=2.0,
                            created_env=True, mount_case_id="case-1")
        meta = mock.MagicMock()
        meta.md5, meta.size_bytes = digest, 1
        plan = t.WritePlan(spec=t.TerrainSpec(terrain_name="S"), meta=meta,
                           file_id="f-1", geodata_id="g-1", display_name="s.tif",
                           vault_rel_path="p", footprint="{}", epsg=4531, owner_id="o",
                           site=mount)
        # 金样行形状（P0-5 同族收口后）：未使用的裸文本列（Path/DisplayName/Title/
        # FileName/Description）已从 verify SELECT 删除，判等证据走第一查询的 0/1 列。
        files_row = [["0", "1", "NULL", "NULL", "NULL", "NULL",
                      t.DISC_FILE_OROGRAPHY] + ["NULL"] * 11]
        geodata_row = [[str(t.FILE_EXTENSION_TIF), str(t.NATURE_OROGRAPHY),
                        "0.0", "0.0", "4531", t.DISC_GEODATA_FILE, "f-1", "NULL", "2",
                        "{}", "o", "o"]]
        routes = [
            # 行数/Hash 校验行 + 4 个文本列库内判等 0/1（批次B：Path/DisplayName/
            # Title/FileName 走 _sql_text_eq，第 8-11 列）。
            ("DATALENGTH(Hash)", [[1, 1, 1, 16, 1, 1, 1, 1, 1, 1, 1]]),
            ("SELECT RemoteStatus, Size", files_row),
            ("SELECT FileExtension, Nature", geodata_row),
            ("SELECT CenterX, CenterY, Projection", [["1", "2", "PROJCS[X]"]]),
            ("AND File_Id=", [["1"]]),                            # 文件 DS 已挂
            ("MTDSiteEnvironmentOgcStreamDataSource", [["0"]]),   # 无让位残留
            ("SELECT Unit, Discriminator, Parent_Id, ISNULL(CorrespondenceFile_Id",
             [["10000", t.DISC_ENV_OROGRAPHY, "site-1", "NULL", "NULL", "0"]]),
            ("SELECT CaseId FROM dbo.Case_EnvironmentDatas", [["case-1"]]),
        ]
        with mock.patch.object(t.mw, "_query_rows", side_effect=fake_db(dict(routes))):
            out = t._verify(DB, plan, vault)
        self.assertTrue(out.ok, out.data)
        self.assertTrue(out.data["site"]["env_skeleton_created"])
        self.assertTrue(out.data["site"]["ced_mount_created"])


class TestCliDispatch(unittest.TestCase):
    def test_new_flags_present(self):
        opts = {a.dest for a in t._build_parser()._actions}
        self.assertLessEqual({"mount_stream", "mount_site", "case", "replace", "require_peer"},
                             opts)
        self.assertNotIn("--tif", [a.option_strings for a in t._build_parser()._actions
                                   if a.dest == "tif"])           # 不再 required
        self.assertFalse([a for a in t._build_parser()._actions if a.dest == "tif"][0].required)

    def test_neither_entry_point_is_input_error(self):
        out = self._capture(["--db", DB])
        self.assertEqual(out["code"], t.ImportCode.INPUT)
        self.assertIn("--mount-stream", out["message"])

    def test_mount_stream_rejects_file_import_flags(self):
        out = self._capture(["--mount-stream", "NASADEM30m", "--site", "DEMO",
                             "--tif", "a.tif", "--db", DB])
        self.assertEqual(out["code"], t.ImportCode.INPUT)
        self.assertIn("--tif", out["message"])

    def test_mount_stream_requires_site(self):
        out = self._capture(["--mount-stream", "NASADEM30m", "--db", DB])
        self.assertEqual(out["code"], t.ImportCode.INPUT)
        self.assertIn("--site", out["message"])

    def test_mount_site_requires_site_with_tif(self):
        out = self._capture(["--tif", "a.tif", "--mount-site", "--db", DB])
        self.assertEqual(out["code"], t.ImportCode.INPUT)

    def test_mount_stream_dry_run_through_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(mw, "_query_rows", side_effect=fake_db(BASE_ROWS)):
                rc, payload = self._capture(["--mount-stream", "NASADEM30m", "--site", "DEMO",
                                             "--case", "WT", "--db", DB, "--json",
                                             "--out-dir", str(Path(tmp) / "o")], raw=True)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["data"]["plan"]["ogc_display_name"], "NASADEM30m")
        self.assertIn("dry-run", payload["message"])

    def test_stack_flags_parse_with_unchanged_defaults(self):
        parser = t._build_parser()
        args = parser.parse_args(["--mount-stream", "NASADEM30m", "--site", "DEMO", "--db", DB,
                                  "--file-order-index", "3", "--stack",
                                  "--allow-duplicate-order"])
        self.assertEqual(args.file_order_index, 3)
        self.assertTrue(args.stack)
        self.assertTrue(args.allow_duplicate_order)
        defaults = parser.parse_args(["--mount-stream", "x", "--site", "y", "--db", DB])
        self.assertEqual(defaults.file_order_index, 0)     # 现网金样全 0
        self.assertFalse(defaults.stack)
        self.assertFalse(defaults.allow_duplicate_order)

    def test_mount_stream_cli_stack_plan_carries_order_index(self):
        """CLI --stack + --file-order-index → 新层骨架行携带该序号，且不删既有行。"""
        rows = dict(BASE_ROWS)
        rows[M_EXIST] = [[ENV_GOLDEN]]
        rows[M_ORDERS] = [[ENV_GOLDEN, "0"]]
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
                rc, payload = self._capture(
                    ["--mount-stream", "NASADEM30m", "--site", "DEMO", "--case", "WT",
                     "--db", DB, "--json", "--file-order-index", "1", "--stack",
                     "--out-dir", str(Path(tmp) / "o")], raw=True)
            self.assertEqual(rc, 0, payload)
            self.assertEqual(payload["data"]["plan"]["form_values"]["FileOrderIndex"], 1)
            self.assertTrue(payload["data"]["plan"]["stack"])
            work = Path(payload["data"]["out_dir"])
            written = json.loads((work / "plan.json").read_text(encoding="utf-8"))
            self.assertTrue(written["spec"]["stack"])
            apply_sql = (work / "apply.sql").read_text(encoding="utf-8")
        self.assertNotIn("DELETE FROM", apply_sql)
        self.assertIn(",10000,NULL,N'',1,", apply_sql)

    def test_tif_stack_without_mount_site_rejected_by_cli(self):
        write_tif = _load_tif_helper()
        with tempfile.TemporaryDirectory() as tmp:
            tif = write_tif(Path(tmp) / "s.tif", width=4, height=4,
                            tie=(43550906.0, 5144221.0))
            out = self._capture(["--tif", str(tif), "--site", "DEMO", "--stack",
                                 "--db", DB, "--out-dir", str(Path(tmp) / "o")])
        self.assertEqual(out["code"], t.ImportCode.INPUT)
        self.assertIn("--mount-site", out["message"])

    def _capture(self, argv, raw=False):
        """跑 main()，返回解析后的 JSON（--json 强制）。"""
        import io
        import contextlib
        buf = io.StringIO()
        if not raw:
            argv = argv + ["--json"]
        with contextlib.redirect_stdout(buf):
            rc = t.main(argv)
        text = buf.getvalue()
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = {"message": text, "code": "not_json"}
        return (rc, payload) if raw else payload


if __name__ == "__main__":
    unittest.main()
