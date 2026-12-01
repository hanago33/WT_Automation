# 会话沉淀：MUP CFD 原生求解器入口与模块边界复核（2026-12-01）

## 任务

复核宿主能否直接 CLI 调 `DASSolver_1.2.3.exe`，并用 REA 补充原生导入/导出、托管到原生边界、PE 约束与风险清单。

## 过程

1. 先读既有 CFD REA 报告，汇总已知 argv 模板、HASP 导入结论和 Ghidra provider 不可用边界。
2. 用注册表只读定位 `<MUP安装目录>`，随后对 `<MUP安装目录>\BIN\DASSolver_1.2.3.exe` 调用 REA `inspect_pe_imports`、`inspect_native_exports`、`inspect_pe_load_config`、`inspect_pe_resources`。
3. 对 `<MUP安装目录>\BIN\hasp_windows_x64_mdyn.dll` 调用 REA `inspect_native_exports` 并用 `inspect_analysis_view` 抽取求解器导入序号对应的导出名。
4. 对 `MTDCFDServices.dll`、`DASCFDServices.dll`、`DASCFDController.dll`、`MTDLicenceModel.dll` 调用 REA `inspect_managed_native_boundaries`，检查 ModuleRef、P/Invoke、native implementation。
5. 对照安装目录文件清单，确认 `<MUP安装目录>\BIN` 未观察到 `libiomp5md.dll`。
6. 新增专题报告，不修改 README，不提交。

## 关键发现

- `DASSolver_1.2.3.exe` 是 PE32+ x64 原生 EXE，无导出函数；只能按 argv + 工作目录文件协议调用，不能当 DLL 函数库。
- 导入表完整覆盖 4 DLL / 170 项；HASP 按序号导入 6 个 API：5/14/15/17/22/23，对应 `hasp_get_rtc`、`hasp_logout`、`hasp_read`、`hasp_write`、`hasp_get_info`、`hasp_login_scope`。
- `hasp_windows_x64_mdyn.dll` 导出 77 项，序号映射与求解器导入完全对上；授权依赖是静态事实，运行时成功与否仍未验证。
- 三个核心 CFD 托管程序集均无 ModuleRef/PInvoke/native implementation，说明 MUP 通过外部进程与文件协议调度求解器，而不是进程内原生调用。
- `libiomp5md.dll` 被导入但安装 `BIN` 目录未观察到，属于部署风险候选；不能夸大为已证实故障原因。
- load config 仅显示常规 CFG instrumentation 与 security cookie；资源表仅 RT_STRING，未发现专用 CFD 硬件门禁。
- 结论仍是薄宿主优先：宿主做预设置，MUP 调度入口负责真下发；裸 CLI 只作为长期逆向/受控实验。

## 边界与遗留

- 未启动 MUP/CFD，未访问 HPC，未改授权，未绕过 HASP/Sentinel。
- 未写真实绝对路径、口令、许可证内容或客户数据；文档中仅使用 `<MUP安装目录>` 和 REA 占位符。
- Ghidra 深度 provider 不可用，未做函数级反编译；argv 第二参数和 `NO_TRACE` 的完整原生语义仍未闭合。

## 产出

- `docs/04-调研与对标/MUP_CFD原生求解器入口与模块边界复核_REA_20261201.md`
- `docs/02-会话沉淀/会话沉淀_MUP_CFD原生求解器入口与模块边界复核_REA_20261201.md`
