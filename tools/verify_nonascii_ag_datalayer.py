#!/usr/bin/env python3
# encoding: utf-8
"""端到端验证脚本：非 ASCII 文本面收口（新副本库 MUPLocalDb_nonascii_ag_verify）。

本模块复用 tools.verify_form_fill_datalayer 的公共建库与对账逻辑（单一 owner），
仅保留本任务特有的三步非 ASCII 文本面验证：
  1. 元素 Label 写侧：中文 Label（"测风塔甲"、"风机01号"）落库为 UTF-16LE hex，校验：
     - DATALENGTH, LEN, UNICODE 逐字节精确匹配，无 CP936 乱码与引号损坏。
     - 写后校验 _verify 成功。
  2. 综合按名读侧：中文气象参考名通过 mw._sql_name_or_id 成功解析。
  3. context_db 读通道：带 -f 65001 + 自适应解码正确读出 "版本 (1)"。
  4. 生产库 100 表写前/写后指纹零变化对账（纯 SELECT）。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_context_db as context_db
import mup_element_import as element_import
import mup_synthesis_import as synth_import
import mup_weather_import as mw
from tools.verify_form_fill_datalayer import (
    PROD_DB,
    build_copy_db,
    diff_fingerprint,
    fingerprint,
    guard,
)

DEFAULT_COPY_DB = "MUPLocalDb_nonascii_ag_verify"


def log(msg: str) -> None:
    print(f"[*] {msg}", flush=True)


def check(cond: bool, msg: str) -> None:
    """显式门禁：不依赖 assert，python -O 下也不会假绿。"""
    if not cond:
        raise RuntimeError(msg)


def run_verification(copy_db: str = DEFAULT_COPY_DB, copy_dir: Path | None = None,
                     skip_build: bool = False, replace: bool = False) -> dict:
    results = {}

    # 1. 守卫检查
    log(f"检查写目标守卫: {copy_db}...")
    refusal = guard(copy_db)
    if refusal:
        raise ValueError(f"前置守卫拒绝: {refusal}")

    # 路径解析：优先 --copy-dir 参数，其次环境变量 MUP_COPY_DIR，默认 ./mup_formfill_verify
    target_dir = (copy_dir if copy_dir
                  else Path(os.environ["MUP_COPY_DIR"]) if os.environ.get("MUP_COPY_DIR")
                  else Path.cwd() / "mup_formfill_verify").resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    log(f"副本库物理存储目录: {target_dir}")

    # 2. 生产库写前指纹（纯 SELECT）
    log(f"正在提取生产库 {PROD_DB} 写前 100 表指纹...")
    fp_before = fingerprint(PROD_DB)
    log(f"生产库表数量: {len(fp_before)}")
    check(len(fp_before) == 100, f"生产库表数期望 100，实得 {len(fp_before)}")

    # 3. 创建/复用副本库（复用 verify_form_fill_datalayer.build_copy_db 单一实现）
    if not skip_build:
        log(f"正在通过 COPY_ONLY 备份生产库并还原副本库 {copy_db}...")
        built, why = build_copy_db(copy_db, target_dir, replace=replace)
        log(f"建库结果: {why}")
        if not built:
            raise RuntimeError(f"副本库构建失败: {why}")
    else:
        log(f"跳过建库，复用现有副本库: {copy_db}")

    # 4. 验证 1：元素 Label 写侧（中文 Label 写入与库内精确编码校验）
    log("验证 1：在副本库中写入含中文 Label 的元素（测风塔甲、风机01号）...")
    specs = [
        element_import.ElementSpec(kind="mast", label="测风塔甲", x=38556424.0, y=3163553.0, z=100.0),
        element_import.ElementSpec(kind="turbine", label="风机01号", x=38556500.0, y=3163600.0, z=100.0,
                                   wtg="WT6250D220"),
    ]
    res = element_import.run(specs, copy_db, site="DEMO", apply=True)
    log(f"元素写入结果: ok={res.ok}, code={res.code}, message={res.message}")
    check(res.ok, f"元素写入失败: {res.message}")

    log("检查数据库中 Elements 行编码与真值（防 GBK 截断与引号破坏）...")
    elem_rows = mw._query_rows(
        copy_db,
        "SELECT Label, DATALENGTH(Label), LEN(Label), UNICODE(SUBSTRING(Label,1,1)) "
        f"FROM dbo.Elements WHERE Parent_Id=(SELECT Id FROM dbo.Sites WHERE Name='DEMO') "
        "AND Label IN (CONVERT(nvarchar(max), 0x" + "测风塔甲".encode("utf-16-le").hex().upper() + "), "
        "CONVERT(nvarchar(max), 0x" + "风机01号".encode("utf-16-le").hex().upper() + ")) "
        "ORDER BY Label;"
    )
    log(f"查得写入元素行: {elem_rows}")
    check(len(elem_rows) == 2, f"期望查得 2 行，实得 {len(elem_rows)}")
    by_label = {r[0]: (int(r[1]), int(r[2]), int(r[3])) for r in elem_rows}
    check("测风塔甲" in by_label, "未查到 '测风塔甲'")
    check("风机01号" in by_label, "未查到 '风机01号'")
    # "测风塔甲" 4个字符 -> UTF-16LE 8 bytes, 首字 "测" unicode 27979
    check(by_label["测风塔甲"] == (8, 4, ord("测")), f"测风塔甲编码不匹配: {by_label['测风塔甲']}")
    # "风机01号" 5个字符 -> UTF-16LE 10 bytes, 首字 "风" unicode 39118
    check(by_label["风机01号"] == (10, 5, ord("风")), f"风机01号编码不匹配: {by_label['风机01号']}")
    log("[PASS] 元素中文 Label 写入与库内精确编码校验全部通过！")
    results["element_import_nonascii"] = "PASS"

    # 5. 验证 2：综合按名读侧（中文气象参考解析）
    log("验证 2：验证 Climatologies 中文名称通过 mw._sql_name_or_id 读侧查询...")
    zh_clim_name = "气象参考甲"
    clim_id = "cbcac0f8-afae-443e-a03e-8b7a85e4824a"
    ok, out, err = mw._run_sql(
        copy_db,
        f"UPDATE dbo.Climatologies SET Name={mw._sql_text(zh_clim_name)} WHERE Id='{clim_id}';"
    )
    check(ok, f"UPDATE 失败: {err or out}")

    lookup_sql = f"SELECT Id, Name FROM dbo.Climatologies WHERE {mw._sql_name_or_id('Name', 'Id', zh_clim_name)};"
    found = mw._query_rows(copy_db, lookup_sql)
    log(f"按中文名查询结果: {found}")
    check(len(found) == 1 and found[0][0].lower() == clim_id.lower() and found[0][1] == zh_clim_name,
          f"按中文名查询结果不符: {found}")

    # 验证按 Id 也可查询（纯 ASCII GUID 兼容）
    found_id = mw._query_rows(copy_db, f"SELECT Id, Name FROM dbo.Climatologies WHERE {mw._sql_name_or_id('Name', 'Id', clim_id)};")
    check(len(found_id) == 1 and found_id[0][0].lower() == clim_id.lower(),
          f"按 Id 查询结果不符: {found_id}")

    # 模拟 mup_synthesis_import 中的查询通道
    clim_rows = mw._query_rows(copy_db, "SELECT Id, Name FROM dbo.Climatologies WHERE " +
                               mw._sql_name_or_id("Name", "Id", zh_clim_name) + ";")
    check(len(clim_rows) == 1 and clim_rows[0][1] == zh_clim_name,
          f"按名解析结果不符: {clim_rows}")
    log("[PASS] 综合中文气象参考名按名解析验证通过！")
    results["synthesis_climatology_lookup_nonascii"] = "PASS"

    # 6. 验证 3：context_db 读通道（-f 65001 + 自适应解码）
    log("验证 3：验证 context_db._query 带 -f 65001 准确读取中文...")
    ctx = context_db.build_context("ea368c7f-9810-487d-be4c-bbcc9339c83e", 2, database=copy_db)
    w1 = ctx.data["turbines"]["W1"]
    log(f"W1 机型与版本: model={w1['model']}, version={w1['version']}")
    check(w1["version"] == "版本 (1)", f"版本字段期望 '版本 (1)'，实得 {w1['version']!r}")
    check(w1["turbulence_class"] == "未指定", f"湍流等级期望 '未指定'，实得 {w1['turbulence_class']!r}")
    log("[PASS] context_db 读通道读取 '版本 (1)' 准确无误！")
    results["context_db_version_nonascii"] = "PASS"

    # 7. 生产库写后指纹对比（必须 0 diffs）
    log(f"正在提取生产库 {PROD_DB} 写后 100 表指纹...")
    fp_after = fingerprint(PROD_DB)
    diffs = diff_fingerprint(fp_before, fp_after)
    log(f"生产库 100 表指纹差异: {diffs}")
    check(diffs == [], f"生产库指纹发生变化: {diffs}")
    log("[PASS] 生产库 100 表零变化对账完全一致（0 diffs）！")
    results["prod_100_tables_zero_diff"] = "PASS"

    return results


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="非 ASCII 文本面端到端验收")
    p.add_argument("--copy-db", default=DEFAULT_COPY_DB, help="副本库名（默认 MUPLocalDb_nonascii_ag_verify）")
    p.add_argument("--copy-dir", default=None, help="副本库物理文件存储目录（默认环境变量 MUP_COPY_DIR 或 ./mup_formfill_verify）")
    p.add_argument("--skip-build", action="store_true", help="复用已有副本库，不重新备份还原")
    p.add_argument("--replace-copy", action="store_true",
                   help="副本库已存在时显式覆盖（默认拒绝，避免误伤共享 *_verify 库）")
    args = p.parse_args(argv)

    copy_dir = Path(args.copy_dir).resolve() if args.copy_dir else None
    res = run_verification(
        copy_db=args.copy_db,
        copy_dir=copy_dir,
        skip_build=args.skip_build,
        replace=args.replace_copy,
    )
    print("\n" + "=" * 50)
    print("验收全部成功！结果汇总:")
    for k, v in res.items():
        print(f"  {k}: {v}")
    print("=" * 50)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
