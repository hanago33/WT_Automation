# -*- coding: utf-8 -*-
"""共享本地工程与资料库轻量缓存（per-DB 原子 JSON + 表指纹失效校验）。

设计约束：
1. 路径默认 ``%LOCALAPPDATA%/wt_cache/<db_hash>/``，可通过环境变量 ``WU_CACHE_ROOT`` 覆盖；
2. 文件命名 ``library_catalog__<schema_version>__<db_hash>.json``
   （以及 ``project_tree__<schema_version>__<db_hash>.json``）；
3. 写入一律使用同目录临时文件 + ``os.replace`` 原子替换，读取任何异常均视为 miss；
4. 缓存只用于只读预览/统计加速，不得作为权威数据；指纹不匹配或缺失时必须回退全量查询；
5. 写路径（重命名/编辑/安全删除）执行前不读缓存，成功后调用 ``invalidate_*`` 失效。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import inspect
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Callable, Optional

import mup_turbine_library as mtl
import mup_weather_import as mw


SCHEMA_VERSION = "v1"
FINGERPRINT_TTL_SECONDS = 30.0
FINGERPRINT_PROBE_TIMEOUT = 10

_FINGERPRINT_TTL_LOCK = threading.RLock()
_FINGERPRINT_TTL_CACHE: dict[tuple[str, str, str, int], tuple[float, dict[str, dict[str, Any]]]] = {}


def clear_fingerprint_cache(db: Optional[str] = None, *, kind: Optional[str] = None) -> None:
    """清理进程内指纹 TTL 缓存（可选按 db / kind 过滤）。"""
    db_norm = _text(db).casefold() if db is not None else ""
    with _FINGERPRINT_TTL_LOCK:
        if not db_norm and kind is None:
            _FINGERPRINT_TTL_CACHE.clear()
            return
        stale_keys = [
            k for k in _FINGERPRINT_TTL_CACHE
            if (not db_norm or k[1] == db_norm) and (kind is None or k[0] == kind)
        ]
        for k in stale_keys:
            _FINGERPRINT_TTL_CACHE.pop(k, None)

# 资料库缓存指纹探测表清单：主表 + 高度/版本/引用/Files 表。
# 元组格式：(table_name, has_modification_date)
CATALOG_FINGERPRINT_TABLES: tuple[tuple[str, bool], ...] = (
    ("Climatologies", True),
    ("ClimatologyHeights", False),
    ("GeoData", False),
    ("WTType", True),
    ("WTTypeVersion", False),
    ("WRAAnalysis", False),
    ("WRAAnalysisClimatologyConfiguration", False),
    ("DataSource", False),
    ("Files", False),
    ("WRAWTType", False),
    ("OPTWTLWTType", False),
    ("Elements", False),
)

PROJECT_TREE_FINGERPRINT_TABLES: tuple[tuple[str, bool], ...] = (
    ("Projects", True),
    ("Sites", True),
    ("Cases", False),
)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _int_or(value: Any, default: int = 0) -> int:
    t = _text(value)
    if not t or t.upper() == "NULL":
        return default
    try:
        return int(float(t))
    except (TypeError, ValueError):
        return default


def get_cache_root() -> Path:
    """解析本地共享缓存根目录：优先 ``WU_CACHE_ROOT``，否则 ``%LOCALAPPDATA%/wt_cache``。"""
    override = str(os.environ.get("WU_CACHE_ROOT") or "").strip()
    if override:
        return Path(override).expanduser()
    local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        return Path(local_app) / "wt_cache"
    return Path.home() / ".cache" / "wt_cache"


def db_hash(db: str) -> str:
    """计算目标库名对应的稳定短哈希（大小写无关，避免路径含非法字符）。"""
    norm = _text(db).casefold()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def db_cache_dir(db: str) -> Path:
    """返回指定数据库的缓存子目录。"""
    return get_cache_root() / db_hash(db)


def catalog_cache_path(db: str, *, schema_version: str = SCHEMA_VERSION) -> Path:
    """资料库目录缓存文件路径。"""
    h = db_hash(db)
    return get_cache_root() / h / f"library_catalog__{schema_version}__{h}.json"


def project_tree_cache_path(db: str, *, schema_version: str = SCHEMA_VERSION) -> Path:
    """工程站点树缓存文件路径。"""
    h = db_hash(db)
    return get_cache_root() / h / f"project_tree__{schema_version}__{h}.json"


def _build_fingerprint_sql(tables: tuple[tuple[str, bool], ...]) -> str:
    """构造单次往返探测多张表 ``sys.partitions`` 行数 / ``MAX(Id)`` / ``MAX(ModificationDate)`` 的 SQL。"""
    branches: list[str] = []
    for tbl, has_mod in tables:
        mod_expr = (
            f"ISNULL(CONVERT(varchar(30), MAX(ModificationDate), 126), '')"
            if has_mod
            else "''"
        )
        branches.append(
            f"SELECT '{tbl}', "
            f"ISNULL((SELECT SUM(p.rows) FROM sys.partitions p "
            f"WHERE p.object_id = OBJECT_ID('dbo.{tbl}') AND p.index_id IN (0, 1)), 0), "
            f"t.max_id, t.max_mod "
            f"FROM (SELECT ISNULL(MAX(CAST(Id AS varchar(36))), '') AS max_id, "
            f"{mod_expr} AS max_mod FROM dbo.{tbl}) t"
        )
    return "\nUNION ALL\n".join(branches) + ";"


def _call_query_rows(
    qfn: Callable[..., list[list[str]]],
    db_name: str,
    sql: str,
    timeout: int,
) -> list[list[str]]:
    try:
        sig = inspect.signature(qfn)
        params = sig.parameters
        if "timeout" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return qfn(db_name, sql, timeout=timeout) or []
    except (TypeError, ValueError):
        pass
    return qfn(db_name, sql) or []


def _probe_tables_fingerprint(
    db: str,
    tables: tuple[tuple[str, bool], ...],
    *,
    query_rows: Optional[Callable[..., list[list[str]]]] = None,
    ttl_seconds: float = FINGERPRINT_TTL_SECONDS,
    force_refresh: bool = False,
    timeout: int = FINGERPRINT_PROBE_TIMEOUT,
    cache_kind: str = "",
) -> Optional[dict[str, dict[str, Any]]]:
    """探测表集合指纹（支持进程内短 TTL 内存缓存与有界超时）；任何异常或缺失均返回 ``None``。"""
    db_name = _text(db)
    if not db_name:
        return None
    qfn = query_rows or mw._query_rows
    cache_key: Optional[tuple[str, str, str, int]] = None
    ttl = float(ttl_seconds or 0.0)
    if ttl > 0.0 and cache_kind:
        cache_key = (cache_kind, db_name.casefold(), str(get_cache_root()), id(qfn))
        if not force_refresh:
            now = time.monotonic()
            with _FINGERPRINT_TTL_LOCK:
                hit = _FINGERPRINT_TTL_CACHE.get(cache_key)
                if hit is not None and (now - hit[0]) <= ttl:
                    return {k: dict(v) for k, v in hit[1].items()}

    sql = _build_fingerprint_sql(tables)
    try:
        rows = _call_query_rows(qfn, db_name, sql, int(timeout))
    except Exception:  # noqa: BLE001
        return None
    expected = {tbl for tbl, _ in tables}
    fp: dict[str, dict[str, Any]] = {}
    for row in rows:
        if len(row) < 3:
            continue
        tbl = _text(row[0])
        if tbl not in expected:
            continue
        cnt = _int_or(row[1], -1)
        if cnt < 0:
            return None
        max_id = _text(row[2])
        if max_id.upper() == "NULL":
            max_id = ""
        max_mod = _text(row[3]) if len(row) > 3 else ""
        if max_mod.upper() == "NULL":
            max_mod = ""
        fp[tbl] = {
            "count": cnt,
            "max_id": max_id,
            "max_mod": max_mod,
        }
    if len(fp) != len(expected):
        return None
    if cache_key is not None:
        with _FINGERPRINT_TTL_LOCK:
            _FINGERPRINT_TTL_CACHE[cache_key] = (time.monotonic(), {k: dict(v) for k, v in fp.items()})
    return fp


def probe_catalog_fingerprint(
    db: str,
    *,
    query_rows: Optional[Callable[..., list[list[str]]]] = None,
    ttl_seconds: float = FINGERPRINT_TTL_SECONDS,
    force_refresh: bool = False,
    timeout: int = FINGERPRINT_PROBE_TIMEOUT,
) -> Optional[dict[str, dict[str, Any]]]:
    """探测资料库 12 张主表与引用表的当前指纹。"""
    return _probe_tables_fingerprint(
        db,
        CATALOG_FINGERPRINT_TABLES,
        query_rows=query_rows,
        ttl_seconds=ttl_seconds,
        force_refresh=force_refresh,
        timeout=timeout,
        cache_kind="catalog",
    )


def probe_project_tree_fingerprint(
    db: str,
    *,
    query_rows: Optional[Callable[..., list[list[str]]]] = None,
    ttl_seconds: float = FINGERPRINT_TTL_SECONDS,
    force_refresh: bool = False,
    timeout: int = FINGERPRINT_PROBE_TIMEOUT,
) -> Optional[dict[str, dict[str, Any]]]:
    """探测工程站点树（Projects / Sites / Cases）的当前指纹。"""
    return _probe_tables_fingerprint(
        db,
        PROJECT_TREE_FINGERPRINT_TABLES,
        query_rows=query_rows,
        ttl_seconds=ttl_seconds,
        force_refresh=force_refresh,
        timeout=timeout,
        cache_kind="project_tree",
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    """使用同目录临时文件 + ``os.replace`` 原子写入 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=path.stem + ".",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
            fh.flush()
        os.replace(str(tmp_path), str(path))
        return path
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _read_json_safe(path: Path) -> Optional[dict[str, Any]]:
    """安全读取 JSON；文件不存在或解析失败均返回 ``None``。"""
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _invalidate_file(path: Path) -> bool:
    try:
        if path.is_file():
            path.unlink()
            return True
    except OSError:
        return False
    return False


# ── 资料库目录序列化 / 反序列化 ─────────────────────────────────────────────


def _deserialize_weather(raw_list: list[dict[str, Any]]) -> list[Any]:
    import mup_library_catalog as mlc

    out: list[mlc.WeatherCatalogEntry] = []
    for d in raw_list:
        out.append(
            mlc.WeatherCatalogEntry(
                id=str(d["id"]),
                name=str(d["name"]),
                discriminator=str(d.get("discriminator") or ""),
                description=str(d.get("description") or ""),
                latitude=d.get("latitude"),
                longitude=d.get("longitude"),
                ground_elevation=d.get("ground_elevation"),
                start_date=str(d.get("start_date") or ""),
                end_date=str(d.get("end_date") or ""),
                creation_date=str(d.get("creation_date") or ""),
                owner_id=str(d.get("owner_id") or ""),
                owner_login=str(d.get("owner_login") or ""),
                access_level=int(d.get("access_level", -1)),
                height_count=int(d.get("height_count", 0)),
                heights=[float(h) for h in (d.get("heights") or [])],
                has_freq=bool(d.get("has_freq", False)),
                has_ti=bool(d.get("has_ti", False)),
                has_tisd=bool(d.get("has_tisd", False)),
                has_ts=bool(d.get("has_ts", False)),
                has_lidar=bool(d.get("has_lidar", False)),
                ref_count=int(d.get("ref_count", 0)),
                soft_ref_count=int(d.get("soft_ref_count", 0)),
            )
        )
    return out


def _restore_bounds(raw: Any) -> Optional[tuple[float, float, float, float]]:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        return (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
    return None


def _restore_footprint(raw: Any) -> Optional[list[dict[str, Any]]]:
    if raw is None:
        return None
    if not isinstance(raw, list):
        return None
    out: list[dict[str, Any]] = []
    for poly in raw:
        if not isinstance(poly, dict):
            continue
        ext = [(float(p[0]), float(p[1])) for p in (poly.get("exterior") or []) if len(p) >= 2]
        holes = [
            [(float(p[0]), float(p[1])) for p in hole if len(p) >= 2]
            for hole in (poly.get("holes") or [])
        ]
        out.append({"exterior": ext, "holes": holes})
    return out


def _deserialize_geodata(raw_list: list[dict[str, Any]]) -> list[Any]:
    import mup_library_catalog as mlc

    out: list[mlc.GeoCatalogEntry] = []
    for d in raw_list:
        out.append(
            mlc.GeoCatalogEntry(
                id=str(d["id"]),
                title=str(d["title"]),
                nature=int(d["nature"]),
                kind=str(d.get("kind") or "unknown"),
                epsg=int(d.get("epsg", 0)),
                description=str(d.get("description") or ""),
                file_id=str(d.get("file_id") or ""),
                file_name=str(d.get("file_name") or ""),
                file_path=str(d.get("file_path") or ""),
                ogc_stream_id=str(d.get("ogc_stream_id") or ""),
                idogc=str(d.get("idogc") or ""),
                bounds_wgs84=_restore_bounds(d.get("bounds_wgs84")),
                footprint_wgs84=_restore_footprint(d.get("footprint_wgs84")),
                size=int(d.get("size", 0)),
                owner_id=str(d.get("owner_id") or ""),
                owner_login=str(d.get("owner_login") or ""),
                access_level=int(d.get("access_level", -1)),
                creation_date=str(d.get("creation_date") or ""),
                ref_count=int(d.get("ref_count", 0)),
            )
        )
    return out


def _deserialize_turbines(raw_list: list[dict[str, Any]]) -> list[Any]:
    import mup_library_catalog as mlc

    out: list[mlc.TurbineCatalogEntry] = []
    for d in raw_list:
        versions: list[mtl.TurbineVersion] = []
        for vd in d.get("versions") or []:
            versions.append(
                mtl.TurbineVersion(
                    name=str(vd.get("name") or ""),
                    id=str(vd.get("id") or ""),
                    type=int(vd.get("type", 0)),
                    curve_rows=int(vd.get("curve_rows", 0)),
                    thrust_rows=int(vd.get("thrust_rows", 0)),
                    densities=[float(x) for x in (vd.get("densities") or [])],
                    has_curve_rows=bool(vd.get("has_curve_rows", False)),
                    has_version_row=bool(vd.get("has_version_row", False)),
                )
            )
        out.append(
            mlc.TurbineCatalogEntry(
                id=str(d["id"]),
                name=str(d["name"]),
                turbine_model=str(d.get("turbine_model") or ""),
                country=str(d.get("country") or ""),
                description=str(d.get("description") or ""),
                power_coll_id=str(d.get("power_coll_id") or ""),
                thrust_coll_id=str(d.get("thrust_coll_id") or ""),
                rotor_diameter=d.get("rotor_diameter"),
                rated_power_mw=d.get("rated_power_mw"),
                cut_in_speed=d.get("cut_in_speed"),
                cut_out_speed=d.get("cut_out_speed"),
                rated_wind_speed=d.get("rated_wind_speed"),
                hub_heights=[float(h) for h in (d.get("hub_heights") or [])],
                owner_id=str(d.get("owner_id") or ""),
                owner_login=str(d.get("owner_login") or ""),
                access_level=int(d.get("access_level", -1)),
                creation_date=str(d.get("creation_date") or ""),
                versions=versions,
                ref_count=int(d.get("ref_count", 0)),
            )
        )
    return out


def _deserialize_stats(raw: dict[str, Any], db: str) -> Any:
    import mup_library_catalog as mlc

    return mlc.CatalogStatistics(
        db=str(raw.get("db") or db),
        weather_count=int(raw.get("weather_count", 0)),
        weather_complete_count=int(raw.get("weather_complete_count", 0)),
        weather_unreferenced_count=int(raw.get("weather_unreferenced_count", 0)),
        terrain_count=int(raw.get("terrain_count", 0)),
        roughness_count=int(raw.get("roughness_count", 0)),
        geo_with_footprint_count=int(raw.get("geo_with_footprint_count", 0)),
        geo_unreferenced_count=int(raw.get("geo_unreferenced_count", 0)),
        geo_total_bytes=int(raw.get("geo_total_bytes", 0)),
        turbine_count=int(raw.get("turbine_count", 0)),
        turbine_version_count=int(raw.get("turbine_version_count", 0)),
        turbine_with_curves_count=int(raw.get("turbine_with_curves_count", 0)),
        turbine_unreferenced_count=int(raw.get("turbine_unreferenced_count", 0)),
        orphan_file_count=raw.get("orphan_file_count"),
    )


def load_catalog_cache_any(db: str) -> Optional[dict[str, Any]]:
    """无条件读取本地资料库缓存（不要求先联网校验指纹，用于 stale-while-revalidate 秒开首屏）。"""
    db_name = _text(db)
    if not db_name:
        return None
    data = _read_json_safe(catalog_cache_path(db_name))
    if not data:
        return None
    if data.get("schema_version") != SCHEMA_VERSION:
        return None
    if _text(data.get("db")).casefold() != db_name.casefold():
        return None
    try:
        entries = data["entries"]
        weather = _deserialize_weather(entries["weather"])
        geodata = _deserialize_geodata(entries["geodata"])
        turbines = _deserialize_turbines(entries["turbines"])
        stats = _deserialize_stats(data["stats"], db_name)
    except Exception:  # noqa: BLE001
        return None
    return {
        "weather": weather,
        "geodata": geodata,
        "turbines": turbines,
        "statistics": stats,
        "tables": data.get("tables") if isinstance(data.get("tables"), dict) else {},
        "updated_at": str(data.get("updated_at") or ""),
    }


def load_catalog_cache(
    db: str,
    *,
    fingerprint: Optional[dict[str, dict[str, Any]]],
) -> Optional[dict[str, Any]]:
    """读取并校验资料库目录缓存；指纹缺失或不一致均返回 ``None``。"""
    if not fingerprint:
        return None
    cached = load_catalog_cache_any(db)
    if cached is None or cached.get("tables") != fingerprint:
        return None
    return cached


def save_catalog_cache(
    db: str,
    *,
    fingerprint: dict[str, dict[str, Any]],
    weather: list[Any],
    geodata: list[Any],
    turbines: list[Any],
    statistics: Any,
) -> Optional[Path]:
    """将资料库目录与统计写入 per-DB 本地原子缓存。"""
    db_name = _text(db)
    if not db_name or not fingerprint:
        return None
    payload = {
        "schema_version": SCHEMA_VERSION,
        "db": db_name,
        "db_hash": db_hash(db_name),
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "tables": fingerprint,
        "max_id": {tbl: info.get("max_id", "") for tbl, info in fingerprint.items()},
        "counts": {tbl: info.get("count", 0) for tbl, info in fingerprint.items()},
        "stats": statistics.to_dict(),
        "entries": {
            "weather": [item.to_dict() for item in weather],
            "geodata": [item.to_dict() for item in geodata],
            "turbines": [item.to_dict() for item in turbines],
        },
    }
    try:
        return _atomic_write_json(catalog_cache_path(db_name), payload)
    except Exception:  # noqa: BLE001
        return None


def update_catalog_cache_orphan_count(db: str, orphan_count: Optional[int]) -> bool:
    """异步统计出 ``orphan_file_count`` 后就地补写到既有缓存中。"""
    db_name = _text(db)
    if not db_name or orphan_count is None:
        return False
    path = catalog_cache_path(db_name)
    data = _read_json_safe(path)
    if not data or data.get("schema_version") != SCHEMA_VERSION:
        return False
    stats = data.get("stats")
    if not isinstance(stats, dict):
        return False
    stats["orphan_file_count"] = int(orphan_count)
    data["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    try:
        _atomic_write_json(path, data)
        return True
    except Exception:  # noqa: BLE001
        return False


def invalidate_catalog_cache(db: str) -> bool:
    """写路径完成后立即失效本地资料库缓存。"""
    db_name = _text(db)
    if not db_name:
        return False
    clear_fingerprint_cache(db_name, kind="catalog")
    return _invalidate_file(catalog_cache_path(db_name))


# ── 工程站点树缓存（不改 mpr.read_project_tree 解析语义） ─────────────────────


def load_project_tree_cache_any(db: str) -> Optional[dict[str, Any]]:
    """无条件读取本地工程站点树缓存（用于 stale-while-revalidate 秒开首屏）。"""
    db_name = _text(db)
    if not db_name:
        return None
    data = _read_json_safe(project_tree_cache_path(db_name))
    if not data:
        return None
    if data.get("schema_version") != SCHEMA_VERSION:
        return None
    if _text(data.get("db")).casefold() != db_name.casefold():
        return None
    tree = data.get("tree")
    if not isinstance(tree, dict) or "sites" not in tree:
        return None
    return {
        "tree": tree,
        "tables": data.get("tables") if isinstance(data.get("tables"), dict) else {},
        "updated_at": str(data.get("updated_at") or ""),
    }


def load_project_tree_cache(
    db: str,
    *,
    fingerprint: Optional[dict[str, dict[str, Any]]],
) -> Optional[dict[str, Any]]:
    """读取并校验工程站点树缓存；指纹缺失或不一致均返回 ``None``。"""
    if not fingerprint:
        return None
    cached = load_project_tree_cache_any(db)
    if cached is None or cached.get("tables") != fingerprint:
        return None
    return cached["tree"]


def save_project_tree_cache(
    db: str,
    *,
    fingerprint: dict[str, dict[str, Any]],
    tree_data: dict[str, Any],
) -> Optional[Path]:
    """将完整工程站点树写入 per-DB 本地原子缓存。"""
    db_name = _text(db)
    if not db_name or not fingerprint or not isinstance(tree_data, dict):
        return None
    if tree_data.get("partial"):
        return None
    payload = {
        "schema_version": SCHEMA_VERSION,
        "db": db_name,
        "db_hash": db_hash(db_name),
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "tables": fingerprint,
        "tree": tree_data,
    }
    try:
        return _atomic_write_json(project_tree_cache_path(db_name), payload)
    except Exception:  # noqa: BLE001
        return None


def invalidate_project_tree_cache(db: str) -> bool:
    """失效工程站点树本地缓存。"""
    db_name = _text(db)
    if not db_name:
        return False
    clear_fingerprint_cache(db_name, kind="project_tree")
    return _invalidate_file(project_tree_cache_path(db_name))


def read_project_tree_cached_ex(
    db: str,
    *,
    use_cache: bool = True,
    force_refresh: bool = False,
    stale_ok: bool = False,
) -> tuple[mw.ImportResult, bool, bool]:
    """带本地缓存与 stale-while-revalidate 语义的 ``mpr.read_project_tree`` 包装。

    返回 ``(ImportResult, from_cache, stale)``。
    """
    import mup_project_readback as mpr

    db_name = _text(db)
    if stale_ok and use_cache and not force_refresh and db_name:
        any_cached = load_project_tree_cache_any(db_name)
        if any_cached is not None:
            fp = probe_project_tree_fingerprint(db_name)
            is_stale = (fp is None) or (any_cached.get("tables") != fp)
            return (
                mw.ImportResult(
                    True,
                    mw.ImportCode.OK,
                    "工程站点树已命中本地缓存" + ("（待校验/需更新）" if is_stale else ""),
                    data=any_cached["tree"],
                ),
                True,
                is_stale,
            )

    fp = (
        probe_project_tree_fingerprint(db_name, ttl_seconds=0.0, force_refresh=force_refresh)
        if (use_cache and db_name)
        else None
    )
    if use_cache and not force_refresh and fp is not None:
        cached = load_project_tree_cache(db_name, fingerprint=fp)
        if cached is not None:
            return (
                mw.ImportResult(
                    True,
                    mw.ImportCode.OK,
                    "工程站点树已命中本地缓存",
                    data=cached,
                ),
                True,
                False,
            )
    res = mpr.read_project_tree(db_name)
    if use_cache and res.ok and isinstance(res.data, dict) and not res.data.get("partial"):
        if fp is None or force_refresh:
            fp = probe_project_tree_fingerprint(db_name, ttl_seconds=0.0, force_refresh=True)
        if fp is not None:
            save_project_tree_cache(db_name, fingerprint=fp, tree_data=res.data)
    return res, False, False


def read_project_tree_cached(
    db: str,
    *,
    use_cache: bool = True,
    force_refresh: bool = False,
) -> tuple[mw.ImportResult, bool]:
    """带本地缓存层的 ``mpr.read_project_tree`` 包装（不改原解析语义）。

    返回 ``(ImportResult, from_cache)``。
    """
    res, from_cache, _stale = read_project_tree_cached_ex(
        db,
        use_cache=use_cache,
        force_refresh=force_refresh,
        stale_ok=False,
    )
    return res, from_cache
