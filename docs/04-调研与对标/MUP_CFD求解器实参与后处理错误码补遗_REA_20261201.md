# MUP CFD 求解器实参与后处理错误码补遗（REA，2026-12-01）

> 目的：补齐“宿主预设置后如何真正调用原生求解器”的两个缺口：`DASSolver_1.2.3.exe` 的实参形状，以及后处理块从 logout 读取的许可/错误码。
> 边界：只做静态 REA、仓库历史复核与脱敏整理；不启动 MUP/CFD、不访问 HPC、不改授权、不绕过 HASP/Sentinel。文中不写真实密钥、连接串、许可证内容、客户数据或本机绝对路径。

---

## 1. 结论摘要

1. MUP 原生求解器不是“无参可执行文件”，也不是有公开帮助的通用 CLI；历史 IL 复核给出实参模板：`"<cfdId>" "0" "<grdFile>" "<procId>" "NO_TRACE"`。
2. 集群日志中的真实启动行与该模板一致：`"1" "0" "<case-guid> <grid>.grd" "1" "NO…"`，第三条实参把 Case/网格路径与文件名作为同一个引号内字符串传入。
3. `DASCFDExecutionParameters` 是宿主侧“预设置对象”的强证据：它直接承载 `GRDFile`、`ROUGGRDFile`、`INLETGRDFile`、微尺度 GRD 文件集合、微尺度索引、自动收敛参数、会话函数和清理标志。
4. `DASCFDComputationSequenceFactory` 显示计算不是单块，而是至少包含 pre-CFD、GRD/CFD、主 CFD、后处理等块的序列；本地/HPC 差异由注入的 executor 决定。
5. `DASPostCFDBlock` 的 REA 定向取证只看到 5 个用户字符串：`[Block] Execute `、`2003`、`message`、`2020`、`2025`。结合历史 IL 结论，`2020` 是许可失败分支，`2025` 是另一错误分支；`message` 是 logout 字段键。
6. 因此二次开发宿主不应把 `DASSolver` 当普通 CLI；更稳妥的是复用 `DASCFDExecutionParameters` 构造与 `DASCFDComputationSequenceFactory`/MUP 调度链，让 MUP 自己拼实参、准备 GRD/DR/工作目录并做后处理。

---

## 2. REA 取证范围

### 2.1 程序集

| 程序集 | SHA-256 | MVID | 元数据 |
|---|---|---|---|
| `DASCFDServices.dll` | `a06c362476edbd36092729b576d5eb75c6cdf4f037a5ba74ec71ecd13968288c` | `8776e5cc-e387-495c-bbf8-6b29623eb10e` | 148 types / 393 fields / 745 methods / 5189 call edges / 174 user strings |

### 2.2 定向类型

- `DAS.Computation.Services.Execution.DASCFDComputationSequenceFactory`
- `DAS.Computation.Services.Execution.DASCFDExecutionParameters`
- `DAS.CFD.Services.Execution.Blocks.DASPostCFDBlock`

定向结果：

- 前两类合计 21 fields / 49 methods / 346 call edges / 66 field accesses / 5 user strings；
- `DASPostCFDBlock` 为 1 field / 5 methods / 65 call edges / 2 field accesses / 5 user strings。

---

## 3. 求解器实参契约

### 3.1 历史 IL 给出的模板

仓库历史文档 `docs/04-调研与对标/内网MUP发送CFD计算调查说明_20261116.md` 已记录 `GetSolverArgs` 的字节级 IL 结论：

```text
"<cfdId>" "0" "<grdFile>" "<procId>" "NO_TRACE"
```

字段含义（按现有证据分级）：

| argv | 值 | 含义 | 证据等级 |
|---|---|---|---|
| 1 | `<cfdId>` | CFD 作业/对象标识；历史日志中曾为 `"1"`，IL 模板写 `<cfdId>` | 已证实为实参位，语义强推断 |
| 2 | `"0"` | 固定第二个参数；可能表示模式/标志位，但未被静态证据证明 | 实参已证实，语义未知 |
| 3 | `<grdFile>` | GRD 文件；含 Case GUID/路径与网格文件名，作为单个引号字符串传入 | 已证实 |
| 4 | `<procId>` | 进程/处理器编号；历史日志中为 `"1"` | 实参已证实，语义强推断 |
| 5 | `NO_TRACE` | 禁止 trace/跟踪输出；历史日志被截断为 `NO…` | 模板已证实，日志部分吻合 |

### 3.2 集群日志中的真实启动行（脱敏）

历史文档 `docs/04-调研与对标/内网MUP发送CFD_澄清回复_20261118.md` 记录的启动行脱敏后为：

```text
Launch <集群求解器目录>\BIN\DASSolver_1.2.3.exe
  "1" "0" "<case-guid> XYGRID_0452.grd" "1" "NO..."
```

要点：

- 第三条实参把 Case 标识与网格文件名放在同一个引号内；
- 随后约 0.3 秒出现 `CALCUL_log_out_1.xml` 被另一进程占用的 WARN，说明求解器确实持有 log 文件；
- 约 0.9 秒后 `DASPostCFDBlock` 被提前触发，属于历史 run20 的块时序问题，不是“求解器秒退”；
- 这说明宿主若绕过 MUP 自己拼 argv，还要同时复刻工作目录、GRD 生成、log 监听和后处理时序，成本高且脆弱。

---

## 4. `DASCFDExecutionParameters`：宿主预设置对象

定向字段显示该类直接承载下列状态：

### 4.1 文件类输入

| 字段 | 类型形态 | 说明 |
|---|---|---|
| `<GRDFile>k__BackingField` | 文件对象引用 | 主 GRD 文件 |
| `<ROUGGRDFile>k__BackingField` | 文件对象引用 | 粗糙度 GRD 文件 |
| `<INLETGRDFile>k__BackingField` | 文件对象引用 | 入口/入流 GRD 文件 |
| `<MesoMicroSAMFilePath>k__BackingField` | `string` | Meso/Micro SAM 文件路径 |
| `<MicroGrdFiles>k__BackingField` | 字典/集合 `int -> 文件对象` | 微尺度 GRD 文件集合 |
| `<MicroRouggrdFiles>k__BackingField` | 字典/集合 `int -> 文件对象` | 微尺度粗糙度 GRD 文件集合 |
| `<MicroInletGrdFiles>k__BackingField` | 字典/集合 `int -> 文件对象` | 微尺度入口 GRD 文件集合 |

### 4.2 控制与状态标志

| 字段 | 类型 | 说明 |
|---|---|---|
| `Meshvalid` | `bool` | 网格有效性 |
| `ForceEnvironementDataResolve` | `bool` | 强制环境数据解析 |
| `MakeGRDElevation` | `bool` | 生成/制作 GRD 高程 |
| `NoGRDElevation` | `bool` | 不生成 GRD 高程 |
| `AreGRDFilesFromExpansion` | `bool` | GRD 文件是否来自扩展 |
| `<RemoveFiles>k__BackingField` | `bool` | 运行后清理文件 |
| `<IsFromPM>k__BackingField` | `bool` | 来源标志（PM） |
| `<OnError>k__BackingField` | `bool` | 错误标志 |

### 4.3 收敛与会话

| 字段 | 类型形态 | 说明 |
|---|---|---|
| `<AutoConvergenceParameters>k__BackingField` | 泛型集合 | 自动收敛参数集合 |
| `<AutoConvergenceStep>k__BackingField` | `i4` | 自动收敛步长/阶段 |
| `<OpenSessionFunc>k__BackingField` | `Func<...>` | 打开会话函数；授权/会话依赖注入点 |

### 4.4 设计含义

自主宿主不应只保存“用户输入参数字典”，而应显式建模一个类似的执行参数对象，至少包含：

```text
ExecutionParameters
  ├─ 文件输入：GRD / ROUGGRD / INLETGRD / SAM / Micro* 文件集合
  ├─ 网格状态：Meshvalid / MakeGRDElevation / NoGRDElevation / FromExpansion
  ├─ 收敛控制：AutoConvergenceParameters / AutoConvergenceStep
  ├─ 会话能力：OpenSessionFunc 或等价授权会话提供器
  └─ 清理策略：RemoveFiles / OnError
```

这比“直接写参数 XML”更接近 MUP 的真实边界，也更利于做版本门禁与可测试性。

---

## 5. `DASCFDComputationSequenceFactory`：块序列与本地/HPC 路由

定向方法包括：

- `GetDASCFDBlock`
- `getPreCFDComputationBlock`
- `getCFDGRDComputationBlock`
- `getCFDComputationBlock`
- `GetAcParamFromUsersParameter`

要点：

1. `getPreCFDComputationBlock` 方法体可见常量 `102400` 被 `conv.i8` 后传入某个 builder 调用，疑似内存/资源约束；静态证据只能确认常量与调用形态，不能确认其单位与语义。
2. `getCFDGRDComputationBlock` 创建 `DASCFDExecutionParameters` 实例并写入字段，随后把 GRDFile 交给 builder；这与“GRD 生成在主 CFD 前”一致。
3. `getCFDComputationBlock` 接收 `OpenSessionFunc`、auto-convergence 集合、`int`、`long` 等参数，并把它们写入执行参数对象；说明会话与收敛控制是主 CFD 块的前置依赖。
4. `GetAcParamFromUsersParameter(int, double, double, float, float, int, string)` 构造自动收敛参数集合，并对字符串参数按 `124` 分隔处理；这给出用户参数 → 自动收敛参数的明确转换入口。
5. 历史复核显示本地与 HPC 的差异不在业务逻辑，而在 `MTDSolverController<DASCFDObject>.BlockExecutor` / `HPCBlockExecutor` 注入哪一个 executor。

---

## 6. `DASPostCFDBlock` 与 logout 错误码

REA 对 `DASPostCFDBlock` 的用户字符串完整分页结果：

| 字符串 | 含义 |
|---|---|
| `[Block] Execute ` | 块执行日志前缀 |
| `2003` | 历史文档中出现过的错误/状态分支 |
| `message` | logout XML 中被读取的字段键 |
| `2020` | 历史 IL 结论：许可失败分支 |
| `2025` | 另一错误分支 |

结合历史文档：

- `DASPostCFDBlock::checkLogout` 读取运行日志的 `message` 值；
- `message == "2020"` ⇒ `DASPostCFDBlock_Error_CalculExeFinishAbnormalyLicenceError`；
- `message == "2025"` 也在同类分支中出现，但本次静态证据不足以给出完整语义；
- 后处理块不是“可选收尾”，它负责结果文件登记、输出回填和最终错误判定；跳过它等于取消要验证的结果链。

对二次开发的含义：

- logout 不仅是进度源，也是错误码源；
- 宿主必须把 `message`/错误码纳入结构化事件和终态判定；
- 不能只看 solver 进程退出码或 controller 的粗粒度 `Status`。

---

## 7. 对宿主化路线的更新判断

| 路线 | 本轮证据后的判断 |
|---|---|
| 宿主直接调用 `DASSolver` | 已知 argv 模板，但仍需复刻 GRD/DR/工作目录/授权会话/logout/后处理；不推荐 |
| 宿主构造 `DASCFDExecutionParameters` 并交给 MUP 块序列 | 最贴近原生边界；推荐作为二次开发抽象 |
| 宿主只做 UI 预设置 + 调 MUP 调度器 | 当前最稳妥；已有 `MupSendHost.cs` 原型与历史真实下发证据 |
| 自研 CFD 软件复用协议与块模型 | 可借鉴参数对象、块序列、会话注入、logout 错误码；不要直接复制专有 solver |

推荐接口边界：

```text
Host
  ├─ PrepareParameters() -> ExecutionParameters
  ├─ PrepareFiles(workdir, grd/rou/inlet/sam/micro) -> manifest
  ├─ SubmitViaMUP(executionParameters) -> controller
  ├─ Monitor(logout + controller status + result families) -> progress/events
  └─ Collect() -> result manifest
```

---

## 8. 未解问题

1. argv 第 2 位固定 `"0"` 的精确语义未证实。
2. argv 第 4 位 `<procId>` 是否等于 HPC 任务 processor id、本地线程号或进程槽位，需要更多日志确认。
3. `NO_TRACE` 的完整尾部字符串在历史日志中被截断，但 IL 模板给出完整值。
4. `GetAcParamFromUsersParameter` 的 7 个入参与 40/77 参数键的逐项对应尚未还原。
5. `2025` 错误码的完整语义需要更多 logout 样本或方法级 IL 精读。
6. `DASCFDComputationSequenceFactory` 中 `102400` 常量的单位与具体 builder 参数语义未证实。
7. 本机未发现真实成功算例工作目录，无法用真实 CFile/参数 XML/logout 做端到端样例校验。

---

## 9. 证据索引

- `docs/04-调研与对标/内网MUP发送CFD计算调查说明_20261116.md`
- `docs/04-调研与对标/内网MUP发送CFD_澄清回复_20261118.md`
- `docs/04-调研与对标/MUP_CFD薄宿主原型与真实下发链_证据复核_20261201.md`
- `docs/04-调研与对标/MUP_CFD输入输出协议_REA深挖_20261201.md`
- `<MUP安装目录>\DASCFDServices.dll`

REA 元数据 token 为构建局部坐标，绑定于上文 SHA-256 与 MVID；{{SECRET_*}} 占位符按原样保留。
