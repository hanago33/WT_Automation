# encoding: utf-8
"""P1 限功率规则写者（mup_turbine_import 扩展）纯函数/计划形状测试（不写库）。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_turbine_import as t


def _payload(rules=None):
    return {
        "analysis": "综合1",
        "bind_elements": "all",
        "rules": rules or [
            {"name": "高风速停机", "description": "25 m/s 以上停机", "priority": 1,
             "type": "wind", "mode": "shut_down",
             "condition": {"datasense": "wind_speed", "operator": "greater_than",
                           "value_min": 25.0}},
            {"name": "夜间降噪", "type": "noise", "mode": "power_limit",
             "power_value": 1500.0,
             "condition": {"datasense": "wind_speed", "operator": "between",
                           "value_min": 6.0, "value_max": 12.0}},
        ],
    }


class TestCurtailmentSpec(unittest.TestCase):
    def test_enum_values(self):
        self.assertEqual(t.DATASENSE_VALUES["wind_speed"], 44)
        self.assertEqual(t.DATASENSE_VALUES["ambient_ti"], 36)
        self.assertEqual(t.COMPARISON_VALUES["greaterthan"], 4)
        self.assertEqual(t.COMPARISON_VALUES["between"], 6)
        self.assertEqual(t.CURTAILMENT_MODE_VALUES["shutdown"], 0)

    def test_parse_payload(self):
        analysis, bind, rules = t.parse_curtailment_payload(_payload())
        self.assertEqual((analysis, bind, len(rules)), ("综合1", "all", 2))
        self.assertEqual(rules[0].condition.datasense, 44)
        self.assertEqual(rules[0].condition.operator, 4)
        self.assertEqual(rules[1].condition.value_max, 12.0)
        self.assertEqual(rules[1].mode, 1)

    def test_validate_errors(self):
        bad = t.CurtailmentRule(name="", condition=t.CurtailmentCondition(0, 99, 0.0),
                                mode=9, rule_type=9)
        self.assertGreaterEqual(len(bad.validate()), 3)
        between = t.CurtailmentRule(name="x", condition=t.CurtailmentCondition(44, 6, 1.0))
        self.assertEqual(len(between.validate()), 1)  # 缺 value_max
        curve = t.CurtailmentRule(name="x", condition=t.CurtailmentCondition(44, 4, 1.0), mode=3)
        self.assertEqual(len(curve.validate()), 1)    # 缺 new_curve_mode


class TestCurtailmentPlan(unittest.TestCase):
    def _plan(self, payload=None, owner="owner-1"):
        payload = payload or _payload()
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        with mock.patch.object(t, "_query_rows",
                               side_effect=[["analysis-1"], [["e1"], ["e2"]], []]) as q:
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules,
                                           bind=bind, owner_id=owner)
        self.assertTrue(res.ok, res.message)
        return res.data["plan_obj"], q

    def test_plan_tables_and_order(self):
        plan, q = self._plan()
        order = [ln.split("INSERT INTO dbo.", 1)[1].split(" ", 1)[0]
                 for ln in plan.sql.splitlines() if "INSERT INTO dbo." in ln]
        self.assertEqual(order[:3], ["Conditions", "CurtailmentOperationModes",
                                    "CurtailmentConstraints"])
        self.assertEqual(order.count("WRAAnalysisElementsWT_CurtailmentConstraints"), 4)
        self.assertEqual(len(plan.element_ids), 2)
        self.assertEqual(len(plan.rules), 2)
        # 条件：Datasense=44 / 运算符 4 / 阈值 25
        self.assertIn(",0,0,44,4,25.0,NULL,", plan.sql)
        # Between 带 Max
        self.assertIn(",44,6,6.0,12.0,", plan.sql)
        # 约束挂综合 + 判别值
        self.assertIn("N'MTDCurtailmentConstraint'", plan.sql)
        self.assertIn("N'MTDWRAAnalysisWTConfiguration'", q.call_args_list[1].args[1])

    def test_rollback_children_first(self):
        plan, _ = self._plan()
        r_order = [ln.split("DELETE FROM dbo.", 1)[1].split(" ", 1)[0]
                   for ln in plan.rollback_sql.splitlines() if "DELETE FROM dbo." in ln]
        self.assertEqual(r_order[0], "WRAAnalysisElementsWT_CurtailmentConstraints")
        self.assertEqual(r_order.count("WRAAnalysisElementsWT_CurtailmentConstraints"), 2)
        self.assertEqual(r_order[2], "CurtailmentConstraints")
        self.assertEqual(set(r_order[-2:]), {"CurtailmentOperationModes", "Conditions"})

    def test_chinese_text_uses_hex(self):
        plan, q = self._plan()
        hex_name = "CONVERT(nvarchar(max), 0x%s)" % "高风速停机".encode("utf-16-le").hex().upper()
        self.assertIn(hex_name, plan.sql)
        desc = "CONVERT(nvarchar(max), 0x%s)" % "25 m/s 以上停机".encode("utf-16-le").hex().upper()
        self.assertIn(desc, plan.sql)
        # 分析名按名解析走 hex
        self.assertIn("Name=" + "CONVERT(nvarchar(max), 0x%s)"
                      % "综合1".encode("utf-16-le").hex().upper(),
                      q.call_args_list[0].args[1])

    def test_non_ascii_selector_has_no_plain_n_literal_in_batch(self):
        """回归：非 ASCII 综合名不能带 `Id=N'中文'` 分支（GBK stdin 会改写/吞引号，
        实测 Msg 105）。读侧选择器统一走 mw._sql_name_or_id：Name 恒 hex、Id 仅 ASCII。"""
        with mock.patch.object(t, "_query_rows", return_value=[["analysis-1"]]) as q:
            self.assertEqual(t._resolve_analysis("MUPLocalDb_x_verify", "综合甲"),
                             ("analysis-1", ""))
        sql = q.call_args.args[1]
        self.assertIn("Name=CONVERT(nvarchar(max), 0x", sql)
        self.assertNotIn("N'综合甲'", sql)
        self.assertNotIn(" OR Id=", sql)

    def test_verify_scopes_constraint_count_to_written_rules(self):
        """回归：写后校验只数本次写入的规则 Id，不数「该综合下已有多少条规则」——
        否则目标综合本来就有别的规则时，写对了也报 verify failed。"""
        analysis, bind, rules = t.parse_curtailment_payload(_payload())
        with mock.patch.object(t, "_query_rows",
                               side_effect=[["analysis-1"], [["e1"]], []]):
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules,
                                           bind=bind, owner_id="owner-1")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        rule_count = len(plan.rules)
        counts = [str(rule_count)] * 3 + [str(len(plan.element_ids) * rule_count)]
        counts += ["1"] * (len(plan.rules) * 3)
        with mock.patch.object(t, "_query_rows", return_value=[counts]) as q:
            verified = t._verify_curtailment("MUPLocalDb_x_verify", plan)
        self.assertTrue(verified.ok, verified.message)
        sql = q.call_args.args[1]
        self.assertNotIn("WRAAnalysis_Id=", sql)
        self.assertIn("dbo.CurtailmentConstraints WHERE Id IN (", sql)

    def test_verify_tolerates_real_column_rounding(self):
        """回归：Conditions.ValueMin1/ValueMax1 是 real(float4)，`real = 12.34` 的
        双精度提升会让写对了的值判不等（12.34000015258789 vs 12.34）。写后校验
        必须按容差比较，不能拿字面量直接等。"""
        payload = _payload(rules=[
            {"name": "阈值", "type": "wind", "mode": "shutdown",
             "condition": {"datasense": "wind_speed", "operator": "greater_than",
                           "value_min": 12.34}},
        ])
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        with mock.patch.object(t, "_query_rows",
                               side_effect=[["analysis-1"], [["e1"]], []]):
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules,
                                           bind=bind, owner_id="owner-1")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        with mock.patch.object(t, "_query_rows",
                               return_value=[["1", "1", "1", "1", "1", "1", "1"]]) as q:
            verified = t._verify_curtailment("MUPLocalDb_x_verify", plan)
        self.assertTrue(verified.ok, verified.message)
        sql = q.call_args.args[1]
        self.assertIn("ABS(CAST(d.ValueMin1 AS float)", sql)
        self.assertNotIn("d.ValueMin1=", sql)

    def test_bind_by_wtt_name(self):
        payload = _payload()
        payload["bind_elements"] = "testWTT"
        plan, q = self._plan(payload)
        elem_sql = q.call_args_list[1].args[1]
        self.assertIn("JOIN dbo.WRAWTType", elem_sql)
        self.assertIn("WRAWTType", elem_sql)

    def test_no_elements_fail_closed(self):
        payload = _payload()
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        with mock.patch.object(t, "_query_rows", side_effect=[["analysis-1"], []]):
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules, bind=bind,
                                           owner_id="owner-1")
        self.assertEqual(res.code, t.ImportCode.DB_GUARD)

    def test_missing_analysis(self):
        payload = _payload()
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        with mock.patch.object(t, "_query_rows", return_value=[]):
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules, bind=bind)
        self.assertEqual(res.code, t.ImportCode.DB_GUARD)


class TestCurtailmentGuards(unittest.TestCase):
    def test_prod_and_whitelist(self):
        self.assertEqual(t.run_curtailment(_payload(), "MUPLocalDb", apply=True).code,
                         t.ImportCode.DB_GUARD)
        self.assertEqual(t.run_curtailment(_payload(), "bad_db", apply=True).code,
                         t.ImportCode.DB_GUARD)

    def test_main_dispatch_curtailment_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rules.json"
            p.write_text(json.dumps(_payload(), ensure_ascii=False), encoding="utf-8")
            rc = t.main(["--curtailment-json", str(p), "--db", "MUPLocalDb", "--apply", "--json"])
        self.assertEqual(rc, 4)  # 生产库先拒


if __name__ == "__main__":
    unittest.main()
