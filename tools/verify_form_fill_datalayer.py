#!/usr/bin/env python3
# encoding: utf-8
"""「填表单式」自动化验收：在副本库里用表单/对象参数建 CFD 对象 + 克隆综合（不碰生产、不实跑计算）。

这一轮要证明的是 D1/D2 的**对象侧缺口**能被补上：

  ① `mup_cfd_import` 用 Direction/Stability + 参数快照建出**一个新的 CFD 计算对象**；
  ② `mup_synthesis_import --clone-from 综合5 --name 综合6` 建出**一个新的综合对象**
     （WRAAnalysis 家族 + WRAAnalysis_CFDs 引用既有 CFD 对象，其中含 ① 刚建的那一个）。

红线（与两个接口的既有守卫一致，本脚本再套一层）
----------------------------------------------
  * 生产库 MUPLocalDb 严格只读：只做 `SELECT` 与 `BACKUP DATABASE … WITH COPY_ONLY`。
    COPY_ONLY 不截断日志、不改用户表；备份历史只落 msdb。
  * 写目标必须以 `_verify`/`_test`/`_sandbox` 结尾（`mw.apply_ok`），否则拒绝启动。
  * 不启动 MUP GUI、不触 HASP/许可、不提交 HPC/solver、不写计算侧结果。CFD 写者只在
    创建期写入 CFDOutputs/PostCFDOutputs 占位行（每对象恰 1+1 行、ExecutionStatus=0、
    其余结果列为 NULL），本脚本校验该不变量而不再把两表当「结果零增量」表；
    CFDResultFiles/WRAnalysisResultFiles 等计算产物表仍必须零增量。综合对象的
    WROutputs 初始行由综合写者写入（ExecutionStatus=0 的未计算态），本脚本只校验
    恰 1 行、不再把它当计算侧结果表。
  * 不修改 flow JSON、不修改两个接口的实现。
  * 结构化报告只含 checks/artifacts：GUI/算验轮的事实不进本脚本报告。

对账口径：写前/写后各取一次生产库逐表 `COUNT(*)` + `CHECKSUM_AGG(BINARY_CHECKSUM(*))`
指纹，差异必须为空；副本库则断言 CFD/WRAAnalysis 各 +1、结果侧表零增量。

用法
----
  python tools/verify_form_fill_datalayer.py --copy-db MUPLocalDb_formfill_verify \
      --site DEMO --case ea368c7f-9810-487d-be4c-bbcc9339c83e \
      --directions 10 --stability 2 --clone-from 综合5 --name 综合6 \
      --configuration 不带绘图 --out-dir _verify_out/formfill_20261105 --json

  # 两个必须显式给的表单值（2026-11-05 实机取证）：
  #   --directions：金样 16 扇区（22/45/…/360）在 Stability=2 下已全部占用，
  #                 重复组合会被 mup_cfd_import 以 exit 6 拒掉 ⇒ 取未占用的风向值。
  #   --configuration：综合5 的元素快照只有 7 个元素，覆盖不到默认的
  #                 CaseElementConfiguration（147 元素，缺 140 ⇒ exit 2），
  #                 要按它实际用的「不带绘图」。

  # 副本库已经建好，只重跑两段写入 + 对账：
  python tools/verify_form_fill_datalayer.py --copy-db ... --skip-build
  # 同名副本库已存在时默认拒绝覆盖（RESTORE 带 REPLACE 会整库盖掉别的会话的行），
  # 确认要盖才加 --replace-copy。

退出码：0 全部断言通过；1 任一断言失败；2 前置/守卫不成立（含目标库不过白名单）。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_cfd_import as cfd          # noqa: E402
import mup_synthesis_import as synth  # noqa: E402
import mup_weather_import as mw       # noqa: E402

PROD_DB = "MUPLocalDb"
LOCALDB = r"(localdb)\Meteodyn"

# 计算侧结果表：本脚本一条都不许写，行数必须与基线一致
# （WROutputs 不在其中：新建综合的 ExecutionStatus=0 初始行是对象侧写入，不是计算结果；
#   CFDOutputs/PostCFDOutputs 也不在其中：2026-11-08 起 CFD 写者同事务写创建期占位行，
#   由下方「占位行不变量」逐对象校验，而不是按表零增量校验）
RESULT_TABLES = ("CFDResultFiles", "CFDInputFiles",
                 "WRAnalysisResultFiles", "WindResourceMaps", "Files")
# 综合对象的附属表族（克隆保真按这些逐表比对）
# (表, 按综合 Id 计数的 SQL 条件)。WRAAnalysisClimatologyConfiguration 本身没有
# WRAAnalysis_Id，它经 WRAAnalysis_ClimatologyConfiguration 链接行归属到综合。
ATTACHED_COUNTS = (
    ("WRAAnalysisElements", "WRAAnalysis_Id={id}"),
    ("WRAAnalysisParameters", "WRAAnalysis_Id={id}"),
    ("WRAAnalysisLargeParkConfiguration", "WRAAnalysis_Id={id}"),
    ("WRAAnalysis_ClimatologyConfiguration", "WRAAnalysis_Id={id}"),
    ("WRAAnalysisClimatologyConfiguration",
     "Id IN (SELECT WRAAnalysisClimatologyConfiguration_Id FROM dbo."
     "WRAAnalysis_ClimatologyConfiguration WHERE WRAAnalysis_Id={id})"),
    ("WRAAnalysis_TemporalClimatology", "WRAAnalysis_Id={id}"),
    ("WRAAnalysis_CFDs", "WRAAnalysis_Id={id}"),
    # 新建综合必须恰有 1 行未计算状态行；克隆源也应有 1 行（GUI 金样恒有）
    ("WROutputs", "WRAnalysis_Id={id}"),
    # 克隆路径为每个机型快照独立深拷贝，行数应与克隆源一致
    ("WRAWTType", "WRAAnalysis_Id={id}"),
)
# 创建期占位行必须为 NULL 的「结果列」清单（与两个写者的 _verify／契约一致）。
# 单一来源：2b 断言在这里取列名，任何一侧改口径都只改这一处。
CFD_OUTPUTS_NULL_COLUMNS = ("Mesh", "Convergence", "Date", "Hour_Start",
                            "Global_Duration", "Computation_Duration",
                            "ErrorCode", "AutoConvergenceStep")
POST_CFD_OUTPUTS_NULL_COLUMNS = ("Date", "Hour_Start", "Global_Duration",
                                 "Computation_Duration", "ErrorCode")


def log(msg: str) -> None:
    print(msg, flush=True)


def guard(db: str) -> str:
    """写目标守卫：白名单 + 明确不是生产库。返回空串表示允许。"""
    if mw.is_prod_db(db):
        return "写目标不能是生产库 %s" % db
    if not mw.apply_ok(db):
        return "写目标 %s 不以 _verify/_test/_sandbox 结尾，不在白名单" % db
    return ""


def master_sql(sql: str, timeout: int = 600) -> tuple[bool, str, str]:
    """对 master 库跑一条语句（建副本用；SQL 走 argv，不落在仓库里）。"""
    proc = subprocess.run([mw._sqlcmd(), "-S", LOCALDB, "-d", "master", "-b", "-r1",
                           "-h", "-1", "-W", "-Q", sql],
                          capture_output=True, timeout=timeout)
    return (proc.returncode == 0,
            mw._decode_console(proc.stdout).strip(),
            mw._decode_console(proc.stderr).strip())


def fingerprint(db: str) -> dict[str, tuple[str, str]]:
    """逐表 (行数, 内容校验和)。纯 SELECT。"""
    names = [r[0] for r in mw._query_rows(
        db, "SELECT t.name FROM sys.tables t "
            "WHERE SCHEMA_NAME(t.schema_id)='dbo' ORDER BY t.name;")]
    out: dict[str, tuple[str, str]] = {}
    for name in names:
        rows = mw._query_rows(
            db, "SELECT CAST(COUNT(*) AS varchar(20)), "
                "CAST(ISNULL(CHECKSUM_AGG(BINARY_CHECKSUM(*)),0) AS varchar(30)) "
                "FROM dbo.[%s];" % name)
        out[name] = (rows[0][0], rows[0][1]) if rows else ("?", "?")
    return out


def diff_fingerprint(before: dict, after: dict) -> list[str]:
    keys = sorted(set(before) | set(after))
    return [k for k in keys if before.get(k) != after.get(k)]


def count(db: str, sql: str) -> int:
    rows = mw._query_rows(db, sql)
    return int(rows[0][0]) if rows and rows[0] else -1


def _null_predicate(columns: tuple[str, ...]) -> str:
    """把列名清单拼成 SQL 谓词：`A IS NULL AND B IS NULL ...`（不做 Python 侧过滤）。"""
    return " AND ".join("%s IS NULL" % column for column in columns)


def cfd_placeholder_checks(cfd_plan: dict, directions: list, count_fn) -> list[tuple[str, bool, str]]:
    """逐条返回创建期占位行不变量的 (label, ok, detail)，不连库、不做 I/O。

    cfd_plan 取 `mup_cfd_import` 计划里的 cfd_ids / outputs_ids / post_outputs_ids；
    directions 是本轮要建的风向列表；count_fn(sql) -> int 是唯一的数据库出口
    （生产实现是 `count(copy_db, sql)`）。SQL 一律用 `mw._sql_literal` 拼，
    与生产计划形状完全一致——3 组断言（长度三元配对、CFDOutputs、PostCFDOutputs）
    不做任何 Python 侧替代，避免测试好写而放宽真库口径。
    """
    plan = cfd_plan or {}
    cfd_ids = list(plan.get("cfd_ids") or [])
    out_ids = list(plan.get("outputs_ids") or [])
    post_ids = list(plan.get("post_outputs_ids") or [])
    checks: list[tuple[str, bool, str]] = [(
        "计划携带每个 CFD 的占位行 GUID 对",
        len(cfd_ids) == len(out_ids) == len(post_ids) == len(directions),
        "cfd=%d outputs=%d post=%d directions=%d"
        % (len(cfd_ids), len(out_ids), len(post_ids), len(directions)),
    )]
    out_null = _null_predicate(CFD_OUTPUTS_NULL_COLUMNS)
    post_null = _null_predicate(POST_CFD_OUTPUTS_NULL_COLUMNS)
    for cfd_id, out_id, post_id in zip(cfd_ids, out_ids, post_ids):
        out_n = count_fn(
            "SELECT COUNT(*) FROM dbo.CFDOutputs WHERE CFD_Id=%s AND Id=%s "
            "AND ExecutionStatus=0 AND %s;"
            % (mw._sql_literal(cfd_id), mw._sql_literal(out_id), out_null))
        post_n = count_fn(
            "SELECT COUNT(*) FROM dbo.PostCFDOutputs WHERE CFD_Id=%s AND Id=%s "
            "AND ExecutionStatus=0 AND %s;"
            % (mw._sql_literal(cfd_id), mw._sql_literal(post_id), post_null))
        checks.append((
            "CFD %s 恰 1+1 行创建期占位行（status=0，结果列全 NULL）" % str(cfd_id)[:8],
            out_n == 1 and post_n == 1,
            "CFDOutputs=%d PostCFDOutputs=%d" % (out_n, post_n),
        ))
    return checks


def build_copy_db(copy_db: str, bak_dir: Path, replace: bool = False,
                  cancel_check=None) -> tuple[bool, str]:
    """COPY_ONLY 备份生产 → RESTORE 成白名单副本库；用完删 .bak，物理文件落在 bak_dir。

    cancel_check（P0-3，可选）：BACKUP 成功后、RESTORE 发出前查一次；命中则删除
    本次 .bak 并返回 ``(False, "已取消：…")``，不创建副本库。RESTORE 一旦发出就是
    单条同步语句，无法中途打断，只能等它跑完再按真实结果返回。缺省 None 行为不变。
    """
    # RESTORE 带 REPLACE，会整库覆盖同名库；*_verify 名字在多个会话间是共享的，
    # 所以默认拒绝动任何已存在的库，要覆盖必须显式 --replace-copy。
    exists = mw._query_rows(
        "master", "SELECT CASE WHEN DB_ID(%s) IS NULL THEN 0 ELSE 1 END;"
        % mw._sql_literal(copy_db))
    if exists and exists[0][0] == "1" and not replace:
        return False, ("副本库 %s 已存在，RESTORE 会整库覆盖它（里面可能有别的会话写的行）；"
                       "确认要覆盖才加 --replace-copy，或换一个唯一名" % copy_db)
    logical = mw._query_rows(
        PROD_DB, "SELECT name, type_desc FROM sys.database_files ORDER BY file_id;")
    if not logical:
        return False, "读不到 %s 的逻辑文件名" % PROD_DB
    bak_dir.mkdir(parents=True, exist_ok=True)
    bak = bak_dir / "mup_formfill_src.bak"
    ok, out, err = master_sql(
        "BACKUP DATABASE [%s] TO DISK = N'%s' WITH COPY_ONLY, INIT;" % (PROD_DB, bak))
    if not ok:
        return False, "COPY_ONLY 备份失败: %s" % (err or out)
    if cancel_check is not None:
        try:
            cancelled = bool(cancel_check())
        except Exception:  # noqa: BLE001 —— 取消探针故障按未取消处理（不丢已完成的备份）
            cancelled = False
        if cancelled:
            try:
                if bak.exists():
                    bak.unlink()  # 还没 RESTORE：本次备份不再需要
            except OSError:
                pass
            return False, "已取消：用户停止建库（未执行 RESTORE，副本库未创建）"
    moves = ", ".join(
        "MOVE N'%s' TO N'%s'" % (name[0],
                                 bak_dir / ("%s.%s" % (copy_db,
                                                       "ldf" if name[1] == "LOG" else "mdf")))
        for name in logical)
    ok, out, err = master_sql(
        "RESTORE DATABASE [%s] FROM DISK = N'%s' WITH %s, REPLACE;"
        % (copy_db, bak, moves))
    if bak.exists():
        bak.unlink()  # 备份只是搬运手段，用完即删
    if not ok:
        return False, "RESTORE 副本库失败: %s" % (err or out)
    return True, "副本库 %s 已从生产 COPY_ONLY 备份还原（%d 个物理文件，.bak 已删）" % (
        copy_db, len(logical))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="副本库上的表单式 CFD 对象 + 综合克隆验收（生产库只读、不实跑计算）")
    p.add_argument("--copy-db", required=True, help="副本库名（必须过 *_verify/_test/_sandbox 白名单）")
    p.add_argument("--site", default="DEMO")
    p.add_argument("--case", default=None)
    p.add_argument("--directions", default="10", help="新 CFD 的风向（须避开已占用组合）")
    p.add_argument("--stability", type=int, default=2)
    p.add_argument("--clone-from", default="综合5")
    p.add_argument("--name", default="综合6")
    p.add_argument("--configuration", default=synth.DEFAULT_CONFIGURATION,
                   help="风机配置名；克隆源的元素快照必须覆盖它")
    p.add_argument("--out-dir", default=None)
    p.add_argument("--skip-build", action="store_true", help="复用已存在的副本库")
    p.add_argument("--replace-copy", action="store_true",
                   help="允许用 REPLACE 覆盖已存在的同名副本库（默认拒绝）")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    refusal = guard(args.copy_db)
    if refusal:
        log("[FAIL] 前置守卫: " + refusal)
        return 2

    # .bak/.mdf 路径要交给 sqlcmd 所在的 SQL Server 进程打开，必须是绝对路径
    out = (Path(args.out_dir) if args.out_dir
           else Path.cwd() / "mup_formfill_verify").resolve()
    out.mkdir(parents=True, exist_ok=True)
    report: dict[str, object] = {"copy_db": args.copy_db, "checks": [], "artifacts": {}}

    def check(name: str, passed: bool, detail: str = "") -> bool:
        report["checks"].append({"name": name, "ok": bool(passed), "detail": detail})
        log(("  [OK]   " if passed else "  [FAIL] ") + name + (" :: " + detail if detail else ""))
        return bool(passed)

    if not args.skip_build:
        built, why = build_copy_db(args.copy_db, out, replace=args.replace_copy)
        check("建副本库（COPY_ONLY backup → restore，只写白名单名）", built, why)
        if not built:
            return 2

    # 1) 生产基线（写前）——本脚本此后对生产只有 SELECT
    prod_before = fingerprint(PROD_DB)
    copy_before = fingerprint(args.copy_db)
    check("副本库与生产基线一致（还原保真）",
          not diff_fingerprint(prod_before, copy_before),
          "diff=%s" % (diff_fingerprint(prod_before, copy_before) or "NONE"))

    result_before = {t: copy_before[t][0] for t in RESULT_TABLES if t in copy_before}
    cfd_before = int(copy_before["CFD"][0])
    wra_before = int(copy_before["WRAAnalysis"][0])

    # 2) 表单建 CFD 对象：先 dry-run，再 apply（都只打副本库）
    directions = [int(x) for x in str(args.directions).replace("，", ",").split(",") if x.strip()]
    cfd_spec = cfd.CfdSpec(site=args.site, case=args.case, directions=directions,
                           stability=int(args.stability))
    dry = cfd.run(cfd_spec, args.copy_db, apply=False, out_dir=out / "cfd_dry")
    check("CFD dry-run 出计划", dry.ok, dry.message)
    applied = cfd.run(cfd_spec, args.copy_db, apply=True, out_dir=out / "cfd_apply")
    check("CFD apply 写入并自校验通过", applied.ok, applied.message)
    report["artifacts"]["cfd"] = {"work_dir": applied.data.get("work_dir"),
                                  "plan": applied.data.get("plan")}
    if not applied.ok:
        log("[FAIL] CFD 写入失败，后续断言无意义: " + applied.message)
        return 1

    # 2b) 创建期占位行不变量（2026-11-08 CFD UI 复盘 §4.2）：逐对象恰 1+1 行、Id 匹配计划、
    # ExecutionStatus=0、其余结果列全 NULL。两表不参与步骤 5 的「结果表零增量」对账。
    for label, passed, detail in cfd_placeholder_checks(
            applied.data.get("plan") or {}, directions,
            lambda sql: count(args.copy_db, sql)):
        check(label, passed, detail)

    # 3) 克隆综合5 建综合6
    syn_spec = synth.SynthesisSpec(site=args.site, case=args.case, name=args.name,
                                   clone_from=args.clone_from,
                                   configuration=args.configuration)
    syn_dry = synth.run(syn_spec, args.copy_db, apply=False, out_dir=out / "syn_dry")
    check("综合 dry-run 出计划", syn_dry.ok,
          "%s %s" % (syn_dry.message, json.dumps(syn_dry.data.get("plan", {}),
                                                 ensure_ascii=False)[:200]))
    if not syn_dry.ok:
        log("[FAIL] 综合计划失败: " + syn_dry.message)
        return 1
    syn_applied = synth.run(syn_spec, args.copy_db, apply=True, out_dir=out / "syn_apply")
    check("综合 apply 写入并自校验通过", syn_applied.ok, syn_applied.message)
    report["artifacts"]["synthesis"] = {"plan": syn_applied.data.get("plan")}
    if not syn_applied.ok:
        log("[FAIL] 综合写入失败: " + syn_applied.message)
        return 1

    # 4) 副本库对象侧验收
    cfd_after = count(args.copy_db, "SELECT COUNT(*) FROM dbo.CFD;")
    co_after = count(args.copy_db, "SELECT COUNT(*) FROM dbo.ComputationObject "
                                   "WHERE Discriminator='DASCFDObject';")
    check("CFD 对象数 %d → %d" % (cfd_before, cfd_before + 1),
          cfd_after == cfd_before + 1, "实测 %d；DASCFDObject 计算对象 %d" % (cfd_after, co_after))
    wra_row = mw._query_rows(
        args.copy_db,
        "SELECT CAST(w.SynthesisNumber AS varchar(10)), ISNULL(w.Name,'') FROM dbo.WRAAnalysis w "
        "WHERE w.Name=" + mw._sql_text(args.name) + ";")
    check("新综合 %s 已落库且 SynthesisNumber=%d+1" % (args.name, wra_before),
          bool(wra_row) and wra_row[0][0] == str(wra_before + 1),
          "实测 %s" % (wra_row[0] if wra_row else "无行"))
    new_id = mw._query_rows(
        args.copy_db, "SELECT Id FROM dbo.WRAAnalysis WHERE Name="
                      + mw._sql_text(args.name) + ";")[0][0]
    src_id = mw._query_rows(
        args.copy_db, "SELECT a.Id FROM dbo.WRAAnalysis a "
                      "JOIN dbo.ComputationObject c ON c.Id=a.ComputationObject_Id "
                      "WHERE a.Name=" + mw._sql_text(args.clone_from) + ";")[0][0]
    attach = {}
    for table, clause in ATTACHED_COUNTS:
        src_n = count(args.copy_db, "SELECT COUNT(*) FROM dbo.%s WHERE %s;"
                      % (table, clause.format(id=mw._sql_literal(src_id))))
        new_n = count(args.copy_db, "SELECT COUNT(*) FROM dbo.%s WHERE %s;"
                      % (table, clause.format(id=mw._sql_literal(new_id))))
        attach[table] = {"source": src_n, "new": new_n}
    links = attach["WRAAnalysis_CFDs"]["new"]
    check("新综合带 WRAAnalysis_CFDs 链接", links > 0,
          "%d 条（克隆源 %d 条；新 CFD 对象也在本工况候选集里，所以会多 1）"
          % (links, attach["WRAAnalysis_CFDs"]["source"]))
    non_cfd = {k: v for k, v in attach.items() if k != "WRAAnalysis_CFDs"}
    check("附属表逐表非空且与克隆源一致",
          all(v["source"] >= 0 and v["new"] == v["source"] for v in non_cfd.values()),
          json.dumps(non_cfd, ensure_ascii=False))
    report["artifacts"]["attached"] = attach
    # 新建综合必须恰有 1 行未计算状态行，其余结果字段为 NULL（GUI 金样形状）
    out_ok = count(args.copy_db,
                   "SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id=%s "
                   "AND ExecutionStatus=0 AND ErrorCode IS NULL AND Date IS NULL;"
                   % mw._sql_literal(new_id))
    check("新综合恰有 1 行 WROutputs 未计算状态行", out_ok == 1,
          "实测 %d 行" % out_ok)
    # 新综合的每个风机元素必须引用本综合自己的 WRAWTType 快照（禁止跨综合悬挂）
    wt_external = count(args.copy_db,
                        "SELECT COUNT(*) FROM dbo.WRAAnalysisElements e "
                        "WHERE e.WRAAnalysis_Id=%s AND e.WindTurbineType_Id IS NOT NULL "
                        "AND e.WindTurbineType_Id NOT IN "
                        "(SELECT Id FROM dbo.WRAWTType WHERE WRAAnalysis_Id=%s);"
                        % (mw._sql_literal(new_id), mw._sql_literal(new_id)))
    check("新综合风机机型引用全部内部闭合", wt_external == 0,
          "跨综合引用 %d 个" % wt_external)
    report["artifacts"]["wt_type_rows"] = attach["WRAWTType"]

    # 5) 红线：没有实跑计算
    result_after = {t: count(args.copy_db, "SELECT COUNT(*) FROM dbo.%s;" % t)
                    for t in RESULT_TABLES}
    moved = {t: (result_before[t], result_after[t]) for t in RESULT_TABLES
             if t in result_before and int(result_before[t]) != result_after[t]}
    check("计算侧结果表零增量（未触发求解器）", not moved,
          "changed=%s" % (moved or "NONE"))

    # 6) 红线：生产零变化
    prod_after = fingerprint(PROD_DB)
    prod_diff = diff_fingerprint(prod_before, prod_after)
    check("生产库逐表行数+校验和零变化", not prod_diff,
          "changed=%s（共 %d 张 dbo 表）" % (prod_diff, len(prod_after)))

    ok = all(c["ok"] for c in report["checks"])
    report["verdict"] = "succeeded" if ok else "failed"
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2,
                                                default=str), encoding="utf-8")
    if args.json:
        log(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    log("[RESULT] %s · 报告 %s" % (report["verdict"], out / "report.json"))
    log("⛔ 本轮只证明「对象建起来了」；MUP 认不认、能不能算属 GUI/算验轮，未做。")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
