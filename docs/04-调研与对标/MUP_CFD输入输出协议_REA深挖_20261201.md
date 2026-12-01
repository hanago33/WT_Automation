# MUP CFD 输入输出协议 REA 深挖（2026-12-01）

> 目标：为两个用途沉淀证据——(1) 当前 WT 自动化的完成判定与结果回收；(2) 后续仿照 MUP/WindSimPro 设计自主 CFD 软件时复刻输入/输出协议。
>
> 边界：只做静态、合法分析；不执行求解器、不绕过授权、不修改许可状态。证据来自 REA 对 `MTDCFDServices.dll` 的托管元数据/CIL 字面量，以及对 `DASSolver_1.2.3.exe` 的静态字符串检查；仓库侧对照 `mup_cfd_import.py` / `mup_completion.py` / `mup_vault_names.py`。

---

## 1. 结论摘要

MUP 的 CFD IO 不是单一文件，而是三层协议：

1. **输入准备层**：数据库/模型对象 → 参数 blob、`CFile` XML、站点/地形/场文件、计算点/映射/中尺度分区。
2. **求解器工作目录层**：原生 `DASSolver` 依赖相对目录与固定文件族（`cfile/`、`/site`、`calcul_parameter.xml`、`NSparameters.xml`、`FIELD_FILES/`、`RESULT_FILES/`、`CALCUL_log_out_*.xml`、`stopjob_`）。
3. **完成回收层**：MUP 解析 XML log，把 `mesh`/`convergence`/`message`/`convergence_step`/`status`/`start_time`/`time_passed` 回填模型输出；外部自动化则按 logout 新鲜稳定 + Vault 结果件齐套判定完成。

目前能从 REA 可靠恢复**字段名集合**和**部分写入顺序/层级**；完整 XSD、参数值语义、终止码表仍需真实成功算例或函数级反编译验证。

---

## 2. REA 取证范围

本次对 `MTDCFDServices.dll` 选择以下类型做定向读取：

- `MTD.Computation.Services.CfileXmlWriters.CfileXmlWriter`
- `MTD.Computation.Services.CfileXmlWriters.UrbanCfileXmlWriter`
- `MTD.Computation.Services.CfileXmlWriters.OldUrbanCfileXmlWriter`
- `MTD.Computation.Services.MTDXmlLogoutServices`
- `MTD.Computation.Services.MTDSurfacicMesh`
- `MTD.Computation.Services.MTDTopographicMesh`

选择结果：6 个类型全部命中；定向范围内 3 字段、48 方法、1323 调用边、274 字段访问、58 用户字符串。完整程序集此前已确认 68 types / 203 fields / 351 methods / 2576 call edges / 107 user strings。

---

## 3. CFile XML 元素词汇（已观察）

以下字符串由定向 user_strings 完整返回，属于 CFile/XML 写入器及相邻执行代码实际加载的字面量：

### 3.1 计算点与映射

- `calcul_point`
- `id`
- `label`
- `X`、`Y`、`Z`、`H`
- `mapping`
- `XMIN`、`YMIN`、`XMAX`、`YMAX`、`Step`、`Height`

### 3.2 中尺度/地表分区

- `mesozones`
- `nbMeso`
- `meso_zone`
- `codes`
- `nbpoints`
- `nbsurfaces`
- `code`
- `num`
- `nbx`、`nby`
- `typezh`
- `stepx`、`stepy`

### 3.3 点、面与网格

- `SouthWest`、`NorthWest`、`SouthEast`、`NorthEast`
- `0`
- `x`、`y`、`z`、`h`
- `points`、`nb`、`point`
- `surfaces`、`surface`
- `stepX`、`stepY`、`nbX`、`nbY`
- `computationPoints`、`computationPoint`

这些字段代表的是**词汇表**，不是完整 XSD。尤其是大小写并存的 `X/Y/Z/H` 与 `x/y/z/h` 分别出现在不同写入路径中，不能擅自统一命名。

---

## 4. UrbanCfileXmlWriter 的写入层级（按方法锚点恢复）

### 4.1 `WritePointInXml`

REA 方法锚点显示，`WritePointInXml(writer, point, label?, case, height?)` 依次写入：

1. 开始 `point` 元素（由 `WriteStartElement`-类调用进入；token 为外部 member-ref）。
2. `id`：写入从 `point` 取出的标识值（经 `ToString`/数值转换）。
3. 可选 `label`：仅当点对象提供 label 时写入。
4. `x`：写 `(point.X - caseOriginX)`；锚点明确有 `ldarg.3` + `callvirt` + `sub`。
5. `y`：写 `(point.Y - caseOriginY)`；同上。
6. `z`：写对象的 Z 值。
7. `h`：写对象的 H 值。
8. 结束元素。

含义：CFile 内的点坐标很可能是**相对 Case 中心的局部坐标**，而不是绝对坐标；`mup_cfd_import.py` 中关于 `rlat`/站点中心的反推与此方向一致，但坐标原点的完整定义仍需函数级反编译确认。

### 4.2 `WriteComputationPointInXml` / `GetComputationPointByLabel`

- `GetComputationPointByLabel` 设置显示类字段 `label`，再用 `FirstOrDefault` 风格谓词从点集合查找匹配 label 的点。
- `WriteComputationPointInXml` 先解析/定位 `computationPoint`，再委托 `WritePointInXml` 写入。

含义：`computationPoint` 是 CFile 中点集合的一个语义子集，label 是定位键之一。

### 4.3 `WritePointsSurfaceElementUrbanXml`

方法锚点显示：

1. 输入集合取索引 1 后使用 `Select` 风格委托；
2. 调用 `CreateElement`（或等价方法）创建元素；
3. 写入 `computationPoints` 容器；
4. 遍历元素，为每个元素调用 `WriteComputationPointInXml`；
5. 结束容器并回收 writer。

因此可恢复的层级片段：

```xml
<computationPoints>
  <computationPoint>
    <id>...</id>
    <label>...</label>
    <x>...</x>
    <y>...</y>
    <z>...</z>
    <h>...</h>
  </computationPoint>
</computationPoints>
```

> 这是字段级重建，不是原始 XML 样本；属性、可选节点、父容器名称及数字格式需真实文件确认。

---

## 5. CFile 写入器家族与状态字段

### 5.1 `CfileXmlWriter`

- 观察到实例字段 `isPostCFD`（bool）。
- 说明普通 CFile 写入器区分初始 CFD 与 PostCFD 场景。

### 5.2 `UrbanCfileXmlWriter`

- 观察到静态字段 `CardinalPointsLabel`，`.cctor` 创建长度为 4 的字符串数组并填入四个方向标签。
- 与用户字符串 `SouthWest` / `NorthWest` / `SouthEast` / `NorthEast` 对应。
- `IsComputationPoint` 用 `CardinalPointsLabel` 与点的 label 做相等判断，说明四个方位点是 computationPoint 的特殊类别。

### 5.3 `OldUrbanCfileXmlWriter`

- 选择命中，但本次未单独展开其方法体；推测是兼容旧 Urban 格式，不作为新宿主首选实现依据。

---

## 6. XML log 字段与回填路径（已观察）

`MTDXmlLogoutServices` 是日志结构的关键解析器：

- `ParseLogout(logFileHandle)`：`DataSet.ReadXml` 读取 log 文件，遍历 `Tables` / `Rows` / `Columns`，把 key-value 收集进 `Dictionary<string,string>`。
- `GetNewProgression(logs, dict)`：用 `FirstOrDefault` 从字典中找进度项，再 `Int32.TryParse`。
- `UpdateOutputsAndReturnProgressionLogsInfo(cfdObject, logFile, out newProgression)`：按字段字典回填输出。

定向 user_strings 明确给出日志字段：

- `mesh`
- `convergence`
- `message`
- `convergence_step`
- `status`
- `start_time`
- `time_passed`

方法锚点进一步显示：

- `mesh` → `set_Mesh`
- `convergence` → `set_Convergence`
- `message` → `set_ErrorCode`（或错误文本相关输出）
- `convergence_step` → `set_AutoConvergenceStep`
- `status` → `Enum.Parse` 后写入状态字段
- `start_time`、`time_passed` → 经 `Split(' ')` 后进入 `FillOutputsAfterComputation`

日志时间格式字面量：`{0:00}:{1:00}:{2:00}.{3:00}`，说明时长/时间字符串是 HH:MM:SS.cc 风格。

---

## 7. 原生求解器可见的工作目录文件族

对 `DASSolver_1.2.3.exe` 的静态字符串检查显示：

### 7.1 参数与输入

- `../BIN/calcul_parameter.xml`
- `../BIN/NSparameters.xml`
- `../DATA/licence.txt`
- `../DATA/users.xml`
- `../INFORMATION/INPUTS/cd.txt`
- `../INFORMATION/INPUTS/enut.txt`
- `../INFORMATION/INPUTS/vin.txt`
- `../INFORMATION/INPUTS/x.txt`
- `../INFORMATION/INPUTS/xyz.txt`
- `../FIELD_FILES/`
- `cfile/`、`/cfile`、`/site`、`/surfacic_mesh`
- `_CFile.xml`、`cfile site_name="`、`site_name`

### 7.2 网格与过程文件

- `../BIN/write_mesh`
- `../BIN/write_surfacic_mesh`
- `../BIN/write_input_cells`
- `generatefieldinitializationfile`
- `MESH_EXISTE` / `MESHSYMEXISTE` / `WRITE_MESH` / `WRITE_SURFACIC_MESH`

### 7.3 日志、结果与停止

- `F../BIN/CALCUL_log_out_`
- `<log_out type="PROGRESS">`、`WARNING`、`ERROR`、`END`
- `../RESULT_FILES/`
- `..\BIN\stopjob_`、`del ..\BIN\stopjob_`、`STOPJOB_`
- `Error.log`、`_RFile.txt`

这些字符串与仓库中已固化的命名规则互证：

- `mup_vault_names.LOGOUT_PREFIX = "calcul_log_out_"`
- `mup_vault_names.RESULT_DIR = "RESULT_FILES"`
- `mup_vault_names.BIN_DIR = "BIN"`
- `mup_completion.SOLVER_IMAGE_PREFIX = "DASSolver_"`

---

## 8. Vault 侧结果件命名协议（仓库既有取证）

`mup_vault_names.py` 已固化 9 类 CFD 结果族，每个成功 CFD 对象金样恰有 9 行：

| File discriminator | kind | 扩展名 |
|---|---|---|
| `MTDFileCFDResultConvergence` | `convergence` | `.cvg` |
| `MTDFileCFDResultField` | `field` | `.bin` |
| `MTDFileCFDResultInputField` | `inputfield` | `.bin` |
| `MTDFileCFDResultDAT` | `result` | `.dat` |
| `MTDFileCFDResultMesomean` | `mesomean` | `.dat` |
| `MTDFileCFDResultShear` | `shear` | `.dat` |
| `MTDFileCFDResultMigal` | `migal` | `.txt` |
| `MTDFileCFDResultSurf` | None | `.surf` |
| `MTDFileCFDResultDR` | `dr` | `.xml` |

关键口径：真实 Vault 的结果文件名前缀是 **`Cases.Id`（Case GUID）**，不是 CFD 数字计数器；数字计数器只用于 `BIN\CALCUL_log_out_<n>.xml`。三套 id 空间互不相通：

- DB 归因：`CFDResultFiles` / `Files` 按 CFD 行 GUID；
- 磁盘归因：结果文件按 Case GUID 前缀；
- logout 归因：进程内数字计数器。

取消/停止标记：`calcul_cancel_*.txt` 或 `STOPJOB_<cfdId>`。

---

## 9. 对自主 CFD 软件设计的借鉴

### 9.1 可复刻的协议骨架

```text
Case/站点输入
  → 参数对象（序列化快照）
  → 局部坐标计算点/面/映射/中尺度分区
  → CFile XML
  → 固定工作目录（BIN / INFORMATION/INPUTS / FIELD_FILES / RESULT_FILES）
  → 求解器启动
  → XML log（PROGRESS/WARNING/ERROR/END + 字段字典）
  → 输出文件族
```

这套骨架与供应商实现解耦后可作为自主 CFD 软件的“外壳协议”；核心求解器是否沿用、如何合法授权，是独立问题。

### 9.2 自主实现时应显式定义而 MUP 当前靠隐含约定的点

- 坐标原点与单位（CFile 的 x/y 是否相对 Case 中心、Z/H 基准）。
- label 语义与保留字（四方位标签、computationPoint 判定）。
- `mesozones` / `codes` / `nbpoints` / `nbsurfaces` 的层级与数量约束。
- log 字段枚举、类型、缺失字段默认值。
- status 枚举、错误码字典、结束判定优先级。
- 三套 id 空间的映射表与生命周期。

### 9.3 对当前自动化的直接改进建议

- 完成判定继续以 logout 新鲜/稳定 + 结果家族齐套为准，不强依赖 solver 进程。
- 解析 logout 时至少提取本文第 6 节 7 个字段，作为进度与失败诊断源。
- 结果文件名匹配必须按 Case GUID 前缀，而不是数字 cfdId；数字 cfdId 只关 logout。
- 不要把创建期占位 `ExecutionStatus=0` 当作计算完成。

---

## 10. 仍未知 / 下一步

1. 完整 CFile XSD：目前只有字段名与方法级写入顺序，缺根元素、属性、可选节点和数值格式。
2. `calcul_parameter.xml` / `NSparameters.xml` 与 `Parameters_PersistedParameters` blob 的映射关系：blob 已有 40+77 键，但尚未把每个键落到求解器 XML 节点。
3. `status` 枚举与 `ErrorCode` 字典。
4. 原始成功算例的工作目录快照（CFile XML、log XML、结果文件清单）仍是最强证据。
5. 函数级反编译需要 REA Ghidra provider 恢复；当前 native self-test 权限问题未解决。

---

## 11. 证据索引

- `docs/04-调研与对标/MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md`
- `docs/04-调研与对标/本机MUP_CFD求解器与授权门禁_REA取证_20261130.md`
- `mup_cfd_import.py`
- `mup_completion.py`
- `mup_vault_names.py`

本机静态证据（相对 `<MUP安装目录>`）：

- `MTDCFDServices.dll`
- `BIN\DASSolver_1.2.3.exe`

> 维护提示：本文不记录真实许可证内容、口令或密钥；不写入本机绝对路径。
