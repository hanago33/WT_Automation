# encoding: utf-8
"""综合方向步长：引擎只对 1° 自洽（2026-12-03 内网第 14 步计算失败取证）。

覆盖：
  · mup_direction_grid.direction_step_problem 的判定；
  · SynthesisSpec.validate 的显式输入期拒绝；
  · _guard_parameter_semantics 对克隆源/默认键继承值的写库前拒绝。

不连库、不起子进程。
"""
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_direction_grid as dg  # noqa: E402
import mup_excel_build as eb  # noqa: E402
import mup_synthesis_import as si  # noqa: E402
import mup_weather_import as mw  # noqa: E402


class TestDirectionStepProblem(unittest.TestCase):
    def test_one_is_accepted(self):
        for token in (1, 1.0, "1", "1.0", " 1.0 "):
            with self.subTest(token=token):
                self.assertIsNone(dg.direction_step_problem(token))

    def test_other_steps_are_rejected_with_engine_reason(self):
        for token in (10, 22.5, 2.5, 0.5, 0.1, "10", "9.5E-1"):
            with self.subTest(token=token):
                problem = dg.direction_step_problem(token)
                self.assertIsNotNone(problem, token)
                self.assertIn("只能取 1°", problem)
                self.assertIn("y is not contained in the list", problem)
                self.assertIn("与风速步长/上限无关", problem)

    def test_non_positive_and_missing_are_rejected(self):
        for token in (0, 0.0, "-1", None, "", "NULL", "abc", math.nan, math.inf):
            with self.subTest(token=token):
                problem = dg.direction_step_problem(token)
                self.assertIsNotNone(problem, token)


class TestDirectionMaxProblem(unittest.TestCase):
    def test_360_is_accepted(self):
        for token in (360, 360.0, "360", "360.0", " 360.0 "):
            with self.subTest(token=token):
                self.assertIsNone(dg.direction_max_problem(token))

    def test_partial_circle_is_rejected(self):
        # 2026-12-03 内网对照实验：手工 GUI 建的综合默认 360 算通，自动 350 全部失败。
        for token in (350, 355.5, 359, 360.5, "350"):
            with self.subTest(token=token):
                problem = dg.direction_max_problem(token)
                self.assertIsNotNone(problem, token)
                self.assertIn("必须为 360°", problem)
                self.assertIn("351–360°", problem)
                self.assertIn("发生一个或多个错误", problem)

    def test_non_positive_and_missing_are_rejected(self):
        for token in (0, 0.0, "-1", None, "", "NULL", "abc", math.nan, math.inf):
            with self.subTest(token=token):
                self.assertIsNotNone(dg.direction_max_problem(token))


class TestSpecValidation(unittest.TestCase):
    def test_explicit_bad_step_is_input_error(self):
        spec = si.SynthesisSpec(site="DEMO", matrix_dir_step=10.0)
        issues = spec.validate()
        hit = [i for i in issues if i.message.startswith("--matrix-dir-step")]
        self.assertEqual(len(hit), 1, [i.message for i in issues])
        self.assertEqual(hit[0].code, mw.ImportCode.INPUT)
        self.assertIn("只能取 1°", hit[0].message)

    def test_explicit_bad_max_is_input_error(self):
        spec = si.SynthesisSpec(site="DEMO", matrix_dir_max=350.0)
        issues = spec.validate()
        hit = [i for i in issues if i.message.startswith("--matrix-dir-max")]
        self.assertEqual(len(hit), 1, [i.message for i in issues])
        self.assertEqual(hit[0].code, mw.ImportCode.INPUT)
        self.assertIn("必须为 360°", hit[0].message)

    def test_explicit_one_and_360_pass(self):
        spec = si.SynthesisSpec(site="DEMO", matrix_dir_max=360.0,
                                matrix_dir_step=1.0)
        self.assertFalse([i for i in spec.validate()
                          if i.message.startswith("--matrix-dir-")])


class TestValidateTables(unittest.TestCase):
    """校验期（写任何库行之前）就拦住显式非 1 值。"""

    def _tables(self, **synthesis):
        tables = {sheet: [] for sheet in eb.SHEET_COLUMNS}
        tables["site"] = [{"name": "样例站", "case-name": "WT", "_row": 2}]
        row = {"site": "样例站", "name": "综合1", "clone-from": "库内综合", "_row": 2}
        row.update(synthesis)
        tables["synthesis"] = [row]
        return tables

    def test_explicit_bad_step_is_chain_error(self):
        errors, _ = eb.validate_tables(
            self._tables(**{"matrix-dir-step": 10.0}), [])
        hit = [item for item in errors if "matrix-dir-step" in item]
        self.assertEqual(len(hit), 1, errors)
        self.assertIn("synthesis 第 2 行", hit[0])
        self.assertIn("只能取 1°", hit[0])

    def test_explicit_bad_max_is_chain_error(self):
        errors, _ = eb.validate_tables(
            self._tables(**{"matrix-dir-max": 350.0}), [])
        hit = [item for item in errors if "matrix-dir-max" in item]
        self.assertEqual(len(hit), 1, errors)
        self.assertIn("synthesis 第 2 行", hit[0])
        self.assertIn("必须为 360°", hit[0])

    def test_blank_or_engine_grid_is_accepted(self):
        for values in ({"matrix-dir-max": None, "matrix-dir-step": None},
                       {"matrix-dir-max": 360.0, "matrix-dir-step": 1.0}):
            with self.subTest(values=values):
                errors, _ = eb.validate_tables(self._tables(**values), [])
                self.assertFalse([item for item in errors
                                  if "matrix-dir-" in item], errors)


class TestParameterSemanticsGuard(unittest.TestCase):
    def test_inherited_bad_step_fails_closed(self):
        res = si._guard_parameter_semantics(
            {"Global_ParallelCore": "4", "Global_ComputeIec": "1",
             "MatrixDimensions_DirectionMaxValue": "360",
             "MatrixDimensions_DirectionStep": "10"},
            "克隆源 综合1")
        self.assertIsNotNone(res)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("克隆源 综合1", res.message)
        self.assertIn("只能取 1°", res.message)
        self.assertIn("未写库", res.message)

    def test_inherited_bad_max_fails_closed(self):
        res = si._guard_parameter_semantics(
            {"Global_ParallelCore": "4", "Global_ComputeIec": "1",
             "MatrixDimensions_DirectionMaxValue": "350",
             "MatrixDimensions_DirectionStep": "1"},
            "克隆源 综合1")
        self.assertIsNotNone(res)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("MatrixDimensions_DirectionMaxValue", res.message)
        self.assertIn("必须为 360°", res.message)
        self.assertIn("未写库", res.message)

    def test_inherited_engine_grid_passes(self):
        for max_token in ("360", "360.0"):
            with self.subTest(max_token=max_token):
                self.assertIsNone(si._guard_parameter_semantics(
                    {"Global_ParallelCore": "4", "Global_ComputeIec": "1",
                     "MatrixDimensions_DirectionMaxValue": max_token,
                     "MatrixDimensions_DirectionStep": "1"}, "克隆源"))
        # sqlcmd 的浮点渲染形态（1.0）同样放行
        self.assertIsNone(si._guard_parameter_semantics(
            {"Global_ParallelCore": "4", "Global_ComputeIec": "1",
             "MatrixDimensions_DirectionMaxValue": "360.0",
             "MatrixDimensions_DirectionStep": "1.0"}, "克隆源"))


if __name__ == "__main__":
    unittest.main()
