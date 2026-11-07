#!/usr/bin/env python3
# encoding: utf-8
"""端到端验证脚本：非 ASCII 文本面收口（新副本库 MUPLocalDb_nonascii_ag_verify）。

验证目标：
  1. 生产库 MUPLocalDb 严格只读（纯 SELECT 采集 100 表指纹，前后比对 0 差异）。
  2. 新建白名单副本库 MUPLocalDb_nonascii_ag_verify（物理文件在 mup_formfill_verify/）。
  3. 元素 Label 写侧：中文 Label（"测风塔甲"、"风机01号"）落库为 UTF-16LE hex，验证：
     - DATALENGTH, LEN, UNICODE 逐字节精确匹配，无 CP936 乱码。
     - 写后校验 _verify 成功。
  4. 综合按名读侧：中文气象参考名通过 mw._sql_name_or_id 成功解析。
  5. context_db 读通道：带 -f 65001 + 自适应解码正确读出 "版本 (1)"。
  6. 生产库 100 表写前/写后指纹零变化对账。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_context_db as context_db
import mup_element_import as element_import
import mup_synthesis_import as synth_import
import mup_weather_import as mw

PROD_DB = "MUPLocalDb"
COPY_DB = "MUPLocalDb_nonascii_ag_verify"
LOCALDB_SERVER = os.environ.get("MUP_LOCALDB_SERVER", r"(localdb)\Meteodyn")
BAK_DIR = Path(r"E:\My_RF_Project\WT_Automation\mup_formfill_verify")


def log(msg: str) -> None:
    print(f"[*] {msg}", flush=True)


def master_sql(sql: str, timeout: int = 600) -> tuple[bool, str, str]:
    proc = subprocess.run([
        mw._sqlcmd(), "-S", LOCALDB_SERVER, "-d", "master", "-b", "-r1",
        "-h", "-1", "-W", "-f", "65001", "-Q", sql
    ], capture_output=True, timeout=timeout)
    return (
        proc.returncode == 0,
        mw._decode_console(proc.stdout).strip(),
        mw._decode_console(proc.stderr).strip()
    )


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


def build_copy_db() -> None:
    log(f"正在通过 COPY_ONLY 备份生产库 {PROD_DB} 并还原为副本库 {COPY_DB}...")
    BAK_DIR.mkdir(parents=True, exist_ok=True)
    bak_file = BAK_DIR / f"{COPY_DB}_src.bak"
    mdf_target = BAK_DIR / f"{COPY_DB}.mdf"
    ldf_target = BAK_DIR / f"{COPY_DB}.ldf"

    # 若已存在先释放
    master_sql(f"IF DB_ID('{COPY_DB}') IS NOT NULL ALTER DATABASE [{COPY_DB}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; IF DB_ID('{COPY_DB}') IS NOT NULL DROP DATABASE [{COPY_DB}];")

    logical = mw._query_rows(
        PROD_DB, "SELECT name, type_desc FROM sys.database_files ORDER BY file_id;")
    if not logical:
        raise RuntimeError(f"无法读取 {PROD_DB} 的逻辑文件名")

    backup_sql = f"BACKUP DATABASE [{PROD_DB}] TO DISK = N'{bak_file}' WITH COPY_ONLY, INIT;"
    ok, out, err = master_sql(backup_sql)
    if not ok:
        raise RuntimeError(f"COPY_ONLY 备份失败: {err or out}")

    moves = ", ".join(
        f"MOVE N'{name[0]}' TO N'{ldf_target if name[1] == 'LOG' else mdf_target}'"
        for name in logical
    )
    restore_sql = f"RESTORE DATABASE [{COPY_DB}] FROM DISK = N'{bak_file}' WITH {moves}, REPLACE;"
    ok, out, err = master_sql(restore_sql)

    if bak_file.exists():
        bak_file.unlink()

    if not ok:
        raise RuntimeError(f"RESTORE 副本库失败: {err or out}")

    log(f"副本库 {COPY_DB} 创建成功！")


def run_verification() -> dict:
    results = {}

    # 1. 守卫检查
    log("检查写目标守卫...")
    assert not mw.is_prod_db(COPY_DB), "目标库不得为生产库"
    assert mw.apply_ok(COPY_DB), f"目标库 {COPY_DB} 必须通过白名单"

    # 2. 生产库写前指纹
    log("正在提取生产库写前 100 表指纹...")
    fp_before = fingerprint(PROD_DB)
    log(f"生产库表数量: {len(fp_before)}")
    assert len(fp_before) == 100, f"生产库表数期望 100，实得 {len(fp_before)}"

    # 3. 创建副本库
    build_copy_db()

    # 4. 副本库写入验证：元素 Label（中文）写入与回读
    log("验证 1：在副本库中写入含中文 Label 的元素（测风塔甲、风机01号）...")
    specs = [
        element_import.ElementSpec(kind="mast", label="测风塔甲", x=38556424.0, y=3163553.0, z=100.0),
        element_import.ElementSpec(kind="turbine", label="风机01号", x=38556500.0, y=3163600.0, z=100.0,
                                   wtg="WT6250D220"),
    ]
    res = element_import.run(specs, COPY_DB, site="DEMO", apply=True)
    log(f"元素写入结果: ok={res.ok}, code={res.code}, message={res.message}")
    assert res.ok, f"元素写入失败: {res.message}"

    # 检查数据库内真值（防 GBK 乱码与引号破坏）
    log("检查数据库中 Elements 行编码与真值...")
    elem_rows = mw._query_rows(
        COPY_DB,
        "SELECT Label, DATALENGTH(Label), LEN(Label), UNICODE(SUBSTRING(Label,1,1)) "
        f"FROM dbo.Elements WHERE Parent_Id=(SELECT Id FROM dbo.Sites WHERE Name='DEMO') "
        "AND Label IN (CONVERT(nvarchar(max), 0x" + "测风塔甲".encode("utf-16-le").hex().upper() + "), "
        "CONVERT(nvarchar(max), 0x" + "风机01号".encode("utf-16-le").hex().upper() + ")) "
        "ORDER BY Label;"
    )
    log(f"查得写入元素行: {elem_rows}")
    assert len(elem_rows) == 2, f"期望查得 2 行，实得 {len(elem_rows)}"
    # 逐行校验
    by_label = {r[0]: (int(r[1]), int(r[2]), int(r[3])) for r in elem_rows}
    assert "测风塔甲" in by_label, "未查到 '测风塔甲'"
    assert "风机01号" in by_label, "未查到 '风机01号'"
    # "测风塔甲" 4个字符 -> UTF-16LE 8 bytes, 首字 "测" unicode 27979
    assert by_label["测风塔甲"] == (8, 4, ord("测")), f"测风塔甲编码不匹配: {by_label['测风塔甲']}"
    # "风机01号" 5个字符 -> UTF-16LE 10 bytes, 首字 "风" unicode 39118
    assert by_label["风机01号"] == (10, 5, ord("风")), f"风机01号编码不匹配: {by_label['风机01号']}"
    log("[PASS] 元素中文 Label 写入与库内精确编码校验全部通过！")
    results["element_import_nonascii"] = "PASS"

    # 5. 综合按名读侧：中文气象参考解析
    log("验证 2：验证 Climatologies 中文名称通过 mw._sql_name_or_id 读侧查询...")
    zh_clim_name = "气象参考甲"
    clim_id = "cbcac0f8-afae-443e-a03e-8b7a85e4824a"
    ok, out, err = mw._run_sql(
        COPY_DB,
        f"UPDATE dbo.Climatologies SET Name={mw._sql_text(zh_clim_name)} WHERE Id='{clim_id}';"
    )
    assert ok, f"UPDATE 失败: {err or out}"

    # 按名查询
    lookup_sql = f"SELECT Id, Name FROM dbo.Climatologies WHERE {mw._sql_name_or_id('Name', 'Id', zh_clim_name)};"
    found = mw._query_rows(COPY_DB, lookup_sql)
    log(f"按中文名查询结果: {found}")
    assert len(found) == 1 and found[0][0].lower() == clim_id.lower() and found[0][1] == zh_clim_name

    # 验证按 Id 也能查到（兼容 GUID）
    found_id = mw._query_rows(COPY_DB, f"SELECT Id, Name FROM dbo.Climatologies WHERE {mw._sql_name_or_id('Name', 'Id', clim_id)};")
    assert len(found_id) == 1 and found_id[0][0].lower() == clim_id.lower()

    # 模拟 mup_synthesis_import 中的查询通道
    clim_rows = mw._query_rows(COPY_DB, "SELECT Id, Name FROM dbo.Climatologies WHERE " +
                               mw._sql_name_or_id("Name", "Id", zh_clim_name) + ";")
    assert len(clim_rows) == 1 and clim_rows[0][1] == zh_clim_name
    log("[PASS] 综合中文气象参考名按名解析验证通过！")
    results["synthesis_climatology_lookup_nonascii"] = "PASS"

    # 6. context_db 读通道验证
    log("验证 3：验证 context_db._query 带 -f 65001 准确读取中文...")
    ctx = context_db.build_context("ea368c7f-9810-487d-be4c-bbcc9339c83e", 2, database=COPY_DB)
    w1 = ctx.data["turbines"]["W1"]
    log(f"W1 机型与版本: model={w1['model']}, version={w1['version']}")
    assert w1["version"] == "版本 (1)", f"版本字段期望 '版本 (1)'，实得 {w1['version']!r}"
    assert w1["turbulence_class"] == "未指定"
    log("[PASS] context_db 读通道读取 '版本 (1)' 准确无误！")
    results["context_db_version_nonascii"] = "PASS"

    # 7. 生产库写后指纹与对账
    log("正在提取生产库写后 100 表指纹...")
    fp_after = fingerprint(PROD_DB)
    diffs = diff_fingerprint(fp_before, fp_after)
    log(f"生产库 100 表指纹差异: {diffs}")
    assert diffs == [], f"生产库指纹发生变化: {diffs}"
    log("[PASS] 生产库 100 表零变化对账完全一致（0 diffs）！")
    results["prod_100_tables_zero_diff"] = "PASS"

    return results


if __name__ == "__main__":
    res = run_verification()
    print("\n" + "=" * 50)
    print("验收全部成功！结果汇总:")
    for k, v in res.items():
        print(f"  {k}: {v}")
    print("=" * 50)
