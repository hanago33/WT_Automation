# MUP CFD 参数快照到求解器输入映射：REA 深挖（2026-12-01）

> 目标：为“宿主预设置 + 调用 MUP 原生求解器/调度器”补上参数落点证据，说明 40 个 `DAS_*` + 77 个 `NSParameters_*` 参数快照如何进入求解器输入，以及真实 `DASSolver_1.2.3.exe` 启动命令的可恢复形态。  
> 边界：只读静态分析；不启动 MUP/CFD、不访问 HPC、不改授权、不绕过 HASP/Sentinel。文中不写真实口令、连接串、许可证内容、客户数据或本机绝对路径；统一用 `<MUP安装目录>`、`<日志目录>`、`<工作目录>` 等占位符。REA 返回的 `{{SECRET_*}}` 原样保留。

> 敏感字段说明：本文出现的 `ClusterPwd` / `set_Password` 是 HPC 作业参数对象的**字段/属性名**，不是凭据值；未记录任何真实用户名、口令、连接串或令牌。

---

## 1. 结论摘要

1. **参数快照不是直接逐键拼成 `DASSolver` 命令行。** 仓库侧已证实 `Parameters_PersistedParameters` 是两段 .NET BinaryFormatter 流，包含 40 个 `DAS_*` 键和 77 个 `NSParameters_*` 键；但 REA 对 `DASCFDServices.dll` 的序列工厂显示，参数在创建作业块时主要通过 `DAS.CFD.Model.DASCFDObject.Parameters` 对象传递，而不是逐键生成 argv。
2. **序列工厂是参数到执行块的装配点。** `DAS.Computation.Services.Execution.DASCFDComputationSequenceFactory` 命中 14 个方法、335 条调用边、5 个用户字符串；关键方法包括 `getPreCFDComputationBlock`、`getCFDGRDComputationBlock`、`getCFDComputationBlock`、`GetCFDACComputationBlock`、`GetAcParamFromUsersParameter`、多个 `get*HPCComputationBlock`。
3. **宿主直接调用 `DASSolver` 仍缺完整契约。** 历史日志能恢复部分 argv，但只有 4-5 个位置可见；求解器主要依赖工作目录文件族（`calcul_parameter.xml`、`NSparameters.xml`、`cfile/`、`FIELD_FILES/`、`RESULT_FILES/` 等），不是标准 CLI。
4. **真实启动参数只恢复部分。** 日志样例脱敏后为：`DASSolver_1.2.3.exe "1" "0" "<field-init-token> XYGRID_0452.grd" "1" "NO…"`。第三参数包含场初始化 token 与网格文件名；第 5 参数为 `"NO…"`，末尾被历史文档省略，不能据此定义完整语义。
5. **`DAS_ExePath` 不是由序列工厂直接读出。** 在 `DASCFDComputationSequenceFactory` 的调用边中未观察到 `get_DAS_ExePath`；HPC 路径读取的是 `MTDUserParametersHPC.ExePath` 并写入 `MTDHPCComputationBlockParameters.ExePath`。这与既有结论一致：HPC 模式下本地 ini 的 `DAS_ExePath=BIN\DASSolver_1.2.3.exe` 不能当作最终集群 exe 路径。
6. **已能确认若干参数被序列工厂直接消费。** 包括 `NumberThreads`、`InitialResolutionHorizontal`、`InitialResolutionVertical`、`NSParameters.Falsdt`、`NSParameters.Falsdtk`、`NumberIterations`、`NSParameters.NutMin`、`MTDCFDObject.Direction`、`MTDCFDObject.Stability`，以及自动收敛参数族 `Step/HResolution/VResolution/Iteration/Falsdt/NutMin/Stability`。
7. **自动收敛参数有硬编码查找表。** `GetAcParamFromUsersParameter` 使用 `Split('|')` 与 `Single.Parse`，并根据稳定性/分辨率组合构造 `DASAutoConvergenceParameters` 列表；`DASCFDComputationSequenceFactory..cctor` 中可见大量 `ldc.r8/ldc.r4/ldc.i4` 常量组合。语义可推断为“按参数表查找自动收敛候选”，但完整表项含义仍需真实参数表或函数级反编译确认。
8. **参数进入两级资源约束。** `DAS_NumberThreads` 对应 `DASCFDParameters.NumberThreads`，序列工厂将其写入 `MeteodynTasks.Schedulers.TaskRessources.NumberOfCores`；内存则通过 `TaskRessources.Memory` 设置为固定量或由更高层传入。这说明参数快照中既有物理求解参数，也有调度资源参数。
9. **HPC 路径额外装配作业元数据。** `getPreCFDHPCComputationBlock` / `getCFDHPCComputationBlock` / `getCFDGRDHPCComputationBlock` 读取 `ClusterHeadNodeName`、`ClusterLogin`、`ClusterPwd`、`JobTemplate`、`ExePath`、`Id`、`Case.Parent.Name`，并写入 `HeadNode/Login/Password/JobTemplate/ExePath/ComputationUnitId/SiteName/HPCJobLink/AdditionalInformation/ExecutionParameters`。本记录只列字段名，不记录任何真实凭据值。
10. **完成与结果回收仍不由 argv 决定。** 现有宿主/完成门证据已经表明：完成判定应继续以控制器 `FinalStatus` 优先，并用 logout 与结果文件族做双门；此次参数映射没有推翻这一点。

---

## 2. REA 取证范围

### 2.1 `MTDCFDServices.dll`

- SHA-256：`3d6a2ec7357f216aa2695cd8a2b1ea8fb88129c1303d5a2bcf586700d72209de`
- MVID：`c8ee8961-8bac-45c7-ae3e-6233e47b0381`
- 定向类型：
  - `MTD.Computation.Services.MTDCFDExecutionParameters`
  - `MTD.Computation.Services.MTDComputationOrography`
- 命中：2 类型、8 字段、19 方法、60 调用边、1 用户字符串。
- `MTDCFDExecutionParameters` 7 个 backing field：
  - `Case`
  - `CFDObject`
  - `CfdComputationId`
  - `ProIDService`
  - `DRFile`
  - `DefaultOrography`
  - `ParametersSite`
- 结论：这个类型更像“执行上下文/输入对象”，不是 117 键参数字典容器；定向用户字符串只有 `Error on orography computation : `。

### 2.2 `DASCFDServices.dll`

- SHA-256：`a06c362476edbd36092729b576d5eb75c6cdf4f037a5ba74ec71ecd13968288c`
- MVID：`8776e5cc-e387-495c-bbf8-6b29623eb10e`
- 定向类型：`DAS.Computation.Services.Execution.DASCFDComputationSequenceFactory`
- 命中：1 类型、1 字段、14 方法、335 调用边、32 字段访问、5 用户字符串。
- 用户字符串：
  - `{0}|{1}`
  - `{0:000}{1}`
  - `{0}|{1}||{2}|{3}`
  - `{0}|{1}|{2}`
  - `000`
- 这些字符串更像方向/稳定度/作业号/编号拼接与自动收敛参数表格式，不是 XML 元素名。

---

## 3. 真实求解器启动命令：脱敏后的可恢复形态

来源：`docs/04-调研与对标/内网MUP发送CFD_澄清回复_20261118.md` §27.1、`docs/04-调研与对标/内网MUP发送CFD_第十二轮执行单_20261119.md` §3。

脱敏后的日志片段：

```text
15:28:49.829 [10] Launch <集群 runner 目录>\BIN\DASSolver_1.2.3.exe
                  "1" "0" "<field-init-token> XYGRID_0452.grd" "1" "NO…"
15:28:50.110 [8]  WARN <工作目录>\BIN\CALCUL_log_out_1.xml 正由另一进程使用
```

### 3.1 argv 表

| 序号 | 观察值 | 语义判定 | 证据等级 | 说明 |
|---:|---|---|---|---|
| argv[0] | `<集群 runner 目录>\BIN\DASSolver_1.2.3.exe` | 求解器可执行文件路径 | 已证实 | 来自真实集群日志；路径已脱敏。 |
| argv[1] | `"1"` | 未知，可能为运行模式/阶段标志 | 强推断 | 只能确认这是一个数值开关；不能断言具体枚举。 |
| argv[2] | `"0"` | 未知，可能为局部/调试标志 | 强推断 | 同上。 |
| argv[3] | `"<field-init-token> XYGRID_0452.grd"` | 场初始化 token + 网格文件名组合 | 已证实部分 | token 与 `.grd` 文件名在同一参数中；token 可能是 GUID 类标识。 |
| argv[4] | `"1"` | 未知，可能为启用标志 | 强推断 | 历史文档未提供完整枚举。 |
| argv[5] | `"NO…"` | 以 `NO` 开头的字符串开关 | 未知 | 原文被省略，不能恢复完整值或含义。 |

### 3.2 对工作目录文件族的依赖

既有 REA 字符串证据显示 `DASSolver_1.2.3.exe` 至少依赖：

- `../BIN/calcul_parameter.xml`
- `../BIN/NSparameters.xml`
- `../INFORMATION/INPUTS/*`
- `cfile/`、`/site`、`/surfacic_mesh`
- `../FIELD_FILES/`
- `../RESULT_FILES/`
- `F../BIN/CALCUL_log_out_`
- `..\BIN\stopjob_`

因此命令行参数不是完整输入契约；工作目录准备与文件递归复制同样是求解器调用的必要组成部分。

---

## 4. 参数快照到执行块的映射表

证据等级定义：

- **已证实**：REA 调用边或仓库实测直接观察到。
- **强推断**：REA 类型/属性名 + 既有键名高度一致，但没有看到逐键写入 XML 的指令链。
- **未知**：需要真实算例 XML、函数级反编译或运行日志才能确认。

| 参数键/对象属性 | 写入阶段 | 目标文件/argv/对象 | 证据等级 | 备注 |
|---|---|---|---|---|
| `DAS_NumberThreads` / `DASCFDParameters.NumberThreads` | `getCFDComputationBlock`、`GetCFDACComputationBlock` | `TaskRessources.NumberOfCores` | 已证实 | 明确看到 `get_NumberThreads` → `set_NumberOfCores`。 |
| `DAS_InitialResolution_Horizontal` / `get_InitialResolutionHorizontal` | `GetCFDACComputationBlock` | `DASAutoConvergenceParameters.HResolution` 候选 | 已证实 | 调用边明确读取。 |
| `DAS_InitialResolution_Vertical` / `get_InitialResolutionVertical` | `GetCFDACComputationBlock` | `DASAutoConvergenceParameters.VResolution` 候选 | 已证实 | 调用边明确读取。 |
| `DAS_NumberIterations` / `get_NumberIterations` | `GetCFDACComputationBlock` | `DASAutoConvergenceParameters.Iteration` | 已证实 | 调用边明确读取。 |
| `NSParameters_Falsdt` / `get_Falsdt` | `GetCFDACComputationBlock` | `DASAutoConvergenceParameters.Falsdt` | 已证实 | 调用边明确读取。 |
| `NSParameters_Falsdtk` / `get_Falsdtk` | `GetCFDACComputationBlock` | `DASAutoConvergenceParameters.Falsdt` 候选 | 已证实 | 调用边明确读取。 |
| `NSParameters_NutMin` / `get_NutMin` | `GetCFDACComputationBlock` | `DASAutoConvergenceParameters.NutMin` | 已证实 | 调用边明确读取。 |
| `MTDCFDObject.Direction` | HPC GRD 块装配 | `AdditionalInformation`、`HPCJobLink`、名称拼接 | 已证实 | REA 调用边有 `get_Direction` 与 `Concat/Format`。 |
| `MTDCFDObject.Stability` | `GetCFDACComputationBlock`、HPC GRD 块 | 自动收敛查找与 `AdditionalInformation` | 已证实 | REA 调用边有 `get_Stability`。 |
| `DAS_ExePath` | 本地/HPC 求解器路径 | `calcul_parameter.xml` / HPC `ExePath` | 强推断（角色）、未知（逐键落点） | 序列工厂未直接读取该键；HPC 路径读 `MTDUserParametersHPC.ExePath`。 |
| 40 个 `DAS_*` 其余键 | 参数对象/文件准备 | `calcul_parameter.xml` / 执行块 | 强推断 | 键集为实测快照；逐节点映射未恢复。 |
| 77 个 `NSParameters_*` 其余键 | 参数对象/文件准备 | `NSparameters.xml` / 执行块 | 强推断 | 同上；仅少数键有直接调用边。 |
| `DAS_MesoMicroCouplingMode` | 对象创建 | 快照字段与站点中尺度数据 | 已证实（仓库侧） | `mup_cfd_import.py` 已复刻；未在本轮 REA 中看到 XML 写入点。 |
| `NSParameters_rlat` | 站点反算 | 快照字段 | 已证实（仓库侧） | `mup_cfd_import.py` 已从站点 WKT 反算；未恢复求解器 XML 节点。 |
| 自动收敛整张查找表 | `.cctor` | `List<DASAutoConvergenceParameters>` | 已证实存在、未知具体语义 | 需要反编译每条记录的字段含义。 |

---

## 5. 参数进入作业块的调用链

### 5.1 本地 CFD 非 GRD 路径

```text
DASCFDComputationSequenceFactory.getCFDComputationBlock(...)
  -> DASCFDExecutionParameters..ctor
  -> set_CFDObject(DASCFDObject)
  -> set_Case(...)
  -> set_CfdComputationId(...)
  -> set_ParametersSite(...)
  -> set_ProIDService(...)
  -> DASCFDObject.get_Parameters()
  -> DASCFDParameters.get_NumberThreads()
  -> TaskRessources.set_NumberOfCores(...)
  -> getCFDComputationBlock(...)  // 装配 DASPreCFDBlock + DASCFDMeshBlock + DASCFDBlock + DASPostCFDBlock
  -> BlockExecutor.SubmitBlock(...)
```

这条链的关键含义：**参数对象先被塞进执行上下文，资源参数被抽出来设置调度约束，真正的输入文件由后续执行块/服务写。**

### 5.2 自动收敛路径

```text
GetCFDACComputationBlock(...)
  -> DASCFDObject.get_Parameters()
  -> get_InitialResolutionHorizontal / get_InitialResolutionVertical
  -> DASCFDParameters.get_NSParameters()
  -> get_Falsdt / get_Falsdtk / get_NutMin
  -> GetAcParamFromUsersParameter(...)
  -> DASAutoConvergenceParameters { Step, HResolution, VResolution, Iteration, Falsdt, NutMin, Stability }
  -> DASCFDExecutionParameters.set_AutoConvergenceParameters(...)
  -> DASPreCFDBlock + DASACCFDMeshBlock + GetDASCFDBlock + DASACPostCFDBlock + DASAutoConvergenceBlock + DASPostACBlock
```

### 5.3 HPC 路径

```text
getPreCFDHPCComputationBlock / getCFDHPCComputationBlock / getCFDGRDHPCComputationBlock
  -> MTDUserParametersHPC.get_ClusterHeadNodeName / get_ClusterLogin / get_ClusterPwd / get_JobTemplate / get_ExePath
  -> MTDHPCComputationBlockParameters.set_HeadNode / Login / Password / JobTemplate / ExePath
  -> MTDHPCComputationBlockParameters.set_SiteName / ComputationUnitId / HPCJobLink / AdditionalInformation / ExecutionParameters
  -> BlockExecutor.SubmitBlock(...)
```

这里没有证据表明 `DAS_ExePath` 被直接映射为 HPC `ExePath`；相反，HPC 使用用户 HPC 参数中的 `ExePath`。这解释了历史文档中“本地 ini 路径不生效”的观察。

---

## 6. 对宿主设计的影响

### 6.1 不建议把 117 键直接拼成 CLI

当前证据更支持：

```text
宿主准备参数快照 / DASCFDObject
  -> 交给 MUP 自身序列工厂或调度入口
  -> 执行块写工作目录文件
  -> MUP 控制器启动原生求解器
```

而不是：

```text
宿主读取 117 键
  -> 自己生成 calcul_parameter.xml / NSparameters.xml
  -> 自己拼 DASSolver argv
```

后者的主要风险：

- 缺 argv[5] 之后的完整开关；
- 缺参数键到 XML 节点的逐项映射；
- 缺场初始化 token、网格文件、site/cfile、结果目录之间的完整契约；
- 仍需要有效授权；
- 任何 MUP 版本变动都可能导致输入格式漂移。

### 6.2 自主 CFD 宿主可借鉴的分层

```text
ParameterSnapshot
  -> ExecutionContext (Case, CFDObject, CfdComputationId, Site, ProIDService)
  -> ResourcePolicy (NumberOfCores, Memory)
  -> BlockSequence (PreCFD, Mesh, CFD, PostCFD, AutoConvergence)
  -> SolverInvocation (exe, argv, workdir)
  -> Monitor (logout + result families + controller status)
```

重点是把“参数对象”和“执行上下文”分层，不要把两者混成一个字典；这与 MUP 的 REA 结构一致。

### 6.3 当前自动化可直接采用的最小改进

1. 继续用 `mup_cfd_import.py` 生成 40+77 键快照，但不要把它当作 callable solver CLI 输入。
2. 宿主侧把 `NumberThreads` 单独暴露为调度资源，而不是只当求解参数。
3. 把 `Direction/Stability` 作为作业名、`AdditionalInformation`、自动收敛查找表的一级键。
4. 对 `DAS_ExePath` 和 HPC `ExePath` 分开校验：本地路径不能外推到集群。
5. 记录 argv 观测时至少保留字段序号与脱敏 token，便于后续建立版本化调用契约。

---

## 7. 仍未解问题

1. 完整 argv[5] 及后续参数：历史文档省略了 `"NO…"` 之后的文本。
2. `argv[1]`、`argv[2]`、`argv[4]` 的枚举语义。
3. 40+77 键到 `calcul_parameter.xml` / `NSparameters.xml` 的逐节点映射。
4. 自动收敛查找表每条记录的完整语义。
5. `DAS_ExePath` 在本地非 HPC 路径中是否、何时、由哪个类型读出并写入执行参数。
6. 真实成功算例工作目录快照：需要成功算例的 CFile XML、参数 XML、logout XML、结果清单与启动命令同批留存。

---

## 8. 证据索引

- `docs/04-调研与对标/内网MUP发送CFD_澄清回复_20261118.md`（§27.1、§27.2）
- `docs/04-调研与对标/内网MUP发送CFD_第十二轮执行单_20261119.md`（§3）
- `docs/04-调研与对标/MUP_CFD输入输出协议_REA深挖_20261201.md`
- `docs/04-调研与对标/MUP_CFD薄宿主原型与真实下发链_证据复核_20261201.md`
- `mup_cfd_import.py`
- `<MUP安装目录>\MTDCFDServices.dll`
- `<MUP安装目录>\DASCFDServices.dll`

