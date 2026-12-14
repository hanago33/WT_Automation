# encoding: utf-8
"""平台自动模式气象数据解析测试（订正 tim / 湍流矩阵 / 与构建器串联）。"""

from __future__ import annotations

import json
import zipfile

import openpyxl
import pytest

import wt_input_package_builder as B
import wt_platform_weather as W
import wt_project_workdir_parser as P


def _write(path, data, encoding="utf-8"):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding=encoding, newline="")
    return path


def _make_xlsx(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    book = openpyxl.Workbook()
    sheet = book.active
    for row_index, row in enumerate(rows, start=1):
        for col_index, value in enumerate(row, start=1):
            sheet.cell(row=row_index, column=col_index, value=value)
    book.save(path)
    book.close()
    return path


def _corrected_text(rows, header="time\tspeed_160m\tdirection_160m\tspeed_160m_corrected"):
    lines = [header]
    lines.extend("\t".join(str(cell) for cell in row) for row in rows)
    return "﻿" + "\r\n".join(lines) + "\r\n"


def _matrix_text(seed=0.1):
    lines = ["25"]
    for index in range(1, 26):
        values = " ".join("{:.4f}".format(seed + index * 0.01 + col * 0.001)
                          for col in range(16))
        lines.append("{} {}".format(index, values))
    return "\r\n".join(lines) + "\r\n"


_TI_SUFFIX = ("-160m风速-160m风向-160mSD-16扇区-最小样本量20-"
              "NTM平均法-前后填充法-")
_TI_LONG = "湍流矩阵" + _TI_SUFFIX + "湍流强度矩阵.txt"
_TISD_LONG = "湍流矩阵" + _TI_SUFFIX + "湍流相对标准差矩阵.txt"


def _sample_raw(tmp_path):
    """构造与平台真实样例同结构的 00-原始输入 目录。"""
    raw = tmp_path / "00-原始输入"
    raw.mkdir()
    zip_path = raw / "XX项目_V1_测风数据订正_20261214163611.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr(
            "相关性法/010410-20251201-20261201-完整年_订正后数据-相关性法-平风年.txt",
            _corrected_text([
                ("2025/12/01 00:00:00", "8.100", "236.4", "8.027"),
                ("2025/12/01 00:10:00", "9.000", "240.0", "9.111"),
                ("2025/12/01 00:20:00", "", "176.1", ""),
                ("2025/12/01 00:30:00", "5.000", "180.0", "5.500"),
            ]))
        # 比例法不应被自动模式采用
        archive.writestr(
            "比例法/010410-20251201-20261201-完整年_订正后数据-比例法-平风年.txt",
            _corrected_text([
                ("2025/12/01 00:00:00", "1.000", "1.0", "999.999"),
            ]))
        archive.writestr(
            "相关性法/LD32459-20251201-20261201-完整年_订正后数据-相关性法-平风年.txt",
            _corrected_text([
                ("2025/12/01 00:00:00", "6.000", "100.0", "6.500"),
                ("2025/12/01 00:10:00", "6.500", "110.0", "7.000"),
            ]))
    _write(raw / ("010410-20251201-20261201-完整年.txt" + _TI_LONG),
           _matrix_text(0.1), encoding="utf-8")
    _write(raw / ("010410-20251201-20261201-完整年.txt" + _TISD_LONG),
           _matrix_text(0.2), encoding="utf-8")
    _write(raw / ("LD32459-20251201-20261201-完整年.txt" + _TI_LONG),
           _matrix_text(0.3), encoding="utf-8")
    _write(raw / ("LD32459-20251201-20261201-完整年.txt" + _TISD_LONG),
           _matrix_text(0.4), encoding="utf-8")
    return raw, zip_path


def test_prepare_platform_weather_from_zip_and_long_names(tmp_path):
    raw, zip_path = _sample_raw(tmp_path)
    original_zip = zip_path.read_bytes()
    original_ti = (raw / ("010410-20251201-20261201-完整年.txt" + _TI_LONG)).read_bytes()

    report = W.prepare_platform_weather(raw)

    assert report["matched"] is True
    assert report["errors"] == []
    assert report["outputDir"] == "平台解析/气象数据"
    assert str(tmp_path) not in json.dumps(report, ensure_ascii=False)
    assert report["towers"] == ["010410", "LD32459"]
    assert len(report["timFiles"]) == 2
    assert len(report["tiFiles"]) == 2
    assert len(report["tisdFiles"]) == 2
    # 原始文件不被改动
    assert zip_path.read_bytes() == original_zip
    assert (raw / ("010410-20251201-20261201-完整年.txt" + _TI_LONG)
            ).read_bytes() == original_ti

    out = raw / "平台解析" / "气象数据"
    tim_010410 = out / "010410" / "010410-20251201-20251202-160m-tim.txt"
    assert tim_010410.is_file()
    text = tim_010410.read_text("utf-8")
    assert "Latitude = N 0.000000" in text
    assert "Longitude = E 0.000000" in text
    header = text.splitlines()[12]
    assert header.startswith("Date/Time\tSpeed 160 m [m/s]\tDirection 160 m [°]")

    tim = B.parse_tim_file(str(tim_010410))
    assert tim.height == 160.0
    assert len(tim.rows) == 3
    assert [row[1] for row in tim.rows] == ["8.027", "9.111", "5.500"]
    assert [row[2] for row in tim.rows] == ["236.4", "240.0", "180.0"]
    assert tim.rows[0][0].strftime("%Y-%m-%d %H:%M") == "2025-12-01 00:00"
    entry = {item["tower"]: item for item in report["timFiles"]}["010410"]
    assert entry["usedCorrected"] is True
    assert entry["skipped"] == 1
    assert entry["metadataMissing"] is True
    assert entry["start"] == "20251201"
    assert entry["end"] == "20251202"
    assert any("0 占位" in warning for warning in entry["warnings"])

    # 矩阵内容按字节原样复制，命名沿用原始文件日期区间与高度
    ti_out = out / "010410" / "010410-20251201-20261201-160m-TI.txt"
    tisd_out = out / "010410" / "010410-20251201-20261201-160m-TISD.txt"
    assert ti_out.read_bytes() == original_ti
    original_tisd = (raw / ("010410-20251201-20261201-完整年.txt"
                            + _TISD_LONG)).read_bytes()
    assert tisd_out.read_bytes() == original_tisd
    assert (out / "LD32459" / "LD32459-20251201-20261201-160m-TI.txt").is_file()
    assert (out / "LD32459" / "LD32459-20251201-20261201-160m-TISD.txt").is_file()

    # 输出可被既有 builder 扫描（不会把自身输出再次当原始输入）
    inventory = B.scan_raw_input(str(raw))
    assert len(inventory.tim_files) == 2
    assert len(inventory.ti_files) == 2
    assert len(inventory.tisd_files) == 2
    # 原始长文件名矩阵与 ZIP 不在 builder 的识别集合内，但解析产物全部识别
    assert not any("平台解析" in path for path in inventory.ignored)

    # 重复执行幂等
    second = W.prepare_platform_weather(raw)
    assert second["errors"] == []
    assert tim_010410.is_file()
    assert len(second["timFiles"]) == 2


def test_prepare_platform_weather_handles_hash_prefix_and_extracted_dir(tmp_path):
    raw = tmp_path / "00-原始输入"
    method_dir = raw / "平台文件" / "订正测风数据" / "相关性法"
    _write(method_dir / "1#-20251201-20251231-完整年_订正后数据-相关性法.txt",
           _corrected_text([
               ("2025/12/01 00:00", "3.0", "10.0", "3.2"),
               ("2025/12/01 00:10", "4.0", "20.0", "4.2"),
           ]))
    _write(raw / "1#湍流矩阵-湍流强度矩阵.txt", _matrix_text(0.5))
    _write(raw / "1#湍流矩阵-湍流相对标准差矩阵.txt", _matrix_text(0.6))

    report = W.prepare_platform_weather(raw)

    assert report["matched"] is True
    assert report["errors"] == []
    assert report["towers"] == ["1#"]
    out = raw / "平台解析" / "气象数据" / "1#"
    # 文件名未写高度时，使用订正列头 160m
    assert (out / "1#-20251201-20251202-160m-tim.txt").is_file()
    assert (out / "1#-20251201-20251202-160m-TI.txt").is_file()
    assert (out / "1#-20251201-20251202-160m-TISD.txt").is_file()


def test_prepare_platform_weather_manifest_fallback_and_errors(tmp_path):
    raw = tmp_path / "00-原始输入"
    matrix_dir = raw / "平台文件" / "湍流矩阵"
    _write(matrix_dir / "intensity_matrix.txt", _matrix_text(0.7))
    _write(matrix_dir / "relative_sd_matrix.txt", _matrix_text(0.8))
    _write(matrix_dir / "manifest.json", json.dumps({
        "towerNo": "M9",
        "files": [{"name": "intensity_matrix.txt",
                   "originalName": "1#湍流矩阵-湍流强度矩阵.txt"}],
    }, ensure_ascii=False))

    report = W.prepare_platform_weather(raw)
    assert report["matched"] is True
    assert report["errors"] == []
    assert report["towers"] == ["M9"]
    out = raw / "平台解析" / "气象数据" / "M9"
    assert (out / "M9-TI.txt").is_file()
    assert (out / "M9-TISD.txt").is_file()

    # 损坏矩阵产生明确 errors，不静默吞掉
    bad = tmp_path / "bad"
    _write(bad / "INTENSITY-湍流强度矩阵.txt", "not-a-matrix\r\n")
    bad_report = W.prepare_platform_weather(bad)
    assert bad_report["matched"] is True
    assert bad_report["tiFiles"] == []
    assert any("TI矩阵解析失败" in msg for msg in bad_report["errors"])


def test_prepare_platform_weather_skips_standard_tim_and_unmatched(raw):
    # 普通标准 tim 不在平台订正目录：不应触发解析，也不创建/清空输出目录
    standard = raw / "CS1801" / "CS1801-180m-tim.txt"
    _write(standard, "\r\n".join([
        "Created 2024/01/01 00:00 by test",
        "",
        "Latitude = N 39.1",
        "Longitude = E 118.7",
        "Elevation = 1 m",
        "",
        "Date/Time\tSpeed 180 m [m/s]\tDirection 180 m [°]\t",
        "2024/03/01 00:00\t10.180\t31.9",
    ]) + "\r\n", encoding="gb18030")
    other = raw / "平台文件" / "订正测风数据" / "methodA" / "T1.tim"
    _write(other, "not platform corrected layout\r\n")
    existing = raw / "平台解析" / "气象数据" / "keep.txt"
    _write(existing, "keep me")

    report = W.prepare_platform_weather(raw)
    assert report["matched"] is False
    assert report["errors"] == []
    assert existing.read_text("utf-8") == "keep me"
    assert standard.is_file()

    # 相关性法目录下若已是标准 tim（带完整表头），交给 builder 直接处理
    method_dir = raw / "平台文件" / "订正测风数据" / "相关性法"
    _write(method_dir / "STANDARD-20240101-20240102-180m-tim.txt",
           standard.read_text("gb18030").replace("\r\n", "\n"),
           encoding="utf-8")
    skipped_report = W.prepare_platform_weather(raw)
    assert skipped_report["matched"] is True
    assert skipped_report["timFiles"] == []
    assert len(skipped_report["skipped"]) == 1
    assert skipped_report["errors"] == []


def test_mast_token_rules_accept_platform_numeric_and_hash_prefix():
    for token in ("010410", "LD32459", "1#", "CS1801", "140_F01"):
        assert B._is_mast_token(token), token
        assert P._is_mast_name(token), token
    for token in ("180m", "160M", "140", "20251201", "0.964",
                  "40531472.003122"):
        assert not B._is_mast_token(token), token
        assert not P._is_mast_name(token), token
    candidates = B._mast_name_candidates(
        "010410-20251201-20261201-160m-tim.txt")
    assert candidates == ["010410"]


def test_prepare_platform_weather_builds_numeric_tower_package(tmp_path):
    raw, _zip_path = _sample_raw(tmp_path)
    _make_xlsx(raw / "测风塔坐标.xlsx", [
        ["测风塔编号", "经度", "纬度", "轮毂高度(m)"],
        ["010410", 118.751564, 39.174788, 160],
        ["LD32459", 118.727875, 39.212039, 160],
    ])
    _make_xlsx(raw / "机位点.xlsx", [
        ["机位编号", "X", "Y", "轮毂高度"],
        ["F1", 40392117.321, 4338650.957, 160],
    ])
    weather_report = W.prepare_platform_weather(raw)
    assert weather_report["errors"] == []

    project = tmp_path / "项目目录"
    build_report = B.build_package(str(raw), str(project), overwrite=True)
    assert build_report["ok"], build_report
    mast_dir = project / "03-WT输入" / "测风数据" / "010410"
    assert (mast_dir / "010410-20251201-20251202-160m-tim.txt").is_file()
    assert (mast_dir / "010410-20251201-20251202-160m-TI.txt").is_file()
    assert (mast_dir / "010410-20251201-20251202-160m-TISD.txt").is_file()
    assert (mast_dir / "010410配置信息.xml").is_file()
    assert (project / "03-WT输入" / "测风数据" / "LD32459"
            / "LD32459-20251201-20251202-160m-tim.txt").is_file()
    cft_info = (project / "03-WT输入" / "测风塔及机位点坐标"
                / "CFT信息.txt").read_text("utf-8")
    assert "010410" in cft_info
    assert "LD32459" in cft_info

    summary = P.summarize_project_work_dir(str(project))
    assert summary is not None
    mast_names = {mast["mastName"] for mast in summary["masts"]}
    assert {"010410", "LD32459"} <= mast_names


@pytest.fixture
def raw(tmp_path):
    directory = tmp_path / "raw"
    directory.mkdir()
    return directory
