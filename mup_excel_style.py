"""Shared rounding, enum, and Excel styling helpers matching MUP 1.10.1 COM exports."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP
import struct
from typing import Iterable

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Color, Font, PatternFill, Side
from openpyxl.worksheet.worksheet import Worksheet

FONT_NAME = "宋体"
FONT_SIZE = 11
COLOR_BLACK_THEME = Color(theme=1)

FONT_DEFAULT = Font(name=FONT_NAME, size=FONT_SIZE, bold=False, italic=False, color=COLOR_BLACK_THEME)
FONT_BOLD = Font(name=FONT_NAME, size=FONT_SIZE, bold=True, italic=False, color=COLOR_BLACK_THEME)
FONT_BOLD_ITALIC = Font(name=FONT_NAME, size=FONT_SIZE, bold=True, italic=True, color=COLOR_BLACK_THEME)
FONT_ITALIC = Font(name=FONT_NAME, size=FONT_SIZE, bold=False, italic=True, color=COLOR_BLACK_THEME)
FONT_NOT_IEC = Font(name=FONT_NAME, size=FONT_SIZE, bold=True, italic=False, color="FFFF0000")

FILL_LIGHT_SKY_BLUE = PatternFill(fill_type="solid", start_color="FF87CEFA", end_color="FF87CEFA")

ALIGN_VCENTER = Alignment(vertical="center")
ALIGN_CENTER = Alignment(horizontal="center", vertical="center")
ALIGN_CENTER_WRAP = Alignment(horizontal="center", vertical="center", wrap_text=True)
ALIGN_LEFT_VCENTER_WRAP = Alignment(vertical="center", wrap_text=True)

SIDE_MEDIUM = Side(style="medium", color="000000")
SIDE_DOUBLE = Side(style="double", color="000000")

COMPLEXITY_CLASS_NAMES: dict[int, str] = {
    0: "NotComplex",
    1: "L",
    2: "M",
    3: "H",
}

FATIGUE_SKY_BLUE_COLS: frozenset[int] = frozenset({14, 15, 17, 19, 22, 23, 25, 26})
FATIGUE_TEXT_BOOL_COLS: frozenset[int] = frozenset({14, 17})
ULTIMATE_SKY_BLUE_COLS: frozenset[int] = frozenset({14, 16, 17, 18, 19, 20})
ULTIMATE_TEXT_BOOL_COLS: frozenset[int] = frozenset({17, 18, 19, 20})

IEC4_FATIGUE_GROUP_BOUNDS: tuple[tuple[int, int], ...] = (
    (1, 5),
    (6, 9),
    (10, 11),
    (12, 15),
    (16, 17),
    (18, 19),
    (20, 23),
    (24, 26),
)

IEC4_ULTIMATE_GROUP_BOUNDS: tuple[tuple[int, int], ...] = (
    (1, 5),
    (6, 9),
    (10, 11),
    (12, 17),
    (18, 18),
    (19, 19),
    (20, 20),
)


def excel_number(q: Decimal) -> int | float:
    """Return int when integral, otherwise float, matching Excel COM stored types."""
    if q == q.to_integral_value():
        return int(q)
    return float(q)


def round_decimal_away_from_zero(dec: Decimal, digits: int) -> int | float:
    """Round Decimal using MidpointRounding.AwayFromZero."""
    quantum = Decimal(1) if digits <= 0 else Decimal(10) ** -digits
    return excel_number(dec.quantize(quantum, rounding=ROUND_HALF_UP))


def single_to_decimal(value: float) -> Decimal:
    """Match .NET C# `(decimal)(float)value` conversion (7 significant digits)."""
    f32 = struct.unpack("<f", struct.pack("<f", float(value)))[0]
    if f32 == 0.0:
        return Decimal(0)
    return Decimal(f"{f32:.7g}")


def round_single_away_from_zero(value: float, digits: int) -> int | float:
    """Match `MTD.Mathematics.MTDFunctionsMath.Round(float, int)`."""
    if math.isnan(value) or math.isinf(value):
        return value
    return round_decimal_away_from_zero(single_to_decimal(value), digits)


def round_double_away_from_zero(value: float, digits: int) -> int | float:
    """Match `MTD.Mathematics.MTDFunctionsMath.Round(double, int)` on IEEE-754 float64."""
    if math.isnan(value) or math.isinf(value):
        return value
    return round_decimal_away_from_zero(Decimal(repr(float(value))), digits)


def format_complexity_class(raw: float | int | None) -> str:
    """Map WRP DataSense 82 (`ComplexityClass`) enum int to MUP enum string."""
    if raw is None or (isinstance(raw, float) and math.isnan(raw)):
        return "NotComplex"
    return COMPLEXITY_CLASS_NAMES.get(int(raw), str(int(raw)))


def set_workbook_default_font(wb: Workbook) -> None:
    """Match Chinese Excel COM default Normal font (`宋体` 11pt)."""
    if wb._fonts:
        wb._fonts[0] = FONT_DEFAULT
    if "Normal" in wb.named_styles:
        wb._named_styles["Normal"].font = FONT_DEFAULT


def border_around(
    ws: Worksheet,
    min_row: int,
    max_row: int,
    min_col: int,
    max_col: int,
    side: Side = SIDE_DOUBLE,
) -> None:
    """Replicate Excel COM `Range.BorderAround(LineStyle, Weight)` preserving inner borders."""
    for r in range(min_row, max_row + 1):
        for c in range(min_col, max_col + 1):
            cell = ws.cell(r, c)
            old = cell.border
            cell.border = Border(
                left=side if c == min_col else old.left,
                right=side if c == max_col else old.right,
                top=side if r == min_row else old.top,
                bottom=side if r == max_row else old.bottom,
            )


def apply_synthesis_grid_style(
    ws: Worksheet,
    header_row: int,
    first_data_row: int,
    last_data_row: int,
    num_cols: int,
    header_height: float,
) -> None:
    """Apply MUP `StylingAndFormattingWorkSheets` borders, fonts, and trailing border column."""
    ws.row_dimensions[header_row].height = header_height
    ws.row_dimensions[last_data_row].height = 14.25

    for c in range(1, num_cols + 1):
        hc = ws.cell(header_row, c)
        hc.font = FONT_BOLD
        hc.alignment = ALIGN_CENTER_WRAP
        hc.border = Border(left=SIDE_MEDIUM, right=SIDE_MEDIUM, top=SIDE_MEDIUM)

    for r in range(first_data_row, last_data_row + 1):
        is_first = r == first_data_row
        is_last = r == last_data_row
        for c in range(1, num_cols + 1):
            cell = ws.cell(r, c)
            cell.font = FONT_BOLD if (is_first and c == 1 and header_row != 2) else FONT_DEFAULT
            cell.alignment = ALIGN_VCENTER
            cell.border = Border(
                left=None if c == 2 else SIDE_MEDIUM,
                right=SIDE_MEDIUM,
                top=SIDE_MEDIUM if is_first else None,
                bottom=SIDE_MEDIUM if is_last else None,
            )
        # MUP StylingAndFormattingWorkSheets applies Borders across nbCols+1 cols,
        # leaving a styled blank cell in column num_cols+1 for every data row.
        trailing = ws.cell(r, num_cols + 1)
        trailing.font = FONT_DEFAULT

    if header_row == 2:
        ws.row_dimensions[1].height = 14.25


def set_range_number_format(
    ws: Worksheet,
    min_row: int,
    max_row: int,
    min_col: int,
    max_col: int,
    number_format: str = "@",
    font: Font | None = FONT_DEFAULT,
    alignment: Alignment | None = ALIGN_VCENTER,
) -> None:
    """Apply number_format (and optional font/alignment) over a rectangular range."""
    for r in range(min_row, max_row + 1):
        for c in range(min_col, max_col + 1):
            cell = ws.cell(r, c)
            cell.number_format = number_format
            if font is not None:
                cell.font = font
            if alignment is not None:
                cell.alignment = alignment


def apply_iec4_header_and_table_styles(
    ws: Worksheet,
    num_turbines: int,
    ult_base_row: int,
    merge_specs: Iterable[tuple[int, int, int, int]],
) -> None:
    """Apply MUP WriteSheetHeaderEdition4 + StyleFormattingEdition4 layout styling."""
    ws.column_dimensions["A"].width = 9.0

    # Row heights matching MUP Excel COM auto/explicit sizing
    ws.row_dimensions[1].height = 54.0
    ws.row_dimensions[3].height = 14.25
    ws.row_dimensions[4].height = 15.0
    for r in range(5, 11):
        ws.row_dimensions[r].height = 14.25
    ws.row_dimensions[11].height = 69.0

    fat_first = 12
    fat_last = 11 + num_turbines
    for r in range(fat_first, fat_last + 1):
        ws.row_dimensions[r].height = 27.75 if (r == fat_first or r == fat_last) else 27.0
    ws.row_dimensions[fat_last + 1].height = 14.25

    # Ultimate section rows relative to ult_base_row (= 17 + num_turbines)
    ws.row_dimensions[ult_base_row + 1].height = 14.25
    ws.row_dimensions[ult_base_row + 2].height = 15.0
    for r in range(ult_base_row + 3, ult_base_row + 9):
        ws.row_dimensions[r].height = 14.25
    ws.row_dimensions[ult_base_row + 9].height = 82.5

    ult_first = ult_base_row + 10
    ult_last = ult_first + num_turbines - 1
    for r in range(ult_first, ult_last + 1):
        ws.row_dimensions[r].height = 27.75 if (r == ult_first or r == ult_last) else 27.0
    ws.row_dimensions[ult_last + 1].height = 14.25

    # Default font & alignment on header cells
    ws.cell(1, 1).font = FONT_DEFAULT
    ws.cell(1, 1).alignment = ALIGN_LEFT_VCENTER_WRAP

    # Title merged boxes and category boxes
    for r1, c1, r2, c2 in merge_specs:
        ws.merge_cells(start_row=r1, start_column=c1, end_row=r2, end_column=c2)
        for rr in range(r1, r2 + 1):
            for cc in range(c1, c2 + 1):
                ws.cell(rr, cc).font = FONT_DEFAULT
        top_left = ws.cell(r1, c1)
        top_left.font = FONT_DEFAULT
        top_left.alignment = ALIGN_CENTER_WRAP
        if c1 == 18 and c2 == 18 and (r2 - r1) == 2:
            # MUP WriteSheetHeaderEdition4 calls BorderAround on R(base+7):R(base+8) rather than +9,
            # leaving R(base+7..9) with left double border and R(base+7) top double border after merge.
            for rr in range(r1, r2 + 1):
                ws.cell(rr, c1).border = Border(
                    left=SIDE_DOUBLE,
                    top=SIDE_DOUBLE if rr == r1 else None,
                )
        else:
            border_around(ws, r1, r2, c1, c2, SIDE_DOUBLE)

    # Column header rows (fatigue row 11 cols 1..26, ultimate row ult_base+9 cols 1..17)
    fat_header_row = 11
    for c in range(1, 27):
        cell = ws.cell(fat_header_row, c)
        cell.font = FONT_DEFAULT
        cell.alignment = ALIGN_CENTER_WRAP
    for c1, c2 in IEC4_FATIGUE_GROUP_BOUNDS:
        border_around(ws, fat_header_row, fat_header_row, c1, c2, SIDE_DOUBLE)

    ult_header_row = ult_base_row + 9
    for c in range(1, 18):
        cell = ws.cell(ult_header_row, c)
        cell.font = FONT_DEFAULT
        cell.alignment = ALIGN_CENTER_WRAP
    for c1, c2 in IEC4_ULTIMATE_GROUP_BOUNDS:
        if c2 <= 17:
            border_around(ws, ult_header_row, ult_header_row, c1, c2, SIDE_DOUBLE)

    # Data block outer & group double borders (StyleFormattingEdition4)
    border_around(ws, fat_first, fat_last, 1, 26, SIDE_DOUBLE)
    for c1, c2 in IEC4_FATIGUE_GROUP_BOUNDS:
        border_around(ws, fat_first, fat_last, c1, c2, SIDE_DOUBLE)

    border_around(ws, ult_first, ult_last, 1, 20, SIDE_DOUBLE)
    for c1, c2 in IEC4_ULTIMATE_GROUP_BOUNDS:
        border_around(ws, ult_first, ult_last, c1, c2, SIDE_DOUBLE)
