# MUP CFD 本地真实 DR XML 与结果文件族实测（2026-12-01）

> 目的：把本机已存在的真实 MUP CFD 结果样例纳入证据链，修正此前“没有真实样例”的过宽表述，并为 117 参数键到求解器输入的映射提供可核对的字段清单。
> 边界：仅对 `<MUP公共日志目录>` 下既有目录做只读盘点；不启动 MUP/CFD，不访问 HPC，不修改授权，不绕过 HASP/Sentinel；不记录真实绝对路径、GUID、项目名、站点名、许可证内容或客户数据。

---

## 1. 结论摘要

1. 本机并非完全没有真实样例：`<MUP公共日志目录>` 下发现两组本地结果目录，分别含 **363** 与 **213** 个文件；两组各有 **16 组**完整 CFD 结果文件族。
2. 真实 XML 是 `RESULT_FILES` 目录下的 `*_DR_<step>.xml`，共 **32 个**；每个约 **3342 bytes**，根元素为 `dr`，带 `name` 与 `status` 属性。
3. 单个 DR XML 经 XmlDocument Element 节点枚举得到 **89 个叶子字段路径**：31 个顶层/非 `nsparam` 字段，58 个 `nsparam/*` 字段。
4. 值形态统计：72 个 number、9 个 bool、3 个 string、1 个 empty、4 个 pipe-array。`nsparam/cmu`、`nsparam/coefcd`、`nsparam/coefcdk`、`nsparam/nutmin` 均为 `|` 分隔的 10 项数组。
5. `.cvg` 是 JSON 文本，样例以 `"version": "2"` 和 `"iterations"` 数组开头；样例解析到 25 个迭代记录。`.grd`/`.surf`/`.wrp` 为二进制，本文只描述头部形态，不写入样例内容。
6. 明确修正：本机未发现 `CFile XML`、`calcul_parameter.xml`、`NSparameters.xml`、`CALCUL_log_out_*.xml` 样例；但**已发现真实 `*_DR_*.xml` 与完整结果文件族**。此前“本机没有真实样例”应改成“没有输入/ logout 样例；已有 DR 结果与结果族样例”。
7. 结果文件命名族强烈印证既有 REA 判断：一个 case GUID 下，按 step 生成 `XYGRID` 网格、`DR` 参数快照、`surf` 面结果、`cvg` 收敛、`field/inputField`、若干 `.dat` 与综合输出文件。

---

## 2. 取证范围

| 逻辑目录 | 文件数 | 本次用途 |
|---|---:|---|
| `<MUP公共日志目录>\MUP` | 363 | 只读盘点结果族、DR XML、日志与配置备份 |
| `<MUP公共日志目录>\MUP_terrain_poc` | 213 | 交叉验证结果族一致性 |

两个逻辑目录均存在形如 `local_<user>_<guid>\RESULT_FILES` 的结果树；本文用 `<case-guid>`、`<result-guid>`、`<n>` 替代真实标识。

只读检索确认以下输入/solver/logout 文件名模式在两个目录中均为 0 命中：

```text
cfile
calcul_parameter
nsparameter
calcul_log_out
logout
stopjob
```

---

## 3. 结果文件族

两组目录各 16 组，扩展名计数高度一致：

| 扩展名/模式 | 每组数量 | 示例模式（脱敏） | 证据等级 |
|---|---:|---|---|
| `<case-guid>_XYGRID_<n>.grd` | 16 | 地形/计算网格 | 实测文件名 |
| `<case-guid>_DR_<n>.xml` | 16 | DR 参数快照 | 实测文件名 + XML 解析 |
| `<case-guid>_<result-guid>_<n>.surf` | 16 | 面结果 | 实测文件名 |
| `<case-guid>_convergence_<n>.cvg` | 16 | 收敛 JSON | 实测文件名 + JSON 解析 |
| `<case-guid>_XYGRID_<n>.Inletgrd` | 16 | 入口网格 | 实测文件名 |
| `<case-guid>_XYGRID_<n>.Rouggrd` | 16 | 粗糙度网格 | 实测文件名 |
| `<case-guid>_field_<n>.bin` / `<case-guid>_inputField_<n>.bin` | 16/16 | 场/初始场二进制 | 实测文件名 |
| `<case-guid>_result_<n>.dat` | 16 | 结果数据 | 实测文件名 |
| `<case-guid>_shear_<n>.dat` | 16 | 切变数据 | 实测文件名 |
| `<case-guid>_mesomean_<n>.dat` | 16 | 中尺度均值数据 | 实测文件名 |
| `<case-guid>_migal_<n>.txt` | 16 | MIGAL 文本 | 实测文件名 |

命名族解释（明确为推断）：

- `<case-guid>` 更像 CFD case/结果集身份，贯穿网格、DR、dat、surf、cvg；
- `<result-guid>` 出现在 `.surf`，可能是单个结果对象/后处理对象身份；
- `<n>` 是 step/编号，已有 `.cvg` 与 DR 文件名中的 step 命名可交叉印证，但具体生成时序仍需真实日志确认；
- 文件族可作为“算例已完成/结果齐套”的候选门，但不能替代 controller `FinalStatus` 与 logout `message/status` 两门。

---

## 4. DR XML 结构

根元素：`dr`，属性 `name=""`、`status="0"`（样例值脱敏后保留结构）。

叶子字段共 89 个，完整路径如下：

### 4.1 顶层与非 `nsparam` 字段（31）

```text
site_radius
site_centre_x
site_centre_y
sea_roughness
land_roughness
generatefieldinitializationfile
usefieldinitializationfile
mesomicrocouplingmode
initial_resolution/horizontal
initial_resolution/vertical
expansion_coefficient/horizontal
expansion_coefficient/vertical
verticality_parameter
smooth_parameter
Zskymax
turbulence_model/type
turbulence_model/coefficients
forest_model
Hltforest
rugo2h
meshSmooth
convergence_monitoring
mapping_monitoring
number_iterations
force_iterations_to_max
convergenceStep
number_Threads
symesh
meso_height
meso_step
meso_data
```

### 4.2 `nsparam/*` 字段（58）

```text
nsparam/nfirst
nsparam/ratiomax
nsparam/coefzdomain
nsparam/forestlow
nsparam/forestnor
nsparam/foresthigh
nsparam/rlat
nsparam/icycle
nsparam/nbgrid
nsparam/liter
nsparam/resfac
nsparam/nbprer
nsparam/relax
nsparam/igmres
nsparam/ipreco
nsparam/igsm
nsparam/icyclek
nsparam/nbgridk
nsparam/literk
nsparam/resfack
nsparam/nbrelaxk
nsparam/nbprerk
nsparam/relaxk
nsparam/igmresk
nsparam/iprecok
nsparam/igsmk
nsparam/ibndh
nsparam/convergence
nsparam/vitreg
nsparam/rugoin
nsparam/rugoavdist
nsparam/Nrugoavdist
nsparam/Nsmall
nsparam/ltforest
nsparam/seaheight
nsparam/kappa
nsparam/kout
nsparam/gcoef
nsparam/deltaH4Shear
nsparam/labelMesoRef
nsparam/lengthXMesoRef
nsparam/lengthYMesoRef
nsparam/heightMesoRef
nsparam/createMicroField
nsparam/l2smooth
nsparam/rWindow2Smooth
nsparam/nbrelax
nsparam/sigmay
nsparam/falsdt
nsparam/relin
nsparam/falsdtk
nsparam/relink
nsparam/L0
nsparam/B1
nsparam/cmu
nsparam/coefcd
nsparam/coefcdk
nsparam/nutmin
```

### 4.3 值形态

| 形态 | 数量 | 样例字段 | 说明 |
|---|---:|---|---|
| number | 72 | `site_radius`、`nsparam/nfirst`、`nsparam/rlat` | 数值文本 |
| bool | 9 | `generatefieldinitializationfile`、`meshSmooth`、`nsparam/createMicroField` | `true/false` 文本 |
| string | 3 | `mesomicrocouplingmode`、`turbulence_model/type`、`nsparam/labelMesoRef` | 枚举/标签文本 |
| empty | 1 | `turbulence_model/coefficients` | 当前样例为空元素 |
| pipe-array | 4 | `nsparam/cmu` 等 | `|` 分隔，单项 10 个 |

数组字段：

```text
nsparam/cmu      -> 10 items
nsparam/coefcd   -> 10 items
nsparam/coefcdk  -> 10 items
nsparam/nutmin   -> 10 items
```

---

## 5. 其他结果文件格式形态

### 5.1 `.cvg`

JSON 文本，开头形态：

```json
{
  "version": "2",
  "iterations": [ ... ]
}
```

样例解析得到 25 个迭代记录；迭代对象含 `iteration_number`、`run_number`、`taux`、`res_max_pre`、`res_max_post`、`res_mean_pre` 等字段（未在本表列全所有数值）。

### 5.2 二进制文件头部形态（仅识别，不写样例内容）

| 类型 | 观察到的头部形态 | 解释边界 |
|---|---|---|
| `.grd` | 开头为小端整数，其后为 IEEE-754 double 序列 | 可推断网格数值数据；不做完整格式还原 |
| `.surf` | 开头多个小端整数/浮点值 | 可推断面结果元数据+数值；字段语义未知 |
| `.wrp` | 开头字节呈现结构化记录头 | 仅记录文件族存在，不推断 schema |

---

## 6. 对宿主设计与 117 键映射的增量价值

1. DR XML 是**结果侧参数快照**，不是输入 CFile，也不是 `calcul_parameter.xml`/`NSparameters.xml`；不能把它当作已恢复的 solver 输入 schema。
2. 但它给出高价值字段字典：顶层字段与 `mup_cfd_import.py` 的 `GOLDEN_DAS_KEYS`/`GOLDEN_NS_KEYS` 可做大小写与命名归一化对账；`nsparam/*` 尤其接近 77 个 NS 参数键。
3. 成功结果族可作为自研宿主的 `Collect()` 完成门候选：在 `FinalStatus` 与 logout 通过后，要求 `*.grd`、`*_DR_*.xml`、`*.surf`、`*.cvg`、`.Inletgrd`、`.Rouggrd` 等关键文件齐套。
4. 结果侧命名族建议纳入结果清单 manifest：`case_id`、`step`、`artifact_type`、`file_size`、`mtime`、`sha256`、`parser_kind`；其中真实 GUID/项目名不进入受控文档。

---

## 7. 仍未闭合

- CFile XML、`calcul_parameter.xml`、`NSparameters.xml`、`CALCUL_log_out_*.xml` 样例仍未发现。
- DR XML 字段与 117 参数键的归一化映射不在本文展开，留给专项对账。
- `*_DR_<step>.xml` 的生成者（MUP 客户端还是 solver 后处理）未由本文证实，只能依据文件族位置 `RESULT_FILES` 归类为结果侧快照。
- `.cvg` 的 25 条迭代样例不等同于所有算例固定迭代数，不能据此写死收敛门。

---

## 8. 维护提示

本文不记录真实许可证内容、令牌、GUID、本机绝对路径、客户项目名或站点名。后续补充样例时只记录字段路径、枚举名、值形态、文件名模式与证据等级，不把客户数据写入受版本控制文档。
