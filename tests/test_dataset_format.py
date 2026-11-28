# encoding: utf-8
"""mup_dataset：.NET DataSet BinaryFormatter 线格式的字节级金样与 G15 文本。

金样来源（真机 PowerShell/.NET Framework 4.8 + BinaryFormatter，与本模块无关）：
· nrbf_dataset_turbine_3rows.b64 / nrbf_dataset_turbine_empty.b64 —— gen2.ps1 生成；
· pcm_w1_production.b64 —— 生产库真实 PCM blob（11 行 × 11 字符串列）。
读→写 round-trip 必须逐字节相同；G15 期望值由同机 `[double].ToString("G15")` 采集。
"""
import base64
import math
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_dataset as mds

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> bytes:
    text = (FIXTURES / name).read_text(encoding="ascii")
    return base64.b64decode("".join(text.split()))


def _spec_from(data: mds.DatasetData) -> mds.DatasetSpec:
    return mds.DatasetSpec(data.table_name, tuple(data.columns),
                           tuple(tuple(row) for row in data.rows),
                           dataset_name=data.dataset_name, locale_lcid=data.locale_lcid)


class TestGoldenRoundTrip(unittest.TestCase):
    def test_turbine_3rows_golden_is_byte_exact(self):
        gold = _load("nrbf_dataset_turbine_3rows.b64")
        self.assertEqual(len(gold), 6215)
        data = mds.read_dataset(gold)
        self.assertEqual(data.table_name, "curvevalues")
        self.assertEqual([(c.name, c.kind) for c in data.columns],
                         [("bin", "single"), ("value", "single")])
        self.assertEqual(data.locale_lcid, 30724)
        self.assertEqual(len(data.rows), 3)
        self.assertEqual(data.rows[0], (3.0, 0.5))
        self.assertEqual(data.rows[1], (4.0, 0.6000000238418579))
        self.assertAlmostEqual(data.rows[2][1], 0.7, places=6)
        self.assertEqual(mds.serialize_dataset(_spec_from(data)), gold)

    def test_turbine_empty_table_golden_is_byte_exact(self):
        gold = _load("nrbf_dataset_turbine_empty.b64")
        self.assertEqual(len(gold), 6053)
        data = mds.read_dataset(gold)
        self.assertEqual(data.table_name, "curvevalues")
        self.assertEqual(data.rows, [])
        self.assertEqual(mds.serialize_dataset(_spec_from(data)), gold)

    def test_production_pcm_golden_is_byte_exact(self):
        gold = _load("pcm_w1_production.b64")
        self.assertEqual(len(gold), 20984)
        data = mds.read_dataset(gold)
        self.assertEqual(data.dataset_name, "NewDataSet")
        self.assertEqual(data.table_name, "computation_point")
        self.assertEqual([c.name for c in data.columns], list(
            ("key", "subKey", "elementId", "idPoint", "labelPoint",
             "XPoint", "YPoint", "ZPoint", "HPoint", "posres", "HZCoordType")))
        self.assertTrue(all(c.kind == "string" for c in data.columns))
        self.assertEqual(len(data.rows), 11)
        self.assertEqual(data.rows[0][0], "MainPoint")
        self.assertEqual(data.rows[0][4], "W1")
        self.assertEqual(mds.serialize_dataset(_spec_from(data)), gold)


class TestWriterValidation(unittest.TestCase):
    def test_unknown_column_kind_rejected(self):
        with self.assertRaises(mds.DatasetError):
            mds.ColumnSpec("n", "int32")

    def test_row_width_mismatch_rejected(self):
        with self.assertRaises(mds.DatasetError):
            mds.DatasetSpec("t", (mds.ColumnSpec("a", "string"),), (("x", "y"),))

    def test_string_column_rejects_number_and_single_rejects_nan(self):
        with self.assertRaises(mds.DatasetError):
            mds.DatasetSpec("t", (mds.ColumnSpec("a", "string"),), ((1,),))
        with self.assertRaises(mds.DatasetError):
            mds.DatasetSpec("t", (mds.ColumnSpec("a", "single"),), ((math.nan,),))

    def test_read_rejects_garbage_and_truncation(self):
        with self.assertRaises(mds.DatasetError):
            mds.read_dataset(b"not a nrbf stream")
        gold = _load("nrbf_dataset_turbine_3rows.b64")
        with self.assertRaises(mds.DatasetError):
            mds.read_dataset(gold[:200])


class TestG15Format(unittest.TestCase):
    """期望文本由真机 .NET Framework 4.8 采集（PowerShell + InvariantCulture）。"""

    CASES = (
        (0.0, "0"),
        (0.0 * -1.0, "0"),  # .NET Framework 对 -0.0 输出 "0"（非 .NET Core 的 "-0"）
        (1.0, "1"),
        (0.1, "0.1"),
        (0.33333333333333331, "0.333333333333333"),
        (0.0001, "0.0001"),
        (0.00001, "1E-05"),
        (1e14, "100000000000000"),
        (1e15, "1E+15"),
        (123456789012345.0, "123456789012345"),
        (1234567890123456.0, "1.23456789012346E+15"),
        (1.2345678901234567, "1.23456789012346"),
        (38561055.0, "38561055"),
        (1412.07726791352, "1412.07726791352"),
        (0.10000000149011612, "0.100000001490116"),
        (2.5e-10, "2.5E-10"),
        (math.nan, "NaN"),
        (math.inf, "Infinity"),
        (-math.inf, "-Infinity"),
    )

    def test_cases(self):
        for value, expected in self.CASES:
            self.assertEqual(mds.format_double_g15(value), expected, repr(value))


if __name__ == "__main__":
    unittest.main()