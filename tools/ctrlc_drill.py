# -*- coding: utf-8 -*-
"""受控 Ctrl-C 演练：在副本库上跑到 large-park 写盘时中断，验证自动回滚与零遗留。

与单测的区别：这里是真的 `mup_excel_build.main(--apply)`、真的 SQL、真的写盘。
watchdog 每 20ms 扫临时工作区的 `DATAFILES/LARGEPARK/*_largePark.json`，文件出现后
再等 `delay_s`，向主线程注入 `KeyboardInterrupt`——等价于终端 Ctrl-C 打断
`subprocess.run`，子写者进程被 kill。

安全边界：
  · 只接受 `*_verify/_test/_sandbox` 副本库，且拒绝生产库名；
  · 先用 COPY_ONLY 备份生产库再 RESTORE 成该副本库（不写生产库）；
  · 只写临时 `local_ctrlc_*` 工作区与 `_verify_out/ctrlc_drill_*`；
  · 不启动 MUP GUI、不碰 HASP、不跑 CFD/WRA；
  · 成功后 DROP 副本库（`--keep-db` 可保留以便人工复核）。

用法：
    python tools/ctrlc_drill.py
    python tools/ctrlc_drill.py --db MUPLocalDb_ctrlc_drill_verify \
        --result _verify_out/ctrlc_drill_result.json --delays 0.02,0.10,0.35
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import shutil
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import mup_excel_build as meb  # noqa: E402
import mup_weather_import as mw  # noqa: E402
import tools.verify_fullchain_e2e as e2e  # noqa: E402
from tools.verify_form_fill_datalayer import build_copy_db  # noqa: E402

DRILL_DB = "MUPLocalDb_ctrlc_drill_verify"
SAMPLE = REPO / "samples" / "e2e_fullchain_sample.xlsx"

ZERO_DB_STATE = {"projects": 0, "sites": 0, "parks": 0, "files": 0}
# 中断落点：写者仍在 large-park 调用 in-flight，还是调用已成功返回、撤销面已登记。
WINDOW_IN_FLIGHT = "in_flight"
WINDOW_POST_REGISTRATION = "post_registration"
WINDOW_NONE = "none"


def classify_window(interrupted, interrupted_items) -> str:
    """按 rollback_plan 的 interrupted 标记判断 Ctrl-C 落在哪个窗口。

    `in_flight` 走 in_flight 恢复面（largepark_plan.json + files_journal），
    `post_registration` 走已登记的 rollback_plan/文件 journal。两者都必须零残留，
    但只有前者覆盖「写者未返回」的文件面恢复路径。
    """
    if not interrupted:
        return WINDOW_NONE
    if any(i.get("sheet") == "large-park" for i in (interrupted_items or [])):
        return WINDOW_IN_FLIGHT
    return WINDOW_POST_REGISTRATION


def failed_assertions(result: dict) -> list:
    """List every unmet drill assertion, so a false verdict says why.

    `ok` 仍是严格判据：必须证明 large-park 调用 in-flight 被打断（文件面恢复路径）。
    落在相邻窗口的零残留运行会列出 `large-park in-flight`，不会被误读成"有残留"。
    """
    failed = []
    if not result.get("watchdog_fired"):
        failed.append("watchdog_fired")
    if not result.get("interrupted"):
        failed.append("interrupted")
    if not result.get("covers_file_journal_live"):
        failed.append("large-park in-flight（文件面未被 in-flight 打断）")
    if not (result.get("interrupt_rollback") or {}).get("ok"):
        failed.append("interrupt_rollback")
    if result.get("leftover_files"):
        failed.append("leftover_files")
    if result.get("file_still_exists"):
        failed.append("file_still_exists")
    if result.get("fingerprint_diff"):
        failed.append("fingerprint_diff")
    if result.get("db_state") != ZERO_DB_STATE:
        failed.append("db_state")
    return failed


def new_vault() -> Path:
    base = Path(tempfile.mkdtemp(prefix="ctrlc_drill_"))
    vault = base / ("local_ctrlc_" + uuid.uuid4().hex[:12])
    vault.mkdir(parents=True)
    return vault


def watch_and_interrupt(vault: Path, delay: float, fired: dict) -> None:
    lp_dir = vault / "DATAFILES" / "LARGEPARK"
    deadline = time.time() + 600
    while time.time() < deadline:
        files = list(lp_dir.glob("*_largePark.json")) if lp_dir.is_dir() else []
        if files:
            fired["file"] = str(files[0])
            fired["seen_at"] = time.time()
            time.sleep(delay)
            fired["interrupt_at"] = time.time()
            fired["fired"] = True
            import _thread
            _thread.interrupt_main()
            return
        time.sleep(0.02)


def db_state(db: str) -> dict:
    def count(sql):
        rows = mw._query_rows(db, sql)
        return int(rows[0][0]) if rows else -1
    return {
        "projects": count("SELECT COUNT(*) FROM dbo.Projects WHERE Name='E2E_FULLCHAIN';"),
        "sites": count("SELECT COUNT(*) FROM dbo.Sites WHERE Name={};"
                       .format(mw._sql_text("E2E站"))),
        "parks": count("SELECT COUNT(*) FROM dbo.WRAAnalysisLargeParkConfiguration "
                       "WHERE LargeParkParameters_Name={};".format(mw._sql_text("E2E_PARK"))),
        "files": count("SELECT COUNT(*) FROM dbo.Files WHERE LargeParkFile_Id IS NOT NULL;"),
    }


def attempt(delay: float, tag: str, baseline: dict, db: str, excel: Path) -> dict:
    out_dir = REPO / "_verify_out" / ("ctrlc_drill_" + tag)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    vault = new_vault()
    sandbox_vault = out_dir / "sandbox_vault"
    sandbox_vault.mkdir(parents=True)
    fired: dict = {"fired": False}
    t = threading.Thread(target=watch_and_interrupt, args=(vault, delay, fired), daemon=True)
    t.start()
    buf = io.StringIO()
    t0 = time.time()
    with contextlib.redirect_stdout(buf):
        rc = meb.main(["--excel", str(excel), "--db", db, "--apply",
                       "--out-dir", str(out_dir), "--mup-vault-root", str(vault),
                       "--vault-root", str(sandbox_vault)])
    elapsed = time.time() - t0
    t.join(timeout=5)
    manifest_path = out_dir / "excel_build_manifest.json"
    report = (json.loads(manifest_path.read_text(encoding="utf-8"))
              if manifest_path.is_file() else {})
    plan = report.get("rollback_plan") or []
    interrupted_items = [i for i in plan if i.get("interrupted")]
    lp_items = [i for i in interrupted_items if i.get("sheet") == "large-park"]
    after = e2e.fingerprint(db)
    diff = e2e.diff_fingerprint(baseline, after)
    file_path = lp_items[0].get("file_path") if lp_items else ""
    result = {
        "tag": tag, "delay_s": delay, "rc": rc, "elapsed_s": round(elapsed, 2),
        "watchdog_fired": fired.get("fired", False),
        "watchdog_file": fired.get("file", ""),
        "interrupt_after_file_ms": round(1000 * (fired.get("interrupt_at", 0) - fired["seen_at"]), 1)
        if fired.get("seen_at") else None,
        "manifest_exists": manifest_path.is_file(),
        "interrupted": report.get("interrupted"),
        "stopped": report.get("stopped"),
        "interrupt_rollback": report.get("interrupt_rollback"),
        "interrupted_items": [{"sheet": i.get("sheet"), "order": i.get("order"),
                               "sql_path": i.get("sql_path"),
                               "file_path": i.get("file_path")} for i in interrupted_items],
        "leftover_files": report.get("leftover_files"),
        "file_path": file_path,
        "file_still_exists": bool(file_path) and Path(file_path).exists(),
        "fingerprint_diff": diff,
        "db_state": db_state(db),
        "log_tail": buf.getvalue().splitlines()[-25:],
    }
    result["window"] = classify_window(result["interrupted"], result["interrupted_items"])
    result["covers_file_journal_live"] = result["window"] == WINDOW_IN_FLIGHT
    result["failed_assertions"] = failed_assertions(result)
    result["ok"] = not result["failed_assertions"]
    return result


def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="副本库上的受控 Ctrl-C 中断/回滚演练")
    p.add_argument("--db", default=DRILL_DB, help="副本库名（必须以 _verify/_test/_sandbox 结尾）")
    p.add_argument("--excel", type=Path, default=SAMPLE, help="全链样例工作簿")
    p.add_argument("--result", type=Path,
                   default=REPO / "_verify_out" / "ctrlc_drill_result.json")
    p.add_argument("--delays", default="0.02,0.10,0.35",
                   help="文件出现后注入中断的秒数序列，首个成功即停止")
    p.add_argument("--keep-db", action="store_true", help="成功后不 DROP 副本库")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    db = str(args.db).strip()
    if mw.is_prod_db(db) or not mw.apply_ok(db):
        print("[FAIL] 只允许 *_verify/_test/_sandbox 副本库，且不能是生产库: {}".format(db))
        return 2
    excel = Path(args.excel)
    if not excel.is_file():
        print("[FAIL] 样例工作簿不存在: {}".format(excel))
        return 2
    delays = [float(x) for x in args.delays.split(",") if x.strip()]
    out = {"db": db, "attempts": []}
    ok, why = build_copy_db(db, REPO / "_verify_out" / "ctrlc_drill_src", replace=True)
    out["build_copy"] = {"ok": ok, "why": why}
    if not ok:
        args.result.parent.mkdir(parents=True, exist_ok=True)
        args.result.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1
    baseline = e2e.fingerprint(db)
    for index, delay in enumerate(delays):
        tag = chr(ord("a") + index)
        result = attempt(delay, tag, baseline, db, excel)
        out["attempts"].append(result)
        if result["ok"]:
            break
        # 失败重试前重建副本库，避免上一轮残留干扰指纹。
        ok, why = build_copy_db(db, REPO / "_verify_out" / "ctrlc_drill_src", replace=True)
        out["rebuild_" + tag] = {"ok": ok, "why": why}
        if not ok:
            break
        baseline = e2e.fingerprint(db)
    out["ok"] = bool(out["attempts"] and out["attempts"][-1]["ok"])
    args.result.parent.mkdir(parents=True, exist_ok=True)
    args.result.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k != "attempts"},
                     ensure_ascii=False, indent=2))
    for item in out["attempts"]:
        print("attempt", item["tag"], "delay", item["delay_s"], "ok", item["ok"],
              "window", item.get("window"), "rc", item["rc"],
              "interrupted", item["interrupted"],
              "rb", (item.get("interrupt_rollback") or {}).get("ok"),
              "leftovers", item.get("leftover_files"),
              "file_still", item.get("file_still_exists"), "diff", item.get("fingerprint_diff"))
        if item.get("failed_assertions"):
            print("  failed_assertions:", "; ".join(item["failed_assertions"]))
    if out["ok"] and not args.keep_db:
        mw._run_sql("master", "ALTER DATABASE [{}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                              "DROP DATABASE [{}];".format(db, db), timeout=120)
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
