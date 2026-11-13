#!/usr/bin/env python3
# encoding: utf-8
"""单工作簿全链 E2E 常驻回归：apply → 逐项 DB 断言 → GUI 抽查清单 → 级联回滚 → 基线等值。

红线与核心约束：
  1. 生产库 MUPLocalDb 严格只读（仅允许 SELECT 与 BACKUP WITH COPY_ONLY）。
  2. 目标数据库必须以 _verify/_test/_sandbox 结尾（mw.apply_ok 白名单）。
  3. 不启动/连接/点击 MUP GUI，不切库，不触许可，不改 user.config。
  4. 绝不把「日志成功」当断言，每一步结果均以 DB SELECT 与磁盘文件字节为准。
  5. 级联回滚通过 mup_excel_build --rollback-manifest 逆序撤销，并断言每表等值与文件清理。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_largepark_import as lp
import mup_excel_build as meb
import mup_paths
import mup_weather_import as mw
from tools.verify_form_fill_datalayer import (
    CFD_OUTPUTS_NULL_COLUMNS,
    POST_CFD_OUTPUTS_NULL_COLUMNS,
    build_copy_db,
    cfd_placeholder_checks,
    diff_fingerprint,
    fingerprint,
    guard,
    log,
)

DEFAULT_COPY_DB = "MUPLocalDb_e2e_zcode_verify"
DEFAULT_EXCEL = ROOT / "samples" / "e2e_fullchain_sample.xlsx"
DEFAULT_PARK_GEOJSON = ROOT / "samples" / "e2e_fullchain_park.geojson"

# export-result 只对 Vault 里已有真实 .wrp 的既有工程配置独立样例；全链样例新建的
# 站点没有计算产物，故意不放导出行，避免伪造产物把该步从 failed 洗成绿灯。
MANUAL_GATES = ("export-result",)

# 计算侧结果表（不许产生计算产物，写后增量必须为 0）
CALC_RESULT_TABLES = (
    "CFDResultFiles",
    "CFDInputFiles",
    "WRAnalysisResultFiles",
    "WindResourceMaps",
)


def count(db: str, sql: str) -> int:
    """执行单个整数计数的 SQL。"""
    rows = mw._query_rows(db, sql)
    return int(rows[0][0]) if rows and rows[0] and rows[0][0] is not None else -1


def resolve_mup_vault_root(explicit: Optional[Path]) -> tuple[Optional[Path], str]:
    """解析 MUP vault 根。不可用返回 (None, 错误文案)。

    显式为 None 时走 mup_paths.vault_root()（唯一解析器）；空串不当成当前目录。
    """
    if explicit is not None:
        raw = str(explicit)
    else:
        raw = mup_paths.vault_root() or ""
    raw = (raw or "").strip()
    if not raw:
        return None, (
            "MUP vault 根不可用 (mup_paths.vault_root() 返回空)。"
            "请显式指定 --mup-vault-root <MUP 用户工作区根目录>，"
            '例如 --mup-vault-root "H:\\ProgramData\\Meteodyn\\MUP\\local_<用户>_<GUID>"'
        )
    path = Path(raw)
    if not path.is_dir():
        return None, (
            f"MUP vault 根目录不存在: {path}。"
            "请用 --mup-vault-root <路径> 指向已存在的 MUP 用户工作区根目录 "
            "(local_<用户>_<GUID>)。"
        )
    return path.resolve(), ""


def manual_gate_summary_lines() -> list[str]:
    """最终汇总里的人工门行（脚本不执行、不计入 all_assertions_passed）。"""
    return [f"未验证（人工门）: {name}" for name in MANUAL_GATES]


def generate_gui_spotcheck_md(out_path: Path, data: dict[str, Any]) -> None:
    """生成 GUI 抽查清单 markdown 文件（脚本不启动 MUP，仅供人工查验）。"""
    proj_name = data.get("project_name", "E2E_FULLCHAIN")
    site_name = data.get("site_name", "E2E站")
    case_name = data.get("case_name", "WT")
    synth_name = data.get("synthesis_name", "E2E_SYNTHESIS")
    park_name = data.get("park_name", "E2E_PARK")

    content = f"""# MUP GUI 抽查清单（E2E 全链常驻回归）

> **声明：本清单由 `tools/verify_fullchain_e2e.py` 静态生成；GUI 抽查未由本脚本执行（脚本不启动 MUP、不切库、不触 HASP 许可）。**
> 
> 生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}
> 目标副本库: `{data.get('db', '')}`

---

## 逐板块抽查指引

| # | 板块 / 对象 | MUP GUI 查看路径 | 预期对象与关键属性 | 核对方式 |
|---|---|---|---|---|
| 1 | **工程 (Project)** | 导航面板 → 工程列表 → 选中 `{proj_name}` | 工程名 `{proj_name}`，纬度 39.9042，经度 116.4074，私有访问权限 | 检查属性窗口 |
| 2 | **站点 (Site)** | 站点树 → 展开 `{site_name}` | 站点 `{site_name}`，工况 `{case_name}`，中心 (38561500, 3165100)，半径 3000m | 检查站点树与平面视图 |
| 3 | **地形 (Terrain)** | `{site_name}` 属性 → 环境数据 → 地形数据 | 挂载数据源 `NASADEM30m`，单位米 (Unit=10000)，OGC 流模式 | 检查数据源配置列表 |
| 4 | **气象 (Weather)** | 气象库 → 展开气候对象 `M1` | 经纬度 (39.9042, 116.4074)，高程 50m，基准高度 80m，源 `testMESO` | 检查风向玫瑰图与时间序列 |
| 5 | **机型 (Turbine)** | 机型库 → 选中 `WT6250D220-Sample` | 型号 `WT6250D220`，版本 `Cp0.429`，制造商中国，功率/推力曲线正常 | 检查机型属性与曲线图 |
| 6 | **元素 (Element)** | `{site_name}` → `{case_name}` → 元素管理 | 测风塔 `M1`、风机 `T01`、风机 `T02` 均在 `CaseElementConfiguration` 配置中 | 检查元素列表与三维坐标 |
| 7 | **绘图 (Mapping)** | `{site_name}` → `{case_name}` → 绘图网格 | 包含网格 `Mapping1`，高度 125m，步长 100m，覆盖两台风机与测风塔 | 检查网格线框 |
| 8 | **CFD 计算 (CFD)** | `{site_name}` → `{case_name}` → CFD 计算 | 包含 10° 与 190° 两个计算对象，稳定度 2，KL 模型，状态为「未计算」 | 检查计算树状态 |
| 9 | **综合 (Synthesis)** | `{site_name}` → `{case_name}` → 综合评估 | 综合名称 `{synth_name}`，参考气象 `M1`，状态为「未计算」 | 检查综合属性 |
| 10 | **限功率 (Curtailment)** | `{synth_name}` → 属性/控制策略 | 规则 `Rule_Shutdown`，风速 > 999 m/s 停机，绑定所有风机 | 检查限功率规则列表 |
| 11 | **大风场尾流 (Large Park)** | `{synth_name}` → 大风场尾流 | 开关启用，场区 `{park_name}`，H=100m，D=220m，多边形覆盖 T01/T02 | 检查场区多边形与参数 |

---

## 人工门（脚本不执行）

- **export-result**：需要 Vault 里已有真实 `.wrp` 计算产物；全链样例新建站点故意不配
  导出行。本脚本不执行该步骤，**验收结论不得把它算作通过**，需人工对已有计算产物的
  工程单独验证。

---
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")


def scan_unrolled_largepark_leftovers(search_dirs: list[Path]) -> list[dict[str, Any]]:
    """检查既有 manifest 是否有未回滚的大风场段落，只做检测，不删除任何文件。"""
    leftovers: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    for s_dir in search_dirs:
        if not s_dir.is_dir():
            continue
        for manifest_path in s_dir.glob("**/excel_build_manifest.json"):
            try:
                manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(manifest_data, dict):
                continue

            rb_report_path = manifest_path.parent / "rollback_report.json"
            rb_ok = False
            if rb_report_path.is_file():
                try:
                    rb_data = json.loads(rb_report_path.read_text(encoding="utf-8"))
                    rb_ok = bool(rb_data.get("ok"))
                except Exception:
                    rb_ok = False

            if rb_ok:
                continue

            for seg in manifest_data.get("rollback_plan", []):
                if seg.get("sheet") == "large-park" and seg.get("file_path"):
                    fp = Path(seg["file_path"])
                    if fp.is_file() and str(fp) not in seen_files:
                        seen_files.add(str(fp))
                        leftovers.append({
                            "manifest": str(manifest_path),
                            "file_path": str(fp),
                            "file_id": seg.get("file_id"),
                        })
    return leftovers


def run_apply(
    excel_path: Path, db: str, mup_vault_root: Path, out_dir: Path, vault_root: Optional[Path] = None
) -> tuple[bool, dict[str, Any], str]:
    """通过 mup_excel_build.py 执行全链 apply。返回 (ok, manifest_json, raw_stdout)。"""
    sandbox_vault = (vault_root if vault_root else out_dir / "sandbox_vault").resolve()
    sandbox_vault.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(ROOT / "mup_excel_build.py"),
        "--excel",
        str(excel_path),
        "--db",
        db,
        "--mup-vault-root",
        str(mup_vault_root),
        "--vault-root",
        str(sandbox_vault),
        "--apply",
        "--out-dir",
        str(out_dir),
        "--json",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
    raw_stdout = proc.stdout.strip()
    manifest_data: dict[str, Any] = {}
    try:
        manifest_data = json.loads(raw_stdout)
    except Exception:
        # 如果 stdout 含有非 json 输出，尝试找 json 块
        idx = raw_stdout.find("{")
        if idx >= 0:
            try:
                manifest_data = json.loads(raw_stdout[idx:])
            except Exception:
                pass
    ok = (proc.returncode == 0) and bool(manifest_data.get("ok"))
    return ok, manifest_data, raw_stdout or proc.stderr


def run_cascade_rollback(manifest_path: Path, db: str) -> tuple[bool, dict[str, Any], str]:
    """通过 mup_excel_build.py --rollback-manifest 逆序级联回滚。"""
    cmd = [
        sys.executable,
        str(ROOT / "mup_excel_build.py"),
        "--rollback-manifest",
        str(manifest_path),
        "--db",
        db,
        "--apply",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
    raw_out = proc.stdout.strip() or proc.stderr.strip()
    ok = proc.returncode == 0
    rollback_report: dict[str, Any] = {}
    report_file = manifest_path.parent / "rollback_report.json"
    if report_file.is_file():
        try:
            rollback_report = json.loads(report_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    return ok, rollback_report, raw_out


def run_e2e_verification(
    copy_db: str = DEFAULT_COPY_DB,
    excel_path: Path = DEFAULT_EXCEL,
    mup_vault_root: Optional[Path] = None,
    vault_root: Optional[Path] = None,
    out_dir: Optional[Path] = None,
    skip_build: bool = False,
    replace_copy: bool = False,
    drop_copy: bool = False,
    gui_gate_file: Optional[Path] = None,
) -> tuple[int, dict[str, Any]]:
    """核心回归执行流程。返回 (exit_code, full_report)。"""
    # 0. vault 根 fail-closed：解析失败/目录不存在时在任何写操作之前退出。
    mup_vault_root, vault_err = resolve_mup_vault_root(mup_vault_root)
    if vault_err:
        log("[FAIL] " + vault_err)
        return 2, {"ok": False, "stage": "vault_root", "error": vault_err}

    refusal = guard(copy_db)
    if refusal:
        log("[FAIL] 前置守卫拒绝: " + refusal)
        return 2, {"ok": False, "stage": "guard", "error": refusal}

    run_id = time.strftime("%Y%m%d_%H%M%S")
    out_dir_path = (out_dir if out_dir else ROOT / "_verify_out" / f"fullchain_{run_id}").resolve()
    out_dir_path.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "ok": False,
        "copy_db": copy_db,
        "excel": str(excel_path),
        "mup_vault_root": str(mup_vault_root),
        "out_dir": str(out_dir_path),
        "checks": [],
        "steps": {},
        "artifacts": {},
        "baseline": {},
    }

    def check(name: str, passed: bool, detail: str = "") -> bool:
        report["checks"].append({"name": name, "ok": bool(passed), "detail": detail})
        status_tag = "  [OK]   " if passed else "  [FAIL] "
        log(status_tag + name + (f" :: {detail}" if detail else ""))
        return bool(passed)

    # 0. 启动前检测未回滚大风场遗留（P1-3：仅提示，不自动删除任何文件）
    search_dirs = [out_dir_path.parent, ROOT / "_verify_out"]
    startup_leftovers = scan_unrolled_largepark_leftovers(search_dirs)
    if startup_leftovers:
        log(f"  [WARN] 启动检测：发现 {len(startup_leftovers)} 个既有未回滚大风场遗留文件 (不自动删除，仅列出路径):")
        for item in startup_leftovers:
            log(f"         - 路径: {item['file_path']} (来源 manifest: {item['manifest']})")
    report["leftover_largepark_detected_at_startup"] = startup_leftovers

    # 1. 还原副本库
    if not skip_build:
        built, why = build_copy_db(copy_db, out_dir_path, replace=replace_copy)
        check("1. 建副本库 (COPY_ONLY backup -> restore 白名单库)", built, why)
        if not built:
            return 2, report
    else:
        check("1. 跳过建副本库 (复用既有副本库)", True, f"copy_db={copy_db}")

    # 2. 写前基线
    log("  [..] 采集写前基线指纹...")
    baseline_before = fingerprint(copy_db)
    report["baseline"]["before"] = {k: list(v) for k, v in baseline_before.items()}
    check(f"2. 写前基线采集完成 (覆盖 {len(baseline_before)} 张表)", len(baseline_before) > 0)

    # 2.5 参考气象前置检查：synthesis 行的 reference-climatology 必须已在目标库存在；
    # 缺失则 fail-closed，避免 apply 已写完全链后才在 4.4 断言处失败。
    # 范围仅限参考气象；element-climatology（塔=气象名|Id）仍由综合写者 plan 阶段校验，
    # 不在本检查内，勿把本步宣称为“全部气象依赖已预检”。
    try:
        wb_tables, _wb_warnings, _wb_base_dirs = meb.parse_workbook(excel_path)
    except Exception as exc:
        msg = f"气象前置检查无法解析样例工作簿 {excel_path}: {exc}"
        log("  [FAIL] " + msg)
        report["stage"] = "climatology_precheck"
        report["error"] = msg
        return 2, report
    ref_clims = sorted({
        str(row["reference-climatology"]).strip()
        for row in wb_tables.get("synthesis", [])
        if row.get("reference-climatology")
    })
    if ref_clims:
        missing_clims = [
            name for name in ref_clims
            if count(
                copy_db,
                "SELECT COUNT(*) FROM dbo.Climatologies WHERE Name='%s';"
                % name.replace("'", "''"),
            ) <= 0
        ]
        if missing_clims:
            msg = (
                "目标库缺少样例综合配置的参考气象: "
                + "、".join(missing_clims)
                + "。该样例依赖目标库已有气象，请换包含该气象的库，或先跑 seed 建气象。"
            )
            log("  [FAIL] 参考气象前置检查未通过: " + msg)
            report["stage"] = "climatology_precheck"
            report["error"] = msg
            report["missing_climatologies"] = missing_clims
            return 2, report
    log(
        "  [OK] 参考气象前置检查通过 (reference-climatology: "
        + (", ".join(ref_clims) if ref_clims else "无")
        + ")"
    )

    # 3. 执行 Apply
    manifest_path = out_dir_path / "excel_build_manifest.json"
    site_id = ""
    case_id = ""
    config_id = ""
    clim_id = ""
    wt_id = ""
    wra_id = ""
    lp_file_path: Optional[Path] = None
    all_assertions_passed = True

    try:
        log("  [..] 调用 mup_excel_build.py 执行全链 Apply...")
        apply_ok, manifest_data, raw_stdout = run_apply(
            excel_path, copy_db, mup_vault_root, out_dir_path, vault_root=vault_root
        )
        report["artifacts"]["manifest_path"] = str(manifest_path)
        report["steps"]["apply"] = {
            "ok": apply_ok,
            "manifest_path": str(manifest_path) if manifest_path.is_file() else "",
            "stopped": manifest_data.get("stopped"),
            "raw_stdout_snippet": raw_stdout[:500] if raw_stdout else "",
        }
        check(
            "3. 全链 Apply 编排执行",
            apply_ok,
            f"stopped={manifest_data.get('stopped')}, manifest_exists={manifest_path.is_file()}",
        )

        # 4. 逐步数据库与文件断言
        log("  [..] 开始逐步数据库与文件断言 (纯 SQL / 磁盘字节)...")

        if apply_ok:
            log("  [..] 采集 Apply 后基线指纹...")
            baseline_after_apply = fingerprint(copy_db)
            report["baseline"]["after_apply"] = {k: list(v) for k, v in baseline_after_apply.items()}
            # 4.1 Project
            proj_n = count(copy_db, "SELECT COUNT(*) FROM dbo.Projects WHERE Name='E2E_FULLCHAIN';")
            all_assertions_passed &= check("4.1 dbo.Projects 工程存在且 Name='E2E_FULLCHAIN'", proj_n == 1, f"count={proj_n}")

            # 4.2 Site & Case & Configuration
            site_rows = mw._query_rows(copy_db, f"SELECT Id FROM dbo.Sites WHERE Name={mw._sql_text('E2E站')};")
            site_id = site_rows[0][0] if site_rows else ""
            all_assertions_passed &= check("4.2.1 dbo.Sites 站点存在且 Name='E2E站'", bool(site_id), f"Id={site_id}")

            if site_id:
                case_rows = mw._query_rows(copy_db, f"SELECT Id FROM dbo.Cases WHERE Parent_Id='{site_id}' AND Name='WT';")
                case_id = case_rows[0][0] if case_rows else ""
                all_assertions_passed &= check("4.2.2 dbo.Cases 工况存在且 Name='WT'", bool(case_id), f"Id={case_id}")

                if case_id:
                    cfg_rows = mw._query_rows(
                        copy_db,
                        f"SELECT Id FROM dbo.Configurations WHERE Case_Id='{case_id}' AND Name='CaseElementConfiguration';",
                    )
                    config_id = cfg_rows[0][0] if cfg_rows else ""
                    all_assertions_passed &= check(
                        "4.2.3 dbo.Configurations 默认配置存在且 Name='CaseElementConfiguration'",
                        bool(config_id),
                        f"Id={config_id}",
                    )

            # 4.3 Terrain 3 行挂载 (EnvironmentData / DataSource / Case_EnvironmentDatas)
            if site_id and case_id:
                env_rows = mw._query_rows(
                    copy_db,
                    f"SELECT Id FROM dbo.EnvironmentData WHERE Parent_Id='{site_id}' "
                    f"AND Discriminator='MTDSiteOrographyData' AND Unit=10000;",
                )
                env_id = env_rows[0][0] if env_rows else ""
                all_assertions_passed &= check("4.3.1 地形 EnvironmentData 行存在 (MTDSiteOrographyData, Unit=10000)", bool(env_id))

                if env_id:
                    ds_n = count(
                        copy_db,
                        f"SELECT COUNT(*) FROM dbo.DataSource WHERE EnvironmentData_Id='{env_id}' "
                        f"AND Discriminator='MTDSiteEnvironmentOgcStreamDataSource';",
                    )
                    all_assertions_passed &= check("4.3.2 地形 DataSource 行存在 (MTDSiteEnvironmentOgcStreamDataSource)", ds_n == 1)

                    ced_n = count(
                        copy_db,
                        f"SELECT COUNT(*) FROM dbo.Case_EnvironmentDatas WHERE CaseId='{case_id}' AND EnvironmentDataId='{env_id}';",
                    )
                    all_assertions_passed &= check("4.3.3 地形 Case_EnvironmentDatas 挂载链接行存在", ced_n == 1)

            # 4.4 Weather
            clim_rows = mw._query_rows(copy_db, "SELECT Id FROM dbo.Climatologies WHERE Name='M1';")
            clim_id = clim_rows[0][0] if clim_rows else ""
            all_assertions_passed &= check("4.4.1 dbo.Climatologies 气象对象存在且 Name='M1'", bool(clim_id))
            if clim_id:
                h_n = count(copy_db, f"SELECT COUNT(*) FROM dbo.ClimatologyHeights WHERE Climatology_Id='{clim_id}';")
                all_assertions_passed &= check("4.4.2 dbo.ClimatologyHeights 气象高度层存在", h_n >= 1, f"heights_count={h_n}")

            # 4.5 Turbine
            wt_rows = mw._query_rows(copy_db, "SELECT Id FROM dbo.WTType WHERE Name='WT6250D220-Sample';")
            wt_id = wt_rows[0][0] if wt_rows else ""
            all_assertions_passed &= check("4.5 dbo.WTType 机型存在且 Name='WT6250D220-Sample'", bool(wt_id))

            # 4.6 Elements
            if site_id:
                el_rows = mw._query_rows(
                    copy_db,
                    f"SELECT Label, Discriminator FROM dbo.Elements WHERE Parent_Id='{site_id}' AND Label IN ('M1', 'T01', 'T02');",
                )
                el_map = {r[0]: r[1] for r in el_rows}
                m1_ok = el_map.get("M1") == "MTDElementMast"
                t01_ok = el_map.get("T01") == "MTDElementWindTurbine"
                t02_ok = el_map.get("T02") == "MTDElementWindTurbine"
                all_assertions_passed &= check(
                    "4.6 元素 M1/T01/T02 均写入且 Discriminator 匹配",
                    m1_ok and t01_ok and t02_ok,
                    f"got={el_map}",
                )

                # 4.6b PCM 断言 (P2-3)：本 case 全部 mast/turbine 元素 PersistentComputationModel 非空且长度大于 0
                pcm_null_cnt = count(
                    copy_db,
                    f"SELECT COUNT(*) FROM dbo.Elements WHERE Parent_Id='{site_id}' "
                    f"AND Discriminator IN ('MTDElementMast', 'MTDElementWindTurbine') "
                    f"AND (PersistentComputationModel IS NULL OR DATALENGTH(PersistentComputationModel) = 0);",
                )
                all_assertions_passed &= check(
                    "4.6b 本 case 全部 mast/turbine 元素 PersistentComputationModel 非空",
                    pcm_null_cnt == 0,
                    f"null_or_empty_count={pcm_null_cnt}",
                )
            else:
                all_assertions_passed &= check("4.6 元素 M1/T01/T02 均写入且 Discriminator 匹配", False, "site_id 缺失")
                all_assertions_passed &= check("4.6b 本 case 全部 mast/turbine 元素 PersistentComputationModel 非空", False, "site_id 缺失")

            # 4.7 Mapping
            if site_id:
                map_n = count(
                    copy_db,
                    f"SELECT COUNT(*) FROM dbo.Elements WHERE Parent_Id='{site_id}' AND Discriminator='MTDElementMapping' AND Label='Mapping1';",
                )
                all_assertions_passed &= check("4.7 绘图网格 Mapping1 存在且 Discriminator='MTDElementMapping'", map_n == 1)

            # 4.8 CFD
            if case_id:
                cfd_rows = mw._query_rows(
                    copy_db,
                    f"SELECT c.Id, c.Direction FROM dbo.CFD c JOIN dbo.ComputationObject co ON co.CFD_Id=c.Id "
                    f"WHERE co.Parent_Id='{case_id}' ORDER BY c.Direction;",
                )
                cfd_dirs = [round(float(r[1]), 1) for r in cfd_rows]
                cfd_ids = [r[0] for r in cfd_rows]
                all_assertions_passed &= check("4.8.1 CFD 计算对象包含方向 [10.0, 190.0]", cfd_dirs == [10.0, 190.0], f"dirs={cfd_dirs}")

                # CFD 占位行检查
                out_null = " AND ".join(f"{col} IS NULL" for col in CFD_OUTPUTS_NULL_COLUMNS)
                post_null = " AND ".join(f"{col} IS NULL" for col in POST_CFD_OUTPUTS_NULL_COLUMNS)
                for cid in cfd_ids:
                    out_cnt = count(
                        copy_db,
                        f"SELECT COUNT(*) FROM dbo.CFDOutputs WHERE CFD_Id='{cid}' AND ExecutionStatus=0 AND {out_null};",
                    )
                    post_cnt = count(
                        copy_db,
                        f"SELECT COUNT(*) FROM dbo.PostCFDOutputs WHERE CFD_Id='{cid}' AND ExecutionStatus=0 AND {post_null};",
                    )
                    all_assertions_passed &= check(
                        f"4.8.2 CFD {cid[:8]} 占位行 (CFDOutputs=1, PostCFDOutputs=1, Status=0, 结果列全NULL)",
                        out_cnt == 1 and post_cnt == 1,
                        f"outputs={out_cnt}, post={post_cnt}",
                    )

            # 4.9 Synthesis
            if case_id:
                wra_rows = mw._query_rows(
                    copy_db,
                    f"SELECT a.Id, a.Name FROM dbo.WRAAnalysis a JOIN dbo.ComputationObject co ON co.Id=a.ComputationObject_Id "
                    f"WHERE co.Parent_Id='{case_id}' AND a.Name='E2E_SYNTHESIS';",
                )
                wra_id = wra_rows[0][0] if wra_rows else ""
                all_assertions_passed &= check("4.9.1 WRAAnalysis 综合对象存在且 Name='E2E_SYNTHESIS'", bool(wra_id))

                if wra_id:
                    wrout_cnt = count(
                        copy_db,
                        f"SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id='{wra_id}' AND ExecutionStatus=0;",
                    )
                    all_assertions_passed &= check("4.9.2 WROutputs 存在恰 1 行未计算态占位 (ExecutionStatus=0)", wrout_cnt == 1)
                else:
                    # P2 收口：综合对象缺失时也保留 4.9.2 失败项，避免断言数量缩水掩盖问题。
                    all_assertions_passed &= check(
                        "4.9.2 WROutputs 存在恰 1 行未计算态占位 (ExecutionStatus=0)",
                        False,
                        "前置 WRAAnalysis 综合对象缺失，无法断言 WROutputs 占位行",
                    )

            # 4.10 Curtailment
            if wra_id:
                curt_rows = mw._query_rows(
                    copy_db,
                    f"SELECT c.Name, o.CurtailmentMode FROM dbo.CurtailmentConstraints c "
                    f"JOIN dbo.CurtailmentOperationModes o ON o.Id=c.OperationMode_Id "
                    f"WHERE c.WRAAnalysis_Id='{wra_id}';",
                )
                curt_ok = len(curt_rows) == 1 and curt_rows[0][0] == "Rule_Shutdown" and str(curt_rows[0][1]) == "0"
                all_assertions_passed &= check("4.10 CurtailmentConstraints 限功率规则匹配 (Rule_Shutdown, mode=0)", curt_ok, f"rows={curt_rows}")

                # P0-1：开关=0 时 GUI 不显示规则；规则行数和开关必须同时核对。
                flag_rows = mw._query_rows(
                    copy_db,
                    f"SELECT Global_ComputeCurtailment FROM dbo.WRAAnalysisParameters "
                    f"WHERE WRAAnalysis_Id='{wra_id}';",
                )
                flag_value = flag_rows[0][0] if flag_rows else None
                all_assertions_passed &= check(
                    "4.10b WRAAnalysisParameters.Global_ComputeCurtailment=1",
                    str(flag_value) == "1",
                    f"Global_ComputeCurtailment={flag_value!r}",
                )
                try:
                    book = openpyxl.load_workbook(excel_path, read_only=True,
                                                 data_only=True)
                    try:
                        sheet = book["curtailment"]
                        excel_rule_rows = sum(
                            1 for row in sheet.iter_rows(min_row=2, values_only=True)
                            if any(value is not None and str(value).strip() != ""
                                   for value in row))
                    finally:
                        book.close()
                except Exception as exc:  # noqa: BLE001 — 读取失败必须成为失败断言
                    excel_rule_rows = -1
                    excel_read_error = str(exc)
                else:
                    excel_read_error = ""
                all_assertions_passed &= check(
                    "4.10c CurtailmentConstraints 规则行数与 Excel curtailment 行数一致",
                    len(curt_rows) == excel_rule_rows,
                    f"db_rows={len(curt_rows)} excel_rows={excel_rule_rows}"
                    + (f" read_error={excel_read_error}" if excel_read_error else ""),
                )

            # 4.11 Large Park
            if wra_id:
                lp_rows = mw._query_rows(
                    copy_db,
                    f"SELECT Id, LargeParkParameters_Name FROM dbo.WRAAnalysisLargeParkConfiguration "
                    f"WHERE WRAAnalysis_Id='{wra_id}' AND LargeParkParameters_Name={mw._sql_text('E2E_PARK')};",
                )
                lp_ok = len(lp_rows) >= 1 and lp_rows[0][1] == "E2E_PARK"
                all_assertions_passed &= check("4.11.1 WRAAnalysisLargeParkConfiguration 行存在且 ParkName='E2E_PARK'", lp_ok, f"rows={lp_rows}")

                if lp_ok:
                    lp_id = lp_rows[0][0]
                    # P2-6 注释明确：Files.LargeParkFile_Id -> WRAAnalysisLargeParkConfiguration(Id)
                    # 目前是写者自洽推断（源自 mup_largepark_import.py:43 EF 外键命名推断），
                    # 生产库该列目前零行，未获 MUP 金样实证。此处为写者自洽断言。
                    file_rows = mw._query_rows(copy_db, f"SELECT Id, Path FROM dbo.Files WHERE LargeParkFile_Id='{lp_id}';")
                    if file_rows and file_rows[0][1]:
                        rel_path = file_rows[0][1]
                        lp_file_path = mup_vault_root / rel_path
                        report["artifacts"]["large_park_file"] = str(lp_file_path)
                        file_exists = lp_file_path.is_file()
                        all_assertions_passed &= check(
                            "4.11.2 大风场工作区文件真实存在且可读",
                            file_exists,
                            f"path={lp_file_path}",
                        )
                        if file_exists:
                            actual_bytes = lp_file_path.read_bytes()
                            expected_bytes = DEFAULT_PARK_GEOJSON.read_bytes()
                            bytes_match = (actual_bytes == expected_bytes)
                            all_assertions_passed &= check(
                                "4.11.3 大风场文件内容与输入 GeoJSON 字节完全一致",
                                bytes_match,
                                f"size={len(actual_bytes)} bytes",
                            )
                        else:
                            all_assertions_passed &= check(
                                "4.11.3 大风场文件内容与输入 GeoJSON 字节完全一致",
                                False,
                                f"大风场文件不存在，无法比对内容: {lp_file_path}",
                            )
                    else:
                        # P1-1: Files 关联查不到时新增一条失败断言，且断言数不缩水
                        all_assertions_passed &= check(
                            "4.11.2 大风场工作区文件真实存在且可读",
                            False,
                            f"LargeParkFile_Id={lp_id} 查无 Files 行或 Path 为空: file_rows={file_rows}",
                        )
                        all_assertions_passed &= check(
                            "4.11.3 大风场文件内容与输入 GeoJSON 字节完全一致",
                            False,
                            f"因 Files 关联缺失未定位到大风场文件，跳过内容比对 (LargeParkFile_Id={lp_id})",
                        )
                else:
                    all_assertions_passed &= check(
                        "4.11.2 大风场工作区文件真实存在且可读",
                        False,
                        "WRAAnalysisLargeParkConfiguration 缺失，跳过 Files 关联查询",
                    )
                    all_assertions_passed &= check(
                        "4.11.3 大风场文件内容与输入 GeoJSON 字节完全一致",
                        False,
                        "WRAAnalysisLargeParkConfiguration 缺失，跳过文件比对",
                    )
            else:
                all_assertions_passed &= check("4.10 CurtailmentConstraints 限功率规则匹配 (Rule_Shutdown, mode=0)", False, "前置 WRAAnalysis 综合对象缺失")
                all_assertions_passed &= check("4.10b WRAAnalysisParameters.Global_ComputeCurtailment=1", False, "前置 WRAAnalysis 综合对象缺失")
                all_assertions_passed &= check("4.10c CurtailmentConstraints 规则行数与 Excel curtailment 行数一致", False, "前置 WRAAnalysis 综合对象缺失")
                all_assertions_passed &= check("4.11.1 WRAAnalysisLargeParkConfiguration 行存在且 ParkName='E2E_PARK'", False, "前置 WRAAnalysis 综合对象缺失")
                all_assertions_passed &= check("4.11.2 大风场工作区文件真实存在且可读", False, "前置 WRAAnalysis 综合对象缺失")
                all_assertions_passed &= check("4.11.3 大风场文件内容与输入 GeoJSON 字节完全一致", False, "前置 WRAAnalysis 综合对象缺失")

            # 4.12 结果侧表相对基线零增量 (P2-4: 行数与校验和同时比对)
            calc_res_zero = True
            calc_res_diffs: list[str] = []
            for tbl in CALC_RESULT_TABLES:
                before_val = baseline_before.get(tbl, ("0", "0"))
                after_val = baseline_after_apply.get(tbl, ("0", "0"))
                if before_val != after_val:
                    calc_res_zero = False
                    diff_desc = f"{tbl}: before={before_val} -> after={after_val}"
                    calc_res_diffs.append(diff_desc)
                    log(f"    [WARN] 结果表 {tbl} 发生变动: {diff_desc}")
            detail_msg = "所有结果表 (行数, 校验和) 相对基线零增量" if calc_res_zero else f"变动表: {calc_res_diffs}"
            all_assertions_passed &= check("4.12 计算侧结果表 (CFDResultFiles 等) 相对基线零增量", calc_res_zero, detail_msg)
        else:
            all_assertions_passed = False
            log("  [WARN] Apply 未成功，跳过后续正向 DB 断言")

        # 5. 生成 GUI 抽查清单
        gui_spotcheck_file = out_dir_path / "gui_spotcheck.md"
        generate_gui_spotcheck_md(
            gui_spotcheck_file,
            {
                "db": copy_db,
                "project_name": "E2E_FULLCHAIN",
                "site_name": "E2E站",
                "case_name": "WT",
                "synthesis_name": "E2E_SYNTHESIS",
                "park_name": "E2E_PARK",
            },
        )
        report["artifacts"]["gui_spotcheck"] = str(gui_spotcheck_file)
        check("5. 生成 GUI 抽查清单 (声明未执行 GUI)", gui_spotcheck_file.is_file(), f"file={gui_spotcheck_file}")

        # 人工闸门文件检查 (默认不阻塞)
        if gui_gate_file:
            gate_path = Path(gui_gate_file)
            log(f"  [..] 检测到 --gui-gate-file: {gate_path}")
            if not gate_path.exists():
                log("  [PAUSE] 等待人工抽查完成并创建闸门文件...")
                while not gate_path.exists():
                    time.sleep(1)
            log("  [OK] 人工闸门文件已就绪，继续执行级联回滚")
    except KeyboardInterrupt:
        log("  [WARN] 检测到用户中断 (KeyboardInterrupt)！")
        emergency_rb_ok = False
        emergency_rb_report: dict[str, Any] = {}
        if manifest_path.is_file():
            log("  [..] 检测到 manifest 已落盘，尝试执行紧急级联回滚...")
            try:
                emergency_rb_ok, emergency_rb_report, _ = run_cascade_rollback(manifest_path, copy_db)
                if emergency_rb_ok:
                    log("  [OK] 中断后级联回滚成功")
                else:
                    log(f"  [FAIL] 中断后级联回滚未完全成功: {emergency_rb_report.get('stopped')}")
            except Exception as e:
                log(f"  [FAIL] 中断后执行级联回滚异常: {e}")

        # 检查并明确报告遗留文件与 manifest 路径
        interrupted_leftovers = scan_unrolled_largepark_leftovers([out_dir_path])
        if interrupted_leftovers or not emergency_rb_ok:
            log("  [ALERT] 中断产生未完全清理的遗留状态:")
            log(f"          manifest 路径: {manifest_path}")
            for u in interrupted_leftovers:
                log(f"          遗留大风场文件: {u['file_path']}")

        report["ok"] = False
        report["interrupted"] = True
        report["emergency_rollback"] = {
            "attempted": manifest_path.is_file(),
            "ok": emergency_rb_ok,
            "manifest_path": str(manifest_path) if manifest_path.is_file() else "",
            "unrolled_leftovers": interrupted_leftovers,
            "report": emergency_rb_report,
        }
        report_json_path = out_dir_path / "e2e_verification_report.json"
        report_json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        raise

    # 6. 级联回滚
    rollback_passed = True
    if manifest_path.is_file():
        log("  [..] 调用 mup_excel_build.py --rollback-manifest 执行级联回滚...")
        rb_ok, rb_report, rb_raw = run_cascade_rollback(manifest_path, copy_db)
        report["steps"]["rollback"] = {
            "ok": rb_ok,
            "report": rb_report,
            "raw": rb_raw[:500] if rb_raw else "",
        }
        rollback_passed &= check("6.1 级联回滚 CLI 执行成功", rb_ok, f"returncode_ok={rb_ok}")

        # 重新取指纹并断言逐表等值
        log("  [..] 采集回滚后指纹并对比写前基线...")
        baseline_after_rb = fingerprint(copy_db)
        report["baseline"]["after_rollback"] = {k: list(v) for k, v in baseline_after_rb.items()}
        diff_tables = diff_fingerprint(baseline_before, baseline_after_rb)
        rollback_passed &= check(
            "6.2 级联回滚后所有表指纹与写前基线完全等值 (零残留)",
            len(diff_tables) == 0,
            f"diff_tables={diff_tables}",
        )

        # 断言大风场工作区文件已删除 (P1-1: lp_file_path is None 必须失败且区分原因)
        if lp_file_path is not None:
            file_still_exists = lp_file_path.exists()
            file_deleted_ok = not file_still_exists
            rollback_passed &= check(
                "6.3 大风场工作区文件已被回滚删除",
                file_deleted_ok,
                f"file={lp_file_path}, still_exists={file_still_exists}"
                if file_deleted_ok else
                f"大风场文件回滚后依然存在 (回滚删文件失败): file={lp_file_path}, still_exists=True",
            )
        else:
            rollback_passed &= check(
                "6.3 大风场工作区文件已被回滚删除",
                False,
                "回滚前未获取到大风场文件路径 (apply 阶段 Files 关联缺失或未查到 fileId)",
            )
    else:
        rollback_passed = False
        log("  [FAIL] 缺失 manifest 文件，无法执行级联回滚")
        # P2 收口：manifest 缺失时也显式落下 6.1/6.2/6.3 失败项，保证报告不缺段。
        msg = "缺失 manifest 文件，无法执行级联回滚"
        rollback_passed &= check("6.1 级联回滚 CLI 执行成功", False, msg)
        rollback_passed &= check("6.2 级联回滚后所有表指纹与写前基线完全等值 (零残留)", False, msg)
        rollback_passed &= check("6.3 大风场工作区文件已被回滚删除", False, msg)

    copy_dropped = False
    if drop_copy and rollback_passed:
        log(f"  [..] --drop-copy 生效，正在删除副本库 {copy_db}...")
        drop_sql = (
            f"ALTER DATABASE [{copy_db}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
            f"DROP DATABASE [{copy_db}];"
        )
        ok_drop, out_drop, err_drop = mw._run_sql("master", drop_sql, timeout=120)
        copy_dropped = bool(ok_drop)
        if copy_dropped:
            log(f"  [OK] 副本库 {copy_db} 已删除")
        else:
            log(f"  [WARN] 副本库 {copy_db} 删除失败: {out_drop or err_drop}")

    overall_ok = apply_ok and all_assertions_passed and rollback_passed
    report["ok"] = overall_ok
    report["manual_gates"] = list(MANUAL_GATES)
    for gate_line in manual_gate_summary_lines():
        log("  [SUMMARY] " + gate_line + " (需 Vault 已有真实 .wrp；不计入 all_assertions_passed)")

    # 7. 幂等性与可重复性声明
    report["idempotency"] = {
        "supported": rollback_passed,
        "mode": "默认保留副本库供排查（--drop-copy 可显式删除）；每次新建或 --replace-copy 还原；同库回滚后等值可二次 apply",
        "copy_db_lifecycle": "dropped" if copy_dropped else "kept (default)",
    }

    report_json_path = out_dir_path / "e2e_verification_report.json"
    report_json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"  [..] 完整验证报告已写入: {report_json_path}")

    # 退出码判定
    exit_code = 0 if overall_ok else 1
    return exit_code, report


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="单工作簿全链 E2E 常驻回归")
    parser.add_argument("--copy-db", default=DEFAULT_COPY_DB, help="副本库名（必须以 _verify/_test/_sandbox 结尾）")
    parser.add_argument("--excel", default=str(DEFAULT_EXCEL), help="工作簿路径")
    parser.add_argument("--mup-vault-root", default=None, help="MUP 用户工作区根目录（缺省用 mup_paths.vault_root() 解析）")
    parser.add_argument("--vault-root", default=None, help="气象沙盒/副本 vault 根目录")
    parser.add_argument("--out-dir", default=None, help="输出目录")
    parser.add_argument("--skip-build", action="store_true", help="跳过建库，复用现有副本库")
    parser.add_argument("--replace-copy", action="store_true", help="允许整库覆盖已存在的同名副本库")
    parser.add_argument("--drop-copy", action="store_true", help="验证完成后删除副本库（默认保留副本库供排查；若显式指定此项则在回滚等值验证后 DROP DATABASE）")
    parser.add_argument("--gui-gate-file", default=None, help="人工闸门文件路径")
    parser.add_argument("--json", action="store_true", help="以 JSON格式打印执行报告")

    args = parser.parse_args(argv)

    try:
        exit_code, report = run_e2e_verification(
            copy_db=args.copy_db,
            excel_path=Path(args.excel).resolve(),
            mup_vault_root=Path(args.mup_vault_root) if args.mup_vault_root else None,
            vault_root=Path(args.vault_root).resolve() if args.vault_root else None,
            out_dir=Path(args.out_dir).resolve() if args.out_dir else None,
            skip_build=args.skip_build,
            replace_copy=args.replace_copy,
            drop_copy=args.drop_copy,
            gui_gate_file=Path(args.gui_gate_file).resolve() if args.gui_gate_file else None,
        )
    except KeyboardInterrupt:
        log("\n[WARN] 验证被用户中断 (KeyboardInterrupt)")
        return 130

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
