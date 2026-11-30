# 本机 MUP CFD 求解器与授权门禁 REA 取证（2026-11-30）

> 目的：回答三个问题：本机 MUP 是否带 CFD 计算代码；本机未跑起计算是缺代码、缺加密狗/授权，还是本地硬件不支持；后续应如何验证。
>
> 证据边界：本文用 REA 对**本机已安装**的 MeteodynUniverse 1.10.1.0 程序集和原生 DLL 做静态解析，并结合本机 MUP 日志、Sentinel 服务状态、配置文件做交叉核对。没有执行 MUP 计算、没有篡改许可证、没有绕过授权。REA 的深度 Ghidra 反编译因 Windows native self-test 权限错误未能启用，因此本文不给出求解器函数级伪代码；已取得的 PE 导入表、导出表、托管程序集元数据与字符串都是可复核的静态证据。

---

## 1. 一句话结论

本机 MUP/MeteodynUniverse 安装**包含完整 CFD/DAS 代码与专用求解器**；当前未跑起计算的主因是**本机 HASP/Sentinel 有效许可会话或 feature 不可用**，不是缺计算代码。现有证据不足以说本地硬件“一定支持”任何具体 CFD 算例，但 12 逻辑处理器、约 12 GB 可用内存和默认 1 线程配置并不显示明显的硬门槛；而且既有内网资料证明生产环境走 HPC 集群，不是靠客户端本地算力。

---

## 2. 调查对象与关键路径

| 类别 | 路径 | 说明 |
|---|---|---|
| MUP 安装目录 | 注册表定位到的本机安装目录（相对下文写作 `<MUP安装目录>`） | 注册表显示 MeteodynUniverse 64 v1.10.1.0 |
| 原生求解器 | `<MUP安装目录>\BIN\DASSolver_1.2.3.exe` | 3,647,488 字节，PE32+ x64，SHA-256 `a5f6912a565de97af58a0535d58e91f75215ecaa375afaa5865665773feb222c` |
| 许可 DLL | `<MUP安装目录>\BIN\hasp_windows_x64_mdyn.dll` | 4,689,408 字节，SHA-256 `70dd747ccb4b6982fc9176c2344439268c036fa14e59915c3cf89412f489b8b6` |
| CFD 服务程序集 | `<MUP安装目录>\MTDCFDServices.dll` | 96,256 字节，MVID `c8ee8961-8bac-45c7-ae3e-6233e47b0381` |
| 许可模型 | `MTDLicenceModel.dll` / `MUPLicenceModel.dll` / `MUPModuleLicense.dll` | 授权状态、key、feature、许可 UI |
| 默认参数 | `<MUP安装目录>\PROD_default_parameters.ini` | 求解器路径、线程数、HPC 模式、本地核数上限 |
| 本机运行日志 | MUP 公共日志目录下的 `MUPSmartClient.log*` | 授权失败、模块加载、CFD 结果页异常 |

---

## 3. REA 静态取证结果

### 3.1 求解器本体存在，而且是原生 x64 计算程序

REA `inspect_managed_artifact` 对 `DASSolver_1.2.3.exe` 的结论：**not-managed**，PE 无 CLI data directory，machine `0x8664`，PE32+，architecture `x86_64`。这说明它是原生程序，不是一段缺失的托管壳。

REA `inspect_native_exports` 显示该 EXE 无导出表；这对独立可执行程序是正常现象，不等于无代码。

补充 REA `inspect_pe_certificates`：该文件没有 `IMAGE_DIRECTORY_ENTRY_SECURITY` 证书表；该观察只能说明这一 PE 目录不存在，不能证明不存在目录签名、编录签名或覆盖签名，也不能据此判断软件真伪。

补充 REA `inspect_pe_load_config`：存在 312 字节 load config，`GuardFlags=0x100`，标记为 `IMAGE_GUARD_CF_INSTRUMENTED`；有 security cookie 与 CFG check/dispatch 指针，但没有 TLS callback，CFG function table 计数为 0。该结果说明这是常规原生 Windows 构建，未揭示专门的 CFD 启动自检或硬件门槛。

补充 REA `inspect_pe_resources`：资源树完整，只有 RT_STRING（语言 1033/1036）两项，无图标组或其他自定义资源；同样没有发现本地 CFD 计算的硬件门禁资源。

`PROD_default_parameters.ini` 明确配置：

- `DAS_ExePath=BIN\DASSolver_1.2.3.exe`（第 81 行）
- `DAS_NumberThreads=1`（第 75 行）
- `MUPApplication_MaximumCoreAllowedForLocalExecution=64`（第 46 行）
- `NSParameters_usedSpaceDisk4Computation=300`（第 138 行）
- `Cluster_ConnectionMode=LOCAL`（第 195 行）
- `Cluster_ExePath=%MUPHPCRUNNERPATH%\MUPHPCRunner.exe`（第 213 行）

因此“没有计算代码”的假设被直接排除。

### 3.2 求解器导入 HASP 与 Intel OpenMP

REA `inspect_pe_imports` 对 `DASSolver_1.2.3.exe` 的完整导入表显示 4 个 DLL：

- `hasp_windows_x64_mdyn.dll`
- `libiomp5md.dll`
- `KERNEL32.dll`
- `imagehlp.dll`

其中 HASP 按序号导入 6 个函数：22、17、14、15、23、5。对 `hasp_windows_x64_mdyn.dll` 再做 REA 导出表解析，77 个导出中相关序号是：

| 序号 | 导出名 | 含义判断 |
|---:|---|---|
| 5 | `hasp_get_rtc` | 读实时时钟/时间相关 |
| 14 | `hasp_logout` | 退出许可会话 |
| 15 | `hasp_read` | 读许可内存/特征数据 |
| 17 | `hasp_write` | 写许可内存（会话/状态相关） |
| 22 | `hasp_get_info` | 查询许可信息 |
| 23 | `hasp_login_scope` | 按作用域登录许可 |

这不是“可选附带 DLL”；求解器导入表证明其启动/运行路径会直接接触 HASP/Sentinel 许可 API。导入 `libiomp5md.dll` 则符合做数值计算的原生求解器形态。

### 3.3 CFD 业务调度代码存在

REA `inspect_managed_members` 对 `MTDCFDServices.dll` 的元数据统计：

- 68 types、203 fields、351 methods、642 member refs
- 2,576 call edges、815 field accesses、107 user strings

REA 抽取到的关键字面量包括：

- `mesh`、`convergence`、`convergence_step`
- `createSurfacicMeshFile() :`
- `MTDComputationOrography.Execute as return false`
- `Resolve of OrographyData`
- `validation errors before solver execution:`
- `Launch `、`[working dir : `、` ]with log `
- `STOPJOB_`、`MTD_WRITE_REPLAY_XML`
- `calcul_point`、`XMIN/YMIN/XMAX/YMAX/Step/Height`
- `MTDBusinessLogic_Error_NotEnoughMemory`
- `MTDBusinessLogic_Error_OroOperatorInitFail`

这构成“前处理 → 输入文件 → 求解器启动 → 收敛/日志 → 结果对象”的完整业务链。

### 3.4 许可代码明确区分本地狗、网络狗、CFD、HPC 与核数

REA 对 `MTDLicenceModel.dll` 抽取到的字面量：

- `networkDongleNotConnected`、`dongleNotConnected`
- `Licence expiree`
- `HASP-HL`、`HASP-SL`、`HASP-SL-AdminMode`
- `A session could not be opened for feature {0}: {1}`
- `No valid key found for local Licence Manager {0}: {1}`
- `Found key {0}`、`Return temporary licence`

REA 对 `MUPLicenceModel.dll` 抽取到：

- `licence`、`licence_manager`、`localhost`
- `MUPLicenceOptions_Error_FailedToReadLicence`
- `MUPLicenceOptions_Error_NoGeoLicence`

REA 对 `MUPModuleLicense.dll` 抽取到许可证 UI 字段：

- `MUPLicenceDetailViewModel_CFD`
- `MUPLicenceDetailViewModel_LaunchCFD`
- `MUPLicenceDetailViewModel_HPCAuthorized`
- `MUPLicenceDetailViewModel_MaximumLocalCore`
- `MUPLicenceDetailViewModel_MaxNumberMeshCells`
- `MUPModuleDAS_Subtitle_LaunchCFD`
- `MUPLicenceDetailViewModel_Message_DongleDisconnected`
- `MUPLicenceDetailViewModel_Message_LicenseDisconnected`

结论：CFD 启动、HPC 授权、最大本地核数、最大网格数都是许可证里的显式 feature。授权不是“应用能不能打开”的一刀切开关，而是多个 feature 的组合。

---

## 4. 本机运行态证据

### 4.1 Sentinel 服务在跑，但 MUP 取不到有效 key

本机服务：

- `hasplms` / `Sentinel LDK License Manager`：Running、Automatic
- `hasplmv` 进程：存在

但当前 MUP 公共日志目录中的 `MUPSmartClient.log` 第 23 行起持续出现：

```text
WARN ... MTDLicenceController [1] No valid key found for local Licence Manager localhost: AccessDenied
```

历史日志从 2026-10-30 到 2026-11-30 几乎每天都有同类记录。注意措辞是 **`No valid key found` + 错误码 `AccessDenied`**，不是 `networkDongleNotConnected` 或 `dongleNotConnected`。因此更精确的判断是：

- Sentinel 许可管理器服务已安装并运行；
- MUP 确实向 `localhost` 本地许可管理器发起了查询；
- 本地许可管理器或 license 存储中没有能被 MUP 接受的有效 feature/会话，或者对该 feature 的访问被拒；
- 不能仅凭服务 Running 推断“加密狗授权可用”。

本机还存在多份 `DATA\licence.txt`，内容短且呈编码/混淆形态，例如：

```text
=(/.=}*#
(((^)}./()(&^%.@=-)))/..)&((
```

这些文件是 MUP 业务数据目录内的许可状态文件，不等同于 Sentinel HASP 的实际 license。本文没有尝试解码或篡改。

### 4.2 未见求解器被真正启动的日志

对所有 `MUPSmartClient.log*` 搜索以下关键字均为 0 命中：

- `Launch `
- `DASSolver`
- `MTDComputationOrography`
- `calcul_point`
- `MTD_WRITE_REPLAY_XML`
- `validation errors before solver execution`
- `ComputationModel failed`

这说明在本机已有日志范围内，**没有看到 DASSolver 启动链真正执行**。因此无法用本机日志证明求解器数值计算已跑通，也无法据此评价硬件算力。

### 4.3 11-07 的 CFD 结果页异常不是求解器失败

`MUPSmartClient.log.2026-11-07:260` 有：

```text
ERROR ... MTDWpfApplication [1] Unhandled error
System.NullReferenceException: Object reference not set to an instance of an object.
   at MTD.WRAAnalysis.Wpf.ViewModels.MTDWRAAnalysisCFDResultsViewModel...GetCdfObjects...
   at ...RefreshStabilityColumn(...)
   at ...RefreshAll(...)
```

这是 CFD 结果页刷新时的空引用异常，发生在 UI ViewModel，不是 `DASSolver` 启动失败或许可证异常。它可能是无有效 CFD 结果对象时打开结果页导致，但本文不把它和授权失败强行因果绑定。

### 4.4 本地硬件只做粗判

本机可观测值：

- `NUMBER_OF_PROCESSORS=12`
- `PROCESSOR_IDENTIFIER=Intel64 Family 6 Model 165 Stepping 3, GenuineIntel`
- 性能计数器 `\Memory\Available MBytes` 当时约 `12354 MB`

结合 `DAS_NumberThreads=1` 与 `MUPApplication_MaximumCoreAllowedForLocalExecution=64`，本机配置不像“因 CPU/内存下限而完全不能启动”的场景。但没有实跑算例，不能承诺某个网格规模的收敛时间或内存需求。

---

## 5. 与既有内网结论的关系

既有文档 `docs/04-调研与对标/内网MUP发送CFD计算调查说明_20261116.md` 已得出：内网客户端走 HPC 集群架构，客户端 `BIN/` 为空，计算结果落在远程 Vault；生产库中有大量 `ExecutionStatus=2` 的 CFD 对象，说明计算确实发生过，但发生在别处。

本次本机取证补充的是另一条线：

- **本机安装包本身带求解器与 CFD 业务代码**；
- 但本机许可查询失败，且日志中没有求解器启动记录；
- 即使本机授权修好，`PROD_default_parameters.ini` 的默认 `Cluster_ConnectionMode=LOCAL` 只说明“本机配置”，不代表生产客户端应本地算；内网生产的正确路线仍按既有 HPC 文档执行。

所以不要把“本机有 DASSolver”误读成“生产应该本地跑 CFD”。正确理解是：**本地代码可用于逆向取证与恢复流程；生产算力与授权归 HPC/许可证管理员管**。

---

## 6. 判定表

| 假设 | 证据 | 判定 |
|---|---|---|
| MUP 缺少 CFD 计算代码 | 发现 `DASSolver_1.2.3.exe`、`MTDCFDServices.dll`、完整 CFD 字符串链 | **排除** |
| 缺的是 HASP/加密狗/许可 feature | Sentinel 服务 Running 但 `No valid key found ... AccessDenied`；求解器导入 HASP API；许可证 UI 有 LaunchCFD/HPCAuthorized | **当前最可能，且已被日志直接支持** |
| 本地硬件配置不支持 CFD | 12 逻辑处理器、约 12 GB 可用内存、默认 1 线程；无实跑日志 | **不能证实**；不像主因 |
| 11-07 CFD 结果页 NRE 证明求解器坏了 | 栈在 `MTDWRAAnalysisCFDResultsViewModel`，不是 solver | **否** |
| 生产客户端应改成本地 DASSolver 计算 | 既有内网资料证明生产走 HPC、结果落远程 Vault | **否** |

---

## 7. 后续验证顺序

1. **先问许可管理员**：本机 `localhost` 许可管理器应提供哪些 feature？至少核对 `LaunchCFD`、HPC 授权、最大本地核数、最大网格数。不要先改硬件或代码。
2. **修复本机许可后做一次 UI 冒烟**：打开 MUP 许可证页面，确认 CFD / LaunchCFD / HPCAuthorized 不再是未授权状态；日志中不再持续出现 `AccessDenied`。
3. **再做最小本地求解器冒烟**：跑一个最小 DAS/CFD 算例；检查日志是否出现 `Launch ... with log`、`DASSolver`、`validation errors before solver execution`、`STOPJOB_` 等。只有出现这些才算进入求解器执行链。
4. **若求解器加载失败**：检查 `libiomp5md.dll` 是否在求解器可解析路径中。当前这是次要风险，不是已证实的失败点。
5. **若求解器启动但失败**：再记录错误码、内存峰值、网格数、线程数，届时才能评价硬件能力。
6. **内网生产**：继续按既有 `内网MUP发送CFD` 系列文档走 HPC 路线；不要用本机求解器替代生产路径。

---

## 8. REA 工具链限制（供后续复现）

本次 REA MCP 的目标无关工具可用，完成：

- `inspect_managed_artifact`
- `inspect_managed_members` / `inspect_analysis_view` 的 managed-members 分页
- `inspect_native_exports` / native-exports 分页
- `inspect_pe_imports`

但 Ghidra 深度 provider 不可用。CLI `rea doctor` 给出明确原因：

```text
ghidra-java ok=false
detail: <REA_JAVA_EXE>:
        REA Windows native self-test failed:
        Open Windows path component failed [<用户主目录>] (Win32 5): 拒绝访问。
```

REA 自身对此的 remediation 是检查进程临时目录、文件系统、DACL、Job Object 与 cleanup 权限；**重装 Ghidra/Java 不能修复这个 self-test**。因此后续若要函数级反编译求解器，需要在权限正常的会话中重启 REA/MCP，或由管理员修正 `<用户主目录>` 相关路径的访问权限。本文没有为此修改系统权限。

---

## 9. 证据引用索引

仓库内相关文档：

- `docs/04-调研与对标/内网MUP发送CFD计算调查说明_20261116.md`
- `docs/04-调研与对标/内网MUP发送CFD_下一步执行单_20261119.md`
- `docs/04-调研与对标/内网MUP发送CFD_核数与页面参数_20261120.md`
- `docs/04-调研与对标/CFD对象自建_逆向取证与落地_20261127.md`

本机现场证据：

- `<MUP安装目录>\PROD_default_parameters.ini`
- `<MUP安装目录>\BIN\DASSolver_1.2.3.exe`
- `<MUP安装目录>\BIN\hasp_windows_x64_mdyn.dll`
- `<MUP安装目录>\MTDCFDServices.dll`
- `<MUP安装目录>\MTDLicenceModel.dll`
- `<MUP安装目录>\MUPLicenceModel.dll`
- `<MUP安装目录>\MUPModuleLicense.dll`
- `MUP公共日志目录\MUPSmartClient.log*`

> 维护提示：本文记录的是本机安装的静态事实和日志事实，不含 API Key、口令或真实许可证内容；后续不要把这些本机绝对路径或许可内容写入被 git 跟踪的业务代码。
