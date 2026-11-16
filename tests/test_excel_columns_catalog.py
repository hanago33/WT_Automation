# -*- coding: utf-8 -*-
"""列清单导出物 vs `SHEET_COLUMNS` 对账：漏跑导出脚本就红。

为什么要有这条测试：`docs/09-规范与手册/Excel列清单*.csv` 曾经是手工导出的带日期快照，
没有生成器，结果到 2026-11-16 已经落后 25 列（221 → 246）。现在由
`tools/export_excel_columns.py` 生成，但「有生成器」本身不防过期——改了列定义不重跑，
文件照样旧。这条测试把「导出物必须等于当前定义」变成可执行约束。

不连库、不跑 MUP、不写仓库内文件（导出重跑到临时目录比对）。
"""
import csv
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mup_excel_build as eb
from tools import export_excel_columns as exporter

DOCS = Path(__file__).resolve().parents[1] / "docs" / "09-规范与手册"


def _read_csv(path: Path) -> list[list[str]]:
    """按导出时的格式读回（UTF-8 BOM + CRLF）。"""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [row for row in csv.reader(handle)]


class TestCatalogMatchesColumns(unittest.TestCase):
    def test_flat_csv_is_current(self):
        rows = _read_csv(exporter.DEFAULT_CSV)
        self.assertEqual(rows[0], exporter.HEADER)
        self.assertEqual(rows[1:], exporter.all_rows(),
                         "docs/09-规范与手册/Excel列清单.csv 与 SHEET_COLUMNS 不一致，"
                         "请重跑 py -3.11 tools/export_excel_columns.py")

    def test_per_sheet_csvs_are_current(self):
        for sheet in eb.SHEET_COLUMNS:
            with self.subTest(sheet=sheet):
                path = exporter.DEFAULT_DIR / "{}.csv".format(
                    exporter.SHEET_FILE_PREFIX[sheet])
                self.assertTrue(path.exists(), "缺少 {}".format(path))
                rows = _read_csv(path)
                self.assertEqual(rows[0], exporter.HEADER)
                self.assertEqual(rows[1:], exporter.rows_for_sheet(sheet),
                                 "{} 与 SHEET_COLUMNS['{}'] 不一致，请重跑导出脚本"
                                 .format(path.name, sheet))

    def test_every_sheet_has_a_file_prefix(self):
        """新增 sheet 忘了配 SHEET_FILE_PREFIX → 导出直接 KeyError，提前抓。"""
        self.assertEqual(list(exporter.SHEET_FILE_PREFIX), list(eb.SHEET_COLUMNS))

    def test_readme_counts_are_current(self):
        per_sheet = {sheet: len(exporter.rows_for_sheet(sheet))
                     for sheet in eb.SHEET_COLUMNS}
        total = sum(per_sheet.values())
        text = (exporter.DEFAULT_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("当前列数合计 {} 列".format(total), text)
        self.assertIn("合计 **{} 个 sheet / {} 列**".format(len(per_sheet), total), text)
        for sheet, count in per_sheet.items():
            name = exporter.SHEET_FILE_PREFIX[sheet]
            self.assertIn("- `{}.csv` — {} 列".format(name, count), text)

    def test_readme_has_no_timestamp(self):
        """README 写死时间戳 → 每次重跑都制造无意义 diff。"""
        text = (exporter.DEFAULT_DIR / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("生成时间：", text)

    def test_export_is_idempotent(self):
        """重跑到临时目录，产物必须与仓库内文件逐字节相同。"""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            exporter.export(out / "flat.csv", out)
            self.assertEqual((out / "flat.csv").read_bytes(),
                             exporter.DEFAULT_CSV.read_bytes())
            for sheet in eb.SHEET_COLUMNS:
                name = "{}.csv".format(exporter.SHEET_FILE_PREFIX[sheet])
                self.assertEqual((out / name).read_bytes(),
                                 (exporter.DEFAULT_DIR / name).read_bytes(),
                                 "{} 重跑导出后有差异".format(name))
            self.assertEqual((out / "README.md").read_bytes(),
                             (exporter.DEFAULT_DIR / "README.md").read_bytes())


class TestCatalogContent(unittest.TestCase):
    def test_order_follows_column_key_order(self):
        """order 是位置型调用方的列序（手册 §8），必须等于 SHEET_COLUMNS 键序。"""
        for sheet, columns in eb.SHEET_COLUMNS.items():
            with self.subTest(sheet=sheet):
                rows = exporter.rows_for_sheet(sheet)
                self.assertEqual([r[2] for r in rows], list(columns))
                self.assertEqual([r[1] for r in rows],
                                 [str(i) for i in range(1, len(columns) + 1)])

    def test_required_flag_matches_spec(self):
        for sheet, columns in eb.SHEET_COLUMNS.items():
            for row in exporter.rows_for_sheet(sheet):
                with self.subTest(sheet=sheet, column=row[2]):
                    spec = columns[row[2]]
                    self.assertEqual(row[4], "Y" if spec.get("required") else "")

    def test_choices_joined_with_pipe(self):
        for sheet, columns in eb.SHEET_COLUMNS.items():
            for row in exporter.rows_for_sheet(sheet):
                choices = columns[row[2]].get("choices") or ()
                with self.subTest(sheet=sheet, column=row[2]):
                    self.assertEqual(row[5], "|".join(str(c) for c in choices))


if __name__ == "__main__":
    unittest.main()
