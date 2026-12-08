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
  --register-file <分幅文件>（+ --title/--description/--vault-root）
      -> **资料库登记**（把 vault 里未登记的分幅文件登记进资料库，两步走的第一步）
      -> 文件原样复制进 vault 的 DATAFILES\\ROUGHNESS
      -> Files(MTDFileRoughness) 一行 + GeoData(MTDGeoDataFile, Nature=2) 一行
      -> **不做挂载**：挂载仍走既有 --geodata 通路
  --adopt-vault-file <vault 内绝对路径>（+ --vault-root / --title / ...）
      -> **资料库登记（采用模式）**：分幅文件**已经在** vault 里（内网形态），
         只登记、不复制、不写 journal、失败回滚**绝不**删原文件
      -> vault 相对路径取文件**当前**的相对路径（含子目录），不做目录归并
      -> 文件必须 resolve 后落在 --vault-root 内（越界拒绝）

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
  · **挂载通路零 Vault 写入、零文件写入**：来源要么是 Geoserver OGC 流，要么是
    资料库里已登记的文件条目；本地不落任何数据文件，产物只落在 --out-dir
    （默认系统临时目录）。
  · **登记通路**（--register-file）会写文件：只写**显式指定**的副本 vault 根，
     落点 DATAFILES\\ROUGHNESS\\<文件名>；缺 --vault-root 一律报错（绝不回退生产
    Vault），副本库配生产 vault 由 copy_vault_guard 拒绝（fail-closed）。
  · **采用通路**（--adopt-vault-file）**一个字节都不写**：文件已在 vault 里，
    只写库里的两行；不复制、不写文件 journal、任何失败路径都不删原文件；
    守卫换成「待采用文件必须落在 --vault-root 内」（越界拒绝）。
  · 不启动 MUP、不触 HASP/GUI、不触发 CFD/综合/WRA 计算。
  · 单事务（XACT_ABORT）+ 回滚脚本 + 写后逐列校验；站点已有粗糙度挂载默认拒绝（fail-closed），
    --replace 才让位（让位行做快照回滚）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import mup_environment_library as mel
import mup_file_journal
import mup_text_decode as mtd
import mup_vault_write as mvw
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
    "RegisterSpec",
    "RegisterPlan",
    "official_pairs",
    "list_index_files",
    "IndexFileListError",
    "resolve_source",
    "build_plan",
    "apply_plan",
    "run",
    "build_register_plan",
    "apply_register_plan",
    "run_register",
    "build_adopt_plan",
    "run_adopt",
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


# 索引文件清单的 dropdown 组：Index 是主对照表；Code/RGB 是同一族的数值信息族，
# 默认只列 Index（文件型源的缺省 info-type=index），需要时调用方可显式传 families。
INDEX_FILE_FAMILY_LABELS = {
    DISC_FILE_INDEX: "Index（索引/对照表）",
    DISC_FILE_CODE: "Code（代码值）",
    DISC_FILE_RGB: "RGB（色值/高度）",
}


class IndexFileListError(RuntimeError):
    """候选索引文件清单读取失败（带 ImportCode，供 UI/CLI 说人话）。"""

    def __init__(self, code, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def list_index_files(db: str, families: Optional[tuple[str, ...]] = None
                     ) -> list[dict[str, str]]:
    """库内可选的粗糙度对照表文件（只读，给预览⑤的下拉用）。

    `dbo.Files` 里同一 Discriminator 家族可能有多份文件（不同分幅/不同年份的
    对照表）。这里只返回**选择所需的最小事实**：显示名、判别值、路径、大小。
    不替用户猜哪一份匹配当前源——那是 `_resolve_index_file`/写者的职责；
    本函数只把库内候选摊开，选择由操作员做。

    DisplayName 重复时保留第一行（与 `_resolve_index_file` 取第一行的事实一致），
    并在 `duplicate_names` 里显式标出，避免下拉里两个一模一样却指向不同文件的项
    让人误选。
    """
    fam = tuple(families or (DISC_FILE_INDEX,))
    bad = [item for item in fam if item not in CORR_FAMILIES]
    if bad:
        raise ValueError("未知粗糙度对照表家族：{}（允许 {}）".format(
            bad, list(CORR_FAMILIES)))
    sql = ("SELECT Id, Discriminator, ISNULL(DisplayName,''), ISNULL(Path,''), "
           "CAST(Size AS varchar(30)) FROM dbo.Files WHERE Discriminator IN ("
           + ",".join(_lit(item) for item in fam) + ") ORDER BY DisplayName, Id;")
    try:
        rows = _rows(db, sql)
    except Exception as exc:  # noqa: BLE001 —— 统一转错误代数
        raise IndexFileListError(
            ImportCode.DB_GUARD,
            "无法读取 dbo.Files 的粗糙度对照表清单: {}".format(exc)) from exc
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    duplicates: list[str] = []
    for row in rows or []:
        row = list(row) + [""] * (5 - len(row))
        name = str(row[2] or "").strip()
        if not name:
            continue  # 无显示名无法用 --index-file 选择；不制造空下拉项
        low = name.lower()
        if low in seen:
            if name not in duplicates:
                duplicates.append(name)
            continue
        seen.add(low)
        out.append({
            "id": str(row[0] or ""),
            "discriminator": str(row[1] or ""),
            "family": INDEX_FILE_FAMILY_LABELS.get(str(row[1] or ""), str(row[1] or "")),
            "display_name": name,
            "path": str(row[3] or ""),
            "size": str(row[4] or ""),
        })
    if duplicates:
        for item in out:
            if item["display_name"] in duplicates:
                item["duplicate_names"] = "1"
    return out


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
        text = mtd.read_text_auto(path)[0]
    except (OSError, mtd.TextDecodeError):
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
            try:
                # sqlcmd 把 NULL 打成字面量 "NULL"，所以这里显式归零成空串再判
                ds = _rows(db, "SELECT Id, Discriminator, ISNULL(File_Id,''), "
                                "ISNULL(TopographyStream_Id,'') "
                                "FROM dbo.DataSource WHERE EnvironmentData_Id=" + _lit(row[0]) +
                                " ORDER BY Id;")
                mounts = _rows(db, "SELECT CaseId FROM dbo.Case_EnvironmentDatas "
                                "WHERE EnvironmentDataId=" + _lit(row[0]) + ";")
            except Exception as exc:
                return ImportResult(False, ImportCode.DB_GUARD,
                                    f"无法快照旧挂载子行: {exc}")
            if not ds:
                # 0 条 DataSource 是异常形态：删 ENV 可能触发 FK，且回滚无从还原子行。
                # 不猜、不补行，交人工检查。
                return ImportResult(
                    False, ImportCode.INPUT,
                    f"旧粗糙度挂载行 {row[0]} 没有 DataSource 子行，无法安全执行 --replace"
                    "（不猜测缺失子行；请人工检查该 EnvironmentData 后重试）")
            data_sources = [
                {
                    "id": r[0],
                    "discriminator": r[1] if len(r) > 1 else "",
                    "file_id": r[2] if len(r) > 2 else "",
                    "stream_id": r[3] if len(r) > 3 else "",
                }
                for r in ds
            ]
            retired.append({
                "environment_data_id": row[0],
                "correspondence_file_id": row[1] if len(row) > 1 else "",
                "data_sources": data_sources,
                # 兼容字段：只描述第一条子行；删除/回滚一律走 data_sources。
                "data_source_id": data_sources[0]["id"],
                "data_source_discriminator": data_sources[0]["discriminator"],
                "data_source_file_id": data_sources[0]["file_id"],
                "ogc_stream_id": data_sources[0]["stream_id"],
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
    # P1-2（只加注，不改行为）：文件型粗糙度基类行 `MTDSiteRoughnessData` 与
    # Density/ValueInformation 的组合为 IL 推断，生产库零金样，未经 MUP GUI 验收。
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
        for ds in old["data_sources"]:
            stmts.append("DELETE FROM dbo.DataSource WHERE Id=" + _lit(ds["id"]) + ";")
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
    for old in reversed(retired):
        if old.get("env_columns") and old.get("env_literals"):
            roll.append("INSERT INTO dbo.EnvironmentData (" + ",".join(old["env_columns"]) +
                        ") VALUES (" + ",".join(old["env_literals"]) + ");")
        for ds in reversed(old["data_sources"]):
            roll.append("INSERT INTO dbo.DataSource (Id,Discriminator,File_Id,TopographyStream_Id,"
                        "EnvironmentData_Id) VALUES (" + _lit(ds["id"]) + "," +
                        _lit(ds["discriminator"] or DISC_DS_OGC) + "," +
                        (_lit(ds["file_id"]) if ds["file_id"] else "NULL") +
                        "," + (_lit(ds["stream_id"]) if ds["stream_id"] else "NULL") +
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
# DataSource.TopographyStream_Id 的 SQL NULL 哨兵（与 mup_terrain_import 同一口径）。
# 上面 NULL_SENTINEL 是快照回读哨兵（必须选真值不可能出现的串），两者用途不同。
SQL_NULL_SENTINEL = "NULL"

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
                       "ISNULL(DataSource.TopographyStream_Id,'" + SQL_NULL_SENTINEL + "'), "
                       "EnvironmentData_Id "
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
        want_ds = [DISC_DS_FILE, plan.data_file_id, SQL_NULL_SENTINEL, plan.env_id]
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


# --- 资料库登记写者（文件型粗糙度分幅 → Files + GeoData 两行）----------------
# 证据来源（2026-11-23，MUP 1.10.1 程序集 IL 反编译 + 生产库只读取证；
# 完整取证记录见 _dispatch/wave-2026-11-23/w1_evidence.md，IL 片段同目录 IL/）：
#   · MTD.File.Model.NatureType：Orography=1 / Roughness=2
#   · MTD.File.Model.ExtensionType：XYZ=2 / MAP=7 / SHP=9 / CHM=10 / TIF=5 / TIFF=6
#   · MTDFileEnvironmentBase::InitializeNatureTopography：
#       MTDFileRoughness → NatureType=2、IsInputByUser=true、
#       PathResolver=MTDPath.RoughnessFile、允许扩展名 {XYZ,MAP,SHP,CHM,TIFF,TIF}
#   · MTDPath.RoughnessFolder = ["DATAFILES","ROUGHNESS"]
#     ⇒ vault 子目录 DATAFILES\ROUGHNESS（与 mup_environment_library 的
#       NATURE_ROUGHNESS 目录口径一致）
#   · MTD.GeoData.Services.MTDGeoDataService::CreateNewGeoDataFor（文件重载）：
#       GetFileTypeForNatureType(2) 必须恰好命中 1 个类型 → GetNewPath(fileType)
#       → fileService.CreateNewLocalFile(path, fileType, 0, sourceFullName, 1)
#         （原样复制字节进 vault；路径已占用抛 MTDFilePathAlreadyTakenException）
#       → new MTDGeoDataFile(file, nature)：File(=File_Id) / FileName /
#         FileExtension / Size / Nature
#       → CreatorId / OwnerId / CreationDate / AccessLevel
#       → 给定 EPSG 才 ComputeFootprint（FootprintJSON + Epsg=Int32.Parse(epsg)）
#       ※ Title **不在**这里赋值（由创建表单提供）→ 本写者从 --title 取，
#         默认取文件名去扩展名
#   · MTD.File.Model.RemoteFileState.Alive = 0 ⇒ Files.RemoteStatus=0
#   · Files.Hash = 文件字节的 16 字节 MD5（生产金样 CB_POC_TERRAIN_20261104
#     实测：vault 文件 MD5 == Files.Hash），Files.Size = 字节长度
ROUGHNESS_REL = "DATAFILES\\ROUGHNESS"
DISC_FILE_ROUGHNESS = "MTDFileRoughness"
DISC_GEODATA_FILE = "MTDGeoDataFile"
NATURE_ROUGHNESS = 2
FILE_EXTENSION_TIF = 5
FILE_EXTENSION_TIFF = 6
DEFAULT_TARGET_EPSG = 4531
# ExtensionType 枚举值（MTD.File.Model.ExtensionType 反射）
EXTENSION_BY_SUFFIX = {"xyz": 2, "map": 7, "shp": 9, "chm": 10, "tif": 5, "tiff": 6}
# MUP 允许的粗糙度文件扩展名全集（IL：InitializeNatureTopography 的 6 种）
ROUGHNESS_ALLOWED_SUFFIXES = ("xyz", "map", "shp", "chm", "tiff", "tif")
# 本写者**只**落地 GeoTIFF：XYZ/MAP/SHP/CHM 的 WGS84 footprint 口径只存在于
# 程序集内的 MTDGisFileHelper.getBoundingBoxInWGS84，本仓无等价实现 →
# fail-closed 拒绝登记，不猜（见 w1_evidence.md「缺口」一节）。
GEOTIFF_SUFFIXES = ("tif", "tiff")


@dataclass
class RegisterSpec:
    """「把一个粗糙度分幅文件登记进资料库」的表单值。

    对应 MUP GUI「资料库 → 粗糙度 → 新建」的文件型导入（IL：
    MTDGeoDataService::CreateNewGeoDataFor 的文件重载）。**不含挂载**——
    登记与挂载是两步：登记只写 Files + GeoData 两行；把条目挂到站点仍走
    既有 --geodata 通路（本写者不做「登记时顺便挂载」）。
    """
    file_path: Path
    title: str = ""                 # GeoData.Title（默认取文件名去扩展名）
    description: str = ""           # GeoData.Description（默认空串 N''）
    access_level: int = 2           # 金样=2（Private）
    owner_id: Optional[str] = None
    owner_login: Optional[str] = None
    target_epsg: int = DEFAULT_TARGET_EPSG

    def validate(self) -> list[mw.ImportIssue]:
        issues: list[mw.ImportIssue] = []
        if int(self.access_level) not in (0, 1, 2):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "访问级别只能是 0/1/2"))
        if int(self.target_epsg) <= 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "EPSG 必须为正整数"))
        p = Path(self.file_path)
        if not p.is_file():
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"源文件不存在: {p}"))
            return issues
        suffix = p.suffix.lower().lstrip(".")
        if suffix not in ROUGHNESS_ALLOWED_SUFFIXES:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"扩展名 .{suffix} 不在 MUP 允许的粗糙度文件扩展名集合 "
                f"{list(ROUGHNESS_ALLOWED_SUFFIXES)}"
                "（IL: MTDFileEnvironmentBase.InitializeNatureTopography）"))
        elif suffix not in GEOTIFF_SUFFIXES:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"本写者只实现 GeoTIFF（.tif/.tiff）登记；.{suffix} 的 WGS84 "
                "footprint 口径只在 MUP 程序集内"
                "（MTDGisFileHelper.getBoundingBoxInWGS84），本仓无等价实现，"
                "拒绝登记（fail-closed）"))
        return issues


@dataclass
class RegisterPlan:
    """登记计划：Files 一行 + GeoData 一行（同一事务）。

    `copy_file=True` = 复制模式（--register-file）：源文件在 vault 外，
    apply 时把它复制进 vault 的 vault_rel_path；
    `copy_file=False` = 采用模式（--adopt-vault-file）：文件**已经在** vault 里，
    不复制、不写 journal、失败回滚**绝不**删原文件。
    """
    spec: RegisterSpec
    file_id: str
    geodata_id: str
    display_name: str
    title: str
    vault_rel_path: str
    footprint: str
    epsg: int
    file_extension: int
    owner_id: str
    size_bytes: int
    md5: bytes
    source_path: Path
    sql: str = ""
    rollback_sql: str = ""
    copy_file: bool = True

    @property
    def mode(self) -> str:
        return "register" if self.copy_file else "adopt"

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_id": self.file_id,
            "geodata_id": self.geodata_id,
            "display_name": self.display_name,
            "title": self.title,
            "vault_rel_path": self.vault_rel_path,
            "epsg": self.epsg,
            "file_extension": self.file_extension,
            "nature": NATURE_ROUGHNESS,
            "size_bytes": self.size_bytes,
            "md5": self.md5.hex().upper(),
            "owner_id": self.owner_id,
            "source_path": str(self.source_path),
            "footprint_len": len(self.footprint),
            "discriminator_file": DISC_FILE_ROUGHNESS,
            "discriminator_geodata": DISC_GEODATA_FILE,
            "access_level": int(self.spec.access_level),
            "description": self.spec.description or "",
            "mode": self.mode,
            "copy_file": bool(self.copy_file),
        }


def _sql_hex(data: bytes) -> str:
    """二进制列字面量（Files.Hash 为 16 字节 MD5）。"""
    return "0x" + data.hex().upper()


def _resolve_register_vault(explicit) -> tuple[Any, Optional[Path]]:
    """返回 (写入用 vault 后端, 生产 vault 根或 None)。

    写入源**必须**显式给（--vault-root，本地目录或 ``ftp://`` URI）：缺省一律
    报错，绝不静默回退生产 Vault——副本库写入把 .tif 落进生产 Vault 时，
    rollback.sql 只删库行、不清理文件（与 mup_terrain_import 同口径）。
    P0-4：连接配置声明 FTP 时，本地空壳由 ``mvw.build`` 拒绝。
    """
    import mup_paths  # 唯一解析器（env -> ini -> 盘符）
    prod = mup_paths.production_vault_root()
    if not explicit:
        raise RuntimeError(
            "必须显式 --vault-root（副本 vault 或 ftp:// URI）；缺省不回退生产 Vault")
    try:
        backend = mvw.build(explicit, require_dir=True)
    except mvw.VaultConfigError as exc:
        raise RuntimeError(str(exc)) from exc
    return backend, (Path(prod) if prod else None)


def _vault_note(backend, prod_root: Optional[Path]) -> dict:
    """payload 里的 vault 摘要：本地根照旧，FTP 用公开 URI（不含口令）。"""
    note = {"kind": backend.kind,
            "production_root": str(prod_root) if prod_root else None}
    if backend.kind == mvw.KIND_LOCAL:
        note["write_root"] = str(backend.root)
    else:
        info = backend.describe()
        note["write_root"] = info.get("uri", "")
        note["ftp_user"] = info.get("user", "")
    return note


def _register_conflicts(db: str, title: str, rel_path: str) -> list[mw.ImportIssue]:
    """同名/同路径冲突拒绝（fail-closed）。"""
    issues: list[mw.ImportIssue] = []
    try:
        if mw._query_rows(db, f"SELECT TOP 1 Id FROM dbo.Files WHERE Path={mw._sql_text(rel_path)};"):
            issues.append(mw.ImportIssue(mw.ImportCode.CONFLICT,
                                         f"Files.Path 已存在: {rel_path}"))
        if mw._query_rows(db, f"SELECT TOP 1 Id FROM dbo.GeoData WHERE Title={mw._sql_text(title)};"):
            issues.append(mw.ImportIssue(mw.ImportCode.CONFLICT,
                                         f"GeoData.Title 已存在: {title}"))
    except Exception as exc:
        issues.append(mw.ImportIssue(mw.ImportCode.DB_GUARD, f"无法读取目标库: {exc}"))
    return issues


def existing_registration(db: str, title: str, rel_path: str,
                          size_bytes: Optional[int] = None,
                          md5: Optional[bytes] = None) -> dict:
    """只读：同名粗糙度 GeoData + 同路径 Files 的既有登记事实（skip 判据）。

    与地形 `terrain_io.existing_registration` 同口径：两侧各 1 行、File_Id 互指、
    类别判别值正确；`skip_ok` 另要求 Size/Hash 与本次源文件一致。粗糙度写者暂无
    「删除重建」路径，链级 skip 只做沿用（归属接管在编排层完成）。
    """
    out: dict = {"checked": False, "exists": False, "duplicate": False,
                 "title": str(title or ""), "rel": str(rel_path or ""),
                 "file_id": "", "geodata_id": "", "file_size": 0, "geodata_size": 0,
                 "file_hash_hex": "", "epsg": 0, "owner_id": "", "owner_login": "",
                 "access_level": -1, "linked_ok": False, "skip_ok": False,
                 "reason": ""}
    try:
        counts = mw._query_rows(
            db,
            "SELECT (SELECT COUNT(*) FROM dbo.GeoData WHERE Title=" +
            mw._sql_text(out["title"]) + "),"
            "(SELECT COUNT(*) FROM dbo.Files WHERE Path=" +
            mw._sql_text(out["rel"]) + ");")
        n_title = int(counts[0][0]) if counts and counts[0] else 0
        n_path = int(counts[0][1]) if counts and len(counts[0]) > 1 else 0
        out["checked"] = True
        if not n_title and not n_path:
            return out
        out["exists"] = True
        if n_title > 1 or n_path > 1:
            out["duplicate"] = True
            out["reason"] = ("同名 GeoData {} 行 / 同路径 Files {} 行，无法确定沿用哪一条"
                             .format(n_title, n_path))
            return out
        grows = mw._query_rows(
            db,
            "SELECT g.Id, ISNULL(g.File_Id,''), ISNULL(g.Size,0), ISNULL(g.Epsg,0), "
            "ISNULL(g.OwnerId,''), ISNULL(g.AccessLevel,-1), ISNULL(g.Discriminator,''), "
            "ISNULL(g.Nature,-1) "
            "FROM dbo.GeoData g WHERE g.Title=" + mw._sql_text(out["title"]) +
            " ORDER BY g.Id;")
        frows = mw._query_rows(
            db,
            "SELECT f.Id, ISNULL(f.Size,0), ISNULL(DATALENGTH(f.Hash),0), "
            "ISNULL(CONVERT(varchar(max), f.Hash, 2),''), ISNULL(f.Discriminator,'') "
            "FROM dbo.Files f WHERE f.Path=" + mw._sql_text(out["rel"]) +
            " ORDER BY f.Id;")
        if not grows or not frows:
            out["reason"] = "同名 GeoData 与同路径 Files 不是成对存在（只有一侧）"
            return out
        g, f = grows[0], frows[0]
        out.update({
            "geodata_id": g[0], "file_id": f[0],
            "geodata_size": int(g[2] or 0), "epsg": int(g[3] or 0),
            "owner_id": g[4], "owner_login": mw.owner_login_for(db, g[4]),
            "access_level": int(g[5] or -1),
        })
        out["file_size"] = int(f[1] or 0)
        hash_len = int(f[2] or 0)
        out["file_hash_hex"] = str(f[3] or "").strip().lower()
        linked = (g[6] == DISC_GEODATA_FILE and int(g[7] or 0) == NATURE_ROUGHNESS
                  and f[4] == DISC_FILE_ROUGHNESS
                  and str(g[1] or "").strip() == str(f[0] or "").strip())
        if not linked:
            out["reason"] = "既有 GeoData/File 行的判别值或 File_Id 关联不是「粗糙度文件」形态"
            return out
        out["linked_ok"] = True
        problems: list[str] = []
        if size_bytes is not None and (out["file_size"] != int(size_bytes)
                                       or out["geodata_size"] != int(size_bytes)):
            problems.append("既有登记大小与本次源文件不一致")
        if md5 is not None:
            if hash_len != 16:
                problems.append("既有 Files.Hash 为空或长度不是 16 字节")
            elif not out["file_hash_hex"] or out["file_hash_hex"] != md5.hex():
                problems.append("既有 Files.Hash 读不出或与本次源文件 MD5 不一致")
        if problems:
            out["reason"] = "；".join(problems)
            return out
        out["skip_ok"] = True
        return out
    except Exception as exc:  # noqa: BLE001
        out["checked"] = False
        out["reason"] = "读取既有登记失败: {}".format(exc)
        return out


def _case_env_linked(db: str, case_id: str, env_id: str) -> tuple[bool, str]:
    """既有挂载是否已关联到本次 Case；读不清一律按「未关联」返回（fail-closed）。"""
    try:
        linked = _rows(db, "SELECT COUNT(*) FROM dbo.Case_EnvironmentDatas "
                       "WHERE CaseId=" + _lit(case_id)
                       + " AND EnvironmentDataId=" + _lit(env_id) + ";")
        if linked and str(linked[0][0]).strip() not in ("", "0"):
            return True, ""
    except Exception as exc:  # noqa: BLE001 —— 探测不清按未挂载处理
        return False, "无法确认本 Case 的挂载关联：{}".format(exc)
    return False, "既有挂载未挂到本 Case（缺 Case_EnvironmentDatas 行）"


def existing_file_mount(db: str, file_id: str, site: str,
                        case=None, verify_case: bool = False) -> dict:
    """只读：站点是否已挂着这条粗糙度 File（链级 skip 前确认挂载没丢）。

    ``verify_case=True`` 时还要求既有挂载已通过 Case_EnvironmentDatas 挂到本次
    Case——否则跳过后本 Case 实际看不到粗糙度，属于静默缺数据，不算「已建好」。
    """
    out = {"checked": False, "mounted": False, "site_has_mount": False,
           "env_id": "", "reason": ""}
    try:
        rows = mw._query_rows(
            db,
            "SELECT ds.EnvironmentData_Id, e.Discriminator, s.Id "
            "FROM dbo.DataSource ds "
            "JOIN dbo.EnvironmentData e ON e.Id=ds.EnvironmentData_Id "
            "JOIN dbo.Sites s ON s.Id=e.Parent_Id "
            f"WHERE ds.File_Id={mw._sql_literal(file_id)} "
            f"AND e.Discriminator IN ({mw._sql_literal(DISC_ENV_ROUGHNESS)},"
            f"{mw._sql_literal(DISC_ENV_ROUGHNESS_DB)}) "
            f"AND ({mw._sql_name_or_id('s.Name', 's.Id', site)});")
    except Exception as exc:  # noqa: BLE001
        out["reason"] = "读取站点粗糙度挂载失败: {}".format(exc)
        return out
    out["checked"] = True
    out["site_has_mount"] = bool(rows)
    if rows:
        out["mounted"] = True
        out["env_id"] = rows[0][0]
        if verify_case:
            site_id = str(rows[0][2] if len(rows[0]) > 2 else "")
            if not site_id:
                out["mounted"] = False
                out["reason"] = "无法确定站点 Id，不能确认既有挂载属于本 Case"
                return out
            case_row, case_err = _pick_case(db, site_id, case, site_label=str(site))
            if case_err is not None:
                out["mounted"] = False
                out["reason"] = "无法确定本次 Case：{}".format(case_err.message)
                return out
            linked, lreason = _case_env_linked(db, str(case_row[0]), out["env_id"])
            if not linked:
                out["mounted"] = False
                out["reason"] = lreason
    return out


def existing_geodata_mount(db: str, geodata: str, index_file: Optional[str],
                           site: str, info_type=None, unit=None,
                           density=None, case=None,
                           allow_info_mismatch=False) -> dict:
    """只读：站点是否已挂载与「--geodata + --index-file」同源的粗糙度。

    链级沿用（``--vault-on-existing skip/replace``）在跳过写者之前用它确认既有
    挂载与本次工作簿同源：数据文件（或同名文件）、对照表、单位/密度/数值信息
    一致，**且既有挂载已通过 Case_EnvironmentDatas 挂到本次 Case**，才算「这一步
    已经建好」。任何一项**明确不一致**都返回 ``equivalent=False``，调用方继续
    保持 fail-closed，不把不同配置静默当成已挂载；只有站点级 EnvironmentData
    而没有本 Case 的关联行时同样不算，否则跳过后本 Case 实际看不到粗糙度。

    返回 ``{checked, mounted, equivalent, site_has_mount, reason, env_id,
    geodata_id, geodata_title, data_file_id, correspondence_file_id, owner_id,
    note}``；``mounted`` 指同源挂载，``site_has_mount`` 指站点存在**任何**
    粗糙度挂载（写者冲突闸门按站点判，链级预检要据此提前停链）。
    """
    out = {"checked": False, "mounted": False, "equivalent": False,
           "site_has_mount": False, "reason": "", "env_id": "",
           "geodata_id": "", "geodata_title": "", "data_file_id": "",
           "correspondence_file_id": "", "owner_id": "", "note": ""}
    if not str(site or "").strip():
        out["checked"] = True
        out["reason"] = "未指定站点，无法确认既有挂载"
        return out
    if not str(geodata or "").strip():
        out["checked"] = True
        out["reason"] = "未提供 --geodata（OGC 源沿用不在链级覆盖内）"
        return out
    try:
        entry = mel.resolve_entry(db, str(geodata), mel.NATURE_ROUGHNESS)
    except mel.LibraryError as exc:
        out["checked"] = True
        out["reason"] = "目录条目无法解析：{}".format(exc.message)
        return out
    out["geodata_id"] = entry.id
    out["geodata_title"] = entry.title
    if entry.kind != "file":
        out["checked"] = True
        out["reason"] = ("目录条目不是已登记文件源（{}），链级沿用只覆盖文件型"
                         .format(entry.kind))
        return out
    out["data_file_id"] = entry.file_id

    try:
        want_info = int(_alias_int(str(info_type or "index"),
                                   VALUE_INFORMATION, "数值信息"))
        want_unit = int(_alias_int(str(unit or "meter"), LENGTH_UNITS, "单位"))
        want_density = int(_alias_int(str(density or "normal"),
                                      FOREST_DENSITIES, "森林密度"))
    except (SystemExit, ValueError):
        out["checked"] = True
        out["reason"] = "单位/森林密度/数值信息无法解析"
        return out

    want_family = INFO_TO_FILE_FAMILY.get(want_info)
    corr_id = ""
    if want_family and not str(index_file or "").strip():
        out["checked"] = True
        out["reason"] = ("文件型粗糙度使用 Index/Code/RGB 时必须显式给 --index-file，"
                         "无法确认既有挂载与本次同源")
        return out
    if str(index_file or "").strip():
        file_row, ferr, _notes = _resolve_index_file(db, "", index_file)
        if ferr is not None:
            out["checked"] = True
            out["reason"] = "索引文件无法解析：{}".format(ferr.message)
            return out
        if want_family and file_row["discriminator"] != want_family \
                and not allow_info_mismatch:
            out["checked"] = True
            out["reason"] = ("数值信息={} 期望索引文件族 {}，实际 {}"
                             .format(want_info, want_family,
                                     file_row["discriminator"]))
            return out
        corr_id = str(file_row.get("id") or "")
    out["correspondence_file_id"] = corr_id

    try:
        sites = _rows(db, "SELECT Id, Name FROM dbo.Sites WHERE "
                      + mw._sql_name_or_id("Name", "Id", str(site)) + ";")
        if not sites:
            out["checked"] = True
            out["reason"] = "站点不存在：{}".format(site)
            return out
        if len(sites) > 1:
            out["checked"] = True
            out["reason"] = ("站点名 {} 命中 {} 行，无法确认既有挂载（请改用站点 Id）"
                             .format(site, len(sites)))
            return out
        site_id = str(sites[0][0])
        case_row, case_err = _pick_case(db, site_id, case,
                                        site_label=str(sites[0][1]
                                                       if len(sites[0]) > 1 else site))
        if case_err is not None:
            out["checked"] = True
            out["reason"] = "无法确定本次 Case：{}".format(case_err.message)
            return out
        case_id = str(case_row[0])
        rows = _rows(db,
                     "SELECT e.Id, ISNULL(e.CorrespondenceFile_Id,''), "
                     "CONVERT(varchar(20), e.Unit), "
                     "CONVERT(varchar(20), e.Density), "
                     "CONVERT(varchar(20), e.ValueInformation), "
                     "ISNULL(ds.File_Id,''), ISNULL(f.DisplayName,'') "
                     "FROM dbo.EnvironmentData e "
                     "LEFT JOIN dbo.DataSource ds ON ds.EnvironmentData_Id=e.Id "
                     "LEFT JOIN dbo.Files f ON f.Id=ds.File_Id "
                     "WHERE e.Parent_Id=" + _lit(site_id) + " AND e.Discriminator IN ("
                     + _lit(DISC_ENV_ROUGHNESS) + "," + _lit(DISC_ENV_ROUGHNESS_DB) + ");"
                     )
        owner = _rows(db, "SELECT ISNULL(OwnerId,'') FROM dbo.GeoData WHERE Id="
                      + _lit(entry.id) + ";")
    except Exception as exc:  # noqa: BLE001 —— 探测失败不得当成「未挂载」
        out["reason"] = "读取站点粗糙度挂载失败：{}".format(exc)
        return out
    out["checked"] = True
    out["site_has_mount"] = bool(rows)
    if owner and owner[0]:
        out["owner_id"] = str(owner[0][0] or "")

    def _known(text: str) -> Optional[str]:
        raw = str(text or "").strip()
        if not raw or raw.upper() == "NULL":
            return None
        try:
            return _num(raw)
        except (ValueError, TypeError):
            return None

    mismatches: list[str] = []
    for row in rows:
        if len(row) < 7:
            continue
        env_id, corr, unit_txt, density_txt, info_txt, file_id, file_name = row[:7]
        same_file = str(file_id or "") == str(entry.file_id)
        name_match = (not same_file and entry.file_name
                      and str(file_name or "").strip()
                      and str(file_name).strip() == str(entry.file_name))
        if not same_file and not name_match:
            continue
        out["mounted"] = True
        corr_mismatch = bool(corr_id) and str(corr or "") != corr_id
        unit_val = _known(unit_txt)
        density_val = _known(density_txt)
        info_val = _known(info_txt)
        unit_mismatch = unit_val is not None and unit_val != str(want_unit)
        density_mismatch = density_val is not None and density_val != str(want_density)
        info_mismatch = info_val is not None and info_val != str(want_info)
        if not (corr_mismatch or unit_mismatch or density_mismatch or info_mismatch):
            linked, lreason = _case_env_linked(db, case_id, env_id)
            if not linked:
                mismatches.append(lreason)
                continue
            out["equivalent"] = True
            out["env_id"] = env_id
            out["reason"] = ("站点已挂载同源粗糙度（EnvironmentData={}），"
                             "无需重复挂载".format(env_id))
            if name_match and not same_file:
                out["note"] = ("既有挂载使用同名文件但不同登记行（File_Id={}），"
                               "按同源沿用".format(file_id or "?"))
            return out
        if corr_mismatch:
            mismatches.append("对照表不一致（既有 {} / 本次 {}）".format(
                corr or "无", corr_id or "无"))
        if unit_mismatch:
            mismatches.append("单位不一致（既有 {} / 本次 {}）".format(unit_txt, want_unit))
        if density_mismatch:
            mismatches.append("密度不一致（既有 {} / 本次 {}）".format(density_txt, want_density))
        if info_mismatch:
            mismatches.append("数值信息不一致（既有 {} / 本次 {}）".format(info_txt, want_info))
    if out["mounted"]:
        out["reason"] = "站点已挂载同源文件，但" + "；".join(dict.fromkeys(mismatches))
    elif rows:
        out["reason"] = ("站点已有 {} 条其它粗糙度挂载（EnvironmentData={}），"
                         "与本次文件无同源匹配".format(len(rows), rows[0][0]))
    else:
        out["reason"] = "站点未挂载这条粗糙度文件（File_Id={}）".format(entry.file_id)
    return out


ON_EXISTING_CHOICES = ("fail", "skip", "replace")


def _normalize_on_existing(value) -> str:
    text = str(value or "fail").strip().lower()
    if text not in ON_EXISTING_CHOICES:
        raise ValueError("--on-existing 只能是 %s（收到 %r）"
                         % ("/".join(ON_EXISTING_CHOICES), value))
    return text


def copy_vault_rel(src_path) -> str:
    """复制模式的目标相对路径（vault 文件落点的唯一口径）。"""
    return f"{ROUGHNESS_REL}\\{Path(src_path).name}"


def _file_md5(path: Path) -> Optional[bytes]:
    """分块 MD5（大文件不进内存）；读不到返回 None，由判据方 fail-closed。"""
    try:
        digest = hashlib.md5()
        with Path(path).open("rb") as handle:
            while True:
                block = handle.read(1 << 20)
                if not block:
                    break
                digest.update(block)
        return digest.digest()
    except OSError:
        return None


def probe_copy_target(db: str, src_path, title: Optional[str], backend) -> dict:
    """运行前预检：vault 是否已有同名文件 + 库内同名/同路径冲突（只读）。

    不解析 GeoTIFF、不写库、不碰 vault。`skip_ok` 是 **vault 文件**的判据（大小一致）；
    库内既有登记的 `reuse_ok` 额外要求内容一致：链级沿用会跳过写者，apply 阶段没有
    第二次写后校验，所以这里必须把源文件 MD5 与 Files.Hash 比过（只在真有库内冲突
    时才读一次源文件，预检常态不多付 IO）。"""
    src = Path(src_path)
    rel = copy_vault_rel(src)
    probe = mvw.probe_file(backend, rel, src)
    name = str(title or "").strip() or src.stem
    issues = _register_conflicts(db, name, rel)
    probe["kind"] = "roughness"
    probe["title"] = name
    probe["checked"] = True
    probe["db_conflicts"] = [i.message for i in issues
                             if i.code == mw.ImportCode.CONFLICT]
    probe["db_check_error"] = [i.message for i in issues
                               if i.code == mw.ImportCode.DB_GUARD]
    probe["skip_ok"] = bool(probe.get("exists") and probe.get("size_matches"))
    if probe["db_conflicts"]:
        digest = _file_md5(src)
        facts = existing_registration(db, name, rel,
                                      int(probe.get("source_size") or 0), digest)
        if digest is None:
            facts["skip_ok"] = False
            facts["reason"] = "源文件不可读，无法确认既有登记内容一致"
        for key in ("exists", "duplicate", "file_id", "geodata_id", "file_size",
                    "geodata_size", "epsg", "owner_id", "owner_login",
                    "access_level", "linked_ok", "skip_ok", "reason"):
            probe["existing_" + key] = facts.get(key)
        probe["reuse_ok"] = bool(facts.get("skip_ok"))
        probe["reuse_reason"] = facts.get("reason") or ""
        if facts.get("reason") and not facts.get("skip_ok"):
            probe["db_conflicts"] = list(probe["db_conflicts"]) + [
                "既有登记不能直接沿用：" + str(facts.get("reason"))]
    return probe


def build_register_plan(spec: RegisterSpec, db: str,
                        owner_id: Optional[str] = None,
                        login: Optional[str] = None) -> mw.ImportResult:
    """复制登记计划：逐列按 IL 证据还原 Files + GeoData 两行（不写库）。

    源文件在 vault 外 ⇒ apply 时复制进 vault 的 DATAFILES\\ROUGHNESS\\<文件名>。
    """
    src = Path(spec.file_path)
    return _build_registration_plan(
        spec, db, rel_path=f"{ROUGHNESS_REL}\\{src.name}", source_path=src,
        copy_file=True, owner_id=owner_id, login=login)


def build_adopt_plan(spec: RegisterSpec, db: str, vault_root: Path,
                     owner_id: Optional[str] = None,
                     login: Optional[str] = None) -> mw.ImportResult:
    """采用登记计划：文件**已经在** vault 内 → 不复制，rel 路径取当前相对路径。

    与 build_register_plan 的两处差异：
      · `vault_rel_path` = 文件相对 vault 根的当前相对路径（**含子目录**，
        如 `DATAFILES\\ROUGHNESS\\分幅组\\tile.tif`），不再拼固定目录；
      · `copy_file=False` ⇒ apply 不复制、不写 journal、失败回滚不删原文件。
    Files/GeoData 两行的列值口径与复制模式**完全一致**（Hash/Size 读该文件）。
    """
    import mup_paths
    raw = Path(spec.file_path)
    resolved = Path(os.path.realpath(str(raw)))
    root = Path(os.path.realpath(str(vault_root)))
    if not resolved.is_file():
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               f"待采用文件不存在: {raw}")
    # 越界拒绝：文件必须落在显式给出的 vault 根内（组件级比较，同 mup_paths.is_under）
    if not mup_paths.is_under(resolved, root):
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            f"待采用文件不在 --vault-root 内（越界拒绝）: {resolved} 不在 {root} 下")
    rel = _vault_rel_path(resolved, root)
    if not rel:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            f"无法确定待采用文件相对 vault 的路径（越界拒绝）: {resolved} / {root}")
    planned = _build_registration_plan(
        spec, db, rel_path=rel, source_path=resolved,
        copy_file=False, owner_id=owner_id, login=login)
    if not planned.ok:
        return planned
    # 采用模式：MUP 自身的粗糙度解析路径只覆盖 DATAFILES\ROUGHNESS
    # （MTDPath.RoughnessFolder）；登记到别处仍可写，但不告警就等于放任错登记。
    warnings: list[str] = []
    prefix = ROUGHNESS_REL + "\\"
    if not rel.lower().startswith(prefix.lower()):
        warnings.append(
            f"采用文件不在 {ROUGHNESS_REL} 下（当前 {rel}）："
            "MUP 自身的粗糙度解析路径只覆盖该目录，请确认这是粗糙度分幅")
    elif "\\" in rel[len(prefix):]:
        # P1-3：MTDPath.RoughnessFile 是「目录+文件名」的扁平口径（IL 证据）；
        # 保留子目录后 MUP 如何解析**未经 GUI 验收**，登记仍可写，但必须告警。
        warnings.append(
            f"采用文件保留了子目录（当前 {rel}）：MUP 自身解析路径是扁平口径，"
            "保留子目录未经 MUP GUI 验收，建议放到平坦目录或验收后再用")
    data = dict(planned.data)
    if warnings:
        data["warnings"] = warnings
    return mw.ImportResult(True, planned.code, planned.message, data=data)


def _vault_rel_path(file_path: Path, vault_root: Path) -> Optional[str]:
    """文件相对 vault 根的相对路径（Windows 反斜杠分隔，含子目录）。

    组件级比较（大小写不敏感），与 `mup_paths.is_under` 同口径但**前缀不匹配
    就返回 None**（不做 `..` 相对化：越界必须拒绝，不能拼出 `..\\` 的路径）。
    """
    fparts = [p.lower() for p in file_path.parts]
    rparts = [p.lower() for p in vault_root.parts]
    n = 0
    while n < len(fparts) and n < len(rparts) and fparts[n] == rparts[n]:
        n += 1
    if n != len(rparts):
        return None
    rest = file_path.parts[len(rparts):]
    if not rest:
        return None
    return "\\".join(rest)


def _build_registration_plan(spec: RegisterSpec, db: str, *,
                             rel_path: str, source_path: Path, copy_file: bool,
                             owner_id: Optional[str] = None,
                             login: Optional[str] = None) -> mw.ImportResult:
    """登记计划内核（复制 / 采用共用）：逐列还原 Files + GeoData 两行。"""
    issues = spec.validate()
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)

    import mup_terrain_import as mt   # GeoTIFF 解析/footprint（纯 stdlib，只读）

    src = Path(source_path)
    suffix = src.suffix.lower().lstrip(".")
    file_extension = EXTENSION_BY_SUFFIX[suffix]
    title = str(spec.title or "").strip() or src.stem

    parsed = mt.parse_geotiff(src)
    if not parsed.ok:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               f"GeoTIFF 解析失败: {parsed.message}")
    meta = parsed.data["meta_obj"]

    epsg = int(spec.target_epsg)
    # 判据 owner = mup_terrain_import.detect_tif_epsg（含只有 2048 的地理坐标系；
    # 经纬度 tif 的声明值会折成 MUP 投影目录内可解析的 4326）。
    mismatch = mt.declared_epsg_mismatch(meta, epsg)
    if mismatch:
        return mw.ImportResult(False, mw.ImportCode.INPUT, mismatch)

    fp = mt.footprint_corners(meta, epsg)
    if not fp.ok:
        return fp
    corners = fp.data["corners"]
    footprint = mt.footprint_json(corners)

    rel = rel_path
    conflicts = _register_conflicts(db, title, rel)
    if conflicts:
        return mw.ImportResult(False, conflicts[0].code,
                               "同名/冲突拒绝（fail-closed）: " + conflicts[0].message,
                               issues=conflicts)

    resolved_owner, owner_err = mw._pick_owner(db, owner_id or spec.owner_id, login=login or spec.owner_login)
    if not resolved_owner:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               "无法确定 OwnerId: " + (owner_err or "unknown"))

    file_id, geodata_id = str(uuid.uuid4()), str(uuid.uuid4())
    size = int(meta.size_bytes)
    # 文本列（Path / DisplayName / Title / Description / FileName）走 _sql_text
    # （用户可输中文 → hex 通道）；GUID / Discriminator / 生成的 ASCII
    # FootprintJSON 维持 _lit。
    stmts: list[str] = [
        "INSERT INTO dbo.Files (Id,Path,RemoteStatus,Hash,Size,Discriminator,DisplayName) VALUES ("
        f"{_lit(file_id)},{mw._sql_text(rel)},0,{_sql_hex(meta.md5)},{size},"
        f"{_lit(DISC_FILE_ROUGHNESS)},{mw._sql_text(src.name)});",
        "INSERT INTO dbo.GeoData (Id,Title,Description,FileName,FileExtension,Size,Nature,"
        "Longitude,Latitude,FootprintJSON,Epsg,Discriminator,File_Id,OGCStream_Id,"
        "CreatorId,CreationDate,OwnerId,AccessLevel) VALUES ("
        f"{_lit(geodata_id)},{mw._sql_text(title)},{mw._sql_text(spec.description or '')},"
        f"{mw._sql_text(src.name)},{file_extension},{size},{NATURE_ROUGHNESS},"
        f"0.0,0.0,{_lit(footprint)},{epsg},{_lit(DISC_GEODATA_FILE)},{_lit(file_id)},NULL,"
        f"{_lit(resolved_owner)},SYSDATETIME(),{_lit(resolved_owner)},"
        f"{int(spec.access_level)});",
    ]
    # 回滚逆序（子 → 父）：GeoData 引用 Files，先删引用行再删被引用行。
    rollback: list[str] = [
        f"DELETE FROM dbo.GeoData WHERE Id={_lit(geodata_id)};",
        f"DELETE FROM dbo.Files WHERE Id={_lit(file_id)};",
    ]
    sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n" + "\n".join(stmts)
           + "\nCOMMIT;\n")
    rollback_sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                    + "\n".join(rollback) + "\nCOMMIT;\n")
    plan = RegisterPlan(
        spec=spec, file_id=file_id, geodata_id=geodata_id, display_name=src.name,
        title=title, vault_rel_path=rel, footprint=footprint, epsg=epsg,
        file_extension=file_extension, owner_id=resolved_owner, size_bytes=size,
        md5=meta.md5, source_path=src, sql=sql, rollback_sql=rollback_sql,
        copy_file=copy_file)
    return mw.ImportResult(True, mw.ImportCode.OK, "登记计划已生成",
                           data={"plan": plan.to_dict(), "plan_obj": plan,
                                 "footprint_corners": corners})


def _verify_register(db: str, plan: RegisterPlan, vault_root: Path) -> mw.ImportResult:
    """写后校验：行数 + Hash 二进制等值 + 金样模板逐字段 + vault 文件 MD5。"""
    lit = _lit
    try:
        # 文本列（Path/DisplayName/Title/FileName）只在库内判等后回 0/1：读回的
        # 文本本身要走 sqlcmd 输出通道，CP936 下可能被二次改写，不足以当证据。
        rows = mw._query_rows(
            db,
            "SELECT "
            f"(SELECT COUNT(*) FROM dbo.Files WHERE Id={lit(plan.file_id)}),"
            f"(SELECT COUNT(*) FROM dbo.GeoData WHERE Id={lit(plan.geodata_id)}),"
            f"(SELECT COUNT(*) FROM dbo.GeoData WHERE File_Id={lit(plan.file_id)} "
            f"AND Discriminator={lit(DISC_GEODATA_FILE)}),"
            f"ISNULL((SELECT DATALENGTH(Hash) FROM dbo.Files WHERE Id={lit(plan.file_id)}),0),"
            f"(SELECT CASE WHEN Hash={_sql_hex(plan.md5)} THEN 1 ELSE 0 END "
            f"FROM dbo.Files WHERE Id={lit(plan.file_id)}),"
            f"ISNULL((SELECT Size FROM dbo.GeoData WHERE Id={lit(plan.geodata_id)}),0),"
            f"(SELECT COUNT(*) FROM dbo.Files WHERE Path={mw._sql_text(plan.vault_rel_path)}),"
            f"(SELECT {mw._sql_text_eq('Path', plan.vault_rel_path)} "
            f"FROM dbo.Files WHERE Id={lit(plan.file_id)}),"
            f"(SELECT {mw._sql_text_eq('DisplayName', plan.display_name)} "
            f"FROM dbo.Files WHERE Id={lit(plan.file_id)}),"
            f"(SELECT {mw._sql_text_eq('Title', plan.title)} "
            f"FROM dbo.GeoData WHERE Id={lit(plan.geodata_id)}),"
            f"(SELECT {mw._sql_text_eq('FileName', plan.display_name)} "
            f"FROM dbo.GeoData WHERE Id={lit(plan.geodata_id)});")
        if not rows:
            return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验无返回")
        expected = [1, 1, 1, 16, 1, int(plan.size_bytes), 1, 1, 1, 1, 1]
        got = [int(v) for v in rows[0]]
        if got != expected:
            return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                   f"写后校验不一致: got={got} expected={expected}")
        text_eq = got[7:11]   # [Path, DisplayName, Title, FileName] 库内判等结果
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"写后校验查询失败: {exc}")

    # 金样模板逐字段（Files 22 列的审计列全 NULL + GeoData 关键字段）
    try:
        # 用户可输文本不得以裸列形式进 `|` 分列输出通道：Path/DisplayName/
        # Title/FileName/Description 的判等证据已由第一条查询的 0/1 列给出，
        # 含 `|` 时会把读回行拆错位 → 逐字段校验全体偏移 → 误报 verify 失败。
        frow = mw._query_rows(
            db,
            "SELECT RemoteStatus, Size, TimeStampStr, OfflineTimeStampStr, "
            "WktProjection, IsFromPostCFD, Discriminator, CustomLocation_Id, ParentFile_Id, "
            "OPTWTLInput_Id, ClimatologyTimeSeries_Id, LargeParkFile_Id, WindResourceMap_Id, "
            "ProjectDocument_Id, ClimatoMultiMesoAssociation_File_Id, "
            "ClimatoMultiMesoData_File_Id, Category_Id, IsEncrypted "
            f"FROM dbo.Files WHERE Id={lit(plan.file_id)};")
        grow = mw._query_rows(
            db,
            "SELECT FileExtension, Nature, Longitude, Latitude, Epsg, "
            "Discriminator, File_Id, OGCStream_Id, AccessLevel, FootprintJSON, "
            f"CreatorId, OwnerId FROM dbo.GeoData WHERE Id={lit(plan.geodata_id)};")
        checks: dict[str, bool] = {}
        if frow:
            f = frow[0]
            checks["files_path"] = text_eq[0] == 1
            checks["files_remote_status"] = int(f[0]) == 0
            checks["files_size"] = int(f[1]) == int(plan.size_bytes)
            checks["files_display"] = text_eq[1] == 1
            checks["files_disc"] = f[6] == DISC_FILE_ROUGHNESS
            checks["files_audit_null"] = all(v == "NULL" for v in (f[2], f[3], f[4], f[5],
                                                                    f[7], f[8], f[9], f[10],
                                                                    f[11], f[12], f[13], f[14],
                                                                    f[15], f[16], f[17]))
        if grow:
            g = grow[0]
            checks["geodata_title"] = text_eq[2] == 1
            checks["geodata_filename"] = text_eq[3] == 1
            checks["geodata_ext_nature"] = (int(g[0]) == int(plan.file_extension)
                                             and int(g[1]) == NATURE_ROUGHNESS)
            checks["geodata_lonlat_zero"] = float(g[2]) == 0.0 and float(g[3]) == 0.0
            checks["geodata_epsg"] = int(g[4]) == int(plan.epsg)
            checks["geodata_disc_fileid"] = (g[5] == DISC_GEODATA_FILE
                                             and g[6] == plan.file_id)
            checks["geodata_stream_null"] = g[7] == "NULL"
            checks["geodata_access"] = int(g[8]) == int(plan.spec.access_level)
            checks["geodata_footprint"] = g[9] == plan.footprint
            checks["geodata_owner"] = g[10] == plan.owner_id and g[11] == plan.owner_id
        bad = [k for k, v in checks.items() if not v]
        if not frow or not grow or bad:
            return mw.ImportResult(False, mw.ImportCode.VERIFY, "金样模板逐字段校验不一致",
                                   data={"failed": bad, "checks": checks})
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"金样模板校验失败: {exc}")

    # vault 文件字节校验（登记的字节必须与源一致；FTP 下 SIZE + 可选字节对账）
    try:
        backend = (vault_root if hasattr(vault_root, "kind")
                   else mvw.build(vault_root, require_dir=False))
        backend.verify(plan.vault_rel_path, expect_size=plan.size_bytes,
                       expect_md5=plan.md5, deep=mvw.verify_bytes_enabled())
    except mvw.VaultConfigError as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, str(exc))
    except mvw.VaultError as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               f"vault 文件校验失败: {exc}")

    return mw.ImportResult(True, mw.ImportCode.OK, "写后校验通过",
                           data={"counts": expected})


def apply_register_plan(db: str, plan: RegisterPlan, vault_root=None,
                        allow_prod: bool = False, file_journal=None,
                        vault_backend=None, on_existing: str = "fail") -> mw.ImportResult:
    """落地登记：单事务写两行 + 写后校验（失败自动回滚）。

    两种模式（由 plan.copy_file 决定）：
      · 复制模式（--register-file）：先把源文件复制/上传进 vault 的 vault_rel_path；
        写库失败/校验失败 → 撤库 **并** 撤掉刚复制的那个文件（journal 优先）。
      · 采用模式（--adopt-vault-file）：文件**已经在** vault 里 ⇒ 不复制、
        **不写 journal**、失败回滚**绝不**碰原文件（只撤库里的两行）。仅本地 vault。

    on_existing（只影响复制模式）：fail=目标已存在即拒绝（缺省）；
    skip=不上传、沿用既有文件（要求与本次源文件在写后校验同口径下一致）；
    replace=journaled 覆盖（没有 journal 一律拒绝，旧字节会被备份）。
    """
    if mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if not mw.is_prod_db(db) and not apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    try:
        on_existing = _normalize_on_existing(on_existing)
    except ValueError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
    backend = vault_backend
    own_backend = False
    if backend is None:
        try:
            backend = (vault_root if hasattr(vault_root, "kind")
                       else mvw.build(vault_root, require_dir=True))
        except mvw.VaultConfigError as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD, str(exc))
        own_backend = True
    rel = plan.vault_rel_path
    journal = None
    skip_upload = False
    try:
        if plan.copy_file:
            # 第一处 FTP/vault 交互：连接/认证失败必须结构化收口（裸 VaultError
            # 逃出这个 try 会让 CLI 带 traceback 退出，编排器只拿到空 stdout）。
            probed = mvw.probe_exists(backend, rel)
            if probed["error"] is not None:
                return mw.ImportResult(
                    False, mw.ImportCode.DB_WRITE,
                    "Vault 检查失败（{}）：{}".format(
                        probed["uri"] or rel, probed["error"]),
                    data={"vault": {"kind": backend.kind,
                                    "error": probed["error"]}})
            if probed["exists"]:
                if on_existing == "fail":
                    return mw.ImportResult(
                        False, mw.ImportCode.CONFLICT,
                        f"vault 目标文件已存在: {backend.uri_for(rel)}")
                if on_existing == "skip":
                    try:
                        backend.verify(rel, expect_size=plan.size_bytes,
                                       expect_md5=plan.md5,
                                       deep=mvw.verify_bytes_enabled())
                    except mvw.VaultError as exc:
                        return mw.ImportResult(
                            False, mw.ImportCode.CONFLICT,
                            "不能跳过上传：既有 vault 文件与本次粗糙度源文件不一致"
                            f"（{backend.uri_for(rel)}）：{exc}；"
                            "请改选「覆盖」或取消本次写入")
                    skip_upload = True
            try:
                journal = mup_file_journal.as_journal(file_journal)
            except mup_file_journal.FileJournalError as exc:
                return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                       f"文件 journal 不可用: {exc}")
            if on_existing == "replace" and not skip_upload and journal is None:
                return mw.ImportResult(
                    False, mw.ImportCode.DB_GUARD,
                    "覆盖既有 vault 文件需要文件 journal（本地备份旧字节 / FTP 下载旧字节"
                    "留底）；本次没有可用 journal，拒绝覆盖。请在编排器里启用文件 journal，"
                    "或改选「跳过上传」")
            if not skip_upload:
                try:
                    # 复制/上传之前先落记录；replace 时 journal 先备份/下载旧字节。
                    mvw.journaled_write_file(
                        backend, rel, plan.source_path, journal=journal,
                        owner="roughness-register")
                except (mvw.VaultError, mup_file_journal.FileJournalError, OSError) as exc:
                    cleanup = _rollback_file_journal(journal)
                    return mw.ImportResult(False, mw.ImportCode.DB_WRITE,
                                           f"Vault 写入失败: {exc}",
                                           data={"file_journal": cleanup})
        else:
            # 采用模式：目标就是**既有**本地文件（原样保留，含子目录）。
            # 不复制、不写 journal、任何失败路径都不删它。
            if backend.kind != mvw.KIND_LOCAL:
                return mw.ImportResult(
                    False, mw.ImportCode.DB_GUARD,
                    "采用模式需要本地 vault（文件必须在本机 --vault-root 内）；"
                    "FTP vault 的文件不走收养")
            if not backend.exists(rel):
                return mw.ImportResult(
                    False, mw.ImportCode.CONFLICT,
                    f"待采用的 vault 文件不存在: {backend.uri_for(rel)}")
        ok, out, err = mw._run_sql(db, plan.sql)
        if not ok:
            cleanup = ({"ok": True, "skipped": "跳过上传：保留既有 vault 文件"}
                       if skip_upload
                       else _cleanup_after_failure(plan, backend, rel, journal))
            return mw.ImportResult(False, mw.ImportCode.DB_WRITE,
                                   f"写库失败: {err or out}",
                                   data={"file_journal": cleanup})
        verified = _verify_register(db, plan, backend)
        if not verified.ok:
            # 写后校验失败 → 先撤库，再撤文件；两者结果都进 payload。
            # 采用模式**只**撤库里的两行：原文件是既有的，绝不能删。
            db_rollback = mw._rollback_db(db, plan.rollback_sql)
            cleanup = ({"ok": True, "skipped": "跳过上传：保留既有 vault 文件"}
                       if skip_upload
                       else _cleanup_after_failure(plan, backend, rel, journal))
            data = dict(verified.data or {})
            data["db_rollback"] = db_rollback
            data["file_journal"] = cleanup
            data["auto_rollback"] = db_rollback
            if skip_upload:
                data["upload_skipped"] = True
            failures = []
            if not db_rollback["ok"]:
                failures.append("DB 回滚失败: %s" % (
                    db_rollback.get("stderr") or db_rollback.get("stdout")
                    or db_rollback.get("skipped") or "未知错误"))
            if not cleanup.get("ok"):
                failures.append("文件回滚未完成: %s" % (
                    cleanup.get("error") or cleanup.get("conflicts")
                    or cleanup.get("failed") or "未知错误"))
            message = verified.message
            if failures:
                message = "%s；%s" % (message, "；".join(failures))
            return mw.ImportResult(False, verified.code, message, data=data,
                                   issues=verified.issues)
        if skip_upload:
            return mw.ImportResult(
                True, verified.code,
                "写入并校验通过（vault 文件已存在，按预检选择跳过上传）",
                data={**(verified.data or {}), "upload_skipped": True,
                      "file_journal": {"ok": True,
                                       "skipped": "跳过上传：沿用既有 vault 文件"}})
        return verified
    finally:
        if own_backend and backend is not None:
            backend.close()


def _cleanup_after_failure(plan: RegisterPlan, backend, rel, journal) -> dict:
    """登记失败后的文件处置。

    采用模式（copy_file=False）：**一律不动** vault 里的原文件——它是既有的，
    不是本次写出来的，删它等于毁掉用户的分幅数据。
    复制模式：撤销 journal；没有 journal 就删掉刚复制/上传的那个文件。
    """
    if not plan.copy_file:
        return {"ok": True, "skipped": "采用模式：原文件在 vault 内，失败不删"}
    if journal is not None:
        return _rollback_file_journal(journal)
    target = backend.uri_for(rel)
    try:
        backend.delete(rel)
        return {"ok": True, "removed": [target]}
    except mvw.VaultError as exc:
        return {"ok": False, "failed": [{"path": target, "detail": str(exc)}]}


def _rollback_file_journal(journal) -> dict:
    """撤销 journal；失败只报告、不吞（保留 ownership）。"""
    if journal is None:
        return {"ok": True, "skipped": "未启用文件 journal"}
    try:
        return journal.rollback()
    except (mup_file_journal.FileJournalError, OSError) as exc:
        return {"ok": False, "error": "文件 journal 回滚失败: %s" % exc}


def run_register(spec: RegisterSpec, db: str, apply: bool = False,
                 allow_prod: bool = False, out_dir: Optional[Path] = None,
                 vault_root: Optional[Path] = None, file_journal=None,
                 on_existing: str = "fail") -> mw.ImportResult:
    """登记编排：默认 dry-run（只产 plan.json / apply.sql / rollback.sql）。

    on_existing：vault 目标同名文件的处置（fail/skip/replace，语义见 apply_register_plan）。
    """
    if apply and mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mw.is_prod_db(db) and not apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    try:
        on_existing = _normalize_on_existing(on_existing)
    except ValueError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))

    issues = spec.validate()
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)

    work = Path(out_dir) if out_dir else Path(tempfile.gettempdir()) / "roughness_register_out"
    work.mkdir(parents=True, exist_ok=True)

    planned = build_register_plan(spec, db)
    if not planned.ok:
        return planned
    plan: RegisterPlan = planned.data["plan_obj"]

    # 写入根在**任何模式**下都先定死：解析失败/dry-run 都不得放行。
    try:
        write_root, prod_root = _resolve_register_vault(vault_root)
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, str(exc),
                               data={"vault": {"error": str(exc)}})
    vault_note = _vault_note(write_root, prod_root)

    # 「副本库不得配对生产 vault」守卫：认不出生产参照也拒（fail-closed）。
    # FTP vault 不属于本地守卫（内网只有一个 FTP，副本库测试也写它）。
    refused = None
    if write_root.kind == mvw.KIND_LOCAL:
        refused = mw.copy_vault_guard(db, write_root.root, prod_root)
    if refused is not None:
        return mw.ImportResult(False, refused.code, refused.message,
                               data={"vault": vault_note})

    (work / "plan.json").write_text(json.dumps({
        "spec": {k: str(v) for k, v in spec.__dict__.items()},
        "plan": plan.to_dict(),
        "vault": vault_note,
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    vault_target = None
    dry_warnings: list[str] = []
    if plan.copy_file:
        vault_target = probe_copy_target(db, plan.source_path, spec.title, write_root)
        if vault_target.get("exists"):
            state = "与本次源文件大小一致" if vault_target.get("size_matches") \
                else "与本次源文件大小不一致"
            dry_warnings.append(
                "vault 目标文件已存在（%s，%s）；按当前 --on-existing=%s，"
                "--apply 时%s" % (
                    vault_target.get("uri"), state, on_existing,
                    "会跳过上传并沿用既有文件" if on_existing == "skip"
                    else ("会用本次源文件覆盖（journal 备份旧字节）"
                          if on_existing == "replace"
                          else "会被拒绝（选择 skip/replace 或取消本次写入）")))

    if not apply:
        return mw.ImportResult(True, mw.ImportCode.OK, "dry-run 完成（未写库、未复制文件）",
                               data={"plan": plan.to_dict(), "out_dir": str(work),
                                     "vault": vault_note, "vault_target": vault_target,
                                     "warnings": dry_warnings,
                                     "footprint_corners": planned.data.get("footprint_corners")})

    applied = apply_register_plan(db, plan, write_root, allow_prod=allow_prod,
                                  file_journal=file_journal, on_existing=on_existing)
    if not applied.ok:
        return mw.ImportResult(False, applied.code, applied.message, data={
            "plan": plan.to_dict(), "rollback": str(work / "rollback.sql"),
            "out_dir": str(work), "vault": vault_note, "verify": applied.data,
            "vault_target": vault_target,
            "file_journal": applied.data.get("file_journal"),
            "db_rollback": applied.data.get("db_rollback"),
            "auto_rollback": applied.data.get("auto_rollback"),
            "upload_skipped": bool(applied.data.get("upload_skipped")),
            "warnings": dry_warnings})
    return mw.ImportResult(True, mw.ImportCode.OK,
                           applied.message if applied.data.get("upload_skipped")
                           else "写入并校验通过", data={
        "plan": plan.to_dict(), "verify": applied.data, "out_dir": str(work),
        "vault_file": write_root.uri_for(plan.vault_rel_path), "vault": vault_note,
        "vault_target": vault_target,
        "upload_skipped": bool(applied.data.get("upload_skipped")),
        "file_journal": applied.data.get("file_journal"),
        "warnings": dry_warnings})


def run_adopt(spec: RegisterSpec, db: str, apply: bool = False,
              allow_prod: bool = False, out_dir: Optional[Path] = None,
              vault_root: Optional[Path] = None) -> mw.ImportResult:
    """采用编排：把 vault 里**已有**的粗糙度分幅登记进资料库（不复制、不删）。

    与 run_register 的差异：
      · 源文件必须在 --vault-root 内（越界拒绝），rel 路径取它当前的相对路径
        （含子目录）；
      · **不写文件**：不复制、不写 journal、失败回滚绝不删原文件；
      · 不做「副本库不得配对生产 vault」守卫：该守卫防的是「把文件落进生产
        vault」造成孤儿文件，而采用模式一个字节都不写；这里的守卫换成
        「待采用文件必须落在显式给出的 --vault-root 内」。
    """
    if apply and mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mw.is_prod_db(db) and not apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")

    issues = spec.validate()
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)

    work = Path(out_dir) if out_dir else Path(tempfile.gettempdir()) / "roughness_adopt_out"
    work.mkdir(parents=True, exist_ok=True)

    # 写入根在**任何模式**下都先定死：解析失败/dry-run 都不得放行。
    try:
        write_root, prod_root = _resolve_register_vault(vault_root)
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, str(exc),
                               data={"vault": {"error": str(exc)}})
    vault_note = _vault_note(write_root, prod_root)
    if write_root.kind != mvw.KIND_LOCAL:
        return mw.ImportResult(
            False, mw.ImportCode.DB_GUARD,
            "采用模式需要本地 vault（文件必须在本机 --vault-root 内）；"
            "FTP vault 的文件不走收养", data={"vault": vault_note})

    # P2-12：与地形 adopt 对齐——「副本库不得把文件复制进生产 vault」守卫在这里
    # 没有适用对象（本模式一个字节都不写 vault），故降级为告警并在 payload 留痕；
    # 复制/登记模式（run_register）仍硬拒。
    adopt_warnings: list[str] = []
    refused = mw.copy_vault_guard(db, write_root.root, prod_root)
    if refused is not None:
        adopt_warnings.append(
            "收养模式不写 vault 文件（只读登记）；vault 复制守卫提示："
            + refused.message)

    planned = build_adopt_plan(spec, db, write_root.root)
    if not planned.ok:
        return planned
    plan: RegisterPlan = planned.data["plan_obj"]
    warnings = list(planned.data.get("warnings") or []) + adopt_warnings

    (work / "plan.json").write_text(json.dumps({
        "spec": {k: str(v) for k, v in spec.__dict__.items()},
        "plan": plan.to_dict(),
        "vault": vault_note,
        "warnings": warnings,
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if not apply:
        return mw.ImportResult(True, mw.ImportCode.OK,
                               "dry-run 完成（未写库、未复制、未改动 vault）",
                               data={"plan": plan.to_dict(), "out_dir": str(work),
                                     "vault": vault_note, "warnings": warnings,
                                     "footprint_corners": planned.data.get("footprint_corners")})

    # 不传 file_journal：采用模式**不写** journal（也没有需要撤销的写入）。
    applied = apply_register_plan(db, plan, write_root, allow_prod=allow_prod,
                                  file_journal=None)
    if not applied.ok:
        return mw.ImportResult(False, applied.code, applied.message, data={
            "plan": plan.to_dict(), "rollback": str(work / "rollback.sql"),
            "out_dir": str(work), "vault": vault_note, "verify": applied.data,
            "file_journal": applied.data.get("file_journal"),
            "db_rollback": applied.data.get("db_rollback"),
            "auto_rollback": applied.data.get("auto_rollback"),
            "warnings": warnings})
    return mw.ImportResult(True, mw.ImportCode.OK, "写入并校验通过（原文件未被改动）",
                           data={
        "plan": plan.to_dict(), "verify": applied.data, "out_dir": str(work),
        "vault_file": write_root.uri_for(plan.vault_rel_path), "vault": vault_note,
        "file_journal": applied.data.get("file_journal"), "warnings": warnings})

def run_tif_mount(register_spec: RegisterSpec, mount_spec: RoughnessSpec,
                  db: str, apply: bool = False, allow_prod: bool = False,
                  out_dir: Optional[Path] = None,
                  vault_root: Optional[Path] = None,
                  file_journal=None,
                  on_existing: str = "fail") -> mw.ImportResult:
    """项目本地 tif：登记进副本 vault（Files+GeoData）→ 同一次调用挂到站点。

    为什么合并：粗糙度挂载只认 `dbo.GeoData` 里已登记的条目；分两步调用时，
    第一步成功、第二步失败会在库里留下「已登记未挂载」的孤儿条目，链级回滚也
    看不到第一步的文件写入。合并后：
      · 登记失败 → 不挂载，直接返回；
      · 挂载失败 → 撤登记的两行（DB）；vault 文件归 `--file-journal`（编排器）
        或本调用删除（独立 CLI 没有外部 journal 时），两段结论都进 data；
      · `out_dir/rollback.sql` = 挂载回滚 + 登记回滚（逆序），编排器级联回滚只认
        这一份；`register/` 与 `mount/` 子目录各自保留 plan/apply/rollback 审计面。
    """
    work = Path(out_dir) if out_dir else Path(tempfile.gettempdir()) / "roughness_tif_out"
    work.mkdir(parents=True, exist_ok=True)
    register_work = work / "register"
    mount_work = work / "mount"

    registered = run_register(register_spec, db, apply=apply, allow_prod=allow_prod,
                              out_dir=register_work, vault_root=vault_root,
                              file_journal=file_journal, on_existing=on_existing)
    if not registered.ok:
        return registered
    register_plan = registered.data.get("plan") or {}
    geodata_id = str(register_plan.get("geodata_id") or "").strip()
    if not geodata_id:
        return mw.ImportResult(
            False, mw.ImportCode.VERIFY,
            "登记结果缺少 geodata_id，无法继续挂载",
            data={"register": register_plan,
                  "register_out_dir": str(register_work)})

    if not apply:
        # dry-run 时新条目还不在库里，挂载计划无法按真实行生成（owner 仍是
        # build_plan）；如实标注 pending，不伪造 environment_data_id。
        return mw.ImportResult(
            True, mw.ImportCode.OK,
            "dry-run 完成（未写库、未复制文件；挂载计划在 apply 时基于新 geodata_id 生成）",
            data={"plan": register_plan, "register_plan": register_plan,
                  "register_out_dir": str(register_work),
                  "mount_out_dir": str(mount_work), "mount_pending": True,
                  "vault": registered.data.get("vault")})

    mount_spec.geodata = geodata_id
    mounted = run(mount_spec, db, apply=True, allow_prod=allow_prod,
                  out_dir=mount_work)

    def _read_rollback(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    register_rollback = _read_rollback(register_work / "rollback.sql")
    mount_plan = mounted.data.get("plan") if isinstance(mounted.data, dict) else None
    mount_rollback = (str(mount_plan.get("rollback_sql") or "").strip()
                      if isinstance(mount_plan, dict) else
                      _read_rollback(mount_work / "rollback.sql"))
    combined_rollback = "\n".join(
        part for part in (mount_rollback, register_rollback) if part).strip()

    def _write_combined_rollback(data: dict) -> dict:
        if combined_rollback:
            try:
                (work / "rollback.sql").write_text(combined_rollback, encoding="utf-8")
            except OSError:
                pass
            if isinstance(data.get("plan"), dict):
                data["plan"] = dict(data["plan"], rollback_sql=combined_rollback)
            else:
                data["plan"] = {"rollback_sql": combined_rollback}
        return data

    if not mounted.ok:
        data = dict(mounted.data or {})
        data["register"] = register_plan
        data["register_out_dir"] = str(register_work)
        data["mount_out_dir"] = str(mount_work)
        db_rollback = None
        if register_rollback:
            db_rollback = mw._rollback_db(db, register_rollback)
            data["register_db_rollback"] = db_rollback
        # 外部 journal（编排器）是文件撤销面的 owner；没有它时本调用自己删除
        # 刚复制进来的 vault 文件，避免留下孤儿。若登记行没撤掉（DB 回滚失败），
        # 保留文件更安全：删掉会让「已登记」条目指向缺失文件，坏数据更难修。
        if file_journal is not None:
            file_note = "；vault 文件已交给编排器 journal"
        elif db_rollback is not None and not db_rollback.get("ok"):
            vault_file = str(registered.data.get("vault_file") or "").strip()
            data["file_cleanup"] = {"ok": False, "kept": vault_file,
                                    "reason": "登记 DB 回滚未成功，保留文件"}
            file_note = "；登记回滚未成功，vault 文件保留（见 data.file_cleanup）"
        else:
            rel = str(register_plan.get("vault_rel_path") or "").strip()
            try:
                backend = mvw.build(vault_root, require_dir=False)
            except mvw.VaultConfigError as exc:
                backend = None
                data["file_cleanup"] = {"ok": False, "error": str(exc)}
            if backend is not None:
                target = backend.uri_for(rel) if rel else ""
                try:
                    removed = bool(rel) and backend.delete(rel)
                    data["file_cleanup"] = (
                        {"ok": True, "removed": target} if removed
                        else {"ok": True, "skipped": "vault 文件不存在（无需撤销）"})
                except mvw.VaultError as exc:
                    data["file_cleanup"] = {"ok": False, "error": str(exc),
                                            "path": target}
                finally:
                    backend.close()
            cleanup = data.get("file_cleanup") or {}
            if cleanup.get("ok") and cleanup.get("removed"):
                file_note = "，vault 文件已撤"
            elif cleanup.get("ok"):
                file_note = "，vault 文件不存在（无需撤销）"
            elif cleanup:
                file_note = "，vault 文件撤销失败（见 data.file_cleanup）"
            else:
                file_note = "，vault 文件状态未知（见 data.file_cleanup）"
        if db_rollback is None:
            db_note = "登记未产回滚脚本"
        elif db_rollback.get("ok"):
            db_note = "登记已回滚"
        else:
            db_note = "登记回滚未成功（见 data.register_db_rollback）"
        _write_combined_rollback(data)
        return mw.ImportResult(
            False, mounted.code,
            "登记成功但挂载失败：{}（{}{}）".format(mounted.message, db_note, file_note),
            issues=list(mounted.issues or []), data=data)

    data = dict(mounted.data or {})
    data["register"] = register_plan
    data["register_out_dir"] = str(register_work)
    data["mount_out_dir"] = str(mount_work)
    data["vault_file"] = registered.data.get("vault_file")
    _write_combined_rollback(data)
    return mw.ImportResult(True, mw.ImportCode.OK, "登记并挂载成功", data=data)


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
        description="站点粗糙度挂载导入（模式 B）：EnvironmentData + DataSource + "
                    "Case_EnvironmentDatas 三行；--register-file / --adopt-vault-file "
                    "则是资料库登记（Files + GeoData 两行，不挂载）：前者复制进 vault，"
                    "后者采用 vault 里已有的文件（不复制、不删）")
    p.add_argument("--site", help="站点 Name 或 Sites.Id（挂载必需；--register-file 时不用）")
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
    p.add_argument("--info-type", default=None,
                   help="数值信息：roughvalue/canopyheightvalue/code/index/rgb 或 0..4"
                        "（缺省：挂载=index；--tif=roughvalue，避免强制对照表）")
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
    p.add_argument("--adopt-vault-file", dest="adopt_vault_file",
                   help="资料库登记（采用模式）：分幅文件**已经在** vault 里，"
                        "只登记不复制（保留它当前的 vault 相对路径，含子目录）；"
                        "文件必须落在 --vault-root 内，且**绝不**被删除")
    p.add_argument("--register-file", dest="register_file",
                   help="资料库登记：把一个粗糙度分幅文件登记进资料库"
                        "（Files + GeoData 两行，文件复制进 vault 的 DATAFILES\\ROUGHNESS）；"
                        "**不做挂载**（挂载另走 --geodata）")
    p.add_argument("--tif",
                   help="项目本地粗糙度 GeoTIFF：一步完成「登记进副本 vault（Files+GeoData）"
                        "→ 挂到 --site」。必须配 --site 与 --vault-root；"
                        "与 --source/--geodata/--register-file/--adopt-vault-file 互斥；"
                        "缺省 info-type=roughvalue")
    p.add_argument("--file-journal",
                   help="文件 journal 路径（编排器传入）：--tif/--register-file 把新建的 "
                        "vault 文件记录进去，链级回滚按它撤文件；挂载模式忽略")
    p.add_argument("--on-existing", dest="on_existing", default="fail",
                   choices=ON_EXISTING_CHOICES,
                   help="vault 目标同名文件已存在时的处置（只对 --tif/--register-file "
                        "复制模式生效）：fail=拒绝（缺省）；skip=不上传、沿用既有文件"
                        "（要求与本次源文件大小一致，本地/深校验时还要求 MD5 一致）；"
                        "replace=journaled 覆盖（需要 --file-journal 备份旧字节）")
    p.add_argument("--title", help="登记条目标题 GeoData.Title（默认取文件名去扩展名）")
    p.add_argument("--description", help="登记条目描述 GeoData.Description（默认空串）")
    p.add_argument("--access-level", type=int, default=2, choices=(0, 1, 2),
                   help="登记条目访问级别：0=Public / 1=Group / 2=Private（金样=2）")
    p.add_argument("--target-epsg", type=int, default=DEFAULT_TARGET_EPSG,
                   help=f"登记条目的投影（默认 {DEFAULT_TARGET_EPSG}；必须与 tif GeoKeys 一致）")
    p.add_argument("--owner-id", help="登记条目的 OwnerId/CreatorId（缺省取库内 MUPUserObject）")
    p.add_argument("--owner-login",
                   help="多账号库按登录名解析 OwnerId/CreatorId，缺省读 MUP_OWNER_LOGIN；显式 owner_id 优先")
    p.add_argument("--vault-root",
                   help="vault 根：--register-file/挂载写入用（本地/共享目录或 "
                        "ftp://user@host:21，路线 C 直接上传并做 SIZE 校核；副本库必填且"
                        "不得指向生产 vault）；--adopt-vault-file 是待采用文件所在本地 "
                        "vault 根（待采用文件必须落在它内；FTP 不支持收养）")
    p.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    p.add_argument("--danger-write-prod", action="store_true", help="允许写生产库（MUPLocalDb/MUPDB，需人工授权）")
    p.add_argument("--out-dir", help="产物目录（默认系统临时目录/roughness_import_out）")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.tif:
        conflicts = [flag for flag, value in (
            ("--source", args.source), ("--geodata", args.geodata),
            ("--register-file", args.register_file),
            ("--adopt-vault-file", args.adopt_vault_file)) if value]
        if conflicts:
            print("[FAIL] --tif 与 {} 互斥：--tif 一步完成「登记进副本 vault + 挂载」，"
                  "来源只能有一个".format(" / ".join(conflicts)))
            return 2
        return _main_tif(args)
    if args.register_file and args.adopt_vault_file:
        print("[FAIL] --register-file 与 --adopt-vault-file 互斥："
              "前者把文件复制进 vault，后者登记 vault 里已有的文件")
        return 2
    if args.adopt_vault_file:
        if args.on_existing != "fail":
            print("[FAIL] --on-existing 只对 --tif/--register-file 复制模式生效："
                  "采用模式不复制文件，既有文件必须保留")
            return 2
        return _main_adopt(args)
    if args.register_file:
        return _main_register(args)
    if args.on_existing != "fail":
        print("[FAIL] --on-existing 只对 --tif/--register-file 复制模式生效："
              "站点挂载不写 vault 文件")
        return 2
    spec = RoughnessSpec(
        site=args.site or "", case=args.case, source=args.source or "",
        geodata=args.geodata, index_file=args.index_file,
        unit=_alias_int(args.unit, LENGTH_UNITS, "单位"),
        density=_alias_int(args.density, FOREST_DENSITIES, "森林密度"),
        info_type=_alias_int(args.info_type or "index", VALUE_INFORMATION, "数值信息"),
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


def _main_register(args: argparse.Namespace) -> int:
    """--register-file 入口：资料库登记（Files + GeoData 两行），不做挂载。"""
    spec = RegisterSpec(
        file_path=Path(args.register_file),
        title=(args.title or "").strip(),
        description=args.description or "",
        access_level=args.access_level,
        owner_id=args.owner_id,
        owner_login=args.owner_login,
        target_epsg=args.target_epsg,
    )
    result = run_register(
        spec, args.db, apply=args.apply, allow_prod=args.danger_write_prod,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        vault_root=args.vault_root or None,  # 不 Path()：FTP URI 交给后端解析
        file_journal=args.file_journal, on_existing=args.on_existing)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        plan = result.data.get("plan")
        if plan:
            for k in ("title", "display_name", "vault_rel_path", "epsg",
                      "file_extension", "nature", "size_bytes",
                      "file_id", "geodata_id"):
                print(f"  {k}={plan.get(k, '')}")
        if result.data.get("vault_file"):
            print("  vault_file=" + str(result.data["vault_file"]))
        for w in result.data.get("warnings") or []:
            print("  warn: " + str(w))
        for issue in result.issues:
            print("  issue: " + issue.code + " " + issue.message)
    return result.exit_code()


def _main_tif(args: argparse.Namespace) -> int:
    """--tif 入口：项目本地 tif 一步登记+挂载（写入副本 vault）。"""
    if not str(args.site or "").strip():
        print("[FAIL] --tif 必须配 --site（登记+挂载的目标站点）；"
              "只登记不挂载请用 --register-file")
        return 2
    if not args.vault_root:
        print("[FAIL] --tif 会把文件复制进副本 vault，必须显式 --vault-root")
        return 2
    register_spec = RegisterSpec(
        file_path=Path(args.tif),
        title=(args.title or "").strip(),
        description=args.description or "",
        access_level=args.access_level,
        owner_id=args.owner_id,
        owner_login=args.owner_login,
        target_epsg=args.target_epsg,
    )
    mount_spec = RoughnessSpec(
        site=args.site or "", case=args.case, source="", geodata="",
        index_file=args.index_file,
        unit=_alias_int(args.unit, LENGTH_UNITS, "单位"),
        density=_alias_int(args.density, FOREST_DENSITIES, "森林密度"),
        info_type=_alias_int(args.info_type or "roughvalue", VALUE_INFORMATION,
                             "数值信息"),
        file_order_index=args.file_order_index,
        use_rasterization=1 if args.use_rasterization else 0,
        allow_info_mismatch=args.allow_info_mismatch,
        replace=bool(args.replace),
        stack=bool(args.stack),
        allow_duplicate_order=bool(args.allow_duplicate_order),
    )
    result = run_tif_mount(
        register_spec, mount_spec, args.db, apply=args.apply,
        allow_prod=args.danger_write_prod,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        vault_root=args.vault_root, file_journal=args.file_journal,
        on_existing=args.on_existing)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        plan = result.data.get("plan") or {}
        if isinstance(plan, dict):
            for k in ("title", "vault_rel_path", "epsg", "geodata_id",
                      "site_name", "environment_data_id", "data_source_id",
                      "correspondence_file"):
                if plan.get(k):
                    print(f"  {k}={plan.get(k)}")
        register_plan = result.data.get("register") or {}
        if isinstance(register_plan, dict) and register_plan.get("title"):
            print("  register.title=" + str(register_plan["title"]))
            print("  register.vault_rel_path=" + str(
                register_plan.get("vault_rel_path") or ""))
        if result.data.get("mount_pending"):
            print("  mount_pending=true（dry-run 未生成挂载计划）")
        for w in result.data.get("warnings") or []:
            print("  warn: " + str(w))
        for issue in result.issues:
            print("  issue: " + issue.code + " " + issue.message)
    return result.exit_code()


def _main_adopt(args: argparse.Namespace) -> int:
    """--adopt-vault-file 入口：采用 vault 里已有的分幅文件登记（不复制、不删）。"""
    spec = RegisterSpec(
        file_path=Path(args.adopt_vault_file),
        title=(args.title or "").strip(),
        description=args.description or "",
        access_level=args.access_level,
        owner_id=args.owner_id,
        owner_login=args.owner_login,
        target_epsg=args.target_epsg,
    )
    result = run_adopt(
        spec, args.db, apply=args.apply, allow_prod=args.danger_write_prod,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        vault_root=args.vault_root or None)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        plan = result.data.get("plan")
        if plan:
            for k in ("mode", "title", "display_name", "vault_rel_path", "epsg",
                      "file_extension", "nature", "size_bytes",
                      "file_id", "geodata_id"):
                print(f"  {k}={plan.get(k, '')}")
        if result.data.get("vault_file"):
            print("  vault_file=" + str(result.data["vault_file"]))
        for w in result.data.get("warnings") or []:
            print("  warn: " + str(w))
        for issue in result.issues:
            print("  issue: " + issue.code + " " + issue.message)
    return result.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
