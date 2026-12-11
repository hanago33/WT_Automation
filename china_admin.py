# encoding: utf-8
"""中国行政区离线定位（省级 / 地级市）。

数据来自 DataV GeoAtlas 的规范化快照，存放在 data/china_admin/。
本模块只依赖标准库，不做网络请求；所有解析失败都返回空结果而不是抛异常。
"""
from __future__ import annotations

import json
import math
import os
from functools import lru_cache
from typing import Any, Optional

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "data", "china_admin")

# 直辖市与港澳：display 只显示省级名称，区县/地级市不拼进文案。
MUNICIPALITY_ADCODES = frozenset({
    "110000", "120000", "310000", "500000", "810000", "820000",
})
_PROVINCE_ONLY_DISPLAY = MUNICIPALITY_ADCODES

# 中国境内粗筛范围（含南海诸岛）；真正归属仍由多边形判断。
_CHINA_LON_MIN, _CHINA_LON_MAX = 73.0, 136.0
_CHINA_LAT_MIN, _CHINA_LAT_MAX = 3.0, 55.0

_GEOMETRY_CACHE: dict = {}


def _adcode_text(value: Any) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    return str(value if value is not None else "").strip()


def _path(name: str) -> str:
    return os.path.join(DATA_DIR, name)


@lru_cache(maxsize=64)
def _read_json_cached(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _read_json(path: str) -> Any:
    try:
        return _read_json_cached(path)
    except (OSError, ValueError, TypeError):
        return None


def available() -> bool:
    """数据目录是否具备最小可用文件。"""
    try:
        return (os.path.isfile(_path("country.json"))
                and os.path.isfile(_path("index.json")))
    except Exception:  # noqa: BLE001
        return False


def load_index() -> dict:
    data = _read_json(_path("index.json"))
    return data if isinstance(data, dict) else {}


def country_features() -> list:
    data = _read_json(_path("country.json"))
    if not isinstance(data, dict):
        return []
    features = data.get("features")
    return list(features) if isinstance(features, list) else []


def province_features(adcode: str) -> list:
    code = _adcode_text(adcode)
    if not code.isdigit():
        return []
    data = _read_json(_path(os.path.join("provinces", code + ".json")))
    if not isinstance(data, dict):
        return []
    features = data.get("features")
    return list(features) if isinstance(features, list) else []


def municipality_adcodes() -> set:
    """返回直辖市 / 港澳的省级 adcode 集合。"""
    return set(MUNICIPALITY_ADCODES)


def _rings_from_polygon(coordinates: Any) -> list:
    rings = []
    if not isinstance(coordinates, list):
        return rings
    for ring in coordinates:
        if not isinstance(ring, list):
            continue
        points = []
        for pair in ring:
            if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                continue
            try:
                x, y = float(pair[0]), float(pair[1])
            except (TypeError, ValueError):
                continue
            if math.isfinite(x) and math.isfinite(y):
                points.append((x, y))
        if len(points) >= 3:
            rings.append(tuple(points))
    return rings


def _geometry_polygons(feature: dict) -> list:
    """把 Polygon / MultiPolygon 统一成 [polygon_rings, ...]。"""
    geometry = feature.get("geometry") if isinstance(feature, dict) else None
    if not isinstance(geometry, dict):
        return []
    kind = str(geometry.get("type") or "")
    coordinates = geometry.get("coordinates")
    if kind == "Polygon":
        polygon = _rings_from_polygon(coordinates)
        return [polygon] if polygon else []
    if kind == "MultiPolygon":
        polygons = []
        if isinstance(coordinates, list):
            for item in coordinates:
                polygon = _rings_from_polygon(item)
                if polygon:
                    polygons.append(polygon)
        return polygons
    return []


def _feature_rings(feature: dict) -> list:
    rings = []
    for polygon in _geometry_polygons(feature):
        for ring in polygon:
            rings.append(list(ring))
    return rings


def boundary_rings(adcode: str) -> list:
    """返回省级 / 地级市 feature 的所有环（含洞环），坐标经纬度。"""
    code = _adcode_text(adcode)
    if not code.isdigit():
        return []
    try:
        for feature in country_features():
            properties = feature.get("properties") if isinstance(feature, dict) else None
            if isinstance(properties, dict) and _adcode_text(
                    properties.get("adcode")) == code:
                return _feature_rings(feature)

        province_code = code[:2] + "0000"
        codes = [province_code]
        index = load_index()
        for entry in index.get("provinces") or []:
            if not isinstance(entry, dict):
                continue
            candidate = _adcode_text(entry.get("adcode"))
            if candidate.isdigit() and candidate not in codes:
                codes.append(candidate)
        for province in codes:
            for feature in province_features(province):
                properties = feature.get("properties") if isinstance(
                    feature, dict) else None
                if isinstance(properties, dict) and _adcode_text(
                        properties.get("adcode")) == code:
                    return _feature_rings(feature)
    except Exception:  # noqa: BLE001 —— 边界读取失败按无数据处理
        return []
    return []


def _feature_geometry(feature: dict) -> tuple:
    """返回 (bbox, polygons)；同一 feature 对象只解析一次。"""
    key = id(feature)
    cached = _GEOMETRY_CACHE.get(key)
    if cached is not None:
        return cached[1]
    polygons = _geometry_polygons(feature)
    xs: list = []
    ys: list = []
    for polygon in polygons:
        for ring in polygon:
            for x, y in ring:
                xs.append(x)
                ys.append(y)
    result = ((min(xs), min(ys), max(xs), max(ys)) if xs and ys else None,
              polygons)
    # 同时保留 feature 引用，避免对象被回收后 id 复用导致几何串味。
    _GEOMETRY_CACHE[key] = (feature, result)
    return result


def _bbox_contains(bbox: tuple, lon: float, lat: float) -> bool:
    return (bbox[0] <= lon <= bbox[2]) and (bbox[1] <= lat <= bbox[3])


def _point_in_ring(lon: float, lat: float, ring: tuple) -> bool:
    inside = False
    count = len(ring)
    if count < 3:
        return False
    j = count - 1
    for i in range(count):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if ((yi > lat) != (yj > lat)) and (
                lon < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _point_in_polygon(lon: float, lat: float, polygon: list) -> bool:
    if not polygon:
        return False
    if not _point_in_ring(lon, lat, polygon[0]):
        return False
    for hole in polygon[1:]:
        if _point_in_ring(lon, lat, hole):
            return False
    return True


def _point_in_polygons(lon: float, lat: float, polygons: list) -> bool:
    return any(_point_in_polygon(lon, lat, polygon) for polygon in polygons)


def _find_feature(features: list, lon: float, lat: float,
                  require_numeric: bool = False) -> Optional[tuple]:
    for feature in features:
        if not isinstance(feature, dict):
            continue
        properties = feature.get("properties")
        if not isinstance(properties, dict):
            continue
        adcode = _adcode_text(properties.get("adcode"))
        if require_numeric and not adcode.isdigit():
            continue
        bbox, polygons = _feature_geometry(feature)
        if bbox is None or not _bbox_contains(bbox, lon, lat):
            continue
        if _point_in_polygons(lon, lat, polygons):
            return feature, properties, adcode
    return None


def locate(lon: float, lat: float) -> Optional[dict]:
    """经纬度 → 省 / 地级市；境外、缺数据或损坏时返回 None。"""
    try:
        lon_num, lat_num = float(lon), float(lat)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lon_num) and math.isfinite(lat_num)):
        return None
    if not (_CHINA_LON_MIN <= lon_num <= _CHINA_LON_MAX
            and _CHINA_LAT_MIN <= lat_num <= _CHINA_LAT_MAX):
        return None

    try:
        hit = _find_feature(country_features(), lon_num, lat_num,
                            require_numeric=True)
    except Exception:  # noqa: BLE001 —— 定位失败不应影响视图构建
        return None
    if hit is None:
        return None

    _feature, province_props, province_adcode = hit
    province_name = str(province_props.get("name") or "").strip()
    if not province_name:
        return None

    city_name = ""
    city_adcode = ""
    try:
        city_hit = _find_feature(province_features(province_adcode),
                                 lon_num, lat_num)
    except Exception:  # noqa: BLE001
        city_hit = None
    if city_hit is not None:
        _city_feature, city_props, city_code = city_hit
        city_name = str(city_props.get("name") or "").strip()
        city_adcode = city_code

    if city_name:
        if province_adcode in _PROVINCE_ONLY_DISPLAY or city_name == province_name:
            display = province_name
        else:
            display = "{} · {}".format(province_name, city_name)
    else:
        display = province_name

    return {
        "province": province_name,
        "province_adcode": province_adcode,
        "city": city_name or None,
        "city_adcode": city_adcode or None,
        "level": "city" if city_name else "province",
        "display": display,
    }


__all__ = [
    "DATA_DIR",
    "available",
    "load_index",
    "country_features",
    "province_features",
    "boundary_rings",
    "municipality_adcodes",
    "MUNICIPALITY_ADCODES",
    "locate",
]
