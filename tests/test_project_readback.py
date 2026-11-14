# encoding: utf-8
"""mup_project_readback 单元测试（纯逻辑、不连库、不触发 GUI/HASP）。

覆盖：三段树装配（方案 A：projects[].sites 恒 [] + 关系标记、sites[].cases 走真实
Parent_Id、孤儿工况如实呈现）、project_name 只过滤 Projects、三阶段任一失败 →
DB_GUARD + partial=True + 保留已取得部分、空库 ok=True 不是失败、SQL 只读断言、
Name hex 通道（单引号/中文/竖线原样解码）、宽度探测注入、行形状与数值垃圾
fail-closed。
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_project_readback as pr
import mup_weather_import as mw


def hex_name(text):
    """模拟 hex 读通道的 Name 渲染：非 NULL 按 UTF-16LE hex，与模块 _NAME_HEX 一致。"""
    if text is None:
        return "NULL", "-1"
    data = str(text).encode("utf-16-le")
    return data.hex().upper(), str(len(data))


def project_row(pid, name, lat="39.9042", lon="116.4074",
                created="2026-11-06 10:00:00.1234567",
                modified="2026-11-06 10:00:00.1234567", access="0"):
    hexed, length = hex_name(name)
    return [pid, hexed, length, lat, lon, created, modified, access]


def site_row(sid, name, x="43500000.0", y="2750000.0", radius="3000.0"):
    hexed, length = hex_name(name)
    return [sid, hexed, length, x, y, radius]


def case_row(cid, name, parent, disc="MTDCTSCaseObject"):
    hexed, length = hex_name(name)
    return [cid, hexed, length, parent, disc]


class FakeChannel:
    """可注入的假查询通道：记录 (sql, var_width)，按 SQL 特征路由到逐表行。"""

    def __init__(self, projects=(), sites=(), cases=(), probe=(("0",),),
                 fail_from=None, error="boom"):
        self.calls = []
        self.projects = [list(r) for r in projects]
        self.sites = [list(r) for r in sites]
        self.cases = [list(r) for r in cases]
        self.probe = [list(r) for r in probe]
        self.fail_from = fail_from
        self.error = error

    def _stage_of(self, sql):
        if "ISNULL(MAX(v),0)" in sql:
            return "probe"
        if "FROM dbo.Projects" in sql:
            return "Projects"
        if "FROM dbo.Sites" in sql:
            return "Sites"
        if "FROM dbo.Cases" in sql:
            return "Cases"
        raise AssertionError("意外 SQL: " + sql)

    def __call__(self, db, sql, **kwargs):
        stage = self._stage_of(sql)
        self.calls.append((sql, kwargs.get("var_width")))
        if stage == self.fail_from:
            raise RuntimeError(self.error)
        return {"probe": self.probe, "Projects": self.projects,
                "Sites": self.sites, "Cases": self.cases}[stage]

    def sql_of(self, stage):
        return [sql for sql, _ in self.calls if self._stage_of(sql) == stage]


def tree(projects=(), sites=(), cases=(), project_name=None, **kwargs):
    channel = FakeChannel(projects=projects, sites=sites, cases=cases, **kwargs)
    return channel, pr.read_project_tree("MUPLocalDb_project_verify",
                                         project_name=project_name,
                                         query_rows=channel)


class TestTreeAssembly(unittest.TestCase):
    def test_two_projects_two_sites_cases_nested(self):
        channel, res = tree(
            projects=[project_row("p1", "工程甲"), project_row("p2", "工程乙")],
            sites=[site_row("s1", "站点|一 "), site_row("s2", "O'Brien")],
            cases=[case_row("c1", "WT", "s1"), case_row("c2", "WT2", "s1"),
                   case_row("c3", "WT", "s2")])
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, mw.ImportCode.OK)
        self.assertFalse(res.data["partial"])
        self.assertIsInstance(res, mw.ImportResult)
        self.assertEqual(res.exit_code(), 0)

        projects = res.data["projects"]
        self.assertEqual([p["id"] for p in projects], ["p1", "p2"])
        self.assertEqual([p["name"] for p in projects], ["工程甲", "工程乙"])
        self.assertEqual(projects[0]["latitude"], 39.9042)
        self.assertEqual(projects[0]["longitude"], 116.4074)
        self.assertEqual(projects[0]["access"], 0)
        self.assertEqual(projects[0]["created"], "2026-11-06 10:00:00.1234567")
        self.assertEqual(projects[0]["modified"], "2026-11-06 10:00:00.1234567")
        for p in projects:
            self.assertEqual(p["sites"], [])  # 方案 A：库级归属不存在，恒空

        # 关系标记自解释：存在且措辞含「独立」
        self.assertEqual(res.data["project_site_relation"], pr.PROJECT_SITE_RELATION)
        self.assertIn("独立", res.data["project_site_relation"])

        sites = res.data["sites"]
        self.assertEqual([s["id"] for s in sites], ["s1", "s2"])
        self.assertEqual(sites[0]["name"], "站点|一 ")  # 竖线与尾随空格原样（hex 通道）
        self.assertEqual(sites[1]["name"], "O'Brien")
        self.assertEqual(sites[0]["center_x"], 43500000.0)
        self.assertEqual(sites[1]["radius"], 3000.0)
        self.assertEqual([c["id"] for c in sites[0]["cases"]], ["c1", "c2"])
        self.assertEqual([c["name"] for c in sites[0]["cases"]], ["WT", "WT2"])
        self.assertEqual([c["id"] for c in sites[1]["cases"]], ["c3"])
        self.assertEqual(res.data["orphan_cases"], [])

        # 出参键与文档形状一致
        self.assertEqual(set(projects[0]),
                         {"id", "name", "latitude", "longitude", "created",
                          "modified", "access", "sites"})
        self.assertEqual(set(sites[0]),
                         {"id", "name", "center_x", "center_y", "radius", "cases"})
        self.assertEqual(set(sites[0]["cases"][0]), {"id", "name", "discriminator"})

    def test_orphan_cases_reported_not_dropped(self):
        channel, res = tree(
            sites=[site_row("s1", "站点一")],
            cases=[case_row("c9", "WT", "no-such-site"), case_row("c10", "WT", "NULL")])
        self.assertTrue(res.ok, res.message)
        self.assertEqual([c["id"] for c in res.data["orphan_cases"]], ["c9", "c10"])
        self.assertEqual(res.data["orphan_cases"][0]["parent_id"], "no-such-site")
        self.assertIsNone(res.data["orphan_cases"][1]["parent_id"])
        self.assertEqual(res.data["sites"][0]["cases"], [])

    def test_name_filter_and_order_by_in_sql(self):
        channel, res = tree(
            projects=[project_row("p1", "P"), project_row("p2", "P")],
            sites=[site_row("s1", "S")],
            cases=[case_row("c1", "WT", "s1")])
        self.assertTrue(res.ok)
        projects_sql = channel.sql_of("Projects")[0]
        self.assertIn("FROM dbo.Projects ORDER BY Id", projects_sql)
        self.assertIn("CreationDate", projects_sql)  # 列序照写者 INSERT 口径
        self.assertNotIn("CreatorId", projects_sql)  # 不在回读形状
        self.assertIn("FROM dbo.Sites ORDER BY Id", channel.sql_of("Sites")[0])
        self.assertIn("FROM dbo.Cases ORDER BY Parent_Id,Id", channel.sql_of("Cases")[0])


class TestNameFilter(unittest.TestCase):
    def test_filter_hits_only_projects(self):
        channel, res = tree(
            projects=[project_row("p1", "PROJ_A"), project_row("p2", "PROJ_B")],
            sites=[site_row("s1", "站点一")],
            cases=[case_row("c1", "WT", "s1")],
            project_name="PROJ_A")
        self.assertTrue(res.ok, res.message)
        # 假通道不模拟服务端过滤；过滤语义用 SQL 形状断言：
        # WHERE 只出现在 Projects 查询上，Sites/Cases 无 WHERE（不受过滤影响）。
        self.assertIn("WHERE Name=N'PROJ_A'", channel.sql_of("Projects")[0])
        self.assertNotIn("WHERE", channel.sql_of("Sites")[0])
        self.assertNotIn("WHERE", channel.sql_of("Cases")[0])

    def test_filter_miss_returns_empty_ok(self):
        channel, res = tree(projects=[], project_name="PROJ_MISSING")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["projects"], [])
        self.assertFalse(res.data["partial"])
        self.assertNotIn("CONFLICT", res.code)


class TestNameEscaping(unittest.TestCase):
    def test_single_quote_ascii_escaped(self):
        channel, res = tree(projects=[], project_name="O'Brien")
        self.assertTrue(res.ok)
        self.assertIn("WHERE Name=N'O''Brien'", channel.sql_of("Projects")[0])

    def test_chinese_name_uses_hex_literal(self):
        channel, res = tree(projects=[], project_name="工程'甲")
        self.assertTrue(res.ok)
        sql = channel.sql_of("Projects")[0]
        self.assertIn("CONVERT(nvarchar(max), 0x", sql)
        self.assertIn("工程'甲".encode("utf-16-le").hex().upper(), sql)
        self.assertNotIn("工程'甲", sql)  # 批次里不出现非 ASCII 字节


class TestFailureSemantics(unittest.TestCase):
    def test_probe_failure_is_db_guard_partial(self):
        channel, res = tree(fail_from="probe", error="no such db")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("no such db", res.message)
        self.assertTrue(res.data["partial"])
        self.assertEqual(res.data["projects"], [])
        self.assertEqual(res.data["sites"], [])
        self.assertTrue(res.issues)
        self.assertEqual(res.exit_code(), 4)

    def test_projects_stage_failure_is_db_guard_partial(self):
        channel, res = tree(fail_from="Projects", error="sqlcmd failed: boom")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("boom", res.message)
        self.assertIn("Projects", res.message)
        self.assertTrue(res.data["partial"])
        self.assertEqual(res.data["projects"], [])
        self.assertEqual(res.data["sites"], [])

    def test_sites_stage_failure_keeps_projects(self):
        channel, res = tree(projects=[project_row("p1", "P")], fail_from="Sites")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("Sites", res.message)
        self.assertEqual([p["id"] for p in res.data["projects"]], ["p1"])
        self.assertEqual(res.data["projects"][0]["sites"], [])
        self.assertEqual(res.data["sites"], [])
        self.assertTrue(res.data["partial"])

    def test_cases_stage_failure_keeps_upper_layers(self):
        channel, res = tree(
            projects=[project_row("p1", "P")], sites=[site_row("s1", "S")],
            fail_from="Cases", error="Cases boom")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("Cases", res.message)
        self.assertIn("boom", res.message)
        self.assertEqual([p["id"] for p in res.data["projects"]], ["p1"])
        self.assertEqual([s["id"] for s in res.data["sites"]], ["s1"])
        self.assertEqual(res.data["sites"][0]["cases"], [])  # 形状占位；partial 标记未知
        self.assertTrue(res.data["partial"])

    def test_empty_db_is_ok_not_failure(self):
        channel, res = tree()
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, mw.ImportCode.OK)
        self.assertEqual(res.data["projects"], [])
        self.assertEqual(res.data["sites"], [])
        self.assertEqual(res.data["orphan_cases"], [])
        self.assertFalse(res.data["partial"])
        self.assertIn("0 工程 / 0 站点 / 0 工况", res.message)


class TestReadOnlyAndChannel(unittest.TestCase):
    def test_sql_is_read_only(self):
        channel, res = tree(
            projects=[project_row("p1", "P")], sites=[site_row("s1", "S")],
            cases=[case_row("c1", "WT", "s1")], project_name="PROJ_A")
        self.assertTrue(res.ok)
        self.assertTrue(channel.calls)
        for sql, _width in channel.calls:
            self.assertTrue(sql.lstrip().upper().startswith("SELECT"), sql)
            self.assertIsNone(
                re.search(r"\b(INSERT|UPDATE|DELETE|MERGE|EXEC|EXECUTE|"
                          r"DROP|TRUNCATE|ALTER|CREATE|GRANT)\b", sql, re.I),
                sql)

    def test_width_probe_passed_to_reads(self):
        channel, res = tree(probe=(("300",),), projects=[project_row("p1", "P")])
        self.assertTrue(res.ok, res.message)
        self.assertEqual({w for sql, w in channel.calls
                          if "ISNULL(MAX(v),0)" not in sql}, {608})  # 2*300+8
        self.assertEqual({w for sql, w in channel.calls
                          if "ISNULL(MAX(v),0)" in sql}, {None})

    def test_probe_too_wide_fails_closed(self):
        channel, res = tree(probe=(("4200",),))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("8000", res.message)
        self.assertIn(".NET SqlClient", res.message)


class TestRowShapeFailClosed(unittest.TestCase):
    def test_short_row_fails_closed(self):
        channel, res = tree(projects=[["p1", "ABCD", "2", "1.0"]])  # 4 token ≠ 8
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("token 数", res.message)

    def test_bad_number_fails_closed(self):
        channel, res = tree(projects=[project_row("p1", "P", lat="abc")])
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("Latitude", res.message)

    def test_clipped_hex_fails_closed(self):
        row = project_row("p1", "P")
        row[1], row[2] = "ABC", "4"  # hex 长度 3 ≠ 2*DATALENGTH=8
        channel, res = tree(projects=[row])
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("读取不完整", res.message)

    def test_bad_hex_name_fails_closed(self):
        row = project_row("p1", "P")
        row[1], row[2] = "ZZZZ", "2"  # 长度自洽（过完整性断言）但不是 hex 字符
        channel, res = tree(projects=[row])
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("hex 解码失败", res.message)


if __name__ == "__main__":
    unittest.main()
