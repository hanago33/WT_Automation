# encoding: utf-8
"""MUP 地形/粗糙度资料库的**只读扫描与解析**（GeoData 目录 + 可选 vault 文件夹）。

解决的问题
----------
MUP GUI 的「地形 / 粗糙度 → + → 加数据」列表来自 `dbo.GeoData` 目录（公开 + 用户），
不是直接来自 `dbo.OgcStream` 或 `dbo.Files`：
  · `GeoData.Nature = 1` → 地形（Orography）
  · `GeoData.Nature = 2` → 粗糙度（Roughness）
每条 GeoData 指向两种来源之一：
  · `OGCStream_Id` → 在线 Geoserver 流（`MTDGeoDataOGC`）
  · `File_Id`       → 已入库文件（`MTDGeoDataFile`，对应 dbo.Files 行）

本模块只做 `SELECT`，不建目录、不挂载、不写 vault。写库仍由
`mup_terrain_import` / `mup_roughness_import` 的各自入口负责。

内网「仓库里已有文件夹」的形态：vault 的 `DATAFILES\\OROGRAPHY` /
`DATAFILES\\ROUGHNESS` 下已有分幅文件。扫描结果会与 GeoData 目录按文件路径
去重：已登记的文件只显示目录条目；未登记的文件显示为 `vault` 条目并明确标注
「未入库」，不冒充可挂载来源。
"""
from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

import mup_paths
import mup_weather_import as mw

__all__ = [
    "NATURE_TERRAIN",
    "NATURE_ROUGHNESS",
    "NATURES",
    "LibraryError",
    "LibraryEntry",
    "sql_text_expr",
    "parse_wgs84_bounds",
    "parse_wgs84_footprint",
    "scan_db",
    "scan_vault",
    "scan",
    "resolve_entry",
    "nature_from_kind",
    "ROUGHNESS_ENV_BASE",
    "ROUGHNESS_ENV_WITH_DB",
    "ROUGHNESS_ENV_DISCRIMINATORS",
    "ROUGHNESS_ENV_DISCRIMINATOR_LIST",
    "main",
]

NATURE_TERRAIN = 1
NATURE_ROUGHNESS = 2
NATURES = {"terrain": NATURE_TERRAIN, "roughness": NATURE_ROUGHNESS}
KIND_LABEL = {NATURE_TERRAIN: "地形", NATURE_ROUGHNESS: "粗糙度"}

# dbo.EnvironmentData 里「站点粗糙度挂载行」的判别值族（**唯一口径 owner**）。
#
# 写者 mup_roughness_import 落两种行：基类 MTDSiteRoughnessData（文件型源、无对照表）
# 与带对照表子类 MTDSiteRoughnessDataWithDatabase（OGC/Index 口径）。**读者必须两族一起认**：
# 只认子类的读者（队列预检 roughness_mounted 探针、地形 --require-peer 并列检查）会把
# 文件型基类行判成「没挂粗糙度」——探针假 missing、--require-peer 假失败并触发自动回滚
# （2026-11-23 codebuddy P1-1 / P1-2）。
#
# 写者自己的常量（mup_roughness_import.DISC_ENV_ROUGHNESS*）是更上游的 owner；本模块
# 只做「读者侧的唯一口径」，避免探针与写者各抄一份、各认一半。
ROUGHNESS_ENV_BASE = "MTDSiteRoughnessData"                 # 基类：文件型源、无对照表
ROUGHNESS_ENV_WITH_DB = "MTDSiteRoughnessDataWithDatabase"  # 带对照表：OGC/Index 口径
ROUGHNESS_ENV_DISCRIMINATORS = (ROUGHNESS_ENV_BASE, ROUGHNESS_ENV_WITH_DB)
ROUGHNESS_ENV_DISCRIMINATOR_LIST = ",".join(
    "'" + str(item).replace("'", "''") + "'" for item in ROUGHNESS_ENV_DISCRIMINATORS)

# 与 MUP `MTDFileEnvironmentBase.InitializeNatureTopography` 的扩展名集合对齐
# （程序集静态数组：roughness = XYZ/MAP/SHP/CHM/TIFF/TIF；orography 同时接受这些
# 栅格/矢量地形格式）。vault 扫描只是发现文件，真正能否被 MUP 读取仍由 MUP 决定。
VAULT_EXTENSIONS = {
    NATURE_TERRAIN: (".tif", ".tiff", ".asc", ".map", ".shp", ".chm", ".xyz", ".dem"),
    NATURE_ROUGHNESS: (".tif", ".tiff", ".shp", ".map", ".chm", ".xyz"),
}
VAULT_SUBDIR = {
    NATURE_TERRAIN: ("DATAFILES", "OROGRAPHY"),
    NATURE_ROUGHNESS: ("DATAFILES", "ROUGHNESS"),
}
DEFAULT_VAULT_LIMIT = 500


class LibraryError(Exception):
    """带错误代数的库扫描/解析失败（由调用方转成 ImportResult）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _text(value: Any) -> str:
    """SQL 文本列归一：sqlcmd 的 NULL 字面量与真 NULL 都当空串。"""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.upper() == "NULL" else text


def _int(value: Any, default: int = 0) -> int:
    text = _text(value)
    if not text:
        return default
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return default


def nature_from_kind(kind: str) -> int:
    key = str(kind or "").strip().lower()
    if key in NATURES:
        return NATURES[key]
    if key in ("oro", "orography", "地形"):
        return NATURE_TERRAIN
    if key in ("rough", "roughness", "粗糙度"):
        return NATURE_ROUGHNESS
    raise LibraryError(mw.ImportCode.INPUT, f"未知资料类别 {kind!r}；可用 terrain / roughness")


@dataclass
class LibraryEntry:
    """一条可选资料（GeoData 目录条目或 vault 未登记文件）。"""

    id: str
    title: str
    nature: int
    kind: str                 # ogc | file | vault | unknown
    source: str = "db"        # db | vault
    ogc_stream_id: str = ""
    idogc: str = ""
    ogc_display_name: str = ""
    file_id: str = ""
    file_name: str = ""
    file_extension: str = ""
    file_path: str = ""       # dbo.Files.Path（vault 相对）
    absolute_path: str = ""   # vault 扫描的绝对路径
    epsg: int = 0
    # dbo.GeoData.FootprintJSON 解析出的 WGS84 外包框：
    # {"west","south","east","north"}；没有/解析不了 = None（覆盖结论必须是 unknown）。
    bounds_wgs84: Optional[dict] = None
    # 同一 FootprintJSON 的真实多边形（WGS84），用于对齐 MUP 的
    # `Footprint.Contains(计算域中心点)` 候选过滤：
    # [{"exterior": [(lon,lat),...], "holes": [[(lon,lat),...], ...]}, ...]
    footprint_wgs84: Optional[list] = None
    size: int = 0
    discriminator: str = ""
    registered: bool = True
    note: str = ""

    def label(self) -> str:
        prefix = {"ogc": "[在线]", "file": "[文件]", "vault": "[仓库]"}.get(
            self.kind, "[未知]")
        extra = ""
        if self.kind == "ogc" and self.idogc:
            extra = " · {}".format(self.idogc)
        elif self.kind in ("file", "vault") and self.file_name:
            extra = " · {}".format(self.file_name)
        epsg = " · EPSG:{}".format(self.epsg) if self.epsg else ""
        return "{}{} {}{}{}".format(prefix, KIND_LABEL.get(self.nature, "?"),
                                   self.title or self.id, extra, epsg)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "nature": int(self.nature),
            "kind": self.kind,
            "source": self.source,
            "ogc_stream_id": self.ogc_stream_id,
            "idogc": self.idogc,
            "ogc_display_name": self.ogc_display_name,
            "file_id": self.file_id,
            "file_name": self.file_name,
            "file_extension": self.file_extension,
            "file_path": self.file_path,
            "absolute_path": self.absolute_path,
            "epsg": int(self.epsg),
            "bounds_wgs84": dict(self.bounds_wgs84) if self.bounds_wgs84 else None,
            "footprint_wgs84": _copy_footprint(self.footprint_wgs84),
            "size": int(self.size),
            "discriminator": self.discriminator,
            "registered": bool(self.registered),
            "note": self.note,
            "label": self.label(),
        }


def _rows(db: str, sql: str) -> list[list[str]]:
    return mw._query_rows(db, sql)


def sql_text_expr(column: str) -> str:
    """sqlcmd 以 `|` 分列：文本列必须先净化，否则值里的 `|` 会让整行错列。

    只影响展示与按名匹配；按 Id 匹配不受影响。换行折成空格，避免折行被当成新行。

    本函数是**全库唯一的文本列净化口径**：任何走 sqlcmd 输出通道的
    `SELECT <用户可输文本列>` 都必须套它，否则标题里的 `|` 会把一行拆成多段、
    后续列全体错位（W6 已在资料库目录校验 SQL 上复现）。
    """
    return ("REPLACE(REPLACE(REPLACE(ISNULL({0},N''),N'|',N'¦'),CHAR(13),N' '),"
            "CHAR(10),N' ')").format(column)


# 旧私有名保留为别名（历史调用点与测试仍按 _text_expr 引用）。
_text_expr = sql_text_expr


def parse_wgs84_bounds(text: Any) -> Optional[dict]:
    """`dbo.GeoData.FootprintJSON`（WGS84 闭合 GeoJSON）→ 外包框。

    本机实测（2026-11-24 只读）：地形 Nature=1 / 粗糙度 Nature=2 的 13 行全部有
    FootprintJSON，Polygon 坐标即经纬度（全球源 west=-180/east=180）。
    `OgcStream.MinXEnvelop…` 列存在但实测恒为 0，单位/口径未确认，**不参与推断**——
    没有可用 footprint 就是 unknown，不能当「已覆盖」或「场区外」。
    """
    raw = _text(text)
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(payload, dict) and str(payload.get("type")) == "Feature":
        payload = payload.get("geometry") or {}
    kind = str((payload or {}).get("type") or "")
    coords = (payload or {}).get("coordinates")
    rings = []
    if kind == "Polygon" and isinstance(coords, list):
        rings = [coords]
    elif kind == "MultiPolygon" and isinstance(coords, list):
        rings = coords
    else:
        return None
    lons, lats = [], []
    for polygon in rings:
        if not isinstance(polygon, list):
            return None
        for ring in polygon:
            if not isinstance(ring, list):
                return None
            for point in ring:
                if not isinstance(point, (list, tuple)) or len(point) < 2:
                    return None
                try:
                    lon, lat = float(point[0]), float(point[1])
                except (TypeError, ValueError):
                    return None
                if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
                    # 投影坐标（米）不是经纬度：宁可 unknown，也不当覆盖依据。
                    return None
                lons.append(lon)
                lats.append(lat)
    if not lons or not lats:
        return None
    return {"west": min(lons), "south": min(lats),
            "east": max(lons), "north": max(lats)}


def _copy_footprint(footprint: Any) -> Optional[list]:
    """深拷贝 footprint 列表（to_dict 不能把内部可变结构泄露给调用方）。"""
    if not isinstance(footprint, list):
        return None
    out = []
    for polygon in footprint:
        if not isinstance(polygon, dict):
            return None
        exterior = [tuple(point) for point in (polygon.get("exterior") or [])]
        holes = [[tuple(point) for point in (hole or [])]
                 for hole in (polygon.get("holes") or [])]
        out.append({"exterior": exterior, "holes": holes})
    return out


def parse_wgs84_footprint(text: Any) -> Optional[list]:
    """`dbo.GeoData.FootprintJSON` → WGS84 多边形（保留真实几何，不降成外包框）。

    MUP `MTDGeoDataBase.Footprint` 用 NetTopologySuite `GeoJsonReader` 读同一列，
    挂载候选过滤调用 `Footprint.Contains(case 中心点)`。因此这里必须保留
    Polygon/MultiPolygon 的外环与内环；只取外包框会把凹多边形/洞判错。

    解析失败、非 Polygon/MultiPolygon、或坐标不像经纬度（投影米值）→ None。
    返回结构：
        [{"exterior": [(lon, lat), ...], "holes": [[(lon, lat), ...], ...]}, ...]
    """
    raw = _text(text)
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(payload, dict) and str(payload.get("type")) == "Feature":
        payload = payload.get("geometry") or {}
    kind = str((payload or {}).get("type") or "")
    coords = (payload or {}).get("coordinates")
    polygons = []
    if kind == "Polygon" and isinstance(coords, list):
        polygons = [coords]
    elif kind == "MultiPolygon" and isinstance(coords, list):
        polygons = coords
    else:
        return None
    out = []
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            return None
        rings = []
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < 3:
                return None
            points = []
            for point in ring:
                if not isinstance(point, (list, tuple)) or len(point) < 2:
                    return None
                try:
                    lon, lat = float(point[0]), float(point[1])
                except (TypeError, ValueError):
                    return None
                if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
                    return None
                points.append((lon, lat))
            rings.append(points)
        out.append({"exterior": rings[0], "holes": rings[1:]})
    return out or None


def scan_db(db: str, nature: int) -> list[LibraryEntry]:
    """扫描 `dbo.GeoData` 目录（只读）。失败抛 LibraryError(DB_GUARD)。"""
    if nature not in KIND_LABEL:
        raise LibraryError(mw.ImportCode.INPUT, f"未知资料类别编号 {nature}")
    # 不读 g.Description：长文本走默认显示宽会被 sqlcmd 裁剪，本扫描也不需要它。
    sql = (
        "SELECT g.Id, {title}, ISNULL(CAST(g.Nature AS varchar(10)),''), "
        "{file_name}, ISNULL(CAST(g.FileExtension AS varchar(10)),''), "
        "ISNULL(CAST(g.Epsg AS varchar(20)),'0'), ISNULL(g.Discriminator,''), "
        "ISNULL(g.File_Id,''), ISNULL(g.OGCStream_Id,''), "
        "{path}, {file_display}, ISNULL(f.Discriminator,''), "
        "{idogc}, {ogc_display}, "
        "ISNULL(CAST(g.Size AS varchar(30)),'0'), {footprint} "
        "FROM dbo.GeoData g "
        "LEFT JOIN dbo.Files f ON f.Id = g.File_Id "
        "LEFT JOIN dbo.OgcStream o ON o.Id = g.OGCStream_Id "
        f"WHERE g.Nature = {int(nature)} "
        "ORDER BY g.Title, g.Id;"
    ).format(
        title=_text_expr("g.Title"),
        file_name=_text_expr("g.FileName"),
        path=_text_expr("f.Path"),
        file_display=_text_expr("f.DisplayName"),
        idogc=_text_expr("o.IdOgcData"),
        ogc_display=_text_expr("o.DisplayName"),
        # 覆盖判定用的 WGS84 外包框（本机实测最大 242 B）：净化后整段带回，
        # Python 侧统一解析（见 parse_wgs84_bounds）。
        footprint=_text_expr("g.FootprintJSON"),
    )
    try:
        rows = _rows(db, sql)
    except Exception as exc:  # noqa: BLE001 —— 统一转错误代数
        raise LibraryError(mw.ImportCode.DB_GUARD, f"无法读取 {db}.dbo.GeoData: {exc}") from exc

    entries: list[LibraryEntry] = []
    for row in rows:
        row = list(row) + [""] * (16 - len(row))
        file_id = _text(row[7])
        stream_id = _text(row[8])
        if stream_id:
            kind = "ogc"
        elif file_id:
            kind = "file"
        else:
            kind = "unknown"
        raw_footprint = row[15]
        bounds = parse_wgs84_bounds(raw_footprint)
        footprint = parse_wgs84_footprint(raw_footprint)
        entries.append(LibraryEntry(
            id=_text(row[0]),
            title=_text(row[1]) or _text(row[3]) or _text(row[0]),
            nature=_int(row[2], nature),
            kind=kind,
            source="db",
            file_id=file_id,
            file_name=_text(row[3]),
            file_extension=_text(row[4]),
            file_path=_text(row[9]),
            epsg=_int(row[5]),
            discriminator=_text(row[6]),
            ogc_stream_id=stream_id,
            idogc=_text(row[12]),
            ogc_display_name=_text(row[13]),
            bounds_wgs84=bounds,
            footprint_wgs84=footprint,
            size=_int(row[14]),
            registered=True,
            note="" if kind != "unknown" else "GeoData 行既无 OGCStream_Id 也无 File_Id",
        ))
    return entries


def _normalise_vault_root(explicit: Optional[str]) -> str:
    if not explicit:
        return ""
    raw = str(explicit).strip().strip('"')
    if not raw or not os.path.isdir(raw):
        return ""
    resolved = mup_paths.vault_root(raw)
    if resolved:
        return resolved
    # 内网 vault 可能是 D:\MUPSQLFTP 这种「base 根」且没有 SYNTHESIS_FILES：
    # 扫描只用 DATAFILES，不依赖项目产物目录，直接接受显式路径。
    return raw


def scan_vault(vault_root: Optional[str], nature: int,
               limit: int = DEFAULT_VAULT_LIMIT) -> list[LibraryEntry]:
    """扫描 vault 的 `DATAFILES\\OROGRAPHY|ROUGHNESS`（只读，递归分幅子目录）。

    未登记文件以 kind='vault' 返回；调用方必须把它们当「需先入库」而不是可直接
    挂载的 GeoData 条目。超过 limit 时只返回前 limit 个（并在 note 里说明）。
    """
    root = _normalise_vault_root(vault_root)
    if not root:
        return []
    parts = VAULT_SUBDIR.get(nature)
    if not parts:
        return []
    base = Path(root).joinpath(*parts)
    if not base.is_dir():
        return []
    exts = VAULT_EXTENSIONS[nature]
    entries: list[LibraryEntry] = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(str(base)):
        dirnames.sort()
        for name in sorted(filenames):
            suffix = os.path.splitext(name)[1].lower()
            if suffix not in exts:
                continue
            if len(entries) >= max(1, int(limit)):
                truncated = True
                break
            path = os.path.join(dirpath, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            rel = os.path.relpath(path, root).replace("/", "\\")
            entries.append(LibraryEntry(
                id="vault:" + rel,
                title=os.path.splitext(name)[0],
                nature=nature,
                kind="vault",
                source="vault",
                file_name=name,
                file_extension=suffix.lstrip("."),
                file_path=rel,
                absolute_path=path,
                size=int(size),
                registered=False,
                note="vault 中已存在但 GeoData 目录未登记（需先在 MUP 资料库导入）",
            ))
        if truncated:
            break
    if truncated:
        # 用一条显式 note 标明截断，避免「只看到前 N 个」被误解为全部。
        for entry in entries:
            entry.note = (entry.note + "；" if entry.note else "") + \
                f"扫描只显示前 {limit} 个文件"
    return entries


def _dedupe_db_and_vault(db_entries: Iterable[LibraryEntry],
                         vault_entries: Iterable[LibraryEntry],
                         vault_root: Optional[str]) -> list[LibraryEntry]:
    """按 vault 相对路径去重：已登记文件只保留 GeoData 条目，vault 同路径条目不重复列出。

    去重键**只按相对路径**（反斜杠 + normcase）：不同子目录的同名文件是不同文件，
    按 basename 去重会把「未登记的另一子目录同名文件」藏起来（W6 复审 P2-1），
    用户因此看不到自己 vault 里确实存在的分幅。
    """
    merged = list(db_entries)
    known: set[str] = set()
    for entry in merged:
        if entry.kind == "file" and entry.file_path:
            # dbo.Files.Path 是 vault 相对路径（与 vault 条目的 rel 同一口径）。
            rel = entry.file_path.replace("/", "\\").strip("\\")
            known.add(os.path.normcase(rel))
    for entry in vault_entries:
        rel = os.path.normcase((entry.file_path or "").replace("/", "\\").strip("\\"))
        if rel and rel in known:
            continue
        merged.append(entry)
    return merged


def scan(db: Optional[str], nature: int, vault_root: Optional[str] = None,
         include_vault: bool = True, limit: int = DEFAULT_VAULT_LIMIT) -> list[LibraryEntry]:
    """扫描资料库：GeoData 目录 + 可选 vault 文件夹（只读）。

    `db=None` 时只扫 vault（用于离线预览）；`vault_root=None` 时只扫库。
    """
    db_entries: list[LibraryEntry] = []
    if db:
        db_entries = scan_db(db, nature)
    vault_entries: list[LibraryEntry] = []
    if include_vault and vault_root:
        vault_entries = scan_vault(vault_root, nature, limit=limit)
    return _dedupe_db_and_vault(db_entries, vault_entries, vault_root)


def resolve_entry(db: str, selector: str, nature: int) -> LibraryEntry:
    """按 GeoData Id 或 Title 精确解析一条目录条目（只读）。

    只在**当前类别**内匹配；同类目重名歧义直接拒绝，不静默取第一条。
    """
    want = str(selector or "").strip()
    if not want:
        raise LibraryError(mw.ImportCode.INPUT, "资料条目不能为空")
    # 目录 SQL 走 sqlcmd 时必须把标题里的 `|` 净化为 `¦`（sql_text_expr）；
    # 人工在 Excel/Launcher 里手输原始标题时也要命中同一条目 → 比较键同口径归一。
    want_key = want.lower().replace("|", "¦")
    entries = scan_db(db, nature)
    if not entries:
        raise LibraryError(mw.ImportCode.PRECONDITION,
                           f"{db} 里没有{kind_label(nature)} GeoData 目录条目")
    exact = [e for e in entries if e.id.lower() == want_key]
    if not exact:
        exact = [e for e in entries
                 if e.title.strip().lower().replace("|", "¦") == want_key]
    if len(exact) > 1:
        raise LibraryError(mw.ImportCode.INPUT,
                           f"{kind_label(nature)}条目 {want} 命中 {len(exact)} 行，请改用 GeoData.Id")
    if not exact:
        available = "、".join(sorted({e.title for e in entries if e.title})[:20])
        raise LibraryError(mw.ImportCode.PRECONDITION,
                           f"库内没有{kind_label(nature)}条目 {want}；可用：{available}")
    entry = exact[0]
    if entry.kind == "unknown":
        raise LibraryError(mw.ImportCode.PRECONDITION,
                           f"{kind_label(nature)}条目 {want} 没有可挂载的来源（{entry.note}）")
    if entry.kind == "ogc" and not entry.ogc_stream_id:
        raise LibraryError(mw.ImportCode.PRECONDITION, f"目录条目 {want} 的 OGC 流 Id 为空")
    if entry.kind == "file" and not entry.file_id:
        raise LibraryError(mw.ImportCode.PRECONDITION, f"目录条目 {want} 的 File_Id 为空")
    return entry


def kind_label(nature: int) -> str:
    return KIND_LABEL.get(int(nature), "资料")


# --- CLI（只读；给人工核查/给 Launcher 预览调试用）---------------------------
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="扫描 MUP 地形/粗糙度资料库（dbo.GeoData + 可选 vault 文件夹，只读）")
    p.add_argument("--db", help="目标数据库名（只读；省略=只扫 vault）")
    p.add_argument("--kind", default="terrain", choices=("terrain", "roughness"),
                   help="资料类别（默认 terrain）")
    p.add_argument("--vault-root", help="vault 根或 base 根（只读扫描 DATAFILES）")
    p.add_argument("--no-vault", action="store_true", help="不扫描 vault 文件夹")
    p.add_argument("--limit", type=int, default=DEFAULT_VAULT_LIMIT,
                   help=f"vault 文件最多显示数（默认 {DEFAULT_VAULT_LIMIT}）")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        nature = nature_from_kind(args.kind)
        entries = scan(args.db, nature, vault_root=args.vault_root,
                       include_vault=not args.no_vault, limit=args.limit)
    except LibraryError as exc:
        if args.json:
            print(json.dumps({"ok": False, "code": exc.code, "message": exc.message},
                             ensure_ascii=False, indent=2))
        else:
            print(f"[FAIL] {exc.code} {exc.message}")
        return 2
    payload = [e.to_dict() for e in entries]
    if args.json:
        print(json.dumps({"ok": True, "kind": args.kind, "count": len(payload),
                          "entries": payload}, ensure_ascii=False, indent=2))
    else:
        print(f"[OK] {args.kind}: {len(payload)} 条")
        for entry in entries:
            print("  " + entry.label())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
