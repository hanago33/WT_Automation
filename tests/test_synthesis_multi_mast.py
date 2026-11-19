# encoding: utf-8
"""多测风塔气象配置克隆（P1-3 克隆侧）回归测试。

覆盖：
  · 克隆源 N 行链接（N=3）-> 新综合写 N 行 WRAAnalysisClimatologyConfiguration
    + N 行 WRAAnalysis_ClimatologyConfiguration，每行各自新 Id。
  · WRAAnalysis.ReferenceClimatology_Id 指向**克隆源实际引用的那一行**的新 Id
    （不是随便第一行，也不是源 Id）。
  · 每行 Climatology_Id / Element_Id / ComputationId 沿用各自的源行。
  · --use-turbulence / --height 只作用于参考行；从属塔行原样继承源值。
  · 源引用不在链接行集合内 -> fail-closed 并点名；无链接行 -> fail-closed。
  · 回滚语句删除全部 N 行新配置（不是只删 1 行）。
  · 写后校验：N 行链接 + 引用映射（正例通过、负例被抓到）。

不触库：全部走 tests/test_synthesis_import.py 的假读通道。
"""
from __future__ import annotations

import unittest

import mup_synthesis_import as si
import mup_weather_import as mw

from tests.test_synthesis_import import (
    DB_OK, SITE_ID, CASE_ID, CFG_ID, SRC_A, SRC_CO, SRC_LP, EWR_GUID,
    ReadChannels, _sized_row, _wtt_rows, _default_wtt_values, _wtt_guard_rules,
    _schema_rows, _split_top, _add_ignore_dir_rule, _add_source_ignore_dir_rule,
)
from tests.test_synthesis_three_state import _custom_parameters_row

# 三座测风塔的气象配置：CC_A 是参考塔（ReferenceClimatology_Id 指向它）
CC_A = "aaaaaaaa-0000-0000-0000-0000000000c1"
CC_B = "aaaaaaaa-0000-0000-0000-0000000000c2"
CC_C = "aaaaaaaa-0000-0000-0000-0000000000c3"
EL_A, EL_B, EL_C = "EL-MAST-A", "EL-MAST-B", "EL-MAST-C"


def _cc_row(cc_id, computation_id, use_turbulence, height, clim="CLIM-1", element=EL_A):
    """`_clone_literals` 读 WRAAnalysisClimatologyConfiguration 的一行（列序同契约）。"""
    return [cc_id, computation_id, use_turbulence, height, "0.1", clim, element]


def _multi_mast_expectations(link_rows=None, cc_rows=None, param_row=None,
                             temporal_rows=None):
    """构造多塔克隆的假读规则。

    link_rows: [(cc_id, is_reference_flag)]，默认三塔、A 为参考。
    cc_rows:   每个源 cc 一行（按 link_rows 顺序消费）。
    temporal_rows: 源 WRAAnalysis_TemporalClimatology 的配置 Id 行（None = 该用例不读）。
    """
    if link_rows is None:
        link_rows = [[CC_A, "1"], [CC_B, "0"], [CC_C, "0"]]
    if cc_rows is None:
        cc_rows = [_cc_row(CC_A, "101", "1", "80.0", element=EL_A),
                   _cc_row(CC_B, "102", "0", "60.0", element=EL_B),
                   _cc_row(CC_C, "103", "1", "50.0", element=EL_C)]
    p_row = param_row if param_row is not None else _custom_parameters_row()
    rules = [
        ("WHERE t.name=N'ComputationObject'", _schema_rows(si.T_COMPUTATION_OBJECT)),
        ("WHERE t.name=N'WRAAnalysis'", _schema_rows(si.T_WRA_ANALYSIS)),
        ("WHERE t.name=N'WRAAnalysisClimatologyConfiguration'", _schema_rows(si.T_CLIMATO_CONFIG)),
        ("WHERE t.name=N'WRAAnalysis_ClimatologyConfiguration'", _schema_rows(si.T_LINK_CLIMATO)),
        ("WHERE t.name=N'WRAAnalysis_TemporalClimatology'", _schema_rows(si.T_LINK_TEMPORAL)),
        ("WHERE t.name=N'WRAAnalysis_CFDs'", _schema_rows(si.T_LINK_CFD)),
        ("WHERE t.name=N'WRAAnalysis_ExtremeWindIgnoredDirections'",
         _schema_rows(si.T_LINK_IGNORED_DIRECTIONS)),
        ("WHERE t.name=N'WRAAnalysisWeightingZone'", _schema_rows(si.T_WEIGHTING_ZONE)),
        ("WHERE t.name=N'WRAAnalysisWeightingZoneClimatologyWeight'",
         _schema_rows(si.T_WEIGHTING_WEIGHT)),
        ("WHERE t.name=N'WRAAnalysisElements'", _schema_rows(si.T_ELEMENTS)),
        ("WHERE t.name=N'WRAAnalysisComputationPointConfidenceMethod'", _schema_rows(si.T_CPM)),
        ("WHERE t.name=N'WRAAnalysisLargeParkConfiguration'", _schema_rows(si.T_LARGE_PARK)),
        ("WHERE t.name=N'WRAAnalysisParameters'", _schema_rows(si.T_PARAMETERS)),
        ("WHERE t.name=N'WROutputs'", _schema_rows(si.T_OUTPUTS)),
        ("WHERE t.name=N'WRAWTType'", _schema_rows(si.T_WRAWTYPE)),
        ("WHERE t.name=N'WTTypeCertification'", _schema_rows(si.T_WTTYPE_CERT)),
        ("WHERE t.name=N'WTTypeDesign'", _schema_rows(si.T_WTTYPE_DESIGN)),
        ("WHERE t.name=N'WTTypeCurveCollection'", _schema_rows(si.T_WTTYPE_CURVECOLL)),
        ("WHERE t.name=N'WTTypeCurve'", _schema_rows(si.T_WTTYPE_CURVE)),
        ("FROM dbo.Sites WHERE Id=", [[SITE_ID, "DEMO"]]),
        ("FROM dbo.Cases WHERE Parent_Id=", [[CASE_ID, "WT"]]),
        ("FROM dbo.Configurations WHERE Case_Id=", [[CFG_ID, "CaseElementConfiguration"]]),
        ("FROM dbo.Configuration_Element WHERE ConfigurationId=", [["2"]]),
        ("ORDER BY a.SynthesisNumber", [[SRC_A, "综合1", "1", SRC_CO, "2"]]),
        ("ORDER BY a.SynthesisNumber", [[SRC_A, "综合1", "1", SRC_CO, "2"]]),
        ("AND NOT EXISTS", [["0"]]),
        ("JOIN dbo.CFD cfd ON", [["CFO1", "22", "2"]]),
        ("OR a.SynthesisNumber=", [["0"]]),
        ("FROM dbo.WRAAnalysis WHERE Id=",
         [_sized_row(si.T_WRA_ANALYSIS,
                     {"Id": SRC_A, "Description": None, "Name": "综合1",
                      "SynthesisNumber": "1", "ExtremeWindReferencePointId": "1157",
                      "ExtremeWindReference_Id": EWR_GUID,
                      "ReferenceClimatology_Id": CC_A,
                      "ComputationObject_Id": SRC_CO})]),
        ("SELECT Wake_AlphaMax, SpeedReductionModel, Weibull_MethodMapping",
         [["0.075", "3", "1"]]),
        ("FROM dbo.WRAAnalysis_ClimatologyConfiguration l JOIN dbo.WRAAnalysis a",
         [[r[0], r[1]] for r in link_rows]) if isinstance(link_rows, list) else link_rows,
        ("FROM dbo.WRAAnalysisLargeParkConfiguration WHERE WRAAnalysis_Id=", [[SRC_LP]]),
        ("FROM dbo.WRAAnalysisLargeParkConfiguration WHERE Id=",
         [_sized_row(si.T_LARGE_PARK,
                     {"Id": SRC_LP, "LargeParkParameters_HMean": "100",
                      "LargeParkParameters_DMean": "100", "LargeParkParameters_Z0": "0.05",
                      "LargeParkParameters_HStart": "0", "LargeParkParameters_Ibl1": "0.05",
                      "LargeParkParameters_Ibl2": "0.3", "LargeParkThrustCurve_Id": "THR-1",
                      "WRAAnalysis_Id": SRC_A, "LargeParkParameters_Name": "场区 1"})]),
        ("SELECT Id, Discriminator, Element_Id, WindTurbineType_Id, SurfaceZone_Id",
         [["E1", "MTDWRAAnalysisElementsTurbine", "EL-1", "WT-1", "NULL"]]),
        ("FROM dbo.WRAWTType WHERE WRAAnalysis_Id=", _wtt_rows(_default_wtt_values())),
        ("FROM dbo.WRAAnalysisComputationPointConfidenceMethod",
         [["CP1", "1157", "0", "NULL", "E1", "0"]]),
        ("SELECT Id FROM dbo.WRAAnalysisWeightingZone WHERE WRAAnalysis_Id=", []),
        ("FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id=", [p_row]),
    ] + [("FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id=", [row]) for row in cc_rows]
    if temporal_rows is not None:
        rules.append(("FROM dbo.WRAAnalysis_TemporalClimatology WHERE WRAAnalysis_Id=",
                      temporal_rows))
    return _add_source_ignore_dir_rule(
        _add_ignore_dir_rule(rules + _wtt_guard_rules() * 2))


def _inserts(sql: str, table: str) -> list[dict[str, str]]:
    out = []
    for line in sql.splitlines():
        if line.startswith(f"INSERT INTO dbo.{table} "):
            names = _split_top(line[line.index("(") + 1:line.index(") VALUES")])
            vals = _split_top(line[line.index("VALUES (") + len("VALUES ("):line.rindex(");")])
            out.append(dict(zip(names, vals)))
    return out


def _unlit(literal: str) -> str:
    """SQL 字面量 N'..' -> 文本（测试自己解，不借被测代码）。"""
    text = literal.strip()
    assert text.startswith("N'") and text.endswith("'"), text
    return text[2:-1].replace("''", "'")


def _build(link_rows=None, cc_rows=None, param_row=None, temporal_rows=None,
           **spec_kwargs):
    exp = _multi_mast_expectations(link_rows=link_rows, cc_rows=cc_rows,
                                   param_row=param_row, temporal_rows=temporal_rows)
    spec = si.SynthesisSpec(site="DEMO", clone_from="综合1", **spec_kwargs)
    with ReadChannels(exp):
        result = si.build_plan(spec, DB_OK)
    return result


class TestMultiMastClone(unittest.TestCase):
    def test_three_masts_clone_three_rows(self):
        """N=3：写 3 行配置 + 3 行链接，各自新 Id，且互不相同。"""
        result = _build()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]

        cfg = _inserts(plan.sql, "WRAAnalysisClimatologyConfiguration")
        links = _inserts(plan.sql, "WRAAnalysis_ClimatologyConfiguration")
        self.assertEqual(len(cfg), 3)
        self.assertEqual(len(links), 3)

        new_ids = [_unlit(r["Id"]) for r in cfg]
        self.assertEqual(len(set(new_ids)), 3)
        self.assertEqual(sorted(new_ids), sorted(_unlit(l["WRAAnalysisClimatologyConfiguration_Id"])
                                                for l in links))
        # 源 Id 不得出现在新行里
        for src in (CC_A, CC_B, CC_C):
            self.assertNotIn(src, new_ids)
        self.assertEqual(len(plan.climato_config_ids), 3)
        self.assertEqual(plan.climato_source_ids, [CC_A, CC_B, CC_C])

    def test_reference_points_to_the_source_referenced_row(self):
        """ReferenceClimatology_Id 必须映射到源引用行（CC_A）的新 Id，而不是第一行/源 Id。"""
        result = _build()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        wra = _inserts(plan.sql, "WRAAnalysis")[0]
        ref_new = _unlit(wra["ReferenceClimatology_Id"])
        self.assertEqual(ref_new, plan.climato_config_ids[0])
        self.assertNotEqual(ref_new, CC_A)
        self.assertEqual(plan.reference_climatology_source_id, CC_A)
        # 配置行本身也得存在，且 Element_Id 是参考塔
        cfg = _inserts(plan.sql, "WRAAnalysisClimatologyConfiguration")
        by_id = {_unlit(r["Id"]): r for r in cfg}
        self.assertEqual(_unlit(by_id[ref_new]["Element_Id"]), EL_A)

    def test_reference_not_first_row_still_maps(self):
        """参考行排在链接序末尾时也必须精确映射（不能靠「取第一行」蒙对）。"""
        link_rows = [[CC_A, "0"], [CC_B, "0"], [CC_C, "1"]]
        cc_rows = [_cc_row(CC_A, "101", "0", "80.0", element=EL_A),
                   _cc_row(CC_B, "102", "0", "60.0", element=EL_B),
                   _cc_row(CC_C, "103", "0", "50.0", element=EL_C)]
        result = _build(link_rows=link_rows, cc_rows=cc_rows)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        wra = _inserts(plan.sql, "WRAAnalysis")[0]
        self.assertEqual(_unlit(wra["ReferenceClimatology_Id"]), plan.climato_config_ids[2])
        self.assertEqual(plan.reference_climatology_source_id, CC_C)

    def test_per_row_columns_kept_from_each_source_row(self):
        """每行的 Climatology_Id / Element_Id / ComputationId 来自各自的源行。"""
        result = _build()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        cfg = _inserts(plan.sql, "WRAAnalysisClimatologyConfiguration")
        by_element = {_unlit(r["Element_Id"]): r for r in cfg}
        self.assertEqual(set(by_element), {EL_A, EL_B, EL_C})
        self.assertEqual(by_element[EL_A]["ComputationId"], "101")
        self.assertEqual(by_element[EL_B]["ComputationId"], "102")
        self.assertEqual(by_element[EL_C]["ComputationId"], "103")
        self.assertEqual(_unlit(by_element[EL_B]["Climatology_Id"]), "CLIM-1")

    def test_use_turbulence_override_only_touches_reference_row(self):
        """--use-turbulence=false 只改参考行；从属塔保留各自的源值（B=0、C=1）。"""
        result = _build(use_turbulence=False)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        cfg = {_unlit(r["Element_Id"]): r for r in
               _inserts(plan.sql, "WRAAnalysisClimatologyConfiguration")}
        self.assertEqual(cfg[EL_A]["UseTurbulence"], "0")   # 参考行被显式关闭
        self.assertEqual(cfg[EL_B]["UseTurbulence"], "0")   # 源本来就是 0
        self.assertEqual(cfg[EL_C]["UseTurbulence"], "1")   # 源是 1，未被主塔设置改写

    def test_height_override_only_touches_reference_row(self):
        """--height 只改参考行的 SelectedHeight；从属塔高度不变。"""
        result = _build(height=120.0)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        cfg = {_unlit(r["Element_Id"]): r for r in
               _inserts(plan.sql, "WRAAnalysisClimatologyConfiguration")}
        self.assertEqual(float(cfg[EL_A]["SelectedHeight"]), 120.0)
        self.assertEqual(float(cfg[EL_B]["SelectedHeight"]), 60.0)
        self.assertEqual(float(cfg[EL_C]["SelectedHeight"]), 50.0)
        self.assertEqual(plan.spec.height, 120.0)

    def test_unspecified_overrides_inherit_each_row(self):
        """未指定时三行全部原样继承（含 UseTurbulence=1 的 C 塔）。"""
        result = _build()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        cfg = {_unlit(r["Element_Id"]): r for r in
               _inserts(plan.sql, "WRAAnalysisClimatologyConfiguration")}
        self.assertEqual(cfg[EL_A]["UseTurbulence"], "1")
        self.assertEqual(cfg[EL_C]["UseTurbulence"], "1")
        self.assertEqual(float(cfg[EL_B]["SelectedHeight"]), 60.0)
        # 有效值取自参考行
        self.assertTrue(plan.spec.use_turbulence)
        self.assertEqual(plan.spec.height, 80.0)

    def test_rollback_deletes_all_new_config_rows(self):
        """回滚必须删掉全部 N 行新配置（不是只删 1 行）。"""
        result = _build()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertIn("DELETE FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id IN (", plan.rollback_sql)
        for new_id in plan.climato_config_ids:
            self.assertIn(new_id, plan.rollback_sql)
        self.assertIn("DELETE FROM dbo.WRAAnalysis_ClimatologyConfiguration", plan.rollback_sql)

    def test_duplicate_source_link_rows_fail_closed(self):
        """P2-5：源链接行重复 -> 先于 INSERT fail-closed（不是撞主键的 DB_WRITE）。"""
        link_rows = [[CC_A, "1"], [CC_A, "0"], [CC_B, "0"]]
        cc_rows = [_cc_row(CC_A, "101", "1", "80.0", element=EL_A),
                   _cc_row(CC_B, "102", "0", "60.0", element=EL_B)]
        result = _build(link_rows=link_rows, cc_rows=cc_rows)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("链接行重复", result.message)
        self.assertIn("3 行指向 2 个配置", result.message)

    def test_source_row_with_null_climatology_fails_closed(self):
        """P2-4：源气象行 Climatology_Id 为 NULL -> fail-closed，不静默克隆 NULL。"""
        cc_rows = [_cc_row(CC_A, "101", "1", "80.0", clim="NULL", element=EL_A),
                   _cc_row(CC_B, "102", "0", "60.0", element=EL_B)]
        link_rows = [[CC_A, "1"], [CC_B, "0"]]
        result = _build(link_rows=link_rows, cc_rows=cc_rows)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("Climatology_Id 为 NULL", result.message)

    def test_reference_row_with_null_height_fails_closed(self):
        """P2-4：参考行 SelectedHeight 为 NULL -> fail-closed（--height 可解）。"""
        cc_rows = [_cc_row(CC_A, "101", "1", "NULL", element=EL_A),
                   _cc_row(CC_B, "102", "0", "60.0", element=EL_B)]
        link_rows = [[CC_A, "1"], [CC_B, "0"]]
        result = _build(link_rows=link_rows, cc_rows=cc_rows)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("SelectedHeight 为 NULL", result.message)

        ok = _build(link_rows=link_rows, cc_rows=cc_rows, height=80.0)
        self.assertTrue(ok.ok, ok.message)

    def test_source_reference_outside_links_fails_closed(self):
        """源引用不在链接行集合内（命中 0 行）-> fail-closed 并点名。"""
        link_rows = [[CC_A, "0"], [CC_B, "0"]]
        cc_rows = [_cc_row(CC_A, "101", "0", "80.0", element=EL_A),
                   _cc_row(CC_B, "102", "0", "60.0", element=EL_B)]
        result = _build(link_rows=link_rows, cc_rows=cc_rows)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("ReferenceClimatology_Id", result.message)
        self.assertIn("不在其 2 行气象配置链接内", result.message)

    def test_source_without_links_fails_closed(self):
        """源综合没有任何气象配置链接行 -> fail-closed。"""
        result = _build(link_rows=[])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("没有气象配置链接行", result.message)

    def test_duplicate_reference_rows_fail_closed(self):
        """两行同时被标为引用（数据自相矛盾）-> fail-closed。"""
        link_rows = [[CC_A, "1"], [CC_B, "1"]]
        cc_rows = [_cc_row(CC_A, "101", "0", "80.0", element=EL_A),
                   _cc_row(CC_B, "102", "0", "60.0", element=EL_B)]
        result = _build(link_rows=link_rows, cc_rows=cc_rows)
        self.assertFalse(result.ok)
        self.assertIn("命中 2 行", result.message)

    def test_script_stays_pure_ascii(self):
        """N 行克隆的 apply/rollback 脚本仍必须纯 ASCII（代码页不变式）。"""
        result = _build()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        plan.sql.encode("ascii")
        plan.rollback_sql.encode("ascii")


class TestMultiMastVerify(unittest.TestCase):
    """写后校验：N 行链接 + 引用映射。"""

    def _verify_expectations(self, plan, link_flags=None, ref_hits="1", n_links=None,
                             new_rows=None, src_rows=None, temporal_rows=None):
        link_flags = [True] * len(plan.climato_config_ids) if link_flags is None else link_flags
        n_links = sum(link_flags) if n_links is None else n_links
        new_rows = new_rows if new_rows is not None else [
            [nid, "1" if i == 0 else "0", h, "CLIM-1", el, cid]
            for i, (nid, h, el, cid) in enumerate(zip(
                plan.climato_config_ids, ["80.0", "60.0", "50.0"],
                [EL_A, EL_B, EL_C], ["101", "102", "103"]))]
        src_rows = src_rows if src_rows is not None else [
            [sid, "1" if i == 0 else "0", h, "CLIM-1", el, cid]
            for i, (sid, h, el, cid) in enumerate(zip(
                plan.climato_source_ids, ["80.0", "60.0", "50.0"],
                [EL_A, EL_B, EL_C], ["101", "102", "103"]))]
        expected_temporal = list(getattr(plan, "temporal_config_ids", []) or [])
        counts = ["1", "1", "1", str(len(plan.climato_config_ids)),
                  str(n_links), str(plan.element_count), str(plan.cpm_insert_count),
                  str(plan.cfd_count), "1", str(len(expected_temporal)),
                  "1", str(plan.wt_type_count)]
        rules = [
            ("COUNT(*) FROM dbo.ComputationObject WHERE Id=", [counts]),
            ("SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id=", [["1"]]),
            ("SELECT CFD_Id FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections WHERE",
             [[i] for i in getattr(plan, "extreme_wind_ignore_cfd_ids", [])]),
            ("AND WindTurbineType_Id NOT IN (SELECT Id FROM dbo.WRAWTType", [["0"]]),
            ("EXCEPT SELECT Name, Version, WindTurbineTypeId",
             [[str(plan.wt_type_count), str(plan.wt_type_count), "0",
               str(plan.wt_type_count), str(plan.wt_type_count),
               str(4 * plan.wt_type_count)]]),
            ("JOIN dbo.CFD cfd", [[str(plan.cfd_count)]]),
            ("ISNULL(SUM(ComputationId),0), COUNT(DISTINCT ComputationId)", [["2315", "1"]]),
            ("ISNULL(SUM(ComputationId),0), COUNT(DISTINCT ComputationId)", [["2315", "1"]]),
            ("FROM dbo.WRAAnalysisElements s", [[str(plan.element_count)]]),
            # G5：克隆源 Element_Id 悬空扫描（0 = 无悬空）
            ("NOT EXISTS (SELECT 1 FROM dbo.Elements el", [["0"]]),
            ("FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id IN (", new_rows),
            ("JOIN dbo.WRAAnalysisClimatologyConfiguration c", src_rows),
            ("AND a.ReferenceClimatology_Id=", [[ref_hits]]),
            ("SELECT Climatology_ReferenceAirDensity",
             [["1.225", "0.0", "22.5", "0", "0", "0",
               str(int(bool(plan.spec.compute_temporal))), "0.075", "3", "1",
               str(plan.overrides["effective_parallel_core"]),
               str(plan.overrides["effective_compute_iec"])]]),
            ("SELECT ExtremeWindReferencePointId, ExtremeWindReference_Id", [["1157", EWR_GUID]]),
            ("SELECT ExtremeWindReferencePointId, ExtremeWindReference_Id", [["1157", EWR_GUID]]),
            ("AND a.Id<>", [["0"]]),
        ]
        if expected_temporal:
            rules.append((
                "SELECT WRAAnalysisClimatologyConfiguration_Id "
                "FROM dbo.WRAAnalysis_TemporalClimatology",
                temporal_rows if temporal_rows is not None
                else [[i] for i in expected_temporal]))
        rules += [(("SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE "
                    "WTTypeCurveCollection_Id=N'" + new + "'"), [["1"]])
                  for new, _src in plan.wtt_copy_pairs]
        rules += [("SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=N'",
                   [["1"]]) for _new, _src in plan.wtt_copy_pairs]
        return rules

    def _plan(self):
        result = _build()
        self.assertTrue(result.ok, result.message)
        return result.data["plan_obj"]

    def test_verify_passes_for_three_masts(self):
        from tests.test_synthesis_import import _fake_rows
        from unittest import mock
        plan = self._plan()
        with mock.patch.object(si, "_rows",
                               side_effect=_fake_rows(self._verify_expectations(plan))):
            result = si._verify(DB_OK, plan)
        self.assertTrue(result.ok, result.message)

    def test_verify_detects_wrong_link_count(self):
        from tests.test_synthesis_import import _fake_rows
        from unittest import mock
        plan = self._plan()
        exp = self._verify_expectations(plan, n_links=2)
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("counts", result.data["failed"])

    def test_verify_detects_broken_reference_mapping(self):
        from tests.test_synthesis_import import _fake_rows
        from unittest import mock
        plan = self._plan()
        exp = self._verify_expectations(plan, ref_hits="0")
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("climato_reference_in_links", result.data["failed"])

    def test_verify_detects_secondary_row_column_drift(self):
        """从属塔行若被主塔设置改写（UseTurbulence 变了），校验必须抓到。"""
        from tests.test_synthesis_import import _fake_rows
        from unittest import mock
        plan = self._plan()
        drifted = [[nid, "1" if i == 0 else "0", h, "CLIM-1", el, cid]
                   for i, (nid, h, el, cid) in enumerate(zip(
                       plan.climato_config_ids, ["80.0", "60.0", "50.0"],
                       [EL_A, EL_B, EL_C], ["101", "102", "103"]))]
        drifted[1][1] = "1"   # B 塔源是 0，新行写成 1
        exp = self._verify_expectations(plan, new_rows=drifted)
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("climato_config", result.data["failed"])

    def test_verify_detects_reference_height_drift(self):
        from tests.test_synthesis_import import _fake_rows
        from unittest import mock
        plan = self._plan()
        # 参考行高度回读 81.0，但计划是 80.0 -> climato_config 失败
        drifted = [[nid, "1" if i == 0 else "0", h, "CLIM-1", el, cid]
                   for i, (nid, h, el, cid) in enumerate(zip(
                       plan.climato_config_ids, ["81.0", "60.0", "50.0"],
                       [EL_A, EL_B, EL_C], ["101", "102", "103"]))]
        exp = self._verify_expectations(plan, new_rows=drifted)
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("climato_config", result.data["failed"])


class TestTemporalClimatologyClone(unittest.TestCase):
    """P2-1 收口：temporal 链接行按**源对象的显式选择**逐行克隆，条数与源一致。

    旧实现多塔时恒写 1 条指向参考行，verify 把 1 钉成期望值 —— 未取证推断。
    """

    def _params(self, temporal):
        return _custom_parameters_row(Global_ComputeTemporalSynthesis=temporal)

    def test_clones_source_selection_not_from_tower_count(self):
        """源 3 塔只选了 2 座（B、C）-> 新综合写 2 行，映射到 B/C 的新 Id。"""
        result = _build(param_row=self._params("1"),
                        temporal_rows=[[CC_B], [CC_C]])
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        rows = _inserts(plan.sql, "WRAAnalysis_TemporalClimatology")
        self.assertEqual(len(rows), 2)
        src_to_new = dict(zip(plan.climato_source_ids, plan.climato_config_ids))
        self.assertEqual(
            sorted(_unlit(r["WRAAnalysisClimatologyConfiguration_Id"]) for r in rows),
            sorted([src_to_new[CC_B], src_to_new[CC_C]]))
        self.assertEqual(plan.temporal_config_ids,
                         [src_to_new[CC_B], src_to_new[CC_C]])
        self.assertEqual(plan.temporal_source_ids, [CC_B, CC_C])
        # 条数少于塔数时给出「未从塔数推断」的 warning
        warnings = " ".join(w["message"] for w in result.data["warnings"])
        self.assertIn("未从塔数推断", warnings)

    def test_single_tower_source_one_row(self):
        link_rows = [[CC_A, "1"]]
        cc_rows = [_cc_row(CC_A, "101", "1", "80.0", element=EL_A)]
        result = _build(link_rows=link_rows, cc_rows=cc_rows,
                        param_row=self._params("1"), temporal_rows=[[CC_A]])
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(len(_inserts(plan.sql, "WRAAnalysis_TemporalClimatology")), 1)

    def test_source_flag_on_without_links_fails_closed(self):
        result = _build(param_row=self._params("1"), temporal_rows=[])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("Global_ComputeTemporalSynthesis=1", result.message)
        self.assertIn("没有WRAAnalysis_TemporalClimatology", result.message.replace(" ", ""))

    def test_temporal_link_outside_climatology_set_fails_closed(self):
        result = _build(param_row=self._params("1"),
                        temporal_rows=[["bbbbbbbb-0000-0000-0000-00000000dead"]])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("不在其气象配置集合内", result.message)

    def test_duplicate_temporal_links_fail_closed(self):
        result = _build(param_row=self._params("1"), temporal_rows=[[CC_A], [CC_A]])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("时序链接行重复", result.message)

    def test_explicit_off_writes_no_links_and_reads_nothing(self):
        """显式 --no-compute-temporal 仍是最强覆盖：不读源的时序表、不写行。"""
        result = _build(param_row=self._params("1"), compute_temporal=False)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(_inserts(plan.sql, "WRAAnalysis_TemporalClimatology"), [])
        self.assertEqual(plan.temporal_config_ids, [])

    def test_explicit_on_without_source_selection_rejects_multi_mast(self):
        result = _build(param_row=self._params("0"), compute_temporal=True,
                        temporal_rows=[])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("无法推断参与时序合成的塔", result.message)

    def test_verify_expects_source_count(self):
        from tests.test_synthesis_import import _fake_rows
        from unittest import mock
        result = _build(param_row=self._params("1"),
                        temporal_rows=[[CC_B], [CC_C]])
        plan = result.data["plan_obj"]
        with mock.patch.object(si, "_rows",
                               side_effect=_fake_rows(self._verify_expectations(plan))):
            verified = si._verify(DB_OK, plan)
        self.assertTrue(verified.ok, verified.message)
        self.assertTrue(verified.data["checks"]["temporal_links"])

    def test_verify_detects_temporal_row_drift(self):
        from tests.test_synthesis_import import _fake_rows
        from unittest import mock
        result = _build(param_row=self._params("1"),
                        temporal_rows=[[CC_B], [CC_C]])
        plan = result.data["plan_obj"]
        # 只回读了 1 行（期望 2 行）
        exp = self._verify_expectations(plan, temporal_rows=[[plan.temporal_config_ids[0]]])
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            verified = si._verify(DB_OK, plan)
        self.assertFalse(verified.ok)
        self.assertIn("temporal_links", verified.data["failed"])

    def _verify_expectations(self, plan, temporal_rows=None):
        return TestMultiMastVerify()._verify_expectations(plan, temporal_rows=temporal_rows)


if __name__ == "__main__":
    unittest.main()
