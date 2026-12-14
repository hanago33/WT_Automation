# encoding: utf-8
"""平台 xlsx 坐标表（机位点.xlsx / 测风塔坐标.xlsx）适配测试。"""

from __future__ import annotations

import math

import openpyxl
import pytest

import wt_input_package_builder as B


def _make_xlsx(path, rows):
    book = openpyxl.Workbook()
    sheet = book.active
    for row_index, row in enumerate(rows, start=1):
        for col_index, value in enumerate(row, start=1):
            sheet.cell(row=row_index, column=col_index, value=value)
    book.save(path)
    book.close()
    return path


def test_parse_xlsx_lonlat_coordinates_and_roundtrip(tmp_path):
    path = _make_xlsx(tmp_path / "测风塔坐标.xlsx", [
        ["测风塔编号", "经度", "纬度", "轮毂高度(m)"],
        ["CS1801", 118.751564, 39.174788, 180],
        ["CS1802", 118.727875, 39.212039, 180],
    ])
    rows = B.parse_coordinate_file(str(path))
    assert [row.name for row in rows] == ["CS1801", "CS1802"]
    assert rows[0].height == 180.0
    first = rows[0]
    zone = B.zone_from_easting(first.x)
    assert zone == 40
    # 与既有 CGCS2000 3 度带样例坐标一致（米级）
    assert math.isclose(first.x, 40392117.321, abs_tol=2.0)
    assert math.isclose(first.y, 4338650.957, abs_tol=2.0)
    lon, lat = B._approx_lonlat_from_utm(first.x, first.y, zone)
    assert math.isclose(lon, 118.751564, abs_tol=1e-4)
    assert math.isclose(lat, 39.174788, abs_tol=1e-4)


def test_parse_xlsx_xy_coordinates(tmp_path):
    path = _make_xlsx(tmp_path / "机位点.xlsx", [
        ["名称", "X", "Y", "高度"],
        ["CS1801", 40392117.321, 4338650.957, 160],
    ])
    rows = B.parse_coordinate_file(str(path))
    assert len(rows) == 1
    assert rows[0].name == "CS1801"
    assert rows[0].x == pytest.approx(40392117.321)
    assert rows[0].y == pytest.approx(4338650.957)
    assert rows[0].height == 160.0


def test_scan_raw_input_classifies_platform_coordinate_xlsx(tmp_path):
    cft = _make_xlsx(tmp_path / "测风塔坐标.xlsx", [
        ["测风塔编号", "经度", "纬度"],
        ["CS1801", 118.751564, 39.174788],
    ])
    jwd = _make_xlsx(tmp_path / "机位点.xlsx", [
        ["机位编号", "X", "Y", "轮毂高度"],
        ["CS1801", 40392117.321, 4338650.957, 160],
    ])
    inventory = B.scan_raw_input(str(tmp_path))
    assert inventory.cft_files == [str(cft)]
    assert inventory.jwd_files == [str(jwd)]


def test_unrecognized_xlsx_is_still_ignored(tmp_path):
    other = _make_xlsx(tmp_path / "备注.xlsx", [
        ["项目", "说明"], ["X", "无关内容"],
    ])
    inventory = B.scan_raw_input(str(tmp_path))
    assert inventory.cft_files == []
    assert inventory.jwd_files == []
    assert inventory.ignored == [str(other)]
