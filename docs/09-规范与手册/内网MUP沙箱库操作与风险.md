# 内网 MUP 沙箱库操作与风险

适用：在内网（离线、服务器版 SQL Server）上建一个 MUP 能正常登录的**沙箱副本库**，
让自动化与 GUI 都在它上面跑，而不碰生产库。

配套文档：

- [`MUP切库操作手册.md`](./MUP切库操作手册.md) —— 单机切库工具 `mup_switch_db.py` 的命令与退出码。
- [`内网MUP自动化适配调查说明_20261112.md`](../04-调研与对标/内网MUP自动化适配调查说明_20261112.md) —— 只读探测 P1–P12 与 A/B/C/D 判定。
- [`内网MUP权限与副本库申请单_20261112.md`](../04-调研与对标/内网MUP权限与副本库申请单_20261112.md) —— 向 DBA 要权限的申请单。
- [`内网MUP代码适配清单_20261112.md`](../04-调研与对标/内网MUP代码适配清单_20261112.md) —— 代码侧已做/待做的适配。

本文只讲**「怎么建、怎么切、哪里会翻车」**，不重复上面几份的探测脚本与申请流程。

---

## 0. 结论先行

本地（2026-11-17）已经**实测通过**「沙箱库建成 → MUP 客户端真正登录进沙箱库」这条链路。
内网要复刻，成败取决于**六件事**，任何一件不成立都别急着往下走：

| # | 前提 | 不成立时的表现 | 谁负责 |
|---|---|---|---|
| 1 | SQL Server 版本**不是 Express**（生产库几十 GB ⇒ 必是 Standard/Enterprise） | 单库 10 GB 上限，建库/还原直接失败 | DBA 确认 |
| 2 | **只有走克隆路线时**才需要：服务账号对源库能跑 `DBCC CLONEDATABASE`（需 `dbcreator` 或 `sysadmin`） | 克隆报权限错；退回「DBA RESTORE 建库」路线 | DBA 授权 |
| 3 | 沙箱库**带着完整 MUP schema** 到场（本工具不建表） | 空库 ⇒ `plan()` 直接拒绝，登录也会被 `IsUpToDate` 拦 | 建库步骤 |
| 4 | 沙箱库的 `__MigrationHistory` **非空**（行数与客户端版本对应） | 客户端登录被 `IsUpToDate` 判为「数据库版本落后」直接拒 | 建库步骤 |
| 5 | 客户端 `user.config` 指向沙箱库（**服务器地址、认证方式也要对**） | 登录后进的还是生产库，或连不上 | 切库步骤 |
| 6 | 沙箱库配套的 **Vault 目录**与库同源（Vault 根在 `user.config` 的 `<SharedFolder>`，**切库工具改不了**，要 GUI 单独改） | 库里行都在，GUI 打开对象报文件找不到；或写者把测试文件写进生产 Vault | 换根步骤，见 [Vault 换根说明](./内网MUP沙箱库Vault换根说明_20261117.md) |

第 1、2 条只能问 DBA；第 3–6 条本仓库工具能覆盖或校验。

> **内网的目标是「没有任何项目的副本库」⇒ 阶段 1a 和 1b 都要做。**
> 1a 把 schema 和登录必需的保留表搬过来，1b 把站点/项目/算例清掉。
> 只做 1a 得到的是「带生产数据的副本库」，只做 1b 无从谈起（没有 schema）。
>
> 如果你的目标**只是**验证「客户端能不能登录沙箱库」，做到 1a 就够，不需要清库——
> 带着生产数据的副本库登录完全正常。
>
> 另有一个**申请单与代码相互矛盾**的权限项，见阶段 1b：清库要 `ALTER TABLE`，
> 而申请单明令不授 `db_owner`。**只做 1a 不涉及这条**；要做 1b 才必须先解掉。

---

## 1. 本地已完成的验证（事实基线）

这一节是**观测值**，不是推断。内网复刻时拿它当对照。

### 1.1 建库

| 项 | 观测值 | 来源 |
|---|---|---|
| SQL 版本 | `Express Edition (64-bit)` 16.0.1000.6 RTM | `SELECT @@VERSION` |
| 排序规则 | `SQL_Latin1_General_CP1_CI_AS` | `SERVERPROPERTY('Collation')` |
| 混合认证 | `IsIntegratedSecurityOnly = 0` | `SERVERPROPERTY` |
| 用户库数量 | 44 个（其中生产 `MUPLocalDb`、沙箱 `MUPLocalDb_skeleton_sandbox`） | `sys.databases` |
| 生产库体积 | 144.0 MB（分配值） | `sys.database_files` |
| 沙箱库体积 | 208.0 MB（分配值，实际数据远小于此） | 同上 |
| 沙箱库物理文件 | `H:\MUP_skeleton_bak\MUPLocalDb_skeleton_sandbox.mdf` | 同上 |
| schema 规模 | 100 表 / 2169 列 / 440 索引 / 158 外键 / 92 默认约束 / 9 个用户 schema | `sys.*` 计数 |
| `__MigrationHistory` | 生产 93 行，沙箱 93 行 | `SELECT COUNT(*)` |

### 1.2 登录

四条独立证据同时成立，才算「客户端真的登进了沙箱库」：

| # | 证据 | 观测值 |
|---|---|---|
| 1 | GUI 标题与登录身份 | `Meteodyn Universe 1.10.1.0`，登录用户 `admin (admin)` |
| 2 | **决定性证据**：SQL 侧进程归属 | `sys.dm_exec_sessions` 里 3 个会话的 `database_id` 指向 `MUPLocalDb_skeleton_sandbox`，`host_process_id` = MUP 的 pid |
| 3 | 客户端配置 | `python mup_switch_db.py --show` 输出沙箱库名 |
| 4 | UIA 树 | MUP 主界面控件在场，登录页三件套（用户名/密码/登录）消失 |

> **第 2 条是唯一不可伪造的证据。** 前三条都能在「其实没连上」的情况下看起来对：
> 标题是本地资源，`--show` 只读配置文件，UIA 只反映界面状态。只有
> `host_process_id` 把「这个 GUI 进程」和「这个库」钉死在一起。内网验收照抄这一条：

```sql
SELECT s.session_id, s.host_process_id, DB_NAME(s.database_id) AS db
FROM sys.dm_exec_sessions s
WHERE s.database_id > 4;   -- 排除 master/tempdb/model/msdb
```

再与 `tasklist /FI "IMAGENAME eq MUPSmartClient.exe"` 的 pid 比对。

### 1.3 验证过程中修掉的一个假故障

`mup_switch_db.py` 切库后曾打印：

```text
[FAIL] 启动/登录失败:
```

后面一片空白，但**登录其实是成功的**。根因：冷启动时登录页控件已经在 UIA 树里
（所以能取到矩形），但还没翻成「可见/可操作」；`type_keys()` 内部的
`verify_actionable()` 抛 `ElementNotVisible`，而这三个异常类
（`ElementNotVisible` / `ElementNotEnabled` / `InvalidElement`）是 `RuntimeError`
的子类且 **`str()` 返回空串**。

已修复：`mup_login_auto.login()` 在 deadline 内只重试这三类异常，其余照常上抛；
两个工具打印失败原因时用 `str(exc) or type(exc).__name__` 兜底。回归测试见
`tests/test_mup_login_wtstep.py::ColdStartNotReadyRetryTests` 与
`tests/test_mup_switch_db.py::test_empty_exception_message_still_reports_type_name`。

**内网看到下面这行不是失败**，是冷启动在等控件就绪：

```text
[INFO] 登录页控件尚未可操作，等待重试: ElementNotVisible
```

只要后面出现 `[OK]` 或退出码 0，就是成功。

---

## 2. 内网与本地最大的六个差异（风险表）

按「踩了会不会毁数据」排序。**R1–R3 是会毁数据的，R4–R6 只是会让你白干。**

### R1（高）Express 版 10 GB 单库上限

**事实**：SQL Server Express 每个数据库上限 10 GB（数据文件）。
**推导**：内网生产库「几十 GB」⇒ 那个实例**不可能是 Express**，必是 Standard 或 Enterprise。
**风险**：如果内网实际是 Express 而库又确实很大，那说明库被拆过或多个实例，任何「克隆/还原成一个库」的方案都会撞上限。
**动作**：问 DBA 一句 `SELECT @@VERSION`，把版本、Edition、单库上限写进实施记录。**不要猜。**

### R2（高）克隆/还原权限与落盘位置

| 路线 | 需要权限 | 副作用 |
|---|---|---|
| `DBCC CLONEDATABASE` | 源库上下文可执行 ⇒ 服务账号需 `dbcreator` 或 `sysadmin` | 新库落在**服务器默认数据目录**，不由你选路径 |
| `BACKUP ... WITH COPY_ONLY` + `RESTORE ... WITH MOVE` | `BACKUP DATABASE`、`CREATE DATABASE` | 备份文件路径必须**服务器端可见**；几十 GB 需等量空闲磁盘 + 数小时 |
| DBA 预建库（推荐） | 无（DBA 代劳建库） | 无 |

**最小权限申请写清这一条**：只做 `db_datareader` 的账号**跑不了克隆**。
申请单里已有这一项，实施时别把它删掉。

**另有一条与「建库权限」无关、但同样会让流程卡住的权限**：清库阶段（阶段 1b）的
`ALTER TABLE ... NOCHECK/CHECK CONSTRAINT` 需要副本库内的 `ALTER` 权限，
`db_datawriter` 不够。**只做 1a（DBA RESTORE + 登录）用不到这条**；
见阶段 1b 的「权限要求」。

**本机踩过的坑（会原样复现）**：

1. `DBCC CLONEDATABASE` 必须**在源库上下文里执行**。从 `master` 上下文跑会报
   `Msg 615: Could not find database ID n`——这**不是权限问题**，换错地方排查会白费半天。
2. 克隆产物被 SQL 有意设成**只读**。直接往上写会报 `Msg 3906: database is read-only`。
   必须先 `ALTER DATABASE <克隆库> SET READ_WRITE;`。

### R3（高）`__MigrationHistory` 空 ⇒ 登录被拒

**事实**：MUP 客户端登录前用 EF6 的 `IsUpToDate` 做**纯行数比较**（行内容不参与）。
**推导**：`DBCC CLONEDATABASE` 只复制 schema 不复制行 ⇒ 克隆库该表为空 ⇒ 客户端判定
「数据库版本早于客户端版本」⇒ 拒绝登录。**没有自动补行路径。**
**动作**：克隆路线必须调 `fill_clone_db()` 把保留表数据搬过去；DBA 走 `RESTORE` 的路线
数据本来就在，什么都不用补。
校验：`SELECT COUNT(*) FROM __MigrationHistory;` 应 ≥ 客户端期望值（本机 93）。

> 同类硬门还有两张：`Parameters`（空 ⇒ CFD 算不出来）、`OgcStream`（空 ⇒ 挂不上地形）。
> `mup_skeleton_db.py --verify` 会同时断言这三张非空。

### R4（中）客户端 `user.config` 不止 `<Database>` 一个变量

`mup_switch_db.py` **只改写 `<Database>` 一个标签**（`_DB_TAG = <Database>[^<]*</Database>`，
标签数不是恰好 1 个就拒绝）。内网如果「服务器地址 / 认证方式」也与本地不同，只切库名是不够的。

本地实测的数据库配置块（**只读**，未改动）：

```xml
<MUPConfigurationDatabaseSettings>
  <IsLocal>true</IsLocal>
  <AccessType>Local</AccessType>
  <Server>(localdb)\Meteodyn</Server>
  <Database>MUPLocalDb_skeleton_sandbox</Database>
  <Port>1433</Port>
  <ConnectionMode>Windows</ConnectionMode>
  <Timeout>120</Timeout>
</MUPConfigurationDatabaseSettings>
```

| 元素 | 内网需要确认什么 |
|---|---|
| `IsLocal` / `AccessType` | 连服务器实例时这两个值是否要改（本地是 `true` / `Local`） |
| `Server` | 实例名 + 端口。`--show` **不显示**它，需要单独读配置（只读，不要手改） |
| `ConnectionMode` | `Windows` = 集成认证；SQL 登录时是否要改成别的值 |
| `Timeout` | 大库首连可能超过 120 秒 |

**这几个值目前没有工具覆盖，也没有任何文档解释其语义**（本次检索全仓 `docs/` 无命中）。
内网实施时请：

1. 先在**测试机**上手工确认这五个元素的正确取值（改配置必须由人做，并留备份）；
2. 把确认结果回填进本文档，再决定是否给 `mup_switch_db.py` 增加 `--server` 等参数。

> **不要**用「改一个试试」的方式在生产机上试 `ConnectionMode`——认证方式写错会让客户端
> 连不上库，且退出时可能把错误值回写。

### R5（中）Vault 必须与库同源

库里 `Files.Path` 存的是**相对路径**（`DATAFILES\TIMESERIES\<guid>.tim`），GUI 按自己的
Vault 根去还原。自动化指到 A 目录、客户端指到 B 目录 ⇒ 库里行都在，GUI 打开对象报文件找不到。

内网形态：Vault 在服务器侧（`D:\MUPSQLFTP`，约 64 万文件），客户端以 **FTP 模式**
（协议 FTP / 主机 `10.102.96.50` / 端口 21；2026-11-23 起，原 `.59`）访问，不是本地盘、
也不是 UNC 直挂。SQL 主库仍在 `10.102.96.59,59700`，HPC 仍在 `10.102.96.64`。

**FTP 模式下「Vault 根」不是一个路径字符串，而是服务端账号的 Home 目录。** 内网实测
`newftpuser` 被沙盒连接和两个生产连接共用，所以**绝不能改它的 Home**——那会把两个生产
连接一起指到沙盒，生产数据反过来写进沙盒。正确做法是两把锁同时上：

| 锁 | 管住谁 | 落点 |
|---|---|---|
| ① FTP 账号 Home 隔离 | `MUPSmartClient.exe` | 新建 `sandboxftp`，Home = `D:\MUPSQLFTP_sandbox`；不动 `newftpuser`/`ftpuser` |
| ② 文件系统路径 + 三态守卫 | 自动化写者 | `MUP_VAULT_ROOT` = 沙盒目录（本地/UNC）；`MUP_PROD_VAULT_ROOT` = `D:\MUPSQLFTP` |

**只做 ① 不够**：写者用 `Path(vault_root) / <相对路径>` 直接写文件系统
（`mup_weather_import.py:1426/1518/1597`、`mup_terrain_import.py:1841/1908`），
仓库里**没有 FTP 客户端**（全仓无 `ftplib` / `FtpWebRequest`）。所以自动化执行机必须能以
**本地路径或 UNC** 看到沙盒 Vault；若只能 FTP 到达，写者无法工作，属硬阻塞。
账号怎么建、需要什么权限、要回传什么，见
[`内网MUP权限与副本库申请单_20261112.md`](../04-调研与对标/内网MUP权限与副本库申请单_20261112.md)
§4.0–4.3。

配套的写入保护：非生产库若配成**生产 Vault 根**，`mup_weather_import` 会直接
`db_guard` 拒绝（"副本库需配对副本 vault"）。这是故意的，别用 `--force` 之类的思路绕过。

判定是**三态**的（`mup_paths.copy_vault_verdict()`）：`ok` 放行、`is_prod` 拒绝、
`unknown` **也拒绝**。「认不出生产 Vault」不再当成「没有生产 Vault」放行。内网沙盒
Vault 全新、没有项目产物时，只有显式设 `MUP_PROD_VAULT_ROOT` 才能通过——
**换根的具体操作、播种判据与这个变量的设置见**
[`内网MUP沙箱库Vault换根说明_20261117.md`](./内网MUP沙箱库Vault换根说明_20261117.md)。

**结果下载（fetch）的 FTP 凭据**：宿主只在 `MTDRemoteFileVault.Credentials` 上取凭据
（`MTDFileHandle::DownloadFile` → `MTDNetworkHelper::BuildWebRequest`），不赋就是匿名，
服务器回 530。用户名取 vault URI 的 `user@`，没有就取 `MUP_FTP_USER`
（MUP 原生配置的 URI 只有 `protocol://host[:port]`，用户名单独提供）；口令由 `MUP_FTP_PW`
或 `MUP_FTP_PW_FILE`（首行）转成 `MUP_SEND_FTP_PASSWORD` 注入；匿名下载（不配口令）不受影响。
URI 配了口令却没有用户名、或 URI 内嵌口令时，`mup_result_fetch` 直接 `config_error` 并点名来源，
不再匿名重试后只剩一句 530。

### R6（中）内网可能没有 `sqlcmd`

**事实**：申请单实测内网服务器只有 `OSQL.EXE`，没有 `sqlcmd`。
**动作**：设 `MUP_SQL_BACKEND=dotnet` 走 .NET `System.Data.SqlClient`
（`tools/sqlclient_exec.ps1`，2026-11-12 已在服务器上验证可用）。
`sqlcmd` 路径解析失败时 `mup_sql.run_sql()` 会**明确提示**这个后端，不会静默切换。

### R7（中）锁等待：30 秒上限与「读其实不会被 DML 锁住」

**我们发出去的每一条 SQL 都带会话级锁等待上限**：`mup_sql.run_sql()` 在每个批次前
先发 `SET LOCK_TIMEOUT 30000`（owner 是 `mup_sql.LOCK_TIMEOUT_MS`，PCM 宿主
`tools/mup_pcm.ps1` 通过 `-LockTimeoutMs` 接收同一个值，不另存字面量）。
被别的会话锁住时 30 秒内以 **SQL 1222（Lock request time out）** 失败，
不会再让全链步骤挂到 120 秒 / 综合部分查询挂到 600 秒的子进程超时才被杀。
它只改锁等待上限，不改隔离级别，也不影响正常的长查询。

**边界（本机实测，别把读挂死都归给锁）**：本机 MUP 库
`is_read_committed_snapshot_on = 1`（RCSI），纯 `SELECT` 读者只申请 `Sch-S`，
与行锁、甚至表级 X 锁都兼容——**读路径挂死通常不是 DML 锁**。
在 `MUPLocalDb_sandbox` 上做过写-写对抗实测：写者在 30.1 秒（sqlcmd 后端）/
32.2 秒（dotnet 后端）拿到 1222，而同一时段读者不受影响。
真正会被这个上限救回来的是**写**（X 锁互斥，任何隔离级别都生效）
和 **schema 变更锁**（`Sch-M`，`NOLOCK` 也挡不住）。

**诊断顺序**（报错里出现 1222 或「Lock request time out period exceeded」时）：

1. 问库自己：`SELECT blocking_session_id, wait_type, wait_time FROM sys.dm_exec_requests WHERE session_id = <你的会话>`；
   阻塞方多半是同一台机上开着的 `MUPSmartClient`。
2. 确认目标库有没有 RCSI：
   `SELECT name, is_read_committed_snapshot_on FROM sys.databases WHERE name IN ('MUPDB','MUPLocalDb')`。
   值为 0 时读者会被并发写事务挡住，此时「读被锁 600 秒」才是合理结论；
   值为 1 时应转而怀疑数据量（大 blob 全表读）或链路/宿主，而不是锁。
3. 元素步（PCM 编号）**不再有全库扫描**：ComputationId 是元素内编号（取证见
   `mup_pcm.next_ids_per_element` 的 docstring——CPM 表上同一 ComputationId 可挂
   多个元素、且无唯一约束；WRA 取置信度先按元素过滤），写者只按本次元素读它自己
   的现有编号，成本与本次元素数成正比。历史：2026-11-26 内网生产库 14 万+ 元素时
   「扫全库 PCM blob 求最大编号」跑满 600 秒才扫到 14 万（每个元素一次
   BinaryFormatter 反序列化），整步被杀——那条路径已删除。

---

## 3. 操作步骤

> **阶段 0 一条写语句都不许发。** 包括 `BACKUP`、`CREATE DATABASE`、
> `DBCC CLONEDATABASE`、新建/修改 Vault 文件、改 `user.config`、点许可证对话框。

### 阶段 0：只读探测（不改任何东西）

按 `内网MUP自动化适配调查说明_20261112.md` 的 P1–P12 逐条跑，把结果填进回报表。
这一步的产出是「模式 A/B/C/D 判定」。**判定不出来就不要进入阶段 1a。**

### 阶段 1a：建副本库

**这一阶段本身不清库**——它只负责把「带完整 schema 的库」弄到场。清库是阶段 1b。

**如果你的目标只是验证「MUP 客户端能不能登录沙箱库」，做完 1a 就够了，直接跳到阶段 2。**
在带着生产数据的副本库里登录，和登录后能看见生产那些站点，都是正常且预期的。

**如果目标是「没有任何项目的副本库」（内网测试用的就是这个），继续做阶段 1b。**

**先纠正一个很容易走错的直觉：本工具不建 schema。**
`mup_skeleton_db.py` 里**没有一条** `CREATE TABLE` / `CREATE SCHEMA`——它只做一件事：
把一个**已经带着完整 MUP schema** 的副本库清成空站骨架。

这不是省略，是实测结论（工具 docstring 有记录）：MUP 客户端**不会**给空库建 schema。
内网实测空库 0 张表、0 条迁移历史，登录被 `IsUpToDate` 判成「数据库版本早于客户端版本」
直接拒；生产库 100 张表 / 158 条外键也没有任何可用的 DDL 生成入口，手写建表复现不了。

所以**目标库必须带着完整 schema 到场**。三条路线只是「谁搬 schema、搬多少数据」：

| 路线 | 谁执行 | 目标库怎么来 | 搬多少数据 / 产物大小 | 会清库吗 |
|---|---|---|---|---|
| 1（推荐） | DBA | DBA 用 `RESTORE` 建好 `MUPDB_intranet_verify` | 主库**全部数据**，与主库等量 | **不清**，本工具一行都不用跑 |
| 2 | 本工具 `--clone` | `DBCC CLONEDATABASE`（只有 schema，无数据行） | 只搬 26 张保留表 + 3 张混合表种子行 = **901 行**；本机实测实际占用 **15.4 MB**，**与源库大小无关** | 会，建完直接清 |
| 3 | 本工具 `--backup-dir` | `COPY_ONLY BACKUP` + `RESTORE WITH MOVE` | 主库**全部数据**，与主库等量 | 会，建完直接清 |

> **「不想复制整个主库」就选路线 2。** 这是唯一一条产物大小与主库大小无关的路。
> 代价：需要 `dbcreator` / `sysadmin`（克隆要在源库上下文建库），且克隆库只能落
> 服务器默认数据目录。内网未验证，大库的克隆**耗时**也没有测量数据——别承诺秒级。

> 路线 2 / 3 是**一条命令跑完建库 + 清库**，中间没有停点。只想要库、不想清，
> 就不要用这两条——用路线 1。

#### 路线 1（推荐）：DBA 直接 RESTORE，本工具不参与

让 DBA 从生产库做一份 `COPY_ONLY` 备份并 `RESTORE` 成 `MUPDB_intranet_verify`。
**名字必须带 `_verify` / `_test` / `_sandbox` 后缀**，否则后续任何写入工具的白名单闸
都会拒（`apply_ok()`），连清库也进不去。

DBA 侧只需要两条语句（路径必须是 **SQL 服务端可见**的路径）：

```sql
BACKUP DATABASE [MUPDB] TO DISK = N'<服务器路径>\MUPDB_copyonly.bak' WITH COPY_ONLY, INIT;
RESTORE DATABASE [MUPDB_intranet_verify] FROM DISK = N'<服务器路径>\MUPDB_copyonly.bak'
  WITH MOVE N'<逻辑数据文件名>' TO N'<服务器路径>\MUPDB_intranet_verify.mdf',
       MOVE N'<逻辑日志文件名>' TO N'<服务器路径>\MUPDB_intranet_verify.ldf', REPLACE;
```

逻辑文件名用 `SELECT name, type_desc FROM sys.database_files;` 在 `MUPDB` 里查。

这一步做完，阶段 1a 的验收项**天然全部满足**：数据是生产库的完整副本，
26 张保留表都在、`__MigrationHistory` / `Parameters` / `OgcStream` 都非空。
备份/还原/建库这些高危动作全部由 DBA 承担，自动化不碰。

> ⚠️ **不要**让 DBA「建一个空库」交给你。空库没有 schema，本工具会以
> `[FAIL] 无法规划清库集合: 目标库 <库名> 没有 MUP schema：26 张保留表一张都不存在（用户表共 0 张）`
> 拒绝执行——这是刻意的 fail-closed，不是权限问题，也不是参数写错。
>
> DBA 若坚持用 `DBCC CLONEDATABASE` 而不是 `RESTORE`，**必须同时把 26 张保留表的
> 数据搬过去**（克隆只有 schema），否则 `__MigrationHistory` 为空、登录被拒（见 R3）。
> 最省事的仍是直接 `RESTORE`。

#### 路线 2：克隆（生产库几十 GB 时唯一现实的选择）

```bash
py -3.11 mup_skeleton_db.py --db MUPDB_intranet_verify --clone --prod-db MUPDB
```

这条路线由两段拼成：`DBCC CLONEDATABASE` 只搬 **schema + 统计信息**（零数据行），
随后 `fill_clone_db()` 再跨库搬 **26 张保留表 + 3 张混合表的种子行**，
最后**直接接着清库**。**产物体积与源库大小无关**（本机实测实际占用 15.4 MB）。
需要 R2 的权限，以及阶段 1b 的 `ALTER` 权限。

**这条路线的实测范围必须说清楚**：本机验证用的是 29.5 MB 的库。产物大小确实与源库
无关（克隆不复制数据行），但 `DBCC CLONEDATABASE` 要复制**统计信息**，大库上这一步
本身要跑多久**没有测量数据**。内网实施时请 DBA 计时并回报，不要预设「秒级」。

**权限提醒**：克隆要在**源库上下文**建库，执行账号需 `dbcreator` 或 `sysadmin`，
权限面远大于路线 1。与申请单「不授 `db_owner`」的精神冲突——**建议由 DBA 代跑这条
命令**，自动化账号不拿这个权限。

#### 路线 3：备份还原（小库、有磁盘）

```bash
py -3.11 mup_skeleton_db.py --db MUPDB_intranet_verify --prod-db MUPDB --backup-dir D:\MUP_bak
```

搬全部数据，需要等量空闲磁盘与数小时，**同样会直接接着清库**。大库别选这条。

#### 阶段 1a 的验收（只读，不需要 `ALTER` 权限）

| 检查 | 期望 | 怎么查 |
|---|---|---|
| 库在、名字对 | `MUPDB_intranet_verify` | `SELECT name FROM sys.databases;` |
| 表数对得上 | 100 张用户表 | `SELECT COUNT(*) FROM sys.tables WHERE is_ms_shipped = 0;` |
| `__MigrationHistory` | 非空（登录硬门） | `SELECT COUNT(*) FROM dbo.__MigrationHistory;` |
| `Parameters` | 非空（CFD 参数集） | `SELECT COUNT(*) FROM dbo.Parameters;` |
| `OgcStream` | 非空（地形目录） | `SELECT COUNT(*) FROM dbo.OgcStream;` |

这四条 `COUNT` 全部 > 0、表数 100，1a 就算通过。**不需要 `--verify`**（见下）。

> ⚠️ **走路线 1（整库 RESTORE）时别拿 `--verify` 验收 1a。** `--verify` 的判据是
> 「用户数据已清」，而刚 RESTORE 出来的副本库用户数据是满的，它必然报
> `仍有用户数据未清：{'Sites': n, 'Cases': n, ...}` ——这是**正确行为**，不是库建坏了。
> 1a 只用上面三条 `COUNT(*)` 验收，或者干脆跳过验收直接进阶段 2 登录。
>
> **走路线 2 / 3 的不用管这条**——那两条是一条命令跑完建库 + 清库，`--verify` 可以直接跑。
>
> `--verify` 是阶段 1b 的验收工具。

### 阶段 1b：清成空站（**要「没有项目的副本库」时做**）

> **走了路线 2（`--clone`）或路线 3（`--backup-dir`）的话，这一步已经自动做完了。**
> 那两条命令是「建库 → 搬保留表 → 清库」一气呵成的，不要重复执行，只做本节末尾的验收。
> 本节只针对**路线 1（DBA 整库 RESTORE）**。

#### 为什么要清

**目标如果是「一个没有任何项目、可以随便折腾的副本库」，就必须清。** 副本库里原样
躺着生产库的真实站点，自动化再建一个站之后，你分不清「这个站是自动化建的」还是
「本来就在」——E2E 就没有判据了，测试数据也混着生产数据。清成空站是为了让
「建出来的东西」可归因。

只登录、只读核对、只看 GUI 能不能打开，**都不需要这一步**。

#### 命令

```bash
py -3.11 mup_skeleton_db.py --db MUPDB_intranet_verify --dry-run    # 先看计划，不写库
py -3.11 mup_skeleton_db.py --db MUPDB_intranet_verify              # 执行清库
py -3.11 mup_skeleton_db.py --db MUPDB_intranet_verify --verify --source-db MUPDB
```

`--dry-run` 会打印「整表清空 N 张 / 按行清空 N 张 / 整表保留 N 张」和每张表的待删行数。
**先看一眼这个数字对不对，再执行。** 加 `--sql-out <文件>` 可以把要执行的 SQL 导出来
给 DBA 先审。

#### 权限要求（容易漏的一条）

清库 SQL 不是纯 `DELETE`。`build_clear_sql()` 生成的是：

```sql
ALTER TABLE dbo.<每张表> NOCHECK CONSTRAINT ALL;   -- 先关外键
DELETE FROM dbo.<表> ...                            -- 再删行
ALTER TABLE dbo.<每张表> WITH CHECK CHECK CONSTRAINT ALL;  -- 最后校验
```

`ALTER TABLE` 需要对表有 **`ALTER` 权限**。`db_datawriter` + `db_datareader` **不够**，
执行会在第一条 `NOCHECK` 就失败。**具体错误号内网未实测**，但 SQL Server 对
「对象存在、你却没有权限」的典型文案是「对象不存在或没有权限」——看起来像库建错了，
很容易被引向错误方向。

现状冲突：申请单写的是「**不要授予** `db_owner`」，而 1b 的收尾要 `ALTER TABLE`。
**做 1b 之前必须先解掉这个冲突**，三种可选做法（让 DBA 选）：

| 做法 | 授予 | 说明 |
|---|---|---|
| A | `db_ddladmin`（限副本库） | 最省事；权限面比 `db_owner` 小，但仍能改结构 |
| B | `GRANT ALTER ON SCHEMA::dbo TO [<svc>]` | 更窄，只给改 dbo 下对象的权利；需 DBA 确认满足 |
| C | 清库由 DBA 代跑 | 自动化只读 + 写行；最保守，但每次刷新要人工介入 |

选 C 时用 `--dry-run --sql-out <文件>` 把待执行的清库 SQL 导出来交给 DBA 审核执行，
之后自动化只跑 `--verify` 校验结果。

**只做 1a 的话，这一条权限不需要申请。** 选定后把结果回填进申请单 §2，并同步本文档。

#### 1b 的验收

`--verify` 会断言前五条；最后一条它**不查**，需要单独确认：

| 检查 | 期望 | `--verify` |
|---|---|---|
| 保留表齐备 | 26 张都在 | ✅ |
| `__MigrationHistory` | 非空（登录硬门） | ✅ |
| `Parameters` | 非空（CFD 参数集） | ✅ |
| `OgcStream` | 非空（地形目录） | ✅ |
| 用户数据表 | 归零；混合表无用户行 | ✅ |
| `Identities` 有 `MUPUserObject` 行 | 存在 | ❌ 需手工查 |

最后一条的理由：写入工具在开工前按**操作员登录名**解析 OwnerId
（`SELECT TOP 1 Id FROM dbo.Identities WHERE Discriminator='MUPUserObject' AND Login=…`，
登录名来自 `--owner-login` / `MUP_OWNER_LOGIN` / 连接配置）；解析不到就直接
`db_guard` 失败（exit 4）——**不是 SQL 报错**，很容易误判成权限问题。
内网新库/干净库很容易缺这一行。确认命令：

```sql
SELECT COUNT(*) FROM dbo.Identities WHERE Discriminator = N'MUPUserObject';
```

为 0 时从源库补这一行，或给写入命令显式指定 owner。**所有资源写者 CLI 都支持 --owner-login，等价于 MUP_OWNER_LOGIN**；库里有多个
MUP 账号又不给登录名时写者会 fail-closed 并列出账号（旧行为是取 `TOP 1 Id`，
会把工程写成别人的，操作员登录 GUI 后看不到——内网实测）。

`--verify` **不断言绝对行数**：内网生产库天天有人用，机型曲线/参数集/地形目录每天都在长，
写死行数过几天必然假失败。判定只看与时间无关的事实。

### 阶段 2：客户端切库登录

前提：`user.config` 的 `Server` / `ConnectionMode` 已按 R4 确认正确。

```bash
set MUP_PASSWORD=...                                   # 只从环境变量读，不落盘
py -3.11 mup_switch_db.py --show                       # 确认当前库与配置路径
py -3.11 mup_switch_db.py MUPDB_intranet_verify --dry-run   # 只打印计划
py -3.11 mup_switch_db.py MUPDB_intranet_verify        # 备份 -> 关 MUP -> 切 -> 重启 -> 登录
```

工具的行为保证：

1. **默认备份** `user.config.bak_<时间戳>`，并校验备份与源文件 SHA-256 一致；
2. **先关 MUP 再写**（运行中的客户端退出时会回写配置，会覆盖切库结果）；
3. **原子替换**（临时文件 + `fsync` + `os.replace`）+ 写后回读比对；
4. **fail-closed**：`<Database>` 标签数不是 1、目标名含 `< > &`、为空或带首尾空白，一律拒绝。

回退：`py -3.11 mup_switch_db.py --restore-latest`。

### 阶段 3：冒烟验证（照抄本地四条证据）

1. `--show` 输出沙箱库名；
2. GUI 标题与登录身份正确；
3. **`sys.dm_exec_sessions` 的 `host_process_id` 等于 MUP 的 pid，且 `DB_NAME(database_id)` 是沙箱库**；
4. UIA 主界面控件在场、登录页控件消失。

第 3 条不成立就**不算登录成功**，即使前三条都好看。

---

## 4. 环境变量清单

所有脚本共用这一套（`mup_sql.py` / `mup_paths.py` 是唯一 owner）。

| 变量 | 作用 | 缺省 | 注意 |
|---|---|---|---|
| `MUP_LOCALDB_SERVER` | SQL 实例名（含端口） | `(localdb)\Meteodyn` | 内网必设 |
| `MUP_LOCALDB_NAME` | 默认库名 | `MUPLocalDb` | |
| `MUP_PROD_DBS` | 生产库名，**分号分隔**，与内置 `MUPLocalDb` **取并集** | `MUPLocalDb` | 内网必设 `MUPDB`；并集意味着内置名永远算生产库 |
| `MUP_SQL_USER` | SQL 登录用户名 | 未设 = 集成认证 | 与下一项**必须成对**，只给一个直接报错 |
| `MUP_SQL_PASSWORD_FILE` | 密码文件（首行即密码，UTF-8） | 未设 | ACL 仅服务账号可读；**不进 argv、不进日志** |
| `MUP_SQL_BACKEND` | `sqlcmd`（默认）/ `dotnet` | `sqlcmd` | 非法值直接报错，不静默回退；空白值视为未设 |
| `MUP_SQL_RETRY_ATTEMPTS` | 连接级瞬时失败的总尝试次数（含首次） | `3` | 1–10；`1` 关闭重试；非法值直接报错。只读语句可重试瞬时断开，写批次只在登录/握手前失败时重试 |
| `MUP_SQLCMD` | sqlcmd 可执行文件路径 | 自动发现 | 显式设置但文件不存在 ⇒ 报错（fail-closed） |
| `MUP_VAULT_ROOT` / `MUP_DATA_DIR` | Vault 根（**读写**落点） | ini `[data] path` → 盘符探测 → 默认目录 | 可给 base 根或 `local_*` 目录；内网**必设**为沙盒 |
| `MUP_PROD_VAULT_ROOT` | 生产 Vault 根，**仅用于比对** | 未设 ⇒ 走「有项目产物」启发式，认不出即拒 | 内网**必设**为生产 Vault。**不要填沙盒**——填成沙盒守卫永远判通过 |
| `MUP_PASSWORD` | MUP 客户端登录密码 | 无 | 只从环境读，不写盘、不打印 |

写库白名单（`mup_weather_import.apply_ok()`）：目标库名必须以 `_verify` / `_test` /
`_sandbox` 结尾（大小写不敏感）。**生产库名改成什么都不会被放行**——这是防止误写的最后一道闸。

---

## 5. 症状表

| 现象 | 含义 | 处理 |
|---|---|---|
| `[INFO] 登录页控件尚未可操作，等待重试: ElementNotVisible` | 冷启动竞态，**不是失败** | 等；超时才是失败 |
| `[FAIL] 启动/登录失败: RuntimeError` | 类型名是兜底（该类 `str()` 为空） | 查 MUP 是否真的起来；`--no-restart` 单独试 |
| 登录被拒，提示数据库版本落后 | `__MigrationHistory` 为空或行数不足 | 走阶段 1a 路线 2 的 `fill_clone_db` / 重新灌保留表 |
| `Msg 615: Could not find database ID n` | `DBCC CLONEDATABASE` 跑在了 `master` 上下文 | 换到源库上下文执行 |
| `Msg 3906: database is read-only` | 克隆产物只读 | `ALTER DATABASE ... SET READ_WRITE` |
| `Msg 18456` 登录失败 | 服务账号没有该实例的登录，或认证方式不对 | 见 R4 / 申请单 |
| `MUP_SQL_USER is set but MUP_SQL_PASSWORD_FILE is not set` | 凭据只给了一半 | 两项成对设置 |
| `sqlcmd not found` | 内网没有 sqlcmd | 设 `MUP_SQL_BACKEND=dotnet` |
| 偶发 `RuntimeError: sqlcmd failed`（stderr 为空）/ `无法读取目标库: sqlcmd failed` | sa/远端链路的间歇抖动；2026-12-03 两次内网事故都属此类 | 已在 `mup_sql.run_sql` 做有界重试（`MUP_SQL_RETRY_ATTEMPTS`，默认 3 次）；仍失败时原样重跑本步即可，连续出现再查链路与 `sp_who2` |
| 写计划直接 `db_guard` 失败（exit 4） | `Identities` 里没有 `MUPUserObject` 行 | 从源库补齐；`--owner-id` 只有气象/地形两条链路支持 |
| `[FAIL] 无法规划清库集合: ... 没有 MUP schema` | 目标库是空库（或结构不对），本工具不建表 | 让 DBA 用 `RESTORE` 建带 schema 的副本库（见阶段 1a 路线 1） |
| 清库第一条 `ALTER TABLE ... NOCHECK` 报权限错 | 账号缺副本库内的 `ALTER` 权限 | 见阶段 1b「权限要求」 |
| `--verify` 报「仍有用户数据未清」 | **正常**——刚 RESTORE 的副本库数据是满的；`--verify` 是 1b 的验收工具，不是 1a 的 | 1a 只用 `COUNT(*)` 验收，或直接进阶段 2 登录 |
| 库里行都在，GUI 打开对象报文件找不到 | Vault 不同源 | 见 R5 |
| `副本库 ... 需配对副本 vault：--vault-root 不得指向生产 vault` | 非生产库配了生产 Vault 根 | 把 `--vault-root` / `MUP_VAULT_ROOT` 指到副本 Vault，不要绕过 |

---

## 6. 红线

1. **HASP 许可**：永久禁区。不读、不写、不刷新、不点许可证对话框的「确定」。无狗时
   GUI 站点编辑器字段整体只读、无保存入口，这是**正常现象**，不是要绕的障碍。
2. **不用 `sa` 跑 pilot**。用最小权限服务账号；跑通后再谈是否扩展。
3. **不碰生产库**：`MUPLocalDb` 与内网 `MUPDB` 只读。`MUP_PROD_DBS` 的并集语义保证
   写工具永远拒它们。
4. **pilot 阶段不跑** CFD、WRA、综合发送——这三类会触发重计算与文件外发。
5. **不改 `user.config` 的其它元素**（R4）：切库工具只动 `<Database>`；其余要人确认、
   要留备份。
6. **不用 `/F` 硬杀 MUP**：会导致下次启动崩溃。软关闭（`close_mup()` 已经这么做）。
7. **密码**只经 `MUP_PASSWORD` / `MUP_SQL_PASSWORD_FILE`，不进命令行、不进报告、不进 Excel。
8. **清库（阶段 1b）只对 `_verify` / `_test` / `_sandbox` 结尾的库执行。**
   `_guard()` 在任何 SQL 发出前就拦住生产库名和白名单外的名字；`build_clear_sql()`
   生成的语句**不带库限定**（`DELETE FROM dbo.X`），只会作用于 `-d` 指定的那一个库。
   **不要**用其它方式（手写 SQL、SSMS 直接跑）绕过这两道闸去清库。

---

## 7. 回滚

| 回滚什么 | 怎么做 |
|---|---|
| 客户端切库 | `py -3.11 mup_switch_db.py --restore-latest`（还原前会给当前值再留一份备份） |
| 沙箱库 | `DROP DATABASE <沙箱库>`；工作区 GeoJSON 等文件需按 `fileId` 自行清理（回滚 SQL 不删文件） |
| 服务器侧 Vault | 只删自动化新建的文件；不删 `D:\MUPSQLFTP` 原有内容 |

---

## 8. 明确未验证的事项

以下都在本地成立、**内网未验证**，实施时不要当既有结论：

| 项 | 状态 |
|---|---|
| 内网 SQL 版本与单库上限（R1） | 未知，需 DBA 确认 |
| 内网服务账号能否跑 `DBCC CLONEDATABASE`（R2） | 未知，需 DBA 授权 |
| 内网副本库账号是否被授予 `ALTER`（**只有做阶段 1b 才需要**） | **未知，且与申请单「不授 `db_owner`」冲突**，见阶段 1b |
| `IsLocal` / `AccessType` / `Server` / `ConnectionMode` / `Timeout` 的正确取值（R4） | **全仓无文档**，需测试机实测 |
| 内网 Vault 形态是否 `local_*` 工作区（R5） | 需 P8 探测确认；本地只观测到「`<SharedFolder>` 是 base 根、`local_*` 在其下」，未观测到客户端创建那一刻。换根后按 [Vault 换根说明](./内网MUP沙箱库Vault换根说明_20261117.md) §7 第 2 条回传实际形态 |
| `MUP_SQL_BACKEND=dotnet` 在内网服务器上的完整链路 | 2026-11-12 只验证了单条连接，未跑全链 |
| 内网生产库实际行数（保留表） | 每天都在变，`--verify` 只用相对断言 |
| GUI 登录 + 完整站点操作 | 需要狗（HASP），pilot 阶段不做 |

---

## 9. 可复现性

```bash
# 建库/校验工具的纯逻辑测试
py -3.11 -m pytest tests/test_skeleton_db.py tests/test_mup_switch_db.py \
    tests/test_mup_login_wtstep.py -q

# 切库工具自身只读检查
py -3.11 mup_switch_db.py --show

# 骨架库计划（不写任何东西）
py -3.11 mup_skeleton_db.py --db MUPDB_intranet_verify --dry-run
```

测试只操作临时配置与假 UIA 窗口，不启 MUP、不碰真实 `user.config`、不连真实 SQL 实例。
