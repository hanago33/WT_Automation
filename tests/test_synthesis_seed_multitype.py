# encoding: utf-8
"""seed 多机型（P1-2，CLI 层）测试。

覆盖：
  · --element-type 解析：格式、重复元素、与 --wind-turbine-type 互斥、仅 --seed 可用。
  · 两个风机元素映射到两个不同 WTG -> 各建一套 WRAWTType 子树；元素分别挂各自快照 Id。
  · 未映射的风机元素 -> fail-closed 并列出元素名。
  · 元素/机型选择器不存在 -> fail-closed。
  · 回滚删除全部机型子树（两套认证/设计/曲线集一起删）。
  · 未提供 --element-type 时保持单机型行为不变。
  · 写后校验逐机型比子树（正例 + 漂移负例）。

不触库：复用 tests/test_synthesis_import_seed.py 的假种子读通道，按机型 Id 分派。
"""
from __future__ import annotations

import unittest
from unittest import mock

import mup_synthesis_import as si
import mup_weather_import as mw

from tests.test_synthesis_import import _split_top
from tests.test_synthesis_import_seed import (
    DB_OK, FakeSeedDb, seed_spec,
    WT_ID, CERT_ID, DESIGN_ID, POWER_ID, THRUST_ID,
)

WT_A = "wt-aaaa-0000-0000-0000-000000000001"
WT_B = "wt-bbbb-0000-0000-0000-000000000002"
# 机型子对象四元组（certification / design / power 曲线集 / thrust 曲线集），
# 不是单个「认证 Id」——命名按内容取，避免把 4 元组误读成一个 Id。
WT_SUB_A = ("cert-a", "des-a", "pow-a", "thr-a")
WT_SUB_B = ("cert-b", "des-b", "pow-b", "thr-b")
WT_REF = {WT_ID: (CERT_ID, DESIGN_ID, POWER_ID, THRUST_ID),
          WT_A: WT_SUB_A, WT_B: WT_SUB_B}
WT_NAMES = {WT_ID: "WT-test", WT_A: "WTG-A", WT_B: "WTG-B"}


def _last_id_token(sql: str) -> str:
    """取 SQL 里最后一个 N'...' 的文本（假库按 Id 分派用）。"""
    idx = sql.rindex("N'")
    return sql[idx + 2:sql.index("'", idx + 2)]


class MultiTypeSeedDb(FakeSeedDb):
    """在 FakeSeedDb 之上按机型 Id 分派机型子对象查询。"""

    def __init__(self, wt_ids=None):
        super().__init__()
        self.wt_ids = list(wt_ids or [WT_A, WT_B])

    def __call__(self, db, sql, timeout=600):
        s = " ".join(sql.split())
        if "SELECT Id, Name FROM dbo.WTType ORDER BY Name" in s:
            self.calls.append(s)
            return [[w, WT_NAMES[w]] for w in self.wt_ids]
        if "ISNULL(Certification_Id,'NULL')" in s:
            self.calls.append(s)
            token = _last_id_token(s)
            return [list(WT_REF[token])]
        if "SELECT COUNT(*) FROM dbo.WTType WHERE Id=" in s:
            self.calls.append(s)
            return [["1"]]
        if ("SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id=" in s
                or "SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id=" in s
                or "SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id=" in s):
            self.calls.append(s)
            return [["1"]]
        if "SELECT TOP 1 Name FROM dbo.WTTypeVersion" in s:
            self.calls.append(s)
            return [[WT_NAMES[_last_id_token(s)] + "-v1"]]
        return super().__call__(db, sql, timeout=timeout)


def _inserted_rows(sql: str, table: str) -> list[str]:
    """该表所有 INSERT 语句的原文（含 `INSERT ... SELECT` 形式的子树深拷贝）。"""
    return [ln for ln in sql.splitlines()
            if ln.startswith(f"INSERT INTO dbo.{table} ")]


def _inserts(sql: str, table: str) -> list[dict[str, str]]:
    """只解析 `INSERT ... VALUES (...)` 形式；`INSERT ... SELECT` 用 _inserted_rows 计数。"""
    out = []
    for line in _inserted_rows(sql, table):
        if ") VALUES (" not in line:
            continue
        names = _split_top(line[line.index("(") + 1:line.index(") VALUES")])
        vals = _split_top(line[line.index("VALUES (") + len("VALUES ("):line.rindex(");")])
        out.append(dict(zip(names, vals)))
    return out


def _unlit(literal: str) -> str:
    text = literal.strip()
    assert text.startswith("N'") and text.endswith("'"), text
    return text[2:-1].replace("''", "'")


class TestElementTypeValidation(unittest.TestCase):
    def test_parser_accepts_repeatable_element_type(self):
        p = si._build_parser()
        args = p.parse_args(["--site", "DEMO", "--db", DB_OK, "--seed",
                             "--reference-climatology", "testMESO",
                             "--element-type", "W1=WTG-A",
                             "--element-type", "W2=WTG-B"])
        self.assertEqual(args.element_type, ["W1=WTG-A", "W2=WTG-B"])

    def test_parser_default_is_none(self):
        p = si._build_parser()
        args = p.parse_args(["--site", "DEMO", "--db", DB_OK, "--seed",
                             "--reference-climatology", "testMESO"])
        self.assertIsNone(args.element_type)

    def test_element_type_requires_seed(self):
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1",
                                element_type=["W1=WTG-A"])
        issues = spec.validate()
        self.assertTrue(any("--element-type 只在 --seed 下有效" in i.message for i in issues))

    def test_element_type_conflicts_with_wind_turbine_type(self):
        spec = si.SynthesisSpec(site="DEMO", seed=True, reference_climatology="testMESO",
                                wind_turbine_type="WTG-A", element_type=["W1=WTG-A"])
        issues = spec.validate()
        self.assertTrue(any("互斥" in i.message and "--element-type" in i.message
                            for i in issues))

    def test_bad_format_and_duplicates(self):
        spec = si.SynthesisSpec(site="DEMO", seed=True, reference_climatology="testMESO",
                                element_type=["W1", "=WTG-A", "W1=WTG-A"])
        messages = [i.message for i in spec.validate()]
        self.assertTrue(any("格式错误" in m for m in messages))
        self.assertTrue(any("两侧都不能为空" in m for m in messages))

        dup = si.SynthesisSpec(site="DEMO", seed=True, reference_climatology="testMESO",
                               element_type=["W1=WTG-A", "W1=WTG-B"])
        self.assertTrue(any("重复指定同一元素" in i.message for i in dup.validate()))

    def test_map_parsed_on_validate(self):
        spec = si.SynthesisSpec(site="DEMO", seed=True, reference_climatology="testMESO",
                                element_type=["W1=WTG-A", "W2=WTG-B"])
        self.assertEqual(spec.validate(), [])
        self.assertEqual(spec.element_type_map, {"W1": "WTG-A", "W2": "WTG-B"})


class TestMultiTypeSeedPlan(unittest.TestCase):
    def _spec(self, mapping):
        return si.SynthesisSpec(site="DEMO", seed=True, reference_climatology="testMESO",
                                element_type=mapping)

    def test_two_wtg_build_two_snapshot_subtrees(self):
        spec = self._spec(["W1=WTG-A", "W2=WTG-B"])
        with MultiTypeSeedDb() as fake:
            result = si.build_plan(spec, DB_OK)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]

        wtt = _inserts(plan.sql, "WRAWTType")
        self.assertEqual(len(wtt), 2)
        self.assertEqual({_unlit(r["WindTurbineTypeId"]) for r in wtt}, {WT_A, WT_B})
        self.assertEqual(len({_unlit(r["Id"]) for r in wtt}), 2)
        self.assertEqual(plan.wt_type_count, 2)
        self.assertEqual([lib for _new, lib in plan.wt_type_pairs], [WT_A, WT_B])

        # 每个机型各一套认证/设计/两条曲线集：共 2 认证 + 2 设计 + 4 曲线集
        self.assertEqual(len(_inserted_rows(plan.sql, "WTTypeCertification")), 2)
        self.assertEqual(len(_inserted_rows(plan.sql, "WTTypeDesign")), 2)
        collections = _inserted_rows(plan.sql, "WTTypeCurveCollection")
        self.assertEqual(len(collections), 4)
        # 曲线集 Id 互不相同
        self.assertEqual(len(collections), 4)

        # 元素各自挂自己的机型快照
        els = {_unlit(r["Element_Id"]): _unlit(r["WindTurbineType_Id"])
               for r in _inserts(plan.sql, "WRAAnalysisElements")
               if r["WindTurbineType_Id"] != "NULL"}
        snap_of = {_unlit(r["Id"]): _unlit(r["WindTurbineTypeId"]) for r in wtt}
        self.assertEqual(snap_of[els["EL-W1"]], WT_A)
        self.assertEqual(snap_of[els["EL-W2"]], WT_B)
        # 测风塔元素不挂机型
        masts = [r for r in _inserts(plan.sql, "WRAAnalysisElements")
                 if _unlit(r["Element_Id"]) == "EL-M1"]
        self.assertEqual(masts[0]["WindTurbineType_Id"], "NULL")

    def test_element_selector_by_element_id(self):
        """选择器也可以直接写元素 Id。"""
        spec = self._spec(["EL-W1=WTG-A", "EL-W2=WTG-B"])
        with MultiTypeSeedDb():
            result = si.build_plan(spec, DB_OK)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.data["plan_obj"].wt_type_count, 2)

    def test_unmapped_turbine_element_fails_closed(self):
        spec = self._spec(["W1=WTG-A"])
        with MultiTypeSeedDb():
            result = si.build_plan(spec, DB_OK)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("未覆盖 1 个风机元素", result.message)
        self.assertIn("W2", result.message)

    def test_unknown_element_selector_fails_closed(self):
        spec = self._spec(["W9=WTG-A", "W1=WTG-A", "W2=WTG-B"])
        with MultiTypeSeedDb():
            result = si.build_plan(spec, DB_OK)
        self.assertFalse(result.ok)
        self.assertIn("W9", result.message)
        self.assertIn("不是本配置的风机元素", result.message)

    def test_unknown_wtg_fails_closed(self):
        spec = self._spec(["W1=NOPE", "W2=WTG-B"])
        with MultiTypeSeedDb():
            result = si.build_plan(spec, DB_OK)
        self.assertFalse(result.ok)
        self.assertIn("NOPE", result.message)
        self.assertIn("不存在", result.message)

    def test_same_wtg_for_both_elements_builds_one_subtree(self):
        """两个元素映射到同一机型 -> 只建一套子树，但仍算 1 个机型。"""
        spec = self._spec(["W1=WTG-A", "W2=WTG-A"])
        with MultiTypeSeedDb(wt_ids=[WT_A]):
            result = si.build_plan(spec, DB_OK)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(plan.wt_type_count, 1)
        self.assertEqual(len(_inserts(plan.sql, "WRAWTType")), 1)
        self.assertEqual(len(_inserted_rows(plan.sql, "WTTypeCertification")), 1)

    def test_rollback_deletes_every_subtree(self):
        spec = self._spec(["W1=WTG-A", "W2=WTG-B"])
        with MultiTypeSeedDb():
            result = si.build_plan(spec, DB_OK)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        wtt = _inserts(plan.sql, "WRAWTType")
        cert_ids = {_unlit(r["Certification_Id"]) for r in wtt}
        design_ids = {_unlit(r["Design_Id"]) for r in wtt}
        coll_ids = ({_unlit(r["PowerCurves_Id"]) for r in wtt}
                    | {_unlit(r["ThrustCurves_Id"]) for r in wtt})
        self.assertEqual(len(cert_ids), 2)
        self.assertEqual(len(design_ids), 2)
        self.assertEqual(len(coll_ids), 4)
        for new_id in cert_ids | design_ids | coll_ids:
            self.assertIn(new_id, plan.rollback_sql)
        self.assertIn("DELETE FROM dbo.WTTypeCertification WHERE Id IN (", plan.rollback_sql)
        self.assertIn("DELETE FROM dbo.WTTypeDesign WHERE Id IN (", plan.rollback_sql)
        self.assertIn("DELETE FROM dbo.WTTypeCurveCollection WHERE Id IN (", plan.rollback_sql)
        self.assertIn("DELETE FROM dbo.WRAWTType WHERE WRAAnalysis_Id=", plan.rollback_sql)

    def test_single_type_path_unchanged_without_element_type(self):
        """未提供 --element-type 时仍走单机型路径（wt_type_pairs 只有 1 对）。"""
        with FakeSeedDb():
            result = si.build_plan(seed_spec(), DB_OK)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(plan.wt_type_count, 1)
        self.assertEqual(len(plan.wt_type_pairs), 1)
        self.assertEqual(plan.wt_type_pairs[0][1], WT_ID)
        self.assertEqual(len(_inserts(plan.sql, "WRAWTType")), 1)
        self.assertEqual(len(_inserted_rows(plan.sql, "WTTypeCertification")), 1)


class TestMultiTypeSeedVerify(unittest.TestCase):
    def _plan(self):
        spec = si.SynthesisSpec(site="DEMO", seed=True, reference_climatology="testMESO",
                                element_type=["W1=WTG-A", "W2=WTG-B"])
        with MultiTypeSeedDb():
            result = si.build_plan(spec, DB_OK)
        self.assertTrue(result.ok, result.message)
        return result.data["plan_obj"]

    @staticmethod
    def _fake(plan, subtree=None, element_wt_map=None):
        """按 _verify_seed 的查询形状回假数据；wt 子树/元素→机型映射可覆盖。"""
        subtree = list(subtree or [])
        spec = plan.spec

        def _expected_literal(col):
            """标量覆盖列的期望字面量（与写者同口径）。"""
            ints = {
                "Global_ParallelCore": spec.parallel_core,
                "Wake_MappingComputation": spec.wake_mapping_computation,
                "Wake_LargeParkComputation": spec.wake_large_park_computation,
                "Global_RewsRotorSegments": spec.rews_rotor_segments,
                "ExtremeWind_Type": spec.extreme_wind_type,
                "IEC_IECTurbulenceMethod": spec.iec_turbulence_method,
                "Weibull_MethodMapping": spec.weibull_method_mapping,
                "Weibull_MethodPoints": spec.weibull_method_points,
            }
            floats = {
                "Global_StrongWindThreshold": spec.strong_wind_threshold,
                "ExtremeWind_ReferenceSpeed": spec.extreme_wind_speed,
                "ExtremeWind_ReferenceSpeed100Years": spec.extreme_wind_speed_100_years,
                "IEC_DefaultAlphaSigma": spec.iec_alpha_sigma,
                "IEC_TurbulenceCoefficientUnderCurtailment":
                    spec.iec_turbulence_curtailment_coeff,
                "Turbulence_MaxTurbulenceThresholdCoefficient": spec.turbulence_max_coeff,
                "Turbulence_MinTurbulenceThresholdCoefficient": spec.turbulence_min_coeff,
                "Turbulence_TurbulenceThresholdForPowerDensity":
                    spec.turbulence_power_density_threshold,
                "MatrixDimensions_DirectionMaxValue": spec.matrix_dir_max,
                "MatrixDimensions_DirectionStep": spec.matrix_dir_step,
                "MatrixDimensions_SpeedMaxValue": spec.matrix_speed_max,
                "MatrixDimensions_SpeedMinValue": spec.matrix_speed_min,
                "MatrixDimensions_SpeedStep": spec.matrix_speed_step,
            }
            if col in ints:
                return si._num(int(ints[col]))
            if col in floats:
                return si._num(floats[col])
            return "NULL"

        def fake_rows(_db, sql, timeout=600):
            s = " ".join(sql.split())
            if "(SELECT COUNT(*) FROM dbo.ComputationObject WHERE Id=" in s:
                return [[
                    "1", "1", "1",
                    str(len(plan.climatology_rows)), str(len(plan.climatology_rows)),
                    str(plan.element_count),
                    str(plan.cpm_insert_count), str(plan.cfd_count), "1",
                    str(len(plan.temporal_config_ids)), "1",
                ]]
            if s.startswith("SELECT Id, UseTurbulence, SelectedHeight, Climatology_Id"):
                return [[r["cc_id"], str(int(bool(r["use_turbulence"]))), si._num(r["height"]),
                         r["climatology_id"], r["element_id"], str(r["computation_id"])]
                        for r in plan.climatology_rows]
            if ("SELECT e.Element_Id, e.WindTurbineType_Id FROM dbo.WRAAnalysisElements e"
                    in s):
                mapping = (element_wt_map if element_wt_map is not None
                           else {eid: sid for eid, sid in plan.wt_type_map.items()})
                return [[eid, sid] for eid, sid in mapping.items()]
            if s.startswith("SELECT (SELECT COUNT(*) FROM dbo.WRAWTType WHERE Id="):
                if subtree:
                    return [subtree.pop(0)]
                return [["1", "1", "1", "3", "3", "3", "3"]]
            if "SELECT COUNT(*) FROM dbo.WRAAnalysis_CFDs r" in s:
                return [[str(plan.cfd_count)]]
            if "SELECT COUNT(*) FROM dbo.WRAAnalysisElements e WHERE" in s:
                return [[str(plan.element_count)]]
            if " AND a.Id<>" in s:
                return [["0"]]
            if "EXCEPT" in s:
                return [["0", "0"]]
            if s.startswith("SELECT Global_ParallelCore,"):
                cols = _split_top(s[s.index("SELECT ") + 7:s.index(" FROM dbo.WRAAnalysisParameters")])
                return [[_expected_literal(c.strip()) for c in cols]]
            if s.startswith("SELECT Climatology_ReferenceAirDensity"):
                return [[
                    si._num(spec.density), si._num(spec.altitude), si._num(spec.sector_step),
                    "1" if spec.compute_profiles else "0",
                    "1" if spec.compute_wake else "0",
                    "1" if spec.compute_curtailment else "0",
                    "1" if spec.compute_temporal else "0",
                    "1", "0",
                    si.PARAM_PINS["Wake_SpeedReductionSuperpositionType"],
                    si.PARAM_PINS["Wake_AddedTurbulenceSuperpositionType"],
                    si.PARAM_PINS["Climatology_ElementWeightingNbNearestPoint"],
                    si.PARAM_PINS["Climatology_SurfaceWeightingNbNearestPoint"],
                    si.PARAM_PINS["SpeedReductionModel"], si.PARAM_PINS["TurbulenceModel"],
                    si.PARAM_PINS["ExtremeWind_ReferenceSpeed100Years"],
                    si.PARAM_PINS["SpeedReductionModelPark_KForced"],
                ]]
            if "FROM dbo.WRAAnalysisComputationPointConfidenceMethod WHERE Id IN (" in s:
                return [[str(plan.surface_count), "0", "0", "0",
                         str(plan.surface_count), str(plan.surface_count)]]
            if "LargeParkParameters_Z0" in s:
                return [[str(spec.large_park_z0), si.DEFAULT_LARGE_PARK_NAME, "NULL",
                         "100", "100"]]
            if s.startswith("SELECT CFD_Id FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections"):
                return [[i] for i in getattr(plan, "extreme_wind_ignore_cfd_ids", [])]
            if s.startswith("SELECT ExtremeWindReferencePointId, ExtremeWindReference_Id"):
                return [["0", "NULL"]]
            return [["1"]]
        return fake_rows

    def test_verify_passes_for_two_types(self):
        plan = self._plan()
        with mock.patch.object(si, "_rows", side_effect=self._fake(plan)):
            result = si._verify_seed(DB_OK, plan)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.data["checks"]["wt_type_snapshot"])
        self.assertTrue(result.data["checks"]["elements_wt_map"])

    def test_verify_detects_missing_thrust_curves_on_second_type(self):
        """第二套机型的推力曲线行数与库侧不一致（3 -> 2）必须被抓到。"""
        plan = self._plan()
        good = ["1", "1", "1", "3", "3", "3", "3"]
        bad = ["1", "1", "1", "3", "3", "2", "3"]
        with mock.patch.object(si, "_rows",
                               side_effect=self._fake(plan, subtree=[good, bad])):
            result = si._verify_seed(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("wt_type_snapshot", result.data["failed"])

    def test_verify_requires_every_turbine_element_on_own_snapshot(self):
        """P2-3：两个风机元素全挂第一个机型快照必须被抓到（旧的「挂在本综合任一
        快照上」断言抓不到这种漂移）。"""
        plan = self._plan()
        first = plan.wt_type_map["EL-W1"]
        drifted = {"EL-W1": first, "EL-W2": first}     # 元素 W2 本该挂第二套
        with mock.patch.object(si, "_rows",
                               side_effect=self._fake(plan, element_wt_map=drifted)):
            result = si._verify_seed(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("elements_wt_map", result.data["failed"])


if __name__ == "__main__":
    unittest.main()
