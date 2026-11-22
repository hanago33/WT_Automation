# encoding: utf-8
"""剩余审计边界真库对照诊断（U2 / N2）—— **只读取证工具**。

定位（先读这段再用）
--------------------
  · `docs/04-调研与对标/计算等待与进度审计_20261122.md` 还悬着两条需要真库证据
    才能定论的边界：
      U2 —— 库面 CFD 完成判据用 `COUNT(DISTINCT Files.Discriminator) >= 9`
            （**计数**），不是「9 个具名族全在」。若库里出现第 10 种
            discriminator，计数可能凑够 9 而缺必出族 → 把「缺件」判成「算完」。
      N2 —— `WROutputs` 是「每次执行插新行」还是「原地更新」尚无定论，
            这条决定「2 行 + 取消码」的归因取舍（审计 U1 的前提）。
    本脚本一次取证齐两条边界的库面事实：
      CFD       —— 逐对象给出 `CFDResultFiles × Files.Discriminator` 的**去重集合**，
                   并与 `mup_vault_names.CFD_RESULT_DISCRIMINATORS`（9 个具名族）对照：
                   missing_named / extra_unknown / named_count / distinct_count /
                   named_complete；门内 `COUNT(DISTINCT)` 原值同列，方便看出
                   「计数够了但具名族不全」的 U2 风险形态。
      synthesis —— 逐综合卡给出 `WROutputs` 行数与**逐行** ExecutionStatus/ErrorCode
                   （行级，不是 MAX）：一卡多行、一卡内状态混杂，是「插新行」的
                   直接证据；全部恰 1 行则支持「原地更新」。

  · **本脚本只给证据，不自动改判定**：不产生通过/失败结论，退出码只表达
    「报告是否生成成功」，不表达「算完没有」。U2 要不要把门改成集合判定，
    属于维护者决策（见使用说明文档）。

红线
----
只读 SELECT；绝不 INSERT/UPDATE/DELETE；不发送、不启动 MUP/求解器、不碰 HASP。
通道与口径完全复用既有模块，不另起炉灶：
  · 读通道 `mup_weather_import._query_rows`（底层 `mup_sql.run_sql`，
    尊重 `MUP_SQL_BACKEND=dotnet`，内网不依赖 sqlcmd）；
  · Case 解析 `mup_compute_wait.resolve_case_id`（GUID 直通；站点名必须唯一，
    中文名走 `mw._sql_text` 的 UTF-16LE hex 字面量，批次里不出现非 ASCII 字节）；
  · CFD 主行直接复用 `mup_compute_wait._cfd_targets`（SQL 口径逐字一致，
    门看到的证据列与本工具看到的永远同源）；
  · 外键口径与 `mup_compute_wait` 一致：`CFDResultFiles.CFDId=cfd.Id`、
    `CFDOutputs.CFD_Id=cfd.Id`、`WROutputs.WRAnalysis_Id=a.Id`、
    `co.Discriminator='DASCFDObject'`、`co.Parent_Id=<case>`。

退出码（CLI）：0 = 报告生成成功；2 = 输入/读库错误（Case 不存在/多义/库不可达）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_compute_wait as cw  # noqa: E402
import mup_sql  # noqa: E402
import mup_vault_names  # noqa: E402
import mup_weather_import as mw  # noqa: E402

EXIT_OK = 0
EXIT_INPUT = 2

TOOL_NAME = "verify_cfd_families_db"

# 具名族白名单：与 mup_vault_names 单一来源（9 个具名族，金样实测口径）。
NAMED_DISCRIMINATORS = tuple(mup_vault_names.CFD_RESULT_DISCRIMINATORS)

DISC_CFD_OBJECT = cw.DISC_CFD_OBJECT

# 读通道把 SQL NULL 渲染成字面量 "NULL"（mup_sql.run_sql 契约，两个后端已对齐；
# 空字符串字段才是空字段）。NULL/空 Discriminator 不算族：不进 named/extra 集合，
# 只进 nullish 计数——它们也撑不起 COUNT(DISTINCT)，但取证时要如实暴露。
NULL_TOKEN = "NULL"

# CFD 结果族去重集合（一个 Case 一条查询，按 co.Id 对齐主查询行）。
# 外键方向与 mup_compute_wait 逐字一致：`crf.CFDId=cfd.Id`（CFDResultFiles→CFD 子表），
# 再经 `co.CFD_Id=cfd.Id` 挂回 ComputationObject——与门同源，孤儿登记行不可见
# （门也看不见它们，不属于 U2 的风险面）。
_CFD_FAMILY_SET_SQL = (
    "SELECT co.Id, f.Discriminator, COUNT(*) "
    "FROM dbo.CFDResultFiles crf "
    "JOIN dbo.Files f ON f.Id=crf.FileId "
    "JOIN dbo.CFD cfd ON crf.CFDId=cfd.Id "
    "JOIN dbo.ComputationObject co ON co.CFD_Id=cfd.Id "
    "WHERE co.Parent_Id={case} AND co.Discriminator={disc} "
    "GROUP BY co.Id, f.Discriminator "
    "ORDER BY co.Id, f.Discriminator;"
)

# 综合卡清单（全量，不带选择器）：列形状与 cw._synthesis_targets 同源，只是不限目标。
_SYNTH_CARDS_SQL = (
    "SELECT a.Id, a.Name, a.SynthesisNumber, "
    "(SELECT COUNT(*) FROM dbo.WROutputs o WHERE o.WRAnalysis_Id=a.Id) "
    "FROM dbo.WRAAnalysis a "
    "JOIN dbo.ComputationObject co ON co.Id=a.ComputationObject_Id "
    "WHERE co.Parent_Id={case} "
    "ORDER BY a.SynthesisNumber;"
)

# WROutputs 行级明细：逐行 ExecutionStatus/ErrorCode，不做 MAX——N2 的证据在这里。
_SYNTH_ROWS_SQL = (
    "SELECT o.WRAnalysis_Id, o.ExecutionStatus, "
    "ISNULL(CONVERT(nvarchar(200), o.ErrorCode), '') "
    "FROM dbo.WROutputs o "
    "JOIN dbo.WRAAnalysis a ON o.WRAnalysis_Id=a.Id "
    "JOIN dbo.ComputationObject co ON co.Id=a.ComputationObject_Id "
    "WHERE co.Parent_Id={case} "
    "ORDER BY o.WRAnalysis_Id;"
)


def _lit(value):
    """GUID/ASCII 字面量：与 mup_compute_wait 同口径（N'...'）。"""
    return mw._sql_literal(str(value))


def _default_query(db, sql):
    """读通道：委托 mup_weather_import._query_rows（底层 mup_sql.run_sql，
    尊重 MUP_SQL_BACKEND=dotnet）。返回 list[list[str]]。"""
    return mw._query_rows(db, sql)


def _int_or_none(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# CFD：结果族具名对照（U2）
# ---------------------------------------------------------------------------
def family_verdict(tokens):
    """一个 CFD 的 discriminator token 列表 → 具名对照。

    `tokens` 是 `Files.Discriminator` 原始 token（可重复、可含 NULL 渲染）；
    NULL/空 token 不算族（它们撑不起 COUNT(DISTINCT)，也进不了具名集合）。
    对照是**大小写敏感**的：真出现大小写漂移时宁可报成 missing+extra 让人看见，
    也不静默当齐套（诊断工具的第一职责是把异常暴露出来）。
    """
    observed = set()
    for token in tokens:
        text = str(token).strip()
        if text and text != NULL_TOKEN:
            observed.add(text)
    named = set(NAMED_DISCRIMINATORS)
    missing_named = sorted(named - observed)
    extra_unknown = sorted(observed - named)
    return {
        "missingNamed": missing_named,
        "extraUnknown": extra_unknown,
        "namedCount": len(observed & named),
        "distinctCount": len(observed),
        "namedComplete": not missing_named,
    }


def collect_cfd(query, db, case_id):
    """逐 CFD 对象取证：门内证据列（复用 cw._cfd_targets）+ 族集合对照。

    返回 {"objects": [...], "summary": {...}}。门内 `COUNT(DISTINCT)` 原值与
    本工具的集合 distinct 同列输出；两者本应相等（同一批行），不等通常是
    NULL Discriminator 或读通道形状异常——都如实留在证据里，不猜。
    """
    main_rows = cw._cfd_targets(query, db, case_id)
    set_rows = query(db, _CFD_FAMILY_SET_SQL.format(
        case=_lit(case_id), disc=_lit(DISC_CFD_OBJECT)))
    families = {}
    for row in set_rows or []:
        if not row or len(row) < 3:
            continue                      # 形状不对不认（读通道错位保护），不猜成 0 族
        key = str(row[0]).strip()
        token = str(row[1]).strip()
        count = _int_or_none(row[2])
        families.setdefault(key, []).append((token, count if count is not None else 0))
    objects = []
    for row in main_rows or []:
        cols = (list(row) + [""] * 7)[:7]
        cid = str(cols[0]).strip()
        fam = families.pop(cid, [])
        tokens = [t for t, _c in fam]
        verdict = family_verdict(tokens)
        nullish = sum(c for t, c in fam if not t or t == NULL_TOKEN)
        gate_distinct = _int_or_none(cols[6])
        obj = {
            "id": cid,
            "direction": _int_or_none(cols[1]),
            "stability": _int_or_none(cols[2]),
            "outputsRows": _int_or_none(cols[3]),
            "executionStatus": _int_or_none(cols[4]),
            "errorCode": str(cols[5] or "")[:200],
            "gateDistinctCount": gate_distinct,
            "discriminators": sorted(t for t in tokens if t and t != NULL_TOKEN),
            "familyRows": [{"discriminator": t, "rows": c} for t, c in fam],
            "nullishDiscriminatorRows": nullish,
        }
        obj.update(verdict)
        # U2 风险形态：门内计数已到 9，但 9 个具名族并不全在——正是审计 U2 担心的
        # 「计数凑够、必出族缺失」。这是证据标注，不是通过/失败判定。
        obj["u2Divergence"] = bool(
            gate_distinct is not None
            and gate_distinct >= len(NAMED_DISCRIMINATORS)
            and not verdict["namedComplete"])
        objects.append(obj)
    orphan_keys = sorted(families)   # 族集合查询返回了主查询没有的 co.Id（理论上不该有）
    summary = {
        "cfdCount": len(objects),
        "allNamedComplete": (all(o["namedComplete"] for o in objects)
                             if objects else None),
        "u2DivergentIds": [o["id"] for o in objects if o["u2Divergence"]],
        "objectsWithUnknownFamilies": [o["id"] for o in objects if o["extraUnknown"]],
        "orphanFamilyIds": orphan_keys,
    }
    return {"objects": objects, "summary": summary}


# ---------------------------------------------------------------------------
# 综合：WROutputs 行级证据（N2）
# ---------------------------------------------------------------------------
def collect_synthesis(query, db, case_id):
    """逐综合卡取证：WROutputs 行数 + **逐行** ExecutionStatus/ErrorCode。

    行级是 N2 的关键：一卡内出现状态混杂（例如一行 2+空、一行 2+1000#Cancelled）
    或行数 > 1，直接指向「每次执行插新行」；全部恰 1 行则支持「原地更新」。
    """
    card_rows = query(db, _SYNTH_CARDS_SQL.format(case=_lit(case_id)))
    row_rows = query(db, _SYNTH_ROWS_SQL.format(case=_lit(case_id)))
    by_card = {}
    for row in row_rows or []:
        if not row or len(row) < 3:
            continue
        key = str(row[0]).strip()
        by_card.setdefault(key, []).append({
            "executionStatus": _int_or_none(row[1]),
            "errorCode": str(row[2] or "")[:200],
        })
    cards = []
    for row in card_rows or []:
        cols = (list(row) + ["", "", "", ""])[:4]
        wid = str(cols[0]).strip()
        rows = by_card.pop(wid, [])
        cards.append({
            "id": wid,
            "name": str(cols[1]),
            "synthesisNumber": _int_or_none(cols[2]),
            "outputsRows": _int_or_none(cols[3]),
            "rows": rows,
            "rowStatuses": sorted({r["executionStatus"] for r in rows
                                   if r["executionStatus"] is not None}),
        })
    summary = {
        "cardCount": len(cards),
        # N2 直接证据：行数 > 1 的卡（若真是「插新行」，重跑过的卡都会进这个名单）。
        "cardsWithMultipleOutputRows": [c["id"] for c in cards
                                        if (c["outputsRows"] or 0) > 1],
        # 更强的证据：一卡内 ExecutionStatus 不全相同（一次执行不可能又成功又取消）。
        "cardsWithMixedRowStatuses": [c["id"] for c in cards
                                      if len(c["rowStatuses"]) > 1],
        "orphanRowCardIds": sorted(by_card),
    }
    return {"cards": cards, "summary": summary}


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------
def build_report(query, db, case_token, kinds):
    """一次取证（Case 只解析一次）。kinds ⊆ {"cfd", "synthesis"}。

    Case 解析失败抛 cw.WaitInputError；读库失败由通道抛 RuntimeError——
    CLI 把两者都归为退出码 2，不猜、不降级。
    """
    case_id = cw.resolve_case_id(query, db, case_token)
    report = {
        "tool": TOOL_NAME,
        "readonly": True,
        "db": str(db),
        "caseToken": str(case_token),
        "caseId": case_id,
        "namedDiscriminators": list(NAMED_DISCRIMINATORS),
    }
    if "cfd" in kinds:
        report["cfd"] = collect_cfd(query, db, case_id)
    if "synthesis" in kinds:
        report["synthesis"] = collect_synthesis(query, db, case_id)
    return report


# ---------------------------------------------------------------------------
# 人读输出
# ---------------------------------------------------------------------------
def _fmt(value):
    return "-" if value is None else str(value)


def print_report(report, kinds):
    print("[{0}] db={1} case={2!r} caseId={3}（只读取证，不做判定）".format(
        TOOL_NAME, report["db"], report["caseToken"], report["caseId"]))
    cfd = report.get("cfd")
    if cfd is not None:
        objects = cfd["objects"]
        print("== CFD 结果族具名对照（{} 个对象）==".format(len(objects)))
        for idx, obj in enumerate(objects, 1):
            print("  [{0}] co.Id={1} Direction={2} Stability={3}".format(
                idx, obj["id"], _fmt(obj["direction"]), _fmt(obj["stability"])))
            print("      CFDOutputs行数={0} ExecutionStatus(MAX)={1} "
                  "ErrorCode(MAX)={2!r}".format(
                      _fmt(obj["outputsRows"]), _fmt(obj["executionStatus"]),
                      obj["errorCode"]))
            print("      族: distinct={0} 门内COUNT={1} named={2}/{3} "
                  "named_complete={4} null行={5}".format(
                      obj["distinctCount"], _fmt(obj["gateDistinctCount"]),
                      obj["namedCount"], len(NAMED_DISCRIMINATORS),
                      obj["namedComplete"], obj["nullishDiscriminatorRows"]))
            print("      missing_named: {}".format(
                ", ".join(obj["missingNamed"]) or "-"))
            print("      extra_unknown: {}".format(
                ", ".join(obj["extraUnknown"]) or "-"))
            if obj["u2Divergence"]:
                print("      [!] U2 风险形态：门内计数>=9 但具名族不全"
                      "（把这条证据带回去，判定是否要改由维护者决定）")
        summary = cfd["summary"]
        print("  U2 摘要: cfdCount={0} allNamedComplete={1} "
              "divergent={2} 有未具名族={3}".format(
                  summary["cfdCount"], summary["allNamedComplete"],
                  len(summary["u2DivergentIds"]),
                  len(summary["objectsWithUnknownFamilies"])))
    syn = report.get("synthesis")
    if syn is not None:
        cards = syn["cards"]
        print("== 综合 WROutputs 行级取证（{} 张卡）==".format(len(cards)))
        for idx, card in enumerate(cards, 1):
            print("  [{0}] a.Id={1} name={2!r} number={3} WROutputs行数={4}".format(
                idx, card["id"], card["name"],
                _fmt(card["synthesisNumber"]), _fmt(card["outputsRows"])))
            for ridx, out in enumerate(card["rows"], 1):
                print("      行{0}: ExecutionStatus={1} ErrorCode={2!r}".format(
                    ridx, _fmt(out["executionStatus"]), out["errorCode"]))
            if card["id"] in syn["summary"]["cardsWithMixedRowStatuses"]:
                print("      [!] N2 证据：同一卡内 ExecutionStatus 混杂"
                      "（一次执行不可能又成功又取消）")
        summary = syn["summary"]
        print("  N2 摘要: cardCount={0} 多行卡={1} 状态混杂卡={2}".format(
            summary["cardCount"], len(summary["cardsWithMultipleOutputRows"]),
            len(summary["cardsWithMixedRowStatuses"])))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser():
    parser = argparse.ArgumentParser(
        description="U2/N2 真库对照只读诊断：CFD 结果族具名对照 + WROutputs 行级证据。"
                    "只读 SELECT，不发送/启动任何计算，不做通过/失败判定。")
    sub = parser.add_subparsers(dest="kind", required=True)

    def _common(p):
        p.add_argument("--db", default=None,
                       help="目标数据库名（缺省 = MUP_LOCALDB_NAME 或 MUPLocalDb）")
        p.add_argument("--case", "--site", dest="case", required=True,
                       help="Case GUID 或站点名（站点名下必须恰有 1 个 Case）")
        p.add_argument("--json", action="store_true", help="输出机器可读 JSON")

    cfd_p = sub.add_parser("cfd", help="CFD 结果族具名对照（U2）")
    syn_p = sub.add_parser("synthesis", help="WROutputs 行级取证（N2）")
    both_p = sub.add_parser("both", help="以上两项都取证")
    for p in (cfd_p, syn_p, both_p):
        _common(p)
    return parser


_KINDS = {
    "cfd": ("cfd",),
    "synthesis": ("synthesis",),
    "both": ("cfd", "synthesis"),
}


def main(argv=None, query=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    kinds = _KINDS[args.kind]
    q = query if query is not None else _default_query
    db = args.db or mup_sql.default_db_name()
    try:
        report = build_report(q, db, args.case, kinds)
    except cw.WaitInputError as exc:
        print("[{0}] 输入错误: {1}".format(TOOL_NAME, exc), file=sys.stderr)
        return EXIT_INPUT
    except RuntimeError as exc:  # noqa: BLE001 —— _query_rows/run_sql 的失败形状，读库失败必须定论
        print("[{0}] 读库失败: {1}".format(TOOL_NAME, exc), file=sys.stderr)
        return EXIT_INPUT
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report, kinds)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
