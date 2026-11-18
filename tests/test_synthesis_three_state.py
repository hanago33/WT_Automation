# encoding: utf-8
"""回归与单元测试：综合写者 P0-2 三态继承（None / 显式 True/False / 显式数值）。

覆盖矩阵：
  1. CLI 命令行解析：8 个参数默认全 None；提供 --foo / --no-foo 反向开关。
  2. SynthesisSpec：8 个参数默认全 None，不再 bool() 折叠；负数校验仅对非 None 有效。
  3. 克隆路径三态继承：
     - 克隆源 compute_wake=1、未传 -> 新综合=1；显式 --no-compute-wake -> 0；显式 --compute-wake -> 1。
     - 克隆源 compute_temporal=1、未传 -> 新综合有 WRAAnalysis_TemporalClimatology 链接行；
       显式 --no-compute-temporal -> 不建链接。
     - 克隆源 UseTurbulence=1、未传 -> 新行 UseTurbulence=1；显式 --no-use-turbulence -> 0。
     - 克隆源 density/altitude/sector_step 非默认、未传 -> 原样继承。
     - 克隆源 =0、未传 -> 0（不能因源行有值就误判为覆盖）。
  4. Seed 路径：
     - 未传 -> 使用表单默认（density=1.225, altitude=0.0, sector_step=22.5, 各开关=0/不建链接）。
     - 显式指定 -> 写入显式值。
"""
from __future__ import annotations

import unittest
from unittest import mock

import mup_synthesis_import as si
import mup_weather_import as mw
from tests.test_synthesis_import import (
    DB_OK, SITE_ID, CASE_ID, CFG_ID, SRC_A, SRC_CO, SRC_CC, SRC_LP, EWR_GUID,
    ReadChannels, _sized_row, _wtt_rows, _default_wtt_values, _wtt_guard_rules,
    _schema_rows, _split_top, _add_ignore_dir_rule, _add_source_ignore_dir_rule,
)


def _custom_parameters_row(**custom):
    vals = {c: "0.0" for c in si.T_PARAMETERS}
    vals["Climatology_ReferenceAirDensity"] = "1.225"
    vals["Climatology_ReferenceAirDensityAltitude"] = "0.0"
    vals["Global_SectorStep"] = "22.5"
    vals["Wake_AlphaMax"] = "0.075"
    vals["SpeedReductionModel"] = "3"
    vals["Weibull_MethodMapping"] = "1"
    # E1/E2（2026-11-18）：源行按库内合法形态给默认值，避免先撞参数语义守卫。
    vals["Global_ParallelCore"] = "4"
    vals["Global_ComputeIec"] = "1"
    for k, v in custom.items():
        vals[k] = str(v)
    return [vals[c] for c in si.T_PARAMETERS]


def _build_clone_expectations(param_row=None, cc_row=None, ewr_token=EWR_GUID,
                              temporal_rows=None, ti_rows=None):
    """构造克隆路径的最小标准假读规则。

    temporal_rows：源 WRAAnalysis_TemporalClimatology 的配置 Id 行（None = 该用例不读，
    即源 compute_temporal 未打开或显式关闭）。
    ti_rows：显式 --use-turbulence 1 硬门查 ClimatologyHeights h 的 TI/TISD 计数行
    （None = 该用例不查；[["1"]] 有 TI/TISD、[["0"]] 没有）。
    """
    p_row = param_row if param_row is not None else _custom_parameters_row()
    c_row = cc_row if cc_row is not None else [SRC_CC, "5", "0", "80.0", "0.1", "CLIM-1", "EL-1"]
    exp = [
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
        ("JOIN dbo.CFD cfd ON", [["CFO1", "22", "2"], ["CFO2", "45", "2"], ["CFO3", "67", "2"]]),
        ("OR a.SynthesisNumber=", [["0"]]),
        ("FROM dbo.WRAAnalysis WHERE Id=",
         [_sized_row(si.T_WRA_ANALYSIS,
                     {"Id": SRC_A, "Description": None, "Name": "综合1",
                      "SynthesisNumber": "1", "ExtremeWindReferencePointId": "1157",
                      "ExtremeWindReference_Id": ewr_token,
                      "ReferenceClimatology_Id": SRC_CC,
                      "ComputationObject_Id": SRC_CO})]),
        ("SELECT Wake_AlphaMax, SpeedReductionModel, Weibull_MethodMapping",
         [["0.075", "3", "1"]]),
        ("FROM dbo.WRAAnalysis_ClimatologyConfiguration l JOIN dbo.WRAAnalysis a",
         [[SRC_CC, "1"]]),
        ("FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id=",
         [c_row]),
        ("FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id=",
         [c_row]),
        ("FROM dbo.WRAAnalysisLargeParkConfiguration WHERE WRAAnalysis_Id=",
         [[SRC_LP]]),
        ("FROM dbo.WRAAnalysisLargeParkConfiguration WHERE Id=",
         [_sized_row(si.T_LARGE_PARK,
                     {"Id": SRC_LP, "LargeParkParameters_HMean": "100",
                      "LargeParkParameters_DMean": "100", "LargeParkParameters_Z0": "0.05",
                      "LargeParkParameters_HStart": "0", "LargeParkParameters_Ibl1": "0.05",
                      "LargeParkParameters_Ibl2": "0.3", "LargeParkThrustCurve_Id": "THR-1",
                      "WRAAnalysis_Id": SRC_A,
                      "LargeParkParameters_Name": "场区 1"})]),
        ("SELECT Id, Discriminator, Element_Id, WindTurbineType_Id, SurfaceZone_Id",
         [["E1", "MTDWRAAnalysisElementsTurbine", "EL-1", "WT-1", "NULL"],
          ["E2", "MTDWRAAnalysisElementsTurbine", "EL-2", "WT-2", "NULL"]]),
        ("FROM dbo.WRAWTType WHERE WRAAnalysis_Id=",
         _wtt_rows(_default_wtt_values())),
        ("FROM dbo.WRAAnalysisComputationPointConfidenceMethod",
         [["CP1", "1157", "0", "NULL", "E1", "0"],
          ["CP2", "1158", "0", "NULL", "E2", "0"]]),
        ("SELECT Id FROM dbo.WRAAnalysisWeightingZone WHERE WRAAnalysis_Id=", []),
        ("FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id=",
         [p_row]),
    ] + _wtt_guard_rules() * 2
    if temporal_rows is not None:
        exp.append(("FROM dbo.WRAAnalysis_TemporalClimatology WHERE WRAAnalysis_Id=",
                    temporal_rows))
    if ti_rows is not None:
        exp.append(("FROM dbo.ClimatologyHeights h", ti_rows))
    return _add_source_ignore_dir_rule(_add_ignore_dir_rule(exp))


def _get_insert_values(sql: str, table: str) -> dict[str, str]:
    for line in sql.splitlines():
        if line.startswith(f"INSERT INTO dbo.{table} "):
            names = _split_top(line[line.index("(") + 1:line.index(") VALUES")])
            vals = _split_top(line[line.index("VALUES (") + len("VALUES ("):line.rindex(");")])
            return dict(zip(names, vals))
    raise AssertionError(f"SQL 中未找到 INSERT INTO dbo.{table}")


class TestThreeStateCliAndSpec(unittest.TestCase):
    """测试 CLI 解析器与 SynthesisSpec 的三态行为。"""

    def test_cli_parser_defaults_are_none(self):
        p = si._build_parser()
        args = p.parse_args(["--site", "DEMO", "--db", DB_OK])
        self.assertIsNone(args.density)
        self.assertIsNone(args.altitude)
        self.assertIsNone(args.sector_step)
        self.assertIsNone(args.use_turbulence)
        self.assertIsNone(args.compute_profiles)
        self.assertIsNone(args.compute_wake)
        self.assertIsNone(args.compute_curtailment)
        self.assertIsNone(args.compute_temporal)

    def test_cli_parser_boolean_optional_flags(self):
        p = si._build_parser()
        # 显式 True
        args_t = p.parse_args([
            "--site", "DEMO", "--db", DB_OK,
            "--use-turbulence", "--compute-profiles", "--compute-wake",
            "--compute-curtailment", "--compute-temporal"
        ])
        self.assertTrue(args_t.use_turbulence)
        self.assertTrue(args_t.compute_profiles)
        self.assertTrue(args_t.compute_wake)
        self.assertTrue(args_t.compute_curtailment)
        self.assertTrue(args_t.compute_temporal)

        # 显式 False (--no-*)
        args_f = p.parse_args([
            "--site", "DEMO", "--db", DB_OK,
            "--no-use-turbulence", "--no-compute-profiles", "--no-compute-wake",
            "--no-compute-curtailment", "--no-compute-temporal"
        ])
        self.assertFalse(args_f.use_turbulence)
        self.assertFalse(args_f.compute_profiles)
        self.assertFalse(args_f.compute_wake)
        self.assertFalse(args_f.compute_curtailment)
        self.assertFalse(args_f.compute_temporal)

    def test_cli_parser_numeric_flags(self):
        p = si._build_parser()
        args = p.parse_args([
            "--site", "DEMO", "--db", DB_OK,
            "--density", "1.18", "--altitude", "150.5", "--sector-step", "15.0"
        ])
        self.assertEqual(args.density, 1.18)
        self.assertEqual(args.altitude, 150.5)
        self.assertEqual(args.sector_step, 15.0)

    def test_spec_init_defaults_and_validation(self):
        s = si.SynthesisSpec(site="DEMO")
        self.assertIsNone(s.density)
        self.assertIsNone(s.altitude)
        self.assertIsNone(s.sector_step)
        self.assertIsNone(s.use_turbulence)
        self.assertIsNone(s.compute_profiles)
        self.assertIsNone(s.compute_wake)
        self.assertIsNone(s.compute_curtailment)
        self.assertIsNone(s.compute_temporal)
        self.assertEqual(s.validate(), [])

        # 显式非负通过
        s_valid = si.SynthesisSpec(site="DEMO", density=1.2, altitude=0.0, sector_step=22.5)
        self.assertEqual(s_valid.validate(), [])

        # 显式负数报错
        s_bad = si.SynthesisSpec(site="DEMO", density=-1.0, altitude=-5.0, sector_step=-10.0)
        issues = s_bad.validate()
        self.assertEqual(len(issues), 3)
        self.assertTrue(all(i.code == mw.ImportCode.INPUT for i in issues))


class TestThreeStateCloneInheritance(unittest.TestCase):
    """测试克隆路径对 8 个字段的三态继承与覆盖。"""

    def test_clone_inherits_compute_wake_when_unspecified(self):
        """克隆源 compute_wake=1、未传 -> 新综合=1；显式 --no-compute-wake -> 0。"""
        # 源有 compute_wake=1
        src_params = _custom_parameters_row(Global_ComputeWake="1")
        exp = _build_clone_expectations(param_row=src_params)
        with ReadChannels(exp):
            plan_unspec = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK).data["plan_obj"]
        p_vals = _get_insert_values(plan_unspec.sql, "WRAAnalysisParameters")
        self.assertEqual(p_vals["Global_ComputeWake"], "1")
        self.assertTrue(plan_unspec.spec.compute_wake)
        self.assertTrue(plan_unspec.overrides["compute_wake"])

        # 显式 --no-compute-wake (False)
        exp2 = _build_clone_expectations(param_row=src_params)
        with ReadChannels(exp2):
            plan_override = si.build_plan(
                si.SynthesisSpec(site="DEMO", clone_from="综合1", compute_wake=False), DB_OK).data["plan_obj"]
        p_vals2 = _get_insert_values(plan_override.sql, "WRAAnalysisParameters")
        self.assertEqual(p_vals2["Global_ComputeWake"], "0")
        self.assertFalse(plan_override.spec.compute_wake)
        self.assertFalse(plan_override.overrides["compute_wake"])

    def test_clone_explicit_true_overrides_source_zero_for_all_flags(self):
        """逐字段：源四项开关全 0 时显式 true 必须写 1（四态开关 + 湍流）。"""
        src_params = _custom_parameters_row()          # 四项开关全 0
        exp = _build_clone_expectations(param_row=src_params, temporal_rows=[])
        with ReadChannels(exp):
            plan = si.build_plan(si.SynthesisSpec(
                site="DEMO", clone_from="综合1",
                compute_profiles=True, compute_wake=True, compute_curtailment=True,
                compute_temporal=True), DB_OK).data["plan_obj"]
        p_vals = _get_insert_values(plan.sql, "WRAAnalysisParameters")
        self.assertEqual(p_vals["Global_ComputeWindSpeedProfiles"], "1")
        self.assertEqual(p_vals["Global_ComputeWake"], "1")
        self.assertEqual(p_vals["Global_ComputeCurtailment"], "1")
        self.assertEqual(p_vals["Global_ComputeTemporalSynthesis"], "1")
        self.assertTrue(plan.temporal)
        self.assertTrue(plan.spec.compute_temporal)
        temporal_inserts = [ln for ln in plan.sql.splitlines()
                            if ln.startswith("INSERT INTO dbo.WRAAnalysis_TemporalClimatology ")]
        self.assertEqual(len(temporal_inserts), 1)

        # 源 UseTurbulence=0，显式 true -> 1（源气象高度已有 TI/TISD，硬门放行）
        exp2 = _build_clone_expectations(
            param_row=src_params,
            cc_row=[SRC_CC, "5", "0", "80.0", "0.1", "CLIM-1", "EL-1"],
            ti_rows=[["1"]])
        with ReadChannels(exp2):
            plan_t = si.build_plan(si.SynthesisSpec(
                site="DEMO", clone_from="综合1", use_turbulence=True), DB_OK).data["plan_obj"]
        cc_vals = _get_insert_values(plan_t.sql, "WRAAnalysisClimatologyConfiguration")
        self.assertEqual(cc_vals["UseTurbulence"], "1")
        self.assertTrue(plan_t.spec.use_turbulence)

    def test_clone_explicit_true_without_ti_fails_closed(self):
        """克隆显式 --use-turbulence 1 但源气象高度无 TI/TISD -> fail-closed，未写库。"""
        exp = _build_clone_expectations(
            cc_row=[SRC_CC, "5", "0", "80.0", "0.1", "CLIM-1", "EL-1"],
            ti_rows=[["0"]])
        with ReadChannels(exp):
            result = si.build_plan(
                si.SynthesisSpec(site="DEMO", clone_from="综合1", use_turbulence=True), DB_OK)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("没有导入湍流强度 TI/TISD", result.message)
        self.assertIn("80.0", result.message)
        self.assertIn("问答第10期", result.message)
        self.assertIn("fail-closed", result.message)

    def test_clone_pure_inheritance_does_not_query_ti(self):
        """未传 --use-turbulence（纯继承源值）不查 TI 表——源状态权威，不重新解释。"""
        src_cc = [SRC_CC, "5", "1", "80.0", "0.1", "CLIM-1", "EL-1"]  # 源 UseTurbulence=1
        exp = _build_clone_expectations(cc_row=src_cc)               # 不给 ti_rows
        with ReadChannels(exp):
            plan = si.build_plan(
                si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK).data["plan_obj"]
        cc_vals = _get_insert_values(plan.sql, "WRAAnalysisClimatologyConfiguration")
        self.assertEqual(cc_vals["UseTurbulence"], "1")

    def test_clone_explicit_true_null_height_saved_by_flag_height(self):
        """clone 显式 true + 源 SelectedHeight=NULL + --height 80 + 有 TI -> 计划成功
        （钉住 --height 可救 NULL 高度，硬门按覆盖后的有效高度查 TI）。"""
        exp = _build_clone_expectations(
            cc_row=[SRC_CC, "5", "0", "NULL", "0.1", "CLIM-1", "EL-1"],
            ti_rows=[["1"]])
        with ReadChannels(exp):
            plan = si.build_plan(
                si.SynthesisSpec(site="DEMO", clone_from="综合1", use_turbulence=True,
                                 height=80.0), DB_OK).data["plan_obj"]
        cc_vals = _get_insert_values(plan.sql, "WRAAnalysisClimatologyConfiguration")
        self.assertEqual(cc_vals["UseTurbulence"], "1")
        self.assertEqual(float(cc_vals["SelectedHeight"]), 80.0)

    def test_clone_inherits_profiles_and_curtailment_when_unspecified(self):
        """逐字段：compute_profiles / compute_curtailment 未指定时继承源值（1）。"""
        src_params = _custom_parameters_row(
            Global_ComputeWindSpeedProfiles="1", Global_ComputeCurtailment="1")
        exp = _build_clone_expectations(param_row=src_params)
        with ReadChannels(exp):
            plan = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK).data["plan_obj"]
        p_vals = _get_insert_values(plan.sql, "WRAAnalysisParameters")
        self.assertEqual(p_vals["Global_ComputeWindSpeedProfiles"], "1")
        self.assertEqual(p_vals["Global_ComputeCurtailment"], "1")
        self.assertTrue(plan.spec.compute_profiles)
        self.assertTrue(plan.spec.compute_curtailment)
        self.assertTrue(plan.overrides["compute_profiles"])
        self.assertTrue(plan.overrides["compute_curtailment"])

    def test_clone_source_zero_stays_zero_when_unspecified(self):
        """克隆源 =0、未传 -> 0（不能因为“源行有值”就误判成覆盖）。"""
        src_params = _custom_parameters_row(Global_ComputeWake="0", Global_ComputeWindSpeedProfiles="0")
        exp = _build_clone_expectations(param_row=src_params)
        with ReadChannels(exp):
            plan = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK).data["plan_obj"]
        p_vals = _get_insert_values(plan.sql, "WRAAnalysisParameters")
        self.assertTrue(si._is_zero_number(p_vals["Global_ComputeWake"]))
        self.assertTrue(si._is_zero_number(p_vals["Global_ComputeWindSpeedProfiles"]))
        self.assertFalse(plan.spec.compute_wake)
        self.assertFalse(plan.overrides["compute_wake"])
        self.assertFalse(plan.spec.compute_profiles)
        self.assertFalse(plan.overrides["compute_profiles"])

    def test_clone_inherits_compute_temporal_and_links_table(self):
        """克隆源 compute_temporal=1、未传 -> 新综合有 WRAAnalysis_TemporalClimatology 行。"""
        src_params = _custom_parameters_row(Global_ComputeTemporalSynthesis="1")
        exp = _build_clone_expectations(param_row=src_params,
                                        temporal_rows=[[SRC_CC]])
        with ReadChannels(exp):
            plan_unspec = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK).data["plan_obj"]
        p_vals = _get_insert_values(plan_unspec.sql, "WRAAnalysisParameters")
        self.assertEqual(p_vals["Global_ComputeTemporalSynthesis"], "1")
        self.assertTrue(plan_unspec.temporal)
        self.assertTrue(plan_unspec.spec.compute_temporal)
        # 必须生成 TemporalClimatology 行
        temporal_inserts = [ln for ln in plan_unspec.sql.splitlines()
                            if ln.startswith("INSERT INTO dbo.WRAAnalysis_TemporalClimatology ")]
        self.assertEqual(len(temporal_inserts), 1)

        # 显式 --no-compute-temporal -> 0 且无链接行
        exp2 = _build_clone_expectations(param_row=src_params)
        with ReadChannels(exp2):
            plan_off = si.build_plan(
                si.SynthesisSpec(site="DEMO", clone_from="综合1", compute_temporal=False), DB_OK).data["plan_obj"]
        p_vals2 = _get_insert_values(plan_off.sql, "WRAAnalysisParameters")
        self.assertEqual(p_vals2["Global_ComputeTemporalSynthesis"], "0")
        self.assertFalse(plan_off.temporal)
        self.assertFalse(plan_off.spec.compute_temporal)
        temporal_inserts2 = [ln for ln in plan_off.sql.splitlines()
                             if ln.startswith("INSERT INTO dbo.WRAAnalysis_TemporalClimatology ")]
        self.assertEqual(len(temporal_inserts2), 0)

    def test_clone_null_source_params_fall_back_to_form_defaults(self):
        """P1-1：克隆源三列为 NULL 且未传参 -> 表单默认，不抛 ValueError 穿出 main()。

        回退链 = 显式值 -> 克隆源有效值 -> 表单默认；NULL 视为「源无值」。
        """
        src_params = _custom_parameters_row(
            Climatology_ReferenceAirDensity="NULL",
            Climatology_ReferenceAirDensityAltitude="NULL",
            Global_SectorStep="NULL")
        exp = _build_clone_expectations(param_row=src_params)
        with ReadChannels(exp):
            result = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        p_vals = _get_insert_values(plan.sql, "WRAAnalysisParameters")
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensity"]),
                         si.DEFAULT_DENSITY)
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensityAltitude"]),
                         si.DEFAULT_ALTITUDE)
        self.assertEqual(float(p_vals["Global_SectorStep"]), si.DEFAULT_SECTOR_STEP)
        self.assertEqual(plan.spec.density, si.DEFAULT_DENSITY)
        self.assertEqual(plan.spec.altitude, si.DEFAULT_ALTITUDE)
        self.assertEqual(plan.spec.sector_step, si.DEFAULT_SECTOR_STEP)
        # 回退要留痕（plan/warnings 说明没静默克隆 NULL）
        null_warnings = [w for w in result.data["warnings"] if "NULL" in w["message"]]
        self.assertEqual(len(null_warnings), 3)

    def test_clone_null_source_param_still_honours_explicit_value(self):
        """显式值优先于默认：源 NULL 只影响未传参的那几列。"""
        src_params = _custom_parameters_row(
            Climatology_ReferenceAirDensity="NULL",
            Climatology_ReferenceAirDensityAltitude="NULL",
            Global_SectorStep="NULL")
        exp = _build_clone_expectations(param_row=src_params)
        with ReadChannels(exp):
            plan = si.build_plan(
                si.SynthesisSpec(site="DEMO", clone_from="综合1", density=1.2),
                DB_OK).data["plan_obj"]
        p_vals = _get_insert_values(plan.sql, "WRAAnalysisParameters")
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensity"]), 1.2)
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensityAltitude"]),
                         si.DEFAULT_ALTITUDE)
        self.assertEqual(plan.spec.density, 1.2)

    def test_new_parameters_appended_to_signature_end(self):
        """P2-7：新增参数一律追加到签名末尾，仓外按位置传参不会错位。"""
        import inspect
        names = list(inspect.signature(si.SynthesisSpec.__init__).parameters)
        self.assertLess(names.index("wind_turbine_type"), names.index("parallel_core"))
        self.assertGreater(names.index("element_type"), names.index("params"))
        for flag in ("element_climatology", "element_height",
                     "element_use_turbulence", "temporal_element"):
            self.assertGreater(names.index(flag), names.index("element_type"))
        # 位置参数前五名仍是历史语义（site/case/name/description/clone_from）
        spec = si.SynthesisSpec("DEMO", "WT", "综合9", "d", "综合1")
        self.assertEqual((spec.site, spec.case, spec.name, spec.description,
                          spec.clone_from), ("DEMO", "WT", "综合9", "d", "综合1"))

    def test_clone_inherits_use_turbulence(self):
        """克隆源 UseTurbulence=1、未传 -> 新行=1；显式 --no-use-turbulence -> 0。"""
        src_cc = [SRC_CC, "5", "1", "80.0", "0.1", "CLIM-1", "EL-1"]
        exp = _build_clone_expectations(cc_row=src_cc)
        with ReadChannels(exp):
            plan_unspec = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK).data["plan_obj"]
        cc_vals = _get_insert_values(plan_unspec.sql, "WRAAnalysisClimatologyConfiguration")
        self.assertEqual(cc_vals["UseTurbulence"], "1")
        self.assertTrue(plan_unspec.spec.use_turbulence)
        self.assertTrue(plan_unspec.overrides["use_turbulence"])

        # 显式关闭
        exp2 = _build_clone_expectations(cc_row=src_cc)
        with ReadChannels(exp2):
            plan_off = si.build_plan(
                si.SynthesisSpec(site="DEMO", clone_from="综合1", use_turbulence=False), DB_OK).data["plan_obj"]
        cc_vals2 = _get_insert_values(plan_off.sql, "WRAAnalysisClimatologyConfiguration")
        self.assertEqual(cc_vals2["UseTurbulence"], "0")
        self.assertFalse(plan_off.spec.use_turbulence)
        self.assertFalse(plan_off.overrides["use_turbulence"])

    def test_clone_inherits_custom_density_altitude_sector_step(self):
        """克隆源 density/altitude/sector_step 非默认、未传 -> 原样继承。"""
        src_params = _custom_parameters_row(
            Climatology_ReferenceAirDensity="1.175",
            Climatology_ReferenceAirDensityAltitude="350.0",
            Global_SectorStep="15.0",
        )
        exp = _build_clone_expectations(param_row=src_params)
        with ReadChannels(exp):
            plan = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK).data["plan_obj"]
        p_vals = _get_insert_values(plan.sql, "WRAAnalysisParameters")
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensity"]), 1.175)
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensityAltitude"]), 350.0)
        self.assertEqual(float(p_vals["Global_SectorStep"]), 15.0)
        self.assertEqual(plan.spec.density, 1.175)
        self.assertEqual(plan.spec.altitude, 350.0)
        self.assertEqual(plan.spec.sector_step, 15.0)

    def test_clone_explicit_override_density_keeps_other_fields(self):
        """显式传入某个数值时仅覆盖该数值，其余字段仍原样继承克隆源。"""
        src_params = _custom_parameters_row(
            Climatology_ReferenceAirDensity="1.175",
            Climatology_ReferenceAirDensityAltitude="350.0",
            Global_SectorStep="15.0",
            Global_ComputeCurtailment="1",
        )
        exp = _build_clone_expectations(param_row=src_params)
        with ReadChannels(exp):
            plan = si.build_plan(
                si.SynthesisSpec(site="DEMO", clone_from="综合1", density=1.205), DB_OK).data["plan_obj"]
        p_vals = _get_insert_values(plan.sql, "WRAAnalysisParameters")
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensity"]), 1.205)
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensityAltitude"]), 350.0)
        self.assertEqual(float(p_vals["Global_SectorStep"]), 15.0)
        self.assertEqual(p_vals["Global_ComputeCurtailment"], "1")
        self.assertEqual(plan.spec.density, 1.205)
        self.assertEqual(plan.spec.altitude, 350.0)
        self.assertEqual(plan.spec.sector_step, 15.0)
        self.assertTrue(plan.spec.compute_curtailment)


class TestThreeStateSeedDefaults(unittest.TestCase):
    """测试 Seed 路径在未指定时的表单默认值行为。"""

    def test_seed_unspecified_writes_form_defaults(self):
        """seed 未指定 -> 仍为 0/默认值，且不建 TemporalClimatology 链接。"""
        from tests.test_synthesis_import_seed import FakeSeedDb
        spec = si.SynthesisSpec(site="DEMO", seed=True, reference_climatology="testMESO")
        with FakeSeedDb():
            plan = si.build_plan(spec, DB_OK).data["plan_obj"]
        p_vals = _get_insert_values(plan.sql, "WRAAnalysisParameters")
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensity"]), si.DEFAULT_DENSITY)
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensityAltitude"]), si.DEFAULT_ALTITUDE)
        self.assertEqual(float(p_vals["Global_SectorStep"]), si.DEFAULT_SECTOR_STEP)
        self.assertEqual(p_vals["Global_ComputeWindSpeedProfiles"], "0")
        self.assertEqual(p_vals["Global_ComputeWake"], "0")
        self.assertEqual(p_vals["Global_ComputeCurtailment"], "0")
        self.assertEqual(p_vals["Global_ComputeTemporalSynthesis"], "0")
        self.assertFalse(plan.temporal)
        temporal_inserts = [ln for ln in plan.sql.splitlines()
                            if ln.startswith("INSERT INTO dbo.WRAAnalysis_TemporalClimatology ")]
        self.assertEqual(len(temporal_inserts), 0)

        cc_vals = _get_insert_values(plan.sql, "WRAAnalysisClimatologyConfiguration")
        self.assertEqual(cc_vals["UseTurbulence"], "0")

    def test_seed_explicit_overrides(self):
        """seed 显式指定 -> 写入显式值，且 compute_temporal=True 会建链接行。"""
        from tests.test_synthesis_import_seed import FakeSeedDb
        spec = si.SynthesisSpec(
            site="DEMO", seed=True, reference_climatology="testMESO",
            density=1.15, altitude=100.0, sector_step=30.0,
            use_turbulence=True, compute_wake=True, compute_temporal=True,
            compute_profiles=True, compute_curtailment=True,
        )
        with FakeSeedDb():
            plan = si.build_plan(spec, DB_OK).data["plan_obj"]
        p_vals = _get_insert_values(plan.sql, "WRAAnalysisParameters")
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensity"]), 1.15)
        self.assertEqual(float(p_vals["Climatology_ReferenceAirDensityAltitude"]), 100.0)
        self.assertEqual(float(p_vals["Global_SectorStep"]), 30.0)
        self.assertEqual(p_vals["Global_ComputeWindSpeedProfiles"], "1")
        self.assertEqual(p_vals["Global_ComputeWake"], "1")
        self.assertEqual(p_vals["Global_ComputeCurtailment"], "1")
        self.assertEqual(p_vals["Global_ComputeTemporalSynthesis"], "1")
        self.assertTrue(plan.temporal)
        temporal_inserts = [ln for ln in plan.sql.splitlines()
                            if ln.startswith("INSERT INTO dbo.WRAAnalysis_TemporalClimatology ")]
        self.assertEqual(len(temporal_inserts), 1)

        cc_vals = _get_insert_values(plan.sql, "WRAAnalysisClimatologyConfiguration")
        self.assertEqual(cc_vals["UseTurbulence"], "1")


if __name__ == "__main__":
    unittest.main()
