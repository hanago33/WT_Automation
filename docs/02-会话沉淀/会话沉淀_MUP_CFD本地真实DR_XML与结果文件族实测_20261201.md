# 会话沉淀：MUP CFD 本地真实 DR XML 与结果文件族实测（2026-12-01）

## 背景

此前 MUP CFD REA 调查判断“本机没有真实样例”，因此输入 CFile、参数 XML、logout 与结果文件族缺少端到端样例校验。本轮任务线 G 对 `<MUP公共日志目录>` 下既有目录做只读盘点，目标是确认真实样例范围并沉淀可复用字段字典。

## 执行过程

1. 只读枚举两个 MUP 公共结果目录：分别得到 363 与 213 个文件。
2. 按扩展名与脱敏文件名模式分组，发现两组目录各有 16 组相同结果族。
3. 定位 `RESULT_FILES` 下 32 个 `*_DR_<step>.xml`，每个约 3342 bytes。
4. 用 XmlDocument 只枚举 Element 节点，得到单个 DR XML 的 89 个叶子字段路径与值形态。
5. 解析一个 `.cvg`，确认 JSON `version=2` + `iterations` 结构；只读查看 `.grd`/`.surf`/`.wrp` 前若干字节以识别二进制形态。
6. 全文检索确认未见 `cfile`、`calcul_parameter`、`nsparameter`、`calcul_log_out`、`logout`、`stopjob` 文件名模式。
7. 将结构、字段、文件族和证据边界写入 `docs/04-调研与对标/MUP_CFD本地真实DR_XML与结果文件族实测_20261201.md`。

## 新增结论

- 修正表述：不是“本机没有真实样例”，而是“没有 CFile/参数 XML/logout 样例；已有真实 DR XML 与完整结果文件族样例”。
- DR XML 根元素为 `dr`，叶子字段共 89 个：31 个顶层/非 `nsparam` 字段，58 个 `nsparam/*` 字段。
- 值形态为 72 number、9 bool、3 string、1 empty、4 pipe-array；4 个数组字段均为 `|` 分隔 10 项。
- 结果族包括 `.grd`、`.xml`、`.surf`、`.cvg`、`.Inletgrd`、`.Rouggrd`、`.bin`、`.dat`、`.txt`，对自研宿主的 `Collect()` 齐套门设计有直接价值。
- `.cvg` 是 JSON，样例含 25 条迭代记录；不能据此写死收敛迭代数。

## 影响与后续

- 下一专项应对账 DR XML 89 字段与 `mup_cfd_import.py` 的 117 金样参数键，区分直接映射、强推断与缺失。
- 总体路线图中“仍未闭合：真实成功算例工作目录快照”应改写为“已发现 DR XML/结果族，但 CFile/logout/参数 XML 仍未发现”。
- 自研 CFD 宿主的结果清单应记录 `case_id`、`step`、`artifact_type`、`file_size`、`mtime`、`sha256`、`parser_kind`，不记录真实 GUID/客户数据。

## 边界

- 未启动 MUP/CFD，未访问 HPC，未修改授权，未绕过 HASP/Sentinel。
- 未改动 README、其它文档或代码，未提交 git。
- 文档中没有真实绝对路径、GUID、客户项目名、站点名、许可证内容或口令。
