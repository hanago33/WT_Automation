# WT_Automation 分步执行改造、MUP 资料库逆向与商业化 UI 三阶段总结与验收报告

> **工作分支**：`hanago33/pyside6-env-view`  
> **报告用途**：供人类维护者及第三方 AI 审计员对 Stage 1 ~ Stage 3 改造（及前期 PySide6 迁移基线）进行架构复核、安全性验收与合并审查。

---

## 一、演进总览（Commit 时间线）

| 阶段 | 核心 Commit | 主题与核心交付 |
|---|---|---|
| 前置基线（PySide6 迁移与全链向导优化） | `6541802`、`d153afa`、`5069577`、`24ed8c0`、`ef9262d`、`dd5da45`、`b834661` | 覆盖可视化、流程图、报告/危险确认弹窗迁至 PySide6（`wt_theme_qt.py`）；精简全链构建页并更新为 `3×Nomapping + 1×Mapping` 说明、补齐运行锁与防抖体检。 |
| **第一阶段** | `3e7c9e1` | **分步执行能力补齐与批量导入/导出/单步发算商业工作台**：新建 `wt_batch_import_qt.py`（4 页签批处理工作台 + `SendComputeDialogQt`），打通 `Simple` 分步页共享目标库/Vault 上下文条与卡内快捷入口。 |
| **第二阶段** | `a5719dd` | **MUP 三大资料库 REA 逆向与统计管理面板**：基于 REA 提取 MUP 气象/地理/机型管理逻辑与外键引用约束，沉淀 `docs/09-规范与手册/MUP资料库管理逆向与安全边界规范.md`，新增 `mup_library_catalog.py`（含 `SUBSTRING` 分片 NRBF 曲线解码与安全写前护栏）与 `wt_library_catalog_qt.py`（第 5 页签商业管理台 + `QPainter` 功率/Ct 曲线图与 Footprint 对比图）。 |
| **第三阶段与窗口解耦精修** | `87c4ba2` + 本轮提交 | **实库缺陷清零、三窗独立解耦与界面术语商业化升级**：<br>1. 修复 `SendComputeDialogQt` 4 处真实库契约缺陷并加入「列出工况」筛选器；<br>2. 将原先杂糅在同一 6 页签窗口内的功能彻底拆分为 3 个职责专注的独立 PySide6 商业弹窗：`BatchToolsWorkbenchQt`（4 页签纯批量工作台）、`LibraryCatalogDialogQt`（三大资料库管理与统计专用窗）、`ProjectTreeDialogQt`（工程站点树与算例体检专用窗）；<br>3. 在资料库地理详情页打通 `🌐 在二维交互地图中预览…`（直连 `wt_environment_view_qt`）；<br>4. 更新总控台项目简介与顶层板块命名（`🚀 全链构建` / `🧩 单步与批处理` / `🛠 流程与调试`），统一 `≥9pt` 可读字号并分组色标。 |

---

## 二、分阶段技术细节与审计要点

### 2.1 第一阶段：批量工作台与分步执行上下文打通（`3e7c9e1`）

1. **视觉主题扩展**（`wt_theme_qt.py`）：
   - 统一封装 Slate 浅色设计令牌与 `QTableWidget`、`QTabWidget`、`QProgressBar`、`QGroupBox` 商业风 QSS。
2. **PySide6 商业级批量工作台**（`wt_batch_import_qt.py`）：
   - `BatchToolsWorkbenchQt` 统一承担共享目标库、`allow_prod`、试运行（`apply`）/ 真写库开关、同名处置策略（`fail`/`skip`/`replace`）、Vault 路径与产物目录上下文；
   - 涵盖 4 个批量页签：`TAB_GIS`（地理信息批量入库）、`TAB_TURBINE`（`.wtg` 机型批量入库）、`TAB_WEATHER`（气象 `.tim`/项目测风塔批量入库）、`TAB_EXPORT`（离线批量导出）；
   - 所有批量任务均运行在后台线程 + `queue.Queue` + `QTimer` 刷新，支持途中停止取消（`threading.Event`）并严格保持主库门禁。
3. **分步执行上下文与入口融合**（`WT_Launcher.py`）：
   - 顶部工具栏共享 `simple_db_var` / `simple_vault_var`，卡片侧按需接入批量工作台与 `SendComputeDialogQt`（单步发算），且完整保留 `EXTRA_DATALAYER_BUTTONS`、`datalayer_buttons` 与 `_simple_more_menu_specs` 既有测试契约。

### 2.2 第二阶段：MUP 三大资料库 REA 逆向、引用检查与维护面板（`a5719dd`）

1. **REA 静态取证与约束梳理**：
   - 取证目标限于 MUP 业务程序集（`MTDClimatologyServices.dll`、`MTDClimatologyDomainModelContext.dll`、`MTDClimatologyWpf.dll`、`MTDGeoDataServices.dll`、`MTDGeoDataDomainModelContext.dll`、`MTDGeoDataWpf.dll`、`MTDFileServices.dll`、`MTDWindTurbineTypeServices.dll`、`MTDWindTurbineTypeDomainModelContext.dll`、`MTDWindTurbineTypesWpf.dll`、`MTDSiteDomainModelContext.dll`、`MTDWRAAnalysisDomainModelContext.dll`、`MTDCFDDomainModelContext.dll`、`MTDManagementCommand.dll`）与本地 `MUPLocalDb` 只读外键检查（56 条外键关系），明确记录于 [MUP资料库管理逆向与安全边界规范.md](../../09-规范与手册/MUP资料库管理逆向与安全边界规范.md)。
   - **安全审计底线**：全程不分析、不触碰授权/加密狗模块（`MTDAccessAuthorization`、`MTDLicenceModel` 等）。
2. **数据层实现**（`mup_library_catalog.py`）：
   - **目录扫描复用**：地形/粗糙度复用 `mup_environment_library.scan_db`，风机复用 `mup_turbine_library.scan`，气象一次聚合高度层/矩阵与引用统计，避免 N+1 查询；
   - **大数据量 NRBF 分片解码**：`MUPLocalDb` 实测单条 `WTTypeCurve.PersistedValues` 达 `6491` 字节（超过 `sqlcmd -y 8000` 显示上限）。`get_turbine_curve_series` 实现 `>3500` 字节自动按 `SUBSTRING(PersistedValues, offset, 3500)` 分片取回拼接，结合 `hex_length_reason` 长度完整性断言后委托 `mup_dataset.read_dataset` 解码，功率（库内 MW）自动转为 kW 与 Ct 一并返回；
   - **引用排查与删除护栏**：
     - 气象区分硬引用（`WRAAnalysisClimatologyConfiguration` / `WRAAnalysis`）与软匹配（同名测风塔 `Elements.Label`）；
     - 地理复刻 `MTDGeoDataService.IsUsedGeoData` 遍历 `DataSource` / `EnvironmentData` / `CFD*` / `WRAnalysis*` / `OPTWTL*` / 共用 `GeoData`；
     - 机型核查 `WRAWTType` 与 `OPTWTLWTType`；
     - `rename_or_update_metadata` 与 `safe_delete_item` 均对 `AccessLevel == 0` 内置样本拦截、对主库默认拒绝、存在硬引用拒绝删除，支持 `apply=False` 试运行，并在产物目录落盘 `plan.json`、`apply.sql`、`rollback.sql`，同时严禁删除 Vault 物理文件。
3. **商业级 Qt 管理与统计界面**（`wt_library_catalog_qt.py`）：
   - 提供独立的 `LibraryCatalogDialogQt`（`open_library_catalog_qt`）专用窗口与可嵌入 `LibraryCatalogWidget`；
   - 顶部简洁目标库/审计目录/主库护栏开关，主体含 4 枚 KPI 卡片、分段切换器、关键字/「仅看未引用」/「隐藏内置」过滤器、主从分栏台账；
   - 右侧内置领域专用可视化：气象分高度完备度矩阵表、地理 WGS84 范围对比图（`GeoFootprintPreviewWidget`）、风机交互式双轴功率/Ct 曲线图（`TurbineCurveChartWidget`，支持版本筛选与鼠标悬浮十字线读数）及 UTF-8-SIG CSV 报表导出。

### 2.3 第三阶段：实库缺陷清零、三窗解耦与视觉统一

1. **修复 `SendComputeDialogQt` 4 处实库契约缺陷**（`wt_batch_import_qt.py`）：
   - **缺陷根因**：原阶段 1 的 `SendComputeDialogQt._query_case_subjects` 查询了库内并不存在的 `dbo.CFDComputations`、`dbo.WRAAnalyses`、`cs.Site_Id` 与 `w.Case_Id`；`_on_probe` 以旧参数形状 `(db, case_name, sid, mode=...)` 调用 `mup_send_host.cfd_preflight` / `wra_preflight` 并解包三元组（实际二者签名为 `(query, db, case_token, subject_token, apply)` 且返回单字典 frame）；
   - **修复后**：改用实库表结构 `dbo.ComputationObject co JOIN dbo.CFD cfd` 与 `dbo.WRAAnalysis w JOIN dbo.ComputationObject co`，通过 `Cases.Parent_Id = Sites.Id` 关联并保留精确 `case_id`；新增「`↻ 列出工况`」可编辑下拉框（委托 `mup_project_readback.read_project_tree`）；`_on_probe` 正确读取 `ok`、`alreadyHasResults`、`checks`、`warnings`；`_on_send` 校验同批对象归属同一 `Case Id` 并格式化宿主字典事件流。
   - **实库验证**：在 `MUPLocalDb` 站点 `DEMO` 下实测命中 `16` 个 CFD 对象与 `5` 个 WRA 综合对象并准确完成预检判定。
2. **三大高频工作台彻底拆分为独立专用弹窗**：
   - **`📦 批量工作台…`（`BatchToolsWorkbenchQt`，`wt_batch_import_qt.py`）**：专注保留 4 个批量任务页签（地理/机型/气象入库与离线批量导出）及底部进度/停止条；
   - **`📚 资料库管理…`（`LibraryCatalogDialogQt`，`wt_library_catalog_qt.py`）**：由 `WT_Launcher.open_library_catalog` 独立唤起，专注 KPI 统计、曲线/地理预览、引用追踪与安全维护；
   - **`🏗️ 工程体检…`（`ProjectTreeDialogQt`，`wt_project_tree_qt.py`）**：由 `WT_Launcher.open_project_tree_inspector` 独立唤起，展示工程→站点→工况层级树、环境挂载、元素构成与 CFD/综合实时完成度（`mup_compute_wait.case_status_snapshot`），并支持一键联动拉起 `SendComputeDialogQt` 或离线批量导出。
3. **跨模块体验打通与主界面术语/排版升级**（`wt_library_catalog_qt.py`、`WT_Launcher.py`）：
   - 资料库地理详情页新增 `🌐 在二维交互地图中预览…` 按钮，直接由 `GeoCatalogEntry` 组装模型呼出 `wt_environment_view_qt.open_environment_view_qt`；
   - `WT_Launcher.py` 更新总控台简介为真实业务能力概述，并将顶层模式切换重命名为更贴近工程定位的 **`🚀 全链构建` / `🧩 单步与批处理` / `🛠 流程与调试`**；卡片序号按「资料准备 / 站点配置 / 发算导出」分色编码，全页微小 `8pt` 标签统一放大至 `9pt`。

---

## 三、全量验证证据（供审查核对）

| 验证项 | 命令与条件 | 实测输出摘要 |
|---|---|---|
| 实库只读冒烟（`MUPLocalDb`） | 分别测试 `mup_library_catalog`、`wt_project_tree_qt.fetch_case_health_detail`、`SendComputeDialogQt._query_case_subjects` & `preflight` | 气象 `2` 站、地形 `5` 条、粗糙度 `8` 条、机型 `1` 型（`6491B` 曲线解码成功）、孤立 `Files` `30` 条；`DEMO` 站点成功查询并预检 `16` CFD + `5` WRA。 |
| PySide6 编译检查 | `py -3.11 -m py_compile` 覆盖本阶段全部 `.py` | 全部零语法错误。 |
| 专题回归集（12 个测试文件，三窗解耦终态后执行） | `QT_QPA_PLATFORM=offscreen py -3.11 -m pytest -q tests/test_mup_library_catalog.py tests/test_library_catalog_qt.py tests/test_project_tree_qt.py tests/test_batch_import_qt.py tests/test_wizard_dialogs_qt.py tests/test_flow_graph_qt.py tests/test_environment_view_qt.py tests/test_launcher_simple_ui_reorg.py tests/test_launcher_datalayer_ui.py tests/test_launcher_missing_buttons.py tests/test_log_lifecycle.py tests/test_launcher_wizard_ui.py` | **`317 passed, 83 subtests passed in 75.56s`**（0 失败，0 跳过）。 |
| 全仓测试集（`87c4ba2` 时点全量验证） | `QT_QPA_PLATFORM=offscreen py -3.11 -m pytest tests/ -q` | **`6536 passed, 13 skipped, 64 warnings, 1002 subtests passed in 390.58s`**（0 失败）。 |

---

## 三之二、审计与修复（2026-12-08）

对 Stage 1 ~ Stage 3 终态做了一轮专项审计（含只读真库取证），发现并修复：

| 级别 | 数量 | 代表性问题 |
|---|---|---|
| P0 | 6 | 气象批量页整页不可用、中文 SQL 字面量 CP936 乱码、写事务缺 `SET XACT_ABORT ON`、风机删除漏子表 |
| P1 | 8 | 引用检查漏 `DocumentCollection_Files` / `WTType.Image_Id` / 共享曲线集合、工程目录解析读错层、批量导出硬编码覆盖、运行中关窗竞态、UI 线程跑 SQL、本机硬编码目录、无 PySide6 时导入即 `NameError` |
| P2 | 3 | PySide6 未在依赖清单声明、`rollback.sql` 用展示净化值回写、本报告口径与实测不符 |

修复后重新验收：全量测试集 `6635 passed, 14 skipped, 1010 subtests passed`
（本机 Python 3.11 + `QT_QPA_PLATFORM=offscreen` + `-p no:cacheprovider --tb=line`；数字随修复波次推进而变，
以各分支最终回报为准）。

**关于本文档早前表述的更正**：
- 原文「全仓测试集 `6536 passed`」是 `87c4ba2` 时点数字，后续修复波已增至 6600+；
- 原文把「安全红线复核」列为建议项；实际复核发现 3 处护栏缺口（中文字面量、
  副本库允许列表、事务原子性），已在修复波中补齐；
- 「已验证」的范围仅限本机无头测试与只读真库探针，不含真机 GUI 点击、
  真库写入、内网远端库大并发响应。

---

## 四、给验收评审 AI 的核查建议点

1. **安全红线复核**：核对 `mup_library_catalog.py` 中 `is_prod_db` 默认拦截、`AccessLevel == 0` 保护、`safe_delete_item` 强制先查硬引用再生成 SQL、`apply=False` 不触发 `_run_sql`，以及物理 Vault 磁盘文件零删除策略；
2. **契约一致性复核**：重点复核 `wt_batch_import_qt.py` 中 `SendComputeDialogQt._query_case_subjects` / `_on_probe` / `_on_send` 与 `mup_send_host.py`（`cfd_preflight`、`wra_preflight`、`run_send_batch`）的签名与返回字典结构对齐；
3. **测试与守卫复核**：确认未违背 `tests/test_log_lifecycle.py::SharedTkRootGuardTests`（含 `shared_tk_root` 的测试文件不使用字面量 `.destroy()`）以及 `tests/test_launcher_missing_buttons.py` 按钮快照契约；
4. **已知边界与后续**：`BatchToolsWorkbenchQt` 已在无头测试环境通过渲染及交互逻辑测试，真实高分屏人工点击预览与实际内网远端库大并发响应建议随人类合并后一并抽样实操验收。
