# 会话沉淀：MUP CFD 架构与调度链 REA 深挖（2026-12-01）

## 背景

任务线 A 服务于两个目标：当前 WT 自动化借鉴，以及后续仿照 MUP/WindSimPro 设计自主 CFD 软件（套壳或二次开发）。在既有授权门禁和宿主化报告基础上，继续静态取证架构与调度链。

## 过程

1. 审阅既有两份报告，避免重复。
2. 清点 MUP 安装目录相关程序集：`MTDComputationController.dll`、`MeteodynTasks.dll`、`HPCClientServer.dll`、`HPCClientServerRest.dll`、`MUPSmartClientHPC.dll`、`DASCFDServices.dll`。
3. 用 REA `inspect_managed_artifact` / `inspect_managed_members` / `inspect_analysis_view` 获取元数据规模、调用边和 user strings。
4. 从 `MeteodynTasks.dll` 发现核心/内存受限 scheduler、并行/条件 block、优先级和取消语义。
5. 从 `MTDComputationController.dll` 发现 `NotLaunched/Configuring/Queued/Running/Ok/Failed/Cancelled` 状态和 HPC 重连/update job。
6. 从 `HPCClientServer*.dll` / `MUPSmartClientHPC.dll` 发现 Windows HPC/CCP 环境变量、REST 资源和 WebSocket 状态推送。
7. 从 `DASCFDServices.dll` 发现 DAS 参数键名、前处理阶段和结果文件模式。

## 结论

- MUP CFD 是五层架构：UI/对象、业务控制器、通用任务调度、执行适配、HPC 适配。
- 自研软件最有价值的是复刻接口边界和状态语义，而不是复制 UI。
- WT 自动化可补充阶段日志观测点和结果文件模式清单；完成判定仍以对象状态与 logout/结果文件为主。
- 若直接二次开发，优先候选程序集是 `DASCFDServices`、`MTDCFDServices`、`MeteodynTasks`、`MTDComputationController`，但迁移成本高，需要内部模型/文件服务/Vault 支持。

## 产出

- `docs/04-调研与对标/MUP_CFD架构与调度链_REA深挖_20261201.md`
- 本文
