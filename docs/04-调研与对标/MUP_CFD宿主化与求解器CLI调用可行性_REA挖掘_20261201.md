# MUP CFD 宿主化与求解器 CLI 调用可行性 REA 挖掘（2026-12-01）

> 目的：评估是否可以仿照 MUP 设计一个宿主程序，在计算前完成参数/输入准备，然后调用 MUP 原生求解器，或改写 CLI 接口来驱动 CFD。
>
> 证据边界：本文只研究**合法集成面**——安装目录、公开配置、托管调度代码元数据、求解器静态字符串和现有自动化脚本；不研究绕过 HASP/Sentinel 授权、不修改许可状态、不执行 CFD 计算。REA 深度 Ghidra 反编译在本机因 native self-test 权限错误仍不可用，因此不提供函数级伪代码。

---

## 1. 一句话结论

**工程上可以考虑做一个“薄宿主”，但不能把 `DASSolver_1.2.3.exe` 当成普通命令行程序直接调用。** 现有证据表明，MUP 已经把原生求解器包在一套托管调度链里：UI/模型 → 参数和站点对象 → CFile/XML 输入 → 工作目录 → `Process` 启动求解器 → XML log 监控进度/结果。真正可复用的是这套**前置准备和结果回收协议**；真正困难的是复刻 MUP 内部对象模型、输入文件契约和授权 feature。最稳妥的路径不是绕过 UI，而是“宿主负责预设置 + 通过 MUP 自身调度入口启动 + 结果回收”。

---

## 2. 安装面提供了哪些现成线索

本机安装目录下与 CFD 宿主化相关的程序集/配置包括：

| 类别 | 观察 | 含义 |
|---|---|---|
| 原生求解器 | `BIN\DASSolver_1.2.3.exe`，PE32+ x64，not-managed，SHA-256 `a5f6912a565de97af58a0535d58e91f75215ecaa375afaa5865665773feb222c` | 计算核心存在，但不是托管库，不能直接 `Assembly.Load` |
| 许可 DLL | `BIN\hasp_windows_x64_mdyn.dll`；求解器按序号导入 `hasp_get_rtc`、`hasp_logout`、`hasp_read`、`hasp_write`、`hasp_get_info`、`hasp_login_scope` | 求解器启动/运行会接触 HASP/Sentinel；任何宿主方案仍需有效授权 |
| 通用 CLI 基础件 | `MTDCLIApplication.dll`（11 types / 51 methods / 15 user strings） | 存在通用命令行解析框架：`CLIApplication`、`CommandManagerExtensions`、`MTDArgumentParser`；字符串含 `Usage:`、`--`、`[options]`、`Command usage:` |
| DAS/CFD 控制器 | `DASCFDController.dll`（30 types / 181 methods / 1599 call edges / 60 user strings） | 含 `DASController`，字符串含 `CFDJobName`、`AtlasJobName`、`ElevationJobName`、`SurfacicMesh...`、`Updated from HPC`、`Memory estimation` |
| CFD 服务 | `MTDCFDServices.dll`（68 types / 351 methods / 2576 call edges / 107 user strings） | 含 `MTDCFDExecutionParameters`、`MTDComputationOrography`、`MTDCFDComputationSequenceFactory`、`CfileXmlWriter`、`UrbanCfileXmlWriter` |
| 默认参数 | `PROD_default_parameters.ini` | 明确配置 `DAS_ExePath=BIN\DASSolver_1.2.3.exe`、线程数、迭代数、网格参数、收敛阈值及 HPC runner |
| HPC 入口 | `Cluster_ExePath=%MUPHPCRUNNERPATH%\MUPHPCRunner.exe` | 现有生产路径是 HPC；本地求解器是安装完整性的一部分，不等于生产调度路线 |

结论：软件中已经存在“CLI 框架”“DAS/CFD 控制器”“CFD 服务”“HPC runner”，因此**不是要从零发明宿主**，而是要从现有分层里找准切入点。

---

## 3. 求解器的调用协议：不是简单 `exe args`

### 3.1 原生求解器静态字符串揭示的运行约定

对 `DASSolver_1.2.3.exe` 做字节级静态检索，可见与调用相关的字符串：

- `Usage: %s input_file output_file`：存在某种输入输出文件约定，但上下文可能属于链接进来的工具库，不能断言这是 DAS 主入口的正式 usage。
- `Calculation arguments` / `Calculation parameters` / `Params[0..3]`：求解器会读取并打印参数。
- `file_name    = '%s'`：存在按文件名传入/记录参数的路径。
- `../BIN/calcul_parameter.xml`、`../BIN/NSparameters.xml`：求解器期待 BIN 下的参数 XML。
- `../DATA/licence.txt`、`../DATA/users.xml`、`HL_LICENSEDIR`、`hlrus_license_file.alf`：授权文件/环境线索。
- `cfile/`、`/cfile`、`/site`、`/surfacic_mesh`、`_CFile.xml`、`site_name`、`computation_id`、`computation_points`。
- `..\BIN\stopjob_`、`del ..\BIN\stopjob_`、`STOPJOB_`：通过停止作业文件触发停止。
- `F../BIN/CALCUL_log_out_`、`<log_out type="PROGRESS|WARNING|ERROR|END">`：XML 进度/日志输出。
- `../INFORMATION/INPUTS/`、`../FIELD_FILES/`、`../RESULT_FILES/`：工作目录/相对目录约定。
- `../BIN/write_mesh`、`../BIN/write_surfacic_mesh`、`../BIN/write_input_cells`、`generatefieldinitializationfile`。
- `daslib : licence checking failed`、`mdyn_login, classic feature 0x%x`：求解器内部许可检查。

这些字符串共同指向一个**文件驱动型求解器**：宿主准备目录和输入文件，求解器按相对路径读取参数/站点/CFile/场数据并写日志与结果，而不是靠一条复杂的命令行参数完成全部配置。

### 3.2 托管调度层如何启动外部进程

REA 对 `MTDCFDServices.dll` 的元数据/调用边取证显示：

- 类型包括 `MTDCFDExecutionParameters`、`MTDComputationOrography`、`MTDCFDComputationSequenceFactory`、`MTDCFDElevationBlock`、`MTDCFDBlock<T>`、`MTDSurfacicMesh`、`MTDTopographicMesh`、`CfileXmlWriter`、`UrbanCfileXmlWriter`。
- 字面量包括 `createSurfacicMeshFile()`、`Start MTDComputationOrography`、`Start MTDCFDElevationBlock`、`validation errors before solver execution:`、`Launch `、` [working dir : `、` ]with log `、`STOPJOB_`、`MTD_WRITE_REPLAY_XML`、`calcul_point`。
- 调用边中出现 `RunWorkerAsync`、`System.Diagnostics.Process`、`get_HasExited`、`Kill`、`File.Open`、`Stream.CopyTo`、`FileSystemWatcher`、`MTDThreadSafeFileResolver.ResolveFileAsync`、`MeteodynTasks.Schedulers.TaskRessources`。
- `MTDXmlLogoutServices.ParseLogout` 使用 `DataSet.ReadXml` 读取 XML log；`UpdateOutputsAndReturnProgressionLogsInfo` 把 log 中的 `mesh`、`convergence`、`convergence_step`、`status`、`start_time`、`time_passed` 等回填到 `MTDCFDObject.Outputs`。
- `MTDCFDExecutionParameters..ctor` 依赖 `MeteodynTasks.Schedulers.TaskRessources`，说明执行还带任务资源/调度语义。

这说明 MUP 的宿主行为至少包含：**构建执行参数 → 生成网格/CFile → 启动外部进程 → 文件/进程监控 → 解析 XML log → 回填模型输出**。

### 3.3 `DASCFDController.dll` 说明生产侧更偏作业编排

`DASCFDController.dll` 的 60 个用户字符串包括：

- `DASController`；
- `CFDJobName`、`AtlasJobName`、`AtlasMeshingJobName`、`AtlasMicroCFDJobName`、`ElevationJobName`、`GRDJobName`、`AutoConvergenceJobName`；
- `Memory estimation [{0},{1}] : {2}  (Atlas:{3})`；
- `cfd das {0} ({1:000}{2:0}) Updated from HPC`；
- `time_left`、`mesh`、`convergence`、`convergence_step`、`message`、`status`、`start_time`、`time_passed`。

这进一步证明：MUP 内部的“宿主”不是一个简单 exe wrapper，而是一个作业状态机，尤其 Atlas 场景还涉及多阶段作业。

---

## 4. 三种可行方案评估

### 方案 A：薄宿主直接调用 `DASSolver_1.2.3.exe`

**做法**：自己生成工作目录、参数 XML、CFile、站点/地形/场输入，然后 `ProcessStartInfo` 启动求解器，解析 `CALCUL_log_out_*.xml` 和结果文件。

**优点**：
- 最贴近原生求解器，理论上最少 UI 依赖。
- 可把参数准备和结果回收做成独立、可测试的服务。

**难点/风险**：
- 未找到公开、稳定的完整 CLI 规范；exe 字符串只能证明“文件驱动”，不能证明参数顺序和最小输入集合。
- CFile XML、site、地形、场文件、computation_points 的 schema 需要从 `CfileXmlWriter`/`UrbanCfileXmlWriter` 和真实算例反推。
- 求解器导入 HASP API，许可证 feature 缺失时仍会失败。
- 结果文件、log 状态、收敛/错误语义必须与 MUP 一致，否则自动化完成情况会误判。

**判定**：技术上有可能，但成本高、风险最大；适合作为逆向研究长期目标，不适合作为第一步。

### 方案 B：宿主负责预设置，调用 MUP 现有调度入口

**做法**：宿主/脚本完成 CFD 对象与参数准备（仓库现有 `mup_cfd_import.py` 已走通数据层对象创建），然后通过 MUP 自身的发送/计算流程触发调度；外部只做日志和结果文件观测（仓库现有 `mup_completion.py` / watcher 已实现）。

**优点**：
- 复用 MUP 已验证的输入契约、授权检查、HPC/本地路由、结果文件命名。
- 不需要重建求解器调用协议。
- 与现有自动化资产最匹配：`mup_cfd_import.py` 明确“只建对象，不触发计算，不启动 DASSolver”，并且已复刻参数 blob；`mup_completion.py` 明确 solver 进程只作诊断，不作为完成门条件。

**难点/风险**：
- 仍需解决 UI/数据层触发入口的稳定化，不能依赖脆弱的盲点击。
- 需要 UIA 台账和 flow 已记录的步骤支撑。
- 授权缺失仍会阻断。

**判定**：**当前最推荐**。它把“预设置”做成宿主能力，把“真正求解”留给 MUP，风险最低且可增量验证。

### 方案 C：改写/包装 CLI 程序集 `MTDCLIApplication.dll`

**做法**：基于 `CLIApplication` / `MTDArgumentParser` / `CommandManagerExtensions` 实现一个命令宿主，注册“准备 CFD”“发送 CFD”“等待完成”“回收结果”等命令。

**优点**：
- 界面与自动化解耦，命令语义清晰。
- 可以吸收 `MTDCLIApplication.dll` 的参数解析风格，保持与软件生态一致。

**难点/风险**：
- REA 只证明存在通用 CLI 框架，未发现明确的 CFD 命令定义；不能直接认定“官方已有 CFD CLI”。
- 程序集未强命名、是内部实现细节，版本升级可能破坏兼容性。
- 仍需方案 B 的对象/调度入口作为底层能力。

**判定**：适合作为方案 B 的**外壳**，而不是单独的求解器替代方案。

---

## 5. 推荐的宿主分层

```text
外部宿主 / CLI
  ├─ 1. 参数预设置：方向、稳定度、网格、迭代、线程、地形/场数据引用
  ├─ 2. 对象/输入准备：CFD 对象、参数 blob、CFile/XML、站点与场输入
  ├─ 3. 授权预检：LaunchCFD / HPCAuthorized / MaximumLocalCore / MaxNumberMeshCells
  ├─ 4. 触发执行：优先 MUP 自身调度入口；本地 solver 仅作为受控实验
  ├─ 5. 过程观测：CALCUL_log_out_*.xml、vault 结果文件、Process 诊断
  └─ 6. 结果回收与判定：不把 solver 进程存在与否当硬门条件
```

这套分层与现有仓库事实一致：

- `mup_cfd_import.py`：只建对象、不触发计算、不伪造结果。
- `mup_completion.py`：solver 进程仅进 `diagnostics.solverSeen`，完成判定以 logout/结果家族为准。
- `mup_prod_config.py`：结构化读取 `PROD_default_parameters.ini`，可作为宿主参数模型来源。
- `docs/04-调研与对标/内网MUP发送CFD计算调查说明_20261116.md`：生产路线走 HPC 集群。

---

## 6. 下一步取证优先级

1. **补齐授权事实**：让许可证管理员确认 `LaunchCFD` / HPC feature；没有有效 feature 时，任何宿主方案都无法完成本地计算。
2. **从真实成功算例反向抓输入**：找一个已成功完成的 CFD 算例，收集其工作目录、CFile XML、参数 XML、log XML、结果文件清单；这是复刻输入契约最可靠的证据。
3. **细读 `CfileXmlWriter` / `UrbanCfileXmlWriter`**：用 `inspect_managed_members` 的 method/user-string 分页恢复 XML 元素写入顺序；本文已确认元素集合，但尚未恢复完整 schema。
4. **确认是否存在官方命令入口**：检查 `MUPSmartClient.exe` / `MUPAdminTool64.exe` / `MTDCLIApplication.dll` 的调用关系，判断是否有隐藏命令或反射注册机制；目前只确认通用 CLI 框架，未确认 CFD 子命令。
5. **如果授权修复后做最小冒烟**：用最小网格/少迭代算例，记录 log 中是否出现 `Start MTDComputationOrography`、`Launch ... with log`、`DASSolver`、`validation errors before solver execution`、`STOPJOB_`。
6. **不要把本机 solver 当生产路线**：内网生产继续按 HPC 文档执行；本地宿主只做预备、验证和异常恢复工具。

---

## 7. 判定表

| 问题 | 结论 | 证据 |
|---|---|---|
| 能不能仿照 MUP 做宿主？ | **能，但应做薄宿主/编排宿主，不直接复刻求解器** | MUP 已有 CLI 框架、控制器、服务、配置与结果观测链 |
| 能不能直接调用原生 solver？ | **理论上可能，当前不可直接落地** | 求解器是文件驱动型，CLI 契约未完整恢复；CFile/XML schema 未恢复 |
| 能不能改写 CLI 接口？ | **可以作为外壳，不是求解器替代** | `MTDCLIApplication.dll` 只有通用参数解析框架，未发现 CFD 命令定义 |
| 最大阻塞点是什么？ | **授权 feature 与输入契约，而不是硬件** | HASP API 导入 + `AccessDenied` + XML 文件链 |
| 生产是否应本地算？ | **否** | 既有内网资料证明生产走 HPC，结果落远程 Vault |

---

## 8. 证据引用索引

本仓库：

- `mup_cfd_import.py`
- `mup_completion.py`
- `mup_prod_config.py`
- `docs/04-调研与对标/内网MUP发送CFD计算调查说明_20261116.md`
- `docs/04-调研与对标/本机MUP_CFD求解器与授权门禁_REA取证_20261130.md`

本机静态证据（相对 `<MUP安装目录>`）：

- `BIN\DASSolver_1.2.3.exe`
- `BIN\hasp_windows_x64_mdyn.dll`
- `MTDCLIApplication.dll`
- `DASCFDController.dll`
- `MTDCFDServices.dll`
- `PROD_default_parameters.ini`

> 维护提示：本文不包含真实许可证内容、口令或密钥；后续不要把本机绝对路径或许可内容写入被 git 跟踪的业务代码。
