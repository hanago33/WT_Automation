# encoding: utf-8
"""综合结果矩阵方向步长（MatrixDimensions_DirectionStep）的唯一判定 owner。

为什么只允许 1°
---------------
MUP 1.10.1（MTDWRServices / MTDWindResourcesStorage / MTDTemplate，IL 取证
2026-12-03）里，综合湍流传递的方向轴只对 1° 自洽：

  · 输出矩阵 / origin 频率矩阵按 `MTDRegularSpeedDirectionIndexedContainer(
      SpeedMax, SpeedResolution, DirectionResolution, SpeedMin)` 建立，
    Y 轴 = `0, DirectionStep, …, 360-DirectionStep`。
  · 方向插值 `MTDWRInterpolationServices.closestTo` 在网格步长 != 1 时**不做**
    网格吸附，而是把方向点值四舍五入成整数度；只有步长 == 1 才回到
    “在网格里找最近元素”的分支。
  · `BoundValuesInContainer` 用 `i += (int)DirectionStep` 遍历：步长 < 1 时
    `(int)步长 == 0` 会原地死循环；步长 > 1 时漏格/错位（如 10 → 只访问
    0,10,…,350，经 get_Item 归一化后隔格跳）。
  · `AddValuesAtY`（由 `TransferTurbulence → AddValuesAtDirection` 调用）用
    **0.1° 严格小于** 的容差查 Y 轴，查不到就抛
    `System.IndexOutOfRangeException: GetTableOfValuesAtSpeed: y is not
    contained in the list`（消息前缀是厂商复用字符串，实际来自 AddValuesAtY）。

风速不是这里的变量：风速走 X 轴，写入前已钳到 [Offset, IndexMax]，
速度步长/上限怎么改都不会产生这条 y 消息。

调用点
------
  · `mup_synthesis_import.SynthesisSpec.validate`：显式 --matrix-dir-step 的输入期拒绝；
  · `mup_synthesis_import._guard_parameter_semantics`：克隆源继承值 / dbo.Parameters
    默认键的有效值（工作簿留空时）在写库前拒绝；
  · `mup_send_host.wra_preflight`：发送综合前按库内实际参数行再拦一次
    （GUI 建的、旧链建的综合同样覆盖）。
"""

from __future__ import annotations

import math
from typing import Any, Optional

# 引擎唯一自洽的方向步长（度）。InitializeKeys 默认 1、标准工作簿写 1；
# 存量综合的实际值按手册 §7.5 的只读 SQL 核对（期望 1）。
DIRECTION_STEP_REQUIRED = 1.0

# real(24) 能精确存 1.0；给一点点余量只为吞掉文本渲染误差。
_STEP_TOLERANCE = 1e-6


def parse_direction_step(token: Any) -> Optional[float]:
    """SQL 字面量 / 数字 → float；NULL、空串、非数值 → None。"""
    if token is None:
        return None
    if isinstance(token, str):
        text = token.strip()
        if not text or text.upper() == "NULL":
            return None
        try:
            return float(text)
        except ValueError:
            return None
    try:
        return float(token)
    except (TypeError, ValueError):
        return None


def direction_step_problem(token: Any) -> Optional[str]:
    """返回拒绝理由（接在参数名后面的短句）；None 表示该值可写库/可发送。"""
    value = parse_direction_step(token)
    if value is None:
        return "必须是数值（当前缺失或无法解析；引擎方向网格只支持 1°）"
    if not math.isfinite(value) or value <= 0:
        return "必须为正数（引擎方向网格只支持 1°）"
    if abs(value - DIRECTION_STEP_REQUIRED) <= _STEP_TOLERANCE:
        return None
    return (
        "只能取 1°（当前 %g°）：引擎的方向网格按 0..360-步长 建立、方向插值把值取整成"
        "整数度、AddValuesAtY 以 0.1° 严格查找，且 BoundValuesInContainer 按 (int)步长 "
        "跳格（<1 死循环、>1 漏格/错位）。否则综合计算会抛 "
        "“GetTableOfValuesAtSpeed: y is not contained in the list”；这与风速步长/上限"
        "无关（风速是 X 轴且写入前钳位）。工作簿留空会继承克隆源或 dbo.Parameters "
        "默认键，请显式把 matrix-dir-step 填 1。" % value)
