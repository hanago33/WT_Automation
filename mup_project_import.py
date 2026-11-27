# encoding: utf-8
"""数据层新建 MUP 工程项目（dbo.Projects 单行）。

背景（2026-11-06 生产库只读取证）
--------------------------------
「新建工程项目」（MUPProjectCreatorViewModel：Name/AccessLevel/Latitude/Longitude）
最终只落**一行 dbo.Projects**：

  · Id nvarchar(256) PK / Name nvarchar(500) NOT NULL（无唯一约束）
  · Latitude/Longitude float NOT NULL（GUI 用地图取点，数据层直接写值）
  · CreationDate/ModificationDate datetime2 NOT NULL（无默认，必须显式写）
  · CreatorId/OwnerId nvarchar(500) NULL（引用 dbo.Identities，同 Sites 口径）
  · Access int NOT NULL DEFAULT 0（无 Discriminator、无 Description 列）

**边界（不与 mup_site_import 重复 owner）**：sys.foreign_keys 全扫证明 Projects
只有两个下游子表（ProjectDocuments / ProjectLinkItem，均 ON DELETE NO_ACTION），
Sites/Cases/Configurations **没有任何指向 Projects 的外键**，Sites 也没有 Project
列——GUI「创建一个新建模」24 步在同一个会话里先填工程对话框再建站点，但库里两
件事互相独立。生产金样 2 Sites + 2 Cases + 0 Projects 全链可跑即是直证。因此：

  · 本接口只写 dbo.Projects 一行，不建 Sites/Cases/Configurations
    （那是 mup_site_import 的写面；P3-3 板块归属裁定后 chain_manifest 的
    project 板块 outputProbe=复合探针 project_output_rows，project_rows 成员由
    本接口负责，site_case_rows 成员仍归 mup_site_import）；
  · 反向亦然：mup_site_import 不写 Projects（其文档字符串已声明）。

设计
----
  · 默认 dry-run；写库只允许副本库（*_verify / *_test / *_sandbox）。
  · 单事务 + 回滚脚本 + 写后校验（行存在、四字段回读、工程文档/链接子表零增量）。
  · 同名 Projects 行默认拒绝（--replace 仅限副本库，且从属行 >0 时 fail-closed：
    ProjectDocuments/ProjectLinkItem 外键为 ON DELETE NO_ACTION）。
    2026-11-16 副本库实测（2 ProjectDocuments + 2 ProjectLinkItem）：--replace 直接
    CONFLICT 退出码 6，不产出任何计划文件，工程行与子行逐字节不变 ⇒ 既不删工程也不留
    孤儿子行；「计划时刻零子行、apply 前才出现子行」由计划内的事务二次断言（Msg 51000）
    整体回滚，实测同样零删除。子行级联删除 + 回滚还原因此**没有实现**：拒绝路径下
    子行永不被删，rollback.sql 只删本批次新插入的工程行。
  · OwnerId/CreatorId 缺省按**操作员登录名**解析（--owner-login / MUP_OWNER_LOGIN；
    链内自动注入），不再取库内第一个账号——多账号库里那会写成别人，操作员登录
    GUI 看不到自己建的工程（内网 2026-11-27 实测）。
  · 访问级别沿用既有 0/1/2 约定（public/group/private；Sites.AccessLevel 生产行
    实测 0/1、Projects.Access 列默认 0）。⛔ 枚举成员语义未经 GUI 验证（蓝图 §5：
    实机只见「私有」），待算验轮确认。
"""
from __future__ import annotations

import argparse
import json
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import mup_weather_import as mw

__all__ = ["ProjectSpec", "ProjectPlan", "build_plan", "apply_plan", "run", "main"]

DEFAULT_ACCESS = 0  # dbo.Projects.Access 列默认约束 DF__Projects__Access = ((0))
# Projects 的两个下游子表：外键 ON DELETE NO_ACTION，--replace 时必须先确认无从属行。
_CHILD_TABLES = ("ProjectDocuments", "ProjectLinkItem")


def _sql_text(value: Optional[str]) -> str:
    """文本字面量（代码页无关）——批次B（2026-11-06）已上收为 `mw._sql_text` 公共
    实现，本模块只留薄委托（GBK stdin 通道实测记录见 mw._sql_text）。
    工程名是用户可输中文的列，落库与查重两侧都必须走这里。
    """
    return mw._sql_text(value)


@dataclass
class ProjectSpec:
    name: str
    access_level: int = DEFAULT_ACCESS
    latitude: float = 0.0
    longitude: float = 0.0
    owner_id: Optional[str] = None

    def validate(self) -> list[mw.ImportIssue]:
        issues: list[mw.ImportIssue] = []
        if not str(self.name or "").strip():
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "工程名称不能为空"))
        if int(self.access_level) not in (0, 1, 2):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "访问级别只能是 0/1/2"))
        if not (-90.0 <= float(self.latitude) <= 90.0):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "纬度超出 [-90,90]"))
        if not (-180.0 <= float(self.longitude) <= 180.0):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "经度超出 [-180,180]"))
        return issues


@dataclass
class ProjectPlan:
    spec: ProjectSpec
    project_id: str
    owner_id: str
    sql: str
    rollback_sql: str

    def to_dict(self) -> dict:
        return {
            "project_id": self.project_id,
            "name": self.spec.name,
            "access_level": int(self.spec.access_level),
            "latitude": float(self.spec.latitude),
            "longitude": float(self.spec.longitude),
        }


def _child_row_counts(db: str, project_id: str) -> Optional[dict[str, int]]:
    # 只统计直接挡在 DELETE 前面的两个子表（NO_ACTION 外键）。
    # 每条子表**单独一次**查询：dotnet 读通道（sqlclient_exec.ps1）只回第一个结果集，
    # 把两条 SELECT 塞进一批会「短读」——内网 2026-11-27 实测 --replace 因此被
    # db_guard 拒绝（select 计数只回了 1 行）。逐条查对两种后端语义一致。
    lit = mw._sql_literal
    counts: dict[str, int] = {}
    for table in _CHILD_TABLES:
        rows = mw._query_rows(
            db, f"SELECT CAST(COUNT(*) AS varchar(20)) FROM dbo.{table} "
                f"WHERE Project_Id={lit(project_id)};")
        if len(rows) != 1 or not rows[0]:
            # 短读/空行（P3-1）：读通道没回计数——判不了从属。返 None 走 fail-closed；
            # 旧行为返 {} 会被当成「无从属」放行 --replace 删库。
            return None
        try:
            counts[table] = int(rows[0][0])
        except ValueError:
            # 计数不可解（非计数形状）：同样 fail-closed。
            return None
    return counts


def probe_existing_target(db: str, name: str) -> dict:
    """只读：同名工程的存在性/归属/能否跳过（沿用）或覆盖重建（预检唯一判据）。

    预检与链级 skip 共用本函数；`skip_ok` 只要求同名行可定位（工程容器没有下游
    必填子行）；`replace_ok` 由 `_child_blockers` 的同一份从属计数裁决。
    """
    out: dict = {"kind": "project", "name": str(name or ""), "checked": False,
                 "exists": False, "duplicate": False, "id": "",
                 "owner_id": "", "owner_login": "", "access_level": -1,
                 "latitude": None, "longitude": None,
                 "skip_ok": False, "replace_ok": False, "reason": ""}
    try:
        rows = mw._query_rows(
            db, "SELECT TOP 2 Id, ISNULL(OwnerId,''), ISNULL(Access,-1), "
            "ISNULL(CAST(Latitude AS varchar(40)),''), "
            "ISNULL(CAST(Longitude AS varchar(40)),'') "
            f"FROM dbo.Projects WHERE Name={_sql_text(out['name'])} ORDER BY Id;")
    except Exception as exc:  # noqa: BLE001 —— 读不到由调用方 fail-closed
        out["reason"] = "读取同名工程失败: {}".format(exc)
        return out
    out["checked"] = True
    if not rows:
        return out
    out["exists"] = True
    if len(rows) > 1:
        out["duplicate"] = True
        out["reason"] = "同名工程行不唯一（至少 2 行），无法确定沿用哪一条"
        return out
    r = rows[0]
    if len(r) < 5:
        out["exists"] = False
        out["checked"] = False
        out["reason"] = "同名工程查询列形状不符（期望 5 列，得到 {}）".format(len(r))
        return out
    out.update({"id": r[0], "owner_id": r[1],
                "owner_login": mw.owner_login_for(db, r[1]),
                "access_level": int(r[2] or -1)})
    try:
        out["latitude"] = float(r[3]) if str(r[3]).strip() else None
        out["longitude"] = float(r[4]) if str(r[4]).strip() else None
    except ValueError:
        pass
    out["skip_ok"] = True
    allowed = _child_blockers(db, r[0])
    out["replace_ok"] = bool(allowed.ok)
    if not allowed.ok:
        out["replace_reason"] = allowed.message
    return out


def _child_blockers(db: str, project_id: str) -> mw.ImportResult:
    try:
        counts = _child_row_counts(db, project_id)
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法检查工程从属数据: {exc}")
    if counts is None:
        return mw.ImportResult(
            False, mw.ImportCode.DB_GUARD,
            "--replace 拒绝执行：从属行计数短读/不可解（ProjectDocuments/ProjectLinkItem "
            "返回行数不足或不是计数），无法证明无从属数据——fail-closed；"
            "请人工核对该工程从属表后重试")
    blockers = {k: v for k, v in counts.items() if v}
    if blockers:
        return mw.ImportResult(
            False, mw.ImportCode.CONFLICT,
            "--replace 拒绝执行：同名工程存在从属数据（"
            + "、".join(f"{k}={v}" for k, v in blockers.items())
            + "），其外键为 ON DELETE NO_ACTION；请先在 GUI 或显式级联流程中清理后再重建")
    return mw.ImportResult(True, mw.ImportCode.OK, "无从属数据")


def build_plan(spec: ProjectSpec, db: str, owner_id: Optional[str] = None,
               replace: bool = False, login: Optional[str] = None) -> mw.ImportResult:
    issues = spec.validate()
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)

    try:
        existing = mw._query_rows(
            db, f"SELECT Id FROM dbo.Projects WHERE Name={_sql_text(spec.name)};")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取目标库: {exc}")
    if existing and not replace:
        return mw.ImportResult(False, mw.ImportCode.CONFLICT,
                               f"同名工程已存在: {spec.name}（副本库可用 --replace）")

    resolved_owner, err = mw._pick_owner(db, owner_id or spec.owner_id, login)
    if not resolved_owner:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "无法确定 OwnerId: " + (err or ""))

    project_id = str(uuid.uuid4())
    lit = mw._sql_literal
    stmts: list[str] = []
    if replace and existing:
        old_project = existing[0][0]
        allowed = _child_blockers(db, old_project)
        if not allowed.ok:
            return allowed
        # P3-2 TOCTOU：build_plan 测得的「0 从属」只代表计划时刻，apply 用的是另一条
        # 连接。每条子表 DELETE 前在**同一事务内**二次断言：从属行若在两次连接之间出现
        # （TOCTOU 窗口），THROW 终止批，XACT_ABORT + 未 COMMIT 的连接关闭把事务整体
        # 回滚——不会先删掉「计划时还不存在」的从属数据，也不会留下半删状态。
        # THROW 文本必须纯 ASCII：_run_sql 按 UTF-8 把批次喂给 sqlcmd stdin，sqlcmd 在
        # CP936 控制台下会把这个字面量重新解释成乱码（2026-11-16 副本库实测：迟到子行
        # 触发 Msg 51000 后，报文读回为「replace 浜嬪姟鍐呭鏍稿け璐?…」，操作者看不到
        # 真实原因；同 `_sql_text` 文档里的代码页陷阱）。表名是 ASCII，故整条断言 ASCII。
        for table in _CHILD_TABLES:
            stmts.append(
                f"IF EXISTS (SELECT 1 FROM dbo.{table} WHERE Project_Id={lit(old_project)}) "
                f"BEGIN; THROW 51000, 'replace aborted: dbo.{table} child rows appeared "
                f"after planning (ON DELETE NO_ACTION FK); whole transaction rolled back', 1; END;")
            stmts.append(f"DELETE FROM dbo.{table} WHERE Project_Id={lit(old_project)};")
        stmts.append(f"DELETE FROM dbo.Projects WHERE Id={lit(old_project)};")
    stmts.append(
        "INSERT INTO dbo.Projects (Id,Name,Latitude,Longitude,CreationDate,ModificationDate,"
        "CreatorId,OwnerId,Access) VALUES ("
        f"{lit(project_id)},{_sql_text(spec.name)},{float(spec.latitude)},{float(spec.longitude)},"
        f"SYSDATETIME(),SYSDATETIME(),{lit(resolved_owner)},{lit(resolved_owner)},"
        f"{int(spec.access_level)});"
    )

    sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
           + chr(10).join(stmts) + chr(10) + "COMMIT;" + chr(10))
    rollback = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
                + f"DELETE FROM dbo.Projects WHERE Id={lit(project_id)};" + chr(10)
                + "COMMIT;" + chr(10))
    plan = ProjectPlan(spec, project_id, resolved_owner, sql, rollback)
    return mw.ImportResult(True, mw.ImportCode.OK, "工程写入计划已生成",
                           data={"plan": plan.to_dict(), "plan_obj": plan})


def _verify(db: str, plan: ProjectPlan) -> mw.ImportResult:
    lit = mw._sql_literal
    # P0-5 原则：用户可输文本不得以裸列形式进 `|` 分列输出通道（值里的 `|` 会把一行
    # 拆成多段、后续列全体错位，还会让数值解析在 Python 里炸出未捕获异常），要么库内
    # 判等回 0/1（`_sql_text_eq`），要么走 hex 通道。工程名判等改为库内 0/1 列
    # （`str(r[0]) == plan.spec.name` 的裸列比较已删除）。
    try:
        rows = mw._query_rows(
            db,
            f"SELECT {mw._sql_text_eq('Name', plan.spec.name)}, "
            "Latitude, Longitude, Access, "
            "CASE WHEN CreationDate IS NULL THEN 0 ELSE 1 END, "
            "CASE WHEN ModificationDate IS NULL THEN 0 ELSE 1 END, "
            f"(SELECT COUNT(*) FROM dbo.ProjectDocuments WHERE Project_Id={lit(plan.project_id)}), "
            f"(SELECT COUNT(*) FROM dbo.ProjectLinkItem WHERE Project_Id={lit(plan.project_id)}) "
            f"FROM dbo.Projects WHERE Id={lit(plan.project_id)};"
        )
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"写后校验失败: {exc}")
    if not rows:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "工程行不存在")
    r = rows[0]
    checks = {
        # 工程名与写值逐字相等由库内判等 0/1 决定（不经过 sqlcmd 文本通道）
        "name": int(r[0]) == 1,
        "latitude": abs(float(r[1]) - float(plan.spec.latitude)) < 1e-9,
        "longitude": abs(float(r[2]) - float(plan.spec.longitude)) < 1e-9,
        "access": int(r[3]) == int(plan.spec.access_level),
        "creation_date": int(r[4]) == 1,
        "modification_date": int(r[5]) == 1,
        "project_documents": int(r[6]) == 0,
        "project_link_items": int(r[7]) == 0,
    }
    if not all(checks.values()):
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                               data={"checks": checks, "row": r})
    return mw.ImportResult(True, mw.ImportCode.OK, "写后校验通过",
                           data={"checks": checks, "project_id": plan.project_id})


def apply_plan(db: str, plan: ProjectPlan,
               allow_prod: bool = False) -> mw.ImportResult:
    """写库 + 写后校验；校验失败立刻执行 rollback.sql 并把回滚结果写进负载（P2-C，P0-5）。

    与 mup_cfd_import 的 P2-C / mup_synthesis_import 的 S-P2-5 同范式。以前这里直接
    `return _verify(db, plan)`：「已提交又与计划漂移」的校验失败只会留下残留行，
    rollback.sql 落盘却没人执行。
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


def run(spec: ProjectSpec, db: str, apply: bool = False, replace: bool = False,
        out_dir: Optional[Path] = None,
        allow_prod: bool = False, owner_login: Optional[str] = None) -> mw.ImportResult:
    if apply and mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mw.is_prod_db(db) and not mw.apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    work = Path(out_dir or (Path(tempfile.gettempdir()) / "mup_project_import"))
    work.mkdir(parents=True, exist_ok=True)

    planned = build_plan(spec, db, replace=replace, login=owner_login)
    if not planned.ok:
        return planned
    plan: ProjectPlan = planned.data["plan_obj"]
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
    return mw.ImportResult(True, mw.ImportCode.OK, "工程写入并校验通过",
                           data={"plan": plan.to_dict(), "verify": applied.data,
                                 "out_dir": str(work)})


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="数据层新建 MUP 工程项目（dbo.Projects 单行；站点/工况归 mup_site_import）")
    p.add_argument("--name", required=True)
    # ⛔ 0/1/2 与 public/group/private 的对应沿用既有接口约定（Sites.AccessLevel 生产
    # 行实测 0/1）；GUI 下拉只见「私有」，枚举语义待算验轮确认。
    p.add_argument("--access-level", default="public", choices=sorted(mw.ACCESS_LEVELS))
    p.add_argument("--latitude", type=float, default=0.0,
                   help="工程纬度（NOT NULL；GUI 为地图取点，默认值未验证）")
    p.add_argument("--longitude", type=float, default=0.0,
                   help="工程经度（NOT NULL；GUI 为地图取点，默认值未验证）")
    p.add_argument("--db", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--danger-write-prod", action="store_true",
                   help="允许写生产库 MUPLocalDb（需人工授权）")
    p.add_argument("--replace", action="store_true",
                   help="副本库内删除同名工程后重建；该工程若有 ProjectDocuments/"
                        "ProjectLinkItem 从属行则拒绝（CONFLICT，退出码 6），"
                        "需先在 GUI 或其它流程清理这些子行，或改用别的工程名")
    p.add_argument("--owner-login",
                   help="OwnerId/CreatorId 用的 MUP 登录名（多账号库必须给；缺省读 "
                        "MUP_OWNER_LOGIN）")
    p.add_argument("--out-dir")
    p.add_argument("--json", action="store_true")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    spec = ProjectSpec(
        name=args.name, access_level=mw.ACCESS_LEVELS[args.access_level],
        latitude=args.latitude, longitude=args.longitude,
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
