# 会话沉淀：MUP CFD 状态与错误码字典（2026-12-01）

## 本轮动作

1. 对 `MTDComputationController.dll` 的 `ComputationStatus` / `ComputationStatuses` 做 REA 定向取证。
2. 对 `MTDCFDServices.dll` 的 `MTDXmlLogoutServices` 做定向字符串复核。
3. 对 `DASCFDServices.dll` 的 `DASPostCFDBlock` / `DASCFDErrorServices` 做定向字符串与调用边取证。
4. 对 `DASSolver_1.2.3.exe` 做只读字节字符串扫描。
5. 交叉引用历史执行单与澄清回复，整理状态/错误码字典与终态判定伪代码。

## 关键发现

- `ComputationStatuses.cctor` 直接给出四组集合：`Cancellable={4,2,0}`、`Valid={9,8}`、`Finished={9,8,7,6}`、`ConvergenceDisplayable={9,4,8,6}`。
- `IsInvalid` 的逻辑是“非完成且非有效”；完成不等于成功，有效也不等于成功。
- logout 直接字段仍为 7 个，`percent` 需保留为第 8 个进度字段。
- `DASCFDErrorServices` 发现错误码模式 `^[0-9]{4}$`、`^[HPC0-9]{4,5}[#]`、`[|][0-9]*[|]` 与前缀 `DASCFDService_Error_`。
- `2020` 已证实为许可失败分支；`2003` / `2025` 仍需完整语义。
- `HPC02` 由客户端生成，可能是真实 task 失败，也可能是残留错误码复读；终态判定必须结合 logout 与结果文件家族。
- `1000#Cancelled` 是客户端取消标记，不是 HPC 原因；即使 `ExecutionStatus=2` 也要判取消。
- 原生 solver 字符串确认 `CALCUL_log_out_` / `PROGRESS` / `WARNING` / `ERROR` / `END` / `message` / `status` / `licence` / `HASP` / `NO_TRACE` / `stopjob_`。

## 仍缺

- `2003` / `2025` 完整语义。
- `status` 字符串到枚举数值的完整映射。
- `PROGRESS/WARNING/ERROR/END` 与字段出现规则。
- HPC01 / HPC99# 的精确资源键。
- 原生函数级反编译路径。

## 边界

- 未启动 MUP/CFD、未访问 HPC、未改授权、未绕过 HASP/Sentinel。
- 未写入真实密钥、口令、连接串、客户数据或本机绝对路径。
- 未修改 README；未提交 git；未改代码。
