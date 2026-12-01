# 会话沉淀：MUP CFD 命令行入口与模块注册机制 REA 深挖（2026-12-01）

## 背景

继续验证用户提出的“仿照 MUP 设计宿主程序、改写 CLI 接口调用 CFD 求解器”方案，重点排查是否存在隐藏 CFD 命令入口或反射注册命令。

## 过程

1. 复核既有授权、架构、IO、宿主化报告与 README 索引。
2. 静态扫描安装目录中引用 `MTD.CLI.Application` / `CLIApplication` 的程序集，定位 `MTDCLIModuleApplication.dll` 与 `MTDManagementCommand.dll`。
3. 用 REA 检查 `MTDCLIApplication.dll`、`MTDCLIModuleApplication.dll`、`MTDManagementCommand.dll`、`MUPManagementTool64.exe`。
4. 用 REA 检查 `MUPSmartClient.exe` / `MUPAdminTool64.exe` 的模块发现正则与启动调用边。
5. 清点安装根目录 exe，确认没有独立 CFD CLI exe。

## 结论

- MUP 有通用 CLI 框架和模块注册机制，但现有命令集合是管理维护类，不是 CFD 启动类。
- `MUPManagementTool64.exe` 用 `MUPModuleManagement.*.dll` 过滤器加载管理模块。
- `MUPSmartClient.exe` / `MUPAdminTool64.exe` 是 WPF 模块容器宿主，不是求解 CLI。
- “改写 CLI 接口”只能作为自建 CLI 外壳方案，不能宣称复用 MUP 官方 CFD CLI。

## 产出

- `docs/04-调研与对标/MUP_CFD命令行入口与模块注册机制_REA深挖_20261201.md`
- 本文
