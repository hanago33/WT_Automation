# encoding: utf-8
"""风机类型导入（模式 B，对标 mup_weather_import）：.wtg 解析 + blob 重建 + 子树落库。

职责
----
把「新建风机类型」从 GUI 向导中拆出来，做成可编排、可 dry-run、可回滚的 CLI：

  .wtg（Windographer XML） + 元参数（名称/型号/曲线版本名/认证等级/访问级别）
      -> Python 解析 DataPoint（唯一解析方）
      -> 纯 Python 重建两条 PersistedValues blob（mup_dataset：.NET DataSet +
         BinaryFormatter + RemotingFormat=Binary + CultureInfo(30724)；金样与生产
         blob 逐字节相同，不再拉起 PowerShell/.NET 子进程）
      -> 基础子树 12 行写 8 张 WTType* 表（WTType / CurveCollection×4 / HubCollection /
         DocumentCollection / Certification / Design / Curve×2 / Version）
      -> 2026-11-30 item5：.wtg 的制造商写 WTTypeManufacturer（按 Name 复用既有行）
         + WTTypeManufacturerProductivity（每机型一行；GUI Reset 默认
         Productivity=0.0 / IsAutomatic=0）；可用轮毂高度写 WTTypeHub 行（同一
         WTTypeHubCollection 归组，默认行以 DefaultWTTypeHubCollection_Id=集合Id 标记）。

派生规则（antigravity 从 MTDWindTurbineCurves.dll `RefreshCharacteristics()` IL 确证）
  · CutInSpeed  = 曲线风速 Keys.Min()
  · CutOutSpeed = 曲线风速 Keys.Max()      （不是 .wtg 的 HighSpeedCutOut）
  · RatedPower(MW) = (功率 kW/1000).Max()
  · RatedWindSpeed = 首个（最小风速）达 RatedPower 的点
  · TurbineModel 为用户输入；CLI 默认取 .wtg Description 前缀仅是便捷初始值。

红线
----
  · 默认 dry-run：只解析、只产出 plan.json / *.bin / *.sql，不写库。
  · 写库必须 --apply，且 --db 必须显式；默认拒绝 MUPLocalDb，除非 --danger-write-prod。
  · 不启动 MUP、不触 HASP/GUI；blob 序列化为进程内纯 Python（mup_dataset）。
  · 单事务 + 回滚脚本 + 写后校验（行数 + blob 逐字节比对）；同名类型默认拒绝（fail-closed），
    `--on-existing skip` 可跳过导入、沿用库内既有机型（要求认证/设计/功率/推力齐全），
    `--on-existing replace` 把旧行改名归档（<name>~old-<8hex>，保留旧 Id 与既有引用）
    后用本次 .wtg 重建同名机型；全链预检命中时由总控台一次性选择跳过/覆盖。
  · W19 `--on-existing add-version`：在**既有机型**下追加一个性能曲线版本。按
    MTDWindTurbineType.Model 的 IL 证据（MUP 1.10.1 `MTDWindTurbineTypeQueryProvider`）：
      `GetPowerCurves/GetThrustCurves/GetCurves` 用 `curve.Version == version` 过滤曲线，
      `GetAvailableVersions(wttId)` 从**功率曲线的 `WTTypeCurve.Version` 去重**取版本。
    所以一个版本 = 既有 `PowerCurves_Id`/`ThrustCurves_Id` 集合里 `Version=<版本名>` 的
    2×N 条曲线行 + 一条 `WTTypeVersion`（Type=0）元数据行；只插版本行而不搬曲线会让
    MUP 过滤出 0 条曲线（370e290 的旧实现就是这种伪成功，已移除 replace-version）。
    Design/Certification/Hub/Document 是类型级共享，本路径不动；同密度只在**同一版本内**
    冲突，跨版本允许同密度（`GetAvailableAirDensities` 也带版本）。
  · .wtg 原文不留存（与 GUI 一致：Vault WTTYPEDOCUMENTS 为空）；海拔仍无库级落点，
    仅记录进 plan.json。轮毂高度落 WTTypeHub（优先 .wtg SuggestedHeights，缺省用
    --hub-height，两者都没有按 125 m）；制造商落 WTTypeManufacturer（空则跳过）。

P1（2026-11-06，item6 审查后追加）
----
  · --curtailment-json 分支写综合作用域的限功率规则：
      Conditions（TPH，Discriminator=MTDConditionFloat；可选 logic=and/or 时
                 先插 MTDCondition 组合根，叶子 Condition_Id 指向根）
      + CurtailmentOperationModes（Name=枚举名 ShutDown/PowerLimit/PowerFactor/NewCurve，
                                   ModeId=0，PowerFactorOrLimit 见 IL 证据 §4）
      + CurtailmentConstraints（Discriminator=MTDCurtailmentConstraint，WRAAnalysis_Id）
      + WRAAnalysisElementsWT_CurtailmentConstraints（规则 × 风机元素）
    既有 --wtg 导入路径的计划形状不受本分支影响。
    规则形状由 IL 直读裁决（curtailment_shape_il_evidence.md）：
      · 单叶子根合法（Condition_Id=NULL）；组合根只在 logic=and/or 时存在；
      · 单值运算符 ValueMin1/ValueMax1 同值；Value 叶子不得有子节点。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import struct
import sys
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import mup_dataset as mds
import mup_sql
import mup_text_decode as mtd
import mup_weather_import as mw  # _sql_text（用户可输中文文本字面量，批次B 公共实现）

__all__ = [
    "ImportIssue",
    "ImportResult",
    "TurbineSpec",
    "CurvePoint",
    "CurveSet",
    "WindTurbineFile",
    "DerivedDesign",
    "CurveInput",
    "PlannedCurve",
    "CurveSource",
    "WritePlan",
    "TurbineVersionPlan",
    "ExistingReferencePlan",
    "dense_duplicates",
    "load_curve_sources",
    "_WTG_CACHE",
    "_WTG_CACHE_MAX_ENTRIES",
    "_clear_wtg_cache",
    "parse_wtg",
    "derive_design",
    "description_prefix",
    "build_blobs",
    "build_blobs_batch",
    "build_plan",
    "build_version_precheck",
    "probe_curve_versions",
    "build_version_plan",
    "build_existing_reference_plan",
    "apply_plan",
    "apply_version_plan",
    "apply_ok",
    "run",
    "main",
]

SQLCMD_DEFAULT = mup_sql.DEFAULT_SQLCMD
DEFAULT_LOCALE_LCID = 30724  # GUI SelectedCulture='zh'；blob byte-exact 的关键②

DISC_POWER_COLL = "MTDWindTurbineTypeAirDensityTurbulenceIntensityCurveCollection"
DISC_THRUST_COLL = "MTDWindTurbineTypeAirDensityCurveCollection"
DISC_NOISE_COLL = "MTDWindTurbineTypeNoiseCurveCollection"
DISC_POWER_CURVE = "MUPWindTurbineTypeAirDensityTurbulenceIntensityCurve"
DISC_THRUST_CURVE = "MUPWindTurbineTypeAirDensityCurve"
TI_UNSET_SENTINEL = -100.0  # WTTypeCurve.TurbulenceIntensity 哨兵 = 未指定
DEFAULT_AIR_DENSITY = 1.225  # 曲线密度缺省（手册 en p.25：功率曲线基准密度 1.225 kg/m³）

# WTTypeCertification 默认 = GUI 向导 IEC 61400-1 Class I（金样 0fd1fbf1 实测）。
CERT_DEFAULTS = {
    "certification_norm": 3,      # Iec_4（MTDWindTurbineTypeEnums.CertificationNorm）
    "wohler_exponent": 1,         # 金样=1（出厂类型为 10，可 --wohler-exponent 覆盖）
    "speed_class": 1,             # Class I
    "turbulence_class": 1,        # Cat A
    "vref": 50.0,
    "iref": 0.16,
    "maximum_inflow_angle": 8,
    "minimum_wind_shear_exponent": 0.0,
    "maximum_wind_shear_exponent": 0.2,
    "maximum_air_density": 1.225,
    "vaverage": 10.0,
    "is_tropical": 0,
}
DESIGN_DEFAULTS = {"number_of_blades": 3, "power_control": 1,
                   "min_rotational_speed": 0.0, "max_rotational_speed": 0.0}

# 同名机型处置：fail=拒绝（缺省，兼容既有行为）；skip=沿用库内既有机型；
# replace=把旧行改名归档后用本次 .wtg 重建同名机型（旧行与既有引用都保留）；
# add-version=在既有机型下追加一个性能曲线版本（2×N 条曲线行 + 1 条版本元数据行）。
TURBINE_ON_EXISTING_CHOICES = ("fail", "skip", "replace", "add-version")
# add-version 时版本名已有曲线行：fail=拒绝（缺省）；skip=什么都不写。
# replace-version（370e290 的「只归档版本行」假实现）已移除：它不搬曲线，
# MUP 按 Version 过滤得到 0 条曲线，属于伪造成功；需要换曲线请换版本名。
VERSION_ON_EXISTING_CHOICES = ("fail", "skip")
# WTType.Name / WTTypeVersion.Name 都是 nvarchar(250)（本机库 INFORMATION_SCHEMA 实测）。
# 归档名 = 原名截断 + '~old-' + 8 hex。
_ARCHIVE_SUFFIX = "~old-"
_WTTYPE_NAME_MAX = 250


# --- 错误代数（tagged result，不做静默降级）--------------------------------
class ImportCode:
    OK = "ok"
    SKIPPED = "skipped"
    INPUT = "input_invalid"
    PRECONDITION = "precondition_missing"
    COMPUTE = "compute_failed"
    DB_GUARD = "db_guard"
    DB_WRITE = "db_write_failed"
    VERIFY = "verify_failed"
    CONFLICT = "name_exists"
    UNSUPPORTED = "unsupported"


@dataclass
class ImportIssue:
    code: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        out = {"code": self.code, "message": self.message}
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass
class ImportResult:
    ok: bool
    code: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    issues: list[ImportIssue] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "data": self.data,
            "issues": [i.to_dict() for i in self.issues],
        }

    def exit_code(self) -> int:
        if self.ok:
            return 0
        return {
            ImportCode.INPUT: 2,
            ImportCode.PRECONDITION: 7,
            ImportCode.COMPUTE: 3,
            ImportCode.DB_GUARD: 4,
            ImportCode.DB_WRITE: 4,
            ImportCode.VERIFY: 5,
            ImportCode.CONFLICT: 6,
            ImportCode.UNSUPPORTED: 2,
        }.get(self.code, 1)


# --- 输入模型 ---------------------------------------------------------------
@dataclass
class TurbineSpec:
    name: str                       # WTType.Name（用户输入，如 'WT6250D220-Test'）
    version_name: str               # 曲线版本名（WTTypeVersion.Name，如 'Cp0.429'）
    turbine_model: str = ""         # WTType.TurbineModel（GUI 为纯用户输入）
    access_level: int = 2           # 0=Public / 1=Group / 2=Private（金样=2）
    owner_id: Optional[str] = None
    owner_login: Optional[str] = None
    country: Optional[str] = None
    description: Optional[str] = None
    cost_by_kw: float = 0.0
    currency: str = "EUR"
    number_of_blades: int = DESIGN_DEFAULTS["number_of_blades"]
    power_control: int = DESIGN_DEFAULTS["power_control"]
    cert: dict[str, Any] = field(default_factory=lambda: dict(CERT_DEFAULTS))
    # 元参数：hub_height 自 item5 起落 WTTypeHub（可用高度行 + 默认行标记）；
    # elevation 仍无库级落点（WTType/WTTypeHub 都没有海拔列），只进 plan.json 存档。
    hub_height: Optional[float] = None
    elevation: Optional[float] = None

    def validate(self) -> list[ImportIssue]:
        issues: list[ImportIssue] = []
        if not str(self.name or "").strip():
            issues.append(ImportIssue(ImportCode.INPUT, "名称不能为空"))
        if not str(self.version_name or "").strip():
            issues.append(ImportIssue(ImportCode.INPUT, "曲线版本名不能为空（GUI 向导亦为必输）"))
        if int(self.access_level) not in (0, 1, 2):
            issues.append(ImportIssue(ImportCode.INPUT, "访问级别只能是 0/1/2"))
        return issues


@dataclass
class CurvePoint:
    wind_speed: float
    power_kw: float
    thrust_ct: float


@dataclass
class CurveSet:
    """一个空气密度下的「功率+推力」成对数据 = .wtg 的一张 PerformanceTable（P1-11）。"""
    air_density: Optional[float] = None
    points: list[CurvePoint] = field(default_factory=list)

    def effective_density(self) -> float:
        """密度缺省按既有单表口径取 1.225（缺失不报错，显式非正数才拒）。"""
        return float(self.air_density if self.air_density is not None else DEFAULT_AIR_DENSITY)

    def to_meta(self) -> dict:
        return {"air_density": self.air_density, "points": len(self.points)}


@dataclass
class WindTurbineFile:
    path: Path
    description: str = ""
    manufacturer: str = ""
    rotor_diameter: Optional[float] = None
    suggested_heights: list[float] = field(default_factory=list)
    # air_density / points 是**第一套**曲线（单表时的全部）；多表时 curves 才有全量。
    # 保留这两个字段是为了不炸既有调用方（GUI 预览、测试、plan.json 老形状）。
    air_density: Optional[float] = None
    points: list[CurvePoint] = field(default_factory=list)
    curves: list[CurveSet] = field(default_factory=list)

    def sets(self) -> list[CurveSet]:
        """全量曲线套（多表）；老调用方只填了 points 时退化成单套。"""
        if self.curves:
            return list(self.curves)
        if self.points:
            return [CurveSet(air_density=self.air_density, points=list(self.points))]
        return []

    def to_meta(self) -> dict:
        return {
            "path": str(self.path),
            "description": self.description,
            "manufacturer": self.manufacturer,
            "rotor_diameter": self.rotor_diameter,
            "suggested_heights": list(self.suggested_heights),
            "air_density": self.air_density,
            "points": len(self.points),
            "curves": [c.to_meta() for c in self.sets()],
        }


@dataclass
class DerivedDesign:
    cut_in_speed: float
    cut_out_speed: float
    rated_power_mw: float
    rated_wind_speed: float
    theoretical_rated_power_kw: float

    def to_dict(self) -> dict:
        return {
            "cut_in_speed": self.cut_in_speed,
            "cut_out_speed": self.cut_out_speed,
            "rated_power_mw": self.rated_power_mw,
            "rated_wind_speed": self.rated_wind_speed,
            "theoretical_rated_power_kw": self.theoretical_rated_power_kw,
        }


@dataclass
class PlannedCurve:
    """一条待写曲线：一个空气密度 + 功率/推力两条 WTTypeCurve 行（P1-11）。"""
    air_density: float
    version: str
    power_curve_id: str
    thrust_curve_id: str
    power_blob: bytes
    thrust_blob: bytes

    def to_dict(self) -> dict:
        return {
            "air_density": self.air_density,
            "version": self.version,
            "power_curve_id": self.power_curve_id,
            "thrust_curve_id": self.thrust_curve_id,
            "power_blob_len": len(self.power_blob),
            "thrust_blob_len": len(self.thrust_blob),
        }


@dataclass
class CurveInput:
    """计划输入：一条曲线要写的密度 / Version 文本 / 两条已重建的 blob。"""
    air_density: float
    version: str
    power_blob: bytes
    thrust_blob: bytes


@dataclass
class WritePlan:
    spec: TurbineSpec
    wtg: WindTurbineFile
    derived: DerivedDesign
    air_density: float
    wttype_id: str
    design_id: str
    cert_id: str
    version_id: str
    hub_collection_id: str
    document_collection_id: str
    power_coll_id: str
    thrust_coll_id: str
    noise_freq_coll_id: str
    noise_ws_coll_id: str
    # P1-11：一个机型的一个集合装 N 条曲线，N>=1（单表 = 1 条，形状与旧版一致）。
    curves: list[PlannedCurve]
    owner_id: str
    sql: str = ""
    rollback_sql: str = ""
    not_persisted: dict[str, Any] = field(default_factory=dict)
    # on-existing=replace：旧同名行改名归档后的身份（{id, old_name, archived_name}）。
    # 空 dict = 本次没有归档旧行（fail/skip/库内不存在）。
    replaced: dict[str, Any] = field(default_factory=dict)
    # item5（2026-11-30）：制造商/产能/轮毂高度的落库身份（都可能为空 = 本次无该类行）。
    manufacturer_name: str = ""
    manufacturer_id: str = ""
    manufacturer_created: bool = False     # True = 本次新建 WTTypeManufacturer 行
    productivity_id: str = ""
    hub_row_ids: list[str] = field(default_factory=list)
    hub_heights: list[float] = field(default_factory=list)
    default_hub_height: Optional[float] = None

    # --- 单表兼容视图（老调用方读单数属性；多表时 = 第一套）-------------------
    @property
    def power_curve_id(self) -> str:
        return self.curves[0].power_curve_id

    @property
    def thrust_curve_id(self) -> str:
        return self.curves[0].thrust_curve_id

    @property
    def power_blob(self) -> bytes:
        return self.curves[0].power_blob

    @property
    def thrust_blob(self) -> bytes:
        return self.curves[0].thrust_blob

    @property
    def curve_count(self) -> int:
        return len(self.curves)

    def to_dict(self) -> dict:
        return {
            "wttype_id": self.wttype_id,
            "design_id": self.design_id,
            "cert_id": self.cert_id,
            "version_id": self.version_id,
            "hub_collection_id": self.hub_collection_id,
            "document_collection_id": self.document_collection_id,
            "power_coll_id": self.power_coll_id,
            "thrust_coll_id": self.thrust_coll_id,
            "noise_freq_coll_id": self.noise_freq_coll_id,
            "noise_ws_coll_id": self.noise_ws_coll_id,
            "power_curve_id": self.power_curve_id,
            "thrust_curve_id": self.thrust_curve_id,
            "owner_id": self.owner_id,
            "derived": self.derived.to_dict(),
            "air_density": self.air_density,
            "power_blob_len": len(self.power_blob),
            "thrust_blob_len": len(self.thrust_blob),
            "curve_count": self.curve_count,
            "curves": [c.to_dict() for c in self.curves],
            "wtg": self.wtg.to_meta(),
            "not_persisted": dict(self.not_persisted),
            "replaced": dict(self.replaced),
            "manufacturer": ({
                "name": self.manufacturer_name,
                "id": self.manufacturer_id,
                "created": self.manufacturer_created,
                "productivity_id": self.productivity_id,
            } if self.manufacturer_id else None),
            "hubs": {
                "row_ids": list(self.hub_row_ids),
                "heights": list(self.hub_heights),
                "default_height": self.default_hub_height,
                "collection_id": self.hub_collection_id,
            },
        }


@dataclass
class TurbineVersionPlan:
    """给既有 WTType 追加一个性能曲线版本（曲线行 + 版本元数据行）。

    REA/dnfile 证据（MUP 1.10.1 `MTDWindTurbineTypeQueryProvider`）：
    `GetPowerCurves/GetThrustCurves/GetCurves` 都用 `curve.Version == version`
    过滤曲线，`GetAvailableVersions(wttId)` 从功率曲线的 `WTTypeCurve.Version`
    去重得到版本；`WTTypeVersion` 只是版本元数据（没有曲线引用列）。
    因此「一个版本」= **既有 power/thrust 集合里带该 Version 的 2×N 条曲线**
    + 一条 `WTTypeVersion`（Type=0）行。只插版本行 = MUP 过滤出 0 条曲线。
    """
    wttype_id: str
    type_name: str
    version_id: str
    version_name: str
    sql: str
    rollback_sql: str
    power_coll_id: str = ""
    thrust_coll_id: str = ""
    curves: list["PlannedCurve"] = field(default_factory=list)
    # insert=本次新插版本行；reuse=版本行已存在（无曲线）直接复用
    version_action: str = "insert"
    requested_version_name: str = ""
    version_description: str = ""
    mode: str = "add-version"
    existing_version: dict[str, Any] = field(default_factory=dict)
    owner_id: str = ""
    # 写前快照（写后校验「其他版本曲线数未变」的唯一依据）
    before: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    not_persisted: dict[str, Any] = field(default_factory=dict)

    @property
    def curve_count(self) -> int:
        return len(self.curves)

    def to_dict(self) -> dict:
        curve_rows = 2 * self.curve_count
        version_rows = 1 if self.version_action == "insert" else 0
        return {
            "mode": self.mode,
            "wttype_id": self.wttype_id,
            "type_name": self.type_name,
            "version_id": self.version_id,
            "version_name": self.version_name,
            "requested_version_name": self.requested_version_name or self.version_name,
            "version_description": self.version_description,
            "version_action": self.version_action,
            "power_coll_id": self.power_coll_id,
            "thrust_coll_id": self.thrust_coll_id,
            "curve_count": self.curve_count,
            "curve_insert_count": curve_rows,
            "version_insert_count": version_rows,
            "insert_count": curve_rows + version_rows,
            "curves": [c.to_dict() for c in self.curves],
            "owner_id": self.owner_id,
            "existing_version": dict(self.existing_version),
            "before": json.loads(json.dumps(self.before, ensure_ascii=False,
                                            default=str)),
            "warnings": list(self.warnings),
            "not_persisted": dict(self.not_persisted),
        }


@dataclass
class ExistingReferencePlan:
    """既有类型/版本的只读引用计划：apply 不写行，只验证存在性。

    W19：除 `WTTypeVersion` 行之外，还要落在**曲线侧**核对——MUP 按
    `WTTypeCurve.Version` 过滤曲线（`GetPowerCurves/GetThrustCurves`），
    只有版本行、没有曲线行的版本在 MUP 里选不出任何曲线。
    """
    wttype_id: str
    version_id: str
    type_name: str
    version_name: str
    wttype_ref: str
    version_ref: str
    power_rows: int = 0
    thrust_rows: int = 0
    version_row: str = ""      # WTTypeVersion 侧命中的原文（大小写/空白可能与引用不同）

    def to_dict(self) -> dict:
        return {
            "mode": "verify-existing",
            "wttype_id": self.wttype_id,
            "version_id": self.version_id,
            "type_name": self.type_name,
            "version_name": self.version_name,
            "version_row": self.version_row,
            "wttype_ref": self.wttype_ref,
            "version_ref": self.version_ref,
            "power_curve_rows": int(self.power_rows),
            "thrust_curve_rows": int(self.thrust_rows),
            "consistent": bool(self.power_rows > 0 and self.thrust_rows > 0),
            "insert_count": 0,
        }


# --- 工具 -------------------------------------------------------------------
def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def _f32(x: float) -> float:
    """按 IEEE single 量化（库列 real / blob Single 均为 4 字节浮点）。"""
    return struct.unpack("<f", struct.pack("<f", float(x)))[0]


def _sqlcmd() -> str:
    return mup_sql.sqlcmd_path()


def _sql_literal(value: Optional[str]) -> str:
    if value is None:
        return "NULL"
    return "N'" + str(value).replace("'", "''") + "'"


def _sql_float(value: float) -> str:
    return repr(float(value))


def _sql_hex(data: bytes) -> str:
    return "0x" + data.hex().upper()


def _run_sql(db: str, sql: str, timeout: int = 120,
             read_only: bool = False) -> tuple[bool, str, str]:
    """执行 SQL（委托 mup_sql.run_sql，唯一执行 owner；P1-8）。

    read_only=True 表示只读探针/查询：连接级瞬时失败可安全重试（见 run_sql）。
    """
    try:
        return mup_sql.run_sql(db, sql, timeout=timeout, read_only=read_only)
    except RuntimeError as exc:
        # 配置类错误保持既有契约：返回 (False, "", 原因)，不抛异常。
        return False, "", str(exc)


def _decode_console(data: bytes) -> str:
    """保留本模块的私有别名：解码 owner 已上收到 mup_sql.decode_console。"""
    return mup_sql.decode_console(data)


def _query_rows(db: str, sql: str) -> list[list[str]]:
    ok, out, err = _run_sql(db, "SET NOCOUNT ON;\n" + sql, read_only=True)
    if not ok:
        raise RuntimeError(err or out or "sqlcmd failed")
    rows = []
    for line in out.splitlines():
        if line.strip():
            rows.append([p.strip() for p in line.split("|")])
    return rows


def _pick_owner(db: str, explicit: Optional[str],
                login: Optional[str] = None) -> tuple[Optional[str], str]:
    """薄委托到 ``mw._pick_owner``：Owner 统一按「显式 Id > 登录名 > 唯一账号」解析，
    不再各自 ``TOP 1``（多账号库里会写成最早那个账号，工程/机型在操作员那边看不见）。"""
    return mw._pick_owner(db, explicit, login)


def apply_ok(db: str) -> bool:
    """写库白名单：必须以 _verify / _test / _sandbox 结尾（大小写不敏感）。"""
    name = str(db or "").strip().lower()
    return name.endswith(("_verify", "_test", "_sandbox"))


# --- .wtg 解析（Python 是唯一解析方；PS 只做 .NET 序列化）--------------------
def dense_duplicates(curves: list["CurveSet"]) -> list[tuple[float, int]]:
    """同一批曲线里重复出现的空气密度 -> [(密度, 出现次数)]（升序）。

    厂商口径：同密度多套曲线**不支持**——手册 en p.71 第 1.19.6 节原文
    "It is not possible to import multiple power/thrust curves for the same air density."
    DB 层没有唯一约束（写入不会被拦），所以必须在写者这层 fail-closed。
    """
    counts: dict[float, int] = {}
    for curve in curves:
        rho = curve.effective_density()
        counts[rho] = counts.get(rho, 0) + 1
    return [(rho, n) for rho, n in sorted(counts.items()) if n > 1]


def _density_conflict_result(duplicates: list[tuple[float, int]],
                             source: str = ".wtg") -> ImportResult:
    detail = "、".join("{} 出现 {} 次".format(rho, n) for rho, n in duplicates)
    return ImportResult(
        False, ImportCode.INPUT,
        "{} 同空气密度重复：{}。同一密度多套曲线厂商口径不支持"
        "（手册第 1.19.6 节：It is not possible to import multiple power/thrust curves "
        "for the same air density.）；请每个空气密度只保留一套功率+推力曲线"
        .format(source, detail),
        data={"duplicates": [{"air_density": rho, "count": n} for rho, n in duplicates]})


_WTG_CACHE_MAX_ENTRIES = 16
_WTG_CACHE: dict[tuple[str, int, int], ImportResult] = {}


def _clear_wtg_cache() -> None:
    """清空进程内 .wtg 解析缓存（供测试与特定生命周期清理）。"""
    _WTG_CACHE.clear()


_DESCRIPTION_POWER = re.compile(
    r"([0-9]+(?:\.[0-9]+)?)\s*(kW|MW|千瓦|兆瓦)", re.IGNORECASE)


def _legacy_kw_unit_warning(description: str, points: list[CurvePoint]) -> str:
    """描述额定功率与曲线峰值差约 1000 倍 → 文件仍按旧 kW 口径写 PowerOutput。

    .wtg 的 PowerOutput 按 W 解析（MUP 原生导入 ÷1000 成 kW）。旧版 txt2wtg
    直接写 kW，MUP 里的曲线会小 1000 倍。这里只提示、不改写数据：无法可靠
    区分“功率本来就很小的机型”和口径错误，静默换算反而危险。
    """
    match = _DESCRIPTION_POWER.search(description or "")
    if not match or not points:
        return ""
    depicted = float(match.group(1))
    if match.group(2).lower() in ("mw", "兆瓦"):
        depicted *= 1000.0
    if depicted <= 0:
        return ""
    peak = max(p.power_kw for p in points)
    if peak > 0 and peak < depicted / 100.0:
        return ("；警告：PowerOutput 疑似仍按旧 kW 口径写入（曲线峰值 {:.4g} kW，"
                "描述额定 {:.4g} kW）。MUP 会把曲线再 ÷1000；"
                "请用新版 txt2wtg 重新生成该文件".format(peak, depicted))
    return ""


def parse_wtg(path: Path) -> ImportResult:
    """解析 Windographer .wtg：根属性 + 每张 PerformanceTable 的 DataPoint。

    依据侦查：曲线数据点在 //DataPoint（WindSpeed/PowerOutput/ThrustCoEfficient），
    AirDensity 在 PerformanceTable，RotorDiameter 在根节点。

    P1-11（2026-11-14）形状：
      · 一张 PerformanceTable = 一个空气密度下「功率+推力」成对的一套数据；
        根下允许 N>=1 张 -> N 套曲线（背后是同一 collection 的 N 行，靠 AirDensity 区分）。
      · 同一张表内多张 DataTable 仍拒绝（同密度多套曲线，厂商口径不支持）。
      · 同密度重复仍拒绝（多张表撞同一 AirDensity，同样撞手册 p.71 口径）。
    """
    path = Path(path)
    if not path.is_file():
        return ImportResult(False, ImportCode.INPUT, f".wtg 文件不存在: {path}")

    cache_key: Optional[tuple[str, int, int]] = None
    try:
        st = path.stat()
        cache_key = (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        cache_key = None

    if cache_key is not None and cache_key in _WTG_CACHE:
        return copy.deepcopy(_WTG_CACHE[cache_key])
    try:
        root = ET.parse(str(path)).getroot()
    except ET.ParseError as exc:
        return ImportResult(False, ImportCode.INPUT, f".wtg XML 解析失败: {exc}")
    if root.tag != "WindTurbineGenerator":
        return ImportResult(False, ImportCode.INPUT,
                            f"不是 Windographer .wtg（根节点 {root.tag}）")

    wtg = WindTurbineFile(path=path, description=root.get("Description") or "",
                          manufacturer=root.get("ManufacturerName") or "")
    if root.get("RotorDiameter"):
        try:
            wtg.rotor_diameter = float(root.get("RotorDiameter"))
        except ValueError:
            return ImportResult(False, ImportCode.INPUT, "根节点 RotorDiameter 不是数值")
    for h in root.findall("./SuggestedHeights/Height"):
        try:
            wtg.suggested_heights.append(float((h.text or "").strip()))
        except ValueError:
            pass

    tables = root.findall("./PerformanceTable")
    if not tables:
        return ImportResult(False, ImportCode.INPUT, ".wtg 缺少 PerformanceTable（无曲线可导入）")

    for t_idx, table in enumerate(tables):
        multi = len(tables) > 1
        label = "第 {} 张 PerformanceTable".format(t_idx + 1) if multi else "PerformanceTable"
        data_tables = table.findall("./DataTable")
        if len(data_tables) > 1:
            # 同密度多套曲线：厂商口径不支持（手册 1.19.6），不静默合并/截取。
            return ImportResult(
                False, ImportCode.INPUT,
                "{} 含 {} 张 DataTable（同一密度下多套曲线数据）。当前只支持一套："
                "请拆成多次导入，或先确认业务需求".format(label, len(data_tables)))
        if not data_tables:
            # DataTable 缺失时 findall 返回空表，必须显式化，否则 IndexError 越过 Result。
            return ImportResult(
                False, ImportCode.INPUT, "{} 内没有 DataTable（无曲线可导入）".format(label))
        density: Optional[float] = None
        if table.get("AirDensity"):
            try:
                density = float(table.get("AirDensity"))
            except ValueError:
                return ImportResult(False, ImportCode.INPUT,
                                    "{}@AirDensity 不是数值".format(label))
        points: list[CurvePoint] = []
        for idx, dp in enumerate(data_tables[0].findall("./DataPoint")):
            try:
                # .wtg 的 PowerOutput 单位是 W（MUP 原生导入 ÷1000 成 kW：
                # CreatePowerCurvesFromWTG 的 IL：ldc.r4 1000.0 / div / Round(3)）。
                # 曲线对象/库内 blob 全部按 kW 处理，所以这里统一折算成 kW。
                points.append(CurvePoint(
                    wind_speed=float(dp.get("WindSpeed")),
                    power_kw=float(dp.get("PowerOutput")) / 1000.0,
                    thrust_ct=float(dp.get("ThrustCoEfficient")),
                ))
            except (TypeError, ValueError):
                suffix = "（{}）".format(label) if multi else ""
                return ImportResult(
                    False, ImportCode.INPUT,
                    f"第 {idx + 1} 个 DataPoint 的 WindSpeed/PowerOutput/ThrustCoEfficient 缺失或不是数值{suffix}")
        if not points:
            return ImportResult(
                False, ImportCode.INPUT,
                "{} 无 DataPoint（NoCurvesInFile）".format(label) if multi
                else ".wtg 无 DataPoint（NoCurvesInFile）")
        wtg.curves.append(CurveSet(air_density=density, points=points))

    duplicates = dense_duplicates(wtg.curves)
    if duplicates:
        return _density_conflict_result(duplicates)

    # 单表形状：第一套即全部（老调用方读 points / air_density）。
    first = wtg.curves[0]
    wtg.air_density, wtg.points = first.air_density, first.points
    res = ImportResult(True, ImportCode.OK,
                        ".wtg 解析完成" + _legacy_kw_unit_warning(
                            wtg.description, wtg.points),
                        data={"wtg_meta": wtg.to_meta(),
                              "points": [{"wind_speed": p.wind_speed, "power_kw": p.power_kw,
                                          "thrust_ct": p.thrust_ct} for p in wtg.points],
                              "curves": [{"air_density": c.air_density,
                                          "points": [{"wind_speed": p.wind_speed,
                                                      "power_kw": p.power_kw,
                                                      "thrust_ct": p.thrust_ct}
                                                     for p in c.points]}
                                         for c in wtg.curves]})
    if cache_key is not None and res.ok and res.code == ImportCode.OK:
        if cache_key not in _WTG_CACHE and len(_WTG_CACHE) >= _WTG_CACHE_MAX_ENTRIES:
            oldest = next(iter(_WTG_CACHE))
            del _WTG_CACHE[oldest]
        _WTG_CACHE[cache_key] = copy.deepcopy(res)
    return res


def derive_design(points: list[CurvePoint]) -> DerivedDesign:
    """曲线派生设计值（对应 RefreshCharacteristics() 的 IL 规则，single 域运算）。"""
    speeds = [p.wind_speed for p in points]
    mw_values = [_f32(p.power_kw / 1000.0) for p in points]
    rated_mw = max(mw_values)
    rated_ws = min(s for s, v in zip(speeds, mw_values) if v == rated_mw)
    return DerivedDesign(
        cut_in_speed=min(speeds),
        cut_out_speed=max(speeds),
        rated_power_mw=rated_mw,
        rated_wind_speed=rated_ws,
        theoretical_rated_power_kw=max(p.power_kw for p in points),
    )


# --- blob 重建（纯 Python .NET DataSet 序列化，字节级对齐 BinaryFormatter）----
# 机型 PersistedValues 是 .NET DataSet（表 curvevalues，两列 Single）的
# BinaryFormatter 流。历史实现每次拉起 PowerShell/.NET 序列化（真机实测约 1.7s）；
# 现由 mup_dataset 直接写同一线格式——turbine_0..3 金样、pcm_3 与生产 blob 均
# 逐字节相同，格式证据与限制见 mup_dataset 模块 docstring。
# 产物文件（power.bin / thrust.bin / result.txt）保持原路径与键名供人工核对；
# 反解自检与金样比对仍在写后执行，不通过就 fail-closed。
_BLOB_TABLE = "curvevalues"
_BLOB_COLUMNS = (mds.ColumnSpec("bin", "single"), mds.ColumnSpec("value", "single"))


def _blob_cells(points: list[CurvePoint], mode: str) -> tuple[tuple[float, float], ...]:
    """与历史宿主 Convert-Point 同序：bin=wind_speed，value=power_kw 或 ct。

    库内曲线值的单位是 **kW**（MUP 曲线编辑器按 kW 显示）；.wtg 里的 W 已在
    ``parse_wtg`` 折算成 kW，这里不能再除 1000（旧实现多除一次，导致内网
    自动化建出的功率曲线整体小 1000 倍）。
    """
    rows: list[tuple[float, float]] = []
    for point in points:
        value = float(point.power_kw) if mode == "power" else float(point.thrust_ct)
        rows.append((float(point.wind_speed), value))
    return tuple(rows)


def _blob_spec(points: list[CurvePoint], mode: str, lcid: int) -> mds.DatasetSpec:
    return mds.DatasetSpec(_BLOB_TABLE, _BLOB_COLUMNS, _blob_cells(points, mode),
                           locale_lcid=int(lcid))


def _check_blob_roundtrip(blob: bytes, points: list[CurvePoint], mode: str, lcid: int) -> str:
    """写后反解自检；返回历史宿主的 OK/FAIL:* 标记，报告与既有测试继续消费它。"""
    try:
        data = mds.read_dataset(blob)
    except mds.DatasetError:
        return "FAIL:parse"
    if data.table_name != _BLOB_TABLE:
        return "FAIL:tablename"
    if tuple(column.name for column in data.columns) != ("bin", "value"):
        return "FAIL:columns"
    if len(data.rows) != len(points):
        return "FAIL:rows"
    for index, (got, want) in enumerate(zip(data.rows, _blob_cells(points, mode))):
        if got[0] != _f32(want[0]):
            return "FAIL:bin@%d" % index
        if got[1] != _f32(want[1]):
            return "FAIL:value@%d" % index
    if data.locale_lcid != int(lcid):
        return "FAIL:locale"
    return "OK"


def _compare_golden(blob: bytes, golden: Optional[Path]) -> str:
    if not golden or not Path(golden).is_file():
        return "SKIP"
    expected = Path(golden).read_bytes()
    if len(expected) != len(blob):
        return "FAIL:len %d!=%d" % (len(expected), len(blob))
    differences = sum(1 for a, b in zip(expected, blob) if a != b)
    if differences == 0:
        return "OK"
    first = next(index for index, (a, b) in enumerate(zip(expected, blob)) if a != b)
    return "FAIL:diff %d@offset%d" % (differences, first)


def _parse_kv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        text = mtd.read_text_auto(path)[0]
    except mtd.TextDecodeError:
        return out
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _verify_blob_artifacts(out_dir: Path, prefix: str = "") -> ImportResult:
    kv = _parse_kv(out_dir / "result.txt")
    if kv.get("STATUS") != "OK":
        err_msg = kv.get("ERROR") or "blob 序列化未返回 STATUS=OK"
        return ImportResult(False, ImportCode.COMPUTE, f"{prefix}{err_msg}".strip(),
                            data={"kv": kv})

    power_path = out_dir / "power.bin"
    thrust_path = out_dir / "thrust.bin"
    if not power_path.is_file() or not thrust_path.is_file():
        return ImportResult(False, ImportCode.COMPUTE, f"{prefix}产物 power.bin 或 thrust.bin 不存在".strip())

    power = power_path.read_bytes()
    thrust = thrust_path.read_bytes()
    issues: list[ImportIssue] = []
    for mode, blob, sha_kv in (("POWER", power, kv.get("POWER_SHA")),
                               ("THRUST", thrust, kv.get("THRUST_SHA"))):
        if not blob:
            issues.append(ImportIssue(ImportCode.COMPUTE, f"{prefix}{mode} blob 为空".strip()))
            continue
        if sha_kv and _sha256_bytes(blob) != sha_kv:
            issues.append(ImportIssue(ImportCode.VERIFY,
                                      f"{prefix}{mode} blob SHA 不一致（产物文件被改动？）".strip(),
                                      {"expected": sha_kv, "actual": _sha256_bytes(blob)}))
        if kv.get(mode + "_RT") != "OK":
            issues.append(ImportIssue(ImportCode.VERIFY,
                                      f"{prefix}{mode} blob 反解自检失败: {kv.get(mode + '_RT')}".strip()))
        golden_state = kv.get(mode + "_GOLDEN") or "SKIP"
        if golden_state.startswith("FAIL"):
            issues.append(ImportIssue(ImportCode.VERIFY,
                                      f"{prefix}{mode} 与金样不一致: {golden_state}"
                                      "（若仅差 2 字节请核对 --locale-lcid）".strip(),
                                      {"detail": golden_state}))
    if issues:
        return ImportResult(False, ImportCode.VERIFY, f"{prefix}blob 自检未通过，拒绝继续".strip(),
                            data={"kv": kv}, issues=issues)
    return ImportResult(True, ImportCode.OK, f"{prefix}blob 重建完成（反解自检通过）".strip(),
                        data={"power_blob": power, "thrust_blob": thrust, "kv": kv,
                              "artifacts": str(out_dir)})


def _write_blob_artifacts(out_dir: Path, points: list[CurvePoint], lcid: int,
                          golden_power: Optional[Path],
                          golden_thrust: Optional[Path]) -> None:
    """写出一套 blob 与 result.txt；异常落 STATUS=FAIL/ERROR，不抛给调用方。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    lines: list[str] = [f"POINTS={len(points)}"]
    try:
        for mode, golden in (("power", golden_power), ("thrust", golden_thrust)):
            blob = mds.serialize_dataset(_blob_spec(points, mode, lcid))
            (out_dir / (mode + ".bin")).write_bytes(blob)
            upper = mode.upper()
            lines.append(f"{upper}_LEN={len(blob)}")
            lines.append(f"{upper}_SHA={_sha256_bytes(blob)}")
            lines.append(f"{upper}_RT={_check_blob_roundtrip(blob, points, mode, lcid)}")
            lines.append(f"{upper}_GOLDEN={_compare_golden(blob, golden)}")
        lines.append("STATUS=OK")
    except Exception as exc:  # 与历史宿主同口径：单套失败只影响这一套
        lines.append("STATUS=FAIL")
        lines.append("ERROR=" + str(exc))
    (out_dir / "result.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_blobs(points: list[CurvePoint], work_dir: Path, lcid: int = DEFAULT_LOCALE_LCID,
                golden_power: Optional[Path] = None, golden_thrust: Optional[Path] = None,
                ) -> ImportResult:
    """重建两条 PersistedValues blob，并做反解自检 + 可选金样逐字节比对。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir = work_dir / "artifacts"
    _write_blob_artifacts(out_dir, points, lcid, golden_power, golden_thrust)
    return _verify_blob_artifacts(out_dir)


def build_blobs_batch(items: list[tuple[list[CurvePoint], Path] | dict[str, Any]],
                      work_dir: Path, lcid: int = DEFAULT_LOCALE_LCID,
                      golden_power: Optional[Path] = None, golden_thrust: Optional[Path] = None,
                      labels: Optional[list[str]] = None) -> ImportResult:
    """批量重建多套 PersistedValues blob；每套独立落盘与自检，失败带套标签。"""
    if not items:
        return ImportResult(True, ImportCode.OK, "没有曲线需要重建 blob",
                            data={"items": [], "artifacts": []})

    work_dir.mkdir(parents=True, exist_ok=True)
    normalized: list[tuple[list[CurvePoint], Path, Optional[Path], Optional[Path], str]] = []
    for idx, item in enumerate(items, 1):
        if isinstance(item, dict):
            pts = item["points"]
            out_d = Path(item["out_dir"])
            gp = item.get("golden_power") or golden_power
            gt = item.get("golden_thrust") or golden_thrust
            lbl = item.get("label") or (labels[idx - 1] if labels and len(labels) >= idx else f"第 {idx} 套")
        else:
            pts = item[0]
            out_d = Path(item[1])
            gp = item[2] if len(item) > 2 else golden_power
            gt = item[3] if len(item) > 3 else golden_thrust
            lbl = labels[idx - 1] if labels and len(labels) >= idx else f"第 {idx} 套"
        normalized.append((pts, out_d, gp, gt, lbl))

    results_data: list[dict[str, Any]] = []
    for pts, out_d, gp, gt, lbl in normalized:
        _write_blob_artifacts(out_d, pts, lcid, gp, gt)
        check = _verify_blob_artifacts(out_d, prefix=f"{lbl} ")
        if not check.ok:
            return check
        results_data.append(check.data)

    return ImportResult(True, ImportCode.OK, "批量 blob 重建完成（反解自检通过）",
                        data={"items": results_data,
                              "artifacts": [d["artifacts"] for d in results_data]})


# --- 同名机型探测（写者与链预检共用同一份判据）-----------------------------
# WTTypeVersion.Type（VersionType 枚举）：0=性能曲线版本、1=噪声版本。
# MUP 的版本选择器只列性能版本（IL：GetAvailableVersions 走功率曲线 Version，
# 噪声版本只喂噪声曲线）；性能曲线追加/引用只认 Type=0。列可空，NULL 按 0 解释
# （老库没写过 Type，按性能版本处理才是既有行为）。
def _version_row_type(token: Any) -> int:
    """WTTypeVersion.Type 文本 → int；空/None → 0（老库 NULL 语义），坏值拒绝。"""
    text = str(token if token is not None else "").strip()
    if not text or text.upper() == "NULL":
        return 0
    try:
        return int(text)
    except ValueError as exc:
        raise RuntimeError("版本行 Type 列形状不符: {}".format(token)) from exc


def version_row_type(token: Any) -> int:
    """公开别名：WTTypeVersion.Type 的解释只有这一份（0=性能、1=噪声；NULL→0）。"""
    return _version_row_type(token)


def _is_performance_version(version: dict) -> bool:
    try:
        return int(version.get("type") or 0) == 0
    except (TypeError, ValueError):
        return False


def _load_version_rows(db: str, wttype_id: str) -> list[dict]:
    """一个机型下的全部 WTTypeVersion 行（含 Type；调用方按性能/噪声各自过滤）。"""
    rows = _query_rows(
        db, "SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion WHERE WTType_Id="
            + _sql_literal(wttype_id) + " ORDER BY Name, Id;")
    out: list[dict] = []
    for row in rows:
        row = list(row) + [""] * (3 - len(row))
        out.append({"name": str(row[0] or ""), "id": str(row[1] or ""),
                    "type": _version_row_type(row[2])})
    return out


def probe_existing_type(db: str, name: str) -> dict:
    """只读：库内同名 WTType 的存在性与「能否直接沿用」（--on-existing skip 判据）。

    写者（build_plan/run）与链运行前预检（mup_excel_build）共用本函数，避免两套
    「同名/可用」口径。`skip_ok` 只覆盖下游真正会用到的东西：四个子对象引用存在、
    对应行存在、功率/推力曲线集合非空。版本行不阻断 skip（综合写者在无版本时会
    显式回退），但会列出供人核对。

    异常不外抛：`checked=False` + `error` 让调用方 fail-closed（预检停链/写者拒写）。
    """
    out: dict[str, Any] = {
        "name": str(name or ""), "checked": False, "exists": False,
        "duplicate": False, "skip_ok": False, "reason": "", "versions": [],
        "version_count": 0,
    }
    try:
        rows = _query_rows(
            db,
            "SELECT TOP 2 t.Id, ISNULL(t.TurbineModel,''), "
            "ISNULL(t.Certification_Id,''), ISNULL(t.Design_Id,''), "
            "ISNULL(t.PowerCurves_Id,''), ISNULL(t.ThrustCurves_Id,''), "
            "(SELECT COUNT(*) FROM dbo.WTTypeCertification c "
            " WHERE c.Id=t.Certification_Id), "
            "(SELECT COUNT(*) FROM dbo.WTTypeDesign d WHERE d.Id=t.Design_Id), "
            "(SELECT COUNT(*) FROM dbo.WTTypeCurve cu "
            " WHERE cu.WTTypeCurveCollection_Id=t.PowerCurves_Id), "
            "(SELECT COUNT(*) FROM dbo.WTTypeCurve cu "
            " WHERE cu.WTTypeCurveCollection_Id=t.ThrustCurves_Id), "
            "ISNULL(t.OwnerId,''), ISNULL(t.AccessLevel,-1) "
            "FROM dbo.WTType t WHERE t.Name=" + mw._sql_text(name) +
            " ORDER BY t.Id;")
    except Exception as exc:  # noqa: BLE001 —— 读不到就由调用方 fail-closed
        out["error"] = str(exc)
        return out
    out["checked"] = True
    if not rows:
        return out
    out["exists"] = True
    if len(rows) > 1:
        out["duplicate"] = True
        out["reason"] = "同名 WTType 行不唯一（至少 2 行），无法确定沿用哪一条"
        return out
    row = rows[0]
    try:
        facts = {
            "id": row[0], "turbine_model": row[1],
            "cert": row[2], "design": row[3], "power": row[4], "thrust": row[5],
            "cert_rows": int(row[6] or 0), "design_rows": int(row[7] or 0),
            "power_curve_rows": int(row[8] or 0),
            "thrust_curve_rows": int(row[9] or 0),
            "owner_id": row[10], "access_level": int(row[11] or -1),
        }
    except (IndexError, TypeError, ValueError) as exc:
        out["checked"] = False
        out["error"] = "同名机型查询列形状不符: {}".format(exc)
        return out
    out.update(facts)
    out["owner_login"] = mw.owner_login_for(db, facts["owner_id"])
    try:
        versions = _load_version_rows(db, row[0])
        out["versions"] = versions
        out["version_count"] = len(versions)
        out["performance_version_count"] = sum(
            1 for v in versions if _is_performance_version(v))
        out["noise_version_count"] = (
            out["version_count"] - out["performance_version_count"])
    except Exception as exc:  # noqa: BLE001 —— 版本只是说明项，不单独阻断 skip
        out["version_error"] = str(exc)

    missing: list[str] = []
    if not row[2] or out["cert_rows"] == 0:
        missing.append("认证")
    if not row[3] or out["design_rows"] == 0:
        missing.append("设计")
    if not row[4] or out["power_curve_rows"] == 0:
        missing.append("功率曲线集")
    if not row[5] or out["thrust_curve_rows"] == 0:
        missing.append("推力曲线集")
    if missing:
        out["reason"] = "缺" + "/".join(missing) + "或引用悬空，不能直接沿用"
        return out
    out["skip_ok"] = True
    return out


def _type_by_id(db: str, type_id: str) -> dict:
    """按 Id 读取一条 WTType 的沿用判据（Id 优先于名字的解析路径）。"""
    out: dict[str, Any] = {
        "name": "", "checked": False, "exists": False, "duplicate": False,
        "skip_ok": False, "reason": "", "versions": [], "version_count": 0,
    }
    ident = str(type_id or "").strip()
    if not ident:
        out["checked"] = True
        out["reason"] = "WTType.Id 为空"
        return out
    try:
        rows = _query_rows(
            db,
            "SELECT t.Id, ISNULL(t.Name,''), ISNULL(t.TurbineModel,''), "
            "ISNULL(t.Certification_Id,''), ISNULL(t.Design_Id,''), "
            "ISNULL(t.PowerCurves_Id,''), ISNULL(t.ThrustCurves_Id,''), "
            "(SELECT COUNT(*) FROM dbo.WTTypeCertification c "
            " WHERE c.Id=t.Certification_Id), "
            "(SELECT COUNT(*) FROM dbo.WTTypeDesign d WHERE d.Id=t.Design_Id), "
            "(SELECT COUNT(*) FROM dbo.WTTypeCurve cu "
            " WHERE cu.WTTypeCurveCollection_Id=t.PowerCurves_Id), "
            "(SELECT COUNT(*) FROM dbo.WTTypeCurve cu "
            " WHERE cu.WTTypeCurveCollection_Id=t.ThrustCurves_Id) "
            "FROM dbo.WTType t WHERE t.Id=" + _sql_literal(ident) + ";")
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)
        return out
    out["checked"] = True
    if not rows:
        out["reason"] = "库内没有 WTType.Id={}".format(ident)
        return out
    if len(rows) > 1:
        out["duplicate"] = True
        out["reason"] = "WTType.Id 命中多行"
        return out
    row = rows[0]
    try:
        out.update({
            "name": str(row[1] or ""), "id": row[0],
            "turbine_model": str(row[2] or ""), "cert": row[3],
            "design": row[4], "power": row[5], "thrust": row[6],
            "cert_rows": int(row[7] or 0), "design_rows": int(row[8] or 0),
            "power_curve_rows": int(row[9] or 0),
            "thrust_curve_rows": int(row[10] or 0),
        })
    except (IndexError, TypeError, ValueError) as exc:
        out["checked"] = False
        out["error"] = "WTType 查询列形状不符: {}".format(exc)
        return out
    out["exists"] = True
    missing = []
    if not row[3] or out["cert_rows"] == 0:
        missing.append("认证")
    if not row[4] or out["design_rows"] == 0:
        missing.append("设计")
    if not row[5] or out["power_curve_rows"] == 0:
        missing.append("功率曲线集")
    if not row[6] or out["thrust_curve_rows"] == 0:
        missing.append("推力曲线集")
    if missing:
        out["reason"] = "缺" + "/".join(missing) + "或引用悬空，不能直接沿用"
    else:
        out["skip_ok"] = True
    try:
        versions = _load_version_rows(db, row[0])
        out["versions"] = versions
        out["version_count"] = len(versions)
        out["performance_version_count"] = sum(
            1 for v in versions if _is_performance_version(v))
        out["noise_version_count"] = (
            out["version_count"] - out["performance_version_count"])
    except Exception as exc:  # noqa: BLE001
        out["version_error"] = str(exc)
    return out


def _resolve_type(db: str, type_id: Optional[str], type_name: Optional[str]) -> dict:
    """Id 优先、名字兜底；同名多行按歧义拒绝。"""
    if str(type_id or "").strip():
        return _type_by_id(db, str(type_id))
    name = str(type_name or "").strip()
    if not name:
        return {"checked": True, "exists": False, "reason": "未给类型 Id 或名字"}
    return probe_existing_type(db, name)


def _version_matches(versions: list[dict], name: str,
                     version_id: Optional[str] = None,
                     performance_only: bool = True) -> list[dict]:
    """版本行匹配（Id 优先、Name 大小写不敏感）。默认只认性能版本（Type=0）。

    Type=1 是噪声版本：同名噪声行不能当性能曲线版本用，也解释不了曲线侧的
    `WTTypeCurve.Version`（噪声曲线在噪声集合里）。
    """
    pool = [v for v in versions or []
            if not performance_only or _is_performance_version(v)]
    ident = str(version_id or "").strip()
    if ident:
        return [v for v in pool if str(v.get("id") or "").lower() == ident.lower()]
    key = str(name or "").strip().casefold()
    return [v for v in pool if str(v.get("name") or "").strip().casefold() == key]


def _noise_version_hit(versions: list[dict], name: str,
                       version_id: Optional[str] = None) -> Optional[dict]:
    """同名/同 Id 只命中噪声版本行（Type=1）时返回该行；否则 None。"""
    hits = _version_matches(versions, name, version_id, performance_only=False)
    noise = [v for v in hits if not _is_performance_version(v)]
    return noise[0] if noise else None


def _performance_version_names(versions: list[dict]) -> list[str]:
    """可当性能曲线版本用的名字（Type=0，保序）。"""
    return [str(v.get("name")) for v in versions or []
            if _is_performance_version(v) and str(v.get("name") or "").strip()]


# --- 版本级曲线事实（只读）：MUP 按 WTTypeCurve.Version 过滤曲线 ----------------
# REA/dnfile（MUP 1.10.1 `MTDWindTurbineTypeQueryProvider`）：
#   GetPowerCurves/GetThrustCurves/GetCurves 都按 `curve.Version == version` 过滤；
#   GetAvailableVersions(wttId) 从功率曲线 Version 去重；GetAvailableAirDensities 也带版本。
# 所以「版本是否存在」必须以**曲线侧**为准：只有 WTTypeVersion 行、没有曲线行的版本
# 在 MUP 里是空版本（0 条曲线），不能当可用版本。
_CURVE_VERSION_HEX_EXPR = ("CONVERT(varchar(max), CONVERT(varbinary(500), "
                           "ISNULL({column}, N'')), 2)")


def _version_hex_expr(column: str = "Version") -> str:
    """Version 文本 → UTF-16LE hex（sqlcmd 用 `|` 分列，原文里的 `|` 会把行拆错）。"""
    return _CURVE_VERSION_HEX_EXPR.format(column=column)


def _hex_to_text(value: Any) -> str:
    """sqlcmd 输出的 UTF-16LE 十六进制列 → 原文；解不开按空串（不静默错位）。"""
    text = str(value or "").strip()
    if text[:2].lower() == "0x":
        text = text[2:]
    if not text:
        return ""
    try:
        return bytes.fromhex(text).decode("utf-16-le", "replace")
    except ValueError:
        return ""


def _curve_version_counts(db: str, collection_id: str, query_rows=None) -> dict[str, int]:
    """一个曲线集合的 Version → 行数（只读，供写前快照/写后「其他版本未变」比对）。

    `query_rows` 可注入调用方的只读通道（默认本模块 sqlcmd 通道）：综合写者的
    查询通道是 `mup_synthesis_import._rows`，注入后 SQL/解码仍只有这一份实现。
    """
    ident = str(collection_id or "").strip()
    if not ident:
        return {}
    expr = _version_hex_expr("Version")
    rows = (query_rows or _query_rows)(
        db,
        "SELECT {expr}, COUNT(*) FROM dbo.WTTypeCurve "
        "WHERE WTTypeCurveCollection_Id={coll} GROUP BY {expr};".format(
            expr=expr, coll=_sql_literal(ident)))
    counts: dict[str, int] = {}
    for row in rows:
        row = list(row) + [""] * (2 - len(row))
        key = _hex_to_text(row[0])
        try:
            count = int(row[1])
        except (TypeError, ValueError):
            raise RuntimeError("曲线版本计数列形状不符: {}".format(row))
        counts[key] = counts.get(key, 0) + count
    return counts


def curve_version_counts(db: str, collection_id: str,
                         query_rows=None) -> dict[str, int]:
    """公开别名：曲线集合的 Version → 行数（只读；跨模块共用这一份口径）。

    综合 seed 快照按版本过滤曲线时复用本函数（`mup_synthesis_import`），
    不另写一套 `WTTypeCurve.Version` 分组 SQL。
    """
    return _curve_version_counts(db, collection_id, query_rows=query_rows)


def _version_curve_rows(db: str, collection_id: str, version_name: str) -> int:
    """某个集合里 `Version = <name>` 的曲线行数（与 MUP 过滤口径同一 SQL 形状）。"""
    rows = _query_rows(
        db,
        "SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id={coll} "
        "AND Version={name};".format(coll=_sql_literal(collection_id),
                                     name=mw._sql_text(version_name)))
    try:
        return int(rows[0][0]) if rows else 0
    except (IndexError, TypeError, ValueError):
        raise RuntimeError("曲线行数查询列形状不符: {}".format(rows))


def _version_densities(db: str, collection_id: str, version_name: str) -> list[float]:
    """某个集合里 `Version = <name>` 的既有空气密度（升序去重）。"""
    rows = _query_rows(
        db,
        "SELECT DISTINCT CONVERT(varchar(40), CAST(AirDensity AS decimal(18,6))) "
        "FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id={coll} "
        "AND Version={name};".format(coll=_sql_literal(collection_id),
                                     name=mw._sql_text(version_name)))
    values: list[float] = []
    for row in rows:
        try:
            values.append(float(row[0]))
        except (IndexError, TypeError, ValueError):
            continue
    return sorted(values)


def _density_conflicts(incoming: list[float], existing: list[float]) -> list[float]:
    """同版本内密度冲突（跨版本允许）。库列 real，按 IEEE single 量化后比较。"""
    known = {_f32(value) for value in existing}
    hits: list[float] = []
    for value in incoming:
        if _f32(value) in known and not any(_f32(v) == _f32(value) for v in hits):
            hits.append(float(value))
    return hits


def probe_curve_versions(db: str, power_coll_id: str, thrust_coll_id: str) -> dict:
    """只读：两个曲线集合里实际出现过的 Version（MUP 版本选择的真值侧）。

    与 `probe_existing_type` 的 `versions`（WTTypeVersion 行）分开报告——两侧不一致
    就是「版本行有、曲线没有」的伪版本（MUP 选出来 0 条曲线）。
    """
    power = _curve_version_counts(db, power_coll_id)
    thrust = _curve_version_counts(db, thrust_coll_id)
    return {"power": dict(power), "thrust": dict(thrust),
            "versions": sorted(set(power) | set(thrust))}


def _canonical_version_text(name: str, version_row: dict,
                            curve_versions: list[str]) -> str:
    """版本名的库内原文：优先 WTTypeVersion.Name，其次曲线侧已有文本，最后用户输入。

    大小写不同的版本名若被当成两个字符串写进 `WTTypeCurve.Version`，
    `GetAvailableVersions` 会去重出两个版本——必须复用库内既有原文。
    """
    for item in (version_row.get("name") if version_row else None,
                 *curve_versions):
        text = str(item or "").strip()
        if text and text.casefold() == name.casefold():
            return text
    return name


def build_version_precheck(db: str, type_name: str, version_name: str,
                           type_id: Optional[str] = None,
                           version_on_existing: str = "fail",
                           incoming_densities: Optional[list[float]] = None
                           ) -> ImportResult:
    """add-version 的只读预检：类型/子树/版本两侧一致/同版本密度冲突。

    `run` 先用它 fail-fast（不重建 blob），`build_version_plan`
    再用同一份实现收口，避免「预检一套口径、写者另一套」。
    返回 data：version_action(insert|reuse)、canonical version_name、version_id、
    集合 Id、写前快照（power/thrust 版本行数）与既有密度。
    """
    if version_on_existing not in VERSION_ON_EXISTING_CHOICES:
        return ImportResult(
            False, ImportCode.INPUT,
            "version_on_existing 只能是 {}（收到 {!r}）；replace-version 已移除"
            "（旧实现只归档版本行、不搬曲线，MUP 会按版本过滤出 0 条曲线）".format(
                "/".join(VERSION_ON_EXISTING_CHOICES), version_on_existing))
    name = str(version_name or "").strip()
    if not name:
        return ImportResult(False, ImportCode.INPUT, "曲线版本名不能为空")
    if len(name) > _WTTYPE_NAME_MAX:
        return ImportResult(False, ImportCode.INPUT,
                            "曲线版本名超过 {} 字符".format(_WTTYPE_NAME_MAX))
    existing = _resolve_type(db, type_id, type_name)
    if not existing.get("checked"):
        return ImportResult(False, ImportCode.DB_GUARD,
                            "无法读取目标库: {}".format(existing.get("error") or "unknown"))
    if not existing.get("exists"):
        return ImportResult(
            False, ImportCode.PRECONDITION,
            "add-version 要求 WTType 已存在: {}（{}）".format(
                type_name or type_id, existing.get("reason") or "not found"),
            data={"existing": existing})
    if existing.get("duplicate"):
        return ImportResult(False, ImportCode.CONFLICT,
                            existing.get("reason") or "同名 WTType 行不唯一",
                            data={"existing": existing})
    if existing.get("version_error"):
        return ImportResult(
            False, ImportCode.DB_GUARD,
            "无法读取既有版本列表: {}".format(existing.get("version_error")),
            data={"existing": existing})
    if not existing.get("skip_ok"):
        return ImportResult(
            False, ImportCode.CONFLICT,
            "既有 WTType 不能安全追加版本: {}".format(
                existing.get("reason") or "类型级子树不完整"),
            data={"existing": existing})
    wttype_id = str(existing.get("id") or "")
    power_coll = str(existing.get("power") or "")
    thrust_coll = str(existing.get("thrust") or "")
    if not power_coll or not thrust_coll:
        return ImportResult(
            False, ImportCode.CONFLICT,
            "既有 WTType 的功率/推力曲线集合引用为空，无法追加版本曲线",
            data={"existing": existing})

    try:
        power_versions = _curve_version_counts(db, power_coll)
        thrust_versions = _curve_version_counts(db, thrust_coll)
        power_rows = _version_curve_rows(db, power_coll, name)
        thrust_rows = _version_curve_rows(db, thrust_coll, name)
        existing_densities = {
            "power": _version_densities(db, power_coll, name),
            "thrust": _version_densities(db, thrust_coll, name),
        }
    except Exception as exc:  # noqa: BLE001 —— 读不到曲线事实就 fail-closed
        return ImportResult(
            False, ImportCode.DB_GUARD,
            "无法读取既有曲线版本/密度: {}".format(exc),
            data={"existing": existing})

    matches = _version_matches(existing.get("versions") or [], name)
    if not matches:
        noise = _noise_version_hit(existing.get("versions") or [], name)
        if noise:
            return ImportResult(
                False, ImportCode.CONFLICT,
                "版本名 {} 已被噪声版本行占用（Type=1，Id={}）；噪声版本不能作为性能曲线"
                "版本，请换 --version-name".format(name, noise.get("id") or "?"),
                data={"existing": existing, "noise_version": noise})
    if len(matches) > 1:
        return ImportResult(
            False, ImportCode.CONFLICT,
            "同名版本行不唯一（{} 行），无法确定追加到哪一条".format(len(matches)),
            data={"existing": existing, "versions": matches})
    version_row = dict(matches[0]) if matches else {}
    curve_versions = sorted(set(power_versions) | set(thrust_versions))
    canonical = _canonical_version_text(name, version_row, curve_versions)
    facts = {
        "existing": existing,
        "requested_version_name": name,
        "version_name": canonical,
        "wttype_id": wttype_id,
        "power_coll_id": power_coll,
        "thrust_coll_id": thrust_coll,
        "version_row": version_row,
        "version_id": str(version_row.get("id") or ""),
        "power_versions": power_versions,
        "thrust_versions": thrust_versions,
        "curve_versions": curve_versions,
        "version_curve_rows": {"power": power_rows, "thrust": thrust_rows},
        "existing_densities": existing_densities,
    }
    if power_rows or thrust_rows:
        detail = "功率 {} 条 / 推力 {} 条".format(power_rows, thrust_rows)
        if version_on_existing == "skip":
            return ImportResult(
                True, ImportCode.SKIPPED,
                "版本已存在曲线行（{}），按跳过策略不写任何行: {} / {}".format(
                    detail, existing.get("name") or type_name, canonical),
                data={"skipped": True, "version_action": "blocked",
                      "version_names": _performance_version_names(
                          existing.get("versions") or []),
                      **facts})
        return ImportResult(
            False, ImportCode.CONFLICT,
            "版本 {} 已存在曲线行（{}）：同一版本不能重复写曲线（不同版本可以同密度）；"
            "如需另一套曲线请换 --version-name，或用 --version-on-existing skip 什么都不写"
            .format(canonical, detail),
            data={"version_action": "blocked", **facts})

    version_action = "reuse" if version_row else "insert"
    conflicts = _density_conflicts(
        list(incoming_densities or []),
        list(existing_densities.get("power") or []) + list(existing_densities.get("thrust") or []))
    if conflicts:
        return ImportResult(
            False, ImportCode.CONFLICT,
            "版本 {} 内空气密度重复：本次 {} 与库内既有密度重叠；同一版本内一个密度只能有"
            "一套功率+推力曲线（手册 §1.19.6；不同版本可以同密度）".format(
                canonical, "、".join("{:g}".format(v) for v in conflicts)),
            data={"version_action": version_action, "density_conflicts": conflicts, **facts})
    return ImportResult(
        True, ImportCode.OK, "版本追加预检通过", data={
            "version_action": version_action,
            "power_rows_for_version": power_rows,
            "thrust_rows_for_version": thrust_rows,
            **facts,
        })


def build_version_plan(db: str, type_name: str, version_name: str,
                       type_id: Optional[str] = None,
                       owner_id: Optional[str] = None,
                       version_on_existing: str = "fail",
                       version_description: Optional[str] = None,
                       curves: Optional[list[CurveInput]] = None,
                       precheck: Optional[dict] = None,
                       wtg_meta: Optional[dict] = None,
                       login: Optional[str] = None) -> ImportResult:
    """给既有 WTType 追加一个性能曲线版本（2×N 条曲线行 + 1 条版本行）。

    曲线写进**既有的** `PowerCurves_Id`/`ThrustCurves_Id` 集合，`Version=<版本名>`；
    `WTTypeVersion` 只在版本行不存在时插 1 行（Type=0），已存在（且无曲线）时复用。
    Design/Certification/Hub/Document 是类型级共享，本路径一律不动。
    单事务；rollback 只删本次新增的曲线行（按新 Id）与本次新增的版本行。
    """
    if curves is None or not curves:
        return ImportResult(
            False, ImportCode.INPUT,
            "add-version 需要曲线来源：--wtg 或 --curves-json 至少给一个（解析后曲线不能为空）")
    inputs = list(curves)
    for curve in inputs:
        if float(curve.air_density) <= 0:
            return ImportResult(False, ImportCode.INPUT,
                                "空气密度必须为正数（{}）".format(curve.air_density))
        if not curve.power_blob or not curve.thrust_blob:
            return ImportResult(False, ImportCode.INPUT,
                                "曲线 blob 为空，拒绝写库（AirDensity={}）"
                                .format(curve.air_density))
    duplicates = dense_duplicates([CurveSet(air_density=c.air_density) for c in inputs])
    if duplicates:
        return _density_conflict_result(duplicates, source="本次追加")
    if precheck is None:
        checked = build_version_precheck(
            db, type_name, version_name, type_id=type_id,
            version_on_existing=version_on_existing,
            incoming_densities=[c.air_density for c in inputs])
    else:
        checked = ImportResult(True, ImportCode.OK, "使用已有预检事实",
                               data=dict(precheck))
    if not checked.ok or checked.code == ImportCode.SKIPPED:
        return checked
    facts = checked.data
    version_action = str(facts.get("version_action") or "insert")
    canonical = str(facts.get("version_name") or version_name).strip()
    wttype_id = str(facts.get("wttype_id") or "")
    power_coll = str(facts.get("power_coll_id") or "")
    thrust_coll = str(facts.get("thrust_coll_id") or "")
    existing = facts.get("existing") or {}
    version_row = dict(facts.get("version_row") or {})

    resolved_owner = ""
    if version_action == "insert":
        resolved_owner, owner_err = _pick_owner(db, owner_id, login=login)
        if not resolved_owner:
            return ImportResult(False, ImportCode.DB_GUARD,
                                "无法确定 OwnerId: " + (owner_err or "unknown"))

    version_id = str(version_row.get("id") or uuid.uuid4())
    warnings: list[str] = []
    if version_action == "reuse":
        warnings.append(
            "版本行已存在（Id={}）且该版本没有任何曲线行：复用该行，只追加本次 {} 条曲线；"
            "版本行本身（含 Description）不改写".format(version_id, len(inputs)))
        if str(version_description or "").strip():
            warnings.append(
                "本次给了 --version-description，但复用既有版本行时不改写旧行，"
                "该 Description 未落库")
    rows = [{"air_density": float(c.air_density), "version": canonical,
             "power_curve_id": str(uuid.uuid4()), "thrust_curve_id": str(uuid.uuid4()),
             "power_blob": c.power_blob, "thrust_blob": c.thrust_blob} for c in inputs]

    stmts: list[str] = [
        # 防漂移：既有类型行与集合引用必须仍是预检时那一份（计划之后被人改名/改引用，
        # 往别的集合里塞曲线就会造出「挂在别人机型下」的版本）。
        # RAISERROR + RETURN：RETURN 立即结束本批，COMMIT 不会执行，事务随连接关闭回滚
        # （不依赖 XACT_ABORT 对 RAISERROR 的处理细节）。
        "IF NOT EXISTS (SELECT 1 FROM dbo.WTType WHERE Id={id} AND Name={name} "
        "AND PowerCurves_Id={power} AND ThrustCurves_Id={thrust}) "
        "BEGIN RAISERROR('add-version target changed: WTType row/collections drifted',16,1); "
        "RETURN; END;".format(
            id=_sql_literal(wttype_id),
            name=mw._sql_text(str(existing.get("name") or type_name)),
            power=_sql_literal(power_coll), thrust=_sql_literal(thrust_coll)),
    ]
    for row in rows:
        stmts.append(
            "INSERT INTO dbo.WTTypeCurve (Id,PersistedValues,AirDensity,"
            "WTTypeCurveCollection_Id,IsRews,Version,Discriminator,TurbulenceIntensity) "
            "VALUES ({cid},{blob},CAST({rho} AS real),{coll},0,{ver},{disc},{ti});".format(
                cid=_sql_literal(row["power_curve_id"]),
                blob=_sql_hex(row["power_blob"]), rho=_sql_float(row["air_density"]),
                coll=_sql_literal(power_coll), ver=mw._sql_text(canonical),
                disc=_sql_literal(DISC_POWER_CURVE),
                ti=_sql_float(TI_UNSET_SENTINEL)))
        stmts.append(
            "INSERT INTO dbo.WTTypeCurve (Id,PersistedValues,AirDensity,"
            "WTTypeCurveCollection_Id,IsRews,Version,Discriminator,TurbulenceIntensity) "
            "VALUES ({cid},{blob},CAST({rho} AS real),{coll},0,{ver},{disc},NULL);".format(
                cid=_sql_literal(row["thrust_curve_id"]),
                blob=_sql_hex(row["thrust_blob"]), rho=_sql_float(row["air_density"]),
                coll=_sql_literal(thrust_coll), ver=mw._sql_text(canonical),
                disc=_sql_literal(DISC_THRUST_CURVE)))
    if version_action == "insert":
        stmts.append(
            "IF EXISTS (SELECT 1 FROM dbo.WTTypeVersion WHERE WTType_Id={type} "
            "AND Name={name}) BEGIN RAISERROR('add-version: version row appeared',16,1); "
            "RETURN; END;".format(type=_sql_literal(wttype_id),
                                  name=mw._sql_text(canonical)))
        stmts.append(
            "INSERT INTO dbo.WTTypeVersion (Id,Name,Description,CreationDateTime,"
            "ModificationDateTime,CreationUserId,ModificationUserId,Type,WTType_Id) VALUES ("
            f"{_sql_literal(version_id)},{mw._sql_text(canonical)},"
            f"{mw._sql_text(version_description) if version_description else 'NULL'},"
            "SYSDATETIME(),SYSDATETIME()," + _sql_literal(resolved_owner) + "," +
            _sql_literal(resolved_owner) + f",0,{_sql_literal(wttype_id)});")
    sql = "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n" + \
        "\n".join(stmts) + "\nCOMMIT;\n"

    curve_ids = [i for row in rows
                 for i in (row["power_curve_id"], row["thrust_curve_id"])]
    rollback = (
        "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
        "DELETE FROM dbo.WTTypeCurve WHERE Id IN (" +
        ",".join(_sql_literal(i) for i in curve_ids) + ");\n"
        "IF @@ROWCOUNT <> {} BEGIN RAISERROR('rollback: new curve rows changed',16,1); "
        "RETURN; END;\n".format(len(curve_ids)))
    if version_action == "insert":
        rollback += (
            "DELETE FROM dbo.WTTypeVersion WHERE Id={id} AND WTType_Id={type} AND Name={name};\n"
            "IF @@ROWCOUNT <> 1 BEGIN RAISERROR('rollback: new version row changed',16,1); "
            "RETURN; END;\n"
            .format(id=_sql_literal(version_id), type=_sql_literal(wttype_id),
                    name=mw._sql_text(canonical)))
    rollback += "COMMIT;\n"

    before = {
        "power": dict(facts.get("power_versions") or {}),
        "thrust": dict(facts.get("thrust_versions") or {}),
        "version_name": canonical,
        "power_rows_for_version": int(facts.get("power_rows_for_version") or 0),
        "thrust_rows_for_version": int(facts.get("thrust_rows_for_version") or 0),
        "type_rows": 1,
        "version_rows_for_name": 1 if version_row else 0,
    }
    not_persisted: dict[str, Any] = {}
    if wtg_meta:
        for key in ("hub_height_m", "elevation_m", "manufacturer",
                    "suggested_heights", "wtg_file"):
            if wtg_meta.get(key) not in (None, [], ""):
                not_persisted[key] = wtg_meta[key]
    not_persisted["schema_scope"] = (
        "曲线按 WTTypeCurve.Version 过滤（GetPowerCurves/GetThrustCurves），本版本新增 "
        "2×{} 条曲线行{}；Design/Certification/Hub/Document 仍为类型级共享"
        "（MUP 1.10.1 schema 没有版本级子表）".format(
            len(rows), "与 1 条 WTTypeVersion 元数据行" if version_action == "insert"
            else "（复用既有版本行）"))
    plan = TurbineVersionPlan(
        wttype_id=wttype_id,
        type_name=str(existing.get("name") or type_name),
        version_id=version_id,
        version_name=canonical,
        requested_version_name=str(version_name or ""),
        version_description=str(version_description or ""),
        sql=sql, rollback_sql=rollback,
        power_coll_id=power_coll, thrust_coll_id=thrust_coll,
        curves=[PlannedCurve(air_density=row["air_density"], version=row["version"],
                             power_curve_id=row["power_curve_id"],
                             thrust_curve_id=row["thrust_curve_id"],
                             power_blob=row["power_blob"], thrust_blob=row["thrust_blob"])
                for row in rows],
        version_action=version_action,
        mode="add-version",
        existing_version=version_row,
        owner_id=resolved_owner,
        before=before,
        warnings=warnings,
        not_persisted=not_persisted,
    )
    return ImportResult(True, ImportCode.OK, "版本追加计划已生成",
                        data={"plan": plan.to_dict(), "plan_obj": plan,
                              "existing": existing, "precheck": facts})


def build_existing_reference_plan(db: str, type_ref: str, version_ref: str,
                                  type_id: Optional[str] = None,
                                  version_id: Optional[str] = None) -> ImportResult:
    """解析「直接选用机型库」引用；apply 时只验证存在，不写任何行。

    W19：两侧一致才算可用——`WTTypeVersion` 有该版本行，**且**功率/推力集合里
    `Version=<name>` 的曲线行都存在（MUP 按曲线 Version 过滤；只认版本行的旧读法
    会把 370e290 遗留的「空版本」当可用版本，实际进 MUP 是 0 条曲线）。
    """
    existing = _resolve_type(db, type_id, type_ref)
    if not existing.get("checked"):
        return ImportResult(False, ImportCode.DB_GUARD,
                            "无法读取目标库: {}".format(existing.get("error") or "unknown"))
    if not existing.get("exists"):
        return ImportResult(
            False, ImportCode.PRECONDITION,
            "库内不存在机型: {}".format(type_ref or type_id),
            data={"existing": existing})
    if existing.get("duplicate"):
        return ImportResult(False, ImportCode.CONFLICT,
                            existing.get("reason") or "同名 WTType 行不唯一",
                            data={"existing": existing})
    if existing.get("version_error"):
        return ImportResult(
            False, ImportCode.DB_GUARD,
            "无法读取既有版本列表: {}".format(existing.get("version_error")),
            data={"existing": existing})
    power_coll = str(existing.get("power") or "")
    thrust_coll = str(existing.get("thrust") or "")
    try:
        power_versions = _curve_version_counts(db, power_coll) if power_coll else {}
        thrust_versions = _curve_version_counts(db, thrust_coll) if thrust_coll else {}
    except Exception as exc:  # noqa: BLE001
        return ImportResult(
            False, ImportCode.DB_GUARD,
            "无法读取既有曲线版本: {}".format(exc),
            data={"existing": existing})
    curve_versions = sorted(set(power_versions) | set(thrust_versions))

    def _curve_rows(collection_id: str, name: str) -> int:
        if not collection_id or not name:
            return 0
        counts = power_versions if collection_id == power_coll else thrust_versions
        return sum(count for text, count in counts.items()
                   if text.strip().casefold() == name.strip().casefold())

    matches = _version_matches(existing.get("versions") or [], version_ref, version_id)
    if len(matches) > 1:
        return ImportResult(
            False, ImportCode.CONFLICT,
            "版本引用命中 {} 行，请改用版本 Id".format(len(matches)),
            data={"existing": existing, "versions": matches})
    if not matches:
        noise = _noise_version_hit(existing.get("versions") or [],
                                   version_ref, version_id)
        if noise:
            return ImportResult(
                False, ImportCode.PRECONDITION,
                "机型 {} 的版本 {} 是噪声版本行（Type=1，Id={}），不能作为性能曲线"
                "版本选用".format(existing.get("name") or type_ref,
                                  version_ref or version_id,
                                  noise.get("id") or "?"),
                data={"existing": existing, "noise_version": noise})
        available = "、".join(_performance_version_names(
            existing.get("versions") or []))
        # 曲线侧有、版本侧没有 = 数据不一致；把两侧事实一起报出来（不静默当不存在）。
        curve_only = [text for text in curve_versions
                      if text.strip().casefold() == str(version_ref or "").strip().casefold()]
        detail = ("；曲线侧存在同名 Version（{}）但 WTTypeVersion 缺行——数据不一致，"
                  "请先用 add-version 补齐版本元数据".format(", ".join(curve_only))
                  if curve_only else "")
        return ImportResult(
            False, ImportCode.PRECONDITION,
            "机型 {} 下不存在版本 {}；可用版本：{}{}".format(
                existing.get("name") or type_ref, version_ref or version_id,
                available or "（无）", detail),
            data={"existing": existing, "curve_versions": curve_versions})
    version = matches[0]
    version_name = str(version.get("name") or version_ref or "")
    power_rows = _curve_rows(power_coll, version_name)
    thrust_rows = _curve_rows(thrust_coll, version_name)
    plan = ExistingReferencePlan(
        wttype_id=str(existing.get("id") or ""),
        version_id=str(version.get("id") or ""),
        type_name=str(existing.get("name") or type_ref or ""),
        version_name=version_name,
        wttype_ref=str(type_ref or existing.get("name") or ""),
        version_ref=str(version_ref or version.get("name") or ""),
        power_rows=power_rows,
        thrust_rows=thrust_rows,
        version_row=version_name)
    if not power_rows or not thrust_rows:
        missing = [label for label, rows in (("功率", power_rows), ("推力", thrust_rows))
                   if not rows]
        return ImportResult(
            False, ImportCode.PRECONDITION,
            "版本 {}/{} 在曲线侧缺{}/或为 0 条（功率 {} 条、推力 {} 条）：MUP 按 "
            "WTTypeCurve.Version 过滤，该版本选不出完整曲线；请先用 "
            "--on-existing add-version 补写曲线".format(
                plan.type_name, plan.version_name, "/".join(missing) if missing else "行",
                power_rows, thrust_rows),
            data={"existing": existing, "version": version,
                  "curve_versions": curve_versions, "power_curve_rows": power_rows,
                  "thrust_curve_rows": thrust_rows})
    return ImportResult(
        True, ImportCode.SKIPPED,
        "沿用库内机型 {}/{}（曲线侧一致：功率 {} 条 / 推力 {} 条；只校验存在，不写库）"
        .format(plan.type_name, plan.version_name, power_rows, thrust_rows),
        data={"skipped": True, "verified": True, "plan": plan.to_dict(),
              "plan_obj": plan, "existing": existing, "version": version,
              "curve_versions": curve_versions})


def _verify_version(db: str, plan: TurbineVersionPlan) -> ImportResult:
    """写后校验：类型行未变、版本行恰 1、每集合 Version=<name> 行数 = N、他版本未变。"""
    n = len(plan.curves)
    expected_power = dict(plan.before.get("power") or {})
    expected_thrust = dict(plan.before.get("thrust") or {})
    version_name = plan.version_name
    expected_power[version_name] = expected_power.get(version_name, 0) + n
    expected_thrust[version_name] = expected_thrust.get(version_name, 0) + n
    try:
        rows = _query_rows(
            db,
            "SELECT (SELECT COUNT(*) FROM dbo.WTType WHERE Id={id}),"
            "(SELECT COUNT(*) FROM dbo.WTType WHERE Name={name}),"
            "(SELECT COUNT(*) FROM dbo.WTType WHERE Id={id} AND Name={name});".format(
                id=_sql_literal(plan.wttype_id),
                name=mw._sql_text(plan.type_name)))
    except Exception as exc:  # noqa: BLE001
        return ImportResult(False, ImportCode.VERIFY, "版本写后校验失败: {}".format(exc))
    if not rows or [int(v) for v in rows[0][:3]] != [1, 1, 1]:
        return ImportResult(
            False, ImportCode.VERIFY,
            "类型行写后校验不一致（行数/名称变化）: got={} expected=[1, 1, 1]".format(
                rows[0] if rows else None))
    try:
        rows = _query_rows(
            db,
            "SELECT (SELECT COUNT(*) FROM dbo.WTTypeVersion "
            " WHERE Id={id} AND WTType_Id={type} AND Name={name} "
            " AND ISNULL(Type,0)=0),"
            "(SELECT COUNT(*) FROM dbo.WTTypeVersion "
            " WHERE WTType_Id={type} AND Name={name} AND ISNULL(Type,0)=0);".format(
                id=_sql_literal(plan.version_id),
                type=_sql_literal(plan.wttype_id),
                name=mw._sql_text(version_name)))
        if not rows or [int(v) for v in rows[0][:2]] != [1, 1]:
            return ImportResult(
                False, ImportCode.VERIFY,
                "版本行写后校验不一致: got={} expected=[1, 1]".format(
                    rows[0] if rows else None))
        power_now = _curve_version_counts(db, plan.power_coll_id)
        thrust_now = _curve_version_counts(db, plan.thrust_coll_id)
    except Exception as exc:  # noqa: BLE001
        return ImportResult(False, ImportCode.VERIFY, "版本写后校验失败: {}".format(exc))
    for label, expected, actual in (("功率", expected_power, power_now),
                                    ("推力", expected_thrust, thrust_now)):
        if actual != expected:
            diff = {"missing": {k: v for k, v in expected.items()
                                if actual.get(k) != v},
                    "unexpected": {k: v for k, v in actual.items()
                                   if expected.get(k) != v}}
            return ImportResult(
                False, ImportCode.VERIFY,
                "{}曲线写后校验不一致（版本={} 期望 {} 条）：{}".format(
                    label, version_name, n, diff))
    for idx, curve in enumerate(plan.curves, 1):
        for mode, blob, curve_id in (("功率", curve.power_blob, curve.power_curve_id),
                                     ("推力", curve.thrust_blob, curve.thrust_curve_id)):
            try:
                rows = _query_rows(
                    db,
                    "SELECT CASE WHEN PersistedValues=%s THEN 1 ELSE 0 END "
                    "FROM dbo.WTTypeCurve WHERE Id=%s;"
                    % (_sql_hex(blob), _sql_literal(curve_id)))
            except Exception as exc:  # noqa: BLE001
                return ImportResult(False, ImportCode.VERIFY, f"blob 写入比对失败: {exc}")
            if not rows:
                return ImportResult(
                    False, ImportCode.VERIFY,
                    f"第 {idx}/{n} 条追加曲线的{mode}行不存在（AirDensity={curve.air_density}）")
            if int(rows[0][0]) != 1:
                return ImportResult(
                    False, ImportCode.VERIFY,
                    f"追加曲线 blob 不一致: 第 {idx}/{n} 条（AirDensity={curve.air_density}）{mode}")
    return ImportResult(
        True, ImportCode.OK, "版本写后校验通过",
        data={"counts": [1, 1], "wttype_id": plan.wttype_id,
              "version_id": plan.version_id, "version_name": version_name,
              "version_action": plan.version_action,
              "curve_counts": {"power": expected_power.get(version_name),
                               "thrust": expected_thrust.get(version_name)},
              "curve_count": n})


def apply_version_plan(db: str, plan: TurbineVersionPlan,
                       allow_prod: bool = False) -> ImportResult:
    """单事务写「曲线行 + 版本行」；校验失败自动按 rollback.sql 撤销本次新增。"""
    if mup_sql.is_prod_db(db) and not allow_prod:
        return ImportResult(False, ImportCode.DB_GUARD,
                            f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if not mup_sql.is_prod_db(db) and not apply_ok(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    ok, out, err = _run_sql(db, plan.sql)
    if not ok:
        return ImportResult(False, ImportCode.DB_WRITE, f"写库失败: {err or out}")
    verified = _verify_version(db, plan)
    if verified.ok:
        return verified
    rb_ok, rb_out, rb_err = _run_sql(db, plan.rollback_sql)
    data = dict(verified.data or {})
    data["rollback"] = {"executed": True, "ok": bool(rb_ok),
                        "output": (rb_out or "")[-2000:], "error": rb_err}
    data["verify_message"] = verified.message
    if rb_ok:
        return ImportResult(False, ImportCode.VERIFY,
                            "版本写后校验失败（{}），已自动回滚".format(verified.message),
                            data=data)
    return ImportResult(False, ImportCode.VERIFY,
                        "版本写后校验失败（{}）且自动回滚失败（需人工介入）".format(
                            verified.message), data=data)


def _archive_name(db: str, name: str) -> str:
    """为 on-existing=replace 生成不冲突的旧行归档名（≤250 字符）。

    改名保留旧行 Id 与全部既有引用（其他站点/快照仍指向旧行），新类型再占用原名。
    """
    room = _WTTYPE_NAME_MAX - len(_ARCHIVE_SUFFIX) - 8
    base = str(name or "")[:max(1, room)]
    for _ in range(5):
        candidate = base + _ARCHIVE_SUFFIX + uuid.uuid4().hex[:8]
        try:
            rows = _query_rows(
                db, "SELECT TOP 1 Id FROM dbo.WTType WHERE Name="
                    + mw._sql_text(candidate) + ";")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("无法检查归档名是否已被占用: {}".format(exc))
        if not rows:
            return candidate
    raise RuntimeError("连续 5 次生成的归档名都已存在，请人工检查 WTType.Name")


# --- 计划与写入 -------------------------------------------------------------
def build_plan(spec: TurbineSpec, wtg: WindTurbineFile, derived: DerivedDesign,
               power_blob: bytes = b"", thrust_blob: bytes = b"", db: str = "",
               owner_id: Optional[str] = None,
               air_density: Optional[float] = None,
               curves: Optional[list[CurveInput]] = None,
               on_existing: str = "fail",
               version_description: Optional[str] = None,
               login: Optional[str] = None) -> ImportResult:
    """生成落库计划。

    P1-11（2026-11-14）：`curves` 给出时按 N 条曲线写——每条曲线（一个 AirDensity）两根
    WTTypeCurve 行（功率+推力），全部写进**同一个** power/thrust collection；集合、WTType、
    WTTypeVersion 的行数不随 N 变（一个机型挂一个集合，靠密度区分曲线）。
    `power_blob/thrust_blob/air_density` 保留给单表旧签名：curves 缺省时由它们 +
    spec.version_name 组成一套，计划形状与改动前逐字一致。
    """
    issues = spec.validate()
    if issues:
        return ImportResult(False, ImportCode.INPUT, "输入不合法", issues=issues)

    if curves is None:
        rho = float(air_density if air_density is not None
                    else (wtg.air_density or DEFAULT_AIR_DENSITY))
        curves = [CurveInput(air_density=rho, version=spec.version_name,
                             power_blob=power_blob, thrust_blob=thrust_blob)]
    if not curves:
        return ImportResult(False, ImportCode.INPUT, "没有曲线可写（curves 为空）")
    for curve in curves:
        if float(curve.air_density) <= 0:
            return ImportResult(False, ImportCode.INPUT,
                                "空气密度必须为正数（{}）".format(curve.air_density))
        if not curve.power_blob or not curve.thrust_blob:
            return ImportResult(False, ImportCode.INPUT,
                                "曲线 blob 为空，拒绝写库（AirDensity={}）".format(curve.air_density))
    duplicates = dense_duplicates([CurveSet(air_density=c.air_density) for c in curves])
    if duplicates:
        return _density_conflict_result(duplicates, source="写入计划")
    rho = float(curves[0].air_density)

    if on_existing not in TURBINE_ON_EXISTING_CHOICES:
        return ImportResult(
            False, ImportCode.INPUT,
            "on_existing 只能是 {}（收到 {!r}）".format(
                "/".join(TURBINE_ON_EXISTING_CHOICES), on_existing))

    existing = probe_existing_type(db, spec.name)
    if not existing.get("checked"):
        return ImportResult(False, ImportCode.DB_GUARD,
                            "无法读取目标库: {}".format(existing.get("error") or "unknown"))
    replaced: dict[str, Any] = {}
    if existing.get("exists"):
        if on_existing == "fail":
            return ImportResult(False, ImportCode.CONFLICT,
                                f"同名风机类型已存在: {spec.name}")
        if on_existing == "skip":
            if not existing.get("skip_ok"):
                return ImportResult(
                    False, ImportCode.CONFLICT,
                    "同名风机类型已存在，但不能直接沿用: {}（{}）；"
                    "请改用 --on-existing replace 覆盖重建，或先修正库内机型".format(
                        existing.get("reason") or "无法确认可用性", spec.name),
                    data={"existing": existing})
            return ImportResult(
                True, ImportCode.SKIPPED,
                "同名风机类型已存在，按跳过策略沿用库内既有数据: {}".format(spec.name),
                data={"skipped": True, "existing": existing})
        # replace：旧行改名归档（保留 Id 与既有引用），新行再占用原名。
        if existing.get("duplicate"):
            return ImportResult(
                False, ImportCode.CONFLICT,
                "同名 WTType 行不唯一（{}），无法安全覆盖；请人工清理后重试".format(
                    spec.name),
                data={"existing": existing})
        try:
            archived = _archive_name(db, spec.name)
        except RuntimeError as exc:
            return ImportResult(False, ImportCode.DB_GUARD, str(exc))
        replaced = {"id": existing.get("id"), "old_name": str(spec.name),
                    "archived_name": archived}

    resolved_owner, owner_err = _pick_owner(db, owner_id or spec.owner_id, login=login or spec.owner_login)
    if not resolved_owner:
        return ImportResult(False, ImportCode.DB_GUARD, "无法确定 OwnerId: " + (owner_err or "unknown"))

    # ---- item5：制造商（WTTypeManufacturer + WTTypeManufacturerProductivity）----
    # GUI（MBAWTTManufacturerWindTurbineTypesCreatorViewModel.Reset）默认
    # Productivity=0.0 / IsAutomatic=0；WTTypeManufacturer 按 Name 复用（迁移
    # 20171210 也是 SELECT DISTINCT Manufacturer 建同名行），没有时才新建。
    manufacturer_name = str(wtg.manufacturer or "").strip()
    manufacturer_id = ""
    manufacturer_created = False
    productivity_id = ""
    if manufacturer_name:
        try:
            manu_rows = _query_rows(
                db,
                "SELECT TOP 2 Id FROM dbo.WTTypeManufacturer WHERE Name="
                + mw._sql_text(manufacturer_name) + ";")
        except Exception as exc:
            return ImportResult(False, ImportCode.DB_GUARD,
                                "无法查询制造商: {}".format(exc))
        if len(manu_rows) > 1:
            return ImportResult(
                False, ImportCode.DB_GUARD,
                "制造商同名行不唯一（{}），无法确定复用哪一行；请人工清理后重试"
                .format(manufacturer_name))
        if manu_rows:
            manufacturer_id = str(manu_rows[0][0]).strip()
        else:
            manufacturer_id = str(uuid.uuid4())
            manufacturer_created = True
        productivity_id = str(uuid.uuid4())

    # ---- item5：可用轮毂高度（WTTypeHub 行，同一 WTTypeHubCollection 归组）----
    # 可用高度 = .wtg SuggestedHeights（去重、正数）；没有就用 --hub-height；
    # 两者都没有按用户口径 125 m。默认高度 = --hub-height（项目解析值优先），
    # 否则取可用高度第一个；默认值不在列表里时补进去（MUP 需默认值可选）。
    hub_heights: list[float] = []
    for raw in wtg.suggested_heights or []:
        try:
            height = float(raw)
        except (TypeError, ValueError):
            continue
        if height > 0 and not any(abs(height - seen) <= 1e-9 for seen in hub_heights):
            hub_heights.append(height)
    default_hub: Optional[float] = None
    if spec.hub_height is not None:
        try:
            candidate = float(spec.hub_height)
        except (TypeError, ValueError):
            candidate = None
        if candidate is not None and candidate > 0:
            default_hub = candidate
    if not hub_heights:
        hub_heights = [default_hub if default_hub is not None else 125.0]
    if default_hub is None:
        default_hub = hub_heights[0]
    if not any(abs(default_hub - seen) <= 1e-9 for seen in hub_heights):
        hub_heights.append(default_hub)
    hub_rows = [{"id": str(uuid.uuid4()), "height": float(height),
                 "default": abs(float(height) - default_hub) <= 1e-9}
                for height in hub_heights]

    ids = {k: str(uuid.uuid4()) for k in (
        "wttype", "design", "cert", "version", "hub", "doc",
        "power_coll", "thrust_coll", "noise_freq_coll", "noise_ws_coll")}
    # 每条曲线两个新 Id；行序 = curves 序（写后校验与回滚都只看集合，不依赖行序）。
    rows = [{"air_density": float(c.air_density), "version": c.version,
             "power_curve_id": str(uuid.uuid4()), "thrust_curve_id": str(uuid.uuid4()),
             "power_blob": c.power_blob, "thrust_blob": c.thrust_blob} for c in curves]
    cert = {k: spec.cert.get(k, v) for k, v in CERT_DEFAULTS.items()}
    design_kw = derived.theoretical_rated_power_kw

    stmts: list[str] = []
    # on-existing=replace：先归档旧同名行（改名不动 Id，既有引用保持有效），再建新行。
    # @@ROWCOUNT 守卫防「计划之后旧行被改名/删除」时误造出第二个同名类型。
    if replaced:
        stmts.append(
            "UPDATE dbo.WTType SET Name=" + mw._sql_text(replaced["archived_name"]) +
            ", ModificationDate=SYSDATETIME() WHERE Id=" + _sql_literal(replaced["id"]) +
            " AND Name=" + mw._sql_text(replaced["old_name"]) + ";\n"
            "IF @@ROWCOUNT <> 1 RAISERROR('archive failed: WTType row changed',16,1);")
    # 父表先行（集合 → 认证/设计 → 曲线 → 主表 → 版本），单事务 + XACT_ABORT 兜底。
    stmts.append(
        "INSERT INTO dbo.WTTypeCurveCollection (Id,Discriminator) VALUES ("
        f"{_sql_literal(ids['power_coll'])},{_sql_literal(DISC_POWER_COLL)});")
    stmts.append(
        "INSERT INTO dbo.WTTypeCurveCollection (Id,Discriminator) VALUES ("
        f"{_sql_literal(ids['thrust_coll'])},{_sql_literal(DISC_THRUST_COLL)});")
    stmts.append(
        "INSERT INTO dbo.WTTypeCurveCollection (Id,Discriminator) VALUES ("
        f"{_sql_literal(ids['noise_freq_coll'])},{_sql_literal(DISC_NOISE_COLL)});")
    stmts.append(
        "INSERT INTO dbo.WTTypeCurveCollection (Id,Discriminator) VALUES ("
        f"{_sql_literal(ids['noise_ws_coll'])},{_sql_literal(DISC_NOISE_COLL)});")
    stmts.append(f"INSERT INTO dbo.WTTypeHubCollection (Id) VALUES ({_sql_literal(ids['hub'])});")
    # 轮毂高度行：全部挂在本次集合下；默认行以 DefaultWTTypeHubCollection_Id=集合Id
    # 标记（FK 实测指向 WTTypeHubCollection.Id；迁移 201910291756065_WTTTropical 同口径）。
    for hub in hub_rows:
        stmts.append(
            "INSERT INTO dbo.WTTypeHub (Id,Height,DefaultWTTypeHubCollection_Id,"
            "WTTypeHubCollection_Id) VALUES ("
            f"{_sql_literal(hub['id'])},{_sql_float(hub['height'])},"
            f"{_sql_literal(ids['hub']) if hub['default'] else 'NULL'},"
            f"{_sql_literal(ids['hub'])});")
    stmts.append(f"INSERT INTO dbo.WTTypeDocumentCollection (Id) VALUES ({_sql_literal(ids['doc'])});")
    if manufacturer_created:
        # 复用既有制造商时不写这一行（名字已是唯一复用键）；Description/文档留空与
        # GUI 新建一致，Creation/Modification/Owner 与 WTType 同口径。
        stmts.append(
            "INSERT INTO dbo.WTTypeManufacturer (Id,Name,Description,Documents_Id,"
            "CreationDate,ModificationDate,CreatorId,OwnerId) VALUES ("
            f"{_sql_literal(manufacturer_id)},{mw._sql_text(manufacturer_name)},"
            "NULL,NULL,SYSDATETIME(),SYSDATETIME(),"
            f"{_sql_literal(resolved_owner)},{_sql_literal(resolved_owner)});")
    stmts.append(
        "INSERT INTO dbo.WTTypeCertification (Id,CertificationNorm,WohlerExponent,SpeedClass,"
        "TurbulenceClass,Vref,Iref,MaximumInflowAngle,MinimumWindShearExponent,"
        "MaximumWindShearExponent,MaximumAirDensity,Vaverage,IsTropical) VALUES ("
        f"{_sql_literal(ids['cert'])},{int(cert['certification_norm'])},{int(cert['wohler_exponent'])},"
        f"{int(cert['speed_class'])},{int(cert['turbulence_class'])},{_sql_float(cert['vref'])},"
        f"{_sql_float(cert['iref'])},{int(cert['maximum_inflow_angle'])},"
        f"{_sql_float(cert['minimum_wind_shear_exponent'])},"
        f"{_sql_float(cert['maximum_wind_shear_exponent'])},{_sql_float(cert['maximum_air_density'])},"
        f"{_sql_float(cert['vaverage'])},{int(cert['is_tropical'])});")
    stmts.append(
        "INSERT INTO dbo.WTTypeDesign (Id,RotorDiameter,NumberOfBlades,PowerControl,"
        "MinRotationalSpeed,MaxRotationalSpeed,CutInSpeed,CutOutSpeed,RatedPower,RatedWindSpeed,"
        "TheoreticalRatedPower) VALUES ("
        f"{_sql_literal(ids['design'])},{_sql_float(wtg.rotor_diameter if wtg.rotor_diameter is not None else 0.0)},"
        f"{int(spec.number_of_blades)},{int(spec.power_control)},"
        f"{_sql_float(DESIGN_DEFAULTS['min_rotational_speed'])},"
        f"{_sql_float(DESIGN_DEFAULTS['max_rotational_speed'])},"
        f"{_sql_float(derived.cut_in_speed)},{_sql_float(derived.cut_out_speed)},"
        f"{_sql_float(derived.rated_power_mw)},{_sql_float(derived.rated_wind_speed)},"
        f"{_sql_float(design_kw)});")
    # 功率曲线：TI=-100 哨兵（未指定）；推力曲线：TI=NULL（金样一致）。
    # Version 是用户可输中文文本（Excel version-name 列），走 _sql_text。
    # 多密度：N 条曲线写进同一个 collection，Version 文本可以逐条不同（默认同一份）。
    for row in rows:
        stmts.append(
            "INSERT INTO dbo.WTTypeCurve (Id,PersistedValues,AirDensity,WTTypeCurveCollection_Id,"
            "IsRews,Version,Discriminator,TurbulenceIntensity) VALUES ("
            f"{_sql_literal(row['power_curve_id'])},{_sql_hex(row['power_blob'])},{_sql_float(row['air_density'])},"
            f"{_sql_literal(ids['power_coll'])},0,{mw._sql_text(row['version']) },"
            f"{_sql_literal(DISC_POWER_CURVE)},{_sql_float(TI_UNSET_SENTINEL)});")
        stmts.append(
            "INSERT INTO dbo.WTTypeCurve (Id,PersistedValues,AirDensity,WTTypeCurveCollection_Id,"
            "IsRews,Version,Discriminator,TurbulenceIntensity) VALUES ("
            f"{_sql_literal(row['thrust_curve_id'])},{_sql_hex(row['thrust_blob'])},{_sql_float(row['air_density'])},"
            f"{_sql_literal(ids['thrust_coll'])},0,{mw._sql_text(row['version']) },"
            f"{_sql_literal(DISC_THRUST_CURVE)},NULL);")    # WTType.Name/TurbineModel/Country/Description/Currency 与 WTTypeVersion.Name 都是
    # 用户/Excel 可输中文的文本列（Excel 样例：country=中国、description=Excel 样例机型），
    # 走 _sql_text；GUID/Discriminator 维持 _sql_literal（批次B 收口，判定原则见 mw._sql_text）。
    stmts.append(
        "INSERT INTO dbo.WTType (Id,Name,TurbineModel,Country,Description,Certification_Id,"
        "Design_Id,Documents_Id,Image_Id,PowerCurves_Id,ThrustCurves_Id,"
        "Financial_WindTurbineCostByKW_Value,Financial_WindTurbineCostByKW_Currency,"
        "WTTypeHubCollection_Id,NoisesFrequencyCurves_Id,NoisesWindSpeedCurves_Id,"
        "CreationDate,ModificationDate,CreatorId,OwnerId,AccessLevel) VALUES ("
        f"{_sql_literal(ids['wttype'])},{mw._sql_text(spec.name)},"
        f"{mw._sql_text(spec.turbine_model or None)},{mw._sql_text(spec.country)},"
        f"{mw._sql_text(spec.description)},{_sql_literal(ids['cert'])},{_sql_literal(ids['design'])},"
        f"{_sql_literal(ids['doc'])},NULL,{_sql_literal(ids['power_coll'])},"
        f"{_sql_literal(ids['thrust_coll'])},{_sql_float(spec.cost_by_kw)},"
        f"{mw._sql_text(spec.currency)},{_sql_literal(ids['hub'])},"
        f"{_sql_literal(ids['noise_freq_coll'])},{_sql_literal(ids['noise_ws_coll'])},"
        "SYSDATETIME(),SYSDATETIME()," + _sql_literal(resolved_owner) + "," +
        _sql_literal(resolved_owner) + f",{int(spec.access_level)});")
    if manufacturer_id:
        # 每机型一行（GUI Reset 默认 Productivity=0.0 / IsAutomatic=0）；WTType_Id
        # 是 FK，必须排在 WTType 之后。
        stmts.append(
            "INSERT INTO dbo.WTTypeManufacturerProductivity (Id,Productivity,IsAutomatic,"
            "WTTypeManufacturer_Id,WTType_Id) VALUES ("
            f"{_sql_literal(productivity_id)},0.0,0,{_sql_literal(manufacturer_id)},"
            f"{_sql_literal(ids['wttype'])});")
    stmts.append(
        "INSERT INTO dbo.WTTypeVersion (Id,Name,Description,CreationDateTime,ModificationDateTime,"
        "CreationUserId,ModificationUserId,Type,WTType_Id) VALUES ("
        f"{_sql_literal(ids['version'])},{mw._sql_text(spec.version_name)},"
        f"{mw._sql_text(version_description) if version_description else 'NULL'},"
        "SYSDATETIME(),SYSDATETIME()," + _sql_literal(resolved_owner) + "," +
        _sql_literal(resolved_owner) + f",0,{_sql_literal(ids['wttype'])});")

    sql = "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n" + "\n".join(stmts) + "\nCOMMIT;\n"
    # 删序 = 子行先于父行：版本 → 主表 → 曲线（按集合，N 条一次覆盖）→ 认证/设计/
    # 单行集合 → 曲线集合。曲线与 WTType 都引用 collection，故集合必须最后删。
    rollback = (
        "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
        f"DELETE FROM dbo.WTTypeVersion WHERE Id={_sql_literal(ids['version'])};\n"
        + (f"DELETE FROM dbo.WTTypeManufacturerProductivity WHERE Id={_sql_literal(productivity_id)};\n"
           if productivity_id else "")
        + f"DELETE FROM dbo.WTType WHERE Id={_sql_literal(ids['wttype'])};\n"
        "DELETE FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN ("
        f"{_sql_literal(ids['power_coll'])},{_sql_literal(ids['thrust_coll'])});\n"
        f"DELETE FROM dbo.WTTypeDesign WHERE Id={_sql_literal(ids['design'])};\n"
        f"DELETE FROM dbo.WTTypeCertification WHERE Id={_sql_literal(ids['cert'])};\n"
        f"DELETE FROM dbo.WTTypeHub WHERE WTTypeHubCollection_Id={_sql_literal(ids['hub'])};\n"
        + (f"DELETE FROM dbo.WTTypeManufacturer WHERE Id={_sql_literal(manufacturer_id)}"
           " AND NOT EXISTS (SELECT 1 FROM dbo.WTTypeManufacturerProductivity WHERE "
           f"WTTypeManufacturer_Id={_sql_literal(manufacturer_id)});\n"
           if manufacturer_created else "")
        + f"DELETE FROM dbo.WTTypeHubCollection WHERE Id={_sql_literal(ids['hub'])};\n"
        f"DELETE FROM dbo.WTTypeDocumentCollection WHERE Id={_sql_literal(ids['doc'])};\n"
        "DELETE FROM dbo.WTTypeCurveCollection WHERE Id IN ("
        f"{_sql_literal(ids['power_coll'])},{_sql_literal(ids['thrust_coll'])},"
        f"{_sql_literal(ids['noise_freq_coll'])},{_sql_literal(ids['noise_ws_coll'])});\n"
    )
    if replaced:
        # 新行删净后再把旧行名还原；旧行 Id 从未变过，其他引用无需修复。
        rollback += (
            "UPDATE dbo.WTType SET Name=" + mw._sql_text(replaced["old_name"]) +
            " WHERE Id=" + _sql_literal(replaced["id"]) +
            " AND Name=" + mw._sql_text(replaced["archived_name"]) + ";\n"
            "IF @@ROWCOUNT <> 1 RAISERROR('restore failed: archived row changed',16,1);\n")
    rollback += "COMMIT;\n"

    not_persisted = {k: v for k, v in {
        # 海拔仍无库级落点（WTType/WTTypeHub 都没有海拔列），只进 plan.json；
        # 制造商/轮毂高度自 item5 起已落 WTTypeManufacturer/WTTypeHub 行。
        "elevation_m": spec.elevation,
        "wtg_file": str(wtg.path),
    }.items() if v not in (None, [], "")}
    plan = WritePlan(
        spec=spec, wtg=wtg, derived=derived, air_density=rho,
        wttype_id=ids["wttype"], design_id=ids["design"], cert_id=ids["cert"],
        version_id=ids["version"], hub_collection_id=ids["hub"],
        document_collection_id=ids["doc"], power_coll_id=ids["power_coll"],
        thrust_coll_id=ids["thrust_coll"], noise_freq_coll_id=ids["noise_freq_coll"],
        noise_ws_coll_id=ids["noise_ws_coll"],
        curves=[PlannedCurve(air_density=row["air_density"], version=row["version"],
                             power_curve_id=row["power_curve_id"],
                             thrust_curve_id=row["thrust_curve_id"],
                             power_blob=row["power_blob"], thrust_blob=row["thrust_blob"])
                for row in rows],
        owner_id=resolved_owner,
        sql=sql, rollback_sql=rollback, not_persisted=not_persisted,
        replaced=dict(replaced),
        manufacturer_name=manufacturer_name,
        manufacturer_id=manufacturer_id,
        manufacturer_created=manufacturer_created,
        productivity_id=productivity_id,
        hub_row_ids=[hub["id"] for hub in hub_rows],
        hub_heights=[hub["height"] for hub in hub_rows],
        default_hub_height=default_hub)
    return ImportResult(True, ImportCode.OK, "写入计划已生成",
                        data={"plan": plan.to_dict(), "plan_obj": plan})


def _verify_count(db: str, label: str, sql: str, expected: int) -> Optional[str]:
    """写后校验的单值计数检查：返回错误文本，None = 通过。"""
    try:
        rows = _query_rows(db, sql)
    except Exception as exc:
        return f"写后校验查询失败（{label}）: {exc}"
    got = str(rows[0][0]).strip() if rows and rows[0] else "无返回"
    if got != str(expected):
        return f"写后校验不一致（{label}）: got={got} expected={expected}"
    return None


def _verify(db: str, plan: WritePlan) -> ImportResult:
    """写后校验：各表计数 + **按集合**分别计数 = N + 每条曲线两条 blob 逐字节比对。

    P1-11：曲线行数不再写死 2——N 条曲线 = 每个集合 N 行，blob 比对覆盖 N x 2 条。
    item5：制造商/产能行、轮毂高度行与默认标记另行逐项校验。
    """
    curves = plan.curves
    n = len(curves)
    try:
        rows = _query_rows(
            db,
            "SELECT "
            "(SELECT COUNT(*) FROM dbo.WTType WHERE Id=%s),"
            "(SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id=%s),"
            "(SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id=%s),"
            "(SELECT COUNT(*) FROM dbo.WTTypeVersion WHERE Id=%s AND WTType_Id=%s),"
            "(SELECT COUNT(*) FROM dbo.WTTypeHubCollection WHERE Id=%s),"
            "(SELECT COUNT(*) FROM dbo.WTTypeDocumentCollection WHERE Id=%s),"
            "(SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id IN (%s,%s,%s,%s)),"
            "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=%s),"
            "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=%s);"
            % (_sql_literal(plan.wttype_id), _sql_literal(plan.design_id),
               _sql_literal(plan.cert_id), _sql_literal(plan.version_id),
               _sql_literal(plan.wttype_id), _sql_literal(plan.hub_collection_id),
               _sql_literal(plan.document_collection_id),
               _sql_literal(plan.power_coll_id), _sql_literal(plan.thrust_coll_id),
               _sql_literal(plan.noise_freq_coll_id), _sql_literal(plan.noise_ws_coll_id),
               _sql_literal(plan.power_coll_id), _sql_literal(plan.thrust_coll_id)))
        if not rows:
            return ImportResult(False, ImportCode.VERIFY, "写后校验无返回")
        expected = [1, 1, 1, 1, 1, 1, 4, n, n]
        got = [int(v) for v in rows[0]]
        if got != expected:
            return ImportResult(False, ImportCode.VERIFY,
                                f"写后校验不一致: got={got} expected={expected}")
    except Exception as exc:
        return ImportResult(False, ImportCode.VERIFY, f"写后校验查询失败: {exc}")

    # blob 逐字节比对：在 SQL 内以二进制字面量等值判定，绕开 sqlcmd 列宽限制。
    # 逐条曲线各查一次（N 条 = N 次查询），失败信息点名密度，便于定位是哪一套写歪了。
    for idx, curve in enumerate(curves, 1):
        for mode, blob, curve_id in (("功率", curve.power_blob, curve.power_curve_id),
                                     ("推力", curve.thrust_blob, curve.thrust_curve_id)):
            try:
                rows = _query_rows(
                    db,
                    "SELECT CASE WHEN PersistedValues=%s THEN 1 ELSE 0 END "
                    "FROM dbo.WTTypeCurve WHERE Id=%s;"
                    % (_sql_hex(blob), _sql_literal(curve_id)))
            except Exception as exc:
                return ImportResult(False, ImportCode.VERIFY, f"blob 写入比对失败: {exc}")
            if not rows:
                return ImportResult(
                    False, ImportCode.VERIFY,
                    f"第 {idx}/{n} 条曲线的{mode}行不存在（AirDensity={curve.air_density}）")
            if int(rows[0][0]) != 1:
                return ImportResult(
                    False, ImportCode.VERIFY,
                    f"blob 写入比对不一致: 第 {idx}/{n} 条曲线（AirDensity={curve.air_density}）{mode}")
    # item5：制造商/产能/轮毂高度的行级校验（单值计数，失败即回滚）。
    if plan.manufacturer_id:
        error = _verify_count(
            db, "制造商行",
            "SELECT COUNT(*) FROM dbo.WTTypeManufacturer WHERE Id=%s AND Name=%s;"
            % (_sql_literal(plan.manufacturer_id), mw._sql_text(plan.manufacturer_name)),
            1)
        if error:
            return ImportResult(False, ImportCode.VERIFY, error)
        error = _verify_count(
            db, "制造商产能行",
            "SELECT COUNT(*) FROM dbo.WTTypeManufacturerProductivity WHERE Id=%s "
            "AND WTTypeManufacturer_Id=%s AND WTType_Id=%s;"
            % (_sql_literal(plan.productivity_id),
               _sql_literal(plan.manufacturer_id), _sql_literal(plan.wttype_id)),
            1)
        if error:
            return ImportResult(False, ImportCode.VERIFY, error)
    if plan.hub_heights:
        hub_lit = _sql_literal(plan.hub_collection_id)
        error = _verify_count(
            db, "轮毂高度行数",
            "SELECT COUNT(*) FROM dbo.WTTypeHub WHERE WTTypeHubCollection_Id=%s;"
            % hub_lit, len(plan.hub_heights))
        if error:
            return ImportResult(False, ImportCode.VERIFY, error)
        error = _verify_count(
            db, "默认轮毂高度行",
            "SELECT COUNT(*) FROM dbo.WTTypeHub WHERE WTTypeHubCollection_Id=%s "
            "AND DefaultWTTypeHubCollection_Id=%s;" % (hub_lit, hub_lit), 1)
        if error:
            return ImportResult(False, ImportCode.VERIFY, error)
        for height in plan.hub_heights:
            error = _verify_count(
                db, "轮毂高度 {}".format(height),
                "SELECT COUNT(*) FROM dbo.WTTypeHub WHERE WTTypeHubCollection_Id=%s "
                "AND Height=%s;" % (hub_lit, _sql_float(height)), 1)
            if error:
                return ImportResult(False, ImportCode.VERIFY, error)

    if plan.replaced:
        # on-existing=replace：旧行必须已改名归档，新行必须唯一占用原名；否则回滚。
        try:
            rows = _query_rows(
                db,
                "SELECT (SELECT COUNT(*) FROM dbo.WTType WHERE Id=%s AND Name=%s),"
                "(SELECT COUNT(*) FROM dbo.WTType WHERE Name=%s);"
                % (_sql_literal(plan.replaced.get("id")),
                   mw._sql_text(plan.replaced.get("archived_name")),
                   mw._sql_text(plan.spec.name)))
        except Exception as exc:
            return ImportResult(False, ImportCode.VERIFY, f"归档改名校验失败: {exc}")
        if not rows or [int(v) for v in rows[0]] != [1, 1]:
            return ImportResult(
                False, ImportCode.VERIFY,
                "归档改名校验不一致: 旧行未改名或原名不唯一（got={} expected=[1, 1]）"
                .format(rows[0] if rows else None))
    return ImportResult(True, ImportCode.OK, "写后校验通过",
                        data={"counts": expected, "curve_count": n,
                              "densities": [c.air_density for c in curves]})


def apply_plan(db: str, plan: WritePlan, allow_prod: bool = False) -> ImportResult:
    """写库 + 写后校验；校验失败立刻执行 rollback.sql 并把回滚结果写进负载（P2-C，P0-5）。

    is_prod_db（allow_prod 显式开关）与 apply_ok 两道守卫已在此（清单里「turbine
    apply_plan 绕过 apply_ok」这一半于 2026-11-14 复核不成立）；本段只补 P2-C 范式
    的 verify 失败自动回滚——以前这里直接 `return _verify(db, plan)`：「已提交又与
    计划漂移」的校验失败只会留下残留行，rollback.sql 落盘却没人执行。
    """
    if mup_sql.is_prod_db(db) and not allow_prod:
        return ImportResult(False, ImportCode.DB_GUARD,
                            f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    # 与其余写者同口径：生产库由 allow_prod 显式放行，副本库才看后缀白名单。
    if not mup_sql.is_prod_db(db) and not apply_ok(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    ok, out, err = _run_sql(db, plan.sql)
    if not ok:
        return ImportResult(False, ImportCode.DB_WRITE, f"写库失败: {err or out}")
    verified = _verify(db, plan)
    if not verified.ok:
        rb_ok, rb_out, rb_err = _run_sql(db, plan.rollback_sql)
        data = dict(verified.data or {})
        data["rollback"] = {"executed": True, "ok": bool(rb_ok),
                            "output": (rb_out or "")[-2000:], "error": rb_err}
        # 校验失败原因必须活着出来，否则负载里只剩「失败」两个字（编排侧无法分岔）。
        data["verify_message"] = verified.message
        detail = f"（{verified.message}）" if verified.message else ""
        if rb_ok:
            return ImportResult(False, ImportCode.VERIFY,
                                f"写后校验失败{detail}，已自动回滚", data=data)
        return ImportResult(False, ImportCode.VERIFY,
                            f"写后校验失败{detail}且自动回滚失败（需人工介入）", data=data)
    return verified


# --- 编排 -------------------------------------------------------------------
@dataclass
class CurveSource:
    """一条曲线来源：一个 .wtg（自身可含多张 PerformanceTable）+ 可选密度覆盖 + Version 文本。

    `air_density` 只能覆盖**单表**文件（多表时无从定位是哪一张，走 INPUT）；
    `version_name` 缺省沿用 spec.version_name（同一机型多套曲线可用同一份文本标签，
    与 GUI 的 23 条样本一致：Version 全是「版本 (1)」，区分靠 AirDensity）。
    """
    wtg: Path
    air_density: Optional[float] = None
    version_name: Optional[str] = None


def _curve_sets_from_parse(parsed: ImportResult) -> list[CurveSet]:
    """parse_wtg 的 data["curves"] -> CurveSet 列表（含 points）。"""
    out: list[CurveSet] = []
    for raw in parsed.data.get("curves") or []:
        out.append(CurveSet(air_density=raw.get("air_density"),
                            points=[CurvePoint(**p) for p in raw.get("points") or []]))
    return out


def _collect_curve_sets(sources: list["CurveSource"], default_version: str
                        ) -> ImportResult:
    """逐来源解析 .wtg → [(CurveSet, version)]；首份 meta 一并带回。

    `air_density` 覆盖只对「一个文件一套曲线」无歧义：多表文件必须让每张表自带密度。
    """
    collected: list[tuple[CurveSet, str]] = []
    first_meta: Optional[dict] = None
    for source in sources:
        parsed = parse_wtg(Path(source.wtg))
        if not parsed.ok:
            return parsed
        if first_meta is None:
            first_meta = parsed.data["wtg_meta"]
        sets = _curve_sets_from_parse(parsed)
        if source.air_density is not None:
            if len(sets) != 1:
                return ImportResult(
                    False, ImportCode.INPUT,
                    "{} 含 {} 张 PerformanceTable：密度覆盖无从定位到某一张，"
                    "多表时请把空气密度写进各表 AirDensity".format(source.wtg, len(sets)))
            if float(source.air_density) <= 0:
                return ImportResult(False, ImportCode.INPUT, "空气密度必须为正数")
            sets[0].air_density = float(source.air_density)
        version = str(source.version_name or default_version)
        for curve in sets:
            collected.append((curve, version))
    if not collected:
        return ImportResult(False, ImportCode.INPUT, "没有曲线可导入（NoCurvesInFile）")
    return ImportResult(True, ImportCode.OK, "曲线来源已解析",
                        data={"collected": collected, "first_meta": first_meta})


def _validate_collected(collected: list[tuple[CurveSet, str]],
                        source_label: str) -> ImportResult:
    """同一批曲线的落库前自检：同密度重复（厂商口径）+ 风速区间合法性。"""
    duplicates = dense_duplicates([curve for curve, _ in collected])
    if duplicates:
        return _density_conflict_result(duplicates, source=source_label)
    for curve, _version in collected:
        derived_curve = derive_design(curve.points)
        if derived_curve.cut_out_speed <= derived_curve.cut_in_speed:
            return ImportResult(
                False, ImportCode.INPUT,
                f"曲线风速区间非法（AirDensity={curve.effective_density()}）: "
                f"CutIn={derived_curve.cut_in_speed} >= CutOut={derived_curve.cut_out_speed}")
    return ImportResult(True, ImportCode.OK, "曲线自检通过")


def _rebuild_curve_inputs(collected: list[tuple[CurveSet, str]], work: Path,
                          lcid: int, golden_power: Optional[Path],
                          golden_thrust: Optional[Path]
                          ) -> ImportResult:
    """逐套重建 blob → data{"inputs": [CurveInput], "self_checks": [kv]}。"""
    if len(collected) <= 1:
        # 单套仍走现有 build_blobs，落点与行为不变（work/artifacts）
        inputs: list[CurveInput] = []
        self_checks: list[dict] = []
        for idx, (curve, version) in enumerate(collected, 1):
            blob_dir = work if len(collected) == 1 else work / "curve_{:02d}".format(idx)
            built = build_blobs(curve.points, blob_dir, lcid=lcid,
                                golden_power=golden_power, golden_thrust=golden_thrust)
            if not built.ok:
                return built
            inputs.append(CurveInput(air_density=curve.effective_density(), version=version,
                                     power_blob=built.data["power_blob"],
                                     thrust_blob=built.data["thrust_blob"]))
            self_checks.append(dict(built.data.get("kv") or {}))
        return ImportResult(True, ImportCode.OK, "blob 重建完成",
                            data={"inputs": inputs, "self_checks": self_checks})

    # 多套走批量入口：一次调用完成全部套，每套独立落盘与自检
    batch_items = []
    labels = []
    for idx, (curve, version) in enumerate(collected, 1):
        blob_dir = work / "curve_{:02d}".format(idx)
        out_dir = blob_dir / "artifacts"
        batch_items.append({
            "points": curve.points,
            "out_dir": out_dir,
            "golden_power": golden_power,
            "golden_thrust": golden_thrust,
        })
        labels.append(f"第 {idx} 套（AirDensity={curve.effective_density()}）")

    built_batch = build_blobs_batch(batch_items, work, lcid=lcid,
                                    golden_power=golden_power, golden_thrust=golden_thrust,
                                    labels=labels)
    if not built_batch.ok:
        return built_batch

    inputs = []
    self_checks = []
    for idx, (curve, version) in enumerate(collected):
        item_data = built_batch.data["items"][idx]
        inputs.append(CurveInput(air_density=curve.effective_density(), version=version,
                                 power_blob=item_data["power_blob"],
                                 thrust_blob=item_data["thrust_blob"]))
        self_checks.append(dict(item_data.get("kv") or {}))

    return ImportResult(True, ImportCode.OK, "blob 重建完成",
                        data={"inputs": inputs, "self_checks": self_checks})


def _version_wtg_meta(first_meta: Optional[dict], spec: TurbineSpec,
                      wtg: Optional[WindTurbineFile]) -> dict:
    """add-version 的 plan.json 元参数：这些**类型级**字段由首建路径落库
    （制造商/轮毂高度见 build_plan item5），add-version 不动，仅在此留档。"""
    meta: dict[str, Any] = {}
    if first_meta:
        for key in ("manufacturer", "suggested_heights"):
            if first_meta.get(key) not in (None, [], ""):
                meta[key] = first_meta[key]
        if first_meta.get("path"):
            meta["wtg_file"] = first_meta["path"]
    if spec.hub_height is not None:
        meta["hub_height_m"] = spec.hub_height
    if spec.elevation is not None:
        meta["elevation_m"] = spec.elevation
    if wtg is not None:
        if wtg.manufacturer and "manufacturer" not in meta:
            meta["manufacturer"] = wtg.manufacturer
        if wtg.suggested_heights and "suggested_heights" not in meta:
            meta["suggested_heights"] = list(wtg.suggested_heights)
    return meta


def run(spec: TurbineSpec, wtg_path: Path, db: str, apply: bool,
        allow_prod: bool = False, out_dir: Optional[Path] = None,
        golden_power: Optional[Path] = None, golden_thrust: Optional[Path] = None,
        lcid: int = DEFAULT_LOCALE_LCID, air_density: Optional[float] = None,
        curve_sources: Optional[list[CurveSource]] = None,
        on_existing: str = "fail",
        version_on_existing: str = "fail",
        version_description: Optional[str] = None,
        verify_existing: bool = False,
        existing_type: Optional[str] = None,
        existing_version: Optional[str] = None,
        existing_type_id: Optional[str] = None,
        existing_version_id: Optional[str] = None) -> ImportResult:
    """编排：解析 -> 逐套重建 blob -> 计划 -> (可选) 写库 + 校验。

    `curve_sources` 给出时按来源逐个解析（Excel 同名多行 = 多个来源，每条自带密度/版本，
    P1-11）；缺省时按 `wtg_path` 单来源走老路径。一个 `WTType` 的 N 套曲线写进同一个
    collection，靠 AirDensity 区分。
    """
    if apply and mup_sql.is_prod_db(db) and not allow_prod:
        return ImportResult(False, ImportCode.DB_GUARD,
                            f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mup_sql.is_prod_db(db) and not apply_ok(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")

    if verify_existing:
        planned = build_existing_reference_plan(
            db, existing_type or spec.name, existing_version or spec.version_name,
            type_id=existing_type_id, version_id=existing_version_id)
        if not planned.ok:
            return planned
        plan: ExistingReferencePlan = planned.data["plan_obj"]
        work = Path(out_dir or (Path.cwd() / "turbine_import_out"))
        work.mkdir(parents=True, exist_ok=True)
        (work / "plan.json").write_text(json.dumps({
            "mode": "verify-existing", "plan": plan.to_dict(),
        }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return ImportResult(
            True, ImportCode.SKIPPED,
            ((("已校验并沿用库内机型 {}/{}（曲线侧 功率 {} / 推力 {} 条；apply 未写任何行）")
              if apply else
              ("dry-run 校验通过：可沿用库内机型 {}/{}（曲线侧 功率 {} / 推力 {} 条；未写库）"))
             .format(plan.type_name, plan.version_name,
                     plan.power_rows, plan.thrust_rows)),
            data={"skipped": True, "verified": True, "plan": plan.to_dict(),
                  "out_dir": str(work), "existing": planned.data.get("existing"),
                  "version": planned.data.get("version")})

    issues = spec.validate()
    if issues:
        return ImportResult(False, ImportCode.INPUT, "输入不合法", issues=issues)
    if air_density is not None and float(air_density) <= 0:
        return ImportResult(False, ImportCode.INPUT, "空气密度必须为正数")
    if on_existing not in TURBINE_ON_EXISTING_CHOICES:
        return ImportResult(
            False, ImportCode.INPUT,
            "on_existing 只能是 {}（收到 {!r}）".format(
                "/".join(TURBINE_ON_EXISTING_CHOICES), on_existing))
    work = Path(out_dir or (Path.cwd() / "turbine_import_out"))

    if on_existing == "add-version":
        # W19：追加版本 = 既有 power/thrust 集合里追加 Version=<版本名> 的 2×N 条曲线
        # + 一条 WTTypeVersion（Type=0）元数据行。曲线来源必须给（.wtg / --curves-json）。
        sources = list(curve_sources) if curve_sources else []
        wtg_text = str(wtg_path or "").strip()
        # Path("") 的 str() 是 "."，不能只看真值（否则「没给来源」会被当成给了目录）。
        if not sources and wtg_text and wtg_text not in (".", ""):
            sources = [CurveSource(wtg=Path(wtg_path), air_density=air_density)]
        if not sources:
            return ImportResult(
                False, ImportCode.INPUT,
                "--on-existing add-version 需要曲线来源（--wtg 或 --curves-json）；"
                "只追加元数据行会让 MUP 按版本过滤出 0 条曲线")
        collected_res = _collect_curve_sets(sources, spec.version_name)
        if not collected_res.ok:
            return collected_res
        collected = collected_res.data["collected"]
        first_meta = collected_res.data["first_meta"]
        version_keys = {str(v or "").strip().casefold() for _, v in collected}
        if len(version_keys) > 1:
            return ImportResult(
                False, ImportCode.INPUT,
                "add-version 一次只写一个版本，本次来源给出 {} 个版本名（{}）；"
                "多版本请分多行/多次调用（Excel 同名多行会按行序自动拆成建型 + add-version）"
                .format(len(version_keys), "、".join(sorted(
                    str(v) for _, v in collected if str(v or "").strip()))))
        checked = _validate_collected(collected, "本次追加")
        if not checked.ok:
            return checked
        # 先做只读预检（类型/子树/版本两侧/同版本密度），再重建 blob。
        pre = build_version_precheck(
            db, spec.name, spec.version_name, type_id=existing_type_id,
            version_on_existing=version_on_existing,
            incoming_densities=[curve.effective_density() for curve, _ in collected])
        work.mkdir(parents=True, exist_ok=True)
        if pre.ok and pre.code == ImportCode.SKIPPED:
            (work / "plan.json").write_text(json.dumps({
                "mode": "add-version", "skipped": True, "precheck": pre.data,
            }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            return ImportResult(True, ImportCode.SKIPPED, pre.message, data=dict(
                pre.data, out_dir=str(work)))
        if not pre.ok:
            return ImportResult(pre.ok, pre.code, pre.message, data=dict(
                pre.data or {}, out_dir=str(work)))
        built = _rebuild_curve_inputs(collected, work, lcid, golden_power, golden_thrust)
        if not built.ok:
            return built
        wtg = WindTurbineFile(
            path=Path(first_meta["path"]),
            description=first_meta["description"], manufacturer=first_meta["manufacturer"],
            rotor_diameter=first_meta["rotor_diameter"],
            suggested_heights=first_meta["suggested_heights"],
            air_density=built.data["inputs"][0].air_density,
            points=collected[0][0].points,
            curves=[curve for curve, _ in collected])
        planned = build_version_plan(
            db, spec.name, spec.version_name, type_id=existing_type_id,
            owner_id=spec.owner_id, version_on_existing=version_on_existing,
            version_description=version_description,
            curves=built.data["inputs"], precheck=pre.data,
            wtg_meta=_version_wtg_meta(first_meta, spec, wtg),
            login=spec.owner_login)
        if not planned.ok or planned.code == ImportCode.SKIPPED:
            return planned
        plan: TurbineVersionPlan = planned.data["plan_obj"]
        (work / "plan.json").write_text(json.dumps({
            "spec": {k: v for k, v in spec.__dict__.items()},
            "mode": plan.mode, "plan": plan.to_dict(),
            "curves": [{"air_density": curve.air_density, "version": curve.version,
                        "self_check": kv}
                       for curve, kv in zip(plan.curves, built.data["self_checks"])],
            "warnings": list(plan.warnings),
        }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
        (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")
        if not apply:
            return ImportResult(True, ImportCode.OK, "版本 dry-run 完成（未写库）", data={
                "plan": plan.to_dict(), "out_dir": str(work),
                "existing": planned.data.get("existing"),
                "version_action": plan.version_action,
                "warnings": list(plan.warnings),
                "not_persisted": dict(plan.not_persisted)})
        applied = apply_version_plan(db, plan, allow_prod=allow_prod)
        if not applied.ok:
            return ImportResult(False, applied.code, applied.message, data={
                "plan": plan.to_dict(), "rollback": str(work / "rollback.sql"),
                "out_dir": str(work), "verify": applied.data,
                "warnings": list(plan.warnings)})
        return ImportResult(True, ImportCode.OK, "版本写入并校验通过", data={
            "plan": plan.to_dict(), "verify": applied.data, "out_dir": str(work),
            "version_action": plan.version_action,
            "warnings": list(plan.warnings),
            "not_persisted": dict(plan.not_persisted)})
    # skip 的语义是「不导入这个文件」：在解析 .wtg / 重建 blob 之前就用库内事实判完，
    # 源文件缺失或损坏也不影响「沿用既有同名机型」。replace 仍要完整解析后重建。
    if on_existing == "skip":
        existing = probe_existing_type(db, spec.name)
        if not existing.get("checked"):
            return ImportResult(False, ImportCode.DB_GUARD,
                                "无法读取目标库: {}".format(existing.get("error") or "unknown"))
        if existing.get("exists"):
            if not existing.get("skip_ok"):
                return ImportResult(
                    False, ImportCode.CONFLICT,
                    "同名风机类型已存在，但不能直接沿用: {}（{}）；"
                    "请改用 --on-existing replace 覆盖重建，或先修正库内机型".format(
                        existing.get("reason") or "无法确认可用性", spec.name),
                    data={"existing": existing})
            message = "同名风机类型已存在，按跳过策略沿用库内既有数据: {}".format(spec.name)
            version_names = _performance_version_names(existing.get("versions") or [])
            if not version_names:
                message += "（库内该机型没有性能版本行）"
            elif spec.version_name not in version_names:
                message += "（库内版本名: {}；本次 version-name={!r} 未写入）".format(
                    "、".join(str(v) for v in version_names), spec.version_name)
            if existing.get("noise_version_count"):
                message += "（另有 {} 条噪声版本行，不计入性能版本）".format(
                    existing["noise_version_count"])
            return ImportResult(True, ImportCode.SKIPPED, message, data={
                "skipped": True, "existing": existing,
                "version_names": version_names})

    sources = list(curve_sources) if curve_sources else [
        CurveSource(wtg=Path(wtg_path), air_density=air_density)]
    if not sources:
        return ImportResult(False, ImportCode.INPUT, "没有曲线来源（curve_sources 为空）")
    collected_res = _collect_curve_sets(sources, spec.version_name)
    if not collected_res.ok:
        return collected_res
    collected = collected_res.data["collected"]
    first_meta = collected_res.data["first_meta"]
    checked = _validate_collected(collected, "本次导入")
    if not checked.ok:
        return checked
    first_curve = collected[0][0]
    derived = derive_design(first_curve.points)

    work.mkdir(parents=True, exist_ok=True)
    built = _rebuild_curve_inputs(collected, work, lcid, golden_power, golden_thrust)
    if not built.ok:
        return built
    inputs: list[CurveInput] = built.data["inputs"]
    self_checks: list[dict] = built.data["self_checks"]

    assert first_meta is not None
    wtg = WindTurbineFile(
        path=Path(first_meta["path"]),
        description=first_meta["description"], manufacturer=first_meta["manufacturer"],
        rotor_diameter=first_meta["rotor_diameter"],
        suggested_heights=first_meta["suggested_heights"],
        air_density=inputs[0].air_density, points=first_curve.points,
        curves=[curve for curve, _ in collected])

    planned = build_plan(spec, wtg, derived, db=db, owner_id=spec.owner_id,
                         air_density=inputs[0].air_density, curves=inputs,
                         on_existing=on_existing,
                         version_description=version_description,
                         login=spec.owner_login)
    if not planned.ok:
        return planned
    if planned.code == ImportCode.SKIPPED:
        # 解析期间另一进程抢先建了同名机型：同样的「沿用既有」策略直接生效。
        return planned
    plan: WritePlan = planned.data["plan_obj"]

    (work / "plan.json").write_text(json.dumps({
        "spec": {k: v for k, v in spec.__dict__.items()},
        "wtg": wtg.to_meta(), "derived": derived.to_dict(),
        "air_density": plan.air_density,
        "plan": plan.to_dict(),
        "curves": [{"air_density": curve.air_density, "version": curve.version,
                    "self_check": kv} for curve, kv in zip(plan.curves, self_checks)],
        "self_check": self_checks[0],
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if not apply:
        return ImportResult(True, ImportCode.OK, "dry-run 完成（未写库）", data={
            "plan": plan.to_dict(), "derived": derived.to_dict(),
            "self_check": self_checks[0], "out_dir": str(work),
            "replaced": dict(plan.replaced),
        })

    applied = apply_plan(db, plan, allow_prod=allow_prod)
    if not applied.ok:
        return ImportResult(False, applied.code, applied.message, data={
            "plan": plan.to_dict(), "rollback": str(work / "rollback.sql"),
            "out_dir": str(work), "verify": applied.data,
            "replaced": dict(plan.replaced),
        })
    return ImportResult(True, ImportCode.OK, "写入并校验通过", data={
        "plan": plan.to_dict(), "self_check": self_checks[0],
        "verify": applied.data, "out_dir": str(work),
        "replaced": dict(plan.replaced),
    })


# --- P1：限功率规则写入（WRA 分析作用域）------------------------------------
# 独立核对（item6 报告 §1.4.2 / §3.1 P1）：
#   · LocalDB 没有 WTTypeCurtailmentRule / WTType*Curtailment 子表；100 表清单里只有
#     CurtailmentConstraints、CurtailmentOperationModes、Conditions 和关联表
#     WRAAnalysisElementsWT_CurtailmentConstraints。
#   · MUPDBMigrations.dll 的迁移序列（AddCurtailmentObjectsInWRAAndInWTT ->
#     MoveCurtailmentObjectsFromWRAToWTT -> MoveCurtailmentRulesToMainWRAObject）
#     表明规则最终挂在综合对象（CurtailmentConstraints.WRAAnalysis_Id）上，并按元素
#     （WRAAnalysisElementsWT_CurtailmentConstraints）生效；不是风机类型子表。
#   · 本实现因此写在综合作用域：mup_turbine_import 里追加 --curtailment-json 分支，
#     既有 --wtg 导入路径的计划形状不受本分支影响。
DISC_WT_ELEMENT = "MTDWRAAnalysisWTConfiguration"
DISC_CURTAILMENT_CONSTRAINT = "MTDCurtailmentConstraint"
DISC_CONDITION_FLOAT = "MTDConditionFloat"
# AND/OR 组合根（IL: MBAWTTCurtailmentRulesValueOperatorsSelector::CreateConditionModel
# 只在 AND/OR 组时才 new MTDCondition{ValueType=6(None), ConditionType=1|2}；单叶子直接返回叶子实体）
DISC_CONDITION = "MTDCondition"
# MTDCurtailmentMode -> 枚举名（IL: OperationMode.Name = ((MTDCurtailmentMode)Mode).ToString()）
CURTAILMENT_MODE_NAMES = {0: "ShutDown", 1: "PowerLimit", 2: "PowerFactor", 3: "NewCurve"}

# MeteodynUtils.Constantes.DataEnums+DataSense（Reflection 读出的显式值）
DATASENSE_VALUES = {
    "wind_speed": 44, "windspeed": 44,
    "ambient_ti": 36, "ambientti": 36, "turbulence_intensity_ambient": 36,
    "temperature": 103, "pressure": 97, "shear": 32, "veer": 118,
    "inflow_angle": 28, "precipitations": 131, "direction": 92,
}
COMPARISON_VALUES = {
    "lessthan": 0, "lessthanorequal": 1, "equal": 2, "notequal": 3,
    "greaterthan": 4, "greaterthanorequal": 5, "between": 6, "notbetween": 7,
}
CURTAILMENT_TYPE_VALUES = {
    "wind": 0, "grid": 1, "noise": 2, "environmental": 3, "other": 4,
}
CURTAILMENT_MODE_VALUES = {
    "shutdown": 0, "powerlimit": 1, "powerfactor": 2, "newcurve": 3,
}


def _enum_value(raw: Any, table: dict[str, int], label: str) -> int:
    if isinstance(raw, int):
        if raw in set(table.values()):
            return int(raw)
        raise ValueError("%s 数值越界: %s" % (label, raw))
    key = str(raw or "").strip().lower().replace(" ", "").replace("-", "").replace("_", "")
    if key in table:
        return table[key]
    raise ValueError("%s 取值不认识: %s" % (label, raw))


@dataclass
class CurtailmentCondition:
    datasense: int                 # DataSense 枚举（44=WindSpeed，36=AmbientTI 等）
    operator: int                  # MTDComparisonType（4=GreaterThan，6=Between）
    value_min: float
    value_max: Optional[float] = None
    hysteresis: bool = False
    hysteresis_enter: float = 0.0
    hysteresis_exit: float = 0.0


@dataclass
class CurtailmentRule:
    name: str
    condition: CurtailmentCondition
    mode: int = 0                  # MTDCurtailmentMode（0=ShutDown / 1=PowerLimit ...）
    rule_type: int = 0             # MTDCurtailmentType（0=WindConstraints ...）
    priority: int = 0
    description: str = ""
    power_value: float = 0.0       # PowerLimit(kW) / PowerFactor
    new_curve_mode: Optional[str] = None
    rule_id: str = ""
    condition_id: str = ""
    operation_mode_id: str = ""
    # 条件树形状：none = 单叶子根（Condition_Id=NULL）；and/or = 组合根 + 一个叶子
    # （IL: CreateConditionModel 只在组合节点建 MTDCondition 根）
    logic: str = "none"
    root_condition_id: str = ""
    # 规则级绑定（P1-1，厂商公众号第 14 期：规则可「应用于所有风机」或单独勾选风机）。
    # bind_elements 存 payload 原值（""=未给）；effective_bind/element_ids 由
    # build_curtailment_plan 解析后回填，供 to_dict 与写后校验使用。
    bind_elements: str = ""
    effective_bind: str = ""
    element_ids: list[str] = field(default_factory=list)

    def validate(self) -> list[ImportIssue]:
        issues: list[ImportIssue] = []
        if not str(self.name or "").strip():
            issues.append(ImportIssue(ImportCode.INPUT, "规则名称不能为空"))
        if self.mode not in (0, 1, 2, 3):
            issues.append(ImportIssue(ImportCode.INPUT, "操作模式只能是 0..3"))
        if self.rule_type not in (0, 1, 2, 3, 4):
            issues.append(ImportIssue(ImportCode.INPUT, "限功率类型只能是 0..4"))
        if self.condition.operator not in (0, 1, 2, 3, 4, 5, 6, 7):
            issues.append(ImportIssue(ImportCode.INPUT, "比较运算符只能是 0..7"))
        if self.condition.datasense <= 0:
            issues.append(ImportIssue(ImportCode.INPUT, "触发参数 DataSense 必须 > 0"))
        if self.condition.operator in (6, 7) and self.condition.value_max is None:
            issues.append(ImportIssue(ImportCode.INPUT, "Between/NotBetween 必须给 value_max"))
        if self.mode == 3 and not str(self.new_curve_mode or "").strip():
            issues.append(ImportIssue(ImportCode.INPUT, "NewCurve 模式必须给 new_curve_mode"))
        if self.logic not in ("none", "and", "or"):
            issues.append(ImportIssue(ImportCode.INPUT, "logic 只能是 none/and/or"))
        if self.mode == 1 and self.power_value <= 0:
            issues.append(ImportIssue(ImportCode.INPUT, "PowerLimit 需要 power_value > 0（kW）"))
        if self.mode == 2 and not (0.0 < self.power_value <= 1.0):
            issues.append(ImportIssue(
                ImportCode.INPUT, "PowerFactor 需要 0 < power_value <= 1（比例，不是百分数）"))
        return issues


@dataclass
class CurtailmentPlan:
    analysis_id: str
    element_ids: list[str]
    rules: list[CurtailmentRule]
    sql: str
    rollback_sql: str
    owner_id: Optional[str] = None

    @property
    def join_count(self) -> int:
        """规则 × 元素 join 行数：逐规则累加（per-rule bind 下各规则元素集不同）。"""
        return sum(len(r.element_ids) for r in self.rules)

    def to_dict(self) -> dict:
        # element_ids 是逐规则元素集的并集，按「规则序 × 元素序」首次出现序去重：
        # 旧 payload（所有规则共用顶层 bind）下它与原来的 SQL ORDER BY 结果逐字一致，
        # 不重排——uniqueidentifier 的库内排序与字符串排序不同，Python 侧再 sort 会漂移。
        return {
            "analysis_id": self.analysis_id,
            "owner_id": self.owner_id,
            "element_count": len(self.element_ids),
            "rule_count": len(self.rules),
            "join_count": self.join_count,
            # 条件行数：单叶子根 1 行；and/or 组合根 + 叶子 2 行
            "condition_row_count": sum(2 if r.root_condition_id else 1 for r in self.rules),
            "rules": [
                {"rule_id": r.rule_id, "name": r.name, "type": r.rule_type,
                 "mode": r.mode, "mode_name": CURTAILMENT_MODE_NAMES.get(r.mode, ""),
                 "logic": r.logic,
                 "condition_id": r.condition_id,
                 "condition_root_id": r.root_condition_id or None,
                 "datasense": r.condition.datasense,
                 "operator": r.condition.operator,
                 "value_min": r.condition.value_min,
                 "value_max": r.condition.value_max,
                 # P1-1：per-rule bind 回显（有效值，已按「规则值否则顶层值」解析）
                 "bind_elements": r.effective_bind,
                 "element_ids": list(r.element_ids),
                 "element_count": len(r.element_ids)}
                for r in self.rules
            ],
        }


def _parse_condition(raw: dict[str, Any]) -> CurtailmentCondition:
    return CurtailmentCondition(
        datasense=_enum_value(raw.get("datasense", "wind_speed"), DATASENSE_VALUES, "datasense"),
        operator=_enum_value(raw.get("operator", "greater_than"), COMPARISON_VALUES, "operator"),
        value_min=float(raw.get("value_min", 0.0)),
        value_max=(None if raw.get("value_max") is None else float(raw["value_max"])),
        hysteresis=bool(raw.get("hysteresis", False)),
        hysteresis_enter=float(raw.get("hysteresis_enter", 0.0) or 0.0),
        hysteresis_exit=float(raw.get("hysteresis_exit", 0.0) or 0.0),
    )


def parse_curtailment_payload(payload: dict[str, Any]) -> tuple[str, str, list[CurtailmentRule]]:
    analysis = str(payload.get("analysis") or "").strip()
    bind = str(payload.get("bind_elements") or "all").strip()
    rules: list[CurtailmentRule] = []
    for idx, raw in enumerate(payload.get("rules") or []):
        if not isinstance(raw, dict):
            raise ValueError("第 %d 条规则不是对象" % (idx + 1))
        # 优先级缺省 = 列表序号 + 1（IL: ApplyToModel 写 IndexOf(rule)+1，1 基）
        raw_priority = raw.get("priority")
        priority = (idx + 1) if raw_priority is None else int(raw_priority)
        rules.append(CurtailmentRule(
            name=str(raw.get("name") or "").strip(),
            description=str(raw.get("description") or ""),
            priority=priority,
            rule_type=_enum_value(raw.get("type", "wind"), CURTAILMENT_TYPE_VALUES, "type"),
            mode=_enum_value(raw.get("mode", "shutdown"), CURTAILMENT_MODE_VALUES, "mode"),
            power_value=float(raw.get("power_value", 0.0) or 0.0),
            new_curve_mode=raw.get("new_curve_mode"),
            logic=str(raw.get("logic") or "none").strip().lower(),
            condition=_parse_condition(raw.get("condition") or {}),
            bind_elements=str(raw.get("bind_elements") or "").strip(),
        ))
    return analysis, bind, rules


def _effective_bind(rule: CurtailmentRule, plan_bind: str) -> str:
    """规则的有效 bind：规则自己的非空值优先，否则沿用顶层（计划级）bind。

    顶层 bind 在 parse_curtailment_payload 里已把缺省落成 "all"，所以这里空串只会来自
    「调用方直接构造 CurtailmentRule」的场景，按写者同口径兜成 all。
    """
    rule_bind = str(rule.bind_elements or "").strip()
    if rule_bind:
        return rule_bind
    plan_bind = str(plan_bind or "").strip()
    return plan_bind or "all"


def _resolve_elements(db: str, analysis_id: str, bind: str) -> list[str]:
    where = ("e.WRAAnalysis_Id=%s AND e.Discriminator=%s"
             % (_sql_literal(analysis_id), _sql_literal(DISC_WT_ELEMENT)))
    join = ""
    if bind and bind.lower() != "all":
        join = "JOIN dbo.WRAWTType w ON w.Id=e.WindTurbineType_Id "
        where += " AND w.Name=%s" % mw._sql_text(bind)
    rows = _query_rows(
        db, "SELECT e.Id FROM dbo.WRAAnalysisElements e %sWHERE %s ORDER BY e.Id;"
        % (join, where))
    return [r[0] for r in rows if r and r[0]]


def _resolve_rule_elements(db: str, analysis_id: str, rules: list[CurtailmentRule],
                           bind: str) -> None:
    """逐规则解析风机元素（P1-1），结果回填到每条规则的 effective_bind / element_ids。

    同一次调用里同一 bind 只查一次库（两条规则都写 `all` 时不多打一条 SQL），但每条规则
    各自持有自己的元素列表——INSERT 按规则发，同一元素被多条规则绑定时各插一行。
    """
    cache: dict[str, list[str]] = {}
    for rule in rules:
        rule.effective_bind = _effective_bind(rule, bind)
        key = ("all" if rule.effective_bind.lower() == "all"
               else rule.effective_bind)
        if key not in cache:
            cache[key] = _resolve_elements(db, analysis_id, rule.effective_bind)
        rule.element_ids = list(cache[key])


def _resolve_analysis(db: str, selector: str) -> tuple[Optional[str], str]:
    """按 Id 或名称解析 WRAAnalysis（名称走 _sql_text，避免 GBK 改写）。

    非 ASCII 选择器不能带 `Id=N'中文'` 分支：批次按控制台代码页解释时会被改写、
    甚至吞掉收尾引号炸掉整条批次（实测 Msg 105）。选择器口径统一交给
    mw._sql_name_or_id（Name 恒 hex、Id 仅限纯 ASCII）。
    """
    rows = _query_rows(
        db, "SELECT TOP 1 Id FROM dbo.WRAAnalysis WHERE %s;"
        % mw._sql_name_or_id("Name", "Id", selector))
    if rows and rows[0]:
        return rows[0][0], ""
    return None, "综合不存在（按 Id 与名称均未命中）: " + selector


def _union_element_ids(rules: list[CurtailmentRule]) -> list[str]:
    """逐规则元素集的并集，按「规则序 × 元素序」首次出现序去重（稳定，不重排）。

    旧 payload（所有规则共用顶层 bind）下每条规则的元素集相同，这里得到的就是原来那条
    `SELECT ... ORDER BY e.Id` 的顺序——计划摘要逐字不变。uniqueidentifier 的库内排序
    与字符串排序不同，所以这里刻意不 sort，保持写者/库给的原序。
    """
    union: list[str] = []
    seen: set[str] = set()
    for rule in rules:
        for element_id in rule.element_ids:
            if element_id not in seen:
                seen.add(element_id)
                union.append(element_id)
    return union


def _curtailment_real_close(left: float, right: float) -> bool:
    """real(float4) 列回读与 Python 双精度的判等（与 _verify 的容差同口径）。"""
    return abs(float(left) - float(right)) <= 0.0001 * (1 + abs(float(right)))


def _curtailment_rule_facts(db: str, analysis_id: str, name: str
                            ) -> tuple[Optional[dict], str]:
    """只读：取同名既有规则的全部事实（约束/条件/操作模式/绑定元素）。

    返回 ``(facts, "")``；没有同名行返回 ``(None, "")``；读失败/同名不唯一返回
    ``(None, 原因)``——调用方据此 fail-closed，不猜「沿用哪一条」。
    """
    try:
        rows = _query_rows(
            db,
            "SELECT cc.Id, cc.Priority, cc.CurtailmentType, cc.Condition_Id, "
            "cc.OperationMode_Id FROM dbo.CurtailmentConstraints cc "
            "WHERE cc.WRAAnalysis_Id=%s AND cc.Name=%s;"
            % (_sql_literal(analysis_id), mw._sql_text(name)))
    except Exception as exc:  # noqa: BLE001
        return None, "读取同名限功率规则失败: %s" % exc
    if not rows:
        return None, ""
    if len(rows) > 1:
        return None, "同名限功率规则不唯一（%d 条），无法确定沿用哪一条" % len(rows)
    row = rows[0]
    if len(row) < 5:
        return None, ("同名限功率规则查询列形状不符（期望 5 列，得到 %d）"
                      % len(row))
    facts: dict[str, Any] = {
        "id": str(row[0]),
        "priority": int(float(row[1])),
        "rule_type": int(float(row[2])),
        "condition_id": str(row[3]),
        "operation_mode_id": str(row[4]),
    }

    # 条件：组合根（ConditionType 1|2）+ 叶子（Condition_Id=根）；单叶子直接就是根。
    try:
        conds = _query_rows(
            db,
            "SELECT c.Id, ISNULL(c.ConditionType,-1), c.Condition_Id, c.Datasense, "
            "c.ConditionOperator1, CAST(c.ValueMin1 AS float), "
            "CAST(c.ValueMax1 AS float), c.Hysteresis, "
            "CAST(c.HysteresisValueEnter AS float), CAST(c.HysteresisValueExit AS float) "
            "FROM dbo.Conditions c WHERE c.Id=%s OR c.Condition_Id=%s;"
            % (_sql_literal(facts["condition_id"]),
               _sql_literal(facts["condition_id"])))
    except Exception as exc:  # noqa: BLE001
        return None, "读取同名限功率规则的条件失败: %s" % exc
    if not conds:
        return None, "同名限功率规则的条件行缺失（Condition_Id=%s）" % facts["condition_id"]
    head = next((r for r in conds if str(r[0]) == facts["condition_id"]), None)
    if head is None:
        return None, "同名限功率规则的条件行缺失（Condition_Id=%s）" % facts["condition_id"]
    child = next((r for r in conds
                  if str(r[2] or "").strip() == facts["condition_id"]
                  and str(r[0]) != facts["condition_id"]), None)
    head_type = int(float(head[1]))
    if head_type in (1, 2):
        if child is None:
            return None, "同名限功率规则的组合条件缺叶子行"
        facts["logic"] = "and" if head_type == 1 else "or"
        leaf = child
    else:
        facts["logic"] = "none"
        leaf = head
    if len(leaf) < 10:
        return None, "同名限功率规则的条件查询列形状不符（期望 10 列，得到 %d）" % len(leaf)
    facts.update({
        "datasense": int(float(leaf[3])),
        "operator": int(float(leaf[4])),
        "value_min": float(leaf[5]),
        "value_max": float(leaf[6]),
        "hysteresis": int(float(leaf[7])) != 0,
        "hysteresis_enter": float(leaf[8]),
        "hysteresis_exit": float(leaf[9]),
    })

    try:
        modes = _query_rows(
            db,
            "SELECT CurtailmentMode, CAST(PowerFactorOrLimit AS float), NewCurveMode, "
            "Name FROM dbo.CurtailmentOperationModes WHERE Id=%s;"
            % _sql_literal(facts["operation_mode_id"]))
    except Exception as exc:  # noqa: BLE001
        return None, "读取同名限功率规则的操作模式失败: %s" % exc
    if not modes or len(modes[0]) < 4:
        return None, "同名限功率规则的操作模式行缺失"
    mode_row = modes[0]
    facts.update({
        "mode": int(float(mode_row[0])),
        "power_value": float(mode_row[1]),
        "new_curve_mode": (None if str(mode_row[2] or "").strip().upper() == "NULL"
                           else str(mode_row[2])),
        "mode_name": str(mode_row[3] or ""),
    })

    try:
        links = _query_rows(
            db,
            "SELECT WRAAnalysisElements_Id FROM "
            "dbo.WRAAnalysisElementsWT_CurtailmentConstraints "
            "WHERE CurtailmentConstraints_Id=%s;"
            % _sql_literal(facts["id"]))
    except Exception as exc:  # noqa: BLE001
        return None, "读取同名限功率规则的绑定元素失败: %s" % exc
    facts["element_ids"] = sorted(str(r[0]) for r in links if r)
    return facts, ""


def _curtailment_rule_diff(rule: "CurtailmentRule", facts: dict) -> list[str]:
    """payload 规则与库内同名规则的内容差异（空列表 = 完全一致，可以沿用）。"""
    diffs: list[str] = []
    c = rule.condition
    value_max = c.value_max if c.value_max is not None else c.value_min
    mode_value = rule.power_value if rule.mode in (1, 2) else 0.0
    curve = str(rule.new_curve_mode or "") if rule.mode == 3 else ""
    checks = [
        ("优先级", rule.priority, facts["priority"]),
        ("限功率类型", rule.rule_type, facts["rule_type"]),
        ("条件组合", rule.logic, facts["logic"]),
        ("触发参数", c.datasense, facts["datasense"]),
        ("比较运算符", c.operator, facts["operator"]),
        ("操作模式", rule.mode, facts["mode"]),
        ("模式名称", CURTAILMENT_MODE_NAMES.get(rule.mode, ""), facts["mode_name"]),
    ]
    for label, want, got in checks:
        if want != got:
            diffs.append("%s（本次 %s / 库内 %s）" % (label, want, got))
    for label, want, got in (
            ("阈值下限", float(c.value_min), facts["value_min"]),
            ("阈值上限", float(value_max), facts["value_max"]),
            ("模式功率值", float(mode_value), facts["power_value"]),
            ("迟滞进", float(c.hysteresis_enter), facts["hysteresis_enter"]),
            ("迟滞出", float(c.hysteresis_exit), facts["hysteresis_exit"])):
        if not _curtailment_real_close(got, want):
            diffs.append("%s（本次 %s / 库内 %s）" % (label, want, got))
    if bool(c.hysteresis) != bool(facts["hysteresis"]):
        diffs.append("迟滞开关（本次 %s / 库内 %s）"
                     % (bool(c.hysteresis), bool(facts["hysteresis"])))
    if curve != str(facts["new_curve_mode"] or ""):
        diffs.append("新曲线模式（本次 %r / 库内 %r）"
                     % (curve or None, facts["new_curve_mode"]))
    if sorted(rule.element_ids) != facts["element_ids"]:
        diffs.append("绑定元素（本次 %d 个 / 库内 %d 个）"
                     % (len(rule.element_ids), len(facts["element_ids"])))
    return diffs


def build_curtailment_plan(db: str, analysis: str, rules: list[CurtailmentRule],
                           bind: str = "all", owner_id: Optional[str] = None,
                           on_existing: str = "fail",
                           owner_login: Optional[str] = None) -> ImportResult:
    if on_existing not in ("fail", "skip"):
        return ImportResult(False, ImportCode.INPUT,
                            "--on-existing 只能是 fail/skip（收到 %r）" % (on_existing,))
    if not str(analysis or "").strip():
        return ImportResult(False, ImportCode.INPUT, "缺少 analysis（综合名或 Id）")
    if not rules:
        return ImportResult(False, ImportCode.INPUT, "规则列表为空")
    issues: list[ImportIssue] = []
    for r in rules:
        issues.extend(r.validate())
    names = [r.name for r in rules]
    if len(set(names)) != len(names):
        issues.append(ImportIssue(ImportCode.INPUT, "规则名称在同一批次内重复"))
    if issues:
        return ImportResult(False, ImportCode.INPUT, "输入不合法", issues=issues)

    analysis_id, err = _resolve_analysis(db, analysis)
    if not analysis_id:
        return ImportResult(False, ImportCode.DB_GUARD, err)
    # P1-1：元素解析改为**逐规则**（规则值否则顶层 bind）。旧 payload 里所有规则都没有
    # bind_elements ⇒ 每条规则的有效 bind 都是顶层值 ⇒ 缓存只查一次库、各规则元素集相同，
    # 计划文本与旧实现逐字一致。
    _resolve_rule_elements(db, analysis_id, rules, bind)
    empty = [r for r in rules if not r.element_ids]
    if empty:
        # fail-closed：任一规则的 bind 命中 0 个元素就整批停（漏绑一条规则的后果是
        # 该规则在 GUI 里不生效，静默放过比报错更贵）。错误信息带规则名。
        return ImportResult(False, ImportCode.DB_GUARD,
                            "综合下没有可绑定的风机元素（%s）" % "；".join(
                                "规则「%s」bind=%s" % (r.name, r.effective_bind)
                                for r in empty))

    existing = _query_rows(
        db, "SELECT TOP 1 Name FROM dbo.CurtailmentConstraints WHERE WRAAnalysis_Id=%s "
            "AND Name IN (%s);"
        % (_sql_literal(analysis_id),
           ",".join(mw._sql_text(r.name) for r in rules)))
    skipped_names: list[str] = []
    if existing:
        if on_existing != "skip":
            return ImportResult(False, ImportCode.CONFLICT,
                                "同名限功率规则已存在: " + str(existing[0][0]))
        # skip 只沿用「内容完全一致」的既有规则：限功率规则直接改计算结果，名字相同
        # 但阈值/模式/绑定元素不同时静默沿用等于把旧配置当成本次配置。
        kept: list[CurtailmentRule] = []
        for rule in rules:
            facts, reason = _curtailment_rule_facts(db, analysis_id, rule.name)
            if reason:
                return ImportResult(False, ImportCode.CONFLICT,
                                    "同名限功率规则「%s」无法安全沿用: %s"
                                    % (rule.name, reason))
            if facts is None:
                kept.append(rule)
                continue
            diffs = _curtailment_rule_diff(rule, facts)
            if diffs:
                return ImportResult(
                    False, ImportCode.CONFLICT,
                    "同名限功率规则「%s」已存在但内容与本次不同（%s）；skip 只沿用完全"
                    "一致的规则，请确认后手工删除旧规则或改规则名"
                    % (rule.name, "；".join(diffs)))
            skipped_names.append(rule.name)
        if not kept:
            return ImportResult(
                True, ImportCode.SKIPPED,
                "同名限功率规则已存在且内容一致，按 --on-existing skip 沿用: "
                + "、".join(skipped_names),
                data={"skipped": True, "skipped_names": skipped_names})
        rules = kept

    resolved_owner, owner_err = _pick_owner(db, owner_id, login=owner_login)
    if not resolved_owner:
        return ImportResult(False, ImportCode.DB_GUARD,
                            "无法确定 OwnerId: " + (owner_err or "unknown"))

    stmts: list[str] = []
    for rule in rules:
        rule.rule_id = str(uuid.uuid4())
        rule.condition_id = str(uuid.uuid4())
        rule.operation_mode_id = str(uuid.uuid4())
        rule.root_condition_id = ""
        c = rule.condition
        # 单值运算符：GUI 把 ValueMin1/ValueMax1 写成同一个值（IL GetConditionValueModel
        # Float 分支 ldloc/stloc 同一个值）；只有显式 value_max（Between 等）才不同。
        value_max = c.value_max if c.value_max is not None else c.value_min
        parent_id = None
        if rule.logic in ("and", "or"):
            rule.root_condition_id = str(uuid.uuid4())
            parent_id = rule.root_condition_id
            stmts.append(
                "INSERT INTO dbo.Conditions (Id,ValueType,ConditionType,"
                "Discriminator,Condition_Id) VALUES ("
                f"{_sql_literal(rule.root_condition_id)},6,"
                f"{1 if rule.logic == 'and' else 2},"
                f"{_sql_literal(DISC_CONDITION)},NULL);")
        stmts.append(
            "INSERT INTO dbo.Conditions (Id,ValueType,ConditionType,Datasense,"
            "ConditionOperator1,ValueMin1,ValueMax1,Hysteresis,HysteresisValueEnter,"
            "HysteresisValueExit,Discriminator,Condition_Id) VALUES ("
            f"{_sql_literal(rule.condition_id)},0,0,{int(c.datasense)},"
            f"{int(c.operator)},{_sql_float(c.value_min)},"
            f"{_sql_float(value_max)},"
            f"{1 if c.hysteresis else 0},{_sql_float(c.hysteresis_enter)},"
            f"{_sql_float(c.hysteresis_exit)},{_sql_literal(DISC_CONDITION_FLOAT)},"
            f"{'NULL' if parent_id is None else _sql_literal(parent_id)});")
        stmts.append(
            "INSERT INTO dbo.CurtailmentOperationModes (Id,Name,ModeId,CurtailmentMode,"
            "PowerFactorOrLimit,NewCurveMode) VALUES ("
            f"{_sql_literal(rule.operation_mode_id)},"
            f"{_sql_literal(CURTAILMENT_MODE_NAMES[rule.mode])},0,{int(rule.mode)},"
            f"{_sql_float(rule.power_value if rule.mode in (1, 2) else 0.0)},"
            f"{mw._sql_text(rule.new_curve_mode if rule.mode == 3 else None)});")
        stmts.append(
            "INSERT INTO dbo.CurtailmentConstraints (Id,Name,Priority,Description,"
            "CurtailmentType,Condition_Id,OperationMode_Id,Discriminator,WRAAnalysis_Id,"
            "CreatorId,CreationDate,OwnerId,AccessLevel) VALUES ("
            f"{_sql_literal(rule.rule_id)},{mw._sql_text(rule.name)},{int(rule.priority)},"
            f"{mw._sql_text(rule.description)},{int(rule.rule_type)},"
            f"{_sql_literal(parent_id or rule.condition_id)},"
            f"{_sql_literal(rule.operation_mode_id)},"
            f"{_sql_literal(DISC_CURTAILMENT_CONSTRAINT)},{_sql_literal(analysis_id)},"
            f"{_sql_literal(resolved_owner)},SYSDATETIME(),{_sql_literal(resolved_owner)},2);")
        for element_id in rule.element_ids:
            stmts.append(
                "INSERT INTO dbo.WRAAnalysisElementsWT_CurtailmentConstraints "
                "(WRAAnalysisElements_Id,CurtailmentConstraints_Id) VALUES ("
                f"{_sql_literal(element_id)},{_sql_literal(rule.rule_id)});")

    sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
           + "\n".join(stmts) + "\nCOMMIT;\n")
    deletes: list[str] = []
    for rule in rules:
        deletes.append(
            "DELETE FROM dbo.WRAAnalysisElementsWT_CurtailmentConstraints "
            "WHERE CurtailmentConstraints_Id=%s;" % _sql_literal(rule.rule_id))
    for rule in rules:
        deletes.append("DELETE FROM dbo.CurtailmentConstraints WHERE Id=%s;"
                       % _sql_literal(rule.rule_id))
    for rule in rules:
        deletes.append("DELETE FROM dbo.CurtailmentOperationModes WHERE Id=%s;"
                       % _sql_literal(rule.operation_mode_id))
        # Conditions 是自引用 FK：必须先删叶子再删 AND/OR 根
        deletes.append("DELETE FROM dbo.Conditions WHERE Id=%s;"
                       % _sql_literal(rule.condition_id))
        if rule.root_condition_id:
            deletes.append("DELETE FROM dbo.Conditions WHERE Id=%s;"
                           % _sql_literal(rule.root_condition_id))
    rollback = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                + "\n".join(deletes) + "\nCOMMIT;\n")

    plan = CurtailmentPlan(analysis_id=analysis_id,
                           element_ids=_union_element_ids(rules), rules=rules,
                           sql=sql, rollback_sql=rollback, owner_id=resolved_owner)
    message = "限功率规则写入计划已生成"
    if skipped_names:
        message += "（--on-existing skip 沿用已存在且内容一致: {}）".format(
            "、".join(skipped_names))
    return ImportResult(True, ImportCode.OK, message,
                        data={"plan": plan.to_dict(), "plan_obj": plan,
                              "skipped_names": skipped_names})


def _sql_real_eq(column: str, value: float) -> str:
    """real(float4) 列与 Python float 的写后判等。

    Conditions.ValueMin1/ValueMax1 在库里是 real（单精度），而计划里的字面量是
    Python 双精度 repr（如 12.34）。`real = 12.34` 会把两侧提到 double 再比：
    12.34000015258789 vs 12.339999999999999，写对了也判不等。改为列侧转 float8
    后按相对容差比较（0.01% + 绝对 1e-4），既容忍 float4 舍入又不放宽到会漏当真错。
    """
    lit = _sql_float(float(value))
    return ("ABS(CAST({} AS float)-{}) <= 0.0001*(1+ABS({}))"
            .format(column, lit, lit))


def _verify_curtailment(db: str, plan: CurtailmentPlan) -> ImportResult:
    rule_count = len(plan.rules)
    condition_ids: list[str] = []
    checks: list[str] = []
    for rule in plan.rules:
        c = rule.condition
        # 单值运算符的 ValueMax1 镜像 ValueMin1（GUI 同值写两列）
        value_max = c.value_max if c.value_max is not None else c.value_min
        mode_value = rule.power_value if rule.mode in (1, 2) else 0.0
        min_check = _sql_real_eq("d.ValueMin1", c.value_min)
        max_check = _sql_real_eq("d.ValueMax1", value_max)
        parent_check = ("d.Condition_Id IS NULL" if not rule.root_condition_id
                        else "d.Condition_Id=%s" % _sql_literal(rule.root_condition_id))
        condition_ids.append(rule.condition_id)
        if rule.root_condition_id:
            condition_ids.append(rule.root_condition_id)
        checks.append(
            "(SELECT COUNT(*) FROM dbo.CurtailmentConstraints c "
            "JOIN dbo.CurtailmentOperationModes o ON o.Id=c.OperationMode_Id "
            "JOIN dbo.Conditions d ON d.Id=c.Condition_Id WHERE c.Id=%s "
            "AND c.CurtailmentType=%d AND c.Priority=%d AND o.CurtailmentMode=%d "
            "AND o.ModeId=0 AND o.Name=%s "
            "AND %s AND d.Datasense=%d AND d.ConditionOperator1=%d AND %s AND %s "
            "AND %s)"
            % (_sql_literal(rule.rule_id), rule.rule_type, rule.priority, rule.mode,
               mw._sql_text(CURTAILMENT_MODE_NAMES[rule.mode]),
               _sql_real_eq("o.PowerFactorOrLimit", mode_value),
               c.datasense, c.operator, min_check, max_check, parent_check))
        checks.append("(SELECT %s FROM dbo.CurtailmentConstraints WHERE Id=%s)"
                      % (mw._sql_text_eq("Name", rule.name), _sql_literal(rule.rule_id)))
        if rule.root_condition_id:
            checks.append(
                "(SELECT COUNT(*) FROM dbo.Conditions WHERE Id=%s AND ValueType=6 "
                "AND ConditionType=%d AND Condition_Id IS NULL "
                "AND Discriminator=N'MTDCondition')"
                % (_sql_literal(rule.root_condition_id),
                   1 if rule.logic == "and" else 2))
    select = (
        "(SELECT COUNT(*) FROM dbo.CurtailmentConstraints WHERE Id IN (%s)),"
        "(SELECT COUNT(*) FROM dbo.Conditions WHERE Id IN (%s)),"
        "(SELECT COUNT(*) FROM dbo.CurtailmentOperationModes WHERE Id IN (%s)),"
        "(SELECT COUNT(*) FROM dbo.WRAAnalysisElementsWT_CurtailmentConstraints "
        "WHERE CurtailmentConstraints_Id IN (%s))"
    ) % (",".join(_sql_literal(r.rule_id) for r in plan.rules),
         ",".join(_sql_literal(cid) for cid in condition_ids),
         ",".join(_sql_literal(r.operation_mode_id) for r in plan.rules),
         ",".join(_sql_literal(r.rule_id) for r in plan.rules))
    select += "," + ",".join(checks)
    try:
        rows = _query_rows(db, "SELECT " + select + ";")
        if not rows:
            return ImportResult(False, ImportCode.VERIFY, "写后校验无返回")
        got = [int(v) for v in rows[0]]
    except Exception as exc:
        return ImportResult(False, ImportCode.VERIFY, f"写后校验查询失败: {exc}")

    expected = [rule_count, len(condition_ids), rule_count,
                plan.join_count] + [1] * len(checks)
    if got != expected:
        return ImportResult(False, ImportCode.VERIFY,
                            f"写后校验不一致: got={got[:6]} expected={expected[:6]}")
    return ImportResult(True, ImportCode.OK, "写后校验通过",
                        data={"counts": expected[:4], "check_count": len(checks),
                              "join_count": plan.join_count,
                              "element_count": len(plan.element_ids)})


def apply_curtailment_plan(db: str, plan: CurtailmentPlan, allow_prod: bool = False
                           ) -> ImportResult:
    if mup_sql.is_prod_db(db) and not allow_prod:
        return ImportResult(False, ImportCode.DB_GUARD,
                            f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    # 与其余写者同口径：生产库由 allow_prod 显式放行，副本库才看后缀白名单。
    if not mup_sql.is_prod_db(db) and not apply_ok(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    ok, out, err = _run_sql(db, plan.sql)
    if not ok:
        return ImportResult(False, ImportCode.DB_WRITE, f"写库失败: {err or out}")
    return _verify_curtailment(db, plan)


def run_curtailment(payload: dict[str, Any], db: str, apply: bool,
                    allow_prod: bool = False, out_dir: Optional[Path] = None,
                    on_existing: str = "fail",
                    owner_login: Optional[str] = None
                    ) -> ImportResult:
    if apply and mup_sql.is_prod_db(db) and not allow_prod:
        return ImportResult(False, ImportCode.DB_GUARD,
                            f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mup_sql.is_prod_db(db) and not apply_ok(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    try:
        analysis, bind, rules = parse_curtailment_payload(payload)
    except ValueError as exc:
        return ImportResult(False, ImportCode.INPUT, str(exc))

    owner_login = owner_login or payload.get("owner_login") or payload.get("owner-login")
    planned = build_curtailment_plan(db, analysis, rules, bind=bind,
                                     owner_id=payload.get("owner_id"),
                                     on_existing=on_existing,
                                     owner_login=owner_login)
    if not planned.ok:
        return planned
    if planned.code == ImportCode.SKIPPED:
        return planned
    plan: CurtailmentPlan = planned.data["plan_obj"]

    work = Path(out_dir or (Path.cwd() / "curtailment_import_out"))
    work.mkdir(parents=True, exist_ok=True)
    (work / "plan.json").write_text(json.dumps(
        {"payload": payload, "plan": plan.to_dict()},
        ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if not apply:
        return ImportResult(True, ImportCode.OK, "dry-run 完成（未写库）",
                            data={"plan": plan.to_dict(), "out_dir": str(work)})
    applied = apply_curtailment_plan(db, plan, allow_prod=allow_prod)
    if not applied.ok:
        return ImportResult(False, applied.code, applied.message,
                            data={"plan": plan.to_dict(),
                                  "rollback": str(work / "rollback.sql"),
                                  "out_dir": str(work), "verify": applied.data})
    return ImportResult(True, ImportCode.OK, "写入并校验通过",
                        data={"plan": plan.to_dict(), "verify": applied.data,
                              "out_dir": str(work)})


# --- CLI --------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="风机类型导入（模式 B）：.wtg 解析 + blob 重建 + 基础子树/制造商/轮毂高度落库")
    p.add_argument("--wtg",
                   help="Windographer .wtg 路径（原文不留存）；一张 PerformanceTable = "
                        "一个空气密度的一套功率+推力曲线，根下多张 = 多密度（P1-11）；"
                        "同一密度重复仍拒绝；与 --curves-json 二选一；"
                        "--verify-existing 时可省略（只校验引用，不读文件）")
    p.add_argument("--name",
                   help="风机类型名称（如 WT6250D220-Test；--verify-existing 可由 "
                        "--existing-type 兜底）")
    p.add_argument("--model", help="TurbineModel（GUI 为用户输入；默认取 .wtg Description 前缀）")
    p.add_argument("--version-name", help="曲线版本名（WTTypeVersion.Name，如 Cp0.429）")
    p.add_argument("--country")
    p.add_argument("--description")
    p.add_argument("--cost-by-kw", type=float, default=0.0)
    p.add_argument("--currency", default="EUR")
    p.add_argument("--blades", type=int, default=DESIGN_DEFAULTS["number_of_blades"])
    p.add_argument("--power-control", type=int, default=DESIGN_DEFAULTS["power_control"])
    p.add_argument("--cert-norm", type=int, default=CERT_DEFAULTS["certification_norm"],
                   help="认证规范（3=IEC 61400-1 Ed.4，1=Ed.3，2=Ed.3.1）")
    p.add_argument("--wohler-exponent", type=int, default=CERT_DEFAULTS["wohler_exponent"])
    p.add_argument("--speed-class", type=int, default=CERT_DEFAULTS["speed_class"])
    p.add_argument("--turbulence-class", type=int, default=CERT_DEFAULTS["turbulence_class"])
    p.add_argument("--access-level", type=int, default=2, choices=(0, 1, 2),
                   help="0=Public / 1=Group / 2=Private")
    p.add_argument("--air-density", type=float,
                   help="覆盖 .wtg 的 PerformanceTable@AirDensity（只对单表 .wtg 有效；"
                        "多表时覆盖无从定位到某一张，直接 INPUT 拒绝）")
    p.add_argument("--curves-json",
                   help="多曲线来源 JSON（Excel 同名多行用）：curves 为列表，每项含 "
                        "wtg / air-density / version-name；每个来源一个 .wtg（可自带多张表）")
    p.add_argument("--locale-lcid", type=int, default=DEFAULT_LOCALE_LCID,
                   help="blob DataSet.Locale LCID（默认 30724=zh，与 GUI SelectedCulture 一致）")
    p.add_argument("--hub-height", type=float,
                    help="默认轮毂高度 m（落 WTTypeHub 默认行；缺省用 .wtg SuggestedHeights，"
                         "都没有按 125 m）")
    p.add_argument("--elevation", type=float, help="海拔（无库级落点，仅记入 plan.json）")
    p.add_argument("--owner-id")
    p.add_argument("--owner-login",
                   help="多账号库按登录名解析 OwnerId/CreatorId，缺省读 MUP_OWNER_LOGIN；显式 owner_id 优先")
    p.add_argument("--golden-power", help="功率 blob 金样（提供则强制逐字节比对）")
    p.add_argument("--golden-thrust", help="推力 blob 金样（提供则强制逐字节比对）")
    p.add_argument("--on-existing", choices=TURBINE_ON_EXISTING_CHOICES, default="fail",
                   help="同名机型已存在时：fail=拒绝（缺省）；skip=跳过导入、沿用库内既有机型"
                        "（要求认证/设计/功率/推力曲线齐全，且不写任何行）；replace=把旧行"
                        "改名归档（<name>~old-<8hex>，保留旧 Id/引用）后用本次 .wtg 重建"
                        "同名机型；add-version=在既有机型下追加一个性能曲线版本"
                        "（既有 power/thrust 集合里写 Version=<版本名> 的 2×N 条曲线行 + "
                        "1 条 WTTypeVersion 元数据行；需要 --wtg/--curves-json）")
    p.add_argument("--version-on-existing", choices=VERSION_ON_EXISTING_CHOICES,
                   default="fail",
                   help="add-version 时该版本名已有曲线行：fail=拒绝（缺省）；"
                        "skip=什么都不写（replace-version 已移除：只归档版本行不搬曲线，"
                        "MUP 会按版本过滤出 0 条曲线）")
    p.add_argument("--verify-existing", action="store_true",
                   help="直接引用既有类型/版本：只校验存在，apply 也不写任何行")
    p.add_argument("--existing-type", help="既有 WTType 名字（--verify-existing 用）")
    p.add_argument("--existing-version", help="既有 WTTypeVersion 名字")
    p.add_argument("--existing-type-id", help="既有 WTType.Id（优先于名字）")
    p.add_argument("--existing-version-id", help="既有 WTTypeVersion.Id（优先于名字）")
    p.add_argument("--version-description",
                   help="版本级 Description（WTTypeVersion.Description，与类型级 "
                        "--description 不同）")
    p.add_argument("--db", required=True, help="目标数据库名（默认拒绝 MUPLocalDb/MUPDB）")
    p.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    p.add_argument("--danger-write-prod", action="store_true",
                   help="允许写生产库（MUPLocalDb/MUPDB，需人工授权）。生产库由该开关"
                        "显式放行；副本库仍要求 _verify/_test/_sandbox 后缀。")
    p.add_argument("--out-dir")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    return p


def description_prefix(description: str) -> str:
    """'WT6250D220 (6250 kW)' -> 'WT6250D220'（便捷初始值；GUI 中该字段为纯用户输入）。"""
    text = str(description or "").strip()
    for sep in (" (", "（"):
        idx = text.find(sep)
        if idx > 0:
            return text[:idx].strip()
    return text


def _build_curtailment_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="风机限功率规则写入（P1，综合作用域：CurtailmentConstraints + Conditions）")
    p.add_argument("--curtailment-json", required=True,
                   help="规则 JSON（analysis / bind_elements / rules[]；rules[].bind_elements "
                        "可选，逐规则覆盖顶层 bind_elements）")
    p.add_argument("--db", required=True, help="目标数据库名（默认拒绝 MUPLocalDb）")
    p.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    p.add_argument("--danger-write-prod", action="store_true",
                   help="允许写生产库（MUPLocalDb/MUPDB，需人工授权）。生产库由该开关"
                        "显式放行；副本库仍要求 _verify/_test/_sandbox 后缀。")
    p.add_argument("--out-dir")
    p.add_argument("--on-existing", choices=("fail", "skip"), default="fail",
                   help="同名限功率规则已存在时：fail=报错停（默认）/ "
                        "skip=仅当内容完全一致时沿用（阈值/模式/绑定元素任一不同仍报错）")
    p.add_argument("--owner-login",
                   help="多账号库按登录名解析 OwnerId/CreatorId，缺省读 MUP_OWNER_LOGIN；显式 owner_id 优先")
    p.add_argument("--json", action="store_true")
    return p


def main_curtailment(argv: Optional[list[str]] = None) -> int:
    args = _build_curtailment_parser().parse_args(argv)
    path = Path(args.curtailment_json)
    if not path.is_file():
        print("[FAIL] 规则 JSON 不存在: " + str(path))
        return 2
    try:
        payload = json.loads(mtd.read_text_auto(path)[0])
    except (OSError, ValueError, mtd.TextDecodeError) as exc:
        print("[FAIL] 规则 JSON 读取失败: " + str(exc))
        return 2
    result = run_curtailment(payload, args.db, apply=args.apply,
                             allow_prod=args.danger_write_prod,
                             out_dir=Path(args.out_dir) if args.out_dir else None,
                             on_existing=args.on_existing,
                             owner_login=args.owner_login)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        if result.data.get("plan"):
            plan = result.data["plan"]
            print("  rules=" + str(plan.get("rule_count")) +
                  " elements=" + str(plan.get("element_count")) +
                  " joins=" + str(plan.get("join_count")) +
                  " conditions=" + str(plan.get("condition_row_count")))
            for idx, rule in enumerate(plan.get("rules") or [], start=1):
                shape = ("and/or-root+leaf" if rule.get("condition_root_id")
                         else "leaf-root")
                print("  rule%d mode=%s logic=%s shape=%s bind=%s elements=%s" % (
                    idx, rule.get("mode_name") or rule.get("mode"),
                    rule.get("logic"), shape,
                    rule.get("bind_elements"), rule.get("element_count")))
        if result.data.get("verify"):
            print("  verify=" + json.dumps(result.data["verify"], ensure_ascii=False))
        for issue in result.issues:
            print("  issue: " + issue.code + " " + issue.message)
    return result.exit_code()


def load_curve_sources(path: Path) -> ImportResult:
    """--curves-json -> [CurveSource]（data["curve_sources"]）。

    JSON 形状：{"curves": [{"wtg": path, "air-density": 1.225, "version-name": "标况"}, ...]}
    （顶层直接是列表也认）。连字符形键与 Excel 列名一致，下划线形也接受。
    """
    path = Path(path)
    if not path.is_file():
        return ImportResult(False, ImportCode.INPUT, f"曲线来源 JSON 不存在: {path}")
    try:
        raw = json.loads(mtd.read_text_auto(path)[0])
    except (OSError, ValueError, mtd.TextDecodeError) as exc:
        return ImportResult(False, ImportCode.INPUT, f"曲线来源 JSON 解析失败: {exc}")
    items = raw.get("curves") if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        return ImportResult(False, ImportCode.INPUT, "曲线来源 JSON 里没有 curves（列表且非空）")
    sources: list[CurveSource] = []
    for idx, item in enumerate(items, 1):
        if not isinstance(item, dict):
            return ImportResult(False, ImportCode.INPUT, f"第 {idx} 条曲线不是对象")
        wtg = item.get("wtg") or item.get("wtg-file")
        if not str(wtg or "").strip():
            return ImportResult(False, ImportCode.INPUT, f"第 {idx} 条曲线缺 wtg")
        density = item.get("air-density", item.get("air_density"))
        if density is not None:
            try:
                density = float(density)
            except (TypeError, ValueError):
                return ImportResult(False, ImportCode.INPUT,
                                    f"第 {idx} 条曲线的 air-density 不是数值: {density}")
            if density <= 0:
                return ImportResult(False, ImportCode.INPUT,
                                    f"第 {idx} 条曲线的 air-density 必须为正数: {density}")
        version = item.get("version-name", item.get("version_name"))
        sources.append(CurveSource(wtg=Path(str(wtg)), air_density=density,
                                   version_name=str(version) if version else None))
    return ImportResult(True, ImportCode.OK, "曲线来源已读取",
                        data={"curve_sources": sources})


def main(argv: Optional[list[str]] = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if "--curtailment-json" in args_list:
        return main_curtailment(args_list)
    parser = _build_parser()
    args = parser.parse_args(args_list)
    if args.verify_existing:
        if not args.name:
            args.name = args.existing_type or ""
        if not args.version_name:
            args.version_name = args.existing_version or ""
        if not (args.existing_type or args.existing_type_id):
            parser.error("--verify-existing 需要 --existing-type 或 --existing-type-id")
        if not (args.existing_version or args.existing_version_id):
            parser.error("--verify-existing 需要 --existing-version 或 --existing-version-id")
    if not args.name:
        parser.error("--name 必须给（--verify-existing 可由 --existing-type 兜底）")
    if not args.version_name:
        parser.error("--version-name 必须给（--verify-existing 可由 --existing-version 兜底）")
    if args.curves_json and args.wtg:
        parser.error("--wtg 与 --curves-json 只能二选一（多来源走 --curves-json）")
    if args.verify_existing and (args.wtg or args.curves_json):
        parser.error("--verify-existing 只校验既有类型/版本，不接受 --wtg/--curves-json")
    sources: Optional[list[CurveSource]] = None
    # add-version 现在要写曲线，和建型一样必须有来源（.wtg 或 --curves-json）。
    needs_source = not args.verify_existing
    if args.curves_json and needs_source:
        loaded = load_curve_sources(Path(args.curves_json))
        if not loaded.ok:
            if args.json:
                print(json.dumps(loaded.to_dict(), ensure_ascii=False, indent=2, default=str))
            else:
                print("[FAIL] " + loaded.message)
            return loaded.exit_code()
        sources = loaded.data["curve_sources"]
        args.wtg = str(sources[0].wtg)
    elif needs_source and not args.wtg:
        parser.error("--wtg 或 --curves-json 必须给一个")
    if not args.model and needs_source:
        parsed = parse_wtg(Path(args.wtg))
        args.model = description_prefix(parsed.data["wtg_meta"]["description"]) if parsed.ok else ""
    spec = TurbineSpec(
        name=args.name, version_name=args.version_name, turbine_model=args.model,
        access_level=args.access_level, owner_id=args.owner_id, owner_login=args.owner_login,
        country=args.country,
        description=args.description, cost_by_kw=args.cost_by_kw, currency=args.currency,
        number_of_blades=args.blades, power_control=args.power_control,
        cert={
            "certification_norm": args.cert_norm, "wohler_exponent": args.wohler_exponent,
            "speed_class": args.speed_class, "turbulence_class": args.turbulence_class,
        },
        hub_height=args.hub_height, elevation=args.elevation,
    )
    result = run(
        spec, Path(args.wtg) if args.wtg else Path(""), args.db,
        apply=args.apply, allow_prod=args.danger_write_prod,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        golden_power=Path(args.golden_power) if args.golden_power else None,
        golden_thrust=Path(args.golden_thrust) if args.golden_thrust else None,
        lcid=args.locale_lcid, air_density=args.air_density,
        curve_sources=sources, on_existing=args.on_existing,
        version_on_existing=args.version_on_existing,
        version_description=args.version_description,
        verify_existing=args.verify_existing,
        existing_type=args.existing_type, existing_version=args.existing_version,
        existing_type_id=args.existing_type_id,
        existing_version_id=args.existing_version_id,
    )
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        if result.data.get("plan"):
            plan = result.data["plan"]
            print("  wttype_id=" + str(plan.get("wttype_id", "")))
            if plan.get("mode") == "add-version":
                print("  version={} action={} curves={} inserts={}".format(
                    plan.get("version_name"), plan.get("version_action"),
                    plan.get("curve_count"), plan.get("insert_count")))
            if plan.get("derived"):
                print("  derived=" + json.dumps(plan.get("derived", {}), ensure_ascii=False))
        if result.data.get("version_action"):
            for warning in result.data.get("warnings") or []:
                print("  warning: " + str(warning))
        if result.data.get("verify"):
            print("  verify=" + json.dumps(result.data["verify"].get("counts", [])))
        if result.data.get("skipped"):
            existing = result.data.get("existing") or {}
            print("  skipped existing_id=" + str(existing.get("id") or "") +
                  " versions=" + str(existing.get("performance_version_count")
                                       if existing.get("performance_version_count") is not None
                                       else existing.get("version_count") or 0) +
                  (" noise_versions=" + str(existing.get("noise_version_count"))
                   if existing.get("noise_version_count") else ""))
        if result.data.get("replaced"):
            print("  replaced=" + json.dumps(result.data["replaced"], ensure_ascii=False))
        for issue in result.issues:
            print("  issue: " + issue.code + " " + issue.message)
    return result.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
