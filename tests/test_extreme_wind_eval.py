# encoding: utf-8
"""wt_extreme_wind 极风评估（五倍风速法 / 一年一遇法）测试。"""
import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wt_extreme_wind as wew  # noqa: E402


def _write_tim(path, rows, headers=None):
    """写一份 Windographer 文本 TIM；rows = [(datetime_text, [values...]), ...]。"""
    headers = headers or ["Date/Time", "Speed 180 m Test [m/s]",
                          "Direction 180 m Test [°]"]
    lines = [
        "Created 2026/12/14 by test",
        "",
        "Latitude = N 39.212039",
        "Longitude = E 118.727875",
        "",
        "\t".join(headers),
    ]
    for stamp, values in rows:
        lines.append("\t".join([stamp] + [str(v) for v in values]))
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


def _ramp_rows(count=600, start=1.0, step=0.02):
    rows = []
    for index in range(count):
        stamp = "2024/01/01 {:02d}:{:02d}".format(
            (index // 6) % 24, (index % 6) * 10)
        rows.append((stamp, [start + index * step]))
    return rows


class ExtremeWindEvalTests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _tim(self, name, rows, headers=None):
        path = os.path.join(self._tmp.name, name)
        _write_tim(path, rows, headers)
        return path

    def test_parse_tim_speeds_reads_height_and_values(self):
        path = self._tim("m1-tim.txt", _ramp_rows(120))
        layers = wew.parse_tim_speeds(path)
        self.assertEqual(len(layers), 1)
        self.assertEqual(layers[0]["height"], 180.0)
        self.assertEqual(len(layers[0]["speeds"]), 120)
        self.assertAlmostEqual(layers[0]["speeds"][0], 1.0)
        self.assertAlmostEqual(layers[0]["speeds"][-1], 1.0 + 119 * 0.02)

    def test_parse_tim_speeds_handles_multiple_heights(self):
        headers = ["Date/Time", "Speed 100 m Test [m/s]",
                   "Speed 180 m Test [m/s]"]
        rows = [("2024/01/01 00:00", [4.0, 6.0]),
                ("2024/01/01 00:10", [5.0, 7.0])]
        path = self._tim("multi-tim.txt", rows, headers)
        layers = wew.parse_tim_speeds(path)
        self.assertEqual([layer["height"] for layer in layers], [100.0, 180.0])
        self.assertEqual([layer["speeds"] for layer in layers],
                         [[4.0, 5.0], [6.0, 7.0]])

    def test_parse_tim_rejects_missing_and_internal_files(self):
        with self.assertRaises(ValueError):
            wew.parse_tim_speeds(os.path.join(self._tmp.name, "nope-tim.txt"))
        internal = os.path.join(self._tmp.name, "internal.tim")
        with open(internal, "wb") as fh:
            fh.write(b"VERSION2.0\x00\x00binary")
        with self.assertRaises(ValueError):
            wew.parse_tim_speeds(internal)

    def test_assess_speeds_five_times_and_one_year(self):
        speeds = [value for _, values in _ramp_rows(600) for value in values]
        result = wew.assess_speeds(speeds)
        mean = sum(speeds) / len(speeds)
        self.assertAlmostEqual(result["mean_speed"], mean)
        self.assertAlmostEqual(result["five_times_empirical"], 5.0 * mean)
        self.assertAlmostEqual(result["one_year_v1"], max(speeds))
        self.assertAlmostEqual(result["one_year_v50"], 1.25 * max(speeds))
        self.assertAlmostEqual(result["one_year_ve50"],
                               1.25 * max(speeds) * 1.4)
        # 样本足够时用 Weibull 解析值；无 k 时才回退经验 5 倍。
        self.assertIsNotNone(result["weibull_k"])
        self.assertAlmostEqual(result["five_times_v50"],
                               result["five_times_weibull"])

    def test_evaluate_project_takes_max_across_masts_and_heights(self):
        low = self._tim("low-tim.txt", _ramp_rows(400, start=2.0, step=0.01))
        high = self._tim("high-tim.txt", _ramp_rows(400, start=6.0, step=0.02))
        result = wew.evaluate_project([
            {"mastName": "LOW", "tim": low},
            {"mastName": "HIGH", "tim": high},
        ])
        self.assertEqual(result["mast_count"], 2)
        self.assertEqual(result["layer_count"], 2)
        five_values = [row["five_times_v50"] for row in result["rows"]]
        one_values = [row["one_year_v50"] for row in result["rows"]]
        self.assertAlmostEqual(result["five_times_v50"], max(five_values))
        self.assertAlmostEqual(result["one_year_v50"], max(one_values))
        # 高风速塔的结果应成为全场取值。
        best = max(result["rows"], key=lambda row: row["five_times_v50"])
        self.assertEqual(best["mast"], "HIGH")

    def test_evaluate_project_reports_errors_without_raising(self):
        result = wew.evaluate_project([
            {"mastName": "M1", "tim": os.path.join(self._tmp.name, "x-tim.txt")},
            {"mastName": "M2", "tim": ""},
        ])
        self.assertEqual(result["rows"], [])
        self.assertIsNone(result["five_times_v50"])
        self.assertIsNone(result["one_year_v50"])
        self.assertEqual(len(result["errors"]), 2)
        self.assertIn("M1", result["errors"][0])
        self.assertIn("M2", result["errors"][1])

    def test_method_value_and_gust_factor(self):
        path = self._tim("m1-tim.txt", _ramp_rows(300))
        result = wew.evaluate_project([{"mastName": "M1", "tim": path}])
        mean_value = wew.method_value(result, "five_times", gust=False)
        gust_value = wew.method_value(result, "five_times", gust=True)
        self.assertAlmostEqual(gust_value, mean_value * 1.4)
        self.assertIsNone(wew.method_value(result, "manual", gust=False))

    def test_format_evaluation_mentions_max_and_method(self):
        path = self._tim("m1-tim.txt", _ramp_rows(300))
        result = wew.evaluate_project([{"mastName": "M1", "tim": path}])
        five_text = wew.format_evaluation(result, "five_times", gust=False)
        one_text = wew.format_evaluation(result, "one_year", gust=True)
        self.assertIn("五倍风速法", five_text)
        self.assertIn("取最大值", five_text)
        self.assertIn("M1", five_text)
        self.assertIn("一年一遇法", one_text)
        self.assertIn("Ve50", one_text)
        manual_text = wew.format_evaluation(result, "manual", gust=False)
        self.assertIn("参考评估", manual_text)
        self.assertIn("五倍风速法", manual_text)

    def test_evaluate_project_finds_tim_under_raw_input_dir(self):
        """已构建项目 tim 指向空的 03-WT输入：按塔名回到 00-原始输入 兜底。"""
        work = os.path.join(self._tmp.name, "proj")
        raw = os.path.join(work, "00-原始输入", "CS1801")
        os.makedirs(raw)
        tim_path = os.path.join(raw, "CS1801-180m-tim.txt")
        _write_tim(tim_path, _ramp_rows(400))
        result = wew.evaluate_project(
            [{"mastName": "CS1801", "tim": ""}], work)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["mast_count"], 1)
        self.assertIsNotNone(result["five_times_v50"])
        self.assertIsNotNone(result["one_year_v50"])

    def test_evaluate_project_falls_back_when_tim_unparseable(self):
        """tim 指向 03-WT输入 里不存在的文件：兜底扫描仍能评估。"""
        work = os.path.join(self._tmp.name, "proj")
        raw = os.path.join(work, "00-原始输入", "CS1802")
        os.makedirs(raw)
        _write_tim(os.path.join(raw, "CS1802-180m-tim.txt"),
                   _ramp_rows(400, start=4.0))
        missing = os.path.join(work, "03-WT输入", "CS1802", "CS1802-tim.txt")
        result = wew.evaluate_project(
            [{"mastName": "CS1802", "tim": missing}], work)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["layer_count"], 1)

    def test_find_project_tim_skips_output_dirs_and_other_masts(self):
        work = os.path.join(self._tmp.name, "proj")
        out = os.path.join(work, "04-WT输出")
        os.makedirs(out)
        _write_tim(os.path.join(out, "CS1801-180m-tim.txt"), _ramp_rows(100))
        self.assertEqual(wew.find_project_tim(work, "CS1801"), "")
        raw = os.path.join(work, "00-原始输入")
        os.makedirs(raw)
        _write_tim(os.path.join(raw, "CS2537-180m-tim.txt"), _ramp_rows(100))
        self.assertEqual(wew.find_project_tim(work, "CS2536"), "")
        # CS1801 不能误配 CS18010（塔名后紧跟数字，不是同一座塔）。
        _write_tim(os.path.join(raw, "CS18010-180m-tim.txt"), _ramp_rows(100))
        self.assertEqual(wew.find_project_tim(work, "CS1801"), "")

    def test_fit_weibull_returns_none_for_tiny_sample(self):
        self.assertIsNone(wew.fit_weibull([1.0, 2.0, 3.0]))
        fit = wew.fit_weibull([float(v) for _, values in _ramp_rows(200)
                               for v in values])
        self.assertIsNotNone(fit)
        self.assertGreater(fit["a"], 0.0)
        self.assertGreater(fit["k"], 0.0)
        self.assertTrue(math.isfinite(fit["k"]))


if __name__ == "__main__":
    unittest.main()
