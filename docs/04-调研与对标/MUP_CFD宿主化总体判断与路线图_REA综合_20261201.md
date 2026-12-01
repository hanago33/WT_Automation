# MUP CFD 宿主化总体判断与路线图：REA 综合（2026-12-01）

> 目的：把“本机为什么不能算”“能否仿照 MUP 做宿主”“如何合法调用/复用原生求解器或调度入口”合并成一份可执行的总体判断。
>
> 边界：仅基于静态 REA、现有自动化代码与既有调查文档；不绕过 HASP/Sentinel，不执行 CFD，不读取或改写真实许可证内容。
>
> 后续补强：本文完成后的专项复核发现，仓库内已有 `tools/mup_host/MupSendHost.cs` 反射宿主原型，并已在历史记录中出现真下发成功的证据。因此“薄宿主/编排宿主”不再只是设计建议，而是已有工程原型；详见 `docs/04-调研与对标/MUP_CFD薄宿主原型与真实下发链_证据复核_20261201.md`。
>
> 第二轮补强（2026-12-01）：后续又完成三类专项取证：CFile XML 方法级 schema、40+77 参数快照到求解器输入的映射、真实求解器实参与后处理错误码；第三轮补强进一步恢复 HPC REST 端点片段、`ComputationStatus` 状态集合与错误码字典、宿主反射接口契约。详见本文第 10 节及相关专项报告。
>
> 第四轮补强（2026-12-01）：新增本机真实 DR XML/结果文件族实测和 117 参数键到 DR 字段对账。结论从“没有真实样例”收敛为“没有输入侧/logout 样例，但已有结果侧 DR XML 与完整结果族样例”；117 键中 93 个可与 DR 字段直接归一化映射。详见证链文件。
>
> 第五轮补强（2026-12-01）：REA 复核原生求解器入口与模块边界：`DASSolver_1.2.3.exe` 无导出函数，静态导入 HASP/OpenMP，托管 CFD 服务层无 P/Invoke 直桥；裸调只是 argv + 工作目录文件协议，薄宿主路线进一步坐实。
>
> 第六轮补强（2026-12-01）：把上述证据收束为薄宿主产品化设计：七接口、三类适配器、版本门禁、JSONL 事件、三层终态门和可测试性边界，详见 `docs/04-调研与对标/MUP_CFD薄宿主产品化设计_接口分层与证据门禁_20261201.md`。
>
> 第七轮补强（2026-12-01）：继续恢复输入/状态边界：`DASCFDModel.dll` 是 117 参数键的权威托管来源；`calcul_parameter.xml` / `NSparameters.xml` 文件名只在原生 solver 中出现，输入 XML 逐节点规则仍归原生内部。`2003/2025`、HPC01/HPC02/HPC99# 资源键与部分 HPC JobState 映射已补强。补充样例搜索仍只找到结果侧 DR XML/结果文件族和默认参数 INI，未找到输入侧/logout 工作目录快照。详见对应专项报告。
>
> 第八轮补强（2026-12-01）：补充搜索再次确认本机仍无输入侧 CFile/参数 XML/logout/stopjob 实际样例；`<MUP安装目录>` 默认参数 INI 只作默认键集合旁证，不能替代求解器输入 XML 结构证据。

---

## 1. 一句话结论

**本机不是缺少 CFD 计算代码，也不是当前证据支持“电脑配置跑不动”；MUP 安装目录里已经有原生 CFD 求解器、托管调度层、参数配置、CFile/XML 输入输出和 HPC 适配链。当前最准确的阻塞判断是：许可管理器/feature 会话访问被拒，导致 `LaunchCFD` 等 CFD 能力链无法开启。**

对用户提出的新方案：**可以仿照 MUP 设计一个宿主程序做 CFD 前置设置，但推荐做“薄宿主/编排宿主”，优先复用 MUP 自身调度入口和结果回收协议；不建议把 `DASSolver_1.2.3.exe` 当成普通 CLI 直接调用，也不建议把 `MTDCLIApplication.dll` 当作已有 CFD CLI。**

---

## 2. 本机不能计算的三种假设：逐项判定

| 假设 | 判定 | 证据与解释 |
|---|---|---|
| 软件缺少 CFD 计算代码 | **否定** | 已发现 `BIN\DASSolver_1.2.3.exe`、`MTDCFDServices.dll`、`DASCFDServices.dll`、`DASCFDController.dll`、`MeteodynTasks.dll`、`MUPModuleDAS.dll` 等；同时存在 `PROD_default_parameters.ini` 中的 `DAS_ExePath`、迭代/网格/线程参数 |
| 缺少加密狗或有效许可会话 | **最可能，且证据最强** | Sentinel 服务 `hasplms` 可为 Running，但 MUP 日志出现 `No valid key found for local Licence Manager localhost: AccessDenied`；REA 确认该模板来自核心许可层，求解器自身也导入 HASP API 并有 `daslib : licence checking failed` |
| 本地电脑配置不支持 CFD | **当前无证据支持** | 许可错误出现在计算链启动前后；尚无本机最小算例的 CPU/内存/网格失败证据。硬件可能是后续约束，但不是当前首要解释 |

更准确表述：**许可管理器可达性/会话或 feature 访问被拒，导致 CFD 能力链路无法开启**；不要简化成“没插狗”。

---

## 3. MUP 实际架构：宿主化应复用什么

REA 综合后，MUP CFD 至少是五层结构：

```text
UI / 对象层
  └─ 站点、CFD 对象、参数对象、结果对象
业务控制器层
  └─ DASCFDController：elevation / surfacic mesh / CFD / post-CFD / Atlas 多阶段作业
通用任务调度层
  └─ MeteodynTasks：block、优先级、核心数/内存约束、取消、队列
执行适配层
  └─ MTDCFDServices / DASCFDServices：写 CFile/XML、启动/监控进程、解析 log、回填输出
HPC / 许可适配层
  └─ MTDComputationController + HPCClientServer(Rest) + LicenceModel
```

这套结构说明：MUP 的“宿主”不是简单 `Process.Start(exe)`，而是**参数准备 + 授权预检 + 资源调度 + 文件驱动执行 + 状态回收**的组合。

---

## 4. 用户提出的三种调用路线

### 4.1 路线 A：宿主准备好后直接调用原生 `DASSolver`

**可行性**：理论可行，但当前不建议作为第一步。

**已确认**：

- 求解器存在且是原生 x64 PE；
- 字符串显示文件驱动契约：`calcul_parameter.xml`、`NSparameters.xml`、`cfile/`、`/site`、`FIELD_FILES/`、`RESULT_FILES/`、`CALCUL_log_out_*.xml`、`stopjob_`；
- 存在 HASP API 导入和许可失败字符串。

**缺口**：

- 未发现完整公开 CLI 规范；
- `Usage: %s input_file output_file` 不能证明是 DAS 主入口的正式契约；
- CFile XML 只恢复了字段词汇和部分层级，不是完整 XSD；
- 参数值语义、结果文件格式、错误码表仍需真实成功算例。

**判定**：适合长期逆向目标；不适合作为当前生产或自动化路线。

### 4.2 路线 B：宿主负责预设置，触发 MUP 自身调度入口

**可行性**：当前最推荐，且仓库已有原型。

**做法**：

1. 宿主/脚本完成 CFD 对象、方向、稳定度、网格、迭代、线程等参数准备；
2. 复用仓库现有 `mup_cfd_import.py` 的对象创建/参数 blob 能力；
3. 通过 MUP 自身发送/计算流程触发调度，不裸调求解器；
4. 用 `mup_completion.py` / watcher 按 logout 和结果文件家族判定完成。

专项复核补充的真入口是：

```text
dispatcher.Add(subject, hpc=true, ignoreMemory=false, out errors)
  → MTDComputationControllerObject
  → 若存在高程父：Start(false, 0) 只启动高程父，CFD 子任务由框架自动提交
  → 若无高程父：直接 Start(false, 0) CFD 控制器
  → KeepAlive 轮询 Status / FinalStatus / HPCJobId / Progress
```

这里 `Add` 只登记作业块，`Start(bool, priority)` 才是真下发口；两者必须分开建模。

**优势**：

- 复用 MUP 已验证的输入契约、授权检查、本地/HPC 路由和结果命名；
- 不要求我们重建 `DASSolver` 的完整调用协议；
- 与现有 WT 自动化资产一致；
- 可把 UI 触发点逐步固化为 UIA 台账中的 verified 步骤。

**风险**：

- 仍需有效 `LaunchCFD` / HPC feature；
- UI/数据层触发入口要稳定化，避免脆弱点击；
- 版本升级可能改变内部入口，需要做版本门禁。

### 4.3 路线 C：改写/包装 CLI 接口

**可行性**：适合做外壳，不适合作为求解器替代。

`MTDCLIApplication.dll` 只证明存在通用 CLI 框架：`CLIApplication`、`CommandManagerExtensions`、`MTDArgumentParser`、字符串 `Usage:` / `--` / `[options]`。当前未发现明确的 CFD 子命令定义。

后续命令行入口专项进一步确认：

- `MTDCLIModuleApplication.dll` 实现“模块发现 + 依赖排序 + 命令贡献”机制；
- `MUPManagementTool64.exe` 是 CLI 宿主，加载 `MUPModuleManagement.*.dll`；
- `MTDManagementCommand.dll` 的命令集集中在数据库备份/恢复、诊断、迁移、清理、站点删除、默认参数填充等管理维护任务；
- 即使出现 `Result / Input CFD Files`、`Orphans CFD files` 等字样，语义也是文件统计/清理，不是启动 CFD；
- 安装根目录未见独立 CFD CLI exe。

**推荐做法**：自建独立 CLI 外壳（准备 CFD、发送 CFD、等待完成、回收结果、生成报告），内部调用路线 B；不要声称这是 MUP 官方 CFD CLI。

---

## 5. 推荐宿主程序分层

```text
外部宿主 / CLI
  ├─ 1. 参数预设置：方向、稳定度、网格、迭代、线程、地形/场数据引用
  ├─ 2. 对象/输入准备：CFD 对象、参数快照、CFile/XML、站点与场输入
  ├─ 3. 授权预检：LaunchCFD / HPCAuthorized / MaximumLocalCore / MaxNumberMeshCells
  ├─ 4. 触发执行：优先 MUP 自身调度入口；本地 solver 仅作受控实验
  ├─ 5. 过程观测：CALCUL_log_out_*.xml、结果文件家族、进程仅诊断
  └─ 6. 结果回收：齐套检查、hash/mtime、完成态、导出门
```

自研软件可进一步抽象：

```text
SolverExecutor
  ├─ prepare(workdir, snapshot) -> artifact_manifest
  ├─ submit(manifest, resources) -> execution_id
  ├─ monitor(execution_id) -> progress stream
  ├─ cancel(execution_id)
  └─ collect(execution_id) -> result manifest
```

本地后端启动本机进程，HPC 后端提交作业；执行器接口保持不变。

---

## 6. 授权与合规边界

### 可以借鉴

- 显式能力位：`LaunchCFD`、`HPCAuthorized`、`UseAtlasMode` 等设计思想；
- 配额字段：`MaximumLocalCore`、`MaxNumberMeshCells`；
- 配置与业务分离：`MUPLicenceModel` 管配置，`MTDLicenceModel` 管 key/feature/session；
- 状态广播：断连、重连、过期、更新事件；
- 运行前预检：在创建/运行入口检查能力，而不是让求解器中途失败；
- 软件授权与用户/项目权限分层。

### 红线

- 不绕过 HASP/Sentinel；
- 不伪造 feature/session；
- 不分发或套壳原生 `DASSolver_1.2.3.exe`，除非有明确书面授权；
- 不把反编译得到的内部类名/字段名当可复制源码；
- 不声称自有软件兼容 MUP license；
- 不把本机 solver 能力外推为生产 HPC 能力。

---

## 7. 落地路线图

### 阶段 0：许可确认（必须先做）

- 请许可证管理员确认本机账号/机器/Sentinel key 是否具备 `LaunchCFD` 与 HPC feature；
- 解释 `AccessDenied` 是 key、feature、session、本地 manager 权限还是网络策略问题；
- 修复前不要把计算失败归因于硬件或代码缺失。

### 阶段 1：合法成功算例取样

- 已发现本机真实结果侧样例：`*_DR_<step>.xml`、`.grd`、`.surf`、`.cvg`、`.Inletgrd`、`.Rouggrd`、`.bin`、`.dat` 等完整结果文件族；详见 `docs/04-调研与对标/MUP_CFD本地真实DR_XML与结果文件族实测_20261201.md`。
- 仍未发现 CFile XML、`calcul_parameter.xml`、`NSparameters.xml`、`CALCUL_log_out_*.xml` 与进程启动命令行同批留存的成功算例工作目录；
- 下一步先对账真实 DR XML 字段与 40+77 参数键，再继续寻找输入侧/logout 侧样例。

### 阶段 2：当前 WT 自动化的薄宿主增强

- 固化“只建对象、不触发计算”的边界；
- 把参数准备做成可审计快照；
- 完成门继续以 logout + 结果家族为准；
- UIA 步骤进入 `control_maps/uia_steps.json`，只标实测 verified observed blocked。

### 阶段 3：自研宿主 MVP

- 实现数据模型、工作目录准备、伪执行器、结构化 progress log、结果资产清单；
- 先不接真实求解器，用模拟执行验证状态机和完成门；
- 再在授权明确的前提下接本地/HPC 后端。

### 阶段 4：仅在明确授权下做 MUP 集成

- 优先使用厂商 SDK / 正式接口 / 书面许可；
- 不采用黑盒调用、授权绕过或内部实现复制；
- 版本升级时重验接口兼容。

---

## 8. 最终判定表

| 问题 | 结论 |
|---|---|
| 本机有没有 CFD 计算代码？ | 有：原生求解器、托管服务、控制器、参数配置和调度框架都存在 |
| 当前最可能失败原因是什么？ | 许可管理器/feature 会话访问被拒，导致 CFD 能力链无法开启 |
| 是否因本地电脑配置不足？ | 目前没有证据；不能作为首要结论 |
| 能否做宿主程序做计算前预设置？ | 能，且推荐 |
| 能否直接调用 `DASSolver`？ | 理论上可能，当前不应作为第一步；缺完整 CLI/输入契约且需有效授权 |
| 能否改写 CLI 接口？ | 可做自有 CLI 外壳；`MTDCLIApplication.dll` 不是已确认的 CFD CLI |
| 最推荐路线是什么？ | 薄宿主 + MUP 自身调度入口 + 现有完成判定/结果回收 |
| 自研 CFD 软件能借鉴什么？ | 五层架构、能力位、参数快照、文件驱动工作目录、结构化进度、完成门、结果资产清单 |
| 法律/合规红线是什么？ | 不绕过授权、不分发专有 solver、不复制内部实现、不虚假声称兼容 |

---

## 9. 证据索引

- `docs/04-调研与对标/本机MUP_CFD求解器与授权门禁_REA取证_20261130.md`
- `docs/04-调研与对标/MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md`
- `docs/04-调研与对标/MUP_CFD架构与调度链_REA深挖_20261201.md`
- `docs/04-调研与对标/MUP_CFD输入输出协议_REA深挖_20261201.md`
- `docs/04-调研与对标/MUP_CFD授权模块与二次开发边界_REA深挖_20261201.md`
- `docs/04-调研与对标/MUP_CFD命令行入口与模块注册机制_REA深挖_20261201.md`
- `docs/04-调研与对标/自主CFD软件宿主设计约束_从MUP逆向成果提炼_20261201.md`

---

## 10. 后续专项补强汇总（2026-12-01 第二轮/第三轮）

### 10.1 已坐实的新证据

1. **宿主原型已存在**：`tools/mup_host/MupSendHost.cs` 是运行时反射宿主，支持 `cfd` / `wra` / `fetch` 三模式；`dispatcher.Add(...)` 只登记作业块，`Start(false, 0)` 才是真下发口。
2. **反射接口契约可复用**：环境变量、退出码、事件 schema、状态判定、fail-closed 前置检查均已源码化；版本门禁应绑定程序集 hash/MVID、类型全名、方法签名、枚举名和事件 schema。
3. **CFile XML 不是一种格式**：至少存在普通 CFD、Urban V2、Urban Legacy 三种写入策略；普通版与 Urban V2 的坐标均做“点坐标 - Case 原点”转换；四方位 label 是保留语义。
4. **参数快照不是逐键拼 CLI**：40 个 `DAS_*` + 77 个 `NSParameters_*` 通过 `DASCFDObject.Parameters` 和执行块传递；已证实 `NumberThreads -> TaskRessources.NumberOfCores`，以及 `InitialResolutionH/V`、`Falsdt/Falsdtk`、`NumberIterations`、`NutMin`、`Direction/Stability` 的直接消费。
5. **求解器 argv 有内部模板**：`"<cfdId>" "0" "<grdFile>" "<procId>" "NO_TRACE"`；但完整工作目录文件族、GRD/DR 生成、授权会话与后处理仍必须通过 MUP 链完成。
6. **状态机更完整**：`ComputationStatus` 为 10 值枚举；`Cancellable={4,2,0}`、`Valid={9,8}`、`Finished={9,8,7,6}`、`ConvergenceDisplayable={9,4,8,6}`；`IsInvalid` 是“非 Finished 且非 Valid”，不是普通意义的非法状态。
7. **完成不等于成功**：终态判定必须 `FinalStatus` 优先，再结合 logout `message/status` 与结果文件家族；`1000#Cancelled` 是客户端取消标记，HPC02 可能是残留错误码。
8. **HPC REST 有可恢复端点片段**：`Job/{jobId}/Tasks`、`Job/{jobId}/Submit`、`Job/{jobId}/Cancel`、`Job/{jobId}/Requeue`、`Job/{jobId}/Priority`；WS `UpdateList` + `datas[]` 含 `id/state/progress`。
9. **原生 solver 字符串确认日志/许可语义**：`CALCUL_log_out_`、`PROGRESS/WARNING/ERROR/END`、`message/status`、`licence/license/HASP`、`NO_TRACE`、`stopjob_`。
10. **非法直接调用边界更明确**：`MTDHPCRestService` 有 15 个 `newobj; throw` 方法，说明部分节点/子任务/属性能力当前实现不可用；自主宿主不应假设所有 REST 能力均可复制。

### 10.2 仍未闭合的缺口

- 117 个参数键到 `calcul_parameter.xml` / `NSparameters.xml` 的逐节点映射；默认参数 INI 只能旁证键集合和默认值，不能恢复 XML 节点层级。
- 已确认 117 键来自 `DASCFDModel.dll` 的键集合，且托管层不写输入参数 XML；逐节点序列化仍在原生 solver 内部。
- 补充搜索确认仍无输入侧 CFile/参数 XML/logout/stopjob 实际样例；只有默认参数 INI 可作为键集合/默认值旁证。
- 117 键中已有 93 个在真实 DR XML 中有归一化字段对应，但 DR 是结果侧运行快照，不等于输入 XML 的唯一序列化路径。
- `DASSolver` 原生函数级入口仍未恢复；EXE 无导出，已知 argv 只能作为受控实验入口，不能替代 MUP 调度链。
- 产品化设计已沉淀，但仓库中尚无对应实现代码；仍需把七接口和 MockAdapter 落到工程骨架并用测试验证。
- 完整 CFile XSD（根元素、属性 vs 元素、数字格式、可选节点）与真实输入侧/logout 侧成功算例快照；结果侧 DR XML 与文件族已发现，不再属于“完全没有真实样例”。
- 输入侧样例补充搜索仍未发现 CFile XML、参数 XML、logout、stopjob 或启动命令行同批快照；未完成的全盘扫描不能作为全局否定证明。
- `status` 字符串到 `ComputationStatus` 数值的完整映射；`2003/2025` 资源键已恢复，仍需真实 logout 样本确认出现时机。
- logout `status` 的 `Enum.Parse` 入口已确认，但具体文本拼写仍无真实 logout 样例；`2003/2025` 资源键语义已补强。
- HPC REST 的完整 URL 谓词、OData 编码规则、JobState 全量映射与真实 WS 报文样例。
- 原生 solver 函数级反编译；当前 Ghidra provider 不可用，原生层只做静态字符串检查。

### 10.3 更新后的执行顺序

1. **先对账已发现的 DR XML/结果族，再做输入侧取证**：用真实 `*_DR_*.xml` 的 89 个叶子字段核对 40+77 参数键；继续只读寻找 CFile XML、参数 XML、logout 与启动命令行同批样例。
2. **产品化现有宿主**：围绕 `MupSendHost.cs` 固化版本门禁、事件 schema、退出码映射和 fail-closed 前置检查。
3. **自研宿主 MVP 用模拟执行器验证状态机**：把 `PrepareParameters / PrepareFiles / Submit / Monitor / Cancel / Collect / Report` 做成稳定接口；Submit/Start/Monitor/Collect 保持可切换到 MUP 控制器。
4. **仅在授权与端点证据齐备后做 HPC 集成**：不要先复制 HPC REST 细节，更不要绕过 HASP/Sentinel 或分发专有 solver。

### 10.4 本轮新增证据索引

- `docs/04-调研与对标/MUP_CFD求解器实参与后处理错误码补遗_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD_CFile_XML_Schema方法级还原_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD参数快照到求解器输入映射_REA深挖_20261201.md`
- `docs/04-调研与对标/MUP_CFD_HPC_REST端点方法级映射_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD状态与错误码字典_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD宿主反射接口契约_源码复核_20261201.md`
- `docs/04-调研与对标/MUP_CFD本地真实DR_XML与结果文件族实测_20261201.md`
- `docs/04-调研与对标/MUP_CFD参数键到真实DR字段对账_20261201.md`
- `docs/04-调研与对标/MUP_CFD原生求解器入口与模块边界复核_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD薄宿主产品化设计_接口分层与证据门禁_20261201.md`
- `docs/04-调研与对标/MUP_CFD参数XML写入链方法级还原_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD_logout状态字符串与错误码语义补强_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD输入侧样例补充搜索结论_20261201.md`
