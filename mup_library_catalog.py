# -*- coding: utf-8 -*-
"""MUP 三大资料库（气象 / 地理信息 / 风机机型）统一目录、统计、引用检查与安全管理。

本模块严格基于 REA 对 MUP 托管程序集及本地数据库 Schema/外键的取证结果实现：
1. 只读查询、统计指标汇总、引用检查与曲线解码严格只发 `SELECT`；
2. 任何元信息更新与删除默认拒绝写入主库（仅当 `allow_prod=True` 时放行），
   并支持 `apply=False` 试运行，在产物目录落盘 `plan.json`、`apply.sql` 与 `rollback.sql`；
3. 删除操作强制执行 `fail-closed`：发现任何硬引用即拒绝删除，系统内置条目
   （`AccessLevel == 0`）禁止改名或删除，且绝不自动删除 Vault 磁盘文件。
"""

from __future__ import annotations

import concurrent.futures
import csv
import dataclasses
import datetime as dt
import json
from pathlib import Path
from typing import Any, Callable, Optional

import mup_dataset as mds
import mup_environment_library as mel
import mup_turbine_library as mtl
import mup_weather_import as mw
import wt_library_cache as wlc


# ── 数据结构 ──────────────────────────────────────────────────────────────────


@dataclasses.dataclass
class ReferenceItem:
    """一条库内引用/关联记录。`hard=True` 时拦截删除。"""

    source_type: str
    table: str
    record_id: str
    label: str
    site_name: str = ""
    hard: bool = True
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class WeatherCatalogEntry:
    """`dbo.Climatologies` 统一目录条目。"""

    id: str
    name: str
    discriminator: str = ""
    description: str = ""
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    ground_elevation: Optional[float] = None
    start_date: str = ""
    end_date: str = ""
    creation_date: str = ""
    owner_id: str = ""
    owner_login: str = ""
    access_level: int = -1
    height_count: int = 0
    heights: list[float] = dataclasses.field(default_factory=list)
    has_freq: bool = False
    has_ti: bool = False
    has_tisd: bool = False
    has_ts: bool = False
    has_lidar: bool = False
    ref_count: int = 0
    soft_ref_count: int = 0

    @property
    def is_complete(self) -> bool:
        return self.height_count > 0 and self.has_freq and self.has_ti

    @property
    def is_builtin(self) -> bool:
        return self.access_level == 0

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["is_complete"] = self.is_complete
        d["is_builtin"] = self.is_builtin
        return d


@dataclasses.dataclass
class GeoCatalogEntry:
    """`dbo.GeoData` 统一目录条目（地形 Nature=1 / 粗糙度 Nature=2）。"""

    id: str
    title: str
    nature: int
    kind: str  # "file" | "ogc" | "unknown"
    epsg: int = 0
    description: str = ""
    file_id: str = ""
    file_name: str = ""
    file_path: str = ""
    ogc_stream_id: str = ""
    idogc: str = ""
    bounds_wgs84: Optional[tuple[float, float, float, float]] = None
    footprint_wgs84: Optional[list[dict]] = None
    size: int = 0
    owner_id: str = ""
    owner_login: str = ""
    access_level: int = -1
    creation_date: str = ""
    ref_count: int = 0

    @property
    def nature_label(self) -> str:
        return mel.kind_label(self.nature) if self.nature in mel.KIND_LABEL else f"类型{self.nature}"

    @property
    def is_builtin(self) -> bool:
        return self.access_level == 0

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["nature_label"] = self.nature_label
        d["is_builtin"] = self.is_builtin
        return d


@dataclasses.dataclass
class TurbineCatalogEntry:
    """`dbo.WTType` 统一目录条目（含设计参数、轮毂高度列表、版本与引用计数）。"""

    id: str
    name: str
    turbine_model: str = ""
    country: str = ""
    description: str = ""
    power_coll_id: str = ""
    thrust_coll_id: str = ""
    rotor_diameter: Optional[float] = None
    rated_power_mw: Optional[float] = None
    cut_in_speed: Optional[float] = None
    cut_out_speed: Optional[float] = None
    rated_wind_speed: Optional[float] = None
    hub_heights: list[float] = dataclasses.field(default_factory=list)
    owner_id: str = ""
    owner_login: str = ""
    access_level: int = -1
    creation_date: str = ""
    versions: list[mtl.TurbineVersion] = dataclasses.field(default_factory=list)
    ref_count: int = 0

    @property
    def is_builtin(self) -> bool:
        return self.access_level == 0

    @property
    def usable_version_count(self) -> int:
        return sum(1 for v in self.versions if v.has_curves)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "turbine_model": self.turbine_model,
            "country": self.country,
            "description": self.description,
            "power_coll_id": self.power_coll_id,
            "thrust_coll_id": self.thrust_coll_id,
            "rotor_diameter": self.rotor_diameter,
            "rated_power_mw": self.rated_power_mw,
            "cut_in_speed": self.cut_in_speed,
            "cut_out_speed": self.cut_out_speed,
            "rated_wind_speed": self.rated_wind_speed,
            "hub_heights": list(self.hub_heights),
            "owner_id": self.owner_id,
            "owner_login": self.owner_login,
            "access_level": self.access_level,
            "creation_date": self.creation_date,
            "version_count": len(self.versions),
            "usable_version_count": self.usable_version_count,
            "versions": [v.to_dict() for v in self.versions],
            "ref_count": self.ref_count,
            "is_builtin": self.is_builtin,
        }


@dataclasses.dataclass
class CatalogStatistics:
    """三大资料库统计概览。"""

    db: str
    weather_count: int = 0
    weather_complete_count: int = 0
    weather_unreferenced_count: int = 0
    terrain_count: int = 0
    roughness_count: int = 0
    geo_with_footprint_count: int = 0
    geo_unreferenced_count: int = 0
    geo_total_bytes: int = 0
    turbine_count: int = 0
    turbine_version_count: int = 0
    turbine_with_curves_count: int = 0
    turbine_unreferenced_count: int = 0
    orphan_file_count: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class CatalogSnapshot:
    """三大资料库目录与统计概览快照（支持本地缓存标记）。"""

    db: str
    weather: list[WeatherCatalogEntry] = dataclasses.field(default_factory=list)
    geodata: list[GeoCatalogEntry] = dataclasses.field(default_factory=list)
    turbines: list[TurbineCatalogEntry] = dataclasses.field(default_factory=list)
    statistics: CatalogStatistics = dataclasses.field(default_factory=lambda: CatalogStatistics(db=""))
    from_cache: bool = False


@dataclasses.dataclass
class MutationResult:
    """安全更新或删除操作结果（支持 dry-run 与回滚产物）。"""

    ok: bool
    code: str
    message: str
    kind: str
    item_id: str
    apply: bool = False
    plan_dir: str = ""
    plan_json: str = ""
    apply_sql: str = ""
    rollback_sql: str = ""
    references: list[ReferenceItem] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["references"] = [r.to_dict() for r in self.references]
        return d


# ── 工具函数 ──────────────────────────────────────────────────────────────────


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


def _float_or(value: Any) -> Optional[float]:
    t = _text(value)
    if not t or t.upper() == "NULL":
        return None
    try:
        return float(t)
    except (TypeError, ValueError):
        return None


def _decode_text_token(tok: Any) -> Optional[str]:
    """hex 通道读回的真值（style 2 无 0x 前缀）；'NULL' 关键字 → None。"""
    text = str(tok if tok is not None else "").strip()
    if not text:
        return ""
    if text.upper() == "NULL":
        return None
    try:
        return bytes.fromhex(text).decode("utf-16-le")
    except (ValueError, UnicodeDecodeError):
        return text          # 非 hex 形状：保留原值，不猜


def _hex_text_expr(col: str) -> str:
    """代码页无关的 UTF-16LE hex 读回表达式，配合 `_decode_text_token` 使用。"""
    return (
        f"CASE WHEN {col} IS NULL THEN 'NULL' "
        f"ELSE CONVERT(varchar(max), CONVERT(varbinary(max), {col}), 2) END"
    )


# 指向 dbo.Files.Id 的全部外键（表, 列）。引用检查与删除守卫都从这里生成。
_FILES_REF_TABLES: tuple[tuple[str, str], ...] = (
    ("CFDInputFiles", "FileId"),
    ("CFDResultFiles", "FileId"),
    ("DataSource", "File_Id"),
    ("DocumentCollection_Files", "FileId"),
    ("EnvironmentData", "CorrespondenceFile_Id"),
    ("Files", "ParentFile_Id"),
    ("GeoData", "File_Id"),
    ("OPTWTLInputFiles", "File_Id"),
    ("OPTWTLResultFiles", "File_Id"),
    ("WRAnalysisInputFiles", "FileId"),
    ("WRAnalysisResultFiles", "FileId"),
    ("WTType", "Image_Id"),
)


def _owner_login_map(db: str) -> dict[str, str]:
    """一次查询 `Identities` 建立 OwnerId → Login 映射，避免 N+1。"""
    try:
        rows = mw._query_rows(
            db,
            "SELECT Id, {login} FROM dbo.Identities WHERE Discriminator='MUPUserObject';".format(
                login=mel.sql_text_expr("Login")
            ),
        )
    except Exception:  # noqa: BLE001 —— 归属映射失败时退化为空映射
        return {}
    out: dict[str, str] = {}
    for row in rows or []:
        if len(row) >= 2 and _text(row[0]):
            out[_text(row[0])] = _text(row[1])
    return out


# ── 气象目录与详情（只读） ───────────────────────────────────────────────────


def _weather_refs_sql() -> str:
    """生成气象硬/软引用一次聚合 CTE SQL。"""
    return (
        "WITH refs AS ("
        "  SELECT 'hard' AS rkind, Climatology_Id AS cid, COUNT(*) AS cnt "
        "  FROM dbo.WRAAnalysisClimatologyConfiguration "
        "  WHERE Climatology_Id IS NOT NULL GROUP BY Climatology_Id "
        "  UNION ALL "
        "  SELECT 'hard' AS rkind, ReferenceClimatology_Id AS cid, COUNT(*) AS cnt "
        "  FROM dbo.WRAAnalysis "
        "  WHERE ReferenceClimatology_Id IS NOT NULL GROUP BY ReferenceClimatology_Id "
        "  UNION ALL "
        "  SELECT 'hard' AS rkind, ExtremeWindReference_Id AS cid, COUNT(*) AS cnt "
        "  FROM dbo.WRAAnalysis "
        "  WHERE ExtremeWindReference_Id IS NOT NULL GROUP BY ExtremeWindReference_Id "
        "  UNION ALL "
        "  SELECT 'soft' AS rkind, c.Id AS cid, COUNT(e.Id) AS cnt "
        "  FROM dbo.Climatologies c "
        "  JOIN dbo.Elements e ON e.Label = c.Name "
        "  WHERE e.Discriminator LIKE '%Mast%' OR e.Discriminator LIKE '%Lidar%' "
        "  GROUP BY c.Id"
        ") "
        "SELECT rkind, cid, SUM(cnt) FROM refs GROUP BY rkind, cid;"
    )


def _parse_weather_refs(rows: list[list[str]]) -> tuple[dict[str, int], dict[str, int]]:
    """解析气象硬/软引用计数行。"""
    hard_counts: dict[str, int] = {}
    soft_counts: dict[str, int] = {}
    for row in rows or []:
        if len(row) >= 3 and _text(row[1]):
            rk = _text(row[0]).lower()
            cid = _text(row[1])
            cnt = _int_or(row[2], 0)
            if rk == "soft":
                soft_counts[cid] = cnt
            else:
                hard_counts[cid] = cnt
    return hard_counts, soft_counts


def _weather_ref_counts(db: str) -> tuple[dict[str, int], dict[str, int]]:
    """一次 CTE 聚合查询每条 Climatology 的硬引用次数与同名测风塔软引用次数。"""
    try:
        rows = mw._query_rows(db, _weather_refs_sql())
        return _parse_weather_refs(rows)
    except Exception:  # noqa: BLE001
        return {}, {}


def list_weather_catalog(db: str, *, include_refs: bool = True) -> list[WeatherCatalogEntry]:
    """扫描 `dbo.Climatologies` 目录并聚合高度层与矩阵完整率（只读，无 N+1，合批单子进程）。"""
    db_name = _text(db)
    if not db_name:
        raise ValueError("目标库不能为空")
    sql_main = (
        "SELECT c.Id, {name}, ISNULL(c.Discriminator,''), {desc}, "
        "c.Summary_Latitude, c.Summary_Longitude, c.GroundElevation, "
        "ISNULL(CONVERT(varchar(19), c.Summary_MeasurementPeriodBeginning, 120),''), "
        "ISNULL(CONVERT(varchar(19), c.Summary_MeasurementPeriodEnd, 120),''), "
        "ISNULL(CONVERT(varchar(19), c.CreationDate, 120),''), "
        "ISNULL(c.OwnerId,''), ISNULL(CAST(c.AccessLevel AS varchar(10)),'-1'), "
        "ISNULL(l.cnt, 0), {owner_login} "
        "FROM dbo.Climatologies c "
        "LEFT JOIN dbo.Identities i ON i.Id = c.OwnerId AND i.Discriminator = 'MUPUserObject' "
        "LEFT JOIN ("
        "  SELECT Climatology_Id, COUNT(*) AS cnt "
        "  FROM dbo.ClimatologyLidarCorrectionData GROUP BY Climatology_Id"
        ") l ON l.Climatology_Id = c.Id "
        "ORDER BY {name}, c.Id;"
    ).format(
        name=mel.sql_text_expr("c.Name"),
        desc=mel.sql_text_expr("c.Summary_Description"),
        owner_login=mel.sql_text_expr("i.Login"),
    )
    sql_heights = (
        "WITH freq_h AS ("
        "  SELECT s.ClimatologyHeight_Id AS hid, COUNT(*) AS cnt "
        "  FROM dbo.ClimatologyStabilities s "
        "  JOIN dbo.ClimatologyFrequenciesContainers fc ON fc.ClimatologyStability_Id = s.Id "
        "  WHERE fc.PersistedOccurrencyMatrix IS NOT NULL "
        "  GROUP BY s.ClimatologyHeight_Id"
        "), "
        "ti_h AS ("
        "  SELECT ClimatologyHeight_Id AS hid, COUNT(*) AS cnt "
        "  FROM dbo.ClimatologyTurbulences GROUP BY ClimatologyHeight_Id"
        "), "
        "tisd_h AS ("
        "  SELECT ClimatologyHeight_Id AS hid, COUNT(*) AS cnt "
        "  FROM dbo.ClimatologyTurbulenceStandardDeviations GROUP BY ClimatologyHeight_Id"
        "), "
        "ts_h AS ("
        "  SELECT hid, COUNT(*) AS cnt FROM ("
        "    SELECT ClimatologyHeight_TimeSeries_Id AS hid FROM dbo.ClimatologyTimeSeries "
        "    WHERE ClimatologyHeight_TimeSeries_Id IS NOT NULL "
        "    UNION ALL "
        "    SELECT ClimatologyHeight_CorrectedTimeSeries_Id AS hid FROM dbo.ClimatologyTimeSeries "
        "    WHERE ClimatologyHeight_CorrectedTimeSeries_Id IS NOT NULL"
        "  ) u GROUP BY hid"
        ") "
        "SELECT h.Climatology_Id, h.Meter, "
        "ISNULL(f.cnt, 0), ISNULL(t.cnt, 0), ISNULL(td.cnt, 0), ISNULL(ts.cnt, 0) "
        "FROM dbo.ClimatologyHeights h "
        "LEFT JOIN freq_h f ON f.hid = h.Id "
        "LEFT JOIN ti_h t ON t.hid = h.Id "
        "LEFT JOIN tisd_h td ON td.hid = h.Id "
        "LEFT JOIN ts_h ts ON ts.hid = h.Id "
        "ORDER BY h.Climatology_Id, h.Meter;"
    )
    stmts = [sql_main, sql_heights] + ([_weather_refs_sql()] if include_refs else [])
    try:
        batch_rows = mw._query_rows_many(db_name, stmts)
        if len(batch_rows) != len(stmts):
            raise RuntimeError("批量返回结果集数量不符")
        rows = batch_rows[0] or []
        h_rows = batch_rows[1] or []
        hard_refs, soft_refs = _parse_weather_refs(batch_rows[2]) if include_refs else ({}, {})
    except Exception:  # noqa: BLE001 —— 批量失败回退逐条：主/高度致命，引用计数容忍为空
        rows = mw._query_rows(db_name, sql_main) or []
        h_rows = mw._query_rows(db_name, sql_heights) or []
        hard_refs, soft_refs = _weather_ref_counts(db_name) if include_refs else ({}, {})

    h_map: dict[str, dict[str, Any]] = {}
    for row in h_rows:
        row = list(row) + [""] * (6 - len(row))
        cid = _text(row[0])
        if not cid:
            continue
        info = h_map.setdefault(
            cid,
            {"heights": [], "has_freq": False, "has_ti": False, "has_tisd": False, "has_ts": False},
        )
        meter = _float_or(row[1])
        if meter is not None and meter not in info["heights"]:
            info["heights"].append(meter)
        if _int_or(row[2]) > 0:
            info["has_freq"] = True
        if _int_or(row[3]) > 0:
            info["has_ti"] = True
        if _int_or(row[4]) > 0:
            info["has_tisd"] = True
        if _int_or(row[5]) > 0:
            info["has_ts"] = True

    entries: list[WeatherCatalogEntry] = []
    for row in rows:
        row = list(row) + [""] * (14 - len(row))
        cid = _text(row[0])
        oid = _text(row[10])
        agg = h_map.get(cid) or {}
        heights = sorted(agg.get("heights") or [])
        entries.append(
            WeatherCatalogEntry(
                id=cid,
                name=_text(row[1]) or cid,
                discriminator=_text(row[2]),
                description=_text(row[3]),
                latitude=_float_or(row[4]),
                longitude=_float_or(row[5]),
                ground_elevation=_float_or(row[6]),
                start_date=_text(row[7]),
                end_date=_text(row[8]),
                creation_date=_text(row[9]),
                owner_id=oid,
                owner_login=_text(row[13]),
                access_level=_int_or(row[11], -1),
                height_count=len(heights),
                heights=heights,
                has_freq=bool(agg.get("has_freq")),
                has_ti=bool(agg.get("has_ti")),
                has_tisd=bool(agg.get("has_tisd")),
                has_ts=bool(agg.get("has_ts")),
                has_lidar=_int_or(row[12]) > 0,
                ref_count=hard_refs.get(cid, 0),
                soft_ref_count=soft_refs.get(cid, 0),
            )
        )
    return entries


def get_weather_detail(db: str, climatology_id: str) -> dict[str, Any]:
    """查询单个气象对象逐高度层的数据完备性矩阵及引用明细（只读，集合化 CTE）。"""
    cid = _text(climatology_id)
    if not cid:
        raise ValueError("climatology_id 不能为空")
    lit = mw._sql_literal(cid)
    sql = (
        "WITH stab_h AS ("
        "  SELECT s.ClimatologyHeight_Id AS hid, COUNT(*) AS cnt "
        "  FROM dbo.ClimatologyStabilities s "
        "  JOIN dbo.ClimatologyHeights h0 ON h0.Id = s.ClimatologyHeight_Id "
        f"  WHERE h0.Climatology_Id = {lit} "
        "  GROUP BY s.ClimatologyHeight_Id"
        "), "
        "freq_h AS ("
        "  SELECT s.ClimatologyHeight_Id AS hid, COUNT(*) AS cnt "
        "  FROM dbo.ClimatologyStabilities s "
        "  JOIN dbo.ClimatologyHeights h0 ON h0.Id = s.ClimatologyHeight_Id "
        "  JOIN dbo.ClimatologyFrequenciesContainers fc ON fc.ClimatologyStability_Id = s.Id "
        f"  WHERE h0.Climatology_Id = {lit} AND fc.PersistedOccurrencyMatrix IS NOT NULL "
        "  GROUP BY s.ClimatologyHeight_Id"
        "), "
        "ti_h AS ("
        "  SELECT t.ClimatologyHeight_Id AS hid, COUNT(*) AS cnt "
        "  FROM dbo.ClimatologyTurbulences t "
        "  JOIN dbo.ClimatologyHeights h0 ON h0.Id = t.ClimatologyHeight_Id "
        f"  WHERE h0.Climatology_Id = {lit} "
        "  GROUP BY t.ClimatologyHeight_Id"
        "), "
        "tisd_h AS ("
        "  SELECT td.ClimatologyHeight_Id AS hid, COUNT(*) AS cnt "
        "  FROM dbo.ClimatologyTurbulenceStandardDeviations td "
        "  JOIN dbo.ClimatologyHeights h0 ON h0.Id = td.ClimatologyHeight_Id "
        f"  WHERE h0.Climatology_Id = {lit} "
        "  GROUP BY td.ClimatologyHeight_Id"
        "), "
        "ts_h AS ("
        "  SELECT ts.ClimatologyHeight_TimeSeries_Id AS hid, COUNT(*) AS cnt "
        "  FROM dbo.ClimatologyTimeSeries ts "
        "  JOIN dbo.ClimatologyHeights h0 ON h0.Id = ts.ClimatologyHeight_TimeSeries_Id "
        f"  WHERE h0.Climatology_Id = {lit} "
        "  GROUP BY ts.ClimatologyHeight_TimeSeries_Id"
        "), "
        "cts_h AS ("
        "  SELECT ts.ClimatologyHeight_CorrectedTimeSeries_Id AS hid, COUNT(*) AS cnt "
        "  FROM dbo.ClimatologyTimeSeries ts "
        "  JOIN dbo.ClimatologyHeights h0 ON h0.Id = ts.ClimatologyHeight_CorrectedTimeSeries_Id "
        f"  WHERE h0.Climatology_Id = {lit} "
        "  GROUP BY ts.ClimatologyHeight_CorrectedTimeSeries_Id"
        ") "
        "SELECT h.Id, h.Meter, ISNULL(h.Discriminator,''), "
        "ISNULL(st.cnt, 0), ISNULL(fq.cnt, 0), ISNULL(ti.cnt, 0), "
        "ISNULL(td.cnt, 0), ISNULL(ts.cnt, 0), ISNULL(cts.cnt, 0), "
        "{cname} "
        "FROM dbo.ClimatologyHeights h "
        # LEFT JOIN：历史库若残留悬挂 Climatology_Id，旧实现仍会列出高度行；
        # 内连接会把它们整片吞掉（codebuddy 复审 P2-1）。
        "LEFT JOIN dbo.Climatologies c ON c.Id = h.Climatology_Id "
        "LEFT JOIN stab_h st ON st.hid = h.Id "
        "LEFT JOIN freq_h fq ON fq.hid = h.Id "
        "LEFT JOIN ti_h ti ON ti.hid = h.Id "
        "LEFT JOIN tisd_h td ON td.hid = h.Id "
        "LEFT JOIN ts_h ts ON ts.hid = h.Id "
        "LEFT JOIN cts_h cts ON cts.hid = h.Id "
        f"WHERE h.Climatology_Id = {lit} "
        "ORDER BY h.Meter;"
    ).format(cname=mel.sql_text_expr("c.Name"))
    rows = mw._query_rows(db, sql) or []
    heights: list[dict[str, Any]] = []
    cname = ""
    for row in rows:
        row = list(row) + [""] * (10 - len(row))
        if not cname and _text(row[9]):
            cname = _text(row[9])
        heights.append(
            {
                "id": _text(row[0]),
                "meter": _float_or(row[1]),
                "discriminator": _text(row[2]),
                "stability_count": _int_or(row[3]),
                "freq_count": _int_or(row[4]),
                "ti_count": _int_or(row[5]),
                "tisd_count": _int_or(row[6]),
                "ts_count": _int_or(row[7]),
                "corrected_ts_count": _int_or(row[8]),
            }
        )
    if not heights:
        name_rows = mw._query_rows(
            db,
            f"SELECT TOP 1 {mel.sql_text_expr('Name')} FROM dbo.Climatologies WHERE Id={lit};",
        )
        cname = _text(name_rows[0][0]) if name_rows and name_rows[0] else ""
    refs = check_weather_references(db, cid, climatology_name=cname)
    return {"id": cid, "name": cname, "heights": heights, "references": refs}


# ── 地理信息目录（只读，复用 mup_environment_library） ───────────────────────


def _geodata_refs_sql() -> str:
    """生成地理 File_Id / OGCStream_Id 一次聚合 CTE SQL。"""
    return (
        "WITH refs AS ("
        "  SELECT 'file' AS rkind, File_Id AS rid, COUNT(*) AS cnt FROM dbo.DataSource WHERE File_Id IS NOT NULL GROUP BY File_Id "
        "  UNION ALL "
        "  SELECT 'file' AS rkind, CorrespondenceFile_Id AS rid, COUNT(*) AS cnt FROM dbo.EnvironmentData WHERE CorrespondenceFile_Id IS NOT NULL GROUP BY CorrespondenceFile_Id "
        "  UNION ALL "
        "  SELECT 'file' AS rkind, FileId AS rid, COUNT(*) AS cnt FROM dbo.CFDInputFiles GROUP BY FileId "
        "  UNION ALL "
        "  SELECT 'file' AS rkind, FileId AS rid, COUNT(*) AS cnt FROM dbo.CFDResultFiles GROUP BY FileId "
        "  UNION ALL "
        "  SELECT 'file' AS rkind, FileId AS rid, COUNT(*) AS cnt FROM dbo.WRAnalysisInputFiles GROUP BY FileId "
        "  UNION ALL "
        "  SELECT 'file' AS rkind, FileId AS rid, COUNT(*) AS cnt FROM dbo.WRAnalysisResultFiles GROUP BY FileId "
        "  UNION ALL "
        "  SELECT 'file' AS rkind, File_Id AS rid, COUNT(*) AS cnt FROM dbo.OPTWTLInputFiles GROUP BY File_Id "
        "  UNION ALL "
        "  SELECT 'file' AS rkind, File_Id AS rid, COUNT(*) AS cnt FROM dbo.OPTWTLResultFiles GROUP BY File_Id "
        "  UNION ALL "
        "  SELECT 'file' AS rkind, ParentFile_Id AS rid, COUNT(*) AS cnt FROM dbo.Files WHERE ParentFile_Id IS NOT NULL GROUP BY ParentFile_Id "
        "  UNION ALL "
        "  SELECT 'stream' AS rkind, TopographyStream_Id AS rid, COUNT(*) AS cnt FROM dbo.DataSource WHERE TopographyStream_Id IS NOT NULL GROUP BY TopographyStream_Id"
        ") "
        "SELECT rkind, rid, SUM(cnt) FROM refs GROUP BY rkind, rid;"
    )


def _parse_geodata_refs(rows: list[list[str]]) -> tuple[dict[str, int], dict[str, int]]:
    """解析地理引用计数行。"""
    file_refs: dict[str, int] = {}
    stream_refs: dict[str, int] = {}
    for row in rows or []:
        if len(row) >= 3 and _text(row[1]):
            rk = _text(row[0]).lower()
            rid = _text(row[1])
            cnt = _int_or(row[2], 0)
            if rk == "stream":
                stream_refs[rid] = cnt
            else:
                file_refs[rid] = cnt
    return file_refs, stream_refs


def _geodata_ref_counts(db: str) -> tuple[dict[str, int], dict[str, int]]:
    """一次 CTE 汇总 File_Id 与 OGCStream_Id 被站点/计算表引用的次数（不含当前 GeoData 行本身）。"""
    try:
        rows = mw._query_rows(db, _geodata_refs_sql())
        return _parse_geodata_refs(rows)
    except Exception:  # noqa: BLE001
        return {}, {}


def list_geodata_catalog(
    db: str,
    nature: Optional[int] = None,
    *,
    include_refs: bool = True,
) -> list[GeoCatalogEntry]:
    """扫描 `dbo.GeoData` 地形与粗糙度目录（单次 SQL 取全部分类并在 Python 分组）。"""
    db_name = _text(db)
    if not db_name:
        raise ValueError("目标库不能为空")
    if nature is not None and int(nature) not in mel.KIND_LABEL:
        raise mel.LibraryError(mw.ImportCode.INPUT, f"未知资料类别编号 {nature}")

    natures = [int(nature)] if nature is not None else sorted(mel.KIND_LABEL.keys())
    nature_list = ",".join(str(n) for n in natures)
    sql = (
        "SELECT g.Id, {title}, ISNULL(CAST(g.Nature AS varchar(10)),''), "
        "{file_name}, ISNULL(CAST(g.FileExtension AS varchar(10)),''), "
        "ISNULL(CAST(g.Epsg AS varchar(20)),'0'), ISNULL(g.Discriminator,''), "
        "ISNULL(g.File_Id,''), ISNULL(g.OGCStream_Id,''), "
        "{path}, {file_display}, ISNULL(f.Discriminator,''), "
        "{idogc}, {ogc_display}, "
        "ISNULL(CAST(g.Size AS varchar(30)),'0'), {footprint}, "
        "ISNULL(g.OwnerId,''), ISNULL(CAST(g.AccessLevel AS varchar(10)),'-1'), "
        "ISNULL(CONVERT(varchar(19), g.CreationDate, 120),''), {desc}, {owner_login} "
        "FROM dbo.GeoData g "
        "LEFT JOIN dbo.Files f ON f.Id = g.File_Id "
        "LEFT JOIN dbo.OgcStream o ON o.Id = g.OGCStream_Id "
        "LEFT JOIN dbo.Identities i ON i.Id = g.OwnerId AND i.Discriminator = 'MUPUserObject' "
        f"WHERE g.Nature IN ({nature_list}) "
        "ORDER BY g.Nature, g.Title, g.Id;"
    ).format(
        title=mel.sql_text_expr("g.Title"),
        file_name=mel.sql_text_expr("g.FileName"),
        path=mel.sql_text_expr("f.Path"),
        file_display=mel.sql_text_expr("f.DisplayName"),
        idogc=mel.sql_text_expr("o.IdOgcData"),
        ogc_display=mel.sql_text_expr("o.DisplayName"),
        footprint=mel.sql_text_expr("g.FootprintJSON"),
        desc=mel.sql_text_expr("g.Description"),
        owner_login=mel.sql_text_expr("i.Login"),
    )
    if include_refs:
        try:
            batch_rows = mw._query_rows_many(db_name, [sql, _geodata_refs_sql()])
            if len(batch_rows) != 2:
                raise RuntimeError("批量返回结果集数量不符")
            rows = batch_rows[0] or []
            file_refs, stream_refs = _parse_geodata_refs(batch_rows[1])
        except Exception:  # noqa: BLE001 —— 批量失败回退逐条：主查询致命，引用计数容忍
            try:
                rows = mw._query_rows(db_name, sql) or []
            except Exception as exc:  # noqa: BLE001
                raise mel.LibraryError(mw.ImportCode.DB_GUARD, f"无法读取 {db_name}.dbo.GeoData: {exc}") from exc
            file_refs, stream_refs = _geodata_ref_counts(db_name)
    else:
        try:
            rows = mw._query_rows(db_name, sql) or []
        except Exception as exc:  # noqa: BLE001
            raise mel.LibraryError(mw.ImportCode.DB_GUARD, f"无法读取 {db_name}.dbo.GeoData: {exc}") from exc
        file_refs, stream_refs = {}, {}

    grouped: dict[int, list[GeoCatalogEntry]] = {nat: [] for nat in natures}
    for row in rows:
        row = list(row) + [""] * (21 - len(row))
        gid = _text(row[0])
        if not gid:
            continue
        nat = _int_or(row[2], natures[0])
        file_id = _text(row[7])
        stream_id = _text(row[8])
        if stream_id:
            kind = "ogc"
        elif file_id:
            kind = "file"
        else:
            kind = "unknown"
        raw_footprint = row[15]
        bounds = mel.parse_wgs84_bounds(raw_footprint)
        footprint = mel.parse_wgs84_footprint(raw_footprint)
        rc = 0
        if file_id:
            rc += file_refs.get(file_id, 0)
        if stream_id:
            rc += stream_refs.get(stream_id, 0)
        entry = GeoCatalogEntry(
            id=gid,
            title=_text(row[1]) or _text(row[3]) or gid,
            nature=nat,
            kind=kind,
            epsg=_int_or(row[5], 0),
            description=_text(row[19]),
            file_id=file_id,
            file_name=_text(row[3]),
            file_path=_text(row[9]),
            ogc_stream_id=stream_id,
            idogc=_text(row[12]),
            bounds_wgs84=bounds,
            footprint_wgs84=footprint,
            size=_int_or(row[14], 0),
            owner_id=_text(row[16]),
            owner_login=_text(row[20]),
            access_level=_int_or(row[17], -1),
            creation_date=_text(row[18]),
            ref_count=rc,
        )
        grouped.setdefault(nat, []).append(entry)

    out: list[GeoCatalogEntry] = []
    for nat in natures:
        out.extend(grouped.get(nat) or [])
    return out


# ── 风机机型目录与曲线解码（只读，复用 mup_turbine_library） ────────────────


def _parse_turbine_meta(rows: list[list[str]]) -> dict[str, dict[str, Any]]:
    meta_map: dict[str, dict[str, Any]] = {}
    for row in rows or []:
        row = list(row) + [""] * (10 - len(row))
        if _text(row[0]):
            meta_map[_text(row[0])] = {
                "country": _text(row[1]),
                "owner_id": _text(row[2]),
                "access_level": _int_or(row[3], -1),
                "creation_date": _text(row[4]),
                "hub_coll_id": _text(row[5]),
                "cut_in": _float_or(row[6]),
                "cut_out": _float_or(row[7]),
                "rated_ws": _float_or(row[8]),
                "owner_login": _text(row[9]),
            }
    return meta_map


def _parse_turbine_hubs(rows: list[list[str]]) -> dict[str, list[float]]:
    hubs_by_coll: dict[str, list[float]] = {}
    for row in rows or []:
        if len(row) >= 2 and _text(row[0]):
            val = _float_or(row[1])
            if val is not None:
                lst = hubs_by_coll.setdefault(_text(row[0]), [])
                if val not in lst:
                    lst.append(val)
    return hubs_by_coll


def _parse_turbine_refs(rows: list[list[str]]) -> dict[str, int]:
    ref_counts: dict[str, int] = {}
    for row in rows or []:
        if len(row) >= 2 and _text(row[0]):
            ref_counts[_text(row[0])] = _int_or(row[1], 0)
    return ref_counts


def list_turbine_catalog(db: str, *, include_refs: bool = True) -> list[TurbineCatalogEntry]:
    """扫描 `dbo.WTType` 机型库（复用 `mup_turbine_library.scan` 并合批补充设计/轮毂/引用统计）。"""
    db_name = _text(db)
    if not db_name:
        raise ValueError("目标库不能为空")
    res = mtl.scan(db_name)
    if not res.ok:
        raise RuntimeError(res.message)
    base_entries: list[mtl.TurbineEntry] = list((res.data or {}).get("entries") or [])

    sql_meta = (
        "SELECT t.Id, {country}, ISNULL(t.OwnerId,''), "
        "ISNULL(CAST(t.AccessLevel AS varchar(10)),'-1'), "
        "ISNULL(CONVERT(varchar(19), t.CreationDate, 120),''), "
        "ISNULL(t.WTTypeHubCollection_Id,''), d.CutInSpeed, d.CutOutSpeed, d.RatedWindSpeed, "
        "{owner_login} "
        "FROM dbo.WTType t "
        "LEFT JOIN dbo.WTTypeDesign d ON d.Id = t.Design_Id "
        "LEFT JOIN dbo.Identities i ON i.Id = t.OwnerId AND i.Discriminator = 'MUPUserObject';"
    ).format(
        country=mel.sql_text_expr("t.Country"),
        owner_login=mel.sql_text_expr("i.Login"),
    )
    sql_hubs = (
        "SELECT COALESCE(WTTypeHubCollection_Id, DefaultWTTypeHubCollection_Id, ''), Height "
        "FROM dbo.WTTypeHub WHERE WTTypeHubCollection_Id IS NOT NULL "
        "OR DefaultWTTypeHubCollection_Id IS NOT NULL ORDER BY Height;"
    )
    sql_refs = (
        "WITH refs AS ("
        "  SELECT WindTurbineTypeId AS wt_id, COUNT(*) AS cnt FROM dbo.WRAWTType "
        "  WHERE WindTurbineTypeId IS NOT NULL GROUP BY WindTurbineTypeId "
        "  UNION ALL "
        "  SELECT WindTurbineTypeId AS wt_id, COUNT(*) AS cnt FROM dbo.OPTWTLWTType "
        "  WHERE WindTurbineTypeId IS NOT NULL GROUP BY WindTurbineTypeId"
        ") "
        "SELECT wt_id, SUM(cnt) FROM refs GROUP BY wt_id;"
    )

    meta_map: dict[str, dict[str, Any]] = {}
    hubs_by_coll: dict[str, list[float]] = {}
    ref_counts: dict[str, int] = {}

    stmts = [sql_meta, sql_hubs] + ([sql_refs] if include_refs else [])
    batch_ok = False
    try:
        batch_rows = mw._query_rows_many(db_name, stmts)
        if len(batch_rows) == len(stmts):
            meta_map = _parse_turbine_meta(batch_rows[0])
            hubs_by_coll = _parse_turbine_hubs(batch_rows[1])
            if include_refs:
                ref_counts = _parse_turbine_refs(batch_rows[2])
            batch_ok = True
    except Exception:  # noqa: BLE001 —— 批量失败回退三个独立容忍查询
        pass

    if not batch_ok:
        try:
            meta_map = _parse_turbine_meta(mw._query_rows(db_name, sql_meta))
        except Exception:  # noqa: BLE001
            pass

        try:
            hubs_by_coll = _parse_turbine_hubs(mw._query_rows(db_name, sql_hubs))
        except Exception:  # noqa: BLE001
            pass

        if include_refs:
            try:
                ref_counts = _parse_turbine_refs(mw._query_rows(db_name, sql_refs))
            except Exception:  # noqa: BLE001
                pass

    out: list[TurbineCatalogEntry] = []
    for item in base_entries:
        meta = meta_map.get(item.id) or {}
        oid = meta.get("owner_id", "")
        hub_coll = meta.get("hub_coll_id", "")
        out.append(
            TurbineCatalogEntry(
                id=item.id,
                name=item.name,
                turbine_model=item.turbine_model,
                country=meta.get("country", ""),
                description=item.description,
                power_coll_id=item.power_coll_id,
                thrust_coll_id=item.thrust_coll_id,
                rotor_diameter=item.rotor_diameter,
                rated_power_mw=item.rated_power_mw,
                cut_in_speed=meta.get("cut_in"),
                cut_out_speed=meta.get("cut_out"),
                rated_wind_speed=meta.get("rated_ws"),
                hub_heights=sorted(hubs_by_coll.get(hub_coll) or []),
                owner_id=oid,
                owner_login=meta.get("owner_login", ""),
                access_level=meta.get("access_level", -1),
                creation_date=meta.get("creation_date", ""),
                versions=list(item.versions),
                ref_count=ref_counts.get(item.id, 0),
            )
        )
    return out


def get_turbine_curve_series(
    db: str,
    wt_type_id: str,
    *,
    version_name: str = "",
) -> list[dict[str, Any]]:
    """读取并解码指定机型的功率曲线（MW → kW）与推力系数曲线（Ct）。

    使用 `read_sized_rows` + `hex_length_reason` 完整取回 `WTTypeCurve.PersistedValues`
    NRBF 二进制流，并委托 `mup_dataset.read_dataset` 解码坐标点 `(wind_speed, value)`。
    """
    tid = _text(wt_type_id)
    if not tid:
        raise ValueError("wt_type_id 不能为空")
    coll_rows = mw._query_rows(
        db,
        "SELECT ISNULL(PowerCurves_Id,''), ISNULL(ThrustCurves_Id,'') "
        f"FROM dbo.WTType WHERE Id = {mw._sql_literal(tid)};",
    )
    if not coll_rows:
        return []
    power_coll = _text(coll_rows[0][0])
    thrust_coll = _text(coll_rows[0][1]) if len(coll_rows[0]) > 1 else ""
    targets: list[tuple[str, str]] = []
    if power_coll:
        targets.append(("power", power_coll))
    if thrust_coll:
        targets.append(("thrust", thrust_coll))
    if not targets:
        return []

    coll_in = ",".join(mw._sql_literal(cid) for _, cid in targets)
    ver_filter = f" AND Version = {mw._sql_text(version_name)}" if _text(version_name) else ""
    meta_sql = (
        "SELECT Id, WTTypeCurveCollection_Id, {ver}, "
        "ISNULL(CONVERT(varchar(40), CAST(AirDensity AS decimal(18,6))), ''), "
        "ISNULL(CONVERT(varchar(40), CAST(TurbulenceIntensity AS decimal(18,6))), ''), "
        "ISNULL(Discriminator,''), "
        "CASE WHEN PersistedValues IS NULL THEN -1 ELSE DATALENGTH(PersistedValues) END "
        f"FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN ({coll_in}){ver_filter} "
        "ORDER BY Version, AirDensity, TurbulenceIntensity, Id;"
    ).format(ver=mel.sql_text_expr("Version"))
    meta_rows = mw._query_rows(db, meta_sql) or []
    if not meta_rows:
        return []

    max_len = max(_int_or(r[6] if len(r) > 6 else -1, -1) for r in meta_rows)
    if max_len <= 0:
        return []

    # sqlcmd -y 上限 8000（约 3996 字节/列），超过时按 3500 字节分片读取再拼回完整二进制。
    chunk_bytes = 3500
    hex_by_id: dict[str, str] = {}
    if max_len <= chunk_bytes:
        probe_sql = (
            "SELECT ISNULL(MAX(DATALENGTH(PersistedValues)), 0) "
            f"FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN ({coll_in}){ver_filter};"
        )
        var_width = mw.var_column_width(db, probe_sql)
        hex_rows = mw.read_sized_rows(
            db,
            "SELECT Id, ISNULL(CONVERT(varchar(max), PersistedValues, 2), '') "
            f"FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN ({coll_in}){ver_filter};",
            var_width=var_width,
        ) or []
        for hr in hex_rows:
            if len(hr) >= 2 and _text(hr[0]):
                hex_by_id[_text(hr[0])] = _text(hr[1])
    else:
        for offset in range(1, max_len + 1, chunk_bytes):
            chunk_rows = mw.read_sized_rows(
                db,
                "SELECT Id, ISNULL(CONVERT(varchar(max), SUBSTRING(PersistedValues, "
                f"{offset}, {chunk_bytes}), 2), '') "
                f"FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN ({coll_in}){ver_filter} "
                f"AND PersistedValues IS NOT NULL AND DATALENGTH(PersistedValues) >= {offset};",
                var_width=chunk_bytes * 2 + 16,
            ) or []
            for cr in chunk_rows:
                if len(cr) >= 2 and _text(cr[0]):
                    hex_by_id[_text(cr[0])] = hex_by_id.get(_text(cr[0]), "") + _text(cr[1])

    mode_by_coll = {cid: mode for mode, cid in targets}
    series: list[dict[str, Any]] = []
    for row in meta_rows:
        row = list(row) + [""] * (7 - len(row))
        curve_id = _text(row[0])
        cid = _text(row[1])
        mode = mode_by_coll.get(cid, "power")
        hex_str = hex_by_id.get(curve_id, "")
        reason = mw.hex_length_reason(hex_str, row[6])
        if reason is not None or not hex_str:
            continue
        try:
            blob = bytes.fromhex(hex_str)
            dataset = mds.read_dataset(blob)
        except Exception:  # noqa: BLE001 —— 单条坏曲线跳过不阻断其它曲线展示
            continue
        points: list[tuple[float, float]] = []
        for r in dataset.rows:
            if len(r) < 2:
                continue
            ws = float(r[0])
            val = float(r[1])
            if mode == "power":
                val = val * 1000.0  # 库内 MW -> 展示 kW
            points.append((ws, val))
        points.sort(key=lambda pt: pt[0])
        series.append(
            {
                "curve_id": curve_id,
                "mode": mode,
                "version": _text(row[2]),
                "air_density": _float_or(row[3]),
                "turbulence_intensity": _float_or(row[4]),
                "discriminator": _text(row[5]),
                "points": points,
            }
        )
    return series


# ── 统计汇总（只读） ──────────────────────────────────────────────────────────


def _count_orphan_files(db: str) -> Optional[int]:
    """按 REA `MTDManagementCommand.MTDDbStatistics` 模式只读统计未引用 Files 数。"""
    sql = (
        "SELECT COUNT(*) FROM dbo.Files f "
        "WHERE NOT EXISTS (SELECT 1 FROM dbo.GeoData g WHERE g.File_Id = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.DataSource ds WHERE ds.File_Id = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.EnvironmentData ed WHERE ed.CorrespondenceFile_Id = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.CFDInputFiles ci WHERE ci.FileId = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.CFDResultFiles cr WHERE cr.FileId = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.WRAnalysisInputFiles wi WHERE wi.FileId = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.WRAnalysisResultFiles wr WHERE wr.FileId = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.OPTWTLInputFiles oi WHERE oi.File_Id = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.OPTWTLResultFiles orf WHERE orf.File_Id = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.DocumentCollection_Files dcf WHERE dcf.FileId = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.WTType wt WHERE wt.Image_Id = f.Id) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.Files child WHERE child.ParentFile_Id = f.Id) "
        "AND f.ClimatologyTimeSeries_Id IS NULL "
        "AND f.ClimatoMultiMesoAssociation_File_Id IS NULL "
        "AND f.ClimatoMultiMesoData_File_Id IS NULL;"
    )
    try:
        rows = mw._query_rows(db, sql)
        return _int_or(rows[0][0], 0) if rows and rows[0] else 0
    except Exception:  # noqa: BLE001
        return None


def count_orphan_files(db: str) -> Optional[int]:
    """只读统计库内未被任何外键引用的孤立 Files 记录数，并按需补写缓存。"""
    db_name = _text(db)
    if not db_name:
        return None
    cnt = _count_orphan_files(db_name)
    if cnt is not None:
        wlc.update_catalog_cache_orphan_count(db_name, cnt)
    return cnt


def compute_catalog_statistics(
    db: str,
    *,
    weather: Optional[list[WeatherCatalogEntry]] = None,
    geodata: Optional[list[GeoCatalogEntry]] = None,
    turbines: Optional[list[TurbineCatalogEntry]] = None,
    include_orphan_files: bool = True,
) -> CatalogStatistics:
    """汇总三大资料库的数量、完整率、未引用数及总体积（只读）。"""
    w_list = weather if weather is not None else list_weather_catalog(db)
    g_list = geodata if geodata is not None else list_geodata_catalog(db)
    t_list = turbines if turbines is not None else list_turbine_catalog(db)

    return CatalogStatistics(
        db=_text(db),
        weather_count=len(w_list),
        weather_complete_count=sum(1 for w in w_list if w.is_complete),
        weather_unreferenced_count=sum(1 for w in w_list if w.ref_count == 0 and not w.is_builtin),
        terrain_count=sum(1 for g in g_list if g.nature == mel.NATURE_TERRAIN),
        roughness_count=sum(1 for g in g_list if g.nature == mel.NATURE_ROUGHNESS),
        geo_with_footprint_count=sum(1 for g in g_list if g.bounds_wgs84 is not None),
        geo_unreferenced_count=sum(1 for g in g_list if g.ref_count == 0 and not g.is_builtin),
        geo_total_bytes=sum(max(0, g.size) for g in g_list),
        turbine_count=len(t_list),
        turbine_version_count=sum(len(t.versions) for t in t_list),
        turbine_with_curves_count=sum(1 for t in t_list if t.usable_version_count > 0),
        turbine_unreferenced_count=sum(1 for t in t_list if t.ref_count == 0 and not t.is_builtin),
        orphan_file_count=_count_orphan_files(db) if include_orphan_files else None,
    )


def load_catalog_snapshot(
    db: str,
    *,
    use_cache: bool = True,
    include_orphan_files: bool = False,
    include_refs: bool = True,
    force_refresh: bool = False,
    progress: Optional[Callable[[str], None]] = None,
) -> CatalogSnapshot:
    """加载三大资料库目录与统计快照（支持本地缓存校验 + 3 路并发扫描）。

    - ``use_cache=True`` 且指纹匹配时直接返回缓存（默认 300s TTL 内复用指纹，过期则实时探测最新），跳过全量聚合；
    - 缓存未命中或 ``force_refresh=True`` 时绕过指纹 TTL，在
      ``ThreadPoolExecutor(max_workers=3)`` 中并行执行气象 / 地理 / 机型目录扫描
      （``mup_sql.run_sql_many`` 合批减少子进程数）；
    - ``include_orphan_files`` 默认 ``False``，不阻塞首屏；
    - ``progress`` 可选回调：每完成一路目录扫描时触发一次状态文本通知。
    """
    db_name = _text(db)
    if not db_name:
        raise ValueError("目标库不能为空")

    fp = (
        wlc.probe_catalog_fingerprint(db_name)
        if (use_cache and include_refs and not force_refresh)
        else None
    )
    if use_cache and include_refs and not force_refresh and fp is not None:
        cached = wlc.load_catalog_cache(db_name, fingerprint=fp)
        if cached is not None:
            stats = cached["statistics"]
            if include_orphan_files and stats.orphan_file_count is None:
                stats.orphan_file_count = _count_orphan_files(db_name)
                if stats.orphan_file_count is not None:
                    wlc.update_catalog_cache_orphan_count(db_name, stats.orphan_file_count)
            return CatalogSnapshot(
                db=db_name,
                weather=cached["weather"],
                geodata=cached["geodata"],
                turbines=cached["turbines"],
                statistics=stats,
                from_cache=True,
            )

    def _emit(msg: str) -> None:
        if progress is not None:
            try:
                progress(msg)
            except Exception:  # noqa: BLE001
                pass

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        fut_w = pool.submit(list_weather_catalog, db_name, include_refs=include_refs)
        fut_g = pool.submit(list_geodata_catalog, db_name, include_refs=include_refs)
        fut_t = pool.submit(list_turbine_catalog, db_name, include_refs=include_refs)
        labels = {
            fut_w: "气象",
            fut_g: "地理信息",
            fut_t: "风机机型",
        }
        results: dict[concurrent.futures.Future, Any] = {}
        done_count = 0
        for fut in concurrent.futures.as_completed((fut_w, fut_g, fut_t)):
            results[fut] = fut.result()
            done_count += 1
            _emit(f"正在读取 {db_name} 资料库：已完成{labels[fut]}目录（{done_count}/3）…")
        weather = results[fut_w]
        geodata = results[fut_g]
        turbines = results[fut_t]

    stats = compute_catalog_statistics(
        db_name,
        weather=weather,
        geodata=geodata,
        turbines=turbines,
        include_orphan_files=include_orphan_files,
    )

    if use_cache and include_refs:
        if fp is None or force_refresh:
            fp = wlc.probe_catalog_fingerprint(db_name, force_refresh=True)
        if fp is not None:
            wlc.save_catalog_cache(
                db_name,
                fingerprint=fp,
                weather=weather,
                geodata=geodata,
                turbines=turbines,
                statistics=stats,
            )

    return CatalogSnapshot(
        db=db_name,
        weather=weather,
        geodata=geodata,
        turbines=turbines,
        statistics=stats,
        from_cache=False,
    )


# ── 引用追踪（`IsUsed` 只读检查） ──────────────────────────────────────────────


def check_weather_references(
    db: str,
    climatology_id: str,
    climatology_name: str = "",
) -> list[ReferenceItem]:
    """检查气象条目的全部硬引用（WRA 综合配置/参考气象）及软引用（同名测风塔）。"""
    cid = _text(climatology_id)
    if not cid:
        return []
    lit = mw._sql_literal(cid)
    refs: list[ReferenceItem] = []

    rows_cfg = mw._query_rows(
        db,
        "SELECT DISTINCT w.Id, {wname}, ISNULL(s.Name,'') "
        "FROM dbo.WRAAnalysisClimatologyConfiguration cfg "
        "LEFT JOIN dbo.WRAAnalysis_ClimatologyConfiguration lk ON lk.WRAAnalysisClimatologyConfiguration_Id = cfg.Id "
        "LEFT JOIN dbo.WRAAnalysis w ON w.Id = lk.WRAAnalysis_Id "
        "LEFT JOIN dbo.Elements e ON e.Id = cfg.Element_Id "
        "LEFT JOIN dbo.Sites s ON s.Id = e.Parent_Id "
        f"WHERE cfg.Climatology_Id = {lit};".format(wname=mel.sql_text_expr("w.Name")),
    ) or []
    for row in rows_cfg:
        row = list(row) + [""] * (3 - len(row))
        refs.append(
            ReferenceItem(
                source_type="wra_config",
                table="WRAAnalysisClimatologyConfiguration",
                record_id=_text(row[0]) or cid,
                label=_text(row[1]) or "(未命名综合)",
                site_name=_text(row[2]),
                hard=True,
                note="综合计算气参配置引用",
            )
        )

    rows_ref = mw._query_rows(
        db,
        "SELECT w.Id, {wname} FROM dbo.WRAAnalysis w "
        f"WHERE w.ReferenceClimatology_Id = {lit} OR w.ExtremeWindReference_Id = {lit};".format(
            wname=mel.sql_text_expr("w.Name")
        ),
    ) or []
    for row in rows_ref:
        row = list(row) + [""] * (2 - len(row))
        refs.append(
            ReferenceItem(
                source_type="wra_reference",
                table="WRAAnalysis",
                record_id=_text(row[0]),
                label=_text(row[1]) or "(综合分析)",
                hard=True,
                note="综合分析主参考/极限风速参考气象",
            )
        )

    cname = _text(climatology_name)
    if cname:
        rows_mast = mw._query_rows(
            db,
            "SELECT e.Id, {elabel}, ISNULL(s.Name,'') "
            "FROM dbo.Elements e LEFT JOIN dbo.Sites s ON s.Id = e.Parent_Id "
            f"WHERE e.Label = {mw._sql_text(cname)} "
            "AND (e.Discriminator LIKE '%Mast%' OR e.Discriminator LIKE '%Lidar%');".format(
                elabel=mel.sql_text_expr("e.Label")
            ),
        ) or []
        for row in rows_mast:
            row = list(row) + [""] * (3 - len(row))
            refs.append(
                ReferenceItem(
                    source_type="site_mast_name",
                    table="Elements",
                    record_id=_text(row[0]),
                    label=_text(row[1]),
                    site_name=_text(row[2]),
                    hard=False,
                    note="同名测风塔/激光雷达（MUP 按名称匹配）",
                )
            )
    return refs


def check_geodata_references(db: str, geodata_id: str) -> list[ReferenceItem]:
    """复刻 `MTDGeoDataService.IsUsedGeoData` + `IMTDFileUsageService` 的全外键引用排查。"""
    gid = _text(geodata_id)
    if not gid:
        return []
    grows = mw._query_rows(
        db,
        f"SELECT TOP 1 ISNULL(File_Id,''), ISNULL(OGCStream_Id,'') FROM dbo.GeoData WHERE Id={mw._sql_literal(gid)};",
    ) or []
    if not grows:
        return []
    fid = _text(grows[0][0])
    sid = _text(grows[0][1]) if len(grows[0]) > 1 else ""
    refs: list[ReferenceItem] = []

    if fid:
        flit = mw._sql_literal(fid)
        ds_rows = mw._query_rows(
            db,
            "SELECT ds.Id, ISNULL(ed.Discriminator,''), ISNULL(s.Name,'') "
            "FROM dbo.DataSource ds "
            "LEFT JOIN dbo.EnvironmentData ed ON ed.Id = ds.EnvironmentData_Id "
            "LEFT JOIN dbo.Sites s ON s.Id = ed.Parent_Id "
            f"WHERE ds.File_Id = {flit};",
        ) or []
        for row in ds_rows:
            row = list(row) + [""] * (3 - len(row))
            refs.append(
                ReferenceItem(
                    source_type="datasource",
                    table="DataSource",
                    record_id=_text(row[0]),
                    label=_text(row[1]) or "环境挂载数据源",
                    site_name=_text(row[2]),
                    hard=True,
                    note="站点地理环境数据源引用 File_Id",
                )
            )

        for tbl, col, stype, desc in (
            ("EnvironmentData", "CorrespondenceFile_Id", "env_file", "粗糙度编码对照表文件"),
            ("CFDInputFiles", "FileId", "cfd_file", "CFD 输入文件"),
            ("CFDResultFiles", "FileId", "cfd_file", "CFD 结果文件"),
            ("WRAnalysisInputFiles", "FileId", "wra_file", "WRA 输入文件"),
            ("WRAnalysisResultFiles", "FileId", "wra_file", "WRA 结果文件"),
            ("OPTWTLInputFiles", "File_Id", "opt_file", "OPT 输入文件"),
            ("OPTWTLResultFiles", "File_Id", "opt_file", "OPT 结果文件"),
            ("DocumentCollection_Files", "FileId", "doc_file", "文档集合链接"),
            ("Files", "ParentFile_Id", "parent_file", "其它 Files 行的父文件"),
        ):
            rlist = mw._query_rows(db, f"SELECT COUNT(*) FROM dbo.{tbl} WHERE {col} = {flit};") or []
            cnt = _int_or(rlist[0][0], 0) if rlist and rlist[0] else 0
            if cnt > 0:
                refs.append(
                    ReferenceItem(
                        source_type=stype,
                        table=tbl,
                        record_id=fid,
                        label=f"{tbl} ({cnt} 条)",
                        hard=True,
                        note=desc,
                    )
                )

        wt_img_rows = mw._query_rows(
            db,
            f"SELECT Id, {_hex_text_expr('Name')} FROM dbo.WTType WHERE Image_Id = {flit};",
        ) or []
        for row in wt_img_rows:
            row = list(row) + [""] * (2 - len(row))
            wt_id = _text(row[0])
            wt_name = _decode_text_token(row[1]) or ""
            refs.append(
                ReferenceItem(
                    source_type="turbine_image",
                    table="WTType",
                    record_id=wt_id,
                    label=wt_name or wt_id,
                    hard=True,
                    note="风机机型图片",
                )
            )

        other_g = mw._query_rows(
            db,
            f"SELECT Id, {mel.sql_text_expr('Title')} FROM dbo.GeoData WHERE File_Id = {flit} AND Id <> {mw._sql_literal(gid)};",
        ) or []
        for row in other_g:
            row = list(row) + [""] * (2 - len(row))
            refs.append(
                ReferenceItem(
                    source_type="shared_file",
                    table="GeoData",
                    record_id=_text(row[0]),
                    label=_text(row[1]) or _text(row[0]),
                    hard=True,
                    note="其它 GeoData 条目共用同一 Files 行",
                )
            )

    if sid:
        slit = mw._sql_literal(sid)
        s_ds = mw._query_rows(
            db,
            "SELECT ds.Id, ISNULL(s.Name,'') FROM dbo.DataSource ds "
            "LEFT JOIN dbo.EnvironmentData ed ON ed.Id = ds.EnvironmentData_Id "
            "LEFT JOIN dbo.Sites s ON s.Id = ed.Parent_Id "
            f"WHERE ds.TopographyStream_Id = {slit};",
        ) or []
        for row in s_ds:
            row = list(row) + [""] * (2 - len(row))
            refs.append(
                ReferenceItem(
                    source_type="datasource",
                    table="DataSource",
                    record_id=_text(row[0]),
                    label="OGC 在线地形流",
                    site_name=_text(row[1]),
                    hard=True,
                    note="站点引用 TopographyStream_Id",
                )
            )

        other_s = mw._query_rows(
            db,
            f"SELECT Id, {_hex_text_expr('Title')} FROM dbo.GeoData WHERE OGCStream_Id = {slit} AND Id <> {mw._sql_literal(gid)};",
        ) or []
        for row in other_s:
            row = list(row) + [""] * (2 - len(row))
            og_id = _text(row[0])
            og_title = _decode_text_token(row[1]) or ""
            refs.append(
                ReferenceItem(
                    source_type="shared_stream",
                    table="GeoData",
                    record_id=og_id,
                    label=og_title or og_id,
                    hard=True,
                    note="其它地理条目共用同一在线流",
                )
            )

    return refs


def check_turbine_references(db: str, wt_type_id: str) -> list[ReferenceItem]:
    """检查风机机型是否被 `WRAWTType`（综合计算快照）或 `OPTWTLWTType` 引用（含共享集合软引用）。"""
    tid = _text(wt_type_id)
    if not tid:
        return []
    lit = mw._sql_literal(tid)
    refs: list[ReferenceItem] = []

    wra_rows = mw._query_rows(
        db,
        "SELECT r.Id, ISNULL(r.Version,''), {wname} "
        "FROM dbo.WRAWTType r LEFT JOIN dbo.WRAAnalysis w ON w.Id = r.WRAAnalysis_Id "
        f"WHERE r.WindTurbineTypeId = {lit};".format(wname=mel.sql_text_expr("w.Name")),
    ) or []
    for row in wra_rows:
        row = list(row) + [""] * (3 - len(row))
        refs.append(
            ReferenceItem(
                source_type="wra_turbine",
                table="WRAWTType",
                record_id=_text(row[0]),
                label=f"{_text(row[2]) or '(综合)'} [版本:{_text(row[1])}]",
                hard=True,
                note="综合计算机型快照引用",
            )
        )

    opt_rows = mw._query_rows(
        db,
        f"SELECT Id, ISNULL(Name,''), ISNULL(Version,'') FROM dbo.OPTWTLWTType WHERE WindTurbineTypeId = {lit};",
    ) or []
    for row in opt_rows:
        row = list(row) + [""] * (3 - len(row))
        refs.append(
            ReferenceItem(
                source_type="opt_turbine",
                table="OPTWTLWTType",
                record_id=_text(row[0]),
                label=f"{_text(row[1]) or '(优化布置)'} [版本:{_text(row[2])}]",
                hard=True,
                note="微观选址优化机型快照引用",
            )
        )

    coll_rows = mw._query_rows(
        db,
        "SELECT TOP 1 "
        "ISNULL(PowerCurves_Id,''), ISNULL(ThrustCurves_Id,''), ISNULL(Design_Id,''), "
        "ISNULL(WTTypeHubCollection_Id,''), ISNULL(Certification_Id,''), "
        "ISNULL(NoisesFrequencyCurves_Id,''), ISNULL(NoisesWindSpeedCurves_Id,'') "
        f"FROM dbo.WTType WHERE Id = {lit};",
    ) or []
    if coll_rows:
        c = list(coll_rows[0]) + [""] * (7 - len(coll_rows[0]))
        pcoll, tcoll, design_id, hcoll, cert_id, nfreq_id, nws_id = [_text(x) for x in c[:7]]
        shared_checks: list[tuple[str, str, str, str, str]] = []
        for cid in dict.fromkeys(x for x in (pcoll, tcoll, nfreq_id, nws_id) if x):
            clit = mw._sql_literal(cid)
            shared_checks.append(("WRAWTType", f"(PowerCurves_Id = {clit} OR ThrustCurves_Id = {clit})", "wra_shared_curves", cid, "曲线集合"))
            shared_checks.append(("OPTWTLWTType", f"(PowerCurves_Id = {clit} OR ThrustCurves_Id = {clit})", "opt_shared_curves", cid, "曲线集合"))
        if design_id:
            dlit = mw._sql_literal(design_id)
            shared_checks.append(("WRAWTType", f"Design_Id = {dlit}", "wra_shared_design", design_id, "设计集合"))
            shared_checks.append(("OPTWTLWTType", f"Design_Id = {dlit}", "opt_shared_design", design_id, "设计集合"))
        if hcoll:
            hlit = mw._sql_literal(hcoll)
            shared_checks.append(("OPTWTLWTType", f"WTTypeHubCollection_Id = {hlit}", "opt_shared_hub", hcoll, "轮毂集合"))
        if cert_id:
            clit = mw._sql_literal(cert_id)
            shared_checks.append(("WRAWTType", f"Certification_Id = {clit}", "wra_shared_cert", cert_id, "认证集合"))

        for tbl, pred, stype, cid, kind_label in shared_checks:
            cnt_rows = mw._query_rows(
                db,
                f"SELECT COUNT(*) FROM dbo.{tbl} WHERE {pred} AND ISNULL(WindTurbineTypeId, '') <> {lit};",
            ) or []
            cnt = _int_or(cnt_rows[0][0], 0) if cnt_rows and cnt_rows[0] else 0
            if cnt > 0:
                refs.append(
                    ReferenceItem(
                        source_type=stype,
                        table=tbl,
                        record_id=cid,
                        label=f"{kind_label} {cid} ({cnt} 条)",
                        hard=False,
                        note=f"共享集合仍被 {cnt} 个其它快照使用，删除时保留不删",
                    )
                )

    return refs


def check_references(
    db: str,
    kind: str,
    item_id: str,
    item_name: str = "",
) -> list[ReferenceItem]:
    """按资料大类统一分派引用排查。"""
    k = _text(kind).lower()
    if k == "weather":
        return check_weather_references(db, item_id, climatology_name=item_name)
    if k == "geodata":
        return check_geodata_references(db, item_id)
    if k == "turbine":
        return check_turbine_references(db, item_id)
    raise ValueError(f"不支持的资料类别: {kind!r}")


# ── 安全写前护栏与产物落盘 ────────────────────────────────────────────────────


def _write_audit_artifacts(
    out_dir: Optional[Path | str],
    prefix: str,
    plan_payload: dict[str, Any],
    apply_sql: str,
    rollback_sql: str,
) -> tuple[str, str, str, str]:
    base = Path(out_dir) if out_dir else Path.cwd() / "04-WT输出" / "catalog_audit"
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    plan_dir = base / f"{prefix}_{stamp}"
    plan_dir.mkdir(parents=True, exist_ok=True)
    pj = plan_dir / "plan.json"
    asql = plan_dir / "apply.sql"
    rsql = plan_dir / "rollback.sql"
    pj.write_text(json.dumps(plan_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    asql.write_text(apply_sql, encoding="utf-8")
    rsql.write_text(rollback_sql, encoding="utf-8")
    return str(plan_dir), str(pj), str(asql), str(rsql)


_TX_PREFIX = "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"


def _check_prod_guard(db: str, allow_prod: bool) -> Optional[str]:
    if mw.is_prod_db(db) and not allow_prod:
        return f"拒绝写入受保护主库 {db!r}：请先切换到副本库，或显式开启允许写入主库并完成名称确认。"
    if not mw.is_prod_db(db) and not mw.apply_ok(db):
        return (f"目标库 {db!r} 不在写入允许列表：只允许主库（需显式授权 + 名称确认）"
                f"或 _verify/_test/_sandbox 结尾的副本库。")
    return None


# ── 安全元信息编辑 / 重命名 ───────────────────────────────────────────────────


_EDITABLE_META: dict[str, dict[str, Any]] = {
    "weather": {
        "table": "Climatologies",
        "name_col": "Name",
        "fields": {
            "name": ("Name", "text"),
            "description": ("Summary_Description", "text"),
            "ground_elevation": ("GroundElevation", "float"),
            "latitude": ("Summary_Latitude", "float"),
            "longitude": ("Summary_Longitude", "float"),
        },
    },
    "geodata": {
        "table": "GeoData",
        "name_col": "Title",
        "fields": {
            "title": ("Title", "text"),
            "name": ("Title", "text"),
            "description": ("Description", "text"),
        },
    },
    "turbine": {
        "table": "WTType",
        "name_col": "Name",
        "fields": {
            "name": ("Name", "text"),
            "turbine_model": ("TurbineModel", "text"),
            "country": ("Country", "text"),
            "description": ("Description", "text"),
        },
    },
}


def rename_or_update_metadata(
    db: str,
    kind: str,
    item_id: str,
    updates: dict[str, Any],
    *,
    apply: bool = False,
    allow_prod: bool = False,
    out_dir: Optional[Path | str] = None,
) -> MutationResult:
    """安全更新资料条目的名称或备注等轻量元数据（支持 dry-run 与回滚 SQL）。"""
    db_name = _text(db)
    k = _text(kind).lower()
    iid = _text(item_id)
    if k not in _EDITABLE_META:
        return MutationResult(False, "INPUT", f"未知资料大类: {kind!r}", k, iid, apply=apply)
    if not db_name or not iid:
        return MutationResult(False, "INPUT", "库名与对象 ID 均不能为空", k, iid, apply=apply)

    guard_msg = _check_prod_guard(db_name, allow_prod)
    if guard_msg and apply:
        return MutationResult(False, "DB_GUARD", guard_msg, k, iid, apply=apply)

    cfg = _EDITABLE_META[k]
    table = cfg["table"]
    name_col = cfg["name_col"]
    fmap = cfg["fields"]

    mapped: dict[str, tuple[str, Any]] = {}
    for key, val in (updates or {}).items():
        if key not in fmap:
            return MutationResult(False, "INPUT", f"字段 {key!r} 不在允许编辑的白名单内", k, iid, apply=apply)
        col, dtype = fmap[key]
        if dtype == "text":
            s = "" if val is None else str(val).strip()
            if "\x00" in s:
                return MutationResult(False, "INPUT", "文本字段不能含 NUL 字符", k, iid, apply=apply)
            if col == name_col and not s:
                return MutationResult(False, "INPUT", "名称/标题不能为空", k, iid, apply=apply)
            mapped[col] = ("text", s)
        else:
            num = _float_or(val)
            if num is None and _text(val) != "":
                return MutationResult(False, "INPUT", f"字段 {key!r} 需要数值: {val!r}", k, iid, apply=apply)
            mapped[col] = ("float", num)

    if not mapped:
        return MutationResult(False, "INPUT", "未提供任何要修改的字段", k, iid, apply=apply)

    cols_to_read = ["Id", "ISNULL(CAST(AccessLevel AS varchar(10)),'-1')"]
    extra_cols = sorted(set(mapped.keys()) | ({"Nature"} if k == "geodata" else set()))
    text_cols: set[str] = set()
    for col in extra_cols:
        is_text = (col != "Nature" and fmap.get(
            next((fk for fk, (fc, _) in fmap.items() if fc == col), ""), (col, "text"))[1] == "text")
        if is_text:
            text_cols.add(col)
            cols_to_read.append(
                f"CASE WHEN {col} IS NULL THEN 'NULL' "
                f"ELSE CONVERT(varchar(max), CONVERT(varbinary(max), {col}), 2) END")
        else:
            cols_to_read.append(col)

    cur_rows = mw._query_rows(
        db_name,
        f"SELECT TOP 1 {', '.join(cols_to_read)} FROM dbo.{table} WHERE Id = {mw._sql_literal(iid)};",
    ) or []
    if not cur_rows:
        return MutationResult(False, "NOT_FOUND", f"{db_name}.dbo.{table} 中不存在 Id={iid}", k, iid, apply=apply)

    cur_row = list(cur_rows[0]) + [""] * (len(cols_to_read) - len(cur_rows[0]))
    acc = _int_or(cur_row[1], -1)
    if acc == 0:
        return MutationResult(
            False, "READONLY",
            "该条目为系统内置公共样本（AccessLevel=0），按安全规范禁止修改或删除。",
            k, iid, apply=apply,
        )

    old_vals = {
        col: (_decode_text_token(cur_row[2 + idx]) if col in text_cols else cur_row[2 + idx])
        for idx, col in enumerate(extra_cols)
    }

    # 改名唯一性检查
    if name_col in mapped:
        new_name = mapped[name_col][1]
        dup_where = f"{name_col} = {mw._sql_text(new_name)} AND Id <> {mw._sql_literal(iid)}"
        if k == "geodata":
            dup_where += f" AND Nature = {_int_or(old_vals.get('Nature'), 1)}"
        dup = mw._query_rows(db_name, f"SELECT TOP 1 Id FROM dbo.{table} WHERE {dup_where};") or []
        if dup:
            return MutationResult(
                False, "DUPLICATE",
                f"{db_name}.dbo.{table} 已存在同名条目 {new_name!r}，无法重命名。",
                k, iid, apply=apply,
            )

    set_parts: list[str] = []
    rollback_parts: list[str] = []
    for col, (dtype, new_val) in mapped.items():
        if dtype == "text":
            set_parts.append(f"{col} = {mw._sql_text(new_val)}")
            old_val = old_vals.get(col)
            rollback_parts.append(f"{col} = {mw._sql_text(old_val)}")
        else:
            set_parts.append(f"{col} = {'NULL' if new_val is None else repr(float(new_val))}")
            old_num = _float_or(old_vals.get(col))
            rollback_parts.append(f"{col} = {'NULL' if old_num is None else repr(float(old_num))}")

    if k in ("weather", "turbine"):
        set_parts.append("ModificationDate = GETUTCDATE()")

    apply_sql = (
        f"{_TX_PREFIX}"
        f"UPDATE dbo.{table} SET {', '.join(set_parts)} WHERE Id = {mw._sql_literal(iid)};\n"
        "COMMIT;\n"
    )
    rollback_sql = (
        f"{_TX_PREFIX}"
        f"UPDATE dbo.{table} SET {', '.join(rollback_parts)} WHERE Id = {mw._sql_literal(iid)};\n"
        "COMMIT;\n"
    )
    plan_payload = {
        "action": "update_metadata",
        "db": db_name,
        "kind": k,
        "table": table,
        "item_id": iid,
        "old_values": old_vals,
        "new_values": {col: val for col, (_, val) in mapped.items()},
        "apply": apply,
    }
    pdir, pj, asql, rsql = _write_audit_artifacts(out_dir, f"edit_{k}", plan_payload, apply_sql, rollback_sql)

    if not apply:
        msg = f"[试运行] 已生成元数据修改计划与回滚 SQL（{table}.Id={iid}）"
        if guard_msg:
            msg += f"；提示：{guard_msg}"
        return MutationResult(
            True, "DRY_RUN", msg, k, iid, apply=False,
            plan_dir=pdir, plan_json=pj, apply_sql=asql, rollback_sql=rsql,
        )

    ok, out, err = mw._run_sql(db_name, apply_sql)
    if not ok:
        return MutationResult(
            False, "SQL_ERROR", f"执行元数据更新失败: {err or out}",
            k, iid, apply=True, plan_dir=pdir, plan_json=pj, apply_sql=asql, rollback_sql=rsql,
        )
    wlc.invalidate_catalog_cache(db_name)
    return MutationResult(
        True, "OK", f"已更新 {db_name}.dbo.{table}（Id={iid}）元信息",
        k, iid, apply=True, plan_dir=pdir, plan_json=pj, apply_sql=asql, rollback_sql=rsql,
    )


# ── 安全删除（有引用绝对拒绝） ────────────────────────────────────────────────


def _build_weather_delete_sql(db: str, cid: str) -> str:
    lit = mw._sql_literal(cid)
    return (
        _TX_PREFIX
        + f"DELETE f FROM dbo.Files f "
        f"INNER JOIN dbo.ClimatologyTimeSeries ts ON f.ClimatologyTimeSeries_Id = ts.Id "
        f"INNER JOIN dbo.ClimatologyHeights h ON (ts.ClimatologyHeight_TimeSeries_Id = h.Id OR ts.ClimatologyHeight_CorrectedTimeSeries_Id = h.Id) "
        f"WHERE h.Climatology_Id = {lit};\n"
        f"DELETE f FROM dbo.Files f INNER JOIN dbo.ClimatologyHeights h ON (f.ClimatoMultiMesoAssociation_File_Id = h.Id OR f.ClimatoMultiMesoData_File_Id = h.Id) "
        f"WHERE h.Climatology_Id = {lit};\n"
        f"DELETE fc FROM dbo.ClimatologyFrequenciesContainers fc "
        f"INNER JOIN dbo.ClimatologyStabilities s ON fc.ClimatologyStability_Id = s.Id "
        f"INNER JOIN dbo.ClimatologyHeights h ON s.ClimatologyHeight_Id = h.Id "
        f"WHERE h.Climatology_Id = {lit};\n"
        f"DELETE t FROM dbo.ClimatologyTurbulences t INNER JOIN dbo.ClimatologyHeights h ON t.ClimatologyHeight_Id = h.Id "
        f"WHERE h.Climatology_Id = {lit};\n"
        f"DELETE td FROM dbo.ClimatologyTurbulenceStandardDeviations td INNER JOIN dbo.ClimatologyHeights h ON td.ClimatologyHeight_Id = h.Id "
        f"WHERE h.Climatology_Id = {lit};\n"
        f"DELETE ts FROM dbo.ClimatologyTimeSeries ts INNER JOIN dbo.ClimatologyHeights h "
        f"ON (ts.ClimatologyHeight_TimeSeries_Id = h.Id OR ts.ClimatologyHeight_CorrectedTimeSeries_Id = h.Id) "
        f"WHERE h.Climatology_Id = {lit};\n"
        f"DELETE FROM dbo.ClimatologyLidarCorrectionData WHERE Climatology_Id = {lit};\n"
        f"DELETE FROM dbo.ClimatologyStabilities WHERE ClimatologyHeight_Id IN (SELECT Id FROM dbo.ClimatologyHeights WHERE Climatology_Id = {lit});\n"
        f"DELETE FROM dbo.ClimatologyHeights WHERE Climatology_Id = {lit};\n"
        f"DELETE FROM dbo.Climatologies WHERE Id = {lit};\n"
        "COMMIT;\n"
    )


def _build_files_delete_sql(
    file_id: str,
    *,
    exclude_table: str = "",
    exclude_id: str = "",
) -> str:
    """生成带全外键 NOT EXISTS 守卫的 `dbo.Files` 删除语句。"""
    flit = mw._sql_literal(file_id)
    xlit = mw._sql_literal(exclude_id) if exclude_id else ""
    ordered = sorted(_FILES_REF_TABLES, key=lambda item: (0 if item[0] == exclude_table else 1))
    clauses: list[str] = []
    for tbl, col in ordered:
        if tbl == exclude_table and xlit:
            clauses.append(f"NOT EXISTS (SELECT 1 FROM dbo.{tbl} WHERE {col} = {flit} AND Id <> {xlit})")
        else:
            clauses.append(f"NOT EXISTS (SELECT 1 FROM dbo.{tbl} WHERE {col} = {flit})")
    return "IF " + " AND ".join(clauses) + f" DELETE FROM dbo.Files WHERE Id = {flit};"


def _build_geodata_delete_sql(db: str, gid: str, file_id: str) -> str:
    glit = mw._sql_literal(gid)
    lines = [_TX_PREFIX.rstrip("\n"), f"DELETE FROM dbo.GeoData WHERE Id = {glit};"]
    if file_id:
        # 仅在没有任何其它 GeoData / 业务表引用该 Files 行时清理孤立 Files 记录
        lines.append(_build_files_delete_sql(file_id, exclude_table="GeoData", exclude_id=gid))
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def _build_turbine_delete_sql(
    tid: str, design_id: str, pcoll: str, tcoll: str, hcoll: str,
    cert_id: str = "", doc_id: str = "", image_id: str = "",
    nfreq_id: str = "", nws_id: str = "",
) -> str:
    # 删序与 mup_turbine_import.py 写者回滚同口径（版本→产能→主表→曲线→设计→认证→轮毂→文档集合→图片）；改动需同步该回滚
    lit = mw._sql_literal(tid)
    lines = [
        _TX_PREFIX.rstrip("\n"),
        f"DELETE FROM dbo.WTTypeVersion WHERE WTType_Id = {lit};",
        f"DELETE FROM dbo.WTTypeManufacturerProductivity WHERE WTType_Id = {lit};",
        f"DELETE FROM dbo.WTTypeFactoryProductivity WHERE WTType_Id = {lit};",
        f"DELETE FROM dbo.WTType WHERE Id = {lit};",
    ]
    for cid in dict.fromkeys(c for c in (pcoll, tcoll, nfreq_id, nws_id) if c):
        clit = mw._sql_literal(cid)
        lines.append(
            f"IF NOT EXISTS (SELECT 1 FROM dbo.WTType WHERE PowerCurves_Id = {clit} "
            f"OR ThrustCurves_Id = {clit} OR NoisesFrequencyCurves_Id = {clit} "
            f"OR NoisesWindSpeedCurves_Id = {clit}) "
            f"AND NOT EXISTS (SELECT 1 FROM dbo.WRAWTType WHERE PowerCurves_Id = {clit} OR ThrustCurves_Id = {clit}) "
            f"AND NOT EXISTS (SELECT 1 FROM dbo.OPTWTLWTType WHERE PowerCurves_Id = {clit} OR ThrustCurves_Id = {clit}) "
            f"BEGIN DELETE FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id = {clit}; "
            f"DELETE FROM dbo.WTTypeCurveCollection WHERE Id = {clit}; END;"
        )
    if design_id:
        dlit = mw._sql_literal(design_id)
        lines.append(
            f"IF NOT EXISTS (SELECT 1 FROM dbo.WTType WHERE Id <> {lit} AND Design_Id = {dlit}) "
            f"AND NOT EXISTS (SELECT 1 FROM dbo.WRAWTType WHERE Design_Id = {dlit}) "
            f"AND NOT EXISTS (SELECT 1 FROM dbo.OPTWTLWTType WHERE Design_Id = {dlit}) "
            f"DELETE FROM dbo.WTTypeDesign WHERE Id = {dlit};"
        )
    if cert_id:
        clit = mw._sql_literal(cert_id)
        lines.append(
            f"IF NOT EXISTS (SELECT 1 FROM dbo.WTType WHERE Id <> {lit} AND Certification_Id = {clit}) "
            f"AND NOT EXISTS (SELECT 1 FROM dbo.WRAWTType WHERE Certification_Id = {clit}) "
            f"DELETE FROM dbo.WTTypeCertification WHERE Id = {clit};"
        )
    if hcoll:
        hlit = mw._sql_literal(hcoll)
        lines.append(
            f"IF NOT EXISTS (SELECT 1 FROM dbo.WTType WHERE Id <> {lit} AND WTTypeHubCollection_Id = {hlit}) "
            f"AND NOT EXISTS (SELECT 1 FROM dbo.OPTWTLWTType WHERE WTTypeHubCollection_Id = {hlit}) "
            f"BEGIN DELETE FROM dbo.WTTypeHub WHERE WTTypeHubCollection_Id = {hlit} OR DefaultWTTypeHubCollection_Id = {hlit}; "
            f"DELETE FROM dbo.WTTypeHubCollection WHERE Id = {hlit}; END;"
        )
    if doc_id:
        dlit = mw._sql_literal(doc_id)
        lines.append(
            f"IF NOT EXISTS (SELECT 1 FROM dbo.WTType WHERE Id <> {lit} AND Documents_Id = {dlit}) "
            f"AND NOT EXISTS (SELECT 1 FROM dbo.WTTypeFactories WHERE WTTypeDocumentCollection_Id = {dlit}) "
            f"AND NOT EXISTS (SELECT 1 FROM dbo.WTTypeManufacturer WHERE Documents_Id = {dlit}) "
            f"BEGIN DELETE FROM dbo.DocumentCollection_Files WHERE DocumentCollectionId = {dlit}; "
            f"DELETE FROM dbo.WTTypeDocumentCollection WHERE Id = {dlit}; END;"
        )
    if image_id:
        lines.append(_build_files_delete_sql(image_id, exclude_table="WTType", exclude_id=tid))
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def safe_delete_item(
    db: str,
    kind: str,
    item_id: str,
    *,
    apply: bool = False,
    allow_prod: bool = False,
    out_dir: Optional[Path | str] = None,
) -> MutationResult:
    """安全删除未被引用的库条目。

    强制红线：
    - `AccessLevel == 0` 内置条目的删除直接拒绝；
    - 存在任意 `hard=True` 引用时 `fail-closed` 拒绝删除并返回引用清单；
    - `apply=True` 写入主库前必须 `allow_prod=True`；
    - 生成 `plan.json`、`apply.sql` 与快照说明 `rollback.sql`；Vault 磁盘文件绝不自动删除。
    """
    db_name = _text(db)
    k = _text(kind).lower()
    iid = _text(item_id)
    if k not in ("weather", "geodata", "turbine"):
        return MutationResult(False, "INPUT", f"未知资料大类: {kind!r}", k, iid, apply=apply)
    if not db_name or not iid:
        return MutationResult(False, "INPUT", "库名与对象 ID 均不能为空", k, iid, apply=apply)

    guard_msg = _check_prod_guard(db_name, allow_prod)
    if guard_msg and apply:
        return MutationResult(False, "DB_GUARD", guard_msg, k, iid, apply=apply)

    # 读取目标摘要、AccessLevel 与关联键
    item_name = ""
    acc = -1
    extra: dict[str, str] = {}
    if k == "weather":
        rows = mw._query_rows(
            db_name,
            f"SELECT TOP 1 {_hex_text_expr('Name')}, ISNULL(CAST(AccessLevel AS varchar(10)),'-1') "
            f"FROM dbo.Climatologies WHERE Id = {mw._sql_literal(iid)};",
        ) or []
        if not rows:
            return MutationResult(False, "NOT_FOUND", f"未找到气象条目 Id={iid}", k, iid, apply=apply)
        item_name = _decode_text_token(rows[0][0]) or ""
        acc = _int_or(rows[0][1] if len(rows[0]) > 1 else -1, -1)
    elif k == "geodata":
        rows = mw._query_rows(
            db_name,
            f"SELECT TOP 1 {_hex_text_expr('Title')}, ISNULL(CAST(AccessLevel AS varchar(10)),'-1'), "
            "ISNULL(File_Id,''), ISNULL(OGCStream_Id,'') "
            f"FROM dbo.GeoData WHERE Id = {mw._sql_literal(iid)};",
        ) or []
        if not rows:
            return MutationResult(False, "NOT_FOUND", f"未找到地理信息条目 Id={iid}", k, iid, apply=apply)
        r = list(rows[0]) + [""] * (4 - len(rows[0]))
        item_name = _decode_text_token(r[0]) or ""
        acc = _int_or(r[1], -1)
        extra = {"file_id": _text(r[2]), "ogc_stream_id": _text(r[3])}
    else:
        rows = mw._query_rows(
            db_name,
            f"SELECT TOP 1 {_hex_text_expr('Name')}, ISNULL(CAST(AccessLevel AS varchar(10)),'-1'), "
            "ISNULL(Design_Id,''), ISNULL(PowerCurves_Id,''), ISNULL(ThrustCurves_Id,''), "
            "ISNULL(WTTypeHubCollection_Id,''), ISNULL(Certification_Id,''), ISNULL(Documents_Id,''), "
            "ISNULL(Image_Id,''), ISNULL(NoisesFrequencyCurves_Id,''), ISNULL(NoisesWindSpeedCurves_Id,'') "
            f"FROM dbo.WTType WHERE Id = {mw._sql_literal(iid)};",
        ) or []
        if not rows:
            return MutationResult(False, "NOT_FOUND", f"未找到风机机型条目 Id={iid}", k, iid, apply=apply)
        r = list(rows[0]) + [""] * (11 - len(rows[0]))
        item_name = _decode_text_token(r[0]) or ""
        acc = _int_or(r[1], -1)
        extra = {
            "design_id": _text(r[2]),
            "power_coll_id": _text(r[3]),
            "thrust_coll_id": _text(r[4]),
            "hub_coll_id": _text(r[5]),
            "cert_id": _text(r[6]),
            "doc_id": _text(r[7]),
            "image_id": _text(r[8]),
            "noise_freq_coll_id": _text(r[9]),
            "noise_ws_coll_id": _text(r[10]),
        }

    if acc == 0:
        return MutationResult(
            False, "READONLY",
            f"条目 {item_name or iid!r} 为系统内置公共数据（AccessLevel=0），禁止删除。",
            k, iid, apply=apply,
        )

    refs = check_references(db_name, k, iid, item_name=item_name)
    hard_refs = [r for r in refs if r.hard]
    if hard_refs:
        summary = "；".join(f"{r.table}:{r.label}" for r in hard_refs[:4])
        return MutationResult(
            False, "REFERENCED",
            f"拒绝删除 {item_name or iid!r}：仍被 {len(hard_refs)} 处计算/站点引用（{summary}）",
            k, iid, apply=apply, references=refs,
        )

    if k == "weather":
        apply_sql = _build_weather_delete_sql(db_name, iid)
    elif k == "geodata":
        apply_sql = _build_geodata_delete_sql(db_name, iid, extra.get("file_id", ""))
    else:
        apply_sql = _build_turbine_delete_sql(
            iid,
            extra.get("design_id", ""),
            extra.get("power_coll_id", ""),
            extra.get("thrust_coll_id", ""),
            extra.get("hub_coll_id", ""),
            extra.get("cert_id", ""),
            extra.get("doc_id", ""),
            extra.get("image_id", ""),
            extra.get("noise_freq_coll_id", ""),
            extra.get("noise_ws_coll_id", ""),
        )

    rollback_sql = (
        f"-- 删除前快照备忘（包含 varbinary 大对象的条目无法用纯文本还原，请在删库前保留数据库快照或原始源文件）\n"
        f"-- db={db_name}, kind={k}, id={iid}, name={item_name}, extra={json.dumps(extra, ensure_ascii=False)}\n"
    )
    plan_payload = {
        "action": "safe_delete",
        "db": db_name,
        "kind": k,
        "item_id": iid,
        "item_name": item_name,
        "extra": extra,
        "soft_references": [r.to_dict() for r in refs],
        "vault_files_preserved": True,
        "apply": apply,
    }
    pdir, pj, asql, rsql = _write_audit_artifacts(out_dir, f"del_{k}", plan_payload, apply_sql, rollback_sql)

    if not apply:
        msg = f"[试运行] 已检查无硬引用并生成安全删除计划（{item_name or iid}）；Vault 磁盘文件将保留。"
        if guard_msg:
            msg += f"；提示：{guard_msg}"
        return MutationResult(
            True, "DRY_RUN", msg, k, iid, apply=False,
            plan_dir=pdir, plan_json=pj, apply_sql=asql, rollback_sql=rsql, references=refs,
        )

    ok, out, err = mw._run_sql(db_name, apply_sql)
    if not ok:
        return MutationResult(
            False, "SQL_ERROR", f"执行安全删除失败: {err or out}",
            k, iid, apply=True, plan_dir=pdir, plan_json=pj, apply_sql=asql, rollback_sql=rsql, references=refs,
        )
    wlc.invalidate_catalog_cache(db_name)
    return MutationResult(
        True, "OK",
        f"已安全删除 {item_name or iid!r} 的数据库元数据（未删除任何 Vault 物理文件）。",
        k, iid, apply=True, plan_dir=pdir, plan_json=pj, apply_sql=asql, rollback_sql=rsql, references=refs,
    )


# ── 统计报告导出（CSV UTF-8-SIG） ─────────────────────────────────────────────


def export_catalog_csv(
    path: Path | str,
    *,
    statistics: CatalogStatistics,
    weather: list[WeatherCatalogEntry],
    geodata: list[GeoCatalogEntry],
    turbines: list[TurbineCatalogEntry],
) -> str:
    """将三大资料库统计概览与明细台账导出为 UTF-8-SIG CSV 报表。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["=== 概览指标 ===", f"数据库: {statistics.db}"])
        w.writerow(["指标", "数值"])
        w.writerow(["气象数据总数", statistics.weather_count])
        w.writerow(["气象完整(含风频+TI)", statistics.weather_complete_count])
        w.writerow(["气象未引用(自定义)", statistics.weather_unreferenced_count])
        w.writerow(["地形图总数", statistics.terrain_count])
        w.writerow(["粗糙度总数", statistics.roughness_count])
        w.writerow(["含WGS84范围条目", statistics.geo_with_footprint_count])
        w.writerow(["地理未引用(自定义)", statistics.geo_unreferenced_count])
        w.writerow(["机型总数", statistics.turbine_count])
        w.writerow(["曲线版本总数", statistics.turbine_version_count])
        w.writerow(["机型未引用(自定义)", statistics.turbine_unreferenced_count])
        w.writerow(["库内孤立Files数", "" if statistics.orphan_file_count is None else statistics.orphan_file_count])
        w.writerow([])

        w.writerow(["=== 气象数据库明细 ==="])
        w.writerow(["名称", "ID", "高度层数", "高度(m)", "频谱", "TI", "TISD", "时序", "硬引用", "同名塔", "归属", "访问级别"])
        for item in weather:
            w.writerow([
                item.name, item.id, item.height_count,
                ";".join(f"{h:g}" for h in item.heights),
                "有" if item.has_freq else "无",
                "有" if item.has_ti else "无",
                "有" if item.has_tisd else "无",
                "有" if item.has_ts else "无",
                item.ref_count, item.soft_ref_count, item.owner_login, item.access_level,
            ])
        w.writerow([])

        w.writerow(["=== 地理信息库明细 ==="])
        w.writerow(["标题", "ID", "类别", "来源类型", "EPSG", "大小(KB)", "WGS84覆盖", "引用数", "归属", "路径/IdOgc"])
        for g in geodata:
            bbox_txt = ""
            if g.bounds_wgs84:
                b = g.bounds_wgs84
                bbox_txt = f"{b[0]:.4f},{b[1]:.4f}~{b[2]:.4f},{b[3]:.4f}"
            w.writerow([
                g.title, g.id, g.nature_label, g.kind, g.epsg,
                round(g.size / 1024.0, 1) if g.size else 0,
                bbox_txt, g.ref_count, g.owner_login, g.file_path or g.idogc,
            ])
        w.writerow([])

        w.writerow(["=== 风机机型库明细 ==="])
        w.writerow(["名称", "ID", "型号", "转子直径(m)", "额定功率(MW)", "可用版本数", "轮毂高度(m)", "引用数", "归属"])
        for t in turbines:
            w.writerow([
                t.name, t.id, t.turbine_model,
                "" if t.rotor_diameter is None else t.rotor_diameter,
                "" if t.rated_power_mw is None else t.rated_power_mw,
                t.usable_version_count,
                ";".join(f"{h:g}" for h in t.hub_heights),
                t.ref_count, t.owner_login,
            ])
    return str(target)
