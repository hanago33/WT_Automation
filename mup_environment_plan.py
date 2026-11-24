# encoding: utf-8
"""地形/粗糙度「有序挂载计划」：本地优先、库内补充、覆盖判定。

纯逻辑模块（不依赖 Tk / SQL / 写盘），是以下三件事的唯一 owner：
  · 挂载层的规范化与排序（本地项目文件在前，资料库分幅在后）；
  · MUP 计算域（建站时的外圆 Router）→ WGS84 外包框，和本地 tif / 资料库
    `FootprintJSON` 的覆盖比较；
  · 缺口采样与「只推荐能新增覆盖的分幅」贪心推荐。

调用方约定（与 mup_project_excel_fill / mup_excel_build 的层 dict 一致）：
    local   : {"kind": "local",   "path": <绝对路径>, "title": str, "origin": "project"}
    library : {"kind": "library", "selector": <GeoData Id>, "title": str, "origin": "library"}
列表顺序 = 挂载顺序（第一层 stack=false，其余 stack=true）。
`ordered_layers()` 负责把顺序落成 file-order-index/stack，别的模块不要各算一套。
"""
from __future__ import annotations

import os
import re
from typing import Any, Iterable, Optional

DEFAULT_EPSG = 4531
# 覆盖判定的网格采样密度：32×32=1024 点，分幅推荐用它算「新增覆盖比例」。
COVERAGE_GRID = 32
# 推荐时忽略巨小的边际收益（避免把擦边的分幅塞满列表）。
MIN_GAIN = 0.005
MAX_RECOMMEND = 20


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _num(value: Any) -> Optional[float]:
    text = _text(value)
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def natural_key(text: Any) -> list:
    """自然排序键：分幅2 排在 分幅10 前。"""
    return [int(part) if part.isdigit() else str(part).lower()
            for part in re.split(r"(\d+)", str(text or ""))]


# ── 层规范化 ────────────────────────────────────────────────────────────────
def normalize_layer(layer: Any) -> Optional[dict]:
    """接受新层 dict（kind=local/library）或旧式 `{"id"/"title"}` 选择 → 稳定 dict。

    旧式条目没有 kind：按「资料库选择」处理（历史 terrainSelections 的口径）。
    """
    if isinstance(layer, str):
        selector = _text(layer)
        return ({"kind": "library", "selector": selector,
                 "title": selector, "origin": "library"} if selector else None)
    if not isinstance(layer, dict):
        return None
    kind = _text(layer.get("kind")).lower()
    if not kind:
        selector = _text(layer.get("selector") or layer.get("id")
                         or layer.get("geodata") or layer.get("title"))
        if selector:
            return {"kind": "library", "selector": selector,
                    "title": _text(layer.get("title")) or selector,
                    "origin": "library"}
        path = _text(layer.get("path") or layer.get("tif"))
        if path:
            return {"kind": "local", "path": path,
                    "title": _text(layer.get("title")) or os.path.basename(path),
                    "origin": "project"}
        return None
    if kind == "local":
        path = _text(layer.get("path") or layer.get("tif"))
        if not path:
            return None
        return {"kind": "local", "path": path,
                "title": _text(layer.get("title")) or os.path.basename(path),
                "origin": "project"}
    if kind in ("library", "geodata", "selector"):
        selector = _text(layer.get("selector") or layer.get("id")
                         or layer.get("geodata"))
        if not selector:
            return None
        out = {"kind": "library", "selector": selector,
               "title": _text(layer.get("title")) or selector,
               "origin": "library"}
        mount_stream = _text(layer.get("mountStream") or layer.get("mount_stream"))
        if mount_stream:
            out["mountStream"] = mount_stream
        return out
    return None


def layer_key(layer: dict) -> str:
    """去重键：本地按绝对路径（大小写不敏感），资料库按 selector。"""
    if layer.get("kind") == "local":
        return "local:" + os.path.normcase(os.path.abspath(layer.get("path") or ""))
    return "library:" + _text(layer.get("selector")).lower()


def dedupe_layers(layers: Iterable[Any]) -> list[dict]:
    """规范化 + 去重（保留第一次出现的位置）。"""
    out: list[dict] = []
    seen = set()
    for item in layers or []:
        layer = normalize_layer(item)
        if layer is None:
            continue
        key = layer_key(layer)
        if key in seen:
            continue
        seen.add(key)
        out.append(layer)
    return out


def ordered_layers(layers: Iterable[Any]) -> list[dict]:
    """输出给写者/工作簿的顺序视图：追加 file-order-index 与 stack。"""
    out = []
    for index, layer in enumerate(dedupe_layers(layers)):
        item = dict(layer)
        item["file-order-index"] = index
        item["stack"] = index > 0
        out.append(item)
    return out


def add_local_layers(layers: Iterable[Any], paths: Iterable[str]) -> list[dict]:
    """把本地文件插到计划最前（项目实测在库内补充之前），去重且保持给定顺序。"""
    items = dedupe_layers(layers)
    keys = {layer_key(layer) for layer in items}
    new: list[dict] = []
    for path in paths or []:
        layer = normalize_layer({"kind": "local", "path": path})
        if layer is None:
            continue
        key = layer_key(layer)
        if key in keys:
            continue
        keys.add(key)
        new.append(layer)
    return new + items


def move_layer(layers: list, index: int, delta: int) -> list:
    """上移/下移一层（越界不动）；返回新列表。"""
    items = list(layers or [])
    target = index + int(delta)
    if 0 <= index < len(items) and 0 <= target < len(items):
        items[index], items[target] = items[target], items[index]
    return items


def remove_layer(layers: list, index: int) -> list:
    items = list(layers or [])
    if 0 <= index < len(items):
        del items[index]
    return items


# ── 计算域与边界 ────────────────────────────────────────────────────────────
def domain_bbox(summary: dict, epsg: int = 0) -> dict:
    """MUP 计算域 → {center_x, center_y, outer_radius, bbox_wgs84|None, note}。

    计算域外圆口径与建站一致：summary["domain_outer_radius"]（Router=1.2√2·R+2000 m）。
    外接正方形优先用 summary 的 NW/SE 角点（真实绘图框），缺角点时退回 中心±Router。
    投影不支持 / 坐标缺失 → bbox_wgs84=None（覆盖结论必须是 unknown，不能静默
    当成「已覆盖」或「场区外」）。
    """
    center_x = _num(summary.get("domain_center_x"))
    center_y = _num(summary.get("domain_center_y"))
    radius = _num(summary.get("domain_outer_radius"))
    nw_x, nw_y = _num(summary.get("domain_nw_x")), _num(summary.get("domain_nw_y"))
    se_x, se_y = _num(summary.get("domain_se_x")), _num(summary.get("domain_se_y"))
    out = {
        "center_x": center_x, "center_y": center_y,
        "outer_radius": radius, "bbox_wgs84": None, "note": "",
    }
    if None in (center_x, center_y) or radius is None:
        out["note"] = "缺少计算域中心/外圆半径（建站计算参数），无法判断覆盖"
        return out
    if nw_x is not None and nw_y is not None and se_x is not None and se_y is not None:
        xs, ys = (nw_x, se_x), (nw_y, se_y)
    else:
        xs, ys = (center_x - radius, center_x + radius), \
                 (center_y - radius, center_y + radius)
    bounds = projected_bbox_to_wgs84(min(xs), min(ys), max(xs), max(ys), epsg)
    if bounds is None:
        out["note"] = ("EPSG:{} 不在内置投影参数表，无法把计算域转到 WGS84；"
                       "覆盖结论按未知处理").format(int(epsg or 0))
        return out
    out["bbox_wgs84"] = bounds
    return out


def projected_bbox_to_wgs84(min_x: float, min_y: float, max_x: float, max_y: float,
                            epsg: int) -> Optional[dict]:
    """投影坐标矩形四角 → WGS84 外包框；投影不支持返回 None。"""
    try:
        import mup_terrain_import as mti
    except Exception:  # noqa: BLE001 —— 纯逻辑模块被单独引用时保持可用
        return None
    epsg = int(epsg or 0)
    if epsg in (4326, 4490):
        # 地理坐标：传入的已是经纬度（极少见，域坐标通常仍是米）。
        lons = [min_x, max_x]
        lats = [min_y, max_y]
        if all(-180 <= v <= 180 for v in lons) and all(-90 <= v <= 90 for v in lats):
            return {"west": min(lons), "south": min(lats),
                    "east": max(lons), "north": max(lats)}
        return None
    params = mti.resolve_epsg_params(epsg)
    if params is None:
        return None
    lons, lats = [], []
    for x in (min_x, max_x):
        for y in (min_y, max_y):
            lat, lon = mti.tm_inverse(float(x), float(y), params)
            lons.append(lon)
            lats.append(lat)
    return {"west": min(lons), "south": min(lats),
            "east": max(lons), "north": max(lats)}


def local_raster_bounds(path: str, epsg_default: int = 0) -> Optional[dict]:
    """本地 GeoTIFF → WGS84 外包框（复用写者的 tif 解析/footprint，不另写投影）。

    EPSG 以 tif 自身 GeoKeys 为准；epsg_default（项目/预览口径）只在文件没有
    可用 EPSG 或是 user-defined(32767) 时兜底。项目默认投影不能改写一份投影
    不同的本地分幅，否则覆盖结论会按错投影算出来（写者也会拒绝这种 target-epsg）。
    """
    text = _text(path)
    if not text or not os.path.isfile(text):
        return None
    try:
        import mup_terrain_import as mti
    except Exception:  # noqa: BLE001
        return None
    try:
        parsed = mti.parse_geotiff(text)
    except Exception:  # noqa: BLE001
        return None
    meta = (getattr(parsed, "data", None) or {}).get("meta_obj")
    if meta is None:
        return None
    file_epsg = int(getattr(meta, "epsg", 0) or 0)
    # 32767 = user-defined：GeoKeys 不完整时只能靠 epsg_default 的参数表兜底
    chosen_epsg = file_epsg if file_epsg and file_epsg != 32767 \
        else int(epsg_default or 0) or None
    result = mti.footprint_corners(meta, chosen_epsg)
    corners = (getattr(result, "data", None) or {}).get("corners")
    if not getattr(result, "ok", False) or not corners:
        return None
    lons = [float(point[0]) for point in corners]
    lats = [float(point[1]) for point in corners]
    return {"west": min(lons), "south": min(lats),
            "east": max(lons), "north": max(lats)}


def bounds_area(bounds: Optional[dict]) -> float:
    if not bounds:
        return 0.0
    return max(0.0, float(bounds["east"]) - float(bounds["west"])) * \
        max(0.0, float(bounds["north"]) - float(bounds["south"]))


def point_in_bounds(lon: float, lat: float, bounds: dict) -> bool:
    return (float(bounds["west"]) <= lon <= float(bounds["east"])
            and float(bounds["south"]) <= lat <= float(bounds["north"]))


def coverage_ratio(target: Optional[dict], covers: Iterable[Optional[dict]],
                   grid: int = COVERAGE_GRID) -> Optional[float]:
    """计算域目标框被层框联合覆盖的比例（0..1）；target 缺失返回 None。

    用规则网格采样（含四角）：面积很小的分幅也能体现为「新增覆盖」。
    """
    if not target:
        return None
    west, east = float(target["west"]), float(target["east"])
    south, north = float(target["south"]), float(target["north"])
    if east <= west or north <= south:
        return None
    boxes = [box for box in covers if box]
    if not boxes:
        return 0.0
    count = max(2, int(grid))
    if count == 1:
        points = [(west, south)]
    else:
        points = [(
            west + (east - west) * ix / (count - 1),
            south + (north - south) * iy / (count - 1),
        ) for ix in range(count) for iy in range(count)]
    hit = 0
    for lon, lat in points:
        for box in boxes:
            if point_in_bounds(lon, lat, box):
                hit += 1
                break
    return hit / float(len(points))


def coverage_state(target: Optional[dict], boxes: Iterable[Optional[dict]],
                   grid: int = COVERAGE_GRID) -> dict:
    """返回 {"state": covers|partial|outside|unknown, "ratio": float|None}。"""
    ratio = coverage_ratio(target, boxes, grid=grid)
    if ratio is None:
        return {"state": "unknown", "ratio": None}
    if ratio >= 0.999:
        return {"state": "covers", "ratio": ratio}
    if ratio <= 0.0:
        return {"state": "outside", "ratio": ratio}
    return {"state": "partial", "ratio": ratio}


def coverage_text(nature_label: str, target: Optional[dict],
                  boxes: Iterable[Optional[dict]]) -> str:
    """一句人话结论（预览②顶部）。"""
    state = coverage_state(target, boxes)
    if state["state"] == "unknown":
        return "{}覆盖：未知（缺少计算域坐标或投影参数）".format(nature_label)
    ratio = state["ratio"] or 0.0
    if state["state"] == "covers":
        return "{}覆盖：已覆盖计算范围（无需补充分幅）".format(nature_label)
    if state["state"] == "outside":
        return "{}覆盖：项目层与计算范围不相交（建议改用库内分幅）".format(nature_label)
    return "{}覆盖：约 {:.0f}%，缺口需补充分幅".format(nature_label, ratio * 100)


def _target_points(target: dict, grid: int = COVERAGE_GRID) -> list[tuple]:
    west, east = float(target["west"]), float(target["east"])
    south, north = float(target["south"]), float(target["north"])
    count = max(2, int(grid))
    return [(
        west + (east - west) * ix / (count - 1),
        south + (north - south) * iy / (count - 1),
    ) for ix in range(count) for iy in range(count)]


def recommend_layers(candidates: Iterable[dict], target: Optional[dict],
                     existing_keys: Iterable[str] = (), limit: int = MAX_RECOMMEND,
                     grid: int = COVERAGE_GRID) -> list[dict]:
    """对库内候选做贪心覆盖推荐：只收「能新增覆盖」的条目。

    candidates: [{"selector","title","bounds_wgs84","kind"?}]
    返回按「新增覆盖比例降序 + 标题」排序、最多 limit 条的候选（原 dict 浅拷贝）。
    target 未知时不做自动推荐（unknown 不能当已覆盖/场外）。
    """
    if not target:
        return []
    seen = set(str(key) for key in (existing_keys or []))
    points = _target_points(target, grid)
    pool = []
    for item in (candidates or []):
        selector = _text(item.get("selector"))
        bounds = item.get("bounds_wgs84")
        if not selector or not bounds:
            continue
        if ("library:" + selector.lower()) in seen:
            continue
        hits = {index for index, (lon, lat) in enumerate(points)
                if point_in_bounds(lon, lat, bounds)}
        if hits:
            pool.append((dict(item), hits))
    chosen: list[dict] = []
    covered: set = set()
    while pool and len(chosen) < max(1, int(limit)):
        best_index = -1
        best_gain = 0
        best_title = ""
        for index, (item, hits) in enumerate(pool):
            gain = len(hits - covered)
            title = str(item.get("title") or "").lower()
            if (gain > best_gain
                    or (gain == best_gain and gain > 0 and title < best_title)):
                best_index, best_gain, best_title = index, gain, title
        if best_index < 0 or best_gain < max(1, int(MIN_GAIN * len(points))):
            break
        item, hits = pool.pop(best_index)
        chosen.append(item)
        covered |= hits
    return chosen


# ── 挂载计划构造 ────────────────────────────────────────────────────────────
def build_plan(local_layers: Iterable[Any], library_layers: Iterable[Any]) -> list[dict]:
    """最终计划 = 本地层（按给定顺序）在前 + 资料库层（按给定顺序）在后，去重。"""
    locals_ = dedupe_layers(local_layers)
    locals_keys = {layer_key(layer) for layer in locals_}
    libs = [layer for layer in dedupe_layers(library_layers)
            if layer_key(layer) not in locals_keys]
    return locals_ + libs


def plan_summary(layers: Iterable[Any]) -> str:
    """预览③用的一句话计划摘要。"""
    items = dedupe_layers(layers)
    if not items:
        return "未设置（按解析/写者默认）"
    parts = []
    for layer in items:
        tag = "项目实测" if layer["kind"] == "local" else "库内补充"
        parts.append("{}·{}".format(tag, layer.get("title") or layer_key(layer)))
    return "{} 层：{}".format(len(items), " → ".join(parts))
