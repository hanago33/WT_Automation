# 待办 B · WRClimatologies NRE：外网分析与内网指导（2026-11-23）

> 输入：内网 2026-11-23 交付包中的《待办B_WRClimatologies_NRE_移交外网解决_20261123》
> 《待办B_真算推进_发送链打通与WRClimatologies阻塞_20261123》
> 《待办B_seed_commit成功与零污染_20261123》《待办B_补元素方案甲_完成与零污染_20261123》。
> 口径：内网观测为【观测】；外网只读复核为【实测】；由两者推出的为【推导】；未验证为【未知】。
> 外网未连接内网库、未启动 MUP、未真发；本文的 SQL 均需内网按红线 R3 执行。

> **2026-11-23 晚内网回传：本卡点已闭环。** 作业 **59314 Final=Ok**、
> `WROutputs.ExecutionStatus=2`、ErrorCode 空；根因正是 §0 的头号候选
> （参考配置行 `87c02c43` 的 `SelectedHeight=100` 指向仅 120m 的气象）。
> 修复 = 参考换 `825BD809` + 删空元素参考链接 + 补 4 行 CPM；内网 4 组等价 SQL
> 检查通过，随后作业成功（外网 `wra_preflight` 的 8 项**未**在内网实跑）。
> 闭环证据与结果文件下载/解析见
> [《内网待办B闭环与结果文件下载解析_20261123》](内网待办B闭环与结果文件下载解析_20261123.md)。

---

## 0. 一句话

> **状态更新（2026-11-23 晚）**：本节记录的是修复前快照；内网 59314 已成功，
> 下面的分析和建议保留作为根因证据与后续排查参照。

内网已把综合 `Zhatluote_WRA_Test` 的 `ClimatologyCollection` 从 1 补到 5，但集群仍在
`MTDWRAAnalysisBlockMainCreateWRComputationPoints.CreateWRClimatologies` 抛 NRE。

**关键运行史**：59290/59310/59311 三次失败时集合里**只有参考配置 1 行**（`Clim=1`），
59313 才到 5 行。因此“缺元素级配置/CPM”**不能解释前三次失败**；四次失败的共同因子是
那行**参考配置本身**：

- 参考行 `87c02c43` 由内网种子探针 `WRASeedProbe.cs` 生成：`Element_Id=NULL`、
  `ComputationId=0`、`SelectedHeight=100.0` **盲设**、`UseTurbulence=True` **盲设**，
  指向气象 `0046dd81`（名称 `..._120m`）。
- 外网样本库不变量：36 个可读副本库共 193 个配置行（大量复制同一批对象，不是 193
  次独立配置）的 `SelectedHeight` 都精确命中其气象的 `ClimatologyHeights.Meter`；
  本机 `MUPLocalDb` 5/5 同样命中。若 `0046dd81` 没有 100m（或有 100m 但无 TI/TISD），
  【推导】`get_Item(100)` 取不到高度会返回 null，随后取 `HasTurbulence` 可能 NRE；
  该机制可解释全部四次失败，但尚未由集群栈证实。

建议顺序改为：**先验证参考行（高度/湍流）→ 再修参考形状 → 再补 CPM**。
CPM 仍是真库普遍成立、外网发送预检会拦的形状，但它是 59313 之后的**附加缺陷候选**，
不是已证根因（内网包内没有任何 CPM 计数或写入；待 Step 0 回传）。

另：59313 还叠加了一个**未决差异**——真库每座测风塔元素至少 6 行气象配置，
测试对象每塔只有 1 行（内网自报）。先修参考行；若 59313 仍 NRE，再按真实综合的
逐行明细（`ComputationId/SelectedHeight/Climatology`）补齐，不要先假设 1 行足够。

---

## 1. 内网已确认的事实（不重复展开）

- 对象：`WRAAnalysis.Id=8891298d…`、`ComputationObject_Id=f74cafff…`、Name=`Zhatluote_WRA_Test`。
- 数据计数：WRA=1、Elements=6、元素级 ClimCfg=4、链接表=5、权重区=1；`WROutputs.Exec=2`，
  ErrorCode=`Error during WRClimatologies creation: 未将对象引用设置到对象的实例。`
- `WRClimatologies creation` NRE 共四次：59290/59310/59311/59313；59313 的集合=5，
  最接近真实结构。59248 与更早一次 18:28 的失败不是这条 NRE（前者是
  `MTDWRAnalysisObject` EF Attach 重复主键，后者停在 `PrepareWRA`、未生成作业），
  不要混进“共同因子”的推理。
- IL【观测】：`CreateWRClimatologies` 遍历集合；`CreateWRClimatologyFrom(clim, SelectedHeight,
  UseTurbulence, temporal.Contains(cfg))` 是实例方法；catch 后包成
  `MeteodynException("Error during WRClimatologies creation: " + e.Message)`——错误串即由此而来。
- 气象数据侧（4 个元素级气象各 1 高度）`HasTurbulence/HasMatrix/HasTurbStd` 齐备；
  `Element=noCP` 在真实综合也成立，不是差异。
- 运行史：`wra_send_submit3/4/5.log` 均为 `Clim=1`（仅参考行），`submit6.log` 才是
  `Clim=5`；所有发送 `AllCfds=2`、`Elems=6`。
- 参考行来源：`WRASeedProbe.cs:288-290` 对参考配置只设了 `Climatology`、
  `UseTurbulence=true`、`SelectedHeight=100.0`，**从未设 `Element`/`ComputationId`**；
  此后所有 SQL 只改 4 个元素级配置，没有改过参考行。
- 参考气象 `0046dd81` 的名称是 `5470_晨风庄河港_120m`（`wra_seed_commit.log`）；
  高度集合与 100m 湍流数据在包内没有探针输出，**未知**。
- 真实综合对照 `fcadec05`（综合5）：`ClimatologyCollection.count=29`，**29 行全带
  Element**（内网《待办B_WRClimatologies_NRE_移交外网解决》§5.1）。

> 结论：NRE 的公共因子更可能是参考行（形状与高度/湍流），而不是元素气象数据缺失。
> catch 包住整个方法，NRE 也可能发生在 `temporal.Contains(cfg)` 等参考行处理处，
> 不能据此断定一定进入了 `CreateWRClimatologyFrom`。

---

## 2. 外网只读证据

### 2.1 外网写者的双金样形状【实测源码 + 双金样】

`mup_synthesis_import.py` 的 seed/clone 路径（本仓 `main`）固定写 10 张必写表，其中两张与本题直接相关：

- `WRAAnalysisComputationPointConfidenceMethod`：**每元素 × 每 `ComputationId` 一行**
  （`IsNearest=0、IsRadius=0、Zone_Id=NULL`，元素快照 Id 入 `WRAAnalysisElement_Id`）。
  零综合 seed 实测：1 塔 + 1 风机 = **12 行**（塔 1 点、风机轮毂+10 个高度）。
- `WRAAnalysisLargeParkConfiguration`：每个综合恒 1 行（金样默认值）。

参考气象的处理：

- `WRAAnalysis.ReferenceClimatology_Id` = **某座测风塔的元素级配置行**（不是单独的综合级行）；
- 每座塔 1 行配置 + 1 行链接；参考行也在链接集合里；
- 写后校验 `climato_reference_in_links` 断言“参考 Id 落在本综合链接集合内”。
- 高度不盲选：`--element-height` 的值必须落在该气象的 `ClimatologyHeights` 集合内；
  气象多高度且未显式指定时 fail-closed（《综合写者三态与多塔》§3.2、§4）。

> 注意口径：以上是**外网写者源码 + 本机真库**的不变量，不是内网实测。
> 内网包内没有任何 CPM 计数；seed 的写后核验表也没有 CPM 表。CPM 形状需 Step 0 计数确认。

### 2.2 本机 `MUPLocalDb` 只读复核（2026-11-23）【实测】

5 个真综合，逐项：

| 综合 | 链接行 | 元素级配置 | CPM 行 | LargePark | 权重区 |
|---|---|---|---|---|---|
| 综合1 | 1 | 1 | 1586 | 1 | 0 |
| 综合2 | 1 | 1 | 67 | 1 | 0 |
| 综合3 | 1 | 1 | 1586 | 1 | 0 |
| 综合4 | 1 | 1 | 67 | 1 | 0 |
| 综合5 | 1 | 1 | 67 | 1 | 0 |

全库聚合：

| 判据 | 结果 |
|---|---|
| 参考配置 `Element_Id IS NULL` 的综合数 | **0** |
| 参考配置不在链接集合的综合数 | **0** |
| 元素级配置找不到同元素同 `ComputationId` CPM 行的行数 | **0** |
| 链接配置的 `SelectedHeight` 不命中其气象 `ClimatologyHeights.Meter` 的行数 | **0（5/5 综合）** |
| 链接配置的 `Climatology_Id`/`SelectedHeight` 为空的行数 | **0（5/5 综合）** |
| `WRAAnalysisLargeParkConfiguration` 每综合行数 | **恒 1** |

另有既有取证（`docs/04-调研与对标/MUP极风忽略方向与权重区取证_20261113.md`）：

- 生产库 `WRAAnalysisComputationPointConfidenceMethod` **3375 行**【实测】，
  `Zone_Id IS NOT NULL` 0 行、`IsNearest=1` 0 行、`IsRadius=1` 0 行——基线形状就是**全 NULL/0**；
- 36 个可读库中 `WRAAnalysisWeightingZone` 与 `WRAAnalysisWeightingZoneClimatologyWeight`
  **均 0 行**【实测】。内网测试对象新增的 1 组权重区是**真库从未出现过的形状**（不是 NRE 的直接证据，
  但属于未验证变量）。
- 高度命中：36 个可读副本库共 193 个配置行（**大量复制同一批对象**，非独立样本）
  的 `SelectedHeight` 精确命中其气象的 `ClimatologyHeights.Meter`
  （`ABS(Meter-SelectedHeight)<1e-6` 同样 193/193）；`Elements.Point_HZ` 与
  `SelectedHeight` 0/193 相等（《综合写者三态与多塔》§3.1）。
  本机 `MUPLocalDb` 本次实测 5/5 命中。参考行 `0046dd81+100m` 是否命中，
  Step 0 一查即知。
- TI/TISD 一致性：写者口径「UseTurbulence 由该气象该高度是否导入 TI/TISD 决定」；
  2026-11-12 取证中「UseTurbulence=1 但无 TI/TISD」0 例（正分支无反例）。
  内网参考行 `UseTurbulence=True` 也是盲设，100m 是否有 TI/TISD **未知**。

> 口径边界：本机 5 个真综合都是**单塔单链接**（links=1），不能据此推断“真库综合都只有
> 1 行链接”。内网实测 `fcadec05` 是 29 行链接、全带 Element——**参考必须是元素级**这条
> 有两个独立来源支持（本机 + 内网），但“链接数”本身不是形状要求。

### 2.3 逐项差异

| 项 | 真库/写者形状 | 内网 8891298d | 判定 |
|---|---|---|---|
| 参考配置 | 元素级配置，且在链接集合 | `87c02c43`：`Element_Id=NULL`、`CompId=0`、Ht=100、UseTurb=True，在链接集合 | **差异 1** |
| 参考高度 | 36 库 193 行（重复对象）全部命中 `ClimatologyHeights.Meter`；本机 5/5 | 100m 是否在 `0046dd81` 高度集合里**未知**（seed 盲设） | **头号候选，Step 0 查** |
| 参考湍流 | 由气象是否导入 TI/TISD 决定；`=1 但无 TI/TISD` 样本 0 例 | `UseTurbulence=True` 盲设；100m 是否有 TI/TISD 数据**未知** | **候选，Step 0 查** |
| 链接集合 | 真库样本全为元素级（fcadec05: 29/29 带 Element） | 1 行无元素 + 4 行元素级 | **差异 1 的另一种表述** |
| CPM 计算点 | 每元素每 `ComputationId` 一行 | **包内无任何计数/写入**，最合理推断 0 行 | 待 Step 0；不能解释 `Clim=1` 的三次失败 |
| 每元素配置行数 | 真库每塔元素 **min=6 行**（29 塔 201 行；风机 134 元素 134 行） | 4 塔各 1 行 | **未决/潜在差异**；59313 的附加候选（1 行可能不够） |
| CFD 方向数 | 真库综合 1–5 每个都关联 16 个方向 | `AllCfds=2`（45/90） | 结构差异；与本方法关系【未知】 |
| 元素/风机 | 真库样本 163 元素 / 134 风机 | 6 元素 / 0 风机 | 结构差异；与本方法关系【未知】 |
| LargePark | 每综合 1 行 | 未见（待计数） | 差异（与本方法关系【未知】） |
| 权重区 | 36 库 0 行 | 1 区 + 1 权重（指向无元素参考行） | 非真实形状，建议本实验移除 |

### 2.4 候选排序与机制【推导，非已证根因】

**候选 A（头号）：参考行的高度/湍流盲设。**
`CreateWRClimatologyFrom` 内部按 `get_Item(SelectedHeight)` 取高度，取不到返回 null，
随后取 `HasTurbulence/HasMatrix` 就是 NRE。参考行 `SelectedHeight=100.0` 是 seed 探针盲设的，
而气象名是 `..._120m`；`UseTurbulence=True` 也是盲设。这个候选**能解释全部四次失败**，
包括集合只有 1 行的 59290/59310/59311。是否成立只取决于两件事实：`0046dd81` 有没有 100m、
100m 有没有湍流数据（Step 0 查）。

**候选 B（高）：参考行 `Element_Id=NULL`。**
形状已由 seed 代码路径与内网报告确认（`WRASeedProbe.cs` 从不设 `Element/ComputationId`）。
但 IL 摘要里传给 `CreateWRClimatologyFrom` 的参数只有
`Climatology, SelectedHeight, UseTurbulence, temporal.Contains(cfg)`，**没有 Element/ComputationId**，
所以“无元素绑定 → 拿到 null”是推导，不是 IL 观测。它的实际价值是：把参考指到元素级配置，
同时也会把高度/气象换成一个已验证匹配的组合，**顺带覆盖候选 A**。

**候选 C（未知）：缺 CPM 计算点行。**
`ComputationId` 是元素计算点的 int 键，类名也带 `CreateWRComputationPoints`，所以形状上值得补；
但内网包内没有任何 CPM 计数或写入，且 `Clim=1` 的三次失败没有元素级配置，**CPM 无法解释这三次**。
它是 59313 之后可能出现的附加缺陷，必须 Step 0 计数后才能定性。

**候选 D（未知，暂不追）：temporal 集合为 null。**
IL 里每项调用 `temporal.Contains(cfg)`；若集合为 null 会在 `Contains` 处 NRE。但宿主属性
`TemporalClimatology` 是**非 null 的空 List**（seed 日志 `Count=0`），“传 null”未证实。

**候选 E（未知，暂不追）：CFD 方向数 2 vs 真库 16。**
IL 摘要的循环不碰方向结果，关系未知；先记录为结构差异。

**候选 F（未决，针对 59313）：每塔配置行数 1 vs 真库最少 6。**
内网自报真实综合“29 塔 201 行配置（每元素 min=6），风机 134 元素 134 行”，
测试对象是 4 塔各 1 行。6 行到底是 6 个计算点还是 6 个高度，包内没有定论；
但在修完参考行后，这是 59313 仍然 NRE 的合理附加候选。

> 以上都没有直接栈；Step 0/Step 3 的结果才是判据。另：catch 包住整个方法，
> 不能据此断定 NRE 一定发生在 `CreateWRClimatologyFrom` 内部。

---

## 3. 假设排序

| # | 假设 | 置信 | 判据/备注 |
|---|---|---|---|
| H-A | 参考行 `SelectedHeight=100` 在 `0046dd81` 上没有对应高度（或该高度无湍流数据），而 `UseTurbulence=True` | 中高 | **能解释全部四次失败**（含 `Clim=1` 的三次）；Step 0 查高度集合 + TI/TISD |
| H-B | 参考配置是 `Element_Id=NULL` 的综合级行，且仍在链接集合 | 高（形状）/中（机制） | seed 代码路径确认形状；IL 参数里没有 Element，机制属推导；修 H-A 时顺带覆盖 |
| H-C | 缺 CPM 计算点行 | 未知，待计数 | `Clim=1` 的三次失败无法由它解释；包内无任何 CPM 证据；Step 0 一查即知 |
| H-D | temporal 集合为 null | 未知/低 | 宿主属性是非 null 空 List；无证据 |
| H-E | CFD 方向数 2 vs 真库 16 | 未知/低 | IL 循环不碰方向结果；先记录 |
| H-F | 每塔配置行数不足（真库 min=6，测试 1 行/塔） | 中/未知（针对 59313） | 真实 29 塔 201 行；6 行=多计算点或多高度未定论；先修参考行再验 |
| H-G | 缺 `WRAAnalysisLargeParkConfiguration` | 低/未知 | 真库 1:1，不在 `CreateWRClimatologies` 参数面 |
| H-H | 权重区/权重指向无元素配置 | 低/未知 | 36 库 0 行；建议移除该实验变量 |

---

## 4. 内网执行顺序（先只读，后写；全程 R3）

### Step 0：只读审计（不改库）

先跑 §5.1 的审计 SQL，回传一行计数 + 逐配置明细 + **参考行专项**（§5.1 第二段）；
同时用同一 SQL 对真实综合 `fcadec05`（综合5）跑一遍作对照。判定：

- **参考行**：`SelectedHeight`、`Climatology_Id`、`UseTurbulence` 三项实际值；
- **头号判据**：`0046dd81` 的 `ClimatologyHeights.Meter` 列表里有没有 100；
  若有 100，再看该层 TI/TISD payload 是否非空（§5.1 第三段）；
- **现状值（修复前，回传实测）**：`ref_elem_rows` 可能为 0（59313 观测 `Element_Id=NULL`）、
  `null_elem_links` 可能为 1（旧参考行无元素）、`cfg_without_cpm` 可能为 4（没有 CPM 行）、
  `bad_heights` 可能为 1（若 100 不在 `..._120m` 的高度集）、`missing_turb` 可能 ≥1
  （审计统计**全部链接配置**中 100m/其他高度无 TI/TISD 但 `UseTurbulence=1` 的行）；
  `ref_in_links` 预期 1；`cpm_rows` 预期 0。
- **修复后目标值**（Step 1/2 复核时用）：`ref_elem_rows=1`、`ref_in_links=1`、
  `null_elem_links=0`、`bad_heights=0`、`null_clim=0`、`missing_turb=0`；
  `cfg_without_cpm=0` 仅在执行 §5.3 后成立；`cpm_rows` = distinct（元素, `ComputationId`）
  组合数（本测试 4）。
- `largepark_rows` 真库为 1；
- `wz_rows` / `wzw_rows` 真库样本为 0；
- `cpm_zone_rows`（CPM 的 `Zone_Id` 指向本综合权重区的行数）应为 **0**；
  若 >0，先记录这些 CPM 的 Id 清单，Step 1 删权重区前必须先备份/删除它们（FK）；
- **对照 `fcadec05`**：把同一 SQL 的 `@wra` 换成它的综合 Id，回传逐配置明细——
  特别是每塔 6 行的 `ComputationId / SelectedHeight / Climatology_Id` 组合。
  这是判断“每塔 1 行够不够”的唯一依据（H-F）。

> 判定顺序：先看参考行高度/湍流（H-A），再看参考形状（H-B），最后看 CPM（H-C）。
> 若 H-A 成立，后面两条只是修好之后要过的闸门，不是本次 NRE 的根因。

### Step 1：修参考配置形状（写库，需批准）

用 §5.2 的脚本：

1. `ReferenceClimatology_Id` 改为元素级配置 `825BD809…`（W2512960/140m，CompId=12，
   气象 `0526f88a`）。这一步同时把参考高度从盲设的 100 换成该元素已验证匹配的 140，
   **若 H-A 成立，这里一并消除**；
2. 从链接集合删除无元素参考行 `87c02c43`（配置行可留，先不删）；
3. 复核新参考行：`SelectedHeight=140` 必须命中 `0526f88a` 的 `ClimatologyHeights.Meter`；
   脚本 0b 会把**所有链接配置**中“无 TI/TISD 却勾了湍流”的行置 0（期望行数 =
   Step 0 的 `missing_turb`）；
4. 移除测试权重区（行数以 Step 0 的 `wz_rows`/`wzw_rows` 为准；真库 0 行；
   也避免权重指向已出链接的 87c02c43）。
   **先查 `WRAAnalysisComputationPointConfidenceMethod` 是否有 `Zone_Id` 指向该区**；
   若有，先删这些 CPM 行再删区（FK 顺序，见 §5.2 注）。
   若业务上要保留权重区，改为把权重的 `ClimatologyConfiguration_Id` 指到 `825BD809…`。

写前 SELECT 备份、`@@ROWCOUNT` 校验、回滚 SQL 留存（§5.2 末尾）。

### Step 2：补 CPM 计算点行（写库，需批准）

用 §5.3 的脚本，为 4 座塔各补 1 行：

- `ComputationId` 取该塔配置行的 `ComputationId`（12/46/47/103）；
- `WRAAnalysisElement_Id` 取该塔的元素快照行（SQL 用 `Element_Id` join，不手抄快照 Id）；
- `IsNearest=0、IsRadius=0、Zone_Id=NULL`（真库基线形状）；
- 只给**已进链接集合**的元素级配置补；绘图元素不补（无计算点）；
- 期望 `@@ROWCOUNT = (元素, ComputationId) 配置组合数`（当前 1 行/塔 ⇒ 4）；
  `OUTPUT INSERTED.Id` 收集新 Id 供回滚。
- 若 Step 0 对照 `fcadec05` 确认每塔需要 6 行，则先按真实组合补齐配置行，
  再跑本脚本；它会按配置行数自动生成同数量的 CPM（不要写死 4）。

口径 caveat：

- `WRAAnalysisClimatologyConfiguration.ComputationId` 与 CPM 的 `ComputationId` 同域可直接
  join，这是**外网写者**的既有做法（`mup_synthesis_import.py`），不是内网实测；包内没有
  这两张表的 join 证据。
- 本脚本只补元素级 CPM；外网写者还会写表面区 CPM（`Element_Id` 为 NULL 的行）。
  本测试两个 mapping 元素 `SurfaceZone_Id=NULL`，大概率不需要；Step 0 若发现表面区行，
  另列清单再评估。
- CPM 不是前三次失败的解释（当时集合只有参考行）；它是修好参考行后要过的附加闸门。

### Step 3：NOSUBMIT → 真发

1. NOSUBMIT 诊断一次（不提交），确认 `Add` 正常、`HPCJobId=-1`、无二次 Add；
   注意：**NOSUBMIT 不会执行到 `CreateWRClimatologies`**，它只验证发送链/保存链，
   不能用它判断 NRE 是否修好；
2. 真发综合 controller；等待/判读 `WROutputs`；
3. 成功判据：ErrorCode 不再是 `WRClimatologies creation`，`ExecStatus` 进入完成态或产生合法结果族；
4. 若仍失败，先看新的 ErrorCode 是否换了位置（例如进入 `CreateWRComputationPoints` 后续段），
   再按 Step 4 定位。

### Step 4：仍 NRE 时的定位顺序

1. **A/B 湍流**：把 4 个元素级配置 `UseTurbulence=0`（备份原值）重发；Step 1 后参考行
   就是其中一行，若未做 Step 1 则连参考行一起置 0。若通过，问题在湍流分支，再逐塔恢复定位。
2. **差分复现**：用真实综合 `fcadec05` 的 elements/dirmap/surf/climatology 构造 block，
   在本机直接调 `CreateWRClimatologies`，打印 `e.ToString()`（含栈）；再把集合换成测试综合的 5 行，
   对比两次调用。真实综合能过、测试不能过 ⇒ 差异在数据，按行二分（参考行/CPM/湍流）。
3. **集群日志**：在 HPC runner 节点日志里搜 `WRClimatologies creation`，拿 runner 端完整栈
   （host 只回写 `e.Message`，栈在 runner 侧）。
4. **元素装配**：确认 `WRAAnalysisElements` 的 4 座塔快照与 `Element_Id` 一一对应；
   确认 `CreateWRComputationPoints` 之前没有别的空引用（错误串会变）。

---

## 5. SQL（内网按 R3 执行；表名以实库 INFORMATION_SCHEMA 为准）

### 5.1 只读审计

```sql
SET NOCOUNT ON;
DECLARE @wra nvarchar(256) = '8891298d-3418-480f-97c0-7841fb547209';

SELECT
  (SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration
     WHERE WRAAnalysis_Id=@wra) AS links,
  (SELECT COUNT(*) FROM dbo.WRAAnalysisClimatologyConfiguration c
     WHERE c.Id=(SELECT ReferenceClimatology_Id FROM dbo.WRAAnalysis WHERE Id=@wra)) AS ref_rows,
  (SELECT COUNT(*) FROM dbo.WRAAnalysisClimatologyConfiguration c
     WHERE c.Id=(SELECT ReferenceClimatology_Id FROM dbo.WRAAnalysis WHERE Id=@wra)
       AND c.Element_Id IS NOT NULL AND LTRIM(RTRIM(c.Element_Id))<>'') AS ref_elem_rows,
  (SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l
     WHERE l.WRAAnalysis_Id=@wra
       AND l.WRAAnalysisClimatologyConfiguration_Id=
           (SELECT ReferenceClimatology_Id FROM dbo.WRAAnalysis WHERE Id=@wra)) AS ref_in_links,
  (SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l
     JOIN dbo.WRAAnalysisClimatologyConfiguration c
       ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id
     WHERE l.WRAAnalysis_Id=@wra
       AND (c.Element_Id IS NULL OR LTRIM(RTRIM(c.Element_Id))='')) AS null_elem_links,
  (SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l
     JOIN dbo.WRAAnalysisClimatologyConfiguration c
       ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id
     WHERE l.WRAAnalysis_Id=@wra
       AND c.Element_Id IS NOT NULL AND LTRIM(RTRIM(c.Element_Id))<>''
       AND NOT EXISTS (
         SELECT 1 FROM dbo.WRAAnalysisElements e
         JOIN dbo.WRAAnalysisComputationPointConfidenceMethod m
           ON m.WRAAnalysisElement_Id=e.Id
         WHERE e.WRAAnalysis_Id=@wra AND e.Element_Id=c.Element_Id
           AND m.ComputationId=c.ComputationId)) AS cfg_without_cpm,
  (SELECT COUNT(*) FROM dbo.WRAAnalysisComputationPointConfidenceMethod m
     JOIN dbo.WRAAnalysisElements e ON e.Id=m.WRAAnalysisElement_Id
     WHERE e.WRAAnalysis_Id=@wra) AS cpm_rows,
  (SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l
     JOIN dbo.WRAAnalysisClimatologyConfiguration c
       ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id
     WHERE l.WRAAnalysis_Id=@wra AND c.Climatology_Id IS NOT NULL AND NOT EXISTS (
       SELECT 1 FROM dbo.ClimatologyHeights h
       WHERE h.Climatology_Id=c.Climatology_Id
         AND ABS(h.Meter-c.SelectedHeight)<0.000001)) AS bad_heights,
  (SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l
     JOIN dbo.WRAAnalysisClimatologyConfiguration c
       ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id
     WHERE l.WRAAnalysis_Id=@wra AND c.Climatology_Id IS NULL) AS null_clim,
  (SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l
     JOIN dbo.WRAAnalysisClimatologyConfiguration c
       ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id
     WHERE l.WRAAnalysis_Id=@wra AND c.UseTurbulence=1 AND NOT EXISTS (
       SELECT 1 FROM dbo.ClimatologyHeights h
       WHERE h.Climatology_Id=c.Climatology_Id
         AND ABS(h.Meter-c.SelectedHeight)<0.001 AND (
           EXISTS (SELECT 1 FROM dbo.ClimatologyTurbulences t
                   WHERE t.ClimatologyHeight_Id=h.Id) OR
           EXISTS (SELECT 1 FROM dbo.ClimatologyTurbulenceStandardDeviations d
                   WHERE d.ClimatologyHeight_Id=h.Id)))) AS missing_turb,
  (SELECT COUNT(*) FROM dbo.WRAAnalysisLargeParkConfiguration
     WHERE WRAAnalysis_Id=@wra) AS largepark_rows,
  (SELECT COUNT(*) FROM dbo.WRAAnalysisWeightingZone
     WHERE WRAAnalysis_Id=@wra) AS wz_rows,
  (SELECT COUNT(*) FROM dbo.WRAAnalysisWeightingZoneClimatologyWeight w
     WHERE w.Zone_Id IN (SELECT Id FROM dbo.WRAAnalysisWeightingZone
                         WHERE WRAAnalysis_Id=@wra)) AS wzw_rows,
  (SELECT COUNT(*) FROM dbo.WRAAnalysisComputationPointConfidenceMethod m
     WHERE m.Zone_Id IN (SELECT Id FROM dbo.WRAAnalysisWeightingZone
                         WHERE WRAAnalysis_Id=@wra)) AS cpm_zone_rows;

-- 逐配置明细：每行配置是否有 CPM 命中
SELECT l.WRAAnalysisClimatologyConfiguration_Id AS cfg_id,
       c.Element_Id, c.ComputationId, c.SelectedHeight, c.UseTurbulence,
       c.Climatology_Id,
       (SELECT COUNT(*) FROM dbo.WRAAnalysisElements e
        JOIN dbo.WRAAnalysisComputationPointConfidenceMethod m
          ON m.WRAAnalysisElement_Id=e.Id
        WHERE e.WRAAnalysis_Id=@wra AND e.Element_Id=c.Element_Id
          AND m.ComputationId=c.ComputationId) AS cpm_hits
FROM dbo.WRAAnalysis_ClimatologyConfiguration l
JOIN dbo.WRAAnalysisClimatologyConfiguration c
  ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id
WHERE l.WRAAnalysis_Id=@wra
ORDER BY c.Element_Id, c.ComputationId;

-- 参考行专项：实际 SelectedHeight / 气象 / UseTurbulence
SELECT CONVERT(nvarchar(36), c.Id) AS cfg_id, c.Element_Id, c.ComputationId,
       c.SelectedHeight, c.UseTurbulence,
       CONVERT(nvarchar(36), c.Climatology_Id) AS clim_id, clim.Name AS clim_name
FROM dbo.WRAAnalysis a
JOIN dbo.WRAAnalysisClimatologyConfiguration c ON c.Id=a.ReferenceClimatology_Id
LEFT JOIN dbo.Climatologies clim ON clim.Id=c.Climatology_Id
WHERE a.Id=@wra;

-- 头号判据：参考气象有哪些高度；对应层有没有 TI/TISD 数据
SELECT h.Meter,
       CASE WHEN EXISTS (SELECT 1 FROM dbo.ClimatologyTurbulences t
                          WHERE t.ClimatologyHeight_Id=h.Id
                            AND (DATALENGTH(t.PersistedTurbulenceVector)>0
                                 OR DATALENGTH(t.PersistedTurbulenceMatrix)>0))
            THEN 1 ELSE 0 END AS ti_payload,
       CASE WHEN EXISTS (SELECT 1 FROM dbo.ClimatologyTurbulenceStandardDeviations s
                          WHERE s.ClimatologyHeight_Id=h.Id
                            AND DATALENGTH(s.PersistedTurbulenceStandardDeviationMatrix)>0)
            THEN 1 ELSE 0 END AS tsd_payload
FROM dbo.ClimatologyHeights h
JOIN dbo.WRAAnalysis a ON a.Id=@wra
JOIN dbo.WRAAnalysisClimatologyConfiguration c ON c.Id=a.ReferenceClimatology_Id
WHERE h.Climatology_Id=c.Climatology_Id
ORDER BY h.Meter;

-- 若 cpm_zone_rows>0：列出这些 CPM 行，Step 1 删权重区前先备份
SELECT m.Id, m.ComputationId, m.WRAAnalysisElement_Id, m.Zone_Id
FROM dbo.WRAAnalysisComputationPointConfidenceMethod m
WHERE m.Zone_Id IN (SELECT Id FROM dbo.WRAAnalysisWeightingZone
                    WHERE WRAAnalysis_Id=@wra);
```

### 5.2 修参考配置 + 移除测试权重区

```sql
SET NOCOUNT ON; SET XACT_ABORT ON;
BEGIN TRAN;
DECLARE @wra    nvarchar(256)='8891298d-3418-480f-97c0-7841fb547209';
DECLARE @newref nvarchar(256)='825BD809-33DB-43DF-9D0A-E803BED9AAE5'; -- W2512960/140, CompId=12
DECLARE @oldref nvarchar(256)='87c02c43-613f-4fc3-9feb-306049e4859a'; -- Element_Id=NULL 的综合级行
DECLARE @cpm_zone_expected int = 0;  -- 填 Step 0 的 cpm_zone_rows 实测值
DECLARE @wz_expected       int = 0;  -- 填 Step 0 的 wz_rows 实测值
DECLARE @wzw_expected      int = 0;  -- 填 Step 0 的 wzw_rows 实测值
DECLARE @turb_expected     int = 0;  -- 填 Step 0 的 missing_turb 实测值

-- 写前备份（每段结果集都另存；回滚模板要用）
SELECT * FROM dbo.WRAAnalysis WHERE Id=@wra;
SELECT * FROM dbo.WRAAnalysisClimatologyConfiguration
 WHERE Id IN (SELECT WRAAnalysisClimatologyConfiguration_Id
              FROM dbo.WRAAnalysis_ClimatologyConfiguration WHERE WRAAnalysis_Id=@wra);
SELECT * FROM dbo.WRAAnalysis_ClimatologyConfiguration WHERE WRAAnalysis_Id=@wra;
SELECT * FROM dbo.WRAAnalysisWeightingZone WHERE WRAAnalysis_Id=@wra;
SELECT * FROM dbo.WRAAnalysisWeightingZoneClimatologyWeight
 WHERE Zone_Id IN (SELECT Id FROM dbo.WRAAnalysisWeightingZone WHERE WRAAnalysis_Id=@wra);
SELECT m.* FROM dbo.WRAAnalysisComputationPointConfidenceMethod m
 WHERE m.Zone_Id IN (SELECT Id FROM dbo.WRAAnalysisWeightingZone
                     WHERE WRAAnalysis_Id=@wra);

-- 0) 前置硬门：@newref 必须同时满足
--    ①在本综合的链接集合；②Element_Id/Climatology_Id 非空；③SelectedHeight 命中气象高度。
--    任一不满足直接回滚，避免“改错 Id 也 UPDATE+COMMIT”。
IF NOT EXISTS (
  SELECT 1
  FROM dbo.WRAAnalysis_ClimatologyConfiguration l
  JOIN dbo.WRAAnalysisClimatologyConfiguration c
    ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id
  WHERE l.WRAAnalysis_Id=@wra
    AND c.Id=@newref
    AND c.Element_Id IS NOT NULL AND LTRIM(RTRIM(c.Element_Id))<>''
    AND c.Climatology_Id IS NOT NULL
    AND EXISTS (SELECT 1 FROM dbo.ClimatologyHeights h
                WHERE h.Climatology_Id=c.Climatology_Id
                  AND ABS(h.Meter-c.SelectedHeight)<0.000001))
BEGIN ROLLBACK; THROW 51010,'newref 不是本综合的元素级链接配置或高度不命中',1; END

-- 0b) 所有链接配置里“勾了湍流但该高度没有 TI/TISD”的行，按写者口径关湍流
--     （期望行数 = Step 0 的 missing_turb）
UPDATE c SET UseTurbulence=0
FROM dbo.WRAAnalysisClimatologyConfiguration c
JOIN dbo.WRAAnalysis_ClimatologyConfiguration l
  ON l.WRAAnalysisClimatologyConfiguration_Id=c.Id
WHERE l.WRAAnalysis_Id=@wra AND c.UseTurbulence=1
  AND NOT EXISTS (
    SELECT 1 FROM dbo.ClimatologyHeights h
    WHERE h.Climatology_Id=c.Climatology_Id
      AND ABS(h.Meter-c.SelectedHeight)<0.001
      AND (EXISTS (SELECT 1 FROM dbo.ClimatologyTurbulences t
                   WHERE t.ClimatologyHeight_Id=h.Id)
        OR EXISTS (SELECT 1 FROM dbo.ClimatologyTurbulenceStandardDeviations d
                   WHERE d.ClimatologyHeight_Id=h.Id)));
IF @@ROWCOUNT<>@turb_expected
  BEGIN ROLLBACK; THROW 51017,'turbulence flag update != Step 0 missing_turb',1; END

-- 1) 参考 -> 元素级配置
UPDATE dbo.WRAAnalysis SET ReferenceClimatology_Id=@newref WHERE Id=@wra;
IF @@ROWCOUNT<>1 BEGIN ROLLBACK; THROW 51011,'ref update expected 1',1; END

-- 2) 从链接集合删除无元素参考行
DELETE FROM dbo.WRAAnalysis_ClimatologyConfiguration
 WHERE WRAAnalysis_Id=@wra AND WRAAnalysisClimatologyConfiguration_Id=@oldref;
IF @@ROWCOUNT<>1 BEGIN ROLLBACK; THROW 51012,'link delete expected 1',1; END

-- 3a) 若 Step 0 的 cpm_zone_rows>0：按备份结果集删除这些 CPM 行（FK NO_ACTION）
DELETE m FROM dbo.WRAAnalysisComputationPointConfidenceMethod m
 WHERE m.Zone_Id IN (SELECT Id FROM dbo.WRAAnalysisWeightingZone
                     WHERE WRAAnalysis_Id=@wra);
IF @@ROWCOUNT<>@cpm_zone_expected
  BEGIN ROLLBACK; THROW 51013,'CPM zone delete != Step 0 count',1; END

-- 3b) 移除测试权重区（先 Weight 后 Zone；期望值来自 Step 0；如保留见下方替代语句）
DELETE FROM dbo.WRAAnalysisWeightingZoneClimatologyWeight
 WHERE Zone_Id IN (SELECT Id FROM dbo.WRAAnalysisWeightingZone WHERE WRAAnalysis_Id=@wra);
IF @@ROWCOUNT<>@wzw_expected
  BEGIN ROLLBACK; THROW 51014,'weight delete != Step 0 count',1; END
DELETE FROM dbo.WRAAnalysisWeightingZone WHERE WRAAnalysis_Id=@wra;
IF @@ROWCOUNT<>@wz_expected
  BEGIN ROLLBACK; THROW 51015,'zone delete != Step 0 count',1; END

COMMIT;
-- 回滚模板（先把上面的备份结果集导入对应的 <备份表>；变量按 Step 0/备份行数填）：
-- SET NOCOUNT ON; SET XACT_ABORT ON;
-- BEGIN TRAN;
-- DECLARE @wra nvarchar(256)='8891298d-3418-480f-97c0-7841fb547209';
-- DECLARE @oldref nvarchar(256)='87c02c43-613f-4fc3-9feb-306049e4859a';
-- DECLARE @newref nvarchar(256)='825BD809-33DB-43DF-9D0A-E803BED9AAE5';
-- DECLARE @zone_expected   int = 0;  -- <Zone备份表> 行数
-- DECLARE @weight_expected int = 0;  -- <Weight备份表> 行数
-- DECLARE @cpm_expected    int = 0;  -- <CPM备份表> 行数
-- UPDATE dbo.WRAAnalysis SET ReferenceClimatology_Id=@oldref WHERE Id=@wra;
-- IF @@ROWCOUNT<>1 BEGIN ROLLBACK; THROW 51021,'rollback ref expected 1',1; END
-- INSERT INTO dbo.WRAAnalysis_ClimatologyConfiguration
--   (WRAAnalysis_Id, WRAAnalysisClimatologyConfiguration_Id) VALUES (@wra,@oldref);
-- IF @@ROWCOUNT<>1 BEGIN ROLLBACK; THROW 51022,'rollback link expected 1',1; END
-- 若 0b 改过 UseTurbulence：按 <Config备份表> 还原所有链接配置
-- UPDATE c SET UseTurbulence=b.UseTurbulence
-- FROM dbo.WRAAnalysisClimatologyConfiguration c
-- JOIN <Config备份表> b ON b.Id=c.Id
-- WHERE c.Id IN (SELECT WRAAnalysisClimatologyConfiguration_Id
--                FROM dbo.WRAAnalysis_ClimatologyConfiguration WHERE WRAAnalysis_Id=@wra);
-- 若 3b 删过权重区：先 Zone 后 Weight
-- INSERT INTO dbo.WRAAnalysisWeightingZone (Id, Name, WRAAnalysis_Id)
-- SELECT Id, Name, WRAAnalysis_Id FROM <Zone备份表>;
-- IF @@ROWCOUNT<>@zone_expected BEGIN ROLLBACK; THROW 51023,'rollback zone count',1; END
-- INSERT INTO dbo.WRAAnalysisWeightingZoneClimatologyWeight
--   (Id, Weight, ClimatologyConfiguration_Id, Zone_Id)
-- SELECT Id, Weight, ClimatologyConfiguration_Id, Zone_Id FROM <Weight备份表>;
-- IF @@ROWCOUNT<>@weight_expected BEGIN ROLLBACK; THROW 51024,'rollback weight count',1; END
-- 若 3a 删过 CPM：在 Zone 恢复之后重插
-- INSERT INTO dbo.WRAAnalysisComputationPointConfidenceMethod
--   (Id, ComputationId, IsNearest, Zone_Id, WRAAnalysisElement_Id, IsRadius)
-- SELECT Id, ComputationId, IsNearest, Zone_Id, WRAAnalysisElement_Id, IsRadius
-- FROM <CPM备份表>;
-- IF @@ROWCOUNT<>@cpm_expected BEGIN ROLLBACK; THROW 51025,'rollback cpm count',1; END
-- COMMIT;
```

> 若 0) 硬门失败、但确认 `@newref` 确是本综合的元素级配置、只是**没进链接集合**：
> 先插入链接行
> `INSERT INTO dbo.WRAAnalysis_ClimatologyConfiguration (WRAAnalysis_Id, WRAAnalysisClimatologyConfiguration_Id) VALUES (@wra,@newref);`
> 再重跑本批。不要为此放宽硬门——参考在链接集合里是发送预检的硬前提。

保留权重区的替代（不执行上面的 3a/3b；自带 DECLARE，可单独执行）：

```sql
SET NOCOUNT ON; SET XACT_ABORT ON;
BEGIN TRAN;
DECLARE @wra    nvarchar(256)='8891298d-3418-480f-97c0-7841fb547209';
DECLARE @newref nvarchar(256)='825BD809-33DB-43DF-9D0A-E803BED9AAE5';
DECLARE @oldref nvarchar(256)='87c02c43-613f-4fc3-9feb-306049e4859a';
-- 只统计指向 @oldref 的权重；Step 0 的 wzw_rows 若还包含指向其他配置的
-- 权重，会大于本值（两者不可混用）。
DECLARE @wzw_expected int = (
  SELECT COUNT(*) FROM dbo.WRAAnalysisWeightingZoneClimatologyWeight w
  JOIN dbo.WRAAnalysisWeightingZone z ON z.Id=w.Zone_Id
  WHERE z.WRAAnalysis_Id=@wra
    AND w.ClimatologyConfiguration_Id=@oldref);
UPDATE dbo.WRAAnalysisWeightingZoneClimatologyWeight
   SET ClimatologyConfiguration_Id=@newref
 WHERE ClimatologyConfiguration_Id=@oldref
   AND Zone_Id IN (SELECT Id FROM dbo.WRAAnalysisWeightingZone WHERE WRAAnalysis_Id=@wra);
IF @@ROWCOUNT<>@wzw_expected
  BEGIN ROLLBACK; THROW 51018,'weight rewire != Step 0 wzw_rows',1; END
COMMIT;
-- 回滚（在参考回滚之后执行，把权重指回 @oldref）：
-- UPDATE dbo.WRAAnalysisWeightingZoneClimatologyWeight
--    SET ClimatologyConfiguration_Id=@oldref
--  WHERE ClimatologyConfiguration_Id=@newref
--    AND Zone_Id IN (SELECT Id FROM dbo.WRAAnalysisWeightingZone WHERE WRAAnalysis_Id=@wra);
```

### 5.3 补 CPM 计算点行（期望 = distinct (元素, ComputationId) 组合数；当前 4）

```sql
SET NOCOUNT ON; SET XACT_ABORT ON;
BEGIN TRAN;
DECLARE @wra nvarchar(256)='8891298d-3418-480f-97c0-7841fb547209';
DECLARE @new_ids TABLE (Id nvarchar(256));

-- 写前：应看到 4 个 distinct (元素, ComputationId) 组合
SELECT DISTINCT e.Id AS snap_id, e.Element_Id, c.ComputationId
FROM dbo.WRAAnalysisElements e
JOIN dbo.WRAAnalysisClimatologyConfiguration c ON c.Element_Id=e.Element_Id
WHERE e.WRAAnalysis_Id=@wra
  AND c.Id IN (SELECT WRAAnalysisClimatologyConfiguration_Id
               FROM dbo.WRAAnalysis_ClimatologyConfiguration WHERE WRAAnalysis_Id=@wra)
  AND c.Element_Id IS NOT NULL;

INSERT INTO dbo.WRAAnalysisComputationPointConfidenceMethod
  (Id, ComputationId, IsNearest, IsRadius, Zone_Id, WRAAnalysisElement_Id)
OUTPUT INSERTED.Id INTO @new_ids (Id)
SELECT LOWER(CONVERT(nvarchar(36), NEWID())), c.ComputationId, 0, 0, NULL, e.Id
FROM dbo.WRAAnalysisElements e
JOIN dbo.WRAAnalysisClimatologyConfiguration c ON c.Element_Id=e.Element_Id
WHERE e.WRAAnalysis_Id=@wra
  AND c.Id IN (SELECT WRAAnalysisClimatologyConfiguration_Id
               FROM dbo.WRAAnalysis_ClimatologyConfiguration WHERE WRAAnalysis_Id=@wra)
  AND c.Element_Id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM dbo.WRAAnalysisComputationPointConfidenceMethod m
                  WHERE m.WRAAnalysisElement_Id=e.Id
                    AND m.ComputationId=c.ComputationId)
GROUP BY e.Id, c.ComputationId;   -- 同一元素多条配置共用 CompId 时只产 1 行

IF @@ROWCOUNT<>4 BEGIN ROLLBACK; THROW 51016,'expected 4 distinct CPM keys',1; END
SELECT * FROM @new_ids;   -- 另存，供回滚
COMMIT;
-- 回滚：
-- DELETE FROM dbo.WRAAnalysisComputationPointConfidenceMethod
--  WHERE Id IN (<上一步回传的新 Id>);
```

> 去重口径：`NOT EXISTS` 只排除**已存在**的 CPM 行，不会在本次 INSERT 内去重；
> 同一元素若有多条配置（多高度）共用同一 `ComputationId`，必须靠 `GROUP BY` 才能
> 只产 1 行。实际行数 = distinct `(元素, ComputationId)` 组合数；若当前不是 4，
> 把 `@@ROWCOUNT` 期望改成 Step 0 预检查到的组合数。

### 5.4 复核

重跑 §5.1（按下文 3a/3b 主路径执行时）。期望：

```
links=4  ref_rows=1  ref_elem_rows=1  ref_in_links=1
null_elem_links=0  cfg_without_cpm=0  bad_heights=0  null_clim=0  missing_turb=0
wz_rows=0  wzw_rows=0  cpm_zone_rows=0
```

`cpm_rows` 不以绝对 4 为判据：该列统计本综合全部 CPM 行。若 Step 0 已有旧 CPM 行，
应以「执行前后增量 = distinct (元素, ComputationId) 组合数」或 `cfg_without_cpm=0`
为主判据。`cfg_without_cpm=0` 仅在执行 §5.3 后成立；`missing_turb=0` 依赖 §5.2 的
0b 条件更新（对所有链接配置中“勾了湍流但该高度无 TI/TISD”的行置 0，期望行数 =
Step 0 的 `missing_turb`）。

> 若选择保留权重区（§5.2 的替代语句），`wz_rows`/`wzw_rows`/`cpm_zone_rows`
> 按 Step 0 实测（通常 1/1；若 `cpm_zone_rows>0` 且未执行 3a，则仍 >0），不是 0。
> 若走了“newref 未进链接集合”的补链接 workaround，`links` 为 5（不是 4）。

`largepark_rows` 真库为 1；本测试若为 0，先记录，不作为本轮 NRE 的阻塞项。

---

## 6. 外网代码改动（已落地）

`mup_send_host.wra_preflight` 新增 8 个只读检查，正好覆盖本次教训：

| 检查 | 判据 | 失败含义 |
|---|---|---|
| `synthesis_reference_config` | `ReferenceClimatology_Id` 解析到唯一配置行 | 参考行缺失/多义 |
| `synthesis_reference_element` | 参考配置 `Element_Id` 非空 | 内网 59313 形态 |
| `synthesis_reference_in_links` | 参考配置在链接集合 | 参考 Id 指到集合外 |
| `synthesis_climatology_links_element` | 链接行无 `Element_Id` 空配置 | 集合里有无法装配的行 |
| `synthesis_climatology_cpm` | 每个元素级配置有同元素同 CompId 的 CPM 行 | 内网 H-C 形态 |
| `synthesis_climatology_climatology_id` | 每个链接配置有 `Climatology_Id` | 配置无法解析高度 |
| `synthesis_height_matches_climatology` | `SelectedHeight` 精确命中（1e-6）其气象 `ClimatologyHeights.Meter` | 内网参考行盲设 100m（H-A 高度半边） |
| `synthesis_turbulence_data` | `UseTurbulence=1` 时该高度有 TI/TISD 行 | 内网参考行盲设 True（H-A 湍流半边） |

测试：`tests/test_mup_send_host.py` 新增 7 例（参考行无元素/不在链接、链接无元素、
配置缺 CPM、缺 `Climatology_Id`、高度不命中、`UseTurbulence=1` 无 TI/TISD）；
发送/等待 focused 套件 **165 passed, 45 subtests passed**。

写者边界：`mup_synthesis_import.py` 的 seed 已校验高度成员（1e-6）与显式
`UseTurbulence=1` 的 TI/TISD 硬门；clone 的 `--height` 只做非负校验、**不校验**
是否命中克隆源高度集合（本次未改，靠发送预检兜住；`--use-turbulence 1` 在 clone
仍有 TI/TISD 硬门）。内网 `WRASeedProbe.cs` 是探针，不是写者，盲设 100m/True
的修法应在内网探针里改为“从 `ClimatologyHeights` 选高度 + 按 TI/TISD 决定 UseTurbulence”。

---

## 7. 未知与边界

- 外网未拿到集群端完整栈；H-A/H-B/H-C 都是**数据形状 + 写者不变量 + IL 转述**的推导，
  不是已证根因。Step 0/Step 3 的结果才是判据。
- 外网本机没有 MUP 程序集（本次已检索常见安装路径，未找到），因此没有新的 IL/反编译结论；
  IL 结论均来自内网 `IlDumpWRClim/IlDumpWRFrom/IlDumpBlockCtor`。
- `0046dd81` 是否有 100m、该层是否有 TI/TISD，**包内无输出**；这是 Step 0 的头号判据。
  `DiagWTurb.cs` 的 id 列表**包含** 0046dd81 并遍历所有高度打印 `HasTurbulence`，
  只是输出未保留；真正排除 0046dd81 的是 `DiagWTurb2/DiagWStab/DiagWRepro`（只测了别的气象）。
- CPM 计数未知：包内唯一 CPM SQL 是 clone 模板（从源综合拷贝），seed/补元素/SQL 都没有写 CPM；
  最合理推断是 0 行，需 Step 0 确认。
- 真库“每塔 min=6 行配置”**未决**：内网观测是 6 个不同 `ComputationId`，
  外网推测可能是多高度；两种解释包内没有定论。这是 59313 的附加候选（H-F），
  Step 0 对照 `fcadec05` 的逐行明细后才能定性。
- temporal 为 null、CFD 方向 2 vs 16、`LargePark` 缺失、权重区，均与本方法的关系【未知】，
  不在本轮阻塞判据里。
- 写者 clone 的 `--height` 只做非负校验，不校验是否命中克隆源的高度集合；参数写错时
  要到发送预检才被拦下。是否让 clone 也做 1e-6 成员校验，留待内网 Step 0 结果确认后
  再决定（本轮不加代码）。
- Step 1/2 的写操作仅针对测试综合 `8891298d`；不得触碰 `fcadec05` 或其他项目。

---

## 8. 红线

- 主库 `MUPDB` 是生产库；Step 1/2 写前必须业务方批准，SELECT 备份 + 回滚 SQL + `@@ROWCOUNT` 校验。
- 只改测试综合/测试 case；`fcadec05` 只读对照，不写。
- 不手工拼 `WRAWTType`/风机曲线；不跨 case 复制；不在 `verdict` 不明时发送。
- 真发前先 NOSUBMIT；失败先停下，不连续消耗集群算力。
