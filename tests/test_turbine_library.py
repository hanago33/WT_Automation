# encoding: utf-8
"""mup_turbine_library 只读扫描/检索测试（假行，不连库）。"""
import io
import json
import os
import re
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_turbine_library as lib
import mup_weather_import as mw


def _hex(text):
    return str(text).encode("utf-16-le").hex().upper()


TYPE_ROWS = [
    ["type-1", "WT6250D220-Test", "WT6250D220", "样例", "power-1", "thrust-1", "220.0", "6.25"],
    ["type-2", "WT5000D180", "WT5000D180", "", "power-2", "thrust-2", "180", "5"],
]
VERSION_ROWS = [
    ["type-1", "Cp0.429", "v-1", "0"],
    # type-2：版本行有两条，但曲线侧只有 v2 有行（Cp0.409 是伪版本）
    ["type-2", "A.4-Cp0.409", "v-2", "0"],
    ["type-2", "A.4-Cp0.500", "v-3", "0"],
]
# 批量曲线事实：集合 / Version(hex) / 该密度行数 / 密度（一条 GROUP BY 的产物）
CURVE_ROWS = [
    ["power-1", _hex("Cp0.429"), "35", "1.225000"],
    ["thrust-1", _hex("Cp0.429"), "35", "1.225000"],
    ["power-2", _hex("A.4-Cp0.500"), "1", "1.100000"],
    ["power-2", _hex("A.4-Cp0.500"), "1", "1.225000"],
    ["thrust-2", _hex("A.4-Cp0.500"), "1", "1.100000"],
    ["thrust-2", _hex("A.4-Cp0.500"), "1", "1.225000"],
]


def _fake_rows(db, sql):
    """假库行：按 SQL 形状分派；IN (…) 的集合过滤必须真的生效（与真库同口径）。"""
    s = " ".join(sql.split())
    if s.startswith("SELECT t.Id, "):
        return TYPE_ROWS
    if s.startswith("SELECT WTType_Id, Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion"):
        return VERSION_ROWS
    if s.startswith("SELECT WTTypeCurveCollection_Id,"):
        wanted = set(re.findall(r"N'([^']*)'", s.split(" IN (")[1].split(") GROUP")[0]))
        return [row for row in CURVE_ROWS if row[0] in wanted]
    raise AssertionError("未知 SQL: " + s[:160])


class TestTurbineLibraryScan(unittest.TestCase):
    def _scan(self):
        with mock.patch.object(mw, "_query_rows", side_effect=_fake_rows):
            return lib.scan("MUPLocalDb")

    def test_scan_builds_type_to_version_view(self):
        result = self._scan()
        self.assertTrue(result.ok, result.message)
        entries = result.data["entries"]
        self.assertEqual([entry.name for entry in entries],
                         ["WT6250D220-Test", "WT5000D180"])
        self.assertEqual(result.data["entry_count"], 2)
        self.assertEqual(result.data["version_count"], 3)
        first = entries[0]
        self.assertEqual(first.rotor_diameter, 220.0)
        self.assertEqual(first.rated_power_mw, 6.25)
        self.assertEqual(first.power_coll_id, "power-1")
        versions = {version.name: version for version in first.versions}
        self.assertTrue(versions["Cp0.429"].has_curves)
        self.assertEqual(versions["Cp0.429"].curve_rows, 35)
        self.assertEqual(versions["Cp0.429"].densities, [1.225])
        self.assertEqual(versions["Cp0.429"].id, "v-1")
        self.assertIn("35", versions["Cp0.429"].label())

        second = entries[1]
        by_name = {version.name: version for version in second.versions}
        # 伪版本：版本行有、曲线没有 → 不可用，且必须被显式标出
        pseudo = by_name["A.4-Cp0.409"]
        self.assertTrue(pseudo.has_version_row)
        self.assertFalse(pseudo.has_curve_rows)
        self.assertFalse(pseudo.has_curves)
        self.assertIn("无曲线", pseudo.label())
        self.assertIn("（不可用）", lib.version_labels(second)[0])
        usable = by_name["A.4-Cp0.500"]
        self.assertTrue(usable.has_curves)
        self.assertEqual(usable.densities, [1.1, 1.225])
        self.assertEqual(len(second.usable_versions()), 1)
        self.assertIn("1 个可用版本", second.label())

    def test_scan_empty_db_returns_empty_list(self):
        with mock.patch.object(mw, "_query_rows", return_value=[]):
            result = lib.scan("MUPLocalDb")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.data["entries"], [])

    def test_scan_requires_db(self):
        result = lib.scan("  ")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, lib.turbine_io.ImportCode.INPUT)

    def test_scan_read_failure_is_db_guard(self):
        with mock.patch.object(mw, "_query_rows", side_effect=RuntimeError("perm denied")):
            result = lib.scan("MUPLocalDb")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, lib.turbine_io.ImportCode.DB_GUARD)
        self.assertIn("无法读取", result.message)
        self.assertEqual(result.exit_code(), 4)

    def test_curve_fact_failure_is_db_guard_with_partial_entries(self):
        def rows(db, sql):
            if sql.strip().startswith("SELECT WTTypeCurveCollection_Id,"):
                raise RuntimeError("boom")
            return _fake_rows(db, sql)

        with mock.patch.object(mw, "_query_rows", side_effect=rows):
            result = lib.scan("MUPLocalDb")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, lib.turbine_io.ImportCode.DB_GUARD)
        self.assertIn("无法读取机型版本/曲线事实", result.message)
        self.assertEqual([item["name"] for item in result.data["entries"]],
                         ["WT6250D220-Test", "WT5000D180"])

    def test_scan_uses_three_fixed_queries(self):
        """机型多时不能退化成 N+1：固定 3 条 SQL（机型/版本/曲线分组）。"""
        calls = []

        def rows(db, sql):
            calls.append(sql)
            return _fake_rows(db, sql)

        with mock.patch.object(mw, "_query_rows", side_effect=rows):
            result = lib.scan("MUPLocalDb")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(len(calls), 3)

    def test_noise_version_is_displayed_but_not_usable(self):
        rows = [list(row) for row in VERSION_ROWS] + [
            ["type-1", "Noise-A", "v-noise", "1"]]

        def fake(db, sql):
            if sql.strip().startswith("SELECT WTType_Id, Name, Id, ISNULL(Type,0)"):
                return rows
            return _fake_rows(db, sql)

        with mock.patch.object(mw, "_query_rows", side_effect=fake):
            result = lib.scan("MUPLocalDb")
        self.assertTrue(result.ok, result.message)
        first = result.data["entries"][0]
        by_name = {version.name: version for version in first.versions}
        noise = by_name["Noise-A"]
        self.assertTrue(noise.is_noise)
        self.assertFalse(noise.has_curves)
        self.assertIn("噪声版本", noise.label())
        self.assertEqual(len(first.noise_versions()), 1)
        self.assertEqual(len(first.usable_versions()), 1)
        self.assertIn("另有 1 个噪声版本", first.label())
        self.assertIn("不可选用", "".join(lib.version_labels(first)))
        self.assertEqual(noise.to_dict()["type"], 1)


class TestTurbineLibrarySearch(unittest.TestCase):
    def _entries(self):
        with mock.patch.object(mw, "_query_rows", side_effect=_fake_rows):
            return lib.scan("MUPLocalDb").data["entries"]

    def test_search_is_case_insensitive_substring(self):
        entries = self._entries()
        self.assertEqual([item.name for item in lib.search(entries, "wt5000")],
                         ["WT5000D180"])
        self.assertEqual([item.name for item in lib.search(entries, "D180")],
                         ["WT5000D180"])
        self.assertEqual([item.name for item in lib.search(entries, "6250")],
                         ["WT6250D220-Test"])
        self.assertEqual([], lib.search(entries, "不存在"))

    def test_empty_query_returns_everything_in_order(self):
        entries = self._entries()
        self.assertEqual(lib.search(entries, ""), entries)
        self.assertEqual(lib.search(entries, None), entries)

    def test_search_matches_description(self):
        entries = self._entries()
        self.assertEqual([item.name for item in lib.search(entries, "样例")],
                         ["WT6250D220-Test"])


class TestTurbineLibraryResolve(unittest.TestCase):
    def test_resolve_delegates_to_writer_judgment(self):
        sentinel = lib.turbine_io.ImportResult(
            True, lib.turbine_io.ImportCode.SKIPPED, "ok")
        with mock.patch.object(lib.turbine_io, "build_existing_reference_plan",
                               return_value=sentinel) as owner:
            result = lib.resolve("db_verify", "WT1", "v1", type_id="t-1",
                                 version_id="ver-1")
        self.assertIs(result, sentinel)
        owner.assert_called_once_with("db_verify", "WT1", "v1",
                                      type_id="t-1", version_id="ver-1")


class TestTurbineLibraryCli(unittest.TestCase):
    def _run(self, argv):
        out = io.StringIO()
        with mock.patch.object(mw, "_query_rows", side_effect=_fake_rows), \
                redirect_stdout(out):
            code = lib.main(argv)
        return code, out.getvalue()

    def test_json_output_lists_two_levels(self):
        code, text = self._run(["--db", "MUPLocalDb", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(text)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 2)
        versions = payload["entries"][1]["versions"]
        self.assertEqual([item["name"] for item in versions],
                         ["A.4-Cp0.409", "A.4-Cp0.500"])
        self.assertFalse(versions[0]["has_curves"])

    def test_query_filter_and_text_output(self):
        code, text = self._run(["--db", "MUPLocalDb", "--query", "6000"])
        self.assertEqual(code, 0)
        self.assertIn("0 个机型", text)
        code, text = self._run(["--db", "MUPLocalDb"])
        self.assertEqual(code, 0)
        self.assertIn("WT6250D220-Test", text)
        self.assertIn("伪版本" if False else "不可用", text)

    def test_verify_mode_prints_result(self):
        sentinel = lib.turbine_io.ImportResult(
            False, lib.turbine_io.ImportCode.PRECONDITION, "库内不存在机型: X")
        out = io.StringIO()
        with mock.patch.object(lib, "resolve", return_value=sentinel), \
                redirect_stdout(out):
            code = lib.main(["--db", "db_verify", "--verify-type", "X",
                             "--verify-version", "v1"])
        self.assertEqual(code, 7)
        self.assertIn("[FAIL]", out.getvalue())

    def test_scan_failure_json(self):
        out = io.StringIO()
        with mock.patch.object(mw, "_query_rows", side_effect=RuntimeError("down")), \
                redirect_stdout(out):
            code = lib.main(["--db", "MUPLocalDb", "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "db_guard")


if __name__ == "__main__":
    unittest.main()