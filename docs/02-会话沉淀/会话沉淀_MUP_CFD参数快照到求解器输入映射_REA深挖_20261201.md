# 会话沉淀：MUP CFD 参数快照到求解器输入映射 REA 深挖（2026-12-01）

## 本轮目标

继续回答“宿主预设置后能否调用 MUP 原生求解器/调度器”，本轮聚焦：

1. 40 个 `DAS_*` + 77 个 `NSParameters_*` 参数快照如何进入求解器输入；
2. 真实 `DASSolver_1.2.3.exe` 启动命令行能恢复到什么程度；
3. 参数对象、执行块、HPC 作业参数之间的边界。

## 过程

1. 读取历史执行单与澄清回复，定位 `Launch ... DASSolver_1.2.3.exe` 日志。
2. 对 `MTDCFDServices.dll` 定向 REA：`MTDCFDExecutionParameters`、`MTDComputationOrography`。
3. 对 `DASCFDServices.dll` 定向 REA：`DAS.Computation.Services.Execution.DASCFDComputationSequenceFactory`。
4. 分页读取 methods、user_strings、call_edges，整理参数读取与执行块装配链。
5. 对照 `mup_cfd_import.py` 的 `GOLDEN_DAS_KEYS`、`GOLDEN_NS_KEYS`，按“已证实/强推断/未知”分级落盘。

## 关键结论

- `MTDCFDExecutionParameters` 只有 7 个上下文字段，不是 117 键字典容器。
- `DASCFDComputationSequenceFactory` 才是参数对象到执行块的装配点。
- `NumberThreads` → `TaskRessources.NumberOfCores` 是明确的资源映射。
- `InitialResolutionH/V`、`NSParameters.Falsdt/Falsdtk`、`NumberIterations`、`NutMin`、`Direction/Stability` 被序列工厂直接读取。
- `DAS_ExePath` 未在该序列工厂中直接读出；HPC 使用 `MTDUserParametersHPC.ExePath`。
- 真实 argv 只恢复部分：`"1" "0" "<field-init-token> XYGRID_0452.grd" "1" "NO…"`。
- 117 键到 XML 节点的逐项映射仍未恢复，不应假设宿主可以自行拼完整 solver CLI。
- 推荐继续走“宿主预设置 + MUP 调度入口/序列工厂 + 完成门”的路线。

## 产出

- `docs/04-调研与对标/MUP_CFD参数快照到求解器输入映射_REA深挖_20261201.md`

## 边界与合规

- 未启动 MUP/CFD、未访问 HPC、未改授权、未绕过 HASP/Sentinel。
- 文档未写真实口令、连接串、许可证内容、客户数据或本机绝对路径。
- 未提交 git。

