# WT_Automation V5.10.0 发布说明

发布日期：2026-11-07

## 版本概览

V5.10.0 以 **MUP 数据层写者体系化 + Excel 全链脱 GUI 编排** 为主线。本版把建站、地形挂载、粗糙度挂载、综合首种子直建、LU 损失折减与限功率规则，从"依赖 GUI 录制回放"转为"可独立调用、可被 Excel 驱动的数据层写者"，并配套非 ASCII 名称编码收口、离线等效数据导出与逆向矩阵展开。

配套测试规模扩充至 **2617 passed + 205 subtests**（7 skipped，全绿零回归）。

---

## 核心亮点

### 1. 🧱 MUP 数据层写者体系成型
- **新建工程单行写者**：`mup_project_import` 落地 Projects 表写者，含短读/TOCTOU fail-closed 防护与跨线回归测试；
- **地形挂载**：`mup_terrain_import` 支持 `--mount-stream` / `--mount-site` 两种挂载语义；
- **站点粗糙度挂载**：`mup_roughness_import` 落地，`roughness_pairs` 位置配对补全 8 组，空值分桶防静默错配；
- **综合首种子直建**：`mup_synthesis_import --seed` 不克隆、直接建表单，缩短综合计算起步链路；
- **LU 损失折减与限功率**：新增 LU 损失折减写者（P0）与综合作用域限功率规则（P1），读侧选择器收口并补写后校验；
- **数据层输入契约**：weather / turbine / site / mapping / element / CFD / synthesis 全族按名解析收口，完成判据与输入契约统一。

### 2. ⚙️ Excel 编排器全链脱 GUI
- `mup_excel_build` 作为 Excel 驱动的薄编排层，P0 全链无需启动 GUI；
- 编排器引入 **G2 fail-closed / G3 级联回滚 / G4 mapping 契约 / G5 数据层**，`--json` 缺口语义与退出码收口；
- 写后探针逐站点校验（G1），中文名/多站点链路闭环。

### 3. 🔤 非 ASCII 名称与代码页收口
- 站点与配置按名解析统一走 **hex 字面量**，规避 GBK 乱码与吞引号（`mup_site_import`、cfd/synthesis 同族收口）；
- `mup_context_db` 读通道按控制台代码页自适应解码（UTF-8 优先 / GB18030 回退）；
- 共享 `mw._sql_text` 去重，terrain/weather/turbine/mapping/roughness 中文名解析对齐同一实现。

### 4. 📊 离线数据与矩阵生成
- **P1 离线数据等效导出**：基于 openpyxl 合成 S2 综合总表与 IEC 工作簿，内网无 MUP 环境时亦可产出等效数据；
- **逆向矩阵展开器**：频率 × 湍流 16×59 离线生成，配套权威文档；
- 离线 MUP 导出模块落地，login / case-identity / vault / matrix-expander 同步加固。

### 5. 🗂️ 工程结构整理
- 根目录历史发布说明（v4.0.0 ~ v5.9.0）归档至 `docs/10-发布记录/`；
- `PROJECT_ARCHITECTURE.md` → `docs/01-架构与设计/`，`内网同步说明.md` → `docs/09-规范与手册/`；
- 3 个零代码引用的辅助脚本归档至 `tools/dev_utils/`（`diagnose_mup_windows.py`、`build_auto_capture_index.py`、`make_power_template.py`）；
- 全仓 15 处文档引用同步更新，`docs/README.md` 新增 10-发布记录章节。

---

## 验证与测试

- **测试规模**：`2617 passed, 7 skipped, 205 subtests passed`（15 warnings 均为 Tkinter 销毁与 pywinauto 外部 COINIT 标志的预期提示）。
- **回归重点**：Excel 编排器级联回滚与 fail-closed、非 ASCII 站点名写读一致、LU/限功率写后校验、粗糙度空值分桶、项目导入 TOCTOU。
- **结构变更**：归档均为 `git mv`，文件历史保留；核心库仍在仓库根，导入路径零变更。
- **安全自查**：无密钥入库、无本机绝对路径写入跟踪文件、无调试残留。

---

## 升级提示

- 若脚本或快捷方式直接引用了根目录的 `RELEASE_NOTES_*.md`、`PROJECT_ARCHITECTURE.md`、`内网同步说明.md`，
  请改为 `docs/10-发布记录/`、`docs/01-架构与设计/`、`docs/09-规范与手册/` 下的新路径。
- 三个归档脚本的调用方式统一为 `python tools/dev_utils/<脚本>.py`；
  `make_power_template.py` 的输出文件仍写回仓库根目录，行为未变。
