# encoding: utf-8
"""离线风频矩阵生产库只读端到端验证工具。

从生产数据库 (localdb)\\Meteodyn 读取指定综合/测风塔的 ClimatologyFrequenciesContainers，
并读取对应的高度时序 .tim 文件，运行离线计算与序列化，断言 0 字节差异。
严格只读，不修改数据库，不启动 MUP 进程。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mup_freq_offline import compute_frequency, serialize_offline_frequency
import mup_sql
from mup_tim_convert import parse_tim, DATASENS_WIND_SPEED, DATASENS_WIND_DIRECTION

# 实例名与库名不在此固化：一律调用期问 mup_sql（MUP_LOCALDB_SERVER / MUP_LOCALDB_NAME，
# 缺省回落到 mup_sql.DEFAULT_SERVER / DEFAULT_DB_NAME）。原先本文件自带一份
# `(localdb)\...` + `"MUPLocalDb"` 常量，内网会直接连错实例且无法用环境变量纠正（P1 #4）。


def _read_blobs_from_db(
    server: str, db: str, clim_name: str, height: float
) -> tuple[bytes, bytes]:
    """通过 PowerShell SqlClient 从数据库只读导出两个 blob。"""
    ps_exe = shutil.which("powershell")
    if not ps_exe:
        raise RuntimeError("未在系统 PATH 中找到 powershell 可执行程序")

    safe_server = server.replace("'", "''")
    safe_db = db.replace("'", "''")
    safe_clim = clim_name.replace("'", "''")
    safe_height = float(height)

    ps_cmd = f"""
$cs = 'Server={safe_server};Database={safe_db};';
{mup_sql.PS_CONNECTION_AUTH_SNIPPET}
$conn = New-Object System.Data.SqlClient.SqlConnection($cs);
$conn.Open();
$cmd = $conn.CreateCommand();
$cmd.CommandText = @"
SELECT fc.PersistedOccurrencyMatrix, fc.PersistedPercentagesOfWindFrequencyPerDirection
FROM dbo.ClimatologyFrequenciesContainers fc
JOIN dbo.ClimatologyStabilities s ON fc.ClimatologyStability_Id = s.Id
JOIN dbo.ClimatologyHeights h ON s.ClimatologyHeight_Id = h.Id
JOIN dbo.Climatologies c ON h.Climatology_Id = c.Id
WHERE c.Name = @clim_name AND ABS(h.Meter - @height) < 0.1;
"@;
$pName = New-Object System.Data.SqlClient.SqlParameter('@clim_name', [System.Data.SqlDbType]::NVarChar, 256);
$pName.Value = '{safe_clim}';
[void]$cmd.Parameters.Add($pName);

$pHeight = New-Object System.Data.SqlClient.SqlParameter('@height', [System.Data.SqlDbType]::Float);
$pHeight.Value = [double]{safe_height};
[void]$cmd.Parameters.Add($pHeight);

$r = $cmd.ExecuteReader();
if ($r.Read()) {{
    $f = [Convert]::ToBase64String($r.GetValue(0));
    $p = [Convert]::ToBase64String($r.GetValue(1));
    [Console]::Out.WriteLine($f);
    [Console]::Out.WriteLine($p);
}} else {{
    [Console]::Error.WriteLine("未找到匹配记录: {safe_clim} / {safe_height}m");
    exit 2;
}}
$r.Close();
$conn.Close();
"""
    res = subprocess.run(
        [ps_exe, "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=mup_sql.subprocess_env(),
    )
    if res.returncode != 0:
        raise RuntimeError(f"读取数据库失败: {res.stderr.strip() or res.stdout.strip()}")

    lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"数据库未返回完整 blob 数据: {res.stdout}")

    import base64

    freq_bytes = base64.b64decode(lines[0])
    pct_bytes = base64.b64decode(lines[1])
    return freq_bytes, pct_bytes


def verify(
    clim_name: str,
    height: float,
    tim_path: Path,
    *,
    server: Optional[str] = None,
    db: Optional[str] = None,
    locale_lcid: int = 30724,
) -> bool:
    server = server or mup_sql.sql_server()
    db = db or mup_sql.default_db_name()
    print(f"=== 验证目标: {clim_name} ({height}m) ===")
    print(f"读取时序: {tim_path}")
    if not tim_path.is_file():
        print(f"错误: 时序文件不存在: {tim_path}")
        return False

    records = parse_tim(tim_path.read_bytes())
    print(f"时序记录数: {len(records)}")

    speeds = [float(dict(p)[DATASENS_WIND_SPEED]) for t, p in records]
    dirs = [float(dict(p)[DATASENS_WIND_DIRECTION]) for t, p in records]

    print("计算离线风频矩阵...")
    res = compute_frequency(speeds, dirs)
    print(f"计算完成: speeds_number={res.speeds_number}, 总样本数={res.total_count}")

    with tempfile.TemporaryDirectory(prefix="mup_freq_verify_") as tmp:
        freq_path, pct_path = serialize_offline_frequency(res, tmp, locale_lcid=locale_lcid)
        gen_freq = freq_path.read_bytes()
        gen_pct = pct_path.read_bytes()

    print(f"从生产数据库 {server}\\{db} 获取金样...")
    gold_freq, gold_pct = _read_blobs_from_db(server, db, clim_name, height)

    freq_match = gen_freq == gold_freq
    pct_match = gen_pct == gold_pct

    print(f"freq.bin 对比: {'PASS (0 差异)' if freq_match else 'FAIL'} | 长度: {len(gen_freq)} vs {len(gold_freq)}")
    print(f"pct.bin  对比: {'PASS (0 差异)' if pct_match else 'FAIL'} | 长度: {len(gen_pct)} vs {len(gold_pct)}")

    if freq_match and pct_match:
        print("结论: 端到端字节回归 100% 验证通过！")
        return True
    else:
        print("结论: 验证失败，存在字节差异！")
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="MUP 离线风频矩阵生产库端到端验证工具")
    parser.add_argument("--climatology", default="C1831", help="测风塔/综合名称 (默认 C1831)")
    parser.add_argument("--height", type=float, default=125.0, help="高度 (米, 默认 125)")
    parser.add_argument("--tim", type=Path, help=".tim 文件路径 (默认自动推断)")
    parser.add_argument("--server", help="SQL Server 实例名（缺省 MUP_LOCALDB_SERVER）")
    parser.add_argument("--db", help="数据库名（缺省 MUP_LOCALDB_NAME）")
    parser.add_argument("--locale", type=int, default=30724, help="Locale LCID (默认 30724)")
    args = parser.parse_args()

    tim_file = args.tim
    if not tim_file:
        import mup_paths
        vroot = mup_paths.vault_root()
        if args.climatology == "C1831":
            env_p = os.getenv("MUP_TIM_C1831")
            if env_p and Path(env_p).is_file():
                tim_file = Path(env_p)
            elif vroot:
                tim_file = Path(vroot) / "DATAFILES" / "TIMESERIES" / "2082c7d4-d9a6-455d-a737-60179bebe320.tim"
        elif args.climatology == "testMESO":
            env_p = os.getenv("MUP_TIM_TESTMESO")
            if env_p and Path(env_p).is_file():
                tim_file = Path(env_p)
            elif vroot:
                tim_file = Path(vroot) / "DATAFILES" / "TIMESERIES" / "74bedf60-b19f-43ec-9be9-35e7dd499c21.tim"
            if args.height == 125.0:
                args.height = 80.0
        if not tim_file or not tim_file.is_file():
            print("请显式指定 --tim 路径，或设置环境变量 MUP_TIM_C1831/MUP_TIM_TESTMESO")
            return 1

    ok = verify(args.climatology, args.height, tim_file, server=args.server, db=args.db, locale_lcid=args.locale)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
