# encoding: utf-8
"""把 `mup_excel_build.SHEET_COLUMNS` 导出成扁平列清单（CSV + 按 sheet 拆分）。

为什么有这个脚本：`docs/09-规范与手册/Excel列清单_20261112.csv` 是 2026-11-12 手工
导出的快照，没有生成脚本、日期写死在文件名里，到 2026-11-16 已经落后 25 列（221 → 246），
而现场工程师拿它当「Excel 里到底能填什么」的检索表。快照式命名 + 无生成器 = 必然过期。

所以：**导出物不再带日期**，同名覆盖，`README.md` 里记生成时间与命令；
`tests/test_excel_columns_catalog.py` 拿导出物和 `SHEET_COLUMNS` 对账，漏更新即红。

列序即 `SHEET_COLUMNS` 的键序（也是模板/位置型调用方的列序，见手册 §8）。

用法（仓库根）：

    py -3.11 tools/export_excel_columns.py            # 写默认位置
    py -3.11 tools/export_excel_columns.py --out x.csv --dir x/   # 写别处
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import mup_excel_build as eb  # noqa: E402  （脚本入口：需要先修 sys.path）

DEFAULT_CSV = BASE_DIR / "docs" / "09-规范与手册" / "Excel列清单.csv"
DEFAULT_DIR = BASE_DIR / "docs" / "09-规范与手册" / "Excel列清单"

HEADER = ["sheet", "order", "column", "type", "required", "choices", "note"]

# 按 sheet 拆分的文件名前缀：01_project.csv … 14_export_result.csv
# 编号 = SHEET_ORDER（链上的执行顺序）；2026-11-24 插入 config 后整组后移，
# 旧的 08_mapping…13_export_result 文件由同一波删除，避免两套编号并存。
SHEET_FILE_PREFIX = {
    "project": "01_project", "site": "02_site", "terrain": "03_terrain",
    "roughness": "04_roughness", "weather": "05_weather", "turbine": "06_turbine",
    "element": "07_element", "mapping": "08_mapping", "config": "09_config",
    "cfd": "10_cfd", "synthesis": "11_synthesis", "curtailment": "12_curtailment",
    "large-park": "13_large_park", "export-result": "14_export_result",
}


def rows_for_sheet(sheet: str) -> list[list[str]]:
    """一个 sheet 的列 → CSV 行（order 从 1 起，= `SHEET_COLUMNS` 的键序）。"""
    rows: list[list[str]] = []
    for order, (column, spec) in enumerate(eb.SHEET_COLUMNS[sheet].items(), start=1):
        choices = spec.get("choices") or ()
        rows.append([
            sheet, str(order), column, spec["type"],
            "Y" if spec.get("required") else "",
            "|".join(str(choice) for choice in choices),
            spec.get("note") or "",
        ])
    return rows


def all_rows() -> list[list[str]]:
    return [row for sheet in eb.SHEET_COLUMNS for row in rows_for_sheet(sheet)]


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    """UTF-8 BOM + CRLF：Excel 直接双击打开不乱码（旧清单就是这个格式）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\r\n")
        writer.writerow(HEADER)
        writer.writerows(rows)


def _readme(per_sheet: dict[str, int], total: int) -> str:
    lines = [
        "# Excel 列清单（按 sheet 拆分）",
        "",
        "> 由 `py -3.11 tools/export_excel_columns.py` 从 `mup_excel_build.SHEET_COLUMNS` "
        "生成，**不要手改**。",
        "> 当前列数合计 {} 列；生成时间见 git 历史（本文件刻意不写时间戳，"
        "重跑应零 diff）。".format(total),
        "",
        "改列定义后重跑上面这条命令；`tests/test_excel_columns_catalog.py` 会拿导出物"
        "和 `SHEET_COLUMNS` 对账，漏更新即红。",
        "",
    ]
    for sheet, count in per_sheet.items():
        lines.append("- `{}.csv` — {} 列".format(SHEET_FILE_PREFIX[sheet], count))
    lines += ["", "合计 **{} 个 sheet / {} 列**。".format(len(per_sheet), total), ""]
    return "\n".join(lines)


def export(csv_path: Path = DEFAULT_CSV, out_dir: Path = DEFAULT_DIR) -> dict[str, int]:
    """写扁平 CSV + 每 sheet 一份 + README；返回 {sheet: 列数}。

    输出**不含时间戳**：重跑应零 diff，否则每次生成都会制造无意义变更。
    """
    rows = all_rows()
    _write_csv(csv_path, rows)
    per_sheet: dict[str, int] = {}
    for sheet in eb.SHEET_COLUMNS:
        sheet_rows = rows_for_sheet(sheet)
        per_sheet[sheet] = len(sheet_rows)
        _write_csv(out_dir / "{}.csv".format(SHEET_FILE_PREFIX[sheet]), sheet_rows)
    (out_dir / "README.md").write_text(
        _readme(per_sheet, len(rows)), encoding="utf-8")
    return per_sheet


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出 Excel 建站列清单")
    parser.add_argument("--csv", default=str(DEFAULT_CSV), help="扁平 CSV 输出路径")
    parser.add_argument("--dir", default=str(DEFAULT_DIR), help="按 sheet 拆分的输出目录")
    args = parser.parse_args(argv)
    per_sheet = export(Path(args.csv), Path(args.dir))
    print("导出 {} 个 sheet / {} 列 → {}".format(
        len(per_sheet), sum(per_sheet.values()), args.csv))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
