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
