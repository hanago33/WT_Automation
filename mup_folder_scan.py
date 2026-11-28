# encoding: utf-8
"""Read-only project-folder scanner prototype.

The scanner turns an explicitly described project folder into the same row
shape as ``mup_excel_build.SHEET_COLUMNS``. It never connects to a database,
starts MUP, runs a computation, or writes project files. ``project.json`` and
``elements.csv`` are the only metadata files whose contents are interpreted;
all other files are hashed and classified by name/extension only.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Optional, Sequence

from mup_excel_build import (
    BOOL_FALSE,
    BOOL_TRUE,
    SHEET_COLUMNS,
    _norm_header,
    element_pcm_gap,
)


EXIT_OK = 0
EXIT_INPUT = 2

# 扫描器输出板块与 overrides 支持板块：
# 成员顺序对齐 mup_excel_build.SHEET_COLUMNS 的相对顺序——这两个元组同时决定清单
# JSON 的键序与工作簿板块顺序，顺序本身就是对外口径，不能各模块各写一套。
# 注：
# 1. roughness / config 为什么刻意不在扫描器输出中：
#    扫描器定位为独立轻量只读原型 CLI（基于文件夹与 project.json 轻量扫描），不具备粗糙度
#    栅格/源解析能力，也不负责用户自定义布局/机型配置 XML 提取（config）。
# 2. large-park / curtailment 为什么是扫描器专属板块（相对于 mup_project_excel_fill）：
#    扫描器支持直接从 project.json 的 overrides / parks 声明中读取大风场与限功率配置；
#    而 Launcher 生产填充流程（mup_project_excel_fill）暂不从工程工作区生成这两项（属于 DROPPED_SHEETS）。
OUTPUT_SHEETS = (
    "project", "site", "terrain", "weather", "turbine", "element",
    "mapping", "cfd", "synthesis", "curtailment", "large-park",
)
PROJECT_KEYS = frozenset({
    "project", "site", "terrain", "weather", "turbines", "mapping",
    "parks", "elements", "overrides",
})
OVERRIDE_SHEETS = (
    "terrain", "weather", "turbine", "element", "mapping",
    "cfd", "synthesis", "curtailment", "large-park",
)
OVERRIDE_GROUPS = {
    "weather": "weather", "turbine": "turbine", "terrain": "terrain",
    "mapping": "mapping", "large-park": "large-park", "element": "element",
}
METADATA_FIELD = "__row__"
DEFAULT_ELEMENTS_CSV = "elements.csv"

# Path columns with a declaration-specific extension. The extension check is
# deliberately separate from SHEET_COLUMNS: the schema owns column names/types,
# while the folder convention owns file kinds.
PATH_EXTENSIONS = {
    "wtg": (".wtg",), "tim": (".tim",), "mast-txt": (".txt",),
    "config-xml": (".xml",), "ti": (".txt",), "tisd": (".txt",),
    "tif": (".tif", ".tiff"), "polygon-geojson": (".geojson",),
    "wkt-file": (".wkt",), "footprint-json": (".json",),
    # golden-power / golden-thrust 故意不在这里：写者
    # （mup_turbine_import.Compare-Golden）用 ReadAllBytes 按字节比对任意文件，
    # 不认扩展名；写死 .bin/.dat 会拒掉写者本可读的金样。
}
ANGLE_COLUMNS = ("sector-step", "matrix-dir-max", "matrix-dir-step")
WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
TI_MARKER_RE = re.compile(r"(?:^|[_-])ti(?:[_-]|\d|$)")
TISD_MARKER_RE = re.compile(r"(?:^|[_-])tisd(?:[_-]|\d|$)")
MISSING = object()


def _error(ctx: dict, code: str, path: str, message: str) -> None:
    ctx["errors"].append({"code": code, "path": path, "message": message})


def _unknown(ctx: dict, path: str, reason: str) -> None:
    ctx["unknowns"].append({"path": path, "reason": reason})


def _relative_posix(root: Path, path: Path) -> Optional[str]:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return None


def _normalize_relative(ctx: dict, value: Any, locator: str) -> Optional[str]:
    """Accept portable relative paths only; never interpret a machine path."""
    if not isinstance(value, str) or not value.strip():
        _error(ctx, "INVALID_PATH", "project.json",
               "{}: path must be a non-empty string".format(locator))
        return None
    text = value.strip().replace("\\", "/")
    if text.startswith("/") or text.startswith("//") or WINDOWS_DRIVE_RE.match(text):
        _error(ctx, "INVALID_PATH", "project.json",
               "{}: absolute paths are not allowed: {!r}".format(locator, value))
        return None
    parts = PurePosixPath(text).parts
    if ".." in parts:
        _error(ctx, "INVALID_PATH", "project.json",
               "{}: path must stay inside project root: {!r}".format(locator, value))
        return None
    return PurePosixPath(text).as_posix()


def _resolve_file(ctx: dict, relative: str, locator: str, path: str) -> Optional[Path]:
    candidate = ctx["root"] / Path(relative)
    try:
        absolute = candidate.resolve(strict=False)
    except OSError as exc:
        _error(ctx, "INVALID_PATH", path,
               "{}: cannot resolve {!r}: {}".format(locator, relative, exc))
        return None
    if _relative_posix(ctx["root"], absolute) is None:
        _error(ctx, "INVALID_PATH", path,
               "{}: {!r} resolves outside project root".format(locator, relative))
        return None
    if not absolute.is_file():
        _error(ctx, "MISSING_PATH", path,
               "{}: declared file does not exist: {}".format(locator, relative))
        return None
    ctx["input_abs_paths"].add(absolute)
    return absolute


def _hash_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return path.stat().st_size, digest.hexdigest()


def _add_source(ctx: dict, sheet: str, row: int, field: str, absolute: Path) -> None:
    relative = _relative_posix(ctx["root"], absolute)
    if relative is None:
        return
    key = absolute.as_posix()
    if key not in ctx["hash_cache"]:
        try:
            size, sha256 = _hash_file(absolute)
        except OSError as exc:
            _error(ctx, "UNREADABLE_FILE", relative,
                   "cannot hash {}: {}".format(relative, exc))
            return
        ctx["hash_cache"][key] = {"size": size, "sha256": sha256}
    cached = ctx["hash_cache"][key]
    ctx["sources"].append({
        "sheet": sheet, "row": row, "field": field,
        "path": relative, "absolute-path": absolute.as_posix(),
        "size": cached["size"], "sha256": cached["sha256"],
    })
    ctx["input_abs_paths"].add(absolute)


def _mark_consumed(ctx: dict, absolute: Path, locator: str) -> None:
    relative = _relative_posix(ctx["root"], absolute)
    if relative is None:
        return
    previous = ctx["consumed"].get(relative)
    if previous:
        _error(ctx, "AMBIGUOUS_METADATA", relative,
               "file is referenced by both {} and {}".format(previous, locator))
    else:
        ctx["consumed"][relative] = locator
        ctx["input_abs_paths"].add(absolute)


def _check_extension(ctx: dict, field: str, relative: str,
                     absolute: Path, locator: str) -> None:
    expected = PATH_EXTENSIONS.get(field)
    if not expected:
        return
    suffix = absolute.suffix.lower()
    if suffix not in expected:
        _error(ctx, "INVALID_EXTENSION", relative,
               "{}: field {!r} expects {} but {!r} has {!r}".format(
                   locator, field, "/".join(expected), relative, suffix))
        return
    if field == "mast-txt" and not absolute.name.lower().endswith("-tim.txt"):
        _error(ctx, "INVALID_EXTENSION", relative,
               "{}: mast-txt must be named *-tim.txt: {!r}".format(locator, relative))


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _has_metadata(value: Any) -> bool:
    """Empty arrays/objects do not declare authority over directory candidates.

    A container that only holds empty containers (for example ``{"tifs": []}``)
    carries no physical value either, so treat it as absent rather than explicit.
    """
    if isinstance(value, dict):
        return any(_has_metadata(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_metadata(item) for item in value)
    return not _is_blank(value)


def _coerce_scalar(ctx: dict, sheet: str, field: str, spec: dict,
                   value: Any, locator: str) -> Any:
    """Convert one cell. Enum/choice validation comes from SHEET_COLUMNS."""
    ctype = spec["type"]
    choices = spec.get("choices")
    where = "{}:{}.{}".format(locator, sheet, field)

    def invalid(detail: str) -> Any:
        _error(ctx, "INVALID_VALUE", "project.json",
               "{}: {}".format(where, detail))
        return MISSING

    if ctype == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            text = value.strip().lower()
            if text in BOOL_TRUE:
                return True
            if text in BOOL_FALSE:
                return False
        return invalid("expected a boolean (true/false), got {!r}".format(value))

    if ctype == "enum":
        if isinstance(value, bool):
            value = "true" if value else "false"
        elif not isinstance(value, str):
            return invalid("expected an enum string, got {!r}".format(value))
        text = value.strip().lower()
        allowed = tuple(str(item).lower() for item in (choices or ()))
        if allowed and text not in allowed:
            return invalid("value {!r} is outside SHEET_COLUMNS choices ({})".format(
                value, "/".join(str(item) for item in choices)))
        return text

    if ctype == "int":
        if isinstance(value, bool):
            return invalid("expected an integer, got a boolean")
        try:
            if isinstance(value, int):
                number = value
            elif isinstance(value, float):
                if not value.is_integer():
                    raise ValueError
                number = int(value)
            elif isinstance(value, str):
                parsed = float(value.strip())
                if not parsed.is_integer():
                    raise ValueError
                number = int(parsed)
            else:
                raise ValueError
        except (ValueError, OverflowError):
            return invalid("expected an integer, got {!r}".format(value))
        if choices and number not in choices:
            return invalid("value {!r} is outside SHEET_COLUMNS choices {}".format(
                number, list(choices)))
        return number

    if ctype == "float":
        if isinstance(value, bool):
            return invalid("expected a number, got a boolean")
        try:
            number = float(value)
        except (TypeError, ValueError):
            return invalid("expected a number, got {!r}".format(value))
        if not math.isfinite(number):
            return invalid("expected a finite number, got {!r}".format(value))
        return number

    if ctype == "heights":
        if isinstance(value, str):
            parts = re.split(r"[;,，；\s]+", value.strip())
        elif isinstance(value, (list, tuple)):
            parts = list(value)
        else:
            return invalid("expected a list of heights, got {!r}".format(value))
        try:
            heights = [float(part) for part in parts if not _is_blank(part)]
        except (TypeError, ValueError):
            return invalid("heights contain a non-numeric value: {!r}".format(value))
        if not heights or any(not math.isfinite(item) or item <= 0 for item in heights):
            return invalid("heights must be positive finite numbers: {!r}".format(value))
        return heights

    if ctype == "str":
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
        return invalid("expected a string, got {!r}".format(value))

    return invalid("unsupported SHEET_COLUMNS type {!r}".format(ctype))


def _validate_row(ctx: dict, sheet: str, row: dict, locator: str) -> None:
    """Row-level checks that keep the produced rows usable by the Excel chain."""
    site_name = ctx["site_name"]
    if "site" in row and site_name and row["site"] != site_name:
        _error(ctx, "INVALID_REFERENCE", "project.json", "{}: site {} does not match "
               "the declared site {}".format(locator, row["site"], site_name))

    if sheet == "project":
        if "latitude" in row and not -90 <= row["latitude"] <= 90:
            _error(ctx, "INVALID_VALUE", "project.json",
                   "{}: latitude is outside [-90, 90]".format(locator))
        if "longitude" in row and not -180 <= row["longitude"] <= 180:
            _error(ctx, "INVALID_VALUE", "project.json",
                   "{}: longitude is outside [-180, 180]".format(locator))

    elif sheet == "terrain":
        has_stream = "mount-stream" in row
        has_tif = "tif" in row
        if has_stream == has_tif:
            _error(ctx, "MISSING_METADATA", "project.json",
                   "{}: exactly one of mount-stream/tif is required".format(locator))
        # 写者（mup_excel_build）在 site sheet 只有一座站点时用 default_site
        # 兜底，所以单站点项目允许 mount-stream 行省略 site；本扫描器只支持
        # 一个顶层 site 对象，ctx["site_name"] 就是那座默认站点。
        if has_stream and not row.get("site") and not ctx["site_name"]:
            _error(ctx, "MISSING_METADATA", "project.json",
                   "{}: mount-stream requires site (no default site declared)".format(
                       locator))

    elif sheet == "weather":
        source_fields = ("tim", "tim-from", "mast-txt", "ti", "tisd")
        if not any(row.get(key) for key in source_fields):
            _error(ctx, "MISSING_METADATA", "project.json",
                   "{}: at least one weather source field is required".format(locator))
        if row.get("mast-txt") and (row.get("tim") or row.get("tim-from")):
            _error(ctx, "AMBIGUOUS_METADATA", "project.json",
                   "{}: mast-txt cannot be combined with tim/tim-from".format(locator))
        if row.get("extra-heights") and (row.get("tim") or row.get("tim-from")):
            _error(ctx, "AMBIGUOUS_METADATA", "project.json",
                   "{}: extra-heights requires mast-txt".format(locator))
        heights = [row["height"]] if "height" in row else []
        heights.extend(row.get("extra-heights") or [])
        if any(value <= 0 for value in heights):
            _error(ctx, "INVALID_VALUE", "project.json",
                   "{}: weather heights must be positive".format(locator))
        if "lat" in row and not -90 <= row["lat"] <= 90:
            _error(ctx, "INVALID_VALUE", "project.json",
                   "{}: lat is outside [-90, 90]".format(locator))
        if "lon" in row and not -180 <= row["lon"] <= 180:
            _error(ctx, "INVALID_VALUE", "project.json",
                   "{}: lon is outside [-180, 180]".format(locator))

    elif sheet == "mapping":
        corner = [key in row for key in ("nw-x", "nw-y", "se-x", "se-y")]
        bounds = [key in row for key in ("x-min", "x-max", "y-min", "y-max")]
        if any(corner) and any(bounds):
            _error(ctx, "AMBIGUOUS_METADATA", "project.json",
                   "{}: corner and min/max bounds are mutually exclusive".format(locator))
        elif not all(corner) and not all(bounds):
            _error(ctx, "MISSING_METADATA", "project.json",
                   "{}: mapping needs all NW/SE corners or all min/max bounds".format(locator))

    elif sheet == "cfd" and "directions" in row:
        chunks = [part.strip() for part in row["directions"].replace("，", ",").split(",")
                  if part.strip()]
        try:
            degrees = [int(part) for part in chunks]
        except ValueError:
            degrees = []
        if not chunks or len(degrees) != len(chunks) or \
                any(not 0 <= degree <= 360 for degree in degrees):
            _error(ctx, "INVALID_VALUE", "project.json",
                   "{}: directions must be comma-separated integer degrees in [0, 360]".format(
                       locator))

    elif sheet == "synthesis":
        is_seed = bool(row.get("seed"))
        if is_seed:
            if not row.get("reference-climatology"):
                _error(ctx, "MISSING_METADATA", "project.json",
                       "{}: seed=true requires reference-climatology".format(locator))
        else:
            if not row.get("clone-from"):
                _error(ctx, "MISSING_METADATA", "project.json",
                       "{}: seed=false or omitted requires clone-from".format(locator))
        for key in ANGLE_COLUMNS:
            if key in row and not 0 < row[key] <= 360:
                _error(ctx, "INVALID_VALUE", "project.json",
                       "{}: {} must be an angle in (0, 360]".format(locator, key))

    elif sheet == "element":
        if row.get("kind") == "result" and not row.get("allow-unverified-result-point"):
            _error(ctx, "MISSING_METADATA", "project.json",
                   "{}: kind=result requires allow-unverified-result-point=true".format(locator))
        pcm_gap = element_pcm_gap(row)
        if pcm_gap == "result":
            _error(ctx, "INVALID_VALUE", "project.json",
                   "{}: kind=result cannot use pcm=true".format(locator))
        elif pcm_gap == "missing-ground-elevation":
            _error(ctx, "MISSING_METADATA", "project.json",
                   "{}: pcm=true requires ground-elevation".format(locator))


def _normalize_dict_keys(ctx: dict, raw: dict, locator: str,
                         origin_rel: str) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    orig_keys: dict[str, str] = {}
    for key, value in raw.items():
        norm_key = _norm_header(key)
        if norm_key in orig_keys and orig_keys[norm_key] != key:
            _error(ctx, "AMBIGUOUS_METADATA", origin_rel,
                   "{}: duplicate keys after normalization: {!r} and {!r} both normalize to {!r}".format(
                       locator, orig_keys[norm_key], key, norm_key))
        else:
            orig_keys[norm_key] = key
            normalized[norm_key] = value
    return normalized


def _emit_row(ctx: dict, sheet: str, raw: Any, origin: Path, locator: str) -> None:
    origin_rel = _relative_posix(ctx["root"], origin) or "project.json"
    if not isinstance(raw, dict):
        _error(ctx, "INVALID_METADATA", origin_rel,
               "{}: expected an object with SHEET_COLUMNS keys".format(locator))
        return
    raw_norm = _normalize_dict_keys(ctx, raw, locator, origin_rel)
    columns = SHEET_COLUMNS[sheet]
    for key in raw:
        normalized = _norm_header(key)
        if normalized not in columns:
            _error(ctx, "UNKNOWN_KEY", origin_rel,
                   "{}: {!r} is not a SHEET_COLUMNS[{!r}] key".format(locator, key, sheet))

    row_index = len(ctx["sheets"][sheet])
    row: dict[str, Any] = {}
    file_sources: list[tuple[str, Path]] = []
    for field, spec in columns.items():
        if field not in raw_norm or _is_blank(raw_norm[field]):
            continue
        value = raw_norm[field]
        if spec["type"] == "path":
            relative = _normalize_relative(ctx, value, "{}:{}".format(locator, field))
            if relative is None:
                continue
            absolute = _resolve_file(ctx, relative, "{}:{}".format(locator, field), relative)
            if absolute is None:
                continue
            _check_extension(ctx, field, relative, absolute, locator)
            _mark_consumed(ctx, absolute, "{}:{}".format(locator, field))
            file_sources.append((field, absolute))
            row[field] = relative
        else:
            converted = _coerce_scalar(ctx, sheet, field, spec, value, locator)
            if converted is not MISSING:
                row[field] = converted

    # A row without any usable cell is not a declaration; fail closed rather
    # than emitting an empty record that the Excel chain would misinterpret.
    if not row:
        _error(ctx, "MISSING_METADATA", origin_rel,
               "{}: no SHEET_COLUMNS[{!r}] fields could be resolved".format(locator, sheet))
        return

    for field, spec in columns.items():
        if spec.get("required") and field not in row:
            _error(ctx, "MISSING_METADATA", origin_rel,
                   "{}: required SHEET_COLUMNS[{!r}] field {!r} is missing".format(
                       locator, sheet, field))
    _validate_row(ctx, sheet, row, locator)

    if sheet == "turbine" and "name" in row:
        name = row["name"]
        for prev in ctx["sheets"]["turbine"]:
            if prev.get("name") == name:
                _error(ctx, "AMBIGUOUS_METADATA", origin_rel,
                       "{}: duplicate turbine name {!r}".format(locator, name))
                break
    elif sheet == "element" and "label" in row:
        label = row["label"]
        for prev in ctx["sheets"]["element"]:
            if prev.get("label") == label:
                _error(ctx, "AMBIGUOUS_METADATA", origin_rel,
                       "{}: duplicate element label {!r}".format(locator, label))
                break
    elif sheet == "weather" and "name" in row:
        name = row["name"]
        for prev in ctx["sheets"]["weather"]:
            if prev.get("name") == name:
                _error(ctx, "AMBIGUOUS_METADATA", origin_rel,
                       "{}: duplicate weather name {!r}".format(locator, name))
                break

    ctx["sheets"][sheet].append(row)
    _add_source(ctx, sheet, row_index, METADATA_FIELD, origin)
    for field, absolute in file_sources:
        _add_source(ctx, sheet, row_index, field, absolute)


def _duplicate_key_hook(pairs: list[tuple[str, Any]]) -> dict:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key {!r}".format(key))
        result[key] = value
    return result


def _collect_array(ctx: dict, value: Any, sheet: str,
                   locator: str, origin: Path) -> None:
    if not isinstance(value, list):
        _error(ctx, "INVALID_METADATA", "project.json",
               "{}: expected an array".format(locator))
        return
    for index, item in enumerate(value):
        _emit_row(ctx, sheet, item, origin, "{}[{}]".format(locator, index))


def _collect_terrain(ctx: dict, value: Any, origin: Path) -> None:
    origin_rel = _relative_posix(ctx["root"], origin) or "project.json"
    if not isinstance(value, dict):
        _error(ctx, "INVALID_METADATA", origin_rel,
               "project.json:terrain: expected an object")
        return
    value_norm = _normalize_dict_keys(ctx, value, "project.json:terrain", origin_rel)
    allowed = set(SHEET_COLUMNS["terrain"]) | {"tifs"}
    for key in value:
        normalized = _norm_header(key)
        if normalized not in allowed:
            _error(ctx, "UNKNOWN_KEY", origin_rel,
                   "project.json:terrain: {!r} is not a SHEET_COLUMNS['terrain'] key".format(key))

    has_mount = not _is_blank(value_norm.get("mount-stream"))
    has_tif = not _is_blank(value_norm.get("tif"))
    has_tifs = "tifs" in value_norm and _has_metadata(value_norm["tifs"])
    if sum((has_mount, has_tif, has_tifs)) > 1:
        _error(ctx, "AMBIGUOUS_METADATA", origin_rel,
               "project.json:terrain: use one of mount-stream/tif/tifs")
        return

    if has_tifs:
        entries = value_norm["tifs"]
        if not isinstance(entries, list):
            _error(ctx, "INVALID_METADATA", origin_rel,
                   "project.json:terrain.tifs: expected an array")
            return
        common = {key: item for key, item in value_norm.items()
                  if key in SHEET_COLUMNS["terrain"] and key != "mount-stream"}
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                _error(ctx, "INVALID_METADATA", origin_rel,
                       "project.json:terrain.tifs[{}]: expected an object".format(index))
                continue
            raw = dict(common)
            raw.update(entry)
            _emit_row(ctx, "terrain", raw, origin,
                      "project.json:terrain.tifs[{}]".format(index))
        return

    if (set(value_norm) & set(SHEET_COLUMNS["terrain"])) or _has_metadata(value_norm):
        raw = {key: item for key, item in value_norm.items() if key != "tifs"}
        _emit_row(ctx, "terrain", raw, origin, "project.json:terrain")


def _collect_overrides(ctx: dict, value: Any, origin: Path) -> None:
    origin_rel = _relative_posix(ctx["root"], origin) or "project.json"
    if not isinstance(value, dict):
        _error(ctx, "INVALID_METADATA", origin_rel,
               "project.json:overrides: expected an object")
        return
    value_norm = _normalize_dict_keys(ctx, value, "project.json:overrides", origin_rel)
    for key in value:
        normalized = _norm_header(key)
        if normalized not in OVERRIDE_SHEETS:
            _error(ctx, "UNKNOWN_SHEET", origin_rel,
                   "project.json:overrides: {!r} is not a supported output sheet".format(key))
    group = ctx["explicit_groups"]
    for sheet in OVERRIDE_SHEETS:
        if sheet in value_norm and _has_metadata(value_norm[sheet]) and sheet in OVERRIDE_GROUPS:
            group.add(OVERRIDE_GROUPS[sheet])
    # Fixed sheet order makes output independent of JSON object key order.
    for sheet in OVERRIDE_SHEETS:
        if sheet in value_norm:
            _collect_array(ctx, value_norm[sheet], sheet,
                           "project.json:overrides.{}".format(sheet), origin)


def _read_elements_csv(ctx: dict, origin: Path, relative: str) -> None:
    try:
        with origin.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        _error(ctx, "UNREADABLE_FILE", relative,
               "cannot read elements CSV {}: {}".format(relative, exc))
        return
    if not rows:
        _error(ctx, "MISSING_METADATA", relative, "elements CSV has no header")
        return

    headers = [_norm_header(item) for item in rows[0]]
    empty_headers = [index for index, header in enumerate(headers, start=1) if not header]
    if empty_headers:
        _error(ctx, "INVALID_METADATA", relative,
               "{}: empty CSV header column(s) at position {}; values would be silently dropped".format(
                   relative, ", ".join(str(index) for index in empty_headers)))
    columns = SHEET_COLUMNS["element"]
    for header in sorted(set(headers) - set(columns)):
        if header:
            _error(ctx, "UNKNOWN_KEY", relative,
                   "{}: CSV header {!r} is not a SHEET_COLUMNS['element'] key".format(
                       relative, header))
    duplicates = sorted({item for item in headers if item and headers.count(item) > 1})
    if duplicates:
        _error(ctx, "AMBIGUOUS_METADATA", relative,
               "{}: duplicate CSV headers after normalization: {}".format(
                   relative, duplicates))
    for field, spec in columns.items():
        if spec.get("required") and field not in headers:
            _error(ctx, "MISSING_METADATA", relative,
                   "{}: required CSV header {!r} is missing".format(relative, field))

    for index, cells in enumerate(rows[1:], start=2):
        if all(_is_blank(item) for item in cells):
            continue
        if len(cells) != len(headers):
            _error(ctx, "INVALID_METADATA", relative,
                   "{}:{}: expected {} cells, got {}".format(
                       relative, index, len(headers), len(cells)))
            continue
        raw = {header: cell for header, cell in zip(headers, cells) if header in columns}
        _emit_row(ctx, "element", raw, origin, "{}:{}".format(relative, index))


def _collect_elements(ctx: dict, data: dict) -> None:
    if "elements" in data:
        value = data["elements"]
        if not isinstance(value, str) or not value.strip():
            _error(ctx, "INVALID_METADATA", "project.json",
                   "project.json:elements: expected a relative CSV path string")
            return
        relative = _normalize_relative(ctx, value, "project.json:elements")
        if relative is None:
            return
        origin = _resolve_file(ctx, relative, "project.json:elements", relative)
        if origin is None:
            return
        if origin.suffix.lower() != ".csv":
            _error(ctx, "INVALID_EXTENSION", relative,
                   "project.json:elements: expected a .csv file")
            return
        default_abs = (ctx["root"] / DEFAULT_ELEMENTS_CSV).resolve()
        if origin != default_abs and default_abs.is_file():
            _error(ctx, "AMBIGUOUS_METADATA", relative,
                   "{}: also overrides default elements.csv; use the default or remove it".format(
                       relative))
    else:
        relative = DEFAULT_ELEMENTS_CSV
        default_candidate = ctx["root"] / relative
        if not default_candidate.exists() and not default_candidate.is_symlink():
            return
        origin = _resolve_file(ctx, relative, "default elements.csv", relative)
        if origin is None:
            return

    _mark_consumed(ctx, origin, "project.json:elements")
    ctx["explicit_groups"].add("element")
    ctx["input_abs_paths"].add(origin)
    _read_elements_csv(ctx, origin, relative)


def _classify_weather(relative: str) -> tuple[str, bool]:
    name = PurePosixPath(relative).name.lower()
    if name.endswith(".tim"):
        return "tim", False
    if name.endswith(".xml"):
        return "config-xml", False
    if not name.endswith(".txt"):
        return "unknown", False
    stem = name[:-4]
    has_tim = stem.endswith("-tim")
    has_tisd = bool(TISD_MARKER_RE.search(stem))
    has_ti = bool(TI_MARKER_RE.search(stem))
    if has_tisd and has_ti:
        return "ambiguous", True
    if has_tisd:
        return "tisd", False
    if has_tim:
        return "mast-txt", False
    if has_ti:
        return "ti", False
    return "unknown", False


def _discover_candidates(ctx: dict) -> list[dict]:
    root = ctx["root"]
    candidates: list[dict] = []

    def add(folder: str, group: str, suffixes: tuple[str, ...]) -> None:
        base = root / folder
        if not base.is_dir():
            return
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            try:
                absolute = path.resolve(strict=False)
            except OSError:
                continue
            relative = _relative_posix(root, absolute)
            if relative is None:
                continue
            ctx["input_abs_paths"].add(absolute)
            if absolute.suffix.lower() not in suffixes:
                candidates.append({
                    "path": relative, "absolute": absolute, "group": group,
                    "kind": "unrecognized_extension", "ambiguous": False,
                })
                continue
            kind, ambiguous = ("unknown", False)
            if group == "weather":
                kind, ambiguous = _classify_weather(relative)
            else:
                kind = absolute.suffix.lower().lstrip(".")
            candidates.append({
                "path": relative, "absolute": absolute, "group": group,
                "kind": kind, "ambiguous": ambiguous,
            })

    add("turbines", "turbine", (".wtg",))
    add("weather", "weather", (".tim", ".txt", ".xml"))
    add("terrain", "terrain", (".tif", ".tiff"))
    add("mapping", "mapping", (".wkt",))
    add("parks", "large-park", (".geojson",))

    elements = root / DEFAULT_ELEMENTS_CSV
    if elements.is_file():
        absolute = elements.resolve()
        if _relative_posix(root, absolute) is not None:
            ctx["input_abs_paths"].add(absolute)
            candidates.append({
                "path": DEFAULT_ELEMENTS_CSV, "absolute": absolute,
                "group": "element", "kind": "csv", "ambiguous": False,
            })
    return sorted(candidates, key=lambda item: item["path"])


def _finalize_candidates(ctx: dict) -> None:
    if ctx["sheets"]["mapping"]:
        ctx["explicit_groups"].add("mapping")
    for item in _discover_candidates(ctx):
        relative = item["path"]
        if relative in ctx["consumed"]:
            continue
        group = item["group"]
        explicit = group in ctx["explicit_groups"]
        if item["kind"] == "unrecognized_extension":
            reason = "目录文件扩展名不在已知类型内"
            _unknown(ctx, relative, reason)
            continue
        if item["ambiguous"]:
            reason = "ambiguous weather filename; no physical value is inferred"
        elif item["kind"] == "unknown":
            reason = "recognized directory but unrecognized filename pattern"
        elif explicit:
            reason = "candidate is not referenced by explicit {} metadata".format(group)
        else:
            reason = "candidate has no explicit {} metadata; physical values are not inferred".format(
                group)
        _unknown(ctx, relative, reason)
        if not explicit or item["ambiguous"] or item["kind"] == "unknown":
            _error(ctx, "AMBIGUOUS_METADATA", relative,
                   "{}: {}".format(relative, reason))


def _new_context(root: Path) -> dict:
    return {
        "root": root, "site_name": None,
        "sheets": {sheet: [] for sheet in OUTPUT_SHEETS},
        "sources": [], "errors": [], "unknowns": [],
        "consumed": {}, "hash_cache": {}, "input_abs_paths": set(),
        "explicit_groups": set(),
    }


def _manifest(ctx: dict) -> dict:
    return {
        "root": ctx["root"].as_posix(),
        "sheets": ctx["sheets"],
        "sources": ctx["sources"],
        "errors": ctx["errors"],
        "unknowns": ctx["unknowns"],
    }


def _scan(root: Any) -> dict:
    root_path = Path(root).resolve()
    ctx = _new_context(root_path)
    if not root_path.is_dir():
        _error(ctx, "ROOT_NOT_FOUND", ".", "project root is not a directory")
        return ctx

    project_file = root_path / "project.json"
    ctx["input_abs_paths"].add(project_file)
    if not project_file.is_file():
        _error(ctx, "MISSING_METADATA", "project.json",
               "project.json is required; folder-only inference is not allowed")
        _finalize_candidates(ctx)
        return ctx

    try:
        text = project_file.read_text(encoding="utf-8-sig")
        data = json.loads(text, object_pairs_hook=_duplicate_key_hook)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        _error(ctx, "INVALID_JSON", "project.json",
               "cannot parse project.json: {}".format(exc))
        _finalize_candidates(ctx)
        return ctx

    project_abs = project_file.resolve()
    ctx["input_abs_paths"].add(project_abs)
    if not isinstance(data, dict):
        _error(ctx, "INVALID_METADATA", "project.json",
               "project.json must contain a JSON object")
        _finalize_candidates(ctx)
        return ctx

    for key in sorted(set(data) - PROJECT_KEYS):
        _error(ctx, "UNKNOWN_KEY", "project.json",
               "project.json: {!r} is not a supported top-level key".format(key))

    for key in ("project", "site"):
        if key not in data:
            _error(ctx, "MISSING_METADATA", "project.json",
                   "project.json: required object {!r} is missing".format(key))
    site = data.get("site")
    if isinstance(site, dict) and isinstance(site.get("name"), str) and site["name"].strip():
        ctx["site_name"] = site["name"].strip()

    for key, group in (("weather", "weather"), ("turbines", "turbine"),
                       ("terrain", "terrain"), ("mapping", "mapping"),
                       ("parks", "large-park")):
        if key in data and _has_metadata(data[key]):
            ctx["explicit_groups"].add(group)

    if "project" in data:
        _emit_row(ctx, "project", data["project"], project_abs, "project.json:project")
    if "site" in data:
        _emit_row(ctx, "site", data["site"], project_abs, "project.json:site")
    if "terrain" in data:
        _collect_terrain(ctx, data["terrain"], project_abs)
    if "weather" in data:
        _collect_array(ctx, data["weather"], "weather", "project.json:weather", project_abs)
    if "turbines" in data:
        _collect_array(ctx, data["turbines"], "turbine", "project.json:turbines", project_abs)
    if "mapping" in data:
        _emit_row(ctx, "mapping", data["mapping"], project_abs, "project.json:mapping")
    if "parks" in data:
        _collect_array(ctx, data["parks"], "large-park", "project.json:parks", project_abs)
    _collect_elements(ctx, data)
    if "overrides" in data:
        _collect_overrides(ctx, data["overrides"], project_abs)
    _finalize_candidates(ctx)
    return ctx


def scan_folder(root: Any) -> dict:
    """Return the manifest for ``root`` without writing any project file."""
    return _manifest(_scan(root))


def _dump_json(manifest: dict) -> str:
    return json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def _print_errors(errors: list[dict]) -> None:
    for item in errors:
        sys.stderr.write("[{}] {}: {}\n".format(
            item["code"], item["path"], item["message"]))


def _write_manifest(ctx: dict, manifest: dict, target: str, force: bool = False) -> bool:
    out = Path(target).resolve()
    if out in ctx["input_abs_paths"] or out.is_dir():
        _error(ctx, "INVALID_OUTPUT", out.name,
               "--out-manifest must not overwrite a project input or be a directory")
        return False
    try:
        out.relative_to(ctx["root"])
        inside_root = True
    except ValueError:
        inside_root = False
    if inside_root and out.exists() and not force:
        _error(ctx, "INVALID_OUTPUT", out.name,
               "--out-manifest would overwrite an existing file inside the project root; "
               "pass --force to allow it")
        return False
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(_dump_json(manifest), encoding="utf-8")
    except OSError as exc:
        _error(ctx, "INVALID_OUTPUT", out.name,
               "cannot write --out-manifest: {}".format(exc))
        return False
    return True


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only scan of an explicitly described MUP project folder")
    parser.add_argument("--root", required=True, help="project folder root")
    parser.add_argument("--out-manifest", help="write manifest JSON to this path")
    parser.add_argument("--json", action="store_true",
                        help="write manifest JSON to stdout")
    parser.add_argument("--allow-partial", action="store_true",
                        help="emit a manifest with errors and exit 0")
    parser.add_argument("--force", action="store_true",
                        help="allow --out-manifest to overwrite an existing file inside the project root")
    args = parser.parse_args(argv)

    ctx = _scan(args.root)
    manifest = _manifest(ctx)
    if ctx["errors"] and not args.allow_partial:
        _print_errors(ctx["errors"])
        return EXIT_INPUT

    error_count = len(ctx["errors"])
    if args.out_manifest and not _write_manifest(ctx, manifest, args.out_manifest, args.force):
        _print_errors(ctx["errors"][-1:])
        if error_count:
            _print_errors(ctx["errors"][:error_count])
        return EXIT_INPUT
    if len(ctx["errors"]) > error_count:
        manifest = _manifest(ctx)
    if args.json:
        sys.stdout.write(_dump_json(manifest))
    elif not args.out_manifest:
        print("[{}] {} sheet rows, {} sources, {} errors, {} unknowns".format(
            "PARTIAL" if ctx["errors"] else "OK",
            sum(len(rows) for rows in manifest["sheets"].values()),
            len(manifest["sources"]), len(manifest["errors"]),
            len(manifest["unknowns"])))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
