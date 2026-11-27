# encoding: utf-8
"""mup_site_import 单元测试（不连库、不写 Vault、不触发 GUI/HASP）。

覆盖：725 字符官方 WKT 写入、查重、同名 + --replace 从属数据 fail-closed、
Cases 中心联动、回滚脚本（只删本批次、无裸 DELETE）、生产库大小写门禁、
缺省输出目录落到系统临时目录、非 ASCII 站名的代码页无关落库（hex 字面量）。
"""
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_site_import as s
import mup_weather_import as mw

WKT = s.OFFICIAL_WKT_4531
CENTER_X = 43552948.938
CENTER_Y = 5144983.1655
RADIUS = 12691.707


def make_spec(**kwargs):
    fields = dict(name="SITE_UNIT_A", projection_wkt=WKT,
                  center_x=CENTER_X, center_y=CENTER_Y, radius=RADIUS)
    fields.update(kwargs)
    return s.SiteSpec(**fields)


def build(spec=None, responses=None, owner=("owner-id", ""), replace=False):
    # responses 是 _query_rows 的逐次返回：每次返回「行列表」。
    spec = spec or make_spec()
    calls = list(responses if responses is not None else [[]])
    with unittest.mock.patch.object(mw, "_query_rows", side_effect=calls), \
            unittest.mock.patch.object(mw, "_pick_owner", return_value=owner):
        return s.build_plan(spec, "MUPLocalDb_site_verify", replace=replace)


class TestOfficialWkt(unittest.TestCase):
    def test_constant_is_official_725(self):
        self.assertEqual(len(WKT), 725)
        self.assertTrue(WKT.startswith('PROJCS["CGCS2000 / 3-degree Gauss-Kruger zone 43"'))
        self.assertIn('AUTHORITY["EPSG", "4531"]', WKT)
        self.assertTrue(WKT.endswith('AXIS["Northing", NORTH]]'))

    def test_default_path_is_script_local_asset(self):
        self.assertEqual(s.DEFAULT_WKT_PATH.parent, Path(s.__file__).parent)
        self.assertEqual(s.DEFAULT_WKT_PATH.name, "wkt_4531_official.txt")
        self.assertTrue(s.DEFAULT_WKT_PATH.is_file())
        self.assertEqual(s.load_official_wkt(), WKT)

    def test_missing_default_asset_falls_back_to_constant(self):
        with unittest.mock.patch.object(s, "DEFAULT_WKT_PATH", Path("no/such/wkt.txt")):
            self.assertEqual(s.load_official_wkt(), WKT)

    def test_explicit_missing_file_fails_closed(self):
        with self.assertRaises(RuntimeError):
            s.load_official_wkt(Path("no/such/explicit.txt"))


class TestSiteSpecValidate(unittest.TestCase):
    def test_valid_spec_has_no_issues(self):
        self.assertEqual(make_spec().validate(), [])

    def test_zero_radius_is_rejected(self):
        issues = make_spec(radius=0).validate()
        self.assertTrue(any("半径" in i.message for i in issues), [i.message for i in issues])

    def test_zero_center_is_rejected_for_epsg4531(self):
        issues = make_spec(center_x=0.0, center_y=0.0).validate()
        self.assertTrue(any("(0, 0)" in i.message for i in issues), [i.message for i in issues])


class TestEpsgMode(unittest.TestCase):
    """2026-11-27（内网投影错带）：站点投影改为数据驱动 EPSG。

    40 带工程必须写 EPSG:4528（CM 120 / 假东 40500000）的 MUP 目录同款 WKT；
    坐标与带号不一致一律 fail-closed（旧版无条件写 4531，MUP 里绘图框歪斜）。
    """

    def _spec(self, **kwargs):
        fields = dict(name="SITE_ZONE40", epsg=4528,
                      center_x=40533190.0, center_y=5130516.0, radius=8000.0)
        fields.update(kwargs)
        return s.SiteSpec(**fields)

    def test_zone40_epsg_passes_validate(self):
        self.assertEqual(self._spec().validate(), [])

    def test_zone40_plan_writes_zone40_wkt(self):
        res = build(spec=self._spec())
        self.assertTrue(res.ok, res.message)
        sql = res.data["plan_obj"].sql
        self.assertIn('zone 40', sql)
        self.assertIn('PARAMETER["central_meridian", 120]', sql)
        self.assertIn('PARAMETER["false_easting", 40500000]', sql)
        self.assertIn('AUTHORITY["EPSG", "4528"]', sql)
        self.assertNotIn('AUTHORITY["EPSG", "4531"]', sql)

    def test_epsg_beats_conflicting_wkt_file_text(self):
        # epsg 是投影唯一口径：给了 epsg 就按模板生成，覆盖随行带的旧 WKT
        res = build(spec=self._spec(projection_wkt=WKT))
        self.assertTrue(res.ok, res.message)
        sql = res.data["plan_obj"].sql
        self.assertIn('AUTHORITY["EPSG", "4528"]', sql)
        self.assertNotIn('AUTHORITY["EPSG", "4531"]', sql)

    def test_zone_mismatch_between_epsg_and_center_fails_closed(self):
        issues = self._spec(epsg=4531).validate()
        self.assertTrue(any("投影带号与坐标不一致" in i.message for i in issues),
                        [i.message for i in issues])

    def test_unsupported_epsg_is_rejected(self):
        issues = self._spec(epsg=4326).validate()
        self.assertTrue(any("没有内置" in i.message for i in issues),
                        [i.message for i in issues])


class TestBuildPlan(unittest.TestCase):
    def test_duplicate_name_without_replace_conflicts(self):
        res = build(responses=[[["existing-site-id"]]])
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertIn("同名站点已存在", res.message)

    def test_same_name_with_replace_rebuilds(self):
        res = build(responses=[[["old-site-id"]], [["0", "0", "0", "0"]]], replace=True)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertIn("DELETE FROM dbo.Sites WHERE Id=N'old-site-id';", plan.sql)
        self.assertIn("DELETE FROM dbo.Cases WHERE Parent_Id=N'old-site-id';", plan.sql)

    def test_replace_blocked_by_dependent_rows(self):
        res = build(responses=[[["old-site-id"]], [["0", "1", "0", "2"]]], replace=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertIn("case_environment_data=1", res.message)
        self.assertIn("wind_resource_map=2", res.message)
        self.assertNotIn("plan_obj", res.data)  # 阻断时不产出任何可执行计划

    def test_dependency_query_failure_is_closed(self):
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=[["old-site-id"], RuntimeError("boom")]), \
                unittest.mock.patch.object(mw, "_pick_owner", return_value=("owner-id", "")):
            res = s.build_plan(make_spec(), "MUPLocalDb_site_verify", replace=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)

    def test_plan_writes_full_725_wkt(self):
        res = build()
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertIn(mw._sql_literal(WKT), plan.sql)
        self.assertEqual(plan.to_dict()["projection_len"], 725)

    def test_cases_row_mirrors_site_center_and_radius(self):
        res = build()
        plan = res.data["plan_obj"]
        cases_line = next(ln for ln in plan.sql.splitlines() if "INSERT INTO dbo.Cases" in ln)
        self.assertIn(plan.site_id, cases_line)
        self.assertIn(str(CENTER_X), cases_line)
        self.assertIn(str(CENTER_Y), cases_line)
        self.assertIn(str(RADIUS), cases_line)
        self.assertIn(mw._sql_literal(s.DISC_CASE), cases_line)

    def test_default_configuration_inserted(self):
        res = build()
        plan = res.data["plan_obj"]
        self.assertIn(mw._sql_literal(s.DEFAULT_CONFIG_NAME), plan.sql)
        self.assertIn(plan.case_id, plan.sql)

    def test_rollback_only_touches_this_batch(self):
        res = build()
        plan = res.data["plan_obj"]
        deletes = [ln for ln in plan.rollback_sql.splitlines() if "DELETE" in ln]
        self.assertEqual(len(deletes), 3)
        for line in deletes:
            self.assertIn(" WHERE ", line)
        ids = [plan.config_id, plan.case_id, plan.site_id]
        for ident in ids:
            self.assertIn(mw._sql_literal(ident), plan.rollback_sql)
        # 逆序：Configurations -> Cases -> Sites
        self.assertIn("dbo.Configurations", deletes[0])
        self.assertIn("dbo.Cases", deletes[1])
        self.assertIn("dbo.Sites", deletes[2])

    def test_apply_sql_is_single_transaction(self):
        plan = build().data["plan_obj"]
        self.assertEqual(plan.sql.count("BEGIN TRANSACTION"), 1)
        self.assertEqual(plan.sql.count("COMMIT"), 1)
        self.assertIn("SET XACT_ABORT ON", plan.sql)


def hex_text(value):
    """`_sql_text` 对非 ASCII 文本的落库形状（测试自己算一遍，不复用实现）。"""
    return "CONVERT(nvarchar(max), 0x%s)" % value.encode("utf-16-le").hex().upper()


class TestSqlTextHelper(unittest.TestCase):
    """非 ASCII 字面量必须走 UTF-16LE hex：sqlcmd 的 stdin 按控制台代码页（CP936）
    解释批次文本，`N'中文'` 会静默乱码落库；当某个字的 UTF-8 字节让收尾的 `'` 被
    当成双字节字的尾字节时，直接 `Unclosed quotation mark`
    （2026-11-06 端到端首验 + 副本库实测）。
    """

    def test_none_is_sql_null(self):
        self.assertEqual(s._sql_text(None), "NULL")
        self.assertEqual(s._sql_text(""), "N''")

    def test_ascii_keeps_n_literal_with_quote_doubling(self):
        self.assertEqual(s._sql_text("SITE_UNIT_A"), "N'SITE_UNIT_A'")
        self.assertEqual(s._sql_text("it's"), "N'it''s'")

    def test_non_ascii_becomes_utf16le_hex(self):
        self.assertEqual(s._sql_text("站点甲"), hex_text("站点甲"))
        # 非 ASCII 里带单引号也不再需要引号转义：hex 串是纯 ASCII，吞引号无从发生
        lit = s._sql_text("站'")
        self.assertEqual(lit, hex_text("站'"))
        self.assertNotIn("N'", lit)

    def test_wkt_stays_n_literal_because_ascii(self):
        self.assertEqual(s._sql_text(WKT), mw._sql_literal(WKT))


class TestNonAsciiPlan(unittest.TestCase):
    NAME_CN = "中文站点甲"
    DESC_CN = "中文描述"
    CASE_CN = "工况一"

    def _spec(self):
        return make_spec(name=self.NAME_CN, description=self.DESC_CN, case_name=self.CASE_CN)

    def test_write_side_uses_hex_for_every_user_text_column(self):
        res = build(spec=self._spec())
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertIn(hex_text(self.NAME_CN), plan.sql)
        self.assertIn(hex_text(self.DESC_CN), plan.sql)
        self.assertIn(hex_text(self.CASE_CN), plan.sql)
        for raw in (self.NAME_CN, self.DESC_CN, self.CASE_CN):
            self.assertNotIn("N'%s'" % raw, plan.sql)
        # ASCII 面不受影响：GUID / Discriminator 仍是 N'...'
        self.assertIn(mw._sql_literal(s.DISC_SITE), plan.sql)
        self.assertIn(mw._sql_literal(plan.site_id), plan.sql)

    def test_dedupe_where_uses_the_same_hex_literal(self):
        """查重读侧与写值同口径：否则中文站名要么查不到（重复建站），要么与坏值一起错。"""
        spec = self._spec()
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=[[["existing-site-id"]]]) as query, \
                unittest.mock.patch.object(mw, "_pick_owner", return_value=("owner-id", "")):
            res = s.build_plan(spec, "MUPLocalDb_site_verify")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertIn(hex_text(self.NAME_CN), query.call_args[0][1])

    def test_ascii_plan_shape_unchanged(self):
        """ASCII 站名维持 N'...'（既有计划形状零变化，不引入 hex 开销）。"""
        plan = build().data["plan_obj"]
        self.assertIn(mw._sql_literal(make_spec().name), plan.sql)
        self.assertNotIn("CONVERT(nvarchar", plan.sql)


class TestVerifyTextColumns(unittest.TestCase):
    """写后校验：文本列只在库内判等后回 0/1，读回文本本身不算证据（P0-5：裸 Name
    列已删除——站名含 `|` 会把 sqlcmd 的 `|` 分列输出拆成 10 段）。"""

    ROW = ["725", str(CENTER_X), str(CENTER_Y), str(RADIUS), "1", "1"]
    CASE_ROW = [str(CENTER_X), str(CENTER_Y), str(RADIUS)]

    def _verify(self, plan, name_flag="1", desc_flag="1"):
        # 每次 _query_rows 调用返回「行列表」：第一次 1 行 8 列（无裸 Name），第二次
        # Cases 中心 1 行。
        rows = [[self.ROW + [name_flag, desc_flag]], [self.CASE_ROW]]
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=rows) as query:
            res = s._verify("MUPLocalDb_site_verify", plan)
        return res, query

    def test_matching_name_and_description_pass(self):
        res, _ = self._verify(build().data["plan_obj"])
        self.assertTrue(res.ok, res.message)
        self.assertTrue(res.data["checks"]["name_match"])
        self.assertTrue(res.data["checks"]["description_match"])

    def test_mojibake_row_is_caught(self):
        """库里落的是乱码（name 判等 0）→ 校验必须失败，不再报「写后校验通过」。"""
        res, _ = self._verify(build().data["plan_obj"], name_flag="0")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.VERIFY)
        self.assertFalse(res.data["checks"]["name_match"])

    def test_verify_sql_compares_against_hex_for_non_ascii(self):
        plan = build(spec=make_spec(name="中文站点乙")).data["plan_obj"]
        _, query = self._verify(plan)
        self.assertIn(hex_text("中文站点乙"), query.call_args_list[0][0][1])

    def test_verify_sql_has_no_bare_name_column(self):
        """P0-5：verify SELECT 不得再取裸 `Name,` 列（用户可输文本不进 `|` 分列通道）。"""
        plan = build().data["plan_obj"]
        _, query = self._verify(plan)
        sql = query.call_args_list[0][0][1]
        self.assertNotIn("Name,", sql)
        self.assertIn("CASE WHEN Name =", sql)

    def test_pipe_name_does_not_break_verify(self):
        """站名含 `|`（P0-5 实测毒化形状）不再影响读回：判等在库内完成。"""
        plan = build(spec=make_spec(name="站点|乙", case_name="工况|丙")).data["plan_obj"]
        res, _ = self._verify(plan)
        self.assertTrue(res.ok, res.message)

    def test_short_row_is_fail_closed(self):
        """旧形状（列数不足）不得按错位索引继续判。"""
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[self.ROW]):
            res = s._verify("MUPLocalDb_site_verify", build().data["plan_obj"])
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.VERIFY)
        self.assertIn("列数", res.message)

    def test_pipe_split_row_is_fail_closed(self):
        """就算将来再有值把行拆出多余列，列数断言也必须 fail-closed。"""
        split = [self.ROW[:4] + ["站点", "乙", "1", "1", "1", "1"]]  # 10 列
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[split]):
            res = s._verify("MUPLocalDb_site_verify", build().data["plan_obj"])
        self.assertFalse(res.ok)
        self.assertIn("列数", res.message)


class TestGuards(unittest.TestCase):
    def _plan(self):
        return build().data["plan_obj"]

    def test_prod_db_rejected_case_insensitively(self):
        for name in ("MUPLocalDb", "muplocaldb", " MUPLOCALDB "):
            res = s.apply_plan(name, self._plan())
            self.assertFalse(res.ok, name)
            self.assertEqual(res.code, mw.ImportCode.DB_GUARD, name)

    def test_non_whitelisted_copy_db_rejected(self):
        res = s.apply_plan("SomeOtherDb", self._plan())
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)

    def test_guard_blocks_before_any_sql(self):
        with unittest.mock.patch.object(mw, "_run_sql") as run_sql:
            s.apply_plan("muplocaldb", self._plan())
        run_sql.assert_not_called()

    def test_apply_on_copy_db_runs_and_verifies(self):
        ok = mw.ImportResult(True, mw.ImportCode.OK, "ok")
        with unittest.mock.patch.object(mw, "_run_sql", return_value=(True, "", "")) as run_sql, \
                unittest.mock.patch.object(s, "_verify", return_value=ok):
            res = s.apply_plan("MUPLocalDb_site_verify", self._plan())
        self.assertTrue(res.ok)
        run_sql.assert_called_once()

    def _fail_verify(self):
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                               data={"checks": {"name_match": False}})

    def test_verify_failure_executes_rollback(self):
        """P0-5：verify 失败 → 自动执行 rollback.sql，负载带 rollback 与 verify_message。"""
        plan = self._plan()
        with unittest.mock.patch.object(
                mw, "_run_sql",
                side_effect=[(True, "", ""), (True, "(1 rows affected)", "")]) as run_sql, \
                unittest.mock.patch.object(s, "_verify", return_value=self._fail_verify()):
            res = s.apply_plan("MUPLocalDb_site_verify", plan)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.VERIFY)
        self.assertEqual(run_sql.call_count, 2)
        self.assertEqual(run_sql.call_args_list[1][0][1], plan.rollback_sql)
        self.assertTrue(res.data["rollback"]["executed"])
        self.assertTrue(res.data["rollback"]["ok"])
        self.assertEqual(res.data["verify_message"], "写后校验不一致")
        self.assertIn("写后校验失败（写后校验不一致），已自动回滚", res.message)

    def test_rollback_failure_reports_manual_intervention(self):
        plan = self._plan()
        with unittest.mock.patch.object(
                mw, "_run_sql", side_effect=[(True, "", ""), (False, "", "perm denied")]), \
                unittest.mock.patch.object(s, "_verify", return_value=self._fail_verify()):
            res = s.apply_plan("MUPLocalDb_site_verify", plan)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.VERIFY)
        self.assertIn("且自动回滚失败（需人工介入）", res.message)
        self.assertFalse(res.data["rollback"]["ok"])
        self.assertEqual(res.data["rollback"]["error"], "perm denied")
        self.assertEqual(res.data["verify_message"], "写后校验不一致")

    def test_write_failure_surfaces_db_write(self):
        with unittest.mock.patch.object(mw, "_run_sql", return_value=(False, "", "fk violation")):
            res = s.apply_plan("MUPLocalDb_site_verify", self._plan())
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_WRITE)
        self.assertIn("fk violation", res.message)


class TestRun(unittest.TestCase):
    def test_dry_run_default_out_dir_is_temp(self):
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(mw, "_query_rows", return_value=[]), \
                unittest.mock.patch.object(mw, "_pick_owner", return_value=("owner-id", "")), \
                unittest.mock.patch.object(s.tempfile, "gettempdir", return_value=tmp):
            res = s.run(make_spec(), "MUPLocalDb_site_verify", apply=False)
            self.assertTrue(res.ok, res.message)
            out = Path(res.data["out_dir"])
            self.assertEqual(out.name, "mup_site_import")
            self.assertEqual(out.parent, Path(tmp))
            self.assertTrue((out / "apply.sql").is_file())
            self.assertTrue((out / "rollback.sql").is_file())

    def test_run_rejects_prod_before_build(self):
        with unittest.mock.patch.object(mw, "_query_rows") as q:
            res = s.run(make_spec(), "MUPLocalDb", apply=True)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        q.assert_not_called()


if __name__ == "__main__":
    unittest.main()
