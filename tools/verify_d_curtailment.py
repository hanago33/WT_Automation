# encoding: utf-8
"""Task D2 副本库实测脚本：验证 bind_elements 与迟滞三列在真实 LocalDB 中的表现。

数据库安全硬边界：
1. 生产库 MUPLocalDb 只读，严禁任何写入。
2. 仅写入白名单副本库 MUPLocalDb_d_curtailment_verify。
3. 验证完成后 DROP 副本库，清理临时目录。
"""
import json
import shutil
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

COPY_DB = "MUPLocalDb_d_curtailment_verify"
PROD_DB = "MUPLocalDb"


def _drop_db(db: str) -> None:
    drop_sql = (
        f"IF DB_ID(N'{db}') IS NOT NULL BEGIN "
        f"ALTER DATABASE [{db}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
        f"DROP DATABASE [{db}]; "
        f"END"
    )
    mw._run_sql("master", drop_sql, timeout=120)


def _make_curtailment_workbook(path: Path, rows: list[dict]) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "curtailment"
    cols = list(eb.CURTAILMENT_COLUMNS.keys())
    ws.append(cols)
    for r in rows:
        row_vals = [r.get(c) for c in cols]
        ws.append(row_vals)
    wb.save(path)


def run_verify() -> dict:
    results = {}
    temp_dir = Path(tempfile.mkdtemp(prefix="mup_d2_verify_"))
    try:
        print(f"[*] 准备副本库：{COPY_DB}")
        _drop_db(COPY_DB)

        bak_dir = temp_dir / "bak"
        ok, msg = build_copy_db(COPY_DB, bak_dir, replace=True)
        if not ok:
            raise RuntimeError(f"创建副本库失败: {msg}")
        print(f"[+] 副本库就绪: {msg}")

        # 1. 查询综合1与风机总数
        # 非 ASCII 名必须走 _sql_text（hex 通道）：N'中文' 直写会被 sqlcmd stdin
        # 按控制台代码页改写，按名查询永远对不上库内真名。
        analyses = mw._query_rows(
            COPY_DB,
            "SELECT Id FROM dbo.WRAAnalysis WHERE Name={};".format(mw._sql_text("综合1")),
        )
        if not analyses or not analyses[0]:
            raise RuntimeError("副本库中未找到 综合1")
        analysis_id = analyses[0][0]

        total_turbines = mw._query_rows(
            COPY_DB,
            f"SELECT COUNT(*) FROM dbo.WRAAnalysisElements "
            f"WHERE WRAAnalysis_Id='{analysis_id}' "
            f"AND Discriminator='MTDWRAAnalysisWTConfiguration';",
        )
        total_count = int(total_turbines[0][0])
        print(f"[+] 综合1 (Id={analysis_id}) 总风机数: {total_count}")
        assert total_count == 144, f"预期综合1有144台风机，实际为 {total_count}"

        # 2. 确认机型名 WT6250D220-Test 在库中存在
        wtt_rows = mw._query_rows(
            COPY_DB, "SELECT Id, Name FROM dbo.WRAWTType WHERE Name=N'WT6250D220-Test';"
        )
        if not wtt_rows:
            raise RuntimeError("副本库中不存在机型 WT6250D220-Test")
        print(f"[+] 确认机型在库中存在: {wtt_rows[0]}")

        # 3. 为综合1注入 WT6250D220-Test 机型，并将其中 44 台风机归为该机型（44 < 144）
        new_wtt_id = str(uuid.uuid4())
        sql_wtt = f"""
        INSERT INTO dbo.WRAWTType (Id, IsRews, Version, Name, WindTurbineTypeId,
          Certification_Id, Design_Id, PowerCurves_Id, ThrustCurves_Id, WRAAnalysis_Id, TurbulenceIntensity)
        SELECT '{new_wtt_id}', IsRews, Version, Name, WindTurbineTypeId,
          Certification_Id, Design_Id, PowerCurves_Id, ThrustCurves_Id, '{analysis_id}', TurbulenceIntensity
        FROM dbo.WRAWTType WHERE Name=N'WT6250D220-Test';
        """
        ok_ins, out, err = mw._run_sql(COPY_DB, sql_wtt)
        if not ok_ins:
            raise RuntimeError(f"插入 WRAWTType 失败: {err or out}")

        sql_upd = f"""
        UPDATE dbo.WRAAnalysisElements
        SET WindTurbineType_Id = '{new_wtt_id}'
        WHERE Id IN (
            SELECT TOP (44) Id FROM dbo.WRAAnalysisElements
            WHERE WRAAnalysis_Id = '{analysis_id}'
              AND Discriminator = 'MTDWRAAnalysisWTConfiguration'
            ORDER BY Id
        );
        """
        ok_upd, out, err = mw._run_sql(COPY_DB, sql_upd)
        if not ok_upd:
            raise RuntimeError(f"更新风机机型关联失败: {err or out}")

        model_turbines = mw._query_rows(
            COPY_DB,
            f"SELECT COUNT(*) FROM dbo.WRAAnalysisElements e "
            f"JOIN dbo.WRAWTType w ON w.Id=e.WindTurbineType_Id "
            f"WHERE e.WRAAnalysis_Id='{analysis_id}' "
            f"AND e.Discriminator='MTDWRAAnalysisWTConfiguration' "
            f"AND w.Name=N'WT6250D220-Test';",
        )
        model_count = int(model_turbines[0][0])
        print(f"[+] 综合1机型分配结果: WT6250D220-Test={model_count} 台, 全场={total_count} 台")
        assert model_count == 44, f"预期 44 台，实际为 {model_count}"

        # 4. 跑第 1 次 apply：规则 1，bind=WT6250D220-Test，带迟滞三列
        excel1 = temp_dir / "curtailment_rule1_model.xlsx"
        out_dir1 = temp_dir / "out1"
        _make_curtailment_workbook(
            excel1,
            [
                {
                    "analysis": "综合1",
                    "bind": "WT6250D220-Test",
                    "name": "限功率_WT6250",
                    "priority": 1,
                    "type": "wind",
                    "mode": "power_limit",
                    "power-value": 2500.0,
                    "logic": "none",
                    "datasense": "wind_speed",
                    "operator": "greater_than",
                    "value-min": 15.0,
                    "hysteresis": True,
                    "hysteresis-enter": 12.5,
                    "hysteresis-exit": 10.0,
                    "description": "WT6250 机型限功率 2500kW",
                }
            ],
        )
        print("[*] 执行 Run 1: bind=WT6250D220-Test")
        rep1 = eb.run_chain(excel1, COPY_DB, apply=True, out_dir=out_dir1)
        if not rep1["ok"]:
            raise RuntimeError(f"Run 1 失败: {rep1.get('stopped')} | {rep1.get('errors')}")
        print("[+] Run 1 apply 成功")

        # 5. 跑第 2 次 apply：规则 2，bind=all，带迟滞三列
        excel2 = temp_dir / "curtailment_rule2_all.xlsx"
        out_dir2 = temp_dir / "out2"
        _make_curtailment_workbook(
            excel2,
            [
                {
                    "analysis": "综合1",
                    "bind": "all",
                    "name": "全场限功率_ALL",
                    "priority": 2,
                    "type": "wind",
                    "mode": "shutdown",
                    "logic": "none",
                    "datasense": "wind_speed",
                    "operator": "greater_than",
                    "value-min": 25.0,
                    "hysteresis": True,
                    "hysteresis-enter": 12.5,
                    "hysteresis-exit": 10.0,
                    "description": "全场高风速停机",
                }
            ],
        )
        print("[*] 执行 Run 2: bind=all")
        rep2 = eb.run_chain(excel2, COPY_DB, apply=True, out_dir=out_dir2)
        if not rep2["ok"]:
            raise RuntimeError(f"Run 2 失败: {rep2.get('stopped')} | {rep2.get('errors')}")
        print("[+] Run 2 apply 成功")

        # 6. 校验 DB 断言：CurtailmentConstraints 与 Conditions 行/值
        rules_db = mw._query_rows(
            COPY_DB,
            f"SELECT c.Name, c.Priority, c.CurtailmentType, "
            f"d.Datasense, d.ConditionOperator1, d.ValueMin1, d.Hysteresis, "
            f"d.HysteresisValueEnter, d.HysteresisValueExit, "
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysisElementsWT_CurtailmentConstraints j "
            f" WHERE j.CurtailmentConstraints_Id=c.Id) AS BoundCount "
            f"FROM dbo.CurtailmentConstraints c "
            f"JOIN dbo.Conditions d ON d.Id=c.Condition_Id "
            f"WHERE c.WRAAnalysis_Id='{analysis_id}' "
            f"ORDER BY c.Priority;",
        )
        print(f"[+] 查库返回规则信息: {rules_db}")
        assert len(rules_db) == 2, f"预期库内有2条规则，实际有 {len(rules_db)}"

        r1_name, r1_prio, r1_type, r1_ds, r1_op, r1_vmin, r1_hyst, r1_enter, r1_exit, r1_bound = rules_db[0]
        assert r1_name == "限功率_WT6250", f"规则1名称不符: {r1_name}"
        assert r1_hyst == "1", f"规则1 Hysteresis 预期为 1，实际为 {r1_hyst}"
        assert abs(float(r1_enter) - 12.5) < 1e-3, f"规则1 enter 预期 12.5，实际为 {r1_enter}"
        assert abs(float(r1_exit) - 10.0) < 1e-3, f"规则1 exit 预期 10.0，实际为 {r1_exit}"
        assert int(r1_bound) == 44, f"规则1 (WT6250) 绑定数预期为 44，实际为 {r1_bound}"

        r2_name, r2_prio, r2_type, r2_ds, r2_op, r2_vmin, r2_hyst, r2_enter, r2_exit, r2_bound = rules_db[1]
        assert r2_name == "全场限功率_ALL", f"规则2名称不符: {r2_name}"
        assert r2_hyst == "1", f"规则2 Hysteresis 预期为 1，实际为 {r2_hyst}"
        assert abs(float(r2_enter) - 12.5) < 1e-3, f"规则2 enter 预期 12.5，实际为 {r2_enter}"
        assert abs(float(r2_exit) - 10.0) < 1e-3, f"规则2 exit 预期 10.0，实际为 {r2_exit}"
        assert int(r2_bound) == 144, f"规则2 (ALL) 绑定数预期为 144，实际为 {r2_bound}"

        # 断言：按机型绑定数 (44) < 全场绑定数 (144)
        assert int(r1_bound) < int(r2_bound), f"按机型 ({r1_bound}) 未小于全场 ({r2_bound})"
        print(f"[+] 断言通过：按机型绑定数 ({r1_bound}) < 全场绑定数 ({r2_bound})")

        # 7. 跑第 3 次 apply：bind 留空，断言行数与 bind=all 相等
        excel3 = temp_dir / "curtailment_rule3_empty_bind.xlsx"
        out_dir3 = temp_dir / "out3"
        _make_curtailment_workbook(
            excel3,
            [
                {
                    "analysis": "综合1",
                    "bind": None,  # 留空
                    "name": "全场限功率_EMPTY_BIND",
                    "priority": 3,
                    "type": "wind",
                    "mode": "shutdown",
                    "datasense": "wind_speed",
                    "operator": "less_than",
                    "value-min": 3.0,
                    "description": "低风速停机（bind 留空）",
                }
            ],
        )
        print("[*] 执行 Run 3: bind 留空（默认 all）")
        rep3 = eb.run_chain(excel3, COPY_DB, apply=True, out_dir=out_dir3)
        if not rep3["ok"]:
            raise RuntimeError(f"Run 3 失败: {rep3.get('stopped')} | {rep3.get('errors')}")
        print("[+] Run 3 apply 成功")

        r3_bound_rows = mw._query_rows(
            COPY_DB,
            f"SELECT COUNT(*) FROM dbo.WRAAnalysisElementsWT_CurtailmentConstraints j "
            f"JOIN dbo.CurtailmentConstraints c ON c.Id=j.CurtailmentConstraints_Id "
            f"WHERE c.Name={mw._sql_text('全场限功率_EMPTY_BIND')};",
        )
        r3_bound = int(r3_bound_rows[0][0])
        print(f"[+] bind 留空绑定行数: {r3_bound}, bind=all 绑定行数: {r2_bound}")
        assert r3_bound == int(r2_bound), f"bind 留空 ({r3_bound}) 与 bind=all ({r2_bound}) 行数不相等"
        print(f"[+] 断言通过：bind 留空 ({r3_bound}) == bind=all ({r2_bound})")

        results = {
            "ok": True,
            "copy_db": COPY_DB,
            "analysis": "综合1",
            "total_turbines": total_count,
            "wt6250_turbines": model_count,
            "rule_wt6250": {
                "name": r1_name,
                "bound": int(r1_bound),
                "hysteresis": int(r1_hyst),
                "enter": float(r1_enter),
                "exit": float(r1_exit),
            },
            "rule_all": {
                "name": r2_name,
                "bound": int(r2_bound),
                "hysteresis": int(r2_hyst),
                "enter": float(r2_enter),
                "exit": float(r2_exit),
            },
            "rule_empty_bind": {
                "name": "全场限功率_EMPTY_BIND",
                "bound": r3_bound,
            },
        }

    finally:
        print(f"[*] 清理副本库：DROP {COPY_DB}")
        _drop_db(COPY_DB)
        exists_after = mw._query_rows(
            "master", f"SELECT CASE WHEN DB_ID(N'{COPY_DB}') IS NULL THEN 0 ELSE 1 END;"
        )
        if exists_after and exists_after[0][0] == "1":
            print(f"[!] 警告: 副本库 {COPY_DB} DROP 后仍存在！")
        else:
            print(f"[+] 副本库 {COPY_DB} 已成功 DROP")
            results["dropped"] = True

        shutil.rmtree(temp_dir, ignore_errors=True)

    return results


if __name__ == "__main__":
    res = run_verify()
    print("\n--- 验证结果摘要 ---")
    print(json.dumps(res, indent=2, ensure_ascii=False))
