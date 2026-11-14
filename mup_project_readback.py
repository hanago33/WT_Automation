# encoding: utf-8
"""工程数据层只读回读器（P1-7 第一段）：Projects / Sites / Cases 结构化确认。

背景与树形裁定（方案 A，2026-11-14）
------------------------------------
P1-7 清单里 project 数据层缺一个 readback：Excel / Launcher / 验收脚本需要不连
GUI 就能确认「库里的工程/站点/工况到底是什么」。本模块只读回读三张表，不写库。

**Projects 与 Sites 在数据层互相独立**（取证：mup_project_import.py 模块文档
2026-11-06 生产库只读取证——sys.foreign_keys 全扫证明 Projects 只有
ProjectDocuments / ProjectLinkItem 两个下游子表，Sites/Cases/Configurations 没有
任何指向 Projects 的外键，Sites 也没有 Project 列；mup_context_db.py 的 join 链
同证唯一真实父子关系是 Cases.Parent_Id → Sites.Id）。因此本模块**不虚构工程→站点
归属**（方案 A，2026-11-14 会话裁定）：

  · data["projects"][].sites 恒为 []——这不是「该工程下没有站点」，而是库级
    归属不存在；固定标记 data["project_site_relation"] = PROJECT_SITE_RELATION
    让调用方不必猜；
  · 站点与工况是全库清单：data["sites"][].cases 按真实 Parent_Id 嵌套；
  · Parent_Id 不指向任何站点的工况进 data["orphan_cases"]（如实呈现，不静默丢弃）。

设计
----
  · 只读：全部语句是 SELECT；模块不出现 INSERT/UPDATE/DELETE/MERGE/EXEC。
  · 单一 SQL 出口：不新造执行器，全部查询走 `query_rows`（缺省
    `mup_weather_import._query_rows`，可注入同签名 callable 便于测试）。
  · 自由文本列（Name）走 hex 通道（synthesis 侧审 S-P2-3 同款）： CONVERT(varbinary)
    → style 2 hex + DATALENGTH 哨兵，绕开 sqlcmd '|' 分列与 256 显示字符裁剪；
    解码前 `mw.hex_length_reason()` 断言完整性，不符 fail-closed。宽度探测规则
    与 `mw.var_column_width` 一致（上下限常量从 owner 导入，探测经注入通道内联）。
  · 列口径以写者为准：Projects 照 mup_project_import 的 INSERT（Id/Name/Latitude/
    Longitude/CreationDate/ModificationDate/Access；CreatorId/OwnerId 不在回读形状），
    Sites 照 mup_site_import 的 INSERT 取 Id/Name/CenterX/CenterY/Radius，
    Cases 取 Id/Name/Parent_Id（分组用，不出参）/Discriminator。
    数值列转 float/int 保留原始值，不做单位换算；服务端渲染文本不可解析 → fail-closed。
  · identity 与显示分离：Id/Parent_Id 原样保留字符串；Name 经 hex 解码原样返回
    （业务空白、'|'、引号都不动——hex 通道没有行尾填充）。
  · 失败语义：任一阶段（宽度探测/Projects/Sites/Cases）查询或解析失败 →
    ok=False、code=DB_GUARD、message 带阶段与原因，已取得部分留在 data 并
    partial=True（Cases 阶段失败时 sites[].cases 为 [] 是形状占位，不代表无工况）；
    查询成功但无行 → ok=True 空列表，不得当成失败。
  · project_name 非空时按精确名过滤 dbo.Projects（字面量走 `mw._sql_text`，与写者
    查重同口径；匹配行为由服务端排序规则决定）。**只过滤 Projects**：sites 与
    orphan_cases 始终是全库清单（库级无归属可言）。不命中 → ok=True 空列表，
    回读不报 CONFLICT（与写者语义不同）。
  · 不接生产库判断、不写库、无 CLI——本模块只提供这一个函数入口。

返回
----
复用 `mup_weather_import` 的 ImportResult / ImportCode（单一 owner，不新造结果类型）：
  ok=True 时 data = {
    "projects": [{"id","name","latitude","longitude","created","modified","access",
                  "sites": []}],   # 恒空，见树形裁定
    "sites":    [{"id","name","center_x","center_y","radius",
                  "cases": [{"id","name","discriminator"}]}],
    "orphan_cases": [{"id","name","discriminator","parent_id"}],
    "project_site_relation": PROJECT_SITE_RELATION,
    "partial": False,
  }
  ok=False（DB_GUARD）时 data 形状不变、partial=True、issues 带阶段原因。

边界（P1-7 其余两项不在本模块）
--------------------------------
  · GUI「项目」按钮与工程写者接线：未动（本次只做回读）。
  · 刷新/缓存通道：未验证、需要 GUI 证据，本接口只做一次性只读回读。
"""
from __future__ import annotations

from typing import Any, Optional

import mup_weather_import as mw

__all__ = ["read_project_tree", "PROJECT_SITE_RELATION"]

# 关系标记：调用方不得把 projects[].sites==[] 读成「该工程下没有站点」。
PROJECT_SITE_RELATION = "none（Sites 无 Project 列/外键，工程与站点在数据层互相独立）"

# Name 走 hex 通道（synthesis S-P2-3 同款）：N'NULL' 哨兵不可能与真值撞车——
# hex 输出只含 [0-9A-F]，字面量 "NULL" 里的 N/U/L 不是 hex 字符。
_NAME_HEX = ("CASE WHEN {0} IS NULL THEN N'NULL' ELSE CONVERT(nvarchar(max), "
             "CONVERT(varbinary(max), {0}), 2) END")
_NAME_LEN = "CASE WHEN {0} IS NULL THEN -1 ELSE DATALENGTH({0}) END"

_PROBE_SQL = (
    "SELECT ISNULL(MAX(v),0) FROM ("
    "SELECT DATALENGTH(Name) AS v FROM dbo.Projects"
    " UNION ALL SELECT DATALENGTH(Name) FROM dbo.Sites"
    " UNION ALL SELECT DATALENGTH(Name) FROM dbo.Cases) x(v);")

# 列序照写者 INSERT（见模块文档）；token 数供行形状 fail-closed 校验。
_PROJECTS_SQL = ("SELECT Id,{hex},{len},Latitude,Longitude,CreationDate,ModificationDate,Access "
                 "FROM dbo.Projects{where} ORDER BY Id;")
_SITES_SQL = ("SELECT Id,{hex},{len},CenterX,CenterY,Radius "
              "FROM dbo.Sites ORDER BY Id;")
_CASES_SQL = ("SELECT Id,{hex},{len},Parent_Id,Discriminator "
              "FROM dbo.Cases ORDER BY Parent_Id,Id;")
_EXPECTED_TOKENS = {"dbo.Projects": 8, "dbo.Sites": 6, "dbo.Cases": 5}


class _StageError(Exception):
    """阶段失败（查询/行形状/解码/数值解析），消息即失败原因。"""


def _name_selects() -> dict[str, str]:
    return {"hex": _NAME_HEX.format("Name"), "len": _NAME_LEN.format("Name")}


def _probe_width(db: str, query_rows: Any) -> int:
    """问出这批 Name 列最大字节宽，换算 read 通道的 -y 显示宽度。

    规则与 mw.var_column_width 一致（上下限常量从 owner 导入）；探测经注入
    通道内联，是为了让测试可以整通道替换。
    """
    try:
        rows = query_rows(db, _PROBE_SQL)
    except Exception as exc:
        raise _StageError(f"变长列宽度探测失败: {exc}") from None
    if not rows or not rows[0] or not str(rows[0][0]).strip():
        raise _StageError("变长列宽度探测没有返回整数: " + _PROBE_SQL)
    try:
        nbytes = int(str(rows[0][0]).strip())
    except ValueError as exc:
        raise _StageError(f"变长列宽度探测结果不是整数: {rows[0][0]!r}") from exc
    if nbytes < 0:
        raise _StageError(f"变长列宽度探测返回负数 {nbytes}（不是合法长度）")
    needed = 2 * nbytes + 8
    if needed > mw.VAR_READ_MAX_WIDTH:
        raise _StageError(
            f"Name 列最大 {nbytes} 字节，hex 通道需要 {needed} 个显示字符，"
            f"超过 sqlcmd -y 上限 {mw.VAR_READ_MAX_WIDTH}；这条通道读不完整，"
            "必须改走 .NET SqlClient（不要按裁剪值继续）")
    return max(mw.VAR_READ_MIN_WIDTH, needed)


def _read_rows(db: str, sql: str, width: int, query_rows: Any, table: str) -> list[list[str]]:
    try:
        rows = query_rows(db, sql, var_width=width)
    except Exception as exc:
        raise _StageError(f"{table} 查询失败: {exc}") from None
    expected = _EXPECTED_TOKENS[table]
    for row in rows:
        if len(row) != expected:
            raise _StageError(
                f"{table} 行 token 数 {len(row)} ≠ {expected}（渲染异常，fail-closed；"
                "文本列已走 hex 通道，不应出现 '|' 分列错位）")
    return rows


def _decode_name(token: str, table: str) -> Optional[str]:
    if token == "NULL":
        return None
    try:
        return bytes.fromhex(token).decode("utf-16-le")
    except (ValueError, UnicodeDecodeError) as exc:
        raise _StageError(f"{table}.Name hex 解码失败: {exc}") from None


def _number(token: str, label: str, conv: Any = float) -> Any:
    if token == "NULL":
        return None
    try:
        return conv(token)
    except (TypeError, ValueError):
        raise _StageError(f"{label} 不是合法数值: {token!r}") from None


def _token_or_none(token: str) -> Optional[str]:
    return None if token == "NULL" else token


def _fetch_projects(db: str, query_rows: Any, width: int,
                    project_name: Optional[str]) -> list[dict[str, Any]]:
    where = f" WHERE Name={mw._sql_text(project_name)}" if project_name else ""
    sql = _PROJECTS_SQL.format(where=where, **_name_selects())
    out = []
    for row in _read_rows(db, sql, width, query_rows, "dbo.Projects"):
        reason = mw.hex_length_reason(row[1], row[2])
        if reason:
            raise _StageError(f"dbo.Projects.Name 读取不完整: {reason}")
        out.append({
            "id": row[0],
            "name": _decode_name(row[1], "dbo.Projects"),
            "latitude": _number(row[3], "dbo.Projects.Latitude"),
            "longitude": _number(row[4], "dbo.Projects.Longitude"),
            "created": _token_or_none(row[5]),
            "modified": _token_or_none(row[6]),
            "access": _number(row[7], "dbo.Projects.Access", int),
            # 方案 A：库级归属不存在，恒空（见 PROJECT_SITE_RELATION）。
            "sites": [],
        })
    return out


def _fetch_sites(db: str, query_rows: Any, width: int) -> list[dict[str, Any]]:
    sql = _SITES_SQL.format(**_name_selects())
    out = []
    for row in _read_rows(db, sql, width, query_rows, "dbo.Sites"):
        reason = mw.hex_length_reason(row[1], row[2])
        if reason:
            raise _StageError(f"dbo.Sites.Name 读取不完整: {reason}")
        out.append({
            "id": row[0],
            "name": _decode_name(row[1], "dbo.Sites"),
            "center_x": _number(row[3], "dbo.Sites.CenterX"),
            "center_y": _number(row[4], "dbo.Sites.CenterY"),
            "radius": _number(row[5], "dbo.Sites.Radius"),
            # 先占位 [] 保证形状稳定：Cases 阶段失败时也不缺键（partial 标记未知）。
            "cases": [],
        })
    return out


def _fetch_cases(db: str, query_rows: Any, width: int,
                 site_ids: set[str]) -> tuple[dict[str, list], list[dict[str, Any]]]:
    sql = _CASES_SQL.format(**_name_selects())
    cases: dict[str, list] = {}
    orphans: list[dict[str, Any]] = []
    for row in _read_rows(db, sql, width, query_rows, "dbo.Cases"):
        reason = mw.hex_length_reason(row[1], row[2])
        if reason:
            raise _StageError(f"dbo.Cases.Name 读取不完整: {reason}")
        parent_id = _token_or_none(row[3])
        case = {
            "id": row[0],
            "name": _decode_name(row[1], "dbo.Cases"),
            "discriminator": _token_or_none(row[4]),
        }
        if parent_id in site_ids:
            cases.setdefault(parent_id, []).append(case)
        else:
            # Parent_Id 指向不存在/已删站点：如实进 orphan_cases，不静默丢弃。
            orphans.append({**case, "parent_id": parent_id})
    return cases, orphans


def read_project_tree(db: str, project_name: Optional[str] = None,
                      query_rows: Any = None) -> mw.ImportResult:
    """只读回读 Projects → Sites → Cases（树形裁定见模块文档，方案 A）。

    db 是目标库名（与写者同约定，由调用方保证只读场景）。query_rows 缺省
    mw._query_rows，注入时须与它同签名（至少接受 var_width 关键字）。
    """
    if query_rows is None:
        query_rows = mw._query_rows
    data: dict[str, Any] = {
        "projects": [], "sites": [], "orphan_cases": [],
        "project_site_relation": PROJECT_SITE_RELATION, "partial": False,
    }
    issues: list[mw.ImportIssue] = []

    def failed(stage: str, reason: str, extra: str = "") -> mw.ImportResult:
        data["partial"] = True
        issues.append(mw.ImportIssue(mw.ImportCode.DB_GUARD, f"{stage} 阶段回读失败: {reason}{extra}"))
        return mw.ImportResult(
            False, mw.ImportCode.DB_GUARD,
            f"{stage} 阶段回读失败: {reason}{extra}；已取得部分见 data（partial=True）",
            data=data, issues=issues)

    try:
        width = _probe_width(db, query_rows)
    except Exception as exc:
        return failed("宽度探测", str(exc))

    try:
        data["projects"] = _fetch_projects(db, query_rows, width, project_name)
    except Exception as exc:
        return failed("Projects", str(exc))

    try:
        data["sites"] = _fetch_sites(db, query_rows, width)
    except Exception as exc:
        return failed("Sites", str(exc), f"（已保留 {len(data['projects'])} 工程）")

    try:
        cases, orphans = _fetch_cases(db, query_rows, width,
                                      {s["id"] for s in data["sites"]})
    except Exception as exc:
        return failed("Cases", str(exc),
                      f"（已保留 {len(data['projects'])} 工程、{len(data['sites'])} 站点；"
                      "sites[].cases 为 [] 是占位，不代表无工况）")

    data["orphan_cases"] = orphans
    for site in data["sites"]:
        if site["id"] in cases:
            site["cases"] = cases[site["id"]]
    n_cases = sum(len(s["cases"]) for s in data["sites"])
    message = f"回读完成：{len(data['projects'])} 工程 / {len(data['sites'])} 站点 / {n_cases} 工况"
    if orphans:
        message += f"；另有 {len(orphans)} 工况未归属到任何站点（orphan_cases）"
    return mw.ImportResult(True, mw.ImportCode.OK, message, data=data)
