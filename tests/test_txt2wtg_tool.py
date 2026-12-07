# -*- coding: utf-8 -*-
"""专家工具箱「功率曲线 TXT → .wtg」服务层测试（无 GUI）。"""

import os
import shutil
import tempfile
import unittest

import mup_turbine_import
import wt_txt2wtg_tool as t2w


SAMPLE = """功率曲线（示例）
风速 功率 推力系数
# 注释行
3.0 120.0 0.964
3.5 318.0 0.868
4.0 599.0 0.789
"""


def _write(path, text, encoding="utf-8"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding=encoding, newline="\n") as handle:
        handle.write(text)
    return path


class TxtToWtgServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="txt2wtg_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.src = _write(os.path.join(self.tmp, "10MW_D230.txt"), SAMPLE)

    def _generate(self, **overrides):
        params = dict(
            input_path=self.src,
            output_path=os.path.join(self.tmp, "10MW_D230.wtg"),
            rotor_diameter="230", rated_power="10000",
            cut_in="3.0", cut_out="25.0", air_density="1.225",
            hub_height="180", manufacturer="CRRC",
        )
        params.update(overrides)
        return t2w.generate_file(**params)

    def test_default_output_and_name_guess(self):
        self.assertTrue(t2w.default_output_path(self.src).endswith("10MW_D230.wtg"))
        guess = t2w.guess_params_from_name(self.src)
        self.assertEqual(guess["rated_power"], 10000.0)
        self.assertEqual(guess["rotor_diameter"], 230.0)

    def test_load_skips_header_comments_and_blank(self):
        result = t2w.load_curve(self.src)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["points"]), 3)
        self.assertEqual(result["points"][0], (3.0, 120.0, 0.964))

    def test_gbk_input_is_readable(self):
        path = os.path.join(self.tmp, "gbk.txt")
        with open(path, "wb") as handle:
            handle.write(SAMPLE.encode("gb18030"))
        result = t2w.load_curve(path)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["points"]), 3)

    def test_generate_writes_mup_parsable_wtg(self):
        result = self._generate()
        self.assertTrue(result["ok"], result)
        self.assertTrue(os.path.isfile(result["path"]))
        self.assertEqual(result["points"], 3)
        parsed = mup_turbine_import.parse_wtg(result["path"])
        self.assertTrue(parsed.ok, parsed.message)
        self.assertEqual(len(parsed.data["points"]), 3)
        self.assertAlmostEqual(parsed.data["points"][0]["thrust_ct"], 0.964)
        with open(result["path"], encoding="utf-8") as handle:
            xml = handle.read()
        self.assertIn('RotorDiameter="230.0"', xml)
        self.assertIn('ManufacturerName="CRRC"', xml)
        self.assertIn('AirDensity="1.225"', xml)
        self.assertIn("ThrustCoEfficient=\"0.964\"", xml)

    def test_output_without_suffix_gets_wtg(self):
        target = os.path.join(self.tmp, "noext")
        result = self._generate(output_path=target)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["path"].endswith(".wtg"))

    def test_refuses_non_wtg_suffix(self):
        result = self._generate(output_path=os.path.join(self.tmp, "out.txt"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "output")

    def test_refuses_to_overwrite_input_txt(self):
        result = self._generate(output_path=self.src)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "output")

    def test_existing_output_requires_overwrite_and_backs_up(self):
        first = self._generate()
        self.assertTrue(first["ok"], first)
        with open(first["path"], "rb") as handle:
            before = handle.read()
        again = self._generate()
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "exists")
        overwrite = self._generate(overwrite=True)
        self.assertTrue(overwrite["ok"], overwrite)
        self.assertTrue(overwrite["backup"])
        self.assertTrue(os.path.isfile(overwrite["backup"]))
        with open(overwrite["backup"], "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_invalid_params_are_rejected(self):
        result = self._generate(rotor_diameter="0", rated_power="abc")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "params")
        self.assertIn("风轮直径", result["error"])
        self.assertIn("额定功率", result["error"])

    def test_cut_in_must_be_less_than_cut_out(self):
        result = self._generate(cut_in="30", cut_out="25")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "params")
        self.assertIn("切入风速必须小于切出风速", result["error"])

    def test_warnings_do_not_block_generation(self):
        path = _write(os.path.join(self.tmp, "desc.txt"),
                      "3.0 120.0 0.964\n2.5 318.0 0.868\n"
                      "4.0 599.0 0.789\n")
        result = self._generate(input_path=path,
                                output_path=os.path.join(self.tmp, "desc.wtg"))
        self.assertTrue(result["ok"], result)
        self.assertTrue(any("下降" in w for w in result["warnings"]))

    def test_empty_curve_is_rejected(self):
        path = _write(os.path.join(self.tmp, "empty.txt"), "风速 功率 推力\n")
        result = self._generate(input_path=path,
                                output_path=os.path.join(self.tmp, "empty.wtg"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "input")


if __name__ == "__main__":
    unittest.main()
