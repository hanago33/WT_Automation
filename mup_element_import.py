# encoding: utf-8
"""数据层写入 MUP 站点元素（测风点/风机/结果点）并挂载到配置。

背景（2026-11-04 生产库 (localdb)\\Meteodyn / MUPLocalDb 只读侦察，
见 99_synthesis/2026-11-04-element-datalayer-zcode.md）
----
· dbo.Elements 按 Discriminator 分型（TPH 单表），153 行实测值域只有 3 个：
    MTDElementMast        测风点 [Observed]：Point_X/Y/HZ + Point_HZCoordType=1，无 VertProfiles。
    MTDElementWindTurbine 风机   [Observed]：同上 + WT_Diameter=0.0/WT_PosRes=0（全库 147 行皆如此）
                                + 恰 1 行 dbo.VertProfiles 风廓线。占位值主导金样 = 144/147 行
                                HMin=20/HMax=200/Step=20（轮毂+10 档，综合侧计算点 ComputationId
                                同口径）；test 站 JWD 3 行 0/0/0 是少数态（侧审 E-P1-2）。
                                默认写 20/200/20，--vp-hmin/--vp-hmax/--vp-step 可覆盖。
    MTDElementMapping     绘图   [Observed]：Quad_* 几何（GUI 资源 MBAElementEnum_Mapping=绘图）。
                          本脚本不写它 —— 归 mup_mapping_import.py（Quad 金样已逐字段解码）。
· 结果点（GUI 资源 MBAElementEnum_Point=结果点 [Observed]）对应 C# 类
  MTD.Site.Model.MTDElementPoint（MTDSiteModel.dll TypeDef，继承 PointBase→ElementObject；
  MUPXmlMigrations.dll 亦含独立字符串）—— 生产库 0 行（尚未有人建过）。
  判别值按 EF6 TPH「判别值=类名」惯例取 'MTDElementPoint' [Inferred]；该惯例对全部 3 个已观测
  判别值与 MUPSiteObject 成立。同族类型另有 MTDElementVerticalProfile=风廓线（VP_* 列）、
  MTDElementComputationPoint（elementId+subsetKey+ComputationId 包装器，非 Elements 行）。
· dbo.Elements.Parent_Id → dbo.Sites.Id（ON DELETE CASCADE）；元素不直接挂 Case。
· dbo.Configuration_Element(ConfigurationId, ElementId) 把元素挂到 Configurations；
  默认配置 Name=CaseElementConfiguration（mup_site_import.py 创建）。
· 风机元素不携带机型引用（全库无 Elements→WTType* 外键/列）：机型在 WRA 分析设置时经
  WRAAnalysisElements.WindTurbineType_Id → WRAWTType（分析级快照）落库。
  --turbine 的 wtg 参数仅做目标库存在性校验（WTType.TurbineModel / WTTypeVersion.Name）。
· test 站点全部元素 PersistentComputationModel=NULL、ElementColor=NULL 仍正常显示 —— 写入路径无需这些列。

设计
----
· 默认 dry-run；--apply 显式写库；目标库必须命中副本白名单 *_verify/_test/_sandbox，
  生产库 MUPLocalDb 一律拒绝（复用 mup_weather_import 闸门）。
· 结果点判别值 MTDElementPoint 属 inference（EF6 判别值=类名惯例 + 类型层次观测，
  未经 MUP GUI 打开站点验收）：--result 必须搭配 --allow-unverified-result-point 才放行
  （风格同 mup_cfd_import 的 --allow-unverified-atlas，侧审 E-P1-1）；plan.json 按
  discriminator_evidence 记录各判别值的证据分级。
· 单事务（XACT_ABORT）+ rollback.sql（Configuration_Element → VertProfiles → Elements 逆序）
  + 写后校验（逐元素判别值/Label/坐标/State/Parent_Id/配置挂载数/VP 行数与 HMin/HMax/Step）。
· 写后校验失败时自动执行 rollback.sql 并把回滚结果写进返回负载（侧审 E-P2-2：回滚成功
  = 失败态可解释；回滚失败 = 升级为需人工介入）。
· 同站点 (Discriminator, Label) 重复 → 拒（CONFLICT）；批内同型重名 → 拒（INPUT）。
"""
from __future__ import annotations

import argparse
import json
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import mup_weather_import as mw
import mup_pcm

__all__ = [
    "ElementSpec", "ElementPlan", "parse_element_arg", "build_plan", "apply_plan",
    "run", "main", "parse_ground_elevation",
    "ConfigPlan", "build_config_plan", "apply_config_plan", "create_config",
    # 只读预检面（Excel 编排器的 config/mapping 预检共用这几个 owner 函数：
    # 解析与冲突判据只有一份，预检不复制 SQL/字符串判据）。
    "resolve_config_elements_facts", "precheck_config", "precheck_mapping_config",
]

DISC_MAST = "MTDElementMast"
DISC_TURBINE = "MTDElementWindTurbine"
DISC_RESULT = "MTDElementPoint"   # 结果点：GUI-zh MBAElementEnum_Point + TypeDef 观测；EF6 判别值=类名
DISC_BY_KIND = {"mast": DISC_MAST, "turbine": DISC_TURBINE, "result": DISC_RESULT}
DEFAULT_CASE_NAME = "WT"
DEFAULT_CONFIG_NAME = "CaseElementConfiguration"

_KIND_LABEL = {"mast": "测风点", "turbine": "风机", "result": "结果点"}


def _sql_text(value: Optional[str]) -> str:
    """文本字面量（代码页无关）——批次B（2026-11-06）已上收为 `mw._sql_text` 公共
    实现，本模块只留薄委托（按名解析侧也必须走 hex 的原因见 mw._sql_text：
    `WHERE Name=N'中文'` 的比较字面量在 GBK stdin 通道上被改写，恒不命中）。
    覆盖面：按名解析 WHERE 里的用户可输中文文本（站点名/案例名/配置名/机型名）。
    """
    return mw._sql_text(value)


# --- 输入模型 ---------------------------------------------------------------
@dataclass
class ElementSpec:
    kind: str            # mast | turbine | result
    label: str
    x: Optional[float] = None
    y: Optional[float] = None
    z: Optional[float] = None
    wtg: Optional[str] = None   # 仅 turbine：仅校验目标库存在性，不写入元素

    def validate(self) -> list[mw.ImportIssue]:
        issues: list[mw.ImportIssue] = []
        if self.kind not in DISC_BY_KIND:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"未知元素类型: {self.kind}"))
        if not str(self.label or "").strip():
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"{_KIND_LABEL.get(self.kind, self.kind)} 名称不能为空"))
        if self.kind in ("mast", "turbine", "result") and (
                self.x is None or self.y is None or self.z is None):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                         f"{self.label}: {self.kind} 必须提供 x,y,z 坐标"))
        return issues


def parse_element_arg(kind: str, text: str) -> tuple[Optional[ElementSpec], Optional[str]]:
    """解析 'label,x,y,z[,wtg]'；返回 (spec, error)。"""
    parts = [p.strip() for p in str(text).split(",")]
    label = parts[0] if parts else ""
    if kind == "mast":
        if len(parts) != 4:
            return None, f"--mast 需要 label,x,y,z 共 4 段（收到 {len(parts)} 段: {text}）"
        wtg = None
    elif kind == "turbine":
        if len(parts) not in (4, 5):
            return None, f"--turbine 需要 label,x,y,z[,wtg] 共 4-5 段（收到 {len(parts)} 段: {text}）"
        wtg = parts[4] if len(parts) == 5 else None
    elif kind == "result":
        if len(parts) != 4:
            return None, f"--result 需要 label,x,y,z 共 4 段（收到 {len(parts)} 段: {text}）"
        wtg = None
    else:
        return None, f"未知元素类型: {kind}"
    spec = ElementSpec(kind=kind, label=label, wtg=wtg)
    if len(parts) >= 4:
        try:
            spec.x, spec.y, spec.z = float(parts[1]), float(parts[2]), float(parts[3])
        except ValueError as exc:
            return None, f"{label}: 坐标解析失败（{exc}）"
    return spec, None


def parse_ground_elevation(text: str) -> tuple[Optional[tuple[str, float]], Optional[str]]:
    """Parse a repeatable `label=value` ground elevation argument (fail closed)."""
    parts = str(text).split("=", 1)
    label = parts[0].strip()
    if len(parts) != 2 or not label or not parts[1].strip():
        return None, f"--ground-elevation 需要 label=value（收到: {text}）"
    try:
        value = float(parts[1].strip())
    except ValueError as exc:
        return None, f"{label}: 地面高程解析失败（{exc}）"
    if not value == value or value in (float("inf"), float("-inf")):
        return None, f"{label}: 地面高程必须是有限数"
    return (label, value), None


# --- 工具 -------------------------------------------------------------------
def _num(value: float) -> str:
    # repr(float) 是 Python 最短往返表示，SQL float 可直接解析。
    return repr(float(value))


def _coord_or_null(value: Optional[float]) -> str:
    return _num(value) if value is not None else "NULL"


# --- 解析站点/案例/配置 -------------------------------------------------------
def _rows(db: str, sql: str, query_rows: Optional[Callable] = None) -> list:
    """只读查询的唯一入口：预检（Excel 编排器）可注入只读替身，写者缺省走生产通道。

    预检与写者必须读同一批 SQL（同一 owner）；可注入的只是**传输层**，不是判据。
    """
    channel = query_rows or mw._query_rows
    return channel(db, sql)


def _resolve_site_and_case(db: str, site: Optional[str], case: str,
                           query_rows: Optional[Callable] = None
                           ) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """返回 (site_id, site_name, case_id, error)。"""
    lit = mw._sql_literal
    if site:
        try:
            # R2：站点名/案例名是用户可输中文的文本列，比较字面量走 _sql_text（hex）；
            # site_id/case_id 是库内 GUID，维持 lit。
            rows = _rows(db, f"SELECT Id, Name FROM dbo.Sites WHERE Name={_sql_text(site)};",
                         query_rows)
        except Exception as exc:
            return None, None, None, f"无法读取目标库: {exc}"
        if not rows:
            return None, None, None, f"站点不存在: {site}"
        if len(rows) > 1:
            return None, None, None, f"站点名不唯一: {site}（{len(rows)} 行）"
        if len(rows[0]) < 2:
            # 读通道返回列数不足（sqlcmd 输出被拆坏/替身桩过于宽松）：按「读不了」处理，
            # 不当成站点存在——否则下面 rows[0][1] 会裸 IndexError 穿透预检。
            return None, None, None, "无法读取目标库: 站点查询返回列数不足（期望 Id+Name）"
        site_id, site_name = rows[0][0], rows[0][1]
        try:
            crows = _rows(db, f"SELECT Id FROM dbo.Cases WHERE Parent_Id={lit(site_id)} "
                              f"AND Name={_sql_text(case)};", query_rows)
            if not crows:
                names = _rows(db, f"SELECT Name FROM dbo.Cases WHERE Parent_Id={lit(site_id)};",
                              query_rows)
                avail = "、".join(str(r[0]) for r in names) or "(无)"
                return None, None, None, f"站点 {site} 下无计算案例 {case}（可用: {avail}）"
        except Exception as exc:
            return None, None, None, f"无法读取目标库: {exc}"
        return site_id, site_name, crows[0][0], None
    try:
        rows = _rows(db, "SELECT c.Id, c.Parent_Id, s.Name FROM dbo.Cases c "
                         f"JOIN dbo.Sites s ON c.Parent_Id=s.Id WHERE c.Name={_sql_text(case)};",
                     query_rows)
    except Exception as exc:
        return None, None, None, f"无法读取目标库: {exc}"
    if not rows:
        return None, None, None, f"计算案例不存在: {case}"
    if len(rows) > 1:
        sites = "、".join(str(r[2]) for r in rows)
        return None, None, None, f"案例名 {case} 在多个站点下存在（{sites}）；请加 --site 指定站点"
    return rows[0][1], rows[0][2], rows[0][0], None


def _config_ids_by_name(db: str, case_id: str, config_name: str,
                        query_rows: Optional[Callable] = None) -> list[str]:
    """该案例下名为 config_name 的配置 Id 清单（schema 无唯一约束 ⇒ 可能 >1 行）。

    配置名是用户可输中文的文本列，比较字面量走 _sql_text；case_id 是 GUID 维持 lit。
    """
    lit = mw._sql_literal
    rows = _rows(db, f"SELECT Id FROM dbo.Configurations WHERE Case_Id={lit(case_id)} "
                     f"AND Name={_sql_text(config_name)};", query_rows)
    return [str(r[0]) for r in rows]


def _available_config_names(db: str, case_id: str,
                            query_rows: Optional[Callable] = None) -> str:
    """该案例现有配置名（报错用，口径同 _resolve_config 的「可用: …」）。"""
    lit = mw._sql_literal
    rows = _rows(db, f"SELECT Name FROM dbo.Configurations WHERE Case_Id={lit(case_id)};",
                 query_rows)
    return "、".join(str(r[0]) for r in rows) or "(无)"


def _resolve_config(db: str, case_id: str, config_name: str
                    ) -> tuple[Optional[str], Optional[str]]:
    try:
        ids = _config_ids_by_name(db, case_id, config_name)
        if not ids:
            return None, "配置不存在: %s（该案例可用: %s）" % (
                config_name, _available_config_names(db, case_id))
    except Exception as exc:
        return None, f"无法读取目标库: {exc}"
    return ids[0], None


def _require_config(db: str, case_id: str, config_name: str
                    ) -> tuple[Optional[str], Optional[mw.ImportResult]]:
    """fail-closed 版解析：配置不存在 ⇒ PRECONDITION（要先去建配置），读库异常 ⇒ DB_GUARD。

    与 _resolve_config 共用同一份查法与措辞；差别只在错误代数——写元素时挂不到的配置
    是「缺前置」，静默降级成「只写元素行」会让库里留下没人挂得上的元素
    （mup_mapping_import 2026-11-16 起同口径）。
    """
    try:
        ids = _config_ids_by_name(db, case_id, config_name)
        if not ids:
            return None, mw.ImportResult(
                False, mw.ImportCode.PRECONDITION,
                "配置不存在: %s（该案例可用: %s）" % (
                    config_name, _available_config_names(db, case_id)))
    except Exception as exc:
        return None, mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取目标库: {exc}")
    return ids[0], None


def _check_wtg(db: str, wtg: str) -> tuple[Optional[dict], Optional[str]]:
    """元素不携带机型引用；此处仅校验目标库存在该机型。"""
    try:
        # R2：机型名（TurbineModel / WTTypeVersion.Name）同为用户可输文本，走 _sql_text。
        rows = mw._query_rows(db, f"SELECT Id FROM dbo.WTType WHERE TurbineModel={_sql_text(wtg)};")
        if rows:
            return {"matched_table": "WTType", "matched_id": rows[0][0], "query": wtg}, None
        rows = mw._query_rows(db, f"SELECT Id FROM dbo.WTTypeVersion WHERE Name={_sql_text(wtg)};")
        if rows:
            return {"matched_table": "WTTypeVersion", "matched_id": rows[0][0], "query": wtg}, None
    except Exception as exc:
        return None, f"无法读取目标库: {exc}"
    return None, (f"目标库不存在风机机型 {wtg}（元素本身不携带机型引用，"
                  f"机型如需入请先运行 mup_turbine_import.py）")


# --- 计划 -------------------------------------------------------------------
@dataclass
class ElementPlan:
    site_id: str
    site_name: str
    case_id: str
    config_id: str
    config_name: str
    elements: list[dict] = field(default_factory=list)
    sql: str = ""
    rollback_sql: str = ""

    def to_dict(self) -> dict:
        return {
            "site_id": self.site_id, "site_name": self.site_name,
            "case_id": self.case_id, "config_id": self.config_id,
            "config_name": self.config_name,
            "elements": [{k: v for k, v in e.items()
                          if k not in ("spec", "pcm_insert_hex")}
                         for e in self.elements],
        }


def _insert_element(elem: dict, site_id: str, referential: Optional[str]) -> str:
    kind = elem["kind"]
    # 三型金样/惯例：点型元素（mast/turbine/result）坐标齐全且 Point_HZCoordType=1；
    # Quad_* 只属于 MTDElementMapping（绘图，mup_mapping_import.py），此处恒 NULL。
    hzct = "1"
    quadct = "NULL"
    if kind == "turbine":
        diam, posres = "0.0", "0"   # 生产全库 147 行皆 0/0
    else:
        diam, posres = "NULL", "NULL"
    pcm_hex = elem.get("pcm_insert_hex") or "NULL"
    return (
        "INSERT INTO dbo.Elements (Id,Label,ReferentialFileName,IsFromPostCFD,State,"
        "Point_X,Point_Y,Point_HZ,Point_HZCoordType,Quad_HZCoordType,WT_Diameter,WT_PosRes,"
        "Discriminator,Parent_Id,PersistentComputationModel) VALUES ("
        f"{mw._sql_literal(elem['id'])},{_sql_text(elem['label'])},"
        f"{_sql_text(referential)},0,0,"
        f"{_coord_or_null(elem['x'])},{_coord_or_null(elem['y'])},{_coord_or_null(elem['z'])},"
        f"{hzct},{quadct},{diam},{posres},"
        f"{mw._sql_literal(DISC_BY_KIND[kind])},{mw._sql_literal(site_id)},{pcm_hex});"
    )


def build_plan(specs: list[ElementSpec], db: str, site: Optional[str] = None,
               case: str = DEFAULT_CASE_NAME, config_name: str = DEFAULT_CONFIG_NAME,
               referential: Optional[str] = None,
               vp_hmin: float = 20.0, vp_hmax: float = 200.0, vp_step: float = 20.0,
               allow_unverified_result: bool = False, pcm: bool = False,
               ground_elevations: Optional[dict[str, float]] = None,
               pcm_id_start: Optional[int] = None,
               on_existing: str = "fail") -> mw.ImportResult:
    if on_existing not in ("fail", "skip"):
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               "--on-existing 只能是 fail/skip（收到 {!r}）".format(on_existing))
    issues: list[mw.ImportIssue] = []
    for spec in specs:
        issues.extend(spec.validate())
    # 批内同型重名拒绝（GUI 计数器按类型编号，如 Mapping(1)）。
    seen: set[tuple[str, str]] = set()
    for spec in specs:
        key = (spec.kind, str(spec.label or "").strip())
        if key in seen:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"批内重名: {key[1]}（{key[0]}）"))
        seen.add(key)
    if not specs:
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "至少提供一个 --mast/--turbine/--result"))
    grounds = dict(ground_elevations or {})
    labels = [str(s.label) for s in specs]
    label_counts = {label: labels.count(label) for label in set(labels)}
    ambiguous_grounds = sorted(k for k in grounds if label_counts.get(k, 0) > 1)
    unknown_grounds = sorted(set(grounds) - set(labels))
    if unknown_grounds:
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                     "--ground-elevation 含本次元素外的 Label: "
                                     + "、".join(unknown_grounds)))
    if ambiguous_grounds:
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                     "--ground-elevation 的 Label 在本次元素里不唯一: "
                                     + "、".join(ambiguous_grounds)))
    if pcm:
        if (vp_hmin == 0 and vp_hmax == 0 and vp_step == 0
                and any(s.kind == "turbine" for s in specs)):
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "--pcm 不接受风机 VertProfiles 占位 0/0/0：PCM 必须有 Step>0 的虚拟风廓线；"
                "请用生产主导金样 20/200/20 或其他有效参数"))
        unsupported = [s for s in specs if s.kind not in ("mast", "turbine")]
        if unsupported:
            issues.append(mw.ImportIssue(
                mw.ImportCode.PRECONDITION,
                "--pcm 不支持结果点（MTDElementPoint 无计算点模型），拒绝: "
                + "、".join(s.label for s in unsupported)))
        missing = [str(s.label) for s in specs
                   if s.kind in ("mast", "turbine") and str(s.label) not in grounds]
        if missing:
            issues.append(mw.ImportIssue(
                mw.ImportCode.PRECONDITION,
                "--pcm 必须由 --ground-elevation 显式提供每个 mast/turbine 的地面高程；"
                "离线不猜 DEM/0；缺失: " + "、".join(missing)))
        if pcm_id_start is not None and int(pcm_id_start) < 1:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                         "--pcm-id-start 必须 >= 1"))
    # E-P1-1：结果点判别值（MTDElementPoint）属 inference、未经 MUP GUI 验收，
    # 必须显式确认才放行（风格同 mup_cfd_import 的 --allow-unverified-atlas）。
    if any(s.kind == "result" for s in specs) and not allow_unverified_result:
        issues.append(mw.ImportIssue(
            mw.ImportCode.INPUT,
            "--result 的判别值 MTDElementPoint 属 inference（EF6 判别值=类名惯例 + "
            "MTDSiteModel 类型层次观测），尚未经 MUP 打开站点渲染验收；确认接受这份"
            "未验证写入才加 --allow-unverified-result-point"))
    # E-P1-2：风机风廓线占位默认对齐主导金样（144/147 行 = 20/200/20）。
    # 全 0 三元组是 test 站观测到的少数态（3/147），显式给定三 0 时放行。
    degenerate = vp_hmin == 0 and vp_hmax == 0 and vp_step == 0
    if not degenerate and (vp_step <= 0 or vp_hmax < vp_hmin or vp_hmin < 0):
        issues.append(mw.ImportIssue(
            mw.ImportCode.INPUT,
            f"风廓线占位参数不合法: HMin={vp_hmin} HMax={vp_hmax} Step={vp_step}"
            "（需 Step>0 且 HMax>=HMin>=0；主导金样 20/200/20；test 站少数态为三 0）"))
    if issues:
        codes = {i.code for i in issues}
        code = (mw.ImportCode.PRECONDITION if mw.ImportCode.PRECONDITION in codes
                else mw.ImportCode.INPUT)
        messages = [i.message for i in issues if i.code == code] or [i.message for i in issues]
        return mw.ImportResult(False, code, "；".join(messages), issues=issues)

    site_id, site_name, case_id, err = _resolve_site_and_case(db, site, case)
    if err:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, err)
    config_id, err = _resolve_config(db, case_id, config_name)
    if err:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, err)

    # 同站点同型重名拒绝（对照生产现有元素）。
    try:
        existing = mw._query_rows(db, f"SELECT Discriminator, Label FROM dbo.Elements "
                                      f"WHERE Parent_Id={mw._sql_literal(site_id)};")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取目标库: {exc}")
    existing_keys = {(str(r[0]), str(r[1])) for r in existing}
    skipped_labels: list[str] = []
    if on_existing == "skip":
        # 重跑容错：已存在的元素按「沿用」处理，不重复插入、不改旧点位；只补缺的。
        kept = [s for s in specs
                if (DISC_BY_KIND[s.kind], str(s.label)) not in existing_keys]
        skipped_labels = [str(s.label) for s in specs if s not in kept]
        specs = kept
        if not specs:
            return mw.ImportResult(
                True, mw.ImportCode.SKIPPED,
                "全部元素已存在，按 --on-existing skip 沿用既有数据: "
                + "、".join(skipped_labels),
                data={"skipped": True, "skipped_labels": skipped_labels,
                      "existing_keys": sorted(existing_keys)})
    conflicts = [f"{s.label}（{s.kind}）" for s in specs
                 if (DISC_BY_KIND[s.kind], str(s.label)) in existing_keys]
    if conflicts:
        return mw.ImportResult(False, mw.ImportCode.CONFLICT,
                               "站点内同型同名元素已存在: " + "、".join(conflicts))

    # wtg 仅校验存在性（元素不携带机型引用）。
    wtg_checks: dict[str, dict] = {}
    for spec in specs:
        if spec.kind == "turbine" and spec.wtg:
            matched, err = _check_wtg(db, spec.wtg)
            if err:
                return mw.ImportResult(False, mw.ImportCode.INPUT, err)
            wtg_checks[spec.label] = matched

    stmts: list[str] = []
    elements: list[dict] = []
    pcm_elements: list[mup_pcm.ElementPcm] = []
    id_start: Optional[int] = None
    if pcm:
        try:
            # ComputationId 是元素内编号（见 mup_pcm.next_ids_per_element 的取证），
            # 这里不再求全库最大：分配推迟到下面生成元素 GUID 之后，按元素查它自己
            # 现有编号再 +1。--pcm-id-start 只作复现用的「每个元素的起点」覆盖。
            id_start = int(pcm_id_start) if pcm_id_start is not None else None
            for spec in specs:
                # Element GUIDs are not allocated yet; blank IDs are replaced below.
                pcm_elements.append(mup_pcm.ElementPcm(
                    element_id="", label=str(spec.label), kind=str(spec.kind),
                    points=mup_pcm.build_element_points(
                        "", str(spec.label), str(spec.kind), float(spec.x), float(spec.y),
                        float(spec.z), float(grounds[str(spec.label)]),
                        vp_hmin=vp_hmin, vp_hmax=vp_hmax, vp_step=vp_step,
                        hz_coord_type=1)))
        except mup_pcm.PcmError as exc:
            return mup_pcm.import_result_from_error(exc)
    for spec in specs:
        elem = {
            "id": str(uuid.uuid4()), "kind": spec.kind, "label": spec.label,
            "x": spec.x, "y": spec.y, "z": spec.z,
            "discriminator": DISC_BY_KIND[spec.kind],
            "vp_id": str(uuid.uuid4()) if spec.kind == "turbine" else None,
            "vp": (float(vp_hmin), float(vp_hmax), float(vp_step))
                  if spec.kind == "turbine" else None,
            "spec": spec,
        }
        if pcm:
            elem["ground_z"] = float(grounds[str(spec.label)])
            elem["ground_z_source"] = "--ground-elevation"
            pcm_elem = pcm_elements[len(elements)]
            pcm_elem.element_id = elem["id"]
            pcm_elem.points = [mup_pcm.replace(p, element_id=elem["id"])
                               for p in pcm_elem.points]
        elements.append(elem)
    if pcm:
        # 元素 GUID 已定：按每个元素自己的现有编号（新元素没有 ⇒ 从 1 起）分配。
        pcm_by_id = {p.element_id: p for p in pcm_elements}
        try:
            # 显式给 --pcm-id-start 时不查库（复现用，起点由调用方负责）。
            bases = ({} if id_start is not None
                     else mup_pcm.next_ids_per_element(db, list(pcm_by_id)))
            assigned: list[mup_pcm.ElementPcm] = []
            for elem in elements:
                base = id_start if id_start is not None else bases.get(elem["id"], 1)
                pcm_elem = mup_pcm.assign_ids([pcm_by_id[elem["id"]]], base)[0]
                assigned.append(pcm_elem)
                elem["pcm_points"] = len(pcm_elem.points)
                elem["pcm_id_range"] = [pcm_elem.points[0].id_point,
                                        pcm_elem.points[-1].id_point]
                elem["pcm_id_start"] = base
        except mup_pcm.PcmError as exc:
            return mup_pcm.import_result_from_error(exc)
        pcm_elements = assigned
    pcm_hex_by_id: dict[str, str] = {}
    if pcm:
        try:
            blobs = mup_pcm.serialize(pcm_elements)
        except mup_pcm.PcmError as exc:
            return mup_pcm.import_result_from_error(exc)
        for elem in elements:
            blob = blobs.get(elem["id"])
            if not blob:
                return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                       f"元素 {elem['label']} 缺少 PCM 字节")
            pcm_hex_by_id[elem["id"]] = mw._sql_hex(blob)
            elem["pcm_bytes"] = len(blob)
            # plan.json / dry-run must show metadata only, never the full blob.
            elem["pcm_insert_hex"] = pcm_hex_by_id[elem["id"]]
    for elem in elements:
        stmts.append(_insert_element(elem, site_id, referential))
        if elem["kind"] == "turbine":
            # 主导金样（生产 144/147 行）：HMin=20/HMax=200/Step=20（轮毂+10 档，
            # 综合侧计算点同口径）；test 站 JWD 3 行 0/0/0 是少数态，需复现时用
            # --vp-hmin 0 --vp-hmax 0 --vp-step 0 显式选择（侧审 E-P1-2）。
            hmin, hmax, step = elem["vp"]
            stmts.append(
                "INSERT INTO dbo.VertProfiles (Id,Label,CoordX,CoordY,HMin,HMax,Step,WTElement_Id) "
                f"VALUES ({mw._sql_literal(elem['vp_id'])},N'',0.0,0.0,"
                f"{_num(hmin)},{_num(hmax)},{_num(step)},{mw._sql_literal(elem['id'])});"
            )
    for elem in elements:
        stmts.append(
            "INSERT INTO dbo.Configuration_Element (ConfigurationId, ElementId) VALUES ("
            f"{mw._sql_literal(config_id)},{mw._sql_literal(elem['id'])});"
        )

    sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
           + chr(10).join(stmts) + chr(10) + "COMMIT;" + chr(10))
    ids = ",".join(mw._sql_literal(e["id"]) for e in elements)
    rollback = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
                + f"DELETE FROM dbo.Configuration_Element WHERE ElementId IN ({ids});" + chr(10)
                + f"DELETE FROM dbo.VertProfiles WHERE WTElement_Id IN ({ids});" + chr(10)
                + f"DELETE FROM dbo.Elements WHERE Id IN ({ids});" + chr(10) + "COMMIT;" + chr(10))

    plan = ElementPlan(site_id, site_name, case_id, config_id, config_name, elements, sql, rollback)
    message = "元素写入计划已生成"
    if skipped_labels:
        message += "（--on-existing skip 沿用已存在: {}）".format("、".join(skipped_labels))
    return mw.ImportResult(True, mw.ImportCode.OK, message,
                           data={"plan": plan.to_dict(), "plan_obj": plan,
                                 "wtg_checks": wtg_checks,
                                 "skipped_labels": skipped_labels})


# --- 写后校验 ----------------------------------------------------------------
_NULL_SENTINEL = "-1e+18"


def _verify(db: str, plan: ElementPlan) -> mw.ImportResult:
    ids = ",".join(mw._sql_literal(e["id"]) for e in plan.elements)
    # P0-5 同族收口：用户可输文本不得以裸列形式进 `|` 分列输出通道——Label 含 `|`
    # 会把读回行拆错位（后续列全体偏移 → 假校验/误回滚），非 ASCII 还受控制台编码
    # 影响。多行回读时每行期望 Label 不同，把计划期望值做成 VALUES 派生表 join 进来，
    # 逐行库内判等回 0/1（字面量走 mw._sql_text：非 ASCII 是纯 ASCII hex，与代码页无关）。
    label_rows = ",".join(
        "(%s,%s)" % (mw._sql_literal(e["id"]), mw._sql_text(e["label"]))
        for e in plan.elements)
    sql = (
        "SELECT e.Id, "
        "CASE WHEN e.Label=v.Label OR (e.Label IS NULL AND v.Label IS NULL) "
        "THEN 1 ELSE 0 END, "
        "e.Discriminator, e.State, e.Parent_Id, "
        "ISNULL(e.Point_X,-1e18), ISNULL(e.Point_Y,-1e18), ISNULL(e.Point_HZ,-1e18), "
        "ISNULL(e.Point_HZCoordType,-1), ISNULL(e.Quad_HZCoordType,-1), "
        "(SELECT COUNT(*) FROM dbo.Configuration_Element ce WHERE ce.ElementId=e.Id "
        f"AND ce.ConfigurationId={mw._sql_literal(plan.config_id)}), "
        "(SELECT COUNT(*) FROM dbo.VertProfiles vp WHERE vp.WTElement_Id=e.Id), "
        "(SELECT ISNULL(vp.HMin,-1e18) FROM dbo.VertProfiles vp WHERE vp.WTElement_Id=e.Id), "
        "(SELECT ISNULL(vp.HMax,-1e18) FROM dbo.VertProfiles vp WHERE vp.WTElement_Id=e.Id), "
        "(SELECT ISNULL(vp.Step,-1e18) FROM dbo.VertProfiles vp WHERE vp.WTElement_Id=e.Id) "
        f"FROM dbo.Elements e LEFT JOIN (VALUES {label_rows}) v(Id,Label) ON v.Id=e.Id "
        f"WHERE e.Id IN ({ids});"
    )
    try:
        rows = mw._query_rows(db, sql)
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"写后校验失败: {exc}")
    if len(rows) != len(plan.elements):
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               f"写后校验行数不一致: 期望 {len(plan.elements)} 实得 {len(rows)}")
    by_id = {str(r[0]): r for r in rows}
    checks: dict[str, bool] = {}
    for elem in plan.elements:
        r = by_id.get(elem["id"])
        if r is None:
            checks[elem["label"]] = False
            continue
        try:
            # E-P2-1：Label 库内判等（列 1 的 0/1，不再读裸 Label 文本），
            # 插入端转义/编码漂移不得静默。
            ok = (int(r[1]) == 1
                  and str(r[2]) == elem["discriminator"] and int(r[3]) == 0
                  and str(r[4]) == plan.site_id and int(r[10]) == 1
                  and int(r[11]) == (1 if elem["kind"] == "turbine" else 0))
            for idx, want in ((5, elem["x"]), (6, elem["y"]), (7, elem["z"])):
                if want is None:
                    ok = ok and float(r[idx]) == -1e18
                else:
                    ok = ok and abs(float(r[idx]) - float(want)) < 1e-6
            # 金样/惯例：三型点元素 Point_HZCoordType 恒为 1；Quad_HZCoordType 只属绘图。
            want_hzct = 1
            want_quadct = -1
            ok = ok and int(r[8]) == want_hzct and int(r[9]) == want_quadct
            # E-P1-2：风机的 VP 占位值按计划值（默认 20/200/20）逐列回读比对。
            if elem["kind"] == "turbine":
                hmin, hmax, step = elem["vp"]
                for idx, want in ((12, hmin), (13, hmax), (14, step)):
                    ok = ok and abs(float(r[idx]) - float(want)) < 1e-6
        except (ValueError, TypeError, IndexError) as exc:
            # P1-A 同族：回读形状错位/不可解析必须 fail-closed 成 verify_failed
            #（进而触发 apply_plan 自动回滚），不能把解析异常冒给调用方留残留行。
            checks[elem["label"]] = False
            return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                   f"写后校验回读无法解析: {exc}（元素 {elem['label']}）",
                                   data={"checks": checks})
        checks[elem["label"]] = bool(ok)
    if not all(checks.values()):
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                               data={"checks": checks})
    pcm_elems = [e for e in plan.elements if e.get("pcm_points")]
    if pcm_elems:
        try:
            pcm_map = mup_pcm.read_key_map(db, [e["id"] for e in pcm_elems])
        except mup_pcm.PcmError as exc:
            return mup_pcm.import_result_from_error(
                mup_pcm.PcmError(f"PCM 写后读回失败: {exc}", mw.ImportCode.VERIFY))
        for elem in pcm_elems:
            low, high = elem["pcm_id_range"]
            expected = list(range(int(low), int(high) + 1))
            if pcm_map.get(elem["id"]) != expected:
                checks[elem["label"] + ":pcm"] = False
                return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                       f"PCM 写后校验不一致: {elem['label']} "
                                       f"实得 {pcm_map.get(elem['id'])} 期望 {expected}",
                                       data={"checks": checks})
            checks[elem["label"] + ":pcm"] = True
    return mw.ImportResult(True, mw.ImportCode.OK, "写后校验通过",
                           data={"checks": checks, "element_count": len(plan.elements)})


def apply_plan(db: str, plan: ElementPlan,
               allow_prod: bool = False) -> mw.ImportResult:
    if mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if not mw.is_prod_db(db) and not mw.apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    ok, out, err = mw._run_sql(db, plan.sql)
    if not ok:
        return mw.ImportResult(False, mw.ImportCode.DB_WRITE, f"写库失败: {err or out}")
    verified = _verify(db, plan)
    if not verified.ok:
        # E-P2-2：校验失败说明已提交的事务内容与计划漂移，自动回滚并把结果写进负载。
        rb_ok, rb_out, rb_err = mw._run_sql(db, plan.rollback_sql)
        data = dict(verified.data or {})
        data["rollback"] = {"executed": True, "ok": bool(rb_ok),
                            "output": (rb_out or "")[-2000:], "error": rb_err}
        # P2-C 负载形状：校验失败原因必须活着出来（与 mapping/cfd 同口径），
        # 否则负载被回滚结果顶掉后，编排侧只能看到「失败」两个字。
        data["verify_message"] = verified.message
        if rb_ok:
            return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                   "写后校验失败，已自动回滚", data=data)
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后校验失败且自动回滚失败（需人工介入）", data=data)
    return verified


# --- 配置创建（按显式清单） ---------------------------------------------------
# 2026-11-16：用户报「元素的配置项完全没有配置」，一个站点一般要两个配置：
#   NoMapping（全部风机 + 测风塔）与 Mapping（同上 + 绘图）。
# 库结构实测（生产 MUPLocalDb 与副本库一致）：
#   dbo.Configurations 只有 3 列 Id / Name / Case_Id，(Case_Id,Name) 上**没有**唯一约束
#   （同名在 schema 层面合法 ⇒ 写者必须自己拦）；
#   dbo.Configuration_Element(ConfigurationId, ElementId) 是复合主键，同一元素可挂多个配置。
# 配置组成是**逐配置任意的**，不存在推导规则：副本库 Mapping=1 绘图+2 塔+3 机、
# Nomapping=2 塔+3 机；生产 DEMO「不带绘图」=1 塔+6 机、「没绘图」=1 塔+144 机。
# 所以本接口只接受**显式元素清单**（label 优先、元素 Id 兜底），拒绝「按元素类型自动推断
# 该建哪几个配置」的想象——那种规则在真实库里立刻就会被反例打死。

_DISC_LABEL = {disc: _KIND_LABEL[kind] for kind, disc in DISC_BY_KIND.items()}

# 配置预览的显示标签：判别值 → 中文。绘图判别值的 owner 是
# mup_mapping_import.DISC_MAPPING；本模块被 mapping 模块 import，不能反向 import，
# 所以这里按同一观测值做显示映射；tests 里锁定它与 mup_mapping_import.DISC_MAPPING
# 一致，避免两处漂移。
_CONFIG_DISC_LABEL = dict(_DISC_LABEL)
_CONFIG_DISC_LABEL["MTDElementMapping"] = "绘图"


def _decode_utf16_hex(token: Optional[str]) -> str:
    """sqlcmd hex 通道回读的 nvarchar 原值（mw._sql_text 的逆操作）。

    元素 label 要参与「输入 label == 库内 label」的比较，不能读裸文本：值里的竖线
    会打断 _query_rows 的列切分（其后各列全体错位），非 ASCII 还会被 CP936 再翻一次。
    """
    text = str(token or "").strip()
    if not text:
        return ""
    return bytes.fromhex(text).decode("utf-16-le")


def _site_element_index(db: str, site_id: str,
                        query_rows: Optional[Callable] = None) -> list[dict]:
    """站点下全部元素 (Id, Label, Discriminator)；Label 走 hex 通道。"""
    lit = mw._sql_literal
    rows = _rows(
        db,
        "SELECT Id, CONVERT(varchar(max), CONVERT(varbinary(max), ISNULL(Label,N'')), 2), "
        "Discriminator FROM dbo.Elements WHERE Parent_Id=" + lit(site_id) + ";", query_rows)
    out: list[dict] = []
    for r in rows:
        out.append({
            "id": str(r[0]),
            "label": _decode_utf16_hex(r[1] if len(r) > 1 else ""),
            "discriminator": str(r[2]) if len(r) > 2 else "",
        })
    return out


def resolve_config_elements_facts(db: str, site_id: str, site_name: str,
                                  keys: list[str],
                                  query_rows: Optional[Callable] = None) -> dict:
    """元素标识清单 → **结构化解析事实**（配置写者与只读预检的唯一解析口径）。

    返回 ``{"resolved", "missing", "ambiguous", "duplicated", "available", "error",
    "issues"}``：``error`` 非空表示读库失败（DB_GUARD），调用方不得把它当成「元素都在」。
    label 优先、元素 Id 兜底；同名跨类型算 ambiguous（不猜是哪一个），清单重复算
    duplicated——两条都与 `build_config_plan` 原先的判据逐字一致，只是把「拒」与
    「事实」分开：预检需要知道「缺了哪几个」，而写者只需要一句可读的拒绝原因。
    """
    facts: dict = {"resolved": [], "missing": [], "ambiguous": [], "duplicated": [],
                   "available": "", "error": None, "issues": [], "index": []}
    try:
        index = _site_element_index(db, site_id, query_rows)
    except Exception as exc:
        facts["error"] = f"无法读取目标库: {exc}"
        return facts
    facts["index"] = index
    facts["available"] = "、".join(
        "%s(%s)" % (e["label"], _DISC_LABEL.get(e["discriminator"], e["discriminator"]))
        for e in index) or "(无)"
    by_label: dict[str, list[dict]] = {}
    by_id: dict[str, dict] = {}
    for elem in index:
        by_label.setdefault(elem["label"], []).append(elem)
        by_id[elem["id"].strip().lower()] = elem

    seen: set[str] = set()
    for key in keys:
        if key in seen:
            facts["duplicated"].append(key)
            continue
        seen.add(key)
        hits = by_label.get(key) or []
        if len(hits) == 1:
            facts["resolved"].append(hits[0])
            continue
        if len(hits) > 1:
            facts["ambiguous"].append("%s（同名 %d 行，Id: %s）" % (
                key, len(hits), "、".join(str(e["id"]) for e in hits)))
            continue
        hit = by_id.get(key.lower())
        if hit:
            facts["resolved"].append(hit)
        else:
            facts["missing"].append(key)
    problems: list[mw.ImportIssue] = []
    if facts["missing"]:
        problems.append(mw.ImportIssue(
            mw.ImportCode.PRECONDITION,
            "站点 %s 下找不到元素: %s（该站点现有元素: %s）"
            % (site_name, "、".join(facts["missing"]), facts["available"])))
    if facts["ambiguous"]:
        problems.append(mw.ImportIssue(
            mw.ImportCode.PRECONDITION,
            "元素在站点下不唯一（同名跨类型），请改用元素 Id: "
            + "；".join(facts["ambiguous"])))
    if facts["duplicated"]:
        problems.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                       "元素清单重复: " + "、".join(facts["duplicated"])))
    facts["issues"] = problems
    return facts


def _resolve_config_elements(db: str, site_id: str, site_name: str, keys: list[str],
                             query_rows: Optional[Callable] = None
                             ) -> tuple[Optional[list[dict]], Optional[mw.ImportResult]]:
    """元素标识清单 → 元素行。label 优先、元素 Id 兜底；**任何一个解析不到即拒**（不静默跳过）。

    薄封装：解析事实归 `resolve_config_elements_facts`（配置写者与只读预检共用），
    这里只把事实折成写者要的 (resolved, ImportResult|None)。
    """
    facts = resolve_config_elements_facts(db, site_id, site_name, keys, query_rows)
    if facts["error"]:
        return None, mw.ImportResult(False, mw.ImportCode.DB_GUARD, facts["error"])
    problems: list[mw.ImportIssue] = facts["issues"]
    if problems:
        code = (mw.ImportCode.PRECONDITION
                if any(p.code == mw.ImportCode.PRECONDITION for p in problems)
                else mw.ImportCode.INPUT)
        return None, mw.ImportResult(False, code, "；".join(p.message for p in problems),
                                     issues=problems)
    return facts["resolved"], None


@dataclass
class ConfigPlan:
    site_id: str
    site_name: str
    case_id: str
    config_id: str
    config_name: str
    elements: list[dict] = field(default_factory=list)   # [{id,label,discriminator}]
    replace: bool = False
    old_config_id: str = ""
    old_config_name: Optional[str] = None
    old_element_ids: list[str] = field(default_factory=list)
    sql: str = ""
    rollback_sql: str = ""

    def to_dict(self) -> dict:
        return {
            "site_id": self.site_id, "site_name": self.site_name,
            "case_id": self.case_id, "config_id": self.config_id,
            "config_name": self.config_name, "replace": self.replace,
            "element_count": len(self.elements),
            "elements": [dict(e) for e in self.elements],
            # replace 的快照写进计划：回滚脚本据此还原旧行，人工核查也看得到被让位的行。
            "replaced_config": ({"id": self.old_config_id, "name": self.old_config_name,
                                 "element_ids": list(self.old_element_ids)}
                                if self.old_config_id else None),
        }


def _snapshot_config(db: str, config_id: str,
                     query_rows: Optional[Callable] = None
                     ) -> tuple[Optional[dict], Optional[str]]:
    """旧配置行快照（Id + Name 原值 + 旧连接行）。

    Name 原值走 hex 回读（DATALENGTH 判 NULL）：还原时必须写回**库内原值**，而不是
    用户这次输入的名字——(Case_Id,Name) 无唯一约束、列排序规则还可能大小写/尾空格不敏感，
    用输入值还原会把让位前的行悄悄改名。
    """
    lit = mw._sql_literal
    query = query_rows or mw._query_rows
    try:
        rows = query(
            db,
            "SELECT CASE WHEN Name IS NULL THEN -1 ELSE DATALENGTH(Name) END, "
            "ISNULL(CONVERT(varchar(max), CONVERT(varbinary(max), Name), 2), '') "
            "FROM dbo.Configurations WHERE Id=" + lit(config_id) + ";")
    except Exception as exc:
        return None, "快照旧配置失败（%s）" % exc
    if not rows:
        return None, "快照旧配置失败（查无此行）: " + config_id
    r = rows[0]
    try:
        name = None if int(r[0]) < 0 else _decode_utf16_hex(r[1] if len(r) > 1 else "")
    except (ValueError, TypeError, IndexError) as exc:
        return None, "快照旧配置失败（回读无法解析: %s）" % exc
    try:
        links = [str(x[0]) for x in query(
            db, "SELECT ElementId FROM dbo.Configuration_Element WHERE ConfigurationId="
            + lit(config_id) + ";")]
    except Exception as exc:
        return None, "快照旧配置失败（%s）" % exc
    return {"id": config_id, "name": name, "links": links}, None


def build_config_plan(db: str, config_name: str, element_keys: Optional[list[str]] = None,
                      site: Optional[str] = None, case: str = DEFAULT_CASE_NAME,
                      replace: bool = False, allow_empty: bool = False,
                      query_rows: Optional[Callable] = None,
                      on_existing: str = "fail") -> mw.ImportResult:
    """按**显式元素清单**建一个配置（写 Configurations + Configuration_Element）。

    element_keys：元素 label（站点内唯一时）或元素 Id；顺序即连接行写入顺序。
    replace：同名配置先删（旧连接行 + 旧配置行）再建，回滚脚本按快照还原旧行。
    query_rows：只读通道（测试/预检可注入；缺省走生产 sqlcmd）。判据不随通道变。
    """
    issues: list[mw.ImportIssue] = []
    name = str(config_name or "").strip()
    if not name:
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "配置名不能为空"))
    keys = [str(k).strip() for k in (element_keys or []) if str(k or "").strip()]
    if not keys and not allow_empty:
        issues.append(mw.ImportIssue(
            mw.ImportCode.INPUT,
            "配置不含任何元素（确认要建空配置请显式 --allow-empty）；"
            "配置组成必须逐配置显式给出，本接口不按元素类型推断"))
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)

    site_id, site_name, case_id, err = _resolve_site_and_case(
        db, site, case, query_rows)
    if err:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, err)
    elements, bad = _resolve_config_elements(db, site_id, site_name, keys, query_rows)
    if bad:
        return bad

    try:
        existing = _config_ids_by_name(db, case_id, name, query_rows)
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取目标库: {exc}")
    if len(existing) > 1:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            "该案例已有 %d 个同名配置「%s」((Case_Id,Name) 无唯一约束，schema 允许同名)；"
            "无法安全 --replace，请先人工清理" % (len(existing), name))
    if existing and not replace:
        if on_existing == "skip":
            old, serr = _snapshot_config(db, existing[0])
            if serr:
                return mw.ImportResult(False, mw.ImportCode.DB_GUARD, serr)
            want = [str(e["id"]) for e in elements]
            if set(old["links"]) == set(want):
                return mw.ImportResult(
                    True, mw.ImportCode.SKIPPED,
                    "配置「%s」已存在且组成一致，按 --on-existing skip 沿用（不重建）" % name,
                    data={"skipped": True, "config_id": old["id"],
                          "element_count": len(want)})
            return mw.ImportResult(
                False, mw.ImportCode.CONFLICT,
                "配置「%s」已存在但元素组成与本次不同（库内 %d 个 / 本次 %d 个；"
                "相同 %d 个）——skip 不能篡改旧布局；要按本次清单重建请选「覆盖」"
                % (name, len(old["links"]), len(want),
                   len(set(old["links"]) & set(want))))
        try:
            avail = _available_config_names(db, case_id, query_rows)
        except Exception as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取目标库: {exc}")
        return mw.ImportResult(
            False, mw.ImportCode.CONFLICT,
            "配置已存在: %s（该案例现有: %s）；重建（先删后建）请加 --replace" % (name, avail))

    old: Optional[dict] = None
    if existing:
        old, serr = _snapshot_config(db, existing[0])
        if serr:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD, serr)

    lit = mw._sql_literal
    config_id = str(uuid.uuid4())
    stmts: list[str] = []
    if old:
        # replace：先删旧连接行再删旧配置行（Configuration_Element 引用 Configurations）
        stmts.append("DELETE FROM dbo.Configuration_Element WHERE ConfigurationId="
                     + lit(old["id"]) + ";")
        stmts.append("DELETE FROM dbo.Configurations WHERE Id=" + lit(old["id"]) + ";")
    stmts.append("INSERT INTO dbo.Configurations (Id,Name,Case_Id) VALUES ("
                 + lit(config_id) + "," + _sql_text(name) + "," + lit(case_id) + ");")
    for elem in elements:
        stmts.append(
            "INSERT INTO dbo.Configuration_Element (ConfigurationId,ElementId) VALUES ("
            + lit(config_id) + "," + lit(elem["id"]) + ");")
    sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
           + chr(10).join(stmts) + chr(10) + "COMMIT;" + chr(10))

    # 回滚逆序：新连接行 → 新配置行 → 还原旧配置行 → 还原旧连接行
    roll: list[str] = [
        "DELETE FROM dbo.Configuration_Element WHERE ConfigurationId=" + lit(config_id) + ";",
        "DELETE FROM dbo.Configurations WHERE Id=" + lit(config_id) + ";",
    ]
    if old:
        roll.append("INSERT INTO dbo.Configurations (Id,Name,Case_Id) VALUES ("
                    + lit(old["id"]) + "," + _sql_text(old["name"]) + "," + lit(case_id) + ");")
        for element_id in old["links"]:
            roll.append(
                "INSERT INTO dbo.Configuration_Element (ConfigurationId,ElementId) VALUES ("
                + lit(old["id"]) + "," + lit(element_id) + ");")
    rollback = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
                + chr(10).join(roll) + chr(10) + "COMMIT;" + chr(10))

    plan = ConfigPlan(site_id=site_id, site_name=site_name, case_id=case_id,
                      config_id=config_id, config_name=name, elements=elements,
                      replace=bool(old is not None),
                      old_config_id=(old["id"] if old else ""),
                      old_config_name=(old["name"] if old else None),
                      old_element_ids=(list(old["links"]) if old else []),
                      sql=sql, rollback_sql=rollback)
    return mw.ImportResult(True, mw.ImportCode.OK, "配置写入计划已生成",
                           data={"plan": plan.to_dict(), "plan_obj": plan})


def precheck_config(db: str, config_name: str, element_keys: Optional[list[str]] = None,
                    site: Optional[str] = None, case: str = DEFAULT_CASE_NAME,
                    replace: bool = False,
                    declared_element_keys: Optional[list[str]] = None,
                    site_will_be_created: bool = False,
                    allow_empty: bool = False,
                    query_rows: Optional[Callable] = None,
                    on_existing: str = "fail") -> dict:
    """只读预检：一个 config 行能不能在本链里建成（不写库、不落盘）。

    为什么放在本模块：配置写入的唯一 owner 是 `build_config_plan`，它的判据（元素
    解析 label→Id、同名跨类型歧义、清单重复、同名配置冲突、replace 语义）全部在这里。
    编排器如果另写一套「检查」，两套口径迟早分叉——所以预检**复用**同一批解析器
    （`_resolve_site_and_case` / `resolve_config_elements_facts` / `_config_ids_by_name`），
    只把「拒绝」换成「结构化事实 + 逐条原因」，不新增 SQL、不复制字符串判据。

    `declared_element_keys`：本工作簿 element/mapping 页声明的元素 label（2026-11-26
    起 mapping 排在 config 之前，绘图 label 可以直接写进元素清单）。dry-run 不写库，
    更早步骤的产物当刻不在库里——被它声明过的缺元素不是缺口（apply 时 element 步与
    mapping 步都在本步之前建好），归入 `pending_elements`；既没声明也查不到的才是真缺口。
    `site_will_be_created`：本工作簿 site 页声明了该站点（apply 时 site 步先建）。
    dry-run 里站点/案例还不在库属正常，预检记 `pending` 而不是 `blocked`。
    `on_existing`：链级沿用策略。skip 时同名配置只在元素组成与本次一致时判可沿用
    （existing_behavior=skip，写者同样 SKIPPED）；组成不同仍阻塞——写者
    `--on-existing skip` 本来就拒绝篡改旧布局，提前把处置写法讲清楚。

    返回 dict（JSON 可序列化），`blocking` 非空即「apply 会在本步失败」：
      status = blocked / pending（等本链更早步骤建对象）/ ready / unknown（读库失败）
    """
    keys = [str(k).strip() for k in (element_keys or []) if str(k or "").strip()]
    declared = {str(k).strip() for k in (declared_element_keys or []) if str(k or "").strip()}
    name = str(config_name or "").strip()
    report: dict = {
        "step": "config", "config_name": name,
        "site": site or "", "case": str(case or DEFAULT_CASE_NAME),
        "replace": bool(replace),
        "ok": False, "blocking": [], "notes": [], "status": "unknown",
        "resolved_elements": [], "pending_elements": [], "missing_elements": [],
        "ambiguous_elements": [], "duplicated_elements": [],
        "existing_config_ids": [], "existing_behavior": "unknown",
        "existing_diff": None, "skip_ok": False, "replace_ok": False,
        "site_checked": False, "message": "",
    }
    if not name:
        report["blocking"].append("配置名不能为空")
    if not keys and not allow_empty:
        report["blocking"].append(
            "配置不含任何元素（确认要建空配置请显式 allow-empty）")
    if report["blocking"]:
        report["status"] = "blocked"
        report["message"] = "；".join(report["blocking"])
        return report

    site_id, site_name, case_id, err = _resolve_site_and_case(
        db, site, case, query_rows)
    if err:
        if str(err).startswith("无法读取目标库"):
            # 读通道故障 = 判不了（不是可断言的缺站点）：与全链预检同口径，
            # unknown 不硬拦，写者执行到本步时仍会按自己的 DB_GUARD 判。
            report["status"] = "unknown"
            report["ok"] = True
            report["notes"].append(err)
            report["notes"].append("站点/案例检查未完成，本预检不阻断；写者会在本步再判")
            report["message"] = err
            return report
        if site_will_be_created:
            report["status"] = "pending"
            report["ok"] = True
            report["notes"].append(
                "站点/案例尚不在目标库（{}）：本工作簿 site 页声明了该站点，apply 时 "
                "site 步会在本步之前创建".format(err))
            report["notes"].append(
                "元素存在性留到 apply：本工作簿 element 页声明的元素同样由更早的 "
                "element 步创建")
            report["message"] = "待本链更早步骤创建站点/案例（dry-run 不写库）"
            return report
        report["blocking"].append(err)
        report["status"] = "blocked"
        report["message"] = err
        return report

    report["site_checked"] = True
    report["site_name_resolved"] = site_name
    facts = resolve_config_elements_facts(db, site_id, site_name, keys, query_rows)
    if facts["error"]:
        # 读库失败 = 判不了：不伪装成「元素缺失」（预检 unknown 不硬拦，写者会再判）。
        report["status"] = "unknown"
        report["message"] = facts["error"]
        report["notes"].append("元素/同名配置检查未完成，本预检不阻断；写者会在本步再判")
        return report
    report["resolved_elements"] = [
        {"id": str(e["id"]), "label": e["label"], "discriminator": e["discriminator"]}
        for e in facts["resolved"]]
    counts: dict[str, int] = {}
    for e in facts["resolved"]:
        disc = str(e.get("discriminator") or "")
        counts[disc] = counts.get(disc, 0) + 1
    report["element_counts"] = counts
    report["contains_mapping"] = counts.get("MTDElementMapping", 0) > 0
    report["contains_wind_turbine"] = counts.get(DISC_TURBINE, 0) > 0
    report["contains_mast"] = counts.get(DISC_MAST, 0) > 0
    report["element_type_summary"] = "、".join(
        "{} {}".format(_CONFIG_DISC_LABEL.get(disc, disc), n)
        for disc, n in counts.items()) or "（无元素）"
    pending = [key for key in facts["missing"] if key in declared]
    missing_nowhere = [key for key in facts["missing"] if key not in declared]
    report["pending_elements"] = pending
    report["missing_elements"] = missing_nowhere
    report["ambiguous_elements"] = list(facts["ambiguous"])
    report["duplicated_elements"] = list(facts["duplicated"])
    if pending:
        report["notes"].append(
            "元素 {} 尚未在库里，但本工作簿 element/mapping 页声明了它们：apply 时更早"
            "的元素/绘图步会在本步之前创建".format("、".join(pending)))
    if missing_nowhere:
        report["blocking"].append(
            "站点 {} 下找不到元素: {}（element 页也没有声明它们；该站点现有元素: {}）"
            .format(site_name, "、".join(missing_nowhere), facts["available"]))
    if facts["ambiguous"]:
        report["blocking"].append(
            "元素在站点下不唯一（同名跨类型），请改用元素 Id: "
            + "；".join(facts["ambiguous"]))
    if facts["duplicated"]:
        report["blocking"].append("元素清单重复: " + "、".join(facts["duplicated"]))

    try:
        existing = _config_ids_by_name(db, case_id, name, query_rows)
    except Exception as exc:
        report["existing_behavior"] = "unknown"
        report["notes"].append("同名配置检查未完成（{}）；写者会在本步再判".format(exc))
        existing = []
    else:
        report["existing_config_ids"] = [str(item) for item in existing]
        if len(existing) > 1:
            report["existing_behavior"] = "duplicate_ambiguous"
            report["blocking"].append(
                "该案例已有 {} 个同名配置「{}」((Case_Id,Name) 无唯一约束，schema 允许"
                "同名)；写者无法安全 replace，必须先人工清理"
                .format(len(existing), name))
        elif len(existing) == 1 and not replace:
            if on_existing == "skip":
                old, serr = _snapshot_config(db, existing[0], query_rows)
                if serr or old is None:
                    report["existing_behavior"] = "unknown"
                    report["blocking"].append(
                        "同名配置「{}」已存在，但既有组成读取失败（{}）：skip 无法确认"
                        "能否沿用；请改选覆盖（replace=true）或先人工检查该配置"
                        .format(name, serr or "unknown"))
                else:
                    want = [str(e["id"]) for e in facts["resolved"]]
                    old_set, new_set = set(old["links"]), set(want)
                    label_of = {str(e["id"]): e["label"] for e in facts["index"]}
                    report["existing_diff"] = {
                        "old_count": len(old_set), "new_count": len(new_set),
                        "same_count": len(old_set & new_set),
                        "added": [{"id": i, "label": label_of.get(i, "")}
                                  for i in want if i not in old_set],
                        "removed": [{"id": i, "label": label_of.get(i, "")}
                                    for i in old["links"] if i not in new_set],
                    }
                    if old_set == new_set:
                        report["existing_behavior"] = "skip"
                        report["skip_ok"] = True
                        report["replace_ok"] = True
                        report["notes"].append(
                            "同名配置「{}」已存在且组成一致（{} 个元素），apply 时按 "
                            "--on-existing skip 沿用、不重建".format(name, len(want)))
                    else:
                        diff = report["existing_diff"]
                        report["existing_behavior"] = "conflict"
                        report["blocking"].append(
                            "配置已存在但元素组成与本次不同（库内 {} 个 / 本次 {} 个；"
                            "相同 {} 个）——skip 不能篡改旧布局；要按本次清单重建请选"
                            "「覆盖（重建）」（replace=true）或修正 elements 列".format(
                                diff["old_count"], diff["new_count"],
                                diff["same_count"]))
            else:
                report["existing_behavior"] = "conflict"
                report["replace_ok"] = True
                # fail 策略下也读一次既有组成：预检报告要能回答「选跳过能不能沿用」，
                # 否则操作员只能把 config 行删掉或改 replace，重跑全链屡屡撞同一堵墙。
                old, serr = _snapshot_config(db, existing[0], query_rows)
                if not serr and old is not None:
                    want = [str(e["id"]) for e in facts["resolved"]]
                    old_set, new_set = set(old["links"]), set(want)
                    label_of = {str(e["id"]): e["label"] for e in facts["index"]}
                    report["existing_diff"] = {
                        "old_count": len(old_set), "new_count": len(new_set),
                        "same_count": len(old_set & new_set),
                        "added": [{"id": i, "label": label_of.get(i, "")}
                                  for i in want if i not in old_set],
                        "removed": [{"id": i, "label": label_of.get(i, "")}
                                    for i in old["links"] if i not in new_set],
                    }
                    report["skip_ok"] = old_set == new_set
                try:
                    avail = _available_config_names(db, case_id, query_rows)
                except Exception:  # noqa: BLE001 — 提示面失败不影响判据
                    avail = "(读取失败)"
                reuse_hint = ("库内组成与本次一致：重跑时选「跳过（沿用）」可直接复用，"
                              "不必删行" if report["skip_ok"] else
                              "库内组成与本次不同：跳过会拒绝篡改旧布局，只能覆盖重建")
                report["blocking"].append(
                    "配置已存在: {}（该案例现有: {}）；本步会失败——{}；要复用也可把本行"
                    "从 config 页删掉（或给 mapping 步 --config-name 直接复用），要重建请"
                    "选「覆盖（重建）」（replace=true）"
                    .format(name, avail, reuse_hint))
        elif len(existing) == 1:
            report["existing_behavior"] = "replace"
            report["replace_ok"] = True
            report["notes"].append(
                "同名配置已存在，replace=true：本步将先删后建（旧配置行与连接行快照进"
                "回滚脚本，失败可还原）")
            old, serr = _snapshot_config(db, existing[0], query_rows)
            if serr:
                report["notes"].append("同名配置元素差异未完成（{}）；不影响本预检判据".format(serr))
            elif old is not None:
                new_ids = [str(e["id"]) for e in facts["resolved"]]
                old_set, new_set = set(old["links"]), set(new_ids)
                label_of = {str(e["id"]): e["label"] for e in facts["index"]}
                report["existing_diff"] = {
                    "old_count": len(old_set), "new_count": len(new_set),
                    "same_count": len(old_set & new_set),
                    "added": [{"id": i, "label": label_of.get(i, "")}
                              for i in new_ids if i not in old_set],
                    "removed": [{"id": i, "label": label_of.get(i, "")}
                                for i in old["links"] if i not in new_set],
                }
        else:
            report["existing_behavior"] = "create"

    if report["blocking"]:
        report["status"] = "blocked"
    elif pending:
        report["status"] = "pending"
    else:
        report["status"] = "ready"
    report["ok"] = not report["blocking"]
    if report["ok"]:
        report["message"] = (
            "配置「{}」可建（{} 个元素已解析：{}；{}）".format(
                name, len(report["resolved_elements"]),
                report["element_type_summary"], report["existing_behavior"]))
        if report["existing_diff"]:
            diff = report["existing_diff"]
            report["message"] += "；与库内同名配置相比：新增 {}、移除 {}、保持 {}".format(
                len(diff["added"]), len(diff["removed"]), diff["same_count"])
    else:
        report["message"] = "；".join(report["blocking"])
    return report


def precheck_mapping_config(db: str, config_name: str, site: Optional[str] = None,
                            case: str = DEFAULT_CASE_NAME,
                            query_rows: Optional[Callable] = None) -> dict:
    """只读预检：mapping 行 `config-name` 指向的配置在该案例里是否存在。

    与 `_require_config`（mapping 写者用的 fail-closed 解析）共用 `_resolve_site_and_case`
    + `_config_ids_by_name`，不另写 SQL。`checked=False` 表示「判不了」（站点/案例不在库
    或读库失败），调用方不得把判不了升级成「配置不存在」。
    """
    name = str(config_name or "").strip() or DEFAULT_CONFIG_NAME
    report = {"config_name": name, "checked": False, "exists": None,
              "config_ids": [], "available": "", "error": None, "message": ""}
    site_id, _site_name, case_id, err = _resolve_site_and_case(
        db, site, case, query_rows)
    if err:
        report["error"] = err
        report["message"] = "无法定位案例：{}".format(err)
        return report
    try:
        ids = _config_ids_by_name(db, case_id, name, query_rows)
    except Exception as exc:  # noqa: BLE001 — 读库失败按「判不了」，不伪装成缺配置
        report["error"] = "无法读取目标库: {}".format(exc)
        report["message"] = report["error"]
        return report
    report["checked"] = True
    report["config_ids"] = [str(item) for item in ids]
    report["exists"] = bool(ids)
    if not ids:
        try:
            report["available"] = _available_config_names(db, case_id, query_rows)
        except Exception:  # noqa: BLE001
            report["available"] = "(读取失败)"
        report["message"] = "配置不存在: {}（该案例可用: {}）".format(
            name, report["available"])
    else:
        report["message"] = "配置在库: {}".format(name)
    return report


def _verify_config(db: str, plan: ConfigPlan) -> mw.ImportResult:
    """写后校验：配置行在（Id + Case_Id + 名称库内判等）、连接行数 == 期望、每个 ElementId 都在。

    全部只回 COUNT / 0-1：文本名判等走库内表达式（mw._sql_text_eq），不读回裸文本
    （P0-5 同族：值里的竖线会把读回行拆错位，假校验比不校验更危险）。
    """
    lit = mw._sql_literal
    ids = [str(e["id"]) for e in plan.elements]
    expected = len(ids)
    id_list = ",".join(lit(i) for i in ids) if ids else "NULL"
    linked_in_set = ("(SELECT COUNT(*) FROM dbo.Configuration_Element ce WHERE ce.ConfigurationId="
                     + lit(plan.config_id) + " AND ce.ElementId IN (" + id_list + "))")
    if ids:
        values = ",".join("(%s)" % lit(i) for i in ids)
        present = ("(SELECT COUNT(*) FROM (VALUES " + values + ") v(Id) WHERE EXISTS ("
                   "SELECT 1 FROM dbo.Configuration_Element ce WHERE ce.ConfigurationId="
                   + lit(plan.config_id) + " AND ce.ElementId=v.Id))")
    else:
        present = "0"
    old_rows = ("(SELECT COUNT(*) FROM dbo.Configurations WHERE Id=" + lit(plan.old_config_id) + ")"
                if plan.old_config_id else "0")
    sql = (
        "SELECT "
        "(SELECT COUNT(*) FROM dbo.Configurations WHERE Id=" + lit(plan.config_id)
        + " AND Case_Id=" + lit(plan.case_id) + "), "
        "(SELECT ISNULL((SELECT " + mw._sql_text_eq("Name", plan.config_name)
        + " FROM dbo.Configurations WHERE Id=" + lit(plan.config_id) + "), 0)), "
        "(SELECT COUNT(*) FROM dbo.Configuration_Element WHERE ConfigurationId="
        + lit(plan.config_id) + "), "
        + linked_in_set + ", " + present + ", " + old_rows + ";")
    try:
        rows = mw._query_rows(db, sql)
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"写后校验失败: {exc}")
    if not rows:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "配置行不存在")
    r = rows[0]
    if len(r) < 6:
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后校验回读列数不足：期望 6，实得 %d（%r）" % (len(r), r))
    try:
        checks = {
            "config_row": int(r[0]) == 1,
            "config_name": int(r[1]) == 1,
            "link_count": int(r[2]) == expected,
            "link_no_stray": int(r[3]) == expected,
            "every_element_linked": int(r[4]) == expected,
            "replaced_config_removed": int(r[5]) == 0,
        }
    except (ValueError, TypeError, IndexError) as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后校验回读无法解析: %s（row=%r）" % (exc, r),
                               data={"row": r})
    if not all(checks.values()):
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                               data={"checks": checks, "row": r})
    return mw.ImportResult(True, mw.ImportCode.OK, "写后校验通过",
                           data={"checks": checks, "element_count": expected})


def apply_config_plan(db: str, plan: ConfigPlan, allow_prod: bool = False) -> mw.ImportResult:
    if mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if not mw.is_prod_db(db) and not mw.apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    ok, out, err = mw._run_sql(db, plan.sql)
    if not ok:
        return mw.ImportResult(False, mw.ImportCode.DB_WRITE, f"写库失败: {err or out}")
    verified = _verify_config(db, plan)
    if verified.ok:
        return verified
    # 同 element/mapping 口径：已提交事务与计划漂移 ⇒ 自动跑 rollback.sql 并把结果写进负载。
    rb_ok, rb_out, rb_err = mw._run_sql(db, plan.rollback_sql)
    data = dict(verified.data or {})
    data["rollback"] = {"executed": True, "ok": bool(rb_ok),
                        "output": (rb_out or "")[-2000:], "error": rb_err}
    data["verify_message"] = verified.message
    if rb_ok:
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后校验失败，已自动回滚", data=data)
    return mw.ImportResult(False, mw.ImportCode.VERIFY,
                           "写后校验失败且自动回滚失败（需人工介入）", data=data)


def create_config(db: str, config_name: str, element_keys: Optional[list[str]] = None,
                  site: Optional[str] = None, case: str = DEFAULT_CASE_NAME,
                  replace: bool = False, allow_empty: bool = False,
                  apply: bool = False, allow_prod: bool = False,
                  out_dir: Optional[Path] = None,
                  on_existing: str = "fail") -> mw.ImportResult:
    """按显式元素清单建配置（默认 dry-run；--apply 才写库）。"""
    if apply and mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mw.is_prod_db(db) and not mw.apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    work = Path(out_dir or (Path(tempfile.gettempdir()) / "mup_config_create"))
    work.mkdir(parents=True, exist_ok=True)

    planned = build_config_plan(db, config_name, element_keys, site=site, case=case,
                               replace=replace, allow_empty=allow_empty,
                               on_existing=on_existing)
    if not planned.ok:
        return planned
    if planned.code == mw.ImportCode.SKIPPED:
        return planned
    plan: ConfigPlan = planned.data["plan_obj"]
    (work / "plan.json").write_text(json.dumps(
        {"db": db, "apply": bool(apply), "plan": plan.to_dict()},
        ensure_ascii=False, indent=2), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if not apply:
        return mw.ImportResult(True, mw.ImportCode.OK, "dry-run 完成（未写库）",
                               data={"plan": plan.to_dict(), "out_dir": str(work),
                                     "rollback": str(work / "rollback.sql")})
    applied = apply_config_plan(db, plan, allow_prod=allow_prod)
    if not applied.ok:
        return mw.ImportResult(False, applied.code, applied.message,
                               data={"plan": plan.to_dict(), "out_dir": str(work),
                                     "rollback": str(work / "rollback.sql"),
                                     "verify": applied.data})
    return mw.ImportResult(True, mw.ImportCode.OK,
                           "配置写入并校验通过（%d 个元素）" % len(plan.elements),
                           data={"plan": plan.to_dict(), "verify": applied.data,
                                 "out_dir": str(work),
                                 "rollback": str(work / "rollback.sql")})


# --- 编排 -------------------------------------------------------------------
def run(specs: list[ElementSpec], db: str, site: Optional[str] = None,
        case: str = DEFAULT_CASE_NAME, config_name: str = DEFAULT_CONFIG_NAME,
        referential: Optional[str] = None, apply: bool = False,
        out_dir: Optional[Path] = None,
        vp_hmin: float = 20.0, vp_hmax: float = 200.0, vp_step: float = 20.0,
        allow_unverified_result: bool = False, pcm: bool = False,
        ground_elevations: Optional[dict[str, float]] = None,
        pcm_id_start: Optional[int] = None,
        allow_prod: bool = False,
        on_existing: str = "fail") -> mw.ImportResult:
    if apply and mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mw.is_prod_db(db) and not mw.apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    work = Path(out_dir or (Path(tempfile.gettempdir()) / "mup_element_import"))
    work.mkdir(parents=True, exist_ok=True)

    planned = build_plan(specs, db, site=site, case=case, config_name=config_name,
                         referential=referential, vp_hmin=vp_hmin, vp_hmax=vp_hmax,
                         vp_step=vp_step, allow_unverified_result=allow_unverified_result,
                         pcm=pcm, ground_elevations=ground_elevations,
                         pcm_id_start=pcm_id_start, on_existing=on_existing)
    if not planned.ok:
        return planned
    if planned.code == mw.ImportCode.SKIPPED:
        # 全部元素已存在 + --on-existing skip：build_plan 直接返回干净的 SKIPPED
        # （data 只有 skipped 标记，没有 plan_obj）。与 run_config 同口径，原样
        # 透传；漏挡会让「站点已含全部工作簿元素」的重跑在写者里 KeyError 崩溃。
        return planned
    plan: ElementPlan = planned.data["plan_obj"]
    # 判别值证据分级（侧审 E-P1-1：plan.json 必须标注哪些判别值属 inference）。
    evidence = {
        DISC_MAST: "observed: 生产金样 4 行",
        DISC_TURBINE: "observed: 生产金样 147 行",
        DISC_RESULT: "inference: EF6 判别值=类名惯例 + MTDSiteModel 类型层次观测；"
                     "未经 MUP 打开站点渲染验收，写入需 --allow-unverified-result-point 人工放行",
    }
    (work / "plan.json").write_text(json.dumps({
        "site": plan.site_name, "case": case,
        "config": plan.config_name, "db": db, "apply": bool(apply),
        "discriminator_evidence": {e["discriminator"]: evidence[e["discriminator"]]
                                   for e in plan.elements},
        "vp_defaults": {"hmin": vp_hmin, "hmax": vp_hmax, "step": vp_step},
        "pcm": bool(pcm),
        "ground_elevation_source": "--ground-elevation" if pcm else None,
        "plan": plan.to_dict(), "wtg_checks": planned.data["wtg_checks"],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if not apply:
        summary = [
            {"label": e["label"], "pcm_points": e.get("pcm_points", 0),
             "pcm_id_range": e.get("pcm_id_range"),
             "ground_z": e.get("ground_z"),
             "ground_z_source": e.get("ground_z_source")}
            for e in plan.elements if pcm
        ]
        return mw.ImportResult(True, mw.ImportCode.OK, "dry-run 完成（未写库）",
                               data={"plan": plan.to_dict(),
                                     "pcm_summary": summary,
                                     "wtg_checks": planned.data["wtg_checks"],
                                     "out_dir": str(work),
                                     "rollback": str(work / "rollback.sql")})
    applied = apply_plan(db, plan, allow_prod=allow_prod)
    if not applied.ok:
        return mw.ImportResult(False, applied.code, applied.message,
                               data={"plan": plan.to_dict(), "out_dir": str(work),
                                     "rollback": str(work / "rollback.sql"),
                                     "verify": applied.data})
    return mw.ImportResult(True, mw.ImportCode.OK,
                           f"元素写入并校验通过（{len(plan.elements)} 个）",
                           data={"plan": plan.to_dict(), "verify": applied.data,
                                 "wtg_checks": planned.data["wtg_checks"],
                                 "out_dir": str(work),
                                 "rollback": str(work / "rollback.sql")})


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="数据层写入 MUP 站点元素（测风点/风机/结果点）并挂载到配置")
    p.add_argument("--site", help="站点名（省略时按案例名全库解析，重名即拒）")
    p.add_argument("--case", default=DEFAULT_CASE_NAME, help=f"计算案例名（默认 {DEFAULT_CASE_NAME}）")
    p.add_argument("--config", default=None,
                   help=f"元素挂载到哪个配置（默认 {DEFAULT_CONFIG_NAME}；须已存在）")
    # 2026-11-16：建配置（按显式元素清单）。--config-name 是**本次新建**的配置名，
    # 与 --config（元素挂载目标）互斥，别混用。
    p.add_argument("--config-name",
                   help="新建配置名（配 --element；与 --config 互斥）")
    p.add_argument("--element", action="append", default=[], metavar="LABEL|ID",
                   help="新配置的元素清单（可重复；元素 label，同名跨类型时用元素 Id）")
    p.add_argument("--replace", action="store_true",
                   help="同名配置已存在时先删后建（旧行快照进回滚脚本）")
    p.add_argument("--on-existing", dest="on_existing", default="fail",
                   choices=("fail", "skip"),
                   help="同名元素已存在时：fail=拒绝（缺省）/ skip=沿用已存在元素，只补缺的")
    p.add_argument("--allow-empty", action="store_true",
                   help="允许建不含任何元素的空配置（默认拒绝）")
    p.add_argument("--mast", action="append", default=[],
                   help="测风点 label,x,y,z（可重复）")
    p.add_argument("--turbine", action="append", default=[],
                   help="风机 label,x,y,z[,wtg]（wtg 仅做存在性校验，可重复）")
    p.add_argument("--result", action="append", default=[],
                   help="结果点 label,x,y,z（可重复；判别值 MTDElementPoint 属 inference，"
                        "须搭配 --allow-unverified-result-point）")
    p.add_argument("--referential", default=None,
                   help="ReferentialFileName（默认 NULL；test 金样 3 行为 'JWD_Project_CGCS2000 43'，"
                        "生产其余 150 行 NULL）")
    p.add_argument("--vp-hmin", type=float, default=20.0,
                   help="风机 VertProfiles 占位 HMin（默认 20，主导金样 144/147 行口径）")
    p.add_argument("--vp-hmax", type=float, default=200.0,
                   help="风机 VertProfiles 占位 HMax（默认 200，主导金样口径）")
    p.add_argument("--vp-step", type=float, default=20.0,
                   help="风机 VertProfiles 占位 Step（默认 20，主导金样口径；"
                        "0/0/0 为 test 站少数态，需显式三参全 0）")
    p.add_argument("--allow-unverified-result-point", dest="allow_unverified_result",
                   action="store_true",
                   help="结果点判别值 MTDElementPoint 属 inference 未经 MUP 验收，"
                        "显式确认后才写 --result（风格同 --allow-unverified-atlas）")
    p.add_argument("--pcm", action="store_true",
                   help="为本次 mast/turbine 生成并写入 Elements.PersistentComputationModel")
    p.add_argument("--ground-elevation", action="append", default=[],
                   metavar="LABEL=VALUE",
                   help="显式地面高程（m，可重复）；--pcm 时每个 mast/turbine 必填")
    p.add_argument("--pcm-id-start", type=int,
                   help="可选：固定每个元素的起始 ComputationId（仅测试/复现；"
                        "默认按元素内现有最大值+1，新元素从 1 起）")
    p.add_argument("--db", required=True)
    p.add_argument("--apply", action="store_true", help="显式写库（默认 dry-run）")
    p.add_argument("--danger-write-prod", action="store_true",
                   help="允许写生产库 MUPLocalDb（需人工授权）")
    p.add_argument("--out-dir")
    p.add_argument("--json", action="store_true")
    return p


def _print_result(result: mw.ImportResult, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return
    print(("[OK] " if result.ok else "[FAIL] ") + result.message)
    for row in result.data.get("pcm_summary") or []:
        print(f"  pcm {row['label']}: points={row['pcm_points']} "
              f"ids={row['pcm_id_range']} ground_z={row['ground_z']} "
              f"source={row['ground_z_source']}")
    # 配置创建计划的摘要（element_count 只在 ConfigPlan.to_dict 里，元素计划没有该键）。
    plan = result.data.get("plan") or {}
    if "element_count" in plan:
        print(f"  config {plan.get('config_name')}: {plan['element_count']} 个元素"
              f"（site={plan.get('site_name')} case_id={plan.get('case_id')}）")
    for issue in result.issues:
        print("  " + issue.code + ": " + issue.message)


def _run_config_cli(args: argparse.Namespace) -> int:
    """--config-name 分支：按显式元素清单建配置（不写元素行）。"""
    result = create_config(args.db, args.config_name, args.element,
                           site=args.site, case=args.case, replace=args.replace,
                           allow_empty=args.allow_empty, apply=args.apply,
                           allow_prod=args.danger_write_prod,
                           out_dir=Path(args.out_dir) if args.out_dir else None,
                           on_existing=args.on_existing)
    _print_result(result, args.json)
    return result.exit_code()


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    specs: list[ElementSpec] = []
    issues: list[mw.ImportIssue] = []
    # 建配置（--config-name）与写元素（--mast/--turbine/--result）是两条互斥路径：
    # --config 是元素挂载目标、--config-name 是本次新建的配置名，同时给必然是误用。
    if args.config_name is not None:
        if args.config is not None:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "--config 与 --config-name 不能同时给：--config 是元素挂载目标（须已存在），"
                "--config-name 是本次新建的配置名"))
        for flag, values in (("--mast", args.mast), ("--turbine", args.turbine),
                             ("--result", args.result)):
            if values:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    f"建配置不接受 {flag}：元素用 --element（label 或元素 Id）显式列出，"
                    "元素本身请在另一次调用里写"))
        if not issues:
            return _run_config_cli(args)
        result = mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)
        _print_result(result, args.json)
        return result.exit_code()
    if args.element:
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                     "--element 只能与 --config-name 一起用（建配置路径）"))
    for kind, values in (("mast", args.mast), ("turbine", args.turbine), ("result", args.result)):
        for text in values:
            spec, err = parse_element_arg(kind, text)
            if err:
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT, err))
            elif spec:
                specs.append(spec)
    grounds: dict[str, float] = {}
    for text in args.ground_elevation:
        parsed, err = parse_ground_elevation(text)
        if err:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, err))
        elif parsed:
            label, value = parsed
            if label in grounds:
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                             f"--ground-elevation Label 重复: {label}"))
            grounds[label] = value
    if issues:
        result = mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)
        _print_result(result, args.json)
        return result.exit_code()
    result = run(specs, args.db, site=args.site, case=args.case,
                 config_name=args.config or DEFAULT_CONFIG_NAME,
                 referential=args.referential, apply=args.apply,
                 out_dir=Path(args.out_dir) if args.out_dir else None,
                 vp_hmin=args.vp_hmin, vp_hmax=args.vp_hmax, vp_step=args.vp_step,
                 allow_unverified_result=args.allow_unverified_result,
                 pcm=args.pcm, ground_elevations=grounds,
                 pcm_id_start=args.pcm_id_start,
                 allow_prod=args.danger_write_prod,
                 on_existing=args.on_existing)
    _print_result(result, args.json)
    return result.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
