# encoding: utf-8
"""队列「输入就绪」预检（chain_manifest.dependsOn / readyProbe）契约测试。

全程 mock：`query_rows` 是注入的假读通道，**不连库、不起 GUI、不触 HASP**。
覆盖三问：缺前置时是否一次报全（不是首个即停）、齐备时是否放行、SQL 形状是否只读且可归因。
"""
import json
import os
import unittest
import importlib.util
from unittest.mock import MagicMock, patch

import mup_section_readiness as sr

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST_PATH = os.path.join(BASE_DIR, "chain_manifest.json")

ALL_KEYS = ["terrain", "project", "weather", "turbine", "element", "cfd",
            "comprehensive", "export_result"]


def _fake_rows(count=1, fail=False):
    """假只读读通道：每条探针都回一个计数；fail=True 模拟 sqlcmd 不可达。"""
    calls = []

    def _query_rows(db, sql):
        calls.append(sql)
        if fail:
            raise RuntimeError("sqlcmd not found")
        return [[str(count)]]
    _query_rows.calls = calls
    return _query_rows


def _rows_by_marker(mapping, default=1):
    """按 SQL 里的表名/判别值给不同计数，用于构造「只缺某一两块」的场景。"""
    def _query_rows(db, sql):
        for needle, value in mapping.items():
            if needle in sql:
                return [[str(value)]]
        return [[str(default)]]
    return _query_rows


class TestProbeRegistry(unittest.TestCase):
    """探针表自身的形状：只读、可归因、站点名转义。"""

    def test_every_probe_sql_is_read_only_select_count(self):
        for name, spec in sorted(sr.PROBES.items()):
            if spec["sql"] is None:
                continue
            sql = sr._render_sql(spec, "'DEMO'")
            # P0-1 的限功率探针与大风场输入探针返回 0/1/2 只读指示位，其余探针仍返回计数。
            if name == "curtailment_constraint_rows":
                scalar_prefix = "SELECT ISNULL(MAX(STATE), 0)"
            elif name == "largepark_inputs_rows":
                scalar_prefix = "SELECT CASE"
            else:
                scalar_prefix = "SELECT COUNT(*)"
            self.assertTrue(sql.upper().startswith(scalar_prefix),
                            "{} 不是只读标量查询：{}".format(name, sql))
            # 写语句按词边界匹配（2026-11-08）：ExecutionStatus 列名里就含 EXEC 子串，
            # 裸子串检查会误伤引用该列的合法只读探针（cfd_outputs_rows）；词边界仍拦得住
            # 真正的写语句。";--" 是注释截断形状，保持子串检查。
            for forbidden in ("INSERT", "UPDATE", "DELETE", "DROP", "EXEC", "MERGE"):
                self.assertNotRegex(sql.upper(), r"\b" + forbidden + r"\b",
                                    "{} 的探针含写语句 {}".format(name, forbidden))
            self.assertNotIn(";--", sql.upper(),
                             "{} 的探针含注释截断 {}".format(name, ";--"))

    def test_site_name_literal_is_escaped(self):
        """站点名里的单引号必须翻倍：预检的 SQL 由用户可控的目录名拼出来。"""
        sql = sr._render_sql(sr.PROBES["site_case_rows"], "O'Brien")
        self.assertIn("Name=N'O''Brien'", sql)
        self.assertNotIn("Name=N'O'Brien'", sql)

    def test_literal_is_n_prefixed(self):
        """纯 ASCII 字面量带 N 前缀（P3-1 上游修法）：形状 `N'X'`。"""
        self.assertEqual(sr._literal("DEMO"), "N'DEMO'")
        self.assertEqual(sr._literal("O'Brien"), "N'O''Brien'")
        self.assertEqual(sr._literal(None), "N''")

    def test_literal_non_ascii_goes_hex(self):
        """R1：非 ASCII 名走 CONVERT(nvarchar(max), 0x<UTF-16LE hex>)，不再产 N'…'。

        N 前缀只保住服务端编译期不转码，保不住 sqlcmd 进程侧按控制台代码页（CP936）
        重解码批次文本——N'中文站' 到服务端前就已不是原值（见 mup_site_import._sql_text
        实测记录）。hex 是纯 ASCII，与代码页无关；形状钉死 + hex 可逆向解回原名。
        """
        self.assertEqual(sr._literal("样例站"),
                         "CONVERT(nvarchar(max), 0x37688B4FD97A)")
        # hex 主体可逆向解回原字面量（不是随手不可读的哈希形状）
        self.assertEqual(
            bytes.fromhex("37688B4FD97A").decode("utf-16-le"), "样例站")
        # 渲染后的探针 SQL 是纯 ASCII：CP936 通道不再可能改写任何字节
        sql = sr._render_sql(sr.PROBES["site_case_rows"], "样例站")
        self.assertTrue(all(ord(ch) < 128 for ch in sql), sql)

    def test_resolve_site_id_queries_with_n_prefix(self):
        """站点解析也走同一个字面量收口：非 ASCII 名走 hex，ASCII 名保持 N'…' 形状。"""
        seen = []

        def _rows(db, sql):
            seen.append(sql)
            return [["276b9616-0000-0000-0000-000000000000"]]
        self.assertEqual(
            sr.resolve_site_id(_rows, "MUPLocalDb", "样例站"),
            "276b9616-0000-0000-0000-000000000000")
        self.assertIn("SELECT TOP 1 Id FROM dbo.Sites WHERE Name="
                      "CONVERT(nvarchar(max), 0x37688B4FD97A);", seen[0])
        seen.clear()
        sr.resolve_site_id(_rows, "MUPLocalDb", "DEMO")
        self.assertIn("WHERE Name=N'DEMO'", seen[0])

    def test_non_ascii_site_name_literal_survives_code_page(self):
        """非 ASCII 站点名必须走 hex 字面量：不再产生任何会被代码页转码的引号文本。

        本机 MUPLocalDb 排序规则 SQL_Latin1_General_CP1_CI_AS（代码页 1252）放不下中文，
        varchar 字面量塌成 '?' ⇒ 探针恒 0；而 N'…' 字面量在 CP936 stdin 通道上同样丢码
        （批次文本被 sqlcmd 按 GBK 重解码）。hex 形式让整条 SQL 只含 ASCII 字节。
        """
        sql = sr._render_sql(sr.PROBES["site_case_rows"], "样例站")
        self.assertIn("WHERE Name=CONVERT(nvarchar(max), 0x37688B4FD97A)", sql)
        self.assertNotRegex(sql, r"'[^'\n]*[^\x00-\x7f][^'\n]*'")
        # 渲染后的站点子查询同样走 hex（{site_sub} 内联的也是 _literal 的产物）。
        self.assertIn("(SELECT Id FROM dbo.Sites WHERE Name="
                      "CONVERT(nvarchar(max), 0x37688B4FD97A))", sql)

    def test_cfd_mount_probe_shape(self):
        """cfd 的地形挂载探针就是任务点名的那条 JOIN（Case_EnvironmentDatas×EnvironmentData）。"""
        sql = sr._render_sql(sr.PROBES["terrain_mounted"], "DEMO")
        self.assertIn("dbo.Case_EnvironmentDatas", sql)
        self.assertIn("dbo.EnvironmentData", sql)
        self.assertIn("MTDSiteOrographyData", sql)
        self.assertIn("SELECT Id FROM dbo.Sites WHERE Name=N'DEMO'", sql)

    def test_terrain_geodata_probe_excludes_shipped_ogc_catalogue(self):
        """`terrain_geodata_rows` 只数用户 tif 行（MTDGeoDataFile），不数发行目录行。

        GeoData 里 `MTDGeoDataOGC` 是随软件发行的官方地形目录（本机 11 行，与 OgcStream
        一一对应），骨架库保留它们。全库 `SELECT COUNT(*) FROM dbo.GeoData` 于是恒 ≥11：
        tif 写者一行没写也判 ready（假绿）。判据必须落在写者真正产出的那一类行上。
        """
        spec = sr.PROBES["terrain_geodata_rows"]
        sql = sr._render_sql(spec, "DEMO")
        self.assertIn("Discriminator='MTDGeoDataFile'", sql)
        self.assertNotIn("MTDGeoDataOGC", sql)
        # 不带 WHERE 的全库计数就是这个缺陷本身
        self.assertNotEqual(sql.strip().rstrip(";"), "SELECT COUNT(*) FROM dbo.GeoData")

    def test_environment_data_roughness_is_site_scoped_not_case_scoped(self):
        """EnvironmentData.Parent_Id 指向 Sites.Id（mup_terrain_import 同口径），别错接 Cases。"""
        sql = sr._render_sql(sr.PROBES["roughness_mounted"], "DEMO")
        self.assertIn("e.Parent_Id=(SELECT Id FROM dbo.Sites", sql)
        self.assertNotIn("JOIN dbo.Cases c ON c.Id=e.Parent_Id", sql)

    def test_roughness_mounted_probe_counts_base_class_rows(self):
        """P1-1：文件型基类行 MTDSiteRoughnessData 也是挂载行，探针不能只认 WithDatabase。

        旧口径 `e.Discriminator='MTDSiteRoughnessDataWithDatabase'` 会把文件型源落下的
        基类行判成 missing（链步骤假失败）。判据必须两族一起数
        （族表唯一口径 = mup_environment_library.ROUGHNESS_ENV_DISCRIMINATORS）。
        """
        spec = sr.PROBES["roughness_mounted"]
        sql = sr._render_sql(spec, "DEMO")
        self.assertIn("Discriminator IN (", sql)
        self.assertIn("'MTDSiteRoughnessData'", sql)
        self.assertIn("'MTDSiteRoughnessDataWithDatabase'", sql)
        self.assertNotIn("Discriminator='MTDSiteRoughnessDataWithDatabase'", sql)
        # 标题同步：只写子类会误导人
        self.assertIn("MTDSiteRoughnessData", spec["label"])

    def test_roughness_mounted_ready_when_only_base_class_row_exists(self):
        """库里只有一行 MTDSiteRoughnessData（文件型基类）时，探针判 ready 而不是 missing。"""
        def _rows(db, sql):
            if ("Discriminator IN ('MTDSiteRoughnessData',"
                    "'MTDSiteRoughnessDataWithDatabase')") in sql:
                return [["1"]]
            # 旧口径（只认带对照表子类）：基类行查不到 ⇒ 假 missing
            if "MTDSiteRoughnessDataWithDatabase" in sql:
                return [["0"]]
            return [["1"]]
        results = sr.run_probe(_rows, "MUPLocalDb", "roughness_mounted", "DEMO")
        self.assertEqual(results[0]["status"], sr.STATUS_READY)

    def test_cfd_outputs_invariant_probe_shape(self):
        """cfd_outputs_rows（2026-11-08 CFD UI 复盘 §4.2）：全有全无指示位的只读 SQL 形状。

        判的是「站点每个 CFD 对象恰 1 行 CFDOutputs + 1 行 PostCFDOutputs」；
        缺行/多行的对象让 NOT EXISTS 失配 ⇒ count=0 ⇒ missing。

        2026-11-19（顺序依赖波 T2）：**删掉 ExecutionStatus=0 条件**——已真实算过的
        站点（DEMO 实测 16 个 CFD 的 ExecutionStatus=2）是合法形态，旧判据会把它判成
        违规，接进链级写后探针会把「跑到已有产物的站」判失败。状态分布另由
        `cfd_computed_objects` 单独报。
        """
        spec = sr.PROBES["cfd_outputs_rows"]
        self.assertEqual(spec["scope"], "site")
        self.assertEqual(spec["owner"], "cfd")
        self.assertFalse(spec["soft"])
        sql = sr._render_sql(spec, "DEMO")
        self.assertTrue(sql.upper().startswith("SELECT COUNT(*)"))
        self.assertIn("dbo.CFDOutputs o WHERE o.CFD_Id=cf.Id)<>1", sql)
        self.assertIn("dbo.PostCFDOutputs p WHERE p.CFD_Id=cf.Id)<>1", sql)
        self.assertNotIn("ExecutionStatus", sql)
        self.assertIn("DASCFDObject", sql)
        # 站点子查询两处（EXISTS/NOT EXISTS）都内联同一个 {site_sub} 展开
        self.assertEqual(sql.count("SELECT Id FROM dbo.Sites WHERE Name=N'DEMO'"), 2)
        for forbidden in ("INSERT", "UPDATE", "DELETE", "DROP", "EXEC", "MERGE", ";--"):
            if forbidden == ";--":
                self.assertNotIn(forbidden, sql.upper(), sql)
            else:
                # 词边界匹配：ExecutionStatus 列名含 EXEC 子串，裸子串会误报（同全表守卫）
                self.assertNotRegex(sql.upper(), r"\b" + forbidden + r"\b", sql)

    def test_cfd_outputs_probe_count_semantics(self):
        """count=1 → ready（不变量全站成立）；count=0 → missing（fail-closed，含缺行/多行/非 0）。"""
        ready = sr.run_probe(lambda db, sql: [["1"]], "MUPLocalDb",
                             "cfd_outputs_rows", "DEMO")[0]
        self.assertEqual(ready["status"], sr.STATUS_READY)
        self.assertEqual(ready["count"], 1)
        missing = sr.run_probe(lambda db, sql: [["0"]], "MUPLocalDb",
                               "cfd_outputs_rows", "DEMO")[0]
        self.assertEqual(missing["status"], sr.STATUS_MISSING)
        self.assertFalse(missing["soft"])
        # boundary 必须把「count=0 = 无对象或有违规对象」讲清，不许让人把 0 读成「没有 CFD」
        self.assertIn("缺行", missing["boundary"])

    def test_cfd_outputs_probe_failure_and_missing_site_are_unknown(self):
        def _boom(db, sql):
            raise RuntimeError("sqlcmd not found")
        results = sr.run_probe(_boom, "MUPLocalDb", "cfd_outputs_rows", "DEMO")
        self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN)
        results = sr.run_probe(lambda db, sql: [["1"]], "MUPLocalDb",
                               "cfd_outputs_rows", "")
        self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN)

    def test_composite_probe_runs_every_member(self):
        rows = _fake_rows()
        results = sr.run_probe(rows, "MUPLocalDb", "cfd_preconditions", "DEMO")
        self.assertEqual(len(results), len(sr.COMPOSITE_PROBES["cfd_preconditions"]))
        self.assertTrue(all(r["status"] == sr.STATUS_READY for r in results))

    def test_unknown_probe_name_is_unknown_not_missing(self):
        results = sr.run_probe(_fake_rows(), "MUPLocalDb", "no_such_probe", "DEMO")
        self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN)

    def test_non_count_return_is_unknown_not_missing(self):
        def _bad(db, sql):
            return [["not-a-number"]]
        results = sr.run_probe(_bad, "MUPLocalDb", "terrain_mounted", "DEMO")
        self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN)

    def test_empty_result_set_is_unknown_not_missing(self):
        """读通道一行都没回 = 判不了；「查到了并且是 0」才是 missing。"""
        results = sr.run_probe(lambda db, sql: [], "MUPLocalDb",
                               "terrain_mounted", "DEMO")
        self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN)

    def test_site_scoped_probe_without_site_name_is_unknown(self):
        results = sr.run_probe(_fake_rows(), "MUPLocalDb", "site_case_rows", "")
        self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN)


class TestAnalysisScopedProbeParams(unittest.TestCase):
    """2026-11-10：限功率 / 大风场的写后探针是**综合作用域**的（按综合名问，不按站点）。

    两条判据都挂在 WRAAnalysis 上，不能拿 scope="site"（多站点工作簿里 default_site=None
    会把它们全打成 unknown），也不能拿 scope="global"（「任何综合有规则」不等于「这一张
    综合有规则」）。契约：scope="params" + params_required=("analysis",)，SQL 用
    {analysis} 占位、由调用方给行上的综合名；缺参一律 unknown，绝不报成「缺对象」。
    """

    def test_curtailment_probe_declares_the_analysis_param(self):
        spec = sr.PROBES["curtailment_constraint_rows"]
        self.assertEqual(spec["scope"], "params")
        self.assertEqual(spec["params_required"], ("analysis",))
        self.assertEqual(spec["owner"], "turbine")
        self.assertFalse(spec["soft"])
        sql = sr._render_sql(spec, None, {"analysis": "COMP1"})
        self.assertTrue(sql.upper().startswith("SELECT ISNULL(MAX(STATE), 0)"),
                        "限功率探针必须返回 0/1/2 指示位而非 UNION 行数")
        self.assertIn("dbo.CurtailmentConstraints", sql)
        self.assertIn("MTDCurtailmentConstraint", sql)
        # 选择器三形（综合名/序号/GUID）都认：写者按这三形解析，探针不能只认名字，
        # 否则 Excel 里填序号/GUID 时写成功了却被判 missing（假停链）。
        self.assertIn("Name=N'COMP1'", sql)
        self.assertIn("CONVERT(nvarchar(36), Id)=N'COMP1'", sql)
        self.assertIn("CONVERT(nvarchar(36), SynthesisNumber)=N'COMP1'", sql)
        self.assertNotIn("{analysis}", sql)
        # 综合作用域：不经站点子查询（站点名在这条判据里不参与）
        self.assertNotIn("dbo.Sites", sql)

    def test_curtailment_probe_without_params_is_unknown_not_missing(self):
        for params in (None, {}, {"analysis": ""}):
            results = sr.run_probe(_fake_rows(), "MUPLocalDb",
                                   "curtailment_constraint_rows", None, params=params)
            self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN, params)
            self.assertIn("analysis", results[0]["boundary"])

    def test_curtailment_probe_counts_rows_under_that_analysis(self):
        """P0-1：写后探针的计数是 0/1/2 指示位，不再把「规则数」误当 ready。"""
        seen: list = []

        def _rows(db, sql):
            seen.append(sql)
            return [["1"]]

        results = sr.run_probe(_rows, "MUPLocalDb", "curtailment_constraint_rows", None,
                               params={"analysis": "综合1"})
        self.assertEqual(results[0]["status"], sr.STATUS_READY)
        self.assertEqual(results[0]["count"], 1)
        self.assertIn("Global_ComputeCurtailment=1", seen[0])
        # 非 ASCII 综合名与站点名同款收口：hex 字面量，CP936 通道不改写
        self.assertIn("CONVERT(nvarchar(max), 0x", seen[0])
        self.assertTrue(all(ord(ch) < 128 for ch in seen[0]), seen[0])

    def test_largepark_composite_has_hard_switch_and_input_probe(self):
        self.assertEqual(sr.COMPOSITE_PROBES["largepark_wake_rows"],
                         ["largepark_parameters_rows", "largepark_inputs_rows"])
        switch = sr.PROBES["largepark_parameters_rows"]
        inputs = sr.PROBES["largepark_inputs_rows"]
        self.assertFalse(switch["soft"], "开关项是写后硬判：Wake_LargeParkComputation 要为 1")
        self.assertFalse(inputs["soft"], "大风场输入是硬判：激活后缺推力曲线/多边形即硬缺失")
        self.assertEqual(switch["owner"], "comprehensive")
        sql = sr._render_sql(inputs, None, {"analysis": "COMP1"})
        self.assertIn("dbo.Files", sql)
        self.assertIn("MTDWRAAnalysisLargeParkFile", sql)
        self.assertIn("dbo.WRAAnalysisLargeParkConfiguration", sql)
        self.assertIn("LargeParkThrustCurve_Id", sql)
        self.assertIn("Name=N'COMP1'", sql)
        self.assertNotIn("{analysis", sql, "占位符必须全部展开")

    def test_largepark_composite_reports_both_members(self):
        """开关=1、输入指示位=2 → 一项 ready、一项 missing（硬缺），两项都报出来。"""
        def _rows(db, sql):
            return [["2" if "LargeParkThrustCurve_Id" in sql else "1"]]

        results = sr.run_probe(_rows, "MUPLocalDb", "largepark_wake_rows", None,
                               params={"analysis": "COMP1"})
        self.assertEqual([hit["probe"] for hit in results],
                         ["largepark_parameters_rows", "largepark_inputs_rows"])
        self.assertEqual([hit["status"] for hit in results],
                         [sr.STATUS_READY, sr.STATUS_MISSING])
        self.assertFalse(results[1]["soft"])

    def test_composite_reports_second_member_when_first_is_hard_missing(self):
        """复合探针逐项全跑：第一项硬缺（开关=0）也必须把第二项报出来。

        回归：实现若改成「首个即停」（break/return），这条会红——而预检恰恰要在
        一次报告里看全两项，否则修好开关后还得再跑一遍才发现大风场输入也缺。
        """
        def _rows(db, sql):
            return [["0"]]

        results = sr.run_probe(_rows, "MUPLocalDb", "largepark_wake_rows", None,
                               params={"analysis": "COMP1"})
        self.assertEqual([hit["probe"] for hit in results],
                         ["largepark_parameters_rows", "largepark_inputs_rows"])
        self.assertEqual([hit["status"] for hit in results],
                         [sr.STATUS_MISSING, sr.STATUS_READY])
        self.assertFalse(results[0]["soft"], "开关项是硬判")

    def test_composite_continues_after_first_member_raises(self):
        """第一项查询抛异常 → 该项 unknown，第二项照常报（不是整条探针作废）。"""
        def _rows(db, sql):
            if "LargeParkThrustCurve_Id" not in sql and "dbo.WRAAnalysisParameters" in sql:
                raise RuntimeError("查询失败")
            return [["1"]]

        results = sr.run_probe(_rows, "MUPLocalDb", "largepark_wake_rows", None,
                               params={"analysis": "COMP1"})
        self.assertEqual([hit["status"] for hit in results],
                         [sr.STATUS_UNKNOWN, sr.STATUS_READY])

    def test_composite_without_params_is_unknown_not_blocking(self):
        """预检等无行级上下文的调用面：两项都 unknown（advisory），不许 blocking。"""
        results = sr.run_probe(_fake_rows(), "MUPLocalDb", "largepark_wake_rows", None)
        self.assertEqual([hit["status"] for hit in results],
                         [sr.STATUS_UNKNOWN, sr.STATUS_UNKNOWN])


class TestLargeParkInputsStatus(unittest.TestCase):
    def test_inputs_status_states(self):
        spec = {"label": "综合大风场激活输入", "owner": "comprehensive", "boundary": ""}
        r0 = sr._largepark_inputs_status(0, spec, "SQL")
        self.assertEqual(r0["status"], sr.STATUS_READY)
        self.assertEqual(r0["count"], 0)

        r1 = sr._largepark_inputs_status(1, spec, "SQL")
        self.assertEqual(r1["status"], sr.STATUS_READY)
        self.assertEqual(r1["count"], 1)

        r2 = sr._largepark_inputs_status(2, spec, "SQL")
        self.assertEqual(r2["status"], sr.STATUS_MISSING)
        self.assertEqual(r2["count"], 2)

        r3 = sr._largepark_inputs_status(3, spec, "SQL")
        self.assertEqual(r3["status"], sr.STATUS_UNKNOWN)
        self.assertEqual(r3["count"], 3)


class TestPreflightQueueSemantics(unittest.TestCase):
    """队列序语义：前置会在本队列更早跑就不重复拦；齐备放行；缺块一次报全。"""

    def setUp(self):
        with open(MANIFEST_PATH, encoding="utf-8") as fh:
            self.manifest = json.load(fh)
        self.titles = {key: str((spec or {}).get("title") or key)
                       for key, spec in self.manifest["sections"].items()}

    def _preflight(self, keys, rows, site="DEMO"):
        return sr.preflight_sections(self.manifest, keys, "MUPLocalDb", site,
                                     rows, titles=self.titles)

    def test_all_ready_full_chain_does_not_block(self):
        blocking, _adv = self._preflight(ALL_KEYS, _fake_rows(3))
        self.assertEqual(blocking, [])

    def test_manifest_probe_names_all_resolve(self):
        """清单里声明的探针名必须在注册表里（防止 manifest 与代码漂移）。"""
        for key, spec in sorted(self.manifest["sections"].items()):
            for field in ("readyProbe", "outputProbe"):
                name = str(spec.get(field) or "none")
                known = name in sr.PROBES or name in sr.COMPOSITE_PROBES
                self.assertTrue(known, "板块 {} 的 {}={} 无定义".format(key, field, name))
            for dep in spec.get("dependsOn") or []:
                self.assertIn(dep, self.manifest["sections"],
                              "板块 {} 的 dependsOn 含未知板块 {}".format(key, dep))

    def test_site_creation_is_the_chain_root_with_no_db_predecessor(self):
        """建站（project）是链根：空 dbo.GeoData 的副本库里也必须允许它起跑。

        域中心/半径来自工程目录里的地形文件（文件面，`_datalayer_site_domain_defaults`），
        不是 `dbo.GeoData` 行。把 terrain 声明成 project 的 DB 前置会在干净副本库上误拦
        「新建工程项目」——预检只能提前报真缺块，不许凭空造一道门。
        """
        self.assertEqual(self.manifest["sections"]["project"]["dependsOn"], [])
        blocking, _adv = self._preflight(["project"], _rows_by_marker({"dbo.GeoData": 0}))
        self.assertEqual(blocking, [])

    def test_missing_dependency_reports_every_gap_not_just_first(self):
        """只跑 cfd/comprehensive，且库里只有站点：必须一次报出地形/绘图/元素/风机/气象多块。

        地形这一问的探针名是 `terrain_mounted`（P1 #3）：terrain 板块的 outputProbe 从
        「全库 dbo.GeoData 行」改成「站点地形挂载三行」——写者 `--mount-stream` 只写挂载
        三行、**不写 dbo.GeoData**，拿全库 GeoData 计数当 terrain 的产物断言会在
        GeoData 被清空的副本库上把写者自己的成功写成失败。`terrain_geodata_rows` 仍
        注册在探针表里（「地形库有没有 GeoData」是另一个合法问句），由
        `test_...terrain_geodata_rows...` 那组直调 run_probe 的用例守住。
        """
        rows = _rows_by_marker({"dbo.GeoData": 0, "dbo.WTType": 0,
                               "dbo.Elements": 0, "dbo.Climatologies": 0,
                               "MTDSiteOrographyData": 0, "dbo.Cases": 1})
        blocking, _adv = self._preflight(["cfd", "comprehensive"], rows)
        self.assertTrue(blocking, "缺前置却一项都没报")
        names = {item["probe"] for item in blocking}
        # terrain 的缺省 outputProbe 是站点作用域的 terrain_mounted；
        # terrain_geodata_rows 仍注册给 --tif 通路（按行来源分流），不能删除。
        self.assertIn("terrain_mounted", sr.PROBES)
        self.assertIn("terrain_geodata_rows", sr.PROBES)
        self.assertIn("terrain_mounted", names)
        self.assertIn("turbine_type_rows", names)
        self.assertIn("element_point_rows", names)
        self.assertIn("weather_climatology_rows", names)
        # 一次报全：blocking 项数必须大于 1（首个即停的老毛病就在这里被抓）
        self.assertGreater(len(blocking), 4)
        sections = {item["section"] for item in blocking}
        self.assertEqual(sections, {"cfd", "comprehensive"})
        # 同一 (板块, 探针) 只报一条：cfd 的 dependsOn 含 terrain、readyProbe 也含
        # terrain_mounted，两条路径各报一条会把「共 N 项阻断」翻倍。
        keys = [(item["section"], item["probe"]) for item in blocking]
        self.assertEqual(len(keys), len(set(keys)), "同一缺块被数了两遍：{}".format(keys))

    def test_dependency_queued_earlier_is_trusted_not_blocked(self):
        """terrain/project/element 与 cfd 同队列且在前：它们的产物不在库里也不拦（既有门负责）。

        2026-11-06 语义变更：地形挂载（断点 D2）曾经靠 `gui_only` 硬拦——那时数据层确实没写者。
        `mup_terrain_import --mount-stream/--mount-site` 落地后三行形可数据层复刻，继续硬拦就是
        拦一个已经能自动化的板块，所以它和元素点走同一条「更早生产者」信任降级。
        「无写者不许降级」这条机制本身由
        `test_gui_only_probe_still_refuses_the_earlier_producer_trust` 用注入探针守住。
        """
        rows = _rows_by_marker({"dbo.GeoData": 0, "dbo.Elements": 0,
                               "MTDSiteOrographyData": 0})
        blocking, adv = self._preflight(["terrain", "project", "element", "cfd"], rows)
        blocked = {item["probe"]: item["message"] for item in blocking}
        advised = {item["probe"]: item["message"] for item in adv}
        self.assertNotIn("element_point_rows", blocked, "element 在本队列更早跑，不该重复拦")
        self.assertIn("element_point_rows", advised)
        self.assertIn("更早的板块", advised["element_point_rows"])
        # D2 撤标后：地形挂载缺块同样只提示，不再硬拦
        self.assertNotIn("terrain_mounted", blocked, "地形挂载已可数据层复刻，不该再硬拦")
        self.assertIn("terrain_mounted", advised)
        self.assertIn("更早的板块", advised["terrain_mounted"])
        self.assertEqual(blocking, [], "这条队列里没有真缺块")

    def test_ready_probe_gap_outside_queue_blocks_with_boundary(self):
        """库里没有地形挂载且本队列不会产它 → 照样拦，并把「该跑哪个写者」说清。

        撤掉 `gui_only` 不等于放行：单跑 cfd 时没有任何更早板块会产这条挂载行，
        fail-closed 不变，只是报文从「只有 GUI 会产」换成可执行的补救指引。

        2026-11-19（顺序依赖波 T3）后这条挂载判据出现在**两处**：
        ① cfd 的 dependsOn=terrain 查 terrain 板块的 outputProbe（现为 terrain_mounted）；
        ② cfd 自己的 readyProbe=cfd_preconditions 里就有 terrain_mounted。
        两处问的是同一个 (板块, 探针)，按「同一缺口只报一条」去重后应只剩 1 条。
        """
        rows = _rows_by_marker({"MTDSiteOrographyData": 0})
        blocking, _adv = self._preflight(["cfd"], rows)
        hit = [item for item in blocking if item["probe"] == "terrain_mounted"]
        self.assertEqual(len(hit), 1, hit)
        self.assertTrue(all("mup_terrain_import --mount-stream" in item["message"]
                            for item in hit), hit)
        self.assertTrue(any("拒绝起跑" in item["message"] for item in hit), hit)
        self.assertTrue(all("数据层无写者" not in item["message"] for item in hit), hit)

    def test_missing_synthesis_seed_reports_d1_boundary(self):
        """D1 现在的拦法理由：写者存在，但首张综合卡没有 ComputationId 键源。"""
        rows = _rows_by_marker({"dbo.WRAAnalysis": 0})
        blocking, _adv = self._preflight(["comprehensive"], rows)
        hit = [item for item in blocking if item["probe"] == "synthesis_seed_rows"]
        self.assertEqual(len(hit), 1)
        self.assertIn("断点 D1", hit[0]["message"])
        self.assertIn("mup_synthesis_import --seed", hit[0]["message"])
        self.assertIn("ComputationId", hit[0]["message"])
        self.assertNotIn("数据层无写者", hit[0]["message"])

    def test_gui_only_probe_still_refuses_the_earlier_producer_trust(self):
        """机制守线：真·无写者的缺块不吃「本队列更早的板块会产它」这条降级。

        注册表里现在已没有 `gui_only` 探针（D1/D2 三条随三写者落地撤了标记），所以这条用
        注入的临时探针测机制，不绑任何台账文案——文案会随写者更新，机制不会。
        """
        fake = sr._atomic("临时：只有 GUI 会产的对象", "project",
                         "SELECT COUNT(*) FROM dbo.Cases WHERE Parent_Id=({site_sub});",
                         scope="site", gui_only=True)
        manifest = {"sections": {
            "project": {"title": "新建工程项目"},
            "cfd": {"title": "发送 CFD 计算", "readyProbe": "_test_gui_only"},
        }}
        titles = {"project": "新建工程项目", "cfd": "发送 CFD 计算"}
        with patch.dict(sr.PROBES, {"_test_gui_only": fake}):
            blocking, adv = sr.preflight_sections(
                manifest, ["project", "cfd"], "MUPLocalDb", "DEMO",
                _rows_by_marker({"dbo.Cases": 0}), titles=titles)
        self.assertEqual([item["probe"] for item in blocking], ["_test_gui_only"])
        self.assertIn("拒绝起跑", blocking[0]["message"])
        self.assertIn("数据层无写者", blocking[0]["message"])
        self.assertEqual(adv, [])

    def test_soft_linkage_gap_is_advisory_only(self):
        """D4 气象↔塔名纽带：判到 0 只提示，不拦（不代表气象缺失）。"""
        rows = _rows_by_marker({"cl.Name IN": 0})
        blocking, adv = self._preflight(["cfd"], rows)
        self.assertNotIn("weather_sector_linkage_rows",
                         {item["probe"] for item in blocking})
        hit = [item for item in adv if item["probe"] == "weather_sector_linkage_rows"]
        self.assertEqual(len(hit), 1)
        self.assertIn("断点 D4", hit[0]["message"])

    def test_skip_soft_runs_only_hard_gates(self):
        """2026-12-01 内网：步前预检跳过软判据——它们只落 advisory，从不改 blocking。

        慢库上每次重跑这些提示 SQL（如 element_pcm_rows 20s+）纯属延迟；全链预检
        仍会跑并报一次。硬闸门必须照旧：缺地形挂载仍然 blocking。
        """
        rows = _rows_by_marker({"cl.Name IN": 0})
        blocking, adv = sr.preflight_sections(
            self.manifest, ["cfd"], "MUPLocalDb", "DEMO", rows,
            titles=self.titles, skip_soft=True)
        self.assertEqual([item["probe"] for item in blocking], [])
        self.assertNotIn("weather_sector_linkage_rows",
                         {item["probe"] for item in adv})

        rows = _rows_by_marker({"MTDSiteOrographyData": 0})
        blocking, _adv = sr.preflight_sections(
            self.manifest, ["cfd"], "MUPLocalDb", "DEMO", rows,
            titles=self.titles, skip_soft=True)
        self.assertIn("terrain_mounted", {item["probe"] for item in blocking})

    def test_unreachable_db_never_blocks(self):
        """sqlcmd 不在/连不上：一律 unknown 告警，绝不把队列锁死（那是新 regress）。"""
        blocking, adv = self._preflight(ALL_KEYS, _fake_rows(fail=True))
        self.assertEqual(blocking, [])
        self.assertTrue(adv, "DB 不可达却连一条提示都没报")

    def test_no_site_work_dir_still_scoped_as_unknown(self):
        blocking, adv = self._preflight(ALL_KEYS, _fake_rows(0), site="")
        self.assertEqual(blocking, [])
        self.assertTrue(any("未解析站点名" in item["message"] for item in adv))

    def test_unknown_dependency_section_is_fatal(self):
        """清单写错前置板块名 = 契约坏了，必须拦（不能静默当成「没这个前置」）。"""
        bad = json.loads(json.dumps(self.manifest))
        bad["sections"]["cfd"]["dependsOn"] = ["nonsense"]
        blocking, _adv = sr.preflight_sections(bad, ["cfd"], "MUPLocalDb", "DEMO",
                                              _fake_rows(1), titles=self.titles)
        self.assertEqual(len(blocking), 1)
        self.assertIn("chain_manifest 需修正", blocking[0]["message"])

    def test_legacy_manifest_without_new_fields_is_noop(self):
        """老清单（无这三个字段）行为不变：不新增任何拦截。"""
        legacy = {"sections": {key: {"title": spec.get("title"),
                                     "flow": spec.get("flow")}
                               for key, spec in self.manifest["sections"].items()}}
        blocking, adv = sr.preflight_sections(legacy, ALL_KEYS, "MUPLocalDb", "DEMO",
                                             _fake_rows(0))
        self.assertEqual(blocking, [])
        self.assertEqual(adv, [])


class TestOrderDependencyWaveProbes(unittest.TestCase):
    """2026-11-19 顺序依赖波新增的五条只读探针（口径 / 语义 / 接线）。

    五条探针全是 soft：不改任何既有闸门的 fail 语义，只把「运行期形态」提前暴露。
    两条「坏计数」探针的 SQL 数的是**不合判据的对象**，所以语义必须反转
    （bad==0 → ready），否则通用映射会把「查出 3 张坏卡」当成 ready。
    """

    def _count_reader(self, value):
        def _rows(db, sql):
            return [[str(value)]]
        return _rows

    def test_cfd_computed_objects_is_informational(self):
        """恒 ready 的读数：查 0 也报 ready（库里还没有已算 CFD 是正常形态）。"""
        spec = sr.PROBES["cfd_computed_objects"]
        self.assertEqual(spec["scope"], "site")
        self.assertEqual(spec["owner"], "cfd")
        self.assertTrue(spec["soft"])
        sql = sr._render_sql(spec, "DEMO")
        self.assertTrue(sql.upper().startswith("SELECT COUNT(*)"))
        self.assertIn("ExecutionStatus=2", sql)
        self.assertIn("DASCFDObject", sql)
        for value in (0, 16):
            hit = sr.run_probe(self._count_reader(value), "MUPLocalDb",
                               "cfd_computed_objects", "DEMO")[0]
            self.assertEqual(hit["status"], sr.STATUS_READY)
            self.assertEqual(hit["count"], value)
        # boundary 必须把「>0 ⇒ 跳过高程 / 0 ⇒ 现场触发高程」写清
        self.assertIn("跳过高程", spec["boundary"])
        self.assertIn("高程状态库面不可观测", spec["boundary"])

    def test_cfd_results_ready_uses_the_single_family_table(self):
        """9 族判别值取自 mup_vault_names（唯一口径），本模块不手抄第二套表。"""
        import mup_vault_names

        spec = sr.PROBES["cfd_results_ready"]
        self.assertTrue(spec["soft"])
        self.assertEqual(spec["scope"], "site")
        sql = sr._render_sql(spec, "DEMO")
        self.assertTrue(sql.upper().startswith("SELECT COUNT(*)"))
        self.assertIn("dbo.CFDResultFiles", sql)
        self.assertIn("dbo.Files", sql)
        for disc in mup_vault_names.CFD_RESULT_DISCRIMINATORS:
            self.assertIn(disc, sql)
        self.assertIn(")=%d;" % len(mup_vault_names.CFD_RESULT_DISCRIMINATORS), sql)
        # 计数语义：齐套数 >0 → ready；=0 → missing（soft，不拦）
        ready = sr.run_probe(self._count_reader(16), "MUPLocalDb",
                             "cfd_results_ready", "DEMO")[0]
        self.assertEqual(ready["status"], sr.STATUS_READY)
        missing = sr.run_probe(self._count_reader(0), "MUPLocalDb",
                               "cfd_results_ready", "DEMO")[0]
        self.assertEqual(missing["status"], sr.STATUS_MISSING)
        self.assertTrue(missing["soft"])
        self.assertIn("fail-closed", missing["boundary"])

    def test_bad_count_probes_invert_the_semantics(self):
        """三条坏计数探针：bad==0 → ready；bad>0 → missing（soft）。"""
        for name in ("synthesis_cfd_links_rows", "synthesis_mapping_input_rows",
                     "synthesis_mapping_type_rows"):
            spec = sr.PROBES[name]
            self.assertEqual(spec["scope"], "site")
            self.assertTrue(spec["soft"], name)
            self.assertTrue(spec["count_is_bad"], name)
            zero = sr.run_probe(self._count_reader(0), "MUPLocalDb", name, "DEMO")[0]
            self.assertEqual(zero["status"], sr.STATUS_READY, name)
            bad = sr.run_probe(self._count_reader(3), "MUPLocalDb", name, "DEMO")[0]
            self.assertEqual(bad["status"], sr.STATUS_MISSING, name)
            self.assertEqual(bad["count"], 3)
            self.assertTrue(bad["soft"], name)

    def test_synthesis_mapping_type_probe_shape_and_semantics(self):
        """2026-11-24（W12）：有绘图元素但绘图默认机型（WindTurbineType_Id）为空的卡数。

        软判据边界：只回答 NULL 机型，不回答「绘图是否被综合使用 / 是否多机型未匹配」。
        """
        spec = sr.PROBES["synthesis_mapping_type_rows"]
        self.assertEqual(spec["owner"], "comprehensive")
        self.assertEqual(spec["scope"], "site")
        self.assertTrue(spec["soft"])
        self.assertTrue(spec["count_is_bad"])
        self.assertIsNotNone(spec["check_counter"])
        raw = spec["sql"]
        self.assertIn("WindTurbineType_Id IS NULL", raw)
        self.assertIn(sr._DISC_MAPPING, raw)
        self.assertIn("{site_sub}", raw)
        self.assertIn("dbo.WRAAnalysisElements", raw)
        sql = sr._render_sql(spec, "DEMO")
        self.assertNotIn("{site_sub}", sql)
        self.assertTrue(sql.upper().startswith("SELECT COUNT(*)"))
        # 反向映射：bad==0 是 ready；boundary 写清「克隆复制源的 NULL」与软边界
        ready = sr.run_probe(self._count_reader(0), "MUPLocalDb",
                             "synthesis_mapping_type_rows", "DEMO")[0]
        self.assertEqual(ready["status"], sr.STATUS_READY)
        bad = sr.run_probe(self._count_reader(2), "MUPLocalDb",
                           "synthesis_mapping_type_rows", "DEMO")[0]
        self.assertEqual(bad["status"], sr.STATUS_MISSING)
        self.assertTrue(bad["soft"])
        self.assertIn("克隆会原样复制源的 NULL", spec["boundary"])

    def test_synthesis_cfd_links_probe_shape(self):
        sql = sr._render_sql(sr.PROBES["synthesis_cfd_links_rows"], "DEMO")
        self.assertTrue(sql.upper().startswith("SELECT COUNT(*)"))
        self.assertIn("dbo.WRAAnalysis_CFDs", sql)
        self.assertIn("NOT EXISTS", sql)
        self.assertIn("dbo.WRAAnalysis w", sql)

    def test_synthesis_mapping_input_probe_shape(self):
        sql = sr._render_sql(sr.PROBES["synthesis_mapping_input_rows"], "DEMO")
        self.assertTrue(sql.upper().startswith("SELECT COUNT(*)"))
        self.assertIn("Wake_MappingComputation=1", sql)
        self.assertIn("MTDElementMapping", sql)
        self.assertIn("dbo.WRAAnalysisElements", sql)

    def test_element_pcm_probe_shape_and_semantics(self):
        spec = sr.PROBES["element_pcm_rows"]
        self.assertEqual(spec["owner"], "element")
        self.assertTrue(spec["soft"])
        # 默认 ready/missing（不配 check_counter）
        self.assertIsNone(spec["check_counter"])
        sql = sr._render_sql(spec, "DEMO")
        self.assertIn("PersistentComputationModel IS NOT NULL", sql)
        self.assertIn("MTDElementMast", sql)
        self.assertIn("MTDElementWindTurbine", sql)
        ready = sr.run_probe(self._count_reader(5), "MUPLocalDb",
                             "element_pcm_rows", "DEMO")[0]
        self.assertEqual(ready["status"], sr.STATUS_READY)
        missing = sr.run_probe(self._count_reader(0), "MUPLocalDb",
                               "element_pcm_rows", "DEMO")[0]
        self.assertEqual(missing["status"], sr.STATUS_MISSING)

    def test_composites_are_wired(self):
        self.assertEqual(sr.COMPOSITE_PROBES["cfd_outputs"],
                         ["cfd_object_rows", "cfd_outputs_rows", "cfd_computed_objects"])
        self.assertEqual(sr.COMPOSITE_PROBES["synthesis_outputs"],
                         ["synthesis_seed_rows", "synthesis_cfd_links_rows",
                          "synthesis_mapping_input_rows",
                          "synthesis_mapping_type_rows"])
        pre = sr.COMPOSITE_PROBES["synthesis_preconditions"]
        self.assertIn("cfd_results_ready", pre)
        self.assertIn("element_pcm_rows", pre)
        for name in ("cfd_results_ready", "element_pcm_rows"):
            self.assertTrue(sr.PROBES[name]["soft"],
                            "{} 是追加的链外前置，必须 soft 不阻断".format(name))

    def test_terrain_geodata_probe_is_tif_only(self):
        """terrain_geodata_rows 保留给 --tif；terrain 步的缺省探针是 terrain_mounted。"""
        self.assertIn("terrain_geodata_rows", sr.PROBES)
        self.assertIn("terrain_mounted", sr.PROBES)
        self.assertIn("--tif", sr.PROBES["terrain_geodata_rows"]["boundary"])

    def test_bad_count_missing_message_does_not_say_not_found(self):
        """坏计数探针报缺块时不能说「在库中查不到」——对象是在的，是它不合判据。"""
        hit = sr.run_probe(self._count_reader(2), "MUPLocalDb",
                           "synthesis_cfd_links_rows", "DEMO")[0]
        message = sr._message(hit, "板块「新建综合计算对象（不发送计算）」的输入前置")
        self.assertIn("不合判据", message)
        self.assertNotIn("在库中查不到", message)


class TestProbeLedgerIsStillTrue(unittest.TestCase):
    """探针台账与代码同步：三件套落地后不许再写「数据层无写者」。

    这一类漂移是 2026-11-06 三项待修小项的根因：写者已进仓，探针还停在「只有 GUI 会产」，
    于是预检硬拦一个已经能自动化的板块。文案 + `gui_only` 标记都由这三条钉住。
    """

    #: 已落地的数据层写者 → 该写者负责的探针名。
    WRITERS = {
        "terrain_mounted": ("mup_terrain_import", "--mount-stream"),
        "roughness_mounted": ("mup_roughness_import", None),
        "synthesis_seed_rows": ("mup_synthesis_import", "--seed"),
    }

    def test_landed_writers_are_named_and_no_longer_marked_gui_only(self):
        for probe, (module, flag) in sorted(self.WRITERS.items()):
            spec = sr.PROBES[probe]
            self.assertFalse(spec["gui_only"],
                             "{} 的写者 {} 已落地，gui_only 标记必须撤".format(probe, module))
            self.assertIn(module, spec["boundary"],
                          "{} 的边界文案要点名写者 {}".format(probe, module))
            if flag:
                self.assertIn(flag, spec["boundary"])
            self.assertIsNotNone(
                importlib.util.find_spec(module),
                "{} 的边界点了 {}, 但仓库里没有这个模块（文案跑在代码前面）".format(probe, module))

    def test_no_probe_boundary_claims_an_absent_writer(self):
        """任何探针都不许再写「数据层无写者 / 8 个接口无一有写库能力」这类过期判词。"""
        stale = ("数据层无写者", "无一有", "无 mup_", "不假装可自动化。")
        for name, spec in sorted(sr.PROBES.items()):
            for token in stale:
                self.assertNotIn(
                    token, spec["boundary"],
                    "{} 的边界文案含过期判词 {!r}：写者落地后要同步撤标记并改文案".format(name, token))

    def test_roughness_mount_gap_follows_the_normal_trust_rule(self):
        """粗糙度挂载（原「链上真空白」）不再是 GUI-only：缺块按真缺块报，不写死「只有 GUI 能产」。

        今天没有板块把它声明成 readyProbe，所以这条只是把「撤标后若被声明」的语义钉住：
        更早板块会产它 → 提示；不会产 → 拦，但报文指向 mup_roughness_import。
        """
        manifest = {"sections": {
            "project": {"title": "新建工程项目"},
            "cfd": {"title": "发送 CFD 计算", "readyProbe": "roughness_mounted"},
        }}
        titles = {"project": "新建工程项目", "cfd": "发送 CFD 计算"}
        rows = _rows_by_marker({"MTDSiteRoughnessDataWithDatabase": 0})
        blocking, adv = sr.preflight_sections(
            manifest, ["project", "cfd"], "MUPLocalDb", "DEMO", rows, titles=titles)
        self.assertEqual(blocking, [])
        self.assertEqual([item["probe"] for item in adv], ["roughness_mounted"])
        blocking, _adv = sr.preflight_sections(
            manifest, ["cfd"], "MUPLocalDb", "DEMO", rows, titles=titles)
        self.assertEqual([item["probe"] for item in blocking], ["roughness_mounted"])
        self.assertIn("mup_roughness_import", blocking[0]["message"])


class TestLauncherPreflightWiring(unittest.TestCase):
    """接线：预检不过 → 队列根本不起跑（fail-closed）；预检只读。"""

    def _app(self):
        import WT_Launcher

        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = MagicMock()
        app._append_log = MagicMock()
        app._simple_set_status = MagicMock()
        app._chain_block_if_invalid = MagicMock(return_value=False)
        app._simple_run_next = MagicMock()
        app.btn_simple_run = MagicMock()
        app.btn_simple_stop = MagicMock()
        app.process = None
        app._simple_run_queue = []
        app._simple_run_index = 0
        app._simple_gate_cancel = False
        app.project_work_dir = r"E:\sites\DEMO"
        app.chain_manifest = json.load(open(MANIFEST_PATH, encoding="utf-8"))
        return app, __import__("WT_Launcher")

    def test_preflight_runs_before_the_queue_starts(self):
        app, launcher = self._app()
        with patch.object(launcher, "mup_section_readiness") as mod, \
                patch.object(launcher.messagebox, "showerror") as show_error:
            mod.run_preflight.return_value = ([{
                "section": "cfd", "kind": "readyProbe", "probe": "terrain_mounted",
                "message": "缺地形挂载（数据层无写者）",
            }], [])
            started = app._start_simple_queue(["project", "element", "cfd"])
        self.assertFalse(started)
        self.assertEqual(app._simple_run_queue, [])
        app._simple_run_next.assert_not_called()
        show_error.assert_called_once()
        self.assertIn("缺地形挂载", show_error.call_args[0][1])

    def test_preflight_advisories_do_not_stop_the_queue(self):
        app, launcher = self._app()
        with patch.object(launcher, "mup_section_readiness") as mod, \
                patch.object(launcher.messagebox, "showerror") as show_error:
            mod.run_preflight.return_value = ([], [{
                "section": "cfd", "kind": "readyProbe",
                "probe": "weather_sector_linkage_rows", "message": "D4 提示",
            }])
            self.assertFalse(app._chain_preflight_block(["cfd"]))
        show_error.assert_not_called()
        app._append_log.assert_called()

    def test_preflight_swallows_its_own_failures_without_blocking(self):
        """预检模块炸了不能变成「自动化从此起不动」：告警放行，真闸门仍在下游。"""
        app, launcher = self._app()
        with patch.object(launcher, "mup_section_readiness") as mod, \
                patch.object(launcher.messagebox, "showerror") as show_error:
            mod.run_preflight.side_effect = RuntimeError("boom")
            blocked = app._chain_preflight_block(["project", "cfd"])
        self.assertFalse(blocked)
        show_error.assert_not_called()
        app._append_log.assert_called()

    def test_site_name_comes_from_project_dir_basename(self):
        app, launcher = self._app()
        self.assertEqual(app._chain_preflight_site_name(), "DEMO")

    def test_preflight_query_channel_is_read_only_module(self):
        """生产读通道走 mup_context_db 的只读封装，且默认库名由该模块 owner 提供。"""
        import mup_context_db

        with patch.object(mup_context_db, "_query", return_value=[["7"]]) as q:
            self.assertEqual(sr.default_query_rows(None, "SELECT COUNT(*) FROM dbo.GeoData;"),
                             [["7"]])
        self.assertEqual(q.call_args.kwargs["database"], mup_context_db.DEFAULT_DB_NAME)
        self.assertNotIn("INSERT", q.call_args[0][0].upper())


class TestLauncherSegmentPreflight(unittest.TestCase):
    """Simple 队列段间复查（_simple_run_next）接线契约。"""

    def _app(self):
        import WT_Launcher

        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = MagicMock()
        app._append_log = MagicMock()
        app._simple_set_status = MagicMock()
        app._chain_block_if_invalid = MagicMock(return_value=False)
        app.btn_simple_run = MagicMock()
        app.btn_simple_stop = MagicMock()
        app.process = None
        app._simple_run_queue = []
        app._simple_run_index = 0
        app._simple_gate_cancel = False
        app.project_work_dir = r"E:\sites\DEMO"
        app.chain_manifest = json.load(open(MANIFEST_PATH, encoding="utf-8"))
        # simple_section_vars 指向真实存在的流程文件
        app.simple_section_vars = {
            "project": {"path": __file__},
            "cfd": {"path": __file__},
        }
        app._simple_gate_build_context = MagicMock(return_value={})
        app._get_flow_definition_path = MagicMock(return_value="dummy.json")
        app.flow_definition_path_var = MagicMock()
        app._launch_automation = MagicMock()
        app._simple_wait_for_next = MagicMock()
        return app, WT_Launcher

    def test_segment_preflight_blocks_and_aborts_queue(self):
        """a) 段间 blocking：剩余切片传入预检，预检未通过时中止排队且不启动当前段。"""
        app, launcher = self._app()
        app._simple_run_queue = ["project", "cfd"]
        app._simple_run_index = 1
        app._chain_preflight_block = MagicMock(return_value=True)

        with patch("threading.Thread") as mock_thread:
            app._simple_run_next()

        app._chain_preflight_block.assert_called_once_with(["cfd"], when="segment")
        app._launch_automation.assert_not_called()
        self.assertEqual(app._simple_run_queue, [])
        self.assertEqual(app._simple_run_index, 0)
        app.btn_simple_run.config.assert_called_with(state=launcher.tk.NORMAL)
        app.btn_simple_stop.config.assert_called_with(state=launcher.tk.DISABLED)
        app._simple_set_status.assert_called_with("已中止排队：输入就绪预检未通过", "warning")
        mock_thread.assert_not_called()

    def test_segment_preflight_passes_and_launches_automation(self):
        """b) 段间放行：预检无 blocking 时启动当前段，且 _simple_run_index 已 +1。"""
        app, launcher = self._app()
        app._simple_run_queue = ["project", "cfd"]
        app._simple_run_index = 1
        app._chain_preflight_block = MagicMock(return_value=False)

        with patch("threading.Thread") as mock_thread:
            app._simple_run_next()

        app._chain_preflight_block.assert_called_once_with(["cfd"], when="segment")
        app._launch_automation.assert_called_once()
        self.assertEqual(app._simple_run_index, 2)
        mock_thread.assert_called_once()

    def test_segment_preflight_skipped_at_index_zero(self):
        """c) index==0 不重复：起跑时已探过全队列，_simple_run_next 不重复调预检。"""
        app, launcher = self._app()
        app._simple_run_queue = ["project"]
        app._simple_run_index = 0
        app._chain_preflight_block = MagicMock(return_value=False)

        with patch("threading.Thread"):
            app._simple_run_next()

        app._chain_preflight_block.assert_not_called()
        app._launch_automation.assert_called_once()
        self.assertEqual(app._simple_run_index, 1)

    def test_preflight_copy_distinguishes_start_vs_segment(self):
        """d) 文案：when="segment" 弹窗标题含「段间复查」；默认 when 维持原样。"""
        app, launcher = self._app()
        blocking_gap = [{
            "section": "cfd", "kind": "readyProbe", "probe": "terrain_mounted",
            "message": "缺地形挂载",
        }]

        with patch.object(launcher, "mup_section_readiness") as mod, \
                patch.object(launcher.messagebox, "showerror") as show_error:
            mod.run_preflight.return_value = (blocking_gap, [])

            # 段间复查文案
            blocked_segment = app._chain_preflight_block(["cfd"], when="segment")
            self.assertTrue(blocked_segment)
            show_error.assert_called_once()
            seg_title, seg_msg = show_error.call_args[0]
            self.assertIn("段间复查", seg_title)
            self.assertIn("已中止排队（当前段未启动）：", seg_msg)

            # 默认起跑预检文案（防回归）
            show_error.reset_mock()
            blocked_start = app._chain_preflight_block(["cfd"])
            self.assertTrue(blocked_start)
            show_error.assert_called_once()
            start_title, start_msg = show_error.call_args[0]
            self.assertEqual(start_title, "输入就绪预检未通过")
            self.assertNotIn("段间复查", start_title)
            self.assertIn("已拒绝起跑", start_msg)


if __name__ == "__main__":
    unittest.main()
