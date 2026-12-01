# MUP CFD HPC REST 端点方法级映射（REA，2026-12-01）

> 目的：在《MUP_CFD状态机与HPC_REST_WS补遗_REA_20261201.md》资源词表基础上，继续用 REA 静态读取 `HPCClientServerRest.dll` 与 `MTDComputationController.dll` 的 CIL 方法锚点，把“方法名 → 资源路径片段/请求体键名 → 业务语义”落到方法级。  
> 边界：仅读 shipped artifact 的元数据与方法体；不启动 MUP、不访问 HPC、不抓包、不读取或修改许可证内容、不绕过 HASP/Sentinel。  
> 证据分级：**已证实** = 方法体 `ldstr`/IL 锚点直接可见；**强推断** = 类型名+资源词表+调用形态共同支持；**未知** = 需要真 HPC/OData 抓包或函数级反编译。

---

## 1. 证据身份

| 程序集 | SHA-256 | MVID | 规模 |
|---|---|---|---|
| `HPCClientServerRest.dll` | `ab9942e00864b7bbf2453deb17fea63e970a565c9ad343a001fec77e06ea9e37` | `adb655a0-6d3b-4310-80a1-acf7fbd7b716` | 33 types / 477 methods / 118 user strings / 1157 call edges |
| `MTDComputationController.dll` | `c3d78a3418f74c93d7bd5d42ff3ced0d30e203a603bc1d148a431a88032ec365` | `f4a9b0f6-0a93-4e1d-967b-278fe06eee30` | 31 types / 324 methods / 34 user strings / 1115 call edges |

本轮使用的关键 REA retained evidence：

- `ev_8e4e335e57651cfb9497eba4988571d49592eae3c4727a1c9320717bbf3128f5`：`HPCRestService` / `MTDHPCRestService` / `HPCRestServiceBase` 定向
- `ev_786e8fe7c2d38cd6c781f4e1ea3439a5529a17da4310e7f8c9248947b5d13183`：`HPCJobProviderRest` 定向
- `ev_ce7ac18c2f3408a89d68458a7b9b222e9927ffa933f9cd29c9f8cd2b3f401346`：`ComputationStatus` / `ComputationStatuses` / `MTDComputationControllerObject` 定向

> REA 的 `{{SECRET_*}}` 是构建本地 token 的占位符，本文保留原样；metadata token 只在上述 SHA-256/MVID 下有局部意义。

---

## 2. 启动与客户端构造

### 2.1 `HPCRestService.ctor` / `MTDHPCRestService.ctor`

**已证实**（构造器中 `ldstr` 顺序）：

- `headNodeUri` 为必需参数，为空时抛异常。
- 构造 `HttpClient` 基地址时使用 `WindowsHPC` 字面量。
- 默认请求头/查询参数包含 `api-version = 2012-11-01.4.0`。
- `MTDHPCRestService` 额外从参数对象读取 WS 配置；连接失败记录 `Unable to connect to webSocket service on [...] => ...`，但异常被捕获，不阻断 REST 服务构造。

由此可得配置边界：

```text
<headNodeUri> + WindowsHPC + ?api-version=2012-11-01.4.0
```

`<headNodeUri>` 是占位符；本文不记录本机真实主机名、用户名或口令。

### 2.2 `HPCJobProviderRest`

**已证实**：

- 字段：`Log`、`service`、`handlers`。
- `SupportWebSocket()` 完全委托 `service.SupportWebSocket()`。
- `RegisterWebSocketMonitoringJob(...)` 委托 `service.RegisterWebSocketMonitoringJob(...)`。
- `GetJobTemplates()` 委托 `service.GetJobTemplates()`。
- `GetJob(string)` 委托 `service.GetJob(...)`，返回作业对象。

**强推断**：`HPCJobProviderRest` 是面向业务层的封装/事件分发器，真正的 HTTP URL 拼接仍在 `HPCRestService` / `MTDHPCRestService`。

---

## 3. 方法 → 端点片段映射

下表只写由方法体 ldstr 顺序**直接可见**的 URL 片段；未把资源词表硬拼成“完整官方 URL”。

| 类型.方法 | 方法体可见片段（按 ldstr 顺序） | 可恢复端点形态 | 证据等级 |
|---|---|---|---|
| `HPCRestService.AddTask(jobId, task)` | `Job`, `jobId`, `Tasks` | `Job/{jobId}/Tasks` | 已证实 |
| `HPCRestService.CancelJob(jobId, message, forced)` | `Job`, `jobId`, `Cancel`；forced 时追加 `Forced`, bool | `Job/{jobId}/Cancel[?Forced={bool}]` | 已证实 |
| `HPCRestService.CancelSubtask(jobId, taskId, subtaskId, message, forced)` | `Job`, `jobId`, `Task`, `taskId`, `SubTask`, `subtaskId`, `Cancel`；forced 时追加 `Forced` | `Job/{jobId}/Task/{taskId}/SubTask/{subtaskId}/Cancel[?Forced=...]` | 已证实 |
| `HPCRestService.RequeueJob(jobId)` | `Job`, `jobId`, `Requeue` | `Job/{jobId}/Requeue` | 已证实 |
| `HPCRestService.RequeueTask(jobId, taskId)` | `Job`, `jobId`, `Task`, `taskId`, `Requeue` | `Job/{jobId}/Task/{taskId}/Requeue` | 已证实 |
| `HPCRestService.RequeueSubtask(jobId, taskId, subtaskId)` | `Job`, `jobId`, `Task`, `taskId`, `SubTask`, `subtaskId`, `Requeue` | `Job/{jobId}/Task/{taskId}/SubTask/{subtaskId}/Requeue` | 已证实 |
| `HPCRestService.GetVersion()` | `Version` | `Version` | 已证实 |
| `HPCRestService.GetTaskList(jobId, ...)` | `Job`, `jobId`, `Tasks`；查询参数可见 `Properties`, `ExpandParametric`, `SortJobsBy`, `RowsPerRead` | `Job/{jobId}/Tasks` + OData 查询参数 | 已证实（路径/参数名）；强推断（参数组合） |
| `HPCRestService.SetJobCustomProperties(jobId, pairs)` | `Job`, `jobId`, `CustomProperties`；body key 可见 `keysAndValues` | `Job/{jobId}/CustomProperties` | 已证实 |
| `HPCRestService.SetJobEnvironmentVariables(jobId, vars)` | `Job`, `jobId`, `EnvVariables` | `Job/{jobId}/EnvVariables` | 已证实 |
| `HPCRestService.SetJobProperties(jobId, props)` | `Job`, `jobId`；调用属性序列化 | `Job/{jobId}` + properties body | 强推断 |
| `HPCRestService.SetSubtaskProperties(jobId, taskId, subtaskId, props)` | `Job`, `jobId`, `Task`, `taskId`, `SubTask`, `subtaskId` | `Job/{jobId}/Task/{taskId}/SubTask/{subtaskId}` | 强推断 |
| `HPCRestService.SetTaskCustomProperties(jobId, taskId, pairs)` | `Job`, `jobId`, `Task`, `taskId`, `CustomProperties` | `Job/{jobId}/Task/{taskId}/CustomProperties` | 已证实 |
| `HPCRestService.SetTaskEnvironmentVariables(jobId, taskId, vars)` | `Job`, `jobId`, `Task`, `taskId`, `EnvVariables` | `Job/{jobId}/Task/{taskId}/EnvVariables` | 已证实 |
| `HPCRestService.ChangePriority(jobId, priority)` | `Job`, `jobId`, `priority`；body 属性名 `Priority` | `Job/{jobId}/Priority` | 已证实 |
| `MTDHPCRestService.SubmitJob(jobId, properties)` | `Job`, `jobId`, `Submit` | `Job/{jobId}/Submit` | 已证实 |
| `MTDHPCRestService.ChangePriority(jobId, priority)` | `Job`, `jobId`, `priority`；body 属性名 `Priority` | `Job/{jobId}/Priority` | 已证实 |
| `MTDHPCRestService.GetTask(jobId, taskId, props)` | `Job`, `jobId`, `Task`, `taskId` | `Job/{jobId}/Task/{taskId}` | 已证实 |
| `MTDHPCRestService.GetTaskList(jobId, ...)` | `Job`, `jobId`, `Tasks` | `Job/{jobId}/Tasks` | 已证实 |
| `MTDHPCRestService.GetJobList(...)` | `Jobs`, `sort`, `jobStates`, `running`, `CASE`, `caseId`, `CASEID|`, `RUNNING|` | `Jobs` + `$filter`/`sort` 组合 | 已证实（片段/过滤名）；强推断（查询串拼法） |
| `MTDHPCRestService.GetJobTemplates()` | `jobTemplates` | `JobTemplates` 资源族 | 已证实 |
| `MTDHPCRestService.SubmitJob` 之外的 `MTDHPCRestService` 方法 | 见第 5 节 NotImplemented 列表 | — | 已证实 |

### 3.1 查询参数词表（`GetJobList` / `GetTaskList` 方法体可见）

已证实：`$filter`、`SortJobsBy`、`RowsPerRead`、`QueryId`、`Render`、`RestPropRender`、`ExpandParametric`、`sort`、`jobStates`、`running`、`CASE`、`caseId`、`CASEID|`、`RUNNING|`、`JobState eq {0}`。

可复用的自主执行器过滤模型：

```text
GetJobList(
  names = null,
  caseFilter = null,
  caseIdFilter = null,
  jobStates = null,
  runningOnly = false,
  sort = null,
  rowsPerRead = null
)
  -> OData $filter = JobState eq {state} / 自定义 CASE| / CASEID| / RUNNING| 标签
```

这里的 OData 拼接语义属于**强推断**；真实 URL 编码与大小写需抓包确认。

---

## 4. WebSocket 方法级证据

**已证实**（`MTDHPCRestService` 字段与构造器）：

- 字段 `websocket`、`registerJobs`、`_parameters`。
- `SupportWebSocket()` 返回 `websocket != null`。
- `WebSocketConnected()` 委托 `websocket` 的连接状态。
- `CloseWebSocket()` 委托 `websocket.Close()`。
- `RegisterWebSocketMonitoringJob(jobId, callbacks, options)` 使用 `WS.HPC` 建立订阅。

**已证实**（`WebsocketOnOnMessage` 与相关方法字符串）：

- 期望消息类型 `type = UpdateList`。
- 数据载荷键 `datas`，并强制转换为 `JArray`。
- 数组项读取 `id`、`state`、`progress`。
- 错误/状态字符串：`Unexpected type message from WS`、`Job {0} as already been register for WS`、`Job {0} Not register for this instance`、`Unable to get/cast JArray from datas properties`。

消息形状可写为：

```json
{
  "type": "UpdateList",
  "datas": [
    { "id": "<job id>", "state": "<job state>", "progress": "<progress>" }
  ]
}
```

注意：这是方法体字面量支持的**消息形状**，不是历史抓包样本；`state` 与 `progress` 的枚举/数值语义仍属未知。

---

## 5. 当前实现未支持的方法（NotImplemented）

以下方法体只有 `newobj; throw`，在 `MTDHPCRestService` 中属于显式未实现；自主宿主不应把它们当作可用能力：

- `GetNode`
- `GetNodeGroupList`
- `GetNodeGroupMembers`
- `GetNodeList`
- `GetSubtask`
- `GetTaskCustomProperties`
- `GetTaskEnvironmentVariables`
- `RequeueSubtask`
- `RequeueTask`
- `SetJobEnvironmentVariables`
- `SetJobProperties`
- `SetSubtaskProperties`
- `SetTaskCustomProperties`
- `SetTaskEnvironmentVariables`
- `SetTaskProperties`

注意：`HPCRestService` 基类中部分同名方法有实现；`MTDHPCRestService` 覆盖为 throw，说明 MUP 定制服务当前没有把这些能力暴露给业务层。

---

## 6. 计算状态机（方法级核定）

### 6.1 枚举字段

`MTDComputationService.ComputationStatus` 字段顺序（**已证实**）：

```text
Configuring=0, NotLaunched=1, Queued=2, Repairing=3,
Running=4, Finishing=5, Failed=6, Cancelled=7, Stopped=8, Ok=9
```

### 6.2 `ComputationStatuses` 方法规则

**已证实**：

- `IsCancellable(status)` = `CancellableStatuses.Contains(status)`
- `IsValid(status)` = `ValidStatuses.Contains(status)`
- `IsFinished(status)` = `FinishedStatuses.Contains(status)`
- `IsConvergenceDisplayable(status)` = `ConvergenceDisplayableStatuses.Contains(status)`
- `IsInvalid(status)` 的 CIL 已复核为：`!FinishedStatuses.Contains(status) && !ValidStatuses.Contains(status)`；不是“可取消且不属于 ValidStatuses”。

静态集合：

- `CancellableStatuses = { Running(4), Queued(2), Configuring(0) }`
- `ValidStatuses = { Ok(9), Stopped(8) }`
- `FinishedStatuses = { Ok(9), Stopped(8), Cancelled(7), Failed(6) }`
- `ConvergenceDisplayableStatuses = { Ok(9), Running(4), Stopped(8), Failed(6) }`

语义提醒：`IsInvalid` 是“非 Finished 且非 Valid”的中间状态谓词，不等同于普通意义上的“任意非法状态”；自主实现应保留该谓词原义或另立命名。

### 6.3 控制器对象字段与事件

`MTDComputationControllerObject` 关键字段（**已证实**）：

- 结构与生命周期：`Childs`、`Parents`、`_Childs`、`_Parents`、`ChildParentsLock`、`ParentLock`、`workingToken`、`enderEvent`、`AggregenderEvent`
- 业务状态：`HPCJobId`、`ComputationObject`、`IsObservator`、`IsAggregatorLeaf`、`ExpectedLeaf`、`AdditionalInformation`
- 进度与状态：`ProgressUpdated`、`StatusUpdated`、`HPCStatusUpdated`、`SubStatusUpdated`、`OnComputationFinished`、`OnPriorityChanged`、`OnComputationCanceled`、`OnComputationStopped`、`OnComputationStarted`
- 时间/资源：`_submitTime`、`_startTime`、`_priority`、`_Progress`、`TimeLeft`、`BlockActivityChanged`

**强推断**：这是“作业 DAG + 多状态通道 + 事件回调”的控制器模型；自主宿主可借鉴其字段拆分，但不必照搬其私有字段。

---

## 7. 对自主宿主/CLI 设计的落地建议

### 7.1 推荐执行器抽象

```text
SolverExecutor
  prepare(workdir, snapshot)      -> artifact_manifest
  submit(manifest, resources)     -> execution_id
  query(execution_id)             -> {state, progress, hpcJobId, subStatus}
  cancel(execution_id, reason)
  requeue(execution_id)
  finish(execution_id)
  listNodes() / listTemplates()
  collect(execution_id)           -> result_manifest
```

### 7.2 URL 模板（仅基于已证实片段）

```text
GET  {base}/WindowsHPC/Job/{jobId}/Tasks?api-version=2012-11-01.4.0...
POST {base}/WindowsHPC/Job/{jobId}/Submit?api-version=2012-11-01.4.0
POST {base}/WindowsHPC/Job/{jobId}/Cancel?api-version=2012-11-01.4.0
POST {base}/WindowsHPC/Job/{jobId}/Requeue?api-version=2012-11-01.4.0
POST {base}/WindowsHPC/Job/{jobId}/Priority?api-version=2012-11-01.4.0
GET  {base}/WindowsHPC/JobTemplates?api-version=2012-11-01.4.0
GET  {base}/WindowsHPC/Version?api-version=2012-11-01.4.0
```

> 上述模板是“资源片段的组合建议”，不是 MUP 完整 URL 抓包还原。路径大小写、斜杠、OData 查询串编码和 HTTP 谓词需真 HPC/抓包确认。

### 7.3 请求体字段模板

按方法体可见的属性名，可先保留最小字段集：

```json
{
  "Name": "<job name>",
  "Owner": "<owner>",
  "Priority": "<priority>",
  "Project": "<project>",
  "JobTemplate": "<template>",
  "UserName": "<user>",
  "Password": "{{SECRET_*}}",
  "ParentJobIds": [],
  "ChildJobIds": [],
  "EstimatedProcessMemory": "<memory>",
  "CustomProperties": { "CASE|": "<case>", "CASEID|": "<caseId>", "RUNNING|": "<running>" },
  "Properties": { "Id": "<id>", "State": "<state>", "SubmitTime": "<time>", "StartTime": "<time>", "ErrorMessage": "<message>" },
  "EnvVariables": {}
}
```

注意：本模板只表示 MUP 程序集内出现过的字段名，不表示所有字段都必须发送，也不包含任何真实凭据。凭据占位符保留 REA 风格 `{{SECRET_*}}`。

### 7.4 状态映射建议

自主执行器建议维护三层状态：

```text
externalState: HPC JobState（未知完整枚举，仅知 RUNNING / JobState eq {0} / 256 / 512）
executionState: MUP ComputationStatus（10 值枚举，见 6.1）
businessState: 自定义术态（例如 PREPARED / SUBMITTED / SOLVING / POSTPROCESSING / DONE / FAILED）
```

不要直接把 HPC JobState 当业务状态；MUP 自己就分离了 `_Status`、`_HPCStatus`、`_SubStatus`。

---

## 8. 仍未解问题

- 完整 HTTP URL 字符串拼接路径：当前方法是分段数组，尚未恢复格式化器最终模板。
- `HTTP method`（GET/POST/PUT/DELETE）与 REST 动作谓词需抓包或更深 IL 确认。
- HPC JobState 数值到 `ComputationStatus` 的完整映射；`256`/`512` 只可强推断为失败/取消类。
- WebSocket `progress` 的单位与是否单调递增。
- `HPCRestJobProperties` / `HPCRestTaskProperties` / `HPCRestNodeProperties` 的完整字段表和类型。
- `MTDHPCRestService` 的 NotImplemented 方法是否由外部派生类覆盖实现。

---

## 9. 与既有文档的关系

- 资源词表与 WS 字面量：`docs/04-调研与对标/MUP_CFD状态机与HPC_REST_WS补遗_REA_20261201.md`
- 宿主化总体判断：`docs/04-调研与对标/MUP_CFD宿主化总体判断与路线图_REA综合_20261201.md`
- 反射薄宿主原型：`docs/04-调研与对标/MUP_CFD薄宿主原型与真实下发链_证据复核_20261201.md`
