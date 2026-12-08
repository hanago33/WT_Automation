# MUP 宿主（CFD / 综合发送 + 结果文件下载）

一个**统一的、可参数化**的 MUP 宿主：

* `cfd` / `wra`：把「CFD 计算」和「综合计算」发送到 HPC 集群；
* `fetch`：把服务器库的结果文件从 FTP vault 拉到本地目录，供离线解析。

全部**不依赖 MUP GUI**。

宿主是**反射宿主**：运行时从 MUP 安装目录加载程序集，不需要编译期引用 MUP 的 DLL，
因此可以用 .NET 4.0 自带的 `csc.exe` 编译，源码保持 C# 5 语法。

```
tools/mup_host/
  MupSendHost.cs    # 宿主源码（唯一实现文件）
  build_host.bat    # 可复现编译脚本 -> tools/mup_host/bin/MupSendHost.exe
  README.md         # 本文件
```

> `bin/` 是编译产物目录，**不提交**（已由 `tools/mup_host/.gitignore` 忽略）。
> 源码里**不含**任何服务器地址、账号、口令或连接串；这些全部由调用方（Python 层）
> 通过环境变量注入。

---

## 1. 编译

```bat
cd tools\mup_host
build_host.bat
```

脚本使用 `%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe`（找不到时回退到
32 位 `Framework\v4.0.30319`），引用 `System.dll` / `System.Data.dll` / `System.Core.dll`，
输出 `bin\MupSendHost.exe`。编译无警告通过即视为成功。

> 源码禁止使用 C# 6+ 语法（`$"..."`、`?.`、`nameof`、表达式体成员、元组、`using static`）。

---

## 2. 环境变量

全部由调用方注入。**没有默认值的高危项**故意不提供默认值，避免误连。

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `MUP_SEND_KIND` | 是 | — | `cfd`、`wra` 或 `fetch` |
| `MUP_SEND_DB_CONN` | 是 | — | MUP 数据库连接串；兼容回退 `MUP_SB_CONN` |
| `MUP_SEND_CASE` | `cfd`/`wra` | — | Case GUID；兼容回退 `MUP_SB_CASE` |
| `MUP_SEND_SUBJECT` | `cfd`/`wra` | — | CFD：`ComputationObject.Id`；WRA：`WRAAnalysis.Id` 或 `ComputationObject_Id`（宿主自行解析）；CFD 兼容 `MUP_SB_COMP` |
| `MUP_SEND_LOGIN` | `cfd`/`wra` | — | `dbo.Identities.Login`；兼容回退 `MUP_SB_LOGIN` |
| `MUP_SEND_MUP_DIR` | 否 | `H:\Program Files\Meteodyn\MeteodynUniverse` → `C:\Program Files\Meteodyn\MeteodynUniverse` → `MUP_INSTALL_DIR` | MUP 安装目录（宿主从这里加载 DLL） |
| `MUP_SEND_SETTINGS` | 否 | `<MUP_DIR>\PROD_MUPSmartClient.ini` | 套件配置文件；兼容回退 `MUP_SETTINGS` |
| `MUP_SEND_VAULT_URI` | 是 | **无默认值** | 远端文件库 URI，例如 `ftp://user@host:21`；兼容回退 `MUP_SB_VAULT`。URI 内嵌口令（`ftp://user:pw@host`）一律拒绝 |
| `MUP_SEND_FTP_USER` | 否 | — | FTP vault 用户名。MUP 原生配置的 URI 只有 `protocol://host[:port]`（IL：`MTDRemoteFileVaultConfiguration::BuildVault` 先拼 URI，再单独 `new NetworkCredential(USER, PASSWORD)`），所以 URI 没带 userinfo 时宿主认这个变量；兼容回退 `MUP_FTP_USER`。有口令但没有用户名（两处都空）→ `ConfigError` |
| `MUP_SEND_FTP_PASSWORD` | 否 | — | FTP vault 口令（明文）。由 Python 层从 `MUP_FTP_PW` 或 `MUP_FTP_PW_FILE`（首行）解析后注入；宿主内部反射设置 `MTDRemoteFileVault.Credentials`（`set_Credentials` 是 internal，必须 `GetSetMethod(true)`）；**绝不打印、绝不进 argv、绝不落盘**；日志只记 `ftpUser=<set\|none>` / `ftpPassword=<set\|none>`；兼容回退 `MUP_FTP_PW` |
| `MUP_SEND_HPC_URL` | `cfd`/`wra` | — | 集群地址，例如 `https://host` |
| `MUP_SEND_HPC_LOGIN` | `cfd`/`wra` | — | 集群登录名 |
| `MUP_SEND_HPC_PASSWORD` | `cfd`/`wra` | — | 集群口令（**明文**）。宿主内部用 `MUPConfigurationHPCSettings.SetPassword` 加密后使用；**绝不打印、绝不落盘**；兼容回退 `MUP_HPC_PW` |
| `MUP_SEND_FETCH_FILES` | `fetch` | — | 要下载的 `Files.Id`；分号/逗号分隔，或 `@<文件>`（每行一个） |
| `MUP_SEND_FETCH_OUT` | `fetch` | — | 本地输出目录（宿主会创建）；文件按 `DisplayName` 落盘 |
| `MUP_SEND_FETCH_OVERWRITE` | 否 | `0` | `1` 允许覆盖已存在的同名本地文件 |
| `MUP_SEND_HPC_TEMPLATE` | 否 | `MTDJobs` | 作业模板名 |
| `MUP_SEND_HPC_VERSION` | 否 | `HPC_2019` | 枚举名必须存在（本机 MUP 1.10.1 有 `HPC_2012` / `HPC_2016` / `HPC_2019`） |
| `MUP_SEND_HPC_API_MODE` | 否 | `MICROSOFT` | 枚举名必须存在（`MICROSOFT` / `METEODYN`） |
| `MUP_SEND_INSECURE_TLS` | 否 | `0` | `1` 才接受自签证书，并打印警告；默认 `0` |
| `MUP_SEND_PRIORITY` | 否 | `MEDIUM` | 计算作业优先级：`VERYLOW` / `LOW` / `MEDIUM` / `HIGH` / `CRITICAL`（MUP `TaskPriority` 枚举名；以前写死 `0`＝`VERYLOW`，自动化发的作业永远最低） |
| `MUP_SEND_TIMEOUT_MIN` | 否 | `240` | 保活超时（分钟） |
| `MUP_SEND_POLL_SEC` | 否 | `20` | 保活轮询间隔（秒），最小 1 |
| `MUP_SEND_NOSUBMIT` | 否 | `0` | `1`：装配并注册 controller，但**不 Add**；退出码 5 |
| `MUP_SEND_DIAG` | 否 | — | `graph`：打印对象图后退出 6（不 Add） |
| `MUP_SEND_EVENTS` | 否 | — | JSONL 事件文件路径（同时写 stdout） |
| `MUP_SEND_LOG` | 否 | — | 人类可读日志路径 |

**脱敏**：连接串中的 `Password=` / `Pwd=`、HPC 口令、FTP 口令（`MUP_SEND_FTP_PASSWORD` / `MUP_FTP_PW`）、以及 vault URI 中的 userinfo
（`ftp://user:<PASSWORD>@host`）在日志和事件里一律替换为 `<REDACTED>`。

`fetch` 模式**不读** `MUP_SEND_CASE` / `MUP_SEND_SUBJECT` / `MUP_SEND_LOGIN` /
`MUP_SEND_HPC_*`：它只连数据库读元数据、连 vault 拉字节，不建计算对象、不提交作业。

---

## 3. 退出码

| 码 | 含义 |
|---|---|
| `0` | 成功（目标进入终态成功；`fetch` 全部文件下载并复核通过） |
| `1` | 装配/运行异常；`fetch` 有文件下载失败或大小不符 |
| `2` | 配置或输入校验失败（含 WRA 前置检查不通过、目标对象找不到） |
| `3` | `dispatcher.Add` 返回 null（没有 controller 命中；WRA 已算过也会走这里） |
| `4` | `dispatcher.Add` 抛异常 |
| `5` | `MUP_SEND_NOSUBMIT=1` 装配完成 |
| `6` | `MUP_SEND_DIAG=graph` 对象图输出完成 |
| `7` | 保活超时 |
| `8` | 终态失败 / 取消 / 停止 |

---

## 4. 状态判定（本次任务修复的核心）

`MTDComputationService.ComputationStatus` 数值语义：

```
0 Configuring  1 NotLaunched  2 Queued  3 Repairing  4 Running
5 Finishing    6 Failed       7 Cancelled  8 Stopped  9 Ok
```

判定规则：

* 终态成功：目标 `FinalStatus == 9`；
  若 `FinalStatus` 尚未回填而 `Status == 9`，也接受，但事件里标 `statusFallback=true`。
* 终态失败：`FinalStatus ∈ {6,7,8}`；`FinalStatus` 未回填时回退看 `Status ∈ {6,7,8}`。
* **`FinalStatus` 优先于 `Status`**。
* **一旦观察到终态立刻结束保活**。这一点修掉了内网旧宿主的两个真缺陷：
  1. 旧宿主在 `Status=Finishing` 且 `FinalStatus=Failed` 时继续空转 240 分钟；
  2. 旧宿主在目标已失败的情况下仍然返回 `rc=0`。
* CFD 模式：高程父与 CFD 都要终态；**只有 CFD 成功才 `rc=0`**；高程失败且 CFD 未成功 → `rc=8`。
  CFD 目标进入失败终态时**立即**结束保活，不再等待高程父。
* CFD 的高程父已进入失败终态、而 CFD 尚未被提交（`Status ∈ {0,1}`）时，**立即**以 `rc=8`
  结束，不再空等到超时；若 CFD 已在队列/运行中，则继续等它自己的终态。
* CFD 的 `SafeParentsToList()` 里找不到高程父时，宿主无法触发 `OnElevationHPCIdReceived`，
  该 CFD 永远不会被提交；此时以 `rc=2` fail-closed 并提示先看 `MUP_SEND_DIAG=graph`，
  不再静默等待 240 分钟。
* WRA 模式：综合控制器终态成功 → `rc=0`；失败/取消/停止 → `rc=8`。
* 超时 → `rc=7`，并输出最后的 `Status` / `FinalStatus` / `HPCJobId`。

---

## 5. 事件格式（JSONL）

每一行是 `EVT {json}`，同时写 stdout 和 `MUP_SEND_EVENTS` 文件；写入后立即 flush。
所有字符串都做 JSON 转义，**不含任何口令**。

```jsonc
{"event":"stage","stage":"principal|suite|provider|container|vault|fetch|hpc|login|subject|register","ok":true}
{"event":"subject","kind":"cfd|wra","id":"...","name":"...","compId":"...","synthesisNumber":1}
{"event":"add","returned":"MTDComputationControllerObject|NULL","errorCount":0}
{"event":"start","target":"elevation|cfd|wra","ok":true,"hpcJobId":0}
{"event":"poll","elapsedSec":0,"scope":"elevation|cfd|wra","status":4,"finalStatus":0,"hpcJobId":0,"progress":12}
{"event":"fetch","id":"<Files.Id>","name":"x.wrp","path":"D:\\out\\x.wrp","size":668556,"expectedSize":668556,"remoteStatus":0,"sizeOk":true}
{"event":"fetch_summary","requested":1,"ok":1,"failed":0,"outDir":"D:\\out"}
{"event":"result","ok":true,"exitCode":0,"reason":"success|fetch_failed|terminal_failure|timeout|nosubmit|diag|config_error|error","status":9,"finalStatus":9,"hpcJobId":0,"elapsedSec":0}
```

附加（非必需但稳定）的字段：

* `stage` 带 `note`；
* `subject` 带 `origin`（`case.Results` / `provider`）、WRA 额外带
  `wraAnalysisId` / `allCfds` / `parametersOk` / `resultsFiles` / `outputsOk` /
  `dataContainerOk` / `isLoaded`；
* `poll` 带 `terminal` / `statusFallback`；
* `preflight` 事件（CFD）：`compId` / `cfdId` / `outputsRows` / `resultFiles` /
  `alreadyHasResults` / `ok`；
* `preflight` 事件（WRA）：`wraAnalysisId` / `linkedCfds` / `unfinishedCfds` / `ok`；
* `graph` 事件（`MUP_SEND_DIAG=graph`）：对象图摘要。

---

## 6. 三种模式

### 6.1 `cfd`

复刻内网已验证的「一次 Add + 保活」流程：

1. 取 Case（`provider.FirstOrDefault<MTDCTSCaseObject>`）；
2. 从 `case.Results` 取 `DASCFDObject` 目标（**不自己 new、不 reparent**）；
3. `DataContainer` 必须来自该 CFD **自己的** `dbo.CFD` 行
   （`ComputationObject.CFD_Id` → `provider.FirstOrDefault<DASCFDObjectDataContainer>`），
   **绝不 new、绝不复用别的 CFD 的实例**；工况内其余 CFD 的 NULL 容器同样按各自的
   `CFD_Id` 解析；解析不到就 fail-closed（`rc=2`）。EF 关系是 1:0..1，共享实例会在
   回写时触发 `MTDCFDObject_DataContainer` 多重性错误；
4. 强制 `IsLoaded = true`；
5. Add 之前做只读 SQL 预检：`ComputationObject.CFD_Id` 非空，
   `CFDOutputs` 恰 1 行；非 NOSUBMIT/DIAG 时 `CFDResultFiles` 必须为 0
   （红线 10d，宿主自己也守，不依赖调用方）；
6. 注册 `MUP.Module.DAS.MUPDASController`，条件 `o is DASCFDObject`
   （用 `Expression.TypeIs` 构造 `Func<MTDComputationObject,bool>`，**不用 `o => true`**）；
6. `dispatcher.Add(cfd, true, false, out errors)` **只调用一次**；
7. 从返回的 controller 用 `SafeParentsToList()` 取高程父：
   * 有高程父：**只** `Start(false, <TaskPriority>)` 高程父；CFD 子由框架的
     `OnElevationHPCIdReceived` 自动提交（宿主不手动 Start CFD、不二次 Add）；
   * 0 个父：按 `PrepareCFDBase` 条件 A 的 standalone 分支，直接
     `Start(false, <TaskPriority>)` CFD 控制器（`start` 事件 `target=cfd`）；
   * 多个父但没有一个类型名含 `Elevation`：仍 fail-closed（不猜）；
8. 保活轮询，直到高程 + CFD 都终态。

### 6.2 `wra`

1. 目标对象 `MTD.WRAAnalysis.Model.MTDWRAAnalysisObject`；
2. 解析顺序：
   1. `provider.FirstOrDefault<MTDWRAAnalysisObject>(x => x.Id == subject)`；
   2. 枚举 `case.Results` 中的 `MTDWRAAnalysisObject`，匹配 `Id == subject`；
   3. 仍为 null 时，用只读 SQL 把 subject 当作 `WRAAnalysis.Id`（或 `ComputationObject_Id`）
      解析出 `ComputationObject_Id`，再重试 1 / 2；
   4. 全部失败 → `rc=2`，并打印 subject 与 case。
3. 采用 `case.Results` 里的实例（它带已载入的 Case 父对象，正是 `Add` 需要的 `caseTopo`），
   并通过 `IMTDDataProvider.Load` 载入对象图；`DataContainer` 只从 provider-known 实例补，
   **绝不 new**；强制 `IsLoaded = true`；
4. 校验：`AllCfds` 非空、`Parameters` 非空、`ResultsFiles` 为空、`Outputs` 非空；
5. **Add 之前**做只读 SQL 前置检查（见 §7），不通过 → `rc=2`，不 Add；
6. 注册 `WRAAnalysis.Controller.WRAAnalysisController`，条件 `o is MTDWRAAnalysisObject`；
7. `dispatcher.Add(wra, true, false, out errors)` 只调用一次；
8. **没有高程父链**：对返回的 `MTDComputationControllerObject` 直接 `Start(false, <TaskPriority>)`；
9. 保活轮询直到综合到终态。

### 6.3 `fetch`（服务器库结果文件 → 本地）

内网服务器库的 `Files` 表只有元数据，真实字节在 FTP vault。流程：

1. `provider.FirstOrDefault<MTDFileObject>(x => x.Id == <FileId>)` 逐个取文件行；
2. 读 `DisplayName` / `Path` / `Size` / `RemoteStatus`（`0` = Alive）；
3. `file.Resolve(vault, null, CancellationToken.None, 0L)` 是框架的**下载**原语：
   它先 `NeedsDownload()` 判缓存新鲜度，再经 vault 的 DownloadFunc 把字节拉到
   MUP 本地缓存（`MTDFileHandle.Resolve` 的 IL 依据）；只有旧版对象没有 Resolve
   时才回退 `Save(vault, ...)`（`Save` 是上传语义）；
4. 用 `file.OpenRead()` 读缓存流，复制到 `MUP_SEND_FETCH_OUT\<DisplayName>`；
   若 `OpenRead()` 不可用，回退到 `<vault.Local>\<Path>`（仅当 `Local` 是路径，
   两个随包 vault 类型的 `Local` 是 bool 标志，不会当路径用）；
5. 复核落盘字节数 = `Files.Size`；不等即该文件失败；
6. 全部成功 `rc=0`，任一失败 `rc=1`（事件里逐文件给 `error`）。

> `OpenRead()` **只读本地缓存**；本地没有该文件会 `DirectoryNotFound`。
> 2026-11-23 本机真库验证：`Save(vault)` 在缺缓存时返回 true 却不拉字节
> （`NeedsUpload` 为假），随后 `OpenRead()` 抛 `DirectoryNotFoundException`；
> 改调 `Resolve(vault)` 后同一文件下载成功（887278 B、MD5 与库一致）。
> 该模式不注册 controller、不建对象、不登录 HPC、不调用 `Add`，宿主自身只发 SELECT。
> `Resolve/Save` 是 MUP 框架实现，是否顺带更新 `Files` 元数据（如 `RemoteStatus`）
> 未单独核验。

**本地 vault（离线验证）**：`MUP_SEND_VAULT_URI` 是 `file:///...` 时宿主用随包的
`MTDLocalFileVault`（单例，经 `RootPath` 指向该目录），其余流程相同。这样同一套
fetch 命令能在没有 FTP 的机器上用本地库 + 本地 `local_*` vault 做真实字节下载和
后续 `.wrp` 解析验证；本地库的 `MUP_SEND_DB_CONN` 为
`Server=(localdb)\Meteodyn;Database=MUPLocalDb;Integrated Security=True;`。

---

## 7. 发送前的只读检查（fail-closed）

宿主内用 `System.Data.SqlClient` 执行，**只 SELECT，不写库**。

### 7.1 CFD

- `ComputationObject.CFD_Id` 必须非空；
- `CFDOutputs` 恰 1 行（缺失会在后处理 NRE）；
- 非 `NOSUBMIT` / `DIAG` 模式：`CFDResultFiles` 必须为 0（红线 10d）；
- 查询失败 → `rc=2`，不 Add。

### 7.2 综合（WRA）

```sql
-- ① 关联 CFD 数必须 > 0
SELECT COUNT(*) FROM dbo.WRAAnalysis_CFDs WHERE WRAAnalysis_Id=@id;

-- ② 未算完的关联 CFD 必须为 0（两跳：CFD_Id -> ComputationObject.Id -> ComputationObject.CFD_Id -> CFDOutputs.CFD_Id）
--    「算完」= ExecutionStatus=2 且 ErrorCode 为空；实库算完行的 ErrorCode 是空串 ''（不是 NULL），
--    所以按 NULLIF(TRIM(...), '') 判空，裸 `ErrorCode IS NOT NULL` 会把算完的 CFD 判成未完成。
SELECT COUNT(*) FROM dbo.WRAAnalysis_CFDs r
JOIN dbo.ComputationObject co ON co.Id=r.CFD_Id
LEFT JOIN dbo.CFDOutputs o ON o.CFD_Id=co.CFD_Id
WHERE r.WRAAnalysis_Id=@id
  AND (o.CFD_Id IS NULL OR ISNULL(o.ExecutionStatus,-1)<>2
       OR NULLIF(LTRIM(RTRIM(o.ErrorCode)),N'') IS NOT NULL);
```

`@id` 用 **`WRAAnalysis.Id`**（不是 comp id）。任何一条不满足 → `rc=2`，不 Add。
`MUP_SEND_NOSUBMIT=1` / `MUP_SEND_DIAG=graph` 是干跑模式：检查结果照常输出为
`preflight` 事件，但不阻断（不发送就没有风险）。同样的干跑口径也适用于
`ResolveWraSubject` 的 `ResultsFiles>0` 检查：已算过的综合在 NOSUBMIT/DIAG 下
只写 warning，不再拒绝装配演练；严格发送仍会 fail-closed。

---

## 8. 运行示例

### 8.1 内网真发（综合计算）

```bat
set MUP_SEND_KIND=wra
set MUP_SEND_DB_CONN=<内网 MUP 库连接串>
set MUP_SEND_CASE=<Case GUID>
set MUP_SEND_SUBJECT=<WRAAnalysis.Id 或 ComputationObject_Id>
set MUP_SEND_LOGIN=<内网账号>
set MUP_SEND_MUP_DIR=C:\Program Files\Meteodyn\MeteodynUniverse
set MUP_SEND_SETTINGS=C:\Program Files\Meteodyn\MeteodynUniverse\PROD_MUPSmartClient.ini
set MUP_SEND_VAULT_URI=ftp://<vault 账号>@<vault 主机>:21
set MUP_SEND_HPC_URL=https://<集群地址>
set MUP_SEND_HPC_LOGIN=<集群账号>
set MUP_SEND_HPC_PASSWORD=<集群口令>
rem 可选：
rem set MUP_SEND_INSECURE_TLS=1     （集群用自签证书时才加）
rem set MUP_SEND_PRIORITY=MEDIUM    （VERYLOW/LOW/MEDIUM/HIGH/CRITICAL；缺省 MEDIUM）
rem set MUP_SEND_TIMEOUT_MIN=240
rem set MUP_SEND_EVENTS=%TEMP%\mup_send_events.jsonl
rem set MUP_SEND_LOG=%TEMP%\mup_send.log

bin\MupSendHost.exe
echo exit code = %ERRORLEVEL%
```

### 8.2 干跑（只装配，不提交，不连集群）

在上面的环境里再加：

```bat
set MUP_SEND_NOSUBMIT=1
bin\MupSendHost.exe
```

预期退出码 `5`，事件里能看到 `principal / suite / provider / vault / container / hpc /
login / subject / register` 各阶段 `ok=true`、一条 `subject` 事件、以及一条 `result`
（`reason=nosubmit`）；**不会有 `add` 事件**。

### 8.3 对象图诊断

```bat
set MUP_SEND_DIAG=graph
bin\MupSendHost.exe
```

预期退出码 `6`，多一条 `graph` 事件，**不 Add**。

### 8.4 下载服务器结果文件（`fetch`）

```bat
set MUP_SEND_KIND=fetch
set MUP_SEND_DB_CONN=<内网 MUP 库连接串>
set MUP_SEND_VAULT_URI=ftp://<vault 账号>@<vault 主机>:21
set MUP_SEND_FETCH_FILES=<Files.Id>;<Files.Id>
set MUP_SEND_FETCH_OUT=D:\out\synthesis_1
rem 可选：set MUP_SEND_FETCH_OVERWRITE=1
bin\MupSendHost.exe
echo exit code = %ERRORLEVEL%
```

预期：`stage fetch` → 每个文件一条 `fetch` → `fetch_summary` → `result`。

本机离线同款（file:// 本地 vault；2026-11-23 已实测下载 887278 B 与库 MD5 一致）：

```bat
set MUP_SEND_KIND=fetch
set MUP_SEND_DB_CONN=Server=(localdb)\Meteodyn;Database=MUPLocalDb;Integrated Security=True;
set MUP_SEND_VAULT_URI=file:///H:/ProgramData/Meteodyn/MUP/local_<用户>_<GUID>
set MUP_SEND_FETCH_FILES=<Files.Id>
set MUP_SEND_FETCH_OUT=%TEMP%\mup_fetch
set MUP_SEND_SETTINGS=H:\Program Files\Meteodyn\MeteodynUniverse\PROD_MUPSmartClient.ini
bin\MupSendHost.exe
```
之后用 `py -3.11 mup_result_fetch.py --parse` 或
`mup_offline_export.export_case(wrp_path=...)` 在本地导出五件套。

---

## 9. 已知边界与注意事项

* **只发一次 Add**。`Add` 之后不要再调 `Add`；CFD 由框架在高程作业号回填时自动提交
  （`OnElevationHPCIdReceived`）。二次 Add 会产生重复 CFD 作业并污染结果。
* **宿主必须保持存活**。高程作业号回填与 CFD 自动提交都靠控制器自身轮询驱动，
  宿主提前退出 → CFD 永远不会被提交。所以保活轮询是必须的。
* **没有高程父的 CFD 走 standalone 分支**。MUP 的 `PrepareCFDBase` 在
  Case 里已有任一 CFD 带结果文件（条件 A）时会跳过高程、把父作业号传 `-1`，
  此时由 CFD 控制器自己提交。宿主对 0 个父调用 `Start(false, <TaskPriority>)`（`start` 事件
  `target=cfd`）；多父但没有一个类型名含 `Elevation` 时仍 `rc=2`，不在多父里猜。
  该分支需内网真机验证：HPC 是否接受无父作业、`Start` 返回 false 但 Status=4
  （已在运行）按成功处理、Status=1（未启动）则快速失败。
* **红线**：不要对**已有结果**的 CFD 调用 `Add`（MUP 的准备阶段会清理结果文件）。
  宿主在非 NOSUBMIT/DIAG 模式下会自己查 `CFDResultFiles` 并以 `rc=2` 拒绝；
  NOSUBMIT/DIAG 只读盘点时允许已有结果，并在 `preflight` 事件里标
  `alreadyHasResults=true`。
* **PostCFD 入口元素**（`dbo.Elements.IsFromPostCFD=1`）会让 WRA 走 PostCFD 分支
  （先算 PostCFD 再综合）。本宿主不额外处理该分支。
* **HPC 口令**：宿主用 `MUPConfigurationHPCSettings.SetPassword` 加密后交给 MUP；
  直接给 `Password` 属性赋明文会让 `GetUserParam()` 抛 base64 异常。
* **`WRAAnalysisController.dll` 不匹配 `MTD/MUP/DAS/MBA/MeteodynTasks` 前缀**，
  宿主显式加载它；缺它就没有 `WRAAnalysis.Controller.WRAAnalysisController`。
* `MTDManagerContainer.Add` 必须传强类型 `IMTDManagerBase[]`，宿主用
  `Array.CreateInstance(elementType, 2)` 构造。
* **TLS**：宿主启动时把 `ServicePointManager.SecurityProtocol` 设为
  TLS 1.0 / 1.1 / 1.2（用数值枚举，兼容 .NET 4.0 参考程序集）。内网 HPC 2019
  的作业 POST 通常要求 TLS 1.2；不设会出现 `could not create SSL/TLS secure channel`。
* 自签证书：`MUP_SEND_INSECURE_TLS=1` 才会放开校验，默认关闭；它只关闭证书校验，
  不改变上面的 TLS 版本设置。
* 本地/离线环境：`MUP_SEND_MUP_DIR` 指向的 MUP 安装目录必须存在且包含
  `PROD_MUPSmartClient.ini`；套件适配器构造失败时宿主以 `rc=1` 退出并在日志里给出精确原因。
* `fetch` 的本地缓存由 MUP 框架决定（本机实测是数据根 + `Files.Path`，如
  `H:\ProgramData\Meteodyn\MUP\SYNTHESIS_FILES\<名字>.wrp`；不同配置可能落在
  `tmp_*` 下），`MUP_SEND_FETCH_OUT` 是**另一次复制**（由宿主完成），源缓存保留；
  清理缓存不是宿主的职责。宿主自身只发 SELECT；框架 `MTDFileObject.Resolve`
  是否更新 `Files` 元数据（如 `RemoteStatus`）**未单独核验**，首验可在调用前后
  对比该行。

---

## 10. 安全边界

* 宿主**只 SELECT**，不 INSERT / UPDATE / DELETE 任何业务表；
* 不启动 MUP 客户端 / GUI；
* 不把口令、连接串、IP、vault 账号写进源码、文档或提交；
* 事件与日志统一脱敏。