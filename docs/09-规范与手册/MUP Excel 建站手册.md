# MUP Excel 建站手册

> 适用版本：WT_Automation `ai/session-5`（2026-11-16）。
> 入口：`mup_excel_build.py`。样例工作簿：`samples/e2e_fullchain_sample.xlsx`。
> 2026-11-19 增补：链外前置 / 高程盲区 / 三口径边界（§2、§5.3、§5.5、§5.9、§5.10、§7.1），
> 依据当日的顺序依赖审计波（`docs/04-调研与对标/业务流顺序依赖审计_20261119.md`）。
> 2026-11-23 增补：资料库扫描 + 多分幅 `geodata`/`stack`、vault 文件登记（§5.3、§5.4、§5.4.1）。
> 2026-11-27 增补：链内全自动发送计算（`--send-cfd` / `--send-synthesis`，§5.9.1、
> §2 链序、§3 红线），依据内网全链在第 11 步被「CFD 没有结果」拦死的实测。
> 2026-12-01 增补：自动导出综合1–3（`products` 列、§5.13）、跳过等待综合4 Mapping
> （`--skip-mapping-wait`、§5.9.1）、TI/TISD 缺失降级提示、结果下载 FTP 直连兜底。
> 2026-12-08 增补：发送失败重发兜底（`--send-retry-max/--send-retry-backoff-seconds`、
> §5.9.1）、交付物与链路中间件分目录（`<交付目录>/_链路中间`、§5.13）。

## 1. 它是什么、不是什么

`mup_excel_build.py` 是一层**薄编排器**：读一份多 sheet Excel，按固定顺序调用既有
接口 CLI，把「建工程 → 建站点 → 挂地形 → 挂粗糙度 → 建气象 → 建机型 → 布点位 →
建绘图 → 配 CFD → 建综合 → 配限功率 → 配大风场 → 离线导出」串成一次可回滚的运行。

**是**：

- Excel 是唯一输入。列名 = 对应接口的 argparse 名（少一层转译）。
- 每步写库前跑 `chain_manifest` 的就绪探针，写库后跑 `outputProbe` 核对。
- 任一步失败立即停链，已落盘各步的 `rollback.sql` 按执行顺序完整记入 manifest。
- 被 Ctrl-C 中断时按已落盘 manifest 自动级联回滚；再按一次 Ctrl-C 中止回滚并列出遗留。

**不是**：

- 不产生任何业务 SQL。业务 SQL 全部由被调接口自己生成；编排器对库只有只读
  `SELECT COUNT(*)` 探针，唯一写通道是「执行接口自己落盘的 `rollback.sql` 原文」。
- 默认不触发计算。argv 面没有「本地/HPC/Post CFD/发送综合」；`synthesis` 只建对象。
  **例外（2026-11-27 起，链内全自动）**：显式 `--send-cfd` / `--send-synthesis`
  （总控台第 3 步的两个勾选）时，链会在建完 CFD 后（进入 synthesis 之前）与建完综合后
  （export-result 之前）各发一批到集群，复用内网已验收的 `MupSendHost.exe`，见 §5.9.1。
  另有 `--skip-mapping-wait`：综合1–3 前台等落库，`-Mapping` 交后台宿主，不阻塞导出。
- 不是 GUI 等价物的完整替代。已落库字段有清单（见 §5），未覆盖的见 §7。

## 2. 一次运行的流程

```text
解析 Excel（sheet 名与表头归一：下划线 → 连字符）
  → 静态校验（类型/枚举/必填 + 跨 sheet 依赖 + 核心容器 sheet 判据）
  → 逐 sheet 按 CHAIN 顺序：
       readyProbe（chain_manifest）→ 组装 argv → 调接口（dry-run 或 --apply）
       → 写后 outputProbe → 记录 rollback.sql
  → 汇总 excel_build_manifest.json（每步 argv、plan、rollback 路径、探针结果）
```

链序（`CHAIN`，改它等于改业务语义，须评估依赖）：

| # | sheet | 写者 | 说明 |
|---|---|---|---|
| 1 | `project` | `mup_project_import` | 工程容器（`dbo.Projects`），串最前 |
| 2 | `site` | `mup_site_import` | 站点 + Case + Configuration |
| 3 | `terrain` | `mup_terrain_import` | `--mount-stream` / `--mount-geodata` 站点挂载 或 `--tif` 全局库 |
| 4 | `roughness` | `mup_roughness_import` | 站点粗糙度挂载（`EnvironmentData` → `TopographyStream`） |
| 5 | `weather` | `mup_weather_import` | TIM/TI/TISD |
| 6 | `turbine` | `mup_turbine_import` | `.wtg` → blob → 12 行 |
| 7 | `element` | `mup_element_import` | mast / turbine / result 点位 |
| 8 | `mapping` | `mup_mapping_import` | `Quad_*` 绘图区域（`config-name` 仅用于把绘图追加进**库内已有**配置） |
| 9 | `config` | `mup_element_import` | 用户自定义元素配置（`--config-name`/`--element`）：Nomapping / Mapping 等；2026-11-26 起排在绘图**之后**，清单可直接写绘图 label（见 §5.7.2） |
| 10 | `cfd` | `mup_cfd_import` | CFD 对象 + 参数快照：**本步只建对象**；发送计算是链内的合成步 `send-cfd`（仅 `--send-cfd`，见 §5.9.1） |
| 11 | `synthesis` | `mup_synthesis_import` | `--seed` 首种子 或 `--clone-from` 克隆；要求库内 CFD 已有 9 族结果——`--send-cfd` 时由链在进入本步前算完并落库（§5.9.1），否则仍须链外先算 |
| 12 | `curtailment` | `mup_turbine_import` | `--curtailment-json` 分支；一行=一条规则 |
| 13 | `large-park` | `mup_largepark_import` | 一行=一座综合的大风场配置 |
| 14 | `export-result` | `mup_offline_export` | 离线导出（只读 Vault，无库写） |

空 sheet 或缺 sheet ⇒ 该步 skipped（不是错误）。**例外**：`project` / `site` 只要
sheet 在场且列头合法，就必须有数据行，否则静态校验直接报错停链——拦的是
「半声明的意图」，也避免下游在接口里才崩。

> **链序与运行期顺序是两条时间轴（必读）**：上面 14 步只覆盖**数据层**。
> 运行期还有一串动作——登录身份 → 运行时装配 → **高程作业** → 提交并起算 → 算完回写
> → 9 族结果落 vault——它们全部在链外，链既不触发也无法验证。因此
> **链跑绿 ≠ 运行期可发送**。链内明确不可达的三处前置：
>
> | 前置 | 卡在哪一步 | 链内有没有产出者 |
> |---|---|---|
> | CFD 结果 9 族齐套 | 第 11 步 `synthesis` | **`--send-cfd` 时有**（合成步 `send-cfd` 发送并等落库）；不勾选则没有 |
> | 高程作业已跑、父作业号已回填 | 第 10 步（运行期发送时才用到） | 由发送宿主在 `Add` 前自建（同一 Case 共享一个高程父对象，见 §5.9.1）；高程终态在库面仍不可观测 |
> | Vault 的 `{CaseGUID}_synthesis_{n}.wrp` | 第 14 步 `export-result` | **`--send-synthesis` 时有**（合成步 `send-synthesis` 等综合算完再导出）；不勾选则没有 |
>
> 完整判据、只读自检 SQL 与「三口径」说明见
> `docs/04-调研与对标/业务流顺序依赖审计_20261119.md`。
>
> 2026-11-19 起，第 11 / 14 步各有一个**可选的运行期等待门**（`wait-cfd-*` /
> `wait-synthesis-*`）：apply 时先只读轮询库面状态，算完才继续；留空则与旧行为一致。
> 它把「发送后等算完」变成链内可编排动作，但**不产生计算**，也不改变「数据层写者」的
> 定位——见 §5.10「计算完成等待」与 §5.13。

## 3. 安全与 fail-closed

| 规则 | 行为 |
|---|---|
| 生产库 `MUPLocalDb` / `MUPDB` | 默认硬拒，连 dry-run 也拒（提示先复制副本库）；确需对主库执行（CFD/综合发送只依赖主库）时显式 `--danger-write-prod`：同一授权透传给每一步写者，并允许链失败时自动回滚。主库场景的 `--vault-root` 必须指向 MUP 实际使用的生产 vault（本地根或 `ftp://` URI；指向本次产物目录下的副本 vault 会被拒绝，FTP 按 host/port/user 与连接配置比对） |
| `--apply` 目标库 | 非生产库必须以 `_verify` / `_test` / `_sandbox` 结尾 |
| `--rollback-manifest` | 同吃上面两道守卫（回滚也是写操作）；对主库回滚须显式 `--danger-write-prod` |
| 链内发送（`--send-cfd` / `--send-synthesis`，仅 apply） | 复用内网已验收的 `MupSendHost.exe`：**已有计算结果的对象一律跳过**（红线 10d），任一对象预检失败则整批一个 `Add` 都不做（fail-closed，链停在该合成步）。**只要派发过任何作业，链失败时不再自动回滚**——撤库对象会让已提交/运行中的作业失去归属；`compute.dispatched=true` 写进报告与 manifest，撤销留给人工或 `--rollback-manifest` |
| 运行中旧 manifest 残留（`--apply` 前置） | 目标目录发现 `status=="running"` 时 fail-closed 拦截；先判别「可能已成功、仅终态未落盘」（`likely_completed=true`：steps 全部 ok/skipped、无 in_flight、stopped 为空）——此时指引**不要回滚**，核对 steps 与交付产物、确认成功后手工改名归档再重跑；存在 failed/中断 steps 或 in_flight 非空时仍指引先 `--rollback-manifest` 清理 |
| 残留 in_flight（`--apply` 前置） | in_flight 的那次调用**不在自动回滚范围**（`run_rollback` 只消费 `rollback_plan`）：`stale_manifest.in_flight_recovery` 给出 work_dir/journal，文本模式补 `[ALERT]` 一行；文件面可手工 `mup_file_journal.rollback_journal(<journal 路径>)` 撤销（不自动执行） |
| `--recover-stale`（P1-12 方案 C） | 带 `--apply` 重跑同一 `--out-dir` 时，若上次 running 残留被旧 manifest 证明是**本链自己没跑完的半成品**，先按既有回滚机制清理再重跑。四道前置门（任一不满足即照旧 fail-closed，由人处理）：① `likely_completed=false`（疑似已交付的链带开关也**拒绝**，提示先人工核对）；② 无残留 in_flight（该次调用不在自动回滚范围）；③ 旧 manifest 的 `db` 与本次 `--db` 一致；④ `rollback_sequence` 无 gaps——**自动恢复只覆盖有 rollback 条目的步骤**，某段写了库而没有回滚条目时拒绝自动恢复并把 gap 逐条写进日志与报告。四门全过：按同一份 `rollback_plan` 逆序执行既有回滚（`_auto_rollback_chain`）→ 旧 manifest 置 `rolled_back` → 按 run_id 归档 → 本次运行继续；结果在 `stale_manifest_recovery` 与 `[recover-stale]` warning。回滚失败 fail-closed：旧 manifest 保持 running，一个接口都不调。dry-run + 开关只**预告**将撤销什么，不执行任何回滚。所有权只来自旧 manifest 的 `rollback_plan`/`file_journals`/`in_flight`，不按名字猜 |
| 旧 manifest 不可解析（`--apply` 前置） | 不静默跳过：加 warning「归档前请人工确认」，仍按归档流程处理——先把旧文件改名归档再写新 running manifest，不覆盖之前的证据 |
| 初始运行 manifest 写失败（`--apply` 前置） | fail-closed：不调用任何接口、不写库，`stopped` 含「无法建立运行 manifest，崩溃恢复不可用」与异常信息（中期/终态写失败仍降级 warning + stderr 即时输出） |
| 终态旧 manifest 归档 | 目标目录已有终态 manifest 时，新运行前原子改名为 `excel_build_manifest.<旧run_id>.json`，不覆盖旧文件 |
| 归档失败（`--apply` 前置） | 旧 manifest 改名失败（如目录只读/句柄占用）时 fail-closed：不写任何 manifest，`stopped` 含「无法归档」与路径，指引先自行移走/备份旧文件再重跑 |
| 回滚后 manifest 状态更新失败（`--rollback-manifest --apply`） | 不静默：文本模式打 `[WARN] manifest 状态更新失败（仍为 running）…`，JSON 负载带 `manifest_status_updated: false`；退出码不变（回滚本身成功），但重跑前需手工把 manifest 收口 |
| 未知列 / 未知 sheet | 报错（`EXIT_INPUT=2`），不静默丢弃 |
| 必填列缺失 / 枚举越界 / 类型不符 | 报错停链 |
| 某步接口退出码非 0 | 立即停链，manifest 落盘 |
| 写后探针不符 | 该步 failed，停链 |
| 断链/中断 | 按 manifest 逆序执行 `rollback.sql`；找不到的段落如实记 `rollback_gaps` |

退出码：`0` 成功；`2` 输入/守卫失败；`3` 链中某步失败或回滚未全部成功。

### 3.0 dry-run 与 apply 差什么（先看这里，别把 dry-run 的产物当故障）

| | dry-run（默认） | `--apply` |
|---|---|---|
| 写数据库 | 不写 | 写（副本库；主库须显式授权） |
| 写 manifest | **不写** | 写 `excel_build_manifest.json` |
| 各步状态 | 前几步可能 `ok`（只读校验通过），写库步骤记 `expected-dry-run` | `ok` / `failed` |
| 失败后回滚 | 无（本来就没写） | 按 `rollback_plan` 逆序执行（**派发过计算作业时不回滚**，见 §3 与 §5.9.1） |
| 向集群发送计算 | **不发**（`--send-cfd`/`--send-synthesis` 在 dry-run 下静默不生效，也不记合成步） | 勾选时在 `synthesis` 前发 CFD、在 `export-result` 前发综合 |

什么时候用 dry-run（试运行）：

- **第一次接一个新项目/新库**：先确认输入解析、工作簿生成、预检都过，再动库。
- **改过参数或换了 vault 之后**：dry-run 会重跑全部只读校验（库连通、白名单、
  文件存在、EPSG、站点/元素前置），能提前暴露「填错库名/路径」这类问题。
- **只想看计划**：dry-run 打印每步将写什么、回滚计划，不产生 manifest、不产生
  任何库行与 vault 文件。

它**不能**证明的事：写库 SQL 在目标库上的实际结果、写后校验是否通过、失败回滚
能否跑通——这些只有 `--apply`（优先副本库）才能验证。dry-run「全绿」不等于
「apply 一定成功」。

> **常见误会**：dry-run 失败时去输出目录找 `excel_build_manifest.json` 会**找不到**——
> 它只在 apply 模式落盘。要具体失败原因看主窗口「运行日志」的 `[FAIL]` 行；
> 总控台的失败弹窗现在也会直接显示「第一个失败的步骤：<sheet>：<原因>」。

### 3.1 副本库从哪来（GUI 默认值不许「凭空出现」）

单功能数据层入口默认只写副本库；勾选库选择框里的「允许写入主库」后也可以写主库
（选目标库 → 逐次逐字输入库名确认，写者侧同一份门禁）。全链构建与预览②的
「vault 未入库登记」走同一套授权（`--danger-write-prod`）。
这条边界是 2026-11-30 按用户工作流打开的：全链在主库跑到某一步失败后，操作员要能
进「分步执行 → 单步修复」就地改那一步（参数、目标库都对得上），再回全链继续；
单步入口默认沿用这条链的目标库，不需要重新找库名。副本库仍是默认保护带，但
**副本库本身不会凭空存在**——
2026-11-15 用户实测暴露过这个坑：总控台各入口原本各自写死默认名
（`MUPLocalDb_cfd_verify` / `_site_verify` / …），这些库在本机一个都不存在，
点「开始」只拿到 `Login failed ... Cannot open database`，界面却从不说明要先建库。

现在的行为（`WT_Launcher`）：

| 环节 | 规则 |
|---|---|
| 默认库名 | `<生产库名>_<用途>_verify`，生产库名取 `mup_sql.default_db_name()`（唯一权威源）；不再逐入口写死字面量 |
| 库不存在 | 弹框说明目标库的写库性质（副本库可直接建；主库需勾选「允许写入主库」并逐字输名），让用户选建库方式 |
| 创建方式 | 见下表两种；两者都走 `BACKUP ... WITH COPY_ONLY` + `RESTORE`，**生产库只做 SELECT 与 COPY_ONLY 备份**，不改一个字节 |
| 探测不了 | 返回「未知」并明确报「连不上库」，**不谎报不存在**（否则会误触发建库） |

两种建库方式（GUI 弹框「是 / 否」）：

| 方式 | 内容 | 能否跑通全链 |
|---|---|---|
| **含数据**（推荐，默认） | COPY_ONLY 备份 + 还原整个生产库：表结构 + 现有站点/工程数据 | **能**。实测 10 步全通 |
| **空库**（显式选项） | 同样还原，再禁用外键 → 逐表 DELETE → 恢复外键（`WITH CHECK CHECK`），得到结构完整、零数据行的库 | **不能**。见下方实测 |

> **空库为什么跑不通（2026-11-15 实测，`MUPLocalDb_emptytest2_verify`，100 表 0 行）**
> MUP 每个写者启动时都要从 `Identities` 表读 `MUPUserObject` 身份行来确定 OwnerId。
> 空库没有这一行，于是：
>
> ```
> project    failed  接口退出码 4：无法确定 OwnerId: no MUPUserObject in Identities
> site       failed  接口退出码 4：无法确定 OwnerId: no MUPUserObject in Identities
> terrain    failed  接口退出码 4：无法确定 OwnerId: no MUPUserObject in Identities
> roughness  failed  接口退出码 7：站点不存在：202608_Test
> weather / turbine  同样报 no MUPUserObject in Identities
> element / mapping / cfd / synthesis  下游统一报 站点不存在
> ```
>
> 因此 GUI 默认给「含数据」；空库保留给「结构检查 / 待补齐身份行」的场景，
> 选中后会明确告警。要让空库可用，须先向 `Identities` 补一行 `MUPUserObject`——
> 这一步的字段语义**尚未取证**，不要照猜。

~~`DBCC CLONEDATABASE(...) WITH COPY_ONLY`~~ **这条写法是错的，别再用了**，两个原因
（均为本机实测）：

1. `DBCC CLONEDATABASE` **不接受 `COPY_ONLY` 选项** → `Msg 195 'COPY_ONLY' is not a recognized option`；
2. 本机 SQL Server 是 **Express Edition 16.0**（`SERVERPROPERTY('Edition')`），
   而 `DBCC CLONEDATABASE` **在 Express 上不提供** → 去掉 `COPY_ONLY` 后报
   `Msg 615 Could not find database ID 5`。

手工建副本库：

```bat
:: A. 含数据副本（推荐；COPY_ONLY 备份 + RESTORE，用完删 .bak）
python -c "import pathlib,tempfile;from tools.verify_form_fill_datalayer import build_copy_db;print(build_copy_db('MUPLocalDb_verify', pathlib.Path(tempfile.gettempdir())/'bak'))"

:: B. 空库副本 = A 之后再清空数据行（只有 GUI 里有；对应
::    WT_Launcher.LauncherApp._copy_db_clear_rows，禁用外键→逐表 DELETE→恢复外键）
```

> 空库没有独立的 CLI 入口，因为它**目前跑不通全链**（见上），只作结构检查用。

## 4. 运行示例

```powershell
# 1) 先复制副本库（示例名必须落在白名单后缀）
python -c "import pathlib,tempfile;from tools.verify_form_fill_datalayer import build_copy_db;print(build_copy_db('MUPLocalDb_try_verify', pathlib.Path(tempfile.gettempdir())/'bak'))"

# 2) dry-run：只产 plan/rollback，不写库
python mup_excel_build.py --excel samples\e2e_fullchain_sample.xlsx ^
    --db MUPLocalDb_try_verify --out-dir _verify_out\try --json

# 3) 真正落库
python mup_excel_build.py --excel samples\e2e_fullchain_sample.xlsx ^
    --db MUPLocalDb_try_verify --apply --out-dir _verify_out\try ^
    --vault-root _verify_out\try\sandbox_vault ^
    --mup-vault-root "H:\ProgramData\Meteodyn\MUP\local_<用户>_<GUID>"

# 4) 失败后的级联回滚（先看序列，再执行）
python mup_excel_build.py --rollback-manifest _verify_out\try\excel_build_manifest.json ^
    --db MUPLocalDb_try_verify
python mup_excel_build.py --rollback-manifest _verify_out\try\excel_build_manifest.json ^
    --db MUPLocalDb_try_verify --apply

# 5) 异常崩溃/强杀后的前置检查与恢复（P1-9 / P1-12 方案 C）：
# 若运行过程中进程被杀或崩溃，目标目录会留下 status="running" 的增量 manifest。
# 再次以 --apply 启动时，编排器在任何接口调用前 fail-closed 拦截，提示旧 run_id、
# started_at 与残留 in_flight。编排器会先判别残留性质：
#   · likely_completed=true（steps 全部 ok/skipped、无 in_flight、stopped 为空）：
#     疑似「链已成功、仅终态落盘失败」——先核对 steps 与交付产物；确认成功则
#     不要回滚（回滚会把已交付的链整链 DELETE），手工把该 manifest 改名归档后重跑。
#     --recover-stale 对这种情况一律拒绝，不会替你回滚。
#   · 否则（存在 failed/中断 steps 或 in_flight 非空）：两条路——
#     a) 自动（P1-12 方案 C）：重跑时加 --recover-stale --apply。旧 manifest 证明
#        「本链没跑完」（likely_completed=false、无 in_flight、同库、每段写库调用
#        都有 rollback 条目）时，编排器先按同一份 rollback_plan 逆序回滚、置
#        rolled_back、归档旧 manifest，再开始本次运行；结果见 stale_manifest_recovery。
#     b) 手工：先按上述步骤 4 执行逆序回滚清理残留，再重新跑全链。
#     注意 in_flight 的那次调用不在自动回滚范围（--recover-stale 也不覆盖）：
#     检查其 work_dir 下的 rollback.sql，文件面可用 mup_file_journal.rollback_journal
#     (<journal 路径>) 手工撤销。有段写了库而没有回滚条目（rollback_gaps）时，
#     --recover-stale 拒绝自动恢复，gap 逐条列出，由人处理。
```

参数要点：

- `--vault-root`：vault 根（weather/terrain-tif/roughness 的写入落点，export-result 的读取源）。
  副本库默认用副本 vault，不得指向生产 vault；主库必须指 MUP 实际读的生产 vault。
  本地目录/共享与 `ftp://user@host:21` 都接受——FTP 下写者按拍平名直接上传并做 SIZE 校核
  （路线 C），不再要求本机存在同名目录。
- `--mup-vault-root`：**MUP 用户工作区** `local_<用户>_<GUID>`，只转发给 `large-park` 步。
  两者名字相近但语义不同，不要混用；不给则写者自行推断，多工作区时 fail-closed。
- `--out-dir`：manifest 与各步 plan/rollback 的落盘目录；缺省在系统临时目录。
  **同一 `--out-dir` 不支持并发 `--apply`**：并发运行会 last-writer-wins 互相覆盖
  manifest，rollback 证据可能丢失；同一目录的链必须串行执行。
  串行重跑时的 `--recover-stale`（P1-12 方案 C）也只帮你清理**有 rollback 条目的
  步骤**：某段写了库而没有回滚条目（gap）、或旧 manifest 无法证明「本链没跑完」时，
  自动恢复拒绝执行，残留照旧 fail-closed 由人处理。
  时间口径：manifest/report 正文里的 `started_at`/`finished_at`/`rolled_back_at`
  为本地时区 ISO 8601（含 `+HH:MM` 偏移）；归档备份文件名
  （`legacy-YYYYmmddTHHMMSSZ`）里的时间戳为 UTC。
- `--json`：stdout 只输出 JSON 负载，便于上层消费。
- `--send-cfd` / `--send-synthesis`（2026-11-27，仅 `--apply`）：链内全自动。建完 CFD 后
  先发集群算完（进入 synthesis 之前）、建完综合后（含限功率/大风场）再发综合算完
  （导出之前）。复用 `MupSendHost.exe`；已有结果的对象跳过；作业派发后链失败不再自动
  回滚。`--send-login`（缺省取连接配置的登录名）、`--send-timeout-min`（缺省 240）、
  `--send-poll-seconds`（缺省 20）控制宿主。详见 §5.9.1。
- `--skip-mapping-wait`（2026-12-01，与 `--send-synthesis` 同用）：综合1–3（名称不以
  `-Mapping` 结尾）仍在前台批量发送并等落库，`-Mapping` 交独立后台宿主进程发送/等待，
  本链不阻塞、直接导出 1–3；pid/日志/receipt 记入 `manifest.compute.mappingSend`。
  名称无法区分时退回整批等待并告警。详见 §5.9.1。
- `--owner-login`（2026-11-27）：写库时 `OwnerId`/`CreatorId` 用的 MUP 登录名。优先级
  `--owner-login` > `--send-login` > 环境变量 `MUP_OWNER_LOGIN` > 连接配置的 MUP 登录名；
  解析出的值通过 `MUP_OWNER_LOGIN` 环境变量交给每个写者子进程，并记进报告
  `ownerLogin` 与 manifest `owner_login`。**多账号库必须能解析到**：库里恰好一个
  `MUPUserObject` 时自动用它；多于一个又解析不到登录名 ⇒ 写者 fail-closed 并列出账号
  （旧行为是取 `TOP 1 Id`，会把工程写成别人的，操作员登录 GUI 后看不到自己建的工程
  ——内网 2026-11-27 实测）。

```powershell
# 6) 内网一键全链（含发送 CFD / 综合并等结果落库）
python mup_excel_build.py --excel samples\e2e_fullchain_sample.xlsx ^
    --db MUPDB --apply --danger-write-prod ^
    --vault-root "ftp://<用户>@<主机>:21" ^
    --send-cfd --send-synthesis --send-login <MUP登录名> ^
    --out-dir _verify_out\intranet
```
- `--assume-curtailment-enabled`：`curtailment.analysis` 指向**库内既有综合**、
  工作簿故意不给 synthesis 行时使用；表示调用方已在 GUI 勾选该综合的
  「计算限功率」。静态门降级为 warning；apply 模式的写后探针仍复核
  `Global_ComputeCurtailment=1`，未启用则该步 failed。工作簿如果带了该综合的
  synthesis 行，本开关不让步：那一行仍必须 `compute-curtailment=true`。

## 5. Sheet 与列参考

> 需要检索「某列叫什么、什么类型、必填与否」时，用生成的
> `docs/09-规范与手册/Excel列清单.csv`（扁平）或 `Excel列清单/`（按 sheet 拆分）。
> 两者由 `py -3.11 tools/export_excel_columns.py` 从 `mup_excel_build.SHEET_COLUMNS`
> 生成，**不要手改**；改了列定义要重跑，`tests/test_excel_columns_catalog.py` 会对账。
> 下文表格是人读的说明，权威定义仍在 `SHEET_COLUMNS`。

通用约定：

- **列名**写 `power_value` 或 `power-value` 都可以（下划线归一成连字符）。
- **布尔词表**：真 = `true/1/yes/y/是`；假 = `false/0/no/n/否`。
- **相对路径**按 Excel 所在目录还原（不随当前工作目录漂移）。
- 单元格留空 = 不传该 flag，由写者缺省值兜底。**想要「Excel 生效」的证据，就必须填非默认值**。

### 重跑与既有同名对象（skip / replace）

内网重跑同一份工作簿时，上次运行留下的工程/站点/地形/粗糙度/气象/机型会让
第一步就撞 `CONFLICT`。预检（`--vault-preflight`，Launcher 全链构建默认开启）先只读
盘点，再把决策交给一次人工选择（`--vault-on-existing` / `--turbine-on-existing`，
Launcher 的预检对话框）——**默认 `fail` 停链，不会静默复用或覆盖**：

对话框内容按五节分列：一、库内已有同名对象（工程/站点/气象）；二、vault 已有同名
文件（地形/粗糙度/气象）；三、库内已有同名机型；四、计算对象现状；五、库内已有
同名元素配置（`CaseElementConfiguration`，如 `Mapping`/`Nomapping`）。第五节给出
每行配置的既有 Id、元素个数与「组成是否一致」——一致才允许跳过沿用，不一致时跳过
按钮不可用，只能覆盖重建（先删后建，旧行进回滚脚本）。**若链在写任何库行之前就
撞上同名配置，也走同一张对话框**（报告字段 `config_collisions`、
`failure_stage=preflight`），不需要先手工删 config 行或加 `replace` 盲重跑；此时
第一至四节照常只读盘点并列出，不会因为「配置先报错」而跳过站点/地形/粗糙度/机型/
计算现状检查（2026-12-02 内网：旧顺序在配置处早退，对话框只剩第五节）。对话框在
主窗口中心弹出。
第四节只读盘点
本工作簿将建的 CFD / 综合在目标库里**建了几个、算完几个**（口径 =
`mup_compute_wait.case_status_snapshot`，与计算等待门同源；实库「算完」是
`ExecutionStatus=2 + ErrorCode=''`，空串按无错误），供重跑续跑时判断「还该不该再发
计算」。它**只是提示**：不改变跳过/覆盖按钮的可用性，也不阻链——真正的前置门是
synthesis 行的 `wait-cfd-timeout-min` 与发送宿主发送综合前的完成检查。

| 对象 | `skip`（跳过/沿用） | `replace`（覆盖/重建） |
|---|---|---|
| vault 文件（terrain/roughness） | 不上传；既有文件须与本次源文件**字节一致**（本地直接 MD5；FTP 下：库内既有登记 `Files.Hash+Size` 已等于本次源文件时只核对远端 `SIZE`，只有 vault 有同名孤儿文件、库内无登记时才 `RETR` 回读 MD5） | journal 备份旧字节后覆盖 |
| project / site | 不调用写者；沿用既有行，刷新工程经纬度 / 站点投影，`OwnerId` 接管为当前写入账号 | 无 `ProjectDocuments`/`ProjectLinkItem`（工程）或无站点从属数据时删除重建；否则降级为沿用 |
| terrain | 写者 `--on-existing skip`：沿用同一 `Files`/`GeoData` 行身份，刷新 Hash/Size/Epsg/FootprintJSON/AccessLevel/OwnerId；站点已挂同一 File 时不重复挂载 | 同上但先 journaled 覆盖 vault 字节；不能确认同一登记时拒绝 |
| roughness | 链级沿用：预检已核对源文件 MD5 与既有 `Files.Hash`，且确认站点已挂着同一条 File；只接管 `OwnerId` | 同 `skip`（写者无删除重建路径） |
| weather | 沿用既有 `Climatologies`（要求高度层非空），接管 `OwnerId` | 同 `skip`（写者无删除重建路径） |
| turbine | 写者沿用既有 `WTType`；链级把 `OwnerId` 接管为当前写入账号 | 旧行改名归档（`原名~old-…`）后用本次 `.wtg` 重建；版本策略另行 `--version-on-existing` |

判定与执行的所有权：`probe_existing_target` / `existing_registration`（各写者）只回答
「是不是同一条登记、能不能沿用」；编排器只搬事实并执行归属/投影修正，修正 SQL 的
`rollback.sql` 落在 `out_dir/<mode>/reuse-<sheet>/`，进 `rollback_plan`
（`reused_existing=true`）。**同一 sheet 内「既有可沿用行」与「新建行」混排**超出写者
能力时，预检直接停链并说明拆表方式，不会写到一半才失败。

链内下游（不在预检对话框里的部分）按同一决策转发 `--on-existing skip`：

| sheet | `skip` 行为 |
|---|---|
| element | 同型同名标签沿用，只 INSERT 缺的那些；全部已存在时整步 `SKIPPED`（exit 0） |
| config（`Configuration_Element` 挂载行） | 既有配置的元素组成与本次一致才沿用；不同则 `CONFLICT`（不偷改别人的配置）；预检对话框选「覆盖/重建」则先删后建 |
| mapping | 同名绘图沿用**同一个 Elements 行**：几何/高度与工作簿一致则整步 `SKIPPED`；不一致（典型：上次按旧算法写歪的框）则原地 `UPDATE Quad_*` 对齐工作簿，旧值进 `rollback.sql`；不新建 |
| cfd | 已占用的 `(Direction, Stability)` 沿用，只建缺的风向；全部已占用时 `SKIPPED` |
| synthesis | 显式 `--name` 的唯一同名综合沿用（不给名字或同名不唯一仍 fail-closed） |
| curtailment | 同名限功率规则**内容完全一致**才沿用（阈值/迟滞/模式/绑定元素任一不同仍 `CONFLICT`，避免把旧规则当本次配置）；全部一致时整步 `SKIPPED` |
| large-park | 按综合名 upsert（既有配置走 UPDATE），天然幂等 |

> `skip` 会改变归属：私有对象（`AccessLevel=2`）被接管后，原 Owner 在 MUP GUI 里将
> 看不见；旧 OwnerId 在回滚脚本里，可还原。要让对象留在原 Owner 名下，选 `fail` 并
> 在 GUI 里手工处理。

### 5.1 project

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `name` | str | ✔ | 工程名（`dbo.Projects.Name`，无唯一约束） |
| `access-level` | enum | | `public/group/private`；枚举语义未经 GUI 验证 |
| `latitude` / `longitude` | float | | 工程在地图上的标记点（与算例无关）。`mup_project_excel_fill` 由站点中心按工程 EPSG 反算 WGS84 填入；反算不出时才用模板占位值 |
| `replace` | bool | | 副本库内删同名工程后重建；工程有从属行时拒绝（见下） |

> **Owner 归属**：工程行（以及站点/气象/机型/地形/粗糙度）的 `OwnerId`/`CreatorId` 按
> 操作员登录名解析（所有资源写者 CLI 都支持 `--owner-login`，等价于 `MUP_OWNER_LOGIN`；链内自动注入）。多账号库里
> 不再取「第一个账号」——那会让操作员在自己的 MUP 里看不到新工程。

> `--replace` 的**前提是该工程没有任何 `ProjectDocuments` / `ProjectLinkItem` 从属行**
> （两张子表的外键都是 `ON DELETE NO_ACTION`）。实测（2026-11-16，副本库 2 文档 + 2 链接）：
> 写者直接 `CONFLICT` 拒绝，退出码 6，**不产出任何计划文件**，工程行与子行逐字节不变
> ——所以不会出现「删了工程、把子行留成孤儿」。要重建就在 MUP/GUI 侧先删这些子行，
> 或换工程名。另一条边界：`--replace` 的回滚脚本只删本次新插入的工程行，**不恢复**
> 被替换掉的旧工程行（旧行需重建）。
>
> 从属计数改为**每张子表各一次查询**（2026-11-27）：dotnet 读通道只返回第一个结果集，
> 把两条 `SELECT COUNT` 合进一批会被判成「短读」而拒绝 `--replace`（内网实测）。短读/
> 非计数形状仍然 fail-closed。

### 5.2 site

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `name` | str | ✔ | 站点名；其它 sheet 的 `site` 列按它引用 |
| `description` | str | | |
| `case-name` | str | | 缺省 `WT` |
| `access-level` | enum | | |
| `center-x` / `center-y` / `radius` | float | | 圆形范围 |
| `wkt-file` | path | | 官方投影 WKT 文本（`--wkt-file`）；与 `epsg` 二选一 |
| `epsg` | int | | 站点声明投影 EPSG，**投影的唯一口径**（2026-11-27）：写者按内置 MUP 目录同款模板生成 WKT（CGCS2000 带前缀 3° 带系 4513–4533、6° 带系 4491–4501；4531 的 725 字符官方文本逐字节锚证），并校验 `center-x` 落在该带（40 带 = 4528 / CM 120 / 假东 40500000）。非模板族 EPSG 写者 `INPUT` 拒绝 → 改用 `wkt-file`。`mup_project_excel_fill` 会按工程解析值自动填本列；tif/资料库没有 EPSG 声明时按站点中心 X 的带号前缀推断（40 带 → 4528），推断不出才要求预览⑤手工指定 |
| `replace` | bool | | 副本库内删同名站点后重建 |

> **地形 tif EPSG 与工程 EPSG 分离（2026-12-08 统一口径，参见官方问答第 21 期）**：
> - 地形/粗糙度 tif 的 EPSG 只描述文件自身投影（例如 NASADEM / ESA WorldCover 为 WGS84 Geographic **EPSG:4326**），只用于地形/采样与文件登记；**不能**替代工程投影。
> - 工程/模型投影描述站点与计算域的平面坐标（如 8 位带前缀 X 的前两位为带号，40 带 → CGCS2000 3° GK **EPSG:4528**）。
> - `mup_project_excel_fill.resolve_project_epsg` 是建站工作簿生成与 UI 预览/体检卡/计算域覆盖判定的唯一解析入口（`target_epsg` 显式平面 > `terrain_epsg` 平面 > 经纬度 tif 或无声明时按站点中心 X 带号推断）。覆盖判定（`mup_environment_plan.domain_bbox`）必须使用工程 EPSG 把计算域转到 WGS84，不再把 4326 当作计算域平面投影。

### 5.3 terrain

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `site` | str | | 挂载目标；`mount-stream` / `geodata` 行必填 |
| `mount-stream` | str | | OGC 流目录名（`NASADEM30m` / `oro:NASADEM` / `SRTM30m` / `SRTM90m_Meteodyn`） |
| `tif` | path | | 全局库模式，与 `mount-stream` / `geodata` / `tiles` 合计四选一 |
| `terrain-name` / `target-epsg` | str/int | | |
| `access-level` | int | | 仅 tif 模式（0/1/2） |
| `description` / `footprint-json` | str/path | | |
| `mount-site` | bool | | 仅 tif+site：站点缺地形骨架行时同事务自建 |
| `case` / `replace` / `require-peer` | | | |
| `wkt-file` | | | 投影 WKT 文件 |
| `allow-projection-overwrite` | bool | | |
| `file-order-index` | int | | `FileOrderIndex`：实测地形在上=较小、在线地形在下=较大。现网金样全 0（单层） |
| `stack` | bool | | 在既有挂载之外**再叠一层**（新建地形骨架行，不删既有行）。`--tif` 路径必须同时给 `mount-site` |
| `allow-duplicate-order` | bool | | 允许本层 `FileOrderIndex` 与站点既有层相同；默认拒绝 |
| `tiles` | str | | 分幅名清单（`,` `，` `;` `；` 分隔，如 `n25_e085;n25_e090`）。与 `mount-stream` / `tif` / `geodata` **四选一**。按名声明，不产出调用（见 §5.3.2） |
| `tile-deg` | int | | 分幅边长（度）；留空 = 5（地形口径）。只在填了 `tiles` 时生效 |
| `area-latlon` | str | | 计算区域地理范围 `minLat,minLon,maxLat,maxLon`（如 `23.5,98.5,27.5,102.5`）。留空 = 覆盖判定 `unknown` |
| `geodata` | str | | 资料库条目（`dbo.GeoData` 的 Id 或 Title，`Nature=1`）→ `--mount-geodata`。OGC 条目走流、已登记文件走 `Files`；与 `mount-stream` / `tif` / `tiles` **四选一**。多分幅覆盖不全时写多行，并配 `file-order-index` / `stack`。条目还没登记进 `dbo.GeoData` 的，先按 §5.4.1 登记 |

> **`require-peer` 在一条龙模式下请留空（链序与判据成环，不是 bug）**：terrain 写后校验会看
> 「同一 Case 下是否已有粗糙度挂载」，`require-peer=true` 时**硬失败**
> （`mup_terrain_import.py:1655-1663`），而链序是 terrain(3) → roughness(4) ⇒ 新站第 3 步
> 必然还没有粗糙度挂载 ⇒ **填 true 会让链停在第 3 步**。默认留空只告警。
> 把 roughness 提到 terrain 之前虽然能让该判据成立，但会改链序与静态校验，本波裁决
> 「只改文档、不动链序」；只有已在站点上手工挂过粗糙度、或单步调用 terrain 时才按需开启。

> **中心只由 site 决定。** terrain 行不再有 `center-x` / `center-y`：站点与工况的中心
> 由 `mup_site_import` 按项目范围推导，是绘图/风机/CFD 的共同参照原点，挂载地形不得
> 重定位它（2026-11-16「WT 坐标偏差」即旧实现用 DEM 四角中心覆盖站点中心所致）。
> 挂载只写投影与 DataSource，写后校验断言中心未变。

#### 5.3.1 多层叠加（`stack` / `file-order-index` / `allow-duplicate-order`）

**厂商口径**〔美迪 MUP 公众号问答 05 期问题 2 选项 (2)、07 期第 40 行〕：实测地形与
在线地形（NASADEM / SRTM）**同时挂载**，实测在上、在线在下，软件计算时用在线数据
补齐实测未覆盖的外围。

**机制**：每一层 = 同站点**再新建**一行 `EnvironmentData`（+ 自己的 `DataSource` /
`Case_EnvironmentDatas`），不删、不复用既有行；层序**只**由 `FileOrderIndex` 表达
（实测在上=较小值、在线在下=较大值）。

**与 `replace` 的区别**：`replace` 是换源（删旧行再挂新的），`stack` 是叠一层（留旧行）。
两者语义互斥，同一行都填 ⇒ 写者 `INPUT` 拒绝（报文：「`--replace`（删旧挂新）与
`--stack`（在既有行之外叠加一层）互斥，请二选一」）。

**验证状态（必读）**：现网零多层金样（2 行 orography / 2 行 roughness，`FileOrderIndex`
全 0）。2026-11-23 对 MUP 1.10.1 程序集反编译（`AddDatasInternal` / `ComputeRoughness` /
`ReturnElevation`）确认：`FileOrderIndex` **升序**消费，多层时较小值先被 `IsInside` 命中，
即计算优先级更高、覆盖层在上——与上文「实测在上=较小值」一致。这仍是**程序集证据，
未经 MUP GUI 人工验收**；写进库不报错只保证 `FileOrderIndex` 落库。

**失败语义**：

- `stack` 未配 `mount-site`（`tif` 路径）⇒ 写者 `INPUT` 拒绝（叠加层总是新建一行地形
  骨架行，没有 `--mount-site` 就没有骨架行的落地路径）；`mount-stream` 路径天然新建
  三行，不强制 `mount-site`。
- 本层 `file-order-index` 与站点既有层相同 ⇒ 写者 `INPUT` 拒绝，报文提示换序号或显式
  加 `allow-duplicate-order`（顺序相同的叠加没有意义）。
- 非 `stack` 路径下站点已有地形挂载 ⇒ 写者拒绝（`tif` 路径已有**多层**时是 `INPUT`
  「有 N 行地形 EnvironmentData，拒绝挂载」；`mount-stream` 路径是 `CONFLICT`
  「已有 N 行地形挂载」），两条报文都提示「换源用 `--replace`，叠一层用 `--stack`」。

**向导预览的“多选”按“新建站一次挂多层”设计**：第 1 层不置 `stack`，第 2 层起自动
`stack=true` + 递增 `file-order-index`。对**已有**挂载的站点追加分幅时，预览会因为第 1 层
撞上既有挂载而失败；请改用写者 CLI 追加：地形 `--mount-geodata … --stack
--file-order-index <下一个序号>`、粗糙度 `--geodata … --stack --file-order-index …`，
或在工作簿里只写**新增层**并置 `stack=true`。

#### 5.3.2 分幅声明（`tiles` / `tile-deg` / `area-latlon`）

**定位**：`tiles` 三列做**填写 → 解析 → 校验 → 进报告**，**本身不挂载**；要把分幅
真正挂到站点，先用资料库扫描确认它已登记到 `dbo.GeoData`，再把条目名写进 `geodata`
列（`--mount-geodata`）。多分幅 = 多行 terrain，第 2 行起 `stack=true` + 递增
`file-order-index`。也**不做**「按计算区域自动挑选分幅」。

**四选一**：同一 terrain 行只能声明一种地形来源——`mount-stream` / `tif` / `geodata` /
`tiles`，同时给两种以上 ⇒ `validate_tables` 报错停链；四样全不给 ⇒ 报「缺地形来源」。

**命名族与角点约定**：只认两种形状——

- `compact`：`N24E099` / `S24W099`（3° 粗糙度口径）
- `underscore`：`n25_e085_nasadem`（5° 地形口径，尾缀可多段）

数字取**西南角**：`N24E099` 覆盖纬度 `[24,27)`、经度 `[99,102)`（半开区间，落在边界上的
区域不多要一格）。**这是 inference，未经厂商确认**——SRTM/NASADEM 惯例如此，但仓内
零证据（生产代码与 `docs/` 对分幅名零命中）。实现只认这一种约定，不做第二种兼容。

**覆盖判定三态**：`covered` / `not_covered` / `unknown`。

- 只有同时填了 `tiles` 与 `area-latlon`、且 `tile-deg` 为正，才可能得出 `covered` /
  `not_covered`；已解析的分幅把 `area-latlon` 全覆盖 ⇒ `covered`（多出来的无法解析
  名字不影响结论）；
- 有空格且**全部**名字可解析 ⇒ `not_covered`；有空格但存在推不出范围的名字 ⇒
  **`unknown`**（那些名字可能正好补上空格，不能判死），此时 `missing` 仍列出已解析
  分幅留下的空格，但不构成结论；
- 没填 `area-latlon` 或 `tile-deg` 非法 ⇒ **`unknown`，绝不退化成 `covered`**。
  原因：本机没有 `pyproj`，站点/绘图坐标是项目投影（预览⑤ target EPSG）的米、分幅名是经纬度，
  **两者在仓内没有任何换算通路**，覆盖范围只能由用户填。

**校验判据**（纯静态，不读库）：

| 情形 | 结果 |
|---|---|
| `tiles` 非空但解析出 0 个名字（只有分隔符） | error |
| 名字含 `/` `\` 或内部空白（像路径） | error |
| 名字归一化（upper）后重复 | error |
| `tile-deg` ≤ 0 | error |
| `area-latlon` 解析不出 4 个数值 / `min≥max` / 经纬度越界 | error（附正确形状示例） |
| 全部名字可解析且**不覆盖** `area-latlon` | error（缺格最多列 8 个 + 「…共 N 个」） |
| 名字形状不在已知命名族 | warning（内网可能有别的命名族，硬拒会误杀） |
| 有 `tiles`、无 `area-latlon` | warning：覆盖判定 `unknown`（不默认通过） |
| 部分名字推不出范围 | warning：覆盖判定不完整 |
| 有 `area-latlon`、无 `tiles` | warning |
| `tiles` 为空但填了 `tile-deg` | 忽略（不报错） |

**实际行为**：

- **roughness**：`tiles` 不产生任何 CLI 参数；行照常产出调用（`source` 或 `geodata`
  二选一），分幅只进报告。要挂分幅请用 `geodata` + `stack` 多行。
- **terrain**：只有 `tiles` 的行**不产出调用**；该步在 `steps[]` 里记 `deferred`
  （「只声明了分幅（第 N 行），本轮不挂载…」），不会静默标成「ok 但什么都没做」。
  校验期另发一条 warning。

**报告**：`run_chain` 返回 dict 恒带 `tile_plan`（失败早退路径也带），形如

```python
"tile_plan": {"roughness": [...], "terrain": [...]}
# 每项 {sheet, row, site, tiles, tile_deg, area_latlon,
#       coverage, missing, missing_count, unparsed}
```

`coverage` 三态见上；`unparsed` 是形状推不出的名字。

`missing` / `missing_count`：`missing` 是缺失格坐标（格子西南角），**只列前
`TILE_MISSING_LIMIT = 50` 个**；`missing_count` 是未截断的总数。两者不等就说明被截断了
——例如 `area-latlon` 填成全球而 `tile-deg=3` 时缺 7200 格，报告只留 50 个 + 总数 7200
（不截断的话单行 JSON 就有 ~110 KB，而人要看的是「缺哪一片」，不是全部 7200 个坐标）。
覆盖结论 `coverage` 在截断之前就已定下，不受影响。校验报文里的同类清单更紧（8 个）。

非 JSON 输出另有 `[TILE]` 行与 `deferred:` 行，肉眼可见。**空清单不等于没填**：workbook
尚未解析时 `tile_plan` 为空列表。

### 5.4 roughness

站点级粗糙度挂载（链上第 4 步，terrain 之后、weather 之前）。写者把粗糙度源解析成
`EnvironmentData` 行并挂到站点的 `DataSource.TopographyStream_Id`，同时写
`Case_EnvironmentDatas`；未挂载时计算退化为全域默认值（通常 0.05 m），会影响 AEP。

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `site` | str | | 挂载目标站点；单站点工作簿可留空（`default_site` 兜底），多站点时必填 |
| `case` | str | | Case Name 或 `Cases.Id`（站点下有多个 Case 时必填） |
| `source` | str | | 粗糙度源名（如 `ESA10m_2020` / `rough:WC10_2020`）；与 `geodata` 二选一 |
| `index-file` | str | | 索引文件名；缺省按官方 ini 的源↔文件配对解析 |
| `unit` | str | | `meter/feet/inch/mile` 或 LengthUnit 数值（默认米） |
| `density` | str | | 森林密度 `low/normal/high` 或 `1/2/3`（默认 normal） |
| `info-type` | str | | `roughvalue/canopyheightvalue/code/index/rgb` 或 `0..4`（默认 index） |
| `file-order-index` | int | | `FileOrderIndex`（金样=0） |
| `use-rasterization` | bool | | 写 `UseRasterization=1`（金样=0） |
| `replace` | bool | | 站点已有挂载时替换（旧行写入回滚脚本，可还原） |
| `allow-info-mismatch` | bool | | 豁免「数值信息（`info-type`）↔ 索引文件族」一致性检查。默认 false = fail-closed；粗糙度信息与站点不一致时先查清，确认要写才开 |
| `tiles` | str | | 分幅名清单（`,` `，` `;` `；` 分隔，如 `N24E099;N24E100`）。**不产生 CLI 参数**，只解析+校验+进报告 |
| `tile-deg` | int | | 分幅边长（度）；留空 = 3（粗糙度口径）。只在填了 `tiles` 时生效 |
| `area-latlon` | str | | 计算区域地理范围 `minLat,minLon,maxLat,maxLon`。留空 = 覆盖判定 `unknown` |
| `geodata` | str | | 资料库条目（`dbo.GeoData` 的 Id 或 Title，`Nature=2`）→ `--geodata`。与 `source` / `tif` 三选一；文件型条目 + Index/Code/RGB（`info-type` 2/3/4）必须给 `index-file`。多分幅写多行并配 `stack`。条目还没登记进 `dbo.GeoData` 的，先按 §5.4.1 登记 |
| `stack` | bool | | 在既有粗糙度挂载之外再挂一层（不删既有行）；分幅叠加用 |
| `tif` | path | | 项目本地粗糙度 GeoTIFF → `--tif`：**一步完成登记进副本 vault + 挂到 `site`**（默认 `info-type=roughvalue`，不强制对照表；写者会拒绝与 tif GeoKeys 不一致的 `target-epsg`）。与 `source` / `geodata` 三选一；tif 行必须能解析出 `site`；需要 `--vault-root`（编排器按连接配置的副本 vault 传入） |
| `title` | str | | 仅 tif 模式：登记到 `dbo.GeoData` 的 `Title`（默认=文件名去扩展名）；同名已存在 ⇒ 默认 `CONFLICT`；预检选 `skip`/`replace` 时按「重跑与既有同名对象」一节沿用同一行（不静默复用） |
| `target-epsg` | int | | 仅 tif 模式：登记投影；留空=4531。必须与 tif GeoKeys 一致（user-defined 32767 除外） |

判据：`site` 与 `default_site` 至少要有一个（`validate_tables` 里 fail-closed）；
`source` / `geodata` / `tif` 必须**恰好给一个**（三选一，混填直接 `EXIT_INPUT`）；
链探针 `roughness_mounted` 只要求站点上
**至少 1 行**粗糙度（判别值族 `MTDSiteRoughnessData` / `MTDSiteRoughnessDataWithDatabase`
都算）；写者自己的写后校验才按「既有行 + 1」（`stack` 时）核对本次新增。
`info-type` 与索引文件族对不上时写者默认拒绝（`ImportCode.INPUT`，如
「数值信息=3 期望索引文件族 …，实际 …」），报文会提示加 `--allow-info-mismatch`；
这是逃生口，不是默认路径。官方 ini 未收录「源名 ↔ 索引文件」配对时（如
`rough:CLC2018`）写者不会自动猜，必须显式给 `index-file`（实测：`--geodata
CLC100m_2018` 需同时给 `--index-file CLC2018.txt`）。

`tiles` / `tile-deg` / `area-latlon` 三列的命名族、覆盖三态与校验判据与 terrain
**完全同一套**（缺省边长 3° 而非 5°），详见 §5.3.2；区别只在于粗糙度侧 `tiles` 连调用
都不产生，分幅清单只进报告 `tile_plan.roughness`。真正挂载用 `geodata` + `stack`
（文件型条目现由 `mup_roughness_import` 的 `MTDSiteEnvironmentFileDataSource` 通路支持）。

**挂载层覆盖计算域（2026-12-03 输入期预检）**：`validate_tables` 在有读通道时，用与
总控台预览②**同一套**口径核对本次声明的粗糙度挂载层是否覆盖站点计算域。计算域 =
site 页 `center-x/center-y/radius`（`Router=1.2·√2·R+2000 m`；有 `mapping` 行时优先用
其 `nw/se` 绘图框）按 `site.epsg` 转 WGS84（site 页缺投影时退回库内
`Sites.Projection` 的 WKT 反算）；层范围 = `geodata` 条目的 `dbo.GeoData.FootprintJSON`
或 `tif` 的 GeoKeys 范围，多行取并集。

- 并集 **0% 覆盖** → 硬错误，链停在任何接口调用之前。内网 2026-12-02 综合4 即此形态：
  MUP Mapping 先报 `surf not available locally`，随后 `TransferTurbulence` 找不到 Y 值；
  这类失败要等综合跑完才暴露，成本是数小时计算。
- **部分覆盖** → warning，报文列出覆盖百分比、计算域经纬度范围与挂载层；
  未覆盖区的 Mapping 仍可能失败。
- 条目没有 `FootprintJSON`、本地 tif 读不出范围、站点缺坐标/投影 → warning
  （`unknown` 不默认通过；先在资料库侧补齐范围或用预览②复核）。
- **只有内置 `source` 行** → 不做覆盖判定（与预览②一致：内置 OGC 源没有可查询的
  footprint）。这不是「已覆盖」的证明，只是没有可判定的范围。

> `geodata` 行的 `source` 为空是**设计口径**：`source` 与 `geodata` 互斥，实际挂载
> 来源在 `dbo.DataSource`（`TopographyStream_Id` / `File_Id`）。它不代表缺少配置，
> 排查覆盖问题时不要改 `source` 列。

**项目本地 tif 一步登记+挂载（2026-11-25）**：`tif` 行由写者 `--tif` 处理——先按
§5.4.1 的复制登记写 `Files` + `GeoData` 两行（文件复制进副本 vault 的
`DATAFILES\ROUGHNESS`），再用新条目 Id 走 `--geodata` 挂载。任一步失败会撤掉本次写入：
登记失败 → 不进入挂载；挂载失败 → 撤登记两行 + 撤刚复制的文件（外部 `--file-journal`
存在时文件撤销权交给编排器）。因此 roughness 与 terrain 一样在文件 journal 集合里——
编排器会给**每一行**粗糙度调用追加 `--file-journal`（`source`/`geodata` 挂载行忽略它，
只接受不报错）。tif 行的合并回滚写在该步 `rollback.sql`（挂载回滚 + 登记回滚，逆序），
链级级联回滚只认这一份。

**总控台预览②的挂载计划**按列表顺序产出上述行：项目本地层在前（`tif` 行），库内
补充层在后（`geodata` 行）；第 1 层不填 `stack`，其余 `stack=true`，`file-order-index`
按 0,1,2… 递增。完整计划存 `project.params.json` 的 `terrainLayers` / `roughnessLayers`，
由 Launcher 翻译成 `terrain_layers` / `roughness_layers` 覆盖项；旧键
`terrain_selections` / `roughness_selections` / `terrain_files` 只在新键缺席时生效。

> **验证状态（必读）**：文件型粗糙度（`geodata` 指向 `MTDFileRoughness` 条目）在 MUP
> 1.10.1 生产库**零金样**；基类行 `MTDSiteRoughnessData` + `Density/ValueInformation`
> 的组合是**程序集推断**。2026-11-23 已在副本库跑通 adopt → `--geodata` → apply →
> 回滚（`EnvironmentData`/`DataSource`/`Case_EnvironmentDatas` 三行齐、回滚零残留），
> 但这只证明写者与库结构一致，**未经 MUP GUI 验收**；上生产前应在副本库用 GUI 建一条
> 同类挂载逐列 diff。

#### 5.4.1 把 vault 里的 tif 登记进资料库（链外前置）

`geodata` 列只认 `dbo.GeoData` 里**已有**的条目。分幅 tif 可能已在副本 vault、但库
里没有对应行——此时先用写者登记。登记的核心是写 `Files` + `GeoData` 两行；不带
`--site` 时不挂站；带 `--site` 的 `--tif` 在登记成功后紧接着挂载（地形、粗糙度同构；
粗糙度 Excel 侧见 §5.4 的 `tif` 列）：

| 模式 | 粗糙度 | 地形 | 文件动作 | 失败/回滚 |
|---|---|---|---|---|
| 复制登记 | `--register-file <tif>` | `--tif <tif>`（不带 `--site` 即纯登记） | 复制进副本 vault（`DATAFILES\ROUGHNESS` / `DATAFILES\OROGRAPHY`），写文件 journal | 撤库 + 撤刚复制的那一个文件；源文件不动 |
| 采用登记 | `--adopt-vault-file <tif>` | `--adopt-vault-file <tif>` | **不复制、不写 journal** | 只撤库里的两行；**原文件绝不动** |
| 登记+挂载 | `--tif <tif> --site <站点>` | `--tif <tif> --site <站点>`（Excel `mount-site`） | 同复制登记 | 登记失败→不挂载；挂载失败→撤登记两行 + 撤文件；合并回滚写该步 `rollback.sql` |

两种模式写出的列值完全一致（`Files.Path` 用相对 vault 根的路径，含子目录；
粗糙度 `Discriminator=MTDFileRoughness`、地形 `MTDFileOrography`；`GeoData` 一律
`MTDGeoDataFile`）。硬约束：

- 目标库默认必须是副本库（`MUPLocalDb` 默认拒绝）；只有显式 `--danger-write-prod` 才写主库，且主库场景的 `--vault-root` 必须与 MUP 实际使用的生产 vault 一致（`--db` 必填）；
- `--vault-root` 必须显式给出；采用文件必须落在该根之下（组件级比较，`..`/软链/
  不同盘越界一律 `INPUT` 拒绝）；
- `--target-epsg` 必须与 tif 声明的投影一致（user-defined 32767 可任选目录内）；
  经纬度 GeoTIFF（度坐标）用 **EPSG:4326**：MUP 内置投影目录（`MTDGisTools`
  的 `Resources.ProjectionList`）有 4326/4610/4214 等 318 条地理坐标系，但**没有
  4490**（CGCS2000 经纬度）——写 4490 MUP 解析不出；4326 下经纬度数值不变（基准差
  厘米级）。项目文件夹与预览②会自动读 GeoKeys 填 EPSG：只有 2048 没有 3072 的
  经纬度 tif 按 4326 识别（4490 折成 4326），完全无投影声明但角点量级像经纬度时按
  4326 推断并在预览警告里说明；
- footprint 计算有两级守卫：先核对角点东距与假东（内置上限 ±600 km，专抓带号
  前缀/单位错配），对不上即 `INPUT` 并给出候选 EPSG（如带号前缀 39 ↔ 4527/4548；
  经纬度 tif 直接点名 EPSG:4326）；
  带内靠带边/高纬的级数截断误差（>1 mm）会先做牛顿修正，仍超 1 mm 才报 `VERIFY`。
  报「假东不相容」时先核对工作簿 `target-epsg` 与 tif 坐标的带号前缀/单位；
  footprint 的四角口径跟随 GDAL：`GTRasterTypeGeoKey=2`（PixelIsPoint，tiepoint 是
  像元中心）时四角整体西移/北移半像元，`=1`/缺省（PixelIsArea）时 tiepoint 即左上角、
  不位移——与 MUP 导入时的 GDAL geotransform 逐角一致；
- 同名 Title 或同 Path 已存在 ⇒ 默认 `CONFLICT` 拒绝；预检选 `skip`/`replace` 时按
  「重跑与既有同名对象」一节沿用同一登记行（`skip` 还会核对 vault 字节 MD5）；默认
  dry-run，`--apply` 才写；
- 写后校验：两行计数、`Hash`=16 字节 MD5、`Size`、`RemoteStatus=0`、扩展名
  （`.tif`→5、`.tiff`→6）、Title/Path、vault 文件 MD5（FTP vault 默认按 `SIZE`
  对账；`MUP_FTP_VERIFY=bytes` 才 RETR 回来算 MD5，65 万文件的大 tif 全量回读太贵）。

> **采用模式**是「就地登记」：不搬文件、不校验目录归属；粗糙度文件不在
> `DATAFILES\ROUGHNESS` 下只给 warning（MUP 自身的粗糙度解析路径只覆盖该目录）；
> 地形侧在 `copy_vault_guard` 有提示时降级为告警留痕。Launcher 预览② 的
> 「登记选中到资料库」按钮就是它的界面封装（D2 §2.1）。
>
> **子目录路径的验证状态**：登记会保留文件在 vault 里的相对子目录
> （如 `DATAFILES\ROUGHNESS\组A\tile.tif`），而 MUP 1.10.1 的地形/粗糙度解析路径
> 按「目录 + 文件名」扁平口径（程序集证据）。保留子目录的可用性**未经 GUI 验收**，
> 写者会对嵌套路径给 warning；首验建议把分幅直接放在 `DATAFILES\OROGRAPHY` /
> `DATAFILES\ROUGHNESS` 根下。登记用的 vault 根必须与 MUP 连接实际使用的 vault 一致。

```bat
:: 粗糙度：采用副本 vault 里已有的分幅（不复制、不删原文件）
py -3.11 mup_roughness_import.py --adopt-vault-file "<vault>\DATAFILES\ROUGHNESS\分幅A\n25_e085.tif" ^
  --db MUPLocalDb_x_verify --vault-root "<vault>" --target-epsg 4531 ^
  --title "ROUGH_N25E085" --apply --json

:: 地形：把 vault 外的 tif 复制登记进副本 vault
py -3.11 mup_terrain_import.py --tif "D:\data\n25_e085.tif" --terrain-name "TERRAIN_N25E085" ^
  --db MUPLocalDb_x_verify --vault-root "<vault>" --target-epsg 4531 --apply --json
```

登记后用 `--mount-geodata <Id 或 Title>`（或 Excel `geodata` 列）挂到站点。

### 5.5 weather

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `name` | str | ✔ | 气象对象名。**命名规则 = 测风塔 label**（D4 纽带）：`cfd.directions` 留空时靠 `Climatologies.Name == Elements.Label` 解风向，对不上则 cfd 步 `exit 7` |
| `tim` | path | | 内部 `.tim`（单高度）；与 `mast-txt` 互斥 |
| `tim-from` | str | | 按库内气象对象名反查内部 `.tim`（单高度）；与 `mast-txt` 互斥 |
| `mast-txt` | path | | Windographer `*-tim.txt`；自动转内部 `.tim`，**多高度时序的唯一来源** |
| `config-xml` | path | | `mast-txt` 的按塔配置 XML（高度权威口径） |
| `missing` | enum | | `mast-txt` 缺测策略：`fail`（默认）/ `skip-record` |
| `encoding` / `date-format` | str | | `mast-txt` 源编码/日期格式；缺省自动识别 |
| `source-db` | str | | `--tim-from` 的源库（只读）；缺省 = `--db` 本身 |
| `ti` / `tisd` | path | | 湍流强度 / 湍流标准差统计表 |
| `ti-height` / `tisd-height` | float | | 统计表挂到哪一层（必须是层位表之一；留空走写者缺省） |
| `height` | float | ✔ | 主测量高度 |
| `extra-heights` | heights | | 额外测量高度（分号/逗号分隔，如 `100;120`） |
| `lat` / `lon` | float | ✔ | |
| `elev` | float | | |
| `access-level` | enum | | |
| `owner-id` / `require-freq` | str/bool | | |

> **命名规则（D4：自动风向的唯一耦合点，必读）**：`cfd` 行留空 `directions` 时，
> 写者按 `Climatologies.Name == Elements.Label` 到站点测风塔上找气象对象、再解风向扇区
> （`mup_cfd_import.py:1245-1258`）。名字对不上 ⇒ 第 10 步 fail-closed（`exit 7`），
> 而报文只说「未能从站点测风塔关联的气象对象解出风向扇区」，**不会**提示「名字对不上」。
>
> - 链上 `weather_sector_linkage_rows` 是 **soft** 探针（`mup_section_readiness.py:266-276`），
>   只告警不拦；写后探针 `weather_climatology_rows` 只数全局气象对象个数，不核名字。
> - 兜底：给 `cfd.directions` 显式填风向集合，就不再依赖同名纽带。
> - `mup_project_excel_fill` 入口按 `<塔>_<轮毂高>_Auto` 命名（与 label 必然不同名），
>   已改为显式推导风向，见 §7.0。

**多高度**：`height` 是主高度，`extra-heights` 逐层追加；`ti-height`/`tisd-height`
可分别指向任意一层（写者校验必须是 `--height` 之一）。多高度**时序**必须来自
`mast-txt`（一个内部 `.tim` 只含一个高度），`config-xml` 给高度权威口径，
`missing`/`encoding`/`date-format` 只随 `mast-txt` 生效。副本库实测：
`tools/verify_weather_ti_db.py`（合成夹具，TI→200、TISD→137）与
`tools/verify_weather_real_db.py`（C1831 真实材料：单高度 Excel 链 + 双高度路由）。

> **源文件编码自动识别（2026-11-25）**：`mast-txt`、TI/TISD 表等用户文本统一按
> BOM → UTF-8 → GB18030 识别（唯一 owner `mup_text_decode`）。中文 Windows 导出的
> GBK 文件不再报 `'utf-8' codec can't decode byte 0xb0`，也不会被 `errors="ignore"`
> 静默吞字。转换回执写明实际编码；按塔 XML 的 `SelectedEncoding` 与文件实际编码不符时
> （模板固定写 US-ASCII）按实际编码读取并给出提示。`encoding` 列只在需要钉死口径时填：
> 显式值权威，不回退，失败即报错。

> **`config-xml` 按塔自动注入（2026-11-15 补齐）**：`mup_project_excel_fill` 会为每个
> mast-txt 行填该塔自己的 `<塔>配置信息.xml`（解析器 `_find_mast_config_xml` 按塔定位，
> 禁止串用他塔配置）。某塔有 mast-txt 却没有配置 XML 时**不会静默留空**，而是告警说明
> 「`mup_tim_convert` 将按默认布局推断列映射，多高度时序可能错列」——多高度的
> DataSens/Height/日期格式/编码全赖这份 XML，猜错就是错列入库。
> 不要用 `summary["config_file"]` 顶替：它只按选中塔解析一次，多塔项目下其余塔会全空。

### 5.6 turbine

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `wtg` | path | | `.wtg` 文件；一张 `PerformanceTable` = 一个空气密度的一套功率+推力（根下多张 = 多密度，P1-11）。**引用库内机型（`existing-type`）时留空**（无 `.wtg` 也能生成工作簿） |
| `name` / `version-name` | str | ✔ | `name` 是机型行键；**同名同 `version-name` 多行 = 同一版本的多套密度曲线**；同名不同 `version-name` = 同一机型多性能曲线版本（行序 = 版本建立顺序） |
| `model` / `country` / `description` | str | | |
| `cost-by-kw` / `currency` | float/str | | |
| `blades` / `power-control` / `cert-norm` / `wohler-exponent` / `speed-class` / `turbulence-class` | int | | |
| `access-level` | int | | 0/1/2 |
| `air-density` / `hub-height` / `elevation` | float | | `air-density`：单行可留空（取 .wtg）；**同版本多行每行必填**，同版本内密度重复直接拒绝 |
| `golden-power` / `golden-thrust` | path | | 金样功率/推力曲线 |
| `owner-id` | str | | 库内所有权 Id；填了就原样写入，**不查 `Ownership` 表、不按同名解析、也不校验库内是否存在**。留空 = 按登录名解析（`--owner-login` / `MUP_OWNER_LOGIN` / 连接配置；库里只有一个账号时用它；多账号又解析不到 ⇒ fail-closed） |
| `on-existing` | enum | | 本组**首版本行**的同名策略（缺省取链级 `--turbine-on-existing`）：`fail`/`skip`/`replace`/`add-version`；第 2 个版本起一律自动 `add-version`（该列只能留空或写 `add-version`） |
| `version-on-existing` | enum | | `add-version` 时该版本名已有曲线行：`fail`（缺省，拒绝）/`skip`（什么都不写） |
| `version-description` | str | | 版本级 `WTTypeVersion.Description`（与机型级 `description` 不同；复用既有版本行时不改写） |
| `existing-type` / `existing-version` | str | | **直接选用库内机型/版本**：turbine 行走 `--verify-existing`，只校验存在、不写库；`wtg` 必须留空 |
| `existing-type-id` / `existing-version-id` | str | | 库内 `WTType.Id`/`WTTypeVersion.Id`（优先于名字，避免同名歧义） |

**turbine 行形状（W19，2026-11-26 更新）**：机型本体行键 = `name`，版本行键 =
`(name, version-name)`。同一 `name` 的行按**首次出现序**分两级：先按 `version-name`
分组（每组 = 一个版本），第 1 组按 `on-existing` 策略建型/归档重建/沿用，**第 2 组起
自动 `add-version`**；组内多行 = 该版本的多套密度曲线，**一次调用**写完（内部走
`mup_turbine_import --curves-json`）。单行输入仍与旧样例逐字兼容（`--wtg` + 各 flag，
形状零变化）。

**为什么「一个版本」必须带曲线行（IL 证据，MUP 1.10.1）**：`MTDWindTurbineType.Model`
的 `MTDWindTurbineTypeQueryProvider` 里 `GetPowerCurves(string wttId, string version)` /
`GetThrustCurves` / `GetCurves` 都用 `curve.Version == version`（`String.op_Equality`）
过滤曲线；`GetAvailableVersions(wttId)` 从**功率曲线的 `WTTypeCurve.Version` 去重**得到
可选版本（不是从 `WTTypeVersion` 表枚举）；`GetAvailableAirDensities(wttId, version, …)`
也按版本过滤。因此「追加一个版本」= 既有 `PowerCurves_Id`/`ThrustCurves_Id` 集合里写
`Version=<版本名>` 的 2×N 条曲线行 + 一条 `WTTypeVersion`（`Type=0`）元数据行；**只插
版本行不搬曲线 = MUP 里该版本 0 条曲线**（370e290 的旧 `replace-version` 即这种伪成功，
已移除；需要换曲线请换版本名）。同一版本内多密度仍按 §1.19.6 拒绝，**跨版本同密度允许**。

**Type 门（W19 收口，2026-11-26）**：版本行 `WTTypeVersion.Type` 区分性能版本（0）
与噪声版本（1）。`add-version` / `--verify-existing` / 综合 seed 的版本选择都只认
`Type=0`（列可空，`NULL` 按 0 兼容老库）；同名版本只命中噪声行时 fail-closed 并
提示换版本名。DB 层没有 `(WTType_Id, Name)` 唯一约束（〔观测〕只有 PK 与
`IX_WTType_Id`），这层判定同样只在代码里。

**机型库扫描（预览⑤「直接选用」）**：`mup_turbine_library.scan` 固定 3 条 SQL
（机型 / 全部版本行含 Type / 功率+推力曲线按 `Version`×密度分组）建「机型 → 版本」
两级视图，不随机型数做 N+1；`Type=1` 噪声版本显示但标「噪声版本（不参与性能曲线
选择）」，只有版本行没有曲线的伪版本标「不可用」。选中后工作簿只写
`existing-type/version`（只校验存在、不写库）。

**turbine 行为边界（P1-11 + W19）**：

- **多密度 = 支持（一个集合装 N 条）**：一个机型只有一个 `WTType`，`PowerCurves_Id` /
  `ThrustCurves_Id` 各指向**一个** collection，collection 内每条曲线一行
  `WTTypeCurve`，靠 `(Version, AirDensity)` 区分。〔观测〕本机 `MUPLocalDb` 的
  `WRAWTType` 样本集合内有 23 条功率 + 23 条推力曲线（密度 0.805–1.245），`Version`
  全是 `版本 (1)` —— GUI 同一版本内靠密度区分。
  - `.wtg`：**一张 `PerformanceTable` = 一个密度下「功率+推力」成对的一套数据**；
    根下 N（≥1）张表 → N 套曲线，全部写进同一个集合。
  - Excel：组内机型本体列（model/country/description/currency/cost-by-kw/blades/
    power-control/cert-*/hub-height/elevation/golden-*/owner-id/on-existing/
    existing-type*）必须一致，不一致直接拒绝（不会静默取第一行）；同版本多行**每行都要
    填 `air-density`**（否则编排期无法判断是否撞密度）。
- **同版本内同密度多套曲线 = 拒绝（厂商口径）**：〔原文〕手册 en p.71 §1.19.6：
  *"It is not possible to import multiple power/thrust curves for the same air density."*
  写者（`parse_wtg` / `build_plan` / `run` / `build_version_precheck`）与编排器
  （`validate_tables`）都 fail-closed，报错点名密度值与出现次数。DB 层**没有**唯一约束
  （〔观测〕`sys.foreign_keys` / 索引里只有非唯一 `IX_WTTypeCurveCollection_Id`）——
  写入不会被数据库拦住，所以这层守卫只能在写者/编排器里。
  - 同一张 `PerformanceTable` 内多张 `DataTable` 同样拒绝（同密度另一套数据）。
- **`air-density` 列**：单行时留空取 `.wtg` 的 `PerformanceTable@AirDensity`（缺失按
  1.225 落库）；填了则覆盖该套曲线（功率+推力同值）。**多表 `.wtg` 禁止与覆盖同用**
  （覆盖无从定位到某一张 → INPUT），此时密度必须写在各表 `AirDensity` 上。
- **`version-name` 是版本选择的过滤键（W19 修正）**：写进曲线行 `WTTypeCurve.Version`
  与 `WTTypeVersion.Name`；MUP `GetPowerCurves/GetThrustCurves/GetCurves` 按
  `curve.Version == version` 过滤（IL 证据见上），`GetAvailableVersions` 从曲线 Version
  去重。同一版本内多套曲线用同一文本是合法的（GUI 的 23 条样本就是这样），版本内靠
  `AirDensity` 区分；**不同版本可以同密度**（过滤先按版本，再按密度）。选版本/密度
  的落点仍是单选结果列（`OPTWTLTypeConfiguration.SelectedPowerCurve_Id` 一类）。
- **直接选用库内机型（引用模式）**：`existing-type`/`existing-version` 让 turbine 行走
  `--verify-existing`——只校验「版本行存在 **且** 功率/推力集合里 `Version=<名字>` 的
  曲线行都非空」，**不写任何行**。两侧不一致（只有版本行、没有曲线）拒绝并提示先
  `--on-existing add-version` 补曲线；引用模式不读 `.wtg`。
- **曲线 TI（湍流强度）无输入口**：功率曲线 `TurbulenceIntensity` 固定落
  `-100` 哨兵（=未指定）、推力曲线落 `NULL`（与 GUI 金样一致）；
  Excel 无 `element-ti` 列、CLI 无对应参数。综合 sheet 的 `element-use-turbulence`
  是每塔 `UseTurbulence` 开关、`seed` 是表单直建首种子，均与曲线 TI 无关。
- **噪声集合是空壳**：导入只建 `NoisesFrequencyCurves`/`NoisesWindSpeedCurves`
  两条空 collection 行（Id+Discriminator），不写任何噪声曲线；GUI 建型同样不填。
- **`hub-height` / `elevation` 落库口径（2026-11-30 item5 更新）**：`hub-height` 自
  item5 起落 `WTTypeHub`（默认行 + 可用高度行，见下方「机型必填字段与库落点」）；
  `elevation` 仍无库级落点，只记入该步 `plan.json` 的 `not_persisted` 存档。
  厂商口径（问答第 12 期问题 3）：计算用的轮毂高度在
  **风机元素高度**上（element sheet 的 `z` 列），风机类型属性里的默认/可用
  轮毂高度只服务排布优化模块。
- **写后校验与回滚按集合算**：校验按 collection 分别计数 = N（不写死 2）、每条曲线
  的两条 blob 在 SQL 内逐字节比对；item5 另校验制造商/产能行与轮毂高度行数、默认行、
  逐个高度；回滚按 `WTTypeCurveCollection_Id IN (...)` 删曲线，
  N 条一次覆盖（删序：版本 → 产能 → 主表 → 曲线 → 认证/设计 → 轮毂行/制造商 →
  单行集合 → 曲线集合）。

**机型必填字段与库落点（2026-11-25 复核）**：GUI 新建机型页的必填项在自动化里都有
落点或显式缺省——

- `WTType`：名称/型号/国家/描述/成本与币种/访问级别/认证·设计·曲线集合引用。
- `WTTypeDesign`：风轮直径取 `.wtg` 的 `RotorDiameter`；叶片数默认 3、功率调节默认
  1（变桨）；切入/切出 = 曲线风速最小/最大；额定功率 = 曲线功率最大值（MW），
  理论额定功率同值换算 kW；额定风速 = 首个达额定功率的点。
- `WTTypeCertification`：默认 IEC 61400-1 Ed.4 / Class I / Cat A / Vref 50 /
  Iref 0.16 / 入流 8° / 剪切 0–0.2 / 最大空气密度 1.225 / 平均风速 10 m/s；
  `cert-norm`、`wohler-exponent`、`speed-class`、`turbulence-class` 列可覆盖。
- 制造商与默认/可用轮毂高度（2026-11-30 item5 起有库级落点）：
  - `.wtg` 的 `ManufacturerName` → `WTTypeManufacturer`（按 `Name` 复用同名行，
    没有才新建；同名多行 fail-closed）+ `WTTypeManufacturerProductivity`
    （每机型一行，GUI Reset 默认 `Productivity=0.0` / `IsAutomatic=0`）。
  - `.wtg` 的 `SuggestedHeights` → `WTTypeHub` 行（同一 `WTTypeHubCollection` 归组，
    默认行以 `DefaultWTTypeHubCollection_Id=<集合Id>` 标记）；可用高度为空时取
    `--hub-height`，两者都没有按 **125 m**；`--hub-height` 同时是默认行优先值，
    不在可用列表里时补一行。计算轮毂高度仍取元素 `z`。
  - `elevation` 仍只记入 `plan.json` 的 `not_persisted`。

**同名机型处置（`--on-existing`，W19 更新）**：缺省 `fail` = 同名即拒（退出码 6）。
运行前全面预检（总控台默认勾选）会在写任何库行/文件之前检查 turbine sheet 的每个
`name`，命中即停链并返回 `turbine_collisions`，由对话框一次性选择：

- `skip`：跳过导入、不写任何行，沿用库内同名机型。要求认证/设计/功率曲线集/推力
  曲线集的引用与子行齐全、功率/推力曲线非空（与综合快照的前置一致）；库内版本名与
  本次 `version-name` 不同只提示、不阻断。
- `replace`：在同一事务里把旧同名行改名归档为 `<name>~old-<8hex>`（保留旧 Id 与
  其他站点/快照的既有引用），再用本次 `.wtg` 重建同名机型；写后校验同时核「旧行
  已归档 + 原名唯一」，失败自动回滚会把旧名还原。同名行不唯一时拒绝自动覆盖。
  多版本版式下 `replace` 只作用于**首版本行**（旧行归档 → 重建 v1），v2..vN 再
  `add-version` 追加。
- `add-version`：在既有机型下追加一个版本（既有 power/thrust 集合里写
  `Version=<版本名>` 的 2×N 条曲线行 + 缺失的 `WTTypeVersion` 行），类型级
  Design/Certification/Hub/Document 不动。版本名已有曲线行 → 按
  `version-on-existing`：`fail`（缺省，退出码 6）/`skip`（不写任何行）；
  版本行存在但无曲线 → 复用该行并追加曲线（`plan.json` 里有 warning 说明）；
  同版本同密度 → 拒绝，跨版本同密度允许。写后校验：类型行未变、版本行恰 1、
  每集合 `Version=<名字>` 行数 = N、其他版本曲线数未变、blob 逐字节一致；
  `rollback.sql` 只删本次新增的曲线行（按新 Id）与本次新增的版本行。
- 预检对 `add-version` **不误报同名阻断**：只校验类型级子树齐全，并把
  「本次版本名已在曲线侧存在」作为提示（最终判定归写者）。

### 5.7 element

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `kind` | enum | ✔ | `mast` / `turbine` / `result` |
| `label` | str | ✔ | |
| `x` / `y` / `z` | float | ✔ | `z` 为高度（m） |
| `site` / `case` / `config` | str | | |
| `vp-hmin` / `vp-hmax` / `vp-step` | float | | 垂直剖面 |
| `referential` | str | | |
| `allow-unverified-result-point` | bool | | `kind=result` 必须为 true（判别值未经 MUP 验收） |
| `pcm` | bool | | 写 `Elements.PersistentComputationModel`；零综合首种子必开 |
| `ground-elevation` | float | | `pcm=true` 时每个 mast/turbine 必填 |
| `config-create` | bool | | 该行（或该组）顺带按 `config-elements` 建那个配置。`config` 列必须同时给 |
| `config-elements` | str | | 逗号/分号分隔的元素 label 清单（同名跨类型时填元素 Id）；仅 `config-create=true` 生效 |

#### 5.7.1 顺带建配置（`config-create` / `config-elements`）

- **产出的是额外一条调用**：编排器在**组内元素调用之后**再产出一条
  `--config-name <config> --element a --element b`（不带 `--mast/--turbine/--result`）。
  元素得先存在，配置才能引用它们，所以顺序不能颠倒。
- **组内并集、去重保序**：同一 `(site, case, config)` 组内多行都标 `config-create=true`
  时，各行 `config-elements` 拆分后**取并集、去重保序**（分隔符：中英文逗号与分号都算）。
- **静态校验（`validate_tables`）**：
  - `config-create=true` 但 `config` 为空 ⇒ **error**；
  - `config-create=true` 但 `config-elements` 解析为空 ⇒ **error**；
  - 填了 `config-elements` 但没开 `config-create` ⇒ **warning（该列不生效，不会建配置）**。
- **元素标识**：label 优先、元素 Id 兜底。解析不到 ⇒ 写者 `PRECONDITION`，报文列出
  全部缺失标识与该站点现有元素；同名跨类型导致不唯一 ⇒ `PRECONDITION`，报文提示改用
  元素 Id。**不静默跳过任何一项**（清单里重复的同一标识 ⇒ `INPUT`）。
- **同名配置已存在** ⇒ 写者 `CONFLICT`（退出码 6）。element sheet 的 `config-create`
  路径**没有** `replace` 列，只能改配置名或先在 MUP/GUI 侧清理；要「先删后建」请改用
  下面的 `config` sheet（它有 `replace` 列）。
- **验证状态**：该能力在副本库验证过，**未经 GUI 验收**（GUI 建配置的等价性未逐项比对）。

#### 5.7.2 config sheet（独立一步：Nomapping / Mapping 等用户自定义配置）

2026-11-26 起，元素配置可以（也推荐）用**独立一张 `config` sheet** 声明，链上位于
`mapping` **之后**（次序：`element → mapping → config → cfd`）：

```text
element（建点元素） → mapping（建绘图，挂默认配置） → config（按清单建 Nomapping / Mapping）
```

为什么是这个次序（MUP 自身语义，IL 取证）：

- GUI 的「布局（layout）」就是把图上**已有**元素勾成清单——绘图必须先画出来；
  `MUPWRAAnalysisExplorerViewModel::CreateLayout` 也按「综合名」从已有 `ElementsId`
  建布局，若同名布局已存在则跳过。
- CFD 读的永远是默认布局：`MTDCaseObject::get_Elements` =
  `ElementsConfigurations.First(Name == "CaseElementConfiguration")`。默认配置由
  site 步建行，element / mapping 步各自往里挂元素——**CFD 不读自定义布局**。
- 库表里 `dbo.WRAAnalysis` **没有**指向配置的外键：自定义布局是按**名字**关联的
  清单，供综合选取（`--configuration`）与 GUI 展示。所以它的成员可以晚于绘图生成。

2026-11-24 首版把 `config` 排在 `mapping` 之前，绘图只能靠 mapping 的
`--config-name` 事后追加进布局——一份「Mapping 布局」的成员被拆在两个 sheet 上，
用户按 GUI 习惯把绘图写进 `config.elements` 反而会报「元素不存在」。现在反过来：

1. `element` 步建好 CFT/JWD 点元素（挂默认配置）；
2. `mapping` 步建绘图元素（`label` 列就是它的名字，挂默认配置）；
3. `config` 步按清单建 `Nomapping` / `Mapping`，`Mapping` 的清单里直接写绘图 label。

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `site` | str | | 站点名（多站点工作簿必填） |
| `case` | str | | 计算案例名（缺省 `WT`） |
| `name` | str | ✔ | 配置名（如 `Nomapping` / `Mapping`） |
| `elements` | str | ✔ | 元素 label 清单（逗号/分号分隔；同名跨类型时填元素 Id）；每个元素都必须已由 element **或 mapping** sheet 建好（本步在 mapping 之后） |
| `replace` | bool | | 同名配置已存在时先删后建（旧行快照进回滚脚本）；默认 false = 写者 `CONFLICT` |

> `config` 不是 GUI 里的独立板块（配置由元素页的「配置/布局」按钮产出），所以它在
> `CHAIN` 里的 section 是 `None`：不做板块预检，写后只保留一条「本案例有配置挂元素」
> 的探针（`configuration_elements_rows`）。逐配置名单由写者校验。
>
> `mup_project_excel_fill` 的标准版式会自动生成这一页（两行：`Nomapping` / `Mapping`；
> `Mapping` 的清单 = 全部点元素 label + 绘图 label）；`synthesis_layout_standard=false`
> 时不生成，走旧的 `CaseElementConfiguration` 单综合行为。
>
> **迁移**：2026-11-25 及更早生成器产的旧工作簿会给 mapping 行写 `config-name=<布局名>`
> 指向本工作簿 `config` 页要建的配置。新顺序下那一步跑时配置还不存在，运行前预检会
> **阻塞**并点名该行：把绘图 label 写进该配置的 `elements`、删掉 `config-name`
> （或改填库内已有配置名），或直接用新版生成器重新生成工作簿。

### 5.8 mapping

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `site` | str | | |
| `nw-x` / `nw-y` / `se-x` / `se-y` | float | | 矩形角点 |
| `x-min` / `x-max` / `y-min` / `y-max` | float | | 或直接给范围 |
| `height` | float | ✔ | 绘图**相对地表的高度**（`Quad_Origin_Z`），= 希望出图谱的高度，通常取轮毂高（美迪问答第 12 期 Q4）。**没有跨项目默认值**（旧默认 125 m 只是 test 站金样值）：缺了写者 `INPUT` 拒绝。`mup_project_excel_fill` 优先取 .wtg 的 SuggestedHeights（风机轮毂高），其次 CFT信息.txt 的轮毂高，取不到进 `missing`（测风塔测量高度只在没有轮毂高时兜底，并在告警里注明来源） |
| `step` | float | | 网格步长，缺省 100 m；角点跨度不是步长整数倍时写者拒绝 |
| `label` | str | | |
| `hz-coord-type` / `config-name` | int/str | | |
| `no-link` / `allow-no-reference-element` | bool | | |

> **绘图范围怎么来（对齐美迪问答与 MUP 帮助）**：`mup_project_excel_fill` 用
> CoordKit / `wt_spatial_domain_calc` 同一套算法——全部机位+测风塔的包围盒向外扩
> 2500 m 缓冲、取长边为正方形边长、固定 NW/SE 角点、角点跨度就近 100 m 取整；站点半径
> **R = ⌈√2/2×边长 + 200 m⌉**（正方形外接圆 + 四角余量；2026-12-03 用户口径，余量只加在
> R 上、绘图框不缩，`Router` 随 R 同步变大）。旧工作簿/既有站点不会被改写：输入校验与
> 派发前预检对「四角余量 <200 m」只发 warning（几何仍合法，见下）。美迪问答第 1 期 Q4 要求绘图包含
> 场区与风机排布、未来可能排布区域、以及（在场区外的）测风塔；第 12 期 Q4 明确绘图高度=
> 想要的资源图谱高度（通常轮毂高）。绘图元素在**项目投影**下是轴对齐矩形
> （`Quad_Edge1=(1,0,0)` 东、`Quad_Edge2=(0,1,0)` 北）；MUP 用站点声明的投影把矩形反算
> 到地图上——**投影错带（40 带坐标按 43 带声明）会让轴对齐矩形在地图视图里旋转/拉伸成
> 「歪斜」**，修法是把 `site.epsg`/工程 EPSG 设成数据实际所在的带，不是改绘图算法。
>
> **写者闸门与 MUP 同口径（2026-11-27 内网事故后钉死）**：`mup_mapping_import` 要求
> 四角到站点中心的距离 **≤ `Sites.Radius`**，与 `MTDElementQuad::IsInsideCircle` →
> `Trigonometry::PointInCircle` 一致，**没有容差**（旧版留 1 m，放过了超 0.3 m 的框）。
> MUP 高程作业会逐个元素做这个检查；不通过的元素报
> `State=WrongMainPointPosition`，高程作业 `Failed(6)`，其下全部 CFD 作业被
> `Cancel(7)`。配套约定：
> 1. 跨度按步长取整必须**以框中心为基准两角对称内缩**（旧「NW 不动」会把中心挪开半个
>    取整量；当时 19 m 余量抵不过 13.8 m 偏移，四角其一直接出圆。现在推导默认再留
>    200 m，但对称内缩的规则不变）；
> 2. R 向上取整，避免「R 恰好比角点距离小零点几米」这一半概率的隐性越界；
> 3. **R 再留 200 m 余量**（2026-12-03）：内网综合4 现场余量只有 19 m（计算域正方形按
>    100 m 步长内缩取整产生），虽按四角判据合法，但排障时反复被怀疑。`wt_spatial_domain_calc`
>    默认余量 `MIN_CORNER_MARGIN_M=200`；旧/手改工作簿由 `validate_tables`（输入期）与
>    `mup_mapping_readiness`（派发前）提示「余量低于建议 200 m」，只 warning、不阻断。
>
> **站内同图识别（2026-12-02 内网重叠网格）**：同名查重（`label` 相等）之外，写者还按
> **坐标+高度完全相同**判「同一张图」（`Quad_HZCoordType`、原点、两条边、步数、步长、
> 高度全等；判据 owner `mup_mapping_import.same_location_drawings`）。GUI/早期命名的
> `Mapping1` 与工作簿的 `Mapping(1)` 是同一张图，旧逻辑会把后者当「不存在」再建一行，
> 于是站里出现两张重叠网格：MUP 报「两个坐标相同的绘图必须有不同的绘图高度」，综合
> 按元素 Id 找 CFD 结果时也只命中一张（另一张的 Surf 不存在 → `参数名: source`）。
> `--on-existing skip`（链内 `vault_on_existing=skip/replace` 自动带上）下写者**沿用**
> 既有行：`label` 留空保留原名，给了不同 `label` 才改名（配置按 Label 找元素）；`fail`
> 下 `CONFLICT`。站内同图多于一张则不论策略一律 `CONFLICT`（无法确定沿用谁），要人工
> 先删掉多余的、只留 CFD 结果里那张。全链预检（`mapping_precheck.items[].same_location`）
> 在写任何库行之前把这两种情形分开报（skip=提示将沿用，fail=blocking）。

### 5.9 cfd

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `site` / `case` | str | | |
| `directions` | str | | 如 `0,22,45`（整数；写者只收 `list[int]`，小数会被拒）；留空 + `climatology` 自动解析 |
| `climatology` | str | | 气象对象名 |
| `stability` | int | | 0–9，越界只告警 |
| `convergence-threshold` / `min-h-res` / `min-v-res` / `exp-coef-h` / `iterations` / `threads` / `convergence-monitoring` | str | | |
| `auto-cvg` / `force-all-iteration` | enum(true/false) | | |
| `meso-micro-coupling` | str | | 中微尺度耦合：`None`（默认，不耦合；快照保持 `dbo.Parameters` 的值）或 `InTheDomain`（按站点中尺度数据自动定耦合模式，并把水平分辨率写进 `DAS_WRFResolution_MMC`）；也认 `on/off/是/否/1/0`。站点没有中尺度数据（`dbo.EnvironmentData` 里 `Discriminator='MTDSiteMesoMicroCouplingData'`）= 写者 `INPUT` 拒绝（MUP 在同样情形直接抛异常）；稳定度在该站数据里不可耦合时按 MUP 退回 `None` 并在 plan note 说明。`InletBoundary` 仅 CFD 编辑器可用，要写须用 `set` 显式给值 |
| `turbulence-model` | str | | `KL` / `KEPS`（大小写不敏感，写库前统一规范化为 `KL`/`KEPS`）；集合外值默认**写者 `INPUT` 拒绝**（Excel 侧静态校验只**告警**，真正拦它的是写者）。要写集合外值须同行 `allow-unknown-enum=true` |
| `set` | str | | `k=v` 对，分号分隔；键必须以 `DAS_` 或 `NSParameters_` 开头，如 `NSParameters_nfirst=10;DAS_NumberIterations=30`（前缀不合规 = 写者 `INPUT` 拒绝）。**键还必须在金样快照键集合内**（40 个 `DAS_` + 77 个 `NSParameters_`），集合外的键写进 blob 后 MUP 未必读取 → 默认 `INPUT` 拒绝 |
| `allow-unknown-params` | bool | | 允许 `set` 写集合外的参数键（MUP 未必读取；默认 false = fail-closed）。确认新版本新增键且要试写时才开 |
| `allow-unknown-enum` | bool | | 允许 `turbulence-model`（及 `set` 里的 `DAS_TurbulenceModel_Type`）写 `KL`/`KEPS` 白名单之外的值。默认 false = fail-closed |
| `atlas` / `allow-unverified-atlas` | bool | | |
| `atlas-nb-micro-x` / `atlas-nb-micro-y` | int | | |
| `template-cfd` / `job-priority` | str | | `template-cfd` 只在迁移/对照时用（点名一条既有 CFD 行当快照底稿）；**默认不读库内既有 CFD 对象**，参数快照按 MUP 原生创建路径自建（`dbo.Parameters` 用户默认值 + 本行表单值 + 站点中心纬度 `NSParameters_rlat`）。`job-priority` 只记录、不落库 |
| `allow-no-mapping` / `allow-missing-environment` / `allow-no-element` | bool | | |

> **参数快照默认自建（2026-11-27 起）**：MUP 自己建 CFD 对象就是
> `new DASCFDObject(direction, stability)` + `MTDParameters.CopyTo`（用户默认值）再被表单
> 覆盖，**从不抄库里已有的快照**，所以写者也不再自动找模板（旧的自动抽样还是一条扫大
> blob 的前置读，内网 120 s 超时就从这来）。逐键对照本机 16 行 MUP 自产快照：键集合
> 40+77、键序、两条流完全相同，117 个键里只有初始分辨率（表单输入）与
> `NSParameters_rlat`（站点中心纬度，按站点投影 WKT 反算）不同。站点投影不是横轴墨卡托
> 时只会记一条 note 并沿用默认值，不开中尺度的话不影响计算。

> **两个 `allow-unknown-*` 别混用**：`allow-unknown-params` 管 `set` 里的**参数键**
> （`DAS_` / `NSParameters_` 白名单之外的键）；`allow-unknown-enum` 管**枚举值**
> （`turbulence-model`，以及 `set` 里的 `DAS_TurbulenceModel_Type` 写出 `KL`/`KEPS`
> 之外的值）。键在白名单内但值是集合外枚举 ⇒ 要开 `allow-unknown-enum`；键本身不在
> 白名单 ⇒ 要开 `allow-unknown-params`。两者互不替代。

> **本步只建对象：发送、起算与高程都在链外（必读）**
>
> - 写者只写 `CFD` 容器 + `ComputationObject(DASCFDObject)` + `CFDOutputs` / `PostCFDOutputs`
>   占位行（`ExecutionStatus=0`），**不发计算、不写 `CFDResultFiles`**。板块标题因此定为
>   「新建 CFD 计算对象（不发送计算）」——同一板块、同一写者，只是名字不再暗示已发送。
> - 运行期真实顺序是：高程作业 → 回填父作业号 → CFD 块 `Start` → 算完回写。
>   MUP 侧 `Add` 只把块登记进执行器（`autostart=false`），真正起算靠
>   `MTDComputationControllerObject.Start(forced, priority)`——链上没有对应步骤。
> - **高程状态在库面不可观测**：高程对象只在 MUP 进程内存里；库里没有高程表，也没有
>   `HPCJobId` 类列（全库 `sys.columns LIKE '%Elev%'` 只命中 `Climatologies.GroundElevation`）。
>   不要试图用 SELECT 判断「高程跑没跑」。
> - **条件 A 短路**：本 Case 里**任一** CFD 已有结果文件时，`PrepareCFDBase` 会整条跳过高程、
>   把父作业号传 `-1`（`DASController::PrepareCFDBase` 偏移 31–83 / 405–429）。
>   副本库 DEMO 站即此形态（17 个 CFD，16 已算）⇒ 之后发任何 CFD 都不带高程。
>   排查先跑 §6 的 J8（本 Case 已算 CFD 数）。
> - 高程终态 ≠ 9 会**连带取消**其 CFD 子任务，客户端只看到 `1000#Cancelled`
>   （该字符串不含原因），见 §7.1。

#### 5.9.1 链内发送计算（`--send-cfd` / `--send-synthesis`，2026-11-27）

链路挂两个**合成步**（`step["synthetic"]=true`，不在 14 页进度网格里，但进报告/manifest）：

| 合成步 | 位置 | 发送对象 | 对应开关 / 宿主 kind |
|---|---|---|---|
| `send-cfd` | `cfd` 之后、`synthesis` **之前** | 本链 `cfd` 写者 plan 里的 `computation_ids`（`DASCFDObject`） | `--send-cfd` / `cfd` |
| `send-synthesis` | `large-park` 之后、`export-result` **之前** | 本链 `synthesis` 写者 plan 里的 `ComputationObject_Id`（每个综合一个主体） | `--send-synthesis` / `wra` |

> **为什么综合必须排在大风场之后**：`wake-large-park-computation` 改的是综合的计算输入，
> 先发综合等于发掉一份旧输入。

**跳过等待综合4 Mapping（`--skip-mapping-wait`，2026-12-01）**

全链标准版式会建 3 条 `-m1/-m4/-m10` 与 1 条 `-Mapping`。Mapping 的绘图计算最慢，但
综合1–3 的导出不依赖它。勾选「发送综合计算」旁边的「跳过等待综合4 Mapping」后：

- 名称不以 `-Mapping` 结尾的综合仍在前台批量发送并等待落库，随后照常导出；
- `-Mapping` 交独立后台宿主进程（`mup_send_host.spawn_detached`）发送/等待，本链不阻塞；
  pid/日志/receipt 记入 `manifest.compute.mappingSend`，向导的一句话结论会提示「已交后台」；
- 派发前先做一次**数据面预检**（`mup_mapping_readiness`，只读）：含绘图元素的综合，首 CFD
  （先 `Direction` 后 `Stability`）的 `MTDFileCFDResultSurf` 结果文件名 `Split('_')[1]` 必须
  等于综合引用的绘图元素 Id；不等且没有 `MTDFileCFDResultDirmap` 结果件时，引擎必然抛
  「值不能为 null，参数名: source」（`CreateWRPointMapping` 对空 dirmap 做 `Enumerable.Count`），
  并把 `WROutputs` 写成 2+ErrorCode（之后状态闸门不会再发）。命中这种情形该综合**不派发**，
  reason 点名元素 Id、已登记 Surf 元素 Id 与两种修法（重算 CFD/后处理，或把绘图元素改回
  Surf 里已有的那个）；证据在 `steps[send-mapping].probes.mapping_readiness`。
  预检读库失败同样不派发（无法确认就不猜）。
- 预检同时输出**只读证据**（全部只进 warning，不改变 `skipped/ok`）：每个绘图元素的
  `geometry`（`max_corner_m / radius_m / margin_m / step_m / margin_steps / corners`）、
  Surf 的 `Files.Path / RemoteStatus`、首 CFD 的 `PostCFDOutputs.ExecutionStatus /
  ErrorCode / Date`。`0 <= margin < 200 m`（用户 2026-12-03 建议下限）时 warning
  点名余量（例：19 m = 0.19 步），并说明引擎只在元素创建/高程按四角判
  `IsInsideCircle`，未发现“单元完整落入圆内/至少 N 单元”的约束，**此提示不代表
  引擎会因此失败**；`margin < 0` 仍由写者/高程硬拒，预检不新增第二道拦截。
  输入期的 `validate_tables` 对同一余量给同口径 warning，旧/手改工作簿不必等到
  派发前才看见。Surf 元数据列缺失/读失败、PostCFD 未完成或未知也只
  warning：DB 行存在 ≠ 计算节点 `LocalFile` 存在，引擎的
  `surf not available locally` 条件是本地文件存在 + 文件名含绘图元素 Id。
- 派发前只读 `WROutputs.ExecutionStatus/ErrorCode`：`2` 且 `ErrorCode` 空=已有结果、
  `1`=正在计算、`2` 且 `ErrorCode` 非空=上次已终止，均不重发；读不到或状态不明
  **不猜、不派发**（只告警）；
- 无法按名称区分 Mapping（旧版 skip 回执没有 `name`、或名称不含 `-Mapping`）时，退回原来的整批
  发送/等待并告警——不拿综合号猜；
- 后台拉起失败只告警，不阻断综合1–3 的导出。

> Mapping 的「风速云图」交付物（MUP「可视化 → 综合结果 → 平均风速」）目前只能走 MUP
> GUI 的「导出 Google Earth」（`MTDWRAAnalysisExportGoogleEarth`，产出 `{name}_S{n}.kmz`）；
> 离线五件套没有该产物，所以链内不自动导出 Mapping。

**怎么发（不重新手搓）**

- 复用内网已验证的宿主通路：`tools/mup_host/MupSendHost.exe` + `mup_send_host.py`
  （集群路径、HPC 认证、vault URI 原样沿用内网验收过的 `MUP_SEND_*` 配置）。
- **宿主自动同版**：发布包只带 `MupSendHost.cs`，不带 exe。真发前 `mup_send_host`
  比较 exe 与源码 mtime，exe 缺失或比源码旧就用 `tools/mup_host/build_host.bat`
  （系统自带 .NET 4.0 `csc`，无需 SDK）重编一次；编译失败记 `host_build_failed`
  并 fail-closed，绝不拿旧宿主跑新契约。
- **一个宿主进程、全部对象**：链把本步全部对象 id 放进 `MUP_SEND_SUBJECTS`，宿主对每个
  对象各做一次 `dispatcher.Add`，再统一 `Start` 一次共享的高程父对象。这是 MUP 自己的
  语义（`DASController.PrepareCFDBase` 的 `elevations[caseTopo]` 缓存在一个控制器实例里
  按 Case 复用），**不要**改成 N 个进程串行发送：那会各自跑一遍高程并排队浪费时间。
- 宿主进程一直存活到所有对象终态——`ExecutionStatus` 的写回是客户端轮询做的
  （`ExecutionStatus=2` 就是「客户端还在等」），提交即退出会让库面永远停在运行中。

**判定**

- 预检逐对象只读检查：对象属于本 Case / 有 `DataContainer` / `CFDOutputs` 恰 1 行；
  综合还要参数行、链接集合、限功率规则等（见 `tests/test_mup_send_host.py` 的失败族）。
  2026-12-02 起综合预检还读 `Wake_LargeParkComputation` 并记进
  `preflight.enabled`（`curtailment` / `largePark` 布尔）；开关=1 时逐场区要求
  `LargeParkThrustCurve_Id` 非空且有 `MTDWRAAnalysisLargeParkFile` 多边形 `Files` 行，
  任一对象不过就整批不发。receipt 的同一字段进 `manifest.compute.enabled`，
  回执/job 可反查本次送的是哪种综合。
- **TLS 闸门（真发前）**：HPC 地址是 https 且没有跳过证书校验时，先用本机信任库探一次
  证书；**证书不受信 ⇒ `reason=tls_untrusted`，一个对象都不提交，宿主根本不拉起**
  （链级自动回滚照旧执行）。内网 2026-11-27 实况就是自签证书没带
  `MUP_SEND_INSECURE_TLS=1`：高程父作业在向集群 POST Jobs 时被 TLS 拒绝，16 个 CFD
  全部 `hpcJobId=-1`、`status=1`，宿主 `rc=8 terminal_failure`，对象却已经派发、
  失去自动回滚。修法：**连接配置里勾选『跳过 TLS 校验（仅内网自签证书）』**（等价于
  设 `MUP_SEND_INSECURE_TLS=1` 后再启动 Launcher）；向导的派发确认框会直接显示
  「集群地址 + TLS 证书校验：开启/跳过」。
- **已有结果的对象跳过**（红线 10d：`CFDResultFiles` > 0 不重发），跳过不是失败；
  全部都被跳过 ⇒ `reason=nothing_to_send`，本步 ok。
- 任一对象预检失败 ⇒ **整批不发**（一个 `Add` 都不做），链停在本步。
- 宿主报告终态后，链再用 DB 面 `mup_compute_wait` 复核一次（`once=True`）：两边都过才算
  本步 ok，复核结论在 `step.calls[0].verify`。
- 失败时向导的一句话结论会带上宿主日志里的错误行（证书/异常的原文），不再只有
  `terminal_failure` 这种词；`receipt.dispatched` 才是「作业真的派发过」的判据
  （`sent` 只是本批清单，被 TLS 闸门拦下时它非空但什么都没提交）。

**失败重发兜底（`--send-retry-max` / `--send-retry-backoff-seconds`，2026-12-08）**

日常任务里个别 CFD/综合会因集群资源不足失败（其余对象算完）。链内兜底：

1. **每轮尝试后都做 DB 复核**（`mup_compute_wait once=True`）。只有复核为 `failed`
   的对象进入重发名单；`done`（跳过）、`cancelled`（可能来自用户/集群取消，
   `1000#Cancelled` 不含原因）、`running`/`pending`（可能还在排队）、`gaps`
   （status=2 但结果族不全）与 `unknown` 一律不重发。
2. **重发名单只来自库面事实**。综合的复核目标 id 是 `WRAAnalysis.Id`，发送主体是
   `ComputationObject.Id`：按 `manifest.compute.synthesisIds` 与计划的 `analysis_id`
   反查；反查不到记 `subjectsUnresolved`，只告警、不猜、不发。
3. **重发模式只放宽预检，不放宽红线**：第 2+ 次尝试带 `retry_mode`，允许
   ① CFD 残留 `CFDInputFiles` 关联（新宿主进程的 `PrepareCFD → TryCleanFiles`
   会清理文件关联并删盘文件后再执行；同一进程手工复位后重发才会 EF Attach
   重复主键）；② 综合 `WROutputs=2 + ErrorCode 非空 + WRAnalysisResultFiles=0`
   （MUP `ComputationFinish` 失败收尾形态）。**有结果文件的对象仍按红线 10d 拒绝**；
   status=2 且 ErrorCode 为空视为算完，拒绝重发。
4. **有界**：`--send-retry-max`（缺省 1，0=关闭）限重发次数，每次前退避
   `--send-retry-backoff-seconds`（缺省 300 秒；等待期间响应「停止」，用户停止不重发）。
   总尝试次数 = 1 + N；`--send-timeout-min` 是**每次尝试**的等待上限。
5. **证据**：每次尝试各一条 `step.calls[]`（`attempt`、`retryMode`、`subjects`、
   `subjectsStatus`、`verify`），作业号按对象合并进 `compute.jobs`（不覆盖旧作业号）；
   `manifest.compute.retry` 记录本轮策略。仍失败时 `step.reason` 写出
   「累计尝试 N 次」与仍未完成/无法归属的对象。
6. 预检失败（一个对象都没派发）不重发：没有库面失败事实，重试只会撞同一道预检；
   TLS 闸门/配置错误同理。Mapping 后台通道（`--skip-mapping-wait`）仍是
   **尽力而为**，不在本兜底内。

**可视化与日志**

- 计算状态卡（向导第 3 步）实时显示逐对象状态：宿主事件 → `wt_gate_state`
  （`stage=cfd` / `comprehensive`，`progress.states` 是 `{对象id: pending/running/done/failed/cancelled}`，
  `progress.percent` 按完成数算）。
- 运行日志 `[COMPUTE]` 行降频到 60 秒一条（完成数/失败数/百分比/作业号/已等待秒数）；
  `[STEP] send-cfd … ok` 一行给终态。
- 作业号写进 `report.compute.jobs` 与 `manifest.compute.jobs`（`{"cfd": {...}, "wra": {...}}`，
  键是对象 id），内网核对 HPC 侧直接用。

**边界（明确没做的）**

- **Atlas 模式**：`atlas` 行建出来的是 `DASAtlasObject`，发送宿主的预检只认
  `DASCFDObject`，所以 **`send-cfd` 只发普通 CFD**；Atlas 的 id 记进
  `manifest.compute.atlasIds` 并给一条 `[发送] … Atlas 计算本次没有发送` 告警。
  Atlas 的发送通路尚未验收，内网要跑 Atlas 时先单独验证。
- **dry-run 一律不发**（开关只在 apply 生效，也不产生合成步）。
- **派发即失去自动回滚**：链失败时 `rollback_summary` 不会执行，warning 与总结里会写明
  「已向集群派发计算任务，本次不做链级自动回滚」，并列出作业号。这与 `--danger-write-prod`
  无关——副本库也一样，因为撤销库对象会让集群作业失去归属。

### 5.10 synthesis

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `site` / `case` / `name` / `description` | str | | |
| `seed` | bool | | true = 表单直建首种子；留空/false = 必须给 `clone-from`。正常生成的工作簿二者互斥；旧版生成器继承形态（两者同填）由 `validate_tables` 告警并按「哪条通道有实质输入」裁决：seed-only 映射列有值→种子，全空→克隆（2026-12-01） |
| `clone-from` | str | | 同 case 既有综合 |
| `configuration` / `stability` | str/int | | `configuration` 空 = GUI「默认配置」`CaseElementConfiguration`。**克隆行的配置必须与克隆源一致**：标准版式 m=1/4/10 都用 `Nomapping`（不含绘图元素），克隆源快照才覆盖得了；2026-12-01 起生成器为克隆行显式写源配置，编排器对旧工作簿的冲突克隆行按同工作簿源行对齐 |
| `density` / `altitude` / `sector-step` | float | | |
| `height` | float | | 参考塔的**气象高度**兜底标量：只在「单塔且没给 `element-height`」时生效。模板里的 80 是示例数值，实际业务随项目变；`mup_project_excel_fill` 会显式写成参考塔的测量高度，不留 80 |
| `use-turbulence` / `compute-profiles` / `compute-wake` / `compute-curtailment` / `compute-temporal` | bool | | 三态：`true` → `--x`、`false` → `--no-x`、留空 → 不传（克隆继承源行 / seed 走写者缺省） |
| `compute-iec` / `compute-extreme-wind` | int | | 0/1。`compute-iec` 留空 = 写者默认（`dbo.Parameters` 的 `WRAAnalysisGlobalParameters_ComputeIec`，实测 1=计算）；**向导自 2026-12-02 起预填「计算（1）」**——IEC 结果是导出 IEC 总结的前提，此前误预填 0 导致综合没算 IEC、导出才报 `DataSense 10 (0)` 冲突。只有明确不需要 IEC 时才选「不计算（0）」 |
| `reference-climatology` | str | | `--seed` 必填 |
| `reference-element` / `computation-id-from` | str | | |
| `large-park-z0` | float | | |
| `extreme-wind-reference` | str | | |
| `clear-extreme-wind-reference` | bool | | 清空 `ExtremeWindReference_Id` |
| `wind-turbine-type` | str | | |
| `parallel-core` | int | | 并行核数（默认 1） |
| `wake-mapping-computation` / `wake-large-park-computation` | int | | 0/1 |
| `strong-wind-threshold` | float | | 默认 10.0 |
| `rews-rotor-segments` | int | | 默认 10 |
| `extreme-wind-type` | int | | 0=平均风速(10min)，1=阵风(3s) |
| `extreme-wind-speed` / `extreme-wind-speed-100-years` | float | | 50/100 年回归风速 |
| `iec-turbulence-method` | int | | 留空继承（seed 钉软件默认 0）；显式值会覆盖，见 §7.6 |
| `iec-alpha-sigma` | float | | 留空继承克隆源/`dbo.Parameters` 默认键（内网生产 0.2，2026-12-04 实查）；见 §7.6 |
| `iec-turbulence-curtailment-coeff` | float | | 留空继承（软件默认 0）；见 §7.6 |
| `turbulence-max-coeff` / `turbulence-min-coeff` / `turbulence-power-density-threshold` | float | | 留空继承（软件默认 5 / 0.2 / 1.5）；生成工作簿时清空，见 §7.6 |
| `matrix-dir-max` / `matrix-dir-step` | float | | **必须 360 / 1**（方向轴是完整 360° 圆盘；引擎只认 360°/1°，留空会继承克隆源或 `dbo.Parameters` 默认键，写库前与发送前都会拦，见 §7.5） |
| `matrix-speed-max` / `matrix-speed-min` / `matrix-speed-step` | float | | 默认 60.0 / 0.1 / 0.1 |
| `weibull-method-mapping` / `weibull-method-points` | int | | 默认 2 / 3 |
| `params` | str | | 高级参数覆盖，格式 `COL=value;COL=value`（白名单数值/bit 列，见 §5.10.1） |
| `element-types` | str | | 每风机元素挂哪个机型：`元素=机型;元素=机型`（如 `W1=WT_A;W2=WT_B`）；仅 `--seed` 生效，与 `wind-turbine-type` 互斥（写者判） |
| `element-versions` | str | | 每风机元素指定机型版本：`元素=版本;元素=版本`（版本=`WTTypeVersion.Name` 或 `Id`）→ 逐项发 `--element-version`；仅 `--seed` 生效；未给出的元素沿用 `wt-type-version`；版本必须属于该元素所选机型（写者 fail-closed）。2026-11-29 W29-A4 |
| `element-climatology` | str | | 每测风塔用哪份气象：`塔=气象 名\|Id`（参考塔可省略）；配置多塔而未给全时写者 fail-closed。2026-12-01 起 `validate_tables` 按「config 页 elements ∩ element 页 kind=mast」离线预检同一判据（键像元素 Id 时只告警），在链开跑前就报行号 |
| `element-height` | str | | 每测风塔选哪个气象高度（米）：`塔=高度`；该气象恰 1 个高度才可省 |
| `element-use-turbulence` | str | | 每塔显式覆盖 UseTurbulence：`塔=true\|false`（文本原样转发，写者解释） |
| `temporal-elements` | str | | 参与时序合成的塔：`塔1;塔2`；仅 `--compute-temporal` 打开时有意义；选择**必须包含参考塔**，否则写者 fail-closed（问答第03期问题3） |
| `extreme-wind-ignore-dirs` | str | | 极风忽略方向（度，逗号/分号分隔，如 `22.5,45`）；仅在有效 `Global_ComputeExtremeWind=1` 时写入；留空 = 不忽略（0 行是合法状态） |
| `weighting-zone-name` | str | | 信任系数/权重区组名（一期单组）；与下面两列**必须同时给**（缺一由写者 INPUT 拒绝） |
| `weighting-zone-weights` | str | | 信任系数权重 `塔=权重`，逗号/分号分隔（如 `M1=1,M2=0`）；重复/非数值/负值归写者判 |
| `weighting-zone-elements` | str | | 划入该信任系数组的元素，逗号/分号分隔（如 `WT1,WT2`）；存在性/重复归写者判 |
| `allow-no-cfd-result` | bool | | 豁免「工况必须有完整 CFD 结果」门禁（默认 false）。只用于刻意建空综合做占位 |
| `wait-cfd-timeout-min` | float | | apply 时在跑本步前等待该 Case 的 CFD **全部算完**，最长 N 分钟；留空/非正数 = 不等（旧行为）。超时/失败/取消均停链，并在 `step.waits` 给出逐对象状态 |
| `wait-cfd-poll-seconds` | int | | 等待 CFD 的轮询间隔秒（默认 30，最小 1）；只读 SELECT |
| `mapping-types` | str | | 每绘图元素挂哪个默认机型：`绘图=机型;绘图=机型`（如 `Mapping(1)=WT_A`）→ 逐项发 `--mapping-type`；仅 `--seed` 生效。单机型配置可留空（写者自动挂唯一机型），多机型未给全写者 fail-closed。2026-11-24 追加 |
| `mapping-versions` | str | | 每绘图元素指定默认机型版本：`绘图=版本;绘图=版本` → `--mapping-version`；仅 `--seed` 生效；未给出的绘图沿用 `wt-type-version`；版本必须属于该绘图默认机型。与 `mapping-types` 合起来即「应用于绘图的风机类型/版本」。2026-11-29 W29-A4（item4 2026-11-30 补填入口） |
| `wohler-exponent` | float | | 风机元素机型快照的 Wohler 指数（正数；seed/clone 都有效）→ `--wohler-exponent`。只改**风机元素**挂的 `WTTypeCertification.WohlerExponent`，绘图元素快照保持库原值；写后逐行回读判等。生产口径：综合1 自建 m=1，综合2/3 克隆后分别改成 4/10。见 §5.10.4 |
| `wt-type-version` | str | | seed 新建的 `WRAWTType.Version` 显式选择（`dbo.WTTypeVersion.Name` 或 `Id`）→ `--wt-type-version`；**仅 `--seed` 有效**，克隆行不可填（版本来自克隆源，填了写者 INPUT 拒）。留空 = 保持按 Name TOP1；某机型有多个版本时写者 warning 列出可用版本与所选版本。生产示例：`华润-0.429`。见 §5.10.5 |

**`allow-no-cfd-result` 的限定**：开了它，**结果登记探针读不到仍 fail-closed**（写者
`PRECONDITION`，报文「无法确认 CFD 结果状态：…（只读探针未给出判定；fail-closed，
未写库）」）。这一列只放行「探针读得到、但确认没有 CFD 具备完整结果族」的前置门禁
（豁免时写者记一条 note：「已显式豁免：工况无完整 CFD 结果」）；**不放行写后校验**，
也不改变「部分齐套 ⇒ 放行并告警」的口径。

**链外前置（必读）**：未豁免时，本步要求库内**已有**「9 族结果齐套」的 CFD
（写者门禁 `_judge_cfd_results`，`mup_synthesis_import.py:2309-2366`），而链内没有任何
一步能产出结果（第 10 步只建对象）⇒ **一条龙模式下本步必然 `exit 7`**，除非该 Case 的
CFD 已由链外发送并算完。填 `allow-no-cfd-result=true` 只是跳过这道判定：建出的综合卡其
`WRAAnalysis_CFDs` 指向未算完的 CFD，**运行期不可用**（发送后要么读不到结果、要么在资源
估算处失败）。该列只用于「刻意建占位综合」；正式建站请先发 CFD、算完、再跑第 11 步。
判据见 §6 的 J3 / ⑦ / ⑦b，背景见 `docs/04-调研与对标/业务流顺序依赖审计_20261119.md`。

**计算完成等待（`wait-cfd-*`，可选，仅 apply）**：填了 `wait-cfd-timeout-min`
（正数）时，本步在写者之前先**只读轮询**目标 Case 的 CFD 状态，全部算完才继续；留空 =
完全旧行为（直接进写者门禁）。实现与判据 owner 是 `mup_compute_wait`（DB 状态面）：

- 目标集合 = 同一 Case 下 `ComputationObject.Discriminator='DASCFDObject'` 的**全部**
  CFD；本行给了 `stability` 时只等该热稳定度——与综合写者链接 CFD 的口径一致
  （`mup_synthesis_import` 的 `WRAAnalysis_CFDs` 来源），避免把不会入链的占位对象
  算进「等不完」的集合。
- 逐对象判据：`CFDOutputs.ErrorCode` 非空 → 失败/取消（**错误列优先于状态列**：实库
  里取消可以是 `ExecutionStatus=2` + `1000#Cancelled`）；`ExecutionStatus=2` 且
  `CFDResultFiles×Files` 凑齐 9 族 → 算完；状态 2 但族不齐 → 继续等到超时；
  `CFDOutputs` 0/多行 → 坏对象 fail-closed。
- 等待结果逐对象写进 manifest 的 `step.waits`（`status` / `ExecutionStatus` /
  `families` / `ErrorCode` / `state`），超时/失败停链即可直接看证据。
- **只对真实计算库有意义**：MUP 只会把计算写回它实际连接的库。对副本库填等待列，
  等的是永远不会变化的行——要么超时，要么（若副本恰好带着已算状态）立刻放行。
  生产用法是「等服务器库」；`--db` 指哪就查哪。
- dry-run 不空等：只记 `skipped`，保持「快速判可执行性」的语义。

口径提醒：这里是**状态+库行**判据，不等价于 GUI 简单串链的 Vault 文件面完成门
（`mup_completion_watch`：logout 新鲜稳定 + 结果文件族）。两个面会不一致，见 §7.1 c。

#### 5.10.1 高级参数覆盖（`params` / `--param`）

用于 `WRAAnalysisParameters` 上没有专用列的数值/bit 列。白名单是写者里的静态表
（`mup_synthesis_import.PARAM_WHITELIST`，25 列）：

- `Wake_*`：`MappingFollowNorm`、`PointsComputation`、`UseWakePropagation`、`IsSiteOffShore`、
  `DirectionalResolution`、`SweepDirection`、`AlphaMax`、`DiameterDistanceMax`、`SpeedResolution`、
  `SdMax`、`ScMax`、`PAlignement`
- `SpeedReductionModelEvm_Resolution`、`SpeedReductionModelPark_DecayConstants` / `Kmax` / `Kmin`
- `TurbulenceModelQuarton_BladesNumber` / `Reference` / `SpeedRatio`
- `ExtremeWind_Reference`
- `Climatology_WeightingDistanceExponent`、`ElementWeightingRadiusNbNearestPoint` /
  `RadiusSize`、`SurfaceWeightingRadiusNbNearestPoint` / `RadiusSize`

规则：

- 值类型必须匹配：`int` 整数、`real` 有限数、`bit` 只接受 `0/1/true/false`。
- 未知列、类型错误、同一列重复、或与已有专用 Excel 列指向同一列 → `ImportCode.INPUT`（退出码 2）。
- `PARAM_PINS` 的 12 项是写者刻意固定的语义，禁止覆盖（另有 3 项是已被专用列覆盖的兜底默认）。
- 只在显式给出时覆写：clone 路径未给的列保持克隆源值，seed 路径未给的列保持 `dbo.Parameters` 默认值。
- **高级参数的业务语义由使用者负责**，写者只保证类型/白名单/重复校验；不作为 GUI 等价能力宣传。

#### 5.10.2 seed-only 映射列（`element-types` / `mapping-types` 等 9 列）

与写者 seed 侧的 `--element-type` / `--element-version` / `--element-climatology` /
`--element-height` / `--element-use-turbulence` / `--temporal-element` / `--mapping-type` /
`--mapping-version` / `--wt-type-version` 一一对应（多塔/
多机型/绘图默认机型的编排层接线，2026-11-13；`mapping-types` 为 2026-11-24 追加，
`element-versions` / `mapping-versions` 为 2026-11-29 W29-A4 追加）。
共同规则：

- 多条映射用 `;` 分隔，argv 按单元格从左到右的顺序发重复 flag，不重排
  （`mapping-types=Mapping(1)=WT_A;Mapping(2)=WT_B` → 两条 `--mapping-type`）。
- 空单元格 → 不传任何 flag（走写者缺省：克隆继承源行、seed 走写者自动判定）。
- 拆分/trim 后出现空项（如 `W1=WT_A;;W2=WT_B`）→ `BuildError` 拦整条链（不静默跳过）。
- 选择器两侧接受 label 或 Id；重复指定、元素/气象/机型/绘图元素不存在、高度不在集合里等
  合法性判定归写者 `SynthesisSpec.validate` 与 build 阶段，编排器不复制第二套判定。
- 这 9 列全部只在 `--seed` 路径生效（写者侧约束）；`element-types` 与 `wind-turbine-type`
  同时给 = 写者 INPUT 拒绝。
- **克隆行（seed 留空/false）不能填这 9 列**：`validate_tables` 在静态校验阶段即报错
  （synthesis 第 N 行填了只在 seed 行有效的列：…），不会拖到写者 `parse_args` 才出现。
  要用这些映射必须把该行 `seed` 置 true 并给 `reference-climatology`（2026-11-13 P2-2）。
- **模板默认值继承（2026-12-01）**：`_write_workbook` 会把模板第 2 行（样例 seed 行）的
  值合并进每一行。生成器现在对综合克隆行显式压空 `seed` / `height` /
  `wake-mapping-computation` / `reference-climatology` / `reference-element` /
  `computation-id-from` / `extreme-wind-reference` / `wind-turbine-type` 与上面 9 列，
  对 seed 行压空 `clone-from`。**此前生成的工作簿**的 -m4/-m10 行可能带着 `seed=TRUE`（clone-from
  被编排器忽略、实际跑种子通道）；`validate_tables` 现在以告警列出该行与被忽略的值，
  并按「9 个 seed 映射列有值→种子，全空→克隆」裁决：判克隆时 argv 只发 `--clone-from`，
  seed-only 列（含继承的 `height=80`）一律不传——旧工作簿无需手工改也能按克隆意图重跑；
  重新生成工作簿则从源头不再出现该形态。
- **克隆行配置必须与克隆源一致（2026-12-01 内网第二处失败）**：标准版式第 1–3 个综合
  （m=1/4/10）都用 `Nomapping`（不含绘图元素），克隆源是第一条 `Nomapping` 种子。
  旧工作簿的 -m4/-m10 行从模板继承了 `configuration=CaseElementConfiguration`（多出绘图
  元素），写者会报「克隆源元素快照未覆盖所选配置」；链在冲突裁决为克隆时按**同一工作簿
  的克隆源行**对齐 `configuration` 与 `wake-mapping-computation`（源不在本工作簿时告警
  「无法核对」）。生成器已为克隆行显式写 `configuration=Nomapping`，并把
  `wake-mapping-computation` 压空（克隆继承源行=0）。
- **「使用湍流数据」自动勾选（2026-12-01 用户口径）**：生成器按项目文件夹每塔的
  TI/TISD 文件判定；同一座测风塔**同时有 TI 与 TISD** 时，种子行写
  `element-use-turbulence <塔>=true`（对应 `--element-use-turbulence`，即综合设置里
  该气象参考点的「使用湍流数据」勾选）。写者对显式 true 但库内没有 TI/TISD 的塔
  **不阻断**：自动按 `UseTurbulence=0` 写库，并在链日志/报告的 warnings 里提示原因和
  补数据的方法（2026-12-02 用户口径：有气象数据但没有实测湍流矩阵的项目也要能算）；
  需要湍流结果时先导入该气象该高度的 TI/TISD，或显式关闭该塔的勾选以消除提示。
  只有单个矩阵、或没找到对应文件的塔不写该列，仍由写者按库内数据自动判定。
  写者取值优先级：**按塔显式值 > 参考行标量 `use-turbulence`（只在参考塔未出现在
  按塔映射时兜底）> 库内 TI/TISD 自动判定**。生成的工作簿会把模板第 2 行残留的
  标量 `use-turbulence` 压空——样例值 `false` 曾压掉按塔 `true`，导致两座塔只有
  一座用了湍流（2026-12-02 内网）。旧工作簿里已有的标量单元格不需要手工清：写者
  按上述优先级判定，参考塔有按塔值时标量不生效。
  文件识别与文件夹扫描器同口径（`mup_weather_files`），接受 `-TI-2019.txt`、
  ` TISD.txt`、`-tis.txt` 等分隔/年份写法；按塔归属依次认
  `<03-测风塔数据>/<塔>/`、父目录名=塔名、文件名以塔名开头（后接边界）。
- **标准版式综合命名（2026-12-01 用户口径）**：四个综合名都带 Wohler 后缀，
  首个也写 `<综合>-m1`（不再用裸综合名）；克隆行 `clone-from=<综合>-m1`。
  这样库里一眼能看出第一个综合对应 m=1，与 m4/m10 同一命名规则。

`mapping-types`（绘图默认机型，2026-11-24）额外语义：

- **单机型配置自动与风机元素一致（2026-12-01 用户口径）**：生成器在
  `mapping_types` 未显式给出时，按本配置**风机元素唯一的机型**写
  `mapping-types`（版本也取风机元素唯一版本），保证「应用于绘图的风机类型」与
  「风机对应的风机类型」一致。详细设置里的 `synthesisDrawingType` 在此情形被
  忽略并告警——内网曾出现「实际导入 `WT5000D220CS`，绘图却挂库内同名的裸
  `WT5000D220`」。**混排（本配置 >1 种机型）不猜**：没有逐绘图显式选择就
  生成期报错，要求人工在混排机型页签确定（写者侧同样 fail-closed）。
- **旧工作簿的链内对齐（2026-12-01）**：种子行 `mapping-types` 与本配置风机元素
  唯一机型不一致时（旧生成器写入库内同名搜索匹配的裸名），`mup_excel_build`
  在 validate 告警，并在发 `--mapping-type` 前对齐为元素机型（`mapping-versions`
  一并对齐到元素唯一版本；元素版本不唯一时该列不传，由写者按对齐后的机型取版本）。
  混排（元素机型不唯一）原样下传，由人工逐绘图指定——链内**不查库**，只看本工作簿
  已算出的元素机型。
- 除上述单机型对齐外，编排层只搬运文本，**不判**「绘图元素是否存在/重复」
  「机型是否存在」——那是写者的 DB 守卫（`PRECONDITION`/集合校验）；链内不做
  第二套判定（自动取值只依赖本工作簿已算出的风机元素机型，不查库）。
- 跨 sheet 静态**告警**（不拦链）：synthesis 行的 `configuration`（空=默认配置
  `CaseElementConfiguration`）与同站点 mapping 行的 `config-name` 对不上时，提示
  「绘图不会进入本综合元素快照；若所选配置在库内另已有绘图可忽略，否则写者会在配置
  无绘图时 fail-closed」。站点可解析的 synthesis 行若 `wake-mapping-computation=1`
  而本工作簿没有该站点的 mapping 行，也会提示「库内该配置若也无绘图，写者会
  `PRECONDITION` 停链」。`no-link=true` 的 mapping 行不算承载绘图；多站点工作簿按
  站点分组对账，不交叉。
- 写后核验：新增软探针 `synthesis_mapping_type_rows`（`synthesis_outputs` 复合末项）
  数「有绘图元素但默认机型为空」的综合卡，只管 NULL 机型这一件事。

`mapping-versions`（绘图默认机型版本，2026-11-29 W29-A4；item4 2026-11-30 补填入口）：

- 与 `mapping-types` 成对使用：`--mapping-version 绘图元素=WTTypeVersion.Name|Id`；
  未给出的绘图沿用 `wt-type-version`。版本是否属于该绘图默认机型由写者 fail-closed。
- `mup_project_excel_fill` 的 `mapping_types` / `mapping_versions` 覆盖键
  （「项目参数预览 → 混排机型/版本」页签）只接受标准版式的绘图元素 label
  （如 `Mapping(1)`；其他 label 直接报错），是人工选择、优先级最高；未给出时
  按风机元素唯一机型/版本自动同源，混排又不给则生成期报错（2026-12-01 起，
  见上一条）。`element_types` / `element_versions` 则对应「风机对应的风机
  类型/版本」，逐风机元素分开设置。

#### 5.10.3 极风忽略方向与信任系数/权重区列（P1-5 / P1-4）

- 4 列都是 `str`，单元格文本**原样转发**为同名 flag（`--extreme-wind-ignore-dirs` /
  `--weighting-zone-name` / `--weighting-zone-weights` / `--weighting-zone-elements`）；
  编排器不预先拆分逗号/分号、不换算数值，空单元格不传任何 flag。
- 方向解析、三参数同给、权重/元素存在性与重复等判定全部归写者
  `SynthesisSpec.validate` 与 build 阶段，Excel 侧不做第二套判定。
- 这 4 列**不是 seed-only**：`extreme-wind-ignore-dirs` 在克隆通道与源忽略行取并集；
  `weighting-zone-*` 在克隆源没有组时可新建一组，源已有组时由写者 INPUT 拒绝
  （语义含糊，不猜覆盖还是叠加）。

#### 5.10.4 风机元素快照的 Wohler 指数（`wohler-exponent`，2026-11-24）

生产综合口径（参数矩阵 / vault 导出实测）：

| 综合 | 通道 | Wohler 指数（m） | 绘图 |
|---|---|---|---|
| 综合1（Nomapping，命名 `<综合>-m1`） | `--seed` 自建 | 1 | 无 |
| 综合2 / 综合3（`<综合>-m4` / `-m10`） | `--clone-from <综合>-m1`，只改 Wohler | 4 / 10 | 无 |
| 综合4（Mapping，命名 `<综合>-Mapping`） | `--seed` 自建 | 1（可省略） | 有，需配「绘图上的默认风机类型」 |

写者语义：

- **只改风机元素挂的快照认证行**：`WRAAnalysisElements.Discriminator=
  MTDWRAAnalysisWTConfiguration` 的元素所引用 `WRAWTType.Certification_Id` 指向的
  `WTTypeCertification`；绘图元素快照（`MTDWRAAnalysisMappingConfiguration`）保持
  机型库原值——生产 综合4 形状。
- seed 路径按「元素槽位 / 绘图槽位」区分；绘图槽位永不改。
- clone 路径按克隆源 `WRAAnalysisElements` 的 Discriminator 区分；源里没有风机元素
  ⇒ `INPUT`（fail-closed，未写库）。
- 写后回读：计划冻结的每条认证行 `ABS(WohlerExponent - 目标值) < 1e-6` 才判通过
  （`checks.wohler_exponent`），防止 UPDATE 静默落空。
- 值必须为正数；非正数在 `SynthesisSpec.validate` 即 `INPUT`。

**与 turbine sheet 的 `wohler-exponent` 不是同一件事**：turbine sheet 那列写的是
**机型库本体**的 `WTTypeCertification`（`mup_turbine_import` 建机型时落库，会影响
今后所有引用它的综合）；synthesis sheet 这列只改**本综合复制的快照**。

`mup_project_excel_fill` 的标准版式按上表自动生成 4 行综合：

```text
SNYTH-m1         seed   configuration=Nomapping  wohler=1   wake-mapping-computation=0
SNYTH-m4         clone  (from SNYTH-m1)          wohler=4   configuration=Nomapping
SNYTH-m10        clone  (from SNYTH-m1)          wohler=10  configuration=Nomapping
SNYTH-Mapping    seed   configuration=Mapping    wohler=1   wake-mapping-computation=0
                        mapping-types=Mapping(1)=<风机元素机型>   （单机型自动同源）
```

（名称前缀 = 综合名；`synthesis_wohler_list` / `synthesis_mapping_wohler` 可改。
第 1–3 个综合都不带绘图：克隆行与源同为 `Nomapping`、不写绘图响应开关（克隆继承
源行 0）；Mapping 行的 `wake-mapping-computation` 也默认 0，用户显式勾选「计算绘图
尾流响应」才写 1。）

#### 5.10.5 机型版本显式选择（`wt-type-version`，2026-11-24 W14）

**问题**：seed 自建 `WRAWTType` 快照时，版本名原先固定取
`dbo.WTTypeVersion WHERE WTType_Id=<机型>` 按 `Name` 排序的 TOP1。机型库内同时存在
多个版本时（内网实测：`华润-0.429` 与 `国家电投-0.469` 并存），中文按 Name 排序常
选中**不是用户要的**那个，只能建库后手工 SQL 改 `WRAWTType.Version`。

**语义**：

- `--wt-type-version <Name|Id>` 精确匹配 `dbo.WTTypeVersion` 的 `Name` 或 `Id`。
- 校验范围 = 本次 seed 用到的**每个机型库**：`--wind-turbine-type` / `--element-types`
  指定的风机机型，以及 `--mapping-type` 指定的绘图默认机型（绘图机型只出现在绘图侧
  时也会校验）。
- 某机型没有该版本 ⇒ `INPUT` 失败并列出该机型**可用版本**；**绝不静默退回 TOP1**。
- 未指定：保持既有行为（按 Name TOP1）。某机型版本数 > 1 时输出 warning，列出可用
  版本与所选版本，提示改用 `--wt-type-version`；版本数 ≤ 1 不警告。
- 机型没有 `WTTypeVersion` 行时沿用兜底版本名（与旧行为一致），计划审计记
  `source=fallback`。
- 与 `--clone-from` 同时使用 ⇒ `INPUT` 失败：克隆综合的 `WRAWTType.Version` 来自
  克隆源，换版本只能走 `--seed`。
- 所有 seed 快照（元素槽位 + 绘图槽位）都用解析出的版本；写入仍走既有定宽 hex 通道，
  字段编码不变。

**计划审计**：`WritePlan.wt_type_versions` 按机型库 Id 去重，逐机型记录所选版本/Id、
来源（`explicit` / `first-by-name` / `fallback`）、版本数、可用版本与多版本警告。

**生产示例**：`--seed ... --wt-type-version 华润-0.429`（内网 Zhatluote_WRA_Full，
HPC 59616）。也可传版本 `Id`；Name 重复命中多行时写者会报错并要求改用 Id。

**Excel / 总控台**：synthesis sheet 的 `wt-type-version` 列（仅 seed 行）→
`mup_excel_build` 原样转发 `--wt-type-version`；总控台「详细设置 → 综合设置 →
机型版本」映射为 `synthesis_wt_type_version`，由 `mup_project_excel_fill` 写到两张
seed 综合行（Nomapping 首种子 + Mapping 种子），克隆行不写。

### 5.11 curtailment

一行 = 一条限功率规则；同一 `analysis` 的连续行组成同一份规则集，规则序 = 行序。

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `analysis` | str | ✔ | 目标综合名/序号/Id |
| `name` | str | ✔ | 规则名 |
| `bind` | str | | **组级默认**绑定元素：机型名 / `all`（大小写不敏感哨兵）。同一综合所有行共享这一份 `bind_elements`，组内必须一致，冲突在静态校验即停链。要让单条规则绑不同机型，用 `rule-bind` |
| `rule-bind` | str | | **规则级**绑定（P1-1）：机型名 / `all`，只作用于本行这条规则（payload 里落成 `rules[].bind_elements`）。留空 = 继承组级 `bind`；同组不同规则可以各绑各的 |
| `priority` | int | | 留空 = 行序 |
| `type` | str | | wind/grid/noise/environmental/other（或 0–4） |
| `mode` | str | | shutdown/power_limit/power_factor/new_curve（或 0–3） |
| `power-value` | float | | `power_limit` 填 kW；`power_factor` 填比例 |
| `new-curve-mode` | str | | 仅 `new_curve` |
| `logic` | str | | none/and/or |
| `datasense` / `operator` | str | | 触发量与比较符 |
| `value-min` / `value-max` | float | | 阈值（between 的下界/上界） |
| `hysteresis` | bool | | 迟滞开关 |
| `hysteresis-enter` / `hysteresis-exit` | float | | 迟滞进/出阈值（`CurtailmentCondition`） |
| `description` | str | | |

规则合法性的 owner 是写者（`mup_turbine_import.CurtailmentRule.validate`），编排器不复刻判定。

**组级 / 规则级绑定的选择规则（P1-1）**：厂商规则界面既可以「应用于所有风机」，也可以
单独勾选受该规则影响的风机；同一综合下多条规则并存时按 `priority` 决定先后。

1. 每行先看 `rule-bind`：非空 → 该规则只用这一份风机集合（payload `rules[].bind_elements`）；
2. `rule-bind` 留空 → 继承组级 `bind`；
3. 组级 `bind` 也留空 → `all`（综合下所有风机元素）。

组级 `bind` 仍受组内一致性约束（同一综合的行写不同的 `bind` 会停链），`rule-bind` 不受此限。
写者侧对**每条规则**各自解析元素集：某条规则的 bind 命中 0 个元素时整批 fail-closed
（错误信息带规则名），不会静默写成「规则存在但不生效」。同一元素被多条规则绑定时，
关联表里各插一行（每条规则一行）。

示例（两条规则分别绑不同机型，组级默认留空 = `all`）：

| analysis | bind | rule-bind | name | priority | mode | power-value |
|---|---|---|---|---|---|---|
| 综合1 | | WT-A | 高风速停机 | 1 | shutdown | |
| 综合1 | | WT-B | 夜间降噪 | 2 | power_limit | 1500 |

对应的 `--curtailment-json`：

```json
{"analysis": "综合1", "bind_elements": "all", "rules": [
  {"name": "高风速停机", "priority": 1, "mode": "shutdown",
   "bind_elements": "WT-A", "condition": {"datasense": "wind_speed",
                                          "operator": "greater_than", "value_min": 25.0}},
  {"name": "夜间降噪", "priority": 2, "mode": "power_limit", "power_value": 1500.0,
   "bind_elements": "WT-B", "condition": {"datasense": "wind_speed",
                                          "operator": "between",
                                          "value_min": 6.0, "value_max": 12.0}}
]}
```

省略 `rules[].bind_elements` 的旧 payload 行为逐字不变：所有规则沿用顶层 `bind_elements`。

**跨 sheet 硬门（P0-1）**：规则写了但 `WRAAnalysisParameters.Global_ComputeCurtailment=0`
时，库里有规则、GUI 却不显示。因此工作簿里每个 `curtailment.analysis` 必须满足其一：

1. 同一工作簿有 `synthesis` 行，`name`（或 Id）与 `analysis` 精确相等，且
   `compute-curtailment` 显式为真；或
2. 目标综合已在库内、GUI 已勾选「计算限功率」，调用时加 `--assume-curtailment-enabled`
   （只放行「缺 synthesis 行」，不覆盖工作簿内的显式 `false`）。

写法 1 是新建综合/新建站点的正常路径；写法 2 用于只给既有综合补规则。规则是否
真的生效由写后探针按 `analysis` 复核，不只看行数。

**发送面（2026-12-02）**：`mup_send_host.wra_preflight` 在 `Global_ComputeCurtailment=1`
时仍要求本综合有 `MTDCurtailmentConstraint` 规则行，否则整批不发。TI/TISD 缺失的
W32 软降级是另一条判据，不能拿它豁免限功率缺规则。receipt/manifest 的
`preflight.enabled.curtailment` 记录本次发送实读到的库内开关；Excel 侧
`compute-curtailment` 留空 = 不传 `--compute-curtailment` = 写者默认/克隆继承，
不是 `false`。

### 5.12 large-park

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `analysis` | str | ✔ | 目标综合名/序号/Id |
| `park-name` | str | | 场区名 |
| `h-mean` / `d-mean` | float | | 平均轮毂高度 / 风轮直径 |
| `z0` | float | | 中尺度粗糙度 |
| `h-start` / `ibl1` / `ibl2` | float | | IBL 起止高度 |
| `thrust-curve` | str | | 推力曲线选择器；留空由写者解析 |
| `polygon-geojson` | path | | 站点平面投影米制坐标、首尾闭合的单 Polygon |

**注意**：场区 GeoJSON 必须落在 MUP 用户工作区（`local_*`）可解析的位置；写进副本 vault 编辑器读不到。
挂载大风场时写者会强制 `Wake_LargeParkComputation=1`（见 §7）。

**开关与前置（2026-12-02）**：`synthesis.wake-large-park-computation=1` 而本工作簿
没有对应 `analysis` 的 `large-park` 行时，链前预检给 **warning**（W24 的既有裁决：
场区可能已在库内，硬阻断归写者 `mup_largepark_import.build_plan` 的 PRECONDITION
和写后 `largepark_inputs_rows` 探针），不是把开关静默改成 0。
`params` 列里写 `SpeedReductionModelPark_KForced=...` 则在链开始前硬拒：该列在
写者 `PARAM_PINS` 固定为 NULL（由模型推导），留空 ≠ 显式 0。
`z0` 留空不转发 `--large-park-z0`，写者默认 0.05；`thrust-curve` / `polygon-geojson`
留空表示沿用库内既有场区的行，激活时二者缺一仍会被写者/发送预检拦下。

**推力曲线必须是空气密度曲线**（`Discriminator='MUPWindTurbineTypeAirDensityCurve'`）。其他类型在 FK
与计算侧能跑（`GetCurveValues` 不挑子类），但 MUP 的大风场编辑视图对它做 `isinst` 后要求非空
（IL：`MTDWRAAnalysisWpf!MTDWRAAnalysisWakeEffectLargeParkViewModel::<.ctor>b__9_3` →
`RuleResult.Assert(..., ThrustCurveShouldBeDefined)`），GUI 打开即亮校验错误、保存时也不会更新曲线。
所以写者**默认拒绝**显式选择非密度曲线，报错会点名该 GUID、类型与原因；确知后果时可用 CLI
`--allow-non-density-curve` 强制写入（Excel 链路不提供该开关）。沿用既有场区自带的曲线不受此闸门影响。

### 5.13 export-result

| 列 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `case` | str | | CaseGUID 或站点名（身份链令牌，优先于 `site`）；站点名在本链 `--db` 的只读通道里解析（2026-12-02 起与建站同库，不再只看 LocalDB） |
| `site` | str | | `case` 缺省时的令牌；再缺省走 `default_site` |
| `synthesis` | int | ✔ | `{CaseGUID}_synthesis_{n}.wrp` 的 `n`；自动行按 `name` 绑定本链实际综合号（见下） |
| `output-dir` | path | ✔ | 所选产物 + manifest 落盘目录（生成器自动行=**交付目录**：GUI 全链为 `<交付目录>` 根；manifest/计划/回滚/work dirs/发送回执/导出 fetch+journal 在 `<交付目录>/_链路中间`，§5.13.1） |
| `name` | str | | 输出文件名前缀；不允许路径分隔符、冒号（含盘符）、Windows 非法字符（`* ? " < > |`）、控制字符或首尾空白。同目录多行必须唯一（manifest 用它命名） |
| `products` | str | | 逗号分隔的产物：`excel,iec,frequency,turbulence,production`；留空=旧语义五件套全导出。自动行按综合号显式写：综合1=`excel,iec,turbulence,frequency`，综合2/3=`excel,iec`。`iec` 依赖 `excel`（IEC 总结与总表同一轮生成） |
| `context` | path | | ExportContext JSON；缺省尝试从 LocalDB 构建 |
| `overwrite` | bool | | 输出已存在时是否覆盖（缺省拒） |
| `production-kind` | enum | | 发电量口径：`with_wake` / `with_curtailment` / `with_wake_and_curtailment` / `without_wake_and_curtailment`；留空=写者默认 `with_wake`。**写者没有 `without_wake` 别名**，只能用规范词汇 |
| `sent-at` | str | | 综合发送时间（ISO-8601 或 epoch 秒）。给了才评估 freshness 门（.wrp 太旧即 failed）；留空=不评估，manifest 记 `freshness gate not evaluated` |
| `wait-synthesis-timeout-min` | float | | apply 时在**导出前**等待该 Case 下 `synthesis` 号对应的综合算完，最长 N 分钟；留空/非正数 = 不等（旧行为）。超时/失败/取消均停链，并在 `step.waits` 给出状态与 ErrorCode |
| `wait-synthesis-poll-seconds` | int | | 等待综合的轮询间隔秒（默认 30，最小 1）；只读 SELECT |
| `server-result` | bool | | `true`=综合结果字节只在服务器库的 FTP vault：导出前先用宿主 fetch 模式把该综合的 `.wrp` 下载到 `<out-dir>/_server_fetch/run-<run_id>/order-<n>`（链路中间件目录；无 `--out-dir` 的旧调用回落到 `<output-dir>`；每行独立目录；只读；大小/MD5 复核）再解析；缺省 `false`=读本地 vault。vault 地址/凭据只走连接配置环境变量，不写进工作簿 |

**自动导出行（2026-12-01）**：`mup_project_excel_fill` 在标准版式综合页生成后，自动写
综合 1–3 的 `export-result` 行（第 4 条 `-Mapping` 不写）：

| 综合 | `products` | 交付物 |
|---|---|---|
| 综合1（`-m1`） | `excel,iec,turbulence,frequency` | Excel 总表 + IEC 总结 + 湍流强度 TXT + 风频矩阵 TXT |
| 综合2（`-m4`） | `excel,iec` | Excel 总表 + IEC 总结 |
| 综合3（`-m10`） | `excel,iec` | Excel 总表 + IEC 总结 |

**综合号对齐（2026-12-02）**：工作簿 `synthesis` 是生成时的 1/2/3。若 Case 已有综合
（写者从 `max+1` 编号），导出步按 `report.compute.synthesisByName`（综合名→实际号）把同名
导出行改写为实际号，并在 `step.notes` 记「已对齐为 #N」；名称匹配不到时保持原号（用于手工
导出既有综合）。改 `name` 会失去这层绑定。

`name` 取综合名（同目录唯一），`overwrite=true`（重跑覆盖上次同名交付物），输出目录缺省
`<项目工作目录>/04-WT输出`；本轮目标 vault（第 2 步；生产库未填时按 `MUP_PROD_VAULT_ROOT`）是 `ftp://` 时自动置 `server-result=true`，
让导出先经 fetch 通道下载 `.wrp`。两枚 TXT 只渲染风电机组（测风塔不导出，MUP 口径）。

行语义：只能指向 Vault 里**已有真实计算产物**的工程。数据层永不实跑综合，
本链新建站点不会有 `.wrp`，给它们配导出行只会得到 failed 停链。

**身份同库（2026-12-02）**：`case` 给站点名时，导出步经本链 `--db` 的只读通道查
`dbo.Cases × dbo.Sites`（中文名走 hex 字面量），解析出的 CaseGUID 再进 Vault 导出；
不再按 `mup_sql` 的 LocalDB 环境变量解析，因此「库里明明有、导出却说查无」的问题消失。
查不到时的 reason 写「no case matched ... in the target database」；读库失败会把
「查询失败：…」原文带出来，不与零命中混同。传 CaseGUID 仍然直通、不查库。
「Vault 里只有一个 Case」的启发式兜底在「库里确认没有」或「读库失败」时都被拒绝
（fail-closed，避免把别的项目当成目标悄悄导出）。

**未勾选「发送综合计算」时（2026-12-02）**：自动导出行需要已算好的综合结果，而本链
新建的综合没有 `.wrp`；保留它们会在写完全部库对象后导出失败，并且本轮没有派发作业
会触发整链自动回滚（撤掉刚建好的库对象）。因此全链入口会删除自动生成的
`export-result` 页并告警。只有上一轮 manifest 证明已派发过综合作业（续跑）时才保留，
且导出前应确认 `WROutputs` 已到终态。要导出既有综合结果：勾选「发送综合计算」
（已有结果的对象由宿主自动跳过、不重算），或改用分步导出。续跑沿用既有综合时，
skip 回执里的对象 id/case 也会进入发送名单，不会被静默漏发。
派发事实跨轮保留：`run_chain` 会读同一 `out-dir` 里同库的上一轮 manifest；本轮即使
不重发，链失败也**不会**自动回滚（撤掉库对象会让上一轮仍在集群运行的作业失去归属）。

**旧产物提示（2026-12-02）**：把 `products` 收窄后（例如从五件套改成只导 Excel），
上一次导出留在 `output-dir` 的同名旧产物不会被删除；导出步会在报告里点名这些文件是
「上一次导出的、不是本次结果」，保留或清理由人工决定。

**IEC 未计算时跳过 IEC 产物（2026-12-02）**：综合按 `--compute-iec 0`（没有算 IEC）
建成时，`.wrp` 里风机的 `DataSense 10`（IEC 版本）=0。此时即使 `products` 写了 `iec`，
导出通道也**只跳过 IEC 总结**并告警（「综合是按 --compute-iec 0 建的，IEC 没有计算
结果」），Excel 总表与矩阵照常交付，不再让这一件产物把整步拖垮并回删已生成文件。
manifest 分开记 `products`（本次实际交付）、`requested_products`（原始请求）与
`skipped_products`；步回执记 `products_produced` / `products_skipped`，写后探针按
实际产物清点，不误报「缺 IEC」。要 IEC 总结：把这些综合改成 `--compute-iec 1`
重算后再导。

**导出产物的证据边界（2026-12-02）**：

| 产物 | 与 MUP GUI 导出的对标程度 |
|---|---|
| 风频矩阵 `*_Frequency_Matrix.txt` | **逐字节相等**（真实 DEMO `.wrp` 对 GUI 金样） |
| 湍流强度矩阵 `*_TurbulenceIntensityTotal_Matrix.txt` | **逐字节相等**（同上） |
| Excel 总表 / IEC 总结 | 按单元格对账：6868 / 1632 个单元格 0 差异，显示等价 1.0 |
| 发电量矩阵 `*_Production_Matrix.txt` | **没有 GUI 金样**：只做自洽校验（逐列 kWh 整数、合计=年发电量、表头/布局按 IL 复刻）。首次上内网请用 GUI 对同一综合导出一次做逐字节对账，并把结果记进验收清单 |

> Mapping 的风速云图（`.kmz`）不在离线导出范围，只能走 MUP GUI 的「导出 Google Earth」。

**5.13.1 交付物与链路中间件分目录（2026-12-08）**

GUI 全链（向导「保存位置」=交付目录，缺省 `<项目>/04-WT输出`）把两类文件分开：

- **交付目录根**：综合结果 m1/m4/m10（`.wrp`）、导出 Excel/IEC/湍流/频率等最终产物；
- **`<交付目录>/_链路中间`**：本次生成的工作簿、`excel_build_manifest.json`、
  各步 plan/rollback、work dirs、发送回执、导出 `apply/export-*/files_journal-*.json`
  与 `_server_fetch`。

向导的续跑/「打开输出目录」用交付目录；续跑直接从 `_链路中间` 读 manifest
（旧运行 manifest 在产物目录根时仍兼容）。副本库的本地 vault 仍在交付目录根
（MUP 读取面，续跑按大小/MD5 skip 沿用）。

CLI 调用方自己给 `--out-dir` 与导出行 `output-dir`：两者**相同**时，导出预检会给出
`file-isolation` 提示（不拦链，但明说中间件会和交付物混放），请把导出行指向独立交付目录，
或把 `--out-dir` 指到中间件目录。

**服务器结果（`server-result=true`，内网）**：结果字节在服务器库的 FTP vault 时，
导出通道按 `case`（CaseGUID）+ `synthesis` 只读解析 `WRAAnalysis.Id`，再查
`WRAnalysisResultFiles × Files`；apply 时拉起 `MupSendHost.exe` 的 `MUP_SEND_KIND=fetch`
把 `.wrp` 落到 `<out-dir>/_server_fetch/run-<run_id>/order-<n>`（链路中间件目录；无 `--out-dir` 时回落到 `<output-dir>`；每行独立目录，避免同目录多条导出行互相覆盖回执/日志；通道内部 `overwrite=True`），
逐文件复核大小与 `Files.Hash`（16 字节 MD5）后才调用 `export_case(wrp_path=...)`。
`<out-dir>/_server_fetch/run-<run_id>/order-<n>/fetch_receipt.json` 保留逐文件证据，manifest 的 `calls[].fetch` 记摘要。
`mup_result_fetch` 的通道可选 `auto|host|ftp`（CLI `--transport`）：`auto`（缺省）先用宿主，
宿主失败/未回传全部文件时自动改走 Python `ftp` 直连（`mup_ftp_vault`，TYPE I），
下载后仍按库 `Size`/`Hash` 复核——这是内网宿主 `Resolve` 对真实 `.wrp` 报 550 时的兜底。
dry-run **只读元数据**（有 `.wrp` 且 `RemoteStatus=Alive(0)`；不下载、不建目录，也不验证
真实 FTP 通道），所以 dry-run 通过仍不等于字节可拉；harness 覆盖了通道与选择，真实 FTP
首验仍需内网。
FTP 地址、认证只在 `MUP_SEND_VAULT_URI` 等环境变量/连接配置里，绝不进工作簿。

**导出前等待（`wait-synthesis-*`，可选，仅 apply）**：填了正数的超时后，本行先只读
轮询 `WROutputs.ExecutionStatus / ErrorCode`（列名真实拼写 `WRAnalysis_Id`），
`ExecutionStatus=2` 且 `ErrorCode` 为空才进导出通道；判据 owner 同为
`mup_compute_wait`（`kind=synthesis`，按综合名称 / `SynthesisNumber` / Id 选中目标，
重名多义即 fail-closed）。超时/失败/取消停链且**不触导出通道**；dry-run 只记 `skipped`。
它回答的是「综合算完了没有」，**不**替代 freshness 门（`sent-at`）与 `.wrp` 存在性：
未算完就导出时，`mup_offline_export` 仍会因找不到新 `.wrp` 而 failed。

## 6. 验证建议

1. 用副本库（白名单后缀）跑 `--apply`，不要只看 `apply.sql`。
2. 每个想验证的列都填**非默认值**；否则 SELECT 读回时分不清「Excel 生效」还是「默认兜底」。
3. `real` 列读回有单精度显示误差（`0.15 → 0.15000001`），按语义比较。
4. 完整回归入口：`tools/verify_fullchain_e2e.py`（apply → 断言 → 级联回滚 → 基线等值）。
5. 生产库全程只读：`BACKUP ... WITH COPY_ONLY` 与 `SELECT`（**不是** `DBCC CLONEDATABASE`，
   见 §3.1 的实测说明）。
6. `export-result` 是 E2E 报告里的**人工门**：脚本不执行它（全链样例新建站点故意不放
   导出行，Vault 里也没有真实 `.wrp`），验收结论不得把它算作通过。

### 6.1 工程/站点/工况只读回读（P1-7 第一段）

`mup_project_readback.read_project_tree(db, project_name=None, query_rows=None)` 从库
里**只读**确认「工程 / 站点 / 工况到底是什么」，供 Excel / Launcher / 验收脚本在
`--apply` 之前或之后结构化核对。模块无 CLI、无写面：全部语句是 SELECT，文本列走
hex 读通道（synthesis S-P2-3 同款），数值列转 float/int（保留原始值、不做单位换算）。

```python
import mup_project_readback as pr

res = pr.read_project_tree("MUPLocalDb_project_verify")            # 全库
res = pr.read_project_tree(db, project_name="PROJ_A")              # 精确名过滤
if not res.ok:
    print(res.code, res.message)                                   # DB_GUARD + 原因
print(res.data["projects"], res.data["sites"])
```

返回复用 `mup_weather_import.ImportResult`（ok / code / message / data / issues）：

```json
{
  "projects": [{"id": "...", "name": "...", "latitude": 0.0, "longitude": 0.0,
                "created": "...", "modified": "...", "access": 0,
                "sites": []}],
  "sites":    [{"id": "...", "name": "...", "center_x": 0.0, "center_y": 0.0,
                "radius": 0.0,
                "cases": [{"id": "...", "name": "...", "discriminator": "..."}]}],
  "orphan_cases": [],
  "project_site_relation": "none（Sites 无 Project 列/外键，工程与站点在数据层互相独立）",
  "partial": false
}
```

**树形是「工程与站点互相独立」，不是「工程下挂站点」**：取证（`mup_project_import.py`
模块文档 2026-11-06 生产库只读取证；`mup_context_db.py` 的 join 链同证）表明 Sites 没有
Project 列、也没有指向 Projects 的外键，数据层唯一真实父子关系是 `Cases.Parent_Id →
Sites.Id`。因此 `projects[].sites` **恒为空列表**——这不是「该工程下没有站点」，调用方
必须按 `data["project_site_relation"]` 标记理解；站点与工况是全库清单，工况按真实
Parent_Id 嵌进 `sites[].cases`，Parent_Id 指向不存在站点的工况如实进 `orphan_cases`。

行为口径：

- `project_name` 只过滤 Projects（字面量与写者查重同走 `mw._sql_text`，匹配行为由服务端
  排序规则决定）；`sites` / `orphan_cases` 不受过滤影响。不命中返回 `ok=True` 空列表，
  回读不报 CONFLICT。
- 查询成功但无行（空库）→ `ok=True`、空列表，不是失败。
- 任一阶段（宽度探测 / Projects / Sites / Cases）失败 → `ok=False`、`code=DB_GUARD`、
  message 带阶段与原因，已取得部分留在 `data` 并 `partial=True`；Cases 阶段失败时
  `sites[].cases` 是 `[]` 形状占位，不代表无工况。
- Name 经 hex 解码**原样返回**（业务空白、竖线、引号都不动）；Id/Parent_Id 原样保留字符串。

**边界（未验证，需要 GUI 证据）**：本接口只做一次性只读回读。刷新/缓存通道仍未验证——
GUI 会话在数据层被外部写入后如何感知、何时刷新，没有取证，本模块不声称也不提供 GUI
刷新能力。

## 7. 已知边界与坑

### 7.0 「项目文件夹 → Excel」入口（`mup_project_excel_fill`）

总控台「⚡ Excel 全链」的默认模式：读项目文件夹，按**唯一一份映射表**
（`mup_project_excel_fill.build_rows`）注入模板副本，再交给 `run_chain`。
这张映射表是「项目文件夹 → Excel」的唯一解释权所在，改它等于改业务口径。

**生成的 12 个板块**：`project` / `site` / `terrain` / `roughness` / `weather` /
`turbine` / `element` / `config` / `mapping` / `cfd` / `synthesis` / `export-result`。
模板里的 `curtailment` / `large-park` 两张 sheet 会被**删掉**（不是留空表头）：留一张零
数据行的空 sheet 等于声明了这一步却产不出东西，`run_chain` 会当 skipped 的空声明记一笔，
而模板里那些行还指向本项目不存在的对象。

`export-result`（2026-12-01）先删模板样例行（模板行指向 `E2E_SYNTHESIS`），标准版式
综合页生成后按综合 1–3 重写导出行；非标准版式（单张综合）不生成，整张 sheet 删除。

**综合按生产版式生成 4 行**（`synthesis_layout_standard=true`，默认）：
3×Nomapping（`m=1` 自建 + 两个克隆改 Wohler 为 4/10）+ 1×Mapping（自建，带绘图）；
`config` 页同时生成 `Nomapping` / `Mapping` 两个配置。详见 §5.7.2 与 §5.10.4。
置 `synthesis_layout_standard=false` 回到旧的单张 `CaseElementConfiguration` 行为
（不生成 config 页、不改 Wohler）。

**工作簿排版**（2026-11-15 加，只加样式不改值）：

| 视觉 | 含义 |
|---|---|
| 绿底 | 本入口按项目文件夹算出的值 |
| 橙底 | 本入口**显式清空**（模板有值但不适用于本项目，如 `weather.tim-from`） |
| 灰底 | 沿用模板默认（**不是**本项目实测值，运行前请核对） |
| 无底色 | 空，且本入口未定义来源 |
| 表头深蓝底 + 批注 | 批注含该列类型/必填/候选值/取值来源；每表第一列表头批注末尾附图例 |

另加：首行冻结 + 自动筛选 + 按内容宽度自适应（CJK 按双宽计）+ 按板块分类的标签页颜色。

排版对写者零影响——`parse_workbook` 用 `iter_rows(values_only=True)` 读值。
**不要**为了放图例而新建 sheet：未知 sheet 会被 `parse_workbook` 记警告，
`build_workbook` 把它当硬错误。图例走文档属性 `title`/`description` + 表头批注。

**三处必要换算**（照字面写会被写者拒绝）：

1. Windographer `*-tim.txt` 走 `mast-txt` 列（写者 `--tim` 只收内部 `.tim`，按文件头判）；
2. 给 `element-types` 时不能同时给 `wind-turbine-type`（写者判互斥）；
3. `mapping` 角点跨度按模板步长取整（`Quad_Edge*_NbStep` 是整数列）。

**CFD 风向必须显式给**（全链真库实测的坑）：

写者的自动风向靠 `Climatologies.Name == Elements.Label` 这条同名纽带
（`mup_section_readiness.weather_sector_linkage_rows` 记录的 D4 断点）。本入口按既有
命名规则把气象对象命名为 `<塔>_<轮毂高>_Auto`，与元素 label 必然不同名 ⇒
`cfd.directions` 留空时 CFD 步在真库上直接 fail-closed（实测 exit 7：
「未能从站点测风塔关联的气象对象解出风向扇区」）。

本入口的取向（按优先级）：

1. **人工值**：预览⑤「详细设置 → CFD 设置」里填的 `cfd_directions`（逗号/分号分隔）；
2. **参考塔实测**：从 tim 的风向通道推导 16 扇区（口径与写者 `_sector_directions`
   一致：`floor(扇区起点 + 22.5)`，只取有数据的扇区）。校验方式：算出的集合与库内
   `ClimatologyFrequenciesContainers` 的风频矩阵逐项相同；
3. **默认 16 风向**（2026-11-24 起）：没有风向通道时写
   `22,45,67,90,112,135,157,180,202,225,247,270,292,315,337,360`（22.5° 间隔，与 GUI
   默认口径一致）+ 告警。**不再留空**——留空在真库上必然 fail-closed，而 16 风向是
   日常业务的默认场景。

**高度语义**（最容易写错的一处）：

| 列 | 含义 | 来源 |
|---|---|---|
| `weather.height` | 气象数据的**测量高度** | tim 风速通道表头 |
| `element.z` | 测风点相对地表高度（= 轮毂高） | CFT信息.txt |
| `element.ground-elevation` | 点位**地面高程**（绝对海拔），不是轮毂高 | 测风塔取 `CFT信息.txt` 的 `elev`；风机项目不给，留空 |
| `synthesis.element-height` | 综合选用的**气象高度** | 同 `weather.height` |
| `synthesis.height` | 单塔且无 `element-height` 时的兜底标量 | 本入口显式写参考塔测量高度 |

前两者本应**一致**（不一致时 MUP 综合配置会提醒），不一致即告警要求核对。
`synthesis.height` 的模板值是 80（示例数值，实际业务随项目变），本入口会覆盖成
真实测量高度，避免删掉 `element-height` 后 80 静默顶上。

### 7.1 运行期边界（2026-11-19 增补）

**a. `1000#Cancelled` 多半是父终态联动，不是超时**

`1000#Cancelled` 是 MUP 客户端字面量（`DASCFDController.dll` 的 `#US` 偏移 0x145），
写在 `ExecutionEndedCallback` 与 `UpdateInfo` 两处，**不含原因**。最高概率的上游是：
高程控制器终态 ≠ 9（Ok）时，`MTDComputationControllerObject::Finished` 走 `CancelChilds()`
把名下 CFD 子任务全部取消（谓词只挑 `Status ∈ {0,2,4}` 的子对象）。也就是说——
**高程失败 ⇒ CFD 被连带取消 ⇒ 客户端只看到 `1000#Cancelled`**。
另外两种：本地显式 `Cancel()`、集群侧取消（客户端链路无任何身份校验层）。

排查顺序（只读/日志面）：①高程控制器终态瞬间的 `Status/FinalStatus/HPCJobId`；
②`Cancel`/`CancelChilds` 进入记录；③CFD 控制器第一次离开 4(Running) 时的值；
④HPC `JobStateChanged` 原始值（512=取消、256=失败、128=成功）；
⑤集群三元组「高程作业号 / CFD 作业号 / 父作业号」——父作业号 = `-1` 即高程没先跑；
⑥`CFDOutputs.ErrorCode` 原文（失败分支会写真实消息，不是取消）。
库面只能查 `CFDOutputs.ExecutionStatus / ErrorCode`，**查不到高程**。

**b. PostCFD 早退导致 `Add` 抛 `KeyNotFoundException`（MUP 侧缺陷）**

`RunPostCFD` 有三条硬校验（工况已装载 / 工况 CFD 全装载 / 工况元素全装载），任一不过就
返回 null **且不写 `postcfd` 字典**；而 `Add` 在随后无条件取 `postcfd[caseTopo].HPCJobId`
⇒ `KeyNotFoundException`（不是干净的拒绝）。本仓写者恒写 `Elements.IsFromPostCFD=0`，
PostCFD 分支**结构性不触发**，所以链产物踩不到；**外来数据**（别处导入的
`IsFromPostCFD=1` 元素）才可能触发。遇到时先查 §6 判据 ⑥：非空即说明会走 PostCFD 分支，
须先确认工况已跑完 PostCFD 并具备线程身份/集群凭据。

**c. 链跑绿 ≠ 运行期可发送；「算完」有三个口径**

链的探针只数数据层行数，运行期状态（高程、起算、结果回写）零覆盖。判「这个 CFD 算完了没有」
时注意三个口径**不等价**：

| 口径 | 判据 | 谁在用 |
|---|---|---|
| 写者门禁 | `CFDResultFiles × Files` 凑齐 **9 族** | `mup_synthesis_import._judge_cfd_results`（唯一发送前拦截点） |
| 运行期 | `CFDOutputs.ExecutionStatus == 2` | MUP PostCFD 的 CFD 过滤 |
| 磁盘 | vault 里结果文件真实存在且可读 | 综合作业读结果文件 |

金样上三者恰好吻合，差异因此长期不暴露；一旦「库行齐套但状态非 2」「状态 2 但族不齐」
「族齐但文件缺失」三者出现其一，就会出现「写者放行、运行期失败」。内网自检请用
`docs/04-调研与对标/业务流顺序依赖审计_20261119.md` §4 的 ⑦ + ⑦b 双查，
不要只看 `PostCFDOutputs`（33 行全为 `ExecutionStatus=0`，拿它当「算完」判据必然误判）。

2026-11-19 起链内的可选等待门（§5.10 / §5.13）用的是**第四种组合口径**：
「`ExecutionStatus` + 错误列 + 族数」三列同查（错误列优先）。它面向内网模式 B：
服务器 Vault 不共享、客户端 Vault 为空时，Vault 文件面的 `mup_completion_watch`
判不了，只有 SQL 可达。它与前三者**都不等价**：等待门放行 ≠ 写者 9 族门禁放行
（门禁是写者自己的 SQL，链不再判第二遍），也不保证综合读文件时磁盘可读。
出现分歧时以生产证据为准：等待门只负责「什么时候可以进下一个业务步」，
写者门禁仍是「能不能建这张卡」的唯一拦截点。

### 7.2 地面高程 ≠ 轮毂高（PCM 点整体偏移）

`element.ground-elevation` 与 `element.z` 是**两个概念**：PCM 点的绝对高度 =
地面高程 + 相对高度（`mup_pcm.build_element_points` 返回 `z = ground_z + h`），
所以地面高程错多少，该元素所有 PCM 点就整体偏多少。JWD 坐标文件只有
name/x/y/轮毂高，**项目没有机位点海拔来源**；测风塔取 `CFT信息.txt` 的 `elev`
（该栏也可能是空的）。本入口**逐行显式写 `pcm=None`**，不靠模板第 2 行兜底：
模板那一格是 `true`，而 `_write_workbook` 用 `merged = dict(defaults)` 补键，
行里不写就会静默继承——带着 `pcm=true` 却缺 `ground-elevation` 会被
`validate_tables` 整表拒绝，更糟的是带着编出来的 `50` 去写 PCM 点。
缺高程时同时在 `missing` 里点名（风机整批、测风塔按塔名），非致命。
零综合首种子要走 PCM 键源时，必须在工作簿里补齐**全站** mast/turbine 的
地面高程并把 `pcm` 置 true（只有部分元素声明凑不出完整键源，
`_downgrade_seed_pcm_blocking` 会保持 blocking）。
Case 里已有旧综合、但旧综合未覆盖新加的风机/测风塔时，seed 会**按元素回退 PCM**
（PCM 是 ComputationId 权威母体）；PCM 也缺才 blocking，并点名缺键元素、提示
`mup_element_import --pcm`（见《综合写者三态与多塔》§3.2.2）。

### 7.3 调度与预检的提速开关（2026-11-28）

**a. 接口步缺省进程内调度**：`run_chain` 不再为每个接口步各起一个 `python` 子进程，
而是同进程调用接口模块的 `main(argv)`（输出捕获按线程分流，`extra_env`/`argv` 用后还原）。
本机 14 步 dry-run 实测 17.2s → 12.8s（省下的主要是每步 0.3–0.4s 解释器冷启动）。
代价是**没有 1800s 硬超时与子进程级 OOM/崩溃隔离**（接口自身的 SQL 20s/120s/600s、
PowerShell 300s 等超时仍在）；需要这条硬边界或用子进程排障时设
`MUP_CHAIN_DISPATCH=subprocess` 恢复旧通道。直接调用 `_run_interface` 的代码不受影响，
仍默认走子进程。

**b. 预检只读探针合批**：默认读通道（调用方未注入 `query_rows`）下，全链预检、
「按行上真实站点重问」、步子 ready 预检的探针合并成**一次 sqlcmd**（同一条语句只执行一次）。
注入读通道（测试/自定义）一律保持逐条，批量通道绝不绕过它。批量失败自动回退逐条，
绝不把「没跑到」当成 0 行（0 行在探针里等于「对象不存在」）。

**c. 耗时观测**：报告顶层、每个 step、`steps[].calls[]` 每次接口调用都带 `duration_ms`
（整数毫秒，墙钟）。只记录不改行为；写前配置失败的早退路径不带该字段。

**d. 步前预检跳过软判据（2026-12-01）**：软判据（manifest 里 `soft: true`，如
`element_pcm_rows`、`weather_sector_linkage_rows`）只落 advisory、从不改变 blocking；
全链预检已报过一次，链内每步前的 ready 预检改为 `skip_soft=True` 只跑硬闸门。
慢库上内网实测这些重跑是 20s+ 的纯延迟；硬闸门（如 `terrain_mounted`）照旧拦。

### 7.4 SQL 连接瞬时失败会自动重试（2026-12-03 增补）

内网连续两次现场事故都指向 sa/远端链路的间歇抖动，而不是数据或配置：

- 第 11 步（综合分析 3）在 `_guard_wtt_subtree` 的一条 `SELECT COUNT(*)` 上
  报 `RuntimeError: sqlcmd failed`（sqlcmd 退出码非 0，stdout/stderr 全空）；
- 第 8 步（绘图）读站点行时报 `无法读取目标库: sqlcmd failed`
  （`code=db_guard`、`exit_code=4`）。

两次手工原样重跑都立即成功。此前链内没有任何重试，一次瞬时失败就让整步/整链
失败并留下「已派发、未回滚」的半成品。

`mup_sql.run_sql`（唯一 SQL 执行 owner）现在做**有界重试**：
`MUP_SQL_RETRY_ATTEMPTS`（默认 3，含首次；`1` = 关闭）次尝试，退避 1s / 3s。

| 语句类型 | 重试判据 |
|---|---|
| 只读（`read_only=True`：`_query_rows`、预检/上下文探针、`run_sql_many`） | 登录/握手前失败、传输层瞬断（TCP/命名管道/连接被重置）、**无任何输出**的静默退出；查询超时不重试 |
| 写批次（默认 `read_only=False`） | **只在登录/握手前失败**时重试（语句尚未执行）；连接建立后的断开可能发生在 COMMIT 已送达之后，盲目重放有重复写入风险，故不重试 |

每次重试都是完整的新子进程（新连接），不会重放半截会话。预算耗尽时原始 SQL
错误仍在前，末尾附「已自动尝试 N 次仍未成功」；连续出现请查 sa 账号/远端链路
与 `sp_who2`，而不是先怀疑工作簿。想把重试关掉或调大：
`set MUP_SQL_RETRY_ATTEMPTS=1`（关闭）/ `=5`（1–10 之间，非法值直接报错）。

### 7.5 综合矩阵方向网格必须 360°/1°（2026-12-03 增补）

内网第 14 步「发送综合计算」在集群侧连续踩了两层方向网格问题：

- 第一层：模板/工作簿 `matrix-dir-step=1.5`，引擎栈
  `AddValuesAtY ← TransferTurbulence ← GetTransferedClimatologyData`，报
  `GetTableOfValuesAtSpeed: y is not contained in the list`；改成 1 后该异常消失。
- 第二层（把 step 改成 1 后暴露）：模板/工作簿 `matrix-dir-max=350`，错误变成
  `Synthesis : 发生一个或多个错误`（AggregateException 只透出外层消息）。**注意**：
  当时「综合5（360）成功 / 自动（350）失败」的对照还同时差着 IEC/湍流参数
  （§7.6），所以 350 缺口只是第二层的嫌疑之一，不是这次泛化错误的已证根因；
  方向轴必须 360° 是由下面的引擎语义决定的独立约束。**2026-12-04 内网回收**：
  该泛化错误（`Synthesis : 发生一个或多个错误`）在 m1/m4/m10 对齐六列为本库
  默认键（method=0、时序关）后**一次算通**，确认根因是模板样例值
  `IEC_IECTurbulenceMethod=1` 而无时序综合，不是方向 350（见 §7.7 与 J3）。

**这不是风速轴的问题**：IL 证实 X 轴才是风速（写入前会钳位），Y 轴是方向。

按与内网同 SHA-256 的本地程序集逐方法核对（`MTDWRModel.dll`、
`MTDWindResourcesStorage.dll`、`MTDWRServices.dll`、`MTDTemplate.dll`）：

1. `MTDRegularSpeedDirectionIndexedContainer` 的 Y 轴是方向
   `0, step, …, 360-step`，构造器把上限写死 360；`MTDWRInputsMatrixDimensions`
   构造器也默认 `DirectionMaxValue=360`。
2. DB 的 `MatrixDimensions_DirectionMaxValue` 由 `MTDWRInputXMLWriter` 原样写进
   提交给引擎的输入 XML。库/工作簿给 350，引擎拿到的方向轴就只有 0..350，
   **缺 351–360° 段**；气候/湍流跨方向传递一旦采样到该段就没有值（可能表现为
   `发生一个或多个错误`，但该文案是 AggregateException 的外层通用消息，不能单凭
   它把失败归到这一列）。
3. `GetTransferedClimatologyData` 用**源综合**的 `RegularFrequencyMatrix`
   建输出湍流矩阵；查找的 y 是目标综合经插值后的方向点
   （`InterpolateDirections` 用 `closestTo`：步长 ≠ 1° 时直接 `Math.Round` 成
   整数度）；
4. `AddValuesAtY` 在 `YIndexes` 里以 0.1° 容差严格查找，找不到就抛上面的 y 异常；
5. `BoundValuesInContainer` 按 `(int)step` 跳格：< 1° 会死循环，> 1° 会漏格/错位。

因此引擎只有 **`DirectionMaxValue == 360` 且 `DirectionStep == 1.0`** 是自洽的。
风速步长/上限（内网曾建议改 `matrix-speed-step` 0.2→0.5、降 `matrix-speed-max`）
既修不了 y 查找，也补不上 351–360° 的缺口，反而会缩小风速覆盖。

自动化链的闸：

- **校验期**：工作簿显式 `matrix-dir-max`/`matrix-dir-step` 非 360/非 1 时报行号，
  写任何库行之前停链；
- **写库前**：`SynthesisSpec.validate` 拒绝显式坏值；克隆源/`dbo.Parameters`
  默认键继承来的有效值在 `_guard_parameter_semantics` 拒绝（fail-closed）；
- **发送前**：`wra_preflight` 读库内实际参数行，`direction_max`/`direction_step`
  任一不过就不派发（覆盖 GUI/旧链建的存量对象）。

判定唯一 owner 是 `mup_direction_grid.py`。工作簿两列**留空不等于引擎默认值**：
克隆行继承克隆源，seed 行走 `dbo.Parameters` 默认键。建议始终显式填
`matrix-dir-max=360`、`matrix-dir-step=1`。排查存量对象（只读）：

```sql
-- (a) 库默认键
SELECT [Key], [Value] FROM dbo.Parameters
 WHERE Discriminator='MTDDefaultParameter' AND MTDUserObject_Id IS NULL
   AND [Key] IN ('WRAAnalysisMatrixDimensionsParameters_DirectionMaxValue',
                 'WRAAnalysisMatrixDimensionsParameters_DirectionStep');
-- (b) 目标综合的实际值
SELECT a.Name, p.MatrixDimensions_DirectionMaxValue,
       p.MatrixDimensions_DirectionStep
  FROM dbo.WRAAnalysis a
  JOIN dbo.WRAAnalysisParameters p ON p.WRAAnalysis_Id=a.Id
 WHERE a.Name IN (N'综合1', N'综合2', N'综合3', N'综合4');
```

期望是 360 和 1。已落库的存量综合不会因为改工作簿而更新（重跑走 skip/沿用），
需要显式把这两列改成 360/1（带备份、可回滚），或完整删除后按修好的工作簿重建。
综合4（`-Mapping` 后台发送）走同一条引擎路径、同样受这两个参数约束；它的失败
不会中断发送链（后台不等待），但同样算不出来，需一并修正后重发。

### 7.6 综合 IEC/湍流参数必须继承软件默认（2026-12-03 增补）

内网 2026-12-03 的同一对象对照实验（m1，结构、气候、CFD、元素、机型全部一致）：

| 状态 | IEC 方法 / AlphaSigma / 限功率系数 / 湍流 Max/Min/功率密度 | 结果 |
|---|---|---|
| 模板/工作簿写入值 | 1 / 0.25 / 0.15 / 6 / 0.3 / 2 | 集群综合计算失败（`发生一个或多个错误`） |
| 对齐到本库默认键（2026-12-04 实查） | 0 / 0.2 / 0 / 5 / 0.2 / 1.5 | 一次算通 |

随后 m1/m4/m10 的 67 列参数整体对齐本库默认键，m1 重发成功。**结论（2026-12-04 内网
回收）**：触发泛化错误的已证根因是 `IEC_IECTurbulenceMethod=1` 而无时序综合；
`AlphaSigma=0.25` 与默认 0.2 都合法（早前“内网默认 0.25”是读数偏差，默认键实查为
0.2），其余四个阈值/系数只改变物理结果。写者已在写库前拦截方法/时序组合（J3）。

**2026-12-04 内网第二次回收（同一根因的第二批泄漏）**：重建 m1 后，工作簿又把
`matrix-speed-min/step/max` 写回样例值 `0.5/0.2/55`、`weibull-method-mapping/points`
写回 `3/0`（其中 `Weibull_MethodPoints=0` = 0 个拟合点，单独即可让综合失败），
综合再次报错。反查确认：只列了 IEC 六列的压空清单挡不住「样例综合行」里其余每一列。
现在改为**综合页整页不合并模板第 2 行**：行里没出现的列一律留空，由写者继承
（clone=克隆源行，seed=`dbo.Parameters` 默认键）。这同时覆盖速度网格、Weibull、
`compute-iec`/`compute-curtailment`/`compute-extreme-wind`、极风/大风场数值、
`parallel-core`、`altitude`、`stability` 等所有样例值。写者另对
`Weibull_MethodPoints<1`（含克隆源继承的 0）在写库前 fail-closed。

这组值不是写者编的，是**模板第 2 行（样例综合行）的样例值**：生成器
`mup_project_excel_fill._write_workbook` 曾用 `merged=dict(defaults)` 把模板第 2 行
合并进每个项目的种子行和克隆行，链再把它们写进 `WRAAnalysisParameters`，覆盖了
引擎软件默认。与 `matrix-dir-step=1.5`、`matrix-dir-max=350` 是**同一类同源问题**：
模板样例值成了生产综合的参数。

**默认值与样例值的对照（2026-12-04 实查安装包 INI + 本机 GUI 库默认行）**：

| 列 | 软件默认键（`dbo.Parameters` / PROD INI） | 模板样例行 | GUI 综合5（内网） |
|---|---|---|---|
| 速度网格 min/step/max | 0.1 / 0.1 / 60 | 0.5 / 0.2 / 55 | 0.1 / 0.1 / 60 |
| Weibull method-mapping / points | 2 / 3 | 3 / 4 | 2 / 3 |
| strong-wind-threshold / rews-rotor-segments | 10 / 10 | 12.5 / 12 | — |
| extreme-wind type/speed/100y（默认关） | 0 / −1 / 无 | 1 / 42.5 / 50.5 | — |
| altitude / parallel-core / compute-iec | 0 / 1 / True | 50 / 3 / 0 | — |

内网决定性对照（2026-12-04）：m4/m10/Mapping 参数对齐成综合5（0.1/0.1/60、2/3）后
重发全部成功（`ExecutionStatus=2`）；m1 被链再次写回 `0.5/0.2/55`、`Weibull_MethodPoints=0`
后复现失败。留空继承默认 = 与综合5 同值，这条链由此闭合。

已落地的结构修复：

- `_write_workbook` 对 `synthesis` 页**不读取模板第 2 行默认值**（其他 sheet 不受
  影响）；`_shadow_template_defaults` 只再服务地形/粗糙度/机型库条目行。
- 生成物留空后由写者继承：克隆行继承克隆源；种子行取 `dbo.Parameters` 默认键
  （IEC 方法另有 `PARAM_PINS` 钉 0）。**不要**把这些参数写死成某个项目的值。
- `Weibull_MethodPoints` 的合法值是正整数（软件默认 3）；写者 `validate` 拒绝
  显式 <1，`_guard_parameter_semantics` 也拒绝从克隆源/默认键继承来的 0。
- 样例工作簿 `samples/e2e_fullchain_sample.xlsx` **刻意保留**这组非默认值：它同时
  被当作 E2E 直跑样例，用来证明 Excel→parse→argv 通路真的生效；生成器不合并只
  影响项目文件夹生成的工作簿，不影响样例直跑。
- **旧工作簿不会被自动修复**：`apply_release` 后再从项目文件夹重新生成一次工作簿
  （旧文件里已写死的样例值仍在）。

不把它做成硬闸：这些列在 GUI 里是合法可调项，显式覆盖属于用户口径（会改变物理
结果），不能因为一次失败就拒绝所有非默认值。排查存量综合（只读）：

```sql
SELECT a.Name, p.IEC_IECTurbulenceMethod, p.IEC_DefaultAlphaSigma,
       p.IEC_TurbulenceCoefficientUnderCurtailment,
       p.Turbulence_MaxTurbulenceThresholdCoefficient,
       p.Turbulence_MinTurbulenceThresholdCoefficient,
       p.Turbulence_TurbulenceThresholdForPowerDensity
  FROM dbo.WRAAnalysis a
  JOIN dbo.WRAAnalysisParameters p ON p.WRAAnalysis_Id=a.Id
 WHERE a.Name IN (N'综合1-m1', N'综合4-Mapping');
SELECT [Key], [Value] FROM dbo.Parameters
 WHERE Discriminator='MTDDefaultParameter' AND MTDUserObject_Id IS NULL
   AND [Key] LIKE 'WRAAnalysisIECParameters_%'
    OR [Key] LIKE 'WRAAnalysisTurbulenceParameters_%';
```

修复存量对象有两条路：**重新生成工作簿并重建综合**（新生成器已自动留空这些列），或
（已有对象、不想重建时）带备份把 `WRAAnalysisParameters` 相关列（六列 IEC/湍流 +
`Matrix_Speed*`、`Weibull_*`、极风/大风场/开关/`parallel-core`/`altitude`/`stability`）
改回默认键值——重跑走 skip/沿用不会更新参数，改工作簿也不影响已落库行。
`Weibull_MethodPoints` 必须 ≥1（软件默认 3）。

### 7.7 这六列的来源、含义与 Mapping 口径（2026-12-04 取证）

取证全文：`docs/04-调研与对标/MUP综合IEC湍流六参数来源与含义_取证_20261204.md`。

**来源**：六列不是软件按 CFD/气象算出来的，是**客户端用户参数默认值的整份复制**：
建库时 `PROD_default_parameters.ini`（+ 可选客户 INI）→ `dbo.Parameters`
（`Discriminator='MTDDefaultParameter' AND MTDUserObject_Id IS NULL`）→ 新建综合
`MTDUserObject.GetSingleParameters` → `MTDWRAAnalysisParameters.CopyFrom`。所以“正确值”
= 该库自己的默认参数行，永远不要写死某个项目的数（alpha 在不同库可以是 0.2 或 0.25）。

**含义（按引擎输入顺序）**：

| 列 | 含义 | 依据 | 改动风险 |
|---|---|---|---|
| `IEC_IECTurbulenceMethod` | 0=按 IEC 参照（默认 alpha/某测风塔/组合）取 σ；1=**在每台风机上算 σ**，要求时序综合，IEC 参照被忽略 | `MTDWRIECTurbulenceMethod` 枚举 + 引擎 XML `turbulenceiecmethod`；GUI 开关“在每一台风机上计算湍流强度的标准偏差”，提示“必须计算时间序列综合” | 方法 1 而 `Global_ComputeTemporalSynthesis=0` 时 GUI 自己都不允许；这是六列里**唯一额外依赖数据**的一列 |
| `IEC_DefaultAlphaSigma` | 湍流强度**相对标准偏差** σ/I，仅在参照气象没有实测 σ 矩阵时兜底 | `AlphaSigmaMatrixComputation`；手册 §1.18.4.6/§1.18.3.3；问答第10期 | 改变 IEC/有效湍流（`1.28σ` 项），直接影响载荷结论 |
| `IEC_TurbulenceCoefficientUnderCurtailment` | 限功率风机下游附加湍流的折减系数（0=不计） | `GetContributionCoefficient`；问答第14期 | 有限功率规则时才有效 |
| 三个 `Turbulence_*Threshold*` | 隐藏用户参数，引擎内部阈值；GUI 不可见、无文档公式 | `GetUserHiddenKeys` + 引擎 XML `<turbulence>` | 公式未知，**没有依据不要改** |

**引擎输入 / 落点**：`<iec defaultalphasigma=… turbulenceiecmethod=…>` +
`<coefficientbyalphasigmareferences>` + 每条气象的 `<alphasigmamatrix>`；
三个阈值进 `<userparameters><turbulence …>`。聚合湍流公式
`I_IEC=sqrt([I_amb+1.28·σσ/V_hub]²+I_add²)`（手册 §1.18.3.3/§1.18.4.10）。

**Mapping（绘图）专项**：参数键没有变多（同一套 71 个），变化的是这些列成为有效输入：

- `Wake_MappingComputation` **必须显式给**（GUI 默认 0、加绘图元素也不会自动打开）；
  要绘图尾流结果就 `1`，不要就 `0`。
- `Weibull_MethodMapping=2`（绘图区默认能量拟合）、`Weibull_MethodPoints=3`。
- 绘图网格/扇区：`Wake_DirectionalResolution=5`、`Wake_SpeedResolution=0.5`、
  `AlphaMax=45`、`DiameterDistanceMax=20`、`SdMax/ScMax=15`——默认即可。
- GUI 在绘图/多塔上会“自动填”的三类值（写者已按 IL 对齐，不要另造）：
  1. 绘图元素标签 `绘图 - {Z} m`（元素无标签时的兜底）；
  2. 每个绘图元素的机型快照：GUI 允许为空（本机 5 个绘图元素里 2 行为 NULL），
     为空时该绘图 TI/版本=NotSpecified；写者口径更严（要绘图结果就显式给机型并建快照）；
  3. 每条气象的 `AlphaSigmaCoefficient`：单塔=NULL（默认口径）、≥2 塔=1.0（组合口径）；
     “某测风塔”口径 = 命中塔 1.0、其余 NULL。它是引擎输入，不是展示字段。
- `SurfaceZone_Id`：GUI 的每个绘图元素都指向表面区（本机 5/5 非空），写者沿用共享
  表面区 CPM 行。
- `UseTurbulence` 按“该塔该高度是否导入 TI/TISD”给；有实测 σ 矩阵时它优先于默认 alpha。

**前置检查（2026-12-04 已落地）**：`_guard_parameter_semantics` 在克隆与 `--seed`
两条写库路径上都拦 `Global_ComputeIec=1` 且 `IEC_IECTurbulenceMethod=1` 且
`Global_ComputeTemporalSynthesis≠1` 的组合，返回 `PRECONDITION`（消息带
`--compute-temporal` 与克隆/seed 各自的时序指定方式）；`ComputeIec=0` 时方法不参与，
放行。理由是 GUI 自带不变量（开关提示“必须计算时间序列综合”），不是防御性编程。
反方向（method=0 + 任意 temporal）不拦。写成方法 1 时的完整口径：克隆源要带
`WRAAnalysis_TemporalClimatology` 链接行，`--seed` 用 `--temporal-element`（单塔可省）。

**内网核对 SQL（只读）**：

```sql
SELECT a.Name, p.IEC_IECTurbulenceMethod, p.IEC_DefaultAlphaSigma,
       p.IEC_TurbulenceCoefficientUnderCurtailment,
       p.Turbulence_MaxTurbulenceThresholdCoefficient,
       p.Turbulence_MinTurbulenceThresholdCoefficient,
       p.Turbulence_TurbulenceThresholdForPowerDensity,
       p.Global_ComputeTemporalSynthesis
  FROM dbo.WRAAnalysis a
  JOIN dbo.WRAAnalysisParameters p ON p.WRAAnalysis_Id=a.Id
 WHERE a.Name IN (N'综合5', N'综合1-m1');
SELECT a.Name, COUNT(t.WRAAnalysis_Id) AS TemporalLinks
  FROM dbo.WRAAnalysis a
  LEFT JOIN dbo.WRAAnalysis_TemporalClimatology t ON t.WRAAnalysis_Id=a.Id
 WHERE a.Name IN (N'综合5', N'综合1-m1') GROUP BY a.Name;
```

内网 2026-12-04 实测：m1/m4/m10 对齐本库默认键（`0|0.2|0|5|0.2|1.5`）后重算成功，
method=0 不要求时序综合；而模板样例值（方法 1 + 时序关 + 三个非默认阈值）是失败组合。
存量对象若仍留有 `method=1` 且 `TemporalLinks=0`，用上面只读 SQL 即可识别；改回 0
（其余不动）重发是单变量验证。

### 7.8 测风表头与 `.wtg` 推力识别（2026-12-07 增补）

**背景**：内网第二套真实项目（CS1802）的测风/功率曲线扩展名与首套完全一致，但
「项目参数预览 → 解析」报「tim 表头没有可识别的测量高度」，且 `.wtg` 没识别到推力
系数曲线。材料本身没问题，是识别口径只覆盖了首套材料的一种写法。

**tim 测量高度的两种真实导出（同一 owner：`mup_tim_convert`）**：

| 形态 | 表头示例 | 识别方式 |
|---|---|---|
| Windographer 连写通道名 | `Ch2_Anem_180.00m_SE_Avg_m/s` | `\d+(\.\d+)?m` 紧贴下划线；只认风速通道 |
| 可读表头 | `Speed 180 m Synthesized Revised [m/s]` | 数值与 `m` 之间有空格；先找 `Date/Time` 表头行，再在速度列上取高度 |

- 入口改为调用 `mup_tim_convert.parse_measure_height()`，不再自带一份正则；表头
  拆分统一走 `split_tim_row()`（Tab / 分号 / 逗号 / 两空格对齐四种），表头定位走
  `tim_header_layout()`。扇区统计（`_tim_sector_directions`）用同一份布局，不再写死
  第 13 行。
- 只看被归类为风速的列/通道（`Anem` / `WSpeed` / `Speed` / `m/s` / `风速`），
  温度列（`Temp 2 m`、`Deg C`）不会顶替测量高度；方向列识别补了 `direction`，
  但仍排除 `temp/pres/hum/deg c/°c/rh`。
- 解析不到时仍 fail-closed：**不要**拿轮毂高或 80 顶替；在工作簿 `weather.height`
  显式填实测高度是唯一正确的兜底。

**`.wtg` 推力系数**：`.wtg` 是 XML，`DataPoint` 上的推力系数标准属性名是
`ThrustCoEfficient`（注意大写 E）。检测改为先解析 XML（ElementTree），按元素名/
属性名（含命名空间、大小写变体）找推力，再回退到宽松正则：

- 支持 `ThrustCoEfficient="0.964"`、子元素 `<ThrustCoefficient>0.964</...>`、
  `Ct`/`Thrust` 简写与 `.964` 这类省略前导零的数值；
- 空值、`N/A`、纯文本仍判为「没有」；
- 确实没有推力时，预览与生成都明确写「项目无独立推力曲线文件，且 .wtg 里没识别到
  `ThrustCoefficient`（DataPoint 属性或子元素）」——这是材料缺口，不是解析失败，
  需要向资料方补含推力系数的 `.wtg`，不要静默用功率曲线代替。

**多份 `.wtg` 的推力判定按全部文件聚合**：项目常同时保留旧功率曲线（无 Ct）和新建的
功率+推力曲线。预览的「推力曲线」行与 `missing_turbine_files` 现在与生成器同口径——
任一 `.wtg` 含 `ThrustCoEfficient` 就不报缺推力；不能再只看排序第一份（2026-12-07
用户新项目实测：首份无 Ct、后一份有 Ct 时曾被误报，见调查文档 §2.1）。`.wtg` 本身
无论文件名怎么写，都是「功率+推力」容器；单独推力曲线仍应是独立文本文件。

**是否顺带生成 SML/XML？** 不需要。SML 是 Windographer 自己的工程文件，这里既不读
也不写；按塔配置 XML（`<塔>配置信息.xml`）只在**多高度时序**时作为高度权威口径使用，
单高度可读表头已由上述自动识别覆盖。新增一份派生 XML 会把「谁解析表头」变成两个
owner，反而增加错列风险。

### 7.9 总控台这几处交互（2026-12-07）

- **项目文件夹按钮**：选中并解析成功后变绿「✓ 已选择项目文件夹（点击更换）」；
  选中但解析失败变橙「⚠ 项目文件夹（解析失败，点击更换）」；未选恢复「📁 选择
  项目文件夹…」。工具栏的简版按钮同步显示「✓ 已选择（点击更换）」。
- **重新解析按钮**：成功时按钮短暂显示「✓ 解析完成：N 塔 / M 机位」（约 5 秒后
  恢复），失败显示「⚠ 解析失败，见状态行」；状态行仍是最终事实，按钮反馈只是提示。
- **项目参数预览 / 详细设置**：右上角新增「🗕 最小化」「🗖 最大化」；窗口保留上次
  几何，小屏下最大化即可看全。
- **滚轮**：鼠标停在资料库列表（Listbox/Text/Treeview）上时滚的是列表本身；列表
  内容不足一屏才滚外层页面；精细触控板的小增量会被累计，不会漏半数事件到外层。
- **详细设置三个页签**（CFD / 综合 / 极风）改为整页可滚，内容再长也不会被裁掉；
  仍建议最大化后操作，减少来回滚动。
- **输出目录自动跟随项目**（2026-12-07）：选中/解析项目文件夹后，「高级选项 →
  输出目录」自动落到 `<项目文件夹>/04-WT输出`（与 `03-WT输入` 同级）。只接管
  「空值或上一次自动值」：手工填过或浏览选过的路径不会被切项目覆盖；清除项目时
  自动值一起归零。工作簿与产物目录都建在该目录下。
- **机型库选择可直接挂载**（2026-12-07）：在「可修改参数 → 机型库（直接选用）」
  选中机型+版本后，先点「✓ 应用选择（直接挂载库内机型）」。应用会立即写入
  `<项目文件夹>/project.params.json`，本次「开始全链构建」按
  `turbineSource=library` 只能**校验库内既有**机型/版本，不再按 `.wtg` 重建。
  以前只选中不点应用时，构建仍会按 `.wtg` 建型，库里已有同名机型就报
  「同名机型/功率曲线」。
- **「同密度出现 2 次」怎么读（2026-12-07 修正）**：这个报错来自**工作簿自身的
  turbine 表**，与数据库无关。turbine 页按项目里的每一份 `.wtg` 生成一行；两行
  `name`/`version-name` 相同且 `air-density` 都是 1.225，就会触发 §1.19.6 的
  「同一版本内同密度只允许一套曲线」。常见来源：项目里同时放了
  `机型_版本.wtg` 与同名 `.txt` 源表（旧包会把 txt 也当功率曲线），或两份同内容
  `.wtg`（含备份子目录）。修复后功率曲线槽只收 `.wtg`，报错也会点名
  「第 2 行 <源文件>、第 3 行 <源文件>」；按提示移走/改名多余的一份即可，
  不要去库里删机型。
- **清除选择（回到 `.wtg`）**：立即把机型名称、Cp 版本名恢复为 `.wtg` 的解析值，
  并移除 `project.params.json` 里的库内选择键——不是恢复「上次保存的覆盖值」。
- **主库写入确认（PySide6）**：有 PySide6 时「确认写入主库」改用 Qt 窗口（仍须逐字
  输入库名，Esc=取消）；PySide6 不可用或初始化异常时回退原 Tk 对话框。用户在 Qt 里
  点取消就是取消，不会回退 Tk 再问一次；会话授权语义不变。
- **「零综合首种子需要 PCM 键源」怎么读（2026-12-07）**：全链预检 `synthesis_seed_rows`
  报「同 Case 既有综合卡在库中查不到」时，如果综合行是新站首种子（`seed`，不克隆
  既有综合），写者需要从 PCM 点建卡：该站全部 mast/turbine 元素都必须有地面高程，
  且 `pcm=true`。生成工作簿时测风塔高程取 CFT信息.txt 的 `elev`，机位高程由**地形
  tif 采样**（挂载计划里 `kind=local` 的层；没有本地层时才回落到项目文件夹的 tif）。
  地形全部来自资料库条目（geodata）时，离线生成器本来读不到像元；**2026-12-07 起**，
  资料库 `[文件]` 条目（GeoData 指向 vault 里的 tif）可以在开始前确认后**只读取回**
  对应文件到 `<项目>/.elevation_refs`，按 `Files.Size`/`Files.Hash` 校验后仅用于
  采样——不写库、不写 vault、不改挂载计划（站点仍挂资料库条目）。`[在线]` OGC 流
  没有可下载文件，仍需要一份覆盖全部机位的本地 DEM（同样只用于采样）。
  采样时如果分幅与项目投影不同，**只把采样点坐标换算到分幅坐标**（不写回、不改挂载）：
  同为 CGCS2000/WGS84 基准且投影在内置参数表时自动换算（含经纬度分幅 ↔ 投影机位、
  不同 3° 带）；基准不同（如西安 1980）或投影不在参数表时跳过该分幅并写明原因，
  不猜。失败摘要现在会直接列出「资料库地形取回诊断 / 地面高程采样诊断」（分幅级
  原因与越界元素汇总），不必再去日志里翻。
  大分幅（如 1° NASADEM 为 18001×18001≈3.24 亿像元）会触发 Pillow 的
  「解压炸弹」上限（默认约 1.79 亿像元即报错），打开或解码时报
  `could be decompression bomb DOS`。该分幅已在只读取回时按
  `Files.Size`/`Files.Hash` 校验，属可信输入：采样按 TIFF strip/tile **窗口读取**，
  只解码覆盖采样点的条带/瓦片（未压缩直接按行 seek，压缩格式只 zlib 解压命中块，
  块缓存上限 8），**不整幅解码**；暂不支持的压缩（如 LZW/PackBits）或布局（多样本/
  BigTIFF）才静默回退 Pillow 整幅解码，回退时在 `Image.open` + 解码 **全程**临时
  放开上限（Pillow 12 会在 load 时再查一次），结束后恢复——两条路径都不整幅转
  float64。采样口径与 MUP 自身一致（REA 逆向 2026-12-07）：
  以像元中心为基准做四邻像元**双线性插值**（不是最近邻）；四角任一为 NoData
  （数据集自带 NoData、NaN/inf、或 MUP 硬编码的 `-32767`）时不插值，回退到中心
  像元值；中心像元本身 NoData 时该分幅视为无值，交给下一层分幅/最终缺值诊断。
  若仍因内存不足失败，诊断会明确写「解码内存
  不足」并建议提供覆盖采样点的小范围分幅。
  地形 tif 自身声明为经纬度（如 EPSG:4326）时，它**不是工程投影**：工程投影
  按站点坐标的带号前缀取 CGCS2000 平面 GK（如 4528），采样时只把机位/测风塔
  坐标换算到该分幅的经纬度；地形行登记仍按 tif 自身 GeoKeys。工程投影若被
  经纬度 EPSG 顶替，site 步会被拒「EPSG:4326 不在内置模板族」。
  解决顺序：① 允许只读取回（`[文件]`，看失败摘要里的采样诊断）；② 提供本地 DEM
  仅作采样；③ 补齐 CFT信息.txt 的测风塔高程；④ 勾选「跳过综合分析」先完成其余环节。
  阻断文案会点名每个元素缺什么（`pcm 未开` / `缺地面高程`）。不要靠改库/手动造
  高程绕过——PCM 点会按地面高程+相对高度写库。

### 7.10 专家工具箱：功率曲线 TXT → `.wtg`（2026-12-07）

入口：**专家模式 → 🧰 常用工具箱 → 流程编排与数据处理 → ★ 功率曲线 TXT → WTG 生成**。
底层仍是 `txt2wtg/txt2wtg_core.py`（格式 owner），界面只做文件选择、参数表单、预览与
结果反馈；服务层 `wt_txt2wtg_tool.py` 负责校验、安全落盘与写后自检，便于单测复用。

- **输入**：三列文本「风速(m/s) 功率(kW) 推力系数(Ct)」。表头、空行、注释行自动跳过；
  UTF-8/BOM/GB18030/GBK 自动识别。
- **参数**：风轮直径、额定功率(kW)、切入/切出、空气密度、轮毂高度、制造商。文件名里的
  `10MW`/`D230` 会自动预填额定功率与风轮直径，可改。切入/切出写入 `.wtg` 的启停策略。
- **预览**：默认「📋 数据表」列出全部数据点（可滚动），可切到「📈 曲线图」看双纵轴
  曲线（左轴功率、右轴推力系数 Ct；随窗口大小自适应）。同时给出数据层告警（风速
  回落、重复风速、功率超额定 5%、Ct 越界等）。**告警不阻断生成**，但应核对。
- **生成**：输出必须是 `.wtg`（无后缀自动补）；不允许覆盖输入 TXT；目标已存在时询问，
  覆盖前自动备份为 `<原名>.bak.<时间戳>`。先写同目录临时文件，再用 MUP 数据层同款
  `mup_turbine_import.parse_wtg` 自检（根节点、DataPoint、点数一致）；**自检不过不会
  覆盖原文件**，失败原因留在对话框里。
- 生成的文件每个 `DataPoint` 都带 `ThrustCoEfficient`，因此预览/Excel 会按 §7.8 认定
  「随功率曲线 .wtg 内置推力」，不需要再单独给推力曲线文件。
- 对话框支持最小化/最大化、整页滚动与内层列表滚轮；失败只改状态与提示区，不弹连续
  模态框（覆盖确认除外）。**生成成功后必弹一次「✓ 生成成功」**，列路径、点数与备份
  位置——状态栏会被后续操作覆盖，不能只靠状态栏告知完成。

### 7.11 覆盖可视化（PySide6，2026-12-07）

入口：项目参数预览 → 资料库区「🗺️ 覆盖可视化」。只读快照，不写库、不改覆盖判定。

- 渲染改用 PySide6（`wt_environment_view_qt.py`，QPainter 绘制）；PySide6 不可用时
  自动回退原 Tk 窗口，并在「未知项」写明回退原因。数据模型仍由
  `wt_environment_view.build_environment_view` 唯一 owner 提供，Qt 版不重算覆盖率。
- **默认视角聚焦计算域**，不再把超大候选分幅一起塞进视口（这是以前「每次打开都缩成
  一团」的原因）；要看全图点「全图」。
- 顶部「当前元素」下拉列出计算域、每个地形/粗糙度分幅、每个候选分幅、机位点、
  测风塔与「全部元素」。切换只高亮、不跳视角；点「当前元素适应当前窗口」才把该元素
  适配到窗口（留边距），无几何的元素给出提示、不静默跳动。双击画布回到默认视角。
- 复选框过滤、滚轮缩放（以鼠标位置为中心）、拖拽平移、图例、覆盖率与未知项面板与
  Tk 版语义一致。

### 7.12 新增界面统一 PySide6（2026-12-07）

老主界面仍是 Tk（整体迁移风险大、收益低）；**新增加的独立窗口**改为优先 PySide6，
与主控台浅色 Slate 主题对齐。没有 PySide6 的机器自动回退原 Tk 对话框，业务校验与
返回值完全一致：

- **⚡ 全链构建（高级参数）**：项目文件夹、模式、模板/工作簿、目标库、产物目录、
  vault、名字覆盖、apply/主库授权/续跑；校验逻辑与 Tk 版共用
  `_validate_and_build`（主库只读默认、副本库名检查、生产 vault 必填）。
- **文本报告**（如流程 Excel 回灌审计）：只读全文 + 「复制全文」。
- **步骤范围选择器**：起止步骤 + 替换/追加勾选模式，默认首步到末步。
- **流程链路可视化**（`🗺 流程图` / 流程编辑器）：节点卡片、动作图例、悬停高亮、
  点击打开步骤详情；有编辑链路时实时联动，只读，不改流程引擎或链路文件。
- **覆盖可视化**：见 §7.11。
- 这些窗口都是只读展示或参数收集，不改变写库/发送门禁；生产库写入仍走
  `_simple_chain_prod_prepare` 的逐字确认。

### 其他坑

| 现象 | 原因 | 处理 |
|---|---|---|
| 集群综合计算报 `Synthesis : 发生一个或多个错误` | 这是 AggregateException 外层通用文案，按顺序查：① IEC 方法/时序：`IEC_IECTurbulenceMethod=1`（每台风机算 σ）而 `Global_ComputeTemporalSynthesis=0`；② `Weibull_MethodPoints=0`（0 个拟合点，非法）；③ 库内速度网格/Weibull 是否被写回模板样例值（`0.5/0.2/55`、`3/4`，对照本库默认键）；④ 方向网格非 360°/1° | 只读核对 `WRAAnalysisParameters` 与本库 `dbo.Parameters` 默认键（§7.6/§7.7 SQL）；按序改回默认/合法值再发送。写者已在写库前拦截方法/时序（J3）与 Weibull 点数 <1 |
| 最终库里 `Wake_LargeParkComputation` 与 synthesis 值不同 | `large-park` 步挂载时强制置 1 | 看 synthesis 步自己的 `apply.sql`/写后校验，不看最终库值 |
| `real` 列读回带 `0001` 尾巴 | SQL Server 单精度表示 | 按数值语义比较 |
| 综合优先级「不落库」 | 实测 GUI/库均无优先级列 | 不提供该列 |
| MultiMeso 权重、极风忽略风向 | 库内无对应对象 / 0 行，写者无子表能力 | 未覆盖，能力缺口见 `_dispatch` 审计 |
| `export-result` 对新建站点 failed | 综合还没算完/没发送，Vault 里没有 `.wrp`（标准版式现在会自动配综合1–3 的导出行） | 勾选「发送综合计算」让综合先算完再导出；只建库不导出时勾「跳过综合」 |
| `large-park` 找不到工作区 | 多 `local_*` 工作区 | 显式给 `--mup-vault-root` |
| 站名/描述含非 ASCII | 曾因 `N'...'` 代码页出错 | 已改为 UTF-16LE hex，写后逐字回读校验 |
| 站名/工程名含 `|` 曾报 verify_failed 但行已提交 | `project`/`site` 写后校验把裸文本列选进了 `|` 分列输出通道，值里的 `|` 把一行拆成多段（P0-5 前实测 9 列读成 10 列） | P0-5 起 verify 不再取裸文本列：文本判等一律库内回 0/1（`_sql_text_eq`）；且 verify 失败会自动执行 rollback（P2-C），无需手工清理 |

## 8. 扩展方式的固定套路

新增一个 Excel 列要三处同步，缺一处就是「配置静默失效」：

1. 写者接口加 flag / spec 字段 / 校验（`mup_<module>_import.py`）——判定的 owner 在写者。
2. `mup_excel_build.py` 的 `<MODULE>_COLUMNS` 加列（类型/必填/`choices`/note）。
3. `build_argv` 把非空单元格转发成对应 flag（空 = 不传）。

4. **新列一律追加在末尾**：`*_COLUMNS` 的键序就是模板/位置型调用方的列序，插在中间会让
   既有工作簿错列。代码里 `2026-11-15` / `2026-11-16` 的注释已把这条定为约定。
5. **样例工作簿表头要跟着补**：`samples/e2e_fullchain_sample.xlsx` 的表头由
   `tests/test_chain_integrity.py` 的 `TestSampleWorkbookHeaders` 与 `SHEET_COLUMNS`
   对账，漏补必红（`SEED_ONLY_MAPPING_COLUMNS` 里那 9 列是唯一豁免，样例 xlsx 仍保留
   原形状、不含这 9 列）。

然后补测试：有值转发、空值不传、非法值 fail-closed、样例解析；再在副本库上跑一次
非默认值全链并用 SELECT 独立复核。参数语义未经 GUI 验证的，不要写成「已验证等价」。

## 9. 参考

- 模块文档字符串：`mup_excel_build.py` 顶部（链序、三条铁律、失败语义）。
- 板块就绪探针：`chain_manifest.json`、`mup_section_readiness.py`。
- 各写者：`mup_project_import.py`、`mup_site_import.py`、…、`mup_offline_export.py`。
- 综合表单取证：`99_synthesis/2026-11-09-synthesis-editor-form-inventory.md`。
- 全链回归：`tools/verify_fullchain_e2e.py`。
