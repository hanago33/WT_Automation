# MUP CFD 授权、模块边界与二次开发可行性 REA 深挖（2026-12-01）

> 目的：为两个目标服务：一是当前 WT 自动化借鉴 MUP 的授权/模块设计；二是后续仿照 MUP/WindSimPro 设计自主 CFD 软件时判断哪些架构可借鉴、哪些涉及厂商授权红线。
>
> 证据边界：只做合法静态分析；不绕过 HASP/Sentinel、不执行求解、不修改许可状态、不改系统权限。REA 深度 Ghidra 反编译在本机仍不可用，因此不给出函数级伪代码。

---

## 1. 一句话结论

MUP 的授权不是一个总开关，而是**核心授权模型 + 模块能力 + feature/count 配额 + 访问身份**四层组合：底层由 `MTDLicenceModel.dll` 管理 HASP/Sentinel key、会话和 feature；`MUPLicenceModel.dll` 把 MUP 侧的 `licence_manager=localhost`、`detachment_duration`、`licenceController` 等配置接进来；`MUPModuleLicense.dll` 把 `CFD / LaunchCFD / HPCAuthorized / MaximumLocalCore / MaxNumberMeshCells / UseAtlasMode / LaunchOptimization / LaunchSynthesys` 等字段展示为许可证页；`MTDAccessAuthorization.dll` 另管用户/项目级访问身份。二次开发可以借鉴这种“显式能力位 + 配额 + 状态广播”的设计，但不能把绕过授权、复用专有求解器二进制或反编译后照搬源码当作合法路径。

---

## 2. 取证对象与规模

| 程序集 | SHA-256（前 16 位） | 规模 | 角色判断 |
|---|---|---:|---|
| `MTDLicenceModel.dll` | `b802fc11...` | 22 types / 120 fields / 179 methods / 390 call edges / 45 user strings | 核心许可模型：key、feature、session、license manager |
| `MUPLicenceModel.dll` | `8df47218...` | 13 types / 15 fields / 75 methods / 154 call edges / 12 user strings | MUP 配置模型：`licence`、`licence_manager`、`localhost` |
| `MUPModuleLicense.dll` | `74a89f99...` | 21 types / 54 fields / 185 methods / 662 call edges / 93 user strings | 许可证 UI 模块：字段展示、刷新、断连/过期提示 |
| `MTDAccessAuthorization.dll` | `4699612c...` | 27 types / 44 fields / 73 methods / 138 call edges / 15 user strings | 访问身份/权限：admin、manager、owner、groupmember |
| `MUPModuleDAS.dll` | `84d22c90...` | 191 types / 693 fields / 1836 methods / 6878 call edges / 926 user strings | CFD/DAS UI 与对象创建、许可证更新消费者 |
| `MUPModuleWRA.dll` | `3003e3fa...` | 572 types / 2369 fields / 4831 methods / 18869 call edges / 1719 user strings | WRA/后处理大模块，许可证字段消费者之一 |

> 元数据 token 是 build-local 坐标，只在上表 SHA-256 与对应 MVID 下有意义。本文不记录真实许可证内容或口令。

---

## 3. 授权模型分层

### 3.1 核心：`MTDLicenceModel.dll`

REA 抽到的类型包括：

- `IMTDLicenceController`
- `IMTDLicenceModuleInformation`
- `LicenceManager`
- `LicenceOptions`
- `LicenceStatus`
- `NetworkLicenceType`
- `MTDLicenceController`
- `MTDLicenceModuleInformation`
- `MTDLicenceDetail`
- `MTDLicenceObject`
- `MTDLicenceModel.Key.KeyInfo`
- `MTDLicenceModel.Key.KeyType`
- `MTDLicenceModel.Catalog.Feature`
- `MTDLicenceModel.Catalog.Product`

用户字符串显示它处理：

- key 生命周期：`Found key {0}`、`Return temporary licence`、`Return key {0} to licence manager`、`Heartbeat for current key {0}: {1}`；
- license manager 会话：`No valid key found for local Licence Manager {0}: {1}`、`Too many valid keys found for local Licence Manager {0}, first selected`、`A session could not be opened for feature {0}: {1}`；
- 网络/狗类型：`networkDongleNotConnected`、`dongleNotConnected`、`monoposte`、`HASP-HL`、`HASP-SL`、`HASP-SL-AdminMode`；
- 过期/临时：`FeatureExpired`、`Licence expiree`、`Temporary licence`、`No open licence session`；
- 配置：`DATA`、`updateList.blk`、`badSerialIdComputer`、`clientServer`。

**判断**：这是最底层的 feature/session/key 管理器。关键观察是它明确把“feature session 打开失败”与“本地 license manager 找不到有效 key”区分建模；本机日志中的 `AccessDenied` 属于后者，在 UI 上未必显示为“狗未连接”。

### 3.2 MUP 配置：`MUPLicenceModel.dll`

用户字符串只有 12 条，但很关键：

- `licence`
- `licence_manager`
- `localhost`
- `detachment_duration`
- `licenceController`
- `uselessLicence`
- `MUPLicenceOptions_Error_FailedToParseProcessorNumber`
- `MUPLicenceOptions_Error_FailedToReadLicence`
- `MUPLicenceOptions_Error_NoGeoLicence`

**判断**：MUP 把许可管理器地址（本地默认 `localhost`）、detach 时长、处理器数解析、GeoLicence 缺失等作为配置层错误处理。这条线解释了为什么“服务在跑”不等于“feature 可用”。

### 3.3 UI 展示：`MUPModuleLicense.dll`

类型包括 `MUPModuleLicense`、`MUPLicenceViewName`、`MUPLicenceDetailView`、`MUPLicenceMainView`、`MUPLicenceDetailBlockViewModel`、`MUPLicenceDetailValueViewModel`、`MUPLicenceDetailViewModel`、`MUPLicenceMainViewModel`、`MUPLicenseInformationViewModel`；还有 `<RefreshLicenceAsync>d__25`，说明许可证页支持异步刷新。

用户字符串显示两类能力字段：

1. **总体/版本/模块**
   - `MUPLicenceDetailViewModel_CFD`
   - `MUPLicenceDetailViewModel_EditionModule`
   - `MUPLicenceDetailViewModel_ExploitationModule`
   - `MUPLicenceDetailViewModel_General`
   - `MUPLicenceDetailViewModel_Licence`
   - `MUPLicenceDetailViewModel_MUPVersion`
   - `MUPLicenceDetailViewModel_Validity`
   - `MUPLicenceDetailViewModel_MeteorologicalData`
2. **计算/配额/高级能力**
   - `MUPLicenceDetailViewModel_LaunchCFD`
   - `MUPLicenceDetailViewModel_HPCAuthorized`
   - `MUPLicenceDetailViewModel_MaximumLocalCore`
   - `MUPLicenceDetailViewModel_MaxNumberMeshCells`
   - `MUPLicenceDetailViewModel_UseAtlasMode`
   - `MUPLicenceDetailViewModel_UseLidarCorrection`
   - `MUPLicenceDetailViewModel_LaunchOptimization`
   - `MUPLicenceDetailViewModel_LaunchSynthesys` / `LaunchSynthesis`
   - `MUPLicenceDetailViewModel_SPA` / `SPAAccess`
   - `MUPLicenceDetailViewModel_Message_DongleDisconnected`
   - `MUPLicenceDetailViewModel_Message_LicenseDisconnected`
   - `MUPLicenceDetailViewModel_Message_LicenseReconnected`
   - `MUPLicenceDetailViewModel_Message_ServerLicenseExpired`

模块小标题又将能力绑定到具体业务：

- `MUPModuleDAS_Subtitle_LaunchCFD`
- `MUPModuleDAS_Subtitle_MaxNumberMeshCells`
- `MUPModuleDAS_Subtitle_UseAtlasMode`
- `MUPModuleHomePage_Subtitle_HPCAuthorized`
- `MUPModuleHomePage_Subtitle_MaximumLocalCore`
- `MUPModuleWRAAnalysis_Subtitle_LaunchSynthesis`
- `MUPModuleWRAAnalysis_Subtitle_SynthesisRG`

**判断**：许可证是面向业务能力的，不是面向程序是否能启动的粗粒度开关。对宿主设计最重要的启示是：**先做能力预检，再开启对应功能路径**，而不是运行到一半由底层求解器报 `licence checking failed`。

### 3.4 访问身份：`MTDAccessAuthorization.dll`

用户字符串包括：

- `MTDAccessLevel_Group` / `MTDAccessLevel_Private` / `MTDAccessLevel_Public`
- `administrator` / `manager` / `commonuser` / `owner` / `groupmember`
- `Meteodyn Authentication`
- `Invalid authentication argument`
- `An identity is already registered`
- `Action not allowed`

**判断**：这是与软件授权并行的另一层：用户/项目访问身份。它解释了 MUP 审计与对象所有权场景，不应与 HASP feature 混为一谈。

### 3.5 模块消费：`MUPModuleDAS.dll` / `MUPModuleWRA.dll`

`MUPModuleDAS.dll` 的字符串把许可证字段与 CFD 工作流直接连起来：

- 依赖注入字段：`licenceController`、`cfdRepository`、`computationObjectServices`、`fileManager`、`confirmationService`；
- UI 状态：`CanEditCfdOrMicroCfd`、`CanLaunchSmoothing`、`IsAnyAtlasLocal`、`IsWrapper`；
- 许可证更新事件：`Publish LicenceUpdate MUPDASEditorViewModel`、`Publish LicenceUpdate MUPDASCreatorViewModel`；
- 参数/能力：`MaximumNbCores`、`NumberThreads`、`IsMesoMicroAllowed`、`IsAtlasAllowed`、`Param_HpcMode`；
- 错误提示：`NewDASCfdViewModel_Message_LicenceProblem`、`NewDASCfdViewModel_Message_CantRunCFDAllAlreadyRunning...`、`CfdComputationControl_Message_Waiting`；
- 参数字段：`coefzdomain`、`falsdt`、`falsdtk`、`foresthigh/low/nor`、`nbrelax`、`nfirst`、`ratiomax`、`relin`、`relink`、`rlat`、`MinimumHorizontalResolution`、`MinimumVerticalResolution`、`MaxIterationNumber`。

`MUPModuleWRA.dll` 体量远大于 DAS 模块（4831 方法 / 1719 字符串），说明许可证能力更多是“模块门控”，实际业务消费分散在各模块内部。

---

## 4. 与本机运行证据的关系

此前报告已经记录：Sentinel 服务 `hasplms` Running，但 MUP 日志反复出现 `No valid key found for local Licence Manager localhost: AccessDenied`。结合本轮 REA：

- `localhost` 来自 `MUPLicenceModel.dll` 的配置层；
- `No valid key found for local Licence Manager {0}: {1}` 是 `MTDLicenceModel.dll` 的明确错误模板；
- `LaunchCFD` / `HPCAuthorized` / `MaximumLocalCore` / `MaxNumberMeshCells` 是 UI 层展示的能力字段；
- 求解器本身导入 HASP API 并有 `daslib : licence checking failed` 字符串。

因此本机无法计算的最精确表述是：**许可管理器可达性/会话或 feature 访问被拒，导致 CFD 能力链路无法开启**；不能简单说“加密狗没插”。

---

## 5. 二次开发边界

### 5.1 可以借鉴的工程能力

- **能力位模型**：把 `LaunchCFD`、`HPCAuthorized`、`MaximumLocalCore`、`MaxNumberMeshCells`、`UseAtlasMode` 等作为显式能力字段，UI 和调度都从能力对象读取，而不是散落 `if`。
- **配置与业务分离**：`MUPLicenceModel` 负责 license manager 地址和 detach 配置，`MTDLicenceModel` 负责 key/feature/session，模块只消费结果。
- **状态事件**：`Publish LicenceUpdate ...`、断连/重连/过期消息适合做成统一状态广播。
- **预检前置**：在 CFD 创建/运行入口就检查能力与配额（`NewDASCfdViewModel_Message_LicenceProblem`），而不是等求解器启动失败。
- **访问身份分离**：软件授权与用户/项目权限分层，便于企业部署。
- **参数模型**：`DAS_*` 与 `NSParameters_*` 可由配置/对象统一序列化，便于宿主预设置。

### 5.2 红线与必须获得授权/接口文档的部分

- 不应绕过 HASP/Sentinel 或尝试伪造 feature/session；本机 `AccessDenied` 应交给许可证管理员处理。
- 不应把反编译得到的内部类名、字段名直接当作可复制源码；这些是厂商实现细节，受许可协议约束。
- 原生 `DASSolver_1.2.3.exe` 及其 HASP 调用链属于专有计算核心；直接随自主软件分发或套壳需要明确书面授权。
- CFile XML schema、log XML 语义、结果文件格式可从自有成功算例归纳接口契约，但若要兼容 MUP 数据，需厂商接口文档或授权确认。
- 许可证字段名称（如 `LaunchCFD`）可借鉴为设计参考，但不要声称自有软件兼容 MUP license，除非获得授权。

### 5.3 建议的自主软件授权架构

```text
LicenseConfiguration
  ├─ managerEndpoint / local | network / detachDuration
CapabilityProvider
  ├─ LaunchCFD, HPCAuthorized, UseAtlasMode, UseLidarCorrection
  ├─ MaximumLocalCore, MaxNumberMeshCells, MaximumWindFarms...
  └─ validity, edition, modules
SessionManager
  ├─ open(feature), heartbeat(feature), close(feature)
  └─ disconnected / expired / reconnected events
AccessControl
  ├─ public/private/group, owner/manager/admin/commonuser
  └─ action allowance per object/project
HostApplication
  ├─ capability precheck
  ├─ UI enable/disable from capability
  └─ audit trail for launch/stop/result export
```

这套架构与 MUP 的能力模型同构，但不依赖 MUP 二进制或许可证实现。

---

## 6. 判定表

| 问题 | 结论 | 证据 |
|---|---|---|
| 授权是单一开关吗？ | **否**，是多层能力/配额/身份模型 | `MTDLicenceModel`、`MUPLicenceModel`、`MUPModuleLicense`、`MTDAccessAuthorization` |
| 本机失败是“没插狗”吗？ | **不能这样断言**；准确是本地 license manager/feature 访问失败 | `No valid key found ... AccessDenied` 与 license manager 字符串 |
| CFD 启动能力由哪些字段体现？ | `LaunchCFD`、`HPCAuthorized`、`MaximumLocalCore`、`MaxNumberMeshCells`、`UseAtlasMode` | `MUPModuleLicense.dll` 用户字符串 |
| WRA/WindSimPro 类功能是同一许可吗？ | 同属许可证展示体系，但按模块/能力位区分 | `LaunchSynthesis`、`SynthesisRG`、`SPAAccess` 等 |
| 二次开发能照搬源码/求解器吗？ | **不能作为默认合法路径**；需要厂商授权或公开接口 | 专有程序集、原生 solver、HASP 调用链 |
| 能借鉴架构吗？ | **能**：能力位、预检、配置/业务分离、状态广播、权限分层 | 本轮 REA 分层结论 |

---

## 7. 后续取证优先级

1. 查 `MTDLicenceModel.Catalog.Feature` 的 33 个字段值名（fields 视图），尽量恢复完整 feature 枚举；本文只恢复了 UI 字段名和运行错误模板。
2. 查 `MUPLicenceDetailViewModel` 的 fields/methods，确认哪些能力字段是布尔、哪些是数值配额。
3. 查 `MUPModuleDAS.dll` 中 `NewDASCfdViewModel` 的调用边，确定运行前授权预检发生顺序。
4. 对照许可证页真实截图/UIA 树，验证字段展示和文案与本轮字符串一致。
5. 若未来做自主软件，先写授权架构规格，再决定哪些 MUP 字段只是参考、哪些需要完全自主命名。

---

## 8. 证据引用索引

仓库内：

- `docs/04-调研与对标/本机MUP_CFD求解器与授权门禁_REA取证_20261130.md`
- `docs/04-调研与对标/MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md`

本机静态证据（相对 `<MUP安装目录>`）：

- `MTDLicenceModel.dll`
- `MUPLicenceModel.dll`
- `MUPModuleLicense.dll`
- `MTDAccessAuthorization.dll`
- `MUPModuleDAS.dll`
- `MUPModuleWRA.dll`
- `BIN\hasp_windows_x64_mdyn.dll`

> 维护提示：本文不含真实许可证内容、口令、密钥或本机绝对路径；不要把这些写入被 git 跟踪的业务代码。
