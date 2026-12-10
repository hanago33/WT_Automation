# encoding: utf-8
""".wtg 功率单位回归：文件 W、曲线对象/库内 blob kW。

证据（MUP 1.10.1 原生 IL，MTDWindTurbineCurves.dll
`CreatePowerCurvesFromWTG`）：PowerOutput 解析后 `ldc.r4 1000.0 / div`，
曲线编辑器按 kW 显示。内网 2026-12-10 实测：文件写 kW（6250）时，
MUP 曲线显示 6.25 kW，整体小 1000 倍；文件写 W（6250000）才显示 6250 kW。
"""
import os
import sys
import tempfile
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TXT2WTG_DIR = os.path.join(BASE_DIR, "txt2wtg")
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, TXT2WTG_DIR)

import mup_turbine_import as mti  # noqa: E402
import txt2wtg_core as core  # noqa: E402

CURVE = [(3.0, 0.0, 0.82), (6.0, 2158.0, 0.664), (10.0, 6250.0, 0.30),
         (20.0, 6250.0, 0.05), (25.0, 6250.0, 0.05)]


class WtgPowerUnitTest(unittest.TestCase):
    def test_generate_wtg_writes_poweroutput_in_watts(self):
        xml = core.generate_wtg(CURVE, rotor_diameter=220.0, rated_power=6250.0,
                                cut_in=3.0, cut_out=25.0)
        self.assertIn('PowerOutput="2158000.0"', xml)
        self.assertIn('PowerOutput="6250000.0"', xml)
        self.assertNotIn('PowerOutput="6250.0"', xml)

    def test_roundtrip_generated_file_parses_back_to_kw(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = os.path.join(tmp, "curve.txt")
            with open(txt, "w", encoding="utf-8") as handle:
                for ws, power, ct in CURVE:
                    handle.write("{}\t{}\t{}\n".format(ws, power, ct))
            wtg = os.path.join(tmp, "WT6250D220_A.4.wtg")
            out, _data, _warnings = core.convert_file(
                txt, wtg, rotor_diameter=220.0, rated_power=6250.0,
                verbose=False)
            parsed = mti.parse_wtg(out)
            self.assertTrue(parsed.ok, parsed.message)
            self.assertNotIn("警告", parsed.message)
            points = parsed.data["points"]
            self.assertEqual(points[-1]["power_kw"], 6250.0)
            self.assertEqual(points[1]["power_kw"], 2158.0)
            design = mti.derive_design(
                [mti.CurvePoint(p["wind_speed"], p["power_kw"], p["thrust_ct"])
                 for p in points])
            self.assertEqual(design.rated_power_mw, 6.25)
            self.assertEqual(design.theoretical_rated_power_kw, 6250.0)

    def test_legacy_kw_file_is_flagged(self):
        """旧文件（PowerOutput 写 kW）解析后要给出 1000 倍口径警告。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.wtg")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<WindTurbineGenerator FormatVersion="1.01" '
                    'Description="WT6250D220 (6250 kW)" RotorDiameter="220">\n'
                    '  <PerformanceTable AirDensity="1.225"><DataTable>\n'
                    '    <DataPoint WindSpeed="3.0" PowerOutput="0.0" '
                    'ThrustCoEfficient="0.8"/>\n'
                    '    <DataPoint WindSpeed="10.0" PowerOutput="6250.0" '
                    'ThrustCoEfficient="0.3"/>\n'
                    '  </DataTable></PerformanceTable>\n'
                    '</WindTurbineGenerator>\n')
            parsed = mti.parse_wtg(path)
            self.assertTrue(parsed.ok, parsed.message)
            self.assertIn("警告", parsed.message)
            self.assertEqual(parsed.data["points"][-1]["power_kw"], 6.25)

    def test_blob_power_values_stay_in_kw(self):
        points = [mti.CurvePoint(ws, kw, ct) for ws, kw, ct in CURVE]
        cells = mti._blob_cells(points, "power")
        self.assertEqual(cells[0], (3.0, 0.0))
        self.assertEqual(cells[1], (6.0, 2158.0))
        self.assertEqual(cells[-1], (25.0, 6250.0))
        # 推力仍按 Ct 原值写入
        thrust = mti._blob_cells(points, "thrust")
        self.assertEqual(thrust[1][1], 0.664)


if __name__ == "__main__":
    unittest.main()
