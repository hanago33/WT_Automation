"""Structured comparison tool for MUP manual vs offline Excel exports.

Usage:
    python tools/compare_mup_exports.py <manual.xlsx> <auto.xlsx> [--json]
    python tools/compare_mup_exports.py --manual-dir <dir> --auto-dir <dir> [--json]

Exit codes:
    0: All compared aspects match with zero differences.
    1: One or more differences found.
    2: Invalid arguments or unreadable file.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.worksheet.worksheet import Worksheet

DEFAULT_BASELINE_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("m1_total", "清苑自动化测试_S1 总表.xlsx", "清苑自动化测试-m1_S1.xlsx"),
    ("m1_iec", "清苑自动化测试_S1_IEC m1.xlsx", "清苑自动化测试-m1_S1_IEC.xlsx"),
    ("m4_total", "清苑自动化测试_S2 总表.xlsx", "清苑自动化测试-m4_S2.xlsx"),
    ("m4_iec", "清苑自动化测试_S2_IEC m4.xlsx", "清苑自动化测试-m4_S2_IEC.xlsx"),
    ("m10_total", "清苑自动化测试_S3 总表.xlsx", "清苑自动化测试-m10_S3.xlsx"),
    ("m10_iec", "清苑自动化测试_S3_IEC m10.xlsx", "清苑自动化测试-m10_S3_IEC.xlsx"),
)


@dataclass
class SheetDiff:
    sheet: str
    bounds_diff: dict[str, Any] | None = None
    state_diff: dict[str, str] | None = None
    merged_missing_in_auto: list[str] = field(default_factory=list)
    merged_extra_in_auto: list[str] = field(default_factory=list)
    value_diffs: list[dict[str, Any]] = field(default_factory=list)
    number_format_diffs: list[dict[str, Any]] = field(default_factory=list)
    style_diffs: list[dict[str, Any]] = field(default_factory=list)
    row_height_diffs: list[dict[str, Any]] = field(default_factory=list)
    col_width_diffs: list[dict[str, Any]] = field(default_factory=list)

    def total_issues(self, *, include_styles: bool = True, include_dimensions: bool = True) -> int:
        count = (
            (1 if self.bounds_diff else 0)
            + (1 if self.state_diff else 0)
            + len(self.merged_missing_in_auto)
            + len(self.merged_extra_in_auto)
            + len(self.value_diffs)
            + len(self.number_format_diffs)
        )
        if include_styles:
            count += len(self.style_diffs)
        if include_dimensions:
            count += len(self.row_height_diffs) + len(self.col_width_diffs)
        return count


@dataclass
class WorkbookDiff:
    manual_path: str
    auto_path: str
    sheet_order_match: bool
    manual_sheets: list[str]
    auto_sheets: list[str]
    missing_sheets: list[str] = field(default_factory=list)
    extra_sheets: list[str] = field(default_factory=list)
    sheet_diffs: list[SheetDiff] = field(default_factory=list)

    def total_issues(self, *, include_styles: bool = True, include_dimensions: bool = True) -> int:
        base = (0 if self.sheet_order_match else 1) + len(self.missing_sheets) + len(self.extra_sheets)
        return base + sum(
            sd.total_issues(include_styles=include_styles, include_dimensions=include_dimensions)
            for sd in self.sheet_diffs
        )


def _color_repr(color_obj: Any) -> str | None:
    if color_obj is None:
        return None
    ctype = getattr(color_obj, "type", None)
    if ctype == "rgb":
        rgb = getattr(color_obj, "rgb", None)
        if rgb in (None, "00000000"):
            return None
        return f"rgb:{rgb}"
    if ctype == "theme":
        return f"theme:{getattr(color_obj, 'theme', None)}:{getattr(color_obj, 'tint', 0.0):.3f}"
    if ctype == "indexed":
        idx = getattr(color_obj, "indexed", None)
        if idx in (None, 64):
            return None
        return f"idx:{idx}"
    return None


def _style_signature(cell: Cell) -> dict[str, Any]:
    font = cell.font
    fill = cell.fill
    border = cell.border
    align = cell.alignment
    return {
        "font": (
            font.name if font else None,
            font.size if font else None,
            bool(font.bold) if font else False,
            bool(font.italic) if font else False,
            _color_repr(font.color) if font else None,
        ),
        "fill": (
            fill.fill_type if fill and fill.fill_type not in (None, "none") else None,
            _color_repr(fill.start_color) if fill and fill.fill_type not in (None, "none") else None,
        ),
        "border": (
            border.left.style if border and border.left else None,
            border.right.style if border and border.right else None,
            border.top.style if border and border.top else None,
            border.bottom.style if border and border.bottom else None,
        ),
        "align": (
            align.horizontal if align else None,
            align.vertical if align else None,
            bool(align.wrap_text) if align else False,
        ),
    }


def _values_equal(a: Any, b: Any, float_tol: float) -> bool:
    if type(a) is not type(b):
        if isinstance(a, (int, float)) and not isinstance(a, bool) and isinstance(b, (int, float)) and not isinstance(b, bool):
            return abs(float(a) - float(b)) <= float_tol
        return False
    if isinstance(a, float):
        if math.isnan(a) and math.isnan(b):
            return True
        return abs(a - b) <= float_tol
    return a == b


def _non_empty_bounds(ws: Worksheet) -> tuple[int, int]:
    max_r = 0
    max_c = 0
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is not None or cell.has_style and (
                (cell.border and any(getattr(cell.border, s).style for s in ("left", "right", "top", "bottom")))
                or (cell.fill and cell.fill.fill_type not in (None, "none"))
            ):
                if cell.row > max_r:
                    max_r = cell.row
                if cell.column > max_c:
                    max_c = cell.column
    return max_r or ws.max_row, max_c or ws.max_column


def _compare_sheets(
    ws_m: Worksheet,
    ws_a: Worksheet,
    *,
    float_tol: float,
    max_diffs_per_kind: int,
) -> SheetDiff:
    sd = SheetDiff(sheet=ws_m.title)
    if (ws_m.max_row, ws_m.max_column) != (ws_a.max_row, ws_a.max_column):
        sd.bounds_diff = {
            "manual": [ws_m.max_row, ws_m.max_column],
            "auto": [ws_a.max_row, ws_a.max_column],
        }
    if ws_m.sheet_state != ws_a.sheet_state:
        sd.state_diff = {"manual": ws_m.sheet_state, "auto": ws_a.sheet_state}

    merges_m = {str(r) for r in ws_m.merged_cells.ranges}
    merges_a = {str(r) for r in ws_a.merged_cells.ranges}
    sd.merged_missing_in_auto = sorted(merges_m - merges_a)
    sd.merged_extra_in_auto = sorted(merges_a - merges_m)

    max_r = max(ws_m.max_row, ws_a.max_row)
    max_c = max(ws_m.max_column, ws_a.max_column)
    for r in range(1, max_r + 1):
        for c in range(1, max_c + 1):
            cm = ws_m.cell(r, c)
            ca = ws_a.cell(r, c)
            coord = cm.coordinate
            if not _values_equal(cm.value, ca.value, float_tol):
                if len(sd.value_diffs) < max_diffs_per_kind:
                    sd.value_diffs.append(
                        {
                            "cell": coord,
                            "manual": cm.value,
                            "manual_type": type(cm.value).__name__,
                            "auto": ca.value,
                            "auto_type": type(ca.value).__name__,
                        }
                    )
            if cm.value is not None or ca.value is not None:
                if cm.number_format != ca.number_format:
                    if len(sd.number_format_diffs) < max_diffs_per_kind:
                        sd.number_format_diffs.append(
                            {
                                "cell": coord,
                                "manual": cm.number_format,
                                "auto": ca.number_format,
                            }
                        )
            sm = _style_signature(cm)
            sa = _style_signature(ca)
            if sm != sa and (cm.value is not None or ca.value is not None or sm["border"] != (None, None, None, None) or sa["border"] != (None, None, None, None)):
                changed_parts = {
                    k: {"manual": sm[k], "auto": sa[k]}
                    for k in sm
                    if sm[k] != sa[k]
                }
                if changed_parts and len(sd.style_diffs) < max_diffs_per_kind:
                    sd.style_diffs.append({"cell": coord, "diffs": changed_parts})

    for r in range(1, max_r + 1):
        hm = ws_m.row_dimensions[r].height if r in ws_m.row_dimensions else None
        ha = ws_a.row_dimensions[r].height if r in ws_a.row_dimensions else None
        if hm != ha and not (hm is not None and ha is not None and abs(hm - ha) <= 0.1):
            if len(sd.row_height_diffs) < max_diffs_per_kind:
                sd.row_height_diffs.append({"row": r, "manual": hm, "auto": ha})

    all_cols = sorted(set(ws_m.column_dimensions.keys()) | set(ws_a.column_dimensions.keys()))
    for col in all_cols:
        wm = ws_m.column_dimensions[col].width if col in ws_m.column_dimensions else None
        wa = ws_a.column_dimensions[col].width if col in ws_a.column_dimensions else None
        if wm != wa and not (wm is not None and wa is not None and abs(wm - wa) <= 0.1):
            if len(sd.col_width_diffs) < max_diffs_per_kind:
                sd.col_width_diffs.append({"col": col, "manual": wm, "auto": wa})

    return sd


def compare_workbooks(
    manual_path: str | Path,
    auto_path: str | Path,
    *,
    float_tol: float = 0.0,
    max_diffs_per_kind: int = 200,
) -> WorkbookDiff:
    wb_m = load_workbook(manual_path, data_only=False)
    wb_a = load_workbook(auto_path, data_only=False)
    try:
        sheets_m = list(wb_m.sheetnames)
        sheets_a = list(wb_a.sheetnames)
        missing = [s for s in sheets_m if s not in wb_a.sheetnames]
        extra = [s for s in sheets_a if s not in wb_m.sheetnames]
        common = [s for s in sheets_m if s in wb_a.sheetnames]
        sheet_diffs: list[SheetDiff] = []
        for s in common:
            sd = _compare_sheets(
                wb_m[s],
                wb_a[s],
                float_tol=float_tol,
                max_diffs_per_kind=max_diffs_per_kind,
            )
            if sd.total_issues() > 0:
                sheet_diffs.append(sd)
        return WorkbookDiff(
            manual_path=str(manual_path),
            auto_path=str(auto_path),
            sheet_order_match=sheets_m == sheets_a,
            manual_sheets=sheets_m,
            auto_sheets=sheets_a,
            missing_sheets=missing,
            extra_sheets=extra,
            sheet_diffs=sheet_diffs,
        )
    finally:
        wb_m.close()
        wb_a.close()


def _format_text(diff: WorkbookDiff, *, include_styles: bool, include_dimensions: bool) -> str:
    lines = [
        f"MANUAL: {diff.manual_path}",
        f"AUTO:   {diff.auto_path}",
        f"Sheet order match: {diff.sheet_order_match} (manual={len(diff.manual_sheets)}, auto={len(diff.auto_sheets)})",
    ]
    if diff.missing_sheets:
        lines.append(f"  Missing sheets in auto: {diff.missing_sheets}")
    if diff.extra_sheets:
        lines.append(f"  Extra sheets in auto:   {diff.extra_sheets}")
    for sd in diff.sheet_diffs:
        cnt = sd.total_issues(include_styles=include_styles, include_dimensions=include_dimensions)
        if cnt == 0:
            continue
        lines.append(
            f"  [Sheet: {sd.sheet}] bounds={sd.bounds_diff} state={sd.state_diff} "
            f"val={len(sd.value_diffs)} nf={len(sd.number_format_diffs)} "
            f"merges(-/+)=({len(sd.merged_missing_in_auto)}/{len(sd.merged_extra_in_auto)}) "
            f"style={len(sd.style_diffs)} row_h={len(sd.row_height_diffs)} col_w={len(sd.col_width_diffs)}"
        )
        for vd in sd.value_diffs[:15]:
            lines.append(
                f"    VAL {vd['cell']}: manual={vd['manual']!r} ({vd['manual_type']}) "
                f"vs auto={vd['auto']!r} ({vd['auto_type']})"
            )
        if len(sd.value_diffs) > 15:
            lines.append(f"    ... +{len(sd.value_diffs) - 15} more value diffs")
        for nfd in sd.number_format_diffs[:10]:
            lines.append(f"    NF  {nfd['cell']}: manual={nfd['manual']!r} vs auto={nfd['auto']!r}")
        if sd.merged_missing_in_auto:
            lines.append(f"    MERGES missing: {sd.merged_missing_in_auto}")
        if sd.merged_extra_in_auto:
            lines.append(f"    MERGES extra:   {sd.merged_extra_in_auto}")
        if include_styles and sd.style_diffs:
            for st in sd.style_diffs[:8]:
                lines.append(f"    STY {st['cell']}: {st['diffs']}")
            if len(sd.style_diffs) > 8:
                lines.append(f"    ... +{len(sd.style_diffs) - 8} more style diffs")
        if include_dimensions and (sd.row_height_diffs or sd.col_width_diffs):
            if sd.row_height_diffs:
                lines.append(f"    ROW_H: {sd.row_height_diffs[:6]}")
            if sd.col_width_diffs:
                lines.append(f"    COL_W: {sd.col_width_diffs[:6]}")
    total = diff.total_issues(include_styles=include_styles, include_dimensions=include_dimensions)
    lines.append(f"TOTAL ISSUES: {total}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare manual and automated MUP Excel workbooks")
    parser.add_argument("manual_path", nargs="?", help="Path to manual Excel file")
    parser.add_argument("auto_path", nargs="?", help="Path to automated Excel file")
    parser.add_argument("--baseline-dir", help="Directory containing 人工导出 and 自动化程序输出")
    parser.add_argument("--manual-dir", help="Directory containing manual baseline files")
    parser.add_argument("--auto-dir", help="Directory containing automated export files")
    parser.add_argument("--float-tol", type=float, default=0.0, help="Numeric comparison tolerance (default: 0.0)")
    parser.add_argument("--ignore-styles", action="store_true", help="Ignore font/fill/border/alignment diffs in exit code")
    parser.add_argument("--ignore-dimensions", action="store_true", help="Ignore row height and column width diffs in exit code")
    parser.add_argument("--max-diffs", type=int, default=200, help="Max diffs recorded per category per sheet")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args(argv)

    pairs: list[tuple[str, Path, Path]] = []
    if args.manual_path and args.auto_path:
        pairs.append(("pair", Path(args.manual_path), Path(args.auto_path)))
    else:
        baseline_root = args.baseline_dir or os.environ.get("MUP_COMPARE_BASELINE_DIR")
        manual_dir = Path(args.manual_dir) if args.manual_dir else (Path(baseline_root) / "人工导出" if baseline_root else None)
        auto_dir = Path(args.auto_dir) if args.auto_dir else (Path(baseline_root) / "自动化程序输出" if baseline_root else None)
        if manual_dir is None or auto_dir is None:
            parser.error("Provide either <manual_path> <auto_path>, --baseline-dir, or --manual-dir and --auto-dir")
        for label, m_name, a_name in DEFAULT_BASELINE_PAIRS:
            pairs.append((label, manual_dir / m_name, auto_dir / a_name))

    results: list[tuple[str, WorkbookDiff]] = []
    for label, m_path, a_path in pairs:
        if not m_path.exists() or not a_path.exists():
            print(f"[ERROR] Missing file for {label}: manual={m_path} auto={a_path}", file=sys.stderr)
            return 2
        results.append(
            (
                label,
                compare_workbooks(
                    m_path,
                    a_path,
                    float_tol=args.float_tol,
                    max_diffs_per_kind=args.max_diffs,
                ),
            )
        )

    include_styles = not args.ignore_styles
    include_dimensions = not args.ignore_dimensions
    total_issues = sum(
        d.total_issues(include_styles=include_styles, include_dimensions=include_dimensions)
        for _, d in results
    )

    if args.json:
        payload = {
            "total_issues": total_issues,
            "pairs": [
                {
                    "label": label,
                    "issues": diff.total_issues(
                        include_styles=include_styles,
                        include_dimensions=include_dimensions,
                    ),
                    "diff": asdict(diff),
                }
                for label, diff in results
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for label, diff in results:
            print(f"=== {label} ===")
            print(_format_text(diff, include_styles=include_styles, include_dimensions=include_dimensions))
            print()

    return 0 if total_issues == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
