# 会话沉淀：本机 MUP CFD 求解器与授权门禁 REA 取证（2026-11-30）

## 背景

用户想确认：本机 MUP 到底有没有 CFD 计算代码；如果没跑过计算，是软件缺计算代码、缺加密狗/授权，还是本地电脑配置不支持。要求用 REA 深入调查，并把过程与结果沉淀到文档。

## 过程

1. 确认当前目录是 worktree：`git rev-parse --git-dir` 指向 `.git/worktrees/p03-stop-cb`。
2. 从注册表定位本机安装：MeteodynUniverse 64 v1.10.1.0，目录 `H:\Program Files\Meteodyn\MeteodynUniverse`。
3. 用 REA 静态检查：
   - `DASSolver_1.2.3.exe`：PE32+ x64、not-managed、无导出表；
   - `inspect_pe_imports`：求解器导入 `hasp_windows_x64_mdyn.dll` 与 `libiomp5md.dll`；
   - `hasp_windows_x64_mdyn.dll` 导出表：把求解器导入的序号 5/14/15/17/22/23 对应到 `hasp_get_rtc`、`hasp_logout`、`hasp_read`、`hasp_write`、`hasp_get_info`、`hasp_login_scope`；
   - `MTDCFDServices.dll`：351 方法、2576 调用边，字符串包含 `createSurfacicMeshFile()`、`MTDComputationOrography.Execute`、`Launch ... with log`、`STOPJOB_`、`calcul_point` 等；
   - `MTDLicenceModel.dll` / `MUPLicenceModel.dll` / `MUPModuleLicense.dll`：license manager、localhost、HASP-HL/SL、networkDongleNotConnected、LaunchCFD、HPCAuthorized、MaximumLocalCore、MaxNumberMeshCells。
4. 核对配置文件：
   - `DAS_ExePath=BIN\DASSolver_1.2.3.exe`
   - `DAS_NumberThreads=1`
   - `MUPApplication_MaximumCoreAllowedForLocalExecution=64`
   - `Cluster_ConnectionMode=LOCAL` / `Cluster_ExePath=%MUPHPCRUNNERPATH%\MUPHPCRunner.exe`
5. 核对运行态：
   - `hasplms` 服务 Running，`hasplmv` 进程存在；
   - `MUPSmartClient.log` 反复出现 `No valid key found for local Licence Manager localhost: AccessDenied`；
   - 全部历史日志未搜索到求解器启动关键字；
   - 11-07 CFD 结果页有 ViewModel 空引用异常，与求解器启动失败不同。
6. 核对硬件粗况：12 逻辑处理器、约 12 GB 可用内存；无实跑，不能承诺具体算例性能。
7. 尝试启用 REA Ghidra 深度 provider，发现 Windows native self-test 因用户目录权限被拒而失败；按技能约束未改系统权限。
8. 追加 REA 静态构建检查：`inspect_pe_certificates` 未见 PE 内嵌证书目录；`inspect_pe_load_config` 显示 312 字节 load config、CFG instrumented 标记、无 TLS callback；`inspect_pe_resources` 仅见两项 RT_STRING。结果未显示专门的 CFD 启动自检或硬件门禁。
8. 将完整证据链写入 `docs/04-调研与对标/本机MUP_CFD求解器与授权门禁_REA取证_20261130.md`，并在 `docs/README.md` 增加索引。

## 结论

- 本机 MUP 安装包里有 CFD 业务代码和原生 DASSolver；缺代码的假设排除。
- 当前直接证据支持“HASP/Sentinel 有效 key 或 LaunchCFD/HPC feature 不可用”：服务在跑，但 MUP 查询 localhost 返回 `AccessDenied`。
- 本地硬件不支持是未证实假设；现有资源与默认线程配置不构成明显硬门槛。
- 生产内网仍按既有 HPC 路线走，不能因本机有求解器就改成客户端本地算。

## 后续

先由许可管理员确认并提供本机/网络许可 feature；修复后做许可页冒烟和最小 DAS/CFD 算例，确认日志出现求解器启动链，再评价硬件与 `libiomp5md.dll` 依赖。

## 产出文件

- `docs/04-调研与对标/本机MUP_CFD求解器与授权门禁_REA取证_20261130.md`
- `docs/README.md`（索引新增一条）
