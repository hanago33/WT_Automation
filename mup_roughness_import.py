# encoding: utf-8
"""站点粗糙度挂载导入（模式 B，对标 mup_terrain_import / mup_site_import）。

职责
----
把「站点面板 → 地形/粗糙度 → 粗糙度区右上角「+」→ 加数据」这条 GUI 表单动作
拆成可编排、可 dry-run、可回滚的 CLI（**纯数据层，不触 GUI/计算/Vault**）：

  --site（站点名/Id） + --source（粗糙度源，形如 rough:WC10_2020 或 ESA10m_2020）
      -> 目标库解析：dbo.OgcStream(MTDOGCStreamRoughness) 取该源的流行
      -> 索引文件：官方 PROD/Customer_default_parameters.ini 的
         MTDSiteGeoServer[Config_N]_RoughnessSourceName ↔ _CorrespondanceFileName
         配对（或 --index-file 显式给），在 dbo.Files(MTDFileRoughnessCorrespondence*) 取行
      -> 三行落库（与地形挂载行同构，见下）
  --site + --geodata（dbo.GeoData 条目 Id/Title，Nature=2；2026-11-23）
      -> OGC 条目：与 --source 同一条流行通路；
      -> 已登记文件条目（MTDFileRoughness）：DataSource 写
         MTDSiteEnvironmentFileDataSource + File_Id；有对照表时 EnvironmentData 用
         MTDSiteRoughnessDataWithDatabase，否则用基类 MTDSiteRoughnessData。
  --stack：在既有粗糙度挂载之外再挂一层（多分幅），层序靠 FileOrderIndex；不删既有行。

挂载行形态（2026-11-05 生产库只读取证，两站点各一组，逐列还原见报告）
--------------------------------------------------------------------
  dbo.EnvironmentData  1 行
      Id=<新 GUID>                     Discriminator='MTDSiteRoughnessDataWithDatabase'
      Parent_Id=<Sites.Id>（FK CASCADE）  —— 挂在**站点**上，不是 Case 上
      CorrespondenceFile_Id=<Files.Id>（FK）—— 索引文件（ESA2020.txt 等）
      Unit=10000  Density=2  ValueInformation=3  FileOrderIndex=0
      XOffset=YOffset=ZOffset=0        UseRasterization=0
      Tags_SerializedValue=N''（空串，非 NULL）
      ParentName / AttributName / MesoMicro_* / StabilityClassesCollection_* = NULL
  dbo.DataSource       1 行
      Discriminator='MTDSiteEnvironmentOgcStreamDataSource'（OGC 源）
      EnvironmentData_Id=<上面 ENV.Id>（FK）
      TopographyStream_Id=<OgcStream.Id>（FK；列名叫 Topography 但指向任意 OgcStream，
                                  粗糙度行也用它 —— 生产两行均如此）
      File_Id=NULL
      —— 或 ——
      Discriminator='MTDSiteEnvironmentFileDataSource'（--geodata 文件型条目）
      File_Id=<Files.Id>，TopographyStream_Id=NULL
  dbo.Case_EnvironmentDatas  1 行
      (CaseId, EnvironmentDataId) = (<Cases.Id>, <ENV.Id>)；CaseId→Cases.Id、
      EnvironmentDataId→EnvironmentData.Id，复合主键，级联=NoAction

枚举口径（MUP 自身程序集反射取到的枚举常量，非猜测）
--------------------------------------------------
  · Unit            = MeteodynUtils.Tools.LengthUnit {Inch=254, Feet=3048, Meter=10000, Mile=16093440}
  · Density         = MTD.Site.Model.ForestDensity {Low=1, Normal=2, High=3}
  · ValueInformation= MTD.Site.Model.MTDSiteRoughnessData+TypeValue
                      {RoughValue=0, CanopyHeightValue=1, Code=2, Index=3, RGB=4}
  · 索引文件族 = MTDFileRoughnessCorrespondence{Code,Index,RGB}（基类 CorrespondenceBase）
    ⇒ 一致性规则：ValueInformation=Index ⇒ 索引文件必须是 …CorrespondenceIndex 行
      （生产两行均满足；本接口默认强制，--allow-info-mismatch 可豁免）

红线
----
  · 生产库 MUPLocalDb **严格只读**：只 SELECT 取目录/源/索引文件与金样口径。
  · 默认 dry-run：只产 plan.json / apply.sql / rollback.sql，不写库。
  · 写库必须 --apply，且 --db 显式；库名必须命中 *_verify/_test/_sandbox 白名单
    （复用 mup_weather_import.apply_ok / is_prod_db），--danger-write-prod 才放行生产库。
  · **零 Vault 写入、零文件写入**：来源要么是 Geoserver OGC 流，要么是资料库里已登记的
    文件条目；本地不落任何数据文件，产物只落在 --out-dir（默认系统临时目录）。
  · 不启动 MUP、不触 HASP/GUI、不触发 CFD/综合/WRA 计算。
  · 单事务（XACT_ABORT）+ 回滚脚本 + 写后逐列校验；站点已有粗糙度挂载默认拒绝（fail-closed），
    --replace 才让位（让位行做快照回滚）。
"""
from __future__ import annotations

import argparse
import json
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import mup_environment_library as mel
import mup_weather_import as mw  # 错误代数 / sqlcmd 通道 / 库名闸门（与 terrain/turbine 同款复用）

# 错误代数重导出：调用方从本模块取，语义与气象/地形/站点接口完全一致
ImportCode = mw.ImportCode
ImportIssue = mw.ImportIssue
ImportResult = mw.ImportResult

__all__ = [
    "ImportCode",
    "ImportIssue",
    "ImportResult",
    "RoughnessSpec",
    "WritePlan",
    "official_pairs",
    "resolve_source",
    "build_plan",
    "apply_plan",
    "run",
    "apply_ok",
    "main",
]

# --- 判别值（生产库 + 程序集双向确证）--------------------------------------
DISC_ENV_ROUGHNESS = "MTDSiteRoughnessData"                 # 文件型源、无对照表
DISC_ENV_ROUGHNESS_DB = "MTDSiteRoughnessDataWithDatabase"  # 带对照表（OGC/Index 口径）
DISC_ENV_OROGRAPHY = "MTDSiteOrographyData"
DISC_DS_OGC = "MTDSiteEnvironmentOgcStreamDataSource"
DISC_DS_FILE = "MTDSiteEnvironmentFileDataSource"
DISC_OGC_ROUGHNESS = "MTDOGCStreamRoughness"
DISC_FILE_INDEX = "MTDFileRoughnessCorrespondenceIndex"
DISC_FILE_RGB = "MTDFileRoughnessCorrespondenceRGB"
DISC_FILE_CODE = "MTDFileRoughnessCorrespondenceCode"
CORR_FAMILIES = (DISC_FILE_INDEX, DISC_FILE_RGB, DISC_FILE_CODE)

# --- 枚举别名表（数值来自 MUP 程序集反射；中文键对齐 GUI 显示）--------------
LENGTH_UNITS = {
    "meter": 10000, "meters": 10000, "m": 10000, "米": 10000,
    "feet": 3048, "ft": 3048, "英尺": 3048,
    "inch": 254, "inches": 254, "英寸": 254,
    "mile": 16093440, "miles": 16093440, "英里": 16093440,
}
FOREST_DENSITIES = {
    "low": 1, "least": 1, "低": 1, "稀疏": 1,
    "normal": 2, "medium": 2, "mid": 2, "中": 2, "中等": 2,
    "high": 3, "dense": 3, "高": 3, "密": 3,
}
VALUE_INFORMATION = {
    "roughvalue": 0, "roughnessvalue": 0, "z0": 0, "粗糙度值": 0,
    "canopyheightvalue": 1, "canopyheight": 1, "冠层高度": 1,
    "code": 2, "代码": 2,
    "index": 3, "索引": 3,
    "rgb": 4,
}
# ValueInformation -> 索引文件判别值（[推断] 自类型名同族 + 生产两行一致性观测）
INFO_TO_FILE_FAMILY = {0: None, 1: None, 2: DISC_FILE_CODE, 3: DISC_FILE_INDEX, 4: DISC_FILE_RGB}

SOURCE_PREFIX = "rough:"


def _lit(value: Optional[str]) -> str:
    return mw._sql_literal(value)


def _rows(db: str, sql: str) -> list[list[str]]:
    # mw._query_rows 自带 SET NOCOUNT ON；这里不再重复前缀，保持一次调用一条语句
    return mw._query_rows(db, sql)


# --- 输入模型 ---------------------------------------------------------------
@dataclass
class RoughnessSpec:
    """一次粗糙度挂载的表单值。

    两种来源二选一：
      · source   —— 库内 OGC 粗糙度源（rough:WC10_2020 / ESA10m_2020）；
      · geodata  —— dbo.GeoData 目录条目（Id 或 Title），可指向 OGC 流或已入库文件。
    文件型 GeoData 会写成 `MTDSiteRoughnessData`（无对照表）或
    `MTDSiteRoughnessDataWithDatabase`（有对照表），DataSource 指向 dbo.Files。
    """
    site: str
    source: str = ""
    geodata: Optional[str] = None
    case: Optional[str] = None
    index_file: Optional[str] = None
    unit: int = 10000            # 米
    density: int = 2             # 中
    info_type: int = 3           # Index
    file_order_index: int = 0
    use_rasterization: int = 0
    allow_info_mismatch: bool = False
    replace: bool = False
    # 2026-11-23 多层/多分幅：在既有粗糙度挂载之外再挂一层（不删既有行）。
    # 层序靠 FileOrderIndex（与地形同口径：实测在上=较小值、在线在下=较大值）。
    stack: bool = False
    allow_duplicate_order: bool = False

    def validate(self) -> list[ImportIssue]:
        issues: list[ImportIssue] = []
        if not str(self.site or "").strip():
            issues.append(ImportIssue(ImportCode.INPUT, "--site 不能为空"))
        has_source = bool(str(self.source or "").strip())
        has_geodata = bool(str(self.geodata or "").strip())
        if has_source == has_geodata:
            issues.append(ImportIssue(
                ImportCode.INPUT,
                "粗糙度来源必须二选一：--source（库内 OGC 源）或 --geodata（GeoData 目录条目）"))
        if int(self.unit) not in set(LENGTH_UNITS.values()):
            issues.append(ImportIssue(ImportCode.INPUT, f"未知单位 {self.unit}；"
                                                        f"可用 {sorted(set(LENGTH_UNITS.values()))}"))
        if int(self.density) not in (1, 2, 3):
            issues.append(ImportIssue(ImportCode.INPUT, f"森林密度只能是 1/2/3，收到 {self.density}"))
        if int(self.info_type) not in (0, 1, 2, 3, 4):
            issues.append(ImportIssue(ImportCode.INPUT, f"数值信息只能是 0..4，收到 {self.info_type}"))
        if self.replace and self.stack:
            issues.append(ImportIssue(
                ImportCode.INPUT,
                "--replace（删旧挂新）与 --stack（在既有行之外叠加一层）互斥，请二选一"))
        if int(self.file_order_index) < 0:
            issues.append(ImportIssue(ImportCode.INPUT, "FileOrderIndex 必须 >= 0"))
        return issues


@dataclass
class WritePlan:
    spec: RoughnessSpec
    env_id: str
    ds_id: str
    site_id: str
    site_name: str
    case_id: str
    case_name: str
    ogc_stream_id: str
    ogc_id_data: str
    ogc_display_name: str
    file_id: str                  # 对照表文件（CorrespondenceFile_Id），无则空
    file_display_name: str
    file_discriminator: str
    source_kind: str = "ogc"      # ogc | file
    env_discriminator: str = DISC_ENV_ROUGHNESS_DB
    geodata_id: str = ""
    geodata_title: str = ""
    data_file_id: str = ""        # 文件型源的 dbo.Files.Id
    data_file_display_name: str = ""
    data_file_discriminator: str = ""
    expected_roughness_rows: int = 1
    retired: list[dict[str, Any]] = field(default_factory=list)  # --replace 让位的旧挂载三行快照
    sql: str = ""
    rollback_sql: str = ""

    def to_dict(self) -> dict:
        return {
            "environment_data_id": self.env_id,
            "data_source_id": self.ds_id,
            "site_id": self.site_id,
            "site_name": self.site_name,
            "case_id": self.case_id,
            "case_name": self.case_name,
            "source_kind": self.source_kind,
            "env_discriminator": self.env_discriminator,
            "geodata_id": self.geodata_id,
            "geodata_title": self.geodata_title,
            "ogc_stream_id": self.ogc_stream_id,
            "ogc_id_data": self.ogc_id_data,
            "ogc_display_name": self.ogc_display_name,
            "data_file_id": self.data_file_id,
            "data_file": self.data_file_display_name,
            "data_file_discriminator": self.data_file_discriminator,
            "correspondence_file_id": self.file_id,
            "correspondence_file": self.file_display_name,
            "correspondence_discriminator": self.file_discriminator,
            "form_values": {
                "Unit": int(self.spec.unit),
                "Density": int(self.spec.density),
                "ValueInformation": int(self.spec.info_type),
                "FileOrderIndex": int(self.spec.file_order_index),
                "UseRasterization": int(self.spec.use_rasterization),
            },
            "stack": bool(self.spec.stack),
            "allow_duplicate_order": bool(self.spec.allow_duplicate_order),
            "expected_roughness_rows": int(self.expected_roughness_rows),
            "replaced": list(self.retired),
            "verification_status": "db_verified_gui_pending",
        }


# --- 官方「源 ↔ 索引文件」配对（自带解析，不动共享模块）--------------------
PROD_INI = "PROD_default_parameters.ini"
CUSTOM_INI = "Customer_default_parameters.ini"
SRC_KEY_SUFFIX = "_RoughnessSourceName"
FILE_KEY_SUFFIX = "_CorrespondanceFileName"


def _ini_lines(path: Path) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if not path or not path.is_file():
        return out
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in ";#" or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip():
            out.append((k.strip(), v.strip()))
    return out


def official_pairs(install_dir: Optional[str] = None
                   ) -> tuple[list[tuple[str, str]], list[str]]:
    """官方「粗糙度源 ↔ 索引文件」配对，**保留同段多值**（Config_5 并列两组）。

    返回 (pairs, notes)：notes 记录「段内两个键数量不等」这类官方配置自身的缺口，
    调用方必须把它带到产物里告警，而不是静默少一条配对。

    为什么不用 mup_prod_config.roughness_pairs()：它按段名 get_parameter() 取值，
    同键重复时「后出现者覆盖」，于是 MTDSiteGeoServerConfig_5 的两条并列配置
    （rough:WC10_2020↔ESA2020.txt / rough:WC10_2021↔ESA2021.txt）只剩后者，
    ESA10m_2020 这条 GUI 默认源在这里查不到（2026-11-05 实测只回 7 组）。
    本函数按出现顺序把段内多值**位置配对**，并在 plan.json 里记录与
    mup_prod_config 的分歧，不改共享模块（并发 worker 归口纪律）。
    """
    root: Optional[Path] = None
    if install_dir:
        root = Path(install_dir)
    else:
        try:
            import mup_assets
            got = mup_assets.install_dir()
            root = Path(got) if got else None
        except Exception:
            root = None
    if root is None:
        return [], ["未找到 MUP 安装目录，官方源↔索引文件配对不可用"]
    if not root.is_dir():
        return [], [f"MUP 安装目录不存在：{root}，官方源↔索引文件配对不可用"]
    lines = _ini_lines(root / PROD_INI)
    if not lines:
        return [], [f"未在 {root / PROD_INI} 读到配置，官方源↔索引文件配对不可用"]
    prod_keys = {k for k, _ in lines}
    for k, v in _ini_lines(root / CUSTOM_INI):
        if k in prod_keys:
            lines = [(k2, v2) for k2, v2 in lines if k2 != k]
        lines.append((k, v))
        prod_keys.add(k)

    sections: dict[str, dict[str, list[str]]] = {}
    order: list[str] = []
    for key, value in lines:
        if key.endswith(SRC_KEY_SUFFIX):
            section, bucket = key[: -len(SRC_KEY_SUFFIX)], "src"
        elif key.endswith(FILE_KEY_SUFFIX):
            section, bucket = key[: -len(FILE_KEY_SUFFIX)], "file"
        else:
            continue
        if section not in sections:
            sections[section] = {"src": [], "file": []}
            order.append(section)
        if value:
            sections[section][bucket].append(value)
    pairs: list[tuple[str, str]] = []
    notes: list[str] = []
    for section in order:
        srcs, files = sections[section]["src"], sections[section]["file"]
        if len(srcs) != len(files):
            notes.append(f"官方段 {section} 的 RoughnessSourceName({len(srcs)}) 与 "
                         f"CorrespondanceFileName({len(files)}) 数量不等，该段不配对")
            continue
        for src, fname in zip(srcs, files):
            pairs.append((src, fname))
    return pairs, notes


def _prod_config_crosscheck(source: str, index_file: Optional[str]) -> Optional[str]:
    """与共享模块 mup_prod_config 的口径对照，分歧只告警不致命（不改它）。"""
    try:
        import mup_prod_config as pc
        official = pc.roughness_source_to_correspondance(source)
    except Exception as exc:  # pragma: no cover - 安装目录缺失时降级
        return f"mup_prod_config 不可用（{exc}），官方配对以本模块解析为准"
    if official is None:
        return None
    if index_file and official.strip().lower() != index_file.strip().lower():
        return (f"mup_prod_config 给出索引文件 {official}，本次使用 {index_file}")
    return None


# --- 目标库取证 -------------------------------------------------------------
def resolve_source(db: str, text: str) -> ImportResult:
    """把用户给的源名解析到 dbo.OgcStream 粗糙度流行。

    接受三种写法：'rough:WC10_2020'（库内 IdOgcData）、'WC10_2020'（去前缀）、
    'ESA10m_2020'（GUI 显示名 / OgcStream.DisplayName）。
    """
    want = str(text or "").strip()
    if not want:
        return ImportResult(False, ImportCode.INPUT, "源名不能为空")
    try:
        streams = _rows(db, "SELECT Id, ISNULL(IdOgcData,''), ISNULL(DisplayName,'') "
                            "FROM dbo.OgcStream WHERE Discriminator="
                            + _lit(DISC_OGC_ROUGHNESS) + " ORDER BY DisplayName;")
    except Exception as exc:
        return ImportResult(False, ImportCode.DB_GUARD, f"无法读取 {db}.dbo.OgcStream: {exc}")
    if not streams:
        return ImportResult(False, ImportCode.PRECONDITION,
                            f"{db} 里没有 {DISC_OGC_ROUGHNESS} 流行（官方 Geoserver 目录未初始化）")
    prefixed = want.lower().startswith(SOURCE_PREFIX)
    low = want.lower()
    exact = [r for r in streams if len(r) >= 2 and r[1].strip().lower() == (low if prefixed else SOURCE_PREFIX + low)]
    if not exact:
        exact = [r for r in streams if len(r) >= 3 and r[2].strip().lower() == low]
    if len(exact) > 1:
        return ImportResult(False, ImportCode.INPUT,
                            f"源名 {want} 命中多行，请写全：{[r[1] for r in exact]}")
    if not exact:
        return ImportResult(False, ImportCode.PRECONDITION,
                            f"库内没有粗糙度源 {want}；可用：" +
                            ", ".join(sorted(r[1] for r in streams if len(r) >= 2)))
    row = exact[0]
    return ImportResult(True, ImportCode.OK, "粗糙度源已解析", data={
        "ogc_stream_id": row[0], "idogc": row[1], "display_name": row[2] if len(row) > 2 else "",
    })


def _resolve_index_file(db: str, source_idogc: str, explicit: Optional[str]
                        ) -> tuple[Optional[dict[str, str]], Optional[ImportResult], list[str]]:
    """索引文件：显式参数优先，其次官方 ini；再落到 dbo.Files 取证行。"""
    name = (explicit or "").strip()
    origin = "--index-file"
    notes: list[str] = []
    if not name:
        pairs, notes = official_pairs()
        if notes:
            notes = list(notes)
        low = source_idogc.strip().lower()
        hits = [f for s, f in pairs if s.strip().lower() == low]
        uniq = []
        for f in hits:
            if f.lower() not in [u.lower() for u in uniq]:
                uniq.append(f)
        if len(uniq) > 1:
            return None, ImportResult(False, ImportCode.INPUT,
                                      f"官方配置给源 {source_idogc} 配了多个索引文件 {uniq}，"
                                      f"请用 --index-file 指定"), notes
        if not uniq:
            return None, ImportResult(
                False, ImportCode.PRECONDITION,
                f"官方配置里查不到 {source_idogc} 的索引文件；"
                f"请用 --index-file 显式给出（候选见 dbo.Files/{DISC_FILE_INDEX}）",
                data={"official_pairs": pairs, "official_notes": notes}), notes
        name, origin = uniq[0], "official_ini"
    try:
        # 索引文件名（显式 --index-file 或官方 ini）是用户/配置文本，走 _sql_text
        # （批次B；ASCII 计划形状零变化，非 ASCII 与代码页无关）。
        found = _rows(db, "SELECT Id, Discriminator, ISNULL(DisplayName,''), ISNULL(Path,''), "
                          "CAST(Size AS varchar) FROM dbo.Files WHERE DisplayName=" + mw._sql_text(name) +
                       " AND Discriminator IN (" +
                       ",".join(_lit(d) for d in CORR_FAMILIES) + ");")
    except Exception as exc:
        return None, ImportResult(False, ImportCode.DB_GUARD, f"无法读取 dbo.Files: {exc}"), notes
    if not found:
        return None, ImportResult(
            False, ImportCode.PRECONDITION,
            f"库内没有索引文件行：DisplayName={name} 且 Discriminator∈"
            + "/".join(CORR_FAMILIES) + f"（来源 {origin}）"), notes
    row = found[0]
    return {"id": row[0], "discriminator": row[1], "display_name": row[2],
            "path": row[3] if len(row) > 3 else "",
            "size": row[4] if len(row) > 4 else ""}, None, notes


# --- 计划 -------------------------------------------------------------------
def _existing_orders(db: str, site_id: str) -> tuple[set[str], Optional[ImportResult]]:
    """站点既有粗糙度行的 FileOrderIndex 集合（只读；stack 判序冲突用）。"""
    try:
        rows = _rows(db, "SELECT Id, ISNULL(FileOrderIndex,0) FROM dbo.EnvironmentData "
                          "WHERE Parent_Id=" + _lit(site_id) +
                          " AND Discriminator IN ("
                          + _lit(DISC_ENV_ROUGHNESS) + "," + _lit(DISC_ENV_ROUGHNESS_DB) +
                          ");")
    except Exception as exc:
        return set(), ImportResult(False, ImportCode.DB_GUARD,
                                   f"无法读取既有粗糙度行的 FileOrderIndex: {exc}")
    return {_num(r[1]) for r in rows if len(r) > 1}, None


def _check_order_available(used: set[str], file_order_index: int,
                           allow_duplicate_order: bool,
                           site_label: str) -> Optional[ImportResult]:
    if allow_duplicate_order:
        return None
    if _num(str(int(file_order_index))) in used:
        return ImportResult(
            False, ImportCode.INPUT,
            f"站点 {site_label} 已有粗糙度行使用 FileOrderIndex={int(file_order_index)}；"
            "顺序相同的叠加无意义。请换一个序号（实测在上=较小值、在线在下=较大值），"
            "或显式加 --allow-duplicate-order")
    return None


def _pick_case(db: str, site_id: str, selector: Optional[str],
               site_label: str = ""
               ) -> tuple[Optional[list[str]], Optional[ImportResult]]:
    """在站点下选 Case：无 --case 且站点多个 Case 时不猜，直接让用户点名。"""
    label = site_label or site_id
    try:
        if selector:
            # Case 名是用户可输中文文本 → Name 分支走 _sql_text；Id 分支只对 ASCII
            # 选择器保留（GUID/ASCII 形状零变化；非 ASCII 的 N'...' 会炸批次）。
            id_pred = ("Id=" + _lit(selector) + " OR "
                       if all(ord(ch) < 128 for ch in str(selector)) else "")
            rows = _rows(db, "SELECT Id, Name FROM dbo.Cases WHERE Parent_Id=" + _lit(site_id) +
                         " AND (" + id_pred + "Name=" + mw._sql_text(selector) + ");")
            if not rows:
                return None, ImportResult(False, ImportCode.PRECONDITION,
                                          f"站点 {label} 下找不到 Case {selector}")
            return rows[0], None
        rows = _rows(db, "SELECT Id, Name FROM dbo.Cases WHERE Parent_Id=" + _lit(site_id) +
                     " ORDER BY Name;")
    except Exception as exc:
        return None, ImportResult(False, ImportCode.DB_GUARD, f"无法读取 dbo.Cases: {exc}")
    if not rows:
        return None, ImportResult(False, ImportCode.PRECONDITION,
                                  f"站点 {label} 没有 Case，无法写 Case_EnvironmentDatas"
                                  "（请先建站点/工况）")
    if len(rows) > 1:
        return None, ImportResult(False, ImportCode.INPUT,
                                  f"站点 {label} 下有 {len(rows)} 个 Case，必须用 --case 指定："
                                  + ", ".join(r[1] if len(r) > 1 else r[0] for r in rows))
    return rows[0], None


def build_plan(spec: RoughnessSpec, db: str) -> ImportResult:
    """出 SQL 前的全部校验：库闸门在 run() 里，这里只做「表单能不能填」的取证。"""
    issues = spec.validate()
    if issues:
        return ImportResult(False, ImportCode.INPUT, "输入不合法", issues=issues)

    try:
        # 站点名是用户可输中文文本 → Name 分支走 _sql_text；Id 分支只对 ASCII 选择器
        # 保留（GUID/ASCII 形状零变化；非 ASCII 的 N'...' 会被 GBK stdin 通道改写
        # 甚至吞引号炸批次，见 mw._sql_name_or_id）。
        sites = _rows(db, "SELECT Id, Name FROM dbo.Sites WHERE " +
                      mw._sql_name_or_id("Name", "Id", spec.site) + ";")
    except Exception as exc:
        return ImportResult(False, ImportCode.DB_GUARD, f"无法读取 {db}.dbo.Sites: {exc}")
    if not sites:
        return ImportResult(False, ImportCode.PRECONDITION, f"站点不存在：{spec.site}")
    if len(sites) > 1:
        return ImportResult(False, ImportCode.INPUT,
                            f"站点名 {spec.site} 命中 {len(sites)} 行，请改用站点 Id")
    site_id, site_name = sites[0][0], sites[0][1] if len(sites[0]) > 1 else ""

    case_row, err = _pick_case(db, site_id, spec.case, site_label=site_name)
    if err:
        return err
    case_id, case_name = case_row[0], case_row[1] if len(case_row) > 1 else ""

    # 来源：OGC 源名或 GeoData 目录条目（后者可指向 OGC 流或已入库文件）
    source_kind = "ogc"
    ogc = {"ogc_stream_id": "", "idogc": "", "display_name": ""}
    entry = None
    if spec.geodata:
        try:
            entry = mel.resolve_entry(db, spec.geodata, mel.NATURE_ROUGHNESS)
        except mel.LibraryError as exc:
            return ImportResult(False, exc.code, exc.message)
        if entry.kind == "file":
            source_kind = "file"
            data_file_id = entry.file_id
            data_file_display_name = entry.file_name or entry.title
            data_file_discriminator = "MTDFileRoughness"
        else:
            ogc = {"ogc_stream_id": entry.ogc_stream_id,
                   "idogc": entry.idogc,
                   "display_name": entry.ogc_display_name or entry.title}
            data_file_id = data_file_display_name = data_file_discriminator = ""
    else:
        resolved = resolve_source(db, spec.source)
        if not resolved.ok:
            return resolved
        ogc = resolved.data
        data_file_id = data_file_display_name = data_file_discriminator = ""

    want_family = INFO_TO_FILE_FAMILY.get(int(spec.info_type))
    file_row = {"id": "", "discriminator": "", "display_name": "", "path": "", "size": ""}
    ini_notes: list[str] = []
    if want_family:
        if source_kind == "file" and not str(spec.index_file or "").strip():
            return ImportResult(
                False, ImportCode.INPUT,
                "文件型粗糙度使用 Index/Code/RGB 数值信息时必须显式给 --index-file"
                "（库内没有与文件源自动配对的官方 ini 条目）")
        file_row, ferr, ini_notes = _resolve_index_file(
            db, ogc.get("idogc", ""), spec.index_file)
        if ferr:
            return ferr
        # 一致性：数值信息与索引文件族必须同族（生产两行观测 + 类型名同族）
        if file_row["discriminator"] != want_family:
            msg = (f"数值信息={spec.info_type} 期望索引文件族 {want_family}，"
                   f"实际 {file_row['discriminator']}（{file_row['display_name']}）")
            if not spec.allow_info_mismatch:
                return ImportResult(False, ImportCode.INPUT,
                                    msg + "；确认无误可加 --allow-info-mismatch")
    elif str(spec.index_file or "").strip():
        # 文件型 RoughValue/CanopyHeight 可无对照表；用户显式给索引文件时仍校验存在性。
        file_row, ferr, ini_notes = _resolve_index_file(db, "", spec.index_file)
        if ferr:
            return ferr

    # 冲突：站点已有粗糙度挂载则拒绝；--replace 让位，--stack 在既有行之外叠加。
    try:
        existing = _rows(db, "SELECT Id, ISNULL(CorrespondenceFile_Id,''), Discriminator "
                             "FROM dbo.EnvironmentData WHERE Parent_Id=" + _lit(site_id) +
                         " AND Discriminator IN ("
                         + _lit(DISC_ENV_ROUGHNESS) + "," + _lit(DISC_ENV_ROUGHNESS_DB) +
                         ") ORDER BY FileOrderIndex, Id;")
    except Exception as exc:
        return ImportResult(False, ImportCode.DB_GUARD, f"无法读取 dbo.EnvironmentData: {exc}")
    retired: list[dict[str, Any]] = []
    if existing and not spec.replace and not spec.stack:
        return ImportResult(False, ImportCode.CONFLICT,
                            f"站点 {site_name} 已有 {len(existing)} 行粗糙度挂载"
                            f"（EnvironmentData={existing[0][0]}）；换源请加 --replace，"
                            "如需在既有挂载之外叠加一层（分幅/多层）请加 --stack",
                            data={"existing": [r[0] for r in existing]})
    if existing and spec.stack:
        used_orders, oerr = _existing_orders(db, site_id)
        if oerr:
            return oerr
        conflict = _check_order_available(used_orders, spec.file_order_index,
                                          spec.allow_duplicate_order, site_name)
        if conflict:
            return conflict
    if existing and spec.replace:
        for row in existing:
            snap, serr = _snapshot_env_row(db, row[0])
            if serr:
                return serr
            # sqlcmd 把 NULL 打成字面量 "NULL"，所以这里显式归零成空串再判
            ds = _rows(db, "SELECT Id, Discriminator, ISNULL(File_Id,''), "
                            "ISNULL(TopographyStream_Id,'') "
                            "FROM dbo.DataSource WHERE EnvironmentData_Id=" + _lit(row[0]) + ";")
            mounts = _rows(db, "SELECT CaseId FROM dbo.Case_EnvironmentDatas "
                            "WHERE EnvironmentDataId=" + _lit(row[0]) + ";")
            retired.append({
                "environment_data_id": row[0],
                "correspondence_file_id": row[1] if len(row) > 1 else "",
                "data_source_id": ds[0][0] if ds else "",
                "data_source_discriminator": ds[0][1] if ds and len(ds[0]) > 1 else "",
                "data_source_file_id": ds[0][2] if ds and len(ds[0]) > 2 else "",
                "ogc_stream_id": ds[0][3] if ds and len(ds[0]) > 3 else "",
                "cases": [m[0] for m in mounts],
                "env_columns": snap["columns"],
                "env_literals": snap["literals"],
            })

    warn_list = [w for w in (
        [_prod_config_crosscheck(ogc["idogc"], file_row["display_name"])]
        if ogc.get("idogc") else [])
        + list(ini_notes or []) if w]

    # 无对照表（RoughValue/CanopyHeight）→ 基础类型 MTDSiteRoughnessData；
    # 有对照表 → MTDSiteRoughnessDataWithDatabase。程序集 `ApplyToModel`
    # 在设置/清空 CorrespondenceFile 时正是这两种模型互相升降。
    env_discriminator = (DISC_ENV_ROUGHNESS_DB if file_row.get("id") else DISC_ENV_ROUGHNESS)
    expected_rows = (len(existing) + 1) if spec.stack else 1

    env_id = str(uuid.uuid4())
    ds_id = str(uuid.uuid4())
    stmts: list[str] = []
    roll: list[str] = []

    # --replace：先摘掉旧挂载三行；回滚里按快照还原
    for old in retired:
        for cid in old["cases"]:
            stmts.append("DELETE FROM dbo.Case_EnvironmentDatas WHERE CaseId=" + _lit(cid) +
                         " AND EnvironmentDataId=" + _lit(old["environment_data_id"]) + ";")
        if old["data_source_id"]:
            stmts.append("DELETE FROM dbo.DataSource WHERE Id=" + _lit(old["data_source_id"]) + ";")
        stmts.append("DELETE FROM dbo.EnvironmentData WHERE Id=" + _lit(old["environment_data_id"]) + ";")

    stmts.append(
        "INSERT INTO dbo.EnvironmentData (Id,Unit,ParentName,Tags_SerializedValue,FileOrderIndex,"
        "AttributName,Density,ValueInformation,Discriminator,CorrespondenceFile_Id,Parent_Id,"
        "XOffset,YOffset,ZOffset,UseRasterization) VALUES ("
        f"{_lit(env_id)},{int(spec.unit)},NULL,{_lit('')},{int(spec.file_order_index)},NULL,"
        f"{int(spec.density)},{int(spec.info_type)},{_lit(env_discriminator)},"
        + (f"{_lit(file_row['id'])},{_lit(site_id)},0,0,0,{int(spec.use_rasterization)});"
           if file_row.get("id") else
           f"NULL,{_lit(site_id)},0,0,0,{int(spec.use_rasterization)});")
    )
    if source_kind == "file":
        stmts.append(
            "INSERT INTO dbo.DataSource (Id,Discriminator,File_Id,TopographyStream_Id,"
            "EnvironmentData_Id) VALUES ("
            f"{_lit(ds_id)},{_lit(DISC_DS_FILE)},{_lit(data_file_id)},NULL,{_lit(env_id)});")
    else:
        stmts.append(
            "INSERT INTO dbo.DataSource (Id,Discriminator,File_Id,TopographyStream_Id,"
            "EnvironmentData_Id) VALUES ("
            f"{_lit(ds_id)},{_lit(DISC_DS_OGC)},NULL,{_lit(ogc['ogc_stream_id'])},{_lit(env_id)});"
        )
    stmts.append(
        "INSERT INTO dbo.Case_EnvironmentDatas (CaseId,EnvironmentDataId) VALUES ("
        f"{_lit(case_id)},{_lit(env_id)});"
    )

    # 回滚逆序：连接行 -> DataSource -> EnvironmentData，再还原让位行
    roll.append("DELETE FROM dbo.Case_EnvironmentDatas WHERE CaseId=" + _lit(case_id) +
                " AND EnvironmentDataId=" + _lit(env_id) + ";")
    roll.append("DELETE FROM dbo.DataSource WHERE Id=" + _lit(ds_id) + ";")
    roll.append("DELETE FROM dbo.EnvironmentData WHERE Id=" + _lit(env_id) + ";")
    for old in retired:
        if old.get("env_columns") and old.get("env_literals"):
            roll.append("INSERT INTO dbo.EnvironmentData (" + ",".join(old["env_columns"]) +
                        ") VALUES (" + ",".join(old["env_literals"]) + ");")
        if old["data_source_id"]:
            roll.append("INSERT INTO dbo.DataSource (Id,Discriminator,File_Id,TopographyStream_Id,"
                        "EnvironmentData_Id) VALUES (" + _lit(old["data_source_id"]) + "," +
                        _lit(old["data_source_discriminator"] or DISC_DS_OGC) + "," +
                        (_lit(old["data_source_file_id"]) if old["data_source_file_id"] else "NULL") +
                        "," + (_lit(old["ogc_stream_id"]) if old["ogc_stream_id"] else "NULL") +
                        "," + _lit(old["environment_data_id"]) + ");")
        for cid in old["cases"]:
            roll.append("INSERT INTO dbo.Case_EnvironmentDatas (CaseId,EnvironmentDataId) VALUES ("
                        + _lit(cid) + "," + _lit(old["environment_data_id"]) + ");")
    # 还原顺序即依赖顺序：EnvironmentData -> DataSource -> Case_EnvironmentDatas（上面已按此拼）
    plan_sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                + "\n".join(stmts) + "\nCOMMIT;\n")
    rollback_sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                    + "\n".join(roll) + "\nCOMMIT;\n")

    plan = WritePlan(spec=spec, env_id=env_id, ds_id=ds_id, site_id=site_id, site_name=site_name,
                     case_id=case_id, case_name=case_name,
                     ogc_stream_id=ogc.get("ogc_stream_id", ""),
                     ogc_id_data=ogc.get("idogc", ""),
                     ogc_display_name=ogc.get("display_name", ""),
                     file_id=file_row.get("id", ""),
                     file_display_name=file_row.get("display_name", ""),
                     file_discriminator=file_row.get("discriminator", ""),
                     source_kind=source_kind, env_discriminator=env_discriminator,
                     geodata_id=entry.id if entry else "",
                     geodata_title=entry.title if entry else "",
                     data_file_id=data_file_id,
                     data_file_display_name=data_file_display_name,
                     data_file_discriminator=data_file_discriminator,
                     expected_roughness_rows=expected_rows,
                     retired=retired, sql=plan_sql, rollback_sql=rollback_sql)
    return ImportResult(True, ImportCode.OK, "写入计划已生成",
                        data={"plan": plan.to_dict(), "plan_obj": plan, "warnings": warn_list})


# --- 写后校验 ---------------------------------------------------------------
NULL_SENTINEL = "~NULL~"

# 让位行快照要还原的全部列（金样粗糙度行只有这些列非 NULL，其余列必须为空才可还原）
ENV_SNAP_COLS = ("Id", "Unit", "ParentName", "Tags_SerializedValue", "FileOrderIndex",
                 "AttributName", "Density", "ValueInformation", "Discriminator",
                 "CorrespondenceFile_Id", "Parent_Id", "XOffset", "YOffset", "ZOffset",
                 "UseRasterization")
ENV_SNAP_INT = {"Unit", "FileOrderIndex", "Density", "ValueInformation", "UseRasterization"}
ENV_SNAP_FLOAT = {"XOffset", "YOffset", "ZOffset"}
ENV_SNAP_REST = (
    "MesoMicro_StartDate", "MesoMicro_EndDate", "MesoMicro_Description",
    "MesoMicro_NorthWestLatitude", "MesoMicro_NorthWestLongitude",
    "MesoMicro_SouthEastLatitude", "MesoMicro_SouthEastLongitude",
    "MesoMicro_TemporalResolution", "MesoMicro_NbLatitude", "MesoMicro_NbLongitude",
    "MesoMicro_HorizontalResInMeter", "MesoMicro_Origin",
    "StabilityClassesCollection_SerializedValue", "MesoMicro_IsTemporalResRegular")


def _num(text: str) -> str:
    """把 sqlcmd 打出的数值统一成可比字符串（0.000000000000000e+000 -> 0）。"""
    s = str(text or "").strip()
    try:
        f = float(s)
    except ValueError:
        return s
    return str(int(f)) if f == int(f) else repr(f)


def _snapshot_env_row(db: str, env_id: str) -> tuple[dict[str, Any], Optional[ImportResult]]:
    """读出将被 --replace 摘掉的旧 EnvironmentData 行，拼成可回滚的字面量。

    fail-closed：若该行还带 MesoMicro / 稳定性集合等本接口不认识的非 NULL 列，直接拒绝
    —— 回滚脚本还原不了它，静默让位等于丢数据。
    """
    sel = ", ".join("ISNULL(CAST([{}] AS nvarchar(max)), @nul)".format(c) for c in ENV_SNAP_COLS)
    extra = " + ".join("CASE WHEN [{}] IS NULL THEN 0 ELSE 1 END".format(c) for c in ENV_SNAP_REST)
    sql = ("SET NOCOUNT ON; DECLARE @nul nvarchar(8) = N'" + NULL_SENTINEL + "';\n"
           "SELECT " + sel + ", " + extra + " FROM dbo.EnvironmentData WHERE Id="
           + _lit(env_id) + ";")
    try:
        rows = _rows(db, sql)
    except Exception as exc:
        return {}, ImportResult(False, ImportCode.DB_GUARD, "无法快照旧挂载行 %s: %s" % (env_id, exc))
    if not rows:
        return {}, ImportResult(False, ImportCode.DB_GUARD, "快照旧挂载行失败（查无此行）: " + env_id)
    row = rows[0]
    if len(row) < len(ENV_SNAP_COLS) + 1:
        return {}, ImportResult(False, ImportCode.DB_GUARD,
                                "快照列数不足（%d < %d）" % (len(row), len(ENV_SNAP_COLS) + 1))
    if _num(row[len(ENV_SNAP_COLS)]) != "0":
        return {}, ImportResult(
            False, ImportCode.INPUT,
            "旧挂载行 %s 含 MesoMicro/稳定性等非粗糙度列数据，本接口无法安全让位还原，"
            "请人工处理（或去掉 --replace）" % env_id)
    literals: list[str] = []
    for idx, col in enumerate(ENV_SNAP_COLS):
        raw = row[idx].strip()
        if raw == NULL_SENTINEL:
            literals.append("NULL")
        elif col in ENV_SNAP_INT:
            literals.append(str(int(float(raw))))
        elif col in ENV_SNAP_FLOAT:
            literals.append(repr(float(raw)))
        else:
            # 快照回读的文本列再写回去：走 _sql_text（ASCII 同 _lit，非 ASCII 与代码页
            # 无关——读回的是真值文本，N'...' 会在 GBK stdin 通道再次改写）。
            literals.append(mw._sql_text(raw))
    return {"columns": list(ENV_SNAP_COLS), "literals": literals}, None


def _verify(db: str, plan: WritePlan) -> ImportResult:
    """写后逐列校验：三行都在、列值与表单口径一致、FK 无孤儿、与地形挂载行并列存在。"""
    checks: list[dict[str, Any]] = []
    try:
        env = _rows(db, "SELECT Unit, Density, ValueInformation, Discriminator, Parent_Id, "
                        "ISNULL(CorrespondenceFile_Id,''), FileOrderIndex, XOffset, YOffset, ZOffset, "
                        "UseRasterization, ISNULL(DATALENGTH(Tags_SerializedValue),-1), "
                        "ISNULL(CAST(ParentName AS varchar(50)),'NULL'), "
                        "ISNULL(CAST(AttributName AS varchar(50)),'NULL') "
                        "FROM dbo.EnvironmentData WHERE Id=" + _lit(plan.env_id) + ";")
        ds = _rows(db, "SELECT Discriminator, ISNULL(File_Id,'NULL'), "
                       "ISNULL(TopographyStream_Id,''), EnvironmentData_Id "
                       "FROM dbo.DataSource WHERE Id=" + _lit(plan.ds_id) + ";")
        ceds = _rows(db, "SELECT CaseId FROM dbo.Case_EnvironmentDatas WHERE EnvironmentDataId=" +
                     _lit(plan.env_id) + ";")
        orphans = _rows(db, "SELECT (SELECT COUNT(*) FROM dbo.DataSource d WHERE "
                            "d.EnvironmentData_Id=" + _lit(plan.env_id) +
                            " AND d.TopographyStream_Id IS NOT NULL AND NOT EXISTS "
                            "(SELECT 1 FROM dbo.OgcStream o WHERE o.Id=d.TopographyStream_Id)), "
                            "(SELECT COUNT(*) FROM dbo.DataSource d WHERE "
                            "d.EnvironmentData_Id=" + _lit(plan.env_id) +
                            " AND d.File_Id IS NOT NULL AND NOT EXISTS "
                            "(SELECT 1 FROM dbo.Files f WHERE f.Id=d.File_Id)), "
                            "(SELECT COUNT(*) FROM dbo.EnvironmentData e WHERE e.Id="
                            + _lit(plan.env_id) + " AND e.CorrespondenceFile_Id IS NOT NULL "
                            "AND NOT EXISTS (SELECT 1 FROM dbo.Files f "
                            "WHERE f.Id=e.CorrespondenceFile_Id)), "
                            "(SELECT COUNT(*) FROM dbo.EnvironmentData e WHERE e.Id="
                            + _lit(plan.env_id) +
                            " AND NOT EXISTS (SELECT 1 FROM dbo.Sites s WHERE s.Id=e.Parent_Id)), "
                            "(SELECT COUNT(*) FROM dbo.Case_EnvironmentDatas c WHERE "
                            "c.EnvironmentDataId=" + _lit(plan.env_id) +
                            " AND NOT EXISTS (SELECT 1 FROM dbo.Cases k WHERE k.Id=c.CaseId));")
        peer = _rows(db, "SELECT Discriminator, COUNT(*) FROM dbo.EnvironmentData WHERE Parent_Id="
                         + _lit(plan.site_id) + " AND Discriminator IN ("
                         + _lit(DISC_ENV_ROUGHNESS) + "," + _lit(DISC_ENV_ROUGHNESS_DB) +
                         "," + _lit(DISC_ENV_OROGRAPHY) +
                         ") GROUP BY Discriminator;")
    except Exception as exc:
        return ImportResult(False, ImportCode.VERIFY, "写后校验读库失败: %s" % exc)

    ok = True

    def _mismatch(name: str, want: str, got: str) -> None:
        nonlocal ok
        if _num(got).lower() != _num(want).lower():
            ok = False
            checks.append({"mismatch": name, "want": want, "got": got})

    want_env = [
        ("Unit", str(int(plan.spec.unit))),
        ("Density", str(int(plan.spec.density))),
        ("ValueInformation", str(int(plan.spec.info_type))),
        ("Discriminator", plan.env_discriminator),
        ("Parent_Id", plan.site_id),
        ("CorrespondenceFile_Id", plan.file_id or ""),
        ("FileOrderIndex", str(int(plan.spec.file_order_index))),
        ("XOffset", "0"), ("YOffset", "0"), ("ZOffset", "0"),
        ("UseRasterization", str(int(plan.spec.use_rasterization))),
        ("TagsLen", "0"),        # 金样是空串 N''，不是 NULL（NULL 会被读成 -1）
        ("ParentName", "NULL"),  # 金样两行均为 NULL
        ("AttributName", "NULL"),
    ]
    got_env = env[0] if env else []
    checks.append({"target": "EnvironmentData", "present": bool(env), "got": got_env,
                   "want": [w for _, w in want_env]})
    if not env or len(got_env) < len(want_env):
        ok = False
        checks.append({"mismatch": "EnvironmentData", "reason": "行缺失或列数不足",
                       "want_len": len(want_env), "got_len": len(got_env)})
    else:
        for idx, (name, want) in enumerate(want_env):
            _mismatch(name, want, got_env[idx])

    if plan.source_kind == "file":
        want_ds = [DISC_DS_FILE, plan.data_file_id, "", plan.env_id]
    else:
        want_ds = [DISC_DS_OGC, "NULL", plan.ogc_stream_id, plan.env_id]
    ds_names = ("Discriminator", "File_Id", "TopographyStream_Id", "EnvironmentData_Id")
    checks.append({"target": "DataSource", "got": ds[0] if ds else None, "want": want_ds})
    if not ds or len(ds[0]) < len(want_ds):
        ok = False
        checks.append({"mismatch": "DataSource", "reason": "行缺失或列数不足"})
    else:
        for idx, want in enumerate(want_ds):
            _mismatch("DataSource." + ds_names[idx], want, ds[0][idx])

    case_list = [c[0] for c in ceds]
    checks.append({"target": "Case_EnvironmentDatas", "got": case_list, "want_case": plan.case_id})
    if plan.case_id not in case_list:
        ok = False
        checks.append({"mismatch": "Case_EnvironmentDatas", "want": plan.case_id, "got": case_list})

    got_orph = [v.strip() for v in (orphans[0][:5] if orphans else [])]
    checks.append({"target": "FK_orphans", "got": got_orph, "want": ["0"] * 5})
    if got_orph != ["0"] * 5:
        ok = False
        checks.append({"mismatch": "FK_orphans", "want": ["0"] * 5, "got": got_orph})

    # 同站点粗糙度行数：非 stack 期望 1；stack 期望「既有行 + 1」。
    # 与地形行并列（同站点两类行互不覆盖）仍保留为提示，不把地形缺失当粗糙度失败。
    got_peer = {r[0]: r[1] for r in peer}
    roughness_rows = (int(_num(got_peer.get(DISC_ENV_ROUGHNESS, "0")) or 0)
                      + int(_num(got_peer.get(DISC_ENV_ROUGHNESS_DB, "0")) or 0))
    checks.append({"target": "peer_with_orography", "got": got_peer,
                   "roughness_rows": roughness_rows,
                   "want_roughness_rows": int(plan.expected_roughness_rows)})
    if roughness_rows < int(plan.expected_roughness_rows):
        ok = False
        checks.append({"mismatch": "roughness_rows",
                       "want": ">=" + str(int(plan.expected_roughness_rows)),
                       "got": str(roughness_rows)})
    if int(_num(got_peer.get(DISC_ENV_OROGRAPHY, "0")) or 0) < 1:
        # 粗糙度可以先于地形挂载；只记录不失败（与旧行为一致：地形不是粗糙度的前置）。
        checks.append({"warning": "site_has_no_orography",
                       "message": "站点尚无地形挂载行；粗糙度行本身合法"})

    message = "挂载行落库校验通过"
    if not ok:
        # 失败时必须把「哪一项、期望什么、实际什么」带进 message：链路/界面只显示
        # message，checks 留在 data 里给日志与复核用，不能让人只看到一句“未通过”。
        detail = ""
        for check in checks:
            name = str(check.get("mismatch") or "").strip()
            if not name:
                continue
            if "want" in check and "got" in check:
                detail = "{}：期望 {}，实际 {}".format(name, check["want"], check["got"])
            elif check.get("reason"):
                detail = "{}：{}".format(name, check["reason"])
            else:
                detail = name
            break
        message = "挂载行落库校验未通过"
        if detail:
            message += "（{}）".format(detail[:400])
    return ImportResult(ok, ImportCode.OK if ok else ImportCode.VERIFY,
                        message, data={"checks": checks})

# --- 落库 -------------------------------------------------------------------
def apply_plan(db: str, plan: WritePlan, allow_prod: bool = False) -> ImportResult:
    if allow_prod is None:  # 防御：不允许悄悄写生产
        return ImportResult(False, ImportCode.DB_GUARD, "内部错误：allow_prod 未显式给出")
    if mw.is_prod_db(db):
        if not allow_prod:
            return ImportResult(False, ImportCode.DB_GUARD,
                                f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    elif not apply_ok(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    ok, out, err = mw._run_sql(db, plan.sql, timeout=180)
    if not ok:
        return ImportResult(False, ImportCode.DB_WRITE, "写入失败: " + (err or out),
                            data={"rollback_hint": "执行 rollback.sql"})
    verified = _verify(db, plan)
    if not verified.ok:
        rb_ok, rb_out, rb_err = mw._run_sql(db, plan.rollback_sql, timeout=180)
        return ImportResult(False, verified.code, verified.message, data={
            "checks": verified.data.get("checks"),
            "auto_rollback": {"ok": rb_ok, "stdout": rb_out, "stderr": rb_err},
        })
    return ImportResult(True, ImportCode.OK, "写入并校验通过", data={
        "verify": verified.data, "sql_output": out})


def apply_ok(db: str) -> bool:
    """写库白名单（与气象/地形/站点接口同一把尺子）。"""
    return mw.apply_ok(db)


# --- 编排 -------------------------------------------------------------------
def run(spec: RoughnessSpec, db: str, apply: bool = False, allow_prod: bool = False,
        out_dir: Optional[Path] = None) -> ImportResult:
    if apply and mw.is_prod_db(db) and not allow_prod:
        return ImportResult(False, ImportCode.DB_GUARD,
                            f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mw.is_prod_db(db) and not apply_ok(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")

    planned = build_plan(spec, db)
    if not planned.ok:
        return planned
    plan: WritePlan = planned.data["plan_obj"]

    work = Path(out_dir) if out_dir else Path(tempfile.gettempdir()) / "roughness_import_out"
    work.mkdir(parents=True, exist_ok=True)
    payload = {
        "spec": {k: v for k, v in spec.__dict__.items()},
        "db": db,
        "plan": plan.to_dict(),
        "warnings": planned.data.get("warnings") or [],
        "note": "零 Vault/零文件写入：只挂接库内已有来源（OGC 流或已登记 GeoData 文件）",
    }
    (work / "plan.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if not apply:
        return ImportResult(True, ImportCode.OK, "dry-run 完成（未写库）", data={
            "plan": plan.to_dict(), "warnings": planned.data.get("warnings") or [],
            "out_dir": str(work)})

    applied = apply_plan(db, plan, allow_prod=allow_prod)
    data = {"plan": plan.to_dict(), "out_dir": str(work),
            "rollback": str(work / "rollback.sql")}
    if not applied.ok:
        data.update(applied.data)
        return ImportResult(False, applied.code, applied.message, data=data)
    data.update(applied.data)
    return ImportResult(True, ImportCode.OK, applied.message, data=data)


# --- CLI --------------------------------------------------------------------
def _alias_int(text: str, table: dict[str, int], label: str) -> int:
    key = str(text).strip().lower()
    if key in table:
        return table[key]
    try:
        return int(text)
    except ValueError:
        raise SystemExit(f"未知 {label}：{text}（可用别名 {sorted(set(table.values()))} 或直接给数值）")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="站点粗糙度挂载导入（模式 B）：EnvironmentData + DataSource + Case_EnvironmentDatas 三行")
    p.add_argument("--site", required=True, help="站点 Name 或 Sites.Id")
    p.add_argument("--case", help="Case Name 或 Cases.Id（站点下有多个 Case 时必填）")
    p.add_argument("--source",
                   help="粗糙度源：rough:WC10_2020 / WC10_2020 / ESA10m_2020 任一写法"
                        "（与 --geodata 二选一）")
    p.add_argument("--geodata",
                   help="资料库条目：dbo.GeoData 的 Id 或 Title（Nature=粗糙度）；"
                        "可指向在线 OGC 流或已入库文件（与 --source 二选一）")
    p.add_argument("--index-file", help="索引/对照表文件名（OGC 源默认按官方 ini 配对；"
                                        "文件型的 Index/Code/RGB 数值信息必须显式给）")
    p.add_argument("--unit", default="meter", help="单位：meter/feet/inch/mile 或 LengthUnit 数值（默认米=10000）")
    p.add_argument("--density", default="normal", help="森林密度：low/normal/high 或 1/2/3（默认中=2）")
    p.add_argument("--info-type", default="index",
                   help="数值信息：roughvalue/canopyheightvalue/code/index/rgb 或 0..4（默认 Index=3）")
    p.add_argument("--file-order-index", type=int, default=0, help="FileOrderIndex（金样=0）")
    p.add_argument("--use-rasterization", action="store_true", help="写 UseRasterization=1（金样=0）")
    p.add_argument("--replace", action="store_true",
                   help="站点已有粗糙度挂载时让位（旧三行删除，回滚脚本可还原）")
    p.add_argument("--stack", action="store_true",
                   help="在既有粗糙度挂载之外再挂一层（分幅/多层；不删既有行）")
    p.add_argument("--allow-duplicate-order", dest="allow_duplicate_order",
                   action="store_true",
                   help="允许与既有行 FileOrderIndex 相同（默认拒绝：同序叠加无意义）")
    p.add_argument("--allow-info-mismatch", action="store_true",
                   help="豁免「数值信息 ↔ 索引文件族」一致性检查")
    p.add_argument("--db", required=True, help="目标数据库名（默认拒绝 MUPLocalDb）")
    p.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    p.add_argument("--danger-write-prod", action="store_true", help="允许写 MUPLocalDb（需人工授权）")
    p.add_argument("--out-dir", help="产物目录（默认系统临时目录/roughness_import_out）")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    spec = RoughnessSpec(
        site=args.site, case=args.case, source=args.source or "",
        geodata=args.geodata, index_file=args.index_file,
        unit=_alias_int(args.unit, LENGTH_UNITS, "单位"),
        density=_alias_int(args.density, FOREST_DENSITIES, "森林密度"),
        info_type=_alias_int(args.info_type, VALUE_INFORMATION, "数值信息"),
        file_order_index=args.file_order_index,
        use_rasterization=1 if args.use_rasterization else 0,
        allow_info_mismatch=args.allow_info_mismatch,
        replace=bool(args.replace),
        stack=bool(args.stack),
        allow_duplicate_order=bool(args.allow_duplicate_order),
    )
    result = run(spec, args.db, apply=args.apply, allow_prod=args.danger_write_prod,
                 out_dir=Path(args.out_dir) if args.out_dir else None)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        if result.data.get("plan"):
            plan = result.data["plan"]
            for k in ("site_name", "case_name", "source_kind", "env_discriminator",
                      "ogc_display_name", "ogc_id_data",
                      "geodata_title", "data_file",
                      "correspondence_file", "environment_data_id", "data_source_id"):
                print(f"  {k}={plan.get(k, '')}")
        for w in result.data.get("warnings") or []:
            print("  warn: " + str(w))
        for issue in result.issues:
            print("  issue: " + issue.code + " " + issue.message)
    return result.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
