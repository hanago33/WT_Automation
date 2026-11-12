# encoding: utf-8
"""Task D5 副本库实测：weather 多高度下 TI/TISD 的高度路由（ti-height / tisd-height）。

为什么单独做
------------
该路由语义的 owner 是写者（`mup_weather_import._run_multi`）。Excel 链自本轮起已支持
`extra-heights` + `mast-txt`（多高度时序），但一行仍只能选一种时序来源；这里保留
写者级直调，用最小合成夹具把「TI 挂 A 层、TISD 挂 B 层」的语义单独钉死，
与真实材料的 `tools/verify_weather_real_db.py` 分工。

材料
----
本机 Vault 没有 TI/TISD 统计文件，这里**显式构造合成夹具**（2 个风速仓 × 16 方位，
Python 解析器与 MUP C# 宿主都能接受），不代表真实统计材料。真实 `.tim` 落库见
`tools/verify_weather_tim_db.py`。

断言
----
- Climatologies 1 行；ClimatologyHeights 2 行（137 / 200）；
- `--ti-height 200` → 200 层有 ClimatologyTurbulences，137 层无；
- `--tisd-height 137` → 137 层有 ClimatologyTurbulenceStandardDeviations，200 层无；
- 两矩阵非空；写者自检（矩阵 vs 源表逐格）已由 run 内部强制；
- 生产库 100 表指纹写前/写后严格相等；副本库 DROP。

退出码：0 全项通过；1 断言失败；2 前置不成立。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_weather_import as mw
from tools.verify_form_fill_datalayer import build_copy_db, diff_fingerprint, fingerprint

PROD_DB = "MUPLocalDb"
COPY_DB = "MUPLocalDb_d_ti_verify"
WEATHER_NAME = "D5_WX_TI"
H_TI = 200.0
H_TISD = 137.0


def _write_stat_table(path: Path, value: float) -> None:
    """2 个风速仓 × 16 方位；首行=仓数，随后每行 'bin v0..v15'（写者/宿主同口径）。"""
    lines = ["2"]
    for bin_index in (1, 2):
        vals = ["%.2f" % (value + 0.01 * bin_index)] * 16
        lines.append("%d %s" % (bin_index, " ".join(vals)))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    print("=== Task D5 weather TI/TISD 高度路由验证（合成夹具） ===")
    fp_before = fingerprint(PROD_DB)
    temp_dir = Path(tempfile.mkdtemp(prefix="mup_d5_ti_"))
    ok_build = False
    try:
        ti = temp_dir / "TI.txt"
        tisd = temp_dir / "TISD.txt"
        _write_stat_table(ti, 0.10)
        _write_stat_table(tisd, 0.80)

        bak_dir = temp_dir / "bak"
        built, msg = build_copy_db(COPY_DB, bak_dir, replace=True)
        if not built:
            print(f"[FAIL] 副本库建立失败: {msg}")
            return 1
        ok_build = True
        print(f"[+] {msg}")

        out_dir = temp_dir / "out"
        cmd = [
            sys.executable, str(ROOT / "mup_weather_import.py"),
            "--name", WEATHER_NAME,
            "--ti", str(ti), "--tisd", str(tisd),
            "--height", "137", "--height", "200",
            "--ti-height", "200", "--tisd-height", "137",
            "--lat", "39.9", "--lon", "116.4", "--elev", "50",
            "--db", COPY_DB, "--apply", "--out-dir", str(out_dir), "--json",
        ]
        print("[*] 执行 mup_weather_import.py --apply ...")
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
        if proc.returncode != 0:
            print(f"[FAIL] 退出码 {proc.returncode}\nstdout: {proc.stdout}\nstderr: {proc.stderr}")
            return 1
        result = json.loads(proc.stdout)
        if not result.get("ok"):
            print(f"[FAIL] 写者失败: {result.get('code')} {result.get('message')}")
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 1
        print("[+] 写者执行成功（含内部矩阵自检）")

        clim = mw._query_rows(
            COPY_DB,
            "SELECT Id FROM dbo.Climatologies WHERE Name={};".format(mw._sql_text(WEATHER_NAME)),
        )
        assert len(clim) == 1, f"Climatologies 期望 1 行，实际 {clim}"
        clim_id = clim[0][0]

        heights = mw._query_rows(
            COPY_DB,
            f"SELECT Id, Meter FROM dbo.ClimatologyHeights "
            f"WHERE Climatology_Id='{clim_id}' ORDER BY Meter;",
        )
        assert len(heights) == 2, f"ClimatologyHeights 期望 2 行，实际 {heights}"
        by_meter = {round(float(row[1]), 3): row[0] for row in heights}
        assert set(by_meter) == {H_TISD, H_TI}, f"高度集合不符: {sorted(by_meter)}"
        print(f"[+] 断言 1: ClimatologyHeights = {sorted(by_meter)}")

        def matrix_len(table: str, column: str, height_id: str) -> int:
            rows = mw._query_rows(
                COPY_DB,
                f"SELECT DATALENGTH({column}) FROM dbo.{table} "
                f"WHERE ClimatologyHeight_Id='{height_id}';",
            )
            return int(rows[0][0]) if rows else 0

        turb_ti = matrix_len("ClimatologyTurbulences", "PersistedTurbulenceMatrix",
                             by_meter[H_TI])
        turb_tisd = matrix_len("ClimatologyTurbulences", "PersistedTurbulenceMatrix",
                               by_meter[H_TISD])
        tisd_ti = matrix_len("ClimatologyTurbulenceStandardDeviations",
                             "PersistedTurbulenceStandardDeviationMatrix", by_meter[H_TI])
        tisd_tisd = matrix_len("ClimatologyTurbulenceStandardDeviations",
                               "PersistedTurbulenceStandardDeviationMatrix",
                               by_meter[H_TISD])

        assert turb_ti > 0, f"--ti-height 200 的湍流矩阵为空 (len={turb_ti})"
        assert turb_tisd == 0, f"137 层不应有湍流矩阵 (len={turb_tisd})"
        assert tisd_tisd > 0, f"--tisd-height 137 的 TISD 矩阵为空 (len={tisd_tisd})"
        assert tisd_ti == 0, f"200 层不应有 TISD 矩阵 (len={tisd_ti})"
        print(f"[+] 断言 2: TI→{H_TI} 层 (turb={turb_ti}B)，TISD→{H_TISD} 层 "
              f"(tisd={tisd_tisd}B)，交叉层均为空")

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
    print("[+] 断言 3: 生产库 100 表指纹零变化")
    print("=== D5 weather TI/TISD 高度路由验证全项通过 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
