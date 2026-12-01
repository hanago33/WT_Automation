# MUP CFD 状态与错误码字典（REA，2026-12-01）

> 目标：把 MUP CFD 的状态枚举、状态集合判定、logout 字段、后处理错误码与历史故障语义整理成可编码字典，服务 WT 自动化完成门与自主 CFD 宿主状态机设计。
> 边界：只读静态分析；不启动 MUP/CFD、不访问 HPC、不改授权、不绕过 HASP/Sentinel。不写真实口令、连接串、许可证内容、客户数据或本机绝对路径。文中统一用 `<MUP安装目录>`、`<日志目录>` 等占位符；REA 的 `{{SECRET_*}}` 原样保留。

---

## 1. 结论摘要

1. `MTDComputationController.dll` 的 `ComputationStatus` 是 `i4` 枚举，成员顺序与 `tools/mup_host/MupSendHost.cs` 的数值假设一致：`Configuring=0`、`NotLaunched=1`、`Queued=2`、`Repairing=3`、`Running=4`、`Finishing=5`、`Failed=6`、`Cancelled=7`、`Stopped=8`、`Ok=9`。
2. `ComputationStatuses` 的静态集合由 `.cctor` 直接构造，恢复了四组关键集合：
   - `CancellableStatuses = {4, 2, 0}`；
   - `ValidStatuses = {9, 8}`；
   - `FinishedStatuses = {9, 8, 7, 6}`；
   - `ConvergenceDisplayableStatuses = {9, 4, 8, 6}`。
3. `IsInvalid` 的实现是 `!FinishedStatuses.Contains(status) && !ValidStatuses.Contains(status)`；也就是说，非完成且非有效的状态被视为“无效/中途状态”。这对完成门很重要：不能把任意非零状态当成功或终态。
4. `MTDXmlLogoutServices` 的 7 个直接字段是 `mesh / convergence / message / convergence_step / status / start_time / time_passed`；`percent` 是第 8 个进度字段，但来自 `GetNewProgression` 的字典键读取，不是该类型的 `ldstr`。
5. `DASCFDServices.dll` 的 `DASPostCFDBlock` / `DASCFDErrorServices` 定向字符串包含错误码正则和关键字：`^[0-9]{4}$`、`^[HPC0-9]{4,5}[#]`、`[|][0-9]*[|]`、`DASCFDService_Error_`、`[Block] Execute `、`2003`、`message`、`2020`、`2025`。
6. 历史 IL 与后续 I18n 资源键恢复已证实：`message == "2020"` 走许可失败分支；`2003` 对应 `DASPostCFDBlock_Error_CalculExeFinishAbnormalyDivergenceAdditionalIterations`；`2025` 对应 `DASPostCFDBlock_Error_CalculExeFinishAbnormalyNotEnoughMemoryAvailable`。
7. `HPC02` 不是本机求解器原生字符串；历史调查确认它由客户端 `MTDSolverController<T>.GetCommonHPCError` 生成，语义为“HPC 作业中某个 task 失败”，但也可能作为旧错误码残留在 `CFDOutputs.ErrorCode` 中被后处理复读。
8. `1000#Cancelled` 是 MUP 客户端字面量，不是 HPC 返回原因；它在 `ExecutionEndedCallback` 中写入，表示作业终态被判定为取消，常见上游原因是父对象非成功后连带取消子任务。
9. 原生 `DASSolver_1.2.3.exe` 只读字符串扫描确认存在 `CALCUL_log_out_`、`PROGRESS`、`WARNING`、`ERROR`、`END`、`message`、`status`、`licence`、`license`、`HASP`、`NO_TRACE`、`stopjob_`；但没有函数级反编译，不能把字符串存在等同于字段出现规则。
10. 自主宿主应建立三层判定：`controller FinalStatus` 优先，`logout message/status` 次之，结果文件家族齐套作为最终业务门；任何一层缺失都不能单独宣布成功。

---

## 2. 取证范围

| 程序集 | SHA-256 | MVID | 本次用途 |
|---|---|---|---|
| `MTDComputationController.dll` | `c3d78a3418f74c93d7bd5d42ff3ced0d30e203a603bc1d148a431a88032ec365` | `f4a9b0f6-0a93-4e1d-967b-278fe06eee30` | 状态枚举、状态集合、转换函数 |
| `MTDCFDServices.dll` | `3d6a2ec7357f216aa2695cd8a2b1ea8fb88129c1303d5a2bcf586700d72209de` | `c8ee8961-8bac-45c7-ae3e-6233e47b0381` | logout 字段解析 |
| `DASCFDServices.dll` | `a06c362476edbd36092729b576d5eb75c6cdf4f037a5ba74ec71ecd13968288c` | `8776e5cc-e387-495c-bbf8-6b29623eb10e` | 后处理错误码、错误服务 |

REA 定向范围：

- `MTDComputationService.ComputationStatus`：10 个枚举字段（含 `value__`）；
- `MTDComputationService.ComputationStatuses`：4 个集合字段 + 6 个方法；
- `MTD.Computation.Services.MTDXmlLogoutServices`：4 方法 / 77 调用边 / 7 用户字符串；
- `DAS.CFD.Services.Execution.Blocks.DASPostCFDBlock`、`DAS.CFD.Services.DASCFDErrorServices`：9 方法 / 96 调用边 / 11 用户字符串。

---

## 3. 状态枚举字典

### 3.1 `ComputationStatus`

| 数值 | 名称 | 语义 | 证据等级 |
|---:|---|---|---|
| 0 | `Configuring` | 配置中 | 已证实（枚举顺序 + 宿主源码） |
| 1 | `NotLaunched` | 未启动 | 已证实 |
| 2 | `Queued` | 已排队 | 已证实 |
| 3 | `Repairing` | 修复/ repairing | 已证实 |
| 4 | `Running` | 运行中 | 已证实 |
| 5 | `Finishing` | 收尾中 | 已证实 |
| 6 | `Failed` | 失败 | 已证实 |
| 7 | `Cancelled` | 取消 | 已证实 |
| 8 | `Stopped` | 停止 | 已证实 |
| 9 | `Ok` | 成功 | 已证实 |

> REA 元数据能直接看到枚举字段名与顺序；数值来自字段顺序与既有 `MupSendHost.cs` 明确映射的交叉验证。元数据 token 本身是构建局部坐标，不跨版本保证。

### 3.2 `ComputationStatuses` 集合

`.cctor` 的 CIL 锚点显示四个集合分别由 `Add` 调用填充：

| 集合 | 成员数值 | 方法 | 含义 |
|---|---|---|---|
| `CancellableStatuses` | `4, 2, 0` | `IsCancellable` | 运行中、排队中、配置中可取消 |
| `ValidStatuses` | `9, 8` | `IsValid` | 成功与停止被视为有效终态 |
| `FinishedStatuses` | `9, 8, 7, 6` | `IsFinished` | 成功、停止、取消、失败都是完成态 |
| `ConvergenceDisplayableStatuses` | `9, 4, 8, 6` | `IsConvergenceDisplayable` | 可展示收敛信息的状态 |

`IsInvalid` 的 CIL 逻辑为：

```text
return !FinishedStatuses.Contains(status) && !ValidStatuses.Contains(status)
```

注意：`ValidStatuses` 包含 `Stopped(8)` 但不包含 `Failed(6)`/`Cancelled(7)`；`FinishedStatuses` 才包含四类终态。因此“有效”不是“成功”，“完成”也不是“成功”。

---

## 4. logout 字段字典

### 4.1 字段集合

`MTDXmlLogoutServices` 直接 `#US` 字段：

```text
mesh
convergence
message
convergence_step
status
start_time
time_passed
```

`percent` 为间接字段：历史反编译与 `mup_calcul_logout_parser.py` 显示由 `GetNewProgression` 从字典键读取并 `Int32.TryParse`，用于进度百分比。

### 4.2 回填路径

| 字段 | 回填目标 | 说明 | 证据等级 |
|---|---|---|---|
| `mesh` | `set_Mesh` | 网格信息 | 已证实 |
| `convergence` | `set_Convergence` | 收敛信息 | 已证实 |
| `message` | `set_ErrorCode` 或错误文本相关属性 | 错误码来源 | 已证实 |
| `convergence_step` | `set_AutoConvergenceStep` | 自动收敛步 | 已证实 |
| `status` | `Enum.Parse` 后写状态属性 | 状态字符串 | 已证实 |
| `start_time` | `FillOutputsAfterComputation` | 按空格切分取日期段 | 已证实 |
| `time_passed` | `FillOutputsAfterComputation` | 按空格切分取时间段 | 已证实 |
| `percent` | `GetNewProgression` | 进度百分比 | 强推断/历史反编译确认 |

时间格式字面量：`{0:00}:{1:00}:{2:00}.{3:00}`，对应 `HH:MM:SS.cc` 风格。

---

## 5. 错误码字典

### 5.1 `DASCFDServices.dll` 定向字符串

| 字符串 | 来源类型范围 | 初步语义 | 证据等级 |
|---|---|---|---|
| `^[0-9]{4}$` | `DASCFDErrorServices` | 四位数字错误码模式 | 已证实为字面量 |
| `^[HPC0-9]{4,5}[#]` | `DASCFDErrorServices` | HPC 错误码模式，如 `HPC02#...` | 已证实为字面量 |
| `[|][0-9]*[|]` | `DASCFDErrorServices` | 竖线包围的数字分段模式 | 已证实为字面量 |
| `DASCFDService_Error_` | `DASCFDErrorServices` | 错误资源键前缀 | 已证实 |
| `2003` | `DASPostCFDBlock` | 历史错误分支中出现；I18n 资源键已恢复 | 已证实（后续 REA 补强） |
| `2020` | `DASPostCFDBlock` | 许可失败分支 | 已证实（REA + 历史 IL） |
| `2025` | `DASPostCFDBlock` | 另一错误分支；I18n 资源键已恢复 | 已证实（后续 REA 补强） |
| `HPC01` | `MTDSolverController<T>.GetCommonHPCError` | 长串节点列表提示被归并为 HPC 错误 | 已证实（后续 REA 补强） |
| `HPC02` | `MTDSolverController<T>.GetCommonHPCError` | failed task 详情提示被归并为 HPC 错误 | 已证实（后续 REA 补强） |
| `HPC99#` | `MTDSolverController<T>.GetCommonHPCError` | 输入长度 > 990 时截断为 `HPC99#...` | 已证实（后续 REA 补强） |
| `message` | `DASPostCFDBlock` | logout 字段键 | 已证实 |

### 5.2 具体错误码

| 错误码 | 语义 | 证据等级 | 备注 |
|---|---|---|---|
| `2020` | `DASPostCFDBlock_Error_CalculExeFinishAbnormalyLicenceError` | 已证实 | `checkLogout` 读取 `message`，等于 `2020` 时进入许可失败分支 |
| `2003` | `DASPostCFDBlock_Error_CalculExeFinishAbnormalyDivergenceAdditionalIterations` | 已证实（I18n 资源键 + checkLogout 分支） | 额外迭代后仍发散 |
| `2025` | `DASPostCFDBlock_Error_CalculExeFinishAbnormalyNotEnoughMemoryAvailable` | 已证实（I18n 资源键 + checkLogout 分支） | 可用内存不足 |
| `HPC02` | HPC task 失败；也可能作为残留错误码被复读 | 已证实（历史 IL）+ 需注意残留 | 客户端 `GetCommonHPCError` 将 “Please check the failed task for more details on the failure” 映射为 `HPC02` |
| `HPC01` | HPC 节点候选/调度错误 | 已证实（后续 REA 补强） | 长串节点列表提示归并生成；用户可见文案来自资源表 |
| `HPC99#...` | HPC 错误输入过长 | 已证实（后续 REA 补强） | 输入长度 > 990 时截断生成 |
| `1000#Cancelled` | 客户端取消标记 | 已证实 | 不是 HPC 返回原因；由 MUP 客户端写入，上游可能是父终态非成功导致子任务连带取消 |
| `Invalid orography mesh` | 缺 GRD 时由 `GetSolverArgs` 写入 | 已证实（历史 IL） | 早段错误，不是求解器 logout |

---

## 6. 原生 solver 静态字符串

对 `<MUP安装目录>\BIN\DASSolver_1.2.3.exe` 做只读字节扫描，以下 ASCII 字面量存在：

```text
CALCUL_log_out_
PROGRESS
WARNING
ERROR
END
message
status
licence
license
HASP
NO_TRACE
stopjob_
```

结论：

- 求解器确实围绕 `CALCUL_log_out_*` 与 `PROGRESS/WARNING/ERROR/END` 事件工作；
- `message` / `status` 字段在原生字符串层面存在，与托管解析字段相吻合；
- HASP/licence 字符串存在，但不能据此推导具体授权分支；
- 本轮未做函数级原生反编译，不能确认每个 event type 必带哪些字段，也不能确认所有错误码。

---

## 7. 自主 CFD 宿主终态判定

推荐伪代码：

```text
finalize(controller, logout, result_manifest):
    # 1. controller 终态优先
    if controller.FinalStatus in {6, 7, 8}:
        return FAILED_OR_CANCELLED(controller.FinalStatus)
    if controller.FinalStatus == 9:
        controller_ok = true
    else:
        controller_ok = false

    # 2. logout message / status 校验
    msg = logout.get("message")
    if msg in {"2020", "2003", "2025"} or msg.startswith("HPC") or msg == "1000#Cancelled":
        return FAILED(msg)
    if logout.get("status") not in accepted_success_statuses:
        return INCONCLUSIVE(logout.status)

    # 3. 结果文件家族门
    if not result_manifest.is_complete():
        return INCOMPLETE(result_manifest.missing)

    if controller_ok or logout.status_ok:
        return SUCCESS
    return INCONCLUSIVE
```

关键原则：

- `FinishedStatuses` 只说明“结束”，不代表“成功”；
- `ValidStatuses = {Ok, Stopped}` 也不等于业务成功；
- `1000#Cancelled` 即使伴随 `ExecutionStatus=2` 也必须判为取消；
- `HPC02` 要先判断是否为残留错误码，不能仅凭该值否定本次求解结果；
- 结果文件家族不齐时，不能只靠 controller `Ok` 宣布完成。

---

## 8. 仍未解问题

1. `2003` / `2025` 的资源键已恢复；仍需真实 logout 样本确认字段在完整运行中的出现时机。
2. `status` 字符串到 `ComputationStatus` 数值的完整枚举名映射未恢复；只能确认走 `Enum.Parse`。
3. `PROGRESS/WARNING/ERROR/END` 与 8 个 logout 字段的出现规则未恢复，需要真实 logout 样本或原生函数级反编译。
4. `HPC01` / `HPC99#` 的生成规则已恢复，但 `HPC99#` 后续截断内容的业务解释仍需样本校核。
5. REA 原生反编译 provider 仍不可用，不能确认 `DASSolver` 内部错误码生成路径。

---

## 9. 证据索引

- `tools/mup_host/MupSendHost.cs`
- `mup_calcul_logout_parser.py`
- `docs/04-调研与对标/MUP_CFD求解器实参与后处理错误码补遗_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD_CFile_XML_Schema方法级还原_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD_logout状态字符串与错误码语义补强_REA_20261201.md`
- `docs/04-调研与对标/内网MUP发送CFD计算调查说明_20261116.md`
- `docs/04-调研与对标/内网MUP发送CFD_澄清回复_20261118.md`
- `docs/04-调研与对标/内网MUP发送CFD_第十五轮_HPC02已定位_20261120.md`
- `docs/04-调研与对标/内网MUP发送CFD_第十六轮_HPC02是残留错误码_20261120.md`
- `docs/09-规范与手册/内网首验执行包_20261122.md`
- `docs/09-规范与手册/MUP Excel 建站手册.md`

> 维护提示：本文只列字段名、错误码与语义，不记录真实许可证内容、口令、客户项目数据或本机绝对路径。
