# 会话沉淀：MUP CFD 宿主化与求解器 CLI 调用可行性 REA 挖掘（2026-12-01）

## 背景

用户提出：是否可以仿照 MUP 设计一个宿主程序，在计算前做 CFD 预设置，然后调用 MUP 原生求解器，或通过改写 CLI 接口调用 CFD。要求继续用 REA 深入挖掘。

## 过程

1. 明确边界：只研究合法集成面（安装目录、配置、托管程序集元数据、原生求解器字符串、现有自动化脚本），不研究绕过 HASP/Sentinel 授权。
2. 清点安装目录，发现 `MTDCLIApplication.dll`、`DASCFDController.dll`、`MTDCFDServices.dll`、`PROD_default_parameters.ini`、`MUPHPCRunner.exe` 配置等宿主化线索。
3. REA 检查 `MTDCLIApplication.dll`：11 types / 51 methods，字符串含 `Usage:`、`--`、`[options]`、`Command usage:`；只证明通用 CLI 框架，未证明已有 CFD 子命令。
4. REA 检查 `MTDCFDServices.dll`：定位 `MTDCFDExecutionParameters`、`MTDComputationOrography`、`MTDCFDComputationSequenceFactory`、`CfileXmlWriter`、`UrbanCfileXmlWriter`；字符串含 `createSurfacicMeshFile()`、`Launch ... with log`、`STOPJOB_`、`calcul_point`、XML log 字段；调用边含 `Process`、`FileSystemWatcher`、`DataSet.ReadXml`、`ResolveFileAsync`。
5. REA 检查 `DASCFDController.dll`：字符串含 `CFDJobName`、`AtlasJobName`、`ElevationJobName`、`Updated from HPC`、`Memory estimation` 等，证明生产侧是作业编排状态机。
6. 静态检索 `DASSolver_1.2.3.exe` 字符串：文件驱动约定明显（`cfile/`、`/site`、`calcul_parameter.xml`、`NSparameters.xml`、`CALCUL_log_out_*.xml`、`FIELD_FILES/`、`RESULT_FILES/`、`stopjob_`）；不能把 exe 当普通 CLI。
7. 对照仓库现有 `mup_cfd_import.py` / `mup_completion.py`：前者只建对象不启动求解器，后者 solver 进程仅作诊断；与“薄宿主 + MUP 自身调度 + 结果观测”方案吻合。

## 结论

- 可以做宿主，但推荐做“薄宿主/编排宿主”：宿主负责参数预设置、对象/输入准备、授权预检、结果观测与回收；真正求解优先交给 MUP 自身调度入口。
- 直接调用 `DASSolver_1.2.3.exe` 理论上可能，但当前缺少完整 CLI/输入契约，且授权与文件协议是硬约束；不作为第一步。
- `MTDCLIApplication.dll` 可作为 CLI 外壳参考，不是现成 CFD CLI。
- 当前最大阻塞仍是有效许可 feature，其次才是 CFile/XML schema 与真实成功算例输入证据；硬件不是已证实瓶颈。
- 生产内网必须继续走 HPC 路线；本机 solver 只用于逆向取证、受控验证和恢复流程。

## 下一步

1. 许可证管理员确认 `LaunchCFD` / HPC feature。
2. 找一个真实成功算例，抓工作目录、CFile XML、参数 XML、log XML、结果文件清单。
3. 用 REA 分页细读 `CfileXmlWriter` / `UrbanCfileXmlWriter`，恢复 XML 写入顺序。
4. 检查 `MUPSmartClient.exe` / `MUPAdminTool64.exe` / `MTDCLIApplication.dll` 是否有隐藏命令入口；目前未确认官方 CFD CLI。

## 产出文件

- `docs/04-调研与对标/MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md`
- 本文：`docs/02-会话沉淀/会话沉淀_MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md`
