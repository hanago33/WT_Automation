# encoding: utf-8
"""大风场 / 限功率全链补缺：静态前置、argv 三态、写者 Pin、发送预检证据。

全程用 fake DB / 桩与纯函数，不连真库、不起 GUI/HASP、不启动子进程。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402
import mup_send_host as msh  # noqa: E402
import mup_synthesis_import as si  # noqa: E402


class TestLargeParkStaticGates(unittest.TestCase):
    def _tables(self, **synthesis):
        tables = {sheet: [] for sheet in eb.SHEET_COLUMNS}
        tables["site"] = [{"name": "样例站", "case-name": "WT", "_row": 2}]
        row = {"site": "样例站", "name": "综合1", "_row": 2}
        row.update(synthesis)
        tables["synthesis"] = [row]
        return tables

    def test_large_park_switch_without_writer_row_is_warning_by_existing_ruling(self):
        tables = self._tables(**{"wake-large-park-computation": 1, "clone-from": "库内综合"})
        errors, warnings = eb.validate_tables(tables, [])
        self.assertEqual(errors, [])
        hit = [item for item in warnings if "large-park 行" in item]
        self.assertEqual(len(hit), 1, warnings)
        self.assertIn("W24 既有裁决", hit[0])
        self.assertIn("warning", hit[0])

    def test_large_park_switch_with_writer_row_has_no_warning(self):
        tables = self._tables(**{"wake-large-park-computation": 1, "clone-from": "库内综合"})
        tables["large-park"] = [{"analysis": "综合1", "polygon-geojson": None, "_row": 2}]
        errors, warnings = eb.validate_tables(tables, [])
        self.assertEqual(errors, [])
        self.assertFalse([item for item in warnings if "large-park 行" in item])

    def test_kforced_param_token_is_rejected_before_any_write(self):
        tables = self._tables(**{"clone-from": "库内综合",
                                 "params": "SpeedReductionModelPark_DecayConstants=2;SpeedReductionModelPark_KForced=1"})
        errors, _ = eb.validate_tables(tables, [])
        hit = [item for item in errors if "KForced" in item]
        self.assertEqual(len(hit), 1, errors)
        self.assertIn("PARAM_PINS", hit[0])

    def test_blank_params_and_small_park_values_do_not_fabricate_defaults(self):
        tables = self._tables(**{"clone-from": "库内综合",
                                 "params": None,
                                 "wake-large-park-computation": None})
        errors, warnings = eb.validate_tables(tables, [])
        self.assertEqual(errors, [])
        self.assertFalse([item for item in warnings if "KForced" in item or "large-park 行" in item])
        argv = eb.build_argv("synthesis", tables["synthesis"], "MUPLocalDb_x_verify",
                             False, "样例站", [], None, None)[0]
        for flag in ("--wake-large-park-computation", "--param", "--compute-curtailment"):
            self.assertNotIn(flag, argv)

    def test_explicit_large_park_and_curtailment_argv_are_forwarded(self):
        tables = self._tables(**{"seed": True,
                                 "reference-climatology": "M1",
                                 "configuration": "Nomapping",
                                 "wake-large-park-computation": 1,
                                 "compute-curtailment": True})
        tables["large-park"] = [{"analysis": "综合1", "_row": 2}]
        tables["curtailment"] = [{"analysis": "综合1", "name": "R1", "_row": 2}]
        argv = eb.build_argv("synthesis", tables["synthesis"], "MUPLocalDb_x_verify",
                             False, "样例站", [], None, None)[0]
        self.assertEqual(argv[argv.index("--wake-large-park-computation") + 1], "1")
        self.assertIn("--compute-curtailment", argv)
        park_argv = eb.build_argv("large-park", tables["large-park"],
                                  "MUPLocalDb_x_verify", False, "样例站", [], None, None)[0]
        self.assertEqual(park_argv[:2], ["--analysis", "综合1"])


class TestSynthesisWriterPin(unittest.TestCase):
    def test_kforced_is_not_whitelisted_even_for_internal_callers(self):
        with mock.patch.object(si, "PARAM_WHITELIST",
                               dict(si.PARAM_WHITELIST,
                                    SpeedReductionModelPark_KForced="real")):
            spec = si.SynthesisSpec(site="样例站", seed=True,
                                    param=["SpeedReductionModelPark_KForced=1"])
            issues = spec.validate()
        hit = [item.message for item in issues if "KForced" in item.message]
        self.assertEqual(len(hit), 1, [item.message for item in issues])
        self.assertIn("PARAM_PINS", hit[0])


class TestWraPreflightLargeParkEvidence(unittest.TestCase):
    def _query(self, *, curt="0", large="0", large_rows=None, dir_step="1",
               dir_max="360"):
        large_rows = large_rows or [[1, 1, 1]]

        def query(db, sql):
            if "SELECT c.Id FROM dbo.Cases" in sql:
                return [["case-1"]]
            if "Global_ParallelCore" in sql and "GROUP BY" not in sql:
                return [["1", "8", "0", curt, large, dir_step, dir_max]]
            if "dbo.WRAAnalysisLargeParkConfiguration" in sql:
                return large_rows
            if "dbo.Files f " in sql and "LargeParkFile_Id" in sql:
                return [large_rows[0][2]]
            if "dbo.CurtailmentConstraints" in sql:
                return [["0"]]
            if "CASE WHEN co.Id IS NULL" in sql:
                return [["11111111-2222-3333-4444-555555555555", "1",
                         "DASCFDObject", "1"]]
            if "a.Id<>" in sql:
                return [["0"]]
            if "LEFT JOIN dbo.Elements el" in sql:
                return [["0"]]
            if "c.Id=a.ReferenceClimatology_Id" in sql:
                return [["1", "1", "1"]]
            if "m.ComputationId=c.ComputationId" in sql:
                return [["0", "0"]]
            if "AS null_clim" in sql:
                return [["0", "0", "0"]]
            if "IsFromPostCFD=1" in sql:
                return [["0"]]
            if "dbo.WROutputs" in sql:
                return [["1", "0"]]
            if "ISNULL(Name,'') FROM dbo.Cases" in sql:
                return [["样例站"]]
            if "SELECT Id FROM dbo.Cases" in sql:
                return [["case-1"]]
            if "FROM dbo.WRAAnalysis a JOIN dbo.ComputationObject" in sql:
                return [["analysis-1", "综合1", "1", "comp-1"]]
            return []
        return query

    def _run(self, query):
        waiter = lambda **kwargs: {"status": "completed", "reason": "fake", "counts": {}}
        return msh.wra_preflight(query, "MUPLocalDb_x_verify", "case-1", "综合1",
                                 apply=True, waiter=waiter, wait_once=True)

    def test_enabled_features_are_recorded_in_preflight(self):
        frame = self._run(self._query(curt="1", large="1"))
        self.assertEqual(frame["enabled"], {"curtailment": True, "largePark": True})
        names = {check["name"] for check in frame["checks"]}
        for name in ("curtailment_rules", "large_park_config",
                     "large_park_thrust_curve", "large_park_files",
                     "compute_large_park"):
            self.assertIn(name, names)

    def test_large_park_missing_polygon_or_curve_fails_closed(self):
        for rows in ([1, None, 1], [1, 1, 0]):
            with self.subTest(rows=rows):
                frame = self._run(self._query(large="1", large_rows=[rows]))
                self.assertFalse(frame["ok"])
                failed = {check["name"] for check in frame["checks"] if not check["ok"]}
                self.assertTrue(failed & {"large_park_thrust_curve", "large_park_files"})

    def test_small_park_off_does_not_require_large_park_inputs(self):
        frame = self._run(self._query(curt="0", large="0", large_rows=[[0, 0, 0]]))
        self.assertEqual(frame["enabled"], {"curtailment": False, "largePark": False})
        checks = {check["name"]: check for check in frame["checks"]}
        for name in ("large_park_config", "large_park_thrust_curve", "large_park_files"):
            self.assertTrue(checks[name]["ok"], checks[name])

    def test_direction_step_one_passes(self):
        frame = self._run(self._query())
        checks = {check["name"]: check for check in frame["checks"]}
        self.assertTrue(checks["direction_step"]["ok"], checks["direction_step"])
        self.assertTrue(checks["direction_max"]["ok"], checks["direction_max"])

    def test_direction_step_other_than_one_blocks_send(self):
        # 2026-12-03：非 1° 的方向步长会在集群计算时抛 AddValuesAtY，发送前拦下。
        frame = self._run(self._query(dir_step="10"))
        self.assertFalse(frame["ok"])
        failed = {check["name"]: check for check in frame["checks"] if not check["ok"]}
        self.assertIn("direction_step", failed)
        self.assertIn("只能取 1°", failed["direction_step"]["detail"])

    def test_direction_max_other_than_360_blocks_send(self):
        # 2026-12-03 内网对照实验：350° 的方向轴上限定 351–360° 段缺值，综合算不出来。
        frame = self._run(self._query(dir_max="350"))
        self.assertFalse(frame["ok"])
        failed = {check["name"]: check for check in frame["checks"] if not check["ok"]}
        self.assertIn("direction_max", failed)
        self.assertIn("必须为 360°", failed["direction_max"]["detail"])


if __name__ == "__main__":
    unittest.main()
