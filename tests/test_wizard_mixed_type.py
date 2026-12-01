# encoding: utf-8
"""P1-4 逐元素机型/版本混排：纯判定层（wt_wizard_defaults）单元测试。

验收口径（docs/04-调研与对标/UI交互与流畅度优化提案_20261130.md P1-4）：
- 显式映射 + 全局机型补齐 = 全覆盖；未覆盖/冲突能逐元素定位；
- 版本只按「已知的项目 .wtg / 目标库扫描结果」硬校验，未扫描停在「未校验」；
- 启动门禁只拦离线可判定问题（旧项目遗留键、未覆盖、版本不属于机型）。
"""
import unittest

import wt_wizard_defaults as wwd


class TestMixedMapping(unittest.TestCase):
    def test_dict_form_skips_empty(self):
        self.assertEqual(
            wwd.mixed_mapping({"JWD1": "T1", "JWD2": " ", "": "T9"}),
            {"JWD1": "T1"})

    def test_text_form_keeps_equals_in_value(self):
        self.assertEqual(
            wwd.mixed_mapping("JWD1=T1;JWD2=V=2"),
            {"JWD1": "T1", "JWD2": "V=2"})

    def test_text_form_skips_malformed_and_last_wins(self):
        self.assertEqual(wwd.mixed_mapping("JWD1=;=T;bad;A=T;A=V"),
                         {"A": "V"})

    def test_none_and_other_types_are_empty(self):
        self.assertEqual(wwd.mixed_mapping(None), {})
        self.assertEqual(wwd.mixed_mapping(3), {})
        self.assertEqual(wwd.mixed_mapping({}), {})


class TestMixedTypeParams(unittest.TestCase):
    def test_default_is_global(self):
        mode, types, versions = wwd.mixed_type_params({})
        self.assertEqual(mode, wwd.MIXED_TYPE_MODE_GLOBAL)
        self.assertEqual(types, {})
        self.assertEqual(versions, {})

    def test_mapping_without_mode_is_mixed(self):
        mode, types, _versions = wwd.mixed_type_params(
            {"elementTypes": {"JWD1": "T1"}})
        self.assertEqual(mode, wwd.MIXED_TYPE_MODE_MIXED)
        self.assertEqual(types, {"JWD1": "T1"})

    def test_explicit_mixed_without_mapping(self):
        self.assertEqual(
            wwd.mixed_type_params({"elementTypeMode": "mixed"})[0],
            wwd.MIXED_TYPE_MODE_MIXED)

    def test_global_mode_with_mapping_stays_mixed(self):
        # 手改 JSON 里 mode 与映射并存：映射不是空操作，不能按统一机型丢掉。
        self.assertEqual(
            wwd.mixed_type_params({"elementTypeMode": "global",
                                   "elementVersions": {"A": "v"}})[0],
            wwd.MIXED_TYPE_MODE_MIXED)

    def test_drawing_mapping_alone_is_mixed(self):
        # 「应用于绘图的风机类型」单独存在也是混排设置，不能当统一机型丢掉。
        self.assertEqual(
            wwd.mixed_type_params(
                {"elementTypeMode": "global",
                 "mappingTypes": {"Mapping(1)": "T2"}})[0],
            wwd.MIXED_TYPE_MODE_MIXED)
        self.assertEqual(
            wwd.mapping_type_params(
                {"mappingTypes": {"Mapping(1)": "T2"},
                 "mappingVersions": {"Mapping(1)": "v2a"}}),
            ({"Mapping(1)": "T2"}, {"Mapping(1)": "v2a"}))


class TestProjectTypeVersions(unittest.TestCase):
    def test_curves_merge_versions(self):
        summary = {"turbine_curves": [
            {"wtg": "a.wtg", "model": "T1", "version": "v1"},
            {"wtg": "b.wtg", "model": "T1", "version": "v2"},
            {"wtg": "c.wtg", "model": "T2", "version": ""},
        ]}
        self.assertEqual(wwd.project_type_versions(summary),
                         {"T1": {"v1", "v2"}})

    def test_single_wtg_fallback(self):
        summary = {"turbine_curve": "x.wtg", "turbine_type": "T",
                   "cp_version": "v"}
        self.assertEqual(wwd.project_type_versions(summary), {"T": {"v"}})

    def test_curves_without_wtg_fall_back(self):
        summary = {"turbine_curves": [{"wtg": "", "model": "TX",
                                       "version": "v9"}],
                   "turbine_curve": "x.wtg", "turbine_type": "T",
                   "cp_version": "v"}
        self.assertEqual(wwd.project_type_versions(summary), {"T": {"v"}})

    def test_missing_fields_stay_unknown(self):
        self.assertEqual(wwd.project_type_versions({}), {})
        self.assertEqual(
            wwd.project_type_versions(
                {"turbine_curve": "x.wtg", "turbine_type": "T"}),
            {})


ELEMENTS = ["JWD1", "JWD2", "JWD3"]


def _mixed_params(**overrides):
    params = {
        wwd.MIXED_TYPE_MODE_KEY: wwd.MIXED_TYPE_MODE_MIXED,
        wwd.MIXED_TYPE_PARAM_TYPES: {"JWD1": "T1", "JWD2": "T2"},
        wwd.MIXED_TYPE_PARAM_VERSIONS: {"JWD2": "v2b"},
        "turbineType": "T1",
        "synthesisWtTypeVersion": "v1",
    }
    params.update(overrides)
    return params


PROJECT = {"T1": {"v1", "v2"}, "T2": {"v2a", "v2b"}}


class TestMixedTypePlan(unittest.TestCase):
    def test_global_mode_has_no_problems(self):
        plan = wwd.mixed_type_plan(ELEMENTS, {"turbineType": "T1"})
        self.assertEqual(plan["mode"], wwd.MIXED_TYPE_MODE_GLOBAL)
        self.assertEqual(plan["problems"], 0)
        self.assertEqual(plan["covered"], 3)
        self.assertEqual({row["source"] for row in plan["rows"]}, {"统一机型"})
        self.assertEqual({row["status"] for row in plan["rows"]},
                         {wwd.MIXED_STATUS_READY})

    def test_mixed_plan_covers_every_element(self):
        plan = wwd.mixed_type_plan(
            ELEMENTS, _mixed_params(), project_index=PROJECT)
        rows = {row["element"]: row for row in plan["rows"]}
        self.assertEqual(rows["JWD1"]["type"], "T1")
        self.assertEqual(rows["JWD1"]["version"], "v1")
        self.assertEqual(rows["JWD1"]["source"], "显式机型")
        self.assertEqual(rows["JWD1"]["status"], wwd.MIXED_STATUS_READY)
        self.assertEqual(rows["JWD2"]["source"], "显式机型+版本")
        self.assertEqual(rows["JWD2"]["version"], "v2b")
        self.assertEqual(rows["JWD3"]["source"], "继承全局")
        self.assertEqual(rows["JWD3"]["type"], "T1")
        self.assertEqual(plan["covered"], 3)
        self.assertEqual(plan["total"], 3)
        self.assertEqual(plan["type_count"], 2)
        self.assertEqual(plan["snapshot_count"], 2)  # (T1,v1) + (T2,v2b)
        self.assertEqual(plan["problems"], 0)
        self.assertEqual(plan["stale"], [])

    def test_uncovered_element_blocks_without_global_type(self):
        params = _mixed_params(turbineType="",
                               elementTypes={"JWD1": "T1"})
        plan = wwd.mixed_type_plan(ELEMENTS, params, project_index=PROJECT)
        rows = {row["element"]: row for row in plan["rows"]}
        self.assertTrue(rows["JWD2"]["uncovered"])
        self.assertEqual(rows["JWD2"]["status"], wwd.MIXED_STATUS_NO_TYPE)
        self.assertTrue(rows["JWD3"]["uncovered"])
        self.assertEqual(plan["uncovered"], 2)
        self.assertEqual(plan["covered"], 1)

    def test_version_not_in_project_type_is_conflict(self):
        params = _mixed_params(
            elementTypes={"JWD1": "T1", "JWD2": "T1", "JWD3": "T1"},
            elementVersions={"JWD1": "v9"})
        plan = wwd.mixed_type_plan(ELEMENTS, params, project_index=PROJECT)
        rows = {row["element"]: row for row in plan["rows"]}
        self.assertTrue(rows["JWD1"]["problem"])
        self.assertEqual(rows["JWD1"]["status"],
                         wwd.MIXED_STATUS_VERSION_NOT_IN_PROJECT)
        self.assertEqual(plan["problems"], 1)

    def test_inherited_global_version_can_conflict_for_other_type(self):
        # 全局版本 v1 属于 T1；JWD2 显式 T2 又没给版本 → 继承 v1 不属于 T2。
        params = _mixed_params(elementTypes={"JWD2": "T2"},
                              elementVersions={})
        plan = wwd.mixed_type_plan(ELEMENTS, params, project_index=PROJECT)
        rows = {row["element"]: row for row in plan["rows"]}
        self.assertEqual(rows["JWD2"]["status"],
                         wwd.MIXED_STATUS_GLOBAL_VERSION_NOT_IN_PROJECT)
        self.assertEqual(plan["problems"], 1)

    def test_library_version_not_in_type(self):
        params = _mixed_params(elementVersions={"JWD1": "v9"})
        library = {"T1": {"versions": {"v1", "v2"}, "usable": {"v1", "v2"}}}
        plan = wwd.mixed_type_plan(
            ELEMENTS, params, library_mode=True, library_index=library)
        rows = {row["element"]: row for row in plan["rows"]}
        self.assertTrue(rows["JWD1"]["problem"])
        self.assertEqual(rows["JWD1"]["status"],
                         wwd.MIXED_STATUS_VERSION_NOT_IN_TYPE)

    def test_pinned_global_version_conflict_is_distinguishable(self):
        # JWD3 没有显式版本 → 用全局 v1；若全局 v1 不在 T1 的版本里，报全局口径。
        params = _mixed_params(synthesisWtTypeVersion="v9")
        plan = wwd.mixed_type_plan(ELEMENTS, params, project_index=PROJECT)
        rows = {row["element"]: row for row in plan["rows"]}
        self.assertEqual(rows["JWD3"]["status"],
                         wwd.MIXED_STATUS_GLOBAL_VERSION_NOT_IN_PROJECT)
        self.assertEqual(rows["JWD2"]["status"], wwd.MIXED_STATUS_READY)

    def test_stale_keys_count_as_problems(self):
        params = _mixed_params(elementTypes={"OLD1": "T1",
                                             "JWD1": "T1"},
                               elementVersions={})
        plan = wwd.mixed_type_plan(ELEMENTS, params, project_index=PROJECT)
        self.assertEqual(plan["stale"], ["OLD1"])
        self.assertEqual(plan["problems"], 1)

    def test_unscanned_library_is_unverified_not_conflict(self):
        plan = wwd.mixed_type_plan(
            ELEMENTS, _mixed_params(), project_index={}, library_mode=True,
            library_index=None)
        rows = {row["element"]: row for row in plan["rows"]}
        self.assertEqual(rows["JWD1"]["status"],
                         wwd.MIXED_STATUS_VERSION_UNVERIFIED)
        self.assertFalse(rows["JWD1"]["problem"])
        self.assertEqual(plan["problems"], 0)

    def test_scanned_library_checks_membership_and_curves(self):
        Library = {"T1": {"versions": {"v1", "v2"}, "usable": {"v1"}},
                   "T2": {"versions": {"v2b"}, "usable": set()}}
        plan = wwd.mixed_type_plan(
            ELEMENTS, _mixed_params(), library_mode=True,
            library_index=Library)
        rows = {row["element"]: row for row in plan["rows"]}
        self.assertEqual(rows["JWD1"]["status"], wwd.MIXED_STATUS_READY)
        self.assertEqual(rows["JWD2"]["status"],
                         wwd.MIXED_STATUS_VERSION_UNUSABLE)
        self.assertTrue(rows["JWD2"]["problem"])

    def test_scanned_library_rejects_missing_type(self):
        Library = {"T2": {"versions": {"v2b"}, "usable": {"v2b"}}}
        plan = wwd.mixed_type_plan(
            ["JWD1"], _mixed_params(turbineType="",
                                    elementTypes={"JWD1": "T9"},
                                    elementVersions={"JWD1": "v1"}),
            library_mode=True, library_index=Library)
        self.assertEqual(plan["rows"][0]["status"],
                         wwd.MIXED_STATUS_TYPE_NOT_IN_LIBRARY)
        self.assertTrue(plan["rows"][0]["problem"])


SUMMARY = {"turbines": [{"name": "JWD1"}, {"name": "JWD2"}, {"name": "JWD3"}],
           # 门禁用项目 .wtg 索引做版本硬校验；这里给单 .wtg 回退口径。
           "turbine_curve": "x.wtg", "turbine_type": "T1", "cp_version": "v1"}


class TestDrawingElementPlan(unittest.TestCase):
    """绘图元素 = MUP 自定义风场「应用于绘图的风机类型」，与风机元素分开判定。"""

    DRAWING = ["Mapping(1)"]

    def test_auto_when_every_element_shares_one_type(self):
        params = _mixed_params(
            elementTypes={"JWD1": "T1", "JWD2": "T1", "JWD3": "T1"},
            elementVersions={"JWD2": "v1"})
        plan = wwd.mixed_type_plan(
            ELEMENTS, params, project_index=PROJECT,
            drawing_elements=self.DRAWING)
        rows = {row["element"]: row for row in plan["rows"]}
        drawing = rows["Mapping(1)"]
        self.assertEqual(drawing["kind"], wwd.MIXED_KIND_DRAWING)
        self.assertEqual(drawing["type"], "T1")
        self.assertEqual(drawing["version"], "v1")
        self.assertEqual(drawing["source"], "自动：唯一机型")
        self.assertEqual(drawing["status"], wwd.MIXED_STATUS_DRAWING_AUTO)
        self.assertFalse(drawing["problem"])
        self.assertEqual(plan["total"], 4)
        self.assertEqual(plan["covered"], 4)
        self.assertEqual(plan["problems"], 0)

    def test_single_type_wins_over_drawing_default(self):
        """单机型项目：绘图默认机型与风机机型不同时必须被忽略（2026-12-01）。"""
        params = _mixed_params(
            elementTypes={"JWD1": "T1", "JWD2": "T1", "JWD3": "T1"})
        plan = wwd.mixed_type_plan(
            ELEMENTS, params, project_index=PROJECT,
            drawing_elements=self.DRAWING, drawing_default_type="T2")
        rows = {row["element"]: row for row in plan["rows"]}
        drawing = rows["Mapping(1)"]
        self.assertEqual(drawing["type"], "T1")
        self.assertIn("忽略绘图默认机型 T2", drawing["source"])
        self.assertEqual(drawing["status"], wwd.MIXED_STATUS_DRAWING_AUTO)

    def test_drawing_default_type_used_when_multiple_types(self):
        plan = wwd.mixed_type_plan(
            ELEMENTS, _mixed_params(), project_index=PROJECT,
            drawing_elements=self.DRAWING, drawing_default_type="T2")
        rows = {row["element"]: row for row in plan["rows"]}
        drawing = rows["Mapping(1)"]
        self.assertEqual(drawing["type"], "T2")
        self.assertEqual(drawing["source"], "绘图默认机型（混排人工指定）")
        # 全局版本 v1 不属于 T2 → 按「全局固定版本」口径报冲突（与写者回退一致）
        self.assertEqual(drawing["status"],
                         wwd.MIXED_STATUS_GLOBAL_VERSION_NOT_IN_PROJECT)
        self.assertTrue(drawing["problem"])

    def test_explicit_mapping_type_and_version_win(self):
        params = _mixed_params(
            mappingTypes={"Mapping(1)": "T2"},
            mappingVersions={"Mapping(1)": "v2a"})
        plan = wwd.mixed_type_plan(
            ELEMENTS, params, project_index=PROJECT,
            drawing_elements=self.DRAWING, drawing_default_type="T1")
        rows = {row["element"]: row for row in plan["rows"]}
        drawing = rows["Mapping(1)"]
        self.assertEqual(drawing["type"], "T2")
        self.assertEqual(drawing["version"], "v2a")
        self.assertEqual(drawing["source"], "显式机型+版本（绘图）")
        self.assertEqual(drawing["status"], wwd.MIXED_STATUS_READY)
        self.assertEqual(plan["type_count"], 2)

    def test_multiple_types_without_drawing_choice_is_a_problem(self):
        plan = wwd.mixed_type_plan(
            ELEMENTS, _mixed_params(), project_index=PROJECT,
            drawing_elements=self.DRAWING)
        rows = {row["element"]: row for row in plan["rows"]}
        drawing = rows["Mapping(1)"]
        self.assertEqual(drawing["status"], wwd.MIXED_STATUS_DRAWING_UNRESOLVED)
        self.assertTrue(drawing["problem"])
        self.assertEqual(plan["problems"], 1)

    def test_stale_mapping_keys_only_judged_with_drawing_list(self):
        params = _mixed_params(mappingTypes={"OLD-MAP": "T1"})
        without = wwd.mixed_type_plan(ELEMENTS, params, project_index=PROJECT)
        self.assertEqual(without["stale"], [])
        with_drawing = wwd.mixed_type_plan(
            ELEMENTS, params, project_index=PROJECT,
            drawing_elements=self.DRAWING)
        self.assertEqual(with_drawing["stale"], ["OLD-MAP"])


class TestMixedTypeGate(unittest.TestCase):
    def test_global_mode_never_blocks(self):
        self.assertEqual(
            wwd.mixed_type_gate_issues({"turbineType": "T1"}, SUMMARY), [])

    def test_ready_mixed_plan_passes(self):
        self.assertEqual(
            wwd.mixed_type_gate_issues(_mixed_params(), SUMMARY), [])

    def test_version_conflict_blocks(self):
        issues = wwd.mixed_type_gate_issues(
            _mixed_params(elementVersions={"JWD1": "v9"}), SUMMARY)
        self.assertEqual(len(issues), 1)
        self.assertIn("冲突", issues[0])
        self.assertIn("JWD1", issues[0])

    def test_uncovered_blocks(self):
        issues = wwd.mixed_type_gate_issues(
            _mixed_params(turbineType="", elementTypes={"JWD1": "T1"}),
            SUMMARY)
        self.assertEqual(len(issues), 1)
        self.assertIn("未覆盖 2 个", issues[0])

    def test_stale_key_blocks(self):
        issues = wwd.mixed_type_gate_issues(
            _mixed_params(elementTypes={"JWD1": "T1", "OLD9": "T1"},
                          elementVersions={}),
            SUMMARY)
        self.assertEqual(len(issues), 1)
        self.assertIn("OLD9", issues[0])

    def test_unknown_library_type_is_not_blocked_offline(self):
        # 库内机型名不在项目 .wtg 解析结果里：离线无法判版本，交给写者 fail-closed。
        params = _mixed_params(turbineType="",
                               elementTypes={"JWD1": "LIB_T",
                                             "JWD2": "LIB_T",
                                             "JWD3": "LIB_T"},
                               elementVersions={"JWD2": "LIB_V"},
                               synthesisWtTypeVersion="")
        self.assertEqual(wwd.mixed_type_gate_issues(params, SUMMARY), [])


if __name__ == "__main__":
    unittest.main()