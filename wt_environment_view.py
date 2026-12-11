# encoding: utf-8
"""地形/粗糙度分幅覆盖可视化：把「机位点、测风塔、计算域、已选分幅」画在同一张
相对位置图上，一眼判断库内加载的分幅是否真的覆盖整个计算域。

设计约束（与 mup_environment_plan 的分工）
------------------------------------------
- **唯一权威**：覆盖结论一律来自 `mup_environment_plan.domain_bbox / coverage_state
  / coverage_text`，本模块不重算覆盖比例、不重写 footprint 解析；
- 本模块只做一件事：把已有事实（WGS84 包围盒 / 投影坐标点）转成「以计算域中心
  为原点的本地米坐标」，再交给 Tk Canvas 绘制；
- 只读：不启动线程、不读数据库、不写盘；`build_environment_view` 不 import tkinter。

坐标基准
--------
本地米的 x 向东为正、y 向北为正（与投影坐标同向），Canvas 绘制时再翻转 y（北在上）。
EPSG:4326/4490 没有米制投影，用等距圆柱近似
`x = (lon-lon0)*cos(lat0)*111320`，`y = (lat-lat0)*110540`，并在 `unknowns` 注明。
"""
from __future__ import annotations

import math
from typing import Any, Optional

try:  # 纯模型测试不依赖 Tk；导入失败时仍可 `build_environment_view`
    import tkinter as tk
    from tkinter import font as tkfont
except Exception:  # pragma: no cover - 环境相关
    tk = None
    tkfont = None

import mup_environment_plan as mep

NATURE_LABELS = {"terrain": "地形", "roughness": "粗糙度"}
NATURES = ("terrain", "roughness")

# 等距圆柱近似（EPSG:4326/4490 本地米）
M_PER_DEG_LAT = 110540.0
M_PER_DEG_LON = 111320.0

# ── 画布配色（深色底，与参考实现 CoordKit 的视觉语义对齐）────────────────────
COLOR_BG = "#0b1220"
COLOR_PANEL = "#0f172a"
COLOR_BORDER = "#334155"
COLOR_TEXT = "#e2e8f0"
COLOR_MUTED = "#94a3b8"
COLOR_DOMAIN_OUTER = "#f59e0b"     # 外圆橙色虚线
COLOR_DOMAIN_SQUARE = "#fbbf24"    # 正方形琥珀
COLOR_DOMAIN_INNER = "#22d3ee"     # 内圆青色
COLOR_TERRAIN = "#22c55e"          # 地形分幅绿
COLOR_ROUGHNESS = "#d97706"        # 粗糙度分幅棕
COLOR_CANDIDATE = "#64748b"        # 候选分幅灰
COLOR_POINT = "#38bdf8"            # 机位点蓝
COLOR_MAST = "#ef4444"             # 测风塔红
COLOR_WARN = "#fbbf24"             # 覆盖未知黄
COLOR_WHITE = "#ffffff"

FONT_FAMILY = "Microsoft YaHei UI"


# ── 基础工具 ────────────────────────────────────────────────────────────────
def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _num(value: Any) -> Optional[float]:
    text = _text(value)
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _is_geographic(epsg: int) -> bool:
    return int(epsg or 0) in (4326, 4490)


def _terrain_module():
    """惰性导入投影模块；不可用时返回 None（纯逻辑仍可跑）。"""
    try:
        import mup_terrain_import as mti
        return mti
    except Exception:  # noqa: BLE001 —— 纯逻辑模块被单独引用时保持可用
        return None


class _LocalFrame:
    """把投影坐标 / WGS84 经纬度换算成「以域中心为原点的本地米」。"""

    def __init__(self, epsg: int, origin_xy: Optional[tuple] = None,
                 origin_lonlat: Optional[tuple] = None) -> None:
        self.epsg = int(epsg or 0)
        self.geographic = _is_geographic(self.epsg)
        self.origin_xy = tuple(origin_xy) if origin_xy else None
        self.origin_lonlat = tuple(origin_lonlat) if origin_lonlat else None
        self._params = None if self.geographic else _projection_params(self.epsg)

    @property
    def projection_available(self) -> bool:
        return self.geographic or self._params is not None

    def from_projected(self, x: Any, y: Any) -> Optional[tuple]:
        """项目投影坐标 → 本地米；地理坐标系下 x/y 按经纬度里程换算。"""
        x_num, y_num = _num(x), _num(y)
        if x_num is None or y_num is None:
            return None
        if self.geographic:
            return self.from_lonlat(x_num, y_num)
        ox, oy = self.origin_xy or (0.0, 0.0)
        return (x_num - ox, y_num - oy)

    def from_lonlat(self, lon: Any, lat: Any) -> Optional[tuple]:
        lon_num, lat_num = _num(lon), _num(lat)
        if lon_num is None or lat_num is None:
            return None
        if self.geographic:
            lon0, lat0 = self.origin_lonlat or (0.0, 0.0)
            return ((lon_num - lon0) * math.cos(math.radians(lat0)) * M_PER_DEG_LON,
                    (lat_num - lat0) * M_PER_DEG_LAT)
        if self._params is None or self.origin_xy is None:
            return None
        mti = _terrain_module()
        if mti is None:
            return None
        try:
            x, y = mti.tm_forward(lat_num, lon_num, self._params)
        except (TypeError, ValueError, ZeroDivisionError):
            return None
        return (x - self.origin_xy[0], y - self.origin_xy[1])

    def origin_wgs84(self) -> Optional[dict]:
        if self.origin_lonlat:
            return {"lon": float(self.origin_lonlat[0]),
                    "lat": float(self.origin_lonlat[1])}
        if self.geographic and self.origin_xy:
            return {"lon": float(self.origin_xy[0]), "lat": float(self.origin_xy[1])}
        if self._params is None or self.origin_xy is None:
            return None
        mti = _terrain_module()
        if mti is None:
            return None
        try:
            lat, lon = mti.tm_inverse(self.origin_xy[0], self.origin_xy[1], self._params)
        except (TypeError, ValueError, ZeroDivisionError):
            return None
        return {"lon": float(lon), "lat": float(lat)}


def _projection_params(epsg: int) -> Optional[tuple]:
    mti = _terrain_module()
    if mti is None:
        return None
    try:
        return mti.resolve_epsg_params(int(epsg or 0))
    except Exception:  # noqa: BLE001
        return None


def model_to_lonlat(model: Any, x_m: Any, y_m: Any) -> Optional[dict]:
    """把本地米坐标（以计算域中心为原点）等距圆柱近似反算为 WGS84 经纬度。"""
    if not isinstance(model, dict):
        return None
    x_num, y_num = _num(x_m), _num(y_m)
    if x_num is None or y_num is None:
        return None
    frame = model.get("frame")
    if not isinstance(frame, dict):
        return None
    center = frame.get("center")
    if not isinstance(center, dict):
        return None
    lon0, lat0 = _num(center.get("lon")), _num(center.get("lat"))
    if lon0 is None or lat0 is None:
        return None
    cos_lat = math.cos(math.radians(lat0))
    if abs(cos_lat) < 1e-9:
        return None
    lat = lat0 + y_num / M_PER_DEG_LAT
    lon = lon0 + x_num / (M_PER_DEG_LON * cos_lat)
    if not (math.isfinite(lon) and math.isfinite(lat)):
        return None
    return {"lon": float(lon), "lat": float(lat)}


def format_lonlat(lonlat: Any) -> str:
    """格式化鼠标位置经纬度（前缀「约」表明等距圆柱近似）。"""
    if not isinstance(lonlat, dict):
        return "经纬度未知"
    lon, lat = _num(lonlat.get("lon")), _num(lonlat.get("lat"))
    if lon is None or lat is None:
        return "经纬度未知"
    # 投影坐标系下这里只是等距圆柱近似，误差可达百米级；3 位小数与「约」的
    # 语义一致，也足够判断落在哪一景地形/粗糙度分幅。
    return "约 经度 {:.3f}°，纬度 {:.3f}°".format(lon, lat)


def _bounds_corners(bounds: Any) -> Optional[list]:
    if not isinstance(bounds, dict):
        return None
    west, south = _num(bounds.get("west")), _num(bounds.get("south"))
    east, north = _num(bounds.get("east")), _num(bounds.get("north"))
    if None in (west, south, east, north):
        return None
    return [(west, north), (east, north), (east, south), (west, south)]


def _bounds_rect(bounds: Any, frame: _LocalFrame) -> Optional[tuple]:
    corners = _bounds_corners(bounds)
    if not corners:
        return None
    locals_ = [frame.from_lonlat(lon, lat) for lon, lat in corners]
    if any(item is None for item in locals_):
        return None
    xs = [item[0] for item in locals_]
    ys = [item[1] for item in locals_]
    return (min(xs), min(ys), max(xs), max(ys))


# ── 纯模型：build_environment_view ──────────────────────────────────────────
def build_environment_view(summary: Any, plan_state: Any,
                           points: Any = None, epsg: int = 0,
                           candidates: Any = None) -> dict:
    """摘要 + 挂载计划 + 点 → 本地米坐标视图模型（纯数据）。"""
    summary = dict(summary or {}) if isinstance(summary, dict) else {}
    plan_state = dict(plan_state or {}) if isinstance(plan_state, dict) else {}
    epsg = int(_num(epsg) or 0)

    unknowns: list = []

    def note(text: str) -> None:
        text = _text(text)
        if text and text not in unknowns:
            unknowns.append(text)

    if _is_geographic(epsg):
        note("EPSG:{} 用经纬度近似换算为本地米".format(epsg))

    domain = mep.domain_bbox(summary, epsg)
    bbox_wgs84 = domain.get("bbox_wgs84")
    if bbox_wgs84 is None:
        note("计算域覆盖未知：{}".format(domain.get("note") or "缺少计算域坐标或投影参数"))

    # 各 nature 的原始层列表（不做 normalize，避免丢掉已解析的 bounds_wgs84）
    raw_layers: dict = {}
    for nature in NATURES:
        items = plan_state.get(nature)
        raw_layers[nature] = list(items) if isinstance(items, (list, tuple)) else []

    # 点的原始输入（坐标文件或调用方传入）
    if points is None:
        raw_points = _collect_points_from_summary(summary, note)
        points_source = "坐标文件"
    else:
        raw_points = list(points) if isinstance(points, (list, tuple)) else []
        points_source = "传入"

    origin_xy, origin_lonlat = _resolve_origin(
        domain, epsg, raw_layers, raw_points, note)
    frame = _LocalFrame(epsg, origin_xy, origin_lonlat)

    model_points = _build_points(raw_points, summary, frame, points_source, note)
    model_layers = []
    for nature in NATURES:
        for layer in raw_layers[nature]:
            item = _build_layer(nature, layer, domain, frame, epsg, note)
            if item is not None:
                model_layers.append(item)

    model_candidates = []
    for item in (candidates or []) if isinstance(candidates, (list, tuple)) else []:
        built = _build_candidate(item, domain, frame, epsg, note)
        if built is not None:
            model_candidates.append(built)

    coverage = _build_coverage(domain, bbox_wgs84, raw_layers, note)
    frame_info = _build_frame(domain, model_layers, model_candidates,
                              model_points, frame)
    admin = None
    try:
        import china_admin
        center = frame_info.get("center") or {}
        lon, lat = _num(center.get("lon")), _num(center.get("lat"))
        if lon is not None and lat is not None:
            admin = china_admin.locate(lon, lat)
            if isinstance(admin, dict):
                admin = dict(admin)
                admin["boundary"] = _build_admin_boundary(
                    admin, lon, lat, frame)
    except Exception:  # noqa: BLE001 —— 行政区定位失败不影响视图构建
        admin = None

    return {
        "epsg": epsg,
        "frame": frame_info,
        "domain": {
            "center_x": domain.get("center_x"),
            "center_y": domain.get("center_y"),
            "square": _domain_square(summary, domain, frame, note),
            "inner_circle": {"r_m": _num(summary.get("domain_radius_r"))},
            "outer_circle": {"r_m": _num(summary.get("domain_outer_radius"))
                             or domain.get("outer_radius")},
            "bbox_wgs84": bbox_wgs84,
            "note": _text(domain.get("note")),
        },
        "points": model_points,
        "layers": model_layers,
        "candidates": model_candidates,
        "coverage": coverage,
        "admin": admin,
        "unknowns": unknowns,
    }


def _collect_points_from_summary(summary: dict, note) -> list:
    work_dir = _text(summary.get("work_dir"))
    if not work_dir:
        return []
    try:
        import wt_project_workdir_parser as wp
    except Exception as exc:  # noqa: BLE001
        note("无法导入坐标文件解析器：{}".format(exc))
        return []
    try:
        return list(wp.collect_points(work_dir) or [])
    except Exception as exc:  # noqa: BLE001
        note("解析项目坐标文件失败：{}".format(exc))
        return []


def _resolve_origin(domain: dict, epsg: int, raw_layers: dict,
                    raw_points: list, note) -> tuple:
    """确定本地原点：域中心 → 分幅包围盒联合中心 → 点均值 → (0,0)。"""
    geographic = _is_geographic(epsg)
    center_x, center_y = _num(domain.get("center_x")), _num(domain.get("center_y"))
    if center_x is not None and center_y is not None:
        origin_xy = (center_x, center_y)
        origin_lonlat = None
        if geographic:
            origin_lonlat = (center_x, center_y)
        else:
            center_ll = domain.get("center_wgs84") or {}
            lon, lat = _num(center_ll.get("lon")), _num(center_ll.get("lat"))
            if lon is not None and lat is not None:
                origin_lonlat = (lon, lat)
        return origin_xy, origin_lonlat

    # 退路 1：所有已知分幅包围盒的联合中心
    corners_lon, corners_lat = [], []
    for nature in NATURES:
        for layer in raw_layers.get(nature) or []:
            if not isinstance(layer, dict):
                continue
            corners = _bounds_corners(layer.get("bounds_wgs84"))
            if not corners:
                continue
            corners_lon.extend(item[0] for item in corners)
            corners_lat.extend(item[1] for item in corners)
    if corners_lon and corners_lat:
        lon0 = (min(corners_lon) + max(corners_lon)) / 2.0
        lat0 = (min(corners_lat) + max(corners_lat)) / 2.0
        if geographic:
            note("缺少计算域中心，本地原点退用分幅包围盒中心")
            return (lon0, lat0), (lon0, lat0)
        params = _projection_params(epsg)
        mti = _terrain_module()
        if params is not None and mti is not None:
            try:
                x, y = mti.tm_forward(lat0, lon0, params)
            except (TypeError, ValueError, ZeroDivisionError):
                x = y = None
            if x is not None and y is not None:
                note("缺少计算域中心，本地原点退用分幅包围盒中心")
                return (x, y), (lon0, lat0)
        note("缺少计算域中心且投影不可用，无法用分幅中心作原点")

    # 退路 2：点坐标均值
    xs, ys = [], []
    for point in raw_points or []:
        if not isinstance(point, dict):
            continue
        x, y = _num(point.get("x")), _num(point.get("y"))
        if x is None or y is None:
            continue
        if geographic and (abs(x) > 180.0 or abs(y) > 90.0):
            continue
        xs.append(x)
        ys.append(y)
    if xs and ys:
        note("缺少计算域中心，本地原点退用点位中心")
        origin = (sum(xs) / len(xs), sum(ys) / len(ys))
        # 地理坐标系没有独立投影原点：x/y 就是经纬度，两者必须同时给
        # from_lonlat 用，否则会退回 (0,0) 把点整体平移。
        return origin, (origin if geographic else None)

    note("没有可用的计算域/分幅/点位坐标，本地原点取 (0,0)")
    return (0.0, 0.0), None


def _build_points(raw_points: list, summary: dict, frame: _LocalFrame,
                  points_source: str, note) -> list:
    out: list = []
    index: dict = {}

    def add(name, category, local, z, lon, lat, source):
        item = {"name": name, "category": category,
                "x_m": local[0], "y_m": local[1], "z": z,
                "lon": lon, "lat": lat, "source": source}
        out.append(item)
        index[(name, category)] = item

    for point in raw_points or []:
        if not isinstance(point, dict):
            continue
        name = _text(point.get("name"))
        category = _text(point.get("category")) or "JWD"
        local = frame.from_projected(point.get("x"), point.get("y"))
        lon, lat = _num(point.get("lon")), _num(point.get("lat"))
        if local is None and lon is not None and lat is not None:
            local = frame.from_lonlat(lon, lat)
        if local is None:
            note("点 {} 缺坐标（或坐标无法换算到本地米）".format(name or "(未命名)"))
            continue
        add(name, category, local, _num(point.get("z")), lon, lat, points_source)

    for mast in summary.get("masts") or []:
        if not isinstance(mast, dict):
            continue
        name = _text(mast.get("mastName"))
        if not name:
            continue
        if (name, "CFT") in index:
            continue  # 同塔优先用坐标文件的 x/y
        lon, lat = _num(mast.get("longitude")), _num(mast.get("latitude"))
        local = frame.from_lonlat(lon, lat) if lon is not None and lat is not None else None
        if local is None:
            note("测风塔 {} 的经纬度无法换算到本地米".format(name))
            continue
        z = _num(mast.get("elevation"))
        if z is None:
            z = _num(mast.get("hubHeight"))
        add(name, "CFT", local, z, lon, lat, "CFT信息")

    return out


def _build_layer(nature: str, layer: Any, domain: dict, frame: _LocalFrame,
                 epsg: int, note) -> Optional[dict]:
    if not isinstance(layer, dict):
        note("{}分幅条目不是有效字典，已跳过".format(NATURE_LABELS[nature]))
        return None
    kind = _text(layer.get("kind")).lower()
    selector = _text(layer.get("selector")) or None
    path = _text(layer.get("path")) or None
    if not kind:
        kind = "library" if selector else "local"
    title = _text(layer.get("title")) or selector or (path or "(未命名分幅)")
    label = NATURE_LABELS[nature]

    bounds = layer.get("bounds_wgs84")
    if not isinstance(bounds, dict):
        bounds = None
    note_text = ""
    if bounds is None and kind == "local" and path:
        try:
            bounds = mep.local_raster_bounds(path, epsg_default=epsg)
        except Exception as exc:  # noqa: BLE001
            note("{}分幅「{}」读取 GeoTIFF 包围盒失败：{}".format(label, title, exc))
        if bounds is None:
            note_text = "本地分幅没有可用的 GeoTIFF 包围盒"

    rect = _bounds_rect(bounds, frame) if bounds else None
    if bounds is not None and rect is None:
        note_text = "分幅包围盒无法换算到本地米（投影不可用）"
        note("{}分幅「{}」{}".format(label, title, note_text))
    elif bounds is None and not note_text:
        note_text = "分幅缺少 WGS84 包围盒（库内 Footprint 未解析）"
        note("{}分幅「{}」{}".format(label, title, note_text))

    state = "unknown"
    if bounds is not None and rect is not None and domain.get("bbox_wgs84"):
        try:
            state = mep.coverage_state(domain["bbox_wgs84"], [bounds])["state"]
        except Exception as exc:  # noqa: BLE001
            state = "unknown"
            note("{}分幅「{}」覆盖判定失败：{}".format(label, title, exc))
    if state == "unknown" and not note_text:
        note_text = "覆盖未知（缺少计算域范围或分幅包围盒）"

    return {
        "nature": nature, "kind": kind, "title": title,
        "selector": selector, "path": path,
        "x0_m": rect[0] if rect else None, "y0_m": rect[1] if rect else None,
        "x1_m": rect[2] if rect else None, "y1_m": rect[3] if rect else None,
        "state": state, "note": note_text,
    }


def _build_candidate(item: Any, domain: dict, frame: _LocalFrame,
                     epsg: int, note) -> Optional[dict]:
    if not isinstance(item, dict):
        return None
    bounds = item.get("bounds_wgs84")
    if not isinstance(bounds, dict):
        bounds = item.get("bounds")
    bounds = bounds if isinstance(bounds, dict) else None
    selector = _text(item.get("selector") or item.get("id")) or None
    title = _text(item.get("title") or item.get("label")) or selector or "(候选分幅)"
    nature = _text(item.get("nature")).lower()
    if nature not in NATURES:
        nature = "terrain"
    rect = _bounds_rect(bounds, frame) if bounds else None
    if bounds is not None and rect is None:
        note("候选分幅「{}」包围盒无法换算到本地米（投影不可用）".format(title))
    state = "unknown"
    if bounds is not None and rect is not None and domain.get("bbox_wgs84"):
        try:
            state = mep.coverage_state(domain["bbox_wgs84"], [bounds])["state"]
        except Exception:  # noqa: BLE001
            state = "unknown"
    return {
        "nature": nature, "kind": "library", "title": title,
        "selector": selector, "path": None,
        "x0_m": rect[0] if rect else None, "y0_m": rect[1] if rect else None,
        "x1_m": rect[2] if rect else None, "y1_m": rect[3] if rect else None,
        "state": state, "note": "候选分幅（未加入挂载计划）",
    }


def _build_coverage(domain: dict, bbox_wgs84: Optional[dict],
                    raw_layers: dict, note) -> dict:
    coverage = {}
    for nature in NATURES:
        label = NATURE_LABELS[nature]
        boxes = []
        missing = 0
        for layer in raw_layers.get(nature) or []:
            if not isinstance(layer, dict):
                missing += 1
                continue
            bounds = layer.get("bounds_wgs84")
            if isinstance(bounds, dict):
                boxes.append(bounds)
            else:
                boxes.append(None)
                missing += 1
        if bbox_wgs84 is None:
            state = "unknown"
            text = mep.coverage_text(label, bbox_wgs84, boxes)
        elif missing:
            state = "unknown"
            text = "{}覆盖：未知（有 {} 个分幅缺少包围盒，覆盖结论不完整）".format(
                label, missing)
        else:
            state = mep.coverage_state(bbox_wgs84, boxes)["state"]
            text = mep.coverage_text(label, bbox_wgs84, boxes)
        coverage[nature] = {"state": state, "text": text}
    return coverage


def _domain_square(summary: dict, domain: dict, frame: _LocalFrame, note) -> Optional[list]:
    center_x, center_y = _num(domain.get("center_x")), _num(domain.get("center_y"))
    if center_x is None or center_y is None:
        return None
    nw_x, nw_y = _num(summary.get("domain_nw_x")), _num(summary.get("domain_nw_y"))
    se_x, se_y = _num(summary.get("domain_se_x")), _num(summary.get("domain_se_y"))
    if None in (nw_x, nw_y, se_x, se_y):
        half = _num(domain.get("outer_radius"))
        if half is None:
            half = _num(summary.get("domain_radius_r"))
        if half is None:
            note("缺少计算域外圆半径或角点，正方形绘图框无法绘制")
            return None
        nw_x, nw_y = center_x - half, center_y + half
        se_x, se_y = center_x + half, center_y - half
    corners = [(nw_x, nw_y), (se_x, nw_y), (se_x, se_y), (nw_x, se_y)]
    locals_ = [frame.from_projected(x, y) for x, y in corners]
    if any(item is None for item in locals_):
        note("计算域正方形角点无法换算到本地米")
        return None
    return [list(item) for item in locals_]


def _visible_bounds(model_like: dict) -> Optional[tuple]:
    """模型里所有已定位几何的本地米外包（供 frame 与 fit 共用）。"""
    xs: list = []
    ys: list = []

    def add(x, y):
        if x is None or y is None:
            return
        xs.append(float(x))
        ys.append(float(y))

    domain = model_like.get("domain") or {}
    for corner in domain.get("square") or []:
        if isinstance(corner, (list, tuple)) and len(corner) >= 2:
            add(corner[0], corner[1])
    for key in ("inner_circle", "outer_circle"):
        radius = _num((domain.get(key) or {}).get("r_m"))
        if radius:
            add(-radius, -radius)
            add(radius, radius)
    for group in ("layers", "candidates"):
        for layer in model_like.get(group) or []:
            x0, y0 = _num(layer.get("x0_m")), _num(layer.get("y0_m"))
            x1, y1 = _num(layer.get("x1_m")), _num(layer.get("y1_m"))
            if None in (x0, y0, x1, y1):
                continue
            add(x0, y0)
            add(x1, y1)
    for point in model_like.get("points") or []:
        add(point.get("x_m"), point.get("y_m"))

    if not xs or not ys:
        return None
    # 域中心（本地原点）也算几何，保证单点/单框时视图居中
    add(0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))


def _build_frame(domain: dict, layers: list, candidates: list, points: list,
                 frame: _LocalFrame) -> dict:
    bounds = _visible_bounds({"domain": domain, "layers": layers,
                              "candidates": candidates, "points": points})
    if bounds is None:
        width = height = 1.0
    else:
        width = max((bounds[2] - bounds[0]) * 1.10, 1.0)
        height = max((bounds[3] - bounds[1]) * 1.10, 1.0)
    center = domain.get("center_wgs84") or frame.origin_wgs84() or {}
    return {
        "width_m": float(width),
        "height_m": float(height),
        "center": {"lon": _num(center.get("lon")), "lat": _num(center.get("lat"))},
    }


def _point_segment_distance(px: float, py: float, ax: float, ay: float,
                            bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    if dx == 0.0 and dy == 0.0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _admin_boundary_target(admin: dict):
    """选择最具体的行政边界：市界 > 省界；直辖市/港澳用省级边界。"""
    try:
        import china_admin
        province = _text(admin.get("province_adcode"))
        city = _text(admin.get("city_adcode"))
        if province in china_admin.MUNICIPALITY_ADCODES:
            return province, "province", "区界"
        if city:
            return city, "city", "市界"
        if province:
            return province, "province", "省界"
    except Exception:  # noqa: BLE001
        return None
    return None


def _build_admin_boundary(admin: dict, lon: float, lat: float,
                          frame: _LocalFrame) -> Optional[dict]:
    """把最具体边界转成本地米环，并计算项目点到边界线的最小距离。"""
    try:
        import china_admin
        if not frame.projection_available:
            return None
        target = _admin_boundary_target(admin)
        if target is None:
            return None
        adcode, kind, label = target
        rings = china_admin.boundary_rings(adcode)
        if not rings and kind == "city":
            province = _text(admin.get("province_adcode"))
            if province:
                adcode, kind, label = province, "province", "省界"
                rings = china_admin.boundary_rings(adcode)
        if not rings:
            return None

        local_rings = []
        for ring in rings:
            points = []
            for pair in ring or []:
                if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                    continue
                local = frame.from_lonlat(pair[0], pair[1])
                if local is not None:
                    points.append((float(local[0]), float(local[1])))
            if len(points) >= 2:
                local_rings.append(points)
        if not local_rings:
            return None

        distance = None
        origin = frame.from_lonlat(lon, lat)
        if origin is not None:
            px, py = float(origin[0]), float(origin[1])
            distances = []
            for ring in local_rings:
                count = len(ring)
                for index in range(count):
                    ax, ay = ring[index]
                    bx, by = ring[(index + 1) % count]
                    distances.append(_point_segment_distance(
                        px, py, ax, ay, bx, by))
            if distances:
                distance = min(distances)

        return {
            "kind": kind,
            "label": label,
            "adcode": adcode,
            "distance_m": distance,
            "rings": local_rings,
        }
    except Exception:  # noqa: BLE001 —— 边界计算失败不影响主视图
        return None


def format_admin_location(admin: Any) -> str:
    """行政区位置文案：display（距市界/省界/区界 12.3 km）。"""
    if not isinstance(admin, dict):
        return ""
    display = _text(admin.get("display"))
    if not display:
        return ""
    boundary = admin.get("boundary")
    if isinstance(boundary, dict):
        distance = _num(boundary.get("distance_m"))
        label = _text(boundary.get("label"))
        if distance is not None and label:
            km = distance / 1000.0
            if km >= 100.0:
                value = "{} km".format(int(round(km)))
            else:
                value = "{:.1f} km".format(km)
            return "{}（距{} {}）".format(display, label, value)
    return display


# ── Tk 对话框 ──────────────────────────────────────────────────────────────
_CHECKBOXES = (
    ("domain", "计算域", True),
    ("terrain", "地形分幅", True),
    ("roughness", "粗糙度分幅", True),
    ("points", "机位点", True),
    ("masts", "测风塔", True),
    ("labels", "标签", True),
    ("candidates", "候选分幅", False),
)


def _star_points(cx: float, cy: float, radius: float) -> list:
    pts = []
    for index in range(10):
        angle = -math.pi / 2.0 + math.pi * index / 5.0
        r = radius if index % 2 == 0 else radius * 0.45
        pts.extend([cx + r * math.cos(angle), cy + r * math.sin(angle)])
    return pts


class EnvironmentMapDialog:
    """地形/粗糙度分幅覆盖可视化对话框（Tk，只读）。"""

    def __init__(self, parent, model, theme=None,
                 title: str = "地形/粗糙度覆盖可视化") -> None:
        if tk is None:
            raise RuntimeError("tkinter 不可用，无法创建覆盖可视化窗口")
        self.parent = parent
        self.theme = dict(theme or {})
        self.title = title
        self.model = _coerce_model(model)
        self.window = tk.Toplevel(parent)
        try:
            self.window.title(title)
            self.window.geometry("1000x640")
            self.window.minsize(720, 460)
            self.window.configure(bg=self._panel_bg())
        except Exception:  # noqa: BLE001
            pass
        self._scale = 1.0
        self._ox = 0.0
        self._oy = 0.0
        self._user_view = False
        self._drag: Optional[tuple] = None
        self._fit_pending = False
        self.canvas = None
        self._unknown_text = None
        self._cursor_var = None
        self._vars: dict = {}
        self._build_ui()
        self._bind_events()
        self.window.after_idle(self._maybe_fit)

    # ── 构造 ────────────────────────────────────────────────────────────
    def _panel_bg(self) -> str:
        return _text(self.theme.get("terminal_bg")) or COLOR_PANEL

    def _panel_fg(self) -> str:
        return _text(self.theme.get("terminal_fg")) or COLOR_TEXT

    def _border(self) -> str:
        return _text(self.theme.get("border_dark")) or COLOR_BORDER

    def _build_ui(self) -> None:
        bg, fg = self._panel_bg(), self._panel_fg()
        font = (FONT_FAMILY, 9)
        bar = tk.Frame(self.window, bg=bg)
        bar.pack(side=tk.TOP, fill=tk.X)
        for key, text, default in _CHECKBOXES:
            var = tk.BooleanVar(master=self.window, value=default)
            self._vars[key] = var
            tk.Checkbutton(
                bar, text=text, variable=var, command=self._redraw,
                bg=bg, fg=fg, activebackground=bg, activeforeground=fg,
                selectcolor="#1e293b", font=font, bd=0,
                highlightthickness=0).pack(side=tk.LEFT, padx=(8, 0), pady=4)
        tk.Button(bar, text="全图", command=self._reset_view_pushed,
                  bg="#1e293b", fg=fg, activebackground=COLOR_BORDER,
                  activeforeground=fg, relief=tk.FLAT, font=font,
                  bd=0).pack(side=tk.RIGHT, padx=(6, 10), pady=4)
        tk.Button(bar, text="关闭", command=self.destroy,
                  bg="#1e293b", fg=fg, activebackground=COLOR_BORDER,
                  activeforeground=fg, relief=tk.FLAT, font=font,
                  bd=0).pack(side=tk.RIGHT, padx=(0, 2), pady=4)
        self._cursor_var = tk.StringVar(master=self.window, value="鼠标位置：—")
        tk.Label(
            bar, textvariable=self._cursor_var, bg=bg, fg=COLOR_MUTED,
            font=(FONT_FAMILY, 8), anchor="e",
        ).pack(side=tk.RIGHT, padx=(8, 8), pady=4)
        self._location_var = tk.StringVar(master=self.window, value="")
        self._location_label = tk.Label(
            bar, textvariable=self._location_var, bg=bg, fg=COLOR_TEXT,
            font=(FONT_FAMILY, 8), anchor="e",
        )
        self._location_label.pack(side=tk.RIGHT, padx=(8, 0), pady=4)
        self._sync_location()

        self.canvas = tk.Canvas(self.window, bg=COLOR_BG, highlightthickness=0,
                                bd=0)
        self.canvas.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        bottom = tk.Frame(self.window, bg=bg)
        bottom.pack(side=tk.BOTTOM, fill=tk.X)
        tk.Label(bottom, text="未知项", bg=bg, fg=COLOR_MUTED,
                 font=(FONT_FAMILY, 8)).pack(side=tk.LEFT, padx=(8, 4), anchor="n")
        wrap = tk.Frame(bottom, bg=bg)
        wrap.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8), pady=4)
        self._unknown_text = tk.Text(wrap, height=4, wrap="word", bd=0,
                                     bg="#111827", fg=COLOR_WARN,
                                     insertbackground=COLOR_WARN,
                                     font=(FONT_FAMILY, 8), padx=6, pady=4)
        scroll = tk.Scrollbar(wrap, command=self._unknown_text.yview)
        self._unknown_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._unknown_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._sync_unknowns()

    def _bind_events(self) -> None:
        c = self.canvas
        c.bind("<MouseWheel>", self._on_wheel)
        c.bind("<ButtonPress-1>", self._on_press)
        c.bind("<B1-Motion>", self._on_drag)
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<ButtonPress-2>", self._on_press)
        c.bind("<B2-Motion>", self._on_drag)
        c.bind("<ButtonRelease-2>", self._on_release)
        c.bind("<Double-Button-1>", self._on_double_click)
        c.bind("<Configure>", self._on_configure)
        c.bind("<Motion>", self._on_motion)
        c.bind("<Leave>", self._on_leave)
        self.window.bind("<Escape>", lambda _e: self.destroy())

    # ── 公开 API ────────────────────────────────────────────────────────
    def show(self):
        if self.window is None:
            return self
        try:
            self.window.deiconify()
            self.window.lift()
            self.window.focus_set()
        except Exception:  # noqa: BLE001
            pass
        self._maybe_fit()
        return self

    def update_model(self, model) -> None:
        self.model = _coerce_model(model)
        self._user_view = False
        self._clear_cursor_readout()
        self._sync_unknowns()
        self._sync_location()
        self._maybe_fit(force=True)

    def destroy(self) -> None:
        if self.window is None:
            return
        try:
            self.window.unbind("<Escape>")
        except Exception:  # noqa: BLE001
            pass
        if self.canvas is not None:
            for sequence in ("<MouseWheel>", "<Configure>", "<ButtonPress-1>",
                             "<B1-Motion>", "<ButtonRelease-1>",
                             "<ButtonPress-2>", "<B2-Motion>",
                             "<ButtonRelease-2>", "<Double-Button-1>",
                             "<Motion>", "<Leave>"):
                try:
                    self.canvas.unbind(sequence)
                except Exception:  # noqa: BLE001
                    pass
        try:
            self.window.destroy()
        except Exception:  # noqa: BLE001
            pass
        self.window = None

    # ── 视图变换 ────────────────────────────────────────────────────────
    def _to_screen(self, x_m: float, y_m: float) -> tuple:
        return (x_m * self._scale + self._ox, -y_m * self._scale + self._oy)

    def _to_model(self, screen_x: float, screen_y: float) -> tuple:
        if self._scale == 0:
            return (0.0, 0.0)
        return ((screen_x - self._ox) / self._scale,
                -(screen_y - self._oy) / self._scale)

    def _canvas_size(self) -> tuple:
        if self.canvas is None:
            return (1000, 640)
        try:
            width = int(self.canvas.winfo_width())
            height = int(self.canvas.winfo_height())
        except Exception:  # noqa: BLE001
            return (1000, 640)
        if width <= 2 or height <= 2:
            return (1000, 640)
        return (width, height)

    def _maybe_fit(self, force: bool = False) -> None:
        if self._user_view and not force:
            return
        self._fit()

    def _fit(self) -> None:
        if self.window is None:
            return
        width, height = self._canvas_size()
        bounds = _visible_bounds(self.model)
        if bounds is None:
            self._scale = 1.0
            self._ox = width / 2.0
            self._oy = height / 2.0
            self._redraw()
            return
        span_x = max(bounds[2] - bounds[0], 1.0)
        span_y = max(bounds[3] - bounds[1], 1.0)
        pad = 56.0
        scale = min((width - 2 * pad) / span_x, (height - 2 * pad) / span_y)
        if not math.isfinite(scale) or scale <= 0:
            scale = 1.0
        center_x = (bounds[0] + bounds[2]) / 2.0
        center_y = (bounds[1] + bounds[3]) / 2.0
        self._scale = scale
        self._ox = width / 2.0 - center_x * scale
        self._oy = height / 2.0 + center_y * scale
        self._redraw()

    def _reset_view_pushed(self) -> None:
        self._user_view = False
        self._fit()

    # ── 交互 ────────────────────────────────────────────────────────────
    def _on_wheel(self, event) -> None:
        factor = 1.25 if getattr(event, "delta", 0) > 0 else 0.8
        model_x, model_y = self._to_model(event.x, event.y)
        self._scale = max(self._scale * factor, 1e-9)
        self._ox = event.x - model_x * self._scale
        self._oy = event.y + model_y * self._scale
        self._user_view = True
        self._redraw()

    def _on_press(self, event) -> None:
        self._drag = (event.x, event.y)

    def _on_drag(self, event) -> None:
        if self._drag is None:
            return
        dx = event.x - self._drag[0]
        dy = event.y - self._drag[1]
        self._drag = (event.x, event.y)
        self._ox += dx
        self._oy += dy
        self._user_view = True
        self._redraw()

    def _on_release(self, _event) -> None:
        self._drag = None

    def _on_double_click(self, _event) -> None:
        self._reset_view_pushed()

    def _clear_cursor_readout(self) -> None:
        if self._cursor_var is not None:
            self._cursor_var.set("鼠标位置：—")

    def _update_cursor_readout(self, screen_x: float, screen_y: float) -> None:
        if self._cursor_var is None:
            return
        mx, my = self._to_model(screen_x, screen_y)
        lonlat = model_to_lonlat(self.model, mx, my)
        text = format_lonlat(lonlat)
        self._cursor_var.set(text if lonlat is None else "鼠标位置：{}".format(text))

    def _on_motion(self, event) -> None:
        self._update_cursor_readout(event.x, event.y)

    def _on_leave(self, _event=None) -> None:
        self._clear_cursor_readout()

    def _on_configure(self, _event) -> None:
        if self._user_view or self.window is None:
            return
        if self._fit_pending:
            return
        self._fit_pending = True
        try:
            self.window.after_idle(self._after_configure_fit)
        except Exception:  # noqa: BLE001
            self._fit_pending = False

    def _after_configure_fit(self) -> None:
        self._fit_pending = False
        if not self._user_view:
            self._fit()

    # ── 未知项面板 ──────────────────────────────────────────────────────
    def _sync_unknowns(self) -> None:
        if self._unknown_text is None:
            return
        lines = [str(item) for item in (self.model.get("unknowns") or [])]
        self._unknown_text.configure(state="normal")
        self._unknown_text.delete("1.0", tk.END)
        if not lines:
            self._unknown_text.insert("1.0", "无（所有几何均已定位）")
        else:
            self._unknown_text.insert(
                "1.0", "共 {} 条：\n".format(len(lines))
                + "\n".join("· " + line for line in lines))
        self._unknown_text.configure(state="disabled")

    def _sync_location(self) -> None:
        if getattr(self, "_location_var", None) is None:
            return
        admin = self.model.get("admin") if isinstance(self.model, dict) else None
        display = format_admin_location(admin)
        self._location_var.set("位置：{}".format(display) if display else "")

    # ── 绘制 ────────────────────────────────────────────────────────────
    def _on(self, key: str) -> bool:
        var = self._vars.get(key)
        try:
            return bool(var.get()) if var is not None else True
        except Exception:  # noqa: BLE001
            return True

    def _redraw(self) -> None:
        if self.canvas is None or self.window is None:
            return
        try:
            self.window.update_idletasks()
        except Exception:  # noqa: BLE001
            pass
        width, height = self._canvas_size()
        self.canvas.delete("all")
        self._draw_legend(width, height)
        self._draw_coverage_panel(width, height)

        if not _model_has_geometry(self.model):
            self.canvas.create_text(
                width / 2.0, height / 2.0,
                text="没有可绘制的几何；见下方未知项",
                fill=COLOR_MUTED, font=(FONT_FAMILY, 10))
            return

        if self._on("candidates"):
            self._draw_layers(self.model.get("candidates") or [],
                              COLOR_CANDIDATE, None, dash=(4, 3))
        if self._on("terrain"):
            self._draw_layers([item for item in self.model.get("layers") or []
                               if item.get("nature") == "terrain"],
                              COLOR_TERRAIN, "gray25")
        if self._on("roughness"):
            self._draw_layers([item for item in self.model.get("layers") or []
                               if item.get("nature") == "roughness"],
                              COLOR_ROUGHNESS, "gray50")
        if self._on("domain"):
            self._draw_domain()
        if self._on("points") or self._on("masts"):
            self._draw_points()

    def _draw_domain(self) -> None:
        domain = self.model.get("domain") or {}
        square = domain.get("square") or []
        if len(square) >= 3:
            flat = []
            for point in square:
                if isinstance(point, (list, tuple)) and len(point) >= 2:
                    flat.extend(self._to_screen(float(point[0]), float(point[1])))
            if len(flat) >= 6:
                self.canvas.create_polygon(
                    *flat, outline=COLOR_DOMAIN_SQUARE, fill="", width=2)

        origin = self._to_screen(0.0, 0.0)
        inner = _num((domain.get("inner_circle") or {}).get("r_m"))
        outer = _num((domain.get("outer_circle") or {}).get("r_m"))
        if outer:
            radius = outer * self._scale
            self.canvas.create_oval(
                origin[0] - radius, origin[1] - radius,
                origin[0] + radius, origin[1] + radius,
                outline=COLOR_DOMAIN_OUTER, width=2, dash=(6, 4))
        if inner:
            radius = inner * self._scale
            self.canvas.create_oval(
                origin[0] - radius, origin[1] - radius,
                origin[0] + radius, origin[1] + radius,
                outline=COLOR_DOMAIN_INNER, width=2)
        self.canvas.create_line(origin[0] - 8, origin[1], origin[0] + 8, origin[1],
                                fill=COLOR_MUTED, width=1)
        self.canvas.create_line(origin[0], origin[1] - 8, origin[0], origin[1] + 8,
                                fill=COLOR_MUTED, width=1)

    def _draw_layers(self, layers: list, color: str,
                     stipple: Optional[str], dash=None) -> None:
        for layer in layers or []:
            x0, y0 = _num(layer.get("x0_m")), _num(layer.get("y0_m"))
            x1, y1 = _num(layer.get("x1_m")), _num(layer.get("y1_m"))
            if None in (x0, y0, x1, y1):
                continue
            flat = []
            for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
                flat.extend(self._to_screen(x, y))
            self.canvas.create_polygon(
                *flat, outline=color,
                fill=color if stipple else "",
                stipple=stipple, width=2, dash=dash)

    def _draw_points(self) -> None:
        show_labels = self._on("labels")
        for point in self.model.get("points") or []:
            x_m, y_m = _num(point.get("x_m")), _num(point.get("y_m"))
            if x_m is None or y_m is None:
                continue
            category = _text(point.get("category")).upper()
            if category == "CFT":
                if not self._on("masts"):
                    continue
            elif not self._on("points"):
                continue
            sx, sy = self._to_screen(x_m, y_m)
            if category == "CFT":
                self.canvas.create_polygon(
                    *_star_points(sx, sy, 9.0), fill=COLOR_MAST,
                    outline="#7f1d1d", width=1)
            else:
                self.canvas.create_oval(sx - 7, sy - 7, sx + 7, sy + 7,
                                        outline=COLOR_POINT, width=2)
                self.canvas.create_oval(sx - 2, sy - 2, sx + 2, sy + 2,
                                        fill=COLOR_POINT, outline=COLOR_POINT)
            name = _text(point.get("name"))
            if show_labels and name:
                self.canvas.create_text(sx + 11, sy, text=name,
                                        fill="#cbd5e1", anchor="w",
                                        font=(FONT_FAMILY, 8))

    def _draw_legend(self, width: int, height: int) -> None:
        rows = [
            ("计算域", COLOR_DOMAIN_SQUARE, "square"),
            ("地形分幅", COLOR_TERRAIN, "fill"),
            ("粗糙度分幅", COLOR_ROUGHNESS, "fill"),
            ("机位点", COLOR_POINT, "ring"),
            ("测风塔", COLOR_MAST, "star"),
            ("候选分幅", COLOR_CANDIDATE, "dash"),
        ]
        top, left = 12, 12
        row_h = 20
        box_w = 148
        box_h = row_h * len(rows) + 10
        if height < box_h + 20:
            return
        self.canvas.create_rectangle(left, top, left + box_w, top + box_h,
                                     fill=COLOR_PANEL, outline=COLOR_BORDER)
        for index, (label, color, style) in enumerate(rows):
            cy = top + 10 + row_h * index + row_h / 2.0
            cx = left + 20
            if style == "square":
                self.canvas.create_rectangle(cx - 7, cy - 7, cx + 7, cy + 7,
                                             outline=color, width=2)
            elif style == "fill":
                self.canvas.create_rectangle(cx - 7, cy - 7, cx + 7, cy + 7,
                                             fill=color, outline=color)
            elif style == "ring":
                self.canvas.create_oval(cx - 7, cy - 7, cx + 7, cy + 7,
                                        outline=color, width=2)
            elif style == "star":
                self.canvas.create_polygon(*_star_points(cx, cy, 8.0),
                                           fill=color, outline=color)
            else:
                self.canvas.create_rectangle(cx - 7, cy - 7, cx + 7, cy + 7,
                                             outline=color, dash=(4, 3))
            self.canvas.create_text(cx + 16, cy, text=label, anchor="w",
                                    fill=COLOR_TEXT, font=(FONT_FAMILY, 8))

    def _draw_coverage_panel(self, width: int, height: int) -> None:
        coverage = self.model.get("coverage") or {}
        font = (FONT_FAMILY, 9)
        try:
            measurer = tkfont.Font(family=FONT_FAMILY, size=9)
        except Exception:  # noqa: BLE001
            measurer = None
        entries = []
        for nature in NATURES:
            item = coverage.get(nature) or {}
            text = _text(item.get("text")) or "{}覆盖：未知".format(
                NATURE_LABELS[nature])
            entries.append((text, item.get("state")))
        if measurer is not None:
            panel_w = max(measurer.measure(text) for text, _ in entries) + 28
        else:
            panel_w = 420
        panel_w = min(max(panel_w, 220), max(width - 200, 220))
        panel_h = 22 * len(entries) + 16
        left = max(width - 12 - panel_w, 172)
        top = 12
        if width < 400 or height < panel_h + 40:
            return
        self.canvas.create_rectangle(left, top, left + panel_w, top + panel_h,
                                     fill=COLOR_PANEL, outline=COLOR_BORDER)
        for index, (text, state) in enumerate(entries):
            color = COLOR_WARN if state == "unknown" else COLOR_WHITE
            self.canvas.create_text(left + 12, top + 10 + 22 * index, text=text,
                                    anchor="nw", fill=color, font=font)


def _model_has_geometry(model: dict) -> bool:
    domain = model.get("domain") or {}
    if domain.get("square"):
        return True
    for key in ("inner_circle", "outer_circle"):
        if _num((domain.get(key) or {}).get("r_m")):
            return True
    if model.get("points"):
        return True
    for group in ("layers", "candidates"):
        for layer in model.get(group) or []:
            if _num(layer.get("x0_m")) is not None:
                return True
    return False


def _coerce_model(model: Any) -> dict:
    """把外部模型补齐成对话框可直接消费的结构（缺键不抛异常）。"""
    if not isinstance(model, dict):
        model = {}
    out = dict(model)
    out.setdefault("epsg", 0)
    frame = out.get("frame")
    out["frame"] = frame if isinstance(frame, dict) else {}
    domain = out.get("domain")
    out["domain"] = domain if isinstance(domain, dict) else {}
    coverage = out.get("coverage")
    out["coverage"] = coverage if isinstance(coverage, dict) else {}
    for key in ("points", "layers", "candidates", "unknowns"):
        value = out.get(key)
        out[key] = list(value) if isinstance(value, (list, tuple)) else []
    return out


def open_environment_view(parent, summary, plan_state, points=None,
                          epsg: int = 0, theme=None,
                          candidates=None, focus=None,
                          selected_element=None):
    """一行式入口：构建模型 → 优先 PySide6 创建窗口（不可用时回退 Tk）→ show()。"""
    model = build_environment_view(summary, plan_state, points=points,
                                   epsg=epsg, candidates=candidates)
    focus_target = focus if focus is not None else selected_element
    qt_reason = ""
    try:
        import wt_environment_view_qt as _qt_view
        if _qt_view.is_qt_available():
            return _qt_view.open_environment_view_qt(
                parent, model, theme=theme, focus=focus_target)
        qt_reason = _qt_view.qt_import_error() or "PySide6 未安装"
    except Exception as exc:  # noqa: BLE001 —— Qt 不可用/初始化失败时平滑回退 Tk
        qt_reason = str(exc) or exc.__class__.__name__

    if qt_reason:
        unknowns = list(model.get("unknowns") or [])
        note = "PySide6 不可用（{}），已回退到 Tk 视图".format(qt_reason)
        if note not in unknowns:
            unknowns.append(note)
        model["unknowns"] = unknowns

    dialog = EnvironmentMapDialog(parent, model, theme=theme)
    dialog.show()
    return dialog
