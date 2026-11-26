# encoding: utf-8
"""构建 GUI 抽查用副本库（批次 2 三个新能力），供切库后只读目视验收。

产物库：MUPLocalDb_d_gui_verify（白名单后缀；用完必须 DROP，见 --drop）

内容：
1. project + site + roughness → D1_ROUGH_SITE（ESA10m_2020）；
2. weather 真实 .tim → D4_WX_TIM（137 m，单高度，Excel 链）；
3. weather 合成 TI/TISD 多高度 → D5_WX_TI（137/200，TI→200、TISD→137，
   写者直调；Excel 链仅支持单高度）；
4. 综合1：复制 WT6250D220-Test 并改 44 台风机机型，然后两次限功率 apply
   （bind=机型 + bind=all），均带迟滞 1/12.5/10.0；最后把
   `WRAAnalysisParameters.Global_ComputeCurtailment` 置 1——GUI 的「限功率」
   区块只在该开关打开时才显示规则，开关归 synthesis 参数文档所有，
   curtailment 写者不负责它。

安全：生产库只读（COPY_ONLY + SELECT）；写入只落副本库；不跑计算、不碰 HASP。
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import openpyxl
import mup_excel_build as eb
import mup_weather_import as mw
from tools.verify_form_fill_datalayer import build_copy_db

COPY_DB = "MUPLocalDb_d_gui_verify"
PROD_DB = "MUPLocalDb"
OGC_SOURCE = "ESA10m_2020"
SITE_NAME = "D1_ROUGH_SITE"
TIM_NAME = "D4_WX_TIM"
TI_NAME = "D5_WX_TI"


def _append_row(ws, columns: dict, values: dict) -> None:
    keys = list(columns.keys())
    ws.append(keys)
    ws.append([values.get(key) for key in keys])


def _write_core_book(path: Path, tim: Path) -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    ws = wb.create_sheet(title="project")
    _append_row(ws, eb.PROJECT_COLUMNS, {
        "name": "D1_ROUGH_PROJ", "access-level": "private",
        "latitude": 39.9, "longitude": 116.4, "replace": False,
    })

    ws = wb.create_sheet(title="site")
    _append_row(ws, eb.SITE_COLUMNS, {
        "name": SITE_NAME, "description": "D1 GUI spotcheck site",
        "case-name": "WT", "access-level": "private",
        "center-x": 38561500.0, "center-y": 3165100.0, "radius": 3000.0,
        "replace": False,
    })

    ws = wb.create_sheet(title="roughness")
    _append_row(ws, eb.ROUGHNESS_COLUMNS, {
        "site": SITE_NAME, "case": "WT", "source": OGC_SOURCE,
    })

    ws = wb.create_sheet(title="weather")
    _append_row(ws, eb.WEATHER_COLUMNS, {
        "name": TIM_NAME, "tim": str(tim), "height": 137.0,
        "lat": 39.9, "lon": 116.4, "elev": 50.0, "access-level": "private",
    })

    wb.save(path)
    wb.close()


def _write_curtailment_book(path: Path, rows: list[dict]) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "curtailment"
    keys = list(eb.CURTAILMENT_COLUMNS.keys())
    ws.append(keys)
    for row in rows:
        ws.append([row.get(key) for key in keys])
    wb.save(path)
    wb.close()


def _write_stat_table(path: Path, value: float) -> None:
    lines = ["2"]
    for bin_index in (1, 2):
        vals = ["%.2f" % (value + 0.01 * bin_index)] * 16
        lines.append("%d %s" % (bin_index, " ".join(vals)))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build() -> None:
    import mup_paths

    vault = Path(mup_paths.vault_root(None) or mup_paths.newest_local(mup_paths.data_root()))
    tim = sorted((vault / "DATAFILES" / "TIMESERIES").glob("*.tim"))[0]

    temp_dir = Path(tempfile.mkdtemp(prefix="mup_gui_fixture_"))
    print(f"[*] 建副本库 {COPY_DB} ...")
    ok, msg = build_copy_db(COPY_DB, temp_dir / "bak", replace=True)
    if not ok:
        raise RuntimeError(f"副本库建立失败: {msg}")
    print(f"[+] {msg}")

    core = temp_dir / "core.xlsx"
    _write_core_book(core, tim)
    sandbox_vault = temp_dir / "sandbox_vault"
    sandbox_vault.mkdir()  # 写者要求 vault 根必须已存在（缺省不回退生产 Vault）
    print("[*] 链：project/site/roughness/weather ...")
    rep = eb.run_chain(core, COPY_DB, apply=True, out_dir=temp_dir / "out_core",
                       vault_root=sandbox_vault)
    if not rep["ok"]:
        raise RuntimeError(f"core 链失败: {rep.get('stopped')} | {rep.get('errors')}")

    ti, tisd = temp_dir / "TI.txt", temp_dir / "TISD.txt"
    _write_stat_table(ti, 0.10)
    _write_stat_table(tisd, 0.80)
    print("[*] 写者直调：多高度 TI/TISD ...")
    res = mw.run(
        mw.MastSpec(name=TI_NAME, latitude=39.9, longitude=116.4, elevation=50,
                    height=200.0, extra_heights=[137.0]),
        mw.SourceFiles(ti=ti, tisd=tisd),
        COPY_DB, apply=True, out_dir=temp_dir / "out_ti",
        vault_root=None, mup_dir=mw.resolve_mup_dir()[0] or None,
        ti_height=200.0, tisd_height=137.0,
    )
    if not res.ok:
        raise RuntimeError(f"TI 写者失败: {res.code} {res.message}")

    analysis = mw._query_rows(COPY_DB, "SELECT Id FROM dbo.WRAAnalysis "
                                      "WHERE Name={};".format(mw._sql_text("综合1")))
    if not analysis:
        raise RuntimeError("副本库未找到 综合1")
    analysis_id = analysis[0][0]
    new_wtt_id = str(uuid.uuid4())
    ok_sql, out, err = mw._run_sql(COPY_DB, f"""
        INSERT INTO dbo.WRAWTType (Id, IsRews, Version, Name, WindTurbineTypeId,
          Certification_Id, Design_Id, PowerCurves_Id, ThrustCurves_Id, WRAAnalysis_Id, TurbulenceIntensity)
        SELECT '{new_wtt_id}', IsRews, Version, Name, WindTurbineTypeId,
          Certification_Id, Design_Id, PowerCurves_Id, ThrustCurves_Id, '{analysis_id}', TurbulenceIntensity
        FROM dbo.WRAWTType WHERE Name=N'WT6250D220-Test';
        UPDATE dbo.WRAAnalysisElements SET WindTurbineType_Id='{new_wtt_id}'
        WHERE Id IN (SELECT TOP (44) Id FROM dbo.WRAAnalysisElements
                     WHERE WRAAnalysis_Id='{analysis_id}'
                       AND Discriminator='MTDWRAAnalysisWTConfiguration' ORDER BY Id);
    """)
    if not ok_sql:
        raise RuntimeError(f"机型注入失败: {err or out}")

    common = {
        "analysis": "综合1", "type": "wind", "logic": "none",
        "datasense": "wind_speed", "operator": "greater_than",
        "hysteresis": True, "hysteresis-enter": 12.5, "hysteresis-exit": 10.0,
    }
    for tag, bind, extra in (
        ("model", "WT6250D220-Test",
         {"name": "限功率_WT6250", "priority": 1, "mode": "power_limit", "power-value": 2500.0}),
        ("all", "all",
         {"name": "全场限功率_ALL", "priority": 2, "mode": "shutdown", "value-min": 25.0}),
    ):
        book = temp_dir / f"curtail_{tag}.xlsx"
        _write_curtailment_book(book, [dict(common, bind=bind, **extra)])
        print(f"[*] 链：curtailment {tag} ...")
        rep = eb.run_chain(book, COPY_DB, apply=True, out_dir=temp_dir / f"out_curtail_{tag}")
        if not rep["ok"]:
            raise RuntimeError(f"curtailment {tag} 失败: {rep.get('stopped')} | {rep.get('errors')}")

    # GUI 的「限功率」区块由 synthesis 参数文档的 Global_ComputeCurtailment 控制；
    # curtailment 写者只建规则/绑定，不会替用户勾选「计算限功率」。抽查库要看到
    # 规则就必须补这一位，否则 GUI 只显示一个未勾选的空区块。
    ok_sql, out, err = mw._run_sql(COPY_DB, f"""
        UPDATE dbo.WRAAnalysisParameters SET Global_ComputeCurtailment=1
        WHERE WRAAnalysis_Id='{analysis_id}';
    """)
    if not ok_sql:
        raise RuntimeError(f"计算限功率开关失败: {err or out}")

    print(f"[+] 抽查库就绪: {COPY_DB}（temp={temp_dir}）")
    print("    D1_ROUGH_SITE / D4_WX_TIM / D5_WX_TI / 综合1 两条限功率规则（已开计算限功率）")


def drop() -> None:
    print(f"[*] DROP {COPY_DB} ...")
    mw._run_sql(
        "master",
        f"IF DB_ID(N'{COPY_DB}') IS NOT NULL BEGIN "
        f"ALTER DATABASE [{COPY_DB}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
        f"DROP DATABASE [{COPY_DB}]; END",
        timeout=120,
    )
    exists = mw._query_rows("master", f"SELECT CASE WHEN DB_ID(N'{COPY_DB}') IS NULL "
                                       "THEN 0 ELSE 1 END;")
    if exists and exists[0][0] == "1":
        raise RuntimeError(f"{COPY_DB} DROP 后仍存在")
    print(f"[+] {COPY_DB} 已删除")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--drop", action="store_true", help="删除抽查库后退出")
    args = parser.parse_args()
    if args.drop:
        drop()
    else:
        build()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
