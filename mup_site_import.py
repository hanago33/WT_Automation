# encoding: utf-8
"""数据层新建 MUP 建模站点（Sites + Cases + 默认 Configurations）。

背景
----
MUP「主面板 → 新建建模」最终落三张表：
  · Sites          : 站点元数据 + 投影 WKT + 中心/半径 + 访问级别
  · Cases          : 站点下的计算案例（MTDCTSCaseObject），**中心/半径必须与 Sites 同步**
  · Configurations : 案例的默认配置（Name=CaseElementConfiguration）
（Projects / ProjectDocuments 在本机金样里为 0 行，建站不需要。）

设计
----
  · 默认 dry-run；写库只允许副本库（*_verify / *_test / *_sandbox）。
  · 单事务 + 回滚脚本 + 写后校验（投影长度、Cases 中心联动、默认配置存在）。
  · 用户可输中文的文本列（站点名/描述/工况名/投影）一律走 `_sql_text()`：
    非 ASCII ⇒ UTF-16LE hex，与 sqlcmd stdin 的代码页无关（见该函数注释）。
  · 投影：按 `--epsg` 生成 MUP 目录同款 WKT（CGCS2000 带前缀 3°/6° 系列，模板以
    EPSG:4531 的 725 字符官方文本逐字节锚证）；其余 EPSG 用 `--wkt-file` 提供官方
    WKT。未给 epsg 时从 WKT 解析 EPSG，并**一律**跑「中心 X ↔ 投影带号」一致性判据：
    40 带坐标配 43 带投影会 fail-closed（内网 2026-11-27 实测的错带即此）。
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field, replace as dc_replace
from pathlib import Path
from typing import Any, Optional

import mup_terrain_import as terrain_io
import mup_weather_import as mw

__all__ = ["SiteSpec", "SitePlan", "build_plan", "apply_plan", "run", "main"]

DISC_SITE = "MUPSiteObject"
DISC_CASE = "MTDCTSCaseObject"
DEFAULT_CASE_NAME = "WT"
DEFAULT_CONFIG_NAME = "CaseElementConfiguration"

# 官方 EPSG:4531 WKT（725 字符，与 MUP 投影选择器做字符串全等比较）。
# 内嵌常量 + 脚本同目录资产双保险：不再依赖审查目录 H:/Rea/...（P2-A）。
OFFICIAL_WKT_4531 = 'PROJCS["CGCS2000 / 3-degree Gauss-Kruger zone 43", GEOGCS["China Geodetic Coordinate System 2000", DATUM["China 2000", SPHEROID["CGCS2000", 6378137, 298.257222101, AUTHORITY["EPSG", "1024"]], AUTHORITY["EPSG", "1043"]], PRIMEM["Greenwich", 0, AUTHORITY["EPSG", "8901"]], UNIT["degree", 0.0174532925199433], AXIS["Geodetic longitude", EAST], AXIS["Geodetic latitude", NORTH], AUTHORITY["EPSG", "4490"]], UNIT["m", 1], PROJECTION["Transverse_Mercator", AUTHORITY["EPSG", "9807"]], PARAMETER["central_meridian", 129], PARAMETER["latitude_of_origin", 0], PARAMETER["scale_factor", 1], PARAMETER["false_easting", 43500000], PARAMETER["false_northing", 0], AUTHORITY["EPSG", "4531"], AXIS["Easting", EAST], AXIS["Northing", NORTH]]'
DEFAULT_WKT_PATH = Path(__file__).with_name("wkt_4531_official.txt")

ACCESS_LEVELS = {"public": 0, "group": 1, "private": 2}

# _verify 的 SELECT 列数（顺序见该函数）；读回行必须严格等于它才可信。
# P0-5：9→8——裸 `Name` 列退出 `|` 分列通道（站名含 `|` 时会把一行拆成 10 段，
# 实测 verify_failed 但行已提交），名字判等由末两列的库内 0/1 完成。
_VERIFY_COLUMNS = 8


def _sql_text(value: Optional[str]) -> str:
    """文本字面量（代码页无关）——批次B（2026-11-06）已上收为 `mw._sql_text` 公共
    实现，本模块只留薄委托；语义、覆盖面与「为什么必须绕开 N'...'」的完整记录
    （GBK stdin 通道实测、查重两头错得一致、`Unclosed quotation mark` 吞引号）
    见 mw._sql_text。覆盖面：站点名（写侧 + 同名查重 WHERE 同口径）、描述、
    投影 WKT、工况名；GUID / Discriminator / 常量名维持 mw._sql_literal。
    """
    return mw._sql_text(value)


def _sql_text_eq(column: str, value: Optional[str]) -> str:
    """写后校验用的 0/1 比较列（批次B 上收为 `mw._sql_text_eq`，薄委托同上）。"""
    return mw._sql_text_eq(column, value)


@dataclass
class SiteSpec:
    name: str
    description: str = ""
    projection_wkt: str = ""
    center_x: float = 0.0
    center_y: float = 0.0
    radius: float = 0.0
    access_level: int = 0
    owner_id: Optional[str] = None
    case_name: str = DEFAULT_CASE_NAME
    # 2026-11-27（内网投影错带）：站点投影必须与坐标同带。给了 EPSG 就按 MUP 目录同款
    # 模板生成 WKT（build_prefixed_gk_wkt，4531 逐字节锚证）；不给时从 WKT 文本解析，
    # 两者都跑「坐标 X ↔ 带号」一致性判据——错带 fail-closed，不再静默写 4531。
    epsg: Optional[int] = None

    def validate(self) -> list[mw.ImportIssue]:
        issues: list[mw.ImportIssue] = []
        if not str(self.name or "").strip():
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "站点名称不能为空"))
        if int(self.access_level) not in (0, 1, 2):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "访问级别只能是 0/1/2"))
        if float(self.radius) <= 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "站点半径必须大于 0（当前 %s）" % self.radius))
        if self.epsg is not None and terrain_io.build_prefixed_gk_wkt(self.epsg) is None:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "EPSG:{} 没有内置的 MUP 目录同款 WKT 模板（仅 CGCS2000 带前缀 3°/6° 系列）；"
                "请用 --wkt-file 提供该投影的官方 WKT".format(self.epsg)))
        if self.projection_wkt and "PROJCS[" not in self.projection_wkt:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "投影 WKT 不是 PROJCS[...]"))
        effective = int(self.epsg) if self.epsg is not None else (
            terrain_io.wkt_epsg_number(self.projection_wkt)
            if self.projection_wkt else None)
        if self.projection_wkt and effective is None:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT, "投影 WKT 没有 EPSG 编号，无法与坐标带号对照"))
        if effective is not None and abs(float(self.center_x)) < 1e-6 \
                and abs(float(self.center_y)) < 1e-6:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                         "投影坐标系下中心坐标不能为 (0, 0)"))
        elif effective is not None:
            problem = terrain_io.coordinate_band_problem(self.center_x, effective)
            if problem:
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT, problem))
        return issues


@dataclass
class SitePlan:
    spec: SiteSpec
    site_id: str
    case_id: str
    config_id: str
    owner_id: str
    sql: str
    rollback_sql: str

    def to_dict(self) -> dict:
        return {
            "site_id": self.site_id,
            "case_id": self.case_id,
            "config_id": self.config_id,
            "name": self.spec.name,
            "projection_len": len(self.spec.projection_wkt or ""),
            "center": [self.spec.center_x, self.spec.center_y],
            "radius": self.spec.radius,
        }


def load_official_wkt(path: Optional[Path] = None) -> str:
    # 官方 EPSG:4531 WKT：显式路径优先（存在即读），缺省路径无文件时回退内嵌常量。
    # 显式指定的文件不存在则 fail-closed（避免用户以为读的是自己的 WKT）。
    if path is None and not DEFAULT_WKT_PATH.is_file():
        return OFFICIAL_WKT_4531
    p = Path(path or DEFAULT_WKT_PATH)
    if not p.is_file():
        raise RuntimeError(f"官方 WKT 文件不存在: {p}")
    text = p.read_text(encoding="utf-8-sig").strip()
    if "PROJCS[" not in text:
        raise RuntimeError(f"WKT 文件内容不合法: {p}")
    return text


# Cases / Configurations 的上游从属表：外键为 ON DELETE NO_ACTION，直接 DELETE 会违反约束。
_DEPENDENCY_SQL = (
    "SELECT "
    "(SELECT COUNT(*) FROM dbo.Configuration_Element WHERE ConfigurationId IN "
    "(SELECT Id FROM dbo.Configurations WHERE Case_Id IN "
    "(SELECT Id FROM dbo.Cases WHERE Parent_Id={site}))),"
    "(SELECT COUNT(*) FROM dbo.Case_EnvironmentDatas WHERE CaseId IN "
    "(SELECT Id FROM dbo.Cases WHERE Parent_Id={site})),"
    "(SELECT COUNT(*) FROM dbo.ComputationObject WHERE Parent_Id IN "
    "(SELECT Id FROM dbo.Cases WHERE Parent_Id={site})),"
    "(SELECT COUNT(*) FROM dbo.WindResourceMaps WHERE Case_Id IN "
    "(SELECT Id FROM dbo.Cases WHERE Parent_Id={site}));"
)
_DEPENDENCY_NAMES = ("configuration_element", "case_environment_data",
                     "computation_object", "wind_resource_map")


def _dependent_row_counts(db: str, site_id: str) -> dict[str, int]:
    # 只统计「直接挡在 DELETE 前面」的从属表；更深层从属（DataSource/VertProfiles/...）
    # 由单事务 + XACT_ABORT 兜底：失败即整事务回滚，不会留下半删状态。
    sql = _DEPENDENCY_SQL.replace("{site}", mw._sql_literal(site_id))
    rows = mw._query_rows(db, sql)
    if not rows or not rows[0]:
        return {}
    try:
        return {name: int(value) for name, value in zip(_DEPENDENCY_NAMES, rows[0])}
    except ValueError:
        return {}


def _dependency_blockers(db: str, site_id: str) -> mw.ImportResult:
    try:
        counts = _dependent_row_counts(db, site_id)
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法检查从属数据: {exc}")
    blockers = {k: v for k, v in counts.items() if v}
    if blockers:
        return mw.ImportResult(
            False, mw.ImportCode.CONFLICT,
            "--replace 拒绝执行：同名站点存在从属数据（"
            + "、".join(f"{k}={v}" for k, v in blockers.items())
            + "），其外键为 ON DELETE NO_ACTION；请先在 GUI 或显式级联流程中清理后再重建")
    return mw.ImportResult(True, mw.ImportCode.OK, "无从属数据")


def probe_existing_target(db: str, name: str) -> dict:
    """只读：同名站点的存在性/归属/投影/能否跳过或覆盖重建（预检唯一判据）。

    站点是项目树的中枢：skip 只表示「沿用既有站点，不再写 Sites/Cases」；投影是否
    与本次目标一致由调用方（链级预检）比对 WKT 后决定是否接管修正。replace_ok 复用
    `_dependency_blockers`，从属数据存在时不可删除重建。
    """
    out: dict = {"kind": "site", "name": str(name or ""), "checked": False,
                 "exists": False, "duplicate": False, "id": "",
                 "owner_id": "", "owner_login": "", "access_level": -1,
                 "projection_epsg": None, "projection": "", "center_x": None,
                 "center_y": None, "skip_ok": False, "replace_ok": False,
                 "reason": ""}
    try:
        rows = mw._query_rows(
            db, "SELECT TOP 2 Id, ISNULL(OwnerId,''), ISNULL(AccessLevel,-1), "
            "ISNULL(CONVERT(varchar(max), Projection),''), "
            "ISNULL(CAST(CenterX AS varchar(40)),''), "
            "ISNULL(CAST(CenterY AS varchar(40)),'') "
            f"FROM dbo.Sites WHERE Name={_sql_text(out['name'])} ORDER BY Id;")
    except Exception as exc:  # noqa: BLE001 —— 读不到由调用方 fail-closed
        out["reason"] = "读取同名站点失败: {}".format(exc)
        return out
    out["checked"] = True
    if not rows:
        return out
    out["exists"] = True
    if len(rows) > 1:
        out["duplicate"] = True
        out["reason"] = "同名站点行不唯一（至少 2 行），无法确定沿用哪一条"
        return out
    r = rows[0]
    if len(r) < 6:
        out["exists"] = False
        out["checked"] = False
        out["reason"] = "同名站点查询列形状不符（期望 6 列，得到 {}）".format(len(r))
        return out
    out.update({"id": r[0], "owner_id": r[1],
                "owner_login": mw.owner_login_for(db, r[1]),
                "access_level": int(r[2] or -1), "projection": str(r[3] or "")})
    try:
        out["projection_epsg"] = terrain_io.wkt_epsg_number(r[3])
        out["center_x"] = float(r[4]) if str(r[4]).strip() else None
        out["center_y"] = float(r[5]) if str(r[5]).strip() else None
    except (ValueError, TypeError):
        pass
    out["skip_ok"] = True
    allowed = _dependency_blockers(db, r[0])
    out["replace_ok"] = bool(allowed.ok)
    if not allowed.ok:
        out["replace_reason"] = allowed.message
    return out


def build_plan(spec: SiteSpec, db: str, owner_id: Optional[str] = None,
               replace: bool = False, login: Optional[str] = None) -> mw.ImportResult:
    issues = spec.validate()
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)
    if spec.epsg is not None:
        # 显式 EPSG 是投影的唯一口径：按 MUP 目录同款模板生成 WKT（覆盖 --wkt-file 文本，
        # 避免「EPSG 说 40 带、写的 WKT 还是 43 带」这种自相矛盾的计划）。
        spec = dc_replace(spec, projection_wkt=terrain_io.build_prefixed_gk_wkt(spec.epsg) or "")

    try:
        existing = mw._query_rows(
            db, f"SELECT Id FROM dbo.Sites WHERE Name={_sql_text(spec.name)};")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取目标库: {exc}")
    if existing and not replace:
        return mw.ImportResult(False, mw.ImportCode.CONFLICT,
                               f"同名站点已存在: {spec.name}（副本库可用 --replace）")

    resolved_owner, err = mw._pick_owner(db, owner_id or spec.owner_id, login)
    if not resolved_owner:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "无法确定 OwnerId: " + (err or ""))

    site_id, case_id, config_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    lit = mw._sql_literal
    stmts: list[str] = []
    if replace and existing:
        old_site = existing[0][0]
        allowed = _dependency_blockers(db, old_site)
        if not allowed.ok:
            return allowed
        stmts.append(
            "DELETE FROM dbo.Configurations WHERE Case_Id IN "
            f"(SELECT Id FROM dbo.Cases WHERE Parent_Id={lit(old_site)});")
        stmts.append(f"DELETE FROM dbo.Cases WHERE Parent_Id={lit(old_site)};")
        stmts.append(f"DELETE FROM dbo.Sites WHERE Id={lit(old_site)};")
    stmts.append(
        "INSERT INTO dbo.Sites (Id,Name,Description,Version,AppType,CenterX,CenterY,Radius,"
        "Projection,OfflineTimeStampStr,TimeStampStr,CreationDate,ModificationDate,"
        "Discriminator,CreatorId,OwnerId,AccessLevel) VALUES ("
        # 空描述统一写 SQL NULL（与生产金样 DEMO 站点同构；test 站点为「测试」）。
        f"{lit(site_id)},{_sql_text(spec.name)},{_sql_text(spec.description or None)},"
        "NULL,NULL,"
        f"{float(spec.center_x)},{float(spec.center_y)},{float(spec.radius)},"
        f"{_sql_text(spec.projection_wkt or None)},NULL,NULL,SYSDATETIME(),SYSDATETIME(),"
        f"{lit(DISC_SITE)},{lit(resolved_owner)},{lit(resolved_owner)},{int(spec.access_level)});"
    )
    stmts.append(
        "INSERT INTO dbo.Cases (Id,Name,Radius,CenterX,CenterY,Parent_Id,Discriminator) VALUES ("
        f"{lit(case_id)},{_sql_text(spec.case_name or DEFAULT_CASE_NAME)},"
        f"{float(spec.radius)},"
        f"{float(spec.center_x)},{float(spec.center_y)},{lit(site_id)},{lit(DISC_CASE)});"
    )
    stmts.append(
        "INSERT INTO dbo.Configurations (Id,Name,Case_Id) VALUES ("
        f"{lit(config_id)},{lit(DEFAULT_CONFIG_NAME)},{lit(case_id)});"
    )

    sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
           + chr(10).join(stmts) + chr(10) + "COMMIT;" + chr(10))
    rollback = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
                + f"DELETE FROM dbo.Configurations WHERE Id={lit(config_id)};" + chr(10)
                + f"DELETE FROM dbo.Cases WHERE Id={lit(case_id)};" + chr(10)
                + f"DELETE FROM dbo.Sites WHERE Id={lit(site_id)};" + chr(10) + "COMMIT;" + chr(10))
    plan = SitePlan(spec, site_id, case_id, config_id, resolved_owner, sql, rollback)
    return mw.ImportResult(True, mw.ImportCode.OK, "站点写入计划已生成",
                           data={"plan": plan.to_dict(), "plan_obj": plan})


def _verify(db: str, plan: SitePlan) -> mw.ImportResult:
    lit = mw._sql_literal
    # P0-5 原则：用户可输文本不得以裸列形式进 `|` 分列输出通道（值里的 `|` 会把一行
    # 拆成多段、后续列全体错位），要么库内判等回 0/1（`_sql_text_eq`），要么走 hex 通道。
    # 站名/描述判等由末两列 0/1 完成，裸 `Name` 列已被删除——它没有被任何 checks 使用，
    # 只会毒化读回形状（P0-5 第三轮实测：站点名「站点|乙」→ 读回 10 列 → verify_failed）。
    try:
        rows = mw._query_rows(
            db,
            "SELECT "
            f"ISNULL(LEN(Projection),0), CenterX, CenterY, Radius, "
            f"(SELECT COUNT(*) FROM dbo.Cases WHERE Parent_Id={lit(plan.site_id)}), "
            f"(SELECT COUNT(*) FROM dbo.Configurations WHERE Case_Id={lit(plan.case_id)}), "
            # 文本列只在库内判等后回 0/1：读回的文本本身要走 sqlcmd 输出通道，
            # CP936 下坏值可能被二次改写而「看着是对的」，不足以当证据。
            f"{_sql_text_eq('Name', plan.spec.name)}, "
            f"{_sql_text_eq('Description', plan.spec.description or None)} "
            f"FROM dbo.Sites WHERE Id={lit(plan.site_id)};"
        )
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"写后校验失败: {exc}")
    if not rows:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "站点行不存在")
    r = rows[0]
    if len(r) != _VERIFY_COLUMNS:
        # 列数对不上=读通道被裁或值里含竖线把行拆错位，此时任何一项校验都不可信
        # （fail-closed，别按错位索引继续判）。
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               f"写后校验读回的列数不是 {_VERIFY_COLUMNS}（实得 {len(r)}）",
                               data={"row": r})
    want_proj = len(plan.spec.projection_wkt or "")
    checks = {
        "projection_len": int(r[0]) == want_proj,
        "center_x": abs(float(r[1]) - float(plan.spec.center_x)) < 1e-6,
        "center_y": abs(float(r[2]) - float(plan.spec.center_y)) < 1e-6,
        "radius": abs(float(r[3]) - float(plan.spec.radius)) < 1e-6,
        "case_count": int(r[4]) == 1,
        "config_count": int(r[5]) == 1,
        # 站名/描述必须与写值逐字相等（非 ASCII 走 hex 才可能成立）
        "name_match": int(r[6]) == 1,
        "description_match": int(r[7]) == 1,
    }
    if not all(checks.values()):
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                               data={"checks": checks, "row": r})
    # Cases 中心必须与 Sites 同步（antigravity 已证实 MTDLocationViewModel 读 Cases）
    try:
        case = mw._query_rows(
            db,
            f"SELECT CenterX,CenterY,Radius FROM dbo.Cases WHERE Id={lit(plan.case_id)};")
        if case:
            c = case[0]
            checks["case_center_sync"] = (
                abs(float(c[0]) - float(plan.spec.center_x)) < 1e-6
                and abs(float(c[1]) - float(plan.spec.center_y)) < 1e-6
                and abs(float(c[2]) - float(plan.spec.radius)) < 1e-6)
    except Exception:
        checks["case_center_sync"] = False
    if not checks.get("case_center_sync", False):
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "Cases 中心未同步",
                               data={"checks": checks})
    return mw.ImportResult(True, mw.ImportCode.OK, "写后校验通过",
                           data={"checks": checks, "site_id": plan.site_id})


def apply_plan(db: str, plan: SitePlan,
               allow_prod: bool = False) -> mw.ImportResult:
    """写库 + 写后校验；校验失败立刻执行 rollback.sql 并把回滚结果写进负载（P2-C，P0-5）。

    与 mup_cfd_import 的 P2-C / mup_synthesis_import 的 S-P2-5 同范式。以前这里直接
    `return _verify(db, plan)`：「已提交又与计划漂移」的校验失败只会留下残留行
    （实测 verify_failed 但行已提交且不回滚），rollback.sql 落盘却没人执行。
    """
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
        rb_ok, rb_out, rb_err = mw._run_sql(db, plan.rollback_sql)
        data = dict(verified.data or {})
        data["rollback"] = {"executed": True, "ok": bool(rb_ok),
                            "output": (rb_out or "")[-2000:], "error": rb_err}
        # 校验失败原因必须活着出来，否则负载里只剩「失败」两个字（编排侧无法分岔）。
        data["verify_message"] = verified.message
        detail = f"（{verified.message}）" if verified.message else ""
        if rb_ok:
            return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                   f"写后校验失败{detail}，已自动回滚", data=data)
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               f"写后校验失败{detail}且自动回滚失败（需人工介入）", data=data)
    return verified


def run(spec: SiteSpec, db: str, apply: bool = False, replace: bool = False,
        out_dir: Optional[Path] = None,
        allow_prod: bool = False, owner_login: Optional[str] = None) -> mw.ImportResult:
    if apply and mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mw.is_prod_db(db) and not mw.apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    work = Path(out_dir or (Path(tempfile.gettempdir()) / "mup_site_import"))
    work.mkdir(parents=True, exist_ok=True)

    planned = build_plan(spec, db, replace=replace, login=owner_login)
    if not planned.ok:
        return planned
    plan: SitePlan = planned.data["plan_obj"]
    (work / "plan.json").write_text(json.dumps({
        "spec": spec.__dict__, "plan": plan.to_dict(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if not apply:
        return mw.ImportResult(True, mw.ImportCode.OK, "dry-run 完成（未写库）",
                               data={"plan": plan.to_dict(), "out_dir": str(work)})
    applied = apply_plan(db, plan, allow_prod=allow_prod)
    if not applied.ok:
        return mw.ImportResult(False, applied.code, applied.message,
                               data={"plan": plan.to_dict(), "out_dir": str(work)})
    return mw.ImportResult(True, mw.ImportCode.OK, "站点写入并校验通过",
                           data={"plan": plan.to_dict(), "verify": applied.data,
                                 "out_dir": str(work)})


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="数据层新建 MUP 站点（Sites+Cases+Configurations）")
    p.add_argument("--name", required=True)
    p.add_argument("--description", default="")
    p.add_argument("--wkt-file", default=str(DEFAULT_WKT_PATH))
    p.add_argument("--center-x", type=float, default=0.0)
    p.add_argument("--center-y", type=float, default=0.0)
    p.add_argument("--radius", type=float, default=0.0)
    p.add_argument("--access-level", default="public", choices=sorted(ACCESS_LEVELS))
    p.add_argument("--case-name", default=DEFAULT_CASE_NAME)
    p.add_argument("--db", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--danger-write-prod", action="store_true",
                   help="允许写生产库 MUPLocalDb（需人工授权）")
    p.add_argument("--replace", action="store_true", help="副本库内删除同名站点后重建")
    p.add_argument("--epsg", type=int,
                   help="站点投影 EPSG。CGCS2000 带前缀 3°/6° 系列（4491..4501 / "
                        "4513..4533）按 MUP 目录同款 WKT 生成；其它投影用 --wkt-file。"
                        "给了 EPSG 就以它为准，并校验中心 X 的带号与之一致")
    p.add_argument("--owner-login",
                   help="OwnerId/CreatorId 用的 MUP 登录名（多账号库必须给；缺省读 "
                        "MUP_OWNER_LOGIN）")
    p.add_argument("--out-dir")
    p.add_argument("--json", action="store_true")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    wkt = ""
    if args.epsg is not None:
        wkt = terrain_io.build_prefixed_gk_wkt(args.epsg) or ""
        if not wkt:
            print("[FAIL] EPSG:{} 没有内置的 MUP 目录同款 WKT 模板（仅 CGCS2000 带前缀 "
                  "3°/6° 系列）；请用 --wkt-file 提供该投影的官方 WKT".format(args.epsg))
            return 2
    else:
        try:
            wkt = load_official_wkt(Path(args.wkt_file))
        except Exception as exc:
            print(f"[FAIL] {exc}")
            return 2
    spec = SiteSpec(
        name=args.name, description=args.description, projection_wkt=wkt,
        center_x=args.center_x, center_y=args.center_y, radius=args.radius,
        access_level=ACCESS_LEVELS[args.access_level], case_name=args.case_name,
        epsg=args.epsg,
    )
    result = run(spec, args.db, apply=args.apply, replace=args.replace,
                 out_dir=Path(args.out_dir) if args.out_dir else None,
                 allow_prod=args.danger_write_prod,
                 owner_login=args.owner_login)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        for issue in result.issues:
            print("  " + issue.code + ": " + issue.message)
    return result.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
