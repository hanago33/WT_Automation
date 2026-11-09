# encoding: utf-8
"""修复历史库里缺 WROutputs/WRAWTType 占位态的综合对象（独立小工具）。

背景
----
DEMO 站点（site 323235aa-bc89-45cd-9c3a-6757e3a1f469，Case ea368c7f-9810-487d-be4c-bbcc9339c83e）
的综合6（WRAAnalysis.Id = ee4910f9-f3cc-4184-94a5-f678cec77275，SynthesisNumber=6）
在 GUI 里永久停在「载入」。
根因（mup_synthesis_import.py:225-236 注释已载明，并经实库核对）：
1. dbo.WROutputs 少 1 行 → MUP 列表载入时 LEFT OUTER JOIN 得到 NULL，
   Outputs.ExecutionStatus 强转非空枚举 ProcessStatusEnum 抛异常 → UI 永久「载入」。
2. dbo.WRAWTType 也少 1 行：综合6 的 6 个 MTDWRAAnalysisWTConfiguration 元素
   WindTurbineType_Id 全部指向综合5 的 WTT d997c0c6-0f86-4f08-9d7c-9d2932921cdf
   （跨综合共享快照行，属性面板无法按所属综合载入机型）。

本工具扫描库内所有 dbo.WRAAnalysis，把缺占位态的综合对象修成与「新建综合」一致的未计算态：
1. 缺 WROutputs → 补 1 行：ExecutionStatus=0，Date/Hour_Start/Global_Duration/
   Computation_Duration/ErrorCode 全 SQL NULL，WRAnalysis_Id 指向该综合。
2. 缺 WRAWTType 且本综合元素引用别的综合的 WTT → 从该源 WTT 深拷贝整套快照子树，
   归属本综合，并把本综合元素的 WindTurbineType_Id 改指新 WTT。

CLI 契约
--------
    python tools/repair_synthesis_placeholder_rows.py --db <副本库> \
        [--synthesis <Id|综合N>] [--apply] [--json] [--out-dir <dir>]

行为
----
1. 默认 dry-run：只读扫描并输出修复计划，不写库。
2. --apply 白名单：库名必须过 mup_weather_import.apply_ok（*_verify / *_test /
   *_sandbox）；生产库（MUPLocalDb，含大小写变体）直接拒绝，且拒绝发生在任何
   读库动作之前（fail-fast，生产库零接触）。库名标识符校验沿用
   mup_cfd_import._check_db_name。
3. 扫描：dbo.WRAAnalysis 左连接 WROutputs 与 WRAWTType，数每表行数；
   --synthesis 限定到单个综合对象（按 Id 或按名称或按序号）。
4. 分类（fail-closed）：
   - outputs_n == 0 → 计划补 outputs（outputs_missing）。
   - outputs_n > 1 → ambiguous（不修）。
   - wtt_n == 0：
     * refs 恰好 1 个、存在、且属于别的综合 → 计划深拷贝该 WTT（wtt_foreign）。
     * refs 为空 / 多个 / 指向不存在 → ambiguous（不修）。
   - wtt_n >= 1 且所有非空 ref 都属于本综合 → 无需修 WTT。
   - wtt_n >= 1 但存在 foreign ref → ambiguous（不修，人工判断）。
   - 两项都无需修 → clean。
   - 扫描与统计之间计数漂移 → 整体中止（DB_GUARD），绝不带可疑计数继续。
5. apply：单事务（SET XACT_ABORT ON）；写后逐对象复核
   「outputs 恰 1 行 + ExecutionStatus=0 + 结果列全 NULL；WTT 恰 1 行且归属本综合；
   子树 4 条快照行存在；元素无 foreign 引用」；任一失败自动执行 rollback.sql
   整批撤销。
6. 输出 JSON（--json）：ok / mode / db / scanned / clean / repairable / ambiguous /
   plan / verify 全键齐备。
7. 幂等：修复后再次 dry-run 报 0 需修复对象。

红线
----
  · 不写生产库；--apply 只允许白名单副本库。
  · 只修缺行或跨综合引用的占位态；不写计算结果。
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

import mup_cfd_import  # noqa: E402
import mup_weather_import as mw  # noqa: E402
from mup_synthesis_import import (  # noqa: E402
    T_ELEMENTS,
    T_OUTPUTS,
    T_WRAWTYPE,
    T_WTTYPE_CERT,
    T_WTTYPE_CURVE,
    T_WTTYPE_CURVECOLL,
    T_WTTYPE_DESIGN,
    _copy_curves,
    _copy_wt_row,
)

__all__ = [
    "OUTPUTS_NULL_COLUMNS",
    "REQUIRED_TABLE_SCHEMAS",
    "apply_repair",
    "build_repair_plan",
    "main",
    "run",
]

OUTPUTS_NULL_COLUMNS = (
    "Date",
    "Hour_Start",
    "Global_Duration",
    "Computation_Duration",
    "ErrorCode",
)

REQUIRED_TABLE_SCHEMAS = (
    ("WROutputs", T_OUTPUTS),
    ("WRAWTType", T_WRAWTYPE),
    ("WRAAnalysisElements", T_ELEMENTS),
    ("WTTypeCertification", T_WTTYPE_CERT),
    ("WTTypeDesign", T_WTTYPE_DESIGN),
    ("WTTypeCurveCollection", T_WTTYPE_CURVECOLL),
    ("WTTypeCurve", T_WTTYPE_CURVE),
)

_IN_CHUNK = 500


class _SynthesisNotFound(Exception):
    pass


class _SynthesisAmbiguous(Exception):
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


def _check_columns(db: str, table: str, expected: dict[str, str]) -> None:
    """sys.columns 校验：目标表列集合严格全等（fail-closed，防版本漂移）。"""
    sql = ("SELECT c.name, ty.name FROM sys.columns c "
           "JOIN sys.types ty ON ty.user_type_id=c.user_type_id "
           "JOIN sys.tables t ON t.object_id=c.object_id "
           "JOIN sys.schemas s ON s.schema_id=t.schema_id "
           f"WHERE s.name='dbo' AND t.name={mw._sql_literal(table)} "
           "ORDER BY c.column_id;")
    rows = mw._query_rows(db, sql)
    actual = {r[0]: r[1] for r in rows}
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    if missing or extra:
        raise LookupError(
            f"表 {table} 列与期望不一致（MUP 版本变化？fail-closed）: "
            f"缺少={missing} 多出={extra}")


def _resolve_synthesis(db: str, selector: str) -> tuple[str, str]:
    """综合选择器 → (Id, Name)，走 mw._sql_name_or_id 既有解析通道。"""
    text = str(selector or "").strip()
    clause = mw._sql_name_or_id("Name", "Id", text)
    if text.isdigit():
        clause += f" OR SynthesisNumber={int(text)}"
    sql = f"SELECT Id, Name FROM dbo.WRAAnalysis WHERE {clause};"
    rows = mw._query_rows(db, sql)
    if not rows:
        raise _SynthesisNotFound(f"综合对象不存在: {text}")
    if len(rows) > 1:
        raise _SynthesisAmbiguous(f"综合选择器 {text} 命中 {len(rows)} 行，请用 WRAAnalysis.Id")
    row = rows[0]
    if len(row) != 2:
        raise RuntimeError("综合行不是 2 列（Id/Name）: %r" % (row,))
    return row[0], row[1]


# --- 只读扫描与统计 ---------------------------------------------------------
def _scan_counts(db: str, synthesis_id: str = "") -> list[dict]:
    """WRAAnalysis 左连接 WROutputs 与 WRAWTType，数每表行数。"""
    sql = ("SELECT a.Id, a.Name, a.SynthesisNumber, "
           "COUNT(DISTINCT o.Id), COUNT(DISTINCT w.Id) "
           "FROM dbo.WRAAnalysis a "
           "LEFT JOIN dbo.WROutputs o ON o.WRAnalysis_Id=a.Id "
           "LEFT JOIN dbo.WRAWTType w ON w.WRAAnalysis_Id=a.Id")
    if synthesis_id:
        sql += " WHERE a.Id=" + mw._sql_literal(synthesis_id)
    sql += " GROUP BY a.Id, a.Name, a.SynthesisNumber ORDER BY a.SynthesisNumber, a.Id;"
    out = []
    for row in mw._query_rows(db, sql):
        if len(row) != 5:
            raise RuntimeError("扫描行不是 5 列（Id/Name/SynthesisNumber/两表计数）: %r" % (row,))
        out.append({
            "synthesis_id": row[0],
            "name": row[1],
            "synthesis_number": _int(row[2]),
            "outputs_count": _int(row[3]),
            "wtt_count": _int(row[4]),
        })
    return out


def _outputs_stats(db: str, synthesis_ids: list[str]) -> dict[str, dict]:
    """逐综合聚合既有 WROutputs 的行数与状态/结果列统计。"""
    sums = ", ".join(f"SUM(CASE WHEN {col} IS NOT NULL THEN 1 ELSE 0 END)"
                     for col in OUTPUTS_NULL_COLUMNS)
    out: dict[str, dict] = {}
    for chunk in _chunks(synthesis_ids):
        sql = ("SELECT WRAnalysis_Id, COUNT(*), "
               "SUM(CASE WHEN ISNULL(ExecutionStatus,-1)<>0 THEN 1 ELSE 0 END), "
               + sums + " FROM dbo.WROutputs "
               + "WHERE WRAnalysis_Id IN (" + ",".join(mw._sql_literal(i) for i in chunk) + ") "
               + "GROUP BY WRAnalysis_Id ORDER BY WRAnalysis_Id;")
        for row in mw._query_rows(db, sql):
            if len(row) != 3 + len(OUTPUTS_NULL_COLUMNS):
                raise RuntimeError(
                    "WROutputs 统计行不是 %d 列: %r" % (3 + len(OUTPUTS_NULL_COLUMNS), row))
            out[row[0]] = {
                "count": _int(row[1]),
                "bad_status": _int(row[2]),
                "nonnull": [_int(v) for v in row[3:]],
            }
    return out


def _wtt_stats(db: str, synthesis_ids: list[str]) -> dict[str, dict]:
    """逐综合数所属 WRAWTType 实际行数。"""
    out: dict[str, dict] = {}
    for chunk in _chunks(synthesis_ids):
        sql = ("SELECT WRAAnalysis_Id, COUNT(*) FROM dbo.WRAWTType "
               "WHERE WRAAnalysis_Id IN (" + ",".join(mw._sql_literal(i) for i in chunk) + ") "
               "GROUP BY WRAAnalysis_Id ORDER BY WRAAnalysis_Id;")
        for row in mw._query_rows(db, sql):
            if len(row) != 2:
                raise RuntimeError("WRAWTType 统计行不是 2 列: %r" % (row,))
            out[row[0]] = {"count": _int(row[1])}
    return out


def _element_refs(db: str, synthesis_ids: list[str]) -> dict[str, dict[str, int]]:
    """逐综合汇总元素引用的 WindTurbineType_Id 去重集合及出现频次（剔除 NULL）。"""
    out: dict[str, dict[str, int]] = {sid: {} for sid in synthesis_ids}
    for chunk in _chunks(synthesis_ids):
        sql = ("SELECT WRAAnalysis_Id, WindTurbineType_Id, COUNT(*) "
               "FROM dbo.WRAAnalysisElements "
               "WHERE WindTurbineType_Id IS NOT NULL "
               "AND WRAAnalysis_Id IN (" + ",".join(mw._sql_literal(i) for i in chunk) + ") "
               "GROUP BY WRAAnalysis_Id, WindTurbineType_Id;")
        for row in mw._query_rows(db, sql):
            if len(row) != 3:
                raise RuntimeError("元素引用行不是 3 列: %r" % (row,))
            syn_id, wtt_id, cnt = row[0], row[1], _int(row[2])
            out.setdefault(syn_id, {})[wtt_id] = cnt
    return out


def _query_wtt_info(db: str, wtt_ids: list[str]) -> dict[str, dict]:
    """查询 WRAWTType 的归属综合信息（owner_id / owner_name）。"""
    out: dict[str, dict] = {}
    for chunk in _chunks(wtt_ids):
        sql = ("SELECT w.Id, ISNULL(w.WRAAnalysis_Id, ''), ISNULL(a.Name, '') "
               "FROM dbo.WRAWTType w "
               "LEFT JOIN dbo.WRAAnalysis a ON a.Id=w.WRAAnalysis_Id "
               "WHERE w.Id IN (" + ",".join(mw._sql_literal(i) for i in chunk) + ");")
        for row in mw._query_rows(db, sql):
            if len(row) != 3:
                raise RuntimeError("WRAWTType 信息行不是 3 列: %r" % (row,))
            out[row[0]] = {
                "wtt_id": row[0],
                "owner_id": row[1],
                "owner_name": row[2],
            }
    return out


def _check_src_wtt_subtree(db: str, src_wtt_id: str) -> tuple[Optional[dict], Optional[str]]:
    """检查源 WTT 子树完整性（cert/design/power/thrust 四条子树快照行必须存在）。"""
    sql = ("SELECT Id, Certification_Id, Design_Id, PowerCurves_Id, ThrustCurves_Id "
           "FROM dbo.WRAWTType WHERE Id=" + mw._sql_literal(src_wtt_id) + ";")
    rows = mw._query_rows(db, sql)
    if not rows:
        return None, f"源机型快照 {src_wtt_id} 在 dbo.WRAWTType 不存在"
    row = rows[0]
    if len(row) != 5:
        raise RuntimeError("源 WRAWTType 查询行不是 5 列: %r" % (row,))
    cert_id, des_id, pow_id, thr_id = row[1], row[2], row[3], row[4]
    for label, val in (("Certification_Id", cert_id), ("Design_Id", des_id),
                       ("PowerCurves_Id", pow_id), ("ThrustCurves_Id", thr_id)):
        if not val or val.strip().upper() == "NULL":
            return None, f"源机型快照 {src_wtt_id} 子树外键 {label} 为空（fail-closed）"

    sub_sql = (
        "SELECT "
        f"(SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id={mw._sql_literal(cert_id)}), "
        f"(SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id={mw._sql_literal(des_id)}), "
        f"(SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id={mw._sql_literal(pow_id)}), "
        f"(SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id={mw._sql_literal(thr_id)});"
    )
    sub_rows = mw._query_rows(db, sub_sql)
    if not sub_rows or len(sub_rows[0]) != 4:
        raise RuntimeError("子树行统计查询结果异常: %r" % (sub_rows,))
    counts = [_int(c) for c in sub_rows[0]]
    labels = ("WTTypeCertification", "WTTypeDesign", "WTTypeCurveCollection(Power)", "WTTypeCurveCollection(Thrust)")
    for label, cnt in zip(labels, counts):
        if cnt != 1:
            return None, f"源机型快照 {src_wtt_id} 的子树行 {label} 不存在（count={cnt}，fail-closed）"
    return {
        "cert_id": cert_id,
        "design_id": des_id,
        "power_coll_id": pow_id,
        "thrust_coll_id": thr_id,
    }, None


# --- SQL 生成 ---------------------------------------------------------------
def _copy_wtt_row(new_wtt_id: str, new_cert_id: str, new_des_id: str,
                  new_pow_id: str, new_thr_id: str, analysis_id: str,
                  src_wtt_id: str) -> str:
    """服务端 SELECT 拷贝 WRAWTType：blob/字符串不过客户端。"""
    cols = list(T_WRAWTYPE.keys())
    val_map = {
        "Id": mw._sql_literal(new_wtt_id),
        "Certification_Id": mw._sql_literal(new_cert_id),
        "Design_Id": mw._sql_literal(new_des_id),
        "PowerCurves_Id": mw._sql_literal(new_pow_id),
        "ThrustCurves_Id": mw._sql_literal(new_thr_id),
        "WRAAnalysis_Id": mw._sql_literal(analysis_id),
    }
    select_exprs = [val_map.get(c, c) for c in cols]
    return ("INSERT INTO dbo.WRAWTType (%s) SELECT %s FROM dbo.WRAWTType WHERE Id=%s;" % (
        ", ".join(cols), ", ".join(select_exprs), mw._sql_literal(src_wtt_id)))


def _build_repair_statements(repairable_entries: list[dict]) -> tuple[list[dict], list[str], list[str]]:
    """生成修复语句序列与逆序回滚语句。

    写入顺序（单事务）：
    1. 若需补 WTT：
       WTTypeCertification → WTTypeDesign → WTTypeCurveCollection(pow) → WTTypeCurve(pow)
       → WTTypeCurveCollection(thr) → WTTypeCurve(thr) → WRAWTType → UPDATE WRAAnalysisElements
    2. 若需补 outputs：
       INSERT INTO dbo.WROutputs
    """
    plan_items: list[dict] = []
    apply_stmts: list[str] = []

    for entry in repairable_entries:
        syn_id = entry["synthesis_id"]
        item: dict = {
            "synthesis_id": syn_id,
            "name": entry["name"],
            "synthesis_number": entry["synthesis_number"],
            "actions": list(entry["actions"]),
        }

        if "wtt_foreign" in entry["actions"]:
            new_wtt_id = str(uuid.uuid4())
            new_cert_id = str(uuid.uuid4())
            new_des_id = str(uuid.uuid4())
            new_pow_id = str(uuid.uuid4())
            new_thr_id = str(uuid.uuid4())
            src_wtt_id = entry["src_wtt_id"]
            sub = entry["src_subtree"]
            src_cert_id = sub["cert_id"]
            src_des_id = sub["design_id"]
            src_pow_id = sub["power_coll_id"]
            src_thr_id = sub["thrust_coll_id"]
            el_count = entry["elements_to_update"]

            item.update({
                "new_wtt_id": new_wtt_id,
                "new_cert_id": new_cert_id,
                "new_des_id": new_des_id,
                "new_pow_id": new_pow_id,
                "new_thr_id": new_thr_id,
                "src_wtt_id": src_wtt_id,
                "elements_to_update": el_count,
            })

            apply_stmts.append(_copy_wt_row("WTTypeCertification", new_cert_id, src_cert_id))
            apply_stmts.append(_copy_wt_row("WTTypeDesign", new_des_id, src_des_id))
            apply_stmts.append(_copy_wt_row("WTTypeCurveCollection", new_pow_id, src_pow_id))
            apply_stmts.append(_copy_curves(new_pow_id, src_pow_id))
            apply_stmts.append(_copy_wt_row("WTTypeCurveCollection", new_thr_id, src_thr_id))
            apply_stmts.append(_copy_curves(new_thr_id, src_thr_id))
            apply_stmts.append(
                _copy_wtt_row(new_wtt_id, new_cert_id, new_des_id, new_pow_id, new_thr_id, syn_id, src_wtt_id))
            apply_stmts.append(
                f"UPDATE dbo.WRAAnalysisElements SET WindTurbineType_Id={mw._sql_literal(new_wtt_id)} "
                f"WHERE WRAAnalysis_Id={mw._sql_literal(syn_id)} AND WindTurbineType_Id={mw._sql_literal(src_wtt_id)};"
            )

        if "outputs_missing" in entry["actions"]:
            new_outputs_id = str(uuid.uuid4())
            item["new_outputs_id"] = new_outputs_id
            apply_stmts.append(
                f"INSERT INTO dbo.WROutputs (Id,ExecutionStatus,Date,Hour_Start,Global_Duration,"
                f"Computation_Duration,ErrorCode,WRAnalysis_Id) VALUES ("
                f"{mw._sql_literal(new_outputs_id)},0,NULL,NULL,NULL,NULL,NULL,{mw._sql_literal(syn_id)});"
            )

        plan_items.append(item)

    rollback_stmts = _rollback_statements(plan_items)
    return plan_items, apply_stmts, rollback_stmts


def _rollback_statements(plan_items: list[dict]) -> list[str]:
    """回滚脚本（FK 安全逆序）：

    DELETE outputs → UPDATE 元素回源 WTT → DELETE 新曲线 → DELETE 新 WTT
    → DELETE 新 curve collection → DELETE 新 cert/design。
    """
    outputs_ids = [item["new_outputs_id"] for item in plan_items if "new_outputs_id" in item]
    wtt_items = [item for item in plan_items if "new_wtt_id" in item]
    stmts: list[str] = []

    # 1. DELETE outputs
    if outputs_ids:
        for chunk in _chunks(outputs_ids):
            stmts.append("DELETE FROM dbo.WROutputs WHERE Id IN ("
                         + ",".join(mw._sql_literal(i) for i in chunk) + ");")

    # 2. UPDATE 元素回源 WTT
    for item in reversed(wtt_items):
        stmts.append(
            f"UPDATE dbo.WRAAnalysisElements SET WindTurbineType_Id={mw._sql_literal(item['src_wtt_id'])} "
            f"WHERE WRAAnalysis_Id={mw._sql_literal(item['synthesis_id'])} "
            f"AND WindTurbineType_Id={mw._sql_literal(item['new_wtt_id'])};"
        )

    # 3. DELETE 新曲线（按新 collection id）
    curve_coll_ids: list[str] = []
    for item in wtt_items:
        curve_coll_ids.extend([item["new_pow_id"], item["new_thr_id"]])
    if curve_coll_ids:
        for chunk in _chunks(curve_coll_ids):
            stmts.append("DELETE FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN ("
                         + ",".join(mw._sql_literal(i) for i in chunk) + ");")

    # 4. DELETE 新 WTT
    new_wtt_ids = [item["new_wtt_id"] for item in wtt_items]
    if new_wtt_ids:
        for chunk in _chunks(new_wtt_ids):
            stmts.append("DELETE FROM dbo.WRAWTType WHERE Id IN ("
                         + ",".join(mw._sql_literal(i) for i in chunk) + ");")

    # 5. DELETE 新 curve collection
    if curve_coll_ids:
        for chunk in _chunks(curve_coll_ids):
            stmts.append("DELETE FROM dbo.WTTypeCurveCollection WHERE Id IN ("
                         + ",".join(mw._sql_literal(i) for i in chunk) + ");")

    # 6. DELETE 新 cert/design
    new_cert_ids = [item["new_cert_id"] for item in wtt_items]
    new_des_ids = [item["new_des_id"] for item in wtt_items]
    if new_cert_ids:
        for chunk in _chunks(new_cert_ids):
            stmts.append("DELETE FROM dbo.WTTypeCertification WHERE Id IN ("
                         + ",".join(mw._sql_literal(i) for i in chunk) + ");")
    if new_des_ids:
        for chunk in _chunks(new_des_ids):
            stmts.append("DELETE FROM dbo.WTTypeDesign WHERE Id IN ("
                         + ",".join(mw._sql_literal(i) for i in chunk) + ");")

    return stmts


def _batch(stmts: list[str]) -> str:
    return ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
            + chr(10).join(stmts) + chr(10) + "COMMIT;" + chr(10))


def _ensure_out_dir(out_dir: Optional[Path]) -> Path:
    if out_dir:
        path = Path(out_dir)
    else:
        path = (Path(tempfile.gettempdir()) / "repair_synthesis_placeholder_rows"
                / ("%d-%s" % (os.getpid(), uuid.uuid4().hex[:8])))
    path.mkdir(parents=True, exist_ok=True)
    return path


# --- 计划构建 ---------------------------------------------------------------
def build_repair_plan(db: str, synthesis: str = "",
                      out_dir: Optional[Path] = None) -> mw.ImportResult:
    """只读扫描 + 分类 + 生成修复计划（不写库；产物 SQL 落 out_dir）。"""
    synthesis_name = ""
    synthesis_id = ""
    if str(synthesis or "").strip():
        try:
            synthesis_id, synthesis_name = _resolve_synthesis(db, str(synthesis).strip())
        except _SynthesisNotFound as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
        except _SynthesisAmbiguous as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
        except Exception as exc:  # noqa: BLE001
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "无法读取目标库: " + str(exc))

    try:
        # 0) 写前/计划前 sys.columns fail-closed 校验
        for table, schema in REQUIRED_TABLE_SCHEMAS:
            _check_columns(db, table, schema)

        counts = _scan_counts(db, synthesis_id=synthesis_id)
        all_syn_ids = [item["synthesis_id"] for item in counts]

        # 统计既有 WROutputs 与 WRAWTType
        out_stats = _outputs_stats(db, all_syn_ids) if all_syn_ids else {}
        wtt_stats = _wtt_stats(db, all_syn_ids) if all_syn_ids else {}

        # 元素引用分析
        el_refs = _element_refs(db, all_syn_ids) if all_syn_ids else {}
        all_referenced_wtts = sorted({wtt for syn_refs in el_refs.values() for wtt in syn_refs})
        wtt_info = _query_wtt_info(db, all_referenced_wtts) if all_referenced_wtts else {}
    except LookupError as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, str(exc))
    except Exception as exc:  # noqa: BLE001
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "扫描综合对象失败: " + str(exc))

    clean_entries: list[dict] = []
    repairable_entries: list[dict] = []
    ambiguous_entries: list[dict] = []

    try:
        for item in counts:
            syn_id = item["synthesis_id"]
            name = item["name"]
            syn_num = item["synthesis_number"]
            outputs_n = item["outputs_count"]
            wtt_n = item["wtt_count"]

            base = {
                "synthesis_id": syn_id,
                "name": name,
                "synthesis_number": syn_num,
            }

            # 漂移门禁：扫描计数与分组统计不一致则 fail-closed
            st_out = out_stats.get(syn_id)
            if outputs_n == 0:
                if st_out is not None:
                    raise RuntimeError("行数在两次查询之间变化（并发写？）: %s WROutputs" % syn_id)
            else:
                if st_out is None or st_out["count"] != outputs_n:
                    raise RuntimeError("统计与扫描计数不一致: %s WROutputs（fail-closed，不带可疑计数继续）" % syn_id)

            st_wtt = wtt_stats.get(syn_id)
            if wtt_n == 0:
                if st_wtt is not None:
                    raise RuntimeError("行数在两次查询之间变化（并发写？）: %s WRAWTType" % syn_id)
            else:
                if st_wtt is None or st_wtt["count"] != wtt_n:
                    raise RuntimeError("统计与扫描计数不一致: %s WRAWTType（fail-closed，不带可疑计数继续）" % syn_id)

            reasons: list[str] = []
            actions: list[str] = []
            repair_detail: dict = {}

            # 1. outputs 判定
            if outputs_n == 0:
                actions.append("outputs_missing")
            elif outputs_n == 1:
                pass  # outputs 无需修复
            else:
                reasons.append(f"该综合有 {outputs_n} 行 WROutputs（>1，歧义）")

            # 2. WTT 判定
            syn_refs = el_refs.get(syn_id, {})
            ref_ids = set(syn_refs.keys())

            if wtt_n == 0:
                if len(ref_ids) == 0:
                    reasons.append("WRAWTType 缺行且本综合没有元素引用任何机型快照（歧义）")
                elif len(ref_ids) > 1:
                    reasons.append(f"WRAWTType 缺行且本综合元素引用了 {len(ref_ids)} 个不同机型快照（歧义）")
                else:
                    ref = next(iter(ref_ids))
                    info = wtt_info.get(ref)
                    if not info:
                        reasons.append(f"本综合元素引用的机型快照 {ref} 在 dbo.WRAWTType 中不存在（悬空引用，歧义）")
                    elif info["owner_id"] == syn_id:
                        reasons.append("内部状态矛盾：扫描 wtt_n=0 但引用的机型快照归属本综合（歧义）")
                    else:
                        subtree, sub_err = _check_src_wtt_subtree(db, ref)
                        if sub_err:
                            reasons.append(sub_err)
                        else:
                            actions.append("wtt_foreign")
                            repair_detail["src_wtt_id"] = ref
                            repair_detail["src_synthesis_id"] = info["owner_id"]
                            repair_detail["src_synthesis_name"] = info["owner_name"]
                            repair_detail["elements_to_update"] = syn_refs[ref]
                            repair_detail["src_subtree"] = subtree
            else:
                # wtt_n >= 1
                foreign_refs = [r for r in ref_ids if r in wtt_info and wtt_info[r]["owner_id"] != syn_id]
                missing_refs = [r for r in ref_ids if r not in wtt_info]
                if foreign_refs:
                    reasons.append("WRAWTType 已存在但元素引用了他综合的机型快照: " + ", ".join(foreign_refs))
                if missing_refs:
                    reasons.append("元素引用了不存在的机型快照: " + ", ".join(missing_refs))

            if reasons:
                ambiguous_entries.append({**base, "reasons": reasons})
            elif actions:
                repairable_entries.append({**base, "actions": actions, **repair_detail})
            else:
                clean_entries.append(base)
    except Exception as exc:  # noqa: BLE001
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "扫描统计不一致: " + str(exc))

    plan_items, apply_stmts, rollback_stmts = _build_repair_statements(repairable_entries)
    apply_sql = _batch(apply_stmts) if apply_stmts else ""
    rollback_sql = _batch(rollback_stmts) if rollback_stmts else ""

    out_path = _ensure_out_dir(out_dir)
    (out_path / "apply.sql").write_text(
        apply_sql or "-- 无需修复：没有缺行/需修复的综合对象\n", encoding="utf-8")
    (out_path / "rollback.sql").write_text(
        rollback_sql or "-- 无需修复：没有可回滚的行\n", encoding="utf-8")

    plan = {
        "repairable_count": len(repairable_entries),
        "touched_syntheses": [entry["synthesis_id"] for entry in repairable_entries],
        "outputs_missing_count": sum(1 for e in repairable_entries if "outputs_missing" in e["actions"]),
        "wtt_foreign_count": sum(1 for e in repairable_entries if "wtt_foreign" in e["actions"]),
        "elements_to_update": sum(e.get("elements_to_update", 0) for e in repairable_entries),
        "statement_count": len(apply_stmts),
        "apply_sql": apply_sql,
        "rollback_sql": rollback_sql,
        "apply_sql_path": str(out_path / "apply.sql"),
        "rollback_sql_path": str(out_path / "rollback.sql"),
        "items": plan_items,
    }

    data = {
        "scanned": len(counts),
        "clean": clean_entries,
        "repairable": repairable_entries,
        "ambiguous": ambiguous_entries,
        "plan": plan,
        "out_dir": str(out_path),
        "synthesis": synthesis_name or "",
    }
    return mw.ImportResult(
        True, mw.ImportCode.OK,
        "扫描完成：%d 个综合对象，干净 %d 个，需修复 %d 个（计划 %d 条语句），歧义 %d 个"
        % (len(counts), len(clean_entries), len(repairable_entries), len(apply_stmts), len(ambiguous_entries)),
        data=data)


# --- 写后复核与 apply -------------------------------------------------------
def _post_verify(db: str, plan: dict) -> mw.ImportResult:
    """逐综合复核 outputs / WTT / 子树 / 元素引用一致性（全局异常防护，异常一律折成 VERIFY 触发回滚）。"""
    checks: dict[str, bool] = {}
    try:
        for item in plan["items"]:
            syn_id = item["synthesis_id"]
            tag = syn_id[:8]

            if "outputs_missing" in item["actions"]:
                sql = ("SELECT WRAnalysis_Id, COUNT(*), "
                       "SUM(CASE WHEN ISNULL(ExecutionStatus,-1)<>0 THEN 1 ELSE 0 END), "
                       + ", ".join(f"SUM(CASE WHEN {col} IS NOT NULL THEN 1 ELSE 0 END)"
                                   for col in OUTPUTS_NULL_COLUMNS)
                       + f" FROM dbo.WROutputs WHERE WRAnalysis_Id={mw._sql_literal(syn_id)} "
                       + "GROUP BY WRAnalysis_Id;")
                rows = mw._query_rows(db, sql)
                row = rows[0] if rows else None
                checks[f"outputs_count_{tag}"] = bool(row) and _int(row[1]) == 1
                if row and _int(row[1]) == 1:
                    checks[f"outputs_status_{tag}"] = _int(row[2]) == 0
                    for col, val in zip(OUTPUTS_NULL_COLUMNS, row[3:]):
                        checks[f"outputs_{col}_{tag}"] = _int(val) == 0
                else:
                    checks[f"outputs_status_{tag}"] = False
                    for col in OUTPUTS_NULL_COLUMNS:
                        checks[f"outputs_{col}_{tag}"] = False

            if "wtt_foreign" in item["actions"]:
                new_wtt_id = item["new_wtt_id"]
                new_cert_id = item["new_cert_id"]
                new_des_id = item["new_des_id"]
                new_pow_id = item["new_pow_id"]
                new_thr_id = item["new_thr_id"]
                expected_el_count = item["elements_to_update"]

                # 1. 检查 WRAWTType
                wtt_rows = mw._query_rows(
                    db,
                    f"SELECT Id, Certification_Id, Design_Id, PowerCurves_Id, ThrustCurves_Id "
                    f"FROM dbo.WRAWTType WHERE WRAAnalysis_Id={mw._sql_literal(syn_id)};"
                )
                checks[f"wtt_count_{tag}"] = len(wtt_rows) == 1
                if len(wtt_rows) == 1:
                    wrow = wtt_rows[0]
                    checks[f"wtt_id_{tag}"] = (wrow[0].lower() == new_wtt_id.lower())
                    checks[f"wtt_cert_{tag}"] = (wrow[1].lower() == new_cert_id.lower())
                    checks[f"wtt_design_{tag}"] = (wrow[2].lower() == new_des_id.lower())
                    checks[f"wtt_power_{tag}"] = (wrow[3].lower() == new_pow_id.lower())
                    checks[f"wtt_thrust_{tag}"] = (wrow[4].lower() == new_thr_id.lower())
                else:
                    checks[f"wtt_id_{tag}"] = False
                    checks[f"wtt_cert_{tag}"] = False
                    checks[f"wtt_design_{tag}"] = False
                    checks[f"wtt_power_{tag}"] = False
                    checks[f"wtt_thrust_{tag}"] = False

                # 2. 检查子树 4 条快照行存在
                sub_sql = (
                    "SELECT "
                    f"(SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id={mw._sql_literal(new_cert_id)}), "
                    f"(SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id={mw._sql_literal(new_des_id)}), "
                    f"(SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id={mw._sql_literal(new_pow_id)}), "
                    f"(SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id={mw._sql_literal(new_thr_id)});"
                )
                sub_rows = mw._query_rows(db, sub_sql)
                if sub_rows and len(sub_rows[0]) == 4:
                    checks[f"subtree_cert_{tag}"] = _int(sub_rows[0][0]) == 1
                    checks[f"subtree_design_{tag}"] = _int(sub_rows[0][1]) == 1
                    checks[f"subtree_power_{tag}"] = _int(sub_rows[0][2]) == 1
                    checks[f"subtree_thrust_{tag}"] = _int(sub_rows[0][3]) == 1
                else:
                    checks[f"subtree_cert_{tag}"] = False
                    checks[f"subtree_design_{tag}"] = False
                    checks[f"subtree_power_{tag}"] = False
                    checks[f"subtree_thrust_{tag}"] = False

                # 3. 检查元素引用：更新目标数量一致且无残留 foreign
                el_sql = (
                    "SELECT "
                    f"ISNULL(SUM(CASE WHEN WindTurbineType_Id={mw._sql_literal(new_wtt_id)} THEN 1 ELSE 0 END), 0), "
                    f"ISNULL(SUM(CASE WHEN WindTurbineType_Id IS NOT NULL AND WindTurbineType_Id<>{mw._sql_literal(new_wtt_id)} THEN 1 ELSE 0 END), 0) "
                    f"FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id={mw._sql_literal(syn_id)};"
                )
                el_rows = mw._query_rows(db, el_sql)
                if el_rows and len(el_rows[0]) == 2:
                    updated_cnt = _int(el_rows[0][0])
                    foreign_cnt = _int(el_rows[0][1])
                    checks[f"elements_updated_{tag}"] = updated_cnt == expected_el_count
                    checks[f"elements_no_foreign_{tag}"] = foreign_cnt == 0
                else:
                    checks[f"elements_updated_{tag}"] = False
                    checks[f"elements_no_foreign_{tag}"] = False

        if not all(checks.values()):
            return mw.ImportResult(
                False, mw.ImportCode.VERIFY,
                "写后复核不一致（应恰 1 行占位 outputs、WTT 快照子树存在、元素无 foreign 引用）",
                data={"checks": checks})
        return mw.ImportResult(True, mw.ImportCode.OK, "写后复核通过",
                               data={"checks": checks, "objects": len(plan["items"])})
    except Exception as exc:  # noqa: BLE001
        return mw.ImportResult(
            False, mw.ImportCode.VERIFY,
            f"写后复核执行异常（已折成 VERIFY 以触发回滚）: {exc}",
            data={"verify_exception": str(exc), "checks": checks})


def apply_repair(db: str, plan: dict) -> mw.ImportResult:
    """单事务写库 + 写后复核；复核失败自动执行 rollback.sql。"""
    ok, out, err = mw._run_sql(db, plan["apply_sql"], timeout=180)
    if not ok:
        return mw.ImportResult(False, mw.ImportCode.DB_WRITE,
                               "写库失败: " + (err or out))
    try:
        verified = _post_verify(db, plan)
    except Exception as exc:  # noqa: BLE001
        verified = mw.ImportResult(
            False, mw.ImportCode.VERIFY,
            f"写后复核执行异常（已折成 VERIFY 以触发回滚）: {exc}",
            data={"verify_exception": str(exc)})
    if not verified.ok:
        rb_ok, rb_out, rb_err = mw._run_sql(db, plan["rollback_sql"], timeout=180)
        data = dict(verified.data or {})
        data["rollback"] = {
            "executed": True,
            "ok": bool(rb_ok),
            "output": (rb_out or "")[-2000:],
            "error": rb_err,
        }
        data["verify_message"] = verified.message
        detail = "（%s）" % verified.message if verified.message else ""
        if rb_ok:
            return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                   "写后复核失败%s，已自动回滚" % detail, data=data)
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后复核失败%s且自动回滚失败（需人工介入）" % detail, data=data)
    return verified


def _write_plan_json(result: mw.ImportResult, mode: str, db: str, data: dict) -> None:
    """把 JSON 负载落成产物 plan.json。"""
    out_dir_text = str(data.get("out_dir") or "")
    if not out_dir_text or not Path(out_dir_text).is_dir():
        return
    payload = _payload(result, mode=mode, db=db)
    (Path(out_dir_text) / "plan.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def run(db: str, synthesis: str = "", apply: bool = False,
        out_dir: Optional[Path] = None) -> mw.ImportResult:
    """CLI 主入口：dry-run 默认；--apply 先过白名单，再扫描+写。"""
    checked = mup_cfd_import._check_db_name(db)
    if not checked.ok:
        return checked
    db = checked.data["db"]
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
    planned = build_repair_plan(db, synthesis=synthesis, out_dir=out_dir)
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
    if not plan["repairable_count"]:
        result = mw.ImportResult(True, mw.ImportCode.OK,
                                 "没有缺行/需修复的综合对象，未执行任何写入（幂等）", data=data)
        _write_plan_json(result, mode, db, data)
        return result
    applied = apply_repair(db, plan)
    data["verify"] = {"ok": applied.ok, "code": applied.code, "message": applied.message,
                      **(applied.data or {})}
    if not applied.ok:
        result = mw.ImportResult(False, applied.code, applied.message, data=data)
    else:
        result = mw.ImportResult(
            True, mw.ImportCode.OK,
            "修复完成并通过写后复核：%d 个综合对象（%d 条语句）"
            % (plan["repairable_count"], plan["statement_count"]), data=data)
    _write_plan_json(result, mode, db, data)
    return result


# --- CLI --------------------------------------------------------------------
def _payload(result: mw.ImportResult, mode: str, db: str) -> dict:
    """结构化 JSON 负载：含 scanned / clean / repairable / ambiguous / plan / verify。"""
    data = result.data or {}
    payload = {
        "ok": bool(result.ok),
        "mode": mode,
        "db": str(db),
        "scanned": data.get("scanned", 0),
        "clean": data.get("clean", []),
        "repairable": data.get("repairable", []),
        "ambiguous": data.get("ambiguous", []),
        "plan": data.get("plan"),
        "out_dir": data.get("out_dir", ""),
        "verify": data.get("verify"),
    }
    if result.ok:
        payload["message"] = result.message
    else:
        payload["code"] = result.code
        payload["message"] = result.message
        payload["issues"] = [i.to_dict() for i in result.issues]
    return payload


def _render_human(payload: dict) -> None:
    print("目标库: %s    模式: %s" % (payload["db"], payload["mode"]))
    if not payload["ok"]:
        print("[失败] code=%s  %s" % (payload.get("code"), payload["message"]))
        verify = payload.get("verify") or {}
        if verify.get("rollback"):
            rb = verify["rollback"]
            print("  [自动回滚] executed=%s ok=%s error=%s" % (
                rb.get("executed"), rb.get("ok"), rb.get("error") or "无"))
        return
    plan = payload["plan"] or {}
    print("扫描综合对象: %d" % payload["scanned"])
    print("干净综合对象: %d" % len(payload["clean"]))
    print("需修复综合对象: %d（计划执行 %d 条语句）" % (
        len(payload["repairable"]), plan.get("statement_count", 0)))
    for entry in payload["repairable"]:
        actions_desc = []
        if "outputs_missing" in entry["actions"]:
            actions_desc.append("补 WROutputs 占位行")
        if "wtt_foreign" in entry["actions"]:
            src_desc = entry.get("src_synthesis_name") or entry.get("src_wtt_id")
            actions_desc.append(
                f"深拷贝机型快照（源: {src_desc}，将更新 {entry.get('elements_to_update', 0)} 行元素引用）"
            )
        print("  - %s (%s): %s" % (entry["synthesis_id"], entry["name"], "；".join(actions_desc)))
    print("歧义综合对象: %d（不生成修复语句，人工判断）" % len(payload["ambiguous"]))
    for entry in payload["ambiguous"]:
        print("  - %s (%s): %s" % (entry["synthesis_id"], entry["name"], "；".join(entry["reasons"])))
    print("产物目录: %s（apply.sql / rollback.sql / plan.json）" % payload["out_dir"])
    if payload["mode"] == "apply":
        verify = payload.get("verify") or {}
        print("写后复核: %s" % ("通过（%d 个对象）" % verify.get("objects", 0)
                                if verify.get("ok") else "失败（见 JSON/负载明细）"))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="修复历史库里缺 WROutputs/WRAWTType 占位态的综合对象（默认 dry-run）",
        epilog="写库只允许白名单副本库（*_verify / *_test / *_sandbox）；生产库 --apply 直接拒绝。")
    parser.add_argument("--db", required=True, help="目标库名（副本库如 MUPLocalDb_gui9_verify）")
    parser.add_argument("--synthesis", default="", help="限定单个综合对象（按 Id / 名称 / 序号）")
    parser.add_argument("--apply", action="store_true", help="执行写入（缺省 dry-run 只读）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 负载")
    parser.add_argument("--out-dir", default="", help="计划/回滚脚本产物目录（缺省系统临时目录下新建）")
    args = parser.parse_args(argv)
    try:
        result = run(db=args.db, synthesis=args.synthesis, apply=args.apply,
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
