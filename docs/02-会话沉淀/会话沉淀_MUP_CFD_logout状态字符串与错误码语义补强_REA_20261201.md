# 会话沉淀：MUP CFD logout 状态字符串与错误码语义补强（REA，2026-12-01）

## 背景

继续用 REA 深挖 MUP CFD，目标是闭合 logout `status` 字符串到 `ComputationStatus` 的映射、`2003/2025` 错误码语义，以及 `PROGRESS/WARNING/ERROR/END` 与 logout 字段出现规则。沿用只读静态分析边界：不启动 MUP/CFD、不访问 HPC、不改授权、不绕过 HASP/Sentinel。

## 执行过程

1. 定位 `<MUP安装目录>` 下 `MTDComputationController.dll`、`MTDCFDServices.dll`、`DASCFDServices.dll`，核对 SHA-256/MVID 与既有报告一致。
2. 用 REA `inspect_managed_members` 定向分析 `ComputationStatus`、`ComputationStatuses`、`MTDSolverController<T>`、`MTDXmlLogoutServices`、`DASCFDErrorServices`、`DASPostCFDBlock`、`I18n.Translations`。
3. 用 `inspect_analysis_view` 分页核对 methods、fields、user_strings、call_edges 与 CIL 锚点。
4. 将新证据与既有状态字典对账：修正 `2003/2025` 资源键缺口，补充 `HPC01/HPC02/HPC99#` 生成规则，确认 `IsInvalid` 语义。
5. 新增专题报告，不修改 README、其它文档或代码，不提交 git。

## 新增结论

- `MTDXmlLogoutServices` 的 7 个直接字段与读取顺序再次由 CIL 锚点确认；`status` 通过 `Enum.Parse` 解析，但具体枚举名字符串仍未恢复。
- `I18n.Translations` 完整恢复 28 个资源键，`2003` 对应 `DASPostCFDBlock_Error_CalculExeFinishAbnormalyDivergenceAdditionalIterations`，`2025` 对应 `DASPostCFDBlock_Error_CalculExeFinishAbnormalyNotEnoughMemoryAvailable`。
- `DASPostCFDBlock.checkLogout` 的 call edges 显示 `2020/2003/2025` 分别写入不同的 `Outputs.ErrorCode` 资源键。
- `MTDSolverController<T>.GetCommonHPCError` 确认 `HPC01`、`HPC02`、`HPC99#...` 的生成条件与输入片段。
- `MTDSolverController<T>.GetJobStatus` 给出 HPC JobState 到业务状态的部分映射：128→9、256→6、512→7、16/32/64/1024→4；这条链路与 logout `status` 字符串解析相互独立。
- `IsInvalid` 再次确认为“非 Finished 且非 Valid”；旧称“可取消且非 Valid”已废弃。
- `PROGRESS/WARNING/ERROR/END` 仍缺字段出现规则，只能把事件类型与字段字典解耦处理。

## 影响与后续

- 自主宿主错误码字典应纳入 `2003/2025/HPC01/HPC02/NoResultAvailable/InitializationFieldFileNotFound` 等资源键层级。
- 完成门仍坚持 controller `FinalStatus` → logout `message/status` → 结果文件族三层判定；`Stopped(8)` 不直接等于业务成功。
- 下一步应继续定位 `ExecutionEndedCallback` 所属类型，确认 `1000#Cancelled` 写入路径，并寻找真实 logout 样本确认 `status` 文本。

## 边界

- 未启动 MUP/CFD，未访问 HPC，未改授权，未绕过 HASP/Sentinel。
- 未写真实安装绝对路径、GUID、口令、许可证内容、客户数据或资源文案值；REA 的 `{{SECRET_*}}` 原样保留。
- 未改 README、其它文档或代码，未提交 git。

## 产出

- `docs/04-调研与对标/MUP_CFD_logout状态字符串与错误码语义补强_REA_20261201.md`
