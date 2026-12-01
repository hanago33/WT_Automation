# MUP CFD 原生求解器入口与模块边界复核（REA，2026-12-01）

> 目标：复核“宿主预设置后能否直接 CLI 调 `DASSolver_1.2.3.exe`”，把原生求解器入口、原生导入/导出边界、托管层到原生层的边界以及仍缺失的工作目录/授权/后处理契约区分开。
> 边界：只读静态分析；不启动 MUP/CFD，不访问 HPC，不改授权，不绕过 HASP/Sentinel。文中不写真实口令、连接串、许可证内容、客户数据或本机绝对路径；安装路径统一写作 `<MUP安装目录>`。REA 返回的 `{{SECRET_*}}` 占位符原样保留。

---

## 1. 结论摘要

1. **裸调 `DASSolver_1.2.3.exe` 不能被当作普通 CLI 集成。** 已知 argv 模板是 `"<cfdId>" "0" "<grdFile>" "<procId>" "NO_TRACE"`，但它只覆盖启动参数；求解器实际是文件驱动程序，还依赖 `calcul_parameter.xml`、`NSparameters.xml`、`cfile/`、`/site`、`FIELD_FILES/`、`RESULT_FILES/`、`CALCUL_log_out_*.xml` 与 `stopjob_` 等工作目录文件族。
2. **原生求解器确实直接依赖 HASP/Sentinel。** REA 本次复核 `DASSolver_1.2.3.exe` 的导入表：4 个 DLL、170 个导入项；其中 `hasp_windows_x64_mdyn.dll` 按序号导入 6 个导出：`22/17/14/15/23/5`，对应 `hasp_get_info`、`hasp_write`、`hasp_logout`、`hasp_read`、`hasp_login_scope`、`hasp_get_rtc`。这是静态导入证据，不等同于运行时每次都会成功登录。
3. **托管 CFD 服务层没有 P/Invoke 到求解器的直接桥。** `MTDCFDServices.dll`、`DASCFDServices.dll`、`DASCFDController.dll` 的 REA 边界检查均为 `module_ref_count=0`、`pinvoke_import_count=0`、`native_implementation_count=0`，且 `il_only=true`。这说明它们不是在进程内 P/Invoke 调 `DASSolver`，而是通过 `.NET Process`/文件协议启动和控制外部进程。
4. **求解器自身没有导出函数。** REA `inspect_native_exports` 显示 `DASSolver_1.2.3.exe` 无 export directory，导出数 0。可被宿主复用的“API”不是函数符号，而是命令行与工作目录文件协议。
5. **OpenMP 运行时不在安装 `BIN` 目录中被观察到。** 求解器导入 `libiomp5md.dll` 的 24 个序号，但本次在 `<MUP安装目录>\BIN` 文件清单未发现该 DLL。它是部署/环境风险候选；当前没有证据说它已经导致失败。
6. **薄宿主仍是最低风险路线。** 推荐宿主完成参数预设置和对象/输入准备，再调用 MUP 自身的调度入口（`dispatcher.Add` → `MTDComputationControllerObject.Start(false, 0)`），让 MUP 负责拼 argv、准备 GRD/DR/工作目录、授权检查和后处理；裸调用仅适合受控实验与长期逆向目标。

---

## 2. 取证对象与身份

| 对象 | SHA-256 / MVID | 本次用途 |
|---|---|---|
| `<MUP安装目录>\BIN\DASSolver_1.2.3.exe` | SHA-256 `a5f6912a565de97af58a0535d58e91f75215ecaa375afaa5865665773feb222c` | 原生求解器入口、导入/导出、PE 约束 |
| `<MUP安装目录>\BIN\hasp_windows_x64_mdyn.dll` | SHA-256 `70dd747ccb4b6982fc9176c2344439268c036fa14e59915c3cf89412f489b8b6` | HASP 序号导出映射 |
| `<MUP安装目录>\MTDCFDServices.dll` | SHA-256 `3d6a2ec7357f216aa2695cd8a2b1ea8fb88129c1303d5a2bcf586700d72209de`；MVID `c8ee8961-8bac-45c7-ae3e-6233e47b0381` | 托管 CFD 服务边界 |
| `<MUP安装目录>\DASCFDServices.dll` | SHA-256 `a06c362476edbd36092729b576d5eb75c6cdf4f037a5ba74ec71ecd13968288c`；MVID `8776e5cc-e387-495c-bbf8-6b29623eb10e` | DAS CFD 服务边界 |
| `<MUP安装目录>\DASCFDController.dll` | SHA-256 `cc752c20c83c59dd79f7b31440f17cdef937f22b4176198dd12f5fdc5a1b300e`；MVID `2bc3ad8a-65c4-4f80-b710-fc50fef886a1` | CFD 作业控制器边界 |
| `<MUP安装目录>\MTDLicenceModel.dll` | SHA-256 `b802fc11306694c03e3e4151b251af4ab4d89c01f49113fab0d3b3b8246c2626`；MVID `382e6cb2-671e-48de-a0fb-5d802ddbfae7` | 许可模型边界旁证 |

身份口径：托管元数据 token 是 build-local 坐标，只有绑定对应 SHA-256 与 MVID 才有意义；REA 的 `0x00000001`、`0x060000a6` 等占位符原样保留，不作为可调用句柄。

---

## 3. argv 入口：已知模板与证据等级

既有 IL/历史日志复核给出的实参模板：

```text
DASSolver_1.2.3.exe "<cfdId>" "0" "<grdFile>" "<procId>" "NO_TRACE"
```

| 位置 | 含义 | 证据等级 | 备注 |
|---:|---|---|---|
| 1 | `<cfdId>` | 已证实（历史 IL + 日志交叉） | 与 CFD/DAS 对象标识相关，不是任意字符串 |
| 2 | `"0"` | 已证实为固定模板值 | 语义未由函数级反编译完全恢复 |
| 3 | `<grdFile>` | 已证实 | 历史日志中可带场初始化 token 与 `XYGRID_####.grd` |
| 4 | `<procId>` | 已证实 | 与线程/进程资源参数有关 |
| 5 | `NO_TRACE` | 已证实（IL 模板） | 历史日志仅显示 `NO…` 截断形态 |

边界：这是**启动参数模板**，不是完整调用契约。`Usage: %s input_file output_file` 这类字符串存在于二进制中，但上下文可能来自链接库，不能据此宣称 DAS 主入口只有两个参数。

---

## 4. 原生 PE 边界复核

### 4.1 导入表

REA `inspect_pe_imports` 结果：

- 格式：`pe32-plus`，`amd64`，3,647,488 bytes。
- 导入目录：RVA `3277760`，size `100`。
- 覆盖：4 个 DLL，170 个导入，0 个 delay import；`coverage.status=complete`。
- pefile import hash：MD5 `25c645af65898ada0be90adc127070ba`。

| DLL | 导入项数 | 关键观察 |
|---|---:|---|
| `hasp_windows_x64_mdyn.dll` | 6（全部按序号） | 直接授权 API 依赖 |
| `libiomp5md.dll` | 24（全部按序号） | Intel OpenMP 运行时依赖 |
| `KERNEL32.dll` | 137 | 文件、进程、线程、环境、控制台、同步、异常处理等 |
| `imagehlp.dll` | 3 | `SymInitialize` / `SymCleanup` / `StackWalk64`，诊断/栈回溯能力 |

HASP 序号映射由 `hasp_windows_x64_mdyn.dll` 的 REA 导出表复核：

| 导入序号 | 导出名 | 地址（PE 导出 RVA 转 VA 展示） | 含义 |
|---:|---|---|---|
| 5 | `hasp_get_rtc` | `0x228cce1` | 读取实时时钟/时间相关 |
| 14 | `hasp_logout` | `0x22e5ea8` | 退出许可会话 |
| 15 | `hasp_read` | `0x22ec32d` | 读取许可数据 |
| 17 | `hasp_write` | `0x2293bdf` | 写入许可/会话状态 |
| 22 | `hasp_get_info` | `0x223c858` | 查询许可信息 |
| 23 | `hasp_login_scope` | `0x226e502` | 按作用域登录许可 |

限定：导入表证明静态依赖和序号对应关系，不证明这些 API 在每次启动都调用，也不证明运行时登录成功；导出表不验证导出可安全调用或解析到其它 DLL。

### 4.2 导出表

`DASSolver_1.2.3.exe` 无 export directory，导出数 0。对独立 EXE 属正常现象，但意味着宿主不能把求解器当 DLL/函数库调用。

`hasp_windows_x64_mdyn.dll` 有 77 个导出，`export_directory.dll_name` 为 `hasp_windows_x64_99203.dll`，导出覆盖完整；这解释了求解器为何能按序号导入 HASP API，也说明本机安装携带的是 Sentinel/HASP 运行时模块。

### 4.3 load config 与资源

REA `inspect_pe_load_config`：

- 存在 312 字节 load config；security cookie 位于 `.data`，VA `0x140359218`。
- `GuardFlags=0x100`，标记为 `IMAGE_GUARD_CF_INSTRUMENTED`；CFG check/dispatch 指针存在，CFG function table count 为 0。
- TLS callback 数 0。
- `cfg_instrumented` 是基于 flag 的推断，不代表逐指令验证。

REA `inspect_pe_resources`：

- 资源树仅两条：RT_STRING（类型 6）语言 1033/1036；无图标组、无自定义资源。
- 没有发现专门面向 CFD 启动/硬件门禁的资源表。

综合：求解器是常规原生 Windows x64 程序，未见通过 TLS/资源做自定义启动门禁的证据；真正的门禁来自 HASP 导入和文件协议。

### 4.4 OpenMP 依赖缺口

求解器导入 `libiomp5md.dll` 的 24 个序号：127、151、130、706、707、136、189、137、126、106、150、138、145、141、717、709、120、110、190、104、747、726、732、135。

本次 `<MUP安装目录>\BIN` 文件清单只发现：

- `DASSolver_1.2.3.exe`
- `hasp_windows_mdyn.dll`
- `hasp_windows_x64_mdyn.dll`

未发现 `libiomp5md.dll`。这不能证明求解器一定无法启动（可能在 PATH、系统目录或其它运行时位置），但宿主设计必须把 OpenMP 运行时解析列为预检项，而不是假安装目录自足。

---

## 5. 托管层到原生层的边界

REA `inspect_managed_native_boundaries` 结果：

| 程序集 | IL only | ModuleRef | P/Invoke | Native implementation | 解读 |
|---|---|---:|---:|---:|---|
| `MTDCFDServices.dll` | true | 0 | 0 | 0 | 没有进程内原生调用声明 |
| `DASCFDServices.dll` | true | 0 | 0 | 0 | 没有进程内原生调用声明 |
| `DASCFDController.dll` | true | 0 | 0 | 0 | 没有进程内原生调用声明 |
| `MTDLicenceModel.dll` | true | 0 | 0 | 4（runtime-provided，非 file-backed） | 这些是委托/运行时提供方法，不是求解器 P/Invoke |

这说明：

- 原生求解器不是通过 `DllImport`/`ModuleRef` 被托管层直接函数调用；
- 托管链通过 `System.Diagnostics.Process`、文件 watcher、XML logout 与 Vault/文件服务来编排外部进程；
- 因此“反射调用 MUP 托管方法”与“原生 DASSolver 函数调用”是两种不同能力：前者有原型基础，后者没有导出 API 可用。

既有 REA 证据还显示 `MTDCFDServices.dll` 的调用边包含 `RunWorkerAsync`、`System.Diagnostics.Process`、`get_HasExited`、`Kill`、`File.Open`、`Stream.CopyTo`、`FileSystemWatcher`、`MTDThreadSafeFileResolver.ResolveFileAsync`、`TaskRessources`；这些与“外部进程 + 文件驱动 + 资源调度”的模型一致。

---

## 6. 裸 CLI 仍缺什么

宿主若绕过 MUP 调度链直接启动 `DASSolver`，至少要自行承担以下契约：

1. **工作目录布局**：`../BIN/calcul_parameter.xml`、`../BIN/NSparameters.xml`、`cfile/`、`/site`、`/surfacic_mesh`、`../INFORMATION/INPUTS/`、`../FIELD_FILES/`、`../RESULT_FILES/`。
2. **GRD/DR 生成**：argv[3] 指向 GRD；GRD、DR、场初始化文件与站点/地形输入必须由前处理链正确生成。
3. **参数序列化**：40 个 `DAS_*` + 77 个 `NSParameters_*` 参数不是逐键 argv；真实 MUP 通过 `DASCFDObject.Parameters` 与执行块/写文件器落盘。
4. **许可会话**：求解器直接按序号导入 HASP API；宿主必须处于合法许可上下文，不能只靠“exe 存在”。
5. **停止/取消**：`stopjob_` / `STOPJOB_` / `del ..\BIN\stopjob_` 是文件触发协议，裸 CLI 需要自己实现。
6. **日志解析**：`CALCUL_log_out_*.xml` 中 `PROGRESS/WARNING/ERROR/END`、`message/status` 及错误码分支需与 MUP 一致。
7. **结果回收与命名**：真实结果族含 `.grd`、`.surf`、`.cvg`、`.Inletgrd`、`.Rouggrd` 等；前缀语义与 Case/结果 GUID 相关，不能简化为数字计数器。
8. **后处理门**：`DASPostCFDBlock` / `DASCFDErrorServices` 的错误码语义（如 `2020` 许可失败、`1000#Cancelled` 取消标记、HPC 残留码）需在宿主侧复刻。
9. **运行时依赖**：OpenMP DLL 的解析路径需预检；本机安装目录未观察到该文件。

以上任何一项缺失，都会让“进程启动成功”与“CFD 计算成功”脱钩。

---

## 7. 对宿主方案的最终建议

### 7.1 推荐：薄宿主/编排宿主

```text
宿主预设置
  → 复用 mup_cfd_import.py 建对象与参数快照
  → dispatcher.Add(subject, hpc=true, ignoreMemory=false, out errors)
  → MTDComputationControllerObject.Start(false, 0)
  → 轮询 FinalStatus / Status / HPCJobId / Progress
  → logout + 结果文件族双门完成判定
```

优势：MUP 自己负责 argv、GRD/DR、工作目录、授权、HPC/本地路由和后处理；宿主只需稳定版本门禁与事件 schema。

### 7.2 可选：自建 CLI 外壳

自建 `prepare-cfd` / `submit-cfd` / `wait-cfd` / `collect-cfd` 命令是可行的，但底层仍调用 7.1 的 MUP 调度入口。不应把它称为 MUP 官方 CFD CLI。

### 7.3 不建议：裸调原生求解器作为生产路径

裸调适合受控实验和长期逆向，不适合当前生产或 WT 自动化：

- 无导出 API，只有 argv + 文件协议；
- P/Invoke 桥不存在，无法在进程内安全调用；
- 许可、GRD/DR、后处理与结果命名契约复杂；
- 本机未观察到 OpenMP DLL，存在环境不确定性。

### 7.4 法律与合规红线

不绕过 HASP/Sentinel，不伪造 feature/session，不分发或套壳原生 `DASSolver`，除非有明确书面授权；不声称自研软件兼容 MUP license。借鉴架构与契约不等于复制专有实现。

---

## 8. 未闭合问题

1. Ghidra 深度 provider 在本机仍不可用，未做求解器函数级反编译；argv 第二参数 `0` 与 `NO_TRACE` 的完整语义仍缺原生函数证据。
2. OpenMP DLL 的实际解析路径未验证；本次只确认安装 `BIN` 目录未观察到。
3. `libiomp5md.dll` 的 24 个序号只记录为依赖，不逐一映射到函数名。
4. 真实 CFile / `calcul_parameter.xml` / `NSparameters.xml` / `CALCUL_log_out_*.xml` 样例仍未发现；真实 DR XML 与结果文件族已另文记录。
5. HASP 静态导入对应的运行时调用顺序与失败分支仍需动态日志或授权修复后的受控冒烟验证。

---

## 9. 证据索引

- `docs/04-调研与对标/本机MUP_CFD求解器与授权门禁_REA取证_20261130.md`
- `docs/04-调研与对标/MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md`
- `docs/04-调研与对标/MUP_CFD求解器实参与后处理错误码补遗_REA_20261201.md`
- `docs/04-调研与对标/MUP_CFD宿主反射接口契约_源码复核_20261201.md`
- `docs/04-调研与对标/MUP_CFD输入输出协议_REA深挖_20261201.md`

本次 REA 操作：`inspect_pe_imports`、`inspect_native_exports`、`inspect_analysis_view(native-exports)`、`inspect_pe_load_config`、`inspect_pe_resources`、`inspect_managed_native_boundaries`。
