#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""不依赖 Excel 的工作簿预览：终端表格 + PNG 截图。

为什么需要它（2026-11-15）：本机 EXCEL.EXE 起不来（0xC0000142
STATUS_DLL_INIT_FAILED，安全模式同样崩，连最小 xlsx 与无参数启动都崩），
属于 Office/安全软件环境故障，不是工作簿本身的问题。但「工作簿能不能看」
是业务判断的前提，不能卡在 Excel 上。

两种输出：
  · 终端表格：按 sheet 打印前 N 行，含三态底色标记（[算] / [清] / [默] / [空]）
  · PNG 截图：忠实还原表头配色与单元格底色，便于贴到汇报里

用法：
    python tools/preview_workbook.py <xlsx> [--rows 8] [--cols 10]
    python tools/preview_workbook.py <xlsx> --png            # 每 sheet 一张 PNG
    python tools/preview_workbook.py <xlsx> --png --sheet weather
    python tools/preview_workbook.py <xlsx> --list           # 只列 sheet 与规模

退出码：0 成功；1 文件不可读。
"""
from __future__ import annotations

import argparse
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 与 mup_project_excel_fill 的排版约定保持一致（改色请同步那边）。
_STATE_BY_RGB = {
    "E8F5E9": ("算", "本入口按项目文件夹算出"),
    "FFE0B2": ("清", "本入口显式清空"),
    "F2F2F2": ("默", "沿用模板默认"),
}
_HEADER_RGB = "1F3864"


def _rgb(value):
    """openpyxl 颜色 → 6 位大写十六进制（去掉 alpha）。"""
    if value is None:
        return ""
    text = str(value)
    if len(text) == 8:
        text = text[2:]          # 去掉 00 alpha 前缀
    return text.upper() if len(text) == 6 else ""


def _cell_state(cell):
    """单元格三态标记：算 / 清 / 默 / 空。"""
    fill = getattr(cell, "fill", None)
    if fill is None or not getattr(fill, "patternType", None):
        return "空"
    code = _rgb(fill.fgColor.rgb if fill.fgColor else None)
    return _STATE_BY_RGB.get(code, ("?", "未知底色"))[0]


def _display_width(text):
    """中日韩字符按 2 列宽计，保证终端表格对齐。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
               for c in str(text))


def _pad(text, width):
    text = str(text)
    return text + " " * max(0, width - _display_width(text))


def print_sheet_table(ws, rows=8, cols=10):
    print("\n" + "=" * 78)
    print("  {}   ({} 行 x {} 列，此处显示前 {}x{})".format(
        ws.title, ws.max_row, ws.max_column, min(rows, ws.max_row),
        min(cols, ws.max_column)))
    print("=" * 78)

    headers = [ws.cell(1, c).value for c in range(1, min(cols, ws.max_column) + 1)]
    widths = []
    for idx, head in enumerate(headers, start=1):
        col_values = [ws.cell(r, idx).value for r in range(1, min(rows, ws.max_row) + 1)]
        width = min(max([_display_width("" if v is None else v) for v in col_values]
                        + [_display_width(head or "")]), 22)
        widths.append(max(width, 6))

    print("  " + "  ".join(_pad(h or "", w) for h, w in zip(headers, widths)))
    print("  " + "  ".join("-" * w for w in widths))
    for r in range(2, min(rows, ws.max_row) + 1):
        cells = [ws.cell(r, c) for c in range(1, len(widths) + 1)]
        marks = "".join(_cell_state(c) for c in cells)
        values = []
        for c, w in zip(cells, widths):
            raw = c.value
            text = "" if raw is None else str(raw)
            if _display_width(text) > w:
                while _display_width(text) > w - 1 and text:
                    text = text[:-1]
                text += "…"
            values.append(_pad(text, w))
        print("  " + "  ".join(values) + "   [" + marks + "]")

    legend = []
    for key, (mark, desc) in _STATE_BY_RGB.items():
        legend.append("{}={}".format(mark, desc))
    legend.append("空=空且本入口未定义来源")
    print("\n  图例: " + " / ".join(legend))
    print("  行尾 [算清默空…] 逐列对应单元格底色")


def render_sheet_png(ws, out_path, rows=8, cols=10):
    """把 sheet 前 N 行渲染成 PNG（忠实还原表头配色与三态底色）。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        print("  [跳过 PNG] 未安装 Pillow")
        return ""

    def font(size):
        for name in ("msyh.ttc", "simhei.ttf", "arial.ttf"):
            try:
                return ImageFont.truetype("C:/Windows/Fonts/" + name, size)
            except Exception:
                continue
        return ImageFont.load_default()

    rows = min(rows, ws.max_row)
    cols = min(cols, ws.max_column)
    cell_w, row_h, pad = 128, 32, 8
    width = pad * 2 + cell_w * cols
    height = pad * 2 + row_h * rows + 52
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    draw.text((pad, 6), "{}   {} 行 x {} 列".format(
        ws.title, ws.max_row, ws.max_column), fill="#333", font=font(14))

    top = 32
    for r in range(1, rows + 1):
        for c in range(1, cols + 1):
            cell = ws.cell(r, c)
            x = pad + (c - 1) * cell_w
            y = top + (r - 1) * row_h
            if r == 1:
                bg = (0x1F, 0x38, 0x64)
            else:
                fill = cell.fill
                code = _rgb(fill.fgColor.rgb) if (
                    fill is not None and fill.patternType and fill.fgColor) else ""
                if code and len(code) == 6:
                    bg = tuple(int(code[i:i + 2], 16) for i in (0, 2, 4))
                else:
                    bg = (255, 255, 255)
            draw.rectangle([x, y, x + cell_w, y + row_h], fill=bg, outline="#D0D0D0")
            raw = cell.value
            text = "" if raw is None else str(raw)
            if len(text) > 17:
                text = text[:16] + "…"
            color = (255, 255, 255) if r == 1 else ("#AAAAAA" if raw is None else "#111111")
            draw.text((x + 4, y + 9), text, fill=color, font=font(11))

    lx = pad
    ly = top + rows * row_h + 10
    for mark, code in (("算", (0xE8, 0xF5, 0xE9)), ("清", (0xFF, 0xE0, 0xB2)),
                       ("默", (0xF2, 0xF2, 0xF2)), ("空", (255, 255, 255))):
        draw.rectangle([lx, ly, lx + 16, ly + 16], fill=code, outline="#999999")
        draw.text((lx + 22, ly + 2), mark, fill="#333333", font=font(12))
        lx += 52

    img.save(out_path)
    return out_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="不依赖 Excel 的工作簿预览")
    parser.add_argument("xlsx", help="工作簿路径")
    parser.add_argument("--rows", type=int, default=8, help="每表显示行数（默认 8）")
    parser.add_argument("--cols", type=int, default=10, help="每表显示列数（默认 10）")
    parser.add_argument("--sheet", default="", help="只处理指定 sheet")
    parser.add_argument("--png", action="store_true", help="同时输出 PNG")
    parser.add_argument("--png-dir", default="", help="PNG 输出目录（默认与 xlsx 同目录）")
    parser.add_argument("--list", action="store_true", help="只列 sheet 与规模")
    args = parser.parse_args(argv)

    try:
        import openpyxl
    except ImportError:
        print("需要 openpyxl：pip install openpyxl")
        return 1

    path = os.path.abspath(args.xlsx)
    if not os.path.isfile(path):
        print("文件不存在：{}".format(path))
        return 1
    try:
        wb = openpyxl.load_workbook(path)
    except Exception as exc:  # noqa: BLE001
        print("无法读取工作簿：{}".format(exc))
        return 1

    if args.list:
        print("{}  （{} 个 sheet）".format(path, len(wb.sheetnames)))
        for ws in wb.worksheets:
            tab = ws.sheet_properties.tabColor
            tab_text = _rgb(tab.rgb if tab else None)
            print("  {:<12} {:>4} 行 x {:>3} 列   标签色={}".format(
                ws.title, ws.max_row, ws.max_column, tab_text or "无"))
        return 0

    targets = [wb[args.sheet]] if args.sheet else wb.worksheets
    if args.sheet and args.sheet not in wb.sheetnames:
        print("没有名为 {!r} 的 sheet；可用：{}".format(
            args.sheet, ", ".join(wb.sheetnames)))
        return 1

    png_dir = args.png_dir or os.path.dirname(path)
    for ws in targets:
        print_sheet_table(ws, rows=args.rows, cols=args.cols)
        if args.png:
            out = os.path.join(png_dir, "preview_{}.png".format(ws.title))
            saved = render_sheet_png(ws, out, rows=args.rows, cols=args.cols)
            if saved:
                print("  PNG: {}".format(saved))

    print("\n（本工具不依赖 Excel；本机 EXCEL.EXE 若报 0xC0000142 属 Office 环境问题）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
