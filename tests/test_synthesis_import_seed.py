# encoding: utf-8
"""mup_synthesis_import --seed（综合首种子表单直建）纯函数测试（不写库）。

覆盖：
  · 金样不变式：PARAM_DEFAULTS_KEY 的 56 列映射 == dbo.Parameters 快照（冻结在本文件）；
    56 映射 + 15 pin + Id/WRAAnalysis_Id == WRAAnalysisParameters 全部 69 列。
  · --seed 计划形状：元素快照来自配置、CPM 只借 (Element_Id → ComputationId) 键、
    机型快照自建（含认证/设计/曲线子树深拷贝）、表面区自建全零行、LP 名称/ Z0。
  · 三态：dry-run 不写库 / apply 走事务 / 校验失败自动回滚。
  · fail-closed：零综合缺 PCM键 / PCM 读取失败、无既有综合键、--computation-id-from 不存在、
    SelectedHeight 越界、机型子对象 dangling。

真实副本库 e2e 见 99_synthesis/2026-11-05-synthesis-seed-b.md（本文件不触库）。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_weather_import as mw
import mup_synthesis_import as si

DB_OK = "MUPLocalDb_seed_verify"
SITE_ID = "11111111-1111-1111-1111-111111111111"
CASE_ID = "22222222-2222-2222-2222-222222222222"
CFG_ID = "33333333-3333-3333-3333-333333333333"
SRC_A = "aaaaaaaa-0000-0000-0000-000000000001"
SRC_CO = "aaaaaaaa-0000-0000-0000-000000000002"
CLIM_ID = "cccccccc-0000-0000-0000-000000000001"
WT_ID = "dddddddd-0000-0000-0000-000000000001"
CERT_ID = "eeeeeeee-0000-0000-0000-000000000001"
DESIGN_ID = "eeeeeeee-0000-0000-0000-000000000002"
POWER_ID = "eeeeeeee-0000-0000-0000-000000000003"
THRUST_ID = "eeeeeeee-0000-0000-0000-000000000004"

# 冻结快照：2026-11-05 从生产 MUPLocalDb 只读读出（Discriminator='MTDDefaultParameter'
# AND MTDUserObject_Id IS NULL 的 WRAAnalysis* 键，取其中映射到列名的 56 个）。
# 断言它 == 代码里的映射，才能证明「默认值来自 dbo.Parameters」而不是从金样反抄。
DEFAULTS_SNAPSHOT = {
    "WRAAnalysisClimatologyParameters_ElementWeightingNbNearestPoint": "5",
    "WRAAnalysisClimatologyParameters_ElementWeightingRadiusNbNearestPoint": "1",
    "WRAAnalysisClimatologyParameters_ElementWeightingRadiusSize": "4000",
    "WRAAnalysisClimatologyParameters_ReferenceAirDensity": "1.225",
    "WRAAnalysisClimatologyParameters_ReferenceAirDensityAltitude": "0",
    "WRAAnalysisClimatologyParameters_SurfaceWeightingNbNearestPoint": "3",
    "WRAAnalysisClimatologyParameters_SurfaceWeightingRadiusNbNearestPoint": "1",
    "WRAAnalysisClimatologyParameters_SurfaceWeightingRadiusSize": "4000",
    "WRAAnalysisClimatologyParameters_WeightingDistanceExponent": "2",
    "WRAAnalysisExtremeWind_Reference": "1",
    "WRAAnalysisExtremeWind_ReferenceSpeed": "-1",
    "WRAAnalysisExtremeWind_Type": "0",
    "WRAAnalysisGlobalParameters_ComputeExtremeWind": "False",
    "WRAAnalysisGlobalParameters_ComputeIec": "True",
    "WRAAnalysisGlobalParameters_ComputeTemporalSynthesis": "False",
    "WRAAnalysisGlobalParameters_ComputeWake": "False",
    "WRAAnalysisGlobalParameters_ComputeWindSpeedProfiles": "False",
    "WRAAnalysisGlobalParameters_ParallelCore": "1",
    "WRAAnalysisGlobalParameters_RewsRotorSegments": "10",
    "WRAAnalysisGlobalParameters_SectorStep": "22.5",
    "WRAAnalysisGlobalParameters_StrongWindThreshold": "10",
    "WRAAnalysisIECParameters_DefaultAlphaSigma": "0.2",
    "WRAAnalysisIECParameters_TurbulenceCoefficientUnderCurtailment": "0",
    "WRAAnalysisMatrixDimensionsParameters_DirectionMaxValue": "360",
    "WRAAnalysisMatrixDimensionsParameters_DirectionStep": "1",
    "WRAAnalysisMatrixDimensionsParameters_SpeedMaxValue": "60",
    "WRAAnalysisMatrixDimensionsParameters_SpeedMinValue": "0.1",
    "WRAAnalysisMatrixDimensionsParameters_SpeedStep": "0.1",
    "WRAAnalysisSpeedReductionModelEVM_Resolution": "0.5",
    "WRAAnalysisSpeedReductionModelPark_DecayConstants": "0.5",
    "WRAAnalysisSpeedReductionModelPark_Kmax": "0.095",
    "WRAAnalysisSpeedReductionModelPark_Kmin": "0.055",
    "WRAAnalysisTurbulenceModelQuarton_BladesNumber": "3",
    "WRAAnalysisTurbulenceModelQuarton_Reference": "0",
    "WRAAnalysisTurbulenceModelQuarton_SpeedRatio": "5",
    "WRAAnalysisTurbulenceParameters_MaxTurbulenceThresholdCoefficient": "5",
    "WRAAnalysisTurbulenceParameters_MinTurbulenceThresholdCoefficient": "0.2",
    "WRAAnalysisTurbulenceParameters_TurbulenceThresholdForPowerDensity": "1.5",
    "WRAAnalysisWakeParameters_AddedTurbulenceSuperpositionType": "Maximum",
    "WRAAnalysisWakeParameters_AlphaMax": "45",
    "WRAAnalysisWakeParameters_DiameterDistanceMax": "20",
    "WRAAnalysisWakeParameters_DirectionalResolution": "5",
    "WRAAnalysisWakeParameters_IsSiteOffShore": "False",
    "WRAAnalysisWakeParameters_LargeParkComputation": "False",
    "WRAAnalysisWakeParameters_MappingComputation": "False",
    "WRAAnalysisWakeParameters_MappingFollowNorm": "True",
    "WRAAnalysisWakeParameters_PAlignement": "3",
    "WRAAnalysisWakeParameters_PointsComputation": "True",
    "WRAAnalysisWakeParameters_ScMax": "15",
    "WRAAnalysisWakeParameters_SdMax": "15",
    "WRAAnalysisWakeParameters_SpeedReductionSuperpositionType": "Maximum",
    "WRAAnalysisWakeParameters_SpeedResolution": "0.5",
    "WRAAnalysisWakeParameters_SweepDirection": "10",
    "WRAAnalysisWakeParameters_UseWakePropagation": "False",
    "WRAAnalysisWeibullParameters_MethodMapping": "2",
    "WRAAnalysisWeibullParameters_MethodPoints": "3",
}

TURBINE_KEYS = [str(100 + i) for i in range(11)]
TURBINE2_KEYS = [str(200 + i) for i in range(11)]
MAST_KEY = "1157"


def _schema_rows(schema):
    return [[col, "nvarchar"] for col in schema]


def _config_elements():
    return [
        ["EL-M1", "M1", "MTDElementMast"],
        ["EL-MAP", "Mapping(1)", "MTDElementMapping"],
        ["EL-W1", "W1", "MTDElementWindTurbine"],
        ["EL-W2", "W2", "MTDElementWindTurbine"],
    ]


def _vhex(text):
    """曲线 Version 的 hex 通道（与 mup_turbine_import._version_hex_expr 同形）。"""
    return str(text).encode("utf-16-le").hex().upper()


def _key_rows():
    rows = []
    for el, keys in (("EL-W1", TURBINE_KEYS), ("EL-W2", TURBINE2_KEYS),
                     ("EL-M1", [MAST_KEY]), ("EL-MAP", [None])):
        for k in keys:
            rows.append([el, "NULL" if k is None else k])
    return rows


def _probe_result(complete_count=0, cfd_total=0, ok=True, message=""):
    """只读结果登记探针的返回形状（mup_weather_import.ImportResult，不连库）。"""
    return mw.ImportResult(
        ok, mw.ImportCode.OK if ok else mw.ImportCode.DB_GUARD, message,
        data={"case_id": CASE_ID, "cfd_total": cfd_total,
              "complete_count": complete_count, "per_cfd": {}})


class FakeSeedDb:
    """按 SQL 片段分派的假读通道；overrides 优先（负例用）。

    `probe`：结果登记探针替身。默认「本 fake 库的 CFD 全齐套」；负例显式传
    `_probe_result(...)`。探针走 mup_cfd_import 自己的读通道，故与 `si._rows`
    分开接管。
    """

    def __init__(self, overrides=None, probe=None):
        self.overrides = dict(overrides or {})
        self.calls = []
        self.cfd_total = 0
        self.probe = probe
        self.probe_calls = []

    def _rules(self):
        rules = []
        for table, schema in (("ComputationObject", si.T_COMPUTATION_OBJECT),
                              ("WRAAnalysis", si.T_WRA_ANALYSIS),
                              ("WRAAnalysisClimatologyConfiguration", si.T_CLIMATO_CONFIG),
                              ("WRAAnalysis_ClimatologyConfiguration", si.T_LINK_CLIMATO),
                              ("WRAAnalysis_TemporalClimatology", si.T_LINK_TEMPORAL),
                              ("WRAAnalysis_CFDs", si.T_LINK_CFD),
                              ("WRAAnalysis_ExtremeWindIgnoredDirections",
                               si.T_LINK_IGNORED_DIRECTIONS),
                              ("WRAAnalysisWeightingZone", si.T_WEIGHTING_ZONE),
                              ("WRAAnalysisWeightingZoneClimatologyWeight",
                               si.T_WEIGHTING_WEIGHT),
                              ("WRAAnalysisElements", si.T_ELEMENTS),
                              ("WRAAnalysisComputationPointConfidenceMethod", si.T_CPM),
                              ("WRAAnalysisLargeParkConfiguration", si.T_LARGE_PARK),
                              ("WRAAnalysisParameters", si.T_PARAMETERS),
                              ("WROutputs", si.T_OUTPUTS),
                              ("WRAWTType", si.T_WRAWTYPE),
                              ("WTTypeCertification", si.T_WTTYPE_CERT),
                              ("WTTypeDesign", si.T_WTTYPE_DESIGN),
                              ("WTTypeCurveCollection", si.T_WTTYPE_CURVECOLL),
                              ("WTTypeCurve", si.T_WTTYPE_CURVE)):
            rules.append(("WHERE t.name=N'%s'" % table, _schema_rows(schema)))
        rules += [
            ("FROM dbo.Sites WHERE Id=", [[SITE_ID, "DEMO"]]),
            ("FROM dbo.Cases WHERE Parent_Id=", [[CASE_ID, "WT"]]),
            ("FROM dbo.Configurations WHERE Case_Id=", [[CFG_ID, "CaseElementConfiguration"]]),
            ("FROM dbo.Configuration_Element WHERE ConfigurationId=", [["4"]]),
            ("ORDER BY a.SynthesisNumber", [[SRC_A, "综合1", "1", SRC_CO, "4"]]),
            ("FROM dbo.Configuration_Element ce JOIN dbo.Elements", _config_elements()),
            ("JOIN dbo.CFD cfd ON", [["CFO-1", "22", "2"], ["CFO-2", "45", "2"]]),
            ("ORDER BY COUNT(DISTINCT e.Element_Id) DESC", [[SRC_A, "1", "综合1", "4"]]),
            ("CONVERT(varchar(20), c.ComputationId)", _key_rows()),
            ("FROM dbo.Climatologies WHERE Name=", [[CLIM_ID, "testMESO"]]),
            ("SELECT Meter FROM dbo.ClimatologyHeights", [["80.0"]]),
            # 默认参考气象在 80m 已有 TI/TISD：--use-turbulence 1 的硬门（问答第10期）放行
            ("FROM dbo.ClimatologyHeights h", [["1"]]),
            ("SELECT Id, Name FROM dbo.WTType ORDER BY Name", [[WT_ID, "WT-test"]]),
            ("SELECT COUNT(*) FROM dbo.WTType WHERE Id=", [["1"]]),
            ("ISNULL(Certification_Id,'NULL')", [[CERT_ID, DESIGN_ID, POWER_ID, THRUST_ID]]),
            ("SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id=", [["1"]]),
            ("SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id=", [["1"]]),
            ("SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id=", [["1"]]),
            ("SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion",
             [["Cp0.429", "VER-CP0429", "0"]]),
            # 曲线侧版本事实（owner = mup_turbine_import.curve_version_counts）：
            # 默认只有一套 Cp0.429；需要多版本的负例在 overrides 里给多行。
            ("FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=",
             [[_vhex("Cp0.429"), "1"]]),
            ("OR a.SynthesisNumber=", [["0"]]),
            ("WRAAnalysisLargeParkParameters_DMean",
             [["WRAAnalysisLargeParkParameters_HMean", "100"],
              ["WRAAnalysisLargeParkParameters_DMean", "100"],
              ["WRAAnalysisLargeParkParameters_HStart", "0"],
              ["WRAAnalysisLargeParkParameters_Ibl1", "0.05"],
              ["WRAAnalysisLargeParkParameters_Ibl2", "0.3"]]),
            ("SELECT [Key], CONVERT(nvarchar(max), [Value]) FROM dbo.Parameters",
             [[k, v] for k, v in DEFAULTS_SNAPSHOT.items()]),
        ]
        return rules

    def __call__(self, db, sql, timeout=600):
        s = " ".join(sql.split())
        self.calls.append(s)
        for needle, rows in self.overrides.items():
            if needle in s:
                if needle == "JOIN dbo.CFD cfd ON":
                    self.cfd_total = len(rows or [])
                return rows
        for needle, rows in self._rules():
            if needle in s:
                if needle == "JOIN dbo.CFD cfd ON":
                    self.cfd_total = len(rows or [])
                return rows
        raise AssertionError("未预期的查询: " + s[:240])

    def _probe_cfd(self, db, case_id):
        self.probe_calls.append((db, case_id))
        if callable(self.probe):
            return self.probe(db, case_id)
        if self.probe is not None:
            return self.probe
        return _probe_result(self.cfd_total, self.cfd_total)

    def __enter__(self):
        self._patches = [
            mock.patch.object(si, "_rows", side_effect=self),
            mock.patch.object(si, "_probe_cfd_results", side_effect=self._probe_cfd),
        ]
        for patcher in self._patches:
            patcher.start()
        return self

    def __exit__(self, *exc):
        for patcher in self._patches:
            patcher.stop()
        return False


def seed_spec(**kw):
    base = dict(site="DEMO", case="WT", name="综合6", seed=True,
                reference_climatology="testMESO", height=80.0)
    base.update(kw)
    return si.SynthesisSpec(**base)


def build(spec=None, rules=None, probe=None, on_existing="fail"):
    fake = FakeSeedDb(rules, probe=probe)
    with fake:
        result = si.build_plan(spec or seed_spec(), DB_OK, on_existing=on_existing)
    return result, fake


ZERO_SYNTHESIS = {"ORDER BY a.SynthesisNumber": []}
PCM_KEYS = {
    "EL-M1": [1157],
    "EL-W1": [int(v) for v in TURBINE_KEYS],
    "EL-W2": [int(v) for v in TURBINE2_KEYS],
}


def build_zero_synthesis(pcm_keys=None, rules=None, spec=None, probe=None):
    """Build a zero-synthesis seed with a fake PCM key-map reader."""
    merged = dict(ZERO_SYNTHESIS)
    merged.update(rules or {})
    fake = FakeSeedDb(merged, probe=probe)
    keys = PCM_KEYS if pcm_keys is None else pcm_keys
    with fake, mock.patch.object(si.mup_pcm, "read_key_map", return_value=keys):
        result = si.build_plan(spec or seed_spec(), DB_OK)
    return result, fake


def _split_top(text):
    """按顶层 ', ' 切列——CONVERT(nvarchar(max), 0x..) 里的逗号不能当分隔符。"""
    parts, depth, buf = [], 0, ""
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0 and text[i + 1:i + 2] == " ":
            parts.append(buf)
            buf = ""
            i += 2
            continue
        buf += ch
        i += 1
    parts.append(buf)
    return parts


def insert_of(sql, table):
    lines = [ln for ln in sql.splitlines() if ln.startswith("INSERT INTO dbo." + table + " ")]
    assert lines, "no insert for " + table
    out = []
    for stmt in lines:
        names = _split_top(stmt[stmt.index("(") + 1:stmt.index(") VALUES")])
        vals = _split_top(stmt[stmt.index("VALUES (") + len("VALUES ("):stmt.rindex(");")])
        out.append(dict(zip(names, vals)))
    return out


class TestSeedParameterDefaults(unittest.TestCase):
    def test_mapping_has_56_columns_and_covers_whole_table(self):
        """56 映射 + 15 pin + Id/WRAAnalysis_Id 必须覆盖 WRAAnalysisParameters 全部列。"""
        self.assertEqual(len(si.PARAM_DEFAULTS_KEY), 56)
        self.assertEqual(len(si.PARAM_PINS), 15)
        covered = (set(si.PARAM_DEFAULTS_KEY) | set(si.PARAM_PINS)) | {"Id", "WRAAnalysis_Id"}
        self.assertEqual(covered, set(si.T_PARAMETERS))
        # pin 里只有 4 列同时出现在映射中（2 个 SuperpositionType 默认键存枚举名、2 个
        # NbNearestPoint 是表单联动值），其余 11 列无默认键
        overlap = set(si.PARAM_DEFAULTS_KEY) & set(si.PARAM_PINS)
        self.assertEqual(overlap, {
            "Wake_SpeedReductionSuperpositionType", "Wake_AddedTurbulenceSuperpositionType",
            "Climatology_ElementWeightingNbNearestPoint",
            "Climatology_SurfaceWeightingNbNearestPoint"})

    def test_frozen_snapshot_matches_mapping(self):
        """映射指向的 dbo.Parameters 键在冻结快照里都存在，且值就是快照值。"""
        self.assertEqual(set(si.PARAM_DEFAULTS_KEY.values()), set(DEFAULTS_SNAPSHOT))
        for col, key in si.PARAM_DEFAULTS_KEY.items():
            if col in si.PARAM_PINS:
                continue
            literal = si._param_literal(DEFAULTS_SNAPSHOT[key])
            self.assertTrue(si._token_matches(literal, si._param_literal(
                DEFAULTS_SNAPSHOT[key])), col)
        # 布尔→bit 的换算
        self.assertEqual(si._param_literal("True"), "1")
        self.assertEqual(si._param_literal("False"), "0")
        self.assertEqual(si._param_literal("9.4999999E-2"), "9.4999999E-2")
        with self.assertRaises(ValueError):
            si._param_literal("Maximum")   # 枚举名不猜 int 映射

    def test_seed_reads_defaults_from_parameters_table(self):
        """整条计划：参数列的值等于 dbo.Parameters 快照（除 pin/表单旗）。"""
        result, fake = build()
        self.assertTrue(result.ok, result.message)
        row = insert_of(result.data["plan_obj"].sql, "WRAAnalysisParameters")[0]
        self.assertEqual(row["Climatology_ReferenceAirDensity"], "1.225")
        self.assertEqual(row["Global_StrongWindThreshold"], "10")
        self.assertEqual(row["Wake_AlphaMax"], "45")
        self.assertEqual(row["SpeedReductionModelEvm_Resolution"], "0.5")
        self.assertEqual(row["ExtremeWind_ReferenceSpeed"], "-1")
        # pin：默认键存 'Maximum' 的两列落 int 0
        self.assertEqual(row["Wake_SpeedReductionSuperpositionType"], "0")
        self.assertEqual(row["Wake_AddedTurbulenceSuperpositionType"], "0")
        self.assertEqual(row["Climatology_ElementWeightingNbNearestPoint"], "1")
        self.assertEqual(row["ExtremeWind_ReferenceSpeed100Years"], "NULL")
        # 表单默认：全不勾 + 密度 1.225
        self.assertEqual(row["Global_ComputeWake"], "0")
        self.assertEqual(row["Global_ComputeTemporalSynthesis"], "0")
        self.assertEqual(row["Global_ComputeIec"], "1")
        self.assertEqual(row["Global_ComputeExtremeWind"], "0")
        self.assertTrue(any("dbo.Parameters" in c for c in fake.calls))

    def test_seed_plan_applies_all_21_new_parameters(self):
        """--seed 路径：显式传入 21 个新标量参数时，生成的 SQL INSERT 包含全部对应值。"""
        spec = seed_spec(
            parallel_core=8,
            wake_mapping_computation=1,
            wake_large_park_computation=1,
            strong_wind_threshold=15.5,
            rews_rotor_segments=20,
            extreme_wind_type=1,
            extreme_wind_speed=42.5,
            extreme_wind_speed_100_years=48.0,
            iec_turbulence_method=1,
            iec_alpha_sigma=0.35,
            iec_turbulence_curtailment_coeff=0.5,
            turbulence_max_coeff=6.5,
            turbulence_min_coeff=0.15,
            turbulence_power_density_threshold=2.2,
            matrix_dir_max=180.0,
            matrix_dir_step=2.5,
            matrix_speed_max=45.0,
            matrix_speed_min=0.5,
            matrix_speed_step=0.25,
            weibull_method_mapping=1,
            weibull_method_points=4,
        )
        result, fake = build(spec=spec)
        self.assertTrue(result.ok, result.message)
        row = insert_of(result.data["plan_obj"].sql, "WRAAnalysisParameters")[0]
        self.assertEqual(row["Global_ParallelCore"], "8")
        self.assertEqual(row["Wake_MappingComputation"], "1")
        self.assertEqual(row["Wake_LargeParkComputation"], "1")
        self.assertEqual(row["Global_StrongWindThreshold"], "15.5")
        self.assertEqual(row["Global_RewsRotorSegments"], "20")
        self.assertEqual(row["ExtremeWind_Type"], "1")
        self.assertEqual(row["ExtremeWind_ReferenceSpeed"], "42.5")
        self.assertEqual(row["ExtremeWind_ReferenceSpeed100Years"], "48.0")
        self.assertEqual(row["IEC_IECTurbulenceMethod"], "1")
        self.assertEqual(row["IEC_DefaultAlphaSigma"], "0.35")
        self.assertEqual(row["IEC_TurbulenceCoefficientUnderCurtailment"], "0.5")
        self.assertEqual(row["Turbulence_MaxTurbulenceThresholdCoefficient"], "6.5")
        self.assertEqual(row["Turbulence_MinTurbulenceThresholdCoefficient"], "0.15")
        self.assertEqual(row["Turbulence_TurbulenceThresholdForPowerDensity"], "2.2")
        self.assertEqual(row["MatrixDimensions_DirectionMaxValue"], "180.0")
        self.assertEqual(row["MatrixDimensions_DirectionStep"], "2.5")
        self.assertEqual(row["MatrixDimensions_SpeedMaxValue"], "45.0")
        self.assertEqual(row["MatrixDimensions_SpeedMinValue"], "0.5")
        self.assertEqual(row["MatrixDimensions_SpeedStep"], "0.25")
        self.assertEqual(row["Weibull_MethodMapping"], "1")
        self.assertEqual(row["Weibull_MethodPoints"], "4")


class TestSeedPlan(unittest.TestCase):
    def test_plan_shape(self):
        result, _ = build()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(plan.mode, "seed")
        self.assertEqual(plan.synthesis_number, 2)   # 夹具里只有 1 个既有综合
        self.assertEqual(plan.element_count, 4)
        self.assertEqual(plan.surface_count, 1)
        self.assertEqual(plan.cpm_count, 24)          # 11+11+1 点 + 1 表面区行
        self.assertEqual(plan.cfd_count, 2)
        self.assertEqual(plan.key_source_name, "综合1")
        self.assertEqual(plan.reference_element_label, "M1")
        self.assertIn("BEGIN TRANSACTION", plan.sql)
        self.assertIn("COMMIT", plan.sql)
        self.assertIn("WRAAnalysisLargeParkConfiguration", plan.rollback_sql)

    def test_elements_come_from_configuration_with_mapped_discriminators(self):
        result, _ = build()
        rows = insert_of(result.data["plan_obj"].sql, "WRAAnalysisElements")
        by_el = {r["Element_Id"].strip("N'"): r for r in rows}
        self.assertEqual(by_el["EL-W1"]["Discriminator"], "N'MTDWRAAnalysisWTConfiguration'")
        self.assertEqual(by_el["EL-M1"]["Discriminator"], "N'MTDWRAAnalysisElementConfiguration'")
        self.assertEqual(by_el["EL-MAP"]["Discriminator"], "N'MTDWRAAnalysisMappingConfiguration'")
        self.assertEqual(by_el["EL-M1"]["WindTurbineType_Id"], "NULL")
        self.assertNotEqual(by_el["EL-W1"]["WindTurbineType_Id"], "NULL")
        # 绘图元素挂自己的独立快照（单机型配置自动挂唯一机型），且不等于风机元素快照。
        self.assertNotEqual(by_el["EL-MAP"]["WindTurbineType_Id"], "NULL")
        self.assertNotEqual(by_el["EL-MAP"]["WindTurbineType_Id"],
                            by_el["EL-W1"]["WindTurbineType_Id"])
        # 绘图元素指向自建表面区行
        self.assertNotEqual(by_el["EL-MAP"]["SurfaceZone_Id"], "NULL")
        self.assertEqual(by_el["EL-W1"]["SurfaceZone_Id"], "NULL")

    def test_cpm_rows_borrow_keys_from_source_analysis(self):
        result, _ = build()
        plan = result.data["plan_obj"]
        rows = insert_of(plan.sql, "WRAAnalysisComputationPointConfidenceMethod")
        ids = [r["ComputationId"] for r in rows]
        self.assertEqual(len(rows), 24)
        for k in TURBINE_KEYS + TURBINE2_KEYS + [MAST_KEY]:
            self.assertIn(k, ids)
        surface = [r for r in rows if r["WRAAnalysisElement_Id"] == "NULL"]
        self.assertEqual(len(surface), 1)
        self.assertEqual(surface[0]["ComputationId"], "0")
        self.assertEqual(surface[0]["IsNearest"], "0")
        self.assertEqual(surface[0]["IsRadius"], "0")
        for r in rows:
            if r["WRAAnalysisElement_Id"] != "NULL":
                self.assertEqual((r["IsNearest"], r["IsRadius"], r["Zone_Id"]), ("0", "0", "NULL"))

    def test_builds_own_wind_turbine_snapshot_with_private_subtree(self):
        result, _ = build()
        sql = result.data["plan_obj"].sql
        rows = insert_of(sql, "WRAWTType")
        # 生产金样 综合1/3：风机元素快照 + 绘图默认机型快照 = 2 行（同一库机型也各一行）。
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["Name"], "N'WT-test'")
        self.assertEqual(rows[0]["Version"], "N'Cp0.429'")
        self.assertEqual(rows[0]["WindTurbineTypeId"], "N'%s'" % WT_ID)
        self.assertEqual(rows[0]["IsRews"], "0")
        self.assertEqual(rows[0]["TurbulenceIntensity"], "-100.0")
        self.assertEqual(rows[1]["WindTurbineTypeId"], "N'%s'" % WT_ID)
        self.assertNotEqual(rows[0]["Id"], rows[1]["Id"])
        # 认证/设计/曲线集与曲线都落自己的 Id（服务端 SELECT 深拷贝）
        self.assertIn("INSERT INTO dbo.WTTypeCertification", sql)
        self.assertIn("INSERT INTO dbo.WTTypeDesign", sql)
        self.assertIn("INSERT INTO dbo.WTTypeCurveCollection", sql)
        self.assertIn("SELECT NEWID(), PersistedValues", sql)
        cert_ids = [r["Certification_Id"] for r in rows]
        self.assertNotIn("N'%s'" % CERT_ID, cert_ids)   # 不是直接引用库行

    def test_wohler_exponent_updates_only_element_snapshot(self):
        """--wohler-exponent 只改风机元素快照的认证行；绘图槽位保持库原值。"""
        result, _ = build(seed_spec(wohler_exponent=4))
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(len(plan.wohler_cert_ids), 1)   # 单机型 = 1 个元素槽位
        updates = [stmt for stmt in plan.sql.splitlines()
                   if stmt.startswith("UPDATE dbo.WTTypeCertification")]
        self.assertEqual(len(updates), 1)
        self.assertIn("WohlerExponent=4", updates[0])
        self.assertIn(plan.wohler_cert_ids[0], updates[0])
        wtt_rows = insert_of(plan.sql, "WRAWTType")
        # 生产金样形状：风机元素快照 + 绘图默认机型快照 = 2 行
        self.assertEqual(len(wtt_rows), 2)
        self.assertIn(wtt_rows[0]["Certification_Id"], updates[0])
        self.assertNotIn(wtt_rows[1]["Certification_Id"], updates[0])

    def test_wohler_exponent_rejects_nonpositive(self):
        issues = seed_spec(wohler_exponent=0).validate()
        self.assertTrue(any("--wohler-exponent" in issue.message for issue in issues))

    def test_large_park_defaults_and_climatology_config(self):
        result, _ = build()
        plan = result.data["plan_obj"]
        lp = insert_of(plan.sql, "WRAAnalysisLargeParkConfiguration")[0]
        self.assertEqual(lp["LargeParkParameters_Z0"], "0.05")
        self.assertEqual(lp["LargeParkParameters_HMean"], "100")
        self.assertEqual(lp["LargeParkParameters_Ibl1"], "0.05")
        self.assertEqual(lp["LargeParkThrustCurve_Id"], "NULL")
        # 非 ASCII 文本必须走 ASCII 安全的 hex 字面量（sqlcmd stdin 代码页问题）
        self.assertNotIn("N'场区 1'", plan.sql)
        self.assertIn("0X3A573A5320003100", lp["LargeParkParameters_Name"].upper())
        cc = insert_of(plan.sql, "WRAAnalysisClimatologyConfiguration")[0]
        self.assertEqual(cc["ComputationId"], MAST_KEY)
        self.assertEqual(cc["SelectedHeight"], "80.0")
        self.assertEqual(cc["UseTurbulence"], "0")
        self.assertEqual(cc["AlphaSigmaCoefficient"], "NULL")

    def test_temporal_flag_adds_link_row(self):
        result, _ = build(seed_spec(compute_temporal=True))
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertTrue(plan.temporal)
        self.assertIn("INSERT INTO dbo.WRAAnalysis_TemporalClimatology", plan.sql)
        self.assertEqual(insert_of(plan.sql, "WRAAnalysisParameters")[0]
                         ["Global_ComputeTemporalSynthesis"], "1")

    def test_seed_never_reads_source_analysis_content(self):
        """只借键：不读源参数行、不读源元素快照内容、不读源气象配置行。"""
        result, fake = build()
        self.assertTrue(result.ok, result.message)
        src = SRC_A
        forbidden = [
            "FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id=N'%s'" % src,
            "FROM dbo.WRAAnalysis WHERE Id=N'%s'" % src,
            "FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id=N'%s'" % src,
            "FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id=",
        ]
        for sql in fake.calls:
            for needle in forbidden:
                self.assertNotIn(needle, sql, sql[:200])

    def test_extreme_wind_reference_pair(self):
        default = build()[0].data["plan_obj"]
        wra = insert_of(default.sql, "WRAAnalysis")[0]
        self.assertEqual(wra["ExtremeWindReference_Id"], "NULL")
        self.assertEqual(wra["ExtremeWindReferencePointId"], "0")
        on = build(seed_spec(extreme_wind_reference="M1"))[0]
        self.assertTrue(on.ok, on.message)
        wra = insert_of(on.data["plan_obj"].sql, "WRAAnalysis")[0]
        self.assertEqual(wra["ExtremeWindReference_Id"], "N'EL-M1'")
        self.assertEqual(wra["ExtremeWindReferencePointId"], MAST_KEY)

    def test_seed_plan_script_is_pure_ascii(self):
        """③口径核对：--seed 的写脚本本来就纯 ASCII（与克隆路径修复后同形）。"""
        plan = build()[0].data["plan_obj"]
        self.assertTrue(plan.sql.isascii(), "seed 写脚本里混进了非 ASCII 字节")
        self.assertTrue(plan.rollback_sql.isascii())

    def test_seed_plan_creates_uncomputed_outputs_row_and_rolls_it_back(self):
        """P3-3：--seed 逐列写入 WROutputs 的未计算形状，且回滚必须删除这一行。"""
        plan = build()[0].data["plan_obj"]
        rows = insert_of(plan.sql, "WROutputs")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["ExecutionStatus"], "0")
        self.assertEqual(row["WRAnalysis_Id"], "N'%s'" % plan.analysis_id)
        self.assertNotEqual(row["Id"], "NULL")
        for col in ("Date", "Hour_Start", "Global_Duration",
                    "Computation_Duration", "ErrorCode"):
            self.assertEqual(row[col], "NULL")
        self.assertIn("DELETE FROM dbo.WROutputs WHERE WRAnalysis_Id=N'%s';"
                      % plan.analysis_id, plan.rollback_sql)

    def test_seed_dup_check_query_is_codepage_safe(self):
        """同名查重也要走 hex：按 `N'综合6'` 查在 GBK 控制台下查不到真行，会放过重名。

        2026-11-06 minor-fixes ③把克隆路径的写值/查重/写后校验统一到 `_sql_text`，
        seed 侧的读侧比对一起收口（写值早就用它，两头编码曾经不一致）。
        """
        result, fake = build()
        self.assertTrue(result.ok, result.message)
        hex_name = "CONVERT(nvarchar(max), 0x%s)" % "综合6".encode("utf-16-le").hex().upper()
        dups = [sql for sql in fake.calls if "OR a.SynthesisNumber=" in sql]
        self.assertEqual(len(dups), 1, dups)
        self.assertIn(" AND (a.Name=" + hex_name, dups[0])
        self.assertNotIn(" AND (a.Name=N'综合6'", dups[0])

    def test_seed_on_existing_skip_reuses_named_analysis(self):
        """--on-existing skip：显式同名的综合已存在时沿用，不新建。

        内网重跑会碰到上一轮已经建好的综合；默认 fail-closed 会让整链停在这一步。
        """
        result, _ = build(spec=seed_spec(name="综合1"),
                          rules={"OR a.SynthesisNumber=": [["1"]]},
                          on_existing="skip")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.code, mw.ImportCode.SKIPPED)
        self.assertEqual(result.exit_code(), 0)
        self.assertEqual(result.data["analysis_id"], SRC_A)
        self.assertEqual(result.data["synthesis_number"], 1)

    def test_seed_dup_with_fail_policy_still_conflicts(self):
        result, _ = build(spec=seed_spec(name="综合1"),
                          rules={"OR a.SynthesisNumber=": [["1"]]})
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.CONFLICT)
        self.assertIn("fail-closed", result.message)

    def test_on_existing_name_lookup_rejects_missing_and_ambiguous_names(self):
        """skip 只认「显式名字唯一命中」；空名/重名一律回 None，交给 fail-closed。"""
        rows = [{"id": "a", "name": "综合1", "number": 1, "co_id": "co", "elements": 1},
                {"id": "b", "name": "综合1", "number": 2, "co_id": "co", "elements": 1},
                {"id": "c", "name": "综合9", "number": 9, "co_id": "co", "elements": 1}]
        with mock.patch.object(si, "_analyses_of_case", return_value=rows):
            self.assertIsNone(si._existing_analysis_named(DB_OK, CASE_ID, ""))
            self.assertIsNone(si._existing_analysis_named(DB_OK, CASE_ID, "综合1"))
            self.assertIsNone(si._existing_analysis_named(DB_OK, CASE_ID, "综合8"))
            self.assertEqual(si._existing_analysis_named(DB_OK, CASE_ID, "综合9")["id"], "c")

    def test_seed_reference_climatology_query_is_codepage_safe(self):
        """气象参考按名解析走 hex：在 GBK 控制台下按 N'中文' 会被破坏导致查不到。"""
        hex_clim = "CONVERT(nvarchar(max), 0x%s)" % "气象参考甲".encode("utf-16-le").hex().upper()
        needle = "FROM dbo.Climatologies WHERE Name=" + hex_clim
        spec = si.SynthesisSpec(
            site="DEMO",
            name="综合6",
            seed=True,
            computation_id_from="综合1",
            reference_climatology="气象参考甲",
            wind_turbine_type="WT-test",
        )
        result, fake = build(spec=spec, rules={needle: [[CLIM_ID, "气象参考甲"]]})
        self.assertTrue(result.ok, result.message)
        clim_calls = [sql for sql in fake.calls if "FROM dbo.Climatologies WHERE" in sql]
        self.assertEqual(len(clim_calls), 1)
        self.assertIn("Name=" + hex_clim, clim_calls[0])
        self.assertNotIn("Name=N'气象参考甲'", clim_calls[0])
        self.assertNotIn(" OR Id=", clim_calls[0])

    def test_seed_reference_climatology_ascii_shape(self):
        """ASCII 气象参考名保持 Name=N'...' OR Id=N'...' 形状（兼容名字与 GUID）。"""
        spec = si.SynthesisSpec(
            site="DEMO",
            name="综合6",
            seed=True,
            computation_id_from="综合1",
            reference_climatology="testMESO",
            wind_turbine_type="WT-test",
        )
        result, fake = build(spec=spec)
        self.assertTrue(result.ok, result.message)
        clim_calls = [sql for sql in fake.calls if "FROM dbo.Climatologies WHERE" in sql]
        self.assertEqual(len(clim_calls), 1)
        self.assertIn("WHERE Name=N'testMESO' OR Id=N'testMESO'", clim_calls[0])

    def test_seed_reference_climatology_multiple_hits_rejected(self):
        """气象参考命中多行时报 LookupError('不唯一')，必须 fail-closed。"""
        spec = si.SynthesisSpec(
            site="DEMO",
            name="综合6",
            seed=True,
            computation_id_from="综合1",
            reference_climatology="testMESO",
            wind_turbine_type="WT-test",
        )
        result, _ = build(spec=spec, rules={"FROM dbo.Climatologies WHERE": [
            ["clim-1", "testMESO"], ["clim-2", "testMESO"]
        ]})
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("不唯一", result.message)


class TestSeedExtremeWindIgnoreDirs(unittest.TestCase):
    """P1-5：seed 路径的极风忽略方向（写行、开关前置、映射 fail-closed、写后校验）。"""

    def test_seed_writes_ignore_rows_after_parameters(self):
        result, _ = build(seed_spec(compute_extreme_wind=1,
                                    extreme_wind_ignore_dirs="22.5;45"))
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(plan.extreme_wind_ignore_cfd_ids, ["CFO-1", "CFO-2"])
        self.assertEqual(plan.spec.extreme_wind_ignore_dirs, [22.5, 45.0])
        lines = plan.sql.splitlines()
        param_at = next(i for i, ln in enumerate(lines)
                        if ln.startswith("INSERT INTO dbo.WRAAnalysisParameters "))
        ignore_at = [i for i, ln in enumerate(lines)
                     if ln.startswith(
                         "INSERT INTO dbo.WRAAnalysis_ExtremeWindIgnoredDirections ")]
        self.assertEqual(len(ignore_at), 2)
        self.assertTrue(all(i > param_at for i in ignore_at))
        self.assertIn("N'CFO-1'", lines[ignore_at[0]])
        self.assertIn("N'CFO-2'", lines[ignore_at[1]])
        self.assertIn("DELETE FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections "
                      "WHERE WRAAnalysis_Id=", plan.rollback_sql.splitlines()[1])

    def test_seed_zero_dirs_is_legal_and_writes_no_rows(self):
        """GUI「未选择风向，极风速不会被计算」：0 行是合法状态。"""
        result, _ = build(seed_spec(compute_extreme_wind=1))
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(plan.extreme_wind_ignore_cfd_ids, [])
        self.assertNotIn("INSERT INTO dbo.WRAAnalysis_ExtremeWindIgnoredDirections",
                         plan.sql)
        # 回滚语句仍保留（0 行时执行是无害的），保证形状统一
        self.assertIn("DELETE FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections",
                      plan.rollback_sql)

    def test_seed_ignore_dirs_require_compute_extreme_wind(self):
        result, _ = build(seed_spec(extreme_wind_ignore_dirs="22.5"))
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("Global_ComputeExtremeWind=0", result.message)
        self.assertIn("未写库", result.message)

    def test_seed_ignore_dir_unmatched_fails_closed(self):
        result, _ = build(seed_spec(compute_extreme_wind=1,
                                    extreme_wind_ignore_dirs="90"))
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("命中 0 个候选", result.message)
        self.assertIn("可用方向: 22, 45", result.message)

    def test_seed_ignore_dir_multiple_candidates_fails_closed(self):
        result, _ = build(
            seed_spec(compute_extreme_wind=1, extreme_wind_ignore_dirs="22.5"),
            rules={"JOIN dbo.CFD cfd ON": [["CFO-1", "22", "2"],
                                           ["CFO-1B", "22", "2"]]})
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("命中 2 个候选", result.message)

    def test_seed_verify_detects_ignored_directions_drift(self):
        result, _ = build(seed_spec(compute_extreme_wind=1,
                                    extreme_wind_ignore_dirs="22.5"))
        plan = result.data["plan_obj"]
        calls = []

        def fake_rows(_db, sql, timeout=600):
            s = " ".join(sql.split())
            calls.append(s)
            if s.startswith(
                    "SELECT CFD_Id FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections"):
                return [["OTHER"]]
            # 其它计数/行读取给宽行，避免无关列数差异掩盖本用例要断言的 ignore 检查
            return [["1"] * 20]

        with mock.patch.object(si, "_rows", side_effect=fake_rows):
            verified = si._verify_seed(DB_OK, plan)
        self.assertFalse(verified.ok)
        self.assertEqual(verified.code, mw.ImportCode.VERIFY)
        self.assertIn("extreme_wind_ignored_directions", verified.message)
        self.assertTrue(any("WRAAnalysis_ExtremeWindIgnoredDirections" in c
                            for c in calls))

    def test_apply_rolls_back_when_ignored_directions_drift(self):
        result, _ = build(seed_spec(compute_extreme_wind=1,
                                    extreme_wind_ignore_dirs="22.5"))
        plan = result.data["plan_obj"]
        failed = mw.ImportResult(
            False, mw.ImportCode.VERIFY, "写后校验不一致",
            data={"failed": ["extreme_wind_ignored_directions"]})
        with mock.patch.object(mw, "_run_sql",
                               side_effect=[(True, "applied", None),
                                            (True, "rb", None)]) as rs, \
                mock.patch.object(si, "_verify", return_value=failed):
            out = si.apply_plan(DB_OK, plan)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, mw.ImportCode.VERIFY)
        self.assertIn("extreme_wind_ignored_directions", out.data["failed"])
        rs.assert_any_call(DB_OK, plan.rollback_sql)


class TestSeedFailClosed(unittest.TestCase):
    def test_zero_analysis_case_uses_pcm_keys(self):
        """PCM is the key parent when no synthesis exists; reference uses its first point."""
        res, fake = build_zero_synthesis()
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual(plan.synthesis_number, 1)
        self.assertEqual(plan.key_source_name, "Elements.PersistentComputationModel")
        self.assertEqual(plan.pcm_key_map, PCM_KEYS)
        self.assertEqual(plan.cpm_insert_count, 24)
        rows = insert_of(plan.sql, "WRAAnalysisComputationPointConfidenceMethod")
        cids = [int(r["ComputationId"]) for r in rows if r["WRAAnalysisElement_Id"] != "NULL"]
        self.assertEqual(sorted(cids),
                         sorted(cid for ids in PCM_KEYS.values() for cid in ids))
        cc = insert_of(plan.sql, "WRAAnalysisClimatologyConfiguration")[0]
        self.assertEqual(cc["ComputationId"], MAST_KEY)
        self.assertFalse(any("CONVERT(varchar(20), c.ComputationId)" in sql
                             for sql in fake.calls))

    def test_zero_synthesis_plan_json_summarizes_pcm_keys(self):
        """Frozen keys stay on the plan for verification, not in JSON/CLI output."""
        res, _ = build_zero_synthesis()
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        encoded = res.data["plan"]
        self.assertNotIn("pcm_key_map", encoded)
        self.assertEqual(encoded["pcm_key_elements"], len(PCM_KEYS))
        self.assertEqual(encoded["pcm_key_points"],
                         sum(len(v) for v in PCM_KEYS.values()))
        self.assertEqual(plan.pcm_key_map, PCM_KEYS)
        self.assertIn("pcm_key_elements", json.dumps(encoded, ensure_ascii=False))

    def test_zero_analysis_missing_pcm_is_precondition(self):
        res, _ = build_zero_synthesis(pcm_keys={"EL-M1": [1157], "EL-W1": [100]})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("PersistentComputationModel", res.message)
        self.assertIn("W2", res.message)
        self.assertIn("mup_element_import --pcm", res.message)
        self.assertIn("GUI", res.message)

    def test_zero_analysis_duplicate_pcm_computation_id_is_precondition(self):
        keys = dict(PCM_KEYS)
        keys["EL-W2"] = [1157] + [int(v) for v in TURBINE2_KEYS[1:]]
        res, _ = build_zero_synthesis(pcm_keys=keys)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("重复 ComputationId", res.message)
        self.assertIn("未写库", res.message)

    def _defaults_with_parallel_core(self, value):
        """复刻 FakeSeedDb 的 dbo.Parameters 规则，只改 ParallelCore 默认键。

        注意 override 会同时命中大场默认键查询（同一 SELECT 形状），所以两批键都要给。
        """
        rows = [[k, str(value) if k == "WRAAnalysisGlobalParameters_ParallelCore" else v]
                for k, v in DEFAULTS_SNAPSHOT.items()]
        rows += [["WRAAnalysisLargeParkParameters_HMean", "100"],
                 ["WRAAnalysisLargeParkParameters_DMean", "100"],
                 ["WRAAnalysisLargeParkParameters_HStart", "0"],
                 ["WRAAnalysisLargeParkParameters_Ibl1", "0.05"],
                 ["WRAAnalysisLargeParkParameters_Ibl2", "0.3"]]
        return {"SELECT [Key], CONVERT(nvarchar(max), [Value]) FROM dbo.Parameters": rows}

    def test_seed_parallel_core_zero_default_key_is_precondition(self):
        """E1（2026-11-18）：默认键 ParallelCore=0 会原样进新综合 → fail-closed。"""
        res, _ = build(rules=self._defaults_with_parallel_core("0"))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("--parallel-core", res.message)
        self.assertIn("未写库", res.message)
        self.assertNotIn("plan_obj", res.data or {})

    def test_seed_explicit_parallel_core_rescues_zero_default_key(self):
        """显式 --parallel-core 在守卫前覆盖默认键：0 默认值不再拦截，写入 2。"""
        res, _ = build(seed_spec(parallel_core=2),
                       rules=self._defaults_with_parallel_core("0"))
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual(plan.overrides["effective_parallel_core"], 2)
        rows = insert_of(plan.sql, "WRAAnalysisParameters")
        self.assertEqual(rows[0]["Global_ParallelCore"], "2")

    def test_zero_analysis_pcm_read_failure_is_precondition(self):
        with mock.patch.object(si.mup_pcm, "read_key_map",
                               side_effect=si.mup_pcm.PcmError("PCM read failed")):
            res, _ = build(rules=ZERO_SYNTHESIS)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("PCM read failed", res.message)

    def test_existing_analysis_behavior_is_unchanged(self):
        res, _ = build()
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan_obj"].key_source_name, "综合1")
        self.assertEqual(res.data["plan_obj"].pcm_key_map, {})
        self.assertEqual(res.data["plan_obj"].pcm_fallback_elements, [])

    def _partial_key_rows(self):
        """键源只覆盖 M1/W1（模拟「旧综合创建后又加了 W2」）。"""
        return [r for r in _key_rows() if r[0] != "EL-W2"]

    def test_missing_key_falls_back_to_pcm(self):
        """键源未覆盖的新元素按元素回退 PCM（PCM 是 ComputationId 权威母体）。"""
        fallback = {"EL-W2": [300 + i for i in range(11)]}
        with mock.patch.object(si.mup_pcm, "read_key_map",
                               return_value=fallback) as read_pcm:
            res, _ = build(rules={"CONVERT(varchar(20), c.ComputationId)":
                                  self._partial_key_rows()})
        self.assertTrue(res.ok, res.message)
        read_pcm.assert_called_once()
        self.assertEqual(read_pcm.call_args[0][1], ["EL-W2"])
        plan = res.data["plan_obj"]
        self.assertEqual(plan.pcm_fallback_elements, ["W2"])
        self.assertEqual(plan.key_source_name, "综合1 + PCM(1 元素)")
        self.assertEqual(sorted(plan.pcm_key_map),
                         ["EL-M1", "EL-W1", "EL-W2"],
                         "冻结映射必须是借键 + PCM 的完整期望值")
        self.assertEqual(plan.pcm_key_map["EL-W2"], fallback["EL-W2"])
        rows = insert_of(plan.sql, "WRAAnalysisComputationPointConfidenceMethod")
        got = sorted(int(r["ComputationId"]) for r in rows
                     if r["WRAAnalysisElement_Id"] != "NULL")
        expected = sorted(sum(([int(v) for v in TURBINE_KEYS],
                               [int(v) for v in fallback["EL-W2"]],
                               [int(MAST_KEY)]), []))
        self.assertEqual(got, expected)
        self.assertTrue(any("PCM" in w["message"] and "未覆盖" in w["message"]
                            for w in res.data["warnings"]), res.data["warnings"])

    def test_missing_key_without_pcm_key_is_precondition(self):
        """键源和 PCM 都没有键 → fail-closed，并指出两种修复路径。"""
        with mock.patch.object(si.mup_pcm, "read_key_map", return_value={}):
            res, _ = build(rules={"CONVERT(varchar(20), c.ComputationId)":
                                  self._partial_key_rows()})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("W2", res.message)
        self.assertIn("PersistentComputationModel", res.message)
        self.assertIn("mup_element_import --pcm", res.message)
        self.assertIn("未写库", res.message)

    def test_missing_key_pcm_read_failure_is_precondition(self):
        with mock.patch.object(si.mup_pcm, "read_key_map",
                               side_effect=si.mup_pcm.PcmError("PCM read failed")):
            res, _ = build(rules={"CONVERT(varchar(20), c.ComputationId)":
                                  self._partial_key_rows()})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("PCM read failed", res.message)
        self.assertIn("未写库", res.message)

    def test_mixed_key_sources_with_duplicate_id_is_precondition(self):
        """借键 + PCM 混用后 ComputationId 必须全库唯一。"""
        duplicated = {"EL-W2": [int(TURBINE_KEYS[0])] + [300 + i for i in range(10)]}
        with mock.patch.object(si.mup_pcm, "read_key_map", return_value=duplicated):
            res, _ = build(rules={"CONVERT(varchar(20), c.ComputationId)":
                                  self._partial_key_rows()})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("重复", res.message)
        self.assertIn("未写库", res.message)

    def test_mixed_key_sources_verify_uses_frozen_map(self):
        """混合来源的写后校验按冻结的完整键映射逐对比较。"""
        fallback = {"EL-W2": [300 + i for i in range(11)]}
        with mock.patch.object(si.mup_pcm, "read_key_map", return_value=fallback):
            res, _ = build(rules={"CONVERT(varchar(20), c.ComputationId)":
                                  self._partial_key_rows()})
        plan = res.data["plan_obj"]
        rows = [[eid, str(cid)] for eid, ids in plan.pcm_key_map.items() for cid in ids]

        def fake_rows(_db, sql, timeout=600):
            if "SELECT e.Element_Id, CONVERT(varchar(20), c.ComputationId)" in sql:
                return rows
            if "CONVERT(nvarchar(64), e.WindTurbineType_Id)" in sql:
                return [[eid, sid] for eid, sid in plan.mapping_type_map.items()]
            if "SELECT CFD_Id FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections WHERE" in sql:
                return []
            return [[str(sum(len(v) for v in plan.pcm_key_map.values())), "1"]]

        with mock.patch.object(si, "_rows", side_effect=fake_rows):
            verified = si._verify_seed(DB_OK, plan)
        self.assertTrue(verified.data["checks"]["cpm_keys_match_source"],
                        verified.message)

    def test_unknown_computation_id_from_is_input(self):
        res, _ = build(seed_spec(computation_id_from="综合99"))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("--computation-id-from 综合99", res.message)
        self.assertIn("综合1", res.message)

    def test_selected_height_outside_climatology_heights_is_input(self):
        res, _ = build(seed_spec(height=100.0))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("100.0", res.message)
        self.assertIn("80.0", res.message)

    def test_height_defaults_to_single_climatology_height(self):
        res, _ = build(seed_spec(height=None))
        self.assertTrue(res.ok, res.message)
        cc = insert_of(res.data["plan_obj"].sql, "WRAAnalysisClimatologyConfiguration")[0]
        self.assertEqual(cc["SelectedHeight"], "80.0")

    def test_dangling_turbine_subobject_is_precondition(self):
        res, _ = build(rules={
            "SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id=": [["0"]]})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("dangling", res.message)

    def test_unknown_config_element_discriminator_is_input(self):
        res, _ = build(rules={
            "FROM dbo.Configuration_Element WHERE ConfigurationId=": [["1"]],
            "FROM dbo.Configuration_Element ce JOIN dbo.Elements":
                [["EL-X", "X", "MTDElementUnknown"]]})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("不在综合快照映射内", res.message)

    def test_seed_requires_reference_climatology(self):
        issues = si.SynthesisSpec(site="DEMO", seed=True).validate()
        self.assertTrue(any("--reference-climatology" in i.message for i in issues))
        self.assertEqual(si.SynthesisSpec(site="DEMO", seed=True,
                                          reference_climatology="x").validate(), [])

    def test_seed_and_clone_from_are_exclusive(self):
        issues = seed_spec(clone_from="综合1").validate()
        self.assertTrue(any("互斥" in i.message for i in issues))

    def test_seed_only_flags_rejected_on_clone_path(self):
        issues = si.SynthesisSpec(site="DEMO", computation_id_from="综合1").validate()
        self.assertTrue(any("只在 --seed 下有效" in i.message for i in issues))


class TestSeedWtTypeVersion(unittest.TestCase):
    """W14：--wt-type-version 显式选择 seed 快照的 WRAWTType.Version。"""

    def _versions(self, *rows):
        return {"SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion":
                [list(r) + ["0"] for r in rows]}

    def _wtt_versions(self, result):
        return [r["Version"] for r in insert_of(result.data["plan_obj"].sql, "WRAWTType")]

    @staticmethod
    def _decode(literal):
        """定宽 hex 通道（CONVERT(nvarchar(max), 0x..)）解回文本；N'..' 原样去引号。"""
        if literal.startswith("N'"):
            return literal[2:-1]
        hexed = literal.split("0x", 1)[1].split(")", 1)[0]
        raw = bytes.fromhex(hexed)
        return raw.decode("utf-16-le")

    def test_explicit_version_by_name_applies_to_all_snapshots(self):
        result, _ = build(seed_spec(wt_type_version="Cp0.429"))
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        # 风机元素槽位 + 绘图槽位都使用显式版本
        self.assertEqual(self._wtt_versions(result), ["N'Cp0.429'", "N'Cp0.429'"])
        self.assertEqual(len(plan.wt_type_versions), 1)
        audit = plan.wt_type_versions[0]
        self.assertEqual(audit["version"], "Cp0.429")
        self.assertEqual(audit["version_id"], "VER-CP0429")
        self.assertEqual(audit["source"], "explicit")
        self.assertIsNone(audit["warning"])
        self.assertEqual(plan.spec.wt_type_version, "Cp0.429")

    def test_explicit_version_by_id(self):
        result, _ = build(seed_spec(wt_type_version="VER-CP0429"))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self._wtt_versions(result), ["N'Cp0.429'", "N'Cp0.429'"])
        self.assertEqual(result.data["plan_obj"].wt_type_versions[0]["source"],
                         "explicit")

    def test_missing_explicit_version_fails_closed_with_available_list(self):
        result, fake = build(seed_spec(wt_type_version="华润-0.429"),
                             rules=self._versions(("Cp0.429", "VER-CP0429"),
                                                  ("国家电投-0.469", "VER-SPIC")))
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("华润-0.429", result.message)
        self.assertIn("Cp0.429(VER-CP0429)", result.message)
        self.assertIn("国家电投-0.469(VER-SPIC)", result.message)
        self.assertIn("不回退 TOP1", result.message)
        # fail-closed：未生成任何 WRAWTType 写入计划
        self.assertFalse(any("INSERT INTO dbo.WRAWTType" in c for c in fake.calls))

    def test_multiple_versions_without_selector_warns_and_picks_first_by_name(self):
        result, _ = build(seed_spec(), rules=self._versions(
            ("Cp0.429", "VER-CP0429"), ("国家电投-0.469", "VER-SPIC")))
        self.assertTrue(result.ok, result.message)
        msgs = [w["message"] for w in result.data["warnings"]]
        warning = [m for m in msgs if "--wt-type-version" in m]
        self.assertEqual(len(warning), 1, msgs)   # 元素/绘图同机型只告警一次
        self.assertIn("Cp0.429(VER-CP0429)", warning[0])
        self.assertIn("国家电投-0.469(VER-SPIC)", warning[0])
        self.assertIn("按 Name 排序取首项", warning[0])
        audit = result.data["plan_obj"].wt_type_versions[0]
        self.assertEqual(audit["source"], "first-by-name")
        self.assertEqual(audit["version_count"], 2)
        self.assertIn("Cp0.429", audit["warning"])

    def test_single_version_without_selector_does_not_warn(self):
        result, _ = build(seed_spec())
        self.assertTrue(result.ok, result.message)
        msgs = [w["message"] for w in result.data["warnings"]]
        self.assertFalse(any("--wt-type-version" in m for m in msgs), msgs)
        self.assertEqual(result.data["plan_obj"].wt_type_versions[0]["source"],
                         "first-by-name")
        self.assertEqual(result.data["plan_obj"].wt_type_versions[0]["version_count"], 1)

    # --- W19 三档：快照按 WTTypeCurve.Version 过滤曲线（owner=turbine_io）-------
    def test_curve_side_single_version_filters_snapshot_copy(self):
        """曲线侧恰好一套版本：功率/推力快照都只拷该版本的行。"""
        result, _ = build(seed_spec(wt_type_version="Cp0.429"))
        self.assertTrue(result.ok, result.message)
        sql = result.data["plan_obj"].sql
        # 2 个快照槽位（风机元素 + 绘图）× 功率/推力 = 4 条带版本的拷贝
        self.assertEqual(sql.count("AND Version=N'Cp0.429'"), 4)
        audit = result.data["plan_obj"].wt_type_versions[0]
        self.assertEqual(audit["snapshot_version"], "Cp0.429")
        self.assertEqual(audit["curve_versions"],
                         {"power": ["Cp0.429"], "thrust": ["Cp0.429"]})
        self.assertIsNone(audit["curve_warning"])

    def _curve_rules(self, power_rows, thrust_rows):
        return {
            "SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion":
                [["Cp0.429", "VER-CP0429", "0"]],
            "WTTypeCurveCollection_Id=N'" + POWER_ID: power_rows,
            "WTTypeCurveCollection_Id=N'" + THRUST_ID: thrust_rows,
        }

    def test_multi_version_curves_filter_selected_version(self):
        """曲线侧多套版本：所选版本在功率侧有行 -> 只拷该版本，其他版本不进快照。"""
        result, _ = build(
            seed_spec(wt_type_version="Cp0.429"),
            rules=self._curve_rules(
                [[_vhex("Cp0.429"), "1"], [_vhex("Cp0.500"), "2"]],
                [[_vhex("Cp0.429"), "1"], [_vhex("Cp0.500"), "2"]]))
        self.assertTrue(result.ok, result.message)
        sql = result.data["plan_obj"].sql
        self.assertEqual(sql.count("AND Version=N'Cp0.429'"), 4)
        self.assertNotIn("Cp0.500", sql)
        audit = result.data["plan_obj"].wt_type_versions[0]
        self.assertEqual(audit["curve_versions"]["power"], ["Cp0.429", "Cp0.500"])
        self.assertEqual(audit["snapshot_version"], "Cp0.429")

    def test_multi_version_curves_require_selected_version_on_power_side(self):
        """多套版本时所选版本必须在功率曲线里出现，否则 fail-closed（不静默拷错）。"""
        result, fake = build(
            seed_spec(wt_type_version="Cp0.429"),
            rules=self._curve_rules(
                [[_vhex("Cp0.500"), "2"]],
                [[_vhex("Cp0.429"), "1"], [_vhex("Cp0.500"), "2"]]))
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.PRECONDITION)
        self.assertIn("0 条", result.message)
        self.assertIn("Cp0.500", result.message)
        self.assertFalse(any("INSERT INTO dbo.WRAWTType" in c for c in fake.calls))

    def test_curve_version_mismatch_keeps_whole_collection_with_warning(self):
        """曲线侧只有别的版本：维持旧行为整集合拷贝，但必须警告（不静默按版本） 。"""
        result, _ = build(
            seed_spec(wt_type_version="Cp0.429"),
            rules=self._curve_rules([[_vhex("Cp0.500"), "1"]],
                                    [[_vhex("Cp0.500"), "1"]]))
        self.assertTrue(result.ok, result.message)
        sql = result.data["plan_obj"].sql
        self.assertNotIn("AND Version=", sql)
        audit = result.data["plan_obj"].wt_type_versions[0]
        self.assertIsNone(audit["snapshot_version"])
        self.assertIn("不一致", audit["curve_warning"])
        msgs = [w["message"] for w in result.data["warnings"]]
        self.assertTrue(any("不一致" in m for m in msgs), msgs)

    def test_curves_without_version_annotation_keep_whole_collection(self):
        """老数据曲线没有 Version 标注：整集合拷贝 + 警告（与旧行为一致）。"""
        result, _ = build(
            seed_spec(wt_type_version="Cp0.429"),
            rules=self._curve_rules([[_vhex(""), "1"]], [[_vhex(""), "1"]]))
        self.assertTrue(result.ok, result.message)
        sql = result.data["plan_obj"].sql
        self.assertNotIn("AND Version=", sql)
        audit = result.data["plan_obj"].wt_type_versions[0]
        self.assertIn("没有 Version 标注", audit["curve_warning"])

    def test_curve_text_case_variant_becomes_snapshot_version(self):
        """版本行名与曲线侧仅大小写不同：快照版本用曲线侧原文，保证能选中曲线。"""
        rules = self._curve_rules([[_vhex("Cp0.429"), "1"]],
                                  [[_vhex("Cp0.429"), "1"]])
        rules["SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion"] = [
            ["CP0.429", "VER-CP0429", "0"]]
        result, _ = build(seed_spec(wt_type_version="CP0.429"), rules=rules)
        self.assertTrue(result.ok, result.message)
        audit = result.data["plan_obj"].wt_type_versions[0]
        self.assertEqual(audit["version_row_name"], "CP0.429")
        self.assertEqual(audit["version"], "Cp0.429")
        self.assertEqual(audit["snapshot_version"], "Cp0.429")
        self.assertIn("曲线侧原文", audit["curve_warning"])
        self.assertEqual([self._decode(v) for v in self._wtt_versions(result)],
                         ["Cp0.429"] * 2)

    def test_noise_version_row_cannot_be_selected(self):
        """Type=1 噪声版本不能当性能曲线版本（Type 门与机型写者同口径）。"""
        rules = self._versions(("Noise-A", "VER-NOISE"))
        rules["SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion"] = [
            ["Noise-A", "VER-NOISE", "1"]]
        result, fake = build(seed_spec(wt_type_version="Noise-A"), rules=rules)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("噪声版本", result.message)
        self.assertFalse(any("INSERT INTO dbo.WRAWTType" in c for c in fake.calls))

    def test_no_version_rows_falls_back_with_audit_source(self):
        result, _ = build(seed_spec(), rules=self._versions())
        self.assertTrue(result.ok, result.message)
        audit = result.data["plan_obj"].wt_type_versions[0]
        self.assertEqual(audit["source"], "fallback")
        self.assertEqual(audit["version"], si.WRA_WT_VERSION_FALLBACK)
        self.assertEqual(audit["version_count"], 0)
        msgs = [w["message"] for w in result.data["warnings"]]
        self.assertTrue(any("兜底" in m for m in msgs), msgs)
        self.assertEqual([self._decode(v) for v in self._wtt_versions(result)],
                         [si.WRA_WT_VERSION_FALLBACK] * 2)

    def test_explicit_version_without_seed_is_input(self):
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1",
                                wt_type_version="Cp0.429")
        issues = spec.validate()
        self.assertTrue(any("--wt-type-version" in i.message for i in issues))
        self.assertTrue(any("克隆源" in i.message for i in issues))

    def test_clone_plus_version_is_input_at_build_plan(self):
        res = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1",
                                             wt_type_version="Cp0.429"), DB_OK)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        text = " ".join(issue.message for issue in res.issues)
        self.assertIn("--wt-type-version", text)
        self.assertIn("克隆源", text)

    def test_blank_version_is_treated_as_unspecified(self):
        spec = seed_spec(wt_type_version="   ")
        self.assertIsNone(spec.wt_type_version)
        self.assertEqual(spec.validate(), [])

    def test_parser_accepts_wt_type_version(self):
        args = si._build_parser().parse_args(
            ["--site", "DEMO", "--db", DB_OK, "--seed",
             "--reference-climatology", "testMESO",
             "--wt-type-version", "华润-0.429"])
        self.assertEqual(args.wt_type_version, "华润-0.429")


class TestSeedCliAndRun(unittest.TestCase):
    def test_parser_defaults(self):
        p = si._build_parser()
        args = p.parse_args(["--site", "DEMO", "--db", DB_OK])
        self.assertFalse(args.seed)
        self.assertIsNone(args.density)
        self.assertEqual(args.large_park_z0, 0.05)
        self.assertIsNone(args.reference_climatology)
        self.assertIsNone(args.computation_id_from)

    def test_parser_seed_flags(self):
        p = si._build_parser()
        args = p.parse_args(["--site", "DEMO", "--db", DB_OK, "--seed",
                             "--reference-climatology", "testMESO", "--height", "80",
                             "--computation-id-from", "综合1", "--large-park-z0", "0.1",
                             "--compute-wake", "--compute-temporal"])
        spec = si.SynthesisSpec(
            site=args.site, seed=args.seed, reference_climatology=args.reference_climatology,
            height=args.height, computation_id_from=args.computation_id_from,
            large_park_z0=args.large_park_z0, compute_wake=args.compute_wake,
            compute_temporal=args.compute_temporal)
        self.assertEqual(spec.validate(), [])
        self.assertEqual(spec.large_park_z0, 0.1)

    def test_dry_run_does_not_touch_database(self):
        fake = FakeSeedDb()
        with fake, mock.patch.object(mw, "_run_sql") as run_sql:
            result = si.run(seed_spec(), DB_OK, apply=False,
                            out_dir=Path(tempfile.gettempdir()) / "mup_seed_test")
        self.assertTrue(result.ok, result.message)
        run_sql.assert_not_called()
        self.assertTrue((Path(result.data["out_dir"]) / "apply.sql").exists())
        self.assertTrue((Path(result.data["out_dir"]) / "rollback.sql").exists())

    def test_apply_refuses_prod_db(self):
        with mock.patch.object(mw, "_run_sql") as run_sql:
            result = si.run(seed_spec(), "MUPLocalDb", apply=True)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.DB_GUARD)
        run_sql.assert_not_called()

    def test_apply_rolls_back_when_seed_verify_fails(self):
        result, _ = build()
        plan = result.data["plan_obj"]
        failed = mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                                 data={"failed": ["cpm_keys_match_source"]})
        with mock.patch.object(mw, "_run_sql",
                               side_effect=[(True, "applied", None), (True, "rb", None)]) as rs, \
                mock.patch.object(si, "_verify", return_value=failed):
            out = si.apply_plan(DB_OK, plan)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, mw.ImportCode.VERIFY)
        self.assertIn("已自动回滚", out.message)
        rs.assert_any_call(DB_OK, plan.rollback_sql)

    def test_zero_synthesis_verify_compares_cpm_sets_to_pcm(self):
        result, _ = build_zero_synthesis()
        plan = result.data["plan_obj"]
        expected = sorted(cid for ids in PCM_KEYS.values() for cid in ids)
        rows = [[eid, str(cid)] for eid, ids in PCM_KEYS.items() for cid in ids]
        calls = []

        def fake_rows(_db, sql, timeout=600):
            calls.append(" ".join(sql.split()))
            if "SELECT e.Element_Id, CONVERT(varchar(20), c.ComputationId)" in sql:
                return rows
            if "CONVERT(nvarchar(64), e.WindTurbineType_Id)" in sql:
                return [[eid, sid] for eid, sid in plan.mapping_type_map.items()]
            if "SELECT CFD_Id FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections WHERE" in sql:
                return []
            return [[str(sum(expected)), "1"]]

        with mock.patch.object(si, "_rows", side_effect=fake_rows):
            verified = si._verify_seed(DB_OK, plan)
        self.assertTrue(verified.data["checks"]["cpm_keys_match_source"],
                        verified.message)
        self.assertTrue(any("CONVERT(varchar(20), c.ComputationId)" in sql
                            for sql in calls))

    def test_zero_synthesis_verify_rejects_missing_or_extra_cpm_key(self):
        result, _ = build_zero_synthesis()
        plan = result.data["plan_obj"]
        rows = [[eid, str(cid)] for eid, ids in PCM_KEYS.items() for cid in ids]
        rows.pop()  # one planned PCM key is absent from CPM

        def fake_rows(_db, sql, timeout=600):
            if "SELECT e.Element_Id, CONVERT(varchar(20), c.ComputationId)" in sql:
                return rows
            if "CONVERT(nvarchar(64), e.WindTurbineType_Id)" in sql:
                return [[eid, sid] for eid, sid in plan.mapping_type_map.items()]
            if "SELECT CFD_Id FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections WHERE" in sql:
                return []
            return [[str(len(rows)), "1"]]

        with mock.patch.object(si, "_rows", side_effect=fake_rows):
            verified = si._verify_seed(DB_OK, plan)
        self.assertFalse(verified.ok)
        self.assertEqual(verified.code, mw.ImportCode.VERIFY)
        self.assertIn("cpm_keys_match_source", verified.message)


class TestSeedCfdResultGate(unittest.TestCase):
    """--seed 路径的结果文件门禁：与克隆路径同一判据、同一段报文（内部 raise）。

    负向金样 `202608_Test`/WT 的 16 个 CFD 全 0 结果行；正向金样生产 `MUPLocalDb`
    DEMO/WT 每个 9 行。这里只驱动假探针，不连库。
    """

    def test_objects_without_result_files_are_precondition(self):
        result, fake = build(probe=_probe_result(complete_count=0, cfd_total=0))
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(result.exit_code(), 7)
        self.assertIn("均无结果文件", result.message)
        self.assertIn("先在 MUP 里算完 CFD", result.message)
        self.assertEqual(fake.probe_calls, [(DB_OK, CASE_ID)])

    def test_internal_gate_raises_precondition_error(self):
        """seed 分支内部保持「raise PreconditionError」约定（build_plan 统一折算）。"""
        with FakeSeedDb(probe=_probe_result(complete_count=0, cfd_total=0)):
            with self.assertRaises(si.PreconditionError):
                si._build_seed_plan(seed_spec(), DB_OK, SITE_ID, "DEMO", CASE_ID,
                                    "WT", CFG_ID, "CaseElementConfiguration", 4)

    def test_probe_unknown_is_precondition_not_zero(self):
        result, _ = build(probe=_probe_result(ok=False, message="sqlcmd 超时"))
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.PRECONDITION)
        self.assertIn("无法确认 CFD 结果状态", result.message)
        self.assertIn("sqlcmd 超时", result.message)

    def test_partial_completion_passes_with_note(self):
        result, _ = build(probe=_probe_result(complete_count=2, cfd_total=16))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.data["plan"]["notes"],
                         ["16 个 CFD 对象中仅 2 个有完整结果族，其余未算完"])

    def test_all_complete_passes_without_note(self):
        result, _ = build(probe=_probe_result(complete_count=2, cfd_total=2))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.data["plan"]["notes"], [])

    def test_allow_no_cfd_result_escape_hatch_passes_with_note(self):
        result, _ = build(seed_spec(allow_no_cfd_result=True),
                          probe=_probe_result(complete_count=0, cfd_total=0))
        self.assertTrue(result.ok, result.message)
        self.assertIn("已显式豁免：工况无完整 CFD 结果", result.data["plan"]["notes"][0])

    def test_allow_no_cfd_result_note_states_the_runtime_consequence(self):
        """seed 路径同样走 _judge_cfd_results：豁免输出必须点名运行期后果。"""
        result, _ = build(seed_spec(allow_no_cfd_result=True),
                          probe=_probe_result(complete_count=0, cfd_total=0))
        self.assertTrue(result.ok, result.message)
        joined = "\n".join(str(n) for n in result.data["plan"]["notes"])
        self.assertIn("已按 --allow-no-cfd-result 豁免", joined)
        self.assertIn("运行期发送/计算将失败（仅占位用途）", joined)


class TestUnreadableDbIsTyped(unittest.TestCase):
    """库读不到（不存在/登录失败/sqlcmd 故障）必须是 typed DB_GUARD，不能裸异常。

    `_rows` 在这种情形抛 RuntimeError。若调用点只接 LookupError，异常会一路冒到
    main 之外：CLI 退出码 1、message 为空，manifest 只剩「接口退出码 1：」，
    人看不出为什么失败——其余 9 个写者都是 exit 4 + db_guard + 明确原因。
    """

    def _boom(self, _db, _sql, timeout=600):
        raise RuntimeError("Login failed for user 'x'. Cannot open database.")

    def test_clone_path_schema_probe_is_db_guard(self):
        with mock.patch.object(si, "_rows", side_effect=self._boom):
            result = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.DB_GUARD)
        self.assertIn("无法读取目标库", result.message)
        self.assertEqual(result.exit_code(), 4)

    def test_seed_path_schema_probe_is_db_guard(self):
        with mock.patch.object(si, "_rows", side_effect=self._boom):
            result = si.build_plan(seed_spec(), DB_OK)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.DB_GUARD)
        self.assertIn("无法读取目标库", result.message)
        self.assertEqual(result.exit_code(), 4)


if __name__ == "__main__":
    unittest.main()
