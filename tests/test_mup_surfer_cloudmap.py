# encoding: utf-8
"""Surfer (.dat) 导出与 PySide6 离屏云图渲染集成测试。"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtGui import QImage

import mup_cloudmap_render as cloudmap
import mup_offline_export as offline
import mup_paths
import mup_result_fetch as result_fetch
import mup_surfer_export as surfer

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DAT = ROOT / "tests" / "fixtures" / "surfer_sample_crop.dat"

SAMPLE_PROJECT = (
    Path.home() / "Desktop" / "202608_Test" / "清苑自动化测试反馈" / "清苑自动化测试反馈"
)
SAMPLE_DAT = SAMPLE_PROJECT / "手动输出" / "清苑自动化测试_map_S4_surfer_Mapping(1)_H185.dat"


def _discover_vault_file(pattern: str) -> Path:
    try:
        vroot = mup_paths.vault_root()
    except Exception:
        return Path("__missing__")
    if not vroot:
        return Path("__missing__")
    sdir = Path(vroot) / "SYNTHESIS_FILES"
    if not sdir.is_dir():
        return Path("__missing__")
    matches = sorted(sdir.glob(pattern))
    return matches[0] if matches else Path("__missing__")


LOCAL_VAULT_WRM = _discover_vault_file("*.wrm")
LOCAL_VAULT_WRP = _discover_vault_file("*_synthesis_2.wrp")
if not LOCAL_VAULT_WRP.is_file():
    LOCAL_VAULT_WRP = _discover_vault_file("*_synthesis_*.wrp")


def _build_synthetic_wrm_v3(
    path: Path,
    *,
    xs: list[float],
    ys: list[float],
    zs: list[float],
    vmoy: list[float],
    tmoy: list[float],
    height: float = 185.0,
    include_z: bool = True,
) -> Path:
    """按 MTDWRPDataSenseFileReader / MTDWRMSurfaceDataSenseFileReader 布局构造合成 WRM v3。"""
    npts = len(xs)
    blocks_spec = [
        (2, -1.0, -1, -1.0, 1, "<d", xs),
        (3, -1.0, -1, -1.0, 1, "<d", ys),
    ]
    if include_z:
        blocks_spec.append((4, -1.0, -1, -1.0, 1, "<d", zs))
    blocks_spec += [
        (49, -1.0, -1, -1.0, 0, "<f", [height] * npts),
        (44, -1.0, -1, -1.0, 0, "<f", vmoy),
        (52, -1.0, -1, -1.0, 0, "<f", tmoy),
    ]
    nb_blk = len(blocks_spec)
    data_start = surfer.WRM_HEADER_BYTES + nb_blk * surfer.WRM_BLOCK_BYTES

    header = bytearray(surfer.WRM_HEADER_BYTES)
    struct.pack_into("<HHBB", header, 0, 1001, 3, 1, 1)
    struct.pack_into("<HHIH", header, 36, 16, 60, npts, nb_blk)

    blk_table = bytearray()
    payload = bytearray()
    for dm, bh, bdir, bws, dt, fmt, vals in blocks_spec:
        off = data_start + len(payload)
        blk = struct.pack("<HfhfdIqBBH", dm, bh, bdir, bws, 0.0, 0, off, dt, 0, 30)
        blk = blk.ljust(surfer.WRM_BLOCK_BYTES, b"\x00")
        blk_table += blk
        for v in vals:
            payload += struct.pack(fmt, v)

    path.write_bytes(bytes(header) + bytes(blk_table) + bytes(payload))
    return path


def _build_synthetic_wrm_v2(
    path: Path,
    *,
    xmin: float,
    xmax: float,
    ymin: float,
    ymax: float,
    step: float,
    height: float,
    zs: list[float],
    vmoy: list[float],
) -> Path:
    """按 MTDWRMMappingDataSenseFileReader (WRM v2) 布局构造合成 WRM v2。"""
    blocks_spec = [
        (4, -1.0, -1, -1.0, 1, "<d", zs),
        (44, height, -1, -1.0, 0, "<f", vmoy),
    ]
    nb_blk = len(blocks_spec)
    hdr_bytes = surfer._WRM_V2_HDR.pack(
        1001, 2, 1, 1, b"".ljust(30, b"\x00"),
        16, 1, 60,
        xmin, xmax, ymin, ymax, step, step,
        nb_blk, 1, 60, b"\x00" * 6,
    )
    data_start = len(hdr_bytes) + nb_blk * surfer.WRM_BLOCK_BYTES
    blk_table = bytearray()
    payload = bytearray()
    for dm, bh, bdir, bws, dt, fmt, vals in blocks_spec:
        off = data_start + len(payload)
        blk = struct.pack("<HfhfdIqBBH", dm, bh, bdir, bws, 0.0, 0, off, dt, 0, 30)
        blk = blk.ljust(surfer.WRM_BLOCK_BYTES, b"\x00")
        blk_table += blk
        for v in vals:
            payload += struct.pack(fmt, v)
    path.write_bytes(hdr_bytes + bytes(blk_table) + bytes(payload))
    return path


# --------------------------------------------------------------------------
# 1. Surfer .dat 导出与样例逐字节校验
# --------------------------------------------------------------------------


def test_surfer_export_from_synthetic_wrm_v3(tmp_path: Path):
    xs = [500000.0, 500100.0, 500000.0, 500100.0]
    ys = [4200000.0, 4200000.0, 4200100.0, 4200100.0]
    zs = [120.5, 121.25, 119.0, 122.125]
    vmoy = [5.1234, 5.2, float("nan"), 5.4321]
    tmoy = [0.04, 0.0412, 0.0398, 0.045]

    wrm_p = _build_synthetic_wrm_v3(
        tmp_path / "case_map_4.wrm", xs=xs, ys=ys, zs=zs, vmoy=vmoy, tmoy=tmoy, height=185.0
    )
    res = surfer.export_surfer_dat(
        wrm_p, tmp_path, site_name="TestSite", synthesis=4, mapping_label="Mapping(1)"
    )
    dat_p = Path(res["dat_path"])
    assert dat_p.name == "TestSite_map_S4_surfer_Mapping(1)_H185.dat"
    raw = dat_p.read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n")
    lines = raw.decode("ascii").split("\r\n")[:-1]
    assert len(lines) == 5
    assert all(len(ln) == 5 * 15 for ln in lines)
    assert lines[0].split() == ["X", "Y", "Z", "Vmoy", "Tmoy"]
    assert "Nan" in lines[3].split()


def test_surfer_export_from_synthetic_wrm_v2(tmp_path: Path):
    zs = [100.0, 101.0, 102.0, 103.0]
    vmoy = [6.1, 6.2, 6.3, 6.4]
    wrm_p = _build_synthetic_wrm_v2(
        tmp_path / "v2.wrm",
        xmin=500000.0, xmax=500100.0, ymin=4200000.0, ymax=4200100.0,
        step=100.0, height=185.0, zs=zs, vmoy=vmoy,
    )
    res = surfer.export_surfer_dat(wrm_p, tmp_path, site_name="Demo", synthesis=4)
    dat_p = Path(res["dat_path"])
    assert dat_p.name == "Demo_map_S4_surfer_H185.dat"
    tbl = surfer.parse_surfer_dat(dat_p)
    assert tbl.columns == ["X", "Y", "Z", "Vmoy"]
    assert tbl.n_rows == 4


def test_surfer_rejects_wrong_synthesis_suffix(tmp_path: Path):
    """复核 P1-2：文件名综合号与请求不一致时必须拒绝，不能改名冒充。"""
    xs = [500000.0, 500100.0]
    ys = [4200000.0, 4200000.0]
    wrm_p = _build_synthetic_wrm_v3(
        tmp_path / "case_map_3.wrm", xs=xs, ys=ys, zs=[100.0, 101.0],
        vmoy=[5.1, 5.2], tmoy=[0.04, 0.05], height=185.0,
    )
    with pytest.raises(surfer.SurferExportError, match="综合号"):
        surfer.export_surfer_dat(wrm_p, tmp_path, site_name="Demo", synthesis=4)


def test_surfer_rejects_missing_z_block(tmp_path: Path):
    """复核 P1-3：MUP 固定 X/Y/Z 三列，缺 Z 不得静默导出 3 列文件。"""
    xs = [500000.0, 500100.0]
    ys = [4200000.0, 4200000.0]
    wrm_p = _build_synthetic_wrm_v3(
        tmp_path / "case_map_4.wrm", xs=xs, ys=ys, zs=[100.0, 101.0],
        vmoy=[5.1, 5.2], tmoy=[0.04, 0.05], height=185.0, include_z=False,
    )
    with pytest.raises(surfer.SurferExportError, match="X/Y/Z"):
        surfer.export_surfer_dat(wrm_p, tmp_path, site_name="Demo", synthesis=4)


def test_surfer_rejects_wrp_fail_closed(tmp_path: Path):
    fake_wrp = tmp_path / "abc_synthesis_1.wrp"
    fake_wrp.write_bytes(b"dummy")
    with pytest.raises(surfer.SurferExportError, match=r"\.wrm"):
        surfer.open_wrm(fake_wrp)


@pytest.mark.skipif(not SAMPLE_DAT.is_file(), reason="桌面人工输出样例 .dat 不可用")
def test_sample_surfer_dat_byte_exact_roundtrip(tmp_path: Path):
    tbl = surfer.parse_surfer_dat(SAMPLE_DAT)
    assert tbl.columns == [
        "X", "Y", "Z", "Vmoy", "Tmoy", "Incmoy", "Potan",
        "Prodan", "Fact", "At", "Kt", "vxmoy50", "vxpte50", "Shear",
    ]
    assert tbl.n_rows == 12321

    rt = tmp_path / SAMPLE_DAT.name
    lines = ["".join(surfer._pad15(c) for c in tbl.columns)]
    for i in range(tbl.n_rows):
        row = [surfer._pad15(surfer.format_dotnet_double(tbl.column_map[c][i])) for c in tbl.columns[:3]]
        row += [surfer._pad15(surfer.format_dotnet_single(tbl.column_map[c][i])) for c in tbl.columns[3:]]
        lines.append("".join(row))
    rt.write_bytes(("\r\n".join(lines) + "\r\n").encode("ascii"))

    cmp = surfer.compare_surfer_files(rt, SAMPLE_DAT)
    assert cmp["exact_bytes"] is True
    assert cmp["header_exact"] is True
    assert cmp["line_count_match"] is True
    assert cmp["crlf_gen"] is True
    assert cmp["gen_line_lengths"] == [210]
    assert cmp["max_abs_diff"] == 0.0


@pytest.mark.skipif(not LOCAL_VAULT_WRM.is_file(), reason="本机 Vault .wrm 样本不可用")
def test_local_vault_wrm_export_and_render(tmp_path: Path):
    res = surfer.export_surfer_dat(
        LOCAL_VAULT_WRM, tmp_path, site_name="LocalVault", synthesis=3, mapping_label="Mapping(1)"
    )
    dat_p = Path(res["dat_path"])
    assert dat_p.is_file()
    assert res["row_count"] == 7688
    assert res["columns"][:4] == ["X", "Y", "Z", "Vmoy"]

    png_p = tmp_path / "vault_vmoy.png"
    r = cloudmap.render_cloudmap_png(dat_p, png_p, field="Vmoy")
    assert png_p.is_file()
    assert r["grid_shape"] == [62, 124]


# --------------------------------------------------------------------------
# 2. 云图渲染集成测试（裁剪 fixture + 桌面实样）
# --------------------------------------------------------------------------


def test_field_aliases_resolve_to_surfer_columns():
    """用户口语里的 A / k / TI 要能直接映射到 .dat 的 At / Kt / Tmoy。"""
    table = surfer.parse_surfer_dat(FIXTURE_DAT)
    assert cloudmap.surfer_table_to_grid(table, "A").field == "At"
    assert cloudmap.surfer_table_to_grid(table, "k").field == "Kt"
    assert cloudmap.surfer_table_to_grid(table, "TI").field == "Tmoy"


def test_importing_renderer_does_not_force_offscreen_platform():
    """渲染器被 GUI 查看器导入时不得把整个进程切成 offscreen。

    回归（2026-12-11 用户实测）：``mup_cloudmap_render`` 在模块级
    ``setdefault("QT_QPA_PLATFORM", "offscreen")``，查看器 ``import`` 它之后再建
    QApplication，窗口就建在离屏平台里——进程活着、日志空白、桌面什么都不出现。
    """
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    code = (
        "import os; import mup_cloudmap_render; "
        "print('PLATFORM=' + os.environ.get('QT_QPA_PLATFORM', '<unset>'))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert "PLATFORM=<unset>" in proc.stdout.replace("\r\n", "\n")


def test_cloudmap_render_cropped_fixture_with_overlays(tmp_path: Path):
    assert FIXTURE_DAT.is_file()
    tbl = surfer.parse_surfer_dat(FIXTURE_DAT)
    xs, ys = tbl.column_map["X"], tbl.column_map["Y"]
    cx = 0.5 * (min(xs) + max(xs))
    cy = 0.5 * (min(ys) + max(ys))

    pts_json = tmp_path / "points.json"
    pts_json.write_text(json.dumps([
        {"kind": "turbine", "label": "WT01", "x": cx - 80.0, "y": cy + 60.0},
        {"kind": "mast", "label": "M1", "x": cx + 70.0, "y": cy - 50.0},
    ]), encoding="utf-8")

    out_png = tmp_path / "crop_vmoy.png"
    res = cloudmap.render_cloudmap_png(
        FIXTURE_DAT, out_png, points_json=pts_json, field="Vmoy",
        title="裁剪样本云图测试", width=900, height=700, dpi=120,
    )
    assert out_png.is_file()
    assert out_png.stat().st_size > 5000

    img = QImage(str(out_png))
    assert not img.isNull()
    assert img.width() == 900 and img.height() == 700

    # 检查图像非全白
    ptr = img.constBits()
    arr = np.frombuffer(ptr, dtype=np.uint8, count=img.sizeInBytes()).reshape((700, 900, 4))
    assert float(arr[..., :3].std()) > 15.0

    # 检查风机与测风塔像素位置准确落入地图矩形内且周围非纯白
    rect = res["map_rect_px"]
    for pt in res["points"]:
        assert pt["in_bounds"] is True
        assert rect["left"] <= pt["px"] <= rect["left"] + rect["width"]
        assert rect["top"] <= pt["py"] <= rect["top"] + rect["height"]
        px_i, py_i = int(round(pt["px"])), int(round(pt["py"]))
        patch = arr[max(0, py_i - 4):py_i + 5, max(0, px_i - 4):px_i + 5, :3]
        assert int(patch.min()) < 245


@pytest.mark.skipif(
    not (SAMPLE_DAT.is_file() and SAMPLE_PROJECT.is_dir()),
    reason="桌面清苑样例 .dat 或项目目录不可用",
)
def test_cloudmap_render_sample_project_full(tmp_path: Path):
    out_png = tmp_path / "qingyuan_vmoy.png"
    res = cloudmap.render_cloudmap_png(
        SAMPLE_DAT,
        out_png,
        project_dir=SAMPLE_PROJECT,
        field="Vmoy",
        title="清苑自动化测试 平均风速云图 (H=185m)",
    )
    assert out_png.is_file()
    assert res["turbines_count"] == 8
    assert res["masts_count"] == 2
    assert all(pt["in_bounds"] for pt in res["points"])

    img = QImage(str(out_png))
    assert img.width() == 1400 and img.height() == 1080
    arr = np.frombuffer(img.constBits(), dtype=np.uint8, count=img.sizeInBytes()).reshape((1080, 1400, 4))
    assert float(arr[..., :3].std()) > 20.0

    # 校验等比例（11km x 11km 区域 -> map_rect_px 宽高相等）
    rect = res["map_rect_px"]
    assert abs(rect["width"] - rect["height"]) <= 1.0


def test_cloudmap_field_display_names_follow_mup_and_keep_codes(tmp_path: Path):
    """画面显示 MUP 中文名（平均风速/湍流强度…），内部字段码与回执保持原值。"""
    assert cloudmap.field_display_name("Vmoy") == "平均风速"
    assert cloudmap.field_display_name("Tmoy") == "湍流强度"
    assert cloudmap.field_display_name("Incmoy") == "入流角"
    assert cloudmap.field_display_name("Potan") == "能量密度"
    assert cloudmap.field_display_name("Prodan") == "不考虑折减的发电量"
    assert cloudmap.field_display_name("At") == "韦布尔参数 A"
    assert cloudmap.field_display_name("Kt") == "韦布尔参数 K"
    assert cloudmap.field_display_name("vxmoy50") == "极风速"
    assert cloudmap.field_display_name("vxpte50") == "阵风极风速"
    assert cloudmap.field_display_name("Shear") == "风切变"
    # 别名解析到显示名；未知列原样返回，不伪造名字。
    assert cloudmap.field_display_name("TI") == "湍流强度"
    assert cloudmap.field_display_name("UnknownCol") == "UnknownCol"

    res = cloudmap.render_cloudmap_png(
        FIXTURE_DAT, tmp_path / "field_label.png", field="Vmoy")
    assert res["field"] == "Vmoy"
    assert res["field_label"] == "平均风速"


def test_cloudmap_long_field_label_fits_sidebar_width(tmp_path: Path):
    """长中文显示名（不考虑折减的发电量）自动缩字号，不溢出侧栏宽度。"""
    from PySide6.QtGui import QFont, QFontMetricsF, QPainter

    canvas = QImage(400, 100, QImage.Format_RGBA8888)
    painter = QPainter(canvas)
    try:
        base_font = QFont("Microsoft YaHei", 10, QFont.Bold)
        long_text = "不考虑折减的发电量 (GWh/year)"
        max_width = 150.0
        fitted = cloudmap._fit_text_font(painter, long_text, max_width, base_font)
        assert fitted.pointSizeF() < base_font.pointSizeF()
        width = QFontMetricsF(painter.fontMetrics()).horizontalAdvance(long_text)
        assert width <= max_width + 0.5

        # 短文本放得下时不缩小字号。
        short = cloudmap._fit_text_font(painter, "平均风速", max_width, base_font)
        assert short.pointSizeF() == base_font.pointSizeF()
    finally:
        painter.end()

    out_png = tmp_path / "prodan_300.png"
    res = cloudmap.render_cloudmap_png(
        FIXTURE_DAT, out_png, field="Prodan", width=1200, height=900, dpi=300)
    assert res["field"] == "Prodan"
    assert res["field_label"] == "不考虑折减的发电量"
    assert out_png.is_file()


def test_cloudmap_default_flags_and_toggle_header_stats(tmp_path: Path):
    """默认隐藏标题/统计、开启离散分级；显式开启时回执标志为 True 且布局响应变化。"""
    out_default = tmp_path / "default.png"
    res_def = cloudmap.render_cloudmap_png(FIXTURE_DAT, out_default, field="Vmoy")
    assert res_def["show_header"] is False
    assert res_def["show_stats"] is False
    assert res_def["zoned"] is True
    assert res_def["crop_requested_m"] is None
    assert res_def["grid_snapped"] is False
    assert set(res_def["stats"].keys()) == {"min", "max", "mean"}

    out_full = tmp_path / "with_header_stats.png"
    res_full = cloudmap.render_cloudmap_png(
        FIXTURE_DAT,
        out_full,
        field="Vmoy",
        title="自定义标题",
        show_header=True,
        show_stats=True,
        zoned=False,
    )
    assert res_full["show_header"] is True
    assert res_full["show_stats"] is True
    assert res_full["zoned"] is False
    # 隐藏标题时顶部留白从 74 收紧到 16，同方形数据下地图区更大、更靠上
    assert res_def["map_rect_px"]["top"] < res_full["map_rect_px"]["top"]
    assert res_def["map_rect_px"]["height"] > res_full["map_rect_px"]["height"]


def test_cloudmap_high_dpi_scales_layout_margins(tmp_path: Path):
    """300 DPI 导出时版面随 DPI 放大：坐标轴/图例不再压到画布边缘或被裁字。"""
    out_png = tmp_path / "hires.png"
    res = cloudmap.render_cloudmap_png(
        FIXTURE_DAT, out_png, field="Vmoy",
        width=2400, height=1800, dpi=300,
    )
    rect = res["map_rect_px"]
    # 150 DPI 的左侧留白是 104 px；300 DPI 按 2 倍放大到约 208 px。
    assert rect["left"] >= 200.0
    assert rect["top"] >= 30.0
    assert 1800 - (rect["top"] + rect["height"]) >= 120.0
    # 右侧色标/图例区整体落在画布内。
    assert rect["left"] + rect["width"] < 2400 - 300.0

    img = QImage(str(out_png))
    arr = np.frombuffer(img.constBits(), dtype=np.uint8, count=img.sizeInBytes()).reshape((1800, 2400, 4))
    edge = np.concatenate([
        arr[:, :8, :3].reshape(-1, 3),
        arr[:, -8:, :3].reshape(-1, 3),
        arr[-8:, :, :3].reshape(-1, 3),
    ])
    # 最外圈边距保持纯白：说明刻度/轴标题没有被画到画布外裁掉。
    assert int(edge.min()) >= 250

    # 同一比例尺下把画布/DPI 都放大 2 倍：版面应精确同比放大，而不是文字变大、
    # 边距不动（后者正是 300 DPI 裁字/压字的根因）。
    base_res = cloudmap.render_cloudmap_png(
        FIXTURE_DAT, tmp_path / "base.png", field="Vmoy",
        width=1200, height=900, dpi=150,
    )
    base_rect = base_res["map_rect_px"]
    for key in ("left", "top", "width", "height"):
        assert rect[key] == pytest.approx(base_rect[key] * 2.0, abs=1.0)


def test_cloudmap_crop_aligns_to_grid_and_preserves_aspect(tmp_path: Path):
    """合法 crop 裁剪子栅格：bounds_m 偏差不超过 1 个栅格步长，且地图区保持 1:1 比例。"""
    tbl = surfer.parse_surfer_dat(FIXTURE_DAT)
    grid = cloudmap.surfer_table_to_grid(tbl, "Vmoy")
    # FIXTURE_DAT 是 5x5 栅格（步长 100m）：取非整百请求框覆盖 3x4 区域
    req = (
        grid.xmin + 60.0,
        grid.ymin + 40.0,
        grid.xmax - 30.0,
        grid.ymax - 120.0,
    )
    out_png = tmp_path / "cropped.png"
    res = cloudmap.render_cloudmap_png(
        FIXTURE_DAT,
        out_png,
        field="Vmoy",
        crop=req,
    )
    assert out_png.is_file()
    eff = res["bounds_m"]
    assert abs(eff["xmin"] - req[0]) <= grid.step_x
    assert abs(eff["xmax"] - req[2]) <= grid.step_x
    assert abs(eff["ymin"] - req[1]) <= grid.step_y
    assert abs(eff["ymax"] - req[3]) <= grid.step_y
    assert res["crop_requested_m"] == {
        "xmin": req[0], "ymin": req[1], "xmax": req[2], "ymax": req[3],
    }
    assert res["grid_snapped"] is True

    span_x = eff["xmax"] - eff["xmin"]
    span_y = eff["ymax"] - eff["ymin"]
    rect = res["map_rect_px"]
    assert abs((rect["width"] / rect["height"]) - (span_x / span_y)) < 1e-2


def test_cloudmap_invalid_crop_raises_render_error(tmp_path: Path):
    """完全在栅格之外、退化或不足 2x2 栅格的 crop 必须抛 CloudmapRenderError。"""
    tbl = surfer.parse_surfer_dat(FIXTURE_DAT)
    grid = cloudmap.surfer_table_to_grid(tbl, "Vmoy")

    # 1. 完全在图外
    with pytest.raises(cloudmap.CloudmapRenderError, match="栅格"):
        cloudmap.render_cloudmap_png(
            FIXTURE_DAT,
            tmp_path / "oob.png",
            crop=(grid.xmax + 100.0, grid.ymin, grid.xmax + 500.0, grid.ymax),
        )

    # 2. 退化范围（xmax <= xmin）
    with pytest.raises(cloudmap.CloudmapRenderError, match="退化"):
        cloudmap.render_cloudmap_png(
            FIXTURE_DAT,
            tmp_path / "deg.png",
            crop=(grid.xmin + 200.0, grid.ymin, grid.xmin + 100.0, grid.ymax),
        )

    # 3. 落入单格内，不足 2x2 栅格
    with pytest.raises(cloudmap.CloudmapRenderError, match="2×2"):
        cloudmap.render_cloudmap_png(
            FIXTURE_DAT,
            tmp_path / "tiny.png",
            crop=(grid.xmin + 10.0, grid.ymin + 10.0, grid.xmin + 50.0, grid.ymin + 50.0),
        )


# --------------------------------------------------------------------------
# 3. 导出编排接入与降级测试
# --------------------------------------------------------------------------


def test_result_fetch_select_wrm_only():
    files = [
        result_fetch.ResultFile("id1", "site_synthesis_4.wrp", "site_synthesis_4.wrp", 100, 0, ""),
        result_fetch.ResultFile("id2", "site_map_4.wrm", "site_map_4.wrm", 200, 0, ""),
    ]
    wrps = result_fetch._select(files, [], wrp_only=True)
    assert [f.file_id for f in wrps] == ["id1"]
    wrms = result_fetch._select(files, [], wrp_only=False, wrm_only=True)
    assert [f.file_id for f in wrms] == ["id2"]


@pytest.mark.skipif(not LOCAL_VAULT_WRP.is_file(), reason="本机 Vault .wrp 样本不可用")
def test_offline_export_with_surfer_and_degradation(tmp_path: Path):
    # 3a. 存在合法 .wrm 时，产出五件套 + Surfer .dat + 云图 PNG，且写入 manifest
    tbl = surfer.parse_surfer_dat(FIXTURE_DAT)
    wrm_p = _build_synthetic_wrm_v3(
        tmp_path / "src.wrm",
        xs=tbl.column_map["X"],
        ys=tbl.column_map["Y"],
        zs=tbl.column_map["Z"],
        vmoy=tbl.column_map["Vmoy"],
        tmoy=tbl.column_map["Tmoy"],
        height=185.0,
    )
    out_ok = tmp_path / "out_ok"
    res = offline.export_case(
        out_ok,
        wrp_path=LOCAL_VAULT_WRP,
        synthesis=2,
        name="DEMO (1)",
        include_excel=False,
        include_iec=False,
        surfer_wrm_path=wrm_p,
        include_surfer=True,
        include_cloudmap=True,
        overwrite=True,
    )
    assert "surfer" in res.files and res.files["surfer"].is_file()
    assert "cloudmap" in res.files and res.files["cloudmap"].is_file()
    manifest = json.loads(res.manifest_path.read_text(encoding="utf-8"))
    roles = {item["role"] for item in manifest["outputs"]}
    assert {"frequency", "turbulence", "production", "surfer", "cloudmap"} <= roles
    assert manifest["surfer_cloudmap"]["ok"] is True

    # 3b. 缺失/损坏 .wrm 时明确降级，不阻断其它交付物
    out_deg = tmp_path / "out_deg"
    res_deg = offline.export_case(
        out_deg,
        wrp_path=LOCAL_VAULT_WRP,
        synthesis=2,
        name="DEMO (1)",
        include_excel=False,
        include_iec=False,
        surfer_wrm_path=tmp_path / "nonexistent.wrm",
        include_surfer=True,
        include_cloudmap=True,
        overwrite=True,
    )
    assert res_deg.files["frequency"].is_file()
    manifest_deg = json.loads(res_deg.manifest_path.read_text(encoding="utf-8"))
    assert manifest_deg["surfer_cloudmap"]["ok"] is False
    assert "nonexistent.wrm" in manifest_deg["surfer_cloudmap"]["error"]
    assert any("降级" in w for w in manifest_deg["warnings"])


@pytest.mark.skipif(not LOCAL_VAULT_WRP.is_file(), reason="本机 Vault .wrp 样本不可用")
def test_excel_build_export_runner_registers_surfer_cloudmap(tmp_path: Path):
    import mup_excel_build as meb

    tbl = surfer.parse_surfer_dat(FIXTURE_DAT)
    wrm_p = _build_synthetic_wrm_v3(
        tmp_path / "fetch" / "site_map_2.wrm",
        xs=tbl.column_map["X"],
        ys=tbl.column_map["Y"],
        zs=tbl.column_map["Z"],
        vmoy=tbl.column_map["Vmoy"],
        tmoy=tbl.column_map["Tmoy"],
        height=185.0,
    ) if (tmp_path / "fetch").mkdir(parents=True, exist_ok=True) or True else tmp_path
    out_dir = tmp_path / "04-WT输出"
    job = {
        "case_token": "DEMO",
        "case": LOCAL_VAULT_WRP.name.split("_synthesis_")[0],
        "synthesis": 2,
        "name": "DEMO_TEST",
        "output_dir": str(out_dir),
        "context_path": None,
        "production_kind": "with_wake",
        "products": ["frequency"],
        "overwrite": True,
        "dry_run": False,
        "vault_root": None,
        "sent_at": None,
        "server_result": True,
        "fetch": {
            "ok": True,
            "wra": "00000000-0000-0000-0000-000000000001",
            "files": [
                {"status": "ok", "localPath": str(LOCAL_VAULT_WRP), "displayName": LOCAL_VAULT_WRP.name, "localSize": LOCAL_VAULT_WRP.stat().st_size, "hashStatus": "match"},
                {"status": "ok", "localPath": str(wrm_p), "displayName": wrm_p.name, "localSize": wrm_p.stat().st_size, "hashStatus": "match"},
            ],
            "warnings": [],
        },
    }
    res = meb._default_export_runner(job)
    assert res["ok"] is True
    assert "surfer_cloudmap" in res
    sc = res["surfer_cloudmap"]
    assert sc["ok"] is True
    assert Path(sc["dat"]["path"]).is_file()
    assert Path(sc["png"]["path"]).is_file()
    assert len(sc["dat"]["sha256"]) == 64
    assert len(sc["png"]["sha256"]) == 64
