# encoding: utf-8
"""修复历史库里缺 CFDOutputs/PostCFDOutputs 占位行的 CFD 对象（独立小工具）。

背景
----
`mup_cfd_import` 自 `84f6698` 起保证**新建** CFD 容器在同一事务里带 1+1 占位行
（CFDOutputs + PostCFDOutputs，ExecutionStatus=0=Unknown，其余结果列全 NULL）。
但历史库里仍有缺行对象：例如副本 `MUPLocalDb_gui9_verify` 的 `ExcelP0样例站` 有
2 个 CFD 缺 `CFDOutputs`/`PostCFDOutputs` 行 —— MUP 实体构造函数创建任一 CFD 容器
时硬编码带这两行，缺行会让 CFD 页面加载对 `Outputs.ExecutionStatus` 的无防护读取
NRE：列表全空（弹窗归因 UNKNOWN，见 99_synthesis/2026-11-08-cfd-ui-recon-zcode.md）。

本工具按对象补占位行：**不复用、不改 `mup_cfd_import` 的写路径**，自己拼 INSERT，
但列顺序 / NULL 集合 / 事务形状与 `mup_cfd_import._outputs_sql` 保持一致（单测用
`_outputs_sql` 作字节级形状 oracle）。

CLI 契约
--------
    python tools/repair_cfd_placeholder_rows.py --db <副本库> [--site <站点名>] \
        [--apply] [--json] [--out-dir <dir>]

行为
----
1. 默认 dry-run：只读扫描并输出修复计划，不写库。
2. `--apply` 白名单：库名必须过 `mup_weather_import.apply_ok`（*_verify / *_test /
   *_sandbox）；生产库（MUPLocalDb，含大小写变体）直接拒绝，且拒绝发生在任何
   读库之前（fail-fast，生产库零接触）。库名标识符校验沿用
   `mup_cfd_import._check_db_name`（import 复用，不复制）。
3. 扫描：`dbo.CFD` 左连接两张占位表，COUNT(DISTINCT) 数每表行数；`--site` 限定到
   站点子树（dbo.Cases.Parent_Id=站点，ComputationObject.Parent_Id=Case）；
   站点选择器走 `mw._sql_name_or_id` 既有解析通道（中文用 hex，防 GBK stdin 改写）。
   不带 --site 时全库扫描，逐对象标注归属站点（无 ComputationObject 关联的孤儿
   CFD 行 site=""）。
4. 分类（fail-closed）：
   - `missing`：该表 0 行 → 生成 1 条 INSERT（新 GUID、ExecutionStatus=0、
     除 CFD_Id 外全部结果列 NULL）。
   - `ambiguous`：该表 >1 行，或既有行 ExecutionStatus≠0（NULL 也按非 0 处理，
     ISNULL(-1) 收口），或既有行任一结果列非 NULL → 不生成 INSERT，只报告，
     交人工判断。
   - 恰 1 行且 status=0 且结果列全 NULL → 已是干净占位行，不动（幂等的关键）。
   - 两次查询之间行数变化 / 统计缺失 → 整体中止（DB_GUARD），绝不带可疑计数继续。
5. apply：所有 INSERT 放进一个事务（SET XACT_ABORT ON）；写后逐对象复核
   「恰 1 行 + ExecutionStatus=0 + 结果列全 NULL」（NULL 判定在库内用 SUM(CASE)
   聚合完成，不依赖读通道的 NULL 显示形状）；任一失败执行 rollback.sql 整批撤销
   （按本次生成的行 Id 删除，不碰他行）。
6. 输出 JSON（--json）：ok / mode / db / scanned / missing / ambiguous / plan /
   out_dir；条目至少带 cfd_id、site、缺哪张表（missing_tables）。
7. 幂等：修复后再次 dry-run 必须报 0 缺行（干净占位行不再进 missing）。

红线
----
  · 不写生产库；--apply 只允许白名单副本库。
  · 只 INSERT 缺失的占位行；不 UPDATE / DELETE 既有行；不写 CFDInputFiles /
    CFDResultFiles / Files，不写计算结果（ExecutionStatus 1/2、摘要、时长、
    ErrorCode 是真实计算的产物，伪造会让 GUI 把「没算过」显示成「算完了」）。
  · 站点归属列只读；scan 结果里的 site 名来自 dbo.Sites.Name 原样读回 —— 含 `|`
    的站点名会破坏读通道列切分（既有读取面同样的已接受限制，见
    mup_weather_import._query_rows）。

UNKNOWN
-------
  · 补行后 GUI 页面显示恢复未实测（红线不触 GUI/HASP）；本工具只保证数据层
    不变量成立。
  · 站点归属多行（一个 CFD 关联多个计算对象/站点）用 ";" 连接显示，语义未考证。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import mup_cfd_import  # noqa: E402  （只复用 _check_db_name；写路径不借道）
import mup_weather_import as mw  # noqa: E402

__all__ = ["build_repair_plan", "apply_repair", "run", "main",
           "CFDOUT_TABLE", "POST_TABLE", "CFDOUT_NULL_COLUMNS", "POST_NULL_COLUMNS"]

# 占位表与「结果列」集合：与 mup_cfd_import._outputs_sql 的列序/NULL 集合同构
# （CFDOutputs 结果列 8 个、PostCFDOutputs 结果列 5 个，单测用 _outputs_sql 锁形状）。
CFDOUT_TABLE = "CFDOutputs"
POST_TABLE = "PostCFDOutputs"
CFDOUT_NULL_COLUMNS = ("Mesh", "Convergence", "Date", "Hour_Start", "Global_Duration",
                       "Computation_Duration", "ErrorCode", "AutoConvergenceStep")
POST_NULL_COLUMNS = ("Date", "Hour_Start", "Global_Duration",
                     "Computation_Duration", "ErrorCode")

_IN_CHUNK = 500  # IN () 字面量分块：避免大库上超长批次


class _SiteNotFound(Exception):
    pass


class _SiteAmbiguous(Exception):
    pass


def _int(value: object) -> int:
    """sqlcmd 读回的整数收口：非整数形状一律抛错（fail-closed，不猜 0）。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError("读通道返回的不是整数: %r" % (value,)) from exc


def _chunks(items: list, size: int = _IN_CHUNK):
    for i in range(0, len(items), size):
        yield items[i:i + size]


# --- 只读扫描 ---------------------------------------------------------------
def _scan_counts(db: str, site_id: str) -> list[dict]:
    """CFD 左连接两张占位表，数每表行数（可按站点子树过滤）。

    站点子树 = dbo.Cases.Parent_Id=站点 → ComputationObject.Parent_Id=Case；
    Atlas 是 CFD 的 TPT 子类（DASAtlasDataContainer），构造函数同样带占位行，
    所以不按 Discriminator 过滤，一并扫描并在条目里保留 Discriminator。
    """
    sql = ("SELECT c.Id, c.Discriminator, COUNT(DISTINCT o.Id), COUNT(DISTINCT p.Id) "
           "FROM dbo.CFD c "
           "LEFT JOIN dbo.CFDOutputs o ON o.CFD_Id=c.Id "
           "LEFT JOIN dbo.PostCFDOutputs p ON p.CFD_Id=c.Id")
    if site_id:
        sql += (" WHERE c.Id IN (SELECT co.CFD_Id FROM dbo.ComputationObject co "
                "JOIN dbo.Cases cs ON cs.Id=co.Parent_Id "
                "WHERE cs.Parent_Id=" + mw._sql_literal(site_id) + ")")
    sql += " GROUP BY c.Id, c.Discriminator ORDER BY c.Id;"
    out = []
    for row in mw._query_rows(db, sql):
        if len(row) != 4:
            raise RuntimeError("扫描行不是 4 列（Id/Discriminator/两表计数）: %r" % (row,))
        out.append({"cfd_id": row[0], "discriminator": row[1],
                    "outputs_count": _int(row[2]), "post_count": _int(row[3])})
    return out


def _table_stats(db: str, table: str, null_columns: tuple,
                 cfd_ids: list[str]) -> dict[str, dict]:
    """逐 CFD 聚合既有行的「健康度」：行数 / ExecutionStatus≠0 行数 / 各结果列非 NULL 行数。

    NULL 判定全部在库内用 SUM(CASE) 完成 —— 读通道只回计数（纯 ASCII 整数），
    不依赖 sqlcmd 对 NULL 的显示形状（既有 _verify 的 ISNULL 包装同思路）。
    ExecutionStatus 用 ISNULL(…,-1) 收口：NULL 不是合法占位行状态，按非 0 处理。
    """
    sums = ", ".join("SUM(CASE WHEN %s IS NOT NULL THEN 1 ELSE 0 END)" % col
                     for col in null_columns)
    out: dict[str, dict] = {}
    for chunk in _chunks(cfd_ids):
        sql = ("SELECT CFD_Id, COUNT(*), "
               "SUM(CASE WHEN ISNULL(ExecutionStatus,-1)<>0 THEN 1 ELSE 0 END), "
               + sums + " FROM dbo." + table
               + " WHERE CFD_Id IN (" + ",".join(mw._sql_literal(i) for i in chunk) + ") "
               + "GROUP BY CFD_Id ORDER BY CFD_Id;")
        for row in mw._query_rows(db, sql):
            if len(row) != 3 + len(null_columns):
                raise RuntimeError("%s 统计行不是 %d 列: %r" % (table, 3 + len(null_columns), row))
            out[row[0]] = {"count": _int(row[1]), "bad_status": _int(row[2]),
                           "nonnull": [_int(v) for v in row[3:]]}
    return out


def _resolve_site(db: str, selector: str) -> tuple[str, str]:
    """站点选择器 → (Id, Name)，走 mw._sql_name_or_id 既有解析通道。

    0 行 / 多行都 fail-closed（同名站点在库里合法，多行必须显式用 Id）。
    """
    rows = mw._query_rows(db, "SELECT Id, Name FROM dbo.Sites WHERE "
                          + mw._sql_name_or_id("Name", "Id", selector) + ";")
    if not rows:
        raise _SiteNotFound("站点不存在: " + str(selector))
    if len(rows) > 1:
        raise _SiteAmbiguous("站点选择器 %s 命中 %d 行，请用 Sites.Id（同名站点在库里是合法的）"
                             % (selector, len(rows)))
    row = rows[0]
    if len(row) != 2:
        raise RuntimeError("站点行不是 2 列（Id/Name）: %r" % (row,))
    return row[0], row[1]


def _site_attribution(db: str, cfd_ids: list[str]) -> dict[str, dict]:
    """CFD → 站点归属（ComputationObject.Parent_Id=Case → Cases.Parent_Id=Site）。

    一个 CFD 关联多个计算对象/站点时去重后用 ";" 连接（语义未考证，仅标注）。
    """
    out: dict[str, dict] = {}
    for chunk in _chunks(cfd_ids):
        sql = ("SELECT co.CFD_Id, ISNULL(s.Id,''), ISNULL(s.Name,'') "
               "FROM dbo.ComputationObject co "
               "JOIN dbo.Cases cs ON cs.Id=co.Parent_Id "
               "JOIN dbo.Sites s ON s.Id=cs.Parent_Id "
               "WHERE co.CFD_Id IN (" + ",".join(mw._sql_literal(i) for i in chunk) + ") "
               "ORDER BY co.CFD_Id;")
        for row in mw._query_rows(db, sql):
            if len(row) != 3:
                raise RuntimeError("归属行不是 3 列（CFD_Id/站点Id/站点名）: %r" % (row,))
            entry = out.setdefault(row[0], {"ids": [], "names": []})
            if row[1] and row[1] not in entry["ids"]:
                entry["ids"].append(row[1])
                entry["names"].append(row[2])
    return out


# --- INSERT / 事务 ----------------------------------------------------------
def _insert_statements(cfd_id: str, tables: list[str]) -> list[dict]:
    """缺哪张表就只补哪张表的 1 条 INSERT（形状与 mup_cfd_import._outputs_sql 一致）。"""
    lit = mw._sql_literal
    items = []
    if CFDOUT_TABLE in tables:
        row_id = str(uuid.uuid4())
        items.append({
            "cfd_id": cfd_id, "table": CFDOUT_TABLE, "row_id": row_id,
            "sql": ("INSERT INTO dbo.CFDOutputs (Id,Mesh,Convergence,ExecutionStatus,Date,Hour_Start,"
                    "Global_Duration,Computation_Duration,ErrorCode,CFD_Id,AutoConvergenceStep) VALUES ("
                    + lit(row_id) + ",NULL,NULL,0,NULL,NULL,NULL,NULL,NULL,"
                    + lit(cfd_id) + ",NULL);"),
        })
    if POST_TABLE in tables:
        row_id = str(uuid.uuid4())
        items.append({
            "cfd_id": cfd_id, "table": POST_TABLE, "row_id": row_id,
            "sql": ("INSERT INTO dbo.PostCFDOutputs (Id,ExecutionStatus,Date,Hour_Start,Global_Duration,"
                    "Computation_Duration,ErrorCode,CFD_Id) VALUES ("
                    + lit(row_id) + ",0,NULL,NULL,NULL,NULL,NULL," + lit(cfd_id) + ");"),
        })
    return items


def _rollback_statements(inserts: list[dict]) -> list[str]:
    """按本次生成的行 Id 删除（只删自己刚写的行，不碰任何既有行）。"""
    by_table: dict[str, list[str]] = {}
    for item in inserts:
        by_table.setdefault(item["table"], []).append(item["row_id"])
    stmts = []
    for table in (CFDOUT_TABLE, POST_TABLE):
        if by_table.get(table):
            stmts.append("DELETE FROM dbo." + table + " WHERE Id IN ("
                         + ",".join(mw._sql_literal(i) for i in by_table[table]) + ");")
    return stmts


def _batch(stmts: list[str]) -> str:
    return ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
            + chr(10).join(stmts) + chr(10) + "COMMIT;" + chr(10))


def _ensure_out_dir(out_dir: Optional[Path]) -> Path:
    if out_dir:
        path = Path(out_dir)
    else:
        path = (Path(tempfile.gettempdir()) / "repair_cfd_placeholder_rows"
                / ("%d-%s" % (os.getpid(), uuid.uuid4().hex[:8])))
    path.mkdir(parents=True, exist_ok=True)
    return path


# --- 计划 -------------------------------------------------------------------
def build_repair_plan(db: str, site: str = "",
                      out_dir: Optional[Path] = None) -> mw.ImportResult:
    """只读扫描 + 分类 + 生成 INSERT 计划（不写库；产物 SQL 落 out_dir）。"""
    site_name = ""
    site_id = ""
    if str(site or "").strip():
        try:
            site_id, site_name = _resolve_site(db, str(site).strip())
        except _SiteNotFound as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
        except _SiteAmbiguous as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
        except Exception as exc:  # noqa: BLE001 - 读通道失败必须折成清晰错误
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "无法读取目标库: " + str(exc))
    try:
        counts = _scan_counts(db, site_id)
        ids_with_out = [item["cfd_id"] for item in counts if item["outputs_count"] > 0]
        ids_with_post = [item["cfd_id"] for item in counts if item["post_count"] > 0]
        all_ids = [item["cfd_id"] for item in counts]
        out_stats = (_table_stats(db, CFDOUT_TABLE, CFDOUT_NULL_COLUMNS, ids_with_out)
                     if ids_with_out else {})
        post_stats = (_table_stats(db, POST_TABLE, POST_NULL_COLUMNS, ids_with_post)
                      if ids_with_post else {})
        attribution = _site_attribution(db, all_ids) if all_ids else {}
    except Exception as exc:  # noqa: BLE001
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "扫描 CFD 对象失败: " + str(exc))

    missing_entries: list[dict] = []
    ambiguous_entries: list[dict] = []
    try:
        for item in counts:
            cfd_id = item["cfd_id"]
            attr = attribution.get(cfd_id, {"ids": [], "names": []})
            base = {"cfd_id": cfd_id, "discriminator": item["discriminator"],
                    "site": ";".join(attr["names"]), "site_id": ";".join(attr["ids"])}
            missing_tables: list[str] = []
            ambiguous_map: dict[str, list[str]] = {}
            for table, cnt, stats in (
                    (CFDOUT_TABLE, item["outputs_count"], out_stats.get(cfd_id)),
                    (POST_TABLE, item["post_count"], post_stats.get(cfd_id))):
                null_cols = (CFDOUT_NULL_COLUMNS if table == CFDOUT_TABLE
                             else POST_NULL_COLUMNS)
                if cnt == 0:
                    if stats is not None:
                        raise RuntimeError("行数在两次查询之间变化（并发写？）: %s %s"
                                           % (cfd_id, table))
                    missing_tables.append(table)
                    continue
                if stats is None or stats["count"] != cnt:
                    raise RuntimeError("统计与扫描计数不一致: %s %s（fail-closed，不带可疑计数继续）"
                                       % (cfd_id, table))
                reasons = []
                if stats["count"] > 1:
                    reasons.append("该表有 %d 行（>1）" % stats["count"])
                if stats["bad_status"] > 0:
                    reasons.append("%d 行 ExecutionStatus≠0（占位行必须=0，NULL 也按非 0 处理）"
                                   % stats["bad_status"])
                bad_cols = [col for col, n in zip(null_cols, stats["nonnull"]) if n > 0]
                if bad_cols:
                    reasons.append("既有行结果列非 NULL: " + ", ".join(bad_cols))
                if reasons:
                    ambiguous_map[table] = reasons
                # else：恰 1 行且是干净占位行 → 不动（修复后再次 dry-run 报 0 缺行的关键）
            if missing_tables:
                missing_entries.append({**base, "missing_tables": missing_tables})
            if ambiguous_map:
                ambiguous_entries.append({**base, "ambiguous_tables": ambiguous_map})
    except Exception as exc:  # noqa: BLE001
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "扫描统计不一致: " + str(exc))

    inserts: list[dict] = []
    for entry in missing_entries:
        inserts.extend(_insert_statements(entry["cfd_id"], entry["missing_tables"]))
    apply_sql = _batch([i["sql"] for i in inserts]) if inserts else ""
    rollback_sql = _batch(_rollback_statements(inserts)) if inserts else ""
    out_path = _ensure_out_dir(out_dir)
    (out_path / "apply.sql").write_text(
        apply_sql or "-- 无需修复：没有缺行对象\n", encoding="utf-8")
    (out_path / "rollback.sql").write_text(
        rollback_sql or "-- 无需修复：没有可回滚的行\n", encoding="utf-8")
    plan = {"insert_count": len(inserts),
            "touched_cfds": sorted({i["cfd_id"] for i in inserts}),
            "inserts": inserts,
            "apply_sql": apply_sql, "rollback_sql": rollback_sql,
            "apply_sql_path": str(out_path / "apply.sql"),
            "rollback_sql_path": str(out_path / "rollback.sql")}
    data = {"scanned": len(counts), "missing": missing_entries,
            "ambiguous": ambiguous_entries, "plan": plan,
            "out_dir": str(out_path), "site": site_name or ""}
    return mw.ImportResult(True, mw.ImportCode.OK,
                           "扫描完成：%d 个 CFD 对象，缺行 %d 个（计划 %d 条 INSERT），歧义 %d 个"
                           % (len(counts), len(missing_entries), len(inserts), len(ambiguous_entries)),
                           data=data)


# --- 写后复核 + apply -------------------------------------------------------
def _post_verify(db: str, plan: dict) -> mw.ImportResult:
    """逐对象复核「恰 1 行 + ExecutionStatus=0 + 结果列全 NULL」（任务口径 5）。"""
    by_table: dict[str, list[str]] = {}
    for item in plan["inserts"]:
        by_table.setdefault(item["table"], []).append(item["cfd_id"])
    prefix_of = {CFDOUT_TABLE: "outputs", POST_TABLE: "post"}
    nulls_of = {CFDOUT_TABLE: CFDOUT_NULL_COLUMNS, POST_TABLE: POST_NULL_COLUMNS}
    checks: dict[str, bool] = {}
    for table in sorted(by_table):
        try:
            stats = _table_stats(db, table, nulls_of[table], by_table[table])
        except Exception as exc:  # noqa: BLE001
            return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                   "写后复核查询失败: " + str(exc))
        for cfd_id in by_table[table]:
            tag = cfd_id[:8]
            row = stats.get(cfd_id)
            checks[prefix_of[table] + "_count_" + tag] = bool(row) and row["count"] == 1
            if not row or row["count"] != 1:
                continue
            checks[prefix_of[table] + "_status_" + tag] = row["bad_status"] == 0
            for col, n in zip(nulls_of[table], row["nonnull"]):
                checks[prefix_of[table] + "_" + col + "_" + tag] = n == 0
    if not all(checks.values()):
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后复核不一致（应恰 1 行 + ExecutionStatus=0 + 结果列全 NULL）",
                               data={"checks": checks})
    return mw.ImportResult(True, mw.ImportCode.OK, "写后复核通过",
                           data={"checks": checks, "objects": len(plan["inserts"])})


def apply_repair(db: str, plan: dict) -> mw.ImportResult:
    """单事务写库 + 写后复核；复核失败自动执行 rollback.sql（P2-C 范式，与 mup_cfd_import 同构）。"""
    ok, out, err = mw._run_sql(db, plan["apply_sql"], timeout=180)
    if not ok:
        return mw.ImportResult(False, mw.ImportCode.DB_WRITE,
                               "写库失败: " + (err or out))
    verified = _post_verify(db, plan)
    if not verified.ok:
        rb_ok, rb_out, rb_err = mw._run_sql(db, plan["rollback_sql"], timeout=180)
        data = dict(verified.data or {})
        data["rollback"] = {"executed": True, "ok": bool(rb_ok),
                            "output": (rb_out or "")[-2000:], "error": rb_err}
        data["verify_message"] = verified.message
        detail = "（%s）" % verified.message if verified.message else ""
        if rb_ok:
            return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                   "写后复核失败%s，已自动回滚" % detail, data=data)
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后复核失败%s且自动回滚失败（需人工介入）" % detail, data=data)
    return verified


def _write_plan_json(result: mw.ImportResult, mode: str, db: str, data: dict) -> None:
    """把 JSON 负载落成产物 plan.json（run 层统一写，CLI 与编程调用共用同一份证据）。"""
    out_dir_text = str(data.get("out_dir") or "")
    if not out_dir_text or not Path(out_dir_text).is_dir():
        return
    payload = _payload(result, mode=mode, db=db)
    (Path(out_dir_text) / "plan.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def run(db: str, site: str = "", apply: bool = False,
        out_dir: Optional[Path] = None) -> mw.ImportResult:
    """CLI 主入口：dry-run 默认；--apply 先过白名单（生产库在触库前就拒绝），再扫描+写。"""
    checked = mup_cfd_import._check_db_name(db)
    if not checked.ok:
        return checked
    if apply:
        # fail-fast：生产库/非白名单在任何读库动作之前就拒绝（生产库零接触）。
        if mw.is_prod_db(db):
            return mw.ImportResult(
                False, mw.ImportCode.DB_GUARD,
                "拒绝写生产库 %s：--apply 只允许白名单副本库（*_verify / *_test / *_sandbox）" % db)
        if not mw.apply_ok(db):
            return mw.ImportResult(
                False, mw.ImportCode.DB_GUARD,
                "目标库不在允许列表: %s；--apply 只允许 *_verify / *_test / *_sandbox 副本库" % db)
    planned = build_repair_plan(db, site=site, out_dir=out_dir)
    if not planned.ok:
        return planned
    data = planned.data
    mode = "apply" if apply else "dry-run"
    if not apply:
        result = mw.ImportResult(True, mw.ImportCode.OK,
                                 "dry-run 完成（未写库）：" + planned.message, data=data)
        _write_plan_json(result, mode, db, data)
        return result
    plan = data["plan"]
    if not plan["insert_count"]:
        result = mw.ImportResult(True, mw.ImportCode.OK,
                                 "没有缺行对象，未执行任何写入（幂等）", data=data)
        _write_plan_json(result, mode, db, data)
        return result
    applied = apply_repair(db, plan)
    data["verify"] = {"ok": applied.ok, "code": applied.code, "message": applied.message,
                      **(applied.data or {})}
    if not applied.ok:
        result = mw.ImportResult(False, applied.code, applied.message, data=data)
    else:
        result = mw.ImportResult(True, mw.ImportCode.OK,
                                 "修复完成并通过写后复核：%d 条 INSERT（%d 个 CFD 对象）"
                                 % (plan["insert_count"], len(plan["touched_cfds"])), data=data)
    _write_plan_json(result, mode, db, data)
    return result


# --- CLI --------------------------------------------------------------------
def _payload(result: mw.ImportResult, mode: str, db: str) -> dict:
    """任务口径的 JSON 负载：ok/mode/db/scanned/missing/ambiguous/plan/out_dir 全键齐备。"""
    data = result.data or {}
    payload = {"ok": bool(result.ok), "mode": mode, "db": str(db),
               "scanned": data.get("scanned", 0),
               "missing": data.get("missing", []),
               "ambiguous": data.get("ambiguous", []),
               "plan": data.get("plan"),
               "out_dir": data.get("out_dir", "")}
    if result.ok:
        payload["message"] = result.message
        if "verify" in data:
            payload["verify"] = data["verify"]
    else:
        payload["code"] = result.code
        payload["message"] = result.message
        payload["issues"] = [i.to_dict() for i in result.issues]
    return payload


def _render_human(payload: dict) -> None:
    print("目标库: %s    模式: %s" % (payload["db"], payload["mode"]))
    if not payload["ok"]:
        print("[失败] code=%s  %s" % (payload.get("code"), payload["message"]))
        return
    plan = payload["plan"] or {}
    print("扫描 CFD 对象: %d" % payload["scanned"])
    print("缺行对象: %d → 计划 INSERT %d 条" % (len(payload["missing"]), plan.get("insert_count", 0)))
    for entry in payload["missing"]:
        print("  - %s  site=%s  缺: %s" % (entry["cfd_id"], entry["site"] or "(无归属)",
                                           ",".join(entry["missing_tables"])))
    print("歧义对象: %d（不生成 INSERT，人工判断）" % len(payload["ambiguous"]))
    for entry in payload["ambiguous"]:
        for table, reasons in entry["ambiguous_tables"].items():
            print("  - %s  site=%s  %s: %s" % (entry["cfd_id"], entry["site"] or "(无归属)",
                                               table, "；".join(reasons)))
    print("产物目录: %s（apply.sql / rollback.sql / plan.json）" % payload["out_dir"])
    if payload["mode"] == "apply":
        verify = payload.get("verify") or {}
        print("写后复核: %s" % ("通过（%d 条 INSERT）" % verify.get("objects", 0)
                                if verify.get("ok") else "见 JSON/负载明细"))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="修复历史库里缺 CFDOutputs/PostCFDOutputs 占位行的 CFD 对象（默认 dry-run）",
        epilog="写库只允许白名单副本库（*_verify / *_test / *_sandbox）；生产库 --apply 直接拒绝。")
    parser.add_argument("--db", required=True, help="目标库名（副本库如 MUPLocalDb_gui9_verify）")
    parser.add_argument("--site", default="", help="限定到站点子树（站点名或 Sites.Id；缺省全库扫描）")
    parser.add_argument("--apply", action="store_true", help="执行写入（缺省 dry-run 只读）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 负载")
    parser.add_argument("--out-dir", default="", help="计划/回滚脚本产物目录（缺省系统临时目录下新建）")
    args = parser.parse_args(argv)
    try:
        result = run(db=args.db, site=args.site, apply=args.apply,
                     out_dir=Path(args.out_dir) if args.out_dir else None)
    except Exception as exc:  # noqa: BLE001 - CLI 边界兜底：任何异常折成清晰错误，不抛 traceback
        result = mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                 "未预期的错误（已折成清晰错误）: %s: %s"
                                 % (type(exc).__name__, exc))
    payload = _payload(result, mode="apply" if args.apply else "dry-run", db=args.db)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _render_human(payload)
    return result.exit_code()


if __name__ == "__main__":
    sys.exit(main())
