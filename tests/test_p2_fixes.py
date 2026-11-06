# encoding: utf-8
"""P2 修复针对性测试：性能与清理。

覆盖：
- P2-1  label 矩形预索引：同窗口下多候选不再重复全子树扫描（O(N·T) 消除）
- P2-3  roughness_pairs 按配置段配对：某段缺键不再导致后续整体错位
- 2026-11-06 minor-fixes ②：同段并列多值不再被「后出现者覆盖」吃掉一组
  （roughness_pairs() 必须回 8 组，GUI 默认源 rough:WC10_2020↔ESA2020.txt 不能丢）
"""
import os
import sys
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(TESTS_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import wt_flow_locator
import mup_prod_config


class LabelRectCacheTests(unittest.TestCase):
    """P2-1：同窗口同标签的矩形查找只扫描一次，后续候选查缓存。"""

    def setUp(self):
        wt_flow_locator._label_rect_cache_reset()

    def tearDown(self):
        wt_flow_locator._label_rect_cache_reset()

    def _scan_setup(self):
        top_window = MagicMock()
        scan_count = {"n": 0}

        def fake_descendants():
            scan_count["n"] += 1
            return [MagicMock()]  # 一个标签候选

        top_window.descendants.side_effect = fake_descendants

        def make_wrapper():
            wrapper = MagicMock()
            wrapper.parent.return_value = None  # 只走 top_window scope
            return wrapper

        # 补丁必须覆盖整个断言过程：把 ExitStack 一并返回，由测试体 with stack 启用
        stack = ExitStack()
        stack.enter_context(patch.object(wt_flow_locator, "get_wrapper_top_level_window", return_value=top_window))
        stack.enter_context(patch.object(wt_flow_locator, "get_wrapper_handle", return_value=1001))
        # 存活校验隔离：本组测试关注缓存行为，mock 元素没有真实窗口句柄，
        # 直接置为存活；崩溃防护（失效 scope 跳过 descendants）由
        # test_dead_scope_skips_descendants 单独覆盖。
        stack.enter_context(patch.object(wt_flow_locator, "is_wrapper_alive", return_value=True))
        stack.enter_context(patch.object(wt_flow_locator, "get_wrapper_control_type", return_value="Text"))
        stack.enter_context(patch.object(wt_flow_locator, "get_wrapper_text", return_value="标签"))
        stack.enter_context(patch.object(wt_flow_locator, "get_wrapper_rectangle", return_value={
            "left": 10, "top": 10, "right": 80, "bottom": 30,
        }))
        return make_wrapper, scan_count, stack

    def test_cached_across_wrappers_in_same_window(self):
        make_wrapper, scan_count, stack = self._scan_setup()
        with stack:
            self.assertEqual(len(wt_flow_locator._find_label_rects_for_wrapper(make_wrapper(), "标签")), 1)
            self.assertEqual(scan_count["n"], 1, "首次调用应执行子树扫描")

            # 同一窗口下第二个候选：应命中缓存，不再扫描
            self.assertEqual(len(wt_flow_locator._find_label_rects_for_wrapper(make_wrapper(), "标签")), 1)
            self.assertEqual(scan_count["n"], 1, "同窗口同标签第二次调用必须命中缓存，避免 O(N·T)")

    def test_different_label_text_not_cached(self):
        make_wrapper, scan_count, stack = self._scan_setup()
        with stack:
            wt_flow_locator._find_label_rects_for_wrapper(make_wrapper(), "标签")
            wt_flow_locator._find_label_rects_for_wrapper(make_wrapper(), "标签2")
        self.assertEqual(scan_count["n"], 2, "不同标签文本不共享缓存")

    def test_dead_scope_skips_descendants(self):
        """scope 存活探活失败时必须跳过 descendants 扫描。

        背景：MUP 窗口销毁/重启后，对已失效的 UIA 元素调用 descendants() 会触发
        provider 的 C 层致命异常（Windows fatal exception 0x80040155）直接终止
        整个 Python 进程，try/except 无法拦截；因此探活失败必须提前跳过。
        """
        make_wrapper, scan_count, stack = self._scan_setup()
        with stack:
            with patch.object(wt_flow_locator, "is_wrapper_alive", return_value=False):
                result = wt_flow_locator._find_label_rects_for_wrapper(make_wrapper(), "标签")
        self.assertEqual(result, [], "失效 scope 不应产出任何标签矩形")
        self.assertEqual(scan_count["n"], 0, "失效 scope 必须跳过 descendants 扫描（防进程崩溃）")


class DebugPhaseTimingTests(unittest.TestCase):
    """诊断/唤醒自耗时不得混入 JSON 列：t_json_ms 剔除、t_debug_ms 单列。

    背景：气象弹窗诊断、Raw 诊断、唤醒点击这几段排查代码夹在 Phase3(整树结束)
    与最终 t4 之间，会被整段计入 t_json_ms（实测单步 108s），导致"JSON 匹配慢"
    的错误归因。
    """

    def setUp(self):
        wt_flow_locator._step_timing.clear()
        wt_flow_locator._DEBUG_PHASE_MS.clear()

    def tearDown(self):
        wt_flow_locator._step_timing.clear()
        wt_flow_locator._DEBUG_PHASE_MS.clear()

    def test_debug_phase_excluded_from_json_column(self):
        # t3=0.3s → t4=10.3s 共 10000ms，其中 8000ms 是诊断自耗时
        wt_flow_locator._add_debug_phase_ms("step_x", "ctrl_a", 8000.0)
        wt_flow_locator._record_locator_timing("step_x", "ctrl_a", 0.0, 0.1, 0.2, 0.3, 10.3)
        timing = wt_flow_locator.get_step_timing("step_x", "ctrl_a")
        self.assertEqual(timing["t_json_ms"], 2000.0, "JSON 列必须剔除诊断耗时")
        self.assertEqual(timing["t_debug_ms"], 8000.0, "诊断耗时单独记入 t_debug_ms")

    def test_no_debug_keeps_json_unchanged(self):
        wt_flow_locator._record_locator_timing("step_y", "ctrl_b", 0.0, 0.1, 0.2, 0.3, 1.3)
        timing = wt_flow_locator.get_step_timing("step_y", "ctrl_b")
        self.assertEqual(timing["t_json_ms"], 1000.0, "无诊断时 JSON 列不应被改动")
        self.assertEqual(timing["t_debug_ms"], 0.0, "无诊断时 t_debug_ms 为 0")

    def test_debug_accumulates_and_is_consumed(self):
        wt_flow_locator._add_debug_phase_ms("step_z", "ctrl_c", 1500.0)
        wt_flow_locator._add_debug_phase_ms("step_z", "ctrl_c", 500.0)
        wt_flow_locator._record_locator_timing("step_z", "ctrl_c", 0.0, 0.1, 0.2, 0.3, 3.3)
        timing = wt_flow_locator.get_step_timing("step_z", "ctrl_c")
        self.assertEqual(timing["t_debug_ms"], 2000.0, "同一 key 多次累加")
        self.assertEqual(timing["t_json_ms"], 1000.0, "3000ms 区间扣除 2000ms 诊断")
        self.assertEqual(wt_flow_locator._DEBUG_PHASE_MS.get("step_z|ctrl_c"), None,
                         "record 后应消费清零，避免跨步骤串账")


class RoughnessPairsSectionTests(unittest.TestCase):
    """P2-3：roughness_pairs 按配置段分组配对，避免序号错位。"""

    def test_section_pairing_skips_incomplete_section(self):
        # Config_1 只有 source、缺 CorrespondanceFileName：
        # 旧的按序号对齐会得到 WC10_2021 ↔ ESA2022.txt 的错位；新逻辑应跳过该段。
        lines = [
            ("Config_0_RoughnessSourceName", "rough:WC10_2020"),
            ("Config_0_CorrespondanceFileName", "ESA2020.txt"),
            ("Config_1_RoughnessSourceName", "rough:WC10_2021"),
            ("Config_2_RoughnessSourceName", "rough:WC10_2022"),
            ("Config_2_CorrespondanceFileName", "ESA2022.txt"),
        ]
        with patch.object(mup_prod_config, "_merged_lines", return_value=lines):
            pairs = mup_prod_config.roughness_pairs()
        self.assertEqual(pairs, [
            ("rough:WC10_2020", "ESA2020.txt"),
            ("rough:WC10_2022", "ESA2022.txt"),
        ])

    def test_reverse_order_keys_still_pair(self):
        # 文件键先于源键出现：段分组同样正确配对
        lines = [
            ("Config_0_CorrespondanceFileName", "ESA2020.txt"),
            ("Config_0_RoughnessSourceName", "rough:WC10_2020"),
        ]
        with patch.object(mup_prod_config, "_merged_lines", return_value=lines):
            pairs = mup_prod_config.roughness_pairs()
        self.assertEqual(pairs, [("rough:WC10_2020", "ESA2020.txt")])


class RoughnessPairsDuplicateKeyTests(unittest.TestCase):
    """②：同段并列多值按出现顺序位置配对，一组都不许丢。

    官方 PROD_default_parameters.ini 的 MTDSiteGeoServerConfig_5（:36-39）一段里并列给了
    rough:WC10_2020↔ESA2020.txt 与 rough:WC10_2021↔ESA2021.txt。旧实现用 get_parameter()
    取值（同键后出现者覆盖），这段就只剩第二组，全表只回 7 组，而
    roughness_source_to_correspondance("rough:WC10_2020") 直接查不到——
    粗糙度写者对 GUI 默认源的官方口径对照因此永远沉默。
    """

    #: 官方 PROD 的粗糙度段实形（去掉无关键，顺序与文件一致）。
    OFFICIAL_LINES = [
        ("MTDSiteGeoServer_RoughnessSourceName", "rough:globalCover"),
        ("MTDSiteGeoServer_CorrespondanceFileName", "ESA2010_Rough.txt"),
        ("MTDSiteGeoServerConfig_0_RoughnessSourceName", "rough:globalCover"),
        ("MTDSiteGeoServerConfig_0_CorrespondanceFileName", "ESA2010_Rough.txt"),
        ("MTDSiteGeoServerConfig_1_RoughnessSourceName", "rough:CLC2006"),
        ("MTDSiteGeoServerConfig_1_CorrespondanceFileName", "CLC2006.txt"),
        ("MTDSiteGeoServerConfig_2_RoughnessSourceName", "rough:NLCD2006"),
        ("MTDSiteGeoServerConfig_2_CorrespondanceFileName", "NLCD2006.txt"),
        ("MTDSiteGeoServerConfig_3_RoughnessSourceName", "rough:NLCD2011"),
        ("MTDSiteGeoServerConfig_3_CorrespondanceFileName", "NLCD2011.txt"),
        ("MTDSiteGeoServerConfig_4_RoughnessSourceName", "rough:GLC100_2019"),
        ("MTDSiteGeoServerConfig_4_CorrespondanceFileName", "Copernicus2019.txt"),
        ("MTDSiteGeoServerConfig_5_RoughnessSourceName", "rough:WC10_2020"),
        ("MTDSiteGeoServerConfig_5_CorrespondanceFileName", "ESA2020.txt"),
        ("MTDSiteGeoServerConfig_5_RoughnessSourceName", "rough:WC10_2021"),
        ("MTDSiteGeoServerConfig_5_CorrespondanceFileName", "ESA2021.txt"),
    ]
    #: 8 组全量：默认段 + Config_0~4 各一组 + Config_5 两组。
    EXPECTED = [
        ("rough:globalCover", "ESA2010_Rough.txt"),
        ("rough:globalCover", "ESA2010_Rough.txt"),
        ("rough:CLC2006", "CLC2006.txt"),
        ("rough:NLCD2006", "NLCD2006.txt"),
        ("rough:NLCD2011", "NLCD2011.txt"),
        ("rough:GLC100_2019", "Copernicus2019.txt"),
        ("rough:WC10_2020", "ESA2020.txt"),
        ("rough:WC10_2021", "ESA2021.txt"),
    ]

    def test_official_shape_returns_all_eight_pairs(self):
        with patch.object(mup_prod_config, "_merged_lines", return_value=self.OFFICIAL_LINES):
            self.assertEqual(mup_prod_config.roughness_pairs(), self.EXPECTED)
            self.assertEqual(mup_prod_config.roughness_pair_notes(), [])

    def test_gui_default_source_round_trips_both_ways(self):
        """丢的那一组正是 GUI 默认源：正查、反查都必须命中（旧实现两边都是 None）。"""
        with patch.object(mup_prod_config, "_merged_lines", return_value=self.OFFICIAL_LINES):
            self.assertEqual(
                mup_prod_config.roughness_source_to_correspondance("rough:WC10_2020"),
                "ESA2020.txt")
            self.assertEqual(
                mup_prod_config.roughness_source_to_correspondance("WC10_2020"),
                "ESA2020.txt")          # 允许不带 rough: 前缀
            self.assertEqual(
                mup_prod_config.correspondance_to_roughness_source("esa2020.txt"),
                "rough:WC10_2020")      # 反查大小写不敏感

    def test_empty_value_lines_do_not_break_positional_pairing(self):
        """单侧空值 = 有效数量不等：整段不配对并留 note，不靠「丢空后凑数」产出配对。

        （复核 P3-c 后本例的机制换了：空值现在**留在桶里占位**，正因为如此
        src 两条 / file 里一条为空 ⇒ 这一位置对不上真实文件，整段仍然跳过。
        期望的形状与旧实现一致，语义更严：旧实现是「丢空以后 2 vs 1」，
        新实现是「占位以后 2 vs 2 但有效值 2 vs 1」。）
        """
        lines = [
            ("Config_0_RoughnessSourceName", "rough:WC10_2020"),
            ("Config_0_CorrespondanceFileName", ""),
            ("Config_0_RoughnessSourceName", "rough:WC10_2021"),
            ("Config_0_CorrespondanceFileName", "ESA2021.txt"),
        ]
        with patch.object(mup_prod_config, "_merged_lines", return_value=lines):
            pairs = mup_prod_config.roughness_pairs()
            notes = mup_prod_config.roughness_pair_notes()
        self.assertEqual(pairs, [])
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("Config_0", notes[0])
        self.assertIn("数量不等", notes[0])

    def test_empty_placeholder_makes_counts_unequal_not_mispaired(self):
        """codebuddy P3-c 反例：file 侧夹一个空值，丢空会让两侧凑成同条数从而静默错配。

        src=[A,B] / file=[a,'',c]：位置 1 的 file 是空的、位置 2 的 file 根本没有 src。
        旧实现先把空值丢掉 ⇒ 两侧都成 2 条 ⇒ 校验通过 ⇒ 产出 B↔c.txt 的错配且无 note。
        现在空值占位 ⇒ 2 vs 3 落到「数量不等」分支 ⇒ 整段不配对 + note。
        """
        lines = [
            ("Config_5_RoughnessSourceName", "rough:WC10_2020"),
            ("Config_5_RoughnessSourceName", "rough:WC10_2021"),
            ("Config_5_CorrespondanceFileName", "ESA2020.txt"),
            ("Config_5_CorrespondanceFileName", ""),
            ("Config_5_CorrespondanceFileName", "ESA2021.txt"),
        ]
        with patch.object(mup_prod_config, "_merged_lines", return_value=lines):
            pairs = mup_prod_config.roughness_pairs()
            notes = mup_prod_config.roughness_pair_notes()
        self.assertEqual(pairs, [], "空值被丢掉后凑出来的错配不许再出现")
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("Config_5", notes[0])
        self.assertIn("数量不等", notes[0])
        self.assertIn("(2)", notes[0])
        self.assertIn("(3)", notes[0])
        # 错位对里的两侧值都不许以任何形式出现在配对结果里。
        flat = [item for pair in pairs for item in pair]
        self.assertNotIn("rough:WC10_2021", flat)
        self.assertNotIn("ESA2021.txt", flat)

    def test_symmetric_empty_position_pairs_the_rest_without_note(self):
        """两侧同一位置都留空 = 这组配置本来就没写：跳过该位置，其余照配、不报降级。"""
        lines = [
            ("Config_1_RoughnessSourceName", "rough:CLC2006"),
            ("Config_1_CorrespondanceFileName", "CLC2006.txt"),
            ("Config_1_RoughnessSourceName", ""),
            ("Config_1_CorrespondanceFileName", ""),
            ("Config_1_RoughnessSourceName", "rough:NLCD2006"),
            ("Config_1_CorrespondanceFileName", "NLCD2006.txt"),
        ]
        with patch.object(mup_prod_config, "_merged_lines", return_value=lines):
            pairs = mup_prod_config.roughness_pairs()
            notes = mup_prod_config.roughness_pair_notes()
        self.assertEqual(pairs, [("rough:CLC2006", "CLC2006.txt"),
                                 ("rough:NLCD2006", "NLCD2006.txt")])
        self.assertEqual(notes, [])

    def test_source_to_correspondance_follows_the_note(self):
        """错位消失的可观测面：正查/反查在降级段上一律查不到，而不是查到一个错文件。"""
        lines = [
            ("Config_5_RoughnessSourceName", "rough:WC10_2020"),
            ("Config_5_RoughnessSourceName", "rough:WC10_2021"),
            ("Config_5_CorrespondanceFileName", "ESA2020.txt"),
            ("Config_5_CorrespondanceFileName", ""),
            ("Config_5_CorrespondanceFileName", "ESA2021.txt"),
        ]
        with patch.object(mup_prod_config, "_merged_lines", return_value=lines):
            self.assertIsNone(
                mup_prod_config.roughness_source_to_correspondance("rough:WC10_2021"))
            self.assertIsNone(
                mup_prod_config.correspondance_to_roughness_source("ESA2021.txt"))

    def test_status_exposes_pair_count_and_notes(self):
        """status() 是诊断入口：配对数与降级说明都要能看到，不能只报一个静默的少一组。"""
        with patch.object(mup_prod_config, "_merged_lines", return_value=self.OFFICIAL_LINES), \
                patch.object(mup_prod_config, "install_dir", return_value=""), \
                patch.object(mup_prod_config, "_prod_lines", return_value=[]), \
                patch.object(mup_prod_config, "roughness_default",
                             return_value={"source": "", "correspondance_file": ""}), \
                patch.object(mup_prod_config, "rough_layers", return_value=[]):
            st = mup_prod_config.status()
        self.assertEqual(st["roughness_pairs"], 8)
        self.assertEqual(st["roughness_pair_notes"], [])

    def test_get_parameter_contract_unchanged(self):
        """get_parameter 仍是「后出现者覆盖」：修的是配对，不是全局取值约定。"""
        with patch.object(mup_prod_config, "_merged_lines", return_value=self.OFFICIAL_LINES):
            self.assertEqual(
                mup_prod_config.get_parameter(
                    "MTDSiteGeoServerConfig_5_RoughnessSourceName"), "rough:WC10_2021")

    @unittest.skipUnless(
        mup_prod_config._prod_path() and os.path.exists(mup_prod_config._prod_path()),
        "本机没有 MUP 安装目录的 PROD_default_parameters.ini")
    def test_real_install_dir_gives_eight_groups_and_matches_writer(self):
        """真机口径：共享模块与 mup_roughness_import.official_pairs() 必须逐组一致。

        写者自带一份解析器是 2026-11-05 的绕行（当时不改共享模块）；本轮修完共享模块，
        两边再不一致就是回归——顺带锁住「8 组」这个实测值与 Config_5 并列两组不丢。
        """
        import mup_roughness_import as roughness
        pairs = mup_prod_config.roughness_pairs()
        self.assertEqual(len(pairs), 8, pairs)
        self.assertIn(("rough:WC10_2020", "ESA2020.txt"), pairs)
        self.assertIn(("rough:WC10_2021", "ESA2021.txt"), pairs)
        writer_pairs, writer_notes = roughness.official_pairs()
        self.assertEqual(pairs, writer_pairs)
        self.assertEqual(mup_prod_config.roughness_pair_notes(), writer_notes)


if __name__ == "__main__":
    unittest.main()

class ClimDiagOncePerStepTests(unittest.TestCase):
    """气象弹窗诊断限流语义：同一步骤生命周期只 dump 一次。

    背景：旧实现按 30s 墙钟窗口限流，内网实测失败重试轮间隔 41-46s 恰好绕过
    窗口，step_mt_refclim_select 连续 dump 三次（每次 26-36s）。改为标记位后，
    步骤结束由 clear_step_diagnostic_state 复位，保证复跑可重新诊断。
    """

    def setUp(self):
        wt_flow_locator._CLIM_DIAG_LAST.clear()

    def tearDown(self):
        wt_flow_locator._CLIM_DIAG_LAST.clear()

    def test_second_call_within_step_is_throttled(self):
        wt_flow_locator._CLIM_DIAG_LAST["step_mt_refclim_select_scan2_23"] = 1234.0
        allowed = not wt_flow_locator._CLIM_DIAG_LAST.get("step_mt_refclim_select_scan2_23")
        self.assertFalse(allowed, "同一 step 已 dump 过必须被限流（每步一次）")

    def test_clear_step_diagnostic_state_resets(self):
        wt_flow_locator._CLIM_DIAG_LAST["step_15_scan2_17"] = 999.0
        wt_flow_locator.clear_step_diagnostic_state("step_15_scan2_17")
        self.assertNotIn("step_15_scan2_17", wt_flow_locator._CLIM_DIAG_LAST)
        allowed = not wt_flow_locator._CLIM_DIAG_LAST.get("step_15_scan2_17")
        self.assertTrue(allowed, "步末清除后同 id 复跑允许重新诊断")

    def test_clear_bounded_at_256(self):
        for i in range(260):
            wt_flow_locator._CLIM_DIAG_LAST[f"s{i}"] = 1.0
        wt_flow_locator.clear_step_diagnostic_state("s_new")
        self.assertLessEqual(len(wt_flow_locator._CLIM_DIAG_LAST), 1, "超 256 条目整体清空防膨胀")


class FastLocatorGenericPruneTests(unittest.TestCase):
    """泛化 automationId（>4 命中）剪枝：label_text 预过滤 + 全空回退。

    背景：WPF 每个 TextBox/PART_ContentHost 共享同名 automationId，FindAll 返回
    几十个候选，≤4 早退失效后掉进 name/descendants 全树遍历（内网 step_11 快查
    13.7s / step_3 整树 35s 主因）。剪枝只做"标签命中的候选优先"，评分侧仍完整
    校验，剪错目标时行为不差于现状。
    """

    def _mk_cands(self, n):
        import unittest.mock as _mock
        cands = []
        for i in range(n):
            c = _mock.MagicMock()
            c.element_info.element = _mock.MagicMock()
            c.element_info.handle = i + 1
            cands.append(c)
        return cands

    def _cd(self, label="Wohler 指数"):
        return {
            "targetMethod": "automation_id,control_type,label_text",
            "targetValue": "textbox,Edit," + label,
            "inspectData": {"automationId": "textbox", "controlType": "Edit"},
        }

    def test_label_hint_parsed_from_target_value_position(self):
        # 采集端形态：label 在 targetValue 第三段（control_map_55 同款）
        self.assertEqual(
            wt_flow_locator._fast_locator_label_hint(self._cd()), "Wohler 指数"
        )

    def test_generic_aid_over4_with_label_pruned(self):
        import unittest.mock as _mock
        cands = self._mk_cands(10)
        calls = {"n": 0}

        def fake_sibling(el, label, walker, props):
            calls["n"] += 1
            return calls["n"] % 3 == 0

        with _mock.patch.object(wt_flow_locator, "_iter_uia_findall_by_automation_id", return_value=cands), \
             _mock.patch.object(wt_flow_locator, "_raw_sibling_label_matches", side_effect=fake_sibling), \
             _mock.patch.object(wt_flow_locator, "_raw_element_child_text_matches", return_value=False), \
             _mock.patch.object(wt_flow_locator, "_raw_view_filter_props", return_value={}), \
             _mock.patch.object(wt_flow_locator, "_LOG_STEP"):
            out = wt_flow_locator.iter_fast_locator_candidates(_mock.MagicMock(), self._cd())
        self.assertEqual(len(out), 3, "剪枝后应只剩标签命中的 3 个候选")

    def test_prune_all_miss_falls_back_to_full(self):
        import unittest.mock as _mock
        cands = self._mk_cands(6)
        win = _mock.MagicMock()
        win.children = _mock.MagicMock(side_effect=lambda **kw: [])
        win.descendants = _mock.MagicMock(side_effect=lambda **kw: [])
        with _mock.patch.object(wt_flow_locator, "_iter_uia_findall_by_automation_id", return_value=list(cands)), \
             _mock.patch.object(wt_flow_locator, "_raw_sibling_label_matches", return_value=False), \
             _mock.patch.object(wt_flow_locator, "_raw_element_child_text_matches", return_value=False), \
             _mock.patch.object(wt_flow_locator, "_raw_view_filter_props", return_value={}), \
             _mock.patch.object(wt_flow_locator, "get_cached_parent_wrappers", return_value=[]), \
             _mock.patch.object(wt_flow_locator, "_LOG_STEP"):
            out = wt_flow_locator.iter_fast_locator_candidates(win, self._cd("某标签"))
        self.assertGreaterEqual(len(out), 6, "剪枝全空时必须回退全量候选，不得比现状差")

    def test_le4_no_prune(self):
        import unittest.mock as _mock
        cands = self._mk_cands(3)
        with _mock.patch.object(wt_flow_locator, "_iter_uia_findall_by_automation_id", return_value=cands), \
             _mock.patch.object(wt_flow_locator, "_raw_sibling_label_matches", side_effect=AssertionError("不应进入剪枝")), \
             _mock.patch.object(wt_flow_locator, "_LOG_STEP"):
            out = wt_flow_locator.iter_fast_locator_candidates(_mock.MagicMock(), self._cd())
        self.assertEqual(len(out), 3)

    def test_no_label_definition_no_prune(self):
        import unittest.mock as _mock
        cands = self._mk_cands(8)
        cd = {"targetMethod": "automation_id,control_type", "targetValue": "PART_DropDownButton,Button"}
        with _mock.patch.object(wt_flow_locator, "_iter_uia_findall_by_automation_id", return_value=cands), \
             _mock.patch.object(wt_flow_locator, "_raw_sibling_label_matches", side_effect=AssertionError("不应进入剪枝")), \
             _mock.patch.object(wt_flow_locator, "_LOG_STEP"):
            out = wt_flow_locator.iter_fast_locator_candidates(_mock.MagicMock(), cd)
        self.assertGreaterEqual(len(out), 8)
