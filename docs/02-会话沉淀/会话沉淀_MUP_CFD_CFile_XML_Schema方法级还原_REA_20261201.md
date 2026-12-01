# 会话沉淀：MUP CFD CFile XML Schema 方法级还原（REA，2026-12-01）

## 1. 本轮目标

继续服务两个目标：

1. 当前 WT 自动化借鉴 MUP 的完成门、进度和结果回收协议；
2. 后续仿照 MUP/WindSimPro 设计自主 CFD 软件或薄宿主，复用其输入/输出契约思想。

本轮聚焦任务线 B：把已有 `MUP_CFD输入输出协议_REA深挖` 中“只有字段词汇和少量层级”的 CFile/XML 证据推进到方法级还原。

## 2. 执行路径

1. 复核工作区为 worktree：`git rev-parse --git-dir` 指向 `.git/worktrees/...`。
2. 通过既有文档定位 `<MUP安装目录>\MTDCFDServices.dll`，验证文件长度 96,256 字节、SHA-256 `3d6a2ec7357f216aa2695cd8a2b1ea8fb88129c1303d5a2bcf586700d72209de`，与既有取证一致。
3. 用 REA `inspect_managed_members` 分别选择 `CfileXmlWriter`、`UrbanCfileXmlWriter`、`OldUrbanCfileXmlWriter`、`MTDXmlLogoutServices`、`MTDSurfacicMesh`、`MTDTopographicMesh`。
4. 用 `inspect_analysis_view` 的 `managed-members/methods` 与 `managed-members/user_strings` 小页读取，不一次拉整表。
5. 从方法锚点恢复写入顺序、条件分支、坐标减法、label 过滤与 log 字段回填。
6. 只读搜索仓库内真实 XML 样例：`*_CFile.xml`、`calcul_parameter.xml`、`NSparameters.xml`、`CALCUL_log_out_*.xml`、`calcul_log_out_*.xml`，结果均未发现。
7. 新增报告并更新 `docs/README.md` 索引。

## 3. 关键发现

- `CfileXmlWriter` 是普通 CFD 路径，`isPostCFD` 参与选择进入 CFile 的对象集合，不只是布尔标记。
- 普通路径的 `BuildAllElementsFromCase` 以六组元素构造写入顺序，最后 `Add` 顺序为 loc1、loc2、loc3、loc4、loc6、loc5，不能按变量声明顺序猜 XML。
- 普通路径字段全集：`calcul_point/id/label/X/Y/Z/H/mapping/XMIN/YMIN/XMAX/YMAX/Step/Height/mesozones/nbMeso/meso_zone`。
- 新版 Urban 字段全集：`id/label/num/x/y/z/h/points/nb/point/surfaces/surface/stepX/stepY/nbX/nbY/computationPoints/computationPoint`。
- 旧版 Urban 字段全集含 `codes/nbpoints/nbsurfaces/code/num/nbx/nby/typezh/stepx/stepy` 及四方位标签，且单方法 547 条指令内联全部结构。
- `x/y` 写入路径在普通版（大写）和新版 Urban（小写）中都出现“点坐标减 Case 原点”的 `sub` 指令。
- 新版 Urban 的 `IsComputationPoint` 通过 `CardinalPointsLabel.Contains(point.Label) == false` 排除四方位点，说明 label 是语义键。
- `GetComputationPointByLabel` 构造带 label 的模板对象后在集合中 FirstOrDefault 风格查找。
- `MTDXmlLogoutServices` 直接字段只有 7 个：`mesh/convergence/message/convergence_step/status/start_time/time_passed`；`percent` 是间接证据，由 `GetNewProgression` 读取字典键。
- `status` 走 `Enum.Parse`；`start_time/time_passed` 走时间字符串切分；时间格式为 `{0:00}:{1:00}:{2:00}.{3:00}`。
- 未发现真实成功算例 XML 样本，因此所有层级都是静态还原，不是 XSD 或样本确认。

## 4. 对后续工作的约束

- 自研宿主应把 CFile 写成三类显式格式策略：`CFileClassic`、`CFileUrbanV2`、`CFileUrbanLegacy`。
- 坐标转换必须有单元测试，尤其要确认 Case 原点来源、单位与舍入。
- 四方位 label 应作为保留字段管理，不允许用户自定义同名 label。
- logout 解析接受字段子集，完成门仍以控制器终态 + logout 新鲜度 + 结果文件家族为准。
- 完整 XSD、参数 XML 映射、status/错误码字典、日志 type 与字段规则仍需后续取证。

## 5. 产出文件

- `docs/04-调研与对标/MUP_CFD_CFile_XML_Schema方法级还原_REA_20261201.md`
- `docs/02-会话沉淀/会话沉淀_MUP_CFD_CFile_XML_Schema方法级还原_REA_20261201.md`
- `docs/README.md`：在 04-调研与对标索引中新增本报告条目。

## 6. 边界遵守

- 未启动 MUP/CFD；
- 未访问 HPC；
- 未修改授权、未绕过 HASP/Sentinel；
- 未写真实密码、连接串、许可证内容或本机绝对路径；
- REA 返回的 `{{SECRET_*}}` 占位符原样保留；
- 未提交 git；
- 未改代码。
