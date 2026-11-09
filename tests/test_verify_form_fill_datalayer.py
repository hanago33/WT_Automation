# encoding: utf-8
"""验收工具的静态口径与死代码回归测试（不连库、不写库）。

2b 占位行断言（`cfd_placeholder_checks`）的覆盖边界：这里用 fake `count_fn`
只验证「断言逻辑 + 拼出来的 SQL 形状」，不验证真库上的列名拼写与执行结果——
那是副本库 E2E（`tools/verify_form_fill_datalayer.py` 实跑）的职责。
"""
import inspect
import unittest

from tools import verify_form_fill_datalayer as tool


CFD_IDS = ("aaaaaaaa-0000-0000-0000-000000000001",
           "bbbbbbbb-0000-0000-0000-000000000002")
OUT_IDS = ("11111111-0000-0000-0000-000000000001",
           "22222222-0000-0000-0000-000000000002")
POST_IDS = ("33333333-0000-0000-0000-000000000001",
            "44444444-0000-0000-0000-000000000002")


def plan_of(cfd_ids=CFD_IDS, out_ids=OUT_IDS, post_ids=POST_IDS):
    return {"cfd_ids": list(cfd_ids), "outputs_ids": list(out_ids),
            "post_outputs_ids": list(post_ids)}


def null_shape(columns):
    return " AND ".join("%s IS NULL" % column for column in columns)


class SqlRecorder:
    """记录每条 SQL，并按注入的 respond 决定返回值；不连库。"""

    def __init__(self, respond=None):
        self.sqls = []
        self._respond = respond or (lambda sql: 1)

    def __call__(self, sql):
        self.sqls.append(sql)
        return self._respond(sql)


class TestCfdPlaceholderChecks(unittest.TestCase):
    def test_normal_plan_all_pass_and_one_query_per_object(self):
        rec = SqlRecorder()
        checks = tool.cfd_placeholder_checks(plan_of(), [10, 20], rec)

        self.assertEqual(len(checks), 1 + len(CFD_IDS))
        self.assertTrue(all(ok for _, ok, _ in checks), checks)
        # 每个 CFD 恰好各查一次 CFDOutputs 与 PostCFDOutputs
        self.assertEqual(len(rec.sqls), 2 * len(CFD_IDS))
        for cfd_id, out_id, post_id in zip(CFD_IDS, OUT_IDS, POST_IDS):
            out_sqls = [s for s in rec.sqls
                        if "dbo.CFDOutputs " in s and "CFD_Id=N'%s'" % cfd_id in s]
            post_sqls = [s for s in rec.sqls
                         if "dbo.PostCFDOutputs " in s and "CFD_Id=N'%s'" % cfd_id in s]
            self.assertEqual(len(out_sqls), 1, rec.sqls)
            self.assertEqual(len(post_sqls), 1, rec.sqls)
            self.assertIn("Id=N'%s'" % out_id, out_sqls[0])
            self.assertIn("Id=N'%s'" % post_id, post_sqls[0])

    def test_length_mismatch_fails_pairing_check(self):
        rec = SqlRecorder()
        checks = tool.cfd_placeholder_checks(plan_of(), [10, 20, 30], rec)

        label, ok, detail = checks[0]
        self.assertIn("GUID", label)
        self.assertFalse(ok)
        self.assertIn("directions=3", detail)
        # 配对失败不短路：仍按 zip 逐对象查（与改动前一致，方向是额外的）
        self.assertEqual(len(checks), 1 + len(CFD_IDS))

    def test_overwritten_id_fails_that_object(self):
        rec = SqlRecorder(
            respond=lambda sql: 0 if "Id=N'%s'" % OUT_IDS[1] in sql else 1)
        checks = tool.cfd_placeholder_checks(plan_of(), [10, 20], rec)

        self.assertTrue(checks[1][1], checks[1])
        self.assertFalse(checks[2][1], checks[2])
        self.assertIn("CFDOutputs=0", checks[2][2])
        self.assertIn("PostCFDOutputs=1", checks[2][2])

    def test_extra_cfd_outputs_row_fails(self):
        """「恰 1 行」不是「至少 1 行」：CFDOutputs 回 2 行必须判红。"""
        rec = SqlRecorder(
            respond=lambda sql: 2 if ("dbo.CFDOutputs " in sql
                                      and "CFD_Id=N'%s'" % CFD_IDS[0] in sql) else 1)
        checks = tool.cfd_placeholder_checks(plan_of(), [10, 20], rec)

        self.assertTrue(checks[0][1], checks[0])
        self.assertFalse(checks[1][1], checks[1])
        self.assertIn("CFDOutputs=2", checks[1][2])
        self.assertIn("PostCFDOutputs=1", checks[1][2])
        self.assertTrue(checks[2][1], checks[2])

    def test_extra_post_cfd_outputs_row_fails(self):
        """PostCFDOutputs 侧同样锁「恰 1 行」：回 2 行必须判红。"""
        rec = SqlRecorder(
            respond=lambda sql: 2 if ("dbo.PostCFDOutputs " in sql
                                      and "CFD_Id=N'%s'" % CFD_IDS[1] in sql) else 1)
        checks = tool.cfd_placeholder_checks(plan_of(), [10, 20], rec)

        self.assertTrue(checks[1][1], checks[1])
        self.assertFalse(checks[2][1], checks[2])
        self.assertIn("CFDOutputs=1", checks[2][2])
        self.assertIn("PostCFDOutputs=2", checks[2][2])

    def test_non_null_result_columns_fail(self):
        """只有完整「NULL 形状」的查询返回 0，其余返回 1 ⇒ 断言确实把 NULL 谓词送进了 SQL。

        反过来读：若生产 SQL 少写/漏写任一 NULL 列，fake 会回 1，本断言就会变绿，
        这个测试随即变红（变异自检里删一列即由此捕获）。
        """
        def respond(sql):
            columns = (tool.CFD_OUTPUTS_NULL_COLUMNS if "dbo.CFDOutputs " in sql
                       else tool.POST_CFD_OUTPUTS_NULL_COLUMNS)
            return 0 if null_shape(columns) in sql else 1

        checks = tool.cfd_placeholder_checks(plan_of(), [10, 20], SqlRecorder(respond))
        self.assertTrue(checks[0][1], checks[0])
        for label, ok, detail in checks[1:]:
            self.assertFalse(ok, (label, detail))

    def test_sql_shape_carries_keys_status_and_all_null_columns(self):
        rec = SqlRecorder()
        tool.cfd_placeholder_checks(plan_of(), [10, 20], rec)

        out_sql = next(s for s in rec.sqls if "dbo.CFDOutputs " in s)
        post_sql = next(s for s in rec.sqls if "dbo.PostCFDOutputs " in s)
        for sql, key_id in ((out_sql, OUT_IDS[0]), (post_sql, POST_IDS[0])):
            self.assertIn("CFD_Id=N'%s'" % CFD_IDS[0], sql)
            self.assertIn("Id=N'%s'" % key_id, sql)
            self.assertIn("ExecutionStatus=0", sql)
            self.assertIn("SELECT COUNT(*)", sql)

        for column in tool.CFD_OUTPUTS_NULL_COLUMNS:
            self.assertIn("%s IS NULL" % column, out_sql)
        self.assertEqual(out_sql.count("IS NULL"), len(tool.CFD_OUTPUTS_NULL_COLUMNS))
        for column in tool.POST_CFD_OUTPUTS_NULL_COLUMNS:
            self.assertIn("%s IS NULL" % column, post_sql)
        self.assertEqual(post_sql.count("IS NULL"), len(tool.POST_CFD_OUTPUTS_NULL_COLUMNS))
        # PostCFDOutputs 只有 5 个结果列，不能顺带抄上 CFDOutputs 独有的列
        for column in ("Mesh", "Convergence", "AutoConvergenceStep"):
            self.assertNotIn(column, post_sql)

    def test_empty_plan_keeps_previous_behavior(self):
        rec = SqlRecorder()
        checks = tool.cfd_placeholder_checks({}, [], rec)
        self.assertEqual(len(checks), 1)
        self.assertTrue(checks[0][1])
        self.assertEqual(rec.sqls, [])

        rec = SqlRecorder()
        checks = tool.cfd_placeholder_checks({}, [10], rec)
        self.assertEqual(len(checks), 1)
        self.assertFalse(checks[0][1])
        self.assertEqual(rec.sqls, [])

        rec = SqlRecorder()
        checks = tool.cfd_placeholder_checks(plan_of([], [], []), [], rec)
        self.assertTrue(checks[0][1])
        self.assertEqual(rec.sqls, [])

    def test_none_plan_does_not_raise(self):
        checks = tool.cfd_placeholder_checks(None, [10], SqlRecorder())
        self.assertEqual(len(checks), 1)
        self.assertFalse(checks[0][1])


class TestVerifyFormFillStaticContract(unittest.TestCase):
    def test_wroutputs_is_object_state_not_computation_result(self):
        """WROutputs 是对象附属表，不能再被「结果表零增量」误判为回归。"""
        self.assertNotIn("WROutputs", tool.RESULT_TABLES)
        attached = dict(tool.ATTACHED_COUNTS)
        self.assertIn("WROutputs", attached)
        self.assertIn("WRAnalysis_Id={id}", attached["WROutputs"])
        self.assertIn("WRAWTType", attached)
        self.assertIn("WRAAnalysis_Id={id}", attached["WRAWTType"])

    def test_report_has_no_dead_observation_channel(self):
        """恒空 observations 与 observe() 都不再留在报告/源码里。"""
        source = inspect.getsource(tool.main)
        self.assertNotIn("observations", source)
        self.assertNotIn("def observe(", source)

    def test_null_column_lists_are_single_sourced(self):
        """8 列 / 5 列清单逐列钉死，且只有常量一份；main() 里不许再内联 NULL 谓词。"""
        self.assertEqual(
            tool.CFD_OUTPUTS_NULL_COLUMNS,
            ("Mesh", "Convergence", "Date", "Hour_Start",
             "Global_Duration", "Computation_Duration",
             "ErrorCode", "AutoConvergenceStep"))
        self.assertEqual(
            tool.POST_CFD_OUTPUTS_NULL_COLUMNS,
            ("Date", "Hour_Start", "Global_Duration",
             "Computation_Duration", "ErrorCode"))
        source = inspect.getsource(tool.main)
        self.assertIn("cfd_placeholder_checks(", source)
        self.assertNotIn("Mesh IS NULL", source)
        self.assertNotIn("AutoConvergenceStep", source)


if __name__ == "__main__":
    unittest.main()
