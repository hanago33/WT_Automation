# encoding: utf-8
"""综合结果矩阵方向网格（DirectionMaxValue / DirectionStep）的唯一判定 owner。

为什么 DirectionMaxValue 必须是 360°、DirectionStep 必须是 1°
---------------------------------------------------------------
MUP 1.10.1（MTDWRModel / MTDWindResourcesStorage / MTDWRServices / MTDTemplate，
IL 取证 2026-12-03）里，综合的方向轴是一个完整 360° 圆盘：

  · `MTDRegularSpeedDirectionIndexedContainer` 的 Y 轴=方向，
    `0, DirectionStep, …, 360-DirectionStep`（构造器把上限写死 360）。
  · `MTDWRInputsMatrixDimensions..ctor` 也把 `DirectionMaxValue` 默认成 360；
    DB 的 `MatrixDimensions_DirectionMaxValue` 由 `MTDWRInputXMLWriter` 原样
    写进提交给引擎的输入 XML。因此库里是 350，引擎拿到的方向轴就只有
    0..350，**缺 351–360° 段**。
  · 方向插值 `MTDWRInterpolationServices.closestTo` 在网格步长 != 1 时**不做**
    网格吸附，而是把方向点值四舍五入成整数度；只有步长 == 1 才回到
    “在网格里找最近元素”的分支。
  · `BoundValuesInContainer` 用 `i += (int)DirectionStep` 遍历：步长 < 1 时
    `(int)步长 == 0` 会原地死循环；步长 > 1 时漏格/错位。
  · `AddValuesAtY`（由 `TransferTurbulence → AddValuesAtDirection` 调用）用
    **0.1° 严格小于** 的容差查 Y 轴，查不到就抛
    `System.IndexOutOfRangeException: GetTableOfValuesAtSpeed: y is not
    contained in the list`。

内网 2026-12-03 对照实验：同一 case 手工 GUI 建的综合（默认 360）一次算通，
全自动建的 4 张（模板/工作簿 350）全部失败；把 `DirectionMaxValue` 改成
360 后算通。方向轴缺 351–360° 段时，气候/湍流跨方向传递采样到该段就没有值，
报错会泛化成 `Synthesis : 发生一个或多个错误`（AggregateException 只透出
外层消息）。

风速不是这里的变量：风速走 X 轴，写入前已钳到 [Offset, IndexMax]，
速度步长/上限怎么改都不会产生方向轴缺口。

调用点
------
  · `mup_synthesis_import.SynthesisSpec.validate`：显式 --matrix-dir-max /
    --matrix-dir-step 的输入期拒绝；
  · `mup_synthesis_import._guard_parameter_semantics`：克隆源继承值 /
    dbo.Parameters 默认键的有效值（工作簿留空时）在写库前拒绝；
  · `mup_excel_build.validate_tables`：工作簿显式非 360/非 1 值的行号；
  · `mup_send_host.wra_preflight`：发送综合前按库内实际参数行再拦一次
    （GUI 建的、旧链建的综合同样覆盖）。
"""

from __future__ import annotations

import math
from typing import Any, Optional

# 引擎方向轴必须覆盖完整圆盘：上限 360°。
DIRECTION_MAX_REQUIRED = 360.0
# 引擎方向网格步长只能是 1°。
DIRECTION_STEP_REQUIRED = 1.0

# real(24) 能精确存整数；给一点点余量只为吞掉文本渲染误差。
_STEP_TOLERANCE = 1e-6


def parse_direction_value(token: Any) -> Optional[float]:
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


def direction_max_problem(token: Any) -> Optional[str]:
    """返回 DirectionMaxValue 的拒绝理由；None 表示可写库/可发送。"""
    value = parse_direction_value(token)
    if value is None:
        return "必须是数值（当前缺失或无法解析；引擎方向轴必须是完整 360° 圆盘）"
    if not math.isfinite(value) or value <= 0:
        return "必须为正数（引擎方向轴必须是完整 360° 圆盘）"
    if abs(value - DIRECTION_MAX_REQUIRED) <= _STEP_TOLERANCE:
        return None
    return (
        "必须为 360°（当前 %g°）：引擎的方向轴是完整 360° 圆盘（0..360-步长）；"
        "上限小于 360° 时 351–360° 段没有值，气候/湍流跨方向传递一采样到该段"
        "就会失败（综合计算报“发生一个或多个错误”；同 case 手工 GUI 建的综合"
        "默认 360° 能算通，全自动 350° 全部失败）。工作簿留空会继承克隆源或 "
        "dbo.Parameters 默认键，请显式把 matrix-dir-max 填 360。" % value)


def direction_step_problem(token: Any) -> Optional[str]:
    """返回 DirectionStep 的拒绝理由；None 表示可写库/可发送。"""
    value = parse_direction_value(token)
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
