# encoding: utf-8
"""抓取并规范化 DataV GeoAtlas 中国行政区边界数据。

用法：
    python tools/fetch_china_admin_data.py
    python tools/fetch_china_admin_data.py --out data/china_admin --force

输出与 data/china_admin/ 现有快照同构：
    country.json
    provinces/<adcode>.json
    index.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import urllib.error
import urllib.request

SOURCE = "https://geo.datav.aliyun.com/areas_v3/bound/"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(ROOT, "data", "china_admin")

PROPERTY_KEYS = ("name", "adcode", "level", "parent", "center", "centroid")


def _adcode_text(value) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    return str(value if value is not None else "").strip()


def _round_coordinates(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return round(float(value), 5)
    if isinstance(value, list):
        return [_round_coordinates(item) for item in value]
    if isinstance(value, tuple):
        return [_round_coordinates(item) for item in value]
    return value


def _normalize_feature(feature: dict) -> dict:
    properties = feature.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    clean_properties = {}
    for key in PROPERTY_KEYS:
        if key in properties:
            clean_properties[key] = properties[key]
    geometry = feature.get("geometry")
    if isinstance(geometry, dict):
        clean_geometry = {
            "type": geometry.get("type"),
            "coordinates": _round_coordinates(geometry.get("coordinates")),
        }
    else:
        clean_geometry = None
    return {
        "type": "Feature",
        "properties": clean_properties,
        "geometry": clean_geometry,
    }


def _normalize_collection(payload: dict) -> dict:
    features = payload.get("features") if isinstance(payload, dict) else None
    if not isinstance(features, list):
        raise ValueError("响应不是 FeatureCollection")
    return {
        "type": "FeatureCollection",
        "features": [_normalize_feature(item) for item in features
                     if isinstance(item, dict)],
    }


def _fetch_json(adcode: str) -> dict:
    url = SOURCE + adcode + "_full.json"
    request = urllib.request.Request(
        url, headers={"User-Agent": "WT-Automation/china-admin-fetch"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


def _write_json(path: str, payload: dict, force: bool, compact: bool) -> bool:
    if os.path.exists(path) and not force:
        print("跳过（已存在）：{}".format(os.path.relpath(path, ROOT)))
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if compact:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=1)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.write("\n")
    print("写入：{}".format(os.path.relpath(path, ROOT)))
    return True


def fetch_all(out_dir: str, force: bool) -> int:
    print("抓取全国省级边界：{}".format(SOURCE + "100000_full.json"))
    country = _normalize_collection(_fetch_json("100000"))
    _write_json(os.path.join(out_dir, "country.json"), country, force,
                compact=True)

    entries = []
    skipped = []
    for feature in country["features"]:
        properties = feature.get("properties") or {}
        adcode = _adcode_text(properties.get("adcode"))
        name = str(properties.get("name") or "")
        level = properties.get("level")
        center = properties.get("center")
        if not adcode.isdigit():
            entries.append({
                "adcode": adcode,
                "name": name,
                "level": level,
                "center": center,
                "file": None,
                "children": 0,
            })
            continue

        try:
            province = _normalize_collection(_fetch_json(adcode))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                print("跳过（404）：{} {}".format(adcode, name))
                skipped.append((adcode, name))
                entries.append({
                    "adcode": adcode,
                    "name": name,
                    "level": level,
                    "center": center,
                    "file": None,
                    "children": 0,
                })
                continue
            raise

        relative = "provinces/{}.json".format(adcode)
        _write_json(os.path.join(out_dir, relative), province, force,
                    compact=True)
        entries.append({
            "adcode": adcode,
            "name": name,
            "level": level,
            "center": center,
            "file": relative,
            "children": len(province["features"]),
        })

    index = {
        "source": SOURCE,
        "fetched": datetime.date.today().isoformat(),
        "provinces": entries,
    }
    _write_json(os.path.join(out_dir, "index.json"), index, force, compact=False)
    if skipped:
        print("无市级文件（404）：{}".format(
            ", ".join("{} {}".format(code, name) for code, name in skipped)))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="抓取并规范化 DataV 中国行政区边界数据")
    parser.add_argument(
        "--out", default=DEFAULT_OUT,
        help="输出目录（默认：仓库 data/china_admin）")
    parser.add_argument(
        "--force", action="store_true",
        help="覆盖已存在的输出文件；默认跳过已有文件")
    args = parser.parse_args(argv)
    try:
        return fetch_all(os.path.abspath(args.out), bool(args.force))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print("抓取失败：{}".format(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
