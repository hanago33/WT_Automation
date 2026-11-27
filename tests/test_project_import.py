# encoding: utf-8
"""mup_project_import 单元测试（不连库、不写 Vault、不触发 GUI/HASP）。

覆盖：Projects 单行写面、查重、同名 + --replace 从属数据 fail-closed
（ProjectDocuments/ProjectLinkItem 为 NO_ACTION 外键）、从属计数短读/不可解
fail-closed（P3-1）、--replace 计划内事务二次断言（P3-2 TOCTOU）、非 ASCII 工程名
UTF-16LE hex 落库/查重两侧同口径、写后校验三态、回滚脚本（只删本批次、无裸 DELETE）、
生产库大小写门禁、缺省输出目录落到系统临时目录。边界断言：计划里不出现
Sites/Cases/Configurations 写面（那是 mup_site_import 的 owner，两表无外键关联，
取证结论见模块文档）。
"""
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_project_import as p
import mup_weather_import as mw

LAT, LON = 39.9042, 116.4074


def make_spec(**kwargs):
    fields = dict(name="PROJ_UNIT_A", latitude=LAT, longitude=LON)
    fields.update(kwargs)
    return p.ProjectSpec(**fields)


def build(spec=None, responses=None, owner=("owner-id", ""), replace=False):
    # responses 是 _query_rows 的逐次返回：每次返回「行列表」。
    spec = spec or make_spec()
    calls = list(responses if responses is not None else [[]])
    with unittest.mock.patch.object(mw, "_query_rows", side_effect=calls), \
            unittest.mock.patch.object(mw, "_pick_owner", return_value=owner):
        return p.build_plan(spec, "MUPLocalDb_project_verify", replace=replace)


class TestProjectSpecValidate(unittest.TestCase):
    def test_valid_spec_has_no_issues(self):
        self.assertEqual(make_spec().validate(), [])

    def test_empty_name_is_rejected(self):
        issues = make_spec(name="  ").validate()
        self.assertTrue(any("名称" in i.message for i in issues), [i.message for i in issues])

    def test_bad_access_level_is_rejected(self):
        issues = make_spec(access_level=3).validate()
        self.assertTrue(any("访问级别" in i.message for i in issues))

    def test_latitude_out_of_range_is_rejected(self):
        issues = make_spec(latitude=90.5).validate()
        self.assertTrue(any("纬度" in i.message for i in issues))

    def test_longitude_out_of_range_is_rejected(self):
        issues = make_spec(longitude=-180.5).validate()
        self.assertTrue(any("经度" in i.message for i in issues))


class TestBuildPlan(unittest.TestCase):
    def test_duplicate_name_without_replace_conflicts(self):
        res = build(responses=[[["existing-project-id"]]])
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertIn("同名工程已存在", res.message)

    def test_same_name_with_replace_rebuilds(self):
        res = build(responses=[[["old-project-id"]], [["0"]], [["0"]]], replace=True)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertIn("DELETE FROM dbo.Projects WHERE Id=N'old-project-id';", plan.sql)
        self.assertIn("DELETE FROM dbo.ProjectDocuments WHERE Project_Id=N'old-project-id';",
                      plan.sql)
        self.assertIn("DELETE FROM dbo.ProjectLinkItem WHERE Project_Id=N'old-project-id';",
                      plan.sql)

    def test_replace_blocked_by_dependent_rows(self):
        res = build(responses=[[["old-project-id"]], [["3"]], [["0"]]], replace=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertIn("ProjectDocuments=3", res.message)
        self.assertNotIn("plan_obj", res.data)  # 阻断时不产出任何可执行计划

    def test_replace_refusal_reports_both_child_tables(self):
        """2026-11-16 副本库实测形状（2 ProjectDocuments + 2 ProjectLinkItem）：
        两张表都要点名并带计数，退出码 6，且不产出可执行计划。"""
        res = build(responses=[[["old-project-id"]], [["2"]], [["2"]]], replace=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertEqual(res.exit_code(), 6)
        self.assertIn("ProjectDocuments=2", res.message)
        self.assertIn("ProjectLinkItem=2", res.message)
        self.assertNotIn("plan_obj", res.data)

    def test_replace_refused_when_only_link_items_present(self):
        """只有 ProjectLinkItem 有子行（文档 0、链接 2）同样拒绝，且只点名非零的表。"""
        res = build(responses=[[["old-project-id"]], [["0"]], [["2"]]], replace=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertIn("ProjectLinkItem=2", res.message)
        self.assertNotIn("ProjectDocuments=", res.message)

    def test_replace_plan_text_is_pure_ascii(self):
        """计划/回滚文本必须纯 ASCII：批次按 UTF-8 喂 sqlcmd stdin，CP936 控制台会把
        中文字面量改写成乱码（2026-11-16 实测：迟到子行触发 Msg 51000 后报文读回为
        「replace 浜嬪姟鍐呭鏍稿け璐?…」，真实原因对操作者不可读）。中文工程名走 hex，
        THROW 消息只能是 ASCII。"""
        res = build(spec=make_spec(name="中文工程P3"),
                    responses=[[["old-project-id"]], [["0"]], [["0"]]], replace=True)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertTrue(plan.sql.isascii(),
                        [ln for ln in plan.sql.splitlines() if not ln.isascii()])
        self.assertTrue(plan.rollback_sql.isascii())

    def test_short_read_child_counts_fail_closed(self):
        """P3-1：从属计数只回了 1 行（短读）→ fail-closed，不得当成「无从属」放行删库。"""
        res = build(responses=[[["old-project-id"]], [["0"]], []], replace=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("短读", res.message)
        self.assertNotIn("plan_obj", res.data)

    def test_empty_read_child_counts_fail_closed(self):
        """P3-1：子表计数查询整表置空（没回计数行）→ 同样 fail-closed。"""
        res = build(responses=[[["old-project-id"]], []], replace=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertNotIn("plan_obj", res.data)

    def test_child_counts_use_one_query_per_table(self):
        """dotnet 读通道只回第一个结果集（2026-11-27 内网 --replace 实测短读）：
        从属计数必须逐表各查一次，不能把两条 SELECT 合进一批。"""
        with unittest.mock.patch.object(
                mw, "_query_rows",
                side_effect=[[["old-project-id"]], [["0"]], [["0"]]]) as query, \
                unittest.mock.patch.object(mw, "_pick_owner",
                                           return_value=("owner-id", "")):
            res = p.build_plan(make_spec(), "MUPLocalDb_project_verify", replace=True)
        self.assertTrue(res.ok, res.message)
        count_calls = [call[0][1] for call in query.call_args_list
                       if "COUNT(*)" in call[0][1]]
        self.assertEqual(len(count_calls), len(p._CHILD_TABLES))
        for sql, table in zip(count_calls, p._CHILD_TABLES):
            self.assertIn("dbo." + table, sql)
            self.assertEqual(sql.count("SELECT"), 1)

    def test_non_count_child_read_fail_closed(self):
        """P3-1：计数不可解（非计数形状）→ fail-closed（旧行为返 {} 是 fail-open）。"""
        res = build(responses=[[["old-project-id"]], [["not-a-number"]], [["0"]]],
                    replace=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertNotIn("plan_obj", res.data)

    def test_replace_plan_reasserts_child_counts_in_transaction(self):
        """P3-2 TOCTOU：build_plan 测得的 0 从属在 apply 的另一条连接里可能已失效——
        子表 DELETE 前必须有一条**同一事务内**的二次断言（IF EXISTS→THROW），命中即
        终止批并随 XACT_ABORT 整体回滚。"""
        res = build(responses=[[["old-project-id"]], [["0"]], [["0"]]], replace=True)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        for table in ("ProjectDocuments", "ProjectLinkItem"):
            guard = ("IF EXISTS (SELECT 1 FROM dbo.{} WHERE Project_Id=N'old-project-id')"
                     .format(table))
            delete = f"DELETE FROM dbo.{table} WHERE Project_Id=N'old-project-id';"
            self.assertIn(guard, plan.sql, table)
            self.assertIn(delete, plan.sql, table)
            self.assertLess(plan.sql.index(guard), plan.sql.index(delete),
                            "复核断言必须排在对应 DELETE 之前：" + table)
        self.assertEqual(plan.sql.count("THROW 51000"), len(p._CHILD_TABLES))
        # 父行 DELETE 之前两个子表的断言都已就位
        parent_delete = plan.sql.index("DELETE FROM dbo.Projects WHERE Id=N'old-project-id';")
        self.assertLess(plan.sql.rindex("THROW 51000"), parent_delete)
        # 断言与 DELETE 同处一个事务（BEGIN...COMMIT 各一次，复核逃不出去）
        self.assertEqual(plan.sql.count("BEGIN TRANSACTION"), 1)
        self.assertEqual(plan.sql.count("COMMIT"), 1)

    def test_non_ascii_name_writes_utf16_hex_literal(self):
        """中文工程名落库/查重两侧都走 _sql_text（UTF-16LE hex + CONVERT），与控制台
        代码页无关；N'中文' 直写会被 sqlcmd stdin 按 GBK 静默乱码（synthesis 实测）。"""
        spec = make_spec(name="中文工程P3")
        res = build(spec=spec)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        expected = "CONVERT(nvarchar(max), 0x%s)" % "中文工程P3".encode("utf-16-le").hex().upper()
        self.assertIn(expected, plan.sql)
        self.assertNotIn("N'中文工程P3'", plan.sql)
        # 查重读侧同口径（同名库查不到 = 查重失效）
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=[[["existing"]]]) as query, \
                unittest.mock.patch.object(mw, "_pick_owner",
                                           return_value=("owner-id", "")):
            res2 = p.build_plan(spec, "MUPLocalDb_project_verify")
        self.assertFalse(res2.ok)  # 命中同名（查重字面量与写值同口径）
        self.assertIn(expected, query.call_args[0][1])

    def test_ascii_name_keeps_n_literal(self):
        """ASCII 名维持 N'...' 字面量（与既有计划形状兼容，无 hex 开销）。"""
        plan = build().data["plan_obj"]
        self.assertIn(mw._sql_literal(make_spec().name), plan.sql)
        self.assertNotIn("CONVERT(nvarchar", plan.sql)

    def test_dependency_query_failure_is_closed(self):
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=[["old-project-id"], RuntimeError("boom")]), \
                unittest.mock.patch.object(mw, "_pick_owner", return_value=("owner-id", "")):
            res = p.build_plan(make_spec(), "MUPLocalDb_project_verify", replace=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)

    def test_plan_writes_single_projects_row(self):
        res = build()
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        inserts = [ln for ln in plan.sql.splitlines() if "INSERT INTO" in ln]
        self.assertEqual(len(inserts), 1)
        self.assertIn("INSERT INTO dbo.Projects", inserts[0])
        self.assertIn(mw._sql_literal(make_spec().name), inserts[0])
        self.assertIn(str(LAT), inserts[0])
        self.assertIn(str(LON), inserts[0])
        self.assertIn("SYSDATETIME()", inserts[0])  # CreationDate/ModificationDate 均显式写
        self.assertEqual(inserts[0].count("SYSDATETIME()"), 2)
        self.assertIn(mw._sql_literal(plan.owner_id), inserts[0])  # CreatorId
        # 边界：绝不写站点/工况/配置（mup_site_import 的写面）
        for forbidden in ("dbo.Sites", "dbo.Cases", "dbo.Configurations"):
            self.assertNotIn(forbidden, plan.sql)

    def test_plan_does_not_use_discriminator_or_description(self):
        # 取证：Projects 无 Discriminator、无 Description 列，计划不得引用
        plan = build().data["plan_obj"]
        self.assertNotIn("Discriminator", plan.sql)
        self.assertNotIn("Description", plan.sql)

    def test_rollback_only_touches_this_batch(self):
        res = build()
        plan = res.data["plan_obj"]
        deletes = [ln for ln in plan.rollback_sql.splitlines() if "DELETE" in ln]
        self.assertEqual(len(deletes), 1)
        self.assertIn(" WHERE ", deletes[0])
        self.assertIn(mw._sql_literal(plan.project_id), deletes[0])
        self.assertIn("dbo.Projects", deletes[0])

    def test_apply_sql_is_single_transaction(self):
        plan = build().data["plan_obj"]
        self.assertEqual(plan.sql.count("BEGIN TRANSACTION"), 1)
        self.assertEqual(plan.sql.count("COMMIT"), 1)
        self.assertIn("SET XACT_ABORT ON", plan.sql)


class TestVerify(unittest.TestCase):
    def _plan(self):
        return build().data["plan_obj"]

    def test_verify_passes_on_matching_row(self):
        plan = self._plan()
        # P0-5：首列是 Name 的库内判等 0/1（裸 Name 列已删除）
        row = ["1", str(LAT), str(LON), "0", "1", "1", "0", "0"]
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[row]):
            res = p._verify("MUPLocalDb_project_verify", plan)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["project_id"], plan.project_id)

    def test_verify_fails_on_access_mismatch(self):
        plan = self._plan()
        row = ["1", str(LAT), str(LON), "2", "1", "1", "0", "0"]
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[row]):
            res = p._verify("MUPLocalDb_project_verify", plan)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.VERIFY)
        self.assertFalse(res.data["checks"]["access"])

    def test_verify_fails_when_child_rows_appeared(self):
        plan = self._plan()
        row = ["1", str(LAT), str(LON), "0", "1", "1", "1", "0"]
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[row]):
            res = p._verify("MUPLocalDb_project_verify", plan)
        self.assertFalse(res.ok)
        self.assertFalse(res.data["checks"]["project_documents"])

    def test_verify_fails_when_row_missing(self):
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[]):
            res = p._verify("MUPLocalDb_project_verify", self._plan())
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.VERIFY)

    def test_verify_fails_when_name_flag_is_zero(self):
        plan = self._plan()
        row = ["0", str(LAT), str(LON), "0", "1", "1", "0", "0"]
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[row]):
            res = p._verify("MUPLocalDb_project_verify", plan)
        self.assertFalse(res.ok)
        self.assertFalse(res.data["checks"]["name"])

    def test_verify_sql_has_no_bare_name_column(self):
        """P0-5：工程名不再以裸列进 `|` 分列通道，库内判等回 0/1。"""
        plan = build(spec=make_spec(name="工程|丙")).data["plan_obj"]
        with unittest.mock.patch.object(mw, "_query_rows",
                                        return_value=[["1", str(LAT), str(LON), "0", "1", "1", "0", "0"]]) as query:
            res = p._verify("MUPLocalDb_project_verify", plan)
        sql = query.call_args_list[0][0][1]
        self.assertNotIn("Name,", sql)
        self.assertIn("CASE WHEN Name =", sql)
        self.assertTrue(res.ok, res.message)

    def test_pipe_and_quote_name_does_not_break_verify(self):
        """工程名含 `|` 与中文单引号：判等在库内完成，读回形状不受影响。"""
        spec = make_spec(name="工程‘|’丙")
        plan = build(spec=spec).data["plan_obj"]
        row = ["1", str(LAT), str(LON), "0", "1", "1", "0", "0"]
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[row]):
            res = p._verify("MUPLocalDb_project_verify", plan)
        self.assertTrue(res.ok, res.message)


class TestGuards(unittest.TestCase):
    def _plan(self):
        return build().data["plan_obj"]

    def test_prod_db_rejected_case_insensitively(self):
        for name in ("MUPLocalDb", "muplocaldb", " MUPLOCALDB "):
            res = p.apply_plan(name, self._plan())
            self.assertFalse(res.ok, name)
            self.assertEqual(res.code, mw.ImportCode.DB_GUARD, name)

    def test_non_whitelisted_copy_db_rejected(self):
        res = p.apply_plan("SomeOtherDb", self._plan())
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)

    def test_guard_blocks_before_any_sql(self):
        with unittest.mock.patch.object(mw, "_run_sql") as run_sql:
            p.apply_plan("muplocaldb", self._plan())
        run_sql.assert_not_called()

    def test_apply_on_copy_db_runs_and_verifies(self):
        ok = mw.ImportResult(True, mw.ImportCode.OK, "ok")
        with unittest.mock.patch.object(mw, "_run_sql", return_value=(True, "", "")) as run_sql, \
                unittest.mock.patch.object(p, "_verify", return_value=ok):
            res = p.apply_plan("MUPLocalDb_project_verify", self._plan())
        self.assertTrue(res.ok)
        run_sql.assert_called_once()

    def _fail_verify(self):
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                               data={"checks": {"name": False}})

    def test_verify_failure_executes_rollback(self):
        """P0-5：verify 失败 → 自动执行 rollback.sql，负载带 rollback 与 verify_message。"""
        plan = self._plan()
        with unittest.mock.patch.object(
                mw, "_run_sql",
                side_effect=[(True, "", ""), (True, "(1 rows affected)", "")]) as run_sql, \
                unittest.mock.patch.object(p, "_verify", return_value=self._fail_verify()):
            res = p.apply_plan("MUPLocalDb_project_verify", plan)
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
                unittest.mock.patch.object(p, "_verify", return_value=self._fail_verify()):
            res = p.apply_plan("MUPLocalDb_project_verify", plan)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.VERIFY)
        self.assertIn("且自动回滚失败（需人工介入）", res.message)
        self.assertFalse(res.data["rollback"]["ok"])
        self.assertEqual(res.data["rollback"]["error"], "perm denied")
        self.assertEqual(res.data["verify_message"], "写后校验不一致")

    def test_write_failure_surfaces_db_write(self):
        with unittest.mock.patch.object(mw, "_run_sql", return_value=(False, "", "fk violation")):
            res = p.apply_plan("MUPLocalDb_project_verify", self._plan())
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_WRITE)
        self.assertIn("fk violation", res.message)


class TestRun(unittest.TestCase):
    def test_dry_run_default_out_dir_is_temp(self):
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(mw, "_query_rows", return_value=[]), \
                unittest.mock.patch.object(mw, "_pick_owner", return_value=("owner-id", "")), \
                unittest.mock.patch.object(p.tempfile, "gettempdir", return_value=tmp):
            res = p.run(make_spec(), "MUPLocalDb_project_verify", apply=False)
            self.assertTrue(res.ok, res.message)
            out = Path(res.data["out_dir"])
            self.assertEqual(out.name, "mup_project_import")
            self.assertEqual(out.parent, Path(tmp))
            self.assertTrue((out / "apply.sql").is_file())
            self.assertTrue((out / "rollback.sql").is_file())

    def test_run_rejects_prod_before_build(self):
        with unittest.mock.patch.object(mw, "_query_rows") as q:
            res = p.run(make_spec(), "MUPLocalDb", apply=True)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        q.assert_not_called()

    def test_replace_refusal_writes_no_plan_files(self):
        """2026-11-16 副本库实测：--replace 因子行被拒时 out-dir 为空——不落
        plan.json/apply.sql/rollback.sql（不给被拒的操作留可执行计划）。"""
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(
                    mw, "_query_rows",
                    side_effect=[[["old-project-id"]], [["2"]], [["2"]]]), \
                unittest.mock.patch.object(mw, "_pick_owner", return_value=("owner-id", "")):
            res = p.run(make_spec(), "MUPLocalDb_project_verify", apply=True,
                        replace=True, out_dir=Path(tmp))
            self.assertFalse(res.ok)
            self.assertEqual(res.code, mw.ImportCode.CONFLICT)
            self.assertEqual(os.listdir(tmp), [])


if __name__ == "__main__":
    unittest.main()
