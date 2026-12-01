# MUP CFD CFile XML Schema 方法级还原（REA，2026-12-01）

> 目标：为“薄宿主/编排宿主”和后续自主 CFD 软件补齐输入/输出文件契约，重点恢复 `MTDCFDServices.dll` 中 CFile/XML 写入器与 logout 解析器的方法级结构。  
> 边界：仅静态、合法分析；不启动 MUP/CFD，不访问 HPC，不改授权，不绕过 HASP/Sentinel。证据来自 REA 托管的元数据/CIL 方法锚点与 `#US` 字符串字面量，未加载或执行目标程序集。文中不记录真实客户数据、连接串、许可证内容或本机绝对路径；程序集路径统一写作 `<MUP安装目录>\MTDCFDServices.dll`。REA 返回的 `{{SECRET_*}}` 占位符原样保留，不作解释。

---

## 1. 结论摘要

1. `MTDCFDServices.dll` 中至少有三套 CFile XML 写入路径：普通 `CfileXmlWriter`、新版 Urban `UrbanCfileXmlWriter`、旧版 Urban `OldUrbanCfileXmlWriter`。它们不是同一 XSD 的简单别名，而是三种字段集合与写入组合。
2. 普通 `CfileXmlWriter` 的 `BuildAllElementsFromCase` 明确构造并串联六组元素，顺序为：计算点、映射、中尺度分区、点、面、中尺度分区索引；随后 `WriteComputationPoint(writer, case, elements)` 逐个落盘。
3. 普通写入器的 17 个 `#US` 字面量完整覆盖 `calcul_point / id / label / X / Y / Z / H / mapping / XMIN / YMIN / XMAX / YMAX / Step / Height / mesozones / nbMeso / meso_zone`。大写 `X/Y/Z/H` 与小写 `x/y/z/h` 分属不同写入器，不能擅自统一。
4. 新版 Urban 写入器的 18 个字面量覆盖 `id / label / num / x / y / z / h / points / nb / point / surfaces / surface / stepX / stepY / nbX / nbY / computationPoints / computationPoint`。它以“点集合 + 面集合 + 计算点集合”为核心。
5. 旧版 Urban 写入器只有 2 个方法，但 `WriteComputationPoint` 是一个 547 条指令的巨型方法，内联写入 `codes/nbpoints/nbsurfaces/code/num/nbx/nby/typezh/stepx/stepy`、四方位标签 `SouthWest/NorthWest/SouthEast/NorthEast`，以及点/面/计算点族。
6. 新版 Urban 的 `WritePointInXml` 与之前已有报告一致：先写可选 `label`，再写 `x/y/z/h`；其中 `x/y` 都是“点绝对坐标减 Case 原点坐标”的 `sub` 结果，说明 CFile 内坐标很可能是相对 Case 中心的局部坐标。
7. `UrbanCfileXmlWriter.IsComputationPoint` 不是按类型名判断，而是检查点 `label` 是否属于 `CardinalPointsLabel` 四方位集合；四方位点因此是特殊语义点。
8. `GetComputationPointByLabel` 通过构造一个带 `label` 的模板对象，再在集合中做 FirstOrDefault 风格比较；`WriteComputationPointInXml` 先按 label 找到点，再委托 `WritePointInXml` 写入。
9. `MTDXmlLogoutServices` 只有 4 个方法和 7 个直接 `#US` 字段：`mesh / convergence / message / convergence_step / status / start_time / time_passed`。`percent` 未作为该类型内的 `ldstr` 出现，而由 `GetNewProgression` 通过共享委托读取字典键；结合仓库既有反编译记录，仍应作为第 8 个进度字段保留。
10. `ParseLogout` 使用 `DataSet.ReadXml`；`ParseLogout` 返回 `Dictionary<string,string>`，`UpdateOutputsAndReturnProgressionLogsInfo` 把字段回填到 CFD 对象输出并写回进度。
11. `status` 字段通过 `Enum.Parse` 进入状态属性；`start_time` 与 `time_passed` 进入 `FillOutputsAfterComputation`，时间格式字面量为 `{0:00}:{1:00}:{2:00}.{3:00}`。
12. 仓库内未发现真实成功算例的 `*_CFile.xml` / `calcul_parameter.xml` / `NSparameters.xml` / `CALCUL_log_out_*.xml` 样本，因此本文是静态 schema 还原，不是实际 XML 样本确认。

---

## 2. 取证范围与证据身份

目标程序集：

| 项目 | 值 |
|---|---|
| 程序集 | `<MUP安装目录>\MTDCFDServices.dll` |
| SHA-256 | `3d6a2ec7357f216aa2695cd8a2b1ea8fb88129c1303d5a2bcf586700d72209de` |
| MVID | `c8ee8961-8bac-45c7-ae3e-6233e47b0381` |
| 元数据状态 | complete |
| 程序集规模 | 68 types / 203 fields / 351 methods / 642 member refs |

本次定向选择的类型：

- `MTD.Computation.Services.CfileXmlWriters.CfileXmlWriter`
- `MTD.Computation.Services.CfileXmlWriters.UrbanCfileXmlWriter`
- `MTD.Computation.Services.CfileXmlWriters.OldUrbanCfileXmlWriter`
- `MTD.Computation.Services.MTDXmlLogoutServices`
- `MTD.Computation.Services.MTDSurfacicMesh`
- `MTD.Computation.Services.MTDTopographicMesh`

REA 的 CIL 锚点是文件支持的方法体解码，不加载、不执行目标程序集。元数据 token 是构建期局部坐标，只在上表 SHA-256 与 MVID 下有语义；`{{SECRET_*}}` 为工具返回的原样占位符。

---

## 3. CFile 写入器家族总览

| 类型 | 方法数 | 字段数 | 调用边 | 用户字符串 | 作用判断 |
|---|---:|---:|---:|---:|---|
| `CfileXmlWriter` | 9 | 1 | 171 | 17 | 普通 CFD 路径，含 `isPostCFD` 分支；写 `calcul_point/mapping/mesozones` |
| `UrbanCfileXmlWriter` | 13 | 1 | 156 | 18 | 新版 Urban 路径；写 `points/surfaces/computationPoints` |
| `OldUrbanCfileXmlWriter` | 2 | 0 | 201 | 25 | 旧版 Urban 兼容路径；单方法内联全部复杂结构 |

三者都定义或使用了名为 `WriteComputationPoint` 的方法，但签名与行为不同：

- `CfileXmlWriter.WriteComputationPoint(writer, case, r8)`：先做类型/后处理分支选择，再调用私有 3 参数重载写点；
- `UrbanCfileXmlWriter.WriteComputationPoint(writer, case, r8)`：依次写 points 与 surfaces；
- `OldUrbanCfileXmlWriter.WriteComputationPoint(writer, case, r8)`：巨型旧格式全量写入。

因此，自研宿主若要做兼容层，应把它们建模为**格式策略**，而不是一个可随意合并的通用写入器。

---

## 4. `CfileXmlWriter`：普通 CFD 写入路径

### 4.1 `#US` 字面量全集

定向选择 `CfileXmlWriter` 后，REA 返回 17 个用户字符串，且分页已耗尽：

```text
calcul_point
id
label
X
Y
Z
H
mapping
XMIN
YMIN
XMAX
YMAX
Step
Height
mesozones
nbMeso
meso_zone
```

这些字面量对应两类结构：

- 点：`calcul_point` + `id/label/X/Y/Z/H`
- 映射：`mapping` + `XMIN/YMIN/XMAX/YMAX/Step/Height`
- 中尺度：`mesozones` + `nbMeso` + `meso_zone`

### 4.2 `BuildAllElementsFromCase` 的构造顺序

方法签名解码为：

```text
BuildAllElementsFromCase(class:101) -> class:345<class:285>
```

方法锚点显示它依次执行六次同类模式：调用一个 Case 属性获取器 → 用延迟初始化委托构建元素工厂 → 调用工厂 → 存入局部变量。最后 `newobj` 一个集合对象，并按以下顺序 `Add` 六组元素：

1. loc1
2. loc2
3. loc3
4. loc4
5. loc6
6. loc5

结合方法名和字面量，可静态还原为如下语义序列（不是原始 XML 样本）：

```text
计算点集合 → 映射集合 → 中尺度分区集合 → 点集合 → 面集合 → 中尺度分区索引集合
```

注意最后两项加入顺序是 `loc6` 后 `loc5`，说明源码中的局部变量顺序与最终写入顺序不完全一致。自研兼容实现必须以 CIL 中 `Add` 顺序为准，不能按变量声明顺序猜测。

### 4.3 重载 `WriteComputationPoint(writer, case, r8)` 的选择逻辑

第一个 `WriteComputationPoint` 重载读取实例字段 `isPostCFD`，并以三组 `ldftn/newobj/call` 延迟初始化比较委托；随后遍历集合过滤目标：

- 一组委托比较返回 `bool`，并在内部检查对象是否属于特定类型；
- 另一组委托调用对象属性后与 `isPostCFD` 做相等/不等比较；
- 找到目标后调用 3 参数私有重载写点。

结论：`isPostCFD` 不只是开关日志字段，而是**参与选取哪些计算点/对象进入 CFile**。PostCFD 与普通 CFD 在同一写入器中走不同对象集合。

### 4.4 私有 3 参数 `WriteComputationPoint`：字段写入顺序

该方法包含 7 个 `ldstr`，按方法锚点顺序可还原为：

1. `calcul_point`
2. `id`
3. `label`
4. `X`
5. `Y`
6. `Z`
7. `H`

其中 `X` 与 `Y` 前面均有 `sub`：

```text
X = point.X - case.X
Y = point.Y - case.Y
Z = point.Z
H = point.H
```

`label` 来自点对象的标签属性；`id` 来自点标识属性并经 `ToString`/数值转换写入。

### 4.5 私有 `WriteMesoZones`：字段写入顺序

`WriteMesoZones(writer, zones)` 的方法锚点显示：

1. 写 `mesozones` 容器；
2. 写 `nbMeso` = 集合数量；
3. 遍历 `meso_zone`；
4. 每个 zone 依次写：`code`、`num`、`nbx`、`nby`、`typezh`、`stepx`、`stepy`；
5. 结束容器。

其中 `stepx/stepy` 走数值转字符串路径，`typezh` 直接取属性。

### 4.6 映射结构字段写入顺序

同名 2 参数写入方法的方法锚点显示映射字段顺序为：

```text
mapping → XMIN → YMIN → XMAX → YMAX → Step → Height
```

每个字段都是先取对象属性，转成字符串，再调用 XML writer 的元素写入方法。尚未确认这些字段是元素还是属性，但 CIL 中表现为写元素方法调用，而非 `WriteAttributeString`。

---

## 5. `UrbanCfileXmlWriter`：新版 Urban 写入路径

### 5.1 `#US` 字面量全集

```text
id
label
num
x
y
z
h
points
nb
point
surfaces
surface
stepX
stepY
nbX
nbY
computationPoints
computationPoint
```

与 `CfileXmlWriter` 相比，新版 Urban 完全使用小写 `x/y/z/h`，并新增 `num/nb/stepX/stepY/nbX/nbY`。

### 5.2 方法清单

| 方法 | 作用 |
|---|---|
| `.ctor` | 默认构造 |
| `WriteComputationPoint(writer, case, r8)` | 依次写 points 与 surfaces |
| `WritePointsElementInUrbanXml(writer, case, r8)` | 写 `points/nb/point` |
| `BuildAllElementsFromCase(case)` | 构造六组元素顺序，与普通版同构 |
| `WriteSurfacesElementUrbanXml(writer, case, r8)` | 写 `surfaces/nb/surface` |
| `WritePointSurfaceElementUrbanXml(writer, points, case, r8)` | 写 `computationPoints/computationPoint` |
| `GetComputationPointByLabel(points, label)` | 按 label 定位计算点 |
| `WriteComputationPointInXml(...)` | 找点后委托写点 |
| `WritePointInXml(writer, point, label, case, r8)` | 写单点的 `id/label/x/y/z/h` |
| `IsComputationPoint(point)` | 判断 label 是否属于四方位集合 |
| `.cctor` | 构造 `CardinalPointsLabel` 四元素数组 |

### 5.3 `points` 与 `surfaces` 容器

`WritePointsElementInUrbanXml` 的锚点顺序：

1. `points`
2. `nb` = 点数量
3. 遍历点集合，对每点调用 `WritePointInXml(writer, point, null, case, origin)`

`WriteSurfacesElementUrbanXml` 的锚点顺序：

1. `surfaces`
2. `nb` = 面数量
3. 遍历面集合，对每个面写入 `surface` 及其网格参数。

其中出现 `stepX/stepY/nbX/nbY` 字面量，说明新版 Urban 用大驼峰命名，而旧版 Urban 用 `stepx/stepy/nbx/nby` 全小写。

### 5.4 `computationPoints` 的筛选语义

`WritePointSurfaceElementUrbanXml`：

1. 从输入集合取第一个元素后用 `Select` 风格委托；
2. 写 `computationPoints` 容器；
3. 遍历元素，对每个元素写 `computationPoint`；
4. 调用 `WriteComputationPointInXml(writer, point, label, case, origin)`。

`IsComputationPoint` 的关键路径是：

```text
CardinalPointsLabel.Contains(point.Label) == false
```

也就是说，新版 Urban 把四方位点排除在普通 computation point 之外。四方位标签来自 `.cctor` 中长度为 4 的字符串数组，结合字面量应为：

```text
SouthWest / NorthWest / SouthEast / NorthEast
```

### 5.5 `WritePointInXml` 的字段顺序

方法锚点显示：

1. 写 `point` 元素（由调用方或方法开头创建）；
2. `id` = 点标识；
3. 若 label 非空，写 `label`；
4. `x` = point.X - caseOrigin.X；
5. `y` = point.Y - caseOrigin.Y；
6. `z` = point.Z；
7. `h` = point.H；
8. 结束元素。

这与基线报告一致，但本次进一步确认了 `label` 的写入是条件分支，而不是所有点必有。

---

## 6. `OldUrbanCfileXmlWriter`：旧版 Urban 兼容路径

### 6.1 方法规模

| 方法 | IL 大小 | 指令数 | 异常区 | 说明 |
|---|---:|---:|---:|---|
| `WriteComputationPoint` | 1874 | 547 | 5 | 单方法内联全部旧格式写入 |
| `.ctor` | 7 | 3 | 0 | 默认构造 |

### 6.2 `#US` 字面量全集

```text
calcul_point
label
X
Y
Z
H
codes
nbpoints
nbsurfaces
code
num
nbx
nby
typezh
stepx
stepy
SouthWest
NorthWest
SouthEast
NorthEast
0
x
y
z
h
```

### 6.3 写入顺序片段

巨型方法的前段依次写：

1. `codes`
2. `nbpoints` = Case 点数
3. `nbsurfaces` = Case 面数
4. 遍历 code 集合：
   - `code`
   - `num`（带自增计数器）
   - `nbx`
   - `nby`
   - `typezh`
   - `stepx`
   - `stepy`
5. 四方位点分别写：
   - `SouthWest` / `NorthWest` / `SouthEast` / `NorthEast`
   - 每个写 `X/Y/Z/H`
6. 后续遍历计算点集合，写 `calcul_point`：
   - `code = 0`
   - `label`
   - `x/y/z/h`
7. 再遍历点集合，过滤四方位 label 后写 `calcul_point`。

### 6.4 与新版 Urban 的兼容差异

| 维度 | 新版 Urban | 旧版 Urban |
|---|---|---|
| 方法组织 | 多方法分层 | 单方法内联 |
| 点坐标命名 | `x/y/z/h` | 四方位点用 `X/Y/Z/H`，普通点用 `x/y/z/h` |
| 中尺度字段 | 不出现 `codes/nbpoints/nbsurfaces` | 明确写这些字段 |
| 网格字段 | `stepX/stepY/nbX/nbY` | `stepx/stepy/nbx/nby` |
| label 过滤 | `IsComputationPoint` 用 `CardinalPointsLabel` | 多次直接比较四方位静态字段 |

结论：旧版不是新版的子集，而是字段命名和层级都不同的兼容格式。自研宿主不要试图只写一种 Urban XML 就同时满足两者。

---

## 7. `MTDXmlLogoutServices`：进度日志解析

### 7.1 方法清单

| 方法 | 签名摘要 | 作用 |
|---|---|---|
| `GetNewProgressionAndReturnLogsInfo` | `(logs, file, out int) -> Dictionary<string,string>` | 解析 log 并计算进度 |
| `UpdateOutputsAndReturnProgressionLogsInfo` | `(cfdObject, logs, file, out int) -> Dictionary<string,string>` | 解析后回填输出并计算进度 |
| `GetNewProgression` | `(logs, dict) -> int` | 从字典解析进度百分比 |
| `ParseLogout` | `(file) -> Dictionary<string,string>` | `DataSet.ReadXml` 读取 log |

### 7.2 字段全集与回填路径

本次选择 `MTDXmlLogoutServices` 得到 7 个直接 `#US` 字段：

```text
mesh
convergence
message
convergence_step
status
start_time
time_passed
```

方法锚点显示 `UpdateOutputsAndReturnProgressionLogsInfo` 的回填顺序：

1. `mesh` → CFD 对象 Mesh 属性；
2. `convergence` → Convergence 属性；
3. `message` → ErrorCode/消息相关属性；
4. `convergence_step` → AutoConvergenceStep 属性；
5. `status` → `Enum.Parse` 后写入状态属性；
6. `start_time` / `time_passed` → `FillOutputsAfterComputation`；
7. `percent` → `GetNewProgression` 解析为 int。

`percent` 未作为该类型的 `ldstr` 出现；仓库已有反编译结论记录它由 `GetNewProgression` 以 `Int32.TryParse(dict["percent"])` 读取。因此本文把它标为“间接观察/历史反编译确认”，而非本次 REA `#US` 直接字面量。

### 7.3 默认值与类型转换

方法锚点显示：

- `status`：若字典不含键，走 `ldc.i4.0/box` 路径；含键时走 `Enum.Parse`，再 `unbox.any`；
- `start_time`：字段存在时按空格切分并取第 0 段，再进入时间处理；
- `time_passed`：字段存在时按空格切分并取第 1 段；缺失时走静态默认字段；
- 时间显示格式字面量为 `{0:00}:{1:00}:{2:00}.{3:00}`，即 HH:MM:SS.cc 风格。

### 7.4 `PROGRESS/WARNING/ERROR/END` 与字段关系

本轮 REA 只恢复了字段字典与回填路径，没有恢复求解器 XML log 的类型枚举到字段出现规则的完整映射。结合既有 DASSolver 静态字符串，已知日志中存在：

```text
<log_out type="PROGRESS">
WARNING
ERROR
END
```

但没有证据证明某个 type 必然携带哪些字段。自主实现时应把 `type` 当作独立事件维度，把 8 个字段当作可选字典，不要硬编码“某 type 必有某字段”。

---

## 8. 对自主 CFD 宿主设计的落地建议

### 8.1 文件格式策略化

建议定义三种显式格式：

```text
CFileClassic       → calcul_point/mapping/mesozones
CFileUrbanV2       → points/surfaces/computationPoints
CFileUrbanLegacy   → codes/nbpoints/nbsurfaces + 四方位点 + 混合大小写坐标
```

宿主不得根据“看起来像 Urban”自动猜测；应由 Case 类型或配置显式选择。

### 8.2 坐标转换必须可测试

普通版与新版 Urban 都有“点绝对坐标减 Case 原点”的 `sub` 指令。建议在自研宿主的 writer 中显式暴露：

```text
local_x = point.X - case.OriginX
local_y = point.Y - case.OriginY
local_z = point.Z
local_h = point.H
```

并为 `Case.OriginX/OriginY` 来源、单位、四舍五入策略建立单元测试，避免静默坐标偏差。

### 8.3 计算点筛选不要只看类型

新版 Urban 的计算点判断依赖 `label` 是否在四方位集合；旧版也直接比较四方位静态字段。建议把四方位标签建模为保留 label，并禁止用户自定义同名 label。

### 8.4 logout 解析采用宽松字典 + 严格完成门

解析层应接受 8 个字段的任意子集，并把缺失字段置为 `None`；完成判定不能只看 `percent == 100`，仍应使用 MUP 控制器终态 + logout 新鲜度 + 结果文件家族三重门。

### 8.5 未确认项清单

- 完整 XSD：本次只恢复字段集合、父容器与写入顺序；根元素名、属性 vs 元素、可选节点和数字格式仍缺真实样本确认。
- `calcul_parameter.xml` / `NSparameters.xml` 与 40 `DAS_*` + 77 `NSParameters_*` 键的逐项映射未在本次恢复。
- `status` 枚举值到具体业务状态的映射、错误码字典未恢复。
- 日志 `type` 与字段出现规则未恢复。
- 真实成功算例工作目录样本未在本仓库发现。

---

## 9. 证据索引

- REA `inspect_managed_members` / `inspect_analysis_view`：`<MUP安装目录>\MTDCFDServices.dll`，SHA-256 `3d6a2ec7357f216aa2695cd8a2b1ea8fb88129c1303d5a2bcf586700d72209de`。
- `docs/04-调研与对标/MUP_CFD输入输出协议_REA深挖_20261201.md`
- `docs/04-调研与对标/MUP原生对标_20261126/05_链外写者与数据资产_逆向对标与优化规划.md`
- `mup_calcul_logout_parser.py`
- `mup_completion.py`

> 维护提示：本文不记录真实许可证内容、令牌或本机绝对路径；不要在未来补充样例时把客户项目名、站点名、绝对路径写入受版本控制文档。
