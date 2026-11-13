# encoding: utf-8
"""P1-4：单组信任系数/权重区（写者侧）测试。

覆盖：
  · CLI / SynthesisSpec 三参数解析：完整、缺项、空值、重复键、非法数值、负值；
  · 名称解析：唯一（label / Element_Id）、0 候选（带候选列表）、多候选（带候选列表）；
  · 已有组 -> INPUT；权重 0 行 -> INPUT；元素无 CPM 计算点 -> INPUT；
  · seed 写入形状：1 行 Zone + N 行 Weight + 每元素 UPDATE CPM；real 精度原样落库；
  · 写后校验：按 (Zone_Id, ClimatologyConfiguration_Id) 读回 Weight 集合、CPM 元素/行数，
    不一致即失败并走既有回滚框架；
  · clone：源 1 组映射成功、源多组 fail-closed、权重/元素映射缺失 fail-closed、
    CPM 悬空 Zone_Id fail-closed、显式参数与源组并存 fail-closed；
    显式参数在源无组时可新建一组。

不触库：FakeSeedDb / ReadChannels 假读通道驱动完整 build_plan/verify 管道。
"""
from __future__ import annotations

import unittest
from unittest import mock

import mup_synthesis_import as si
import mup_weather_import as mw

from tests.test_synthesis_import import (
    DB_OK, SRC_A, SRC_CC, ReadChannels, _sized_row, _fake_rows, _hex_payload,
)
# 以模块方式引用既有测试类，避免 pytest 把 import 进来的 TestCase 重复收集。
from tests import test_synthesis_import as _synthesis_tests
from tests.test_synthesis_import_seed import (
    FakeSeedDb, seed_spec, insert_of, TURBINE_KEYS,
)

SRC_WZ = "99999999-0000-0000-0000-000000000001"
ZONE_GUARD_NEEDLE = ("SELECT COUNT(*) FROM dbo.WRAAnalysisWeightingZone "
                     "WHERE WRAAnalysis_Id=")


def zone_spec(**kw):
    """seed 单塔 + 一组信任系数：M1 权重 1，把 W1 划入组。"""
    base = dict(weighting_zone_name="第一组",
                weighting_zone_weights={"M1": 1.0},
                weighting_zone_elements=["W1"])
    base.update(kw)
    return seed_spec(**base)


def build_seed_zone(spec=None, guard="0"):
    fake = FakeSeedDb({ZONE_GUARD_NEEDLE: [[guard]]})
    with fake:
        result = si.build_plan(spec or zone_spec(), DB_OK)
    return result, fake


def _unlit(literal):
    text = literal.strip()
    assert text.startswith("N'") and text.endswith("'"), text
    return text[2:-1].replace("''", "'")


def _cpm_inserts(sql):
    return insert_of(sql, "WRAAnalysisComputationPointConfidenceMethod")


class TestZoneSpecParsing(unittest.TestCase):
    def test_cli_parses_all_three_flags(self):
        p = si._build_parser()
        args = p.parse_args([
            "--site", "DEMO", "--db", DB_OK,
            "--weighting-zone-name", "第一组",
            "--weighting-zone-weights", "M1=1,M2=0",
            "--weighting-zone-elements", "WT1,WT2"])
        spec = si.SynthesisSpec(
            site=args.site, weighting_zone_name=args.weighting_zone_name,
            weighting_zone_weights=args.weighting_zone_weights,
            weighting_zone_elements=args.weighting_zone_elements)
        self.assertEqual(spec.validate(), [])
        self.assertEqual(spec.weighting_zone_name, "第一组")
        self.assertEqual(spec.weighting_zone_weights, {"M1": 1.0, "M2": 0.0})
        self.assertEqual(spec.weighting_zone_elements, ["WT1", "WT2"])

    def test_cli_defaults_are_none(self):
        args = si._build_parser().parse_args(["--site", "DEMO", "--db", DB_OK])
        self.assertIsNone(args.weighting_zone_name)
        self.assertIsNone(args.weighting_zone_weights)
        self.assertIsNone(args.weighting_zone_elements)

    def test_all_three_required_together(self):
        variants = [
            dict(weighting_zone_name="g"),
            dict(weighting_zone_weights={"M1": 1}),
            dict(weighting_zone_elements=["W1"]),
            dict(weighting_zone_name="g", weighting_zone_weights={"M1": 1}),
            dict(weighting_zone_name="g", weighting_zone_elements=["W1"]),
            dict(weighting_zone_weights={"M1": 1}, weighting_zone_elements=["W1"]),
        ]
        for kwargs in variants:
            spec = si.SynthesisSpec(site="DEMO", **kwargs)
            issues = spec.validate()
            self.assertTrue(issues, kwargs)
            self.assertTrue(all(i.code == mw.ImportCode.INPUT for i in issues), kwargs)
            self.assertTrue(any("必须同时给出" in i.message for i in issues), kwargs)

    def test_empty_name_is_missing(self):
        spec = si.SynthesisSpec(site="DEMO", weighting_zone_name="  ",
                                weighting_zone_weights={"M1": 1},
                                weighting_zone_elements=["W1"])
        issues = spec.validate()
        self.assertTrue(any("--weighting-zone-name" in i.message for i in issues))

    def test_empty_weights_and_elements_are_input(self):
        spec = si.SynthesisSpec(site="DEMO", weighting_zone_name="g",
                                weighting_zone_weights="",
                                weighting_zone_elements="")
        issues = spec.validate()
        self.assertTrue(any("至少要有一行" in i.message for i in issues))
        self.assertTrue(any("至少要有一个元素" in i.message for i in issues))

    def test_duplicate_weight_selector_is_input(self):
        spec = si.SynthesisSpec(site="DEMO", weighting_zone_name="g",
                                weighting_zone_weights="M1=1,M1=0",
                                weighting_zone_elements=["W1"])
        issues = spec.validate()
        self.assertTrue(any("重复指定同一测风塔 M1" in i.message for i in issues))

    def test_bad_weight_values_are_input(self):
        for value in ("M1=abc", "M1=nan", "M1=inf", "M1=-0.5"):
            spec = si.SynthesisSpec(site="DEMO", weighting_zone_name="g",
                                    weighting_zone_weights=value,
                                    weighting_zone_elements=["W1"])
            issues = spec.validate()
            self.assertTrue(issues, value)
            self.assertTrue(all(i.code == mw.ImportCode.INPUT for i in issues), value)

    def test_weight_token_without_equals_is_input(self):
        spec = si.SynthesisSpec(site="DEMO", weighting_zone_name="g",
                                weighting_zone_weights="M1",
                                weighting_zone_elements=["W1"])
        issues = spec.validate()
        self.assertTrue(any("格式错误" in i.message for i in issues))

    def test_duplicate_element_is_input(self):
        spec = si.SynthesisSpec(site="DEMO", weighting_zone_name="g",
                                weighting_zone_weights={"M1": 1},
                                weighting_zone_elements="W1;W1")
        issues = spec.validate()
        self.assertTrue(any("重复指定同一元素 W1" in i.message for i in issues))

    def test_semicolon_and_repeat_flags_are_accepted(self):
        spec = si.SynthesisSpec(site="DEMO", weighting_zone_name="g",
                                weighting_zone_weights=["M1=1", "M2=0"],
                                weighting_zone_elements=["W1;W2", "W3"])
        self.assertEqual(spec.validate(), [])
        self.assertEqual(spec.weighting_zone_weights, {"M1": 1.0, "M2": 0.0})
        self.assertEqual(spec.weighting_zone_elements, ["W1", "W2", "W3"])


class TestZoneSeedPlan(unittest.TestCase):
    def test_seed_writes_one_zone_and_weight_row(self):
        result, _ = build_seed_zone()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        sql = plan.sql
        sql.encode("ascii")
        plan.rollback_sql.encode("ascii")

        zones = insert_of(sql, "WRAAnalysisWeightingZone")
        self.assertEqual(len(zones), 1)
        self.assertEqual(_hex_payload(zones[0]["Name"]), "第一组")
        self.assertEqual(zones[0]["WRAAnalysis_Id"], "N'" + plan.analysis_id + "'")
        self.assertEqual(plan.weighting_zone_source, "explicit")
        self.assertEqual(plan.weighting_zone_name, "第一组")

        weights = insert_of(sql, "WRAAnalysisWeightingZoneClimatologyWeight")
        self.assertEqual(len(weights), 1)
        cc_row = insert_of(sql, "WRAAnalysisClimatologyConfiguration")[0]
        self.assertEqual(weights[0]["ClimatologyConfiguration_Id"], cc_row["Id"])
        self.assertEqual(weights[0]["Zone_Id"], zones[0]["Id"])
        self.assertEqual(weights[0]["Weight"], "1.0")

    def test_seed_updates_every_cpm_row_of_selected_element(self):
        result, _ = build_seed_zone()
        plan = result.data["plan_obj"]
        zone = insert_of(plan.sql, "WRAAnalysisWeightingZone")[0]
        element = [r for r in insert_of(plan.sql, "WRAAnalysisElements")
                   if r["Element_Id"] == "N'EL-W1'"][0]
        expected = ("UPDATE dbo.WRAAnalysisComputationPointConfidenceMethod "
                    "SET Zone_Id=%s WHERE WRAAnalysisElement_Id=%s;"
                    % (zone["Id"], element["Id"]))
        self.assertIn(expected, plan.sql)
        self.assertEqual(plan.weighting_zone_element_ids, [_unlit(element["Id"])])
        self.assertEqual(plan.weighting_zone_cpm_rows[_unlit(element["Id"])],
                         len(TURBINE_KEYS))
        self.assertEqual(plan.weighting_zone_cpm_rows_updated, len(TURBINE_KEYS))

    def test_seed_multiple_elements_one_update_each(self):
        spec = zone_spec(weighting_zone_elements=["W1", "W2"])
        result, _ = build_seed_zone(spec)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(len(plan.weighting_zone_element_ids), 2)
        self.assertEqual(plan.sql.count(
            "UPDATE dbo.WRAAnalysisComputationPointConfidenceMethod SET Zone_Id="), 2)
        self.assertEqual(plan.weighting_zone_cpm_rows_updated, 2 * len(TURBINE_KEYS))

    def test_real_precision_is_written_verbatim(self):
        spec = zone_spec(weighting_zone_weights={"M1": 0.3333333})
        result, _ = build_seed_zone(spec)
        self.assertTrue(result.ok, result.message)
        weight = insert_of(result.data["plan_obj"].sql,
                           "WRAAnalysisWeightingZoneClimatologyWeight")[0]
        self.assertEqual(weight["Weight"], "0.3333333")

    def test_rollback_deletes_weights_before_zone_after_cpm(self):
        result, _ = build_seed_zone()
        plan = result.data["plan_obj"]
        lines = plan.rollback_sql.splitlines()
        i_cpm = next(i for i, ln in enumerate(lines)
                     if "WRAAnalysisComputationPointConfidenceMethod" in ln)
        i_weight = next(i for i, ln in enumerate(lines)
                        if "WRAAnalysisWeightingZoneClimatologyWeight" in ln)
        i_zone = next(i for i, ln in enumerate(lines)
                      if "DELETE FROM dbo.WRAAnalysisWeightingZone WHERE" in ln)
        self.assertLess(i_cpm, i_weight)
        self.assertLess(i_weight, i_zone)

    def test_partial_weight_coverage_writes_only_given_tower(self):
        """允许部分塔不给权重：只写给定塔的 Weight 行，其余塔不写（语义未知）。"""
        from tests.test_synthesis_seed_multimast import TwoMastSeedDb, two_mast_spec
        fake = TwoMastSeedDb(overrides={ZONE_GUARD_NEEDLE: [["0"]]})
        spec = two_mast_spec(weighting_zone_name="g",
                             weighting_zone_weights={"M1": 1.0},
                             weighting_zone_elements=["W1"])
        with fake:
            result = si.build_plan(spec, DB_OK)
        self.assertTrue(result.ok, result.message)
        sql = result.data["plan_obj"].sql
        weights = insert_of(sql, "WRAAnalysisWeightingZoneClimatologyWeight")
        self.assertEqual(len(weights), 1)
        m1_cc = [r for r in insert_of(sql, "WRAAnalysisClimatologyConfiguration")
                 if r["Element_Id"] == "N'EL-M1'"][0]
        self.assertEqual(weights[0]["ClimatologyConfiguration_Id"], m1_cc["Id"])

    def test_weight_key_resolves_by_element_id(self):
        spec = zone_spec(weighting_zone_weights={"EL-M1": 1})
        result, _ = build_seed_zone(spec)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(len(insert_of(result.data["plan_obj"].sql,
                                       "WRAAnalysisWeightingZoneClimatologyWeight")), 1)

    def test_element_resolves_by_element_id(self):
        spec = zone_spec(weighting_zone_elements=["EL-W1"])
        result, _ = build_seed_zone(spec)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(len(result.data["plan_obj"].weighting_zone_element_ids), 1)

    def test_unknown_weight_key_lists_candidates(self):
        spec = zone_spec(weighting_zone_weights={"NOPE": 1})
        result, _ = build_seed_zone(spec)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("NOPE", result.message)
        self.assertIn("0 个候选", result.message)
        self.assertIn("M1(EL-M1)", result.message)

    def test_unknown_element_lists_candidates(self):
        spec = zone_spec(weighting_zone_elements=["NOPE"])
        result, _ = build_seed_zone(spec)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("NOPE", result.message)
        self.assertIn("W1(EL-W1)", result.message)

    def test_mapping_element_without_cpm_is_input(self):
        spec = zone_spec(weighting_zone_elements=["Mapping(1)"])
        result, _ = build_seed_zone(spec)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("没有", result.message)
        self.assertIn("ComputationPointConfidenceMethod", result.message)

    def test_existing_target_zone_is_input(self):
        result, _ = build_seed_zone(guard="1")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("禁止叠加", result.message)

    def test_partial_parameters_fail_before_any_query(self):
        spec = si.SynthesisSpec(site="DEMO", seed=True,
                                reference_climatology="testMESO",
                                weighting_zone_name="g")
        with mock.patch.object(si, "_rows") as rows:
            result = si.build_plan(spec, DB_OK)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        rows.assert_not_called()


class TestZoneSelectionHelpers(unittest.TestCase):
    def _spec(self, weights, elements):
        spec = si.SynthesisSpec(site="DEMO", weighting_zone_name="g",
                                weighting_zone_weights=weights,
                                weighting_zone_elements=elements)
        self.assertEqual(spec.validate(), [])
        return spec

    def test_ambiguous_weight_key_lists_both_candidates(self):
        spec = self._spec({"M1": 1}, ["W1"])
        candidates = [
            {"cc_id": "CC1", "element_id": "EL1", "label": "M1"},
            {"cc_id": "CC2", "element_id": "EL2", "label": "M1"},
        ]
        with self.assertRaises(LookupError) as caught:
            si._plan_explicit_weighting_zone(
                spec, candidates,
                [{"new_element_id": "N1", "element_id": "EL-W1", "label": "W1"}],
                {"N1": 1})
        message = str(caught.exception)
        self.assertIn("2 个", message)
        self.assertIn("M1(EL1)", message)
        self.assertIn("M1(EL2)", message)

    def test_ambiguous_element_lists_both_candidates(self):
        spec = self._spec({"M1": 1}, ["W1"])
        candidates = [
            {"new_element_id": "N1", "element_id": "EL1", "label": "W1"},
            {"new_element_id": "N2", "element_id": "EL2", "label": "W1"},
        ]
        with self.assertRaises(LookupError) as caught:
            si._plan_explicit_weighting_zone(
                spec, [{"cc_id": "CC1", "element_id": "EL-M1", "label": "M1"}],
                candidates, {"N1": 1, "N2": 1})
        message = str(caught.exception)
        self.assertIn("2 个", message)
        self.assertIn("W1(EL1)", message)
        self.assertIn("W1(EL2)", message)

    def test_two_weights_on_one_config_fail_closed(self):
        spec = self._spec({"M1": 1, "EL-M1": 0}, ["W1"])
        with self.assertRaises(LookupError) as caught:
            si._plan_explicit_weighting_zone(
                spec, [{"cc_id": "CC1", "element_id": "EL-M1", "label": "M1"}],
                [{"new_element_id": "N1", "element_id": "EL-W1", "label": "W1"}],
                {"N1": 1})
        self.assertIn("同一测风塔气象配置", str(caught.exception))

    def test_two_element_names_on_one_element_fail_closed(self):
        spec = self._spec({"M1": 1}, ["W1", "EL-W1"])
        with self.assertRaises(LookupError) as caught:
            si._plan_explicit_weighting_zone(
                spec, [{"cc_id": "CC1", "element_id": "EL-M1", "label": "M1"}],
                [{"new_element_id": "N1", "element_id": "EL-W1", "label": "W1"}],
                {"N1": 1})
        self.assertIn("同一元素", str(caught.exception))


class TestZoneVerify(unittest.TestCase):
    def _plan(self):
        result, _ = build_seed_zone()
        self.assertTrue(result.ok, result.message)
        return result.data["plan_obj"]

    def _rules(self, plan, weight="1.0", cpm_count=None):
        element_id = plan.weighting_zone_element_ids[0]
        cc_id = plan.weighting_zone_weights[0]["climatology_configuration_id"]
        return [
            ("SELECT COUNT(*) FROM dbo.WRAAnalysisWeightingZone WHERE Id=", [["1"]]),
            ("FROM dbo.WRAAnalysisWeightingZoneClimatologyWeight WHERE Zone_Id=",
             [[cc_id, weight]]),
            ("SELECT WRAAnalysisElement_Id, COUNT(*) FROM dbo."
             "WRAAnalysisComputationPointConfidenceMethod WHERE Zone_Id=",
             [[element_id, cpm_count if cpm_count is not None
               else str(plan.weighting_zone_cpm_rows_updated)]]),
        ]

    def test_verify_passes_and_reports_rows_updated(self):
        plan = self._plan()
        with mock.patch.object(si, "_rows",
                               side_effect=_fake_rows(self._rules(plan))):
            checks, rows_updated = si._verify_weighting_zone(
                DB_OK, plan, "N'" + plan.analysis_id + "'")
        self.assertTrue(all(checks.values()), checks)
        self.assertEqual(rows_updated, plan.weighting_zone_cpm_rows_updated)

    def test_verify_detects_weight_drift(self):
        plan = self._plan()
        with mock.patch.object(si, "_rows",
                               side_effect=_fake_rows(self._rules(plan, weight="0.5"))):
            checks, _ = si._verify_weighting_zone(
                DB_OK, plan, "N'" + plan.analysis_id + "'")
        self.assertFalse(checks["weighting_zone_weights"])
        self.assertTrue(checks["weighting_zone_row"])

    def test_verify_detects_cpm_row_count_drift(self):
        plan = self._plan()
        with mock.patch.object(si, "_rows",
                               side_effect=_fake_rows(self._rules(plan, cpm_count="10"))):
            checks, rows_updated = si._verify_weighting_zone(
                DB_OK, plan, "N'" + plan.analysis_id + "'")
        self.assertFalse(checks["weighting_zone_elements"])
        self.assertEqual(rows_updated, 10)

    def test_apply_rolls_back_when_zone_verify_fails(self):
        plan = self._plan()
        failed = mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                                 data={"failed": ["weighting_zone_weights"]})
        with mock.patch.object(mw, "_run_sql",
                               side_effect=[(True, "applied", None),
                                            (True, "rb", None)]) as run_sql, \
                mock.patch.object(si, "_verify", return_value=failed):
            out = si.apply_plan(DB_OK, plan)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, mw.ImportCode.VERIFY)
        self.assertIn("已自动回滚", out.message)
        run_sql.assert_any_call(DB_OK, plan.rollback_sql)


class TestZoneClone(unittest.TestCase):
    def _expectations(self, cpm_rows=None, source_zone_rows=None, extra=None):
        return _synthesis_tests.TestBuildPlan()._expectations(
            cpm_rows=cpm_rows, source_zone_rows=source_zone_rows,
            extra_rules=extra)

    def _zone_rules(self, name="源组"):
        return [
            ("FROM dbo.WRAAnalysisWeightingZone WHERE Id=",
             [_sized_row(si.T_WEIGHTING_ZONE,
                         {"Id": SRC_WZ, "Name": name, "WRAAnalysis_Id": SRC_A})]),
            ("FROM dbo.WRAAnalysisWeightingZoneClimatologyWeight WHERE Zone_Id=",
             [["W-1", "1.0", SRC_CC]]),
            ("SELECT DISTINCT WRAAnalysisElement_Id FROM dbo."
             "WRAAnalysisComputationPointConfidenceMethod WHERE Zone_Id=",
             [["E1"]]),
        ]

    def _build(self, cpm_rows=None, source_zone_rows=None, extra=None, **spec_kwargs):
        exp = self._expectations(cpm_rows=cpm_rows,
                                 source_zone_rows=source_zone_rows,
                                 extra=extra)
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1", **spec_kwargs)
        with ReadChannels(exp):
            return si.build_plan(spec, DB_OK)

    def test_clone_copies_single_source_zone(self):
        cpm_rows = [["CP1", "1157", "0", SRC_WZ, "E1", "0"],
                    ["CP2", "1158", "0", "NULL", "E2", "0"]]
        result = self._build(cpm_rows=cpm_rows, source_zone_rows=[[SRC_WZ]],
                             extra=self._zone_rules())
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(plan.weighting_zone_source, "source")
        zones = insert_of(plan.sql, "WRAAnalysisWeightingZone")
        self.assertEqual(len(zones), 1)
        self.assertEqual(_hex_payload(zones[0]["Name"]), "源组")
        weights = insert_of(plan.sql, "WRAAnalysisWeightingZoneClimatologyWeight")
        self.assertEqual(len(weights), 1)
        self.assertEqual(weights[0]["ClimatologyConfiguration_Id"],
                         "N'" + plan.climato_config_ids[0] + "'")
        self.assertEqual(weights[0]["Zone_Id"], zones[0]["Id"])
        cpm = _cpm_inserts(plan.sql)
        by_computation = {r["ComputationId"]: r for r in cpm}
        self.assertEqual(by_computation["1157"]["Zone_Id"], zones[0]["Id"])
        self.assertEqual(by_computation["1158"]["Zone_Id"], "NULL")
        self.assertEqual(len(plan.weighting_zone_element_ids), 1)
        # CPM 元素 Id 是目标综合的新 WRAAnalysisElements.Id（映射自源 E1）。
        self.assertEqual(plan.weighting_zone_cpm_rows,
                         {plan.weighting_zone_element_ids[0]: 1})
        self.assertIn("N'%s'" % plan.weighting_zone_element_ids[0],
                      by_computation["1157"]["WRAAnalysisElement_Id"])

    def test_clone_source_two_zones_is_input(self):
        result = self._build(source_zone_rows=[[SRC_WZ], ["00000000-2"]])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("2 个信任系数/权重区", result.message)

    def test_clone_weight_config_mapping_missing_is_input(self):
        rules = [
            ("FROM dbo.WRAAnalysisWeightingZone WHERE Id=",
             [_sized_row(si.T_WEIGHTING_ZONE,
                         {"Id": SRC_WZ, "Name": "源组", "WRAAnalysis_Id": SRC_A})]),
            ("FROM dbo.WRAAnalysisWeightingZoneClimatologyWeight WHERE Zone_Id=",
             [["W-1", "1.0", "NOT-CLONED-CC"]]),
        ]
        result = self._build(source_zone_rows=[[SRC_WZ]], extra=rules)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("映射缺失", result.message)
        self.assertIn("NOT-CLONED-CC", result.message)

    def test_clone_cpm_element_mapping_missing_is_input(self):
        rules = self._zone_rules()
        rules[-1] = ("SELECT DISTINCT WRAAnalysisElement_Id FROM dbo."
                     "WRAAnalysisComputationPointConfidenceMethod WHERE Zone_Id=",
                     [["E9"]])
        cpm_rows = [["CP1", "1157", "0", SRC_WZ, "E1", "0"]]
        result = self._build(cpm_rows=cpm_rows, source_zone_rows=[[SRC_WZ]],
                             extra=rules)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("元素映射缺失", result.message)
        self.assertIn("E9", result.message)

    def test_clone_dangling_cpm_zone_without_source_zone_is_input(self):
        cpm_rows = [["CP1", "1157", "0", "DANGLING-ZONE", "E1", "0"]]
        result = self._build(cpm_rows=cpm_rows, source_zone_rows=[])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("未复制的权重区", result.message)
        self.assertIn("DANGLING-ZONE", result.message)

    def test_clone_explicit_params_with_source_zone_is_input(self):
        result = self._build(source_zone_rows=[[SRC_WZ]],
                             weighting_zone_name="新组",
                             weighting_zone_weights={"EL-1": 1.0},
                             weighting_zone_elements=["EL-1"])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("同时存在", result.message)

    def test_clone_explicit_zone_when_source_has_none(self):
        extra = [
            ("SELECT Id, Label FROM dbo.Elements WHERE Id IN (",
             [["EL-1", "M1"], ["EL-2", "W2"]]),
            (ZONE_GUARD_NEEDLE, [["0"]]),
        ]
        result = self._build(source_zone_rows=[], extra=extra,
                             weighting_zone_name="新组",
                             weighting_zone_weights={"M1": 0.5},
                             weighting_zone_elements=["M1"])
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(plan.weighting_zone_source, "explicit")
        zones = insert_of(plan.sql, "WRAAnalysisWeightingZone")
        self.assertEqual(len(zones), 1)
        self.assertEqual(_hex_payload(zones[0]["Name"]), "新组")
        weight = insert_of(plan.sql,
                           "WRAAnalysisWeightingZoneClimatologyWeight")[0]
        self.assertEqual(weight["ClimatologyConfiguration_Id"],
                         "N'" + plan.climato_config_ids[0] + "'")
        self.assertEqual(weight["Weight"], "0.5")
        cpm = _cpm_inserts(plan.sql)
        by_computation = {r["ComputationId"]: r for r in cpm}
        self.assertEqual(by_computation["1157"]["Zone_Id"], zones[0]["Id"])
        self.assertEqual(by_computation["1158"]["Zone_Id"], "NULL")

    def test_clone_verify_includes_zone_checks(self):
        cpm_rows = [["CP1", "1157", "0", SRC_WZ, "E1", "0"],
                    ["CP2", "1158", "0", "NULL", "E2", "0"]]
        result = self._build(cpm_rows=cpm_rows, source_zone_rows=[[SRC_WZ]],
                             extra=self._zone_rules())
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        exp = _synthesis_tests.TestVerify()._verify_expectations(plan)
        exp += [("SELECT COUNT(*) FROM dbo.WRAAnalysisWeightingZone WHERE Id=",
                 [["1"]]),
                ("FROM dbo.WRAAnalysisWeightingZoneClimatologyWeight WHERE Zone_Id=",
                 [[plan.weighting_zone_weights[0]["climatology_configuration_id"],
                   "1.0"]]),
                ("SELECT WRAAnalysisElement_Id, COUNT(*) FROM dbo."
                 "WRAAnalysisComputationPointConfidenceMethod WHERE Zone_Id=",
                 [[plan.weighting_zone_element_ids[0], "1"]])]
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            verified = si._verify(DB_OK, plan)
        self.assertTrue(verified.ok, verified.message)
        self.assertEqual(verified.data["weighting_zone_rows_updated"], 1)


if __name__ == "__main__":
    unittest.main()
