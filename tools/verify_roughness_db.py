# encoding: utf-8
"""Task D1 副本库实测验证脚本：
1. 记录生产库 MUPLocalDb 写前基线（只读 SELECT）；
2. 建立 MUPLocalDb_d_roughness_verify（COPY_ONLY 备份还原）；
3. 构造临时工作簿（含 project, site, roughness 三个 sheet，临时目录落盘，绝不修改 samples/）；
4. 运行 mup_excel_build.py --excel <path> --db MUPLocalDb_d_roughness_verify --apply --json；
5. 断言三处：
   - EnvironmentData 的 MTDSiteRoughnessDataWithDatabase 行数 +1；
   - DataSource.TopographyStream_Id 指向所选 OGC 流（ESA10m_2020）；
   - Case_EnvironmentDatas 关联行 +1。
6. DROP 副本库 MUPLocalDb_d_roughness_verify；
7. 核对生产库 MUPLocalDb 未被写入（写后计数与写前基线严格等值）。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_excel_build as eb
import mup_weather_import as mw
from tools.verify_form_fill_datalayer import build_copy_db

PROD_DB = "MUPLocalDb"
COPY_DB = "MUPLocalDb_d_roughness_verify"
OGC_SOURCE = "ESA10m_2020"


def query_baseline(db: str) -> dict[str, int]:
    """只读查询关键表计数。"""
    sql = (
        "SELECT Discriminator, COUNT(*) FROM dbo.EnvironmentData GROUP BY Discriminator "
        "UNION ALL SELECT 'DataSource', COUNT(*) FROM dbo.DataSource "
        "UNION ALL SELECT 'Case_EnvironmentDatas', COUNT(*) FROM dbo.Case_EnvironmentDatas "
        "UNION ALL SELECT 'Projects', COUNT(*) FROM dbo.Projects "
        "UNION ALL SELECT 'Sites', COUNT(*) FROM dbo.Sites "
        "UNION ALL SELECT 'Cases', COUNT(*) FROM dbo.Cases;"
    )
    rows = mw._query_rows(db, sql)
    return {r[0]: int(r[1]) for r in rows if len(r) >= 2}


def create_test_workbook(target_dir: Path) -> Path:
    """在指定目录生成测试工作簿（project + site + roughness）。"""
    import openpyxl

    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    # 1. project
    ws_proj = wb.create_sheet(title="project")
    ws_proj.append(list(eb.PROJECT_COLUMNS.keys()))
    ws_proj.append(["D1_ROUGH_PROJ", "private", 39.9, 116.4, False])

    # 2. site
    ws_site = wb.create_sheet(title="site")
    ws_site.append(list(eb.SITE_COLUMNS.keys()))
    ws_site.append(["D1_ROUGH_SITE", "D1测试站点", "WT", "private", 38561500.0, 3165100.0, 3000.0, None, False])

    # 3. roughness
    ws_rough = wb.create_sheet(title="roughness")
    ws_rough.append(list(eb.ROUGHNESS_COLUMNS.keys()))
    # 列: site, case, source, index-file, unit, density, info-type, file-order-index, use-rasterization, replace
    ws_rough.append(["D1_ROUGH_SITE", "WT", OGC_SOURCE, None, None, None, None, None, None, None])

    excel_path = target_dir / "d1_roughness_test.xlsx"
    wb.save(excel_path)
    wb.close()
    return excel_path


def main() -> int:
    print(f"=== Task D1 副本库实测开始 ===")

    # 0. 生产库安全前置检查
    print(f"1. 记录生产库 {PROD_DB} 写前基线（严格只读）...")
    prod_baseline_before = query_baseline(PROD_DB)
    print(f"   生产库基线: {prod_baseline_before}")

    # 获取 ESA10m_2020 对应的 OgcStream.Id
    stream_rows = mw._query_rows(
        PROD_DB,
        "SELECT Id, IdOgcData, DisplayName FROM dbo.OgcStream WHERE DisplayName='ESA10m_2020';"
    )
    if not stream_rows:
        print("   [FAIL] 无法在生产库解析 ESA10m_2020 的 OgcStream.Id")
        return 1
    expected_stream_id = stream_rows[0][0]
    print(f"   已解析 OGC 流: Id={expected_stream_id}, Name={stream_rows[0][2]}")

    # 2. 建立副本库
    bak_dir = Path(tempfile.gettempdir()) / "d1_roughness_bak"
    bak_dir.mkdir(parents=True, exist_ok=True)
    print(f"2. 建立副本库 {COPY_DB} (COPY_ONLY restore)...")
    built, msg = build_copy_db(COPY_DB, bak_dir, replace=True)
    if not built:
        print(f"   [FAIL] 副本库建立失败: {msg}")
        return 1
    print(f"   [OK] {msg}")

    # 记录副本库写前基线
    copy_baseline_before = query_baseline(COPY_DB)
    rough_count_before = copy_baseline_before.get("MTDSiteRoughnessDataWithDatabase", 0)
    case_env_count_before = copy_baseline_before.get("Case_EnvironmentDatas", 0)
    print(f"   副本库写前基线: MTDSiteRoughnessDataWithDatabase={rough_count_before}, "
          f"Case_EnvironmentDatas={case_env_count_before}")

    # 3. 构造临时工作簿并运行 apply
    work_dir = Path(tempfile.gettempdir()) / "d1_roughness_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    excel_path = create_test_workbook(work_dir)
    print(f"3. 构造临时工作簿: {excel_path}")

    print(f"4. 执行 mup_excel_build.py --apply...")
    cmd = [
        sys.executable,
        str(ROOT / "mup_excel_build.py"),
        "--excel", str(excel_path),
        "--db", COPY_DB,
        "--apply",
        "--out-dir", str(work_dir / "out"),
        "--json",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
    if proc.returncode != 0:
        print(f"   [FAIL] mup_excel_build.py 退出码非 0: {proc.returncode}")
        print(f"   stdout: {proc.stdout}")
        print(f"   stderr: {proc.stderr}")
        return 1

    try:
        report = json.loads(proc.stdout)
    except Exception as exc:
        print(f"   [FAIL] 解析输出 JSON 失败: {exc}\n   stdout: {proc.stdout}")
        return 1

    if not report.get("ok"):
        print(f"   [FAIL] 编排执行失败: {report.get('stopped')}")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1
    print(f"   [OK] 编排执行成功完成")

    # 5. 断言三处
    print(f"5. 验证三处数据库写入事实...")
    copy_baseline_after = query_baseline(COPY_DB)

    # 断言 1: 目标站点下恰好 1 行 MTDSiteRoughnessDataWithDatabase
    # （按站点精确定位；全局 +1 只作旁证，避免将来别的步骤写同类行时计数互相掩盖）
    rough_count_after = copy_baseline_after.get("MTDSiteRoughnessDataWithDatabase", 0)
    assert rough_count_after == rough_count_before + 1, (
        f"断言 1a 失败: MTDSiteRoughnessDataWithDatabase 全局计数期望 {rough_count_before + 1}，"
        f"实际 {rough_count_after}"
    )
    scoped_rough = mw._query_rows(
        COPY_DB,
        "SELECT COUNT(*) FROM dbo.EnvironmentData e "
        "JOIN dbo.Sites s ON s.Id=e.Parent_Id "
        "WHERE s.Name='D1_ROUGH_SITE' AND e.Discriminator='MTDSiteRoughnessDataWithDatabase';"
    )
    scoped_rough_count = int(scoped_rough[0][0]) if scoped_rough else -1
    assert scoped_rough_count == 1, (
        f"断言 1b 失败: 目标站点 D1_ROUGH_SITE 下的粗糙度行数期望 1，实际 {scoped_rough_count}"
    )
    print(f"   [OK] 断言 1 通过: 目标站点下恰好 1 行 MTDSiteRoughnessDataWithDatabase"
          f"（全局 {rough_count_before}→{rough_count_after}）")

    # 断言 2: DataSource.TopographyStream_Id 指向所选 OGC 流
    ds_rows = mw._query_rows(
        COPY_DB,
        "SELECT d.TopographyStream_Id, o.DisplayName "
        "FROM dbo.DataSource d "
        "JOIN dbo.OgcStream o ON o.Id=d.TopographyStream_Id "
        "JOIN dbo.EnvironmentData e ON e.Id=d.EnvironmentData_Id "
        "JOIN dbo.Sites s ON s.Id=e.Parent_Id "
        "WHERE s.Name='D1_ROUGH_SITE' AND e.Discriminator='MTDSiteRoughnessDataWithDatabase';"
    )
    assert ds_rows and len(ds_rows) == 1, f"断言 2 失败: 找不到目标站点的 DataSource 记录: {ds_rows}"
    got_stream_id = ds_rows[0][0]
    got_stream_name = ds_rows[0][1]
    assert got_stream_id.lower() == expected_stream_id.lower(), (
        f"断言 2 失败: TopographyStream_Id={got_stream_id}，期望={expected_stream_id}"
    )
    print(f"   [OK] 断言 2 通过: DataSource.TopographyStream_Id 准确指向 {got_stream_name} ({got_stream_id})")

    # 断言 3: Case_EnvironmentDatas 关联行 +1
    case_env_count_after = copy_baseline_after.get("Case_EnvironmentDatas", 0)
    assert case_env_count_after == case_env_count_before + 1, (
        f"断言 3 失败: Case_EnvironmentDatas 关联行数期望 {case_env_count_before + 1}，实际 {case_env_count_after}"
    )
    case_link_rows = mw._query_rows(
        COPY_DB,
        "SELECT c.Name, e.Discriminator "
        "FROM dbo.Case_EnvironmentDatas ce "
        "JOIN dbo.Cases c ON c.Id=ce.CaseId "
        "JOIN dbo.EnvironmentData e ON e.Id=ce.EnvironmentDataId "
        "JOIN dbo.Sites s ON s.Id=c.Parent_Id "
        "WHERE s.Name='D1_ROUGH_SITE';"
    )
    assert case_link_rows and len(case_link_rows) == 1, f"断言 3 失败: 目标 Case 关联缺失: {case_link_rows}"
    linked_case, linked_discriminator = case_link_rows[0][0], case_link_rows[0][1]
    assert linked_case == "WT", f"断言 3 失败: 关联 Case 期望 'WT'，实际 {linked_case!r}"
    assert linked_discriminator == "MTDSiteRoughnessDataWithDatabase", (
        f"断言 3 失败: 关联 EnvironmentData 判别值期望 MTDSiteRoughnessDataWithDatabase，"
        f"实际 {linked_discriminator!r}"
    )
    print(f"   [OK] 断言 3 通过: Case 'WT' 关联且判别值为 MTDSiteRoughnessDataWithDatabase"
          f"（Case_EnvironmentDatas 全局 {case_env_count_before}→{case_env_count_after}）")

    # 6. 删除副本库
    print(f"6. 清理并 DROP 副本库 {COPY_DB}...")
    drop_sql = (
        f"ALTER DATABASE [{COPY_DB}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
        f"DROP DATABASE [{COPY_DB}];"
    )
    ok_drop, out_drop, err_drop = mw._run_sql("master", drop_sql, timeout=120)
    if not ok_drop:
        print(f"   [WARN] DROP 副本库失败: {err_drop or out_drop}")
    else:
        print(f"   [OK] 副本库 {COPY_DB} 已成功 DROP")

    # 7. 核对生产库未被写入
    print(f"7. 核对生产库 {PROD_DB} 是否被写入...")
    prod_baseline_after = query_baseline(PROD_DB)
    assert prod_baseline_before == prod_baseline_after, (
        f"生产库红线违反: 写前 {prod_baseline_before} != 写后 {prod_baseline_after}"
    )
    print(f"   [OK] 生产库写后核对无任何变更（基线 100% 一致）：{prod_baseline_after}")

    print(f"=== Task D1 副本库实测全项通过 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
