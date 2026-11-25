# encoding: utf-8
"""F1（2026-11-18 发送前置核查）：限功率开关=1 时的「规则行前置」提示。

背景：`mup_synthesis_import` 只写 `WRAAnalysisParameters.Global_ComputeCurtailment`
这个开关位；限功率**规则行**（`dbo.CurtailmentConstraints` +
`dbo.WRAAnalysisElementsWT_CurtailmentConstraints`）的唯一写者是
`mup_turbine_import --curtailment-json`。克隆路径也只继承开关、不克隆源规则行，
所以开关=1 的目标对象在规则写入前，限功率输入是不完整的 —— 必须在发送前给出
一条明确的前置提示（不 fail-closed：先建综合、再跑限功率写者是合法顺序）。

本文件只测两件事：
  1) 纯函数 `_curtailment_precondition_note` 的行为（False→None / True→提示 dict）；
  2) 接线：clone 计划开关=1 时 `result.data["warnings"]` 含该提示、=0 时不含。

第 2 条自带一份**最小假读通道**（`_expectations` + `ReadChannels`），从
`tests/test_synthesis_import.py` 复制而来、不改动那个文件，也不跨模块 import
它的私有 helper —— 两份测试各自独立可读。假通道只吐 SELECT 结果，**不触库**。
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_synthesis_import as si

DB_OK = "MUPLocalDb_site_verify"
SITE_ID = "11111111-1111-1111-1111-111111111111"
CASE_ID = "22222222-2222-2222-2222-222222222222"
CFG_ID = "33333333-3333-3333-3333-333333333333"
SRC_A = "aaaaaaaa-0000-0000-0000-000000000001"
SRC_CO = "aaaaaaaa-0000-0000-0000-000000000002"
SRC_CC = "aaaaaaaa-0000-0000-0000-000000000003"
SRC_LP = "aaaaaaaa-0000-0000-0000-000000000004"
EWR_GUID = "56535ECB-1111-2222-3333-444444444444"


# --- 最小假读通道（复制自 tests/test_synthesis_import.py，各自独立可读）-----

def _fake_rows(expectations):
    """expectations: list of (needle, rows/callable)；按首次命中消费一次，未命中即失败。"""
    def fake(db, sql, timeout=600):
        s = " ".join(sql.split())
        for i, (needle, rows) in enumerate(expectations):
            if needle in s:
                del expectations[i]
                return rows(s) if callable(rows) else rows
        raise AssertionError("未预期的查询: " + s[:300])
    return fake


def _schema_rows(schema):
    return [[col, "nvarchar"] for col in schema]


def _sized_row(schema, values):
    """按 `_clone_literals` 的列序造一行：每个 t 列后面紧跟它的 DATALENGTH。"""
    row = []
    for name, kind in schema.items():
        value = values[name]
        if kind != "t":
            row.append("NULL" if value is None else str(value))
            continue
        if value is None:
            row.extend(["NULL", "-1"])
        else:
            encoded = str(value).encode("utf-16-le")
            row.extend([encoded.hex().upper(), str(len(encoded))])
    return row


def _wtt_sized_row(identifier=None, is_rews="0", version="V1", name="Turbine",
                   library="WTLIB", cert="CERT", design="DES", power="POW",
                   thrust="THR", turbulence="-100.0", id="WT-1"):
    """`_read_wtt_rows` 的 12-token 行：Version/Name 的 hex 后面紧跟 DATALENGTH。"""
    if identifier is None:
        identifier = id

    def encoded(value):
        if value is None:
            return ["NULL", "-1"]
        raw = str(value).encode("utf-16-le")
        return [raw.hex().upper(), str(len(raw))]

    return ([identifier, is_rews] + encoded(version) + encoded(name) +
            [library, cert, design, power, thrust, turbulence])


def _wtt_plain_row(values):
    """整行前适配：旧实现的 10-token 裸文本查询用这个形状。"""
    return [str(values.get(k) if values.get(k) is not None else "NULL")
            for k in ("id", "is_rews", "version", "name", "library",
                      "cert", "design", "power", "thrust", "turbulence")]


def _wtt_rows(values_list):
    """同一份源行按读 SQL 的形态回 12-token hex 或 10-token 裸文本。"""
    defaults = dict(id="WT-1", is_rews="0", version="V1", name="Turbine-1",
                    library="WTLIB-1", cert="CERT-1", design="DES-1",
                    power="POW-1", thrust="THR-1", turbulence="-100.0")
    values = [dict(defaults, **v) for v in values_list]

    def rows(sql):
        if "CONVERT(varbinary(max), Version)" in sql:
            return [_wtt_sized_row(**v) for v in values]
        return [_wtt_plain_row(v) for v in values]
    return rows


def _default_wtt_values():
    return [{}, dict(id="WT-2", name="Turbine-2", library="WTLIB-2",
                     cert="CERT-2", design="DES-2", power="POW-2", thrust="THR-2")]


def _wtt_guard_rules():
    """4 个子对象存在性计数（P2-4 守卫）；needle 按假库的 SQL 片段命中。"""
    return [
        ("SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id=", [["1"]]),
        ("SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id=", [["1"]]),
        ("SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id=", [["1"]]),
        ("SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id=", [["1"]]),
    ]


def _add_source_ignore_dir_rule(exp, ignored_ids=None):
    """Clone build reads the source ignored rows before deciding what to copy."""
    exp = list(exp)
    exp.append(("FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections d LEFT JOIN",
                [[i, "1"] for i in (ignored_ids or [])]))
    return exp


def _mock_parameters_row(compute_curtailment="0"):
    """克隆源的参数行（69 列，按 T_PARAMETERS 列序）。

    `compute_curtailment` 控制源行的 `Global_ComputeCurtailment` 位 —— 本文件
    接线测试就是靠它把「源综合开着限功率」这个形态喂进克隆路径。
    """
    vals = {c: "0.0" for c in si.T_PARAMETERS}
    vals["Climatology_ReferenceAirDensity"] = "1.225"
    vals["Climatology_ReferenceAirDensityAltitude"] = "0.0"
    vals["Global_SectorStep"] = "22.5"
    vals["Wake_AlphaMax"] = "0.075"
    vals["SpeedReductionModel"] = "3"
    vals["Weibull_MethodMapping"] = "1"
    # 与并行任务 A（E1/E2 守卫）合并后仍成立：源行的并行核数/IEC 必须是库内
    # 合法形态，否则 build_plan 会先 fail-closed，接线测试到不了限功率提示。
    vals["Global_ParallelCore"] = "4"
    vals["Global_ComputeIec"] = "1"
    vals["Global_ComputeCurtailment"] = compute_curtailment
    return [vals[c] for c in si.T_PARAMETERS]


class ReadChannels:
    """接管两条读通道：普通定宽读 `_rows` + P1-A 的变长定宽读 `_sized_rows`/`_var_width`。"""

    def __init__(self, expectations):
        self.fake = _fake_rows(expectations)
        self.widths = []
        self.reads = []
        self.cfd_total = 0

    def _rows(self, db, sql, timeout=600):
        self.reads.append(sql)
        rows = self.fake(db, sql)
        if "JOIN dbo.CFD cfd ON" in " ".join(sql.split()):
            self.cfd_total = len(rows or [])
        return rows

    def _probe_cfd(self, db, case_id):
        import mup_weather_import as mw
        return mw.ImportResult(
            True, mw.ImportCode.OK, "",
            data={"case_id": CASE_ID, "cfd_total": self.cfd_total,
                  "complete_count": self.cfd_total, "per_cfd": {}})

    def _sized(self, db, sql, width, timeout=600):
        self.widths.append(width)
        return self.fake(db, sql)

    def _width(self, db, probe_sql, timeout=120):
        return 8000

    def __enter__(self):
        self._patches = [
            mock.patch.object(si, "_rows", side_effect=self._rows),
            mock.patch.object(si, "_sized_rows", side_effect=self._sized),
            mock.patch.object(si, "_var_width", side_effect=self._width),
            mock.patch.object(si, "_probe_cfd_results", side_effect=self._probe_cfd),
        ]
        for patcher in self._patches:
            patcher.start()
        return self

    def __exit__(self, *exc):
        for patcher in self._patches:
            patcher.stop()
        return False


def _expectations(compute_curtailment="0"):
    """clone build_plan 需要的全部 SELECT 期望（最小集）。"""
    exp = [
        ("WHERE t.name=N'ComputationObject'", _schema_rows(si.T_COMPUTATION_OBJECT)),
        ("WHERE t.name=N'WRAAnalysis'", _schema_rows(si.T_WRA_ANALYSIS)),
        ("WHERE t.name=N'WRAAnalysisClimatologyConfiguration'",
         _schema_rows(si.T_CLIMATO_CONFIG)),
        ("WHERE t.name=N'WRAAnalysis_ClimatologyConfiguration'",
         _schema_rows(si.T_LINK_CLIMATO)),
        ("WHERE t.name=N'WRAAnalysis_TemporalClimatology'",
         _schema_rows(si.T_LINK_TEMPORAL)),
        ("WHERE t.name=N'WRAAnalysis_CFDs'", _schema_rows(si.T_LINK_CFD)),
        ("WHERE t.name=N'WRAAnalysis_ExtremeWindIgnoredDirections'",
         _schema_rows(si.T_LINK_IGNORED_DIRECTIONS)),
        ("WHERE t.name=N'WRAAnalysisWeightingZone'", _schema_rows(si.T_WEIGHTING_ZONE)),
        ("WHERE t.name=N'WRAAnalysisWeightingZoneClimatologyWeight'",
         _schema_rows(si.T_WEIGHTING_WEIGHT)),
        ("WHERE t.name=N'WRAAnalysisElements'", _schema_rows(si.T_ELEMENTS)),
        ("WHERE t.name=N'WRAAnalysisComputationPointConfidenceMethod'",
         _schema_rows(si.T_CPM)),
        ("WHERE t.name=N'WRAAnalysisLargeParkConfiguration'",
         _schema_rows(si.T_LARGE_PARK)),
        ("WHERE t.name=N'WRAAnalysisParameters'", _schema_rows(si.T_PARAMETERS)),
        ("WHERE t.name=N'WROutputs'", _schema_rows(si.T_OUTPUTS)),
        ("WHERE t.name=N'WRAWTType'", _schema_rows(si.T_WRAWTYPE)),
        ("WHERE t.name=N'WTTypeCertification'", _schema_rows(si.T_WTTYPE_CERT)),
        ("WHERE t.name=N'WTTypeDesign'", _schema_rows(si.T_WTTYPE_DESIGN)),
        ("WHERE t.name=N'WTTypeCurveCollection'", _schema_rows(si.T_WTTYPE_CURVECOLL)),
        ("WHERE t.name=N'WTTypeCurve'", _schema_rows(si.T_WTTYPE_CURVE)),
        ("FROM dbo.Sites WHERE Id=", [[SITE_ID, "DEMO"]]),
        ("FROM dbo.Cases WHERE Parent_Id=", [[CASE_ID, "WT"]]),
        ("FROM dbo.Configurations WHERE Case_Id=",
         [[CFG_ID, "CaseElementConfiguration"]]),
        ("FROM dbo.Configuration_Element WHERE ConfigurationId=", [["2"]]),
        # _analyses_of_case 被调两次（克隆源选择 + 编号基线）
        ("ORDER BY a.SynthesisNumber", [[SRC_A, "综合1", "1", SRC_CO, "2"]]),
        ("ORDER BY a.SynthesisNumber", [[SRC_A, "综合1", "1", SRC_CO, "2"]]),
        ("AND NOT EXISTS", [["0"]]),
        ("JOIN dbo.CFD cfd ON",
         [["CFO1", "22", "2"], ["CFO2", "45", "2"], ["CFO3", "67", "2"]]),
        ("OR a.SynthesisNumber=", [["0"]]),
        ("FROM dbo.WRAAnalysis WHERE Id=",
         [_sized_row(si.T_WRA_ANALYSIS,
                     {"Id": SRC_A, "Description": None, "Name": "综合1",
                      "SynthesisNumber": "1", "ExtremeWindReferencePointId": "1157",
                      "ExtremeWindReference_Id": EWR_GUID,
                      "ReferenceClimatology_Id": SRC_CC,
                      "ComputationObject_Id": SRC_CO})]),
        ("SELECT Wake_AlphaMax, SpeedReductionModel, Weibull_MethodMapping",
         [["0.075", "3", "1"]]),
        ("FROM dbo.WRAAnalysis_ClimatologyConfiguration l JOIN dbo.WRAAnalysis a",
         [[SRC_CC, "1"]]),
        ("FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id=",
         [[SRC_CC, "5", "0", "80.0", "0.1", "CLIM-1", "EL-1"]]),
        ("FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id=",
         [[SRC_CC, "5", "0", "80.0", "0.1", "CLIM-1", "EL-1"]]),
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
         [_mock_parameters_row(compute_curtailment)]),
    ] + _wtt_guard_rules() * 2
    return _add_source_ignore_dir_rule(exp)


def _build_clone_plan(compute_curtailment="0"):
    """跑一次 clone 计划（假读通道，不触库），返回 ImportResult。"""
    spec = si.SynthesisSpec(site="DEMO", clone_from="综合1")
    with ReadChannels(_expectations(compute_curtailment)):
        return si.build_plan(spec, DB_OK)


def _warning_messages(result):
    return [str(w.get("message", "")) for w in (result.data.get("warnings") or [])]


# --- seed 路径的最小假读通道（复制自 tests/test_synthesis_import_seed.py）----

# 冻结快照：2026-11-05 从生产 MUPLocalDb 只读读出（Discriminator='MTDDefaultParameter'
# AND MTDUserObject_Id IS NULL 的 WRAAnalysis* 键）。seed 路径的参数默认值从
# dbo.Parameters 取，这份快照是那份读的替身。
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
CLIM_ID = "cccccccc-0000-0000-0000-000000000001"
WT_ID = "dddddddd-0000-0000-0000-000000000001"
CERT_ID = "eeeeeeee-0000-0000-0000-000000000001"
DESIGN_ID = "eeeeeeee-0000-0000-0000-000000000002"
POWER_ID = "eeeeeeee-0000-0000-0000-000000000003"
THRUST_ID = "eeeeeeee-0000-0000-0000-000000000004"


def _config_elements():
    return [
        ["EL-M1", "M1", "MTDElementMast"],
        ["EL-MAP", "Mapping(1)", "MTDElementMapping"],
        ["EL-W1", "W1", "MTDElementWindTurbine"],
        ["EL-W2", "W2", "MTDElementWindTurbine"],
    ]


def _key_rows():
    rows = []
    for el, keys in (("EL-W1", TURBINE_KEYS), ("EL-W2", TURBINE2_KEYS),
                     ("EL-M1", [MAST_KEY]), ("EL-MAP", [None])):
        for k in keys:
            rows.append([el, "NULL" if k is None else k])
    return rows


class FakeSeedDb:
    """按 SQL 片段分派的假读通道（seed 路径）。只吐 SELECT 结果，不触库。"""

    def __init__(self):
        self.calls = []
        self.cfd_total = 0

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
            ("FROM dbo.Configurations WHERE Case_Id=",
             [[CFG_ID, "CaseElementConfiguration"]]),
            ("FROM dbo.Configuration_Element WHERE ConfigurationId=", [["4"]]),
            ("ORDER BY a.SynthesisNumber", [[SRC_A, "综合1", "1", SRC_CO, "4"]]),
            ("FROM dbo.Configuration_Element ce JOIN dbo.Elements", _config_elements()),
            ("JOIN dbo.CFD cfd ON", [["CFO-1", "22", "2"], ["CFO-2", "45", "2"]]),
            ("ORDER BY COUNT(DISTINCT e.Element_Id) DESC", [[SRC_A, "1", "综合1", "4"]]),
            ("CONVERT(varchar(20), c.ComputationId)", _key_rows()),
            ("FROM dbo.Climatologies WHERE Name=", [[CLIM_ID, "testMESO"]]),
            ("SELECT Meter FROM dbo.ClimatologyHeights", [["80.0"]]),
            ("FROM dbo.ClimatologyHeights h", [["1"]]),
            ("SELECT Id, Name FROM dbo.WTType ORDER BY Name", [[WT_ID, "WT-test"]]),
            ("SELECT COUNT(*) FROM dbo.WTType WHERE Id=", [["1"]]),
            ("ISNULL(Certification_Id,'NULL')",
             [[CERT_ID, DESIGN_ID, POWER_ID, THRUST_ID]]),
            ("SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id=", [["1"]]),
            ("SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id=", [["1"]]),
            ("SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id=", [["1"]]),
            ("SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion",
             [["Cp0.429", "VER-CP0429", "0"]]),
            ("FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=",
             [[str("Cp0.429").encode("utf-16-le").hex().upper(), "1"]]),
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
        for needle, rows in self._rules():
            if needle in s:
                if needle == "JOIN dbo.CFD cfd ON":
                    self.cfd_total = len(rows or [])
                return rows
        raise AssertionError("未预期的查询: " + s[:240])

    def _probe_cfd(self, db, case_id):
        import mup_weather_import as mw
        return mw.ImportResult(
            True, mw.ImportCode.OK, "",
            data={"case_id": CASE_ID, "cfd_total": self.cfd_total,
                  "complete_count": self.cfd_total, "per_cfd": {}})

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


def _build_seed_plan(compute_curtailment=None):
    """跑一次 --seed 计划（假读通道，不触库），返回 ImportResult。"""
    spec = si.SynthesisSpec(
        site="DEMO", case="WT", name="综合6", seed=True,
        reference_climatology="testMESO", height=80.0,
        compute_curtailment=compute_curtailment)
    with FakeSeedDb():
        return si.build_plan(spec, DB_OK)


# --- 纯函数测试 -------------------------------------------------------------

class TestCurtailmentPreconditionNote(unittest.TestCase):
    """`_curtailment_precondition_note` 的纯函数行为。"""

    def test_disabled_returns_none(self):
        self.assertIsNone(si._curtailment_precondition_note(False))

    def test_enabled_returns_message_dict(self):
        note = si._curtailment_precondition_note(True)
        self.assertIsInstance(note, dict)
        self.assertIn("message", note)
        self.assertTrue(note["message"].strip())

    def test_message_names_both_constraint_tables_and_their_writer(self):
        text = si._curtailment_precondition_note(True)["message"]
        for needle in ("CurtailmentConstraints",
                       "WRAAnalysisElementsWT_CurtailmentConstraints",
                       "mup_turbine_import",
                       "--curtailment-json"):
            self.assertIn(needle, text)

    def test_message_states_the_switch_and_the_incomplete_input(self):
        text = si._curtailment_precondition_note(True)["message"]
        self.assertIn("Global_ComputeCurtailment=1", text)
        self.assertIn("限功率输入不完整", text)

    def test_non_zero_truthy_inputs_are_treated_as_enabled(self):
        """签名是 bool：任何真值都应给出提示（0/False 才静默）。"""
        for truthy in (True, 1, 2, "1"):
            note = si._curtailment_precondition_note(truthy)
            self.assertIsInstance(note, dict, truthy)
            self.assertIn("message", note)
        for falsy in (False, 0, 0.0, "", None, []):
            self.assertIsNone(si._curtailment_precondition_note(falsy), falsy)

    def test_note_shape_is_stable_across_calls(self):
        self.assertEqual(si._curtailment_precondition_note(True),
                         si._curtailment_precondition_note(True))


# --- 接线测试（计划级）-----------------------------------------------------

class TestCurtailmentNoticeWiring(unittest.TestCase):
    """clone 路径：开关=1 → warnings 含前置提示；开关=0 → 不含。"""

    def test_clone_plan_with_curtailment_enabled_emits_precondition_note(self):
        result = _build_clone_plan("1")
        self.assertTrue(result.ok, result.message)
        messages = _warning_messages(result)
        self.assertTrue(any("限功率开关 Global_ComputeCurtailment=1" in m
                            for m in messages), messages)
        self.assertTrue(any("mup_turbine_import --curtailment-json" in m
                            for m in messages), messages)

    def test_clone_plan_with_curtailment_disabled_has_no_precondition_note(self):
        result = _build_clone_plan("0")
        self.assertTrue(result.ok, result.message)
        messages = _warning_messages(result)
        self.assertFalse(any("限功率开关" in m for m in messages), messages)

    def test_clone_plan_effective_value_reaches_the_plan(self):
        """接线点用的是**最终生效值**（源值 + 显式覆盖），不是 spec 的 None。"""
        result = _build_clone_plan("0")
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertFalse(plan.overrides["compute_curtailment"])


class TestCurtailmentNoticeSeedWiring(unittest.TestCase):
    """seed 路径：--compute-curtailment 1 → warnings 含前置提示；未指定 → 不含。"""

    def test_seed_plan_with_curtailment_enabled_emits_precondition_note(self):
        result = _build_seed_plan(True)
        self.assertTrue(result.ok, result.message)
        messages = _warning_messages(result)
        self.assertTrue(any("限功率开关 Global_ComputeCurtailment=1" in m
                            for m in messages), messages)
        self.assertTrue(any("mup_turbine_import --curtailment-json" in m
                            for m in messages), messages)

    def test_seed_plan_without_curtailment_has_no_precondition_note(self):
        result = _build_seed_plan(None)
        self.assertTrue(result.ok, result.message)
        messages = _warning_messages(result)
        self.assertFalse(any("限功率开关" in m for m in messages), messages)

    def test_seed_plan_effective_value_reaches_the_plan(self):
        result = _build_seed_plan(True)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertTrue(plan.overrides["compute_curtailment"])


if __name__ == "__main__":
    unittest.main()
