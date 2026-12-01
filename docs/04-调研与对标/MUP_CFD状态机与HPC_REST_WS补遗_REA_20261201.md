# MUP CFD 状态机与 HPC REST/WS 补遗（REA，2026-12-01）

> 目的：补齐上一轮 `MUP_CFD架构与调度链_REA深挖_20261201.md` 标记的未解项：计算状态机方法级归属、HPC REST URL/资源模板、WebSocket 推送字段。本文只做静态合法分析，不访问 HPC、不登录系统、不执行计算。

---

## 1. 结论摘要

REA 对 `MTDComputationController.dll` 与 `HPCClientServerRest.dll` 的元数据、类型表和用户字符串取证，进一步确认：

- MUP 的计算状态机不是隐藏字符串，而是显式枚举 `MTDComputationService.ComputationStatus`。
- HPC 侧存在两套服务适配：通用 `HPCRestService` / `HPCRestServiceBase` 与 MUP 定制 `MTDHPCRestService`。
- HPC REST 使用 Windows HPC 2012-11-01.4.0 API 风格；可见资源包括 `Jobs`、`Job`、`Tasks`、`Task`、`SubTask`、`Cancel`、`Nodes`、`NodeGroups`、`JobTemplates`、`Clusters`、`ActiveHeadnode`。
- WebSocket 消息不是泛化 socket，而是带 `type=UpdateList`、`datas`、`id`、`state`、`progress` 的作业状态推送。
- 取消/停止语义有用户触发、任务失败、刷新超时三类独立日志。

---

## 2. `MTDComputationController.dll` 状态机

### 2.1 类型表

关键类型：

- `MTDComputationService.ComputationStatus`：枚举，11 个字段。
- `MTDComputationService.ComputationStatuses`：静态辅助类，4 个字段、6 个方法。
- `MTDComputationService.ISolverController`：求解器控制器接口，11 个方法。
- `MTDComputationService.IDispatcherController` / `MTDDispatcherController`：调度控制器接口和实现。
- `MTDComputationService.MTDComputationControllerObject`：计算控制器主体，43 个字段、112 个方法。
- `MTDComputationService.MTDSolverController<T>`：泛型求解器控制器，11 个字段、41 个方法。
- `MTDComputationService.MTDComputationHPCInformation`：HPC 信息载体，14 个字段、29 个方法。

### 2.2 状态字面量

用户字符串明确出现：

- `ComputationStatus_Cancelled`
- `ComputationStatus_Configuring`
- `ComputationStatus_Failed`
- `ComputationStatus_NotLaunched`
- `ComputationStatus_Ok`
- `ComputationStatus_Queued`
- `ComputationStatus_Running`

因此可确认 MUP 计算控制器至少有七态：

```text
NotLaunched → Configuring → Queued → Running → Ok
                                  ↘ Failed
                                  ↘ Cancelled
```

这与上一轮的 `NotLaunched/Configuring/Queued/Running/Ok/Failed/Cancelled` 结论一致，但本轮把它绑定到了具体枚举类型 `ComputationStatus`。

### 2.3 控制器行为线索

字符串还包括：

- `UpdateInfo for controller : `
- `No Job found on HPC to update`
- `Reconnect for controller : `
- `Reconnect WITHOUT JOB LIST for controller : `
- `Computation already started . Status: {0}`
- `avoid run task already launched ({0}) => message {1}`
- `The Job Scheduler service determines the candidate node list using ... NodeGroup, RequestedNodes, MinMemoryPerNode, MaxMemoryPerNode, MinCoresPerNode, MaxCoresPerNode, and ExcludedNodes.`
- `SolverControllerObjectNotLoaded`
- `SolverControllerValidationError`
- `elevation` / `postcfd` / `unreferenced job name`

含义：

1. 控制器会周期性 update，从 HPC 拉回作业状态。
2. 重连分“带 job list”和“不带 job list”两条路径。
3. 启动前会防止同一任务重复运行。
4. 节点选择受 NodeGroup、内存、核数、排除节点等约束。
5. 求解器控制器对象未加载或校验失败是独立错误类别。
6. 作业名带 `elevation`、`postcfd` 等阶段标签，印证作业编排多阶段性。

---

## 3. `HPCClientServerRest.dll` REST 资源图

### 3.1 关键类型

- `HPC.ClientServer.Rest.HPCJobProviderRest`：38 个方法。
- `HPC.ClientServer.Rest.HPCRestService`：43 个方法。
- `HPC.ClientServer.Rest.HPCRestServiceBase`：20 个方法。
- `HPC.ClientServer.Rest.MTDHPCRestService`：MUP 定制 REST 服务，46 个方法。
- `HPC.ClientServer.Rest.IHPCRestParametersProvider`：参数提供者接口。
- `HPC.ClientServer.Rest.Data.HPCRestJobProperties`：63 个字段、128 个方法。
- `HPC.ClientServer.Rest.Data.HPCRestNodeProperties`：18 个字段、38 个方法。
- `HPC.ClientServer.Rest.Data.HPCRestTaskProperties`：27 个字段、56 个方法。
- `HPC.ClientServer.Rest.Data.Communication.HPCRestProperty` / `HPCRestPropertyObjectConverter` / `HPCRestPropertyConverter`：REST 属性序列化层。

### 3.2 版本和基础参数

- `api-version`
- `2012-11-01.4.0`
- `headNodeUri`
- `WindowsHPC`
- `ClusterName`
- `service`

说明 MUP 对接的是 Windows HPC REST API，且版本字符串被固化在程序集中。

### 3.3 资源路径/实体名

可见 REST 资源与实体：

- `Job` / `Jobs`
- `Tasks` / `Task` / `SubTask`
- `Cancel`
- `Forced`
- `Nodes` / `Node` / `NodeGroups` / `NodeGroup`
- `JobTemplates` / `JobTemplate`
- `Clusters` / `ActiveHeadnode`
- `Version`
- `Submit` / `Requeue` / `FinishJob`
- `Properties` / `CustomProperties` / `Names` / `EnvVariables`

可恢复的查询参数：

- `$filter`
- `SortJobsBy`
- `RowsPerRead`
- `x-ms-continuation-QueryId`
- `QueryId`
- `Render` / `RestPropRender`
- `ExpandParametric`

作业字段：

- `Id`
- `Project`
- `SubmitTime`
- `State`
- `ErrorMessage`
- `StartTime`
- `Priority`
- `ParentJobIds`
- `ChildJobIds`
- `EstimatedProcessMemory`
- `Owner`

这些足以支撑一个**自主 HPC 执行器的资源模型设计**，但不足以证明 MUP 实际拼接出的完整 URL 字符串；URL 模板仍需在 Ghidra/IL 方法级恢复或运行时抓包确认。

### 3.4 作业操作语义

字符串：

- `Launch Computation`
- `Cleaning job`
- `SubmitJob - Should provide user and pswd`
- `cancel by User`
- `stopped by User`
- `Stop failed : `
- `Refresh HPC REST timeout ({0}) for job {1}`
- `MTD HPC Rest Service : get all job for case`
- `Microsoft HPC Rest Service : get all job for case`
- `CASE|` / `CASEID|` / `RUNNING|`
- `JobState eq {0}`

含义：

- 提交作业需要用户与密码上下文；凭据不落在本文档中。
- 取消分为用户 cancel 与用户 stop；stop 失败单独记录。
- 作业查询按 case 过滤，`CASE|` 与 `CASEID|` 像自定义属性前缀。
- `JobState eq {0}` 表明状态过滤通过 OData `$filter` 构造。
- REST 刷新超时按作业单独记录。

---

## 4. WebSocket 推送协议

字符串：

- `Unable to connect to webSocket service on [`
- `WS.HPC`
- `Job {0} as already been register for WS`
- `Unexpected type message from WS`
- `type`
- `UpdateList`
- `datas`
- `id`
- `state`
- `progress`
- `Job {0} Not register for this instance`
- `Unable to get/cast JArray from datas properties`
- `application/json`

可恢复的消息模型：

```json
{
  "type": "UpdateList",
  "datas": [
    {
      "id": "<job id>",
      "state": "<job state>",
      "progress": "<progress value>"
    }
  ]
}
```

注意：这是根据字面量和类型名推断的**消息形状**，不是从抓包得到的真实报文。字段 `type`、`datas`、`id`、`state`、`progress` 是实证字符串；JSON 层级是合理推断。

---

## 5. 对自主 CFD 执行器的设计启发

1. **状态机先于进程**：用显式枚举管理 `NotLaunched/Configuring/Queued/Running/Ok/Failed/Cancelled`，不要把 OS 进程状态当业务状态。
2. **REST 资源模型可借鉴**：Job、Task、SubTask、NodeGroup、JobTemplate、Properties、CustomProperties 的分层适合 HPC 执行器。
3. **WS 与 REST 互补**：REST 用于提交/查询/取消，WS 用于 `state/progress` 推送；自主软件可设计同类双通道。
4. **重连必须显式建模**：MUP 有带 job list 与不带 job list 两种 reconnect，说明恢复流程不是简单重试。
5. **超时按作业记录**：`Refresh HPC REST timeout ({0}) for job {1}` 值得在自主执行器中做成结构化事件。
6. **自定义属性承担业务归属**：`CASE|` / `CASEID|` / `RUNNING|` 显示 HPC 作业上挂了 MUP 业务标签；自主软件也应把 case/execution id 写入作业元数据。

---

## 6. 仍未解决

- 完整 URL 拼接模板（静态字符串未给出完整路径）。
- `ComputationStatuses` 六个方法的具体状态转换规则。
- `MTDHPCRestService` 46 个方法与具体 REST 端点的映射。
- WebSocket 消息的真实样例与 `progress` 数值语义。
- 原生 solver 参数解析与 CFile XML 完整 schema。

---

## 7. 证据索引

- `MTDComputationController.dll`：31 types / 324 methods / 1115 call edges / 34 user strings。
- `HPCClientServerRest.dll`：33 types / 477 methods / 1157 call edges / 118 user strings。
- `docs/04-调研与对标/MUP_CFD架构与调度链_REA深挖_20261201.md`
