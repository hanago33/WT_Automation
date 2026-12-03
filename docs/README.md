# docs 文档索引

> 本目录是 WT_Automation 的全部参考资料。2026-09-09 由平铺结构重整为**按主题分层**的编号目录，
> 仅调整位置、未删改任何内容。所有代码/文档中的 `docs/` 引用已同步更新。
>
> 目录编号即阅读优先级：`01` 看全局 → `02/03` 看演化与专题 → `04` 看外部对标 → `05` 查故障 → `06~09` 取成品与规范。

---

## 目录总览

| 目录 | 定位 | 什么时候看 |
|---|---|---|
| [00-技术文档](#00-技术文档) | **规范性技术文件体系**（架构/原理/组成/使用/接口/运维，六卷） | **先读这个**：接手、查字段、查模块、排障 |
| [01-架构与设计](#01-架构与设计) | 系统结构、依赖、重构任务书、远程队列服务设计 | 动架构前（历史决策记录） |
| [02-会话沉淀](#02-会话沉淀) | 按日期记录的单次会话产出（问题→根因→修复→验证） | 找"某天改过什么" |
| [03-专题记录](#03-专题记录) | 跨会话深挖的专题（定位与控件、发送综合计算） | 深入某一子系统 |
| [04-调研与对标](#04-调研与对标) | 外部工具/官方仓库/MUP 资产调研 | 选型、找依据 |
| [05-调试案例](#05-调试案例) | 12 份具体 bug 的调试过程 + 根因知识库 | 出故障时按症状检索 |
| [06-论文与汇报](#06-论文与汇报) | 论文各版本、汇报 PPT、讲稿及生成脚本 | 写材料 / 答辩 |
| [07-外部参考资料](#07-外部参考资料) | MUP 官方手册（中/英）、参考文献、控件信息 | 查 MUP 领域知识 |
| [08-数据与资产](#08-数据与资产) | 步骤耗时统计、手册译制映射表 | 做性能分析 / 维护译本 |
| [09-规范与手册](#09-规范与手册) | 步骤填写规范、微尺度高级技术注释、内网便携环境维护手册、切库 / 内网沙箱库 / Vault 换根 | 写步骤 / 补领域知识 / 维护内网运行环境 |
| [10-发布记录](#10-发布记录) | 历史版本 Release Notes（v4.0.0 起） | 查某版本改了什么 |
| [99-归档](#99-归档) | 临时脚本残留（见文末说明） | 一般不读 |

---

## 00-技术文档

规范性技术文件体系（2026-09-11 建立），入口：[`00-技术文档/README.md`](./00-技术文档/README.md)。

| 卷 | 主题 | 状态 |
|---|---|---|
| 卷 A | 系统与架构（概述 / 分层 / 运行时数据流 / 目录地图） | ✅ 已发布 |
| 卷 B | 参考原理（UI 自动化 / 流程模型 / 定位 / 多模态识别 / 容错自愈 / MUP 业务映射） | ✅ 已发布 |
| 卷 C | 系统组成（核心运行库 / GUI / 控件资产 / 流程包 / 远程队列 / Agent / MUP 工具 / 发布与测试） | ✅ 已发布 |
| 卷 D | 使用说明（安装 / 总控台 / 编辑器 / 采集 / 录制与 Excel / 远程与扫描 / Agent / 端到端 SOP） | ✅ 已发布 |
| 卷 E | 接口参考（动作字典 / 流程规范 / 资产规范 / 配置字典 / 队列接口 / Python API） | ✅ 已发布 |
| 卷 F | 运维·故障·演进（报告 / 故障树 / 技术债 / 路线图） | ✅ 已发布 |

> 与 `01-架构与设计` 的分工：**00 是规范性文件（以源码为准），01 是历史决策记录（重构任务书、队列服务设计等）**。
> 事实冲突时以 `00-技术文档` 为准。

---

## 01-架构与设计

| 文件 | 说明 |
|---|---|
| `项目结构与依赖清单.md` | 模块划分与第三方依赖，入门第一份 |
| `项目结构树_精简美化版.md` / `.pdf` | 结构树的可读版（PDF 便于分享） |
| `WT_Flow_Editor_重构任务书_20260804.md` | 流程编辑器重构的目标与拆解 |
| `WT_UI现代化与渲染性能优化执行规划_20260911.md` | Tkinter UI 复古/迟滞根因诊断、方案对比（ttk 迁移主线）与 Phase 0–6 执行计划 |
| `远程任务队列服务技术文档_20260811.md` | 队列服务接口、状态机、部署 |
| `远程任务队列服务优化补强规划_20260811.md` | 上一份的补强路线 |
| `simple_mode_params/simple_mode_auto_parse_design.md` | Simple 模式参数自动解析设计 |
| `simple_mode_params/simple_mode_param_inventory.md` | Simple 模式参数清单 |

## 02-会话沉淀

以 `YYYYMMDD` 结尾，按时间倒序读即最近进展。

| 文件 | 主题 |
|---|---|
| `代码优化记录_20260804.md`、`代码优化记录_20260807.md` | 两轮代码级优化 |
| `值断言与测试补齐记录_20260818.md` | 断言与测试补全 |
| `会话沉淀_勾选可靠性_参数矩阵坑_动态名与窗口定位_20260825.md` | 勾选可靠性、参数矩阵陷阱 |
| `会话沉淀_导入及配置元素流程修复_页签早退_坐标框消歧_候选批量选择_20260831.md` | 导入流程与候选消歧 |
| `会话沉淀_新建气象数据时间序列下拉消歧与提速_20260902.md` | 时间序列下拉消歧 |
| `会话沉淀_远程任务未触发服务器_总控台地址指向本机与一键会话修复_20260902.md` | 远程任务未触发根因 |
| `会话沉淀_远程流程一致性_worker消费flowPath与任务携带项目参数_20260903.md` | 远程流程一致性 |
| `会话沉淀_发送综合计算_唤醒选版本与项目参数落盘_20261030.md` | 配置区唤醒改点真实控件、版本下拉选值纠偏、GoBack 幂等前置、项目参数落盘 |
| `会话沉淀_完成门进度与计算状态可观测_20261110.md` | 完成门进度/状态词表、gate_state 落盘与 /api/gate、取消归因与 fail-fast、后续规划（交接入口） |
| `会话沉淀_本机MUP_CFD求解器与授权门禁_REA取证_20261130.md` | 本机 REA 取证：求解器/调度代码完整，卡在 HASP/Sentinel 有效 key 与 feature，不是缺代码 |
| `会话沉淀_MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md` | 原生 solver 非普通 CLI；可复用的是前置准备+调度+结果回收协议，建议薄宿主/编排优先 |

## 03-专题记录

### 定位与控件

| 文件 | 说明 |
|---|---|
| `控件采集分析_20260730.md` | 控件采集数据画像 |
| `控件语义体系与采集器扫描修复记录_20260811.md` | 语义体系与采集器扫描 |
| `InterestAreas控件按节点消歧修复记录_20260820.md` | 同名控件按节点消歧 |
| `定位路径优化与性能分析报告_20260803.md` | 定位评分与性能瓶颈 |
| `定位与MUP可靠性修复方案_20260817.md` | 定位可靠性整体方案 |

### 发送综合计算

| 文件 | 说明 |
|---|---|
| `发送综合计算参数矩阵实现与排障记录_20260824.md` | 参数矩阵落地与排障 |
| `发送综合计算多塔设置与匹配优化记录_20260827.md` | 多塔设置与匹配 |
| `发送综合计算_执行性能诊断与自学习寻优方案_20260828.md` | 性能诊断与寻优（篇幅最大） |

## 04-调研与对标

| 文件 | 说明 |
|---|---|
| `Inspect_UIA_调研手册.md` | Inspect.exe / UIA 使用手册 |
| `Inspect对标差距调研报告.md` | 与 Inspect 的能力差距 |
| `Inspect对标改造风险分析.md` | 对标改造的风险评估 |
| `Inspect实时定位vs悬停补采_流畅度差异与优化.md` | 采集策略流畅度对比 |
| `MUP安装目录资产调研与自动化落地_20260811.md` | MUP 安装目录可复用资产 |
| `PART_ContentHost定位与输入调研_20260805.md` | 特定容器的定位与输入 |
| `Github借鉴项目.docx` | GitHub 借鉴项目整理 |
| `Tk与Tkinter社区调研_Tk版本升级与最佳实践交叉验证_20260909.md` | Tk 版本与滚轮/渲染/增量刷新做法的社区交叉验证 |
| `本机MUP_CFD求解器与授权门禁_REA取证_20261130.md` | 本机 REA 静态取证：求解器/调度代码存在，当前卡在 HASP/Sentinel 有效 key 与 LaunchCFD/HPC feature，非本地硬件结论 |
| `MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md` | REA 挖掘宿主化可行路径：薄宿主/编排优先，原生 solver 文件驱动且缺完整 CLI 契约，MTDCLIApplication 仅通用 CLI 框架 |
| `MUP_CFD授权模块与二次开发边界_REA深挖_20261201.md` | REA 深挖四层授权模型、CFD 能力字段、本机 AccessDenied 解释与合法二次开发边界 |
| `MUP_CFD输入输出协议_REA深挖_20261201.md` | REA 恢复 CFile XML 字段、computationPoint 写入层级、XML log 字段与求解器工作目录文件族 |
| `MUP_CFD架构与调度链_REA深挖_20261201.md` | REA 深挖五层架构：任务块调度、计算状态机、HPC REST/WebSocket 路由、DAS 参数键与结果文件模式 |
| `MUP_CFD命令行入口与模块注册机制_REA深挖_20261201.md` | REA 验证 CLI 框架与模块注册机制存在，但现有 CLI 宿主/命令集合是管理维护类，未发现 CFD 启动命令 |
| `自主CFD软件宿主设计约束_从MUP逆向成果提炼_20261201.md` | 从 MUP 逆向成果提炼自主 CFD 软件设计：参数快照、工作目录、执行器抽象、结构化进度与完成门、结果资产清单 |
| `MUP_CFD宿主化总体判断与路线图_REA综合_20261201.md` | 综合结论：本机非缺计算代码/非硬件首要，推荐薄宿主复用 MUP 调度入口，直接调用原生 solver 需完整契约与授权 |
| `MUP_CFD状态机与HPC_REST_WS补遗_REA_20261201.md` | 补遗：ComputationStatus 七态、HPC REST 资源/查询参数、WS UpdateList state/progress 消息模型与自主执行器启发 |
| `MUP_CFD薄宿主原型与真实下发链_证据复核_20261201.md` | 证据复核：仓库已有 `tools/mup_host` 反射宿主；`Add` 只建块、`Start(false,0)` 才真下发，历史记录有集群真下发证据 |
| `MUP_CFD求解器实参与后处理错误码补遗_REA_20261201.md` | 补遗：恢复脱敏实参模板 `"<cfdId>" "0" "<grdFile>" "<procId>" "NO_TRACE"`，确认 `DASCFDExecutionParameters` 预设置对象与 logout `message` 错误码分支 |
| `MUP_CFD_CFile_XML_Schema方法级还原_REA_20261201.md` | REA 方法级还原三套 CFile XML 写入格式、字段顺序、坐标相对化、Urban label 规则与 logout 7+1 字段模型 |
| `MUP_CFD参数快照到求解器输入映射_REA深挖_20261201.md` | REA 对照 40+77 参数快照与序列工厂调用边，恢复脱敏实参模板、已证实参数落点、HPC ExePath 边界与未知映射 |
| `MUP_CFD_HPC_REST端点方法级映射_REA_20261201.md` | REA 方法级恢复 HPC REST 端点片段、作业状态过滤、WS UpdateList 消息模型与不可用的 newobj/throw 能力 |
| `MUP_CFD状态与错误码字典_REA_20261201.md` | REA 恢复 ComputationStatus 数值与四组状态集合、logout/后处理错误码族、三层终态判定门 |
| `MUP_CFD宿主反射接口契约_源码复核_20261201.md` | 源码复核宿主环境变量、退出码、反射入口、Add/Start 真下发链、事件 schema 与可复用宿主 API 抽象 |
| `MUP_CFD本地真实DR_XML与结果文件族实测_20261201.md` | 本机真实结果侧样例：32 个 DR XML、89 个叶子字段、完整结果文件族与 Collect 齐套门价值 |
| `MUP_CFD参数键到真实DR字段对账_20261201.md` | 117 金样参数键与真实 DR XML 对账：93 直接映射、24 未见、KL/KEPS 条件字段边界 |
| `MUP_CFD原生求解器入口与模块边界复核_REA_20261201.md` | REA 复核 DASSolver 无导出、HASP/OpenMP 静态导入、托管层无 P/Invoke，确认裸调只是 argv+文件协议 |
| `MUP_CFD薄宿主产品化设计_接口分层与证据门禁_20261201.md` | 自主 CFD 宿主 MVP 设计：七接口、三类适配器、版本门禁、JSONL 事件、三层终态门与合法边界 |
| `MUP_CFD_logout状态字符串与错误码语义补强_REA_20261201.md` | REA 方法级补强 logout 七字段顺序、status 的 Enum.Parse 边界、2003/2025 资源键、HPC01/HPC02/HPC99# 规则与 HPC JobState 映射 |
| `MUP_CFD参数XML写入链方法级还原_REA_20261201.md` | REA 确认 117 键字典来自 DASCFDModel、DR 写入链在托管层，输入参数 XML 文件名只在原生 solver 中出现 |
| `MUP_CFD输入侧样例补充搜索结论_20261201.md` | 补充搜索确认仍无 CFile/参数 XML/logout/stopjob 样例；默认参数 INI 仅作键集合旁证 |
| `MUP_CFD套壳可行性与全链自动化指导_评估交接_20261201.md` | 汇总套壳成功率判断、绕 license/裸调边界、当前 WT 全链构建七接口与三层门落地建议 |
| `大风场与限功率_全链缺口与补齐_20261202.md` | 大风场/限功率输入→写者→发送的断点表、fail-closed 前置、证据字段与内网实测清单 |
| `MUP_综合4_网格余量与湍流表失败_调查_20261202.md` | 综合4 `y is not contained in the list` 的 IL 取证：19m 余量/步长非因，方向轴精确查找失败；Surf 本地可用性条件与只读预检建议；文末补内网复核（粗糙度未覆盖计算域） |
| `综合4_预检证据面_R1R2_实现说明_20261203.md` | 综合4 后续 R1/R2 落地：绘图几何余量、Surf Path/RemoteStatus、PostCFD 终态只读证据（仅 warning，不改 B4 blocking）；2026-12-03 余量下限改为 200 m，推导默认同值 |
| `综合4_粗糙度覆盖预检_实现说明_20261203.md` | 输入期核对粗糙度挂载层是否覆盖站点计算域：并集 0% 硬错误、部分覆盖 warning、unknown 不默认通过；复用预览②覆盖 owner |
| `UI提案_全链构建重构.md` | 全链构建页及子页面 UI/UX 重构方案 v1.2（P0 已实施；P1/P2 为后续路线） |
| `UI提案_分步执行同步与数据层交互.md` | 分步执行↔全链步骤对映、数据层写入交互调查稿 |

## 05-调试案例

- `debug/` — 12 份单 bug 的调试记录（`debug-*.md`），按"背景/症状 → 假设 → 调试计划 → 运行时证据 → 结论 → 修复 → 验证"结构。
- `典型问题记录/` — `WT自动化_调试根因与工程改进知识库.md`（模式总库，Agent skill 的同源出处）、`窗口漂移.txt`。

> `.gitignore` 的 `debug-*.md` 规则只用于临时调试稿；已加反排除
> `!docs/05-调试案例/debug/debug-*.md`（2026-12-01），本目录新增调试记录会正常出现在
> `git status`。临时稿请放在本目录之外。

## 06-论文与汇报

- `论文/` — 论文初稿各版本（工程型、学术增强版 v1/v2、规范化修订版 v3~v6）。
- `汇报/` — 项目讲解 PPT（含更新版）、讲稿、界面演示，以及 `WT_Automation_项目进展汇报_20261130.docx/.pptx`（阶段性进展汇报）。
- `生成脚本/` — 论文/PPT 的自动生成脚本（`.py` / `.ps1`）。

## 07-外部参考资料

MUP WT 用户手册高级注释（英文原版、中文译本、PDF）及两份译制备份，
另有 `参考文献.txt`、`控件信息.txt`。

## 08-数据与资产

`步骤耗时统计.xlsx`（性能分析底稿）、`_maps/*.tsv`（MUP 手册 en→zh 术语/目录映射，
由 `06-论文与汇报/生成脚本` 与历史译制脚本消费）。

## 09-规范与手册

`WT_步骤新增填写规范.md`（新增步骤时的字段与写法约束）、
`WT_微尺度高级技术注释_中文版.md`（MUP 微尺度领域知识，96 KB）、
`内网便携Python环境维护手册.md`（3.8→3.11 升级方法、便携包制作/切换/回滚、依赖问题诊断，2026-09-10 建立）、
`MUP切库操作手册.md`（`mup_switch_db.py` 的切库/还原命令、退出码、安全约定）、
`内网MUP沙箱库操作与风险.md`（内网建沙箱副本库 → 客户端真正登录 → 六类风险与回滚，2026-11-17 建立）、
`内网MUP沙箱库Vault换根说明_20261117.md`（沙箱库配套 Vault 换根：为什么必须换、GUI 怎么改、
播种 10 目录/33 文件判据、`MUP_PROD_VAULT_ROOT` 必填与 fail-closed、回滚，2026-11-17 建立）。

## 10-发布记录

各版本发布说明原文：`RELEASE_NOTES_v4.0.0.md`、`RELEASE_NOTES_v5.0.0.md`、`RELEASE_NOTES_v5.7.0.md`、
`RELEASE_NOTES_v5.8.0.md`、`RELEASE_NOTES_v5.9.0.md`、`RELEASE_NOTES_v5.10.0.md`。
新增 Release 时在此目录追加同名文件。

## 99-归档

`临时脚本残留/` — 历史一次性脚本与其产物（`_tmp_*`，被 `.gitignore` 忽略、未纳入版本控制）。

---

## 已知问题（待处理）

1. ~~**历史断链**~~ 已修（2026-12-01）：`定位路径优化与性能分析报告_20260803.md` 的两条失效
   引用改指 `00-技术文档/B3-多策略控件定位原理.md` 与 `C3-控件资产与采集管线.md`。
2. **使用手册 PDF 未入库**：`09-规范与手册/WT_Automation_使用手册_v1.0.pdf` 仅存在于本地
   （未纳入版本控制）。MUP 译制备份（`07-外部参考资料/*.backup_20260820_*.docx`，合计约 7 MB）
   已于 2026-09-09 纳入版本控制，与仓库既有 MB 级文档入库先例一致。
3. **`.gitignore` 的 `debug-*.md` 规则**：已加反排除，`docs/05-调试案例/debug/` 新增记录不再被吞（2026-12-01）。

## 维护约定

- 新增文档先按主题选目录；跨主题的放 `03-专题记录` 下新建子目录。
- 单次会话产出统一进 `02-会话沉淀`，文件名以 `_YYYYMMDD` 结尾。
- 移动/重命名 `docs/` 下文件后，需同步更新全仓库引用（代码、测试、`.qoder/repowiki`、`website/README.md`
  均存在 `docs/` 路径引用）。

---

## 附：仓库根目录速查（根级脚本/运维地图）

> 根目录保留 50 余个 `wt_*.py` 核心库与工具、10 个运维 `.bat`。**核心库互相 `import`，勿搬动**；
> 独立工具大多可独立运行、未被 `.bat` 引用（依赖关系为 2026-09-09 实测）。

### 主入口 / 核心库（勿动）

- **GUI 入口**：`WT_Launcher.py`（总控台）、`WT_Flow_Editor.py`（流程编辑器）、`WT_AUT_recorded.py`（录制执行）
- **核心运行库**：`wt_flow_executor` / `wt_flow_locator` / `wt_flow_validation` / `wt_action_schema` /
  `wt_business_steps` / `wt_dpi` / `wt_theme` / `wt_wheel_router`（共享滚轮路由）/ `flow_excel_io` /
  `flow_recorder_converter` / `image_template_index` / `mup_assets` 等（根级相互 import）
- **任务/远程服务**：`wt_task_queue.py` / `wt_task_server.py` / `wt_task_queue_window.py` /
  `wt_run_reporting.py` / `wt_run_status.py` / `wt_server_monitor.py` / `wt_project_workdir_parser.py`

### 启动与运维脚本（根）

| 脚本 | 用途 |
|---|---|
| `启动WT自动化总控台.bat` | 开发机 / 内网机统一启动（管理员提升 + `pythonw` 无控制台；自动优先便携 Python `D:\wt_python`，否则 `pyw -3.11`/`pythonw`） |
| `start_queue_service.bat` / `check_queue_link.bat` | 任务队列服务启动 / 连通性检查 |
| `服务器一键会话修复.bat` / `验证环境_内网.bat` | 远程机会话修复 / 内网环境验证 |
| `同步录制文件.bat` / `upload_website.bat` | 录制文件同步 / 站点发布 |
| `_launch_pywinauto_recorder.cmd` | 启动 pywinauto 录制器 |

### 发布工具组（源码保留；对应 `.exe` 已移出版本控制）

`apply_release.py` / `deploy_release.py` / `make_release.py` — 三者各自有 PyInstaller 产物
`apply_release.exe` / `deploy_release.exe` / `make_release.exe`，**已于 2026-09-09 移出版本控制**
（`git rm --cached` + `.gitignore`），需要时用源码或从 Release 获取。

### 诊断 / 独立小工具（可独立运行，未被 `.bat` 引用）

`diagnose_session.py`、`control_locator_probe.py`、`fix_server_gm_exe.py`、`wt_queue_selfcheck.py`、
`wait_global_mapper_ready.py`、`build_control_map_library.py`、`build_image_template_library.py`、
`image_template_index.py`、`text_tools.py`、`txt_merge_tool.py`、`ui_tars_runner.js`、
`WT_Automation.robot`、`mup_*.py`（MUP 资产/配置族）。

以下三个已于 2026-11-07 归档到 `tools/dev_utils/`（均零代码引用）：
`diagnose_mup_windows.py`、`build_auto_capture_index.py`、`make_power_template.py`。
调用方式 `python tools/dev_utils/<脚本>.py`；前两者内部的仓库根解析已同步上溯，
`make_power_template.py` 的输出路径仍写回仓库根。

### 杂项说明

- `requirements.txt`（运行依赖）与 `requirements-template-builder.txt`（模板构建器依赖）。
- `dist/`、`release_out/` 为打包输出（gitignore）。`release_out` 习惯上**保留最近 14 个发布点**，旧包按需清理。
- `uia_tree_dumper/`：独立 C# 工具子项目，其 `bin/`、`obj/` 构建产物已移出版本控制（2026-09-09）。
- `tools/ORC/`：第三方 Tesseract OCR 运行时，入库保留（离线必需）。
