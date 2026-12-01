# Excel 列清单（按 sheet 拆分）

> 由 `py -3.11 tools/export_excel_columns.py` 从 `mup_excel_build.SHEET_COLUMNS` 生成，**不要手改**。
> 当前列数合计 276 列；生成时间见 git 历史（本文件刻意不写时间戳，重跑应零 diff）。

改列定义后重跑上面这条命令；`tests/test_excel_columns_catalog.py` 会拿导出物和 `SHEET_COLUMNS` 对账，漏更新即红。

- `01_project.csv` — 5 列
- `02_site.csv` — 10 列
- `03_terrain.csv` — 21 列
- `04_roughness.csv` — 19 列
- `05_weather.csv` — 21 列
- `06_turbine.csv` — 28 列
- `07_element.csv` — 17 列
- `08_mapping.csv` — 16 列
- `09_config.csv` — 5 列
- `10_cfd.csv` — 28 列
- `11_synthesis.csv` — 65 列
- `12_curtailment.csv` — 18 列
- `13_large_park.csv` — 10 列
- `14_export_result.csv` — 13 列

合计 **14 个 sheet / 276 列**。
