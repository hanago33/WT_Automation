# 会话沉淀：MUP CFD 求解器实参与后处理错误码补遗（2026-12-01）

## 本轮动作

1. 核对既有 REA 报告与三个子代理状态；授权边界线已完成，CFile schema 与参数映射线继续并行。
2. 只读盘点本机 MUP 程序集：`MTDCFDServices.dll`、`DASCFDServices.dll` 存在；未发现本机成功算例工作目录。
3. 对 `DASCFDServices.dll` 做 REA summary 与定向类型取证：
   - 全程序集：148 types / 393 fields / 745 methods / 5189 call edges / 174 user strings；
   - `DASCFDComputationSequenceFactory` + `DASCFDExecutionParameters`：21 fields / 49 methods / 346 call edges；
   - `DASPostCFDBlock`：5 methods / 65 call edges / 5 user strings。
4. 从历史 IL/日志复核中恢复脱敏后的求解器实参模板：
   `"<cfdId>" "0" "<grdFile>" "<procId>" "NO_TRACE"`。
5. 将本轮发现沉淀为 `docs/04-调研与对标/MUP_CFD求解器实参与后处理错误码补遗_REA_20261201.md`。

## 关键结论

- 求解器有内部实参契约，但没有证据表明它是公开 CLI；裸调仍需复刻 GRD/DR/工作目录/授权会话/logout/后处理。
- `DASCFDExecutionParameters` 是宿主预设置对象的真实边界，包含 GRD/ROUGGRD/INLETGRD、Micro* 文件集合、自动收敛参数、会话函数与清理标志。
- `DASCFDComputationSequenceFactory` 证明计算是块序列；本地/HPC 由 executor 注入决定。
- `DASPostCFDBlock` 读取 logout 的 `message`，`2020` 为许可失败分支，`2025` 为另一错误分支。
- 终态判定不能只看 solver 进程退出码；必须结合 controller 状态、logout 错误码与结果文件家族。

## 后续建议

- 等 CFile schema 子代理恢复 XML 层级后，与本文的参数对象合并成“宿主内部数据模型”。
- 等参数映射子代理完成 40/77 键映射后，补充 `GetAcParamFromUsersParameter` 的七入参来源。
- 若后续获得合法成功算例工作目录，只读采集 CFile/参数 XML/logout/结果清单，用于验证本文静态推断。

## 边界

- 未启动 MUP/CFD、未访问 HPC、未改授权、未绕过 HASP/Sentinel。
- 未写入真实密钥、连接串、许可证内容、客户数据或本机绝对路径。
- 未提交 git，未改代码。
