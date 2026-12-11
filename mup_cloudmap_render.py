# encoding: utf-8
"""MUP 综合结果云图渲染器（PySide6 离屏 QImage/QPainter，叠加风机与测风塔）。

视觉规范依据 MUP 1.10.1 程序集逆向与样式分析：
  - 色带（Derived from ``MTDImageRendering.dll`` ``MTDImageRenderingUtils::get_DefaultPalette``）：
    17 个精确 RGB 停靠点（紫→蓝→青→绿→黄→橙→红），默认线性插值
    （``IsZoned=false``，对应 ``GetColorForValue``），亦支持 ``--zoned`` 离散分级。
  - 栅格重采样（Derived from ``MTDImageRenderingUtils::ResizeImage``）：
    双线性/平滑插值映射至严格 **1:1 等比例** 投影坐标画布（CGCS2000 / UTM 米），
    保证风场与机位几何不变形。
  - 图例与极值刻度（Derived from ``Meteodyn.Tools.Drawing.Legend``）：
    按数据范围自动规整步长（2~20 个分级区间），右侧垂直色标栏含单位与数值刻度。
  - 风机 / 测风塔标记（Inferred 视觉等价实现；MUP 桌面端基于 Telerik ``RadMap`` +
    ``MBAElementPointOnMap`` 编译 BAML 资源渲染，本模块在离屏画布上复现高对比
    三叶风轮风机图标与三角测风塔铁塔图标及白边标注框）。

用法::

    QT_QPA_PLATFORM=offscreen py -3.11 mup_cloudmap_render.py \\
        --dat "清苑自动化测试_map_S4_surfer_Mapping(1)_H185.dat" \\
        --out "cloudmap_Vmoy.png" \\
        --project "C:\\path\\to\\清苑自动化测试反馈" \\
        --field Vmoy
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

if sys.platform == "win32" and "QT_QPA_FONTDIR" not in os.environ:
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    if win_fonts.is_dir():
        os.environ["QT_QPA_FONTDIR"] = str(win_fonts)

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)

import mup_surfer_export as surfer

__all__ = [
    "CloudmapRenderError",
    "MUP_DEFAULT_PALETTE",
    "FIELD_ALIASES",
    "FIELD_METADATA",
    "field_display_name",
    "MapPoint",
    "CloudmapGrid",
    "surfer_table_to_grid",
    "load_project_points",
    "interpolate_palette",
    "compute_nice_ticks",
    "render_cloudmap_png",
    "main",
]

# Derived from MTD.ImageRendering.Utils.MTDImageRenderingUtils::get_DefaultPalette (17 RGB stops)
MUP_DEFAULT_PALETTE: Tuple[Tuple[int, int, int], ...] = (
    (148, 0, 211),
    (70, 0, 234),
    (7, 12, 254),
    (79, 121, 244),
    (120, 197, 208),
    (44, 153, 69),
    (41, 148, 12),
    (126, 194, 40),
    (161, 225, 49),
    (178, 247, 42),
    (212, 255, 25),
    (245, 243, 5),
    (255, 198, 0),
    (255, 133, 0),
    (255, 34, 0),
    (200, 4, 0),
    (156, 0, 0),
)

FIELD_ALIASES: Dict[str, str] = {
    "A": "At", "a": "At",
    "K": "Kt", "k": "Kt",
    "TI": "Tmoy", "ti": "Tmoy",
    "Vm": "Vmoy", "ws": "Vmoy",
}

# 显示名对标 MUP「综合结果 → 数据类型」下拉（2026-12-11 用户截图）：
# 图片与界面只显示中文名；内部字段码（.dat 列名）保持原值，用于选列、
# 文件命名与回执，身份与展示分离。
FIELD_METADATA: Dict[str, Tuple[str, str, int]] = {
    "Vmoy": ("平均风速", "m/s", 2),
    "Tmoy": ("湍流强度", "", 3),
    "Incmoy": ("入流角", "°", 2),
    "Potan": ("能量密度", "W/m²", 1),
    "Prodan": ("不考虑折减的发电量", "GWh/year", 2),
    "Fact": ("容量系数", "", 3),
    "At": ("韦布尔参数 A", "m/s", 2),
    "Kt": ("韦布尔参数 K", "", 3),
    "vxmoy50": ("极风速", "m/s", 2),
    "vxpte50": ("阵风极风速", "m/s", 2),
    "Shear": ("风切变", "", 3),
    "Z": ("地形海拔", "m", 1),
}


def field_display_name(field_name: str) -> str:
    """字段码/别名 → MUP 显示名；未知列原样返回（identity 不被改写）。"""
    raw = str(field_name or "").strip()
    code = FIELD_ALIASES.get(raw, raw)
    meta = FIELD_METADATA.get(code)
    return meta[0] if meta else raw


class CloudmapRenderError(Exception):
    """云图数据解析或渲染失败。"""


@dataclass(frozen=True)
class MapPoint:
    kind: str  # "turbine" | "mast"
    label: str
    x: float
    y: float
    z: Optional[float] = None
    source: str = ""


@dataclass
class CloudmapGrid:
    field: str
    xs: np.ndarray  # ascending shape (nx,)
    ys: np.ndarray  # ascending shape (ny,)
    values: np.ndarray  # shape (ny, nx) float64, NaN for missing

    @property
    def xmin(self) -> float:
        return float(self.xs[0])

    @property
    def xmax(self) -> float:
        return float(self.xs[-1])

    @property
    def ymin(self) -> float:
        return float(self.ys[0])

    @property
    def ymax(self) -> float:
        return float(self.ys[-1])

    @property
    def step_x(self) -> float:
        return float(self.xs[1] - self.xs[0]) if len(self.xs) > 1 else 0.0

    @property
    def step_y(self) -> float:
        return float(self.ys[1] - self.ys[0]) if len(self.ys) > 1 else 0.0


def _ensure_qt_app() -> QGuiApplication:
    app = QGuiApplication.instance()
    if app is None:
        # 只有本模块自己起 Qt 时才强制离屏（无窗口服务）。调用方已有 GUI
        # 应用（如云图查看/编辑器）时必须沿用它的平台，不能把整个进程切成
        # offscreen——那会让窗口“建了但永远不显示”。
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        # 用 QApplication 而不是 QGuiApplication：同一进程里先做离屏渲染、再起
        # 云图编辑器（或测试混跑）时，Qt 只允许一个应用实例；若先建的是纯 GUI
        # 应用，后续 QApplication 会被拒并直接 abort。offscreen 平台同样支持
        # QApplication，渲染结果不变。
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication(["mup_cloudmap_render"])
        except Exception:  # noqa: BLE001 —— 只有 QtGui 的环境退回纯 GUI 应用
            app = QGuiApplication(["mup_cloudmap_render"])
    return app


def _pick_cjk_font_family() -> str:
    preferred = [
        "Microsoft YaHei UI",
        "Microsoft YaHei",
        "SimHei",
        "Noto Sans CJK SC",
        "Source Han Sans CN",
        "PingFang SC",
        "Arial",
    ]
    available = set(QFontDatabase.families())
    for name in preferred:
        if name in available:
            return name
    return QFont().defaultFamily()


def surfer_table_to_grid(table: surfer.SurferTable, field_name: str = "Vmoy") -> CloudmapGrid:
    """将 SurferTable 转为规则二维网格 (ny, nx)。"""
    if field_name not in table.column_map:
        alias = FIELD_ALIASES.get(field_name)
        if alias and alias in table.column_map:
            field_name = alias
    if field_name not in table.column_map:
        # 大小写不敏感匹配
        by_lower = {c.lower(): c for c in table.columns}
        matched = by_lower.get(field_name.lower())
        if not matched:
            raise CloudmapRenderError(
                f"字段 {field_name!r} 不在 Surfer 列中（可用：{', '.join(table.columns)}）"
            )
        field_name = matched

    xs_raw = np.asarray(table.column_map["X"], dtype=np.float64)
    ys_raw = np.asarray(table.column_map["Y"], dtype=np.float64)
    vs_raw = np.asarray(table.column_map[field_name], dtype=np.float64)

    xs_unique = np.unique(np.round(xs_raw, 6))
    ys_unique = np.unique(np.round(ys_raw, 6))
    nx, ny = len(xs_unique), len(ys_unique)
    if nx < 2 or ny < 2:
        raise CloudmapRenderError(f"网格维度不足以绘图: nx={nx}, ny={ny}")

    grid = np.full((ny, nx), np.nan, dtype=np.float64)
    x_idx = np.searchsorted(xs_unique, np.round(xs_raw, 6))
    y_idx = np.searchsorted(ys_unique, np.round(ys_raw, 6))
    grid[y_idx, x_idx] = vs_raw

    return CloudmapGrid(field=field_name, xs=xs_unique, ys=ys_unique, values=grid)


# --------------------------------------------------------------------------
# 坐标点位加载（风机 + 测风塔）
# --------------------------------------------------------------------------

_COORD_LINE_RE = re.compile(r"^\s*([^\s,;]+)\s+([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)(?:\s+([-+]?\d+(?:\.\d+)?))?")


def _try_parse_plaintext_coord_file(path: Path, kind: str) -> Tuple[List[MapPoint], Optional[str]]:
    """尝试读取 CFT/JWD 坐标文本；遇到 DLP 加密/二进制文件时降级跳过并给告警。"""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return [], f"无法读取坐标文件 {path.name}: {exc}"

    # 快速检查二进制 / DLP 加密头（非 printable ASCII/UTF-8/GBK 文本）
    sample = raw[:256]
    ctrl_count = sum(1 for b in sample if b < 9 or (14 <= b < 32) or b == 127)
    if ctrl_count > max(4, len(sample) // 16):
        return [], f"坐标文件 {path.name} 疑似加密或二进制格式（跳过）"

    text = None
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return [], f"坐标文件 {path.name} 编码无法解析（跳过）"

    pts: List[MapPoint] = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        m = _COORD_LINE_RE.match(s)
        if not m:
            continue
        label = m.group(1)
        try:
            x = float(m.group(2))
            y = float(m.group(3))
            z = float(m.group(4)) if m.group(4) is not None else None
        except ValueError:
            continue
        if x < 100000.0 or y < 1000000.0:
            continue
        pts.append(MapPoint(kind=kind, label=label, x=x, y=y, z=z, source=str(path)))
    return pts, None


def _load_from_element_plans(project_dir: Path) -> List[MapPoint]:
    pts: List[MapPoint] = []
    for plan_path in sorted(project_dir.rglob("element-*/plan.json")):
        try:
            data = json.loads(plan_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        elements = ((data.get("plan") or {}).get("elements")) or data.get("elements") or []
        for el in elements:
            if not isinstance(el, dict):
                continue
            raw_kind = str(el.get("kind") or "").strip().lower()
            disc = str(el.get("discriminator") or "").lower()
            if raw_kind in ("turbine", "windturbine") or "windturbine" in disc:
                kind = "turbine"
            elif raw_kind in ("mast", "metmast") or "mast" in disc:
                kind = "mast"
            else:
                continue
            label = str(el.get("label") or "").strip()
            if not label:
                continue
            try:
                x = float(el["x"])
                y = float(el["y"])
                z = float(el["z"]) if el.get("z") is not None else None
            except (KeyError, TypeError, ValueError):
                continue
            pts.append(MapPoint(kind=kind, label=label, x=x, y=y, z=z, source=str(plan_path)))
    return pts


def _load_from_params_json(project_dir: Path) -> List[MapPoint]:
    pts: List[MapPoint] = []
    params_path = project_dir / "project.params.json"
    if not params_path.is_file():
        return pts
    try:
        data = json.loads(params_path.read_text(encoding="utf-8"))
    except Exception:
        return pts
    for key, default_kind in (("turbines", "turbine"), ("masts", "mast"), ("elements", "")):
        items = data.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or default_kind).strip().lower()
            if kind not in ("turbine", "mast"):
                continue
            label = str(item.get("label") or item.get("name") or "").strip()
            if not label or "x" not in item or "y" not in item:
                continue
            pts.append(MapPoint(
                kind=kind,
                label=label,
                x=float(item["x"]),
                y=float(item["y"]),
                z=float(item["z"]) if item.get("z") is not None else None,
                source=str(params_path),
            ))
    return pts


def _load_from_chain_excel(project_dir: Path) -> List[MapPoint]:
    pts: List[MapPoint] = []
    try:
        import openpyxl
    except ImportError:
        return pts
    for xlsx in sorted(project_dir.rglob("*_全链_*.xlsx")):
        try:
            wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
        except Exception:
            continue
        try:
            if "element" not in wb.sheetnames:
                continue
            ws = wb["element"]
            rows = list(ws.iter_rows(values_only=True))
            if len(rows) < 2:
                continue
            hdr = [str(c or "").strip().lower() for c in rows[0]]
            idx = {h: i for i, h in enumerate(hdr)}
            if not {"label", "x", "y"}.issubset(idx):
                continue
            for r in rows[1:]:
                label = str(r[idx["label"]] or "").strip()
                if not label:
                    continue
                kind_raw = str(r[idx.get("kind", -1)] or "").strip().lower() if "kind" in idx else ""
                if kind_raw in ("mapping", "result"):
                    continue
                kind = "mast" if kind_raw in ("mast", "metmast") else ("turbine" if kind_raw in ("turbine", "windturbine", "wt") else "")
                if not kind:
                    continue
                try:
                    x = float(r[idx["x"]])
                    y = float(r[idx["y"]])
                except (TypeError, ValueError):
                    continue
                pts.append(MapPoint(kind=kind, label=label, x=x, y=y, source=str(xlsx)))
        finally:
            wb.close()
    return pts


def _load_from_wrp(wrp_path: Path) -> List[MapPoint]:
    pts: List[MapPoint] = []
    try:
        import mup_matrix_expander as exp
        wrp = exp.open_wrp(wrp_path)
    except Exception:
        return pts
    try:
        xs = wrp.values(exp.DATA_SENSE["coordinate_x"])
        ys = wrp.values(exp.DATA_SENSE["coordinate_y"])
        is_wt = wrp.values(exp.DATA_SENSE["is_wind_turbine"])
        labels = list(wrp.labels)
    except Exception:
        return pts
    for i, label in enumerate(labels):
        if i >= len(xs) or i >= len(ys):
            break
        kind = "turbine" if (i < len(is_wt) and float(is_wt[i]) > 0.5) else "mast"
        pts.append(MapPoint(kind=kind, label=label, x=float(xs[i]), y=float(ys[i]), source=str(wrp_path)))
    return pts


def load_project_points(
    project_dir: Optional[str | Path] = None,
    *,
    points_json: Optional[str | Path] = None,
    wrp_path: Optional[str | Path] = None,
) -> Tuple[List[MapPoint], List[str]]:
    """从项目目录 / JSON / WRP 加载风机与测风塔点位，并按 (kind, label) 去重。"""
    points: List[MapPoint] = []
    warnings: List[str] = []

    if points_json:
        pj = Path(points_json)
        if pj.is_file():
            items = json.loads(pj.read_text(encoding="utf-8"))
            if isinstance(items, dict):
                items = items.get("elements") or items.get("points") or []
            for item in items:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "turbine").strip().lower()
                if kind not in ("turbine", "mast"):
                    kind = "turbine"
                label = str(item.get("label") or item.get("name") or "").strip()
                if label and "x" in item and "y" in item:
                    points.append(MapPoint(
                        kind=kind,
                        label=label,
                        x=float(item["x"]),
                        y=float(item["y"]),
                        z=float(item["z"]) if item.get("z") is not None else None,
                        source=str(pj),
                    ))

    if project_dir:
        pdir = Path(project_dir)
        if pdir.is_dir():
            # 1. element-*/plan.json（结构化明文，最可靠）
            points.extend(_load_from_element_plans(pdir))
            # 2. project.params.json
            points.extend(_load_from_params_json(pdir))
            # 3. 03-WT输入/测风塔及机位点坐标/*.txt
            for txt in sorted(pdir.rglob("*.txt")):
                low = txt.name.lower()
                if "cft" in low and "信息" not in low:
                    pts, warn = _try_parse_plaintext_coord_file(txt, "mast")
                    points.extend(pts)
                    if warn:
                        warnings.append(warn)
                elif "jwd" in low or "机位" in low:
                    pts, warn = _try_parse_plaintext_coord_file(txt, "turbine")
                    points.extend(pts)
                    if warn:
                        warnings.append(warn)
            # 4. *_全链_*.xlsx
            if not points:
                points.extend(_load_from_chain_excel(pdir))
            # 5. _server_fetch/**/*.wrp
            if not points:
                for wrp_p in sorted(pdir.rglob("*.wrp")):
                    points.extend(_load_from_wrp(wrp_p))
                    if points:
                        break

    if wrp_path and not points:
        points.extend(_load_from_wrp(Path(wrp_path)))

    # 去重（保留最先来源）
    dedup: List[MapPoint] = []
    seen = set()
    for pt in points:
        key = (pt.kind, pt.label)
        if key in seen:
            continue
        seen.add(key)
        dedup.append(pt)
    return dedup, warnings


# --------------------------------------------------------------------------
# 色标与刻度计算
# --------------------------------------------------------------------------


def interpolate_palette(
    t: np.ndarray,
    palette: Sequence[Tuple[int, int, int]] = MUP_DEFAULT_PALETTE,
    *,
    zoned: bool = True,
) -> np.ndarray:
    """把归一化数组 t in [0, 1] 映射为 uint8 RGBA (..., 4)。

    对应 MUP ``MTDImageRenderingUtils::GetColorForValue``：
    ``zoned=False`` 做相邻停靠点线性插值并四舍五入；``zoned=True`` 取离散分档。
    """
    pal = np.asarray(palette, dtype=np.float64)
    n = len(pal)
    t_clipped = np.clip(t, 0.0, 1.0)
    if zoned:
        idx = np.clip(np.floor(t_clipped * n).astype(np.int64), 0, n - 1)
        rgb = np.rint(pal[idx]).astype(np.uint8)
    else:
        scaled = t_clipped * (n - 1)
        lo = np.floor(scaled).astype(np.int64)
        hi = np.minimum(lo + 1, n - 1)
        frac = (scaled - lo)[..., None]
        rgb = np.rint(pal[lo] * (1.0 - frac) + pal[hi] * frac).astype(np.uint8)
    rgba = np.empty(rgb.shape[:-1] + (4,), dtype=np.uint8)
    rgba[..., :3] = rgb
    rgba[..., 3] = 255
    return rgba


def compute_nice_ticks(
    vmin: float,
    vmax: float,
    target_intervals: int = 8,
    *,
    include_bounds: bool = True,
) -> List[float]:
    """按 MUP Legend 思想（区间数 2~20）生成规整刻度值列表。"""
    span = vmax - vmin
    if span <= 0 or not math.isfinite(span):
        return [vmin]
    raw_step = span / max(target_intervals, 2)
    exp = math.floor(math.log10(raw_step))
    mag = 10.0 ** exp
    norm = raw_step / mag
    for nice in (1.0, 2.0, 2.5, 5.0, 10.0):
        if norm <= nice * 1.05:
            step = nice * mag
            break
    else:
        step = 10.0 * mag

    # 确保区间数在 2..20 之间（对应 Legend::VerifyAndCorrectStep）
    while span / step > 20.0:
        step *= 2.0
    while span / step < 2.0 and step > 1e-12:
        step *= 0.5

    start = math.ceil((vmin - 1e-9 * span) / step) * step
    ticks: List[float] = []
    cur = start
    while cur <= vmax + 1e-9 * span:
        ticks.append(round(cur, 10))
        cur += step
    if include_bounds:
        if not ticks or abs(ticks[0] - vmin) > 0.35 * step:
            ticks.insert(0, vmin)
        if abs(ticks[-1] - vmax) > 0.35 * step:
            ticks.append(vmax)
    return ticks


def _refined_precision(base_prec: int, ticks: Sequence[float]) -> int:
    """参照 MUP Legend::GetRefinedPrecisionIfNeeded 自动补足刻度小数位数。"""
    prec = int(base_prec)
    if len(ticks) >= 2:
        diffs = [abs(ticks[i + 1] - ticks[i]) for i in range(len(ticks) - 1) if abs(ticks[i + 1] - ticks[i]) > 1e-12]
        if diffs:
            min_step = min(diffs)
            while prec < 6 and min_step <= (10.0 ** (-prec)) * 1.0001:
                prec += 1
    return prec


def _format_tick(val: float, precision: int) -> str:
    if abs(val) < 1e-9:
        val = 0.0
    text = f"{val:.{precision}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _bilinear_resample_grid(grid: CloudmapGrid, out_w: int, out_h: int) -> np.ndarray:
    """将 (ny, nx) 规则场双线性重采样到 (out_h, out_w) 图像坐标系（第 0 行在北 ymax）。"""
    ny, nx = grid.values.shape
    u = np.linspace(0.0, nx - 1.0, out_w)
    # 图像顶部 py=0 对应 ymax (row=ny-1)，底部 py=out_h-1 对应 ymin (row=0)
    v = np.linspace(ny - 1.0, 0.0, out_h)

    x0 = np.floor(u).astype(np.int64)
    x1 = np.minimum(x0 + 1, nx - 1)
    fx = (u - x0)[None, :]

    y0 = np.floor(v).astype(np.int64)
    y1 = np.minimum(y0 + 1, ny - 1)
    fy = (v - y0)[:, None]

    z00 = grid.values[np.ix_(y0, x0)]
    z01 = grid.values[np.ix_(y0, x1)]
    z10 = grid.values[np.ix_(y1, x0)]
    z11 = grid.values[np.ix_(y1, x1)]

    return (
        z00 * (1.0 - fy) * (1.0 - fx)
        + z01 * (1.0 - fy) * fx
        + z10 * fy * (1.0 - fx)
        + z11 * fy * fx
    )


# --------------------------------------------------------------------------
# 矢量标记绘制（风机 & 测风塔 & 指北针 & 比例尺）
# --------------------------------------------------------------------------


def _draw_turbine_marker(painter: QPainter, px: float, py: float, radius: float = 9.0) -> None:
    """绘制 MUP 风格风力发电机线稿标记（轮毂位于 (px, py)）。

    视觉参照 MUP 桌面端机位图：黑色细线 + 白色填充的三叶片风机、锥形塔筒、
    黑色底座，塔筒右侧一枚绿色定位圆点。白色外描边用于保证在深色云图上
    仍然清晰，但主体保持黑白线稿，与 MUP 截图一致。
    """
    r = float(radius)
    hub_x, hub_y = float(px), float(py) - r * 0.15
    base_y = float(py) + r * 1.05
    black = QColor(24, 24, 24)
    white = QColor(255, 255, 255)

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)

    # 塔筒：上窄下宽的梯形，白底黑边（比叶片短，保持 MUP 的转子/塔筒比例）。
    tower = QPolygonF([
        QPointF(hub_x - r * 0.07, hub_y + r * 0.08),
        QPointF(hub_x + r * 0.07, hub_y + r * 0.08),
        QPointF(hub_x + r * 0.16, base_y - r * 0.10),
        QPointF(hub_x - r * 0.16, base_y - r * 0.10),
    ])
    painter.setPen(QPen(white, 3.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(Qt.NoBrush)
    painter.drawPolygon(tower)
    painter.setPen(QPen(black, 1.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(QBrush(white))
    painter.drawPolygon(tower)

    # 三叶片：从轮毂向外逐渐收窄的圆角叶片。
    angles_deg = (-90.0, 30.0, 150.0)
    for deg in angles_deg:
        rad = math.radians(deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)

        def _local(length: float, offset: float) -> QPointF:
            return QPointF(
                hub_x + length * cos_a - offset * sin_a,
                hub_y + length * sin_a + offset * cos_a,
            )

        blade = QPainterPath()
        blade.moveTo(_local(r * 0.12, -r * 0.08))
        blade.quadTo(_local(r * 0.45, -r * 0.14), _local(r * 0.84, -r * 0.075))
        blade.quadTo(_local(r * 1.06, -r * 0.045), _local(r * 1.12, 0.0))
        blade.quadTo(_local(r * 1.06, r * 0.045), _local(r * 0.84, r * 0.075))
        blade.quadTo(_local(r * 0.45, r * 0.14), _local(r * 0.12, r * 0.08))
        blade.closeSubpath()
        painter.setPen(QPen(white, 2.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(QBrush(white))
        painter.drawPath(blade)
        painter.setPen(QPen(black, 1.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(QBrush(white))
        painter.drawPath(blade)

    # 轮毂与黑色底座。
    painter.setPen(Qt.NoPen)
    painter.setBrush(QBrush(black))
    painter.drawEllipse(QPointF(hub_x, hub_y), r * 0.15, r * 0.15)
    painter.drawRoundedRect(
        QRectF(hub_x - r * 0.24, base_y - r * 0.05, r * 0.48, r * 0.14),
        r * 0.05, r * 0.05,
    )

    # 绿色定位点（MUP 机位图同款）：放在塔筒右侧，避免压住下风向叶片。
    painter.setPen(QPen(QColor(22, 101, 52), 0.6))
    painter.setBrush(QBrush(QColor(46, 204, 113)))
    painter.drawEllipse(QPointF(hub_x + r * 0.52, hub_y + r * 0.62), r * 0.18, r * 0.18)
    painter.restore()


def _draw_mast_marker(painter: QPainter, px: float, py: float, size: float = 9.5) -> None:
    """绘制 MUP 风格测风塔线稿标记（格构塔 + 顶部平台，定位中心在 (px, py)）。"""
    s = float(size)
    top_y = float(py) - s * 0.98
    bottom_y = float(py) + s * 0.92
    top_hw, bottom_hw = s * 0.20, s * 0.62
    black = QColor(24, 24, 24)
    white = QColor(255, 255, 255)

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)

    legs = QPolygonF([
        QPointF(px - top_hw, top_y),
        QPointF(px + top_hw, top_y),
        QPointF(px + bottom_hw, bottom_y),
        QPointF(px - bottom_hw, bottom_y),
    ])
    painter.setPen(QPen(white, 3.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(Qt.NoBrush)
    painter.drawPolygon(legs)
    painter.setPen(QPen(black, 1.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(QBrush(white))
    painter.drawPolygon(legs)

    # 横撑与交叉斜撑：格构塔的识别特征。
    levels = (0.0, 0.28, 0.56, 0.82, 1.0)
    points: List[Tuple[float, float, float]] = []
    for t in levels:
        y = top_y + (bottom_y - top_y) * t
        hw = top_hw + (bottom_hw - top_hw) * t
        points.append((y, px - hw, px + hw))
    painter.setPen(QPen(black, 0.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    for y, left, right in points:
        painter.drawLine(QPointF(left, y), QPointF(right, y))
    for idx in range(len(points) - 1):
        y1, l1, r1 = points[idx]
        y2, l2, r2 = points[idx + 1]
        painter.drawLine(QPointF(l1, y1), QPointF(r2, y2))
        painter.drawLine(QPointF(r1, y1), QPointF(l2, y2))

    # 顶部平台与两根小风向杆。
    painter.setPen(QPen(black, 1.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.drawLine(QPointF(px - s * 0.52, top_y), QPointF(px + s * 0.52, top_y))
    painter.drawLine(QPointF(px - s * 0.38, top_y), QPointF(px - s * 0.38, top_y - s * 0.18))
    painter.drawLine(QPointF(px + s * 0.38, top_y), QPointF(px + s * 0.38, top_y - s * 0.18))

    # 底座。
    painter.setPen(Qt.NoPen)
    painter.setBrush(QBrush(black))
    painter.drawRoundedRect(
        QRectF(px - s * 0.36, bottom_y - s * 0.04, s * 0.72, s * 0.14),
        s * 0.04, s * 0.04,
    )

    # 绿色定位点。
    painter.setPen(QPen(QColor(22, 101, 52), 0.6))
    painter.setBrush(QBrush(QColor(46, 204, 113)))
    painter.drawEllipse(QPointF(px + s * 0.78, py + s * 0.02), s * 0.17, s * 0.17)
    painter.restore()


def _fit_text_font(
    painter: QPainter,
    text: str,
    max_width: float,
    font: QFont,
    min_point_size: float = 6.0,
) -> QFont:
    """把一行文字缩到给定宽度内（MUP 长字段名如「不考虑折减的发电量」）。

    度量绑定当前 painter 设备，因此 150/300 DPI 下都按实际像素宽判断；
    缩到下限仍放不下时保持下限，由调用方的矩形裁剪兜底。
    """
    fitted = QFont(font)
    painter.setFont(fitted)
    for _ in range(6):
        width = QFontMetricsF(painter.fontMetrics()).horizontalAdvance(text)
        if width <= max_width or fitted.pointSizeF() <= min_point_size:
            break
        fitted.setPointSizeF(max(
            min_point_size, fitted.pointSizeF() * max_width / width * 0.97))
        painter.setFont(fitted)
    return fitted


def _draw_label_with_halo(
    painter: QPainter,
    x: float,
    y: float,
    text: str,
    font: QFont,
    text_color: QColor = QColor(20, 20, 20),
    bg_color: QColor = QColor(255, 255, 255, 242),
    scale: float = 1.0,
) -> None:
    """绘制 MUP 同款点位标签：白底、细黑边、黑色文字，中心锚定在 (x, y)。"""
    painter.save()
    painter.setFont(font)
    # 绑定到当前绘制设备：--dpi 改变时文字度量随设备缩放（复核 P2-5）。
    fm = QFontMetricsF(painter.fontMetrics())
    text_w = max(fm.boundingRect(text).width(), fm.horizontalAdvance(text)) + 2.0 * scale
    text_h = max(fm.boundingRect(text).height(), fm.height())
    pad_x, pad_y = 4.0 * scale, 1.5 * scale
    box_w, box_h = text_w + 2 * pad_x, text_h + 2 * pad_y
    box = QRectF(x - box_w / 2.0, y - box_h / 2.0, box_w, box_h)
    painter.setPen(QPen(QColor(20, 20, 20), 1.0 * scale))
    painter.setBrush(QBrush(bg_color))
    painter.drawRect(box)
    painter.setPen(text_color)
    painter.drawText(box, Qt.AlignCenter | Qt.TextDontClip, text)
    painter.restore()


def _place_point_labels(
    painter: QPainter,
    entries: List[Dict[str, Any]],
    map_rect: QRectF,
    font: QFont,
    scale: float = 1.0,
) -> Dict[int, QRectF]:
    """为点位标签做确定性避让：优先放在图标上方，冲突时尝试左右/下方。

    MUP 在密集机位区也会自动错开标签。这里不引额外依赖，只做矩形碰撞 +
    边界检查；所有候选都失败时退回原始上方位置，保证标签一定可见。
    """
    painter.save()
    painter.setFont(font)
    fm = QFontMetricsF(painter.fontMetrics())
    icon_rects: List[QRectF] = []
    for entry in entries:
        r = float(entry["icon_r"])
        icon_rects.append(QRectF(
            entry["px"] - r * 1.10, entry["py"] - r * 1.20,
            r * 2.20, r * 2.45,
        ))

    placed: List[QRectF] = []
    boxes: Dict[int, QRectF] = {}
    for idx, entry in enumerate(entries):
        text = str(entry["label"])
        text_w = max(fm.horizontalAdvance(text), fm.boundingRect(text).width())
        text_h = max(fm.height(), fm.boundingRect(text).height())
        box_w, box_h = text_w + 8.0 * scale, text_h + 3.0 * scale
        px, py = float(entry["px"]), float(entry["py"])
        r = float(entry["icon_r"])

        above_y = py - r * 1.55 - box_h / 2.0 - 3.0 * scale
        below_y = py + r * 1.25 + box_h / 2.0 + 3.0 * scale
        right_x = px + r * 1.15 + box_w / 2.0 + 5.0 * scale
        left_x = px - r * 1.15 - box_w / 2.0 - 5.0 * scale
        candidates = (
            (px, above_y),
            (px - box_w * 0.55, above_y),
            (px + box_w * 0.55, above_y),
            (right_x, py - r * 0.30),
            (left_x, py - r * 0.30),
            (px, below_y),
        )

        chosen: Optional[QRectF] = None
        inner = map_rect.adjusted(2.0 * scale, 2.0 * scale, -2.0 * scale, -2.0 * scale)
        for cx, cy in candidates:
            rect = QRectF(cx - box_w / 2.0, cy - box_h / 2.0, box_w, box_h)
            if not inner.contains(rect):
                continue
            if any(rect.adjusted(-1.0 * scale, -1.0 * scale, 1.0 * scale, 1.0 * scale).intersects(other)
                   for other in placed):
                continue
            if any(rect.intersects(icon_rects[j])
                   for j in range(len(entries)) if j != idx):
                continue
            chosen = rect
            break
        if chosen is None:
            chosen = QRectF(px - box_w / 2.0, above_y - box_h / 2.0, box_w, box_h)
        placed.append(chosen)
        boxes[idx] = chosen
    painter.restore()
    return boxes


def _draw_north_arrow(
    painter: QPainter,
    cx: float,
    cy: float,
    size: float = 18.0,
    font: Optional[QFont] = None,
    scale: float = 1.0,
) -> None:
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    # 外圈半透明底盘
    painter.setPen(QPen(QColor(60, 65, 75, 180), 1.0))
    painter.setBrush(QBrush(QColor(255, 255, 255, 220)))
    painter.drawEllipse(QPointF(cx, cy), size * 1.25, size * 1.25)
    # 北向实心箭头（避开顶部 N 标签）
    top_y = cy - size * 0.35
    bot_y = cy + size * 0.72
    mid_y = cy + size * 0.45
    left_half = QPolygonF([QPointF(cx, top_y), QPointF(cx - size * 0.36, bot_y), QPointF(cx, mid_y)])
    right_half = QPolygonF([QPointF(cx, top_y), QPointF(cx + size * 0.36, bot_y), QPointF(cx, mid_y)])
    painter.setPen(QPen(QColor(30, 35, 45), 1.0))
    painter.setBrush(QBrush(QColor(30, 35, 45)))
    painter.drawPolygon(left_half)
    painter.setBrush(QBrush(QColor(255, 255, 255)))
    painter.drawPolygon(right_half)
    if font is not None:
        f = QFont(font)
        f.setPointSizeF(max(7.5, f.pointSizeF() - 0.5))
        f.setBold(True)
        painter.setFont(f)
        painter.setPen(QColor(20, 25, 35))
        painter.drawText(
            QRectF(cx - 12 * scale, cy - size * 1.20, 24 * scale, 14 * scale),
            Qt.AlignCenter,
            "N",
        )
    painter.restore()


def _draw_scale_bar(
    painter: QPainter,
    x_right: float,
    y_bottom: float,
    px_per_meter: float,
    span_m: float,
    font: QFont,
    scale: float = 1.0,
) -> None:
    if px_per_meter <= 0 or span_m <= 0:
        return
    target_m = span_m * 0.22
    exp = math.floor(math.log10(target_m))
    mag = 10.0 ** exp
    norm = target_m / mag
    nice_m = mag * (1.0 if norm < 1.5 else (2.0 if norm < 3.5 else (5.0 if norm < 7.5 else 10.0)))
    bar_px = nice_m * px_per_meter
    if bar_px < 40.0 * scale or bar_px > 260.0 * scale:
        return

    painter.save()
    pad = 8.0 * scale
    box = QRectF(x_right - bar_px - 2 * pad, y_bottom - 34.0 * scale,
                 bar_px + 2 * pad, 30.0 * scale)
    painter.setPen(QPen(QColor(90, 95, 105, 180), 0.9 * scale))
    painter.setBrush(QBrush(QColor(255, 255, 255, 220)))
    painter.drawRoundedRect(box, 3.0 * scale, 3.0 * scale)

    bx = box.left() + pad
    by = box.bottom() - 6.0 * scale
    half = bar_px / 2.0
    painter.setPen(QPen(QColor(25, 30, 35), 1.0 * scale))
    painter.setBrush(QBrush(QColor(25, 30, 35)))
    painter.drawRect(QRectF(bx, by - 4.5 * scale, half, 4.5 * scale))
    painter.setBrush(QBrush(QColor(255, 255, 255)))
    painter.drawRect(QRectF(bx + half, by - 4.5 * scale, half, 4.5 * scale))

    label = f"{int(nice_m)} m" if nice_m < 1000 else (f"{nice_m / 1000:g} km")
    f = QFont(font)
    f.setPointSizeF(8.5)
    painter.setFont(f)
    painter.setPen(QColor(25, 30, 35))
    painter.drawText(QRectF(bx, box.top() + 2.0 * scale, bar_px, 14.0 * scale), Qt.AlignCenter, label)
    painter.restore()


# --------------------------------------------------------------------------
# 主渲染函数
# --------------------------------------------------------------------------


def _crop_grid(grid: CloudmapGrid, crop: Sequence[float]) -> Tuple[CloudmapGrid, Dict[str, float]]:
    """按投影坐标 (xmin, ymin, xmax, ymax) 裁剪子栅格，至少保留 2×2 栅格。"""
    try:
        vals = [float(v) for v in crop]
    except (TypeError, ValueError) as exc:
        raise CloudmapRenderError(f"非法裁剪范围 {crop!r}: {exc}") from exc
    if len(vals) != 4 or not all(math.isfinite(v) for v in vals):
        raise CloudmapRenderError(
            f"非法裁剪范围 {crop!r}: 需要 4 个有限数值 (xmin, ymin, xmax, ymax)"
        )
    req_xmin, req_ymin, req_xmax, req_ymax = vals
    req_dict = {
        "xmin": req_xmin,
        "ymin": req_ymin,
        "xmax": req_xmax,
        "ymax": req_ymax,
    }
    grid_desc = f"({grid.xmin:g}, {grid.ymin:g}, {grid.xmax:g}, {grid.ymax:g})"
    req_desc = f"({req_xmin:g}, {req_ymin:g}, {req_xmax:g}, {req_ymax:g})"
    if req_xmax <= req_xmin or req_ymax <= req_ymin:
        raise CloudmapRenderError(
            f"裁剪范围退化（xmax<=xmin 或 ymax<=ymin）: 请求={req_desc}, 栅格={grid_desc}"
        )

    x0 = max(req_xmin, grid.xmin)
    x1 = min(req_xmax, grid.xmax)
    y0 = max(req_ymin, grid.ymin)
    y1 = min(req_ymax, grid.ymax)
    if x1 <= x0 or y1 <= y0:
        raise CloudmapRenderError(
            f"裁剪范围完全在栅格之外: 请求={req_desc}, 栅格={grid_desc}"
        )

    ix0 = int(np.searchsorted(grid.xs, x0, side="left"))
    ix1 = int(np.searchsorted(grid.xs, x1, side="right"))
    iy0 = int(np.searchsorted(grid.ys, y0, side="left"))
    iy1 = int(np.searchsorted(grid.ys, y1, side="right"))
    if (ix1 - ix0) < 2 or (iy1 - iy0) < 2:
        raise CloudmapRenderError(
            f"裁剪范围过小（至少需保留 2×2 栅格，实际 {ix1 - ix0}×{iy1 - iy0}）: "
            f"请求={req_desc}, 栅格={grid_desc}"
        )

    sub = CloudmapGrid(
        field=grid.field,
        xs=grid.xs[ix0:ix1],
        ys=grid.ys[iy0:iy1],
        values=grid.values[iy0:iy1, ix0:ix1],
    )
    return sub, req_dict


def render_cloudmap_png(
    dat_path: str | Path,
    out_png: str | Path,
    *,
    project_dir: Optional[str | Path] = None,
    points_json: Optional[str | Path] = None,
    wrp_path: Optional[str | Path] = None,
    points: Optional[Sequence[MapPoint]] = None,
    field: str = "Vmoy",
    title: Optional[str] = None,
    width: int = 1400,
    height: int = 1080,
    dpi: int = 150,
    zoned: bool = True,
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
    show_header: bool = False,
    show_stats: bool = False,
    crop: Optional[Tuple[float, float, float, float]] = None,
) -> Dict[str, Any]:
    """将 Surfer ``.dat`` 渲染为带 MUP 色标、投影坐标轴、风机与测风塔标记的 PNG。"""
    _ensure_qt_app()

    table = surfer.parse_surfer_dat(dat_path)
    grid = surfer_table_to_grid(table, field_name=field)
    crop_requested_m: Optional[Dict[str, float]] = None
    grid_snapped = False
    if crop is not None:
        grid, crop_requested_m = _crop_grid(grid, crop)
        grid_snapped = any(
            abs(req - eff) > 1e-6
            for req, eff in (
                (crop_requested_m["xmin"], grid.xmin),
                (crop_requested_m["ymin"], grid.ymin),
                (crop_requested_m["xmax"], grid.xmax),
                (crop_requested_m["ymax"], grid.ymax),
            )
        )

    valid = grid.values[np.isfinite(grid.values)]
    if valid.size == 0:
        raise CloudmapRenderError(f"字段 {grid.field} 全为 NaN，无法渲染")

    data_min = float(np.min(valid))
    data_max = float(np.max(valid))
    data_mean = float(np.mean(valid))
    c_min = float(vmin) if vmin is not None else data_min
    c_max = float(vmax) if vmax is not None else data_max
    if c_max <= c_min:
        c_max = c_min + 1e-6

    if points is not None:
        loaded_points = list(points)
        point_warnings: List[str] = []
    else:
        loaded_points, point_warnings = load_project_points(
            project_dir=project_dir, points_json=points_json, wrp_path=wrp_path,
        )

    img = QImage(int(width), int(height), QImage.Format_ARGB32)
    dpm = round(int(dpi) / 0.0254)
    img.setDotsPerMeterX(dpm)
    img.setDotsPerMeterY(dpm)
    img.fill(QColor(255, 255, 255))

    painter = QPainter(img)
    try:
        return _paint_cloudmap(
            painter, img, dat_path, out_png, grid,
            loaded_points=loaded_points, point_warnings=point_warnings,
            data_min=data_min, data_max=data_max, data_mean=data_mean,
            c_min=c_min, c_max=c_max,
            title=title, width=width, height=height, dpi=dpi, zoned=zoned,
            show_header=show_header, show_stats=show_stats,
            crop_requested_m=crop_requested_m, grid_snapped=grid_snapped,
        )
    finally:
        if painter.isActive():
            painter.end()


def _paint_cloudmap(
    painter: QPainter,
    img: QImage,
    dat_path: str | Path,
    out_png: str | Path,
    grid: CloudmapGrid,
    *,
    loaded_points: List[MapPoint],
    point_warnings: List[str],
    data_min: float,
    data_max: float,
    data_mean: float,
    c_min: float,
    c_max: float,
    title: Optional[str],
    width: int,
    height: int,
    dpi: int,
    zoned: bool,
    show_header: bool = False,
    show_stats: bool = False,
    crop_requested_m: Optional[Dict[str, float]] = None,
    grid_snapped: bool = False,
) -> Dict[str, Any]:
    font_family = _pick_cjk_font_family()
    title_font = QFont(font_family, 14, QFont.Bold)
    sub_font = QFont(font_family, 9.5)
    axis_font = QFont(font_family, 8.5)
    label_font = QFont(font_family, 8.5)
    legend_title_font = QFont(font_family, 10, QFont.Bold)

    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)

    # 版面缩放：QFont 以 pt 计，文字会随 QImage 的设备 DPI 放大；边距、色标、
    # 图例、刻度框等固定像素版面必须同步放大，否则 300 DPI 导出时文字会被画布
    # 边缘裁掉或相互遮挡（2026-12-11 用户截图：图例/坐标轴/单位压在一起）。
    # 以 150 DPI 为基准；低于基准时不再缩小（避免小图版面进一步变挤）。
    ui = max(1.0, float(dpi) / 150.0)

    def S(v: float) -> float:
        return float(v) * ui

    # 版面布局：顶部标题区（可隐藏）、左侧留白（Y 轴刻度）、右侧图例色标区、底部留白（X 轴刻度）
    margin_top = S(74.0) if show_header else S(16.0)
    margin_bottom = S(66.0)
    margin_left = S(104.0)
    sidebar_w = S(235.0)
    margin_right = S(24.0) + sidebar_w

    avail_w = max(200.0, width - margin_left - margin_right)
    avail_h = max(200.0, height - margin_top - margin_bottom)

    span_x = max(grid.xmax - grid.xmin, 1e-3)
    span_y = max(grid.ymax - grid.ymin, 1e-3)
    # 严格 1:1 比例尺（像素/米相同）
    px_per_m = min(avail_w / span_x, avail_h / span_y)
    map_w = span_x * px_per_m
    map_h = span_y * px_per_m
    map_left = margin_left + (avail_w - map_w) / 2.0
    map_top = margin_top + (avail_h - map_h) / 2.0
    map_rect = QRectF(map_left, map_top, map_w, map_h)

    # 1. 标题与副标题（仅 show_header=True 时绘制）
    field_label, field_unit, field_prec = FIELD_METADATA.get(
        grid.field, (grid.field, "", 2)
    )
    turbines = [pt for pt in loaded_points if pt.kind == "turbine"]
    masts = [pt for pt in loaded_points if pt.kind == "mast"]

    if show_header:
        dat_name = Path(dat_path).stem
        main_title = title or f"{dat_name} — {field_label}"
        painter.setFont(title_font)
        painter.setPen(QColor(20, 28, 38))
        painter.drawText(
            QRectF(margin_left, S(12.0), width - margin_left - S(24.0), S(28.0)),
            Qt.AlignLeft | Qt.AlignVCenter,
            main_title,
        )

        subtitle = (
            f"投影坐标系 (m)  |  网格 {grid.values.shape[1]}×{grid.values.shape[0]} "
            f"(步长 {grid.step_x:g}m)  |  风机 {len(turbines)} 台  ·  测风塔 {len(masts)} 座"
        )
        painter.setFont(sub_font)
        painter.setPen(QColor(88, 96, 108))
        painter.drawText(
            QRectF(margin_left, S(40.0), width - margin_left - S(24.0), S(22.0)),
            Qt.AlignLeft | Qt.AlignVCenter,
            subtitle,
        )

    # 2. 生成并绘制云图栅格
    raster_w = max(2, int(round(map_w)))
    raster_h = max(2, int(round(map_h)))
    resampled = _bilinear_resample_grid(grid, raster_w, raster_h)
    valid_mask = np.isfinite(resampled)
    norm = np.where(valid_mask, (resampled - c_min) / (c_max - c_min), 0.0)
    rgba = interpolate_palette(norm, MUP_DEFAULT_PALETTE, zoned=zoned)
    rgba[~valid_mask, 3] = 0
    # QImage.Format_RGBA8888 字节序与 uint8 (H, W, 4) 一致
    rgba_c = np.ascontiguousarray(rgba)
    heat_img = QImage(rgba_c.data, raster_w, raster_h, raster_w * 4, QImage.Format_RGBA8888).copy()
    painter.drawImage(map_rect, heat_img)

    # 3. 坐标网格线与边框 + 刻度
    x_ticks = compute_nice_ticks(grid.xmin, grid.xmax, target_intervals=5, include_bounds=False)
    y_ticks = compute_nice_ticks(grid.ymin, grid.ymax, target_intervals=5, include_bounds=False)

    def _to_px(x_val: float, y_val: float) -> Tuple[float, float]:
        px = map_rect.left() + (x_val - grid.xmin) / span_x * map_rect.width()
        py = map_rect.bottom() - (y_val - grid.ymin) / span_y * map_rect.height()
        return px, py

    painter.save()
    painter.setClipRect(map_rect)
    grid_pen = QPen(QColor(255, 255, 255, 85), S(0.8), Qt.DashLine)
    painter.setPen(grid_pen)
    for xv in x_ticks:
        if grid.xmin < xv < grid.xmax:
            px, _ = _to_px(xv, grid.ymin)
            painter.drawLine(QPointF(px, map_rect.top()), QPointF(px, map_rect.bottom()))
    for yv in y_ticks:
        if grid.ymin < yv < grid.ymax:
            _, py = _to_px(grid.xmin, yv)
            painter.drawLine(QPointF(map_rect.left(), py), QPointF(map_rect.right(), py))
    painter.restore()

    # 外边框
    painter.setPen(QPen(QColor(45, 52, 64), S(1.4)))
    painter.setBrush(Qt.NoBrush)
    painter.drawRect(map_rect)

    # X / Y 刻度标签（若只剩少数刻度再补边界，避开相互重叠）
    painter.setFont(axis_font)
    for xv in x_ticks:
        px, _ = _to_px(xv, grid.ymin)
        if map_rect.left() - S(2) <= px <= map_rect.right() + S(2):
            painter.setPen(QPen(QColor(45, 52, 64), S(1.0)))
            painter.drawLine(QPointF(px, map_rect.bottom()), QPointF(px, map_rect.bottom() + S(5.0)))
            painter.drawText(QRectF(px - S(48.0), map_rect.bottom() + S(7.0), S(96.0), S(18.0)), Qt.AlignCenter, f"{xv:.0f}")
    painter.drawText(QRectF(map_rect.left(), map_rect.bottom() + S(28.0), map_rect.width(), S(18.0)), Qt.AlignCenter, "东坐标 Easting X (m)")

    for yv in y_ticks:
        _, py = _to_px(grid.xmin, yv)
        if map_rect.top() - S(2) <= py <= map_rect.bottom() + S(2):
            painter.setPen(QPen(QColor(45, 52, 64), S(1.0)))
            painter.drawLine(QPointF(map_rect.left() - S(5.0), py), QPointF(map_rect.left(), py))
            painter.drawText(QRectF(S(8.0), py - S(9.0), map_rect.left() - S(16.0), S(18.0)), Qt.AlignRight | Qt.AlignVCenter, f"{yv:.0f}")

    painter.save()
    painter.translate(S(22.0), map_rect.center().y())
    painter.rotate(-90.0)
    painter.drawText(QRectF(-S(120.0), -S(10.0), S(240.0), S(20.0)), Qt.AlignCenter, "北坐标 Northing Y (m)")
    painter.restore()

    # 4. 叠加风机与测风塔点位
    rendered_points: List[Dict[str, Any]] = []
    painter.save()
    painter.setClipRect(map_rect.adjusted(-S(2.0), -S(2.0), S(2.0), S(2.0)))
    entries: List[Dict[str, Any]] = []
    for pt in turbines:
        px, py = _to_px(pt.x, pt.y)
        entries.append({
            "kind": pt.kind, "label": pt.label, "x": pt.x, "y": pt.y,
            "px": px, "py": py, "icon_r": S(17.0),
            "in_bounds": map_rect.contains(QPointF(px, py)),
        })
    for pt in masts:
        px, py = _to_px(pt.x, pt.y)
        entries.append({
            "kind": pt.kind, "label": pt.label, "x": pt.x, "y": pt.y,
            "px": px, "py": py, "icon_r": S(11.5),
            "in_bounds": map_rect.contains(QPointF(px, py)),
        })
    visible_entries = [entry for entry in entries if entry["in_bounds"]]
    label_boxes = _place_point_labels(painter, visible_entries, map_rect, label_font, scale=ui)

    # 先画所有图标（测风塔置顶），再画所有标签，避免后画的图标盖住先画的标签。
    for entry in visible_entries:
        if entry["kind"] == "turbine":
            _draw_turbine_marker(painter, entry["px"], entry["py"], radius=S(17.0))
    for entry in visible_entries:
        if entry["kind"] == "mast":
            _draw_mast_marker(painter, entry["px"], entry["py"], size=S(11.5))
    for idx, entry in enumerate(visible_entries):
        box = label_boxes.get(idx)
        if box is None:
            continue
        _draw_label_with_halo(
            painter, box.center().x(), box.center().y(),
            entry["label"], label_font, scale=ui,
        )
    for entry in entries:
        rendered_points.append({
            "kind": entry["kind"], "label": entry["label"],
            "x": entry["x"], "y": entry["y"],
            "px": round(entry["px"], 2), "py": round(entry["py"], 2),
            "in_bounds": entry["in_bounds"],
        })

    # 指北针（右上角）与比例尺（右下角）
    _draw_north_arrow(painter, map_rect.right() - S(28.0), map_rect.top() + S(30.0),
                      size=S(17.0), font=axis_font, scale=ui)
    _draw_scale_bar(painter, map_rect.right() - S(10.0), map_rect.bottom() - S(8.0),
                    px_per_m, span_x, axis_font, scale=ui)
    painter.restore()

    # 5. 右侧色标栏与图例面板
    side_x = map_rect.right() + S(24.0)
    # 顶部下移，给色标单位标题留出字高，避免 300 DPI 时最高刻度与标题贴住。
    cb_top = map_rect.top() + S(40.0)
    cb_h = max(S(180.0), map_rect.height() * 0.56)
    cb_w = S(26.0)

    unit_text = f"{field_label} ({field_unit})" if field_unit else field_label
    # MUP 长字段名（如「不考虑折减的发电量 (GWh/year)」）在侧栏单行放不下，
    # 按实际像素宽缩字号，避免文字被色标/画布边缘截断。
    _fit_text_font(painter, unit_text, sidebar_w - S(16.0), legend_title_font)
    painter.setPen(QColor(25, 32, 42))
    painter.drawText(QRectF(side_x, map_rect.top(), sidebar_w - S(16.0), S(22.0)), Qt.AlignLeft | Qt.AlignVCenter, unit_text)

    # 垂直色条（顶部 vmax -> 底部 vmin）
    cb_steps = max(2, int(round(cb_h)))
    cb_t = np.linspace(1.0, 0.0, cb_steps)[:, None]
    cb_rgba = np.ascontiguousarray(np.repeat(interpolate_palette(cb_t, MUP_DEFAULT_PALETTE, zoned=zoned), 2, axis=1))
    cb_img = QImage(cb_rgba.data, 2, cb_steps, 2 * 4, QImage.Format_RGBA8888).copy()
    cb_rect = QRectF(side_x, cb_top, cb_w, cb_h)
    painter.drawImage(cb_rect, cb_img)
    painter.setPen(QPen(QColor(55, 62, 74), S(1.1)))
    painter.setBrush(Qt.NoBrush)
    painter.drawRect(cb_rect)

    # 色标刻度（按 MUP Legend 步长自动补齐精度，并剔除距边界过近的碰撞刻度）
    cb_ticks = compute_nice_ticks(c_min, c_max, target_intervals=8, include_bounds=True)
    tick_prec = _refined_precision(field_prec, cb_ticks)
    painter.setFont(axis_font)
    drawn_ty: List[float] = []
    for tv in cb_ticks:
        frac = (tv - c_min) / (c_max - c_min)
        ty = cb_rect.bottom() - frac * cb_rect.height()
        if any(abs(ty - prev) < S(16.0) for prev in drawn_ty):
            continue
        if cb_rect.top() - S(2) <= ty <= cb_rect.bottom() + S(2):
            drawn_ty.append(ty)
            painter.setPen(QPen(QColor(55, 62, 74), S(1.0)))
            painter.drawLine(QPointF(cb_rect.right(), ty), QPointF(cb_rect.right() + S(5.0), ty))
            painter.drawText(
                QRectF(cb_rect.right() + S(9.0), ty - S(9.0), S(120.0), S(18.0)),
                Qt.AlignLeft | Qt.AlignVCenter,
                f"{tv:.{tick_prec}f}" if abs(tv) >= 1e-9 else f"{0.0:.{tick_prec}f}",
            )

    # 图例框（点位标记 + 可选场统计）
    leg_top = cb_rect.bottom() + S(26.0)
    leg_box_h = S(168.0 if show_stats else 104.0)
    leg_box = QRectF(side_x, leg_top, sidebar_w - S(20.0), leg_box_h)
    painter.setPen(QPen(QColor(210, 215, 222), S(1.0)))
    painter.setBrush(QBrush(QColor(248, 250, 252)))
    painter.drawRoundedRect(leg_box, S(5.0), S(5.0))

    painter.setFont(legend_title_font)
    painter.setPen(QColor(25, 32, 42))
    leg_title = "图例与统计" if show_stats else "图例"
    painter.drawText(
        QRectF(leg_box.left() + S(10.0), leg_box.top() + S(8.0), leg_box.width() - S(20.0), S(20.0)),
        Qt.AlignLeft | Qt.AlignVCenter,
        leg_title,
    )

    _draw_turbine_marker(painter, leg_box.left() + S(22.0), leg_box.top() + S(44.0), radius=S(8.0))
    painter.setFont(axis_font)
    painter.setPen(QColor(35, 42, 52))
    painter.drawText(QRectF(leg_box.left() + S(40.0), leg_box.top() + S(34.0), leg_box.width() - S(48.0), S(20.0)), Qt.AlignLeft | Qt.AlignVCenter, f"风机位置 ({len(turbines)})")

    _draw_mast_marker(painter, leg_box.left() + S(22.0), leg_box.top() + S(74.0), size=S(8.0))
    painter.setPen(QColor(35, 42, 52))
    painter.drawText(QRectF(leg_box.left() + S(40.0), leg_box.top() + S(64.0), leg_box.width() - S(48.0), S(20.0)), Qt.AlignLeft | Qt.AlignVCenter, f"测风塔位置 ({len(masts)})")

    if show_stats:
        painter.setPen(QPen(QColor(220, 224, 230), S(0.9)))
        painter.drawLine(QPointF(leg_box.left() + S(10.0), leg_box.top() + S(94.0)), QPointF(leg_box.right() - S(10.0), leg_box.top() + S(94.0)))
        painter.setPen(QColor(70, 78, 90))
        stat_prec = max(field_prec + 2, 4) if abs(data_max - data_min) < 1.0 else max(field_prec + 1, 2)
        stats_lines = [
            f"最小值: {_format_tick(data_min, stat_prec)} {field_unit}".strip(),
            f"最大值: {_format_tick(data_max, stat_prec)} {field_unit}".strip(),
            f"平均值: {_format_tick(data_mean, stat_prec)} {field_unit}".strip(),
        ]
        for idx_s, s_line in enumerate(stats_lines):
            painter.drawText(
                QRectF(leg_box.left() + S(12.0), leg_box.top() + S(101.0) + idx_s * S(20.0), leg_box.width() - S(24.0), S(18.0)),
                Qt.AlignLeft | Qt.AlignVCenter,
                s_line,
            )

    painter.end()

    out_p = Path(out_png)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    if not img.save(str(out_p), "PNG"):
        raise CloudmapRenderError(f"QImage 保存 PNG 失败: {out_p}")

    return {
        "ok": True,
        "dat_path": str(dat_path),
        "out_png": str(out_p),
        "field": grid.field,
        "field_label": field_label,
        "width": int(width),
        "height": int(height),
        "dpi": int(dpi),
        "show_header": bool(show_header),
        "show_stats": bool(show_stats),
        "zoned": bool(zoned),
        "grid_shape": [int(grid.values.shape[0]), int(grid.values.shape[1])],
        "bounds_m": {"xmin": grid.xmin, "xmax": grid.xmax, "ymin": grid.ymin, "ymax": grid.ymax},
        "crop_requested_m": crop_requested_m,
        "grid_snapped": bool(grid_snapped),
        "map_rect_px": {
            "left": round(map_rect.left(), 2),
            "top": round(map_rect.top(), 2),
            "width": round(map_rect.width(), 2),
            "height": round(map_rect.height(), 2),
        },
        "stats": {"min": data_min, "max": data_max, "mean": data_mean},
        "turbines_count": len(turbines),
        "masts_count": len(masts),
        "points": rendered_points,
        "warnings": point_warnings,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MUP 综合结果 Surfer 云图 PNG 渲染器（PySide6 离屏）")
    p.add_argument("--dat", required=True, help="输入 Surfer .dat 文件路径")
    p.add_argument("--out", required=True, help="输出 PNG 文件路径")
    p.add_argument("--project", default=None, help="项目目录（用于自动解析风机与测风塔坐标）")
    p.add_argument("--points-json", default=None, help="显式点位 JSON 文件路径")
    p.add_argument("--wrp", default=None, help="可选 .wrp 文件路径（兜底提取点位）")
    p.add_argument("--field", default="Vmoy", help="渲染字段名（默认 Vmoy）")
    p.add_argument("--title", default=None, help="自定义图标题（需配合 --show-header）")
    p.add_argument("--width", type=int, default=1400, help="PNG 宽度像素（默认 1400）")
    p.add_argument("--height", type=int, default=1080, help="PNG 高度像素（默认 1080）")
    p.add_argument("--dpi", type=int, default=150, help="PNG DPI（默认 150）")
    p.add_argument("--zoned", dest="zoned", action="store_true", default=True, help="使用离散分档着色（默认开启）")
    p.add_argument("--no-zoned", dest="zoned", action="store_false", help="使用连续渐变着色")
    p.add_argument("--show-header", action="store_true", help="显示顶部标题与副标题（默认隐藏）")
    p.add_argument("--show-stats", action="store_true", help="在图例框内显示最小/最大/平均统计（默认隐藏）")
    p.add_argument("--crop", nargs=4, type=float, default=None, metavar=("XMIN", "YMIN", "XMAX", "YMAX"), help="投影坐标导出范围（米）")
    p.add_argument("--vmin", type=float, default=None, help="色标最小值覆写")
    p.add_argument("--vmax", type=float, default=None, help="色标最大值覆写")
    p.add_argument("--json", action="store_true", help="以 JSON 输出渲染回执")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    res = render_cloudmap_png(
        args.dat,
        args.out,
        project_dir=args.project,
        points_json=args.points_json,
        wrp_path=args.wrp,
        field=args.field,
        title=args.title,
        width=args.width,
        height=args.height,
        dpi=args.dpi,
        zoned=args.zoned,
        vmin=args.vmin,
        vmax=args.vmax,
        show_header=args.show_header,
        show_stats=args.show_stats,
        crop=tuple(args.crop) if args.crop is not None else None,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"云图渲染成功: {res['out_png']} ({res['width']}x{res['height']}, "
            f"风机 {res['turbines_count']} 台, 测风塔 {res['masts_count']} 座)"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
