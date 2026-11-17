# A5 · MUP 状态分层与自动化通道边界

> 本篇回答：**MUP 的状态到底存在哪几层、每一层的权威源是什么、"绕过 GUI 的自动化"实际是怎么拼起来的、哪些步骤靠 DB 永远做不到**。
> 读者：要新增 MUP 自动化步骤的人、要判断"这一步能不能不点 GUI"的人、排查"库写对了但流程还是失败"的人。
> 读前建议：A2（本项目的分层）、B6（MUP 业务原理映射）、C7（MUP 领域工具集）。
>
> 📏 本篇的库结构数字为 2026-11-17 对生产库 `MUPLocalDb` 的**只读**查询实测值；运行时行为引自 A9 多连接实验与 G1/G2 报告。

---

## 1. 一句话结论

**"绕过 GUI 的自动化"不是"直接改文件"，也不是"全部落到数据库"，而是按步骤在四个权威层里各取所需。**

四层是：

| 层 | 权威内容 | 权威源（唯一可信） | 本文记号 |
|---|---|---|---|
| **DB** | 结构化业务实体 + 序列化载荷 | SQL Server LocalDB 里的 `MUPLocalDb`（或其副本） | **L-DB** |
| **文件** | 地形 / 气象 / 求解输入输出等实体文件 | 数据根下的 Vault 目录（按连接块的 `<Id>` 命名） | **L-FS** |
| **配置** | 连接定义、用户偏好与凭据 | 两份 `user.config`（ProgramData + LocalAppData） | **L-CFG** |
| **进程内** | 许可、登录校验、迁移版本门 | MUP 进程 + 加密狗/许可服务 | **L-RT** |

一条判断规则贯穿全篇：**任何一步自动化，先问"这一步的权威状态在哪一层"，再决定通道；而不是先问"能不能写 DB"。**

```mermaid
graph LR
    subgraph 目标系统 MUP
        LDB["L-DB 数据库<br/>100 表 / 946 列<br/>158 外键 / 440 索引"]
        LFS["L-FS Vault 实体文件<br/>路径由连接 Id 派生"]
        LCFG["L-CFG 两份 user.config<br/>连接块 + 用户设置"]
        LRT["L-RT 进程内<br/>许可 / 登录 / 迁移门"]
    end
    subgraph 本项目自动化通道
        WDB["DB 直写<br/>mup_*_import / mup_excel_*"]
        WFS["文件系统<br/>mup_file_journal / mup_data_files"]
        WCFG["配置改写<br/>mup_switch_db"]
        WGUI["窄 GUI 通道<br/>mup_login_auto / mup_uia_steps / orca computer"]
    end
    WDB -->|读写| LDB
    WFS -->|读写| LFS
    WCFG -->|读写| LCFG
    WGUI -->|驱动| LRT
    WGUI -->|间接驱动| LFS
    LDB -.->|仅 Path + Hash 索引，无外键| LFS
    LRT -.->|登录后才建立连接| LDB
```

> 注意虚线：**L-DB 与 L-FS 之间只有"约定式引用"，没有外键**；**L-RT 是登录门的守门人**，登录前 MUP 不会打开任何 DB 会话。

---

## 2. L-DB：拿到 100 张表 ≠ 拿到全部状态

### 2.1 实测规模（生产库，只读）

| 指标 | 值 |
|---|---|
| 表 | **100** |
| 列 | **946** |
| 外键 | **158** |
| 索引（type > 0） | **440**，其中**唯一** 264 |
| `varbinary(max)` 列 | **16** |
| `dbo.Files` 行 | **245**（对应 Vault 里 251 个实体文件） |

### 2.2 外键与索引分别约束什么（最常见的误读）

| 结构 | 真正含义 | 对自动化的作用 | 不保证什么 |
|---|---|---|---|
| 158 条外键 | DB 内部引用完整性 | 决定**写入顺序**（拓扑排序）、级联删除语义 | 不表达文件引用；不表达应用层业务规则 |
| 264 条唯一索引 | DB 层身份唯一 | 防重复插入；暴露业务身份的"最小约束" | **不是应用规则的完整表达**：应用层往往更严（连接名唯一性用 `Name.ToLower()`，大小写不敏感） |
| 其余 176 条索引 | 纯性能 | 与语义无关 | — |

### 2.3 16 个 `varbinary(max)` 列：不是普通数据

`CFD.Parameters_PersistedParameters`、`Elements.PersistentComputationModel`、
`ClimatologyFrequenciesContainers.PersistedOccurrencyMatrix`、
`ClimatologyTurbulences.PersistedTurbulenceMatrix` / `PersistedTurbulenceVector`、
`WindResourceMaps.PersistedValues`、`WTTypeCurve.PersistedValues`、
`LUWTInfo.persistedCurveValue` / `persistedWindSpeedBinFrequency`、
`OPTWTLOutput.PersistedCriterionValueByIteration`、`OPTWTLWrpInfos.PersistedValues`、
`ClimatologyLidarCorrectionData.PersistedCorrectionCoefficients`、
`ClimatologyTurbulences.PersistedTurbulenceStandardDeviationMatrix`、
`ClimatologyFrequenciesContainers.PersistedPercentagesOfWindFrequencyPerDirection`、
`Files.Hash`、`__MigrationHistory.Model`。

这些是 BinaryFormatter / EF 的**字节流**。改它们必须复现原序列化（字段顺序、类型前缀、长度前缀），
不是改一个字符串就完事。已实测的例证：把 CFD 的湍流模型 `KL` 改成 `KEPS`，blob 恰好 **+2 字节**
（UTF-8 从 2 字节变 4 字节），且首段长度随之 +2 —— 这个"字节算术"既能佐证写对了，也能当作写错时的报警信号。

---

## 3. L-FS：文件不在库里，库只是索引

- `dbo.Files.Path` 是**相对路径**（形如 `RESULT_FILES\<guid>_<guid>_315`），不是绝对路径，也不指向 Vault 根。
- Vault 目录名由**连接块的 `<Id>`** 派生：`local_{UserName}_{Configuration.Id}`（另有 `tmp_{Id}` 形态）。
  ⇒ **换连接块的 Id = 换一个全新的空 Vault**（多连接实验里克隆块拿到新 Id，实测启动时并不会预建该目录，
  只有真正"用"那个连接时才会建）。
- 除 `Files` 外，多张业务表以 `*File_Id` / `FileName` / `FileExtension` 形式引用文件
  （`CFDInputFiles`、`CFDResultFiles`、`GeoData`、`DATA……` 等），全部是**字符串引用**，DB 不校验文件是否存在。
- 因此：**DB 行正确 + 文件缺失 = 该步骤失败，且失败点在运行时，不在写入时。** 写库时最好顺手核对 Vault 实体。
- ⚠️ **多 Vault 并存的真实坑（2026-11-17 实测）**：本项目工具侧的 `mup_paths.vault_root()` 在未显式指定时，
  优先级是「显式参数 → `MUP_VAULT_ROOT`/`MUP_DATA_DIR` → `<数据根>/local_*` **最新** → 默认」。
  一旦多连接带来多个 `local_*` 目录，这个「取最新」的启发式就会指到**没有业务产物的那个**——
  实测表现为 4 个读真实 Vault 的测试失败（真实 Vault 里 `ea368c7f…_synthesis_2/3/4.wrp` 都在，
  但解析器指向了另一个新建的空 Vault）。
  ⇒ **支持多连接之后，「按最新目录猜 Vault」必须改成「按当前连接块的 `<Id>` 解析」或要求显式传参**，
  否则多连接会把这类工具从"能用"变成"偶发指错"。这批测试依赖真实 Vault，**不随代码改动而稳定**，
  在并发会话共用数据根的机器上会假红。

---

## 4. L-CFG：两份 `user.config`，职责不同

| 文件 | 位置 | 管什么 | 关键事实 |
|---|---|---|---|
| **ProgramData** `user.config` | `<数据根>/user.config` | `<MUPConfiguration>` 连接块（DB/Ftp/HPC/Proxy/GeoServer 各组 settings） | 多块**被运行时支持**（实测两连接均出现在连接列表）；`Merge` 按 `Name` **替换或追加** |
| **LocalAppData** `user.config` | `<用户配置目录>/…/1.10.1.0/user.config` | `DefaultConnection`（存 **Name**）、`Login`、加密 `Password`、语言、单位、列宽等 | `DefaultConnection` 按 **Name** 匹配；登录成功时会**写入**该文件 |

要点：

1. **连接信息不落库**。`dbo.Configurations` 是按 Case 的业务配置（`Id/Name/Case_Id`），不是连接定义。
   ⇒ "多连接 / 切库"这类需求，改 DB 一点用没有，只能改 ProgramData 的 `user.config`。
2. 连接块里的 `Database` 默认值被程序写死成生产库 `MUPLocalDb`（`SetDefaultValues`），
   **新建连接必须显式改库名**，否则"新建"等于指回生产库。
3. Windows 认证（`ConnectionMode=Windows`）的连接块**不需要密码**；连接串走 `Integrated Security=True`。
   需要密码的模式才有加密 `Password`（AES 密钥是各 settings 类里硬编码的 24 字节常量，不绑定机器）。
4. 改 `user.config` 必须**字节级**处理：不要用 `xml.etree` 重写全文（会丢元素顺序与缩进，`XmlSerializer` 对顺序敏感）。
   本项目的既有做法是"按字节切片 + 只改目标块内的定值"（见 A9 报告与 `mup_switch_db.py` 的改造清单）。
5. `mup_switch_db.py` 当前**只支持单块**（`<Database>` 计数必须为 1），多块配置会被它直接 `raise`。

---

## 5. L-RT：进程内的三道门，DB 与文件都绕不过

| 门 | 机制 | 自动化含义 |
|---|---|---|
| **迁移版本门** | 登录时比较 `__MigrationHistory` **行数**与程序集内嵌数（本机 = **93**），少了判 `DatabaseBehind`，多了判 `Ahead` | 手工造库/还原副本时**必须保留 93 行**；空表或部分行会导致登录直接被拦，且没有自动补行路径 |
| **许可门** | HASP 加密狗 + 进程内许可控制器；无狗时"新建/修改/删除"类入口整体置灰 | 许可无法用任何表/行伪造；自动化只能在"有狗"前提下进行 |
| **登录/凭据门** | 冷启动**不自动登录**（即使已存 `Login` + 加密 `Password`）；登录页需要一次点击 | 后台无鼠标环境下"重启后恢复已登录态"做不到；登录成功会写 LocalAppData `user.config` |

补充实测：**登录前 MUP 不建立任何 DB 会话**（`sys.dm_exec_sessions` 里没有 `MUPLocalDb*` 上下文）。
⇒ 想用"数据库会话上下文"来证明"当前连的是哪个库"，必须在**登录之后**取样。

---

## 6. 现有自动化 → 通道映射（真实分工）

| 通道 | 代表模块 | 负责的步骤 | 为什么不能用别的通道 |
|---|---|---|---|
| **DB 直写** | `mup_cfd_import.py`、`mup_element_import.py`、`mup_mapping_import.py`、`mup_largepark_import.py`、`mup_lu_import.py`、`mup_excel_build.py` / `mup_excel_synth.py` / `mup_excel_export_p1.py` | 建站点/元素/CFD/综合的业务行与 blob | GUI 只能一行行点，慢且不可复现；外键顺序与唯一索引正好是这份地图的用处 |
| **文件/配置** | `mup_switch_db.py`、`mup_prod_config.py`、`mup_paths.py` | 切库、连接串、安装目录定位 | 连接定义只存在于 `user.config`，DB 里没有 |
| **文件系统** | `mup_file_journal.py`、`mup_data_files.py`、`mup_folder_scan.py`、`mup_assets.py` | Vault 实体文件、资产清单、日志 | DB 里只有 Path/Hash，没有内容 |
| **窄 GUI 通道** | `mup_login_auto.py`、`mup_uia_steps.py`、`control_live_detector.py`、`control_locator_probe.py`、`orca computer` | 登录、许可窗口、原生文件选择对话框、只有 UI 才有的状态 | 登录 = 进程内授权 + 加密凭据；文件对话框 = OS 原生 |
| **离线数值/文本工具** | `mup_freq_offline.py`、`mup_calcul_logout_parser.py`、`export_s7*.py` | 纯计算/解析，不碰 MUP | 与 MUP 解耦，最稳定 |

> 一句话：**DB 直写是"绕过 GUI"的主力；GUI 通道只保留在"DB/文件/配置都表达不了"的窄缝里**，
> 不是"凡是 GUI 能做的都用 GUI 录一遍"。

---

## 7. 判断规则：五问定通道

对任何一步自动化，按顺序问：

1. **这一步的权威状态在 L-DB 吗？**（站点、元素、CFD、综合、气象数据……）→ 走 DB 直写；
   写前看外键拓扑序与唯一索引，写后核对 blob 长度与业务不变量。
2. **在 L-FS 吗？**（地形 TIF、气象 CSV、求解输入输出）→ 走文件系统；同时在 DB 里维护 `Files` 行与 Hash。
3. **在 L-CFG 吗？**（换库、换连接、默认连接）→ 改 `user.config`；先备份、字节级改、重启 MUP 生效。
4. **只能由 L-RT 判定吗？**（登录、许可、迁移门、原生对话框）→ 走窄 GUI 通道；不要试图伪造。
5. **是不是应用层规则比 DB 更严？**（唯一性、`Verify()`、状态机）→ 要么走 GUI，要么按反编译结论在写入侧复现规则，
   并在报告里显式写明"这是复现，不是原件"。

### 常见误判

| 误判 | 后果 | 正确做法 |
|---|---|---|
| "表能写 ⇒ 步骤能自动化" | 库写对了，运行时仍失败（文件缺失 / 许可 / 迁移门 / 应用层规则） | 先分层定位权威源 |
| "外键会连到文件" | 找不到"文件引用约束"，误以为可以不管文件 | 文件靠 `Path`+`Hash` 约定，自己校验 |
| "索引能表达唯一性" | 大小写/归一化差异导致应用仍判重复 | 以应用层规则为准（必要时读 IL 取证） |
| "改 `<Id>` 无所谓" | 换 Id = 换空 Vault，历史文件全丢 | 克隆连接块时**保留原 Id**，除非明确要新 Vault |
| "`user.config` 用 XML 库重写更干净" | 元素顺序/缩进变化，`XmlSerializer` 静默丢字段 | 按字节切片，只改目标值 |
| "重启后应该自动登录" | 无鼠标环境下卡在登录页 | 登录页必须人工一次点击；或用工具显式登录（需真实输入通道） |

---

## 8. 反例（最能说明"四层不是一张图"）

1. **多连接**：`user.config` 里加第二个 `<MUPConfiguration>`，DB 里**零痕迹**——运行时两个连接都被加载并列出，
   但这件事与 100 张表完全无关。（A9 实测）
2. **Vault**：同一份 DB 副本，换一个连接 Id 就得到一个**空 Vault**；DB 数据一样，文件不一样。
3. **迁移门**：一个"结构完整、数据齐全"的库，只要 `__MigrationHistory` 不是 93 行，登录就进不去。
4. **许可**：无狗时库和文件都可以随便写，但 GUI 的"新建/修改/删除"整体不可用。

---

## 9. 未验证 / 边界（如实标注）

| 项 | 状态 |
|---|---|
| 多连接下"切到第二个连接并读出数据" | **未验证**（GUI 下拉项无 SelectionItem/Invoke pattern；键盘注入会触发真实登录并写 LocalAppData） |
| 用第二个连接登录时的 Vault 创建与 `MUPPopulateFiles` 路径 shim | 未验证（该连接从未被使用） |
| 2 块状态下的配置导入/导出/编辑回写行为 | 未验证 |
| `MUPConfigurationStore` 对块内元素**乱序**的容错边界 | 未验证（G2 标 NOT_ENOUGH_INFO；本实验只测了原序克隆） |
| 各 settings 类 AES 密钥的逐个可移植性 | 只抽验了 DB/Proxy/GeoServer，FTP/HPC 未验 |
| 应用层唯一性与 DB 唯一索引的**逐条**差异 | 仅已知连接名一例（`Name.ToLower()`），未做全库对照 |

---

## 10. 维护与核验

- **核验：2026-11-17 / 生产库 `MUPLocalDb` 只读查询（sys.tables / columns / foreign_keys / indexes / Files）、
  多连接运行时实验（`_dispatch/wave2026-11-16/A9_report.md`）、G1 报告（迁移门）、G2 报告（多连接与加密）、
  `mup_sql.py` / `mup_switch_db.py` / `mup_login_auto.py` / `mup_paths.py`（Vault 选择启发式）/
  `mup_offline_export.py` 源码。**
- 结构数字（100/946/158/440/264/16/245）会随版本与业务演进变化；**引用前请重跑一次只读查询**，
  并在本文更新数字与核验日期。
- 本文不记录任何本机绝对路径、密钥、令牌；路径一律用 `<数据根>` / `<用户配置目录>` / `<仓库根>` 占位。