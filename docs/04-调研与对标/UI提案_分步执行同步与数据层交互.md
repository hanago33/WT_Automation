# UI 提案：分步执行 ↔ 全链构建 同步 + 数据层写入交互优化（调查稿，未实施）

> **实施状态（2026-12-01 实施轮）**：P0-1（`config` 落点映射）、P0-2（目标库模态选择，
> 含主库授权）、P0-3（死按钮删除）、P1-1（卡片链步骤 chips）、P1-3（元素配置数据层入口）、
> P1-8（稳定度下拉）此前已落地。本轮落地 P1-4/P1-5（工具条/卡片按钮收进「更多 ▾」菜单）、
> P1-6（卡内结果区：成功不弹窗，失败/回滚失败仍弹）、P1-7（Vault 多项目单选列表 +
> 综合号从实际综合卡候选选择）、P1-9（站点/工况只读候选可编辑下拉，查询失败退化手输）。
> **仅 P2 项仍开放。** 下文行号基于调查基线 `0da39d5`，已落后于当前 main，仅供对照语义。
>
> 只调查、不实施。本文件由分步执行/数据层交互调查会话产出，供总控审核后再派实施轮。
>
> 基线：`main` = `0da39d5`（任务书写的 `db1bdc8` 是更早的基线；当前 main 已含其后 4 个提交，
> 任务书引用的全部行号在 `0da39d5` 上逐一核对成立，故以当前 main 为准，未做任何改动）。
> 调查工作树：`H:\ORCA\Workspaces_1\WT_Automation\ui-step-zcode`（与主目录 `E:\My_RF_Project\WT_Automation`
> 同一仓库，`git worktree list` 可见，分支 `hanago33/ui-step-zcode`，工作区干净）。
>
> 证据标注：〔观察〕= 代码/测试可直接核对，给出 file:line；〔推断〕= 由证据合理引申但未运行验证；
> 〔未知〕= 无法从代码确认，需要拍板或运行验证。

---

## 1. 现状对映表：14 个工作簿步骤 + 2 个链内发送步 ↔ 8 张分步卡片

链步骤定义：`mup_excel_build.py:150-206` 的 `CHAIN`（14 sheet 步）+ `run_chain` 内插的
send-cfd / send-synthesis（`mup_excel_build.py:7137-7155`，仅 apply 模式且勾选「链内全自动」时）。
分步卡片定义：`WT_Launcher.py:4310-4319` 的 `SIMPLE_SECTIONS`（8 键）。

| # | 链 sheet 步 | 全链页显示名（WIZARD_STAGES） | manifest 绑定 | 分步卡片 | 卡内入口 |
|---|---|---|---|---|---|
| 1 | `project` | 工程项目 | `project` | **②新建工程项目** | GUI 流程「创建一个新建模」+ ⚡数据层写入（站点）+ 更多▾→⚡工程容器 |
| 2 | `site` | 站点 | `project`（同上） | **②新建工程项目**（合并） | 同一张 GUI 流程（容器+站点一个会话，`mup_excel_build.py:154-157` 注释） |
| 3 | `terrain` | 地形 | `terrain` | **①新建地形信息数据** | GUI 流程「导入地形图」+ ⚡数据层写入 |
| 4 | `roughness` | 粗糙度 | `roughness`（excelOnly） | **①新建地形信息数据**（合并） | 仅 更多▾→⚡粗糙度数据层；**无 GUI 流程包** |
| 5 | `weather` | 气象 | `weather` | **③新建气象数据** | GUI 流程「气象数据录入（内网/配置导入）」+ ⚡数据层写入 |
| 6 | `turbine` | 风机 | `turbine` | **④新建风机类型** | GUI 流程「新建风机类型」+ ⚡数据层写入 |
| 7 | `element` | 元素 | `element` | **⑤新增及配置元素** | GUI 流程「导入并配置元素」+ ⚡元素数据层写入 |
| 8 | `mapping` | 绘图 / 计算域 | `mapping`（excelOnly） | **⑤新增及配置元素**（合并） | ⚡绘图数据层写入（并列按钮，`WT_Launcher.py:5125-5145`） |
| 9 | `config` | 元素配置 | `None`（manifest 无板块） | **⑤新增及配置元素**（隐含） | GUI 流程含"配置"段；**数据层无任何入口**（见 §3） |
| 10 | `cfd` | CFD 对象 | `cfd` | **⑥发送 CFD 计算** | GUI 流程「发送CFD计算」+ ⚡数据层写入（只建对象） |
| — | `send-cfd`（合成步） | 发送 CFD 计算 | —（不入 14 页网格） | **⑥发送 CFD 计算**（卡片本体即发送流程） | GUI 流程；或全链页勾选链内全自动 |
| 11 | `synthesis` | 综合分析 | `comprehensive` | **⑦发送综合计算** | GUI 流程「发送综合计算」+ ⚡数据层写入 |
| 12 | `curtailment` | 限功率 | `None`（excelOnly 语义） | **⑦发送综合计算**（合并） | 仅 更多▾→⚡限功率数据层；**无 GUI 流程包** |
| 13 | `large-park` | 大风场 | `None`（excelOnly 语义） | **⑦发送综合计算**（合并） | 仅 更多▾→⚡大风场数据层；**无 GUI 流程包** |
| — | `send-synthesis`（合成步） | 发送综合计算 | — | **⑦发送综合计算**（卡片本体即发送流程） | GUI 流程；或全链页勾选链内全自动 |
| 14 | `export-result` | 导出结果 | `export_result` | **⑧导出计算结果** | GUI 流程（46 步导出）+ ⚡离线导出（`WT_Launcher.py:5073-5082`） |

结论：
- **没有链步骤在分步页完全没有入口**（14 步 + 2 发送步全部能映射到某张卡）。
- 3 张卡片合并了 7 个链步骤（project+site → ②；terrain+roughness → ①；element+mapping+config → ⑤；
  synthesis+curtailment+large-park → ⑦）。
- 分步卡片没有"链里没有的环节"——8 键全部在 `chain_manifest.json` 的 `sections` 白名单里
  〔观察：`chain_manifest.json` sections = {project, terrain, weather, turbine, element, cfd, comprehensive, export_result}〕。

## 2. 顺序差异：真依赖 vs 历史包袱

- 分步执行序：terrain → project → weather → turbine → element → cfd → comprehensive → export
  （`WT_Launcher.py:4297-4309` 注释：**列表即执行序驱动点**；勾选由 `simple_section_vars` 单独控制，
  调整顺序 = 调整列表位置）。
- 数据层链序：project → site → terrain → roughness → weather → turbine → element → mapping → config
  → cfd → synthesis → curtailment → large-park → export-result（`mup_excel_build.py:150-206`）。

唯一实质顺序分歧是 **project(+site) 与 terrain 的先后**。这不是历史包袱，而是**两个执行通道各自的真实前置**：

- GUI 通道（分步页）：先 terrain 后 project 是真依赖。注释 `WT_Launcher.py:4299-4303`〔观察〕：
  新项目库中尚无地形对象，project（新建工程项目/站点）流程要**检索地形作为地图基座**；
  站点与投影确定后，气象/元素标签页才存在于 `MUP.MSC ...SiteEditorViewModel` 之下。
  注：这是 GUI RPA 流程内部行为的注释证据，本轮未运行 MUP 验证—— GUI 依赖方向按〔观察（注释）+推断〕记。
- 数据层通道（CHAIN）：先 project/site 后 terrain(+roughness) 也是真依赖。
  `chain_manifest.json`：roughness `dependsOn: [project]`（readyProbe=site_case_rows，要站点容器已在库）；
  terrain 步的缺省写后探针 `terrain_mounted` 挂在 Case_EnvironmentDatas 链上（`mup_excel_build.py:160-176`）；
  GUI 绑定里 terrain 与 project 均 `dependsOn: []`（互不约束），所以数据链把容器放最前是探针与
  readyProbe 的要求，不是 GUI 那套要求〔观察〕。

其余顺序在两套视图里一致（weather→turbine→element→cfd→synthesis→export），
curtailment/large-park 排 synthesis 之后是因为它们要求综合对象（WRAAnalysis）已存在
（`mup_excel_build.py:194-199` 注释〔观察〕）。

**推论**：不要把分步卡片的顶层顺序强行改成 CHAIN 序——那会破坏 GUI 通道的真实前置（地形底图先建）。
同步的目标应是「步骤**清单**与进度**口径**一致」，而不是「卡片排列顺序一致」。

另外注意执行序语义：`_run_simple_mode`（`WT_Launcher.py:11750` docstring 写"按勾选顺序执行"）
实际执行的是 **SIMPLE_SECTIONS 列表序中"被勾选"的子集**，勾选本身不改变相对顺序
（`_start_simple_queue` 直接按传入 keys 顺序排队，`WT_Launcher.py:12508-12529`）。docstring 与
4300 行注释口径一致，但"按勾选顺序"字样容易被用户理解为"先勾谁先跑谁"——建议 UI 文案明确。

## 3. 「到分步执行修复」落点：`config` 键缺失是真缺陷

`SHEET_TO_SIMPLE_SECTION`（`WT_Launcher.py:4258-4270`）缺 **`config`** 一个键。逐键核对结果：

- 已覆盖且语义正确：`project/site→project`、`terrain/roughness→terrain`、`weather`、`turbine`、
  `element/mapping→element`、`cfd`、`send-cfd→cfd`、`send-synthesis→comprehensive`、
  `synthesis/curtailment/large-park→comprehensive`、`export-result→export_result`。
- **缺失：`config`**。链上 `config` 步失败时 `_wizard_goto_fix`（`WT_Launcher.py:9651-9654`）
  取到 `section=None`，只切到分步页、不定位任何卡片（`_simple_focus_section(None)` 直接 return，
  `WT_Launcher.py:4271-4273`）——"到分步执行修复"落空。用户面对 8 张卡片不知道该修哪张。
  元素配置的数据层能力在 `mup_element_import` 的 `--config-name` 分支（`mup_excel_build.py:67`、
  `2856-2864`），当前分步页没有对应 UI（⑤卡只有元素/绘图两个数据层按钮）。

修复（P0，一行 + 测试）：`"config": "element"` 加入映射；元素卡片补一个数据层入口（P1，见 §8.3）。
没有其它会"落错卡片"的情况（curtailment/large-park 落综合卡正确——入口就在那张卡的"更多"里）。

## 4. 术语对照（用户视角的不统一清单）

| 分步卡片标题 | 全链页环节名 | 差异与风险 |
|---|---|---|
| ①新建地形信息数据 | 地形（+粗糙度） | 「粗糙度」在全链进度网格是独立一行，分步页藏在①卡"更多▾"里且无 GUI 流程；用户从链失败跳转后看不到同名入口 |
| ②新建工程项目 | 工程项目 + 站点（两行） | 一张卡对应两行进度；「站点」这个词在卡上不出现 |
| ③新建气象数据 | 气象 | 一致 |
| ④新建风机类型 | 风机 | 基本一致（"类型"二字冗余但无害） |
| ⑤新增及配置元素 | 元素 + 绘图 / 计算域 + 元素配置（三行） | **最严重**：「绘图 / 计算域」与「元素配置」在卡上完全没有名字；从链跳转的用户不知道去⑤卡 |
| ⑥发送 CFD 计算 | CFD 对象（+发送 CFD 计算） | 语义错位：链上 `cfd` 步是"**建 CFD 对象与参数快照**"（数据层，`mup_excel_build.py:179-185`），卡片执行的是"**发送计算**"的 GUI 流程。链里"CFD 对象"失败跳到"发送 CFD 计算"卡，用户会把"建对象"和"发送计算"混为一谈 |
| ⑦发送综合计算 | 综合分析 + 限功率 + 大风场（+发送综合计算） | 同上错位（`synthesis` 步=建综合对象；卡片=发送计算），且「限功率」「大风场」在卡上不出现（藏在"更多▾"） |
| ⑧导出计算结果 | 导出结果 | 一致 |

方案 B（§8）用"卡片副标题列出覆盖的链步骤名"来统一两套词表，而不是改名卡片。

## 5. 执行语义差异（B5-B7）

### 5.1 分步模式执行什么

- `_run_simple_mode` / `_simple_run_one` / 「执行所选环节」/「执行此环节」**是同一个执行体**：
  都汇入 `_start_simple_queue([keys])`（`WT_Launcher.py:12434-12439`、`12508`）→ `_simple_run_next`
  → `_launch_automation`。数据层写入**不在**这个执行体里——它是每张卡片上独立的按钮
  （各自弹窗收集参数 → 后台线程调 `mup_*_import.run`），勾选和排队只管 GUI 流程包。
- GUI 执行通道 = 子进程 `WT_AUT_recorded.py`（`AUTOMATION_SCRIPT`，`WT_Launcher.py:59`），
  流程文件经环境变量 `WT_FLOW_DEFINITION_FILE` 传入（`98`、`20705-20718`）。
  与专家模式共用同一 RPA 通道；分步模式只是逐环节切换 `flow_definition_path_var`（`12641`）。

### 5.2 守卫覆盖对比（分步 vs `mup_excel_build.run_chain`）

| 守卫 | 分步模式 | run_chain |
|---|---|---|
| 绑定契约校验 | `_chain_block_if_invalid`（`validate_chain_manifest`，双向白名单） | 同一 manifest，装载时校验 |
| 输入就绪预检 | `_chain_preflight_block`：起跑前全队列 + 段间复查剩余切片（`WT_Launcher.py:12447-12506`、`12663-12668`），只读探针 `mup_section_readiness.run_preflight`，fail-closed 仅用于"查到且为 0" | `run_chain` 同源的 preflight（mup_section_readiness），另有 per-step preflight |
| 子进程结果门 | `_simple_wait_for_next` 认"退出码 0 + 报告无 failed 步"（`12644` 注释） | 逐 sheet 步退出码 + 报告 |
| 计算等待门 | cfd/comprehensive 段间完成门 `_GATE_SECTIONS`（`12695-12698`）：Vault 文件面默认，勾「内网：库面完成门」改查库（`4756-4760`） | send-cfd / send-synthesis 步内嵌 compute wait（`mup_excel_build.py:7137-7155`，`mup_compute_wait` 只读 SELECT） |
| 写后 outputProbe | **无**（GUI 流程不写库，无探针） | 每步 `CHAIN[i][2]` 写后探针 |
| 自动回滚 | 无（GUI 流程不写库；数据层按钮的回滚在各写者内部 rollback.sql） | 链级 rollback manifest + 链尾收口；派发过计算作业则**不**回滚（红线，`9595-9604`） |
| 生产库闸门 | 数据层按钮共用 `_datalayer_ask_copy_db` 白名单（`14457-14476`）+ 写者 `apply_ok/is_prod_db`（`mup_excel_build.py:132`） | `is_prod_db` + `apply_ok`（`4485-4583`） |

差异总结：分步模式缺「写后探针」与「链级回滚」——前者因为 GUI 流程不写库（合理），
后者因为分步每次只跑 GUI 环节（合理）；数据层按钮各自带写者内部回滚。**没有发现分步模式
绕过生产库闸门的路径。**

### 5.3 发送步与远程语义

- 分步页没有独立的"发送"步骤概念，但 cfd/comprehensive 卡的 GUI 流程**本身就是发送流程**
  （`flow_packages/flow_definition_发送CFD计算.json` / `发送综合计算.json`，`chain_manifest.json`）。
  链内"发送→等计算完成→再发综合"的组合在分步模式 = 一次勾选 cfd+comprehensive，
  段间完成门衔接〔观察〕。另一入口：顶部「⚡全链构建（高级参数）…」（`_simple_excel_chain`，
  `4614-4621`，与全链页同一执行体）。
- **「内网：库面完成门」**（`simple_gate_db_var`，`4755-4767`）：仅影响 cfd/comprehensive
  段间完成门的判据面（文件面 ↔ 库面），默认不勾、行为零变化。状态栏右侧文案显示当前连接配置。
- **`btn_simple_submit_remote`（"提交所选环节到远程队列"）创建但从未 pack**——真按钮
  （`WT_Launcher.py:4777-4784`），但全文件只有 `pack_forget`（`11598-11599`）与状态 config
  （`11947`、`12330`），没有任何 `.pack()`。这是**有测试锚定的有意下线**：
  `tests/test_wt_task_queue_window_theme_integration.py:119-142` 断言它 `winfo_ismapped()` 恒为 False。
  远程提交实际入口 = 远程模式下点「▶执行所选环节」（`_run_simple_mode` 的 remote 分支
  `11779-11780` → `_start_simple_remote`）。建议按死代码清理（需同步改该测试），或恢复为
  菜单项——见 §10 拍板项。
- **「提交链路」**（`btn_simple_submit_chain`）：把整条 Excel 链提交到远程队列（整链构建语义，
  非分步环节语义）。**「任务与监控」**：打开队列窗口（地址/用户/令牌 + 任务列表），
  是远程提交的前置配置面。

## 6. 数据层写入交互（C8-C11）

### 6.1 全部数据层入口与弹窗序列（12 个入口）

弹窗调用映射〔观察，`WT_Launcher.py:13726-16600` 逐行核对〕。每个入口都以
`_datalayer_ask_copy_db`（14457）为**唯一的库选择出口**，后缀白名单 + `_copy_db_prepare`
（存在性 + MUPUserObject 身份行检查 + 建库引导，`14205-14262`）共用。

| 入口（卡片位置） | 函数 | 弹窗序列（按顺序） | 自由文本字段 |
|---|---|---|---|
| ①地形·数据层 | `_simple_terrain_data_layer` 13837 | tif 文件选择→名称 askstring→**库名 askstring**→vault 目录选择→确认 | 对象名 |
| ①地形·更多→粗糙度 | `_simple_roughness_data_layer` 16017 | **库名 askstring**→站点→工况→模式→粗糙度源→(索引文件 askstring/文件选择)→单位/密度/数值信息（int）→确认→（挂载确认） | 工况、模式、粗糙度源路径、索引文件 |
| ②工程·数据层 | `_simple_site_data_layer` 15233 | **库名 askstring**→站点→描述 askstring→确认 | 站点名（默认工程目录基名）、描述 |
| ②工程·更多→工程容器 | `_simple_project_container_data_layer` 16136 | **库名 askstring**→名称→访问级别（int 默认）→经纬度确认 | 容器名 |
| ③气象·数据层 | `_simple_weather_data_layer` 13594 | （测风塔从工程目录自动解析，无手输）→**库名 askstring**→vault 目录选择→确认 | 无（塔名自动 `<塔名>_副本`） |
| ④风机·数据层 | `_simple_turbine_data_layer` 13726 | wtg 文件选择→名称→机型→曲线版本→**库名 askstring**→确认 | 对象名、机型、曲线版本 |
| ⑤元素·数据层 | `_simple_element_data_layer` 15328 | **库名 askstring**→站点→工况→配置名→(逐点/追加参数)→extra 分号串 askstring→确认（两次） | 工况、配置名、元素串 |
| ⑤元素·绘图 | `_simple_mapping_data_layer` 15511 | **库名 askstring**→站点→布局文本 askstring→名称→（三个数值 askstring：高度/步长/…）→确认 | 布局名、名称、数值 |
| ⑥CFD·数据层 | `_simple_cfd_data_layer` 15699 | **库名 askstring**→站点→工况→风向串（逗号分隔整数）→稳定度（整数）→迭代次数（int）→核数（int）→收敛阈值→确认 | 工况、风向、稳定度、阈值 |
| ⑦综合·数据层 | `_simple_comprehensive_data_layer` 15816 | **库名 askstring**→站点（默认 DEMO）→工况→模式→（克隆名）→（参数值）→配置名→综合名→绘图串→确认 | 工况、模式、克隆、配置名、综合名、绘图串 |
| ⑦综合·更多→限功率 | `_simple_curtailment_data_layer` 16213 | **库名 askstring**→规则 JSON 文件选择→dry-run→计划摘要确认→apply | （无文本字段，JSON 文件承载） |
| ⑦综合·更多→大风场 | `_simple_largepark_data_layer` 16315 | **库名 askstring**→综合名 askstring→大风场名 askstring→多边形文件选择→vault 目录选择→确认 | 综合名、大风场名 |
| ⑧导出·离线导出 | `_simple_offline_export` 16423 | 综合号（askinteger）→（Vault 项目身份解析：唯一项确认 / **多项目序号 askstring**）→导出名 askstring→确认 | 项目序号/CaseGUID、导出名 |

共性问题：
1. **目标库在 13 处全部手输**（上表「库名 askstring」），候选明明可枚举——截图
   `shot-datalayer-db.png` 即限功率入口的手输框（默认值 `MUPLocalDb_curtailment_verify`）。
2. 弹窗序列长（CFD 入口连弹 9 个对话框），不可回退，填错即从头再来。
3. 自由文本字段中，工况/站点/稳定度/风向/综合号**存在权威候选集**（库或 Vault 可查）；
   对象名/机型/曲线版本是"新建名字"，文本合理。

### 6.2 目标库选择改造（C9）——统一替换 `_datalayer_ask_copy_db`

**原则：只动一个函数**。13 处入口全部经 `_datalayer_ask_copy_db`（`14457`），
把它从 `simpledialog.askstring` 换成自定义模态即可一次改完；
`_simple_excel_chain` 刻意不复用它（`14742` 注释〔观察〕），保持不动。

候选数据源（已存在，直接复用）：
- `_target_db_rows()`（`14081-14110`）：sys.databases 只读枚举 + 主库置顶，返回行含 name/kind
  分类（`wwd.target_db_candidates`）。SQL 不可用时退化为"只有主库"或空列表〔观察〕。
- `COPY_DB_SUFFIXES = ("_verify","_test","_sandbox")`（`13956`）。
- `_copy_db_default_name(purpose)`（`13973`）、`_copy_db_exists`（`14017`）、
  `_copy_db_identity_count`（`14044`）、`_copy_db_prepare`（`14205`）、`_copy_db_create`/`_copy_db_build`
  （`14188-14206`，fail-closed 拒绝非副本库名）。
- 全链页先例：`wizard_db_combo` 可编辑下拉 + 「检查」「刷新列表」+ hint 标签（`5414-5436`）、
  后台异步加载（`_wizard_refresh_db_list_async`，`8140-8169`）。
- 专家模式先例：`STABILITY_CHOICES` 带中文标签的 readonly Combobox（`7712-7750`、`7893`）。

**控件草图**（新函数 `_datalayer_ask_copy_db_dialog(label, initialvalue, purpose)`）：

```
┌─ <label>：选择目标副本库 ────────────────────────────┐
│ 只允许副本库（*_verify/_test/_sandbox）；生产库 MUPLocalDb 只读。│
│                                                       │
│ 副本库：  [ MUPLocalDb_curtailment_verify      ▼ ] (readonly Combobox)│
│           [ ↻ 刷新 ]  [ ＋ 新建副本库… ]              │
│  · MUPLocalDb_cfd_verify        （含身份行，可用）     │   ← 候选下方的状态小字
│  · MUPLocalDb_weather_test      （含身份行，可用）     │
│                                                       │
│ 或手输库名： [____________________] （枚举失败/新建前可用）│
│                                                       │
│                         [ 取消 ]      [ 继续 ]        │
└──────────────────────────────────────────────────────┘
```

行为规格（与现状语义逐条对齐）：
1. **候选集只列副本库**：`[r["name"] for r in _target_db_rows() if name 以 COPY_DB_SUFFIXES 结尾]`。
   主库与其他用户库**不进下拉值集**，在顶部说明文案里点名解释（"生产库 X 只读"）——Tk 的
   readonly Combobox 无法灰显单项，不列 + 文案说明比摆一个灰项更诚实。〔推断：灰显方案不可行〕
2. **Combobox readonly + 允许手输的降级路径**：默认 readonly；当候选为空或 SQL 枚举失败时，
   启用手输 Entry（或 Combobox 退化为可编辑）。**不 fail-closed**——现状语义本就允许手输一个
   尚不存在的副本库名（随后 `_copy_db_prepare` 引导建库），枚举失败 ≠ 写库失败，
   fail-closed 会让 sqlcmd 不可用的机器彻底没法用〔观察：`_copy_db_prepare` 对
   `exists is None` 才拒绝；枚举失败但单库可探时仍可继续〕。
3. **空列表**：显示"未发现副本库"，默认值给 `_copy_db_default_name(purpose)`（各入口已传
   purpose，如 "curtailment"），并提供「新建副本库…」按钮 → 预填默认名 → `_copy_db_create(label, db, "data")`
   （含数据的副本是唯一可建类型，`14245-14260`）。
4. **存在性检查**：点「继续」时对所选/手输名跑 `_copy_db_prepare`（现状在 askstring 之后立即跑，
   语义不变）；空壳库/身份行 0 行拒绝（`14221-14240`）。
5. **返回值语义完全保持**：取消 / 白名单拒绝 / 建库失败 → 返回 `""`（`14476`）；成功 → 返回库名。
   白名单后缀检查保留在对话框内（`14466-14472` 的拒绝文案原样搬进模态）。
6. **一次改完**：12 个数据层入口 + 任何未来入口都走同一个新模态；`_datalayer_ask_copy_db`
   保留函数名与签名，内部换实现，调用方零改动。测试面：`test_launcher_missing_buttons.py`
   已覆盖"返回空 → 不调接口"的守卫（`tests/test_launcher_missing_buttons.py:7`），行为不变则测试稳定。
7. 连接配置切换/启动时的候选加载用后台线程（照抄 `_wizard_refresh_db_list_async` 的加载/去重模式），
   避免每次弹窗同步查 SQL 卡界面。

### 6.3 其它字段的下拉化评估（C10，逐个判断，不一律改）

| 字段 | 入口 | 权威候选集 | 结论 |
|---|---|---|---|
| 站点名 | site/element/mapping/cfd/comprehensive/roughness | dbo.Sites（库可查）；且已有默认值=工程目录基名（`14479-14493`） | **可编辑 Combobox**（候选=库内 Sites ∪ 默认值）；空库退化手输。风险低 |
| 工况 case | element/cfd/comprehensive/roughness | dbo.Cases（按站点过滤） | **可编辑 Combobox**；单工况入口已支持留空自动取（`15729-15732` 提示语），候选为空时保持手输 |
| 热稳定度 | cfd | **已有权威枚举**：专家模式 `STABILITY_CHOICES`（`WT_Launcher.py:7724-7733`：-1 全部层/0 不稳定/2 中性/4 近稳定/6 稳定/7-9 强稳定层）；写者语义见 `mup_cfd_import.py:48-58` | **readonly Combobox 复用同一张标签表**（保存时映射回数值，`7713-7721` 的 `_labels` 模式）。强推荐、零风险 |
| 风向列表 | cfd | 气象风频矩阵非零扇区（留空自动，`15735-15739`）；MUP 为 16 扇区 ×22.5°（`mup_cfd_import.py:53-54` 注释） | 保守方案：保留文本 + 校验，加「按风频自动取」按钮/提示；多选列表改动大、收益边际。扇区全集是否恒为 16 未在代码中固化〔未知〕，不建议做成 readonly |
| 综合号（离线导出） | offline export | Vault `.wrp` 综合卡 + `_simple_query_synthesis_numbers`（`13064`，mup_context_db 同口径） | **改 Combobox/列表**：身份解析已能列出全部项目（`16483-16517`），把"多项目序号 askstring"（`16505`）换成列表选择对话框（单选）是明显改善 |
| Vault 项目选择 | offline export | `mup_offline_export.list_vault_cases`（权威） | 同上，序号 askstring → 单选列表 |
| 测风塔 | weather | 工程目录自动解析（`13619-13630`），无手输 | 不改 |
| 对象名（地形/风机/容器/绘图/大风场名） | 多处 | 无（新建命名） | 保持文本。**不要**从库里现有对象做下拉——新建对象的名字必须自由 |
| 机型 model / 曲线版本 | turbine | wtg 文件内部解析 + 新建版本名 | 保持文本 |
| 元素类型 | element | 由工程目录解析自动生成（mast/turbine/result） | 不改（无手输字段） |
| 访问级别（工程容器） | project_container | 枚举（int 默认 10000 等） | 小改善：int askstring → 带标签的 readonly Combobox（照 `_labels` 模式）；优先级低 |
| `--owner-login` 账号 | —（GUI 弹窗中不存在该字段，`WT_Launcher.py:13594-16600` 无 owner-login 输入〔观察〕） | — | 无需处理 |

### 6.4 错误呈现改造（C11）：最小改动方案

现状：`_datalayer_result_text`（`14495-14540`）把 message/exit 提示/校验原因/回滚/冲突拼成一段
文字，`_datalayer_finish` 弹 messagebox。信息其实已结构化（`res.data["rollback"]/["verify"]/
["clash"]/issues`），只是呈现压扁了。

最小改动（不动数据流、不动写者）：
1. 每张卡的数据层折叠区尾部加一个**卡内只读结果区**（`tk.Text` 高 6-10 行，默认隐藏）：
   数据层后台任务收口时（`_datalayer_start` 的 `_finish` 回调，`14542+`）把
   `_datalayer_result_text(res)` 的内容写入结果区并把徽标从「未运行」改「完成/失败/已回滚」。
2. messagebox 保留**仅两档**：成功 → 不弹（徽标+结果区已可见，减少打断）；失败或
   `rollback.ok=False` → 弹（危险结果必须打断）。
3. 结果区右上角「复制」按钮，方便贴给支持渠道。
4. 结果区每卡独立、随「单步修复」折叠区一起收起，不新增全局面板——改动集中在
   `_build_simple_panel` 卡片构建段（`5040-5170`）与 `_datalayer_finish` 一处。

〔推断〕不推荐第一步就做"统一结果面板"：12 个入口的收口路径已统一在 `_datalayer_finish`，
卡内结果区是单点改动；统一面板要处理滚动定位/多任务并发展示，收益不成比例。

## 7. 工具栏与按钮归纳（D12-D13）

### 7.1 现状按钮全量清单

第一行〔观察，`WT_Launcher.py:4581-4712`〕：📁选择项目文件夹、路径 label、⚙项目参数、清除、
⚡全链构建（高级参数）…；右对齐：🗺流程图、🔗提交链路、⚡测试连接、📊任务与监控、🧰独立工具、
🔌连接配置、profile label、💻本机模式(点击切远程)。——截图 `shot-step-toolbar.png` 可见右端
已被裁切（🗺流程图 只剩半个），第一行实际溢出〔观察〕。

第二行〔`4719-4795`〕："运行控制"标题、提示语、全选、取消全选、▶执行所选环节、■停止排队、
☐内网：库面完成门、状态栏；另有未 pack 的死按钮 `btn_simple_submit_remote`（`4777`）。

每张卡片（`4865-5192`）：▶执行此环节、✎编辑流程、清空、导入流程、导入Excel、导出（6 个常驻按钮）
＋「▸ 单步修复（数据层写入 · 写副本库）」折叠开关＋折叠区内 1-2 个主数据层按钮、
（有低频入口的卡）「更多 ▾」、（离线导出卡）⚡离线导出。

### 7.2 目标布局

```
第一行（项目上下文，左）                     连接与状态（右，常驻但收窄）
┌──────────────────────────────────────┐  ┌──────────────────────────────┐
│ 📁选择项目文件夹 C:\...\202608_Test   │  │ 💻本机模式  连接: MUP Local·MUPLocalDb │
│ ⚙项目参数  [清除]                     │  │ [⚙ 更多 ▾]                   │
└──────────────────────────────────────┘  └──────────────────────────────┘
第二行（运行控制，只留主操作）
[全选] [取消全选]  ▶ 执行所选环节  ■ 停止排队   ☐内网：库面完成门      状态栏…
```

- **「⚙ 更多 ▾」（ttk.Menubutton）收纳**：⚡全链构建（高级参数）、🔗提交链路、📊任务与监控、
  🧰独立工具、🔌连接配置、⚡测试连接、🗺流程图。这些是低频/管理面入口，菜单不损失可达性
  （每次多一击）。「测试连接」的结果反馈依赖弹窗，收进菜单无碍。
- **必须常驻**（安全/状态相关，不收）：📁选择项目文件夹（一切入口的前置）、路径显示、
  💻本机/远程模式按钮（状态可见性，且切换会改连接目标，藏进菜单会出现"看起来没生效"）、
  profile/连接 label（只读状态展示）、清除（危险操作但小且重要）、第二行全部运行控制、
  ☐内网：库面完成门（默认关，但它是判据面开关，放在运行控制旁语义正确）。
- 「⚡全链构建（高级参数）」在分步页的定位是专家核对参数面（`4614-4617` 注释），收进菜单合理；
  常规整链构建走全链页。
- **死按钮 `btn_simple_submit_remote`**：建议直接删除（连带 `11598-11599`、`11947`、`12330`
  的 config 调用与 `test_wt_task_queue_window_theme_integration.py:119-142` 的锚定断言改为
  "属性不存在"）。若产品仍想要"远程提交所选环节"显式入口，则恢复 pack 并放进「更多」菜单
  ——二选一，见 §10。

### 7.3 卡片内部归纳

每张卡片最终控件清单（目标态）：
1. 标题行：序号徽标 + 勾选 + 名称 + 配置徽标 + 数据徽标（现状保留）。
2. 流程行：`流程: xxx.json`（现状保留）。
3. 操作行（2 个控件）：`▶ 执行此环节`（常驻）、`流程 ▾`（Menubutton：✎编辑流程 / 导入流程 /
   导入Excel / 导出 / ─ / 清空）。「清空」是破坏性动作，收进菜单后保持（或加强）二次确认。
4. `▸ 单步修复（数据层写入 · 写副本库）` 折叠开关（默认收起，现状保留）。
5. 折叠区内：数据层主按钮（1-2 个）+（有低频入口的卡）`更多 ▾` + **结果区**（§6.4）。

收益：每卡常驻按钮从 6 → 2；卡片高度下降，8 卡总版面缩短约两成〔推断，按按钮行高估算〕。
导入 Excel（`_simple_import_excel`）与导入流程（`_simple_import_flow`）在菜单里语义分组清晰
（"流程"容器 = 流程文件的编辑/导入/导出/清空；`导入Excel` 严格说是"从 Excel 生成流程"，
菜单一并收纳、用分隔线隔开清空）。

## 8. 同步改造方案对比与推荐（E14-E15）

### 8.1 三方案对比

| 维度 | A：14 步对齐（每链步一卡） | B：8 卡 + 卡内链步骤清单 | C：双视图切换 |
|---|---|---|---|
| 用户心智模型 | 与全链进度网格完全一致（16 行=14 步+2 发送） | 保留"GUI 环节"心智，卡内展开链步 | 显式选择"我在管 GUI 还是管数据" |
| GUI 流程能力保留 | 有流程包的 8 步保留卡片流程行；roughness/mapping/config/curtailment/large-park 只有数据层 | **全保留**（卡片与流程行原样） | 全保留（GUI 视图=现状） |
| `chain_manifest`/`validate_chain_manifest` 兼容 | **高风险**：`validate_chain_manifest` 是双向白名单——`section_keys` 传入的每个键必须在 manifest `sections` 里声明，manifest 里多出的键也会报"未知板块"（`mup_input_contract.py:154-157`）；且每个声明的板块必须有**存在的流程文件**（`158-163`「板块 X 未配置流程文件」）。roughness/mapping/config/curtailment/large-park **没有 GUI 流程包**，要进白名单必须：① 改 manifest 增加 5 个 section + 伪 flow 路径，或 ② 放宽 `mup_input_contract` 允许"数据层-only 板块"。两者都触碰数据契约与远程链路校验 | **零风险**（sections 仍 8 键，白名单不动） | 零风险（不新增 section key） |
| launcher_state 兼容 | 8→16 键，`simpleModeFlows/simpleModeEnabled` 旧键需迁移映射（project→project+site? element→element+mapping+config?），勾选状态分裂 | **零迁移**（键不变；卡内子清单是展示态不落盘） | 键不变；新增视图偏好键可选 |
| 「到分步执行修复」映射 | 需要为 16 键重建映射（含 send-* 步→新卡） | 只需补 `config→element`（P0 一行） | 两套视图都要映射 |
| 测试改动量 | 大：卡片数金样、`_chain_validate`、`_simple_cards`、missing_buttons、tools_tab_reorg、远程队列窗口集成测试等多处断言 8 卡/8 键 | 小：新增映射补键断言 + 卡内清单投影测试 | 中：两视图构建测试 |
| 迁移成本（用户习惯） | 大版面重排，勾选/流程绑定要重新理解 | 小；顶部提示语说明卡↔链步对应 | 中；多一层切换概念 |

### 8.2 推荐：**方案 B（8 卡 + 卡内链步骤清单），并吸收 A 的补齐项**

一句话：**不重排卡片，把"链步骤"搬进卡片**——每张卡标题下加一行链步骤徽标（chips），显示该卡
覆盖的全部链步骤及各自状态（来自全链构建报告/当前库面探针），同时补齐缺失入口与映射。

理由（对照核心诉求）：
1. 用户第一问"是否一一对应"→ 卡内 chips 直接给出答案（②卡显示 `工程项目 · 站点`，
   ⑤卡显示 `元素 · 绘图/计算域 · 元素配置`，⑦卡显示 `综合分析 · 限功率 · 大风场 · 发送综合`）。
2. "必须保留 GUI 点击流程能力"→ 卡片与流程行原样，`simpleModeFlows`/`simpleModeEnabled`
   状态零迁移，老流程包/编辑/导入/导出全部不动。
3. 顺序分歧是两通道真依赖（§2），方案 B 天然兼容"顶层顺序不动"。
4. 数据层入口的落点不变（curtailment/large-park 仍在⑦卡"更多"），只把名字亮出来。

方案 A 保留为远期选项（若用户强烈要求"分步页=链进度网格"再立项）；方案 C 作为 P2 可选增强
（数据层步骤视图对"只想批量写库"的用户有价值，可在 B 落地后评估）。

### 8.3 可执行改动清单（P0 / P1 / P2）

**P0（必须先做，均为小改动、独立可合并）**

| # | 文件/函数 | 改动要点 | 测试 |
|---|---|---|---|
| P0-1 | `WT_Launcher.py:4258` `SHEET_TO_SIMPLE_SECTION` | 增加 `"config": "element"`，修"到分步执行修复"落空 | `tests/test_launcher_wizard_ui.py` 新增：`config` 失败→focus_section=="element" |
| P0-2 | `WT_Launcher.py:14457` `_datalayer_ask_copy_db` | 内部换 §6.2 模态（候选=副本库子集 + 手输降级 + 新建副本库 + 语义不变）；候选加载走后台线程 | `test_launcher_datalayer_ui.py` / `test_launcher_missing_buttons.py`：fake `_target_db_rows`，断言 readonly 值集不含主库、取消返回 ""、白名单拒绝文案、空候选给默认名 |
| P0-3 | `WT_Launcher.py:4777/11598/11947/12330` | 删除死按钮及其 4 处引用（或恢复——拍板项 §10-2） | 改 `test_wt_task_queue_window_theme_integration.py:119-142` 锚定断言 |
| P0-4 | `WT_Launcher.py:11750` docstring + `4725` 提示语 | 把"按勾选顺序执行"改为"按卡片顺序执行所勾选环节"（消除语义误读） | 无（文案） |

**P1（体验）**

| # | 文件/函数 | 改动要点 | 测试 |
|---|---|---|---|
| P1-1 | `_build_simple_panel` 卡片构建段（`4865-5192`） | 新增每卡链步骤 chips：`CARD_CHAIN_STEPS = {project: [project, site], terrain: [terrain, roughness], element: [element, mapping, config], comprehensive: [synthesis, curtailment, large-park, send-synthesis], cfd: [cfd, send-cfd], ...}`；chips 数据源=全链报告 steps（`_wizard_last_report`）或链序静态表 | 新增单测：chips 文案与 `WIZARD_STAGE_LABELS` 同词表；与 `SHEET_TO_SIMPLE_SECTION` 双向一致（遍历 SHEET_ORDER 断言每个 sheet 键都出现在某卡的 chips 里） |
| P1-2 | 卡片标题行 | 副标题/tooltip 采用链显示名（§4 术语表），例：「⑤新增及配置元素（元素 / 绘图·计算域 / 元素配置）」 | 同上 chips 测试 |
| P1-3 | ⑤元素卡数据层区 | 补「⚡ 元素配置数据层」入口：调 `mup_element_import` `--config-name` 分支（`mup_excel_build.py:2856-2864` 同 argv 形状），复用 `_datalayer_ask_copy_db`/`_datalayer_ask_site` 范式；写者 fail-closed 规则不动 | 仿 `test_launcher_missing_buttons.py` 的 spec/argv 金样 + 折叠交互 |
| P1-4 | 工具栏（§7.2） | 第一行右侧 7 项收进「⚙ 更多 ▾」Menubutton；死按钮删除后布局自然回正 | `test_launcher_phase7_ux.py` / `test_launcher_tools_tab_reorg.py` 相关断言更新；新增菜单项命令映射测试 |
| P1-5 | 卡片按钮（§7.3） | 「流程 ▾」Menubutton 收纳编辑/导入/导出/清空 | 新增：菜单命令→handler 映射；`_simple_clear_flow` 确认路径 |
| P1-6 | `_datalayer_finish`（`14542+` 收口） + 卡片构建段 | §6.4 卡内结果区（成功不弹窗、失败才弹） | fake ImportResult 断言结果区文本 = `_datalayer_result_text` 输出；rollback 失败弹窗保持 |
| P1-7 | `_simple_offline_export`（`16483-16517`、`16505`） | Vault 多项目序号 askstring → 单选列表对话框；综合号 askinteger → 候选综合号 Combobox（`_simple_query_synthesis_numbers`，`13064`） | fake vault cases 列表断言选择语义（唯一项确认/多选/无效输入拒绝）不变 |
| P1-8 | cfd 数据层（`15752`） | 稳定度 askstring → readonly Combobox 复用 `STABILITY_CHOICES` 标签表（`7724-7733`）；保留手输数值兼容（`7713-7721` 的映射回数值模式） | 标签→数值映射单测（照 `_labels` 既有测试模式） |
| P1-9 | site/case 类 askstring（element/cfd/comprehensive/roughness） | 可编辑 Combobox（候选=dbo.Sites/dbo.Cases 只读查询，空库退化手输；查询失败不阻断） | fake `mup_sql.run_sql` 断言候选与降级 |

**P2（可选）**

| # | 内容 |
|---|---|
| P2-1 | 方案 C 双视图（「GUI 流程」/「数据层步骤」切换）——B 落地后按用户反馈评估 |
| P2-2 | roughness（粗糙度）GUI 流程包补录（当前只有数据层入口；需要用户决定是否值得录一套 RPA 流程） |
| P2-3 | 工程容器"访问级别"等剩余 int askstring 的标签化下拉 |
| P2-4 | cfd 风向"按风频自动取"一键按钮 + 已录扇区预览（依赖气象已入库） |
| P2-5 | 分步页显示"本环节执行序位置"徽标（缓解"按勾选顺序"误读的视觉版） |

**红线（任何一轮都不得触碰）**：数据层写者的 fail-closed 规则与生产库闸门——
`COPY_DB_SUFFIXES` 白名单（`13956`）、`_copy_db_prepare` 空壳库拒绝（`14221-14240`）、
`_copy_db_build` 的非副本库名拒绝（`14195-14198`）、写者侧 `is_prod_db/apply_ok`
（`mup_excel_build.py:132`、`4485-4583`）、`_wizard_prod_grant_refusal`（`14153-14173`）。
本轮所有 UI 改动都是"选择器"层面的替换，不改变任何守卫的判定逻辑。

## 9. 测试计划

实际运行记录（本机，`py -3.11 -m pytest`，只读单测）：
- `tests/test_launcher_wizard_ui.py tests/test_launcher_datalayer_ui.py -q` → **157 passed**（44.7s）
- `tests/test_launcher_form_datalayer.py -q` → **62 passed, 4 skipped**（2.8s）
- 未跑全量（遵守任务约束）。

实施轮测试面（按改动项）：
1. **P0-1**：新增 `SHEET_TO_SIMPLE_SECTION` 全键覆盖测试——遍历 `mup_excel_build.SHEET_ORDER`，
   断言每个 sheet 键（含 config/send-*）都在映射里且目标卡存在于 `SIMPLE_SECTIONS`。
2. **P0-2**：`_datalayer_ask_copy_db` 的模态在无 headless 环境下的测试模式沿用仓库惯例
   （`shared_tk_root`，不起 mainloop，参照 `test_launcher_missing_buttons.py` 的折叠交互测试）；
   用 fake `_target_db_rows` 与 fake `_copy_db_prepare` 驱动：候选过滤、取消/拒绝返回 ""、
   空候选默认名、手输降级路径。语义回归：**现有 13 处调用方测试全部应原样通过**（这是
   "只换实现"的验收标准）。
3. **P1-1/P1-2**：chips 与 `WIZARD_STAGE_LABELS` 词表一致性 + `SHEET_TO_SIMPLE_SECTION` 双向一致性。
4. **P1-3**：元素配置数据层入口的 argv/spec 金样（仿 missing_buttons 的 NEW_METHODS 模式）。
5. **P1-4/P1-5**：工具栏/卡片按钮菜单化后，更新 `test_launcher_phase7_ux.py`、
   `test_launcher_tools_tab_reorg.py`、`test_launcher_missing_buttons.py` 中依赖按钮
   `winfo_manager/ismapped` 的断言；新增"菜单命令→原 handler"映射测试保证行为不丢。
6. **P1-6/P1-7/P1-8/P1-9**：各自 fake 数据源的语义测试（见 §8.3 表）。

## 10. 风险与未知（需要拍板）

1. **terrain 先于 project 的 GUI 依赖**（`4299-4303` 注释）只有注释证据，未运行 MUP 复核。
   若未来把分步卡片重排为链序（方案 A 方向），必须先在真机验证 project GUI 流程能否在无地形对象时运行。〔未知〕
2. **`btn_simple_submit_remote` 的处置**：代码与测试都表明"有意下线"，但没人说得清是"永久下线"
   还是"等远程入口打磨后恢复"。删除（推荐）或恢复成菜单项，需要拍板。
3. **方案 A vs B 的取舍**：若用户/产品坚持"分步页必须呈现 14+2 步独立行"，方案 A 的
   `validate_chain_manifest` 放宽（允许"数据层-only 板块"无流程文件）要作为独立契约改动先行评审，
   并排查远程队列服务端是否也消费 `sections` 白名单（本轮未排查服务端）〔未知〕。
4. **是否允许分步页出现"只读/干跑"步骤**：config/curtailment/large-park 若要显式成卡（方案 A）
   或增强 chips 状态，可考虑只展示状态不给执行按钮；是否接受"看得见但执行体在数据层折叠区"的
   表达，需要拍板。
5. **是否保留"按环节勾选执行"的旧习惯**：方案 B 完全保留；若未来引入依赖感知的自动排序
   （勾选 cfd 自动勾选前置），会改变"勾了就跑"的直觉，需要拍板（本轮不建议做）。
6. **版面重排接受度**：P1-4/P1-5 会移动 7+24 个按钮的位置，老用户有一天适应期；截图显示第一行
   已溢出屏幕（右端流程图被裁切），不重排也会继续溢出。
7. **稳定度枚举的安装差异**：`STABILITY_CHOICES` 是专家模式表单的现行标签表，若不同 MUP 版本
   枚举不同，数据层下拉需要与连接配置联动刷新；本轮未验证多版本差异〔未知〕。
8. **截图与任务书基线**：任务书基线 `db1bdc8`，实际调查在 `0da39d5`（当前 main）。4 个提交
   （f7de3cb/23847a7/46dff92/60a47af/0da39d5）均为测试/文档/性能/合并类，与本方案涉及的
   UI 面无冲突；若实施轮需要 rebase 到旧基线，行号需重对。

---

*调查会话产出，2026-11-28。除本文件外未改动仓库任何文件，未 commit/push。*
