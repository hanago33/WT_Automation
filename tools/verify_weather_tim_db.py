# encoding: utf-8
"""Task D4 副本库实测：weather 板块用真实 .tim 落库（Excel 链）。

验证什么
--------
1. 从生产 Vault 只读取一份真实内部 .tim（VERSION2.0）；
2. COPY_ONLY 建白名单副本库 MUPLocalDb_d_weather_verify；
3. 构造 project + weather 两 sheet 的临时工作簿，经 `mup_excel_build.py --apply`
   把该 .tim 落进副本库，写入目标是新建的空沙盒 vault；
4. 断言：
   - Climatologies 恰好 1 行（按本次唯一名称定位）；
   - ClimatologyHeights.Meter = 工作簿高度；
   - ClimatologyTimeSeries 1 行；
   - Files 行 DisplayName=<tsId>.tim、Size=源 .tim 字节数、Hash=源 .tim MD5；
   - 沙盒 vault 物理 .tim 存在且 MD5 与源文件一致；
5. DROP 副本库、删沙盒 vault；
6. 生产库 100 表指纹写前/写后严格相等（复用 verify_form_fill_datalayer）。

红线
----
* 生产库 MUPLocalDb 只读（SELECT / BACKUP COPY_ONLY）。
* 生产 Vault 只读（仅读取源 .tim）；写入只落新建的临时沙盒 vault。
* 不启动 MUP GUI、不触 HASP、不跑计算。
* 临时工作簿/沙盒目录用后即删；不提交 .tim 样本。

退出码：0 全项通过；1 任一断言失败；2 前置不成立。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_excel_build as eb
import mup_weather_import as mw
from tools.verify_form_fill_datalayer import build_copy_db, diff_fingerprint, fingerprint

PROD_DB = "MUPLocalDb"
COPY_DB = "MUPLocalDb_d_weather_verify"
SITE_NAME = "D4_WX_PROJ"
WEATHER_NAME = "D4_WX_TIM"
HEIGHT = 137.0


def _data_vault_root() -> Path:
    """数据 Vault 根（只读解析源 .tim；不回退到任何写路径）。

    用 mup_paths.data_vault_root()：要的是「真有 .tim 的那个 vault」，不是
    production_vault_root()（那是守卫参照，会排除当前在用 vault）。
    """
    import mup_paths

    root = mup_paths.data_vault_root()
    if not root:
        raise RuntimeError("无法解析数据 Vault 根（可显式设置 MUP_PROD_VAULT_ROOT）")
    return Path(root)


def _pick_tim(vault: Path) -> Path:
    candidates = sorted((vault / "DATAFILES" / "TIMESERIES").glob("*.tim"))
    if not candidates:
        raise RuntimeError("生产 Vault 没有 .tim 样本")
    return candidates[0]


def _write_book(path: Path, tim: Path) -> None:
    import openpyxl

    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    def _append(ws, columns: dict, values: dict) -> None:
        """按列名落行（列序随契约演进，位置型写入会错位）。"""
        keys = list(columns.keys())
        ws.append(keys)
        ws.append([values.get(key) for key in keys])

    ws = wb.create_sheet(title="project")
    _append(ws, eb.PROJECT_COLUMNS, {
        "name": SITE_NAME, "access-level": "private",
        "latitude": 39.9, "longitude": 116.4, "replace": False,
    })

    ws = wb.create_sheet(title="weather")
    _append(ws, eb.WEATHER_COLUMNS, {
        "name": WEATHER_NAME, "tim": str(tim), "height": HEIGHT,
        "lat": 39.9, "lon": 116.4, "elev": 50.0, "access-level": "private",
    })

    wb.save(path)
    wb.close()


def main() -> int:
    print("=== Task D4 weather 真实 .tim 落库验证 ===")
    vault = _data_vault_root()
    tim = _pick_tim(vault)
    tim_bytes = tim.read_bytes()
    tim_md5 = hashlib.md5(tim_bytes).hexdigest().upper()
    print(f"[+] 源 .tim: {tim.name} ({len(tim_bytes)} B, md5={tim_md5})")

    fp_before = fingerprint(PROD_DB)

    temp_dir = Path(tempfile.mkdtemp(prefix="mup_d4_weather_"))
    sandbox_vault = temp_dir / "sandbox_vault"
    sandbox_vault.mkdir()
    ok_build = False
    try:
        bak_dir = temp_dir / "bak"
        print(f"[*] 建立副本库 {COPY_DB} ...")
        built, msg = build_copy_db(COPY_DB, bak_dir, replace=True)
        if not built:
            print(f"[FAIL] 副本库建立失败: {msg}")
            return 1
        ok_build = True
        print(f"[+] {msg}")

        excel = temp_dir / "d4_weather.xlsx"
        _write_book(excel, tim)
        out_dir = temp_dir / "out"
        cmd = [
            sys.executable, str(ROOT / "mup_excel_build.py"),
            "--excel", str(excel), "--db", COPY_DB, "--apply",
            "--out-dir", str(out_dir), "--vault-root", str(sandbox_vault), "--json",
        ]
        print("[*] 执行 mup_excel_build.py --apply ...")
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
        if proc.returncode != 0:
            print(f"[FAIL] 退出码 {proc.returncode}\nstdout: {proc.stdout}\nstderr: {proc.stderr}")
            return 1
        report = json.loads(proc.stdout)
        if not report.get("ok"):
            print(f"[FAIL] 编排失败: {report.get('stopped')}\n{json.dumps(report, ensure_ascii=False, indent=2)}")
            return 1
        print("[+] 编排执行成功")

        clim = mw._query_rows(
            COPY_DB,
            "SELECT Id FROM dbo.Climatologies WHERE Name={};".format(mw._sql_text(WEATHER_NAME)),
        )
        assert len(clim) == 1, f"Climatologies 期望 1 行，实际 {clim}"
        clim_id = clim[0][0]

        heights = mw._query_rows(
            COPY_DB,
            f"SELECT Meter FROM dbo.ClimatologyHeights WHERE Climatology_Id='{clim_id}';",
        )
        assert len(heights) == 1, f"ClimatologyHeights 期望 1 行，实际 {heights}"
        assert abs(float(heights[0][0]) - HEIGHT) < 1e-6, (
            f"高度期望 {HEIGHT}，实际 {heights[0][0]}")
        print(f"[+] 断言 1: Climatologies 1 行 + ClimatologyHeights.Meter={HEIGHT}")

        ts_rows = mw._query_rows(
            COPY_DB,
            "SELECT ts.Id FROM dbo.ClimatologyTimeSeries ts "
            "JOIN dbo.ClimatologyHeights h ON h.Id=ts.ClimatologyHeight_TimeSeries_Id "
            f"WHERE h.Climatology_Id='{clim_id}';",
        )
        assert len(ts_rows) == 1, f"ClimatologyTimeSeries 期望 1 行，实际 {ts_rows}"
        ts_id = ts_rows[0][0]
        print("[+] 断言 2: ClimatologyTimeSeries 1 行")

        files = mw._query_rows(
            COPY_DB,
            "SELECT f.DisplayName, f.Size, CONVERT(varchar(64), f.Hash, 2), f.Path "
            "FROM dbo.Files f "
            f"WHERE f.ClimatologyTimeSeries_Id='{ts_id}';",
        )
        assert len(files) == 1, f"Files 期望 1 行，实际 {files}"
        display_name, size, stored_hash, rel_path = files[0]
        assert display_name == f"{ts_id}.tim", f"DisplayName 期望 {ts_id}.tim，实际 {display_name}"
        assert int(size) == len(tim_bytes), f"Size 期望 {len(tim_bytes)}，实际 {size}"
        # 默认读通道只显示 varbinary 的首字节（sqlcmd 变长列裁剪），
        # 这里用 CONVERT(..., 2) 让 SQL 侧给出完整大写 hex。
        hash_hex = str(stored_hash).strip()
        assert hash_hex.upper() == tim_md5, f"库内 Hash 与源 .tim MD5 不符: {hash_hex} vs {tim_md5}"
        print("[+] 断言 3: Files DisplayName/Size/Hash 与源 .tim 一致")

        vault_file = sandbox_vault / str(rel_path).replace("\\", "/")
        assert vault_file.is_file(), f"沙盒 vault 缺文件: {vault_file}"
        assert hashlib.md5(vault_file.read_bytes()).hexdigest().upper() == tim_md5, (
            "沙盒 vault 内 .tim MD5 与源文件不一致")
        print(f"[+] 断言 4: 沙盒 vault 物理文件一致: {vault_file}")

    finally:
        if ok_build:
            print(f"[*] DROP 副本库 {COPY_DB} ...")
            mw._run_sql(
                "master",
                f"IF DB_ID(N'{COPY_DB}') IS NOT NULL BEGIN "
                f"ALTER DATABASE [{COPY_DB}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                f"DROP DATABASE [{COPY_DB}]; END",
                timeout=120,
            )
        shutil.rmtree(temp_dir, ignore_errors=True)

    fp_after = fingerprint(PROD_DB)
    diff = diff_fingerprint(fp_before, fp_after)
    assert not diff, f"生产库指纹变化: {diff}"
    print("[+] 断言 5: 生产库 100 表指纹零变化")
    print("=== D4 weather 真实 .tim 落库验证全项通过 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
