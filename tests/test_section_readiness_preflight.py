# encoding: utf-8
"""队列「输入就绪」预检（chain_manifest.dependsOn / readyProbe）契约测试。

全程 mock：`query_rows` 是注入的假读通道，**不连库、不起 GUI、不触 HASP**。
覆盖三问：缺前置时是否一次报全（不是首个即停）、齐备时是否放行、SQL 形状是否只读且可归因。
"""
import json
import os
import unittest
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
            self.assertTrue(sql.upper().startswith("SELECT COUNT(*)"),
                            "{} 不是计数查询：{}".format(name, sql))
            for forbidden in ("INSERT", "UPDATE", "DELETE", "DROP", "EXEC", "MERGE", ";--"):
                self.assertNotIn(forbidden, sql.upper(),
                                 "{} 的探针含写语句 {}".format(name, forbidden))

    def test_site_name_literal_is_escaped(self):
        """站点名里的单引号必须翻倍：预检的 SQL 由用户可控的目录名拼出来。"""
        sql = sr._render_sql(sr.PROBES["site_case_rows"], "O'Brien")
        self.assertIn("Name='O''Brien'", sql)
        self.assertNotIn("Name='O'Brien'", sql)

    def test_cfd_mount_probe_shape(self):
        """cfd 的地形挂载探针就是任务点名的那条 JOIN（Case_EnvironmentDatas×EnvironmentData）。"""
        sql = sr._render_sql(sr.PROBES["terrain_mounted"], "DEMO")
        self.assertIn("dbo.Case_EnvironmentDatas", sql)
        self.assertIn("dbo.EnvironmentData", sql)
        self.assertIn("MTDSiteOrographyData", sql)
        self.assertIn("SELECT Id FROM dbo.Sites WHERE Name='DEMO'", sql)

    def test_environment_data_roughness_is_site_scoped_not_case_scoped(self):
        """EnvironmentData.Parent_Id 指向 Sites.Id（mup_terrain_import 同口径），别错接 Cases。"""
        sql = sr._render_sql(sr.PROBES["roughness_mounted"], "DEMO")
        self.assertIn("e.Parent_Id=(SELECT Id FROM dbo.Sites", sql)
        self.assertNotIn("JOIN dbo.Cases c ON c.Id=e.Parent_Id", sql)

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
        results = sr.run_probe(_bad, "MUPLocalDb", "terrain_geodata_rows", "DEMO")
        self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN)

    def test_empty_result_set_is_unknown_not_missing(self):
        """读通道一行都没回 = 判不了；「查到了并且是 0」才是 missing。"""
        results = sr.run_probe(lambda db, sql: [], "MUPLocalDb",
                               "terrain_geodata_rows", "DEMO")
        self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN)

    def test_site_scoped_probe_without_site_name_is_unknown(self):
        results = sr.run_probe(_fake_rows(), "MUPLocalDb", "site_case_rows", "")
        self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN)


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
        """只跑 cfd/comprehensive，且库里只有站点：必须一次报出地形/绘图/元素/风机/气象多块。"""
        rows = _rows_by_marker({"dbo.GeoData": 0, "dbo.WTType": 0,
                               "dbo.Elements": 0, "dbo.Climatologies": 0,
                               "MTDSiteOrographyData": 0, "dbo.Cases": 1})
        blocking, _adv = self._preflight(["cfd", "comprehensive"], rows)
        self.assertTrue(blocking, "缺前置却一项都没报")
        names = {item["probe"] for item in blocking}
        self.assertIn("terrain_geodata_rows", names)
        self.assertIn("turbine_type_rows", names)
        self.assertIn("element_point_rows", names)
        self.assertIn("weather_climatology_rows", names)
        self.assertIn("terrain_mounted", names)
        # 一次报全：blocking 项数必须大于 1（首个即停的老毛病就在这里被抓）
        self.assertGreater(len(blocking), 4)
        sections = {item["section"] for item in blocking}
        self.assertEqual(sections, {"cfd", "comprehensive"})

    def test_dependency_queued_earlier_is_trusted_not_blocked(self):
        """terrain/element 与 cfd 同队列且在前：它们的数据层产物不在库里也不拦（既有门负责）。

        「本队列更早的板块会产它」这条信任只对**数据层真有写者**的项成立。地形挂载（断点 D2）
        在数据链里根本没有写者——把它按更早生产者降级成提示就是假承诺，门照样会跑到 cfd
        才炸。所以同一份库里：元素点缺 → 只提示；地形挂载缺 → 照样拦。
        """
        rows = _rows_by_marker({"dbo.GeoData": 0, "dbo.Elements": 0,
                               "MTDSiteOrographyData": 0})
        blocking, adv = self._preflight(["terrain", "project", "element", "cfd"], rows)
        blocked = {item["probe"]: item["message"] for item in blocking}
        advised = {item["probe"]: item["message"] for item in adv}
        self.assertNotIn("terrain_geodata_rows", blocked, "terrain 在本队列更早跑，不该重复拦")
        self.assertNotIn("element_point_rows", blocked, "element 在本队列更早跑，不该重复拦")
        self.assertIn("element_point_rows", advised)
        self.assertIn("更早的板块", advised["element_point_rows"])
        # D2：GUI-only 项不吃「更早生产者」这条降级
        self.assertIn("terrain_mounted", blocked)
        self.assertIn("数据层无写者", blocked["terrain_mounted"])
        self.assertIn("拒绝起跑", blocked["terrain_mounted"])

    def test_ready_probe_gap_outside_queue_blocks_with_boundary(self):
        """D2 边界：库里没有地形挂载且本队列不会产它 → 拦，并把「数据层无写者」说清。"""
        rows = _rows_by_marker({"MTDSiteOrographyData": 0})
        blocking, _adv = self._preflight(["cfd"], rows)
        hit = [item for item in blocking if item["probe"] == "terrain_mounted"]
        self.assertEqual(len(hit), 1)
        self.assertIn("数据层无写者", hit[0]["message"])
        self.assertIn("创建一个新建模", hit[0]["message"])

    def test_missing_synthesis_seed_reports_d1_boundary(self):
        rows = _rows_by_marker({"dbo.WRAAnalysis": 0})
        blocking, _adv = self._preflight(["comprehensive"], rows)
        hit = [item for item in blocking if item["probe"] == "synthesis_seed_rows"]
        self.assertEqual(len(hit), 1)
        self.assertIn("断点 D1", hit[0]["message"])

    def test_soft_linkage_gap_is_advisory_only(self):
        """D4 气象↔塔名纽带：判到 0 只提示，不拦（不代表气象缺失）。"""
        rows = _rows_by_marker({"cl.Name IN": 0})
        blocking, adv = self._preflight(["cfd"], rows)
        self.assertNotIn("weather_sector_linkage_rows",
                         {item["probe"] for item in blocking})
        hit = [item for item in adv if item["probe"] == "weather_sector_linkage_rows"]
        self.assertEqual(len(hit), 1)
        self.assertIn("断点 D4", hit[0]["message"])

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


if __name__ == "__main__":
    unittest.main()
