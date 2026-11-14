# UIA 操作台账规范

## 为什么要有它

MUP 的 GUI 验证每次都要重新 dump 整棵 UIA 树、重新找 automation_id/坐标，探索结果
散落在一次性脚本和会话报告里。结果就是同一个控件被反复发现、同一个手势被反复试错。

**UIA 操作台账**把「这一步怎么做、做完看什么」沉淀成可复用条目：

- 文件：`control_maps/uia_steps.json`
- 执行/校验：`mup_uia_steps.py`
- 测试：`tests/test_mup_uia_steps.py`

它不替代：

- `control_maps/library/`：控件扫描库（原始控件清单）；
- `flow_packages/`：完整录制流程。

台账只存**语义步骤**，并用 `evidence` 指回上面两类证据或树 dump。整棵树只作为证据
文件保留，不作为日常接口。

## 条目必须回答的四件事

1. **在哪**：`window.process` + `selector`（automation_id / control_type / name /
   name_contains / class_name，至少一个稳定键）。
2. **做什么**：`action`（click / double_click / invoke / select / keys）。
3. **什么时候能做**：`preconditions`（present / enabled / visible）。
4. **做完怎么算成功**：`postconditions`（present / absent / enabled + timeout）。

另外必须有 `status` 与 `evidence`。

## 状态语义

| status | 含义 | 允许下一步 |
|---|---|---|
| `observed` | 树里观察到控件/形状，但没有真机执行过 | 可被 `run --dry-run` 解析；执行前先确认前置 |
| `verified` | 真机执行并达到后置条件 | 可直接复用 |
| `unverified` | 有候选手势，但尚未实测 | 只能作为下一次试验的候选，报告里要写清 |
| `blocked` | 已尝试，但前置/结果不成立 | 必须写 `notes`：失败现象 + 下一次需要的观测/授权 |

**禁止** 把 `unverified` 写成 `verified`；**禁止** 在没有真机执行的情况下把条目
标成 `verified`。

## 使用方式

```bash
cd E:\My_RF_Project\WT_Automation
python mup_uia_steps.py list
python mup_uia_steps.py show mup.site.exit_editor
python mup_uia_steps.py validate

# 只解析 + 查前置，不点
python mup_uia_steps.py run mup.site.tab.elements --pid 14620 --dry-run

# 真正执行（会先过 present/enabled/visible，前置不满足直接拒绝）
python mup_uia_steps.py run mup.site.tab.elements --pid 14620
```

新增/更新条目：

```bash
python mup_uia_steps.py add --file path/to/step.json          # 新增
python mup_uia_steps.py add --file path/to/step.json --replace # 更新
```

`add` 会先校验单条、再整表校验，最后才落盘；校验失败不会写坏台账。

## 持续沉淀的工作流（强制）

每完成一次 UIA 探索/验证，无论成功还是被挡住，都要更新台账：

1. **成功**：把实际使用的 selector、action、pre/postcondition 写成条目，
   `status=verified`，`evidence` 指向本次树 dump / 报告。
2. **被挡住**：写 `status=blocked`，`notes` 里写失败现象（例如
   “双击只拿到焦点、8 个 Edit 仍 enabled=False”）和下一次需要哪一条观测/授权。
   不要重复盲试同一手势。
3. **只观察到**：`status=observed`，不要写成 verified。
4. **坐标类 offset**：必须注明取证时的窗口尺寸；窗口尺寸变化后要重算，不能直接复用。
5. 同一语义只保留一个条目；有新证据就更新原条目，不要新建 `xxx2`。

## 证据纪律

- `evidence.source`：控件/手势来自哪个 flow step 或 control map。
- `evidence.tree`：取证树文件（相对仓库根或 `_dispatch/...` 路径）。
- `evidence.report`：哪个报告记录了这次尝试。
- `evidence.captured_at`：日期（ISO `YYYY-MM-DD`）。
- 不写猜测的 automation_id；读不到就不写，标 `unverified/blocked`。

## 安全边界

- 台账不能绕过 HASP/许可证、保存/计算/删除等红线；动作仍受调用方授权约束。
- 元素 `enabled=False` / `visible=False` 时，执行器**拒绝动作**并返回原因；
  不允许“盲点坐标”。
- 台账不是权限系统：它只保证“这一步以前是怎么做的”，是否允许做由当轮任务授权决定。

## 与现有工具的关系

- `wt_flow_locator.py` / `flow_packages`：完整流程执行，条目可引用其 step 证据；
- `control_maps/library`：控件扫描库，台账可引用其 automation_id；
- `mup_project_readback.py`：Projects/Sites/Cases 只读回读器（纯 SELECT，不写库）；
  台账可作为“打开哪个页面”的导航步骤来源，但库内数据核对归它、UI 操作归台账，
  两者职责不重叠；
- 本台账：**轻量、语义化、可执行、带前后置条件**的中间层。
