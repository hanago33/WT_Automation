# encoding: utf-8
"""seed 多测风塔气象（P1-3 seed 侧）测试。

按用户口径实现/验证：
  · 一塔一气象：--element-climatology 逐塔指定；参考塔可省略（沿用 --reference-climatology）。
  · 高度与元素一致：--element-height 逐塔指定；该气象恰 1 个高度才可省，多高度 fail-closed。
  · UseTurbulence：该气象该高度导入 TI/TISD 即 1、否则 0；--element-use-turbulence 显式覆盖；
    --use-turbulence 只作用于参考行且优先级最高。
  · temporal：参与塔由 --temporal-element 显式指定（多塔必填、单塔缺省=参考塔）。
  · 每塔 1 行 WRAAnalysisClimatologyConfiguration + 1 行链接；ReferenceClimatology_Id
    指向参考塔那行的新 Id；回滚按 Id 列表全删。
  · 写后校验逐塔成对比 Climatology_Id/Element_Id/ComputationId/SelectedHeight/UseTurbulence，
    并校验 temporal 条数 = 选中塔数。
  · 配置多塔却没有 --element-climatology -> fail-closed，不回落单塔。

不触库：FakeSeedDb 之上按气象/塔 Id 分派，全部走假读通道。
"""
from __future__ import annotations

import unittest
from unittest import mock

import mup_synthesis_import as si
import mup_weather_import as mw

from tests.test_synthesis_import import _split_top
from tests.test_synthesis_import_seed import (
    DB_OK, FakeSeedDb, TURBINE_KEYS, MAST_KEY, WT_ID,
    insert_of, seed_spec,
)

CLIM_M1 = "cccccccc-0000-0000-0000-0000000000a1"
CLIM_M2 = "cccccccc-0000-0000-0000-0000000000a2"
MAST2_KEY = "210"

ELEMENTS = [
    ["EL-M1", "M1", "MTDElementMast"],
    ["EL-M2", "M2", "MTDElementMast"],
    ["EL-MAP", "Mapping(1)", "MTDElementMapping"],
    ["EL-W1", "W1", "MTDElementWindTurbine"],
]


def _key_rows():
    rows = [["EL-W1", k] for k in TURBINE_KEYS]
    rows += [["EL-M1", MAST_KEY], ["EL-M2", MAST2_KEY], ["EL-MAP", "NULL"]]
    return rows


class TwoMastSeedDb(FakeSeedDb):
    """两座测风塔的假种子库：气象按名字分派、高度按气象 Id 分派、TI 按气象 Id 分派。"""

    CLIMS = {"testMESO": (CLIM_M1, "testMESO"), "M2_2020": (CLIM_M2, "M2_2020")}

    def __init__(self, heights=None, ti=None, overrides=None):
        super().__init__(overrides)
        # 用户口径：气象高度应与元素高度一致（测试数据自造，保持一致）
        self.heights = ({"M1": ["80.0"], "M2": ["125.0"]}
                        if heights is None else heights)
        self.ti = {"M1": True, "M2": False} if ti is None else ti
        self._clim_ids = {CLIM_M1: "M1", CLIM_M2: "M2"}

    def __call__(self, db, sql, timeout=600):
        s = " ".join(sql.split())
        self.calls.append(s)
        for needle, rows in self.overrides.items():
            if needle in s:
                return rows
        if "FROM dbo.Configuration_Element ce JOIN dbo.Elements" in s:
            return [list(r) for r in ELEMENTS]
        if "FROM dbo.Configuration_Element WHERE ConfigurationId=" in s:
            return [[str(len(ELEMENTS))]]
        if "CONVERT(varchar(20), c.ComputationId)" in s:
            return _key_rows()
        if "FROM dbo.Climatologies WHERE Name=" in s:
            for selector, rows in self.CLIMS.items():
                if selector in s:
                    return [[rows[0], rows[1]]]
            return []
        if "SELECT Meter FROM dbo.ClimatologyHeights" in s:
            for clim_id, tower in self._clim_ids.items():
                if clim_id in s:
                    return [[h] for h in self.heights[tower]]
            return []
        if "FROM dbo.ClimatologyHeights h" in s:
            for clim_id, tower in self._clim_ids.items():
                if clim_id in s:
                    return [["1" if self.ti[tower] else "0"]]
            return [["0"]]
        return super().__call__(db, sql, timeout=timeout)


def two_mast_spec(**kw):
    """两塔 seed：M2 显式映射气象，M1（参考塔）省略映射沿用 --reference-climatology。"""
    base = dict(site="DEMO", case="WT", name="综合7", seed=True,
                reference_climatology="testMESO",
                element_climatology=["M2=M2_2020"])
    base.update(kw)
    return si.SynthesisSpec(**base)


def build_two_mast(spec=None, db=None):
    fake = db if db is not None else TwoMastSeedDb()
    with fake:
        result = si.build_plan(spec or two_mast_spec(), DB_OK)
    return result, fake


def _unlit(literal: str) -> str:
    text = literal.strip()
    assert text.startswith("N'") and text.endswith("'"), text
    return text[2:-1].replace("''", "'")


def _cc_by_element(sql):
    return {_unlit(r["Element_Id"]): r
            for r in insert_of(sql, "WRAAnalysisClimatologyConfiguration")}


class TestSeedMultiMastPlan(unittest.TestCase):
    def test_two_masts_write_two_rows_and_two_links(self):
        result, _ = build_two_mast()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        cfg = insert_of(plan.sql, "WRAAnalysisClimatologyConfiguration")
        links = insert_of(plan.sql, "WRAAnalysis_ClimatologyConfiguration")
        self.assertEqual(len(cfg), 2)
        self.assertEqual(len(links), 2)
        ids = [_unlit(r["Id"]) for r in cfg]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(sorted(ids),
                         sorted(_unlit(r["WRAAnalysisClimatologyConfiguration_Id"])
                                for r in links))
        # 每塔各一行，Id 不共享
        self.assertEqual(set(_cc_by_element(plan.sql)), {"EL-M1", "EL-M2"})

    def test_per_tower_climatology_height_and_computation_point(self):
        result, _ = build_two_mast()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        cc = _cc_by_element(plan.sql)
        self.assertEqual(_unlit(cc["EL-M1"]["Climatology_Id"]), CLIM_M1)
        self.assertEqual(float(cc["EL-M1"]["SelectedHeight"]), 80.0)
        self.assertEqual(cc["EL-M1"]["ComputationId"], MAST_KEY)
        self.assertEqual(_unlit(cc["EL-M2"]["Climatology_Id"]), CLIM_M2)
        self.assertEqual(float(cc["EL-M2"]["SelectedHeight"]), 125.0)
        self.assertEqual(cc["EL-M2"]["ComputationId"], MAST2_KEY)
        # 两塔 = GUI「组合」态：每行 AlphaSigmaCoefficient=1.0（GUI 组合模式对没有
        # 自身 AlphaSigma 的气象项按 1.0 填；非空行数 ≥2 才能反推出「组合」）
        for row in cc.values():
            self.assertEqual(float(row["AlphaSigmaCoefficient"]), 1.0)

    def test_reference_row_is_the_omitted_tower(self):
        result, _ = build_two_mast()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        cc = _cc_by_element(plan.sql)
        wra = insert_of(plan.sql, "WRAAnalysis")[0]
        self.assertEqual(_unlit(wra["ReferenceClimatology_Id"]), _unlit(cc["EL-M1"]["Id"]))
        self.assertEqual(plan.climatology_rows[0]["element_id"], "EL-M1")
        self.assertEqual(plan.reference_element_label, "M1")
        self.assertEqual(plan.climatology_rows[0]["climatology_name"], "testMESO")

    def test_explicit_reference_element_can_be_the_mapped_tower(self):
        spec = two_mast_spec(element_climatology=["M1=testMESO", "M2=M2_2020"],
                             reference_element="M2")
        result, _ = build_two_mast(spec)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        cc = _cc_by_element(plan.sql)
        wra = insert_of(plan.sql, "WRAAnalysis")[0]
        self.assertEqual(_unlit(wra["ReferenceClimatology_Id"]), _unlit(cc["EL-M2"]["Id"]))
        self.assertEqual(plan.reference_element_label, "M2")

    def test_multi_mast_without_element_climatology_fails_closed(self):
        """多塔但缺新参数 -> fail-closed，不回落单塔。"""
        spec = seed_spec(name="综合7")     # 不带 --element-climatology
        result, _ = build_two_mast(spec)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("2 座测风塔", result.message)
        self.assertIn("--element-climatology", result.message)
        self.assertIn("M1", result.message)
        self.assertIn("M2", result.message)

    def test_all_masts_mapped_without_reference_element_fails_closed(self):
        spec = two_mast_spec(element_climatology=["M1=testMESO", "M2=M2_2020"])
        result, _ = build_two_mast(spec)
        self.assertFalse(result.ok)
        self.assertIn("--reference-element", result.message)

    def test_missing_climatology_for_secondary_tower_fails_closed(self):
        """参考塔以外的塔缺映射时不得拿参考气象兜底（一塔一气象，不猜）。"""
        spec = two_mast_spec(element_climatology=["M1=testMESO"],
                             reference_element="M1")
        result, _ = build_two_mast(spec)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("--element-climatology 未覆盖 1 座测风塔", result.message)
        self.assertIn("M2", result.message)

    def test_unknown_tower_selector_fails_closed(self):
        spec = two_mast_spec(element_climatology=["M9=M2_2020"])
        result, _ = build_two_mast(spec)
        self.assertFalse(result.ok)
        self.assertIn("M9", result.message)
        self.assertIn("不是本配置里的测风塔", result.message)

    def test_use_turbulence_auto_detected_from_ti_tisd(self):
        """M1 的气象有 TI 行 -> 1；M2 没有 -> 0（用户口径：导入了才用）。"""
        result, fake = build_two_mast()
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "1")
        self.assertEqual(cc["EL-M2"]["UseTurbulence"], "0")
        self.assertTrue(any("FROM dbo.ClimatologyHeights h" in c for c in fake.calls))

    def test_element_use_turbulence_overrides_auto_detection(self):
        """显式覆盖自动判定：M1=false（有 TI 也不用）、M2=true（有 TI 才放行）。"""
        spec = two_mast_spec(element_use_turbulence=["M1=false", "M2=true"])
        db = TwoMastSeedDb(ti={"M1": True, "M2": True})
        result, _ = build_two_mast(spec, db=db)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "0")
        self.assertEqual(cc["EL-M2"]["UseTurbulence"], "1")

    def test_explicit_true_without_ti_degrades_to_zero_with_warning(self):
        """M2 无 TI/TISD，显式 true -> 降级 0 + 提示（2026-12-01 口径：不阻断）。"""
        spec = two_mast_spec(element_use_turbulence=["M2=true"])
        result, _ = build_two_mast(spec)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M2"]["UseTurbulence"], "0")
        msg = " ".join(w["message"] for w in result.data["warnings"])
        self.assertIn("已自动按 UseTurbulence=0 写入", msg)
        self.assertIn("M2_2020", msg)
        self.assertIn("125.0", msg)
        self.assertIn("TI/TISD", msg)
        self.assertIn("mup_weather_import.py", msg)
        self.assertIn("--element-use-turbulence M2=false", msg)
        self.assertNotIn("fail-closed", msg)

    def test_explicit_true_with_ti_writes_one(self):
        """M1 有 TI/TISD，显式 true -> 1（硬门放行）。"""
        spec = two_mast_spec(element_use_turbulence=["M1=true"])
        result, _ = build_two_mast(spec)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "1")

    def test_explicit_false_with_ti_stays_zero(self):
        """M1 有 TI/TISD，显式 false -> 0（显式 false 永远允许）。"""
        spec = two_mast_spec(element_use_turbulence=["M1=false"])
        result, _ = build_two_mast(spec)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "0")

    def test_use_turbulence_flag_true_without_ti_degrades_to_zero(self):
        """--use-turbulence 1（参考行显式 true）无 TI -> 降级 0 + 提示。"""
        db = TwoMastSeedDb(ti={"M1": False, "M2": False})
        spec = two_mast_spec(use_turbulence=True)
        result, _ = build_two_mast(spec, db=db)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "0")
        msg = " ".join(w["message"] for w in result.data["warnings"])
        self.assertIn("已自动按 UseTurbulence=0 写入", msg)
        self.assertIn("testMESO", msg)
        self.assertIn("80.0", msg)

    def test_use_turbulence_flag_true_with_ti_writes_one(self):
        db = TwoMastSeedDb(ti={"M1": True, "M2": False})
        spec = two_mast_spec(use_turbulence=True)
        result, _ = build_two_mast(spec, db=db)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "1")

    def test_explicit_true_tolerates_explicit_false_on_other_tower(self):
        """同一次调用：参考塔显式 true + 从属塔显式 false，各自独立判定。"""
        spec = two_mast_spec(element_use_turbulence=["M2=false"],
                             use_turbulence=True)
        result, _ = build_two_mast(spec)
        self.assertTrue(result.ok, result.message)

    def test_use_turbulence_flag_only_touches_reference_row(self):
        """--use-turbulence 对参考行优先级最高，但不改写从属塔的自动判定。"""
        spec = two_mast_spec(use_turbulence=False)
        result, _ = build_two_mast(spec)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "0")   # 参考行被显式关闭
        self.assertEqual(cc["EL-M2"]["UseTurbulence"], "0")   # 自动判定（无 TI）

    def test_reference_tower_map_true_without_ti_degrades_to_zero(self):
        """回归：--element-use-turbulence M1=true（参考塔、未传 --use-turbulence）
        无 TI/TISD 时降级 0 + 提示，不因 is_ref 漏判。"""
        db = TwoMastSeedDb(ti={"M1": False, "M2": False})
        spec = two_mast_spec(element_use_turbulence=["M1=true"])
        result, _ = build_two_mast(spec, db=db)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "0")
        msg = " ".join(w["message"] for w in result.data["warnings"])
        self.assertIn("已自动按 UseTurbulence=0 写入", msg)
        self.assertIn("M1", msg)
        self.assertIn("testMESO", msg)
        self.assertIn("--element-use-turbulence M1=false", msg)

    def test_reference_tower_map_true_with_ti_writes_one(self):
        """同条件 TI 存在 -> 参考行按 map 显式值写 1（硬门放行）。"""
        db = TwoMastSeedDb(ti={"M1": True, "M2": False})
        spec = two_mast_spec(element_use_turbulence=["M1=true"])
        result, _ = build_two_mast(spec, db=db)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "1")

    def test_reference_tower_map_false_skips_ti_query(self):
        """参考塔 map=false（未传 --use-turbulence）-> 0 且不查 TI 表（显式 false 不查表）。"""
        db = TwoMastSeedDb(ti={"M1": True, "M2": False})
        spec = two_mast_spec(element_use_turbulence=["M1=false"])
        result, fake = build_two_mast(spec, db=db)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "0")
        # 参考塔显式 false 短路：M1 的气象不触发 TI 查询（M2 无按塔值走自动判定仍查）
        m1_ti_calls = [c for c in fake.calls
                       if "FROM dbo.ClimatologyHeights h" in c
                       and CLIM_M1 in c]
        self.assertEqual(m1_ti_calls, [])

    def test_reference_map_true_beats_scalar_false_with_ti(self):
        """按塔 true 压过参考行标量 false（2026-12-02 内网回归）。

        生成工作簿第 2 行残留 scalar=False，参考塔按塔列写了 true；旧顺序让
        标量胜出，参考塔静默变 0。按塔值更具体，优先级：按塔 → 参考行兜底 → 自动。
        """
        db = TwoMastSeedDb(ti={"M1": True, "M2": True})
        spec = two_mast_spec(use_turbulence=False,
                             element_use_turbulence=["M1=true"])
        result, _ = build_two_mast(spec, db=db)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "1")

    def test_reference_map_false_beats_scalar_true_without_ti(self):
        """按塔 false 压过参考行标量 true：不偷开湍流，也不触发降级提示。"""
        db = TwoMastSeedDb(ti={"M1": True, "M2": False})
        spec = two_mast_spec(use_turbulence=True,
                             element_use_turbulence=["M1=false"])
        result, fake = build_two_mast(spec, db=db)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "0")
        msg = " ".join(w["message"] for w in result.data["warnings"])
        self.assertNotIn("已自动按 UseTurbulence=0", msg)
        # 显式 false 短路：参考塔气象不查 TI 表
        m1_ti_calls = [c for c in fake.calls
                       if "FROM dbo.ClimatologyHeights h" in c
                       and CLIM_M1 in c]
        self.assertEqual(m1_ti_calls, [])

    def test_reference_map_false_beats_scalar_true_with_ti(self):
        """同条件 TI 存在 -> 仍按塔 false 写 0。"""
        db = TwoMastSeedDb(ti={"M1": True, "M2": True})
        spec = two_mast_spec(use_turbulence=True,
                             element_use_turbulence=["M1=false"])
        result, _ = build_two_mast(spec, db=db)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(cc["EL-M1"]["UseTurbulence"], "0")

    def test_multi_height_without_element_height_fails_closed(self):
        db = TwoMastSeedDb(heights={"M1": ["80.0"], "M2": ["100.0", "125.0"]})
        result, _ = build_two_mast(db=db)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("--element-height", result.message)
        self.assertIn("100.0", result.message)
        self.assertIn("125.0", result.message)

    def test_element_height_selects_one_of_many(self):
        db = TwoMastSeedDb(heights={"M1": ["80.0"], "M2": ["100.0", "125.0"]})
        spec = two_mast_spec(element_height=["M2=125"])
        result, _ = build_two_mast(spec, db=db)
        self.assertTrue(result.ok, result.message)
        cc = _cc_by_element(result.data["plan_obj"].sql)
        self.assertEqual(float(cc["EL-M2"]["SelectedHeight"]), 125.0)

    def test_element_height_outside_climatology_heights_fails_closed(self):
        spec = two_mast_spec(element_height=["M2=137"])
        result, _ = build_two_mast(spec)
        self.assertFalse(result.ok)
        self.assertIn("137.0", result.message)
        self.assertIn("125.0", result.message)

    def test_temporal_requires_explicit_element_when_multi_mast(self):
        spec = two_mast_spec(compute_temporal=True)
        result, _ = build_two_mast(spec)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("--temporal-element", result.message)

    def test_temporal_element_excluding_reference_tower_fails_closed(self):
        """参考塔被排除 -> fail-closed（问答第03期问题3：第一座塔默认参与时序合成）。"""
        spec = two_mast_spec(compute_temporal=True, temporal_element=["M2"])
        result, _ = build_two_mast(spec)
        self.assertFalse(result.ok)
        self.assertIn("temporal 参与塔必须包含参考塔 M1", result.message)
        self.assertIn("M2", result.message)
        self.assertIn("问答第03期", result.message)
        self.assertIn("fail-closed", result.message)

    def test_temporal_element_writes_one_link_per_selected_tower(self):
        spec = two_mast_spec(compute_temporal=True, temporal_element=["M1", "M2"])
        result, _ = build_two_mast(spec)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        cc = _cc_by_element(plan.sql)
        rows = insert_of(plan.sql, "WRAAnalysis_TemporalClimatology")
        self.assertEqual(len(rows), 2)
        selected_ids = {_unlit(r["WRAAnalysisClimatologyConfiguration_Id"]) for r in rows}
        self.assertEqual(selected_ids,
                         {_unlit(cc["EL-M1"]["Id"]), _unlit(cc["EL-M2"]["Id"])})
        # P2-2：元素→temporal 映射也冻结在 plan 上（不用回解 SQL）
        self.assertEqual(sorted(plan.temporal_element_ids), ["EL-M1", "EL-M2"])

    def test_temporal_can_select_both_towers(self):
        spec = two_mast_spec(compute_temporal=True,
                             temporal_element=["M1", "M2"])
        result, _ = build_two_mast(spec)
        self.assertTrue(result.ok, result.message)
        rows = insert_of(result.data["plan_obj"].sql, "WRAAnalysis_TemporalClimatology")
        self.assertEqual(len(rows), 2)

    def test_temporal_element_unknown_fails_closed(self):
        spec = two_mast_spec(compute_temporal=True, temporal_element=["M9"])
        result, _ = build_two_mast(spec)
        self.assertFalse(result.ok)
        self.assertIn("M9", result.message)

    def test_extreme_wind_reference_may_point_to_any_built_tower(self):
        spec = two_mast_spec(extreme_wind_reference="M2")
        result, _ = build_two_mast(spec)
        self.assertTrue(result.ok, result.message)
        wra = insert_of(result.data["plan_obj"].sql, "WRAAnalysis")[0]
        self.assertEqual(wra["ExtremeWindReference_Id"], "N'EL-M2'")
        self.assertEqual(wra["ExtremeWindReferencePointId"], MAST2_KEY)

    def test_rollback_deletes_all_config_rows_and_links(self):
        spec = two_mast_spec(compute_temporal=True, temporal_element=["M1", "M2"])
        result, _ = build_two_mast(spec)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        cc = insert_of(plan.sql, "WRAAnalysisClimatologyConfiguration")
        for row in cc:
            self.assertIn(_unlit(row["Id"]), plan.rollback_sql)
        self.assertIn("DELETE FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id IN (",
                      plan.rollback_sql)
        self.assertIn("DELETE FROM dbo.WRAAnalysis_ClimatologyConfiguration", plan.rollback_sql)
        self.assertIn("DELETE FROM dbo.WRAAnalysis_TemporalClimatology", plan.rollback_sql)

    def test_plan_metadata_carries_element_to_climatology_map(self):
        """P2-2：下游从 plan 读「元素→气象/高度」，不解析 SQL。"""
        result, _ = build_two_mast()
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        by_el = {r["element_id"]: r for r in plan.climatology_rows}
        self.assertEqual(by_el["EL-M1"]["climatology_id"], CLIM_M1)
        self.assertEqual(by_el["EL-M1"]["height"], 80.0)
        self.assertEqual(by_el["EL-M2"]["climatology_id"], CLIM_M2)
        self.assertEqual(by_el["EL-M2"]["height"], 125.0)
        self.assertEqual(by_el["EL-M2"]["use_turbulence"], False)
        self.assertEqual(plan.climatology_rows[0]["element_label"], "M1")
        encoded = plan.to_dict()
        self.assertEqual(len(encoded["climatology_rows"]), 2)
        # 元素→机型映射也冻结在 plan.spec 上（单机型时两元素同机型）
        self.assertEqual(plan.spec.element_type_map, {})

    def test_single_mast_without_new_flags_keeps_legacy_shape(self):
        """没有按塔参数且配置只有 1 座塔 -> 完全走旧路径（1 行、不查 TI 表）。"""
        fake = FakeSeedDb()
        result, _ = build_two_mast(seed_spec(name="综合7"), db=fake)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(len(insert_of(plan.sql, "WRAAnalysisClimatologyConfiguration")), 1)
        self.assertEqual(len(insert_of(plan.sql, "WRAAnalysis_ClimatologyConfiguration")), 1)
        cc = insert_of(plan.sql, "WRAAnalysisClimatologyConfiguration")[0]
        self.assertEqual(cc["UseTurbulence"], "0")
        self.assertFalse(any("FROM dbo.ClimatologyHeights h" in c for c in fake.calls))


class TestSeedMultiMastVerify(unittest.TestCase):
    """写后校验：逐塔成对 + temporal 条数。"""

    PARAM_INT_COLS = {
        "Global_ParallelCore": "parallel_core",
        "Wake_MappingComputation": "wake_mapping_computation",
        "Wake_LargeParkComputation": "wake_large_park_computation",
        "Global_RewsRotorSegments": "rews_rotor_segments",
        "ExtremeWind_Type": "extreme_wind_type",
        "IEC_IECTurbulenceMethod": "iec_turbulence_method",
        "Weibull_MethodMapping": "weibull_method_mapping",
        "Weibull_MethodPoints": "weibull_method_points",
    }
    PARAM_FLOAT_COLS = {
        "Global_StrongWindThreshold": "strong_wind_threshold",
        "ExtremeWind_ReferenceSpeed": "extreme_wind_speed",
        "ExtremeWind_ReferenceSpeed100Years": "extreme_wind_speed_100_years",
        "IEC_DefaultAlphaSigma": "iec_alpha_sigma",
        "IEC_TurbulenceCoefficientUnderCurtailment": "iec_turbulence_curtailment_coeff",
        "Turbulence_MaxTurbulenceThresholdCoefficient": "turbulence_max_coeff",
        "Turbulence_MinTurbulenceThresholdCoefficient": "turbulence_min_coeff",
        "Turbulence_TurbulenceThresholdForPowerDensity": "turbulence_power_density_threshold",
        "MatrixDimensions_DirectionMaxValue": "matrix_dir_max",
        "MatrixDimensions_DirectionStep": "matrix_dir_step",
        "MatrixDimensions_SpeedMaxValue": "matrix_speed_max",
        "MatrixDimensions_SpeedMinValue": "matrix_speed_min",
        "MatrixDimensions_SpeedStep": "matrix_speed_step",
    }

    def _plan(self, **kw):
        result, _ = build_two_mast(two_mast_spec(**kw))
        self.assertTrue(result.ok, result.message)
        return result.data["plan_obj"]

    def _expected_param_literal(self, spec, col):
        if col in self.PARAM_INT_COLS:
            return si._num(int(getattr(spec, self.PARAM_INT_COLS[col])))
        if col in self.PARAM_FLOAT_COLS:
            return si._num(getattr(spec, self.PARAM_FLOAT_COLS[col]))
        return "NULL"

    def _fake(self, plan, clim_rows=None, temporal_rows=None, element_wt_map=None):
        spec = plan.spec
        alpha_lit = "1.0" if len(plan.climatology_rows) >= 2 else "NULL"
        default_clim = [
            [r["cc_id"], str(int(bool(r["use_turbulence"]))), si._num(r["height"]),
             r["climatology_id"], r["element_id"], str(r["computation_id"]), alpha_lit]
            for r in plan.climatology_rows]
        default_temporal = [[i] for i in plan.temporal_config_ids]

        def fake_rows(_db, sql, timeout=600):
            s = " ".join(sql.split())
            if "(SELECT COUNT(*) FROM dbo.ComputationObject WHERE Id=" in s:
                return [["1", "1", "1",
                         str(len(plan.climatology_rows)), str(len(plan.climatology_rows)),
                         str(plan.element_count), str(plan.cpm_insert_count),
                         str(plan.cfd_count), "1",
                         str(len(plan.temporal_config_ids)), "1"]]
            if s.startswith("SELECT WRAAnalysisClimatologyConfiguration_Id FROM dbo.WRAAnalysis_TemporalClimatology"):
                return default_temporal if temporal_rows is None else temporal_rows
            if s.startswith("SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id="):
                return [["1"]]
            if s.startswith("SELECT CFD_Id FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections"):
                return [[i] for i in getattr(plan, "extreme_wind_ignore_cfd_ids", [])]
            if "SELECT COUNT(*) FROM dbo.WRAAnalysis_CFDs r" in s:
                return [[str(plan.cfd_count)]]
            if "SELECT COUNT(*) FROM dbo.WRAAnalysisElements e WHERE" in s:
                return [[str(plan.element_count)]]
            if "EXCEPT" in s:
                return [["0", "0"]]
            if s.startswith("SELECT Id, UseTurbulence, SelectedHeight, Climatology_Id"):
                return default_clim if clim_rows is None else clim_rows
            if s.startswith("SELECT Climatology_ReferenceAirDensity"):
                return [[si._num(spec.density), si._num(spec.altitude), si._num(spec.sector_step),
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
                         si.PARAM_PINS["SpeedReductionModelPark_KForced"]]]
            if s.startswith("SELECT Global_ParallelCore,"):
                cols = _split_top(s[s.index("SELECT ") + 7:
                                    s.index(" FROM dbo.WRAAnalysisParameters")])
                return [[self._expected_param_literal(spec, c.strip()) for c in cols]]
            if s.startswith("SELECT (SELECT COUNT(*) FROM dbo.WRAWTType WHERE Id="):
                # W29-A4：记录过曲线过滤版本的快照走 9 列口径（末尾两列 = 快照里
                # 混入其他版本曲线的行数，必须 0）；旧 7 列口径读前 7 项。
                return [["1", "1", "1", "3", "3", "3", "3", "0", "0"]]
            if ("SELECT e.Element_Id, e.WindTurbineType_Id FROM dbo.WRAAnalysisElements e"
                    in s):
                mapping = (element_wt_map if element_wt_map is not None
                           else dict(plan.wt_type_map))
                return [[eid, sid] for eid, sid in mapping.items()]
            if "CONVERT(nvarchar(64), e.WindTurbineType_Id)" in s:
                return [[eid, sid] for eid, sid in plan.mapping_type_map.items()]
            if "FROM dbo.WRAAnalysisComputationPointConfidenceMethod WHERE Id IN (" in s:
                return [[str(plan.surface_count), "0", "0", "0",
                         str(plan.surface_count), str(plan.surface_count)]]
            if "LargeParkParameters_Z0" in s:
                return [[str(spec.large_park_z0), si.DEFAULT_LARGE_PARK_NAME, "NULL",
                         "100", "100"]]
            if s.startswith("SELECT ExtremeWindReferencePointId, ExtremeWindReference_Id"):
                return [["0", "NULL"]]
            if " AND a.Id<>" in s:
                return [["0"]]
            raise AssertionError("未预期的校验查询: " + s[:200])
        return fake_rows

    def test_verify_passes_for_two_masts(self):
        # temporal 选择必须含参考塔（问答第03期），验证用例改选两塔
        plan = self._plan(compute_temporal=True, temporal_element=["M1", "M2"])
        with mock.patch.object(si, "_rows", side_effect=self._fake(plan)):
            result = si._verify_seed(DB_OK, plan)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.data["checks"]["climato_config"])
        self.assertTrue(result.data["checks"]["temporal_links"])

    def test_verify_detects_wrong_height_on_secondary_tower(self):
        plan = self._plan()
        drift = [[r["cc_id"], str(int(bool(r["use_turbulence"]))), si._num(r["height"]),
                  r["climatology_id"], r["element_id"], str(r["computation_id"]), "1.0"]
                 for r in plan.climatology_rows]
        drift[1][2] = "100.0"      # M2 计划 125，回读 100
        with mock.patch.object(si, "_rows",
                               side_effect=self._fake(plan, clim_rows=drift)):
            result = si._verify_seed(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("climato_config", result.data["failed"])

    def test_verify_detects_wrong_use_turbulence(self):
        plan = self._plan()
        drift = [[r["cc_id"], str(int(bool(r["use_turbulence"]))), si._num(r["height"]),
                  r["climatology_id"], r["element_id"], str(r["computation_id"]), "1.0"]
                 for r in plan.climatology_rows]
        drift[1][1] = "1"          # M2 计划 0（无 TI），回读 1
        with mock.patch.object(si, "_rows",
                               side_effect=self._fake(plan, clim_rows=drift)):
            result = si._verify_seed(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("climato_config", result.data["failed"])

    def test_verify_detects_null_alpha_sigma_on_two_masts(self):
        # 两塔必须写 1.0（组合态）：回读 NULL 会被 GUI 误判为「默认」
        plan = self._plan()
        drift = [[r["cc_id"], str(int(bool(r["use_turbulence"]))), si._num(r["height"]),
                  r["climatology_id"], r["element_id"], str(r["computation_id"]), "1.0"]
                 for r in plan.climatology_rows]
        drift[0][6] = "NULL"
        with mock.patch.object(si, "_rows",
                               side_effect=self._fake(plan, clim_rows=drift)):
            result = si._verify_seed(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("climato_config", result.data["failed"])

    def test_verify_detects_missing_temporal_link(self):
        plan = self._plan(compute_temporal=True, temporal_element=["M1", "M2"])
        with mock.patch.object(si, "_rows",
                               side_effect=self._fake(plan, temporal_rows=[["x"]])):
            result = si._verify_seed(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("temporal_links", result.data["failed"])

    def test_verify_detects_wrong_snapshot_for_turbine_element(self):
        """逐元素回读的机型快照必须等于计划冻结值（不是「本综合任一快照」）。

        「多个风机元素全挂第一个」的完整场景见
        tests/test_synthesis_seed_multitype.py::test_verify_requires_every_turbine_element_on_own_snapshot
        （那里有两个风机元素、两套快照）。
        """
        plan = self._plan()
        drifted = {eid: "ffffffff-0000-0000-0000-00000000dead"
                   for eid in plan.wt_type_map}
        with mock.patch.object(si, "_rows",
                               side_effect=self._fake(plan, element_wt_map=drifted)):
            result = si._verify_seed(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("elements_wt_map", result.data["failed"])


class TestSeedMultiMastCli(unittest.TestCase):
    def test_parser_accepts_repeatable_flags(self):
        p = si._build_parser()
        args = p.parse_args([
            "--site", "DEMO", "--db", DB_OK, "--seed",
            "--reference-climatology", "testMESO",
            "--element-climatology", "M1=testMESO",
            "--element-climatology", "M2=M2_2020",
            "--element-height", "M2=125",
            "--element-use-turbulence", "M2=true",
            "--compute-temporal",
            "--temporal-element", "M2",
        ])
        self.assertEqual(args.element_climatology, ["M1=testMESO", "M2=M2_2020"])
        self.assertEqual(args.element_height, ["M2=125"])
        self.assertEqual(args.element_use_turbulence, ["M2=true"])
        self.assertEqual(args.temporal_element, ["M2"])

    def test_parser_defaults_are_none(self):
        p = si._build_parser()
        args = p.parse_args(["--site", "DEMO", "--db", DB_OK, "--seed",
                             "--reference-climatology", "testMESO"])
        self.assertIsNone(args.element_climatology)
        self.assertIsNone(args.element_height)
        self.assertIsNone(args.element_use_turbulence)
        self.assertIsNone(args.temporal_element)

    def test_spec_parses_maps_and_rejects_duplicates(self):
        spec = si.SynthesisSpec(
            site="DEMO", seed=True, reference_climatology="testMESO",
            element_climatology=["M1=testMESO", "M2=M2_2020"],
            element_height=["M1=80", "M2=125"],
            element_use_turbulence=["M1=true", "M2=false"])
        self.assertEqual(spec.validate(), [])
        self.assertEqual(spec.climatology_map, {"M1": "testMESO", "M2": "M2_2020"})
        self.assertEqual(spec.height_map, {"M1": 80.0, "M2": 125.0})
        self.assertEqual(spec.use_turbulence_map, {"M1": True, "M2": False})

        dup = si.SynthesisSpec(
            site="DEMO", seed=True, reference_climatology="testMESO",
            element_climatology=["M1=a", "M1=b"])
        self.assertTrue(any("重复指定同一测风塔" in i.message for i in dup.validate()))

    def test_spec_rejects_bad_formats(self):
        spec = si.SynthesisSpec(
            site="DEMO", seed=True, reference_climatology="testMESO",
            element_height=["M1=abc"], element_use_turbulence=["M1=maybe"],
            element_climatology=["M1"])
        messages = [i.message for i in spec.validate()]
        self.assertTrue(any("--element-height 的值必须是数值米" in m for m in messages))
        self.assertTrue(any("--element-use-turbulence 只能是 true/false" in m for m in messages))
        self.assertTrue(any("--element-climatology 格式错误" in m for m in messages))

    def test_temporal_element_requires_compute_temporal(self):
        spec = si.SynthesisSpec(
            site="DEMO", seed=True, reference_climatology="testMESO",
            temporal_element=["M1"])
        self.assertTrue(any("--temporal-element 只在 --compute-temporal" in i.message
                            for i in spec.validate()))

    def test_new_flags_are_seed_only(self):
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1",
                                element_climatology=["M1=a"],
                                element_height=["M1=80"],
                                element_use_turbulence=["M1=true"])
        messages = [i.message for i in spec.validate()]
        for flag in ("--element-climatology", "--element-height",
                     "--element-use-turbulence"):
            self.assertTrue(any(flag in m and "只在 --seed 下有效" in m for m in messages),
                            flag)


if __name__ == "__main__":
    unittest.main()
