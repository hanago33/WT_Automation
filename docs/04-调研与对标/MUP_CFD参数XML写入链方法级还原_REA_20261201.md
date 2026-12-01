# MUP CFD 参数 XML 写入链方法级还原（REA，2026-12-01）

> 目标：继续追查 117 个 `DAS_*` / `NSParameters_*` 金样参数键到 `calcul_parameter.xml` / `NSparameters.xml` 的逐节点写入规则，并确认这些 XML 到底由托管层还是原生求解器生成。  
> 边界：只读静态分析；不启动 MUP/CFD，不访问 HPC，不改授权，不绕过 HASP/Sentinel。文中不写真实安装绝对路径、GUID、口令、许可证内容或客户数据；统一写作 `<MUP安装目录>`。REA 返回的 `{{SECRET_*}}` 原样保留。  
> 重要限定：本文不把 DR XML 当输入 XML；DR 是结果侧运行参数快照，`calcul_parameter.xml` / `NSparameters.xml` 才是求解器工作目录输入契约的一部分。

---

## 1. 结论摘要

1. **托管 CFD 服务层不写 `calcul_parameter.xml` / `NSparameters.xml`。** 对 `MTDCFDServices.dll` 全量 107 个 user strings、`DASCFDServices.dll` 全量 174 个 user strings 做穷尽分页，均未出现这两个文件名，也未出现 `DAS_*` / `NSParameters_*` 参数键字面量。
2. **这两个文件名只出现在原生 `DASSolver_1.2.3.exe`。** 对 `<MUP安装目录>` 递归文件扫描显示，`calcul_parameter.xml`、`NSparameters.xml`、`CALCUL_log_out_` 字面量只在 `BIN\DASSolver_1.2.3.exe` 中出现；这说明输入参数 XML 的具体元素序列化归原生求解器，托管侧负责准备对象/键集/工作目录与调度。
3. **`DASCFDModel.dll` 是参数键字典的权威托管来源。** REA 确认 `DAS.CFD.Model.DASNSParameters.Keys` 有 83 个静态字符串字段，`DAS.CFD.Model.DASCFDParameters.Keys` 有 45 个字段；两者 user strings 覆盖完整 77 个 `NSParameters_*` 键和 40 个 `DAS_*` 键，并构造 `AllKeys` / `UserVisibleKeys` / `UserHiddenKeys`。这与 `mup_cfd_import.py` 金样 117 键高度同构。
4. **`DASDRWriter.WriteParameters` 可方法级确认 DR XML 写入链。** 该方法 459 条指令、44 个 `ldstr`，通过 `XmlWriter.WriteElementString` 写出 `site_radius` 到 `meso_data` 等 DR 叶子字段；最后遍历 `DASCFDObject.Parameters.NSParameters.Values` 字典，按 `KeyValuePair.Key` / `Value.ToString()` 写 `nsparam/*`。
5. **求解器实参模板在 `DASCFDServices.dll` 中得到旁证。** user strings 中有 `"{0}" "{1}" "{2}" "{3}" "{4}"` 与 `NO_TRACE`，与既有 argv 模板 `"<cfdId>" "0" "<grdFile>" "<procId>" "NO_TRACE"` 一致。
6. **输入 XML 逐节点映射仍不能宣称恢复。** 更强的结论是：托管层保存参数键与值，原生层按自有格式读 `calcul_parameter.xml` / `NSparameters.xml`。要完全复刻这些输入 XML，需要成功算例工作目录快照或原生函数级反编译；DR 字段对账只能支持参数回放审计。

---

## 2. 取证范围与身份

| 程序集 | SHA-256 / MVID | 用途 |
|---|---|---|
| `<MUP安装目录>\MTDCFDServices.dll` | SHA-256 `3d6a2ec7357f216aa2695cd8a2b1ea8fb88129c1303d5a2bcf586700d72209de`；MVID `c8ee8961-8bac-45c7-ae3e-6233e47b0381` | CFile/DR/logout 写入与解析链 |
| `<MUP安装目录>\DASCFDServices.dll` | SHA-256 `a06c362476edbd36092729b576d5eb75c6cdf4f037a5ba74ec71ecd13968288c`；MVID `8776e5cc-e387-495c-bbf8-6b29623eb10e` | DAS DR 写入链、错误码、结果文件模式、solver argv |
| `<MUP安装目录>\DASCFDModel.dll` | SHA-256 `29ac8ac2c7a54e089a44479b43503e49cf977b7e53b47aaffae78a0d19a8a2cf`；MVID `4bac8db2-0096-44b6-b323-5fe3335ec099` | 参数对象模型、`Keys` 键集合 |
| `<MUP安装目录>\BIN\DASSolver_1.2.3.exe` | SHA-256 `a5f6912a565de97af58a0535d58e91f75215ecaa375afaa5865665773feb222c` | 原生输入文件名与日志契约 |

REA 元数据 token 是 build-local 坐标，只有绑定对应 SHA-256 与 MVID 才有意义。

---

## 3. 全量字符串排除：托管层没有输入参数 XML 文件名

### 3.1 `MTDCFDServices.dll`

`inspect_managed_members(detail=summary)` 报告 107 个 user strings，分页 0..200 已穷尽。与 XML/参数相关的字面量只有：

```text
mesh
convergence
message
convergence_step
status
start_time
time_passed
CFileWrittingOnDisk
cfile
site_name
Fail to write CFile : 
dr
name
calcul_point / mapping / mesozones / points / surfaces / computationPoints
```

未见：

```text
calcul_parameter.xml
NSparameters.xml
DAS_*
NSParameters_*
```

结论：该程序集负责 CFile、DR 基础写入与 logout 解析，不负责 117 键到输入 XML 的序列化。

### 3.2 `DASCFDServices.dll`

全量 174 个 user strings 已穷尽。与本文相关的字面量分为三组：

1. DR 叶子字段：`site_radius`、`site_centre_x/y`、`sea_roughness`、`land_roughness`、`generatefieldinitializationfile`、`usefieldinitializationfile`、`mesomicrocouplingmode`、`initial_resolution/horizontal/vertical`、`expansion_coefficient`、`verticality_parameter`、`smooth_parameter`、`Zskymax`、`turbulence_model/type/coefficients`、`forest_model`、`Hltforest`、`rugo2h`、`meshSmooth`、`convergence_monitoring`、`mapping_monitoring`、`number_iterations`、`force_iterations_to_max`、`convergenceStep`、`file_profile`、`number_Threads`、`symesh`、`meso_height`、`meso_step`、`MesoHeight_MMC`、`SpatialWeightingRatio_MMC`、`WRFResolution_MMC`、`meso_data`、`nsparam`。
2. 错误码/资源键：`DASCFDService_Error_0000/0001/1000/1001/2003/2020/2025/ComputeError/HPC01/HPC02/NoResultAvailable` 及 `DASPostCFDBlock_Error_*`。
3. 结果与 argv：`".+_DR_\\d{4}[\\.]xml"`、`_XYGRID_{0:000}{1}.grd`、`"{0}" "{1}" "{2}" "{3}" "{4}"`、`NO_TRACE`。

同样未见 `calcul_parameter.xml` / `NSparameters.xml` / `DAS_*` / `NSParameters_*` 键字面量。

---

## 4. `DASCFDModel.dll`：117 键集合的权威托管来源

### 4.1 类型与字段计数

| 类型 | 字段数 | 方法数 | 意义 |
|---|---:|---:|---|
| `DAS.CFD.Model.DASNSParameters` | 1 | 51 | NS 参数容器，含 `Mode` backing field |
| `DASNSParameters+Keys` | 83 | 1 | NS 参数键常量集合，含 `AllKeys` / `UserVisibleKeys` / `UserHiddenKeys` |
| `DAS.CFD.Model.DASCFDParameters` | 9 | 102 | DAS 参数容器，含 `Nb_Coeffs` / `Coeff_Param_1..5` / `Symesh` / `LargeDomain` / `Profile` |
| `DASCFDParameters+Keys` | 45 | 0 | DAS 参数键常量集合 |

`Keys..cctor` 的调用边出现 `stsfld AllKeys`、`stsfld UserVisibleKeys`、`stsfld UserHiddenKeys`，说明托管层维护的是**结构化参数字典/键集合**，不是 XML 写入器。

### 4.2 user strings 与金样键同构

定向读取上述类型得到 186 个 user strings，其中包含完整：

- 77 个 `NSParameters_*` 键：含 `NSParameters_kl_*`、`NSParameters_keps_*`、`kl_` / `keps_` / `NSParameters_` 前缀字面量；
- 40 个 `DAS_*` 键：含 `DAS_ExePath`、`DAS_Stability`、`DAS_InitialResolution_Horizontal/Vertical`、`DAS_NumberThreads`、`DAS_MesoMicroCouplingMode` 等。

这与 `mup_cfd_import.py` 的 `GOLDEN_DAS_KEYS` / `GOLDEN_NS_KEYS` 一一对应，强化了金样键集合的来源可信度；但仍不等于求解器 XML 节点。

---

## 5. `DASDRWriter.WriteParameters`：DR XML 字段级写入链

`DAS.Computation.Services.Execution.DASDRWriter` 有 1 个字段 `_autoConvergenceStep` 和 2 个方法：`.ctor`、`WriteParameters(XmlWriter)`。

### 5.1 `WriteParameters` 证据

- 方法体：fat header，IL size 1589 bytes，459 条指令，44 个 `ldstr`，全部解码，无截断。
- 写入 API：`XmlWriter.WriteStartElement`、`WriteElementString`、`WriteEndElement`。
- 数据来源：`_CFDObject`（`isinst` 到 DAS CFD 对象）、`_case`、`DASCFDObject.Parameters`、`DASCFDObject.Outputs`。
- 末尾循环：`get_NSParameters()` → `get_Values()` → `GetEnumerator()` → `KeyValuePair.get_Key/get_Value` → `Object.ToString()` → `WriteElementString`，外层 `WriteStartElement("nsparam")` / `WriteEndElement()`。

### 5.2 方法级含义

```text
DASDRWriter.WriteParameters(writer)
  -> 写入站点/粗化度/耦合/分辨率/湍流/森林/收敛/迭代/线程等 DR 叶子
  -> 写 <nsparam>
       foreach kv in DASCFDObject.Parameters.NSParameters.Values
         writer.WriteElementString(kv.Key, kv.Value.ToString())
     </nsparam>
```

这解释了：

- 真实 DR XML 中 `nsparam/*` 叶子为何与金样键归一化后高度重合；
- KL/KEPS 共享字段为何在 DR 中只出现一套裸名（字典 key 被写成元素名）；
- 为什么 KEPS 专属细参数在样本 DR 中缺失：当前样本 `turbulence_model/type=KL`，字典只写当前模式相关键。

---

## 6. 输入参数 XML 契约的归属判断

递归扫描 `<MUP安装目录>` 中 `.dll`/`.exe`/`.ini`/`.config` 的结果：

| 字面量 | 出现的程序集/文件 |
|---|---|
| `calcul_parameter.xml` | `BIN\DASSolver_1.2.3.exe` |
| `NSparameters.xml` | `BIN\DASSolver_1.2.3.exe` |
| `CALCUL_log_out_` | `BIN\DASSolver_1.2.3.exe` |
| `NSParameters_nfirst` | `DASCFDModel.dll`、`PROD_default_parameters.ini` |
| `DAS_ExePath` | `PROD_default_parameters.ini` |

结论：

```text
DASCFDModel.dll             保存参数键集合/值对象
DASCFDServices.dll          写 DR、CFile、错误码、结果模式、argv
MTDCFDServices.dll          写 CFile/DR/logout 基础解析
DASSolver_1.2.3.exe         读取 calcul_parameter.xml / NSparameters.xml 并写 CALCUL_log_out_*
```

即：托管层负责“把参数对象组织好并准备作业”，原生 solver 负责“按自己的 XML 文件名和格式消费输入”。因此本文**没有恢复 117 键到 XML 节点的逐项序列化规则**，而是把缺口定位到原生求解器内部。

---

## 7. 对宿主设计的影响

1. **不要从 DR XML 反推输入 XML schema。** DR 是 `DASDRWriter.WriteParameters` 的结果侧快照；`calcul_parameter.xml` / `NSparameters.xml` 是原生 solver 读取的输入文件名。
2. **117 键应作为 ParameterSnapshot 的审计基线。** 其权威来源已由 `DASCFDModel.dll` 的 `Keys` 类确认，仓库内 `mup_cfd_import.py` 金样键可信。
3. **薄宿主仍需让 MUP 自己准备输入。** 托管层没有暴露输入 XML writer；裸调 solver 需要自己构造 solver 能接受的 `calcul_parameter.xml` / `NSparameters.xml`，缺成功样例时不应承诺。
4. **DR XML 可作为结果侧回放证据。** `DASDRWriter.WriteParameters` 明确从 `DASCFDObject.Parameters` 写 DR，因此 DR 对“参数是否按预期进入对象”有审计价值。
5. **argv 与文件协议是两条并列契约。** `"{0}" "{1}" "{2}" "{3}" "{4}"` + `NO_TRACE` 只是启动入口；工作目录 XML、GRD、CFile、FIELD_FILES、RESULT_FILES 仍是必要条件。

---

## 8. 仍未闭合的问题

1. `calcul_parameter.xml` / `NSparameters.xml` 的根节点、元素名、格式化和可选节点只能在原生 solver 内部恢复；当前 Ghidra provider 不可用。
2. 117 键到这两个 XML 的逐节点序列化规则仍缺直接证据；真实输入样例仍未发现。
3. `DASCFDModel.Keys` 的 `UserVisibleKeys` / `UserHiddenKeys` 完整分组名单尚未逐项导出；本文只确认集合构造调用边。
4. `DASDRWriter.WriteParameters` 中若干字段的取值来源只按调用边归纳，未逐指令展开所有 44 个 `ldstr` 与对应 getter 的配对；如需完整 DR schema 可继续分页分析。

---

## 9. 证据索引

- `docs/04-调研与对标/MUP_CFD本地真实DR_XML与结果文件族实测_20261201.md`
- `docs/04-调研与对标/MUP_CFD参数键到真实DR字段对账_20261201.md`
- `docs/04-调研与对标/MUP_CFD参数快照到求解器输入映射_REA深挖_20261201.md`
- `docs/04-调研与对标/MUP_CFD原生求解器入口与模块边界复核_REA_20261201.md`
- `mup_cfd_import.py`

> 维护提示：本文不记录真实许可证内容、口令、客户数据、GUID 或安装绝对路径。后续若取得真实输入样例，只记录 schema/字段路径，不写项目数据。
