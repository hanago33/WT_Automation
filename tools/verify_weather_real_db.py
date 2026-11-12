# encoding: utf-8
"""副本库实测：真实测风塔材料（Windographer tim.txt + TI/TISD 统计表）。

材料（用户提供，本机路径仅作示例）：
  C1831/1831-*-tim.txt   真实 Windographer 导出（单高度 180 m，60,335 行）
  C1831/1831-*-TI.txt    真实湍流强度表（25 个风速仓 × 16 方位）
  C1831/1831-*-TISD.txt  真实湍流标准差表

两段验证
--------
A. Excel 链（单高度）：`mup_tim_convert` 把 tim.txt 转成内部 .tim →
   project + weather 两 sheet，经 `mup_excel_build --apply` 落副本库；
   断言 Climatologies / ClimatologyHeights / ClimatologyTimeSeries / Files
   与 TI/TISD 矩阵均落库，Files.Hash 与转换后 .tim 的 MD5 一致。
B. 写者级（双高度路由）：真实 TI/TISD + 两个高度，TI→高层、TISD→低层；
   断言高度集合、交叉层为空、各自矩阵非空。

安全
----
* 生产库 MUPLocalDb 只读（SELECT / BACKUP COPY_ONLY）；生产 Vault 只读取源文件。
* 写入只落白名单副本库 `MUPLocalDb_d_weather_real_verify` 与临时沙盒 vault。
* 不启动 MUP GUI、不触 HASP、不跑计算（矩阵由写者既有 C# 宿主计算）。
* 副本库用后 DROP；临时目录清理；生产库 100 表指纹写前/写后严格相等。

退出码：0 全项通过；1 断言失败；2 前置不成立。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import openpyxl
import mup_excel_build as eb
import mup_tim_convert
import mup_weather_import as mw
from tools.verify_form_fill_datalayer import build_copy_db, diff_fingerprint, fingerprint

PROD_DB = "MUPLocalDb"
COPY_DB = "MUPLocalDb_d_weather_real_verify"
WEATHER_NAME = "D6_WX_REAL"
WEATHER_TI_NAME = "D6_WX_REAL_TI"
WEATHER_MULTI_NAME = "D6_WX_REAL_MULTI"


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest().upper()


def _parse_meta(path: Path) -> dict:
    """从 Windographer 头部取 Lat/Lon/Elevation（缺失时给中性值并显式标注）。"""
    meta = {"lat": 0.0, "lon": 0.0, "elev": 0.0}
    head = path.read_text(encoding="utf-8", errors="replace").splitlines()[:20]
    for line in head:
        text = line.strip()
        match = re.match(r"(?i)^Latitude\s*=\s*[NS]?\s*([-+0-9.]+)", text)
        if match:
            meta["lat"] = float(match.group(1))
        match = re.match(r"(?i)^Longitude\s*=\s*[EW]?\s*([-+0-9.]+)", text)
        if match:
            meta["lon"] = float(match.group(1))
        match = re.match(r"(?i)^Elevation\s*=\s*([-+0-9.]+)", text)
        if match:
            meta["elev"] = float(match.group(1))
    return meta


def _append_row(ws, columns: dict, values: dict) -> None:
    keys = list(columns.keys())
    ws.append(keys)
    ws.append([values.get(key) for key in keys])


def _write_core_book(path: Path, tim: Path, height: float, meta: dict,
                     ti: Path, tisd: Path) -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    ws = wb.create_sheet(title="project")
    _append_row(ws, eb.PROJECT_COLUMNS, {
        "name": "D6_WX_REAL_PROJ", "access-level": "private",
        "latitude": meta["lat"], "longitude": meta["lon"], "replace": False,
    })

    ws = wb.create_sheet(title="weather")
    _append_row(ws, eb.WEATHER_COLUMNS, {
        "name": WEATHER_NAME, "tim": str(tim), "ti": str(ti), "tisd": str(tisd),
        "height": height, "ti-height": height, "tisd-height": height,
        "lat": meta["lat"], "lon": meta["lon"], "elev": meta["elev"],
        "access-level": "private",
    })

    wb.save(path)
    wb.close()


def _make_multi_mast_txt(src: Path, dst: Path, high: float) -> None:
    """把真实单高度 tim.txt 复制成双高度（同一列复制到 high 层）。

    这是**合成时序**（只为打通 Excel 多高度链路），TI/TISD 仍用真实材料；
    输出头把非日期列的高度记号改成 high，数据行复制同样的两列值。
    """
    lines = src.read_text(encoding="utf-8").splitlines()
    header_idx = next((idx for idx, line in enumerate(lines) if "Date/Time" in line), None)
    if header_idx is None:
        raise RuntimeError("源 tim.txt 找不到 Date/Time 表头")
    header = lines[header_idx].split("\t")
    while header and header[-1] == "":       # Windographer 表头行常带尾随 Tab
        header.pop()
    extra_headers = [
        re.sub(r"(?<![\d.])\d+(?:\.\d+)?m", "{:.2f}m".format(high), field)
        for field in header[1:]
    ]
    out = list(lines[:header_idx])
    out.append("\t".join(header + extra_headers))
    width = len(header)
    for line in lines[header_idx + 1:]:
        fields = line.split("\t")
        while fields and fields[-1] == "":
            fields.pop()
        if line.strip() and len(fields) == width:
            out.append("\t".join(fields + fields[1:]))
        else:
            out.append(line)
    dst.write_text("\n".join(out) + "\n", encoding="utf-8")


def _write_multi_book(path: Path, mast_txt: Path, height: float, high: float,
                      meta: dict, ti: Path, tisd: Path) -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    ws = wb.create_sheet(title="project")
    _append_row(ws, eb.PROJECT_COLUMNS, {
        "name": "D6_WX_MULTI_PROJ", "access-level": "private",
        "latitude": meta["lat"], "longitude": meta["lon"], "replace": False,
    })

    ws = wb.create_sheet(title="weather")
    _append_row(ws, eb.WEATHER_COLUMNS, {
        "name": WEATHER_MULTI_NAME, "mast-txt": str(mast_txt),
        "ti": str(ti), "tisd": str(tisd),
        "height": height, "extra-heights": ";".join("%g" % value for value in [high]),
        "ti-height": high, "tisd-height": height,
        "lat": meta["lat"], "lon": meta["lon"], "elev": meta["elev"],
        "access-level": "private",
    })

    wb.save(path)
    wb.close()


def _climatology_id(name: str) -> str:
    rows = mw._query_rows(
        COPY_DB,
        "SELECT Id FROM dbo.Climatologies WHERE Name={};".format(mw._sql_text(name)),
    )
    assert len(rows) == 1, "Climatologies 期望 1 行，实际 {}".format(rows)
    return rows[0][0]


def _heights(clim_id: str) -> dict[float, str]:
    rows = mw._query_rows(
        COPY_DB,
        "SELECT Id, Meter FROM dbo.ClimatologyHeights "
        "WHERE Climatology_Id='{}' ORDER BY Meter;".format(clim_id),
    )
    return {round(float(row[1]), 3): row[0] for row in rows}


def _matrix_len(table: str, column: str, height_id: str) -> int:
    rows = mw._query_rows(
        COPY_DB,
        "SELECT DATALENGTH({}) FROM dbo.{} WHERE ClimatologyHeight_Id='{}';".format(
            column, table, height_id),
    )
    return int(rows[0][0]) if rows else 0


def _run_writer_multi(ti: Path, tisd: Path, heights: list[float],
                      ti_height: float, tisd_height: float, meta: dict,
                      out_dir: Path) -> dict:
    cmd = [
        sys.executable, str(ROOT / "mup_weather_import.py"),
        "--name", WEATHER_TI_NAME,
        "--ti", str(ti), "--tisd", str(tisd),
        "--lat", repr(meta["lat"]), "--lon", repr(meta["lon"]),
        "--elev", repr(meta["elev"]),
        "--ti-height", repr(ti_height), "--tisd-height", repr(tisd_height),
        "--db", COPY_DB, "--apply", "--out-dir", str(out_dir), "--json",
    ]
    for height in heights:
        cmd += ["--height", repr(height)]
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
    if proc.returncode != 0:
        raise RuntimeError("写者退出码 {}：{}\n{}".format(
            proc.returncode, proc.stdout, proc.stderr))
    return json.loads(proc.stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mast-txt", required=True, help="Windographer *-tim.txt")
    parser.add_argument("--ti", required=True, help="真实 TI 统计表")
    parser.add_argument("--tisd", required=True, help="真实 TISD 统计表")
    args = parser.parse_args()

    mast_txt = Path(args.mast_txt).expanduser()
    ti = Path(args.ti).expanduser()
    tisd = Path(args.tisd).expanduser()
    for path in (mast_txt, ti, tisd):
        if not path.is_file():
            print("[FAIL] 材料不存在: {}".format(path))
            return 2

    ti_md5, tisd_md5 = _md5(ti), _md5(tisd)
    print("=== D6 weather 真实材料副本库验证 ===")
    print("[+] 材料: {} / {} / {}".format(mast_txt.name, ti.name, tisd.name))
    print("[i] TI MD5={} TISD MD5={}{}".format(
        ti_md5, tisd_md5, "（两份文件字节相同）" if ti_md5 == tisd_md5 else ""))
    if ti_md5 == tisd_md5:
        print("[i] 注意：源 TI/TISD 内容相同；本验证只证明「路由到不同表/高度」正确，"
              "不代表 TI 与 TISD 数值独立。")

    meta = _parse_meta(mast_txt)
    fp_before = fingerprint(PROD_DB)
    temp_dir = Path(tempfile.mkdtemp(prefix="mup_d6_weather_real_"))
    sandbox_vault = temp_dir / "sandbox_vault"
    sandbox_vault.mkdir()
    built = False
    try:
        print("[*] 转换 tim.txt → 内部 .tim ...")
        conv = mup_tim_convert.convert(
            mast_txt, None, out_dir=temp_dir / "conv", missing="fail")
        outputs = conv["outputs"]
        if len(outputs) != 1:
            print("[FAIL] 真实 tim.txt 期望单高度组，实际 {} 组：{}".format(
                len(outputs), [item["height"] for item in outputs]))
            return 1
        height = float(outputs[0]["height"])
        tim = Path(outputs[0]["path"])
        print("[+] 转换完成: {} 行 → {}（高度 {} m）".format(
            outputs[0]["records"], tim.name, height))

        print("[*] 建副本库 {} ...".format(COPY_DB))
        ok, msg = build_copy_db(COPY_DB, temp_dir / "bak", replace=True)
        if not ok:
            print("[FAIL] 副本库建立失败: {}".format(msg))
            return 1
        built = True
        print("[+] {}".format(msg))

        # --- A. Excel 链（单高度） -------------------------------------
        book = temp_dir / "d6_real.xlsx"
        _write_core_book(book, tim, height, meta, ti, tisd)
        rep = eb.run_chain(
            book, COPY_DB, apply=True, out_dir=temp_dir / "out_core",
            vault_root=str(sandbox_vault))
        if not rep["ok"]:
            print("[FAIL] Excel 链失败: {} | {}".format(
                rep.get("stopped"), rep.get("errors")))
            return 1
        print("[+] Excel 链执行成功")

        clim_id = _climatology_id(WEATHER_NAME)
        by_meter = _heights(clim_id)
        assert set(by_meter) == {round(height, 3)}, \
            "高度集合不符: {}".format(sorted(by_meter))
        height_id = by_meter[round(height, 3)]
        assert _matrix_len("ClimatologyTurbulences", "PersistedTurbulenceMatrix",
                           height_id) > 0, "TI 矩阵为空"
        assert _matrix_len("ClimatologyTurbulenceStandardDeviations",
                           "PersistedTurbulenceStandardDeviationMatrix",
                           height_id) > 0, "TISD 矩阵为空"
        print("[+] 断言 A1: Climatologies/Heights({} m)/TI/TISD 均落库".format(height))

        ts_rows = mw._query_rows(
            COPY_DB,
            "SELECT ts.Id FROM dbo.ClimatologyTimeSeries ts "
            "JOIN dbo.ClimatologyHeights h ON h.Id=ts.ClimatologyHeight_TimeSeries_Id "
            "WHERE h.Climatology_Id='{}';".format(clim_id),
        )
        assert len(ts_rows) == 1, "ClimatologyTimeSeries 期望 1 行，实际 {}".format(ts_rows)
        ts_id = ts_rows[0][0]
        files = mw._query_rows(
            COPY_DB,
            "SELECT f.DisplayName, f.Size, CONVERT(varchar(64), f.Hash, 2) "
            "FROM dbo.Files f WHERE f.ClimatologyTimeSeries_Id='{}';".format(ts_id),
        )
        assert len(files) == 1, "Files 期望 1 行，实际 {}".format(files)
        display_name, size, stored_hash = files[0]
        assert display_name == "{}.tim".format(ts_id), \
            "DisplayName 期望 {}.tim，实际 {}".format(ts_id, display_name)
        assert int(size) == tim.stat().st_size, \
            "Files.Size 与转换后 .tim 不符: {} vs {}".format(size, tim.stat().st_size)
        assert str(stored_hash).strip().upper() == _md5(tim), \
            "Files.Hash 与转换后 .tim MD5 不符: {}".format(stored_hash)
        print("[+] 断言 A2: TimeSeries/Files（DisplayName/Size/Hash）一致")

        # --- B. 写者级双高度路由 ---------------------------------------
        high = height + 20.0
        res = _run_writer_multi(ti, tisd, [height, high], high, height,
                                meta, temp_dir / "out_ti")
        if not res.get("ok"):
            print("[FAIL] 写者双高度失败: {} {}".format(
                res.get("code"), res.get("message")))
            return 1
        clim_id = _climatology_id(WEATHER_TI_NAME)
        by_meter = _heights(clim_id)
        assert set(by_meter) == {round(height, 3), round(high, 3)}, \
            "双高度集合不符: {}".format(sorted(by_meter))

        low_id, high_id = by_meter[round(height, 3)], by_meter[round(high, 3)]
        ti_low = _matrix_len("ClimatologyTurbulences", "PersistedTurbulenceMatrix", low_id)
        ti_high = _matrix_len("ClimatologyTurbulences", "PersistedTurbulenceMatrix", high_id)
        tisd_low = _matrix_len("ClimatologyTurbulenceStandardDeviations",
                               "PersistedTurbulenceStandardDeviationMatrix", low_id)
        tisd_high = _matrix_len("ClimatologyTurbulenceStandardDeviations",
                                "PersistedTurbulenceStandardDeviationMatrix", high_id)
        assert ti_high > 0 and ti_low == 0, \
            "TI 应只落 {} m：low={} high={}".format(high, ti_low, ti_high)
        assert tisd_low > 0 and tisd_high == 0, \
            "TISD 应只落 {} m：low={} high={}".format(height, tisd_low, tisd_high)
        print("[+] 断言 B1: TI→{} m、TISD→{} m，交叉层为空（真实材料）".format(
            high, height))

        # --- C. Excel 链（多高度：mast-txt + extra-heights） --------------
        # 时序是合成双高度（复制真实列），TI/TISD 仍为真实材料；验证的是
        # Excel → 写者 → 两层的完整接线，不是新数据来源。
        multi_txt = temp_dir / "multi_mast.txt"
        _make_multi_mast_txt(mast_txt, multi_txt, high)
        book = temp_dir / "d6_multi.xlsx"
        _write_multi_book(book, multi_txt, height, high, meta, ti, tisd)
        rep = eb.run_chain(
            book, COPY_DB, apply=True, out_dir=temp_dir / "out_multi",
            vault_root=str(sandbox_vault))
        if not rep["ok"]:
            print("[FAIL] Excel 多高度链失败: {} | {}".format(
                rep.get("stopped"), rep.get("errors")))
            return 1
        clim_id = _climatology_id(WEATHER_MULTI_NAME)
        by_meter = _heights(clim_id)
        assert set(by_meter) == {round(height, 3), round(high, 3)}, \
            "Excel 多高度层位不符: {}".format(sorted(by_meter))
        low_id, high_id = by_meter[round(height, 3)], by_meter[round(high, 3)]
        assert _matrix_len("ClimatologyTurbulences", "PersistedTurbulenceMatrix",
                           high_id) > 0
        assert _matrix_len("ClimatologyTurbulences", "PersistedTurbulenceMatrix",
                           low_id) == 0
        assert _matrix_len("ClimatologyTurbulenceStandardDeviations",
                           "PersistedTurbulenceStandardDeviationMatrix", low_id) > 0
        assert _matrix_len("ClimatologyTurbulenceStandardDeviations",
                           "PersistedTurbulenceStandardDeviationMatrix", high_id) == 0
        print("[+] 断言 C1: Excel 链 extra-heights/mast-txt 建成 {} / {} 两层，"
              "TI→{}、TISD→{}".format(height, high, high, height))

    finally:
        if built:
            print("[*] DROP 副本库 {} ...".format(COPY_DB))
            mw._run_sql(
                "master",
                "IF DB_ID(N'{}') IS NOT NULL BEGIN "
                "ALTER DATABASE [{}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                "DROP DATABASE [{}]; END".format(COPY_DB, COPY_DB, COPY_DB),
                timeout=120,
            )
        shutil.rmtree(temp_dir, ignore_errors=True)

    fp_after = fingerprint(PROD_DB)
    diff = diff_fingerprint(fp_before, fp_after)
    assert not diff, "生产库指纹变化: {}".format(diff)
    print("[+] 断言 D: 生产库 100 表指纹零变化")
    print("=== D6 weather 真实材料验证全项通过 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
