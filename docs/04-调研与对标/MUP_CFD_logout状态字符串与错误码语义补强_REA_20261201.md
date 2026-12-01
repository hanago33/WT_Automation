# MUP CFD logout 状态字符串与错误码语义补强（REA，2026-12-01）

> 目标：在既有《MUP_CFD状态与错误码字典》基础上，进一步用 REA 方法级证据确认 logout 字段解析、`status` 字符串映射入口、错误码资源键与 `DASPostCFDBlock.checkLogout` 的分支结构。  
> 边界：仅做只读静态分析；不启动 MUP/CFD，不访问 HPC，不修改授权，不绕过 HASP/Sentinel。文中不写真实口令、连接串、许可证内容、客户数据或本机绝对路径；统一使用 `<MUP安装目录>`。REA 返回的 `{{SECRET_*}}` 原样保留。

---

## 1. 结论摘要

1. `MTDXmlLogoutServices.UpdateOutputsAndReturnProgressionLogsInfo` 的 CIL 锚点完整确认 7 个直接字段按 `mesh → convergence → message → convergence_step → status → start_time → time_passed` 的顺序被读取；`status` 的分支是“字典含键时 `Enum.Parse`，否则默认 0”，但**本次定向 user_strings 未出现枚举名字符串**，因此仍不能把具体 logout `status` 文本逐一映射到 `ComputationStatus` 数值。
2. `GetNewProgression` 通过共享委托/`FirstOrDefault` 从字典取进度项，再 `Int32.TryParse`；`percent` 仍属于间接字段，不是 `MTDXmlLogoutServices` 的直接 `ldstr`。
3. `DASCFDErrorServices` 的 `GetErrorCodeFromString` / `GetInformationFromString` 已确认解析三类模式：四位数字 `^[0-9]{4}$`、HPC 形式 `^[HPC0-9]{4,5}[#]`、以及竖线包围数字 `[|][0-9]*[|]`，并用 `'|'` / `#` / 空格等字符做切分、Trim、拼接。这说明错误码资源键可由“错误码 + 附加信息”组成。
4. `DAS.CFD.Services.I18n.Translations` 完整恢复 28 个资源键名，明确包括 `DASCFDService_Error_0000/0001/1000/1001/2003/2020/2025/ComputeError/HPC01/HPC02/NoResultAvailable`、`DASPostCFDBlock_Error_CalculExeFinishAbnormaly*` 系列、`DASPostCFDBlock_Error_InitializationFieldFileNotFound`、`DASPreCFDBlock_Error_ErrorOnOrographyAndorRoughnessProcessing` 等。此前“`2003`/`2025` 完整资源键未恢复”的状态已被修正。
5. `DASPostCFDBlock.checkLogout` 的 CIL 显示：读取 logout 字典中的 `message`，Trim 后按顺序与三个字面量比较；结合对应分支调用的资源 getter，可以确认：
   - `2020` → `get_DASPostCFDBlock_Error_CalculExeFinishAbnormalyLicenceError`；
   - `2003` → `get_DASPostCFDBlock_Error_CalculExeFinishAbnormalyDivergenceAdditionalIterations`；
   - `2025` → `get_DASPostCFDBlock_Error_CalculExeFinishAbnormalyNotEnoughMemoryAvailable`。
6. 同一 `checkLogout` 还恢复了另外两类资源键：`DASPostCFDBlock_Error_CalculExeFinishAbnormalyDivergence` 与 `DASPostCFDBlock_Error_CalculExeFinishAbnormaly`。默认异常分支会把 logout `message` 经 `String.Format` 包装进通用异常信息。因此 `message` 既是错误码源，也是异常文本的一部分。
7. `MTDComputationController.dll` 中 `MTDSolverController<T>.GetCommonHPCError` 的 CIL 与 user strings 完整确认：`HPC01` 对应长串资源/提示 “The Job Scheduler service determines the candidate node list ...”；`HPC02` 对应 “Please check the failed task for more details on the failure”；超过 990 字符时截断为 `HPC99#...`。这修正了此前“HPC01/HPC99# 精确资源键未定位”的缺口。
8. `MTDSolverController<T>.GetJobStatus` 给出 HPC JobState 数值到 `ComputationStatus` 的部分映射：128→Ok(9)，256→Failed(6)，512→Cancelled(7)，16/32/64/1024→Running(4)；2047 与未知值走异常。该映射是 HPC 状态到业务状态，不是 logout `status` 字符串映射，二者不可混用。
9. `PROGRESS/WARNING/ERROR/END` 仍只在原生 solver 字符串层出现；本次托管定向分析没有恢复它们与 7+1 个 logout 字段的必然对应关系。自主宿主应把事件 `type` 与字段字典解耦，按可选字段解析。

---

## 2. 取证范围与身份

| 程序集 | SHA-256 | MVID | 用途 |
|---|---|---|---|
| `MTDComputationController.dll` | `c3d78a3418f74c93d7bd5d42ff3ced0d30e203a603bc1d148a431a88032ec365` | `f4a9b0f6-0a93-4e1d-967b-278fe06eee30` | `ComputationStatus`、`ComputationStatuses`、`MTDSolverController<T>.GetJobStatus/GetCommonHPCError` |
| `MTDCFDServices.dll` | `3d6a2ec7357f216aa2695cd8a2b1ea8fb88129c1303d5a2bcf586700d72209de` | `c8ee8961-8bac-45c7-ae3e-6233e47b0381` | `MTDXmlLogoutServices` 字段解析、进度、状态 `Enum.Parse` 入口 |
| `DASCFDServices.dll` | `a06c362476edbd36092729b576d5eb75c6cdf4f037a5ba74ec71ecd13968288c` | `8776e5cc-e387-495c-bbf8-6b29623eb10e` | `DASCFDErrorServices`、`DASPostCFDBlock`、`I18n.Translations` 资源键 |

定向类型：

- `MTDComputationService.ComputationStatus`
- `MTDComputationService.ComputationStatuses`
- `MTDComputationService.MTDSolverController<T>`
- `MTD.Computation.Services.MTDXmlLogoutServices`
- `DAS.CFD.Services.DASCFDErrorServices`
- `DAS.CFD.Services.Execution.Blocks.DASPostCFDBlock`
- `DAS.CFD.Services.I18n.Translations`

元数据 token 为 build-local 坐标，只在上述 SHA-256/MVID 绑定下有意义；REA 的 `{{SECRET_*}}` 占位符原样保留。

---

## 3. logout 字段解析补强

### 3.1 直接字段与顺序

`MTDCFDServices.dll` 中 `MTDXmlLogoutServices` 的 user_strings 页耗尽后共 7 条：

```text
mesh
convergence
message
convergence_step
status
start_time
time_passed
```

`UpdateOutputsAndReturnProgressionLogsInfo` 的方法体锚点显示读取顺序与字段一一对应：

| 顺序 | 字段 | 回填/用途 | 证据 |
|---:|---|---|---|
| 1 | `mesh` | CFD 输出 Mesh | CIL `ldstr` + `callvirt` 锚点 |
| 2 | `convergence` | CFD 输出 Convergence | CIL `ldstr` + `callvirt` 锚点 |
| 3 | `message` | ErrorCode/错误文本 | CIL `ldstr` + `callvirt` 锚点 |
| 4 | `convergence_step` | AutoConvergenceStep | CIL `ldstr` + `callvirt` 锚点 |
| 5 | `status` | `Enum.Parse` 后写状态 | CIL `ldtoken/unbox.any` 路径 |
| 6 | `start_time` | 按空格切分取日期段 | CIL `Split(' ')` + `FillOutputsAfterComputation` |
| 7 | `time_passed` | 按空格切分取时间段 | CIL `Split(' ')` + `FillOutputsAfterComputation` |

### 3.2 `status` 字符串映射的真实边界

`status` 分支结构为：

```text
if (dict.ContainsKey("status")):
    value = Enum.Parse(ComputationStatus, dict["status"])
else:
    value = default(ComputationStatus)   // 0
```

但定向 user_strings 只有上述 7 个字段名，没有出现 `Ok/Failed/Cancelled/Stopped/Running/...` 等枚举名。这意味着：

- 已证实：MUP 用 `Enum.Parse` 把 logout `status` 解析成 `ComputationStatus`；
- 未证实：真实 logout 文件中 `status` 的具体文本拼写；
- 推断边界：自主宿主可把枚举成员名作为候选解析集，但必须保留未知值 `INCONCLUSIVE`，不能把解析失败当成功。

### 3.3 `percent` 间接字段

`GetNewProgression` 的 CIL 显示：

- 先初始化 `progress=0`；
- 用共享 `Func` 委托 + `FirstOrDefault` 从字典寻找进度项；
- `Int32.TryParse` 写入 `progress`；
- 返回 `progress`。

`percent` 不在该类型的直接 `ldstr` 集合中，因此它来自共享谓词/字典键。现有实现应继续把它视为第 8 个进度字段，但标注“间接证据”。

---

## 4. 状态集合与 HPC JobState 映射

### 4.1 `ComputationStatus` 与集合

`MTDComputationController.dll` 的字段页确认 10 个枚举成员顺序：`Configuring, NotLaunched, Queued, Repairing, Running, Finishing, Failed, Cancelled, Stopped, Ok`。`.cctor` 的 CIL 锚点确认四组集合：

| 集合 | 数值 | 含义 |
|---|---|---|
| `CancellableStatuses` | `4,2,0` | Running/Queued/Configuring 可取消 |
| `ValidStatuses` | `9,8` | Ok/Stopped 有效 |
| `FinishedStatuses` | `9,8,7,6` | Ok/Stopped/Cancelled/Failed 完成 |
| `ConvergenceDisplayableStatuses` | `9,4,8,6` | Ok/Running/Stopped/Failed 可展示收敛 |

`IsInvalid` 的 12 条 CIL 指令再次确认：

```text
!FinishedStatuses.Contains(status) && !ValidStatuses.Contains(status)
```

因此它应译为“非完成且非有效的中途状态”；旧称“可取消且非 Valid”已废弃。

### 4.2 `MTDSolverController<T>.GetJobStatus`

该方法接收 HPC JobState（或其他数值状态）并返回 `ComputationStatus`。CIL 中可见常量比较与返回：

| 输入值 | 返回 | 解释 |
|---:|---:|---|
| 128 | 9 | Ok |
| 256 | 6 | Failed |
| 512 | 7 | Cancelled |
| 16 / 32 / 64 / 1024 | 4 | Running |
| 2047 | 异常 | 特定保留/非法值 |
| 其他 | 异常 | `objState` 参数化异常 |

这是 HPC/底层状态到业务状态的映射，不是 logout 字段 `status` 的字符串枚举映射。宿主应保留两层状态：`HPCStatus` 与业务 `FinalStatus`。

---

## 5. 错误码解析与资源键

### 5.1 `DASCFDErrorServices` 解析规则

定向 user_strings：

```text
^[0-9]{4}$
^[HPC0-9]{4,5}[#]
[|][0-9]*[|]
DASCFDService_Error_
```

方法级证据：

- `GetErrorCodeFromString`：`Regex.IsMatch` 四位数字模式 → `Regex.Match` → `Groups` → `TrimEnd`，返回错误码；
- `GetInformationFromString`：对 HPC 模式与竖线数字模式做 `Regex.Match`，按 group 取信息，`Trim` 后返回；
- `GetErrorString`：`"DASCFDService_Error_" + code` → `ResourceManager.GetString(...)`；失败时用 `get_DASCFDService_Error_ComputeError`；
- `TranslateError`：先取错误码，若错误码为空则原样返回；否则取信息，若有信息则拼接 `code + info`，再 `GetErrorString(code)`。

因此错误文本不是单一固定字符串，而是“资源键映射 + 可选附加信息”。

### 5.2 `I18n.Translations` 完整资源键集

本次恢复 28 个资源 getter / 键名，关键项：

```text
DASCFDService_Error_0000
DASCFDService_Error_0001
DASCFDService_Error_1000
DASCFDService_Error_1001
DASCFDService_Error_2003
DASCFDService_Error_2020
DASCFDService_Error_2025
DASCFDService_Error_ComputeError
DASCFDService_Error_HPC01
DASCFDService_Error_HPC02
DASCFDService_Error_NoResultAvailable
DASPostCFDBlock_Error_CalculExeFinishAbnormaly
DASPostCFDBlock_Error_CalculExeFinishAbnormalyDivergence
DASPostCFDBlock_Error_CalculExeFinishAbnormalyDivergenceAdditionalIterations
DASPostCFDBlock_Error_CalculExeFinishAbnormalyLicenceError
DASPostCFDBlock_Error_CalculExeFinishAbnormalyNotEnoughMemoryAvailable
DASPostCFDBlock_Error_InitializationFieldFileNotFound
DASPreCFDBlock_Error_ErrorOnOrographyAndorRoughnessProcessing
MTDCFDService_Error_ComputeError
MTDDAS_Error_NotEnoughPoint_For_Direction_In_SAM
MTDDAS_Error_StabClassNotAvailableForMesoCoupling
```

这修正了此前“`2003`/`2025` 完整资源键未恢复”的结论；同时也说明 `NoResultAvailable`、`InitializationFieldFileNotFound`、`NotEnoughMemoryAvailable` 是完成门中应显式区分的业务失败类型。

### 5.3 `DASPostCFDBlock.checkLogout` 分支

方法体显示：

1. 用 `CfdComputationId.ToString()` 与 `MTDPath.LogoutFile` 构造 logout 文件；
2. 调用 `MTDXmlLogoutServices.UpdateOutputsAndReturnProgressionLogsInfo`；
3. 若字典含 `message`，取 `dict["message"].Trim()`；
4. 依次与三个字面量比较：
   - `2020` → `get_DASPostCFDBlock_Error_CalculExeFinishAbnormalyLicenceError` → `Outputs.ErrorCode`；
   - `2003` → `get_DASPostCFDBlock_Error_CalculExeFinishAbnormalyDivergenceAdditionalIterations` → `Outputs.ErrorCode`；
   - `2025` → `get_DASPostCFDBlock_Error_CalculExeFinishAbnormalyNotEnoughMemoryAvailable` → `Outputs.ErrorCode`；
5. 若 `UseFieldInitializationFile` 条件满足，另有 divergence 分支；
6. 结果文件解析后仍有 divergence 分支；
7. 默认异常分支用 `String.Format` 包装 logout `message`，写入通用 `CalculExeFinishAbnormaly` 资源文本，并抛出 `Exception(Outputs.ErrorCode)`。

证据等级说明：分支顺序和资源 getter 来自方法级 call edges，具体业务文案来自资源键名推断，未读取本地化资源值；不把资源键名当最终用户文案。

---

## 6. HPC 错误与取消标记

`MTDSolverController<T>.GetCommonHPCError` 的 user strings 与 CIL 锚点：

| 条件 | 返回 | 证据 |
|---|---|---|
| 输入包含长串节点列表提示 | `HPC01` | 已证实 |
| 输入包含 `Please check the failed task for more details on the failure` | `HPC02` | 已证实 |
| 输入长度 > 990 | `HPC99#` + 前 990 字符 + `...` | 已证实 |

`HPC02` 仍需注意：它是客户端映射规则，不等于 HPC 原生错误码本身；历史运行中也可能是旧错误码残留。宿主应把 `HPC02` 标为“需核查任务详情”，而不是直接判 solver 本次结果无效。

`1000#Cancelled` 本次未在定向 user strings 中出现；既有结论仍保留：它是客户端取消标记，不是 HPC 返回原因。其来源需在后续针对 `ExecutionEndedCallback` 的类型/方法中继续追踪。

---

## 7. 对自主宿主完成门的更新

推荐字典层：

```text
logout_fields = {mesh, convergence, message, convergence_step,
                 status, start_time, time_passed, percent}

message_rule:
  2020 -> LICENCE_ERROR
  2003 -> DIVERGENCE_ADDITIONAL_ITERATIONS
  2025 -> NOT_ENOUGH_MEMORY
  HPC01/HPC02/HPC99#... -> HPC_ERROR（需结合 task 详情/残留判断）
  1000#Cancelled -> CANCELLED_MARKER（客户端标记）
  other -> UNKNOWN_MESSAGE -> INCONCLUSIVE

status_rule:
  Enum.TryParse<ComputationStatus>(status, true, out value)
  解析失败或缺失 -> INCONCLUSIVE
```

终态判定仍坚持三层门：

1. controller `FinalStatus` 优先；
2. logout `message/status` 校验；
3. 结果文件族齐套（DR/GRD/SURF/CVG/Inletgrd/Rouggrd 等）。

`Stopped(8)` 属于 `ValidStatuses`，但业务上不应直接当成功；`FinishedStatuses` 只说明结束；`HPC JobState→ComputationStatus` 与 logout `status→ComputationStatus` 是两条独立链路。

---

## 8. 仍未闭合的问题

1. logout `status` 字符串到 `ComputationStatus` 枚举名的具体文本集合仍未从样本或字符串表恢复。
2. `PROGRESS/WARNING/ERROR/END` 事件类型与 7+1 字段的出现规则仍未恢复。
3. `1000#Cancelled` 的写入点未在本次定向类型中出现，需继续定位 `ExecutionEndedCallback` 所属类型。
4. `HPC01` 的长提示被本地化为错误码的规则已确认，但用户可见文案仍来自资源表，本文不记录资源值。
5. 原生 solver 函数级反编译仍不可用，不能确认 solver 内部产生 `message` 值的所有路径。

---

## 9. 证据索引

- `docs/04-调研与对标/MUP_CFD状态与错误码字典_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD求解器实参与后处理错误码补遗_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD_CFile_XML_Schema方法级还原_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD薄宿主产品化设计_接口分层与证据门禁_20261201.md`
- `<MUP安装目录>\MTDComputationController.dll`
- `<MUP安装目录>\MTDCFDServices.dll`
- `<MUP安装目录>\DASCFDServices.dll`

> 维护提示：本文不记录真实许可证内容、令牌、口令、客户项目数据或本机绝对路径。
