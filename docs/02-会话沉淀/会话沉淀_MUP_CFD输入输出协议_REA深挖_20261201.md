# 会话沉淀：MUP CFD 输入输出协议 REA 深挖（2026-12-01）

## 背景

作为“当前 WT 自动化借鉴 + 后续自主 CFD 软件设计”双目标的并行取证线 B，重点恢复 MUP CFD 的输入/输出协议与工作目录契约。

## 过程

1. 阅读 `MUP_CFD宿主化与求解器CLI调用可行性_REA挖掘_20261201.md` 与 `mup_cfd_import.py` / `mup_completion.py` / `mup_vault_names.py`，确认已有命名协议。
2. 用 REA 对 `MTDCFDServices.dll` 做定向 `inspect_managed_members`，选中 CFile 写入器、`MTDXmlLogoutServices`、地表/网格类：6 类型命中，48 方法、58 用户字符串、1323 调用边。
3. 从 `UrbanCfileXmlWriter.WritePointInXml` 的方法锚点恢复 `id/label/x/y/z/h` 写入顺序，其中 x/y 有“点坐标减 Case 原点”的 `sub` 指令。
4. 从 `WritePointsSurfaceElementUrbanXml` 恢复 `computationPoints/computationPoint` 层级；`CardinalPointsLabel` 与四方位标签对应。
5. 从 `MTDXmlLogoutServices` 恢复 log 字段：`mesh`、`convergence`、`message`、`convergence_step`、`status`、`start_time`、`time_passed`，并确认 `DataSet.ReadXml` 解析路径。
6. 汇总 `DASSolver` 静态字符串中的工作目录文件族，与 `mup_vault_names.py` 既有 9 类结果族互证。

## 结论

- MUP CFD IO 是三层协议：输入准备层、求解器工作目录层、完成回收层。
- CFile XML 已恢复关键字段集合和 computationPoint 写入层级；完整 XSD 仍未知。
- 日志字段集合明确，可立即用于当前自动化的进度/失败诊断增强。
- 结果文件名前缀是 Case GUID，不是数字 cfdId；数字 cfdId 只用于 logout。
- 自主 CFD 软件可复刻“对象/参数 → CFile → 工作目录 → XML log → 结果家族”的骨架，但需显式定义 MUP 隐含的坐标、枚举和 id 映射规则。

## 产出

- `docs/04-调研与对标/MUP_CFD输入输出协议_REA深挖_20261201.md`
- 本文：`docs/02-会话沉淀/会话沉淀_MUP_CFD输入输出协议_REA深挖_20261201.md`
