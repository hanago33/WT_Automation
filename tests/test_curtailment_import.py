# encoding: utf-8
"""P1 限功率规则写者（mup_turbine_import 扩展）纯函数/计划形状测试（不写库）。"""
import json
import os
import sys
import tempfile
import unittest
import uuid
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

    def test_parse_condition_hysteresis(self):
        payload = {
            "analysis": "综合1",
            "bind_elements": "WT6250D220-Test",
            "rules": [{
                "name": "r1",
                "condition": {
                    "datasense": "wind_speed",
                    "operator": "greater_than",
                    "value_min": 15.0,
                    "hysteresis": True,
                    "hysteresis_enter": 12.5,
                    "hysteresis_exit": 10.0,
                }
            }]
        }
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        self.assertEqual(bind, "WT6250D220-Test")
        c = rules[0].condition
        self.assertTrue(c.hysteresis)
        self.assertEqual(c.hysteresis_enter, 12.5)
        self.assertEqual(c.hysteresis_exit, 10.0)

    def test_priority_defaults_to_one_based_index(self):
        # GUI: Priority = IndexOf(rule) + 1（IL ApplyToModel）
        _, _, rules = t.parse_curtailment_payload(_payload())
        self.assertEqual(rules[0].priority, 1)   # 显式给出，保留
        self.assertEqual(rules[1].priority, 2)   # 缺省 = 序号 + 1
        explicit = {"analysis": "综合1", "rules": [
            {"name": "a", "priority": 7, "condition": {"value_min": 1}},
            {"name": "b", "priority": 0, "condition": {"value_min": 1}}]}
        _, _, rules = t.parse_curtailment_payload(explicit)
        self.assertEqual((rules[0].priority, rules[1].priority), (7, 0))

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
        # 条件：Datasense=44 / 运算符 4 / 阈值 25（单值：ValueMin1=ValueMax1 同值）
        self.assertIn(",0,0,44,4,25.0,25.0,", plan.sql)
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
        counts += ["1"] * (len(plan.rules) * 2)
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
                               return_value=[["1", "1", "1", "1", "1", "1"]]) as q:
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


class TestCurtailmentShape(unittest.TestCase):
    """IL 直读口径（curtailment_shape_il_evidence.md）：模式行枚举名/ModeId=0、
    单值 ValueMax1 镜像、可选 and/or 根。"""

    def _plan(self, rules, elements=1):
        payload = {"analysis": "综合1", "bind_elements": "all", "rules": rules}
        analysis, bind, parsed = t.parse_curtailment_payload(payload)
        side = [["analysis-1"], [["e%d" % i] for i in range(1, elements + 1)], []]
        with mock.patch.object(t, "_query_rows", side_effect=side):
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, parsed,
                                           bind=bind, owner_id="owner-1")
        self.assertTrue(res.ok, res.message)
        return res.data["plan_obj"]

    @staticmethod
    def _rule(**kwargs):
        base = {"name": "规则", "type": "wind", "mode": "power_limit",
                "power_value": 1000.0,
                "condition": {"datasense": "wind_speed",
                              "operator": "greater_than", "value_min": 15.0}}
        base.update(kwargs)
        return base

    def _mode_row(self, plan):
        return [ln for ln in plan.sql.splitlines()
                if "INSERT INTO dbo.CurtailmentOperationModes" in ln][0]

    def test_mode_row_uses_enum_name_and_zero_mode_id(self):
        plan = self._plan([self._rule(mode="power_limit", power_value=1000.0)])
        row = self._mode_row(plan)
        self.assertIn(",N'PowerLimit',0,1,1000.0,NULL);", row)

        plan = self._plan([self._rule(mode="power_factor", power_value=0.8)])
        self.assertIn(",N'PowerFactor',0,2,0.8,NULL);", self._mode_row(plan))

        plan = self._plan([self._rule(mode="shutdown", power_value=0.0)])
        self.assertIn(",N'ShutDown',0,0,0.0,NULL);", self._mode_row(plan))

        plan = self._plan([self._rule(mode="new_curve", power_value=0.0,
                                      new_curve_mode="WT-A")])
        self.assertIn(",N'NewCurve',0,3,0.0,N'WT-A');", self._mode_row(plan))

    def test_non_newcurve_mode_never_writes_curve_name(self):
        plan = self._plan([self._rule(mode="power_limit", power_value=1000.0,
                                      new_curve_mode="WT-A")])
        self.assertNotIn("WT-A", self._mode_row(plan))

    def test_value_max_mirrors_min_by_default(self):
        plan = self._plan([self._rule()])
        self.assertIn(",44,4,15.0,15.0,", plan.sql)

    def test_explicit_value_max_is_kept(self):
        plan = self._plan([self._rule(condition={
            "datasense": "wind_speed", "operator": "between",
            "value_min": 6.0, "value_max": 12.0})])
        self.assertIn(",44,6,6.0,12.0,", plan.sql)

    def test_logic_none_is_single_leaf_root(self):
        plan = self._plan([self._rule()])
        rule = plan.rules[0]
        self.assertEqual(rule.logic, "none")
        self.assertEqual(rule.root_condition_id, "")
        self.assertEqual(plan.sql.count("INSERT INTO dbo.Conditions"), 1)
        self.assertIn(",N'MTDConditionFloat',NULL);", plan.sql)
        constraint = plan.sql.split("INSERT INTO dbo.CurtailmentConstraints")[1]
        self.assertIn("N'%s'" % rule.condition_id, constraint)
        self.assertEqual(plan.to_dict()["condition_row_count"], 1)
        self.assertEqual(plan.to_dict()["rules"][0]["logic"], "none")

    def test_logic_and_inserts_root_before_leaf(self):
        plan = self._plan([self._rule(logic="and")])
        rule = plan.rules[0]
        self.assertEqual(rule.logic, "and")
        self.assertTrue(rule.root_condition_id)
        root_pos = plan.sql.index("INSERT INTO dbo.Conditions (Id,ValueType,ConditionType,"
                                  "Discriminator,Condition_Id)")
        leaf_pos = plan.sql.index("INSERT INTO dbo.Conditions (Id,ValueType,ConditionType,"
                                  "Datasense,")
        mode_pos = plan.sql.index("INSERT INTO dbo.CurtailmentOperationModes")
        self.assertLess(root_pos, leaf_pos)
        self.assertLess(leaf_pos, mode_pos)
        self.assertIn("VALUES (N'%s',6,1,N'MTDCondition',NULL);" % rule.root_condition_id,
                      plan.sql)
        self.assertIn(",N'MTDConditionFloat',N'%s');" % rule.root_condition_id, plan.sql)
        constraint = plan.sql.split("INSERT INTO dbo.CurtailmentConstraints")[1]
        self.assertIn("N'%s'" % rule.root_condition_id, constraint)
        self.assertNotIn("N'%s'" % rule.condition_id, constraint)
        self.assertEqual(plan.to_dict()["condition_row_count"], 2)
        self.assertEqual(plan.to_dict()["rules"][0]["condition_root_id"],
                         rule.root_condition_id)

    def test_logic_or_sets_condition_type_two(self):
        plan = self._plan([self._rule(logic="or")])
        root_id = plan.rules[0].root_condition_id
        self.assertIn("VALUES (N'%s',6,2,N'MTDCondition',NULL);" % root_id, plan.sql)

    def test_rollback_deletes_leaf_before_root(self):
        plan = self._plan([self._rule(logic="and")])
        rule = plan.rules[0]
        leaf_del = "DELETE FROM dbo.Conditions WHERE Id=N'%s';" % rule.condition_id
        root_del = "DELETE FROM dbo.Conditions WHERE Id=N'%s';" % rule.root_condition_id
        self.assertLess(plan.rollback_sql.index(leaf_del),
                        plan.rollback_sql.index(root_del))

    def test_mixed_logic_rules_keep_order_per_rule(self):
        plan = self._plan([self._rule(name="A", logic="and"),
                           self._rule(name="B", logic="none")], elements=1)
        self.assertEqual(plan.sql.count("INSERT INTO dbo.Conditions"), 3)
        self.assertEqual(plan.to_dict()["condition_row_count"], 3)

    def test_validate_rejects_bad_power_and_logic(self):
        bad_logic = t.CurtailmentRule(name="x", condition=t.CurtailmentCondition(44, 4, 1.0),
                                     logic="xor")
        self.assertEqual(len(bad_logic.validate()), 1)
        bad_factor = t.CurtailmentRule(name="x", condition=t.CurtailmentCondition(44, 4, 1.0),
                                       mode=2, power_value=1.5)
        self.assertEqual(len(bad_factor.validate()), 1)
        zero_limit = t.CurtailmentRule(name="x", condition=t.CurtailmentCondition(44, 4, 1.0),
                                       mode=1, power_value=0.0)
        self.assertEqual(len(zero_limit.validate()), 1)

    def test_parse_reads_logic_default_and_case(self):
        _, _, rules = t.parse_curtailment_payload({"analysis": "A",
                                                   "rules": [self._rule(logic="AND")]})
        self.assertEqual(rules[0].logic, "and")
        _, _, plain = t.parse_curtailment_payload({"analysis": "A", "rules": [self._rule()]})
        self.assertEqual(plain[0].logic, "none")

    def test_verify_covers_mode_name_modeid_and_root(self):
        plan = self._plan([self._rule(logic="and", mode="power_limit",
                                      power_value=1000.0)])
        counts = ["1", "2", "1", "1", "1", "1", "1"]  # 条件行=2（叶子+AND 根）
        with mock.patch.object(t, "_query_rows", return_value=[counts]) as q:
            verified = t._verify_curtailment("MUPLocalDb_x_verify", plan)
        self.assertTrue(verified.ok, verified.message)
        text = q.call_args.args[1]
        self.assertIn("o.ModeId=0", text)
        self.assertIn("N'PowerLimit'", text)
        self.assertIn("d.ValueMax1", text)
        self.assertIn("ValueType=6", text)
        self.assertIn("ConditionType=1", text)
        self.assertIn("ABS(CAST(o.PowerFactorOrLimit AS float)", text)


class TestPerRuleBind(unittest.TestCase):
    """P1-1：规则级绑定（payload `rules[].bind_elements`，规则值否则顶层值）。

    厂商规则界面既可「应用于所有风机」也可单独勾选风机，所以元素解析与关联表 INSERT
    必须**按规则**进行；没有 bind_elements 的旧 payload 行为逐字不变。
    """

    @staticmethod
    def _rule(name, bind=None, **kwargs):
        raw = {"name": name, "type": "wind", "mode": "shutdown",
               "condition": {"datasense": "wind_speed", "operator": "greater_than",
                             "value_min": 20.0}}
        if bind is not None:
            raw["bind_elements"] = bind
        raw.update(kwargs)
        return raw

    def _plan(self, payload, side_effect):
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        with mock.patch.object(t, "_query_rows", side_effect=side_effect) as q:
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules,
                                           bind=bind, owner_id="owner-1")
        self.assertTrue(res.ok, res.message)
        return res.data["plan_obj"], q

    def test_parse_reads_per_rule_bind(self):
        payload = {"analysis": "综合1", "bind_elements": "all", "rules": [
            self._rule("A", bind="WT-A"), self._rule("B")]}
        _, bind, rules = t.parse_curtailment_payload(payload)
        self.assertEqual(bind, "all")
        self.assertEqual((rules[0].bind_elements, rules[1].bind_elements), ("WT-A", ""))

    def test_two_rules_bind_different_types(self):
        """两规则各绑不同机型 → 关联表行数 = 各自元素数之和（2 + 1 = 3）。"""
        payload = {"analysis": "综合1", "bind_elements": "all", "rules": [
            self._rule("A", bind="WT-A"), self._rule("B", bind="WT-B")]}
        plan, q = self._plan(payload, side_effect=[
            ["analysis-1"], [["a1"], ["a2"]], [["b1"]], []])
        join_lines = [ln for ln in plan.sql.splitlines()
                      if "WRAAnalysisElementsWT_CurtailmentConstraints" in ln]
        self.assertEqual(len(join_lines), 3)
        self.assertEqual(plan.join_count, 3)
        # 每条规则只插自己的元素
        rule_a, rule_b = plan.rules
        self.assertEqual(rule_a.element_ids, ["a1", "a2"])
        self.assertEqual(rule_b.element_ids, ["b1"])
        a_lines = [ln for ln in join_lines if rule_a.rule_id in ln]
        b_lines = [ln for ln in join_lines if rule_b.rule_id in ln]
        self.assertEqual(len(a_lines), 2)
        self.assertEqual(len(b_lines), 1)
        self.assertIn("N'a1'", a_lines[0])
        self.assertIn("N'a2'", a_lines[1])
        self.assertIn("N'b1'", b_lines[0])
        self.assertNotIn("N'b1'", "".join(a_lines))
        self.assertNotIn("N'a1'", b_lines[0])
        self.assertNotIn("N'a2'", b_lines[0])
        # 元素查询 SQL：两条规则各按自己的机型 JOIN 一次（第 0 条是综合解析）
        self.assertIn("JOIN dbo.WRAWTType", q.call_args_list[1].args[1])
        self.assertIn("N'WT-A'", q.call_args_list[1].args[1])
        self.assertIn("JOIN dbo.WRAWTType", q.call_args_list[2].args[1])
        self.assertIn("N'WT-B'", q.call_args_list[2].args[1])

    def test_one_rule_all_one_rule_specific(self):
        """一条规则 all、一条规则指定机型 → 各自解析，行数 = 2 + 1。"""
        payload = {"analysis": "综合1", "bind_elements": "WT-A", "rules": [
            self._rule("A", bind="all"), self._rule("B")]}
        plan, _ = self._plan(payload, side_effect=[
            ["analysis-1"], [["e1"], ["e2"]], [["e3"]], []])
        self.assertEqual([r.element_ids for r in plan.rules], [["e1", "e2"], ["e3"]])
        self.assertEqual([r.effective_bind for r in plan.rules], ["all", "WT-A"])
        self.assertEqual(plan.join_count, 3)
        # 顶层 bind 作为并集汇总的一部分仍可见（union 稳定、按规则序）
        self.assertEqual(plan.element_ids, ["e1", "e2", "e3"])

    def test_same_bind_resolved_once(self):
        """两条规则都继承同一个顶层 bind → 只查一次元素（不多打 SQL）。"""
        payload = {"analysis": "综合1", "bind_elements": "all", "rules": [
            self._rule("A"), self._rule("B")]}
        plan, q = self._plan(payload, side_effect=[["analysis-1"], [["e1"]], []])
        self.assertEqual(len(q.call_args_list), 3)  # 综合解析 + 元素 + 同名规则查重
        self.assertEqual(plan.join_count, 2)
        self.assertEqual(plan.element_ids, ["e1"])

    def test_rule_bind_with_no_elements_fails_closed(self):
        """某条规则的 bind 命中 0 元素 → fail-closed，错误信息带规则名。"""
        payload = {"analysis": "综合1", "bind_elements": "all", "rules": [
            self._rule("正常规则", bind="WT-A"), self._rule("空绑定规则", bind="WT-GHOST")]}
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        with mock.patch.object(t, "_query_rows",
                               side_effect=[["analysis-1"], [["a1"]], []]):
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules,
                                           bind=bind, owner_id="owner-1")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.DB_GUARD)
        self.assertIn("空绑定规则", res.message)
        self.assertIn("WT-GHOST", res.message)

    def test_to_dict_has_per_rule_element_ids(self):
        payload = {"analysis": "综合1", "bind_elements": "all", "rules": [
            self._rule("A", bind="WT-A"), self._rule("B", bind="WT-B")]}
        plan, _ = self._plan(payload, side_effect=[
            ["analysis-1"], [["a1"], ["a2"]], [["b1"], ["a2"]], []])
        data = plan.to_dict()
        self.assertEqual(data["element_count"], 3)       # union 去重
        self.assertEqual(data["join_count"], 4)          # 2 + 2
        self.assertEqual(plan.element_ids, ["a1", "a2", "b1"])
        rule_dicts = data["rules"]
        self.assertEqual(rule_dicts[0]["bind_elements"], "WT-A")
        self.assertEqual(rule_dicts[0]["element_ids"], ["a1", "a2"])
        self.assertEqual(rule_dicts[0]["element_count"], 2)
        self.assertEqual(rule_dicts[1]["bind_elements"], "WT-B")
        self.assertEqual(rule_dicts[1]["element_ids"], ["b1", "a2"])
        self.assertEqual(rule_dicts[1]["element_count"], 2)

    def test_rollback_covers_all_join_rows(self):
        """回滚按规则删关联行（一条 DELETE per rule），覆盖全部 join 行。"""
        payload = {"analysis": "综合1", "bind_elements": "all", "rules": [
            self._rule("A", bind="WT-A"), self._rule("B", bind="WT-B")]}
        plan, _ = self._plan(payload, side_effect=[
            ["analysis-1"], [["a1"], ["a2"]], [["b1"]], []])
        deletes = [ln for ln in plan.rollback_sql.splitlines()
                   if "WRAAnalysisElementsWT_CurtailmentConstraints" in ln]
        self.assertEqual(len(deletes), 2)
        for rule in plan.rules:
            self.assertTrue(any(rule.rule_id in line for line in deletes))
        # 每规则一条 DELETE 就够（CurtailmentConstraints_Id 全删），不会漏 join 行
        self.assertEqual(plan.join_count, 3)

    def test_legacy_payload_plan_text_unchanged(self):
        """没有 bind_elements 的旧 payload：SQL/回滚/元素集与改动前逐字一致。

        用固定 UUID 序列 + 固定元素集复现旧形状（对照 2026-11-13 改动前的实测输出）。
        """
        class _Seq:
            def __init__(self):
                self.n = 0

            def __call__(self):
                self.n += 1
                return uuid.UUID(int=self.n)

        payload = _payload()
        payload["bind_elements"] = "WT6250D220-Test"
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        with mock.patch.object(t, "_query_rows",
                               side_effect=[["analysis-1"], [["e1"], ["e2"]], []]):
            with mock.patch.object(t.uuid, "uuid4", _Seq()):
                res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules,
                                               bind=bind, owner_id="owner-1")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual(plan.element_ids, ["e1", "e2"])
        # 每条规则都绑 e1/e2（规则序 × 元素序，无重复 → 与旧 ORDER BY e.Id 一致）
        for rule in plan.rules:
            self.assertEqual(rule.element_ids, ["e1", "e2"])
            self.assertEqual(rule.effective_bind, "WT6250D220-Test")
        # join 行数 = 元素数 × 规则数（旧公式），逐规则累加给出同一数值
        self.assertEqual(plan.join_count, len(plan.element_ids) * len(plan.rules))
        self.assertEqual(plan.to_dict()["join_count"], 4)
        self.assertEqual(plan.to_dict()["element_count"], 2)
        # 关联表 INSERT 的行序：每条规则紧跟自己的 4 条父表行，元素按 e1/e2
        join_lines = [ln for ln in plan.sql.splitlines()
                      if "WRAAnalysisElementsWT_CurtailmentConstraints" in ln]
        self.assertEqual(len(join_lines), 4)
        self.assertIn("N'e1'", join_lines[0])
        self.assertIn("N'e2'", join_lines[1])
        self.assertIn("N'e1'", join_lines[2])
        self.assertIn("N'e2'", join_lines[3])


class TestCurtailmentOnExistingSkip(unittest.TestCase):
    """--on-existing skip：同名规则只在「内容完全一致」时沿用。

    限功率规则直接改计算结果；名字相同但阈值/模式/绑定元素不同时静默沿用，等于把
    上一轮的旧配置当成本次配置，必须在预检期就报出来。
    """

    FACTS = {
        "constraint": [["cc-1", "1", "0", "cond-1", "mode-1"]],
        "condition": [["cond-1", "0", "NULL", "44", "4", "25.0", "25.0",
                       "0", "0.0", "0.0"]],
        "mode": [["0", "0.0", "NULL", "ShutDown"]],
        "links": [["e1"], ["e2"]],
    }

    def _run(self, payload, on_existing, facts=None, exists=True,
             element_ids=None):
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        facts = dict(self.FACTS if facts is None else facts)
        element_ids = element_ids or [["e1"], ["e2"]]

        def fake_rows(db, sql, timeout=120):
            s = " ".join(sql.split())
            if "AND Name IN (" in s:
                return [["RuleA"]] if exists else []
            if "FROM dbo.CurtailmentConstraints cc" in s:
                return facts["constraint"]
            if "FROM dbo.Conditions c" in s:
                return facts["condition"]
            if "FROM dbo.CurtailmentOperationModes" in s:
                return facts["mode"]
            if "WRAAnalysisElementsWT_CurtailmentConstraints" in s:
                return facts["links"]
            raise AssertionError("未预期的查询: " + s[:200])

        def fake_resolve_elements(db, analysis_id, rules, bind):
            for rule in rules:
                rule.effective_bind = "all"
                rule.element_ids = [str(r[0]) for r in element_ids]

        with mock.patch.object(t, "_resolve_analysis", return_value=("analysis-1", "")), \
                mock.patch.object(t, "_resolve_rule_elements",
                                  side_effect=fake_resolve_elements), \
                mock.patch.object(t, "_pick_owner", return_value=("owner-1", "")), \
                mock.patch.object(t, "_query_rows", side_effect=fake_rows):
            return t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules,
                                            bind=bind, on_existing=on_existing)

    @staticmethod
    def _payload(name="RuleA", value_min=25.0, mode="shut_down", logic=None):
        raw = {"name": name, "type": "wind", "mode": mode, "priority": 1,
               "condition": {"datasense": "wind_speed", "operator": "greater_than",
                             "value_min": value_min}}
        if mode == "power_limit":
            raw["power_value"] = 1500.0
        if logic:
            raw["logic"] = logic
        return {"analysis": "综合1", "bind_elements": "all", "rules": [raw]}

    def test_identical_existing_rule_is_reused(self):
        res = self._run(self._payload(), "skip")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, t.ImportCode.SKIPPED)
        self.assertEqual(res.exit_code(), 0)
        self.assertEqual(res.data["skipped_names"], ["RuleA"])
        self.assertNotIn("plan_obj", res.data)

    def test_default_policy_still_conflicts(self):
        res = self._run(self._payload(), "fail")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("同名限功率规则已存在", res.message)

    def test_threshold_mismatch_is_not_silently_reused(self):
        res = self._run(self._payload(value_min=20.0), "skip")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("内容与本次不同", res.message)
        self.assertIn("阈值下限", res.message)

    def test_mode_mismatch_is_not_silently_reused(self):
        res = self._run(self._payload(mode="power_limit"), "skip")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("操作模式", res.message)

    def test_logic_mismatch_is_not_silently_reused(self):
        res = self._run(self._payload(logic="and"), "skip")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("条件组合", res.message)

    def test_partial_skip_plans_only_the_new_rules(self):
        payload = {"analysis": "综合1", "bind_elements": "all", "rules": [
            {"name": "RuleA", "type": "wind", "mode": "shut_down", "priority": 1,
             "condition": {"datasense": "wind_speed", "operator": "greater_than",
                           "value_min": 25.0}},
            {"name": "RuleB", "type": "noise", "mode": "power_limit", "priority": 2,
             "power_value": 1500.0,
             "condition": {"datasense": "wind_speed", "operator": "between",
                           "value_min": 6.0, "value_max": 12.0}}]}
        analysis, bind, rules = t.parse_curtailment_payload(payload)

        def fake_rows(db, sql, timeout=120):
            s = " ".join(sql.split())
            if "AND Name IN (" in s:
                return [["RuleA"]]
            if "FROM dbo.CurtailmentConstraints cc" in s:
                return self.FACTS["constraint"] if "Name=N'RuleA'" in s else []
            if "FROM dbo.Conditions c" in s:
                return self.FACTS["condition"]
            if "FROM dbo.CurtailmentOperationModes" in s:
                return self.FACTS["mode"]
            if "WRAAnalysisElementsWT_CurtailmentConstraints" in s:
                return self.FACTS["links"]
            raise AssertionError("未预期的查询: " + s[:200])

        def fake_resolve_elements(db, analysis_id, rules, bind):
            for rule in rules:
                rule.effective_bind = "all"
                rule.element_ids = ["e1", "e2"]

        with mock.patch.object(t, "_resolve_analysis", return_value=("analysis-1", "")), \
                mock.patch.object(t, "_resolve_rule_elements",
                                  side_effect=fake_resolve_elements), \
                mock.patch.object(t, "_pick_owner", return_value=("owner-1", "")), \
                mock.patch.object(t, "_query_rows", side_effect=fake_rows):
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules,
                                           bind=bind, on_existing="skip")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual([r.name for r in plan.rules], ["RuleB"])
        self.assertEqual(plan.sql.count("INSERT INTO dbo.CurtailmentConstraints"), 1)
        self.assertIn("沿用已存在且内容一致: RuleA", res.message)

    def test_skipped_facts_read_failure_fails_closed(self):
        def fake_rows(db, sql, timeout=120):
            s = " ".join(sql.split())
            if "AND Name IN (" in s:
                return [["RuleA"]]
            raise RuntimeError("连接断了")

        def fake_resolve_elements(db, analysis_id, rules, bind):
            for rule in rules:
                rule.effective_bind = "all"
                rule.element_ids = ["e1"]

        analysis, bind, rules = t.parse_curtailment_payload(self._payload())
        with mock.patch.object(t, "_resolve_analysis", return_value=("analysis-1", "")), \
                mock.patch.object(t, "_resolve_rule_elements",
                                  side_effect=fake_resolve_elements), \
                mock.patch.object(t, "_query_rows", side_effect=fake_rows):
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules,
                                           bind=bind, on_existing="skip")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("无法安全沿用", res.message)


class TestCurtailmentOwnerResolution(unittest.TestCase):
    """测试多账号库下限功率规则写者的 Owner 登录名解析（--owner-login / JSON / 环境变量）。"""

    def setUp(self):
        self.two_users = [["id-a", "user_a"], ["id-b", "user_b"]]

    def _mock_queries(self, identities_cb_or_rows):
        def fake_query(db, sql):
            sql_u = sql.upper()
            if "WRAANALYSIS " in sql_u or "WRAANALYSIS WHERE" in sql_u or "FROM DBO.WRAANALYSIS" in sql_u:
                return [["analysis-1"]]
            if "WRAANALYSISELEMENTS" in sql_u:
                return [["element-1"]]
            if "CURTAILMENTCONSTRAINTS" in sql_u:
                return []
            if "IDENTITIES" in sql_u:
                return identities_cb_or_rows(db, sql) if callable(identities_cb_or_rows) else identities_cb_or_rows
            return []
        return fake_query

    def test_multi_account_without_login_fails_closed(self):
        fake_query = self._mock_queries(self.two_users)
        payload = _payload()
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        with mock.patch.object(t, "_query_rows", side_effect=fake_query), \
                mock.patch.object(t.mw, "_query_rows", side_effect=fake_query), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUP_OWNER_LOGIN", None)
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules, bind=bind)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.DB_GUARD)
        self.assertIn("--owner-login", res.message)

    def test_explicit_owner_login_parameter_resolves_id(self):
        def identities_cb(db, sql):
            if "LOGIN=N'USER_A'" in sql.upper():
                return [["id-a"]]
            return self.two_users

        fake_query = self._mock_queries(identities_cb)
        payload = _payload()
        analysis, bind, rules = t.parse_curtailment_payload(payload)
        with mock.patch.object(t, "_query_rows", side_effect=fake_query), \
                mock.patch.object(t.mw, "_query_rows", side_effect=fake_query), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUP_OWNER_LOGIN", None)
            res = t.build_curtailment_plan("MUPLocalDb_x_verify", analysis, rules,
                                           bind=bind, owner_login="user_a")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan_obj"].owner_id, "id-a")

    def test_json_payload_owner_login_resolves_id(self):
        def identities_cb(db, sql):
            if "LOGIN=N'USER_B'" in sql.upper():
                return [["id-b"]]
            return self.two_users

        fake_query = self._mock_queries(identities_cb)
        payload = _payload()
        payload["owner_login"] = "user_b"
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(t, "_query_rows", side_effect=fake_query), \
                mock.patch.object(t.mw, "_query_rows", side_effect=fake_query), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUP_OWNER_LOGIN", None)
            res = t.run_curtailment(payload, "MUPLocalDb_x_verify", apply=False, out_dir=tmp)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["owner_id"], "id-b")

    def test_json_payload_hyphen_owner_login_resolves_id(self):
        def identities_cb(db, sql):
            if "LOGIN=N'USER_B'" in sql.upper():
                return [["id-b"]]
            return self.two_users

        fake_query = self._mock_queries(identities_cb)
        payload = _payload()
        payload["owner-login"] = "user_b"
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(t, "_query_rows", side_effect=fake_query), \
                mock.patch.object(t.mw, "_query_rows", side_effect=fake_query), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUP_OWNER_LOGIN", None)
            res = t.run_curtailment(payload, "MUPLocalDb_x_verify", apply=False, out_dir=tmp)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["owner_id"], "id-b")

    def test_env_var_owner_login_resolves_id(self):
        def identities_cb(db, sql):
            if "LOGIN=N'USER_A'" in sql.upper():
                return [["id-a"]]
            return self.two_users

        fake_query = self._mock_queries(identities_cb)
        payload = _payload()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(t, "_query_rows", side_effect=fake_query), \
                mock.patch.object(t.mw, "_query_rows", side_effect=fake_query), \
                mock.patch.dict(os.environ, {"MUP_OWNER_LOGIN": "user_a"}):
            res = t.run_curtailment(payload, "MUPLocalDb_x_verify", apply=False, out_dir=tmp)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["owner_id"], "id-a")

    def test_curtailment_parser_accepts_owner_login(self):
        parser = t._build_curtailment_parser()
        args = parser.parse_args(["--curtailment-json", "c.json", "--db", "MUPLocalDb_x_verify",
                                  "--owner-login", "user_cli"])
        self.assertEqual(args.owner_login, "user_cli")


if __name__ == "__main__":
    unittest.main()
