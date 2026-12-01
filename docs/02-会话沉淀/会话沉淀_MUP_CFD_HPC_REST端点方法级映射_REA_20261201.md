# 会话沉淀：MUP CFD HPC REST 端点方法级映射（REA，2026-12-01）

## 1. 本轮目标

承接任务线 D：在既有 HPC REST/WS 资源词表基础上，用 REA 只读静态证据补齐：

1. `HPCRestService` / `MTDHPCRestService` 的方法 → 端点片段映射；
2. `HPCJobProviderRest` 的封装职责与过滤语义；
3. `ComputationStatus` / `ComputationStatuses` 的状态机规则；
4. 对自主宿主/CLI 的可复用抽象与未解问题。

## 2. 执行过程

1. 核对工作区状态，确认 `docs/README.md` 已是主线修改，本轮不改 README。
2. 读取既有 `MUP_CFD状态机与HPC_REST_WS补遗_REA_20261201.md`，确认上轮结论边界。
3. 使用 `inspect_analysis_view` 复用 retained evidence：
   - `ev_8e4e335e57651cfb9497eba4988571d49592eae3c4727a1c9320717bbf3128f5`
   - `ev_786e8fe7c2d38cd6c781f4e1ea3439a5529a17da4310e7f8c9248947b5d13183`
   - `ev_ce7ac18c2f3408a89d68458a7b9b222e9927ffa933f9cd29c9f8cd2b3f401346`
4. 分页读取定向类型的 `methods` / `fields` / `user_strings`，用 `ldstr` 顺序定位资源路径片段与请求体键名。
5. 对 `newobj; throw` 方法体逐项标记 NotImplemented，避免把潜在能力误写为可用能力。
6. 汇总证据分级、URL 模板建议、字段模板建议与未解问题。

## 3. 关键发现

- HPC REST API 版本是 `2012-11-01.4.0`；构造基址时可见 `headNodeUri` 与 `WindowsHPC` 两段。
- `AddTask` / `CancelJob` / `CancelSubtask` / `RequeueJob` / `RequeueTask` / `RequeueSubtask` 的路径片段可由方法体 `ldstr` 数组顺序直接恢复。
- `SubmitJob` 走 `Job/{jobId}/Submit`；`ChangePriority` 走 `Job/{jobId}/Priority`，body 属性名为 `Priority`。
- `SetJobCustomProperties` / `SetTaskCustomProperties` 的 body key 是 `keysAndValues`；`SetJobEnvironmentVariables` / `SetTaskEnvironmentVariables` 使用 `EnvVariables` 资源段。
- `GetJobList` 明确使用 `sort`、`jobStates`、`running`、`CASE`、`caseId`、`CASEID|`、`RUNNING|` 等过滤词；`JobState eq {0}` 说明 OData `$filter` 形态。
- `HPCJobProviderRest` 是封装/事件分发层，`SupportWebSocket`、`RegisterWebSocketMonitoringJob`、`GetJobTemplates`、`GetJob` 均委托内部 `service`。
- `GetAllRunningJobs` 使用 `RUNNING|` 过滤；`GetAllFailedOrCanceledJobs` 构造 `{256, 512}` 状态数组，强推断为失败/取消类。
- `MTDHPCRestService` 中 15 个方法明确是 `newobj; throw`，包括节点/子任务/属性/环境变量等能力，说明这些能力在当前定制服务中不可用。
- `ComputationStatus` 共 10 值：`Configuring/NotLaunched/Queued/Repairing/Running/Finishing/Failed/Cancelled/Stopped/Ok`。
- `ComputationStatuses` 的四个集合已核定；`IsInvalid` 的真实 IL 语义是“可取消且非 ValidStatuses”，需要按字面保留。
- `MTDComputationControllerObject` 同时维护 `_Status`、`_HPCStatus`、`_SubStatus`，说明状态应分层建模，不宜把 HPC 状态直接当业务状态。

## 4. 沉淀产物

- 主文档：`docs/04-调研与对标/MUP_CFD_HPC_REST端点方法级映射_REA_20261201.md`
- 本会话记录：`docs/02-会话沉淀/会话沉淀_MUP_CFD_HPC_REST端点方法级映射_REA_20261201.md`

## 5. 约束遵守情况

- 未启动 MUP/CFD，未访问 HPC/网络。
- 未读取或修改许可证内容，未绕过 HASP/Sentinel。
- 未写真实主机名、用户名、口令、连接串或本机绝对路径；使用 `<headNodeUri>` / `<base>` 等占位符。
- REA 的 `{{SECRET_*}}` 占位符原样保留。
- 未修改 `docs/README.md`，未提交 git。

## 6. 后续建议

1. 如需完整 URL 模板，继续做函数级 IL 恢复或运行时抓包，目标锁定 URL formatter 方法。
2. 如需确认 HTTP method，优先抓一次合法提交/取消/查询的 REST 流量。
3. 如需字段模板完整化，定向读取 `HPCRestJobProperties` / `HPCRestTaskProperties` / `HPCRestNodeProperties` 的字段与方法。
4. 自主宿主实现应先做 `prepare/submit/query/cancel/collect` 五方法闭环，再扩展 `requeue/finish/listNodes/listTemplates`。
