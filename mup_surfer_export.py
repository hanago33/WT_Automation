# encoding: utf-8
"""MUP 综合结果 Surfer (.dat) 离线导出与比对工具。

依据 MUP 1.10.1 ``MTDWRAAnalysisServices.dll`` 与 ``MTDWRMPToolbox.dll`` 的
IL 逆向实现（``MTD.WRA.Service.Export.MTDWRAAnalysisExportSurfer``）：

1. 权威数据源为综合结果目录下的 ``.wrm`` 文件（``GetWrmFiles`` →
   ``MTDWRMDataSenseFileReader``，支持 WRM v2 与 WRM v3）。
   ``{CaseGUID}_synthesis_{n}.wrp`` 仅存储风机/测风塔等离散点位（例如 10 点），
   不含 Mapping 二维网格场数据（例如 111×111 = 12321 点），因此无法仅凭
   ``.wrp`` 生成 Surfer ``.dat``；如遇 ``.wrp`` 输入本模块会 fail-closed 报错并
   提示补取 ``.wrm``。
2. 列序（Derived from ``MTDWRAAnalysisExportSurfer``）：
   固定先写 ``X`` (ds=2), ``Y`` (ds=3), ``Z`` (ds=4)，随后按 ``MappingVar``
   枚举顺序依次尝试读取非空数据块：
   ``Vmoy(44), Tmoy(52), Incmoy(28), Potan(30), Prodan(31), Fact(5), At(42),
   Kt(43), vxmoy50(8), vxpte50(7), Shear(32), Lack(0)``。
3. 文件格式（Derived from ``ExportSurferFileForWRMv3`` + 样例实测）：
   - 编码：ASCII（无 BOM）
   - 换行：Windows CRLF (``\\r\\n``)
   - 对齐：表头与数值每列固定 15 字符右对齐（左侧补空格）
   - 数值：不变量小数点 ``.``，去尾零通用格式；NaN 写 ``"Nan"``
   - 命名：``{site}_map_S{synthesis}_surfer_{mapping_label}_H{height}.dat``
     （WRM v2 无 mapping_label 时为 ``{site}_map_S{synthesis}_surfer_H{height}.dat``）

用法::

    py -3.11 mup_surfer_export.py --wrm <file.wrm> --out <dir_or_dat> \\
        [--site 站点名] [--synthesis 4] [--mapping "Mapping(1)"] [--height 185]
    py -3.11 mup_surfer_export.py --compare <generated.dat> <reference.dat>
"""

from __future__ import annotations

import argparse
import json
import math
import os
import struct
import sys
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "SurferExportError",
    "MAPPING_VAR_DATASENSE",
    "COLUMN_WIDTH",
    "SurferTable",
    "WrmBlockHeader",
    "WrmFile",
    "open_wrm",
    "build_surfer_filename",
    "export_surfer_dat",
    "parse_surfer_dat",
    "compare_surfer_files",
    "format_dotnet_double",
    "format_dotnet_single",
    "main",
]

COLUMN_WIDTH = 15
WRM_MAGIC = 1001
WRM_HEADER_BYTES = 100
WRM_BLOCK_BYTES = 64

_WRP_HDR = struct.Struct("<HHBB")
_WRP_DIMS = struct.Struct("<HHIH")
# WRM v2 header: FILETYPE(H), VERSION(H), HUNIT(B), VUNIT(B), PROJECTION(30s),
# NBDIRECTIONS(H), NBHEIGHTS(H), NBWINDSPEEDS(H), XMIN(d), XMAX(d), YMIN(d), YMAX(d),
# RESX(d), RESY(d), NBBLOCKS(H), WINDSPEEDMIN(B), WINDSPEEDMAX(B), UNUSED(6s)
_WRM_V2_HDR = struct.Struct("<HHBB30sHHHddddddHBB6s")
_BLOCK_HDR = struct.Struct("<HfhfdIqBBH")

# Derived from MTDWRAAnalysisExportSurfer.MappingVar + GetDataSense (MTDWRAAnalysisServices.dll)
MAPPING_VAR_DATASENSE: Tuple[Tuple[str, int], ...] = (
    ("Vmoy", 44),
    ("Tmoy", 52),
    ("Incmoy", 28),
    ("Potan", 30),
    ("Prodan", 31),
    ("Fact", 5),
    ("At", 42),
    ("Kt", 43),
    ("vxmoy50", 8),
    ("vxpte50", 7),
    ("Shear", 32),
    ("Lack", 0),
)

_XYZ_DATASENSE: Tuple[Tuple[str, int], ...] = (
    ("X", 2),
    ("Y", 3),
    ("Z", 4),
)


class SurferExportError(Exception):
    """Surfer 导出或 WRM 解析失败（缺场数据、格式不支持等）。"""


@dataclass(frozen=True)
class WrmBlockHeader:
    index: int
    data_meaning: int
    height: float
    direction: int
    wind_speed: float
    probability: float
    id_group: int
    offset: int
    data_type: int
    wind_speed_type: int
    label_length: int


@dataclass
class WrmFile:
    path: Path
    version: int
    nb_directions: int
    nb_windspeeds: int
    nb_points: int
    nb_blocks: int
    projection: str
    blocks: List[WrmBlockHeader] = field(default_factory=list)
    v2_grid: Optional[Dict[str, Any]] = None
    _raw: bytes = field(default=b"", repr=False)

    def heights(self) -> List[float]:
        hs = sorted({
            round(b.height, 4) for b in self.blocks
            if not math.isclose(b.height, -1.0, abs_tol=1e-5)
        })
        if hs:
            return hs
        # WRM v3 常在块头记 height=-1，真实高度在 DataSense 49 (coordinate_h) 中
        h_vals = self.read_values(49, direction=-1)
        if h_vals:
            return sorted({round(float(v), 4) for v in h_vals})
        return []

    def available_datasenses(self) -> List[int]:
        return sorted({b.data_meaning for b in self.blocks})

    def read_values(
        self,
        data_meaning: int,
        *,
        height: Optional[float] = None,
        direction: int = -1,
        wind_speed: float = -1.0,
    ) -> List[float]:
        """读取匹配 (data_meaning, height, direction, wind_speed) 的块数值列表。"""
        if data_meaning <= 0:
            return []
        target_dir = 0 if direction == 360 else int(direction)
        candidates = [
            b for b in self.blocks
            if b.data_meaning == data_meaning
            and b.direction == target_dir
            and math.isclose(b.wind_speed, wind_speed, abs_tol=1e-5)
        ]
        if not candidates:
            return []
        picked: Optional[WrmBlockHeader] = None
        if height is not None:
            for b in candidates:
                if math.isclose(b.height, float(height), abs_tol=0.1):
                    picked = b
                    break
        if picked is None:
            for b in candidates:
                if math.isclose(b.height, -1.0, abs_tol=1e-5):
                    picked = b
                    break
        if picked is None and len(candidates) == 1:
            picked = candidates[0]
        if picked is None:
            return []
        return _decode_block(self._raw, picked, self.nb_points)


@dataclass
class SurferTable:
    columns: List[str]
    rows: List[List[float]]
    column_map: Dict[str, List[float]]

    @property
    def n_rows(self) -> int:
        return len(self.rows)

    @property
    def n_cols(self) -> int:
        return len(self.columns)


def _decode_block(raw: bytes, blk: WrmBlockHeader, count: int) -> List[float]:
    if count <= 0:
        return []
    # DataType: 0=Single, 1=Double, 2=Byte, 3=Int16, 4=Int64 (MTDWRMPFileReader::ReadData)
    dt_map = {
        0: ("<f", 4),
        1: ("<d", 8),
        2: ("<B", 1),
        3: ("<h", 2),
        4: ("<q", 8),
    }
    if blk.data_type not in dt_map:
        raise SurferExportError(
            f"不支持的 WRM 块 DataType={blk.data_type} (dm={blk.data_meaning})"
        )
    fmt, size = dt_map[blk.data_type]
    end = blk.offset + count * size
    if blk.offset < 0 or end > len(raw):
        raise SurferExportError(
            f"WRM 块越界: offset={blk.offset}, count={count}, size={size}, file_size={len(raw)}"
        )
    unpack_iter = struct.iter_unpack(fmt, raw[blk.offset:end])
    return [float(item[0]) for item in unpack_iter]


def open_wrm(path: str | Path) -> WrmFile:
    """只读打开 MUP ``.wrm``（v2 或 v3）文件并解析块头索引。

    若传入的是 ``.wrp``（如 ``_synthesis_{n}.wrp``），立即 fail-closed 报错说明
    其仅含离散点位而无场网格数据。
    """
    src = Path(path)
    if not src.is_file():
        raise SurferExportError(f"WRM 文件不存在: {src}")
    if src.suffix.lower() == ".wrp":
        raise SurferExportError(
            f"{src.name} 是 .wrp 点位结果文件（仅含风机/测风塔离散点，不含 Mapping 网格场）；"
            "MUP Surfer 导出需读取同综合的 .wrm 结果文件（可由 mup_result_fetch.py 不带 "
            "--wrp-only 或带 --wrm-only 从服务器库/vault 拉取）。"
        )
    raw = src.read_bytes()
    if len(raw) < WRM_HEADER_BYTES:
        raise SurferExportError(f"{src}: 文件过小 ({len(raw)}B)，不是合法 WRM 文件")

    ftype, ver, _hunit, _vunit = _WRP_HDR.unpack_from(raw, 0)
    if ftype != WRM_MAGIC:
        raise SurferExportError(f"{src}: 非法魔数 {ftype}（期望 {WRM_MAGIC}）")
    if ver not in (2, 3):
        raise SurferExportError(f"{src}: 不支持的 WRM 版本 v{ver}（仅支持 v2/v3）")

    v2_grid: Optional[Dict[str, Any]] = None
    if ver == 3:
        proj_raw = raw[6:36]
        projection = proj_raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
        nb_dir, nb_spd, nb_pts, nb_blk = _WRP_DIMS.unpack_from(raw, 36)
        block_table_start = WRM_HEADER_BYTES
    else:
        hdr_size = _WRM_V2_HDR.size
        (
            _ft, _v, _hu, _vu, proj_raw,
            nb_dir, nb_heights, nb_spd,
            xmin, xmax, ymin, ymax, resx, resy,
            nb_blk, _wsmin, _wsmax, _unused,
        ) = _WRM_V2_HDR.unpack_from(raw, 0)
        projection = proj_raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
        nx = int((xmax - xmin) / resx) + 1 if resx else 0
        ny = int((ymax - ymin) / resy) + 1 if resy else 0
        nb_pts = nx * ny
        v2_grid = {
            "xmin": xmin, "xmax": xmax, "ymin": ymin, "ymax": ymax,
            "resx": resx, "resy": resy, "nx": nx, "ny": ny,
            "nb_heights": nb_heights,
        }
        block_table_start = hdr_size

    needed = block_table_start + nb_blk * WRM_BLOCK_BYTES
    if needed > len(raw):
        raise SurferExportError(
            f"{src}: 块头表截断（需要 {needed}B，实际 {len(raw)}B）"
        )

    blocks: List[WrmBlockHeader] = []
    for idx in range(nb_blk):
        off = block_table_start + idx * WRM_BLOCK_BYTES
        dm, h, d, ws, prob, idg, offset, dt, wst, lbl = _BLOCK_HDR.unpack_from(raw, off)
        blocks.append(WrmBlockHeader(
            index=idx,
            data_meaning=int(dm),
            height=float(h),
            direction=int(d),
            wind_speed=float(ws),
            probability=float(prob),
            id_group=int(idg),
            offset=int(offset),
            data_type=int(dt),
            wind_speed_type=int(wst),
            label_length=int(lbl),
        ))

    return WrmFile(
        path=src,
        version=ver,
        nb_directions=nb_dir,
        nb_windspeeds=nb_spd,
        nb_points=nb_pts,
        nb_blocks=nb_blk,
        projection=projection,
        blocks=blocks,
        v2_grid=v2_grid,
        _raw=raw,
    )


def _format_height_token(height: float | int) -> str:
    val = float(height)
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return format_dotnet_double(val)


def build_surfer_filename(
    site_name: str,
    synthesis: int,
    mapping_label: Optional[str] = None,
    height: float | int = 0.0,
) -> str:
    """按 MUP ``MTDWRAAnalysisExportSurfer`` 规则生成文件名。"""
    h_tok = _format_height_token(height)
    if mapping_label:
        return f"{site_name}_map_S{int(synthesis)}_surfer_{mapping_label}_H{h_tok}.dat"
    return f"{site_name}_map_S{int(synthesis)}_surfer_H{h_tok}.dat"


def _strip_decimal_zeros(text: str) -> str:
    if "." in text and "e" not in text.lower():
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def format_dotnet_double(value: float) -> str:
    """近似复现 .NET ``Double.ToString(InvariantCulture)``（用于 X/Y/Z）。"""
    if math.isnan(value):
        return "Nan"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value == 0.0:
        return "0"
    abs_v = abs(value)
    if 1e-4 <= abs_v < 1e15:
        d = Decimal(f"{value:.15g}")
        s = format(d, "f")
        return _strip_decimal_zeros(s)
    return f"{value:.15G}"


def format_dotnet_single(value: float) -> str:
    """近似复现 .NET ``Single.ToString(InvariantCulture)``（用于场变量）。"""
    if math.isnan(value):
        return "Nan"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    # 转回 IEEE-754 float32 精度（7 位有效数字）
    f32 = struct.unpack("<f", struct.pack("<f", float(value)))[0]
    if f32 == 0.0:
        return "0"
    abs_v = abs(f32)
    if 1e-4 <= abs_v < 1e7:
        d = Decimal(f"{f32:.7g}")
        s = format(d, "f")
        return _strip_decimal_zeros(s)
    return f"{f32:.7G}"


def _pad15(text: str) -> str:
    if len(text) >= COLUMN_WIDTH:
        return text
    return (" " * (COLUMN_WIDTH - len(text))) + text


def export_surfer_dat(
    wrm_path: str | Path,
    out_path: str | Path,
    *,
    site_name: Optional[str] = None,
    synthesis: Optional[int] = None,
    mapping_label: Optional[str] = None,
    height: Optional[float] = None,
    direction: int = -1,
    overwrite: bool = True,
) -> Dict[str, Any]:
    """从 ``.wrm`` 离线生成与 MUP 一致的 Surfer ``.dat`` 文件。

    ``out_path`` 可为目标 ``.dat`` 文件路径或输出目录；若为目录（或无 ``.dat`` 后缀），
    则自动按 ``build_surfer_filename`` 命名落盘。
    """
    wrm = open_wrm(wrm_path)

    # 身份校验（复核 P1-2）：文件名末尾的综合号必须与调用方请求一致，否则会
    # 产出“名字写 S4、数据是 S3”的错误交付物。
    if synthesis is not None:
        _suffix = Path(wrm_path).stem.rsplit("_", 1)[-1]
        if _suffix.isdigit() and int(_suffix) != int(synthesis):
            raise SurferExportError(
                f"{wrm_path}: 文件综合号为 {_suffix}，与请求的综合 {synthesis} 不一致"
            )

    if height is None:
        hs = wrm.heights()
        height_val = hs[0] if hs else 0.0
    else:
        height_val = float(height)

    # 读取 X, Y, Z（WRM v3 传 height=-1, dir=-1；WRM v2 先按 height 找再退 -1）
    xyz_cols: List[Tuple[str, List[float]]] = []
    for col_name, ds in _XYZ_DATASENSE:
        vals = wrm.read_values(ds, height=None if wrm.version == 3 else height_val, direction=-1)
        if not vals and wrm.version == 2 and wrm.v2_grid:
            # WRM v2 兜底按网格参数还原 X, Y
            g = wrm.v2_grid
            if col_name == "X":
                vals = [
                    g["xmin"] + ix * g["resx"]
                    for _iy in range(g["ny"])
                    for ix in range(g["nx"])
                ]
            elif col_name == "Y":
                vals = [
                    g["ymin"] + iy * g["resy"]
                    for iy in range(g["ny"])
                    for _ix in range(g["nx"])
                ]
        if vals:
            xyz_cols.append((col_name, vals))

    if len(xyz_cols) < 3:
        raise SurferExportError(
            f"{wrm.path}: 缺少 X/Y/Z 坐标块（Z 为地形，Surfer 固定三列），无法导出 Surfer"
        )

    var_cols: List[Tuple[str, List[float]]] = []
    for var_name, ds in MAPPING_VAR_DATASENSE:
        if ds == 0:
            continue
        vals = wrm.read_values(ds, height=height_val, direction=direction)
        if vals:
            var_cols.append((var_name, vals))

    if not var_cols:
        raise SurferExportError(
            f"{wrm.path}: 在 height={height_val}, direction={direction} 下未找到任何 MappingVar 场块"
        )

    n_rows = len(var_cols[-1][1])
    if any(len(vals) != n_rows for _name, vals in xyz_cols):
        raise SurferExportError(f"{wrm.path}: X/Y/Z 点数与场数据行数不一致")

    # 解析输出路径
    out = Path(out_path)
    if out.suffix.lower() != ".dat":
        s_name = site_name or wrm.path.stem
        syn_num = int(synthesis) if synthesis is not None else 4
        m_label = mapping_label if mapping_label is not None else ("Mapping(1)" if wrm.version == 3 else None)
        out = out / build_surfer_filename(s_name, syn_num, m_label, height_val)

    if out.exists() and not overwrite:
        raise SurferExportError(f"目标文件已存在且未允许覆盖: {out}")

    out.parent.mkdir(parents=True, exist_ok=True)
    headers = [name for name, _ in xyz_cols] + [name for name, _ in var_cols]

    lines: List[str] = ["".join(_pad15(h) for h in headers)]
    for i in range(n_rows):
        row_parts = [_pad15(format_dotnet_double(vals[i])) for _name, vals in xyz_cols]
        for _name, vals in var_cols:
            if len(vals) > 0 and len(vals) <= n_rows:
                row_parts.append(_pad15(format_dotnet_single(vals[i])))
        lines.append("".join(row_parts))

    payload = ("\r\n".join(lines) + "\r\n").encode("ascii")

    # 原子落盘
    fd, tmp_name = tempfile.mkstemp(prefix=".surfer_", dir=str(out.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        os.replace(tmp_name, out)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    return {
        "ok": True,
        "wrm_path": str(wrm.path),
        "wrm_version": wrm.version,
        "dat_path": str(out),
        "columns": headers,
        "row_count": n_rows,
        "size_bytes": len(payload),
    }


def parse_surfer_dat(path: str | Path) -> SurferTable:
    """解析 MUP Surfer ``.dat`` 文件，返回结构化表与列字典。"""
    src = Path(path)
    if not src.is_file():
        raise SurferExportError(f"Surfer .dat 文件不存在: {src}")
    text = src.read_text(encoding="ascii", errors="strict")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise SurferExportError(f"{src}: Surfer 文件为空或缺少数据行")
    columns = lines[0].split()
    n_cols = len(columns)
    rows: List[List[float]] = []
    col_map: Dict[str, List[float]] = {col: [] for col in columns}
    for idx, ln in enumerate(lines[1:], start=2):
        parts = ln.split()
        if len(parts) != n_cols:
            raise SurferExportError(
                f"{src} 第 {idx} 行列数={len(parts)} 与表头 {n_cols} 不一致"
            )
        vals: List[float] = []
        for col, tok in zip(columns, parts):
            v = float("nan") if tok.lower() == "nan" else float(tok)
            vals.append(v)
            col_map[col].append(v)
        rows.append(vals)
    return SurferTable(columns=columns, rows=rows, column_map=col_map)


def compare_surfer_files(
    generated_path: str | Path,
    reference_path: str | Path,
    *,
    numeric_tol: float = 1e-4,
) -> Dict[str, Any]:
    """逐字节与逐行结构化对比两份 Surfer ``.dat`` 文件。"""
    gen_p = Path(generated_path)
    ref_p = Path(reference_path)
    gen_bytes = gen_p.read_bytes()
    ref_bytes = ref_p.read_bytes()

    gen_lines = gen_bytes.split(b"\r\n")
    ref_lines = ref_bytes.split(b"\r\n")
    if gen_lines and gen_lines[-1] == b"":
        gen_lines = gen_lines[:-1]
    if ref_lines and ref_lines[-1] == b"":
        ref_lines = ref_lines[:-1]

    gen_hdr = gen_lines[0].decode("ascii", errors="replace") if gen_lines else ""
    ref_hdr = ref_lines[0].decode("ascii", errors="replace") if ref_lines else ""

    exact_bytes = gen_bytes == ref_bytes
    header_exact = gen_hdr == ref_hdr
    line_count_match = len(gen_lines) == len(ref_lines)
    crlf_only_gen = gen_bytes.count(b"\r\n") == gen_bytes.count(b"\n")
    crlf_only_ref = ref_bytes.count(b"\r\n") == ref_bytes.count(b"\n")

    line_diffs: List[Dict[str, Any]] = []
    max_abs_diff = 0.0
    for i, (gl, rl) in enumerate(zip(gen_lines[1:], ref_lines[1:]), start=1):
        if gl != rl and len(line_diffs) < 20:
            line_diffs.append({"line": i, "gen": gl.decode("ascii", "replace"), "ref": rl.decode("ascii", "replace")})
        gp = gl.decode("ascii", "replace").split()
        rp = rl.decode("ascii", "replace").split()
        for a, b in zip(gp, rp):
            try:
                fa = float("nan") if a.lower() == "nan" else float(a)
                fb = float("nan") if b.lower() == "nan" else float(b)
                if math.isnan(fa) and math.isnan(fb):
                    continue
                diff = abs(fa - fb)
                if diff > max_abs_diff:
                    max_abs_diff = diff
            except ValueError:
                pass

    return {
        "exact_bytes": exact_bytes,
        "header_exact": header_exact,
        "gen_header": gen_hdr,
        "ref_header": ref_hdr,
        "line_count_gen": len(gen_lines),
        "line_count_ref": len(ref_lines),
        "line_count_match": line_count_match,
        "crlf_gen": crlf_only_gen,
        "crlf_ref": crlf_only_ref,
        "gen_line_lengths": sorted({len(ln) for ln in gen_lines}),
        "ref_line_lengths": sorted({len(ln) for ln in ref_lines}),
        "max_abs_diff": max_abs_diff,
        "numeric_within_tol": max_abs_diff <= numeric_tol,
        "first_line_diffs": line_diffs,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MUP 综合结果 Surfer (.dat) 离线导出与对比工具")
    p.add_argument("--wrm", help="输入 .wrm 文件路径（MUP WRM v2/v3）")
    p.add_argument("--out", help="输出 .dat 路径或目录")
    p.add_argument("--site", default=None, help="站点/工程名前缀")
    p.add_argument("--synthesis", type=int, default=4, help="综合号（默认 4）")
    p.add_argument("--mapping", default=None, help="Mapping 标签（如 Mapping(1)）")
    p.add_argument("--height", type=float, default=None, help="高度（默认读取 WRM 高度）")
    p.add_argument("--direction", type=int, default=-1, help="扇区方向（-1 为全向，默认 -1）")
    p.add_argument("--no-overwrite", action="store_true", help="禁止覆盖已存在文件")
    p.add_argument("--compare", nargs=2, metavar=("GEN", "REF"), help="对比两份 .dat 文件")
    p.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.compare:
        report = compare_surfer_files(args.compare[0], args.compare[1])
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if (report["header_exact"] and report["line_count_match"] and report["numeric_within_tol"]) else 1
    if not args.wrm or not args.out:
        print("错误：需要 --wrm 和 --out，或使用 --compare GEN REF", file=sys.stderr)
        return 2
    res = export_surfer_dat(
        args.wrm,
        args.out,
        site_name=args.site,
        synthesis=args.synthesis,
        mapping_label=args.mapping,
        height=args.height,
        direction=args.direction,
        overwrite=not args.no_overwrite,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"Surfer 导出成功: {res['dat_path']} ({res['row_count']} 行, {len(res['columns'])} 列)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
