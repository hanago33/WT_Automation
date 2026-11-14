# encoding: utf-8
"""P1-11：一个机型同一集合写 N 条不同密度曲线（解析/计划/校验/回滚/Excel 形状）。

边界：纯函数与 argv/payload 形状测试，不写库、不起 PowerShell 宿主（dry-run 端到端
单独 skip）。活体验证见 _dispatch/cc_report.md（副本库 COPY_ONLY 还原后 --apply）。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb
import mup_turbine_import as t

POINTS = "".join(
    '      <DataPoint WindSpeed="{s}" PowerOutput="{p}" ThrustCoEfficient="{c}"/>\n'.format(
        s=3.0 + 0.5 * i, p=0.0 if i < 5 else 1000.0 * i, c=round(0.8 - 0.01 * i, 2))
    for i in range(10))


def _wtg_xml(tables):
    """tables = [(air_density 或 None, datatable 数量)] -> .wtg 文本。"""
    body = []
    for density, count in tables:
        attr = "" if density is None else ' AirDensity="{}"'.format(density)
        body.append("  <PerformanceTable{}>".format(attr))
        for _ in range(count):
            body.append("    <DataTable>")
            body.append(POINTS.rstrip("\n"))
            body.append("    </DataTable>")
        body.append("  </PerformanceTable>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<WindTurbineGenerator FormatVersion="1.01" Description="WT6250D220 (6250 kW)" '
            'ManufacturerName="CRRC" RotorDiameter="220">\n'
            + "\n".join(body) + "\n</WindTurbineGenerator>\n")


def _write(path: Path, tables) -> Path:
    path.write_text(_wtg_xml(tables), encoding="utf-8")
    return path


def _wtg_from_parse(parsed: t.ImportResult, path: Path) -> t.WindTurbineFile:
    meta = parsed.data["wtg_meta"]
    return t.WindTurbineFile(
        path=path, description=meta["description"], manufacturer=meta["manufacturer"],
        rotor_diameter=meta["rotor_diameter"], suggested_heights=meta["suggested_heights"],
        air_density=meta["air_density"],
        points=[t.CurvePoint(**p) for p in parsed.data["points"]],
        curves=[t.CurveSet(air_density=c["air_density"],
                           points=[t.CurvePoint(**p) for p in c["points"]])
                for c in parsed.data["curves"]])


class TestParseMultiPerformanceTable(unittest.TestCase):
    def test_two_densities_parse_into_two_curve_sets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "two.wtg", [("1.225", 1), ("1.0", 1)])
            res = t.parse_wtg(path)
            self.assertTrue(res.ok, res.message)
            self.assertEqual([c["air_density"] for c in res.data["curves"]], [1.225, 1.0])
            self.assertEqual([len(c["points"]) for c in res.data["curves"]], [10, 10])
            # 单表形状兼容：points / wtg_meta.air_density = 第一套
            self.assertEqual(res.data["wtg_meta"]["air_density"], 1.225)
            self.assertEqual(len(res.data["points"]), 10)
            self.assertEqual(len(res.data["wtg_meta"]["curves"]), 2)

    def test_single_table_shape_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "one.wtg", [("1.225", 1)])
            res = t.parse_wtg(path)
            self.assertTrue(res.ok, res.message)
            self.assertEqual(len(res.data["curves"]), 1)
            self.assertEqual(res.data["curves"][0]["air_density"], 1.225)

    def test_same_density_duplicate_rejected_with_value_and_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "dup.wtg", [("1.225", 1), ("1.225", 1)])
            res = t.parse_wtg(path)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("1.225", res.message)
            self.assertIn("出现 2 次", res.message)
            self.assertIn("同一密度", res.message)
            self.assertEqual(res.data["duplicates"], [{"air_density": 1.225, "count": 2}])

    def test_missing_density_and_duplicate_default_collide(self):
        """一张表缺 AirDensity（缺省 1.225）+ 一张显式 1.225 -> 仍算同密度重复。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "dup_default.wtg", [(None, 1), ("1.225", 1)])
            res = t.parse_wtg(path)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("1.225", res.message)

    def test_multiple_datatables_still_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "multi_dt.wtg", [("1.225", 2)])
            res = t.parse_wtg(path)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("DataTable", res.message)
            self.assertIn("当前只支持一套", res.message)

    def test_missing_performance_table_and_datatable_still_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            no_table = Path(tmp) / "no_table.wtg"
            no_table.write_text('<WindTurbineGenerator RotorDiameter="1"/>', encoding="utf-8")
            self.assertEqual(t.parse_wtg(no_table).code, t.ImportCode.INPUT)
            no_dt = Path(tmp) / "no_dt.wtg"
            no_dt.write_text('<?xml version="1.0"?>\n<WindTurbineGenerator RotorDiameter="1">\n'
                             '  <PerformanceTable AirDensity="1.225"/>\n</WindTurbineGenerator>\n',
                             encoding="utf-8")
            res = t.parse_wtg(no_dt)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("没有 DataTable", res.message)

    def test_bad_number_in_second_table_names_the_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            xml = _wtg_xml([("1.225", 1), ("1.0", 1)]).replace(
                'ThrustCoEfficient="0.71"', 'ThrustCoEfficient="oops"', 1)
            path = Path(tmp) / "bad.wtg"
            path.write_text(xml, encoding="utf-8")
            res = t.parse_wtg(path)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("ThrustCoEfficient", res.message)

    def test_bad_density_in_second_table_names_the_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            xml = _wtg_xml([("1.225", 1), ("1.0", 1)]).replace('AirDensity="1.0"',
                                                                'AirDensity="abc"')
            path = Path(tmp) / "bad_rho.wtg"
            path.write_text(xml, encoding="utf-8")
            res = t.parse_wtg(path)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("AirDensity", res.message)


class TestPlanAndVerifyNCurves(unittest.TestCase):
    def _plan(self, curves, tmp):
        path = _write(Path(tmp) / "two.wtg", [("1.225", 1), ("1.0", 1)])
        parsed = t.parse_wtg(path)
        self.assertTrue(parsed.ok, parsed.message)
        wtg = _wtg_from_parse(parsed, path)
        spec = t.TurbineSpec(name="WT6250D220-Test", version_name="版本 (1)",
                             turbine_model="WT6250D220", owner_id="owner-1")
        with mock.patch.object(t, "_query_rows", return_value=[]):
            planned = t.build_plan(spec, wtg, t.derive_design(wtg.points),
                                   db="MUPLocalDb_mupx_verify",
                                   owner_id="owner-1", curves=curves)
        self.assertTrue(planned.ok, planned.message)
        return planned.data["plan_obj"]

    def _inputs(self):
        return [t.CurveInput(air_density=1.225, version="版本 (1)",
                             power_blob=b"P1", thrust_blob=b"T1"),
                t.CurveInput(air_density=1.0, version="版本 (1)",
                             power_blob=b"P2", thrust_blob=b"T2")]

    def test_two_curves_write_into_same_collections(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(self._inputs(), tmp)
            self.assertEqual(plan.curve_count, 2)
            self.assertEqual([c.air_density for c in plan.curves], [1.225, 1.0])
            self.assertEqual(len({c.power_curve_id for c in plan.curves}), 2)
            inserts = [line.split("INSERT INTO dbo.", 1)[1].split(" ", 1)[0]
                       for line in plan.sql.splitlines() if "INSERT INTO dbo." in line]
            self.assertEqual(len(inserts), 14)          # 12 + 2 条曲线
            self.assertEqual(inserts.count("WTTypeCurve"), 4)   # 2 密度 x 功率/推力
            self.assertEqual(inserts.count("WTTypeCurveCollection"), 4)  # 集合仍只 4 个
            # 两条曲线都指向同一个集合：集合行自身 1 + 两条曲线 2 + WTType 1 = 4 次
            self.assertEqual(plan.sql.count(t._sql_literal(plan.power_coll_id)), 4)
            self.assertIn(t._sql_hex(b"P2"), plan.sql)
            self.assertIn(t._sql_hex(b"T2"), plan.sql)
            # 单表兼容视图 = 第一套
            self.assertEqual(plan.power_curve_id, plan.curves[0].power_curve_id)
            self.assertEqual(plan.power_blob, b"P1")

    def test_single_curve_plan_shape_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "one.wtg", [("1.225", 1)])
            parsed = t.parse_wtg(path)
            wtg = _wtg_from_parse(parsed, path)
            spec = t.TurbineSpec(name="WT6250D220-Test", version_name="Cp0.429",
                                 turbine_model="WT6250D220", owner_id="owner-1")
            with mock.patch.object(t, "_query_rows", return_value=[]):
                planned = t.build_plan(spec, wtg, t.derive_design(wtg.points),
                                       b"\x01power", b"\x02thrust",
                                       "MUPLocalDb_mupx_verify", owner_id="owner-1")
            self.assertTrue(planned.ok, planned.message)
            plan = planned.data["plan_obj"]
            self.assertEqual(plan.curve_count, 1)
            inserts = [line.split("INSERT INTO dbo.", 1)[1].split(" ", 1)[0]
                       for line in plan.sql.splitlines() if "INSERT INTO dbo." in line]
            self.assertEqual(len(inserts), 12)
            self.assertEqual(plan.air_density, 1.225)
            self.assertIn("'Cp0.429'", plan.sql)

    def test_duplicate_density_in_plan_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            inputs = [t.CurveInput(air_density=1.225, version="v", power_blob=b"p", thrust_blob=b"t"),
                      t.CurveInput(air_density=1.225, version="v", power_blob=b"p", thrust_blob=b"t")]
            with self.assertRaises(AssertionError):
                self._plan(inputs, tmp)

    def test_plan_rejects_non_positive_density(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "one.wtg", [("1.225", 1)])
            parsed = t.parse_wtg(path)
            wtg = _wtg_from_parse(parsed, path)
            spec = t.TurbineSpec(name="X", version_name="v", owner_id="owner-1")
            with mock.patch.object(t, "_query_rows", return_value=[]):
                res = t.build_plan(spec, wtg, t.derive_design(wtg.points),
                                   db="MUPLocalDb_mupx_verify",
                                   curves=[t.CurveInput(air_density=0.0, version="v",
                                                        power_blob=b"p", thrust_blob=b"t")])
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("空气密度必须为正数", res.message)

    def test_rollback_deletes_curves_by_collection_and_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(self._inputs(), tmp)
            order = [line.split("DELETE FROM dbo.", 1)[1].split(" ", 1)[0]
                     for line in plan.rollback_sql.splitlines() if "DELETE FROM dbo." in line]
            self.assertEqual(order, ["WTTypeVersion", "WTType", "WTTypeCurve", "WTTypeDesign",
                                     "WTTypeCertification", "WTTypeHubCollection",
                                     "WTTypeDocumentCollection", "WTTypeCurveCollection"])
            self.assertIn("DELETE FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN (",
                          plan.rollback_sql)
            # 曲线按集合删（不按 Id 列举）→ N 条自动覆盖
            self.assertEqual(plan.rollback_sql.count("DELETE FROM dbo.WTTypeCurve WHERE"), 1)

    def test_verify_counts_n_and_compares_all_blobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(self._inputs(), tmp)
            seen = []

            def fake_rows(db, sql):
                seen.append(sql)
                if "WTTypeCurveCollection_Id=" in sql and "COUNT(*)" in sql:
                    return [["1", "1", "1", "1", "1", "1", "4", "2", "2"]]
                return [["1"]]

            with mock.patch.object(t, "_query_rows", side_effect=fake_rows):
                res = t._verify("MUPLocalDb_mupx_verify", plan)
            self.assertTrue(res.ok, res.message)
            self.assertEqual(res.data["counts"], [1, 1, 1, 1, 1, 1, 4, 2, 2])
            self.assertEqual(res.data["curve_count"], 2)
            self.assertEqual(res.data["densities"], [1.225, 1.0])
            # 1 次计数 + N x 2 次 blob 比对
            self.assertEqual(len(seen), 1 + 4)

    def test_verify_reports_which_curve_drifted(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(self._inputs(), tmp)

            def fake_rows(db, sql):
                if "COUNT(*)" in sql:
                    return [["1", "1", "1", "1", "1", "1", "4", "2", "2"]]
                return [["0"]] if t._sql_hex(b"P2") in sql else [["1"]]

            with mock.patch.object(t, "_query_rows", side_effect=fake_rows):
                res = t._verify("MUPLocalDb_mupx_verify", plan)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, t.ImportCode.VERIFY)
            self.assertIn("第 2/2 条曲线", res.message)
            self.assertIn("1.0", res.message)

    def test_verify_count_mismatch_when_collection_holds_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(self._inputs(), tmp)

            def fake_rows(db, sql):
                return [["1", "1", "1", "1", "1", "1", "4", "2", "1"]]

            with mock.patch.object(t, "_query_rows", side_effect=fake_rows):
                res = t._verify("MUPLocalDb_mupx_verify", plan)
            self.assertFalse(res.ok)
            self.assertIn("expected=[1, 1, 1, 1, 1, 1, 4, 2, 2]", res.message)


class TestRunMultiDensity(unittest.TestCase):
    def test_air_density_override_rejected_for_multi_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "two.wtg", [("1.225", 1), ("1.0", 1)])
            spec = t.TurbineSpec(name="X", version_name="v", owner_id="owner-1")
            res = t.run(spec, path, "MUPLocalDb_mupx_verify", apply=False,
                        out_dir=Path(tmp) / "out", air_density=1.2)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("密度覆盖无从定位", res.message)

    def test_same_density_across_sources_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = _write(Path(tmp) / "a.wtg", [("1.225", 1)])
            b = _write(Path(tmp) / "b.wtg", [("1.225", 1)])
            spec = t.TurbineSpec(name="X", version_name="v", owner_id="owner-1")
            res = t.run(spec, a, "MUPLocalDb_mupx_verify", apply=False,
                        out_dir=Path(tmp) / "out",
                        curve_sources=[t.CurveSource(a), t.CurveSource(b)])
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("1.225", res.message)


class TestExcelTurbineSameNameRows(unittest.TestCase):
    def _rows(self, **overrides):
        base = dict(wtg="a.wtg", name="WT1", **{"version-name": "版本 (1)"},
                    **{"air-density": 1.225})
        base.update(overrides)
        return base

    def test_validate_accepts_same_name_rows(self):
        rows = [self._rows(**{"_row": 2}), self._rows(**{"_row": 3, "air-density": 1.0,
                                                         "wtg": "b.wtg"})]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.wtg").write_text("x", encoding="utf-8")
            (Path(tmp) / "b.wtg").write_text("x", encoding="utf-8")
            errors, _ = eb.validate_tables({"turbine": rows}, [Path(tmp)])
        self.assertEqual(errors, [])

    def test_validate_rejects_same_density(self):
        rows = [self._rows(**{"_row": 2}), self._rows(**{"_row": 3, "wtg": "b.wtg"})]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.wtg").write_text("x", encoding="utf-8")
            (Path(tmp) / "b.wtg").write_text("x", encoding="utf-8")
            errors, _ = eb.validate_tables({"turbine": rows}, [Path(tmp)])
        self.assertTrue(errors)
        joined = "\n".join(errors)
        self.assertIn("空气密度 1.225 出现 2 次", joined)
        self.assertIn("1.19.6", joined)

    def test_validate_rejects_conflicting_machine_columns(self):
        rows = [self._rows(**{"_row": 2, "currency": "EUR"}),
                self._rows(**{"_row": 3, "wtg": "b.wtg", "air-density": 1.0,
                              "currency": "CNY"})]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.wtg").write_text("x", encoding="utf-8")
            (Path(tmp) / "b.wtg").write_text("x", encoding="utf-8")
            errors, _ = eb.validate_tables({"turbine": rows}, [Path(tmp)])
        joined = "\n".join(errors)
        self.assertIn("currency", joined)

    def test_validate_requires_density_on_multi_row(self):
        rows = [self._rows(**{"_row": 2, "air-density": None}),
                self._rows(**{"_row": 3, "wtg": "b.wtg", "air-density": 1.0})]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.wtg").write_text("x", encoding="utf-8")
            (Path(tmp) / "b.wtg").write_text("x", encoding="utf-8")
            errors, _ = eb.validate_tables({"turbine": rows}, [Path(tmp)])
        self.assertIn("必须每行填 air-density", "\n".join(errors))

    def test_build_argv_single_row_keeps_old_shape(self):
        rows = [self._rows(**{"_row": 2})]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.wtg").write_text("x", encoding="utf-8")
            calls = eb.build_argv("turbine", rows, "MUPLocalDb_x_verify", False, None,
                                  [Path(tmp)], None, None, None)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertEqual(argv[:4], ["--wtg", str(Path(tmp) / "a.wtg"),
                                    "--name", "WT1"])
        self.assertEqual(argv[4], "--version-name")
        self.assertNotIn("--curves-json", argv)
        self.assertEqual(argv[argv.index("--air-density") + 1], "1.225")

    def test_build_argv_group_writes_curves_json(self):
        rows = [self._rows(**{"_row": 2, "_name_extra": "x"}),
                self._rows(**{"_row": 3, "wtg": "b.wtg", "air-density": 1.0})]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.wtg").write_text("x", encoding="utf-8")
            (Path(tmp) / "b.wtg").write_text("x", encoding="utf-8")
            calls = eb.build_argv("turbine", rows, "MUPLocalDb_x_verify", False, None,
                                  [Path(tmp)], None, None, Path(tmp) / "payload")
            self.assertEqual(len(calls), 1)
            argv = calls[0]
            path = Path(argv[argv.index("--curves-json") + 1])
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([c["air-density"] for c in payload["curves"]], [1.225, 1.0])
        self.assertEqual([c["version-name"] for c in payload["curves"]],
                         ["版本 (1)", "版本 (1)"])
        self.assertTrue(payload["curves"][0]["wtg"].endswith("a.wtg"))
        self.assertEqual(argv[argv.index("--name") + 1], "WT1")
        self.assertNotIn("--air-density", argv)   # 密度属于每条曲线，不落到机型本体


class TestCurvesJsonLoader(unittest.TestCase):
    def test_loader_reads_curves(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "curves.json"
            path.write_text(json.dumps({"curves": [
                {"wtg": "a.wtg", "air-density": 1.225, "version-name": "标况"},
                {"wtg": "b.wtg", "air-density": 1.0}]}, ensure_ascii=False),
                encoding="utf-8")
            res = t.load_curve_sources(path)
            self.assertTrue(res.ok, res.message)
            sources = res.data["curve_sources"]
            self.assertEqual([s.air_density for s in sources], [1.225, 1.0])
            self.assertEqual([s.version_name for s in sources], ["标况", None])

    def test_loader_rejects_bad_shapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"curves": [{"air-density": 1.0}]}), encoding="utf-8")
            self.assertEqual(t.load_curve_sources(bad).code, t.ImportCode.INPUT)
            bad2 = Path(tmp) / "bad2.json"
            bad2.write_text(json.dumps({"curves": [{"wtg": "a.wtg", "air-density": 0}]}),
                            encoding="utf-8")
            self.assertEqual(t.load_curve_sources(bad2).code, t.ImportCode.INPUT)
            bad3 = Path(tmp) / "bad3.json"
            bad3.write_text("not json", encoding="utf-8")
            self.assertEqual(t.load_curve_sources(bad3).code, t.ImportCode.INPUT)


if __name__ == "__main__":
    unittest.main()
