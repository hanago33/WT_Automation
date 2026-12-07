# encoding: utf-8
"""P0 数据通路修复针对性测试：wt_project_workdir_parser 静默错数据 & 覆盖命中审计。

覆盖（对应逆向置信 v19 / R3 audit 发现）：
- A1  turbineIds 取首字符：不再取路径首字符（C:... 的 “C”），改读机位点坐标文件首列编号
- A2  全角逗号丢行：坐标/参数解析兼容半角/全角空格、半角/全角逗号分隔
- A3  mastIds 混入目录名：只收符合编号规则的塔 id，剔除容器/关键字子目录名
- A4  多高度 tim 选哪个：`_pick_mast_file` 低测量高度文件优先（惯例 10m 参考风速）
- B   覆盖命中审计：`build_text_overrides` 记录必需键命中次数，0 命中列入 zero_hit 诊断
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(TESTS_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import wt_project_workdir_parser as P
import mup_weather_files as WF


class TurbineIdsFirstCharTests(unittest.TestCase):
    """A1：turbineIds 不再取路径首字符。"""

    def _build(self, jwd_lines):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        input_dir = os.path.join(tmp, "03-WT输入", "01-测风塔及机位点坐标")
        os.makedirs(input_dir, exist_ok=True)
        path = os.path.join(input_dir, "JWD_Project 43.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(jwd_lines) + "\n")
        return tmp

    def test_turbine_ids_are_numbers_not_path_first_char(self):
        tmp = self._build(["JWD1 43555697.968 5133880.894 125", "JWD2 43557986.525 5136125.583 125"])
        res = P.parse_project_work_dir(tmp)
        self.assertIsNotNone(res)
        rc = res["runtime_config"]
        # 旧 bug：turbineIds=["J"]（路径首字符）。修复后应为机位点编号 JWD1/JWD2。
        self.assertNotIn("J", rc.get("turbineIds", []))
        self.assertEqual(rc.get("turbineIds"), ["JWD1", "JWD2"])
        self.assertEqual(rc.get("turbineIdsJoined"), "JWD1,JWD2")

    def test_turbine_ids_dedup_sorted(self):
        tmp = self._build(["J3 ..", "J1 43547911.351 5144931.285 125", "J3 ..", "J1 .."])
        res = P.parse_project_work_dir(tmp)
        rc = res["runtime_config"]
        self.assertEqual(rc.get("turbineIds"), ["J1", "J3"])


class FullWidthCommaToleranceTests(unittest.TestCase):
    """A2：全角逗号分隔不再吞行。"""

    def test_utm_pair_split_with_fullwidth_comma(self):
        # CFT 坐标行用全角逗号分隔：C1，43555697.968，5133880.894
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        input_dir = os.path.join(tmp, "03-WT输入", "01-测风塔及机位点坐标")
        os.makedirs(input_dir, exist_ok=True)
        with open(os.path.join(input_dir, "CFT_Project 43.txt"), "w", encoding="utf-8") as f:
            f.write("C1，43555697.968，5133880.894，125\n")
        res = P.parse_project_work_dir(tmp)
        self.assertIsNotNone(res)
        rc = res["runtime_config"]
        self.assertEqual(rc.get("utmX"), "43555697.968")
        self.assertEqual(rc.get("utmY"), "5133880.894")

    def test_utm_pair_split_with_mixed_full_and_halfwidth(self):
        self.assertTrue(P._FIELD_SEP_RE.split("43555697.968，5133880.894") == ["43555697.968", "5133880.894"])
        self.assertTrue(P._FIELD_SEP_RE.split("43555697.968,5133880.894") == ["43555697.968", "5133880.894"])

    def test_cft_info_fullwidth_comma_keeps_row(self):
        # CFT信息.txt 全角逗号分隔：行不再因"无半角分隔"被丢弃
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        input_dir = os.path.join(tmp, "03-WT输入", "01-测风塔及机位点坐标")
        os.makedirs(input_dir, exist_ok=True)
        info_path = os.path.join(input_dir, "CFT信息.txt")
        with open(info_path, "w", encoding="utf-8") as f:
            f.write("C1831，116.395645，39.929986，125，120.5，\n")
        entries = P._parse_cft_info_file(info_path)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["mastName"], "C1831")
        self.assertEqual(entries[0]["longitude"], "116.395645")
        self.assertEqual(entries[0]["latitude"], "39.929986")

    def test_collect_name_tokens_fullwidth_comma(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = os.path.join(tmp, "JWD.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("JWD1，123，456\nJWD2，789，101\n")
        self.assertEqual(P._collect_name_tokens(path), ["JWD1", "JWD2"])


class MastIdsDirectoryNameTests(unittest.TestCase):
    """A3：mastIds 不混入测风塔数据容器/关键字子目录名。"""

    def test_container_and_keyword_dir_names_not_in_mast_ids(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        mast_root = os.path.join(tmp, "03-WT输入", "03-测风塔数据")
        os.makedirs(os.path.join(mast_root, "C1831", "TI"), exist_ok=True)
        os.makedirs(os.path.join(mast_root, "C1831", "TISD"), exist_ok=True)
        # 放一个 tim 文件，使解析器能产出 mastIds（否则无任何输入文件会返回 None）
        with open(os.path.join(mast_root, "C1831", "1831-tim.txt"), "w", encoding="utf-8") as f:
            f.write("")
        # 容器目录自身、关键字子目录名不应混入
        res = P.parse_project_work_dir(tmp)
        self.assertIsNotNone(res)
        rc = res["runtime_config"]
        mast_ids = rc.get("mastIds", [])
        for bad in ("03-测风塔数据", "TI", "TISD", "测风塔数据"):
            self.assertNotIn(bad, mast_ids)
        self.assertIn("C1831", mast_ids)

    def test_tim_files_directly_under_container_do_not_leak_container_name(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        mast_root = os.path.join(tmp, "03-WT输入", "03-测风塔数据")
        os.makedirs(mast_root, exist_ok=True)
        with open(os.path.join(mast_root, "1831-...-tim.txt"), "w", encoding="utf-8") as f:
            f.write("")
        # tim 父目录是容器名「03-测风塔数据」，不应被当塔 id；保证可稳定解析
        mast_ids = P._collect_mast_ids(tmp, [], P._scan_files(os.path.join(tmp, "03-WT输入"), (".txt",)))
        self.assertNotIn("03-测风塔数据", mast_ids)


class MultiHeightTimSelectionTests(unittest.TestCase):
    """A4：多高度 tim 优先低高度文件（10m 惯例参考风速）。"""

    def _dir_with_two_heights(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        mast_root = os.path.join(tmp, "03-WT输入", "03-测风塔数据", "C1831")
        os.makedirs(mast_root, exist_ok=True)
        high = os.path.join(mast_root, "1831-100m-tim.txt")
        low = os.path.join(mast_root, "1831-10m-tim.txt")
        for p in (high, low):
            with open(p, "w", encoding="utf-8") as f:
                f.write("")
        return tmp, high, low

    def test_lowest_height_file_preferred(self):
        tmp, high, low = self._dir_with_two_heights()
        picked = P._pick_mast_file(
            [high, low], "C1831", os.path.join(tmp, "03-WT输入")
        )
        self.assertEqual(os.path.basename(picked), "1831-10m-tim.txt")

    def test_single_height_keeps_first(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        mast_root = os.path.join(tmp, "03-WT输入", "03-测风塔数据", "C1831")
        os.makedirs(mast_root, exist_ok=True)
        only = os.path.join(mast_root, "1831-tim.txt")
        with open(only, "w", encoding="utf-8") as f:
            f.write("")
        picked = P._pick_mast_file([only], "C1831", os.path.join(tmp, "03-WT输入"))
        self.assertEqual(os.path.basename(picked), "1831-tim.txt")

    def test_path_height_extract(self):
        self.assertEqual(P._path_measure_height(r"C:\x\1831-10m-tim.txt"), 10.0)
        self.assertEqual(P._path_measure_height(r"C:\x\1831-100.5m-tim.txt"), 100.5)
        self.assertIsNone(P._path_measure_height(r"C:\x\1831-tim.txt"))


class MastFileDiscoveryTests(unittest.TestCase):
    """气象文件分类与按塔归属：TI/TISD 不因分隔符/年份写法漏检（2026-12-01）。"""

    def test_weather_file_kind_markers(self):
        self.assertEqual(WF.weather_file_kind("M1-TI-2019.txt"), "ti")
        self.assertEqual(WF.weather_file_kind("M1.TI.txt"), "ti")
        self.assertEqual(WF.weather_file_kind("M1 TISD.txt"), "tisd")
        self.assertEqual(WF.weather_file_kind("M1-TISD-2019.txt"), "tisd")
        self.assertEqual(WF.weather_file_kind("M1-tis.txt"), "tisd")  # 历史别名
        self.assertEqual(WF.weather_file_kind("M1-tim.txt"), "mast-txt")
        self.assertEqual(WF.weather_file_kind("M1.tim"), "tim")
        self.assertEqual(WF.weather_file_kind("M1配置信息.xml"), "config-xml")
        # 词尾/前缀误命中：statistics / timeline 不是气象文件
        self.assertEqual(WF.weather_file_kind("statistics.txt"), "unknown")
        self.assertEqual(WF.weather_file_kind("M1-timeline.txt"), "unknown")

    def test_pick_by_name_prefix_when_mast_dir_missing(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        stat_dir = os.path.join(tmp, "03-WT输入", "03-测风塔数据", "统计")
        os.makedirs(stat_dir, exist_ok=True)
        ti = os.path.join(stat_dir, "CS2536-TI-2019.txt")
        tisd = os.path.join(stat_dir, "CS2536 TISD.txt")
        tim = os.path.join(stat_dir, "CS2536-tim.txt")
        for path in (ti, tisd, tim):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("")
        input_root = os.path.join(tmp, "03-WT输入")
        self.assertEqual(P._pick_mast_file([tim], "CS2536", input_root), tim)
        self.assertEqual(P._pick_mast_file([ti], "CS2536", input_root), ti)
        self.assertEqual(P._pick_mast_file([tisd], "CS2536", input_root), tisd)
        # 编号后必须带边界：CS25361 不属于 CS2536；CS2536-2 是另一个编号段
        self.assertEqual(P._pick_mast_file(
            [os.path.join(stat_dir, "CS25361-TI.txt")], "CS2536", input_root), "")
        self.assertEqual(P._pick_mast_file(
            [os.path.join(stat_dir, "CS2536-2-TI.txt")], "CS2536", input_root), "")

    def test_collect_mast_data_classifies_all_kinds(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        stat_dir = os.path.join(tmp, "03-WT输入", "03-测风塔数据", "统计")
        os.makedirs(stat_dir, exist_ok=True)
        names = ("CS2536-TI-2019.txt", "CS2536 TISD.txt", "CS2536-tim.txt")
        for name in names:
            with open(os.path.join(stat_dir, name), "w", encoding="utf-8") as handle:
                handle.write("")
        summary = {"masts": [{"mastName": "CS2536"}],
                   "input_root": os.path.join(tmp, "03-WT输入"),
                   "work_dir": tmp}
        data = P._collect_mast_data_files(tmp, summary)
        self.assertEqual(len(data), 1)
        self.assertEqual(os.path.basename(data[0]["tim"]), "CS2536-tim.txt")
        self.assertEqual(os.path.basename(data[0]["ti"]), "CS2536-TI-2019.txt")
        self.assertEqual(os.path.basename(data[0]["tis"]), "CS2536 TISD.txt")


def _write_flow(path, texts):
    payload = {"steps": [{"id": "s_{}".format(i), "actionConfig": {"text": t}} for i, t in enumerate(texts)]}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


class OverrideHitAuditTests(unittest.TestCase):
    """B：build_text_overrides 覆盖命中审计（杀静默假成功）。"""

    def _ovr(self, texts, runtime_config, basename="flow_definition_发送综合计算.json"):
        # 默认写"发送综合计算 "家族文件名，使 35.0/1.220 落入该家族纳入必需审计；
        # 覆盖/替换语义与家族判定无关，但必需命中判定依赖它（F1 修复表意）。
        fd, path = tempfile.mkstemp(prefix=basename.replace(".json", "_"), suffix=".json")
        os.close(fd)
        _write_flow(path, texts)
        try:
            return P.build_text_overrides(path, runtime_config)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def test_audit_key_attached_and_required_tracked(self):
        overrides = self._ovr(["35.0", "1.220"], {"wind50": "41.5", "airDensity": "1.15"})
        audit = overrides.get(P._OVERRIDE_AUDIT_KEY)
        self.assertIsNotNone(audit)
        self.assertIn("35.0", audit["required"])
        self.assertIn("1.220", audit["required"])
        self.assertEqual(audit["hits"]["35.0"], 1)
        self.assertNotIn("35.0", audit["zero_hit"])

    def test_required_key_with_zero_hit_is_reported(self):
        # 综合家族 flow：模板不含本家族必备 35.0/1.220（流程已改版）→ 0 命中必须被诊断而非静默
        overrides = self._ovr(["50.0"], {"wind50": "41.5", "airDensity": "1.15"})
        audit = overrides.get(P._OVERRIDE_AUDIT_KEY)
        # 35.0/1.220 属综合家族必需键：即使模板不含也登记为必需 → 0 命中硬失败
        self.assertIn("35.0", audit["required"])
        self.assertIn("1.220", audit["required"])
        self.assertIn("35.0", audit["zero_hit"])
        self.assertIn("1.220", audit["zero_hit"])
        # 空间域(5000)/meteo(125) 不属综合家族必备 → 不因缺失被拒启（F1 收窄核心）
        self.assertNotIn("5000", audit["required"])
        self.assertNotIn("125", audit["required"])
        self.assertEqual(len(audit["zero_hit"]), 2)

    def test_zero_hit_empty_when_all_required_hit(self):
        # 综合家族 flow：35.0/1.220 都命中 → zero_hit 空。空间域(5000)与 meteo(125) 旧文本
        # 虽实际命中并进入 overrides 做字面替换，但不属综合家族必备键，不得进 required（F1 收窄）。
        overrides = self._ovr(["35.0", "1.220", "5000", "125"],
                              {"wind50": "41.5", "airDensity": "1.15",
                               "domainRadiusR": "6000", "hubHeight": "140"})
        audit = overrides.get(P._OVERRIDE_AUDIT_KEY)
        self.assertEqual(sorted(audit["required"]), ["1.220", "35.0"])
        self.assertEqual(audit["zero_hit"], [])
        # 命中但非该家族必备：仍做字面替换，只是不纳入硬失败审计
        self.assertEqual(overrides.get("5000"), "6000")
        self.assertEqual(overrides.get("125"), "140")

    def test_audit_passthrough_on_missing_flow(self):
        overrides = P.build_text_overrides(os.path.join(tempfile.gettempdir(), "no_such_flow.json"), {})
        audit = overrides.get(P._OVERRIDE_AUDIT_KEY)
        self.assertIsNotNone(audit)
        self.assertEqual(audit["required"], [])
        self.assertEqual(audit["zero_hit"], [])


class FlowFamilyScopedOverrideTests(unittest.TestCase):
    """F1（T4 复核 P0 组合缺陷）：必需键按 flow 家族收窄，不再跨 flow 误伤。

    旧实现：只要项目参数提供新值，就把全部 meteo 字面量（CFT01/99/40.5/120.5/125）
    与空间键无条件加进每个 flow 的 required_keys。于是 Simple 队列每个板块（含气象板块）
    都会被 zero_hit=['CFT01','CFT1'] 拒启（CFT1 任何 flow 都不含；CFT01 仅新建气象数据含）。

    本回归用真实 flow 文件 + 合成 rc（测风塔/气象信息齐全）钉死处理后行为：
      - 非气象/非建模 flow（发送CFD/创建一个新建模/发送综合）不得被 meteo 字面量拒启；
      - CFT1 彻底移除，任何 flow 的 zero_hit 都不含它；
      - 气象 flow 缺必需键（如故意缺 meteoName 且 CFT01 不在其文本）仍 0 命中硬失败。
    """

    _METEO_RC = {
        "meteoName": "塔1_140_Auto",
        "mastName": "塔1",
        "elevation": "98",
        "latitude": "40.3",
        "longitude": "120.1",
        "hubHeight": "140",
        "wind50": "41.5",
        "airDensity": "1.19",
        "domainCenterX": "43558000",
        "domainCenterY": "5136200",
        "domainRadiusR": "6000",
        "domainNwX": "43547000",
        "domainNwY": "5152000",
        "domainSeX": "43560000",
        "domainSeY": "5139000",
    }

    _METEO_LITERALS = ["CFT01", "99", "40.5", "120.5", "125"]

    def _ovr_for(self, flow_basename):
        flow_path = os.path.join(PROJECT_DIR, "flow_packages", flow_basename)
        overrides = P.build_text_overrides(flow_path, dict(self._METEO_RC))
        return overrides.get(P._OVERRIDE_AUDIT_KEY)

    def test_meteo_literals_do_not_reject_send_cfd(self):
        audit = self._ovr_for("flow_definition_发送CFD计算.json")
        for lit in self._METEO_LITERALS:
            self.assertNotIn(lit, audit["required"], "发送CFD 不得被 meteo 字面量硬失败")
        self.assertEqual(audit["zero_hit"], [])

    def test_composite_flow_not_rejected_by_meteo_literals(self):
        # 发送综合计算属"综合"家族：只对 35.0/1.220 纳入必需，不含 CFT01/CFT1 等 meteo 键
        audit = self._ovr_for("flow_definition_发送综合计算.json")
        for lit in self._METEO_LITERALS:
            self.assertNotIn(lit, audit["required"])
        self.assertIn("35.0", audit["required"])
        self.assertEqual(audit["zero_hit"], [])

    def test_model_flow_not_rejected_by_meteo_literals(self):
        # 创建一个新建模 属"建模"家族：只对空间域 3 键纳入必需，不含 meteo 字面量
        audit = self._ovr_for("flow_definition_创建一个新建模.json")
        for lit in self._METEO_LITERALS:
            self.assertNotIn(lit, audit["required"])
        self.assertIn("43557986.525", audit["required"])
        self.assertEqual(audit["zero_hit"], [])

    def test_cft1_never_anywhere(self):
        # CFT1 纯噪音键已彻底移除：任何 flow 的 required / zero_hit 都不含它
        for flow in ("flow_definition_新建气象数据_内网.json",
                     "flow_definition_发送CFD计算.json",
                     "flow_definition_发送综合计算.json",
                     "flow_definition_创建一个新建模.json",
                     "flow_definition_导入并配置元素.json"):
            audit = self._ovr_for(flow)
            self.assertNotIn("CFT1", audit["required"], "CFT1 不应出现在任一 flow 的必需键")
            self.assertNotIn("CFT1", audit["zero_hit"])

    def test_meteo_flow_only_required_on_its_keys(self):
        # 新建气象数据 属气象家族：只对 meteo 键纳入必需；空间键不属其必备
        audit = self._ovr_for("flow_definition_新建气象数据_内网.json")
        for lit in self._METEO_LITERALS:
            self.assertIn(lit, audit["required"])
        self.assertNotIn("5000", audit["required"])
        self.assertEqual(audit["zero_hit"], [])

    def test_meteo_flow_missing_meteo_name_hard_fails(self):
        # 接受准则直译：一个气象 flow 故意缺 meteoName → CFT01 仍登记必需并列入 zero_hit
        # （项目没配该气象对象名，跑起来会用错数据，必须拒启；不因收窄而放松）。
        flow_path = os.path.join(PROJECT_DIR, "flow_packages", "flow_definition_新建气象数据_内网.json")
        rc = dict(self._METEO_RC)
        rc["meteoName"] = ""
        rc["mastName"] = ""       # 也无 mastName 兜底 → CFT01 无新值可替换
        overrides = P.build_text_overrides(flow_path, rc)
        audit = overrides.get(P._OVERRIDE_AUDIT_KEY)
        self.assertIn("CFT01", audit["required"])
        self.assertIn("CFT01", audit["zero_hit"])

    def test_meteo_flow_drift_literal_hard_fails(self):
        # 模板改版/旧值漂移：气象 flow 出现本家族必备 meteo 键但模板不再含该旧值 →
        # 仍登记为必需、列入 0 命中硬失败（保留 fail-closed，不因收窄而放松）。
        fd, path = tempfile.mkstemp(prefix="flow_definition_新建气象数据_drift_", suffix=".json")
        os.close(fd)
        _write_flow(path, ["CFT01", "99", "40.5", "120.5"])  # 缺 125
        try:
            overrides = P.build_text_overrides(path, dict(self._METEO_RC))
            audit = overrides.get(P._OVERRIDE_AUDIT_KEY)
            self.assertIn("125", audit["required"])
            self.assertIn("125", audit["zero_hit"])
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def test_meteo_flow_full_rc_does_not_reject(self):
        # 齐全 rc 下气象 flow 全部 meteo 键都命中、zero_hit 为空（不误拒）：
        # 这是 F1 的另一面——修好后气象板块本身也不应被自己所需但已完整配置的键拒启。
        audit = self._ovr_for("flow_definition_新建气象数据_内网.json")
        self.assertEqual(audit["zero_hit"], [])


def _make_project():
    """建一个与内网真实项目同形的临时工程（03-WT输入/...）。"""
    tmp = tempfile.mkdtemp(prefix="mup_workdir_")
    input_dir = os.path.join(tmp, "03-WT输入")
    for sub in ("01-测风塔及机位点坐标", "功率曲线", "地形图", "粗糙度"):
        os.makedirs(os.path.join(input_dir, sub), exist_ok=True)
    return tmp, input_dir


def _write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class DigitLeadingElementNameTests(unittest.TestCase):
    """2026-11-24 内网实测：机位编号 `140_F01` 以数字开头时曾整体解析不到。

    旧 `_MAST_TOKEN_RE` 要求首字符必须是字母，真实项目 12 个机位全部被丢弃，
    预览显示「机位坐标 0 个」。
    """

    def test_digit_leading_names_collected(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        _write(os.path.join(input_dir, "01-测风塔及机位点坐标",
                            "JWD_CGCS2000 40.txt"),
               "140_F01 40531472.003122 4970291.071674 140\n"
               "140_F02 40531500.000000 4970300.000000 140\n")
        tokens = P._collect_name_tokens(
            os.path.join(input_dir, "01-测风塔及机位点坐标",
                         "JWD_CGCS2000 40.txt"))
        self.assertEqual(tokens, ["140_F01", "140_F02"])

    def test_pure_numeric_and_header_tokens_still_rejected(self):
        # 放宽首字符后仍必须挡住纯数字（坐标值/表头），否则会把坐标当编号。
        self.assertIsNone(P._MAST_TOKEN_RE.match("40531472.003122"))
        self.assertIsNone(P._MAST_TOKEN_RE.match("140"))
        self.assertIsNone(P._MAST_TOKEN_RE.match("0.964"))
        self.assertIsNotNone(P._MAST_TOKEN_RE.match("140_F01"))
        self.assertIsNotNone(P._MAST_TOKEN_RE.match("W2512960"))

    def test_summarize_reports_turbines_and_points(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        coords = os.path.join(input_dir, "01-测风塔及机位点坐标")
        _write(os.path.join(coords, "CFT_CGCS2000 40.txt"),
               "C2536 40531049.198592 4972410.594349 140\n"
               "W2512960 40533346.060 4972836.031 140\n")
        _write(os.path.join(coords, "JWD_CGCS2000 40.txt"),
               "140_F01 40531472.003122 4970291.071674 140\n"
               "140_F02 40531500.000000 4970300.000000 140\n")
        summary = P.summarize_project_work_dir(tmp)
        self.assertIsNotNone(summary)
        self.assertEqual([t["name"] for t in summary["turbines"]],
                         ["140_F01", "140_F02"])
        self.assertEqual(os.path.basename(summary["turbine_pos_file"]),
                         "JWD_CGCS2000 40.txt")
        names = [p["name"] for p in P.collect_points(tmp)]
        for expected in ("C2536", "W2512960", "140_F01", "140_F02"):
            self.assertIn(expected, names)


class CftInfoNotCoordinateFileTests(unittest.TestCase):
    """CFT信息.txt 是塔清单（lon/lat/hub 多列），不是坐标点文件。

    它曾同时命中 `_is_mast_coord`（文件名含 cft），若被选成 mastCoordFilePath，
    经纬度会被当平面坐标送进元素导入。
    """

    def test_cft_info_excluded_from_mast_coord_slot(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        coords = os.path.join(input_dir, "01-测风塔及机位点坐标")
        _write(os.path.join(coords, "CFT信息.txt"),
               "C2536 121.50 39.20 1250 140 40531049.198592 4972410.594349\n")
        _write(os.path.join(coords, "CFT_CGCS2000 40.txt"),
               "C2536 40531049.198592 4972410.594349 140\n")
        _write(os.path.join(coords, "JWD_CGCS2000 40.txt"),
               "140_F01 40531472.003122 4970291.071674 140\n")
        res = P.parse_project_work_dir(tmp)
        rc = res["runtime_config"]
        self.assertEqual(os.path.basename(rc.get("mastCoordFilePath") or ""),
                         "CFT_CGCS2000 40.txt")
        self.assertEqual(os.path.basename(rc.get("cftInfoPath") or ""),
                         "CFT信息.txt")
        # 经纬度不能成为 UTM 坐标来源
        self.assertEqual(rc.get("utmX"), "40531049.198592")
        self.assertEqual(rc.get("utmY"), "4972410.594349")

    def test_only_cft_info_present_is_not_a_coordinate_file(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        coords = os.path.join(input_dir, "01-测风塔及机位点坐标")
        _write(os.path.join(coords, "CFT信息.txt"),
               "C2536 121.50 39.20 1250 140 40531049.198592 4972410.594349\n")
        _write(os.path.join(coords, "JWD_CGCS2000 40.txt"),
               "140_F01 40531472.003122 4970291.071674 140\n")
        res = P.parse_project_work_dir(tmp)
        rc = res["runtime_config"]
        self.assertFalse((rc.get("mastCoordFilePath") or "").endswith("CFT信息.txt"))
        self.assertEqual(os.path.basename(rc.get("turbineCoordFilePath") or ""),
                         "JWD_CGCS2000 40.txt")


class TerrainRoughnessRasterClassificationTests(unittest.TestCase):
    """地形 tif 与粗糙度 tif 分目录时，粗糙度不得混进地形候选（否则误报歧义）。

    2026-11-24 内网实测：项目同时放了
    `地形图/20260410_HD_zhaluoteqi_CGCS2000 40.tif` 与
    `粗糙度/test_ESA_WorldCover_10m_2020_v100_N39E120_Map.tif`，
    预览显示「地形图 未识别，发现 2 个候选」。
    """

    def test_roughness_raster_not_a_terrain_candidate(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        terrain = os.path.join(input_dir, "地形图",
                               "20260410_HD_zhaluoteqi_CGCS2000 40.tif")
        rough = os.path.join(input_dir, "粗糙度",
                             "test_ESA_WorldCover_10m_2020_v100_N39E120_Map.tif")
        for path in (terrain, rough):
            with open(path, "wb") as f:
                f.write(b"II*\x00")
        summary = P.summarize_project_work_dir(tmp)
        self.assertIsNotNone(summary)
        self.assertEqual(os.path.basename(summary["terrain_file"]),
                         os.path.basename(terrain))
        self.assertFalse(summary["terrain_ambiguous"])
        self.assertEqual(
            [os.path.basename(p) for p in summary["terrain_candidates"]],
            [os.path.basename(terrain)])
        self.assertEqual(
            [os.path.basename(p) for p in summary["roughness_raster_files"]],
            [os.path.basename(rough)])
        # 本地粗糙度栅格不改变槽位来源：数据层仍走库内 source（未登记就不能挂）
        self.assertEqual(summary["roughness_source"], "builtin")


class WtgFilenameConventionTests(unittest.TestCase):
    """性能曲线文件名两种约定：括号版（旧 GUI）与 `机型_版本-Cp值`（数据层/内网）。

    2026-11-24 实测：`WT5000D220_A.4-Cp0.409.wtg` 解析不出版本，预览/Excel
    报「缺 Cp 版本名」。
    """

    def test_bare_cp_filename_splits_model_and_version(self):
        self.assertEqual(
            P._parse_wtg_filename(r"C:\x\WT5000D220_A.4-Cp0.409.wtg"),
            ("WT5000D220", "A.4-Cp0.409"))
        self.assertEqual(
            P._parse_wtg_filename(r"C:\x\WT6250D220_A.4-Cp0.429.wtg"),
            ("WT6250D220", "A.4-Cp0.429"))

    def test_cp_only_version(self):
        self.assertEqual(
            P._parse_wtg_filename(r"C:\x\WT5000D220-Cp0.409.wtg"),
            ("WT5000D220", "Cp0.409"))

    def test_bracket_convention_unchanged(self):
        self.assertEqual(
            P._parse_wtg_filename(r"C:\x\WT6250D220_A.4（华润Ⅰ类-0.429）.wtg"),
            ("WT6250D220_A.4", "华润Ⅰ类-0.429"))

    def test_bare_without_cp_keeps_old_behavior(self):
        # 无 Cp 标记不猜版本：仍返回整名 + 空版本，让调用方按缺失报错。
        self.assertEqual(
            P._parse_wtg_filename(r"C:\x\WT6250D220_A.4.wtg"),
            ("WT6250D220_A.4", ""))

    def test_summary_exposes_cp_version(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        _write(os.path.join(input_dir, "功率曲线",
                            "WT5000D220_A.4-Cp0.409.wtg"),
               '<WindTurbineGenerator Description="WT5000D220 (5000 kW)" />\n')
        summary = P.summarize_project_work_dir(tmp)
        self.assertEqual(summary["turbine_type"], "WT5000D220")
        self.assertEqual(summary["cp_version"], "A.4-Cp0.409")
        self.assertEqual(summary["missing_turbine_files"], ["thrust"])


class PowerCurveSlotAcceptsOnlyWtgTests(unittest.TestCase):
    """功率曲线槽只认 .wtg；同名 txt 源表不得变出第二行。

    2026-12-07 内网：项目里同时放 `WT10000D230CS_A.5-Cp0.429.wtg` 与同名 `.txt`
    （TXT→WTG 的源表）。旧 `_is_power_curve` 按名字含 功率/power/cp 把 txt 也收进
    功率曲线槽，工作簿于是生成两行同机型/同版本；txt 行没有 XML AirDensity，
    回落默认 1.225，validate 报「空气密度 1.225 出现 2 次」。界面提示「同名机型」
    让人以为是库内已有同名机型，实际与数据库无关。
    """

    _WTG = ('<WindTurbineGenerator Description="WT10000D230CS (10000 kW)">\n'
            '<PerformanceTable AirDensity="1.225">\n'
            '  <DataPoint WindSpeed="3" PowerOutput="100" ThrustCoEfficient="0.9"/>\n'
            '</PerformanceTable>\n</WindTurbineGenerator>\n')

    def test_same_named_txt_source_is_not_a_second_curve(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        curve_dir = os.path.join(input_dir, "功率曲线")
        _write(os.path.join(curve_dir, "WT10000D230CS_A.5-Cp0.429.wtg"), self._WTG)
        _write(os.path.join(curve_dir, "WT10000D230CS_A.5-Cp0.429.txt"),
               "3 100 0.9\n")
        summary = P.summarize_project_work_dir(tmp)
        self.assertEqual(
            [os.path.basename(item["wtg"]) for item in summary["turbine_curves"]],
            ["WT10000D230CS_A.5-Cp0.429.wtg"])
        self.assertTrue(summary["turbine_curve"].lower().endswith(".wtg"))
        self.assertNotIn("power", summary["missing_turbine_files"])

    def test_txt_curve_source_still_excluded_from_coordinate_scan(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        _write(os.path.join(input_dir, "功率曲线", "WT10000D230CS_A.5-Cp0.429.txt"),
               "3 100 0.9\n")
        coord_dir = os.path.join(input_dir, "01-测风塔及机位点坐标")
        _write(os.path.join(coord_dir, "JWD_Project 43.txt"),
               "JWD1 43555697.968 5133880.894 125\n")
        res = P.parse_project_work_dir(tmp)
        self.assertIsNotNone(res)
        self.assertEqual(res["runtime_config"].get("turbineIds"), ["JWD1"])


class WtgThrustDetectionTests(unittest.TestCase):
    """.wtg 内含 ThrustCoEfficient 时不应再报「缺推力曲线」。

    数据层「新建风机类型」（mup_turbine_import）从同一份 .wtg 解析功率+推力；
    预览/Excel 的推力槽曾只认独立推力文件，导致真实项目误报缺失。
    """

    _WTG_WITH_THRUST = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<WindTurbineType Name="WT6250D220_A.4-Cp0.429">\n'
        '  <DataPoint WindSpeed="3.0" PowerOutput="98.0" ThrustCoEfficient="0.964" />\n'
        '  <DataPoint WindSpeed="4.0" PowerOutput="210.0" ThrustCoEfficient="0.921" />\n'
        '</WindTurbineType>\n')

    _WTG_POWER_ONLY = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<WindTurbineType Name="WT6250D220_A.4-Cp0.429">\n'
        '  <DataPoint WindSpeed="3.0" PowerOutput="98.0" />\n'
        '</WindTurbineType>\n')

    def _project_with_wtg(self, payload):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        _write(os.path.join(input_dir, "功率曲线",
                            "WT6250D220_A.4-Cp0.429.wtg"), payload)
        return tmp

    def test_thrust_from_wtg_clears_missing_warning(self):
        tmp = self._project_with_wtg(self._WTG_WITH_THRUST)
        summary = P.summarize_project_work_dir(tmp)
        self.assertTrue(summary["thrust_curve_from_wtg"])
        self.assertEqual(summary["thrust_curve"], "")
        self.assertEqual(summary["missing_turbine_files"], [])

    def test_power_only_wtg_still_reports_missing_thrust(self):
        tmp = self._project_with_wtg(self._WTG_POWER_ONLY)
        summary = P.summarize_project_work_dir(tmp)
        self.assertFalse(summary["thrust_curve_from_wtg"])
        self.assertEqual(summary["missing_turbine_files"], ["thrust"])

    def test_any_wtg_with_thrust_clears_missing_across_multiple_files(self):
        """多份 .wtg：首份无推力、后一份有推力时不得误报缺推力（2026-12-07）。

        项目常同时保留旧功率曲线和新建的功率+推力曲线。首份是否含 Ct 不能代表
        整个项目；预览/missingTurbineFiles 必须与生成器一样按全部 .wtg 聚合。
        """
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        _write(os.path.join(input_dir, "功率曲线", "A_old_power.wtg"),
               self._WTG_POWER_ONLY)
        _write(os.path.join(input_dir, "功率曲线", "B_new_full.wtg"),
               self._WTG_WITH_THRUST)
        summary = P.summarize_project_work_dir(tmp)
        # 首份（排序第一）确实无推力，说明用例真的覆盖了聚合口
        self.assertEqual(os.path.basename(summary["turbine_curve"]),
                         "A_old_power.wtg")
        self.assertTrue(summary["thrust_curve_from_wtg"])
        self.assertEqual(summary["missing_turbine_files"], [])
        self.assertEqual(
            [(os.path.basename(c["wtg"]), c["has_thrust"])
             for c in summary["turbine_curves"]],
            [("A_old_power.wtg", False), ("B_new_full.wtg", True)])

    def test_separate_thrust_file_kept_as_slot(self):
        tmp = self._project_with_wtg(self._WTG_WITH_THRUST)
        input_dir = os.path.join(tmp, "03-WT输入")
        _write(os.path.join(input_dir, "功率曲线", "推力曲线.txt"),
               "3.0 0.964\n4.0 0.921\n")
        summary = P.summarize_project_work_dir(tmp)
        self.assertTrue(summary["thrust_curve_from_wtg"])
        self.assertEqual(os.path.basename(summary["thrust_curve"]),
                         "推力曲线.txt")
        self.assertEqual(summary["missing_turbine_files"], [])

    def test_wtg_has_thrust_spelling_and_guard(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = os.path.join(input_dir, "功率曲线", "a.wtg")
        _write(path, self._WTG_WITH_THRUST)
        self.assertTrue(P._wtg_has_thrust(path))
        # 空标签（无数字）不得误判
        _write(path, '<DataPoint WindSpeed="3.0" ThrustCoEfficient="" />\n')
        self.assertFalse(P._wtg_has_thrust(path))
        self.assertFalse(P._wtg_has_thrust(""))

    def test_wtg_thrust_leading_dot_value(self):
        """另一类导出的数值写作 .964（省略前导 0），此前正则判为“没有推力”。"""
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = os.path.join(input_dir, "功率曲线", "a.wtg")
        _write(path, '<?xml version="1.0"?>\n'
                     '<WindTurbineGenerator><DataTable>'
                     '<DataPoint WindSpeed="3.0" PowerOutput="98" '
                     'ThrustCoEfficient=".964" />'
                     '</DataTable></WindTurbineGenerator>\n')
        self.assertTrue(P._wtg_has_thrust(path))

    def test_wtg_thrust_as_child_element(self):
        """推力系数也可能是 DataPoint 的子元素，而不是属性。"""
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = os.path.join(input_dir, "功率曲线", "a.wtg")
        _write(path, '<?xml version="1.0"?>\n'
                     '<WindTurbineGenerator><DataPoint WindSpeed="3.0" '
                     'PowerOutput="98"><ThrustCoefficient>0.964'
                     '</ThrustCoefficient></DataPoint></WindTurbineGenerator>\n')
        self.assertTrue(P._wtg_has_thrust(path))

    def test_wtg_thrust_non_numeric_still_false(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = os.path.join(input_dir, "功率曲线", "a.wtg")
        _write(path, '<?xml version="1.0"?>\n'
                     '<WindTurbineGenerator><DataPoint WindSpeed="3.0" '
                     'PowerOutput="98"><ThrustCoefficient>N/A'
                     '</ThrustCoefficient></DataPoint></WindTurbineGenerator>\n')
        self.assertFalse(P._wtg_has_thrust(path))


class WtgDensityAndHeightTests(unittest.TestCase):
    """内网 .wtg 的曲线密度与 SuggestedHeights 必须进入项目摘要。"""

    _WTG = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<WindTurbineGenerator Description="6.2 MW / D220m" '
        'ManufacturerName="CRRC" RotorDiameter="220.0">\n'
        '  <SuggestedHeights><Height>125.0</Height></SuggestedHeights>\n'
        '  <PerformanceTable AirDensity="1.225">\n'
        '    <DataTable>\n'
        '      <DataPoint WindSpeed="3.0" PowerOutput="98.0" '
        'ThrustCoEfficient="0.964"/>\n'
        '    </DataTable>\n'
        '  </PerformanceTable>\n'
        '</WindTurbineGenerator>\n'
    )

    def _project_with_wtg(self):
        tmp, input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = os.path.join(input_dir, "功率曲线",
                            "WT5000D220CS_A.4-Cp0.429.wtg")
        _write(path, self._WTG)
        return tmp, input_dir, path

    def test_parse_wtg_meta_reads_density_and_suggested_height(self):
        _tmp, _input_dir, path = self._project_with_wtg()
        meta = P._parse_wtg_meta(path)
        self.assertEqual(meta.get("airDensity"), "1.225")
        self.assertEqual(meta.get("hubHeight"), "125.0")

    def test_summary_exposes_wtg_density_and_hub_height(self):
        tmp, _input_dir, _path = self._project_with_wtg()
        summary = P.summarize_project_work_dir(tmp)
        self.assertEqual(summary["turbine_type"], "WT5000D220CS")
        self.assertEqual(summary["cp_version"], "A.4-Cp0.429")
        self.assertEqual(summary["turbine_air_density"], "1.225")
        self.assertEqual(summary["turbine_hub_height"], "125.0")

    def test_mastdata_keyword_accepts_intranet_weather_dir(self):
        tmp, input_dir, _path = self._project_with_wtg()
        mast_dir = os.path.join(input_dir, "测风数据", "C1")
        os.makedirs(mast_dir, exist_ok=True)
        _write(os.path.join(mast_dir, "C1-tim.txt"), "")
        self.assertTrue(P._is_mastdata("测风数据"))
        summary = P.summarize_project_work_dir(tmp)
        self.assertEqual(summary["mast_ids"], ["C1"])
        self.assertEqual([item["mastName"] for item in summary["mast_data"]],
                         ["C1"])
        self.assertTrue(summary["mast_data"][0]["tim"].endswith("C1-tim.txt"))


class LegacyEncodingToleranceTests(unittest.TestCase):
    """项目文本可能是中文 Windows 的 GBK：按实际编码读取，不能静默吞字。

    旧实现统一 `encoding="utf-8", errors="ignore"`：GBK 中文被吞成空/半截，
    既不报错也读不对（例如 .wtg 的 Description、CFT 信息里的中文）。
    """

    def test_cft_info_gbk_is_decoded(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = os.path.join(tmp, "CFT信息.txt")
        with open(path, "wb") as f:
            f.write("# 测风塔坐标\r\nC1831 129.7 46.3 101 125\r\n".encode("gb18030"))
        entries = P._parse_cft_info_file(path)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["mastName"], "C1831")
        self.assertEqual(entries[0]["hubHeight"], "125")

    def test_wtg_meta_gbk_description_is_decoded(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = os.path.join(tmp, "a.wtg")
        with open(path, "wb") as f:
            f.write(('<?xml version="1.0"?>\n'
                     '<WindTurbineGenerator Description="华润Ⅰ类" '
                     'ManufacturerName="某厂商" RotorDiameter="220" />\n')
                    .encode("gb18030"))
        meta = P._parse_wtg_meta(path)
        self.assertEqual(meta.get("description"), "华润Ⅰ类")
        self.assertEqual(meta.get("manufacturer"), "某厂商")
        self.assertEqual(meta.get("rotorDiameter"), "220")


if __name__ == "__main__":
    unittest.main()
