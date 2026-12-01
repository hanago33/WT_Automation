# MUP CFD 架构与调度链 REA 深挖（2026-12-01）

> 范围：在既有“授权门禁”和“宿主化可行性”报告基础上，继续静态取证 MUP CFD 的架构分层、任务调度、状态机、HPC REST/WebSocket 接口和输入/结果协议。
>
> 边界：仅分析本机已安装程序集的元数据、方法/字段/字符串和调用边；未执行 CFD、未连接 HPC、未读取或改写许可内容、未绕过授权。深度 Ghidra 仍不可用，因此不声称函数级伪代码等价。

---

## 1. 结论摘要

MUP CFD 不是“GUI → solver”两层结构，而是至少五层：

1. **UI/对象层**：站点、CFD 对象、参数对象、结果对象；
2. **业务控制器层**：`DASCFDController` 把一次计算拆为 elevation、surfacic mesh、CFD、post-CFD、Atlas 等多阶段作业；
3. **通用任务调度层**：`MeteodynTasks` 提供 block 组合、并行/条件块、核心数/内存受限 scheduler、优先级和执行令牌；
4. **执行适配层**：`MTDCFDServices` / `DASCFDServices` 负责解析文件、写 CFile/XML、启动/监控求解器、回填结果；
5. **HPC 适配层**：`MTDComputationController` + `HPCClientServer` / `HPCClientServerRest` + `MUPSmartClientHPC` 负责本地/HPC 路由、作业提交、REST 查询和 WebSocket 状态推送。

对二次开发最有价值的不是复制界面，而是复刻这五层之间的**接口边界和状态语义**。对当前自动化最有价值的是：完成判定应以对象状态、logout/结果文件为主，solver 进程只是诊断；这与仓库现有 `mup_completion.py` 的设计一致。

---

## 2. 新增取证对象与规模

| 程序集 | 主要角色 | REA 规模 |
|---|---|---|
| `MTDComputationController.dll` | 计算控制器/重连/HPC job 更新 | 31 types、164 fields、324 methods、1115 call edges、559 field accesses、34 user strings |
| `MeteodynTasks.dll` | 通用任务/块调度框架 | 146 types、289 fields、739 methods、2256 call edges、1388 field accesses、37 user strings |
| `HPCClientServer.dll` | 微软 HPC/CCP 环境变量与作业参数 | 32 types、145 fields、351 methods、86 call edges、106 field accesses、33 user strings |
| `HPCClientServerRest.dll` | Windows HPC REST + WebSocket 客户端 | 33 types、172 fields、477 methods、1157 call edges、486 field accesses、118 user strings |
| `MUPSmartClientHPC.dll` | HPC 设置 UI 与配置键 | 8 types、34 fields、91 methods、307 call edges、109 field accesses、43 user strings |
| `DASCFDServices.dll` | DAS 前处理、参数写入、结果导入 | 148 types、393 fields、745 methods、5189 call edges、1616 field accesses、174 user strings |

这些程序集均为 .NET Framework 4.7.2 托管 PE；除 `MUPSmartClientHPC.dll` 是 x86 PE32/AnyCPU 外，其余为 x86_64 PE32+。均未强命名（strong_name_rva=0），因此从“套壳/二次开发”角度，引用与替换时要按本地部署目录绑定，不可假设存在强名称兼容保证。

---

## 3. 架构分层与关键类

### 3.1 通用任务调度层：`MeteodynTasks.dll`

用户字符串显示这不是简单 Task.Run 包装，而是完整的调度抽象：

- 资源约束：`maxQuantityOfCores`、`maxQuantityOfMemory`、`Scheduler init with Cores:{0} and memory:{1}`、`TaskScheduler {0} => limit : [Core:{1}, Memory:{2}]`；
- 资源不足：`Not Enough Memory Available`、`LimitedCoreLevelTaskScheduler_Warning_NotEnoughCore`、`LimitedCoreLevelTaskScheduler_Warning_NotEnoughMemory`；
- 组合块：`MTDFuncBlock_Error_Function`、`MTDParallelBlock_Error_AParallelBlockSouldBeBuildWithAtleastOneSubBlockButNoneWereGiven`、`ConditionalBlock`；
- 优先级：`TaskPriority_CRITICAL/HIGH/MEDIUM/LOW/VERYLOW`；
- 执行与取消：`[Block] Execute `、`Operation cancelled`、`Error in executing block :`、`scheduler`、`queue`。

**借鉴意义**：自研 CFD 软件如果要做稳定自动化，应该把“计算阶段”抽象成 block、把核心/内存作为 scheduler 的一等约束，而不是把线程数散落在 UI 参数里。当前 MUP 的 `MaximumLocalCore` 与 `NumberThreads` 实际上处在不同层：前者是许可证/调度资源上限，后者是求解器参数。

### 3.2 计算控制器层：`MTDComputationController.dll`

关键字符串：

- `UpdateInfo for controller : `、`Reconnect for controller : `、`Reconnect WITHOUT JOB LIST for controller : `；
- `No Job found on HPC to update`；
- `Computation already started . Status: {0}`、`avoid run task already launched ({0}) => message {1}`；
- 状态常量：`ComputationStatus_NotLaunched`、`Configuring`、`Queued`、`Running`、`Ok`、`Failed`、`Cancelled`；
- HPC 错误别名：`HPC01`、`HPC02`、`HPC99#`；
- 作业类型关键词：`elevation`、`postcfd`、`unreferenced job name`；
- 校验错误：`SolverControllerObjectNotLoaded`、`SolverControllerValidationError`。

**状态机推断**（基于字符串，不等于完整源码）：

```text
NotLaunched → Configuring → Queued → Running → Ok
                                   ↘ Failed
                                   ↘ Cancelled
```

控制器还负责 HPC 重连和 job list 更新，说明跨网络计算时“客户端断开后恢复作业关联”是一等需求。

### 3.3 DAS CFD 业务层：`DASCFDServices.dll` / `MTDCFDServices.dll`

`DASCFDServices.dll` 的参数键名非常完整，显示参数准备是键值驱动：

- 站点：`site_radius`、`site_centre_x`、`site_centre_y`、`sea_roughness`、`land_roughness`；
- 初始化：`generatefieldinitializationfile`、`usefieldinitializationfile`、`mesomicrocouplingmode`；
- 网格：`initial_resolution.horizontal/vertical`、`expansion_coefficient`、`verticality_parameter`、`smooth_parameter`、`Zskymax`；
- 物理：`turbulence_model`、`forest_model`、`Hltforest`、`rugo2h`、`meshSmooth`；
- 求解控制：`convergence_monitoring`、`mapping_monitoring`、`number_iterations`、`force_iterations_to_max`、`convergenceStep`、`number_Threads`；
- 中尺度耦合：`meso_height`、`meso_step`、`MesoHeight_MMC`、`SpatialWeightingRatio_MMC`、`WRFResolution_MMC`、`meso_data`、`nsparam`。

阶段字符串：

- `Start Resolve File of Oro`、`Start Resolve File of Rough`、`Start Resolve File of MesoMicro`；
- `Start Write Cfile`；
- `initialize parameters of the computation mesh`、`Start the computation surfacique mesh`；
- `Start of GenerateOrographicMesh with/without data`、`Invalid orographic mesh`；
- `Start of GenerateRoughnessMesh with/without data`、`Invalid roughness mesh`；
- `Write Orography Mesh`、`Write Roughness Mesh`、`Write Roughness Inlet`；
- `DASPostCFDBlock_Error_CalculExeFinishAbnormalyLicenceError`；
- `DASPostCFDBlock_Error_CalculExeFinishAbnormalyNotEnoughMemoryAvailable`。

结果文件模式：

- `.+_result(pm)?_\d{4}[\.]dat`
- `.+_dirmap_\d{4}[\.]txt`
- `.+_DR_\d{4}[\.]xml`
- `.+_field_\d{4}[\.]bin`
- `.+_inputField_\d{4}[\.]bin`
- `.+_inputfield_\d{4}_tecplot[\.]dat`
- `.+_mesomean_\d{4}[\.](txt|dat)`
- `.+_result(pm)?_\d{4}[\.]txt`
- `.+_shear(pm)?_\d{4}[\.](txt|dat)`
- `pm_\d{4}`、`_(?<KEY>\d{4})`

**借鉴意义**：这套参数键名和结果命名模式足以让自动化侧建立稳定的“输入契约表”和“结果家族表”。仓库现有的 `mup_cfd_import.py` 已覆盖 117 个参数键；本报告新增的文件模式和阶段字符串可直接补充到结果回收与阶段诊断设计。

### 3.4 HPC 适配层

#### `MUPSmartClientHPC.dll`

该程序集是 HPC 设置视图，明确暴露配置键：

- `Cluster_ConnectionMode`
- `Cluster_LocalHeadNode` / `Cluster_LocalHeadNodeName` / `Cluster_LocalWebSocket`
- `Cluster_LocalLogin` / `Cluster_LocalPwd` / `Cluster_LocalAPIMode`
- `Cluster_ExePath` / `Cluster_JobTemplate`
- HPC 版本：`HPC_2012`、`HPC_2016`、`HPC_2019`
- API 类型：`MeteodynHPCAPI` / `NativeHPCAPI`

#### `HPCClientServer.dll`

出现大量微软 HPC/CCP 环境变量：

- `CCP_DATA`、`CCP_HOME`、`CCP_JOBTEMPLATE`、`CCP_SCHEDULER`、`CCP_CLUSTER_NAME`；
- `CCP_JOBNAME`、`CCP_RUNTIME`、`CCP_JOBID`、`CCP_MPI_WORKDIR`、`CCP_WORKDIR`；
- `CCP_NODES`、`CCP_TASKID`、`CCP_NUMCPUS`、`CCP_STDIN/STDOUT/STDERR`；
- `CCP_EXCLUSIVE`、`CCP_RERUNNABLE`、`CCP_TASKCONTEXT`、`CCP_ENVLIST`。

#### `HPCClientServerRest.dll`

REST/WebSocket 证据更强：

- `Launch Computation`、`Cleaning job`、`SubmitJob - Should provide user and pswd`；
- `MTD HPC Rest Service : get all job for case`、`Microsoft HPC Rest Service : get all job for case`；
- 字段：`Project`、`SubmitTime`、`State`、`ErrorMessage`、`StartTime`、`Priority`、`ParentJobIds`、`ChildJobIds`、`EstimatedProcessMemory`；
- HPC REST：`headNodeUri`、`WindowsHPC`、`api-version`、`2012-11-01.4.0`、`Jobs`、`Tasks`、`SubTask`、`ActiveHeadnode`、`Clusters`、`JobTemplates`、`Nodes`、`NodeGroups`；
- 查询：`$filter`、`SortJobsBy`、`RowsPerRead`、`x-ms-continuation-QueryId`；
- WebSocket：`Unable to connect to webSocket service on [`、`WS.HPC`、`UpdateList`、`datas`、`id`、`state`、`progress`；
- 错误：`MTDHPC_Error_RequestFail`、`RequestNoResponse`、`DeserializeError`、`CreateJobFirst`。

**判断**：生产 HPC 路线不是简单 SSH 调用，而是围绕 Windows HPC Scheduler/REST 的作业提交与状态同步；自研软件若想兼容，应先抽象 `JobProvider` 接口，而不是直接绑定 MUDP 的具体实现。

---

## 4. 本地/HPC 双路由推断

结合 `PROD_default_parameters.ini` 和上述程序集：

```text
计算请求
  ├─ Cluster_ConnectionMode = LOCAL
  │    └─ 本地调度：MeteodynTasks 资源约束 → DAS/MTDCFD Services → DASSolver.exe
  └─ Cluster_ConnectionMode = 远端/HPC
       ├─ MUPSmartClientHPC 读取设置
       ├─ HPCClientServerRest / HPCClientServer 提交作业
       ├─ MTDComputationController 维护状态与重连
       └─ WebSocket/REST 更新 state/progress，结果落 Vault
```

重要边界：本机存在 `DASSolver` 只说明本地执行链完整；内网生产仍按既有文档走 HPC。自研软件若把本地 solver 当默认生产执行器，会与现有授权和结果落盘模型冲突。

---

## 5. 对两个目标的具体借鉴

### 5.1 当前 WT 自动化

- 完成门继续以“对象状态 + logout/结果家族”为准，solver 进程只进 diagnostics。
- 结果文件家族可扩充为 DR、dirmap、field、inputField、inputfield_tecplot、mesomean、result、shear 等模式；当前实现已有核心思想，可按本报告补齐模式清单。
- 阶段日志新增可观测点：`Resolve File of Oro/Rough/MesoMicro`、`Write Cfile`、`GenerateOrographicMesh`、`GenerateRoughnessMesh`、`CalculExeFinishAbnormalyLicenceError`。
- 参数准备继续走“对象创建 + 参数 blob”路线，不伪造计算结果。

### 5.2 自主 CFD 软件 / 套壳二次开发

推荐抽象层：

1. `IComputationObject`：对象身份、方向、稳定度、参数快照；
2. `IStageBlock`：地形、粗糙度、网格、求解、后处理；
3. `IResourceScheduler`：核心数/内存/优先级/取消；
4. `ISolverAdapter`：本地进程或 HPC 作业；
5. `IJobStatusProvider`：本地 XML log、HPC REST、WebSocket；
6. `IResultImporter`：按文件模式识别、重命名、入库；
7. `ILicenseGate`：feature 检查，只作为能力开关，不参与绕过。

若直接复用 MUP 组件做套壳：要按程序集边界包装，而非直接调用私有 UI 控件；`DASCFDServices`、`MTDCFDServices`、`MeteodynTasks`、`MTDComputationController` 是优先候选，但它们大量依赖 MUP 内部模型、文件服务和 Vault，迁移成本不低。

---

## 6. 未解问题

- `DASCFDServices.dll` 的 745 个方法尚未逐个恢复语义；本报告只用了类型和字符串证据。
- 未取得成功算例的工作目录，无法确认 CFile/XML 的完整 schema 与相对路径组合。
- HPC REST 具体 URL 模板只看到资源名和查询参数，未恢复全部路径拼接。
- `MTDComputationController` 的状态字符串到实际属性/事件的映射未做方法级还原。
- 深度 Ghidra 不可用，原生 solver 的函数级参数解析仍未知。

---

## 7. 证据索引

- `MTDComputationController.dll`：shallow metadata + managed members summary + user_strings。
- `MeteodynTasks.dll`：shallow metadata + managed members summary + user_strings。
- `HPCClientServer.dll`：shallow metadata + managed members summary + user_strings。
- `HPCClientServerRest.dll`：shallow metadata + managed members summary + user_strings。
- `MUPSmartClientHPC.dll`：shallow metadata + managed members summary + user_strings。
- `DASCFDServices.dll`：shallow metadata + managed members summary + user_strings。
- 已有报告：`本机MUP_CFD求解器与授权门禁_REA取证_20261130.md`、`MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md`。

> 维护提示：本文不含真实口令、许可证内容或本机绝对路径；HPC 配置键名是程序集字面量，不代表本机已配置有效值。
