# 会话沉淀：MUP CFD 参数 XML 写入链方法级还原（2026-12-01）

## 背景

持续深挖 MUP CFD 输入侧契约，目标是判断 117 个参数键是否由托管层写入 `calcul_parameter.xml` / `NSparameters.xml`，以及能否据此实现裸调 solver 或自主宿主。

## 执行过程

1. 复核既有 `MUP_CFD参数快照到求解器输入映射_REA深挖_20261201.md` 与 `MUP_CFD参数键到真实DR字段对账_20261201.md`。
2. 全量扫描 `<MUP安装目录>` 中 `.dll`/`.exe`/`.ini`/`.config`，定位输入文件名与参数键字面量归属。
3. 用 REA `inspect_managed_members` 读取 `MTDCFDServices.dll` summary、types、全量 user strings，确认无 `calcul_parameter.xml` / `NSparameters.xml`。
4. 用同样方法读取 `DASCFDServices.dll` summary、types、全量 user strings，发现 DR 叶子字段、错误码资源键、结果正则与 argv 模板。
5. 读取 `DASCFDModel.dll` 的 `DASNSParameters+Keys`、`DASCFDParameters+Keys`，确认 83/45 个静态键字段与 117 金样键同构。
6. 定向读取 `DASDRWriter.WriteParameters`，确认 DR XML 字段级写入链和 `nsparam/*` 字典循环写入。
7. 新增专题报告，不修改 README、其它文档或代码。

## 关键发现

- 托管层没有 `calcul_parameter.xml` / `NSparameters.xml` 文件名；这两个文件名只在原生 `DASSolver_1.2.3.exe` 中出现。
- `DASCFDModel.dll` 是 117 参数键的权威托管来源，包含完整 `NSParameters_*` / `DAS_*` 键常量。
- `DASDRWriter.WriteParameters` 是 DR XML 的字段级写入器，末尾通过 `NSParameters.Values` 字典循环写 `nsparam/*`。
- DR XML 可用于参数回放审计，但不能当作输入 XML schema。
- 裸调 solver 仍缺 `calcul_parameter.xml` / `NSparameters.xml` 的真实元素序列化规则；该规则目前归原生求解器内部。

## 边界与后续

- 未启动 MUP/CFD，未访问 HPC，未改授权，未绕过 HASP/Sentinel。
- 未写真实路径、GUID、口令、许可证内容或客户数据。
- 后续若有成功算例工作目录或原生函数级反编译能力，应继续恢复输入 XML 的根节点、元素顺序和值格式。

## 产出

- `docs/04-调研与对标/MUP_CFD参数XML写入链方法级还原_REA_20261201.md`
