# MUP CFD 命令行入口与模块注册机制 REA 深挖（2026-12-01）

> 目的：验证是否存在可直接启动 CFD 的隐藏命令入口、反射注册命令或可复用的 CLI 宿主机制，以回答“能否仿照 MUP 做宿主程序并改写一个 CLI 接口调用 CFD 求解器”。
> 边界：仅做静态、合法分析；不执行 MUP/CFD，不绕过 HASP/Sentinel，不修改许可状态，不读取真实许可证内容。REA 深度 Ghidra 本机仍不可用，因此不给出原生函数级伪代码。

---

## 1. 一句话结论

本机 MUP 确实存在一套可扩展的 CLI 框架和模块注册机制，但现有证据只证明它服务于**管理维护命令**，没有发现 CFD 计算子命令。具体表现为：

- `MTDCLIApplication.dll` 提供通用命令解析、usage 输出、命令注册与执行；
- `MTDCLIModuleApplication.dll` 提供按目录/过滤器发现模块、按依赖顺序初始化模块、让模块贡献可用/默认命令的机制；
- `MUPManagementTool64.exe` 是 CLI 宿主，加载 `MUPModuleManagement.*.dll`，并调用 `RegisterAvailableCommands`；
- `MTDManagementCommand.dll` 中恢复出的命令类集中在数据库备份/恢复、诊断、迁移、清理、站点删除、默认参数/文件填充等；
- `MUPSmartClient.exe` / `MUPAdminTool64.exe` 是 WPF 模块容器宿主，分别用 `MUPModule(?!AdminTool).*.dll` / `MUPModuleAdminTool.*.dll` 正则发现模块，不是命令行求解入口；
- 因此，“改写一个 CLI 接口调用 CFD”可行，但只能理解为**自建 CLI 外壳调用 MUP 自身调度入口/UI 流程**，而不是发现了 MUP 官方现成的 CFD CLI。

---

## 2. 取证对象与规模

| 程序集 | SHA-256 | 规模 | 作用判断 |
|---|---|---:|---|
| `MTDCLIApplication.dll` | `1d51ad0bf857b165603836604af54ceabb6c4bd77774e504efc75528d9c18b9c` | 11 types / 22 fields / 51 methods / 15 user strings | 通用 CLI 解析与命令执行框架 |
| `MTDCLIModuleApplication.dll` | `5d11ca92a49a2cce2197cc59cc0a5e9b966ac480e023fee8ba073d90501b9626` | 10 types / 7 fields / 31 methods / 10 user strings | CLI 模块发现、依赖排序、命令贡献接口 |
| `MTDManagementCommand.dll` | `8f748492b64cd8b4bade2cf5d3a3b2d121184ec708139b3f43698d3052f127e8` | 34 types / 111 fields / 220 methods / 244 user strings | 管理维护命令集合 |
| `MUPManagementTool64.exe` | `8c1b1316be001aaaf0db7f66d5721e60b210322ac25dbbe50119c673f9b8fe49` | 5 types / 6 fields / 21 methods / 3 user strings | CLI 宿主入口，加载管理模块 |
| `MUPSmartClient.exe` | `b03d44ae88c7fbf313caa92ab4996d3e5a819d2b2f1bedc272d0507e86e7498f` | 7 types / 16 fields / 28 methods / 6 user strings | WPF 智能客户端宿主 |
| `MUPAdminTool64.exe` | `24b2300ae3693217c81d914a9ae2e50a984c9e54f6934244cb24343ba26c4fa2` | 5 types / 8 fields / 22 methods / 8 user strings | WPF 管理工具宿主 |

> 元数据 token 是 build-local 坐标，仅在对应 SHA-256 与 MVID 下有意义。本文不记录真实密码、连接串或许可证内容。

---

## 3. 通用 CLI 框架：`MTDCLIApplication.dll`

### 3.1 关键类型

- `MTD.CLI.Application.CLIApplication`
- `MTD.CLI.Application.CLIApplicationDefaultArguments`
- `MTD.CLI.Application.CommandManagerExtensions`
- `MTD.CLI.Application.MTDArgumentParser`
- `MTD.CLI.Application.I18n.Translations`

### 3.2 关键字段与方法

`CLIApplication` 包含：

- `_log`
- `availableCommands`
- `defaultCommands`
- `_commandManager`
- `ArgumentsDefinitionType`
- `ArgumentParser`

方法包括：

- `RegisterAvailableCommands`
- `RegisterDefaultCommands`
- `CheckUsageAsked`
- `Run`
- `FindOutCommands`
- `ExecuteCommand`
- `GenerateUsageString`
- `GetLongNamedArgument`
- `GetShortNamedArgument`

### 3.3 用户字符串

恢复出的字面量只有通用 usage 格式：

- `Error: `
- `--`
- `-`
- `Usage: `
- `Command usage: `
- ` [options]`
- ` [--]`
- ` {0}`
- ` [{0}]`
- ` [...]`
- `  {0,-16}   {1}`
- `  -{0}, --{1,-10}   {2}`
- `  --{0,-14}   {1}`

**判断**：这是可复用的命令行框架，但程序集内没有任何 `cfd`、`launch`、`calculation`、`solver` 一类业务命令字面量。此前“MTDCLIApplication 仅通用 CLI 框架”的结论得到方法级确认。

---

## 4. CLI 模块注册机制：`MTDCLIModuleApplication.dll`

### 4.1 关键类型

- `MTD.CLI.Module.Application.IMTDModuleCli`
- `MTD.CLI.Module.Application.IMTDModuleHPCRunner`
- `MTD.CLI.Module.Application.IMTDModuleManagementTool`
- `MTD.CLI.Module.Application.MTDCLIApplication<T>`
- `MTD.CLI.Module.Application.MTDModuleCli`
- `MTD.CLI.Module.Application.MTDModuleHPCRunner`
- `MTD.CLI.Module.Application.MTDModuleManagementTool`

其中 `IMTDModuleCli` 声明：

- `GetAvailableCommands()`
- `GetDefaultCommands()`

这说明 CLI 命令是**由模块动态贡献**的，而不是硬编码在 CLI 宿主内。

### 4.2 模块发现与初始化

`MTDCLIApplication<T>` 包含：

- `ModuleContainer`
- `ModulesDirectory`
- `ModulesFilter`
- `Initialize`
- `InitializeModules`
- `InitializeServices`
- `PrepareModules`
- `GetModulesInternal`
- `DisplayModule`
- `SearchModulesFromDirectory`

调用边显示：

- `SearchModulesFromDirectory` → `MTDModuleFinder.FindModules`
- `PrepareModules` → `IMTDModuleContainer.get_Modules`
- `PrepareModules` → `MTDModuleDependency.GetModuleInDependencyOrder`
- `PrepareModules` → `IMTDModule.get_SubModules`
- `PrepareModules` → `MTDSubModuleAttribute.get_ParentModuleName`
- `DisplayModule` 输出 `Module` / `SubModule` 信息

字符串包括：

- `Initialize Modules`
- `Initialize Services`
- `The module container need to be initialized`
- `Search Modules`
- `SubModule`
- `Module`

**判断**：MUP 的 CLI 扩展点是“模块发现 + 依赖排序 + 命令贡献”，这是宿主化设计值得借鉴的机制；但它本身不等价于 CFD 命令。

---

## 5. CLI 宿主：`MUPManagementTool64.exe`

### 5.1 启动链

REA 恢复的调用边：

1. `Program.Main(string[])` → `new MUPManagementToolApplication()`
2. `MUPManagementToolApplication..ctor` → `new MTDManagementCLIApplication()`
3. `MUPManagementToolApplication..ctor` → `set_ModulesFilter("MUPModuleManagement.*.dll")`
4. `MUPManagementToolApplication.Initialize` → `RegisterAvailableCommands(typeof(...))`
5. `MUPManagementToolApplication.Initialize` → `MTDCLIApplication<T>.Initialize()`
6. `Program.Main` → `CLIApplication.Run(args)`

用户字符串：

- `MUPModuleManagement.*.dll`
- `MUP.ManagementTool.I18n.Translations`
- `MUPManagementTool.ini`

**判断**：这是明确的 CLI 宿主，且通过过滤器加载管理模块。它证明“外部 CLI 外壳 + 模块注册”模式存在，但宿主名和模块过滤器都指向 management，而非 CFD。

---

## 6. 命令集合：`MTDManagementCommand.dll`

### 6.1 恢复出的命令类

- `MTDCleanUpOrphanFiles`
- `MTDCleanUpVaultAndDatabase`
- `MTDDbBackup`
- `MTDDbRestore`
- `MTDDbDiagnostics`
- `MTDDbStatistics`
- `MTDDeleteSiteCommand`
- `MTDManagementCLIApplication`
- `MTDMigrateCommand`
- `MTDPopulate`
- `MTDPopulateAdmin`
- `MTDPopulateDefaultParameters`
- `MTDPopulateExchangeRate`
- `MTDPopulateFiles`
- `MTDSqlLocalDbInstance`

### 6.2 命令语义

用户字符串和 SQL 片段显示这些命令用于：

- 数据库备份/恢复；
- SQL Server / MySQL 连接与诊断；
- 数据库迁移；
- 孤儿文件清理；
- Vault 与数据库一致性清理；
- 删除站点；
- 填充管理员、默认参数、默认文件、汇率；
- 创建/检查 LocalDB 实例。

例如出现：

- `BACKUP DATABASE @database TO DISK = @path`
- `RESTORE DATABASE @database FROM DISK = @path`
- `DROP DATABASE IF EXISTS `
- `CREATE DATABASE IF NOT EXISTS `
- `Meteodyn_Principal_DbDiagnostics`
- `Use parameters -i or -n to define which sites to delete`
- `Populate Admin`
- `Populate Default Parameters`

也出现 CFD 相关文件统计文本，但它们服务于数据库/文件诊断：

- `Result / Input CFD Files`
- `Orphans CFD files`

**判断**：即使 `MTDManagementCommand.dll` 中出现 CFD 文件字样，语义也是“清理/统计/诊断 CFD 文件”，不是“启动 CFD 计算”。本轮未发现 `LaunchCFD` 命令类、CFD 求解器启动命令或 CFD 参数命令。

---

## 7. GUI 宿主与模块发现

### 7.1 `MUPSmartClient.exe`

`.ctor` 中出现 `ldstr`：`MUPModule(?!AdminTool).*.dll`。  
调用边显示它继承/使用 `MTD.Wpf.Application.MTDWpfApplication`，并创建 `CreateSplashScreenWindow`、`CreateModuleContainer`、`CreateMainWindow`、`StartMainWindow`。

**判断**：这是 WPF 模块容器启动器，通过正则加载模块。它解释为什么 MUP 功能分散在大量 `MUPModule*.dll` 中，但本身不是 CLI 命令入口。

### 7.2 `MUPAdminTool64.exe`

`.ctor` 中出现 `ldstr`：`MUPModuleAdminTool.*.dll`。  
另有 `CheckMeteodynUniverse`、定时器 `_timer`、互斥量 `_mutex` 等维护逻辑。

**判断**：这是管理工具 WPF 宿主，不是 CFD 计算入口。

### 7.3 安装目录 exe 清点

安装根目录可见 exe 仅：

- `MUPAdminTool64.exe`
- `MUPManagementTool64.exe`
- `MUPSmartClient.exe`
- `unins000.exe`

原生求解器位于 `BIN\DASSolver_1.2.3.exe`。未见独立的 CFD CLI exe。

---

## 8. 对宿主化方案的影响

### 8.1 被强化的结论

此前报告认为“MTDCLIApplication 仅通用 CLI 框架，未发现 CFD 子命令”。本轮进一步确认：

- 框架层确实存在；
- 模块贡献命令机制确实存在；
- 但目前恢复出的 CLI 宿主是 `MUPManagementTool64.exe`，命令集是管理维护类；
- 所以不能宣称存在官方 CFD CLI。

### 8.2 对三种路线的影响

| 路线 | 本轮证据后的判断 |
|---|---|
| 直接调用 `DASSolver_1.2.3.exe` | 不变：文件驱动、缺完整 CLI 契约、授权硬约束；不推荐第一步 |
| 宿主预设置 + 调用 MUP 自身调度入口 | 仍是推荐路线；本轮证明可借鉴模块注册机制，但不能直接复用管理 CLI 命令 |
| 改写/包装 CLI 接口 | 更明确：应自建 CLI 外壳，内部调用 MUP 调度入口；现有 CLI 框架可借鉴但不能冒充官方 CFD CLI |

### 8.3 对自主 CFD 软件的可借鉴点

可借鉴 MUP 的分层：

```text
CLIApplication        通用参数解析、usage、命令执行
ModuleFinder          按目录/过滤器发现模块
ModuleContainer       按依赖顺序初始化模块
IModuleCli            模块贡献 available/default commands
SolverExecutor        真实执行边界（自建，不复用专有核心）
Progress/ResultGate   日志与结果文件门
```

不应直接复制：

- 具体内部类型名/字段名；
- 管理命令 SQL 或连接串格式；
- 任何授权 bypass 思路；
- 原生 `DASSolver` 的专有调用链。

---

## 9. 未解问题

1. 是否存在未安装/未发现的 `MUPModuleManagement.*.dll` 之外的 CLI 模块贡献 CFD 命令：本轮安装目录扫描未发现命令行 exe，`MTDManagementCommand.dll` 是唯一明显命令集合。
2. `MTDModuleHPCRunner` 只看到接口/基类，未在本机找到独立 `MUPHPCRunner.exe`；HPC runner 的实际入口仍需在内网/HPC 环境确认。
3. `RegisterAvailableCommands(typeof(...))` 中传入的具体类型未逐一定性为所有命令类；但命令类清单已从 `MTDManagementCommand.dll` 元数据恢复。
4. 尚未在 REA 深度 Ghidra 恢复后逐方法确认命令名字符串与参数绑定；当前结论依赖 CIL 元数据、调用边和 #US 字面量。

---

## 10. 证据索引

- `MTDCLIApplication.dll`：managed artifact summary；managed members complete。
- `MTDCLIModuleApplication.dll`：managed artifact summary；managed members complete。
- `MTDManagementCommand.dll`：managed artifact summary；managed members complete。
- `MUPManagementTool64.exe`：managed artifact summary；managed members complete。
- `MUPSmartClient.exe`：managed artifact summary；managed members complete。
- `MUPAdminTool64.exe`：managed artifact summary；managed members complete。

既有报告：

- `docs/04-调研与对标/MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md`
- `docs/04-调研与对标/MUP_CFD架构与调度链_REA深挖_20261201.md`
- `docs/04-调研与对标/MUP_CFD宿主化总体判断与路线图_REA综合_20261201.md`

> 维护提示：本文不含真实密码、连接串、许可证内容或本机绝对路径；安装文件名保持相对 `<MUP安装目录>` 语义。
