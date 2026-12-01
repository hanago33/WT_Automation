# 会话沉淀：MUP CFD 授权模块与二次开发边界 REA 深挖（2026-12-01）

## 1. 会话目标

围绕用户提出的“能否仿照 MUP 设计宿主程序，做 CFD 计算前预设置后调用求解器”问题，补做授权与二次开发边界调查。重点不是研究绕过授权，而是确认 MUP 的许可/模块能力模型、本机失败原因的准确表述，以及哪些工程能力可以合法借鉴。

## 2. 本次采用的方法

- 使用 REA 静态检查 MUP 安装目录中的授权相关托管程序集与 CFD 模块。
- 读取类型、字段、方法、调用边和用户字符串，不做函数级源码等价推断。
- 与既有本机日志证据交叉验证：Sentinel 服务运行，但出现 `No valid key found for local Licence Manager localhost: AccessDenied`。
- 保持合规边界：不绕过 HASP/Sentinel、不读取或改写真实许可内容、不执行 CFD、不改系统权限。

## 3. 主要发现

1. MUP 授权是四层组合：
   - `MTDLicenceModel.dll`：key、feature、session、license manager；
   - `MUPLicenceModel.dll`：MUP 配置层，如 `licence_manager=localhost`、`detachment_duration`；
   - `MUPModuleLicense.dll`：许可证页与业务能力字段展示；
   - `MTDAccessAuthorization.dll`：用户/项目访问身份。
2. CFD 相关能力字段包括 `LaunchCFD`、`HPCAuthorized`、`MaximumLocalCore`、`MaxNumberMeshCells`、`UseAtlasMode`、`UseLidarCorrection`、`LaunchOptimization` 等。
3. 本机失败更准确的说法是“本地 license manager/feature 会话访问被拒”，不能简单等同于“加密狗没插”。
4. 可借鉴的是能力位、配额、状态广播、运行前预检、权限分层和参数模型；红线是绕过授权、复用专有求解器二进制或照搬内部实现。

## 4. 形成的可复用结论

- 宿主程序应在计算入口做 capability precheck，而不是等原生求解器报 `licence checking failed`。
- 对 MUP 的调用路线应优先复用其自身调度入口；裸调 `DASSolver_1.2.3.exe` 不是当前可落地路径。
- 自研 CFD 软件可建立 `LicenseConfiguration / CapabilityProvider / SessionManager / AccessControl / HostApplication` 的能力模型，但不依赖 MUP 二进制。
- 任何“兼容 MUP 授权”或“分发 DASSolver”的说法都需要明确书面授权。

## 5. 产出文档

- `docs/04-调研与对标/MUP_CFD授权模块与二次开发边界_REA深挖_20261201.md`
- `docs/04-调研与对标/MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md`
- `docs/04-调研与对标/MUP_CFD架构与调度链_REA深挖_20261201.md`
- `docs/04-调研与对标/MUP_CFD输入输出协议_REA深挖_20261201.md`

## 6. 后续动作

- 让许可证管理员确认 `LaunchCFD` / HPC feature 与本机 `AccessDenied` 的原因。
- 如有合法成功算例，采集其工作目录、CFile XML、参数 XML、log XML 与结果文件清单。
- 继续从 `MTDLicenceModel.Catalog.Feature`、`MUPLicenceDetailViewModel` 与 `NewDASCfdViewModel` 调用边补齐字段语义和预检顺序。
