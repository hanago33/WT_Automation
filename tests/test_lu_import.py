# encoding: utf-8
"""mup_lu_import 纯函数/计划形状测试（不写库；DB 实测见报告副本库章节）。"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_lu_import as lu
import mup_weather_import as mw


class TestLUDefaults(unittest.TestCase):
    def test_default_item_shape(self):
        items = lu.default_items()
        self.assertEqual(len(items), 42)
        self.assertEqual(sum(1 for i in items if i.value_type == lu.VALUE_TYPE_AEP_DEV_PERCENT), 16)
        self.assertEqual(sum(1 for i in items if i.value_type != lu.VALUE_TYPE_AEP_DEV_PERCENT), 26)
        # 7 个折减组 + 5 个不确定性组（组位置各自从 0 起）
        self.assertEqual(sorted({i.group_position for i in items if i.value_type != 4}), list(range(7)))
        self.assertEqual(sorted({i.group_position for i in items if i.value_type == 4}), list(range(5)))

    def test_default_values_zero_except_computed(self):
        items = lu.default_items(wake_percent=4.5, curtail_percent=1.25)
        computed = [i for i in items if i.is_computed]
        self.assertEqual([(i.value_name, i.value) for i in computed],
                         [("所有风机的尾流效应", 4.5), ("限功率", 1.25)])
        self.assertTrue(all(i.value == 0.0 for i in items if not i.is_computed))

    def test_unnamed_uncertainty_items_editable(self):
        items = lu.default_items()
        unnamed = [i for i in items if i.value_name is None]
        self.assertEqual(len(unnamed), 6)
        self.assertTrue(all(i.is_name_editable for i in unnamed))
        self.assertTrue(all(i.value_type == 4 for i in unnamed))


class TestLUComputation(unittest.TestCase):
    def test_computed_losses_from_production(self):
        spec = lu.LUSpec(analysis="综合1", gross_production=100000.0,
                         production_with_wake=95000.0,
                         production_with_curtailment=99000.0)
        self.assertEqual(spec.computed_losses(), (5.0, 1.0))

    def test_computed_losses_native_formula(self):
        # 原生公式：gross=100000, P_with_wake=95000, P_with_curtailment=99000, P_wake_and_curtailment=94500
        # wake = (1 - 94500 / 99000) * 100 = 4.5454545... -> 4.545455
        # curtail = (1 - 99000 / 100000) * 100 = 1.0
        spec = lu.LUSpec(analysis="综合1", gross_production=100000.0,
                         production_with_wake=95000.0,
                         production_with_curtailment=99000.0,
                         production_with_wake_and_curtailment=94500.0)
        wake, curtail = spec.computed_losses()
        self.assertAlmostEqual(wake, 4.545455, places=5)
        self.assertEqual(curtail, 1.0)

    def test_computed_losses_fallback_when_wake_curtail_zero(self):
        # 缺合并产量（=0）时回退旧公式 (5.0, 1.0)
        spec = lu.LUSpec(analysis="综合1", gross_production=100000.0,
                         production_with_wake=95000.0,
                         production_with_curtailment=99000.0,
                         production_with_wake_and_curtailment=0.0)
        self.assertEqual(spec.computed_losses(), (5.0, 1.0))

    def test_computed_losses_boundaries_fail_closed(self):
        # 合并产量 > 限功率产量：不得抛异常，回退旧公式 (5.0, 1.0)
        spec_over = lu.LUSpec(analysis="综合1", gross_production=100000.0,
                              production_with_wake=95000.0,
                              production_with_curtailment=99000.0,
                              production_with_wake_and_curtailment=99500.0)
        self.assertEqual(spec_over.computed_losses(), (5.0, 1.0))

        # 分母为 0 边界不得抛异常：gross=0 -> (0.0, 0.0)
        spec_zero_gross = lu.LUSpec(analysis="综合1", gross_production=0.0,
                                    production_with_wake=95000.0,
                                    production_with_curtailment=99000.0,
                                    production_with_wake_and_curtailment=94500.0)
        self.assertEqual(spec_zero_gross.computed_losses(), (0.0, 0.0))

        # P_with_curtailment=0 边界不得抛异常
        spec_zero_curtail = lu.LUSpec(analysis="综合1", gross_production=100000.0,
                                      production_with_wake=95000.0,
                                      production_with_curtailment=0.0,
                                      production_with_wake_and_curtailment=94500.0)
        self.assertEqual(spec_zero_curtail.computed_losses(), (5.0, 100.0))

    def test_computed_losses_explicit_override(self):
        spec = lu.LUSpec(analysis="综合1", gross_production=100000.0,
                         production_with_wake=95000.0,
                         wake_loss_percent=6.5, curtailment_loss_percent=2.0)
        self.assertEqual(spec.computed_losses(), (6.5, 2.0))

    def test_computed_losses_zero_gross(self):
        self.assertEqual(lu.LUSpec(analysis="x").computed_losses(), (0.0, 0.0))

    def test_validation(self):
        self.assertEqual(len(lu.LUSpec().validate()), 1)          # 两者都空
        self.assertEqual(len(lu.LUSpec(analysis="a", template_name="t").validate()), 1)
        self.assertEqual(lu.LUSpec(analysis="a").validate(), [])
        bad = lu.LUSpec(analysis="a", loss_method=9, gross_production=-1,
                        wake_loss_percent=101)
        self.assertGreaterEqual(len(bad.validate()), 3)


class TestLUPlan(unittest.TestCase):
    @staticmethod
    def _hex_of(text):
        return "CONVERT(nvarchar(max), 0x%s)" % text.encode("utf-16-le").hex().upper()

    def _plan(self, spec):
        with mock.patch.object(lu, "_query_rows", side_effect=[["analysis-1"], []]) as q:
            res = lu.build_plan(spec, "MUPLocalDb_lucurt_verify")
        self.assertTrue(res.ok, res.message)
        return res.data["plan_obj"], q

    def test_plan_43_inserts_and_tables(self):
        spec = lu.LUSpec(analysis="综合1", gross_production=100000.0,
                         production_with_wake=95000.0,
                         production_with_curtailment=99000.0,
                         production_with_wake_and_curtailment=94050.0)
        plan, q = self._plan(spec)
        order = [ln.split("INSERT INTO dbo.", 1)[1].split(" ", 1)[0]
                 for ln in plan.sql.splitlines() if "INSERT INTO dbo." in ln]
        self.assertEqual(order[0], "LUParameters")
        self.assertEqual(order[1:], ["LUValue"] * 42)
        self.assertEqual(len(order), 43)
        # 产量与百分比落列
        self.assertIn("100000.0,94050.0,95000.0,99000.0", plan.sql)
        self.assertIn(",5.0);", plan.sql)   # 尾流 5%
        self.assertIn(",1.0);", plan.sql)   # 限功率 1%
        # 回滚逆序：先子表后主表
        r_order = [ln.split("DELETE FROM dbo.", 1)[1].split(" ", 1)[0]
                   for ln in plan.rollback_sql.splitlines() if "DELETE FROM dbo." in ln]
        self.assertEqual(r_order, ["LUValue", "LUWTInfo", "LUParameters"])

    def test_chinese_text_uses_hex(self):
        spec = lu.LUSpec(analysis="综合甲", gross_production=1.0)
        plan, q = self._plan(spec)
        self.assertIn(self._hex_of("由于尾流效应导致的折减"), plan.sql)
        self.assertIn(self._hex_of("所有风机的尾流效应"), plan.sql)
        # 分析名按名解析也走 hex（读侧同口径）
        self.assertIn("Name=" + self._hex_of("综合甲"), q.call_args_list[0].args[1])
        # GUID / 数值保持 ASCII 形状
        self.assertIn("N'", plan.sql)

    def test_ascii_text_keeps_n_literal(self):
        plan, q = self._plan(lu.LUSpec(analysis="Synthesis1", gross_production=1.0))
        self.assertIn("N'Synthesis1'", q.call_args_list[0].args[1])
        self.assertNotIn(self._hex_of("Synthesis1"), plan.sql)

    def test_non_ascii_selector_has_no_plain_n_literal_in_batch(self):
        """回归：非 ASCII 综合名不能带 `Id=N'中文'` 分支（GBK stdin 会改写/吞引号，
        实测 Msg 105）。读侧选择器统一走 mw._sql_name_or_id：Name 恒 hex、Id 仅 ASCII。"""
        with mock.patch.object(lu, "_query_rows", return_value=[["analysis-1"]]) as q:
            self.assertEqual(lu._resolve_analysis("MUPLocalDb_x_verify", "综合甲"),
                             ("analysis-1", ""))
        sql = q.call_args.args[1]
        self.assertIn("Name=" + self._hex_of("综合甲"), sql)
        self.assertNotIn("N'综合甲'", sql)
        self.assertNotIn(" OR Id=", sql)

    def test_template_plan_has_null_analysis(self):
        with mock.patch.object(lu, "_query_rows", return_value=[]) as q:
            res = lu.build_plan(lu.LUSpec(template_name="中国陆上默认模板"), "MUPLocalDb_x_verify")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertIsNone(plan.analysis_id)
        self.assertIn(self._hex_of("中国陆上默认模板"), plan.sql)
        self.assertNotIn("N'中国陆上默认模板'", plan.sql)
        self.assertIn(",1,", plan.sql)  # IsTemplate=1

    def test_verify_checks_each_item_value_not_just_text(self):
        """回归：写后校验要逐项检查 LUValue.Value（42 项核心载荷）。只比行数/文本时，
        「百分比整列写成 0」这类错会静默通过。"""
        spec = lu.LUSpec(analysis="综合1", gross_production=100000.0,
                         production_with_wake=95000.0,
                         production_with_curtailment=99000.0)
        with mock.patch.object(lu, "_query_rows", side_effect=[["analysis-1"], []]):
            res = lu.build_plan(spec, "MUPLocalDb_x_verify")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        base = ["1", str(len(plan.items)), "2", "6", "1"]
        counts = base + ["1"] * (len(plan.items) * 2)
        with mock.patch.object(lu, "_query_rows", return_value=[counts]) as q:
            verified = lu._verify("MUPLocalDb_x_verify", plan)
        self.assertTrue(verified.ok, verified.message)
        sql = q.call_args.args[1]
        self.assertIn("CASE WHEN Value=", sql)
        self.assertEqual(verified.data["item_checks"], len(plan.items) * 2)

    def test_conflict_when_lu_exists(self):
        with mock.patch.object(lu, "_query_rows", side_effect=[["analysis-1"], ["lu-1"]]):
            res = lu.build_plan(lu.LUSpec(analysis="综合1"), "MUPLocalDb_x_verify")
        self.assertEqual(res.code, lu.ImportCode.CONFLICT)

    def test_missing_analysis(self):
        with mock.patch.object(lu, "_query_rows", return_value=[]):
            res = lu.build_plan(lu.LUSpec(analysis="不存在"), "MUPLocalDb_x_verify")
        self.assertEqual(res.code, lu.ImportCode.DB_GUARD)


class TestLURunGuards(unittest.TestCase):
    def test_prod_and_whitelist_guards(self):
        res = lu.run(lu.LUSpec(analysis="综合1"), "MUPLocalDb", apply=True)
        self.assertEqual(res.code, lu.ImportCode.DB_GUARD)
        res = lu.run(lu.LUSpec(analysis="综合1"), "bad_db", apply=True)
        self.assertEqual(res.code, lu.ImportCode.DB_GUARD)

    def test_apply_plan_guard(self):
        plan = lu.WritePlan(spec=lu.LUSpec(analysis="a"), parameters_id="p",
                            analysis_id="a", items=[], sql="", rollback_sql="")
        self.assertEqual(lu.apply_plan("MUPLocalDb", plan).code, lu.ImportCode.DB_GUARD)
        self.assertEqual(lu.apply_plan("other", plan).code, lu.ImportCode.DB_GUARD)


if __name__ == "__main__":
    unittest.main()
