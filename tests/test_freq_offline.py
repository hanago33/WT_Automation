# encoding: utf-8
"""MUP 离线风频矩阵算法与双金样字节回归测试。"""
from __future__ import annotations

import base64
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

from mup_freq_offline import (
    FreqOfflineError,
    compute_frequency,
    compute_speeds_number,
    find_direction_interval,
    find_speed_interval,
    serialize_offline_frequency,
)
from mup_tim_convert import parse_tim, DATASENS_WIND_SPEED, DATASENS_WIND_DIRECTION
import mup_paths

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

MESO_TIM_GUID = "74bedf60-b19f-43ec-9be9-35e7dd499c21.tim"
C1831_TIM_GUID = "2082c7d4-d9a6-455d-a737-60179bebe320.tim"


def _have_powershell() -> bool:
    return shutil.which("powershell") is not None


def _resolve_tim_path(env_var: str, tim_guid: str) -> Path | None:
    """根据环境变量或生产 Vault 根目录定位金样 .tim 文件。未找到返回 None。"""
    env_val = os.getenv(env_var)
    if env_val:
        p = Path(env_val)
        if p.is_file():
            return p
    try:
        vroot = mup_paths.vault_root()
        if vroot:
            p = Path(vroot) / "DATAFILES" / "TIMESERIES" / tim_guid
            if p.is_file():
                return p
    except Exception:
        pass
    return None


# --- 1. 算法级单元测试 --------------------------------------------------------


def test_direction_interval_boundaries():
    """测试 16 扇区分箱边界逻辑，包括 0° 跨界与容差吸收。"""
    # 扇区 0: 中心角 0.0，区间 (348.75, 360] U [0, 11.25]
    assert find_direction_interval(0.0) == 0.0
    assert find_direction_interval(5.0) == 0.0
    assert find_direction_interval(11.25) == 0.0
    # 上界 1e-5 容差吸收
    assert find_direction_interval(11.250005) == 0.0
    assert find_direction_interval(348.75001) == 0.0
    assert find_direction_interval(355.0) == 0.0
    assert find_direction_interval(360.0) == 0.0

    # 扇区 1: 中心角 22.5，区间 (11.25, 33.75]
    assert find_direction_interval(11.26) == 22.5
    assert find_direction_interval(22.5) == 22.5
    assert find_direction_interval(33.75) == 22.5
    assert find_direction_interval(33.750005) == 22.5

    # 其它代表性扇区
    assert find_direction_interval(45.0) == 45.0
    assert find_direction_interval(180.0) == 180.0
    assert find_direction_interval(337.5) == 337.5


def test_direction_interval_invalid():
    """测试风向超出有效范围 [0, 360] 或异常数值抛出异常。"""
    with pytest.raises(FreqOfflineError, match="有效范围"):
        find_direction_interval(-0.1)
    with pytest.raises(FreqOfflineError, match="有效范围"):
        find_direction_interval(360.1)
    with pytest.raises(FreqOfflineError, match="有效范围"):
        find_direction_interval(float("nan"))
    with pytest.raises(FreqOfflineError, match="有效范围"):
        find_direction_interval(float("inf"))
    with pytest.raises(FreqOfflineError, match="有效范围"):
        find_direction_interval(float("-inf"))

    # nb_sectors 校验：非正整数抛 FreqOfflineError
    with pytest.raises(FreqOfflineError, match="正整数"):
        find_direction_interval(180.0, nb_sectors=0)
    with pytest.raises(FreqOfflineError, match="正整数"):
        find_direction_interval(180.0, nb_sectors=-4)
    with pytest.raises(FreqOfflineError, match="正整数"):
        find_direction_interval(180.0, nb_sectors=16.5)  # type: ignore[arg-type]
    with pytest.raises(FreqOfflineError, match="正整数"):
        find_direction_interval(180.0, nb_sectors=True)  # type: ignore[arg-type]


def test_speed_interval_calm_and_boundaries():
    """测试风速分箱：静风直接入第 1 箱，常规箱左开右闭与容差吸收。"""
    # 静风 Calm
    assert find_speed_interval(0.0, speeds_number=10, speed_step=1.0) == 1.0
    assert find_speed_interval(0.000005, speeds_number=10, speed_step=1.0) == 1.0

    # 第 1 箱 (0.0, 1.0]
    assert find_speed_interval(0.5, speeds_number=10, speed_step=1.0) == 1.0
    assert find_speed_interval(1.0, speeds_number=10, speed_step=1.0) == 1.0
    assert find_speed_interval(1.000005, speeds_number=10, speed_step=1.0) == 1.0

    # 第 2 箱 (1.0, 2.0]
    assert find_speed_interval(1.05, speeds_number=10, speed_step=1.0) == 2.0
    assert find_speed_interval(2.0, speeds_number=10, speed_step=1.0) == 2.0


def test_speed_interval_invalid():
    """测试风速超界或负数抛出异常。"""
    with pytest.raises(FreqOfflineError, match="非负有限数值"):
        find_speed_interval(-1.0, speeds_number=10)
    with pytest.raises(FreqOfflineError, match="非负有限数值"):
        find_speed_interval(float("inf"), speeds_number=10)
    with pytest.raises(FreqOfflineError, match="非负有限数值"):
        find_speed_interval(float("-inf"), speeds_number=10)
    with pytest.raises(FreqOfflineError, match="超出当前最大箱上界"):
        find_speed_interval(15.0, speeds_number=10, speed_step=1.0)


def test_compute_speeds_number():
    """测试时序所需风速箱数计算（IL 复核 2026-11-08：完全 uncapped，无任何截断）。"""
    assert compute_speeds_number(0.0) == 1
    assert compute_speeds_number(0.8) == 1
    assert compute_speeds_number(1.0) == 1
    assert compute_speeds_number(1.01) == 2
    assert compute_speeds_number(22.4) == 23
    assert compute_speeds_number(27.1) == 28
    # 复审 P3-1：整数边界按 C# Single (conv.r4) 判断，不再用 1e-5 容差——
    # 22.000002 折成 float32 后仍略大于 22，C# 会 +1；11.0000001 折成 11.0，恰好相等不 +1。
    assert compute_speeds_number(22.000002) == 23
    assert compute_speeds_number(11.0000001) == 11
    # IL 复核 2026-11-08：speedsNumber 恒为 ceil-ish(max/step)，无 40 截断
    assert compute_speeds_number(40.0) == 40
    assert compute_speeds_number(40.000002) == 41
    assert compute_speeds_number(55.0) == 55

    # 非默认 speed_step 测试（覆盖 num*step == max 与略超边界）
    # speed_step = 0.5
    assert compute_speeds_number(10.0, speed_step=0.5) == 20
    assert compute_speeds_number(10.000002, speed_step=0.5) == 21
    assert compute_speeds_number(50.0, speed_step=0.5) == 100

    # speed_step = 2.0
    assert compute_speeds_number(10.0, speed_step=2.0) == 5
    assert compute_speeds_number(10.000002, speed_step=2.0) == 6
    assert compute_speeds_number(50.0, speed_step=2.0) == 25

    # IL 复核 §5 延续：f32 除法语义仍须锁住（step=0.1/0.05 是 f32 与 f64 结果分歧的
    # 取值，f64 int 截断为 409/819，C# Single conv.r4 为 410/820），uncapped 后不回归。
    assert compute_speeds_number(41.0, speed_step=0.1) == 410
    assert compute_speeds_number(41.0, speed_step=0.05) == 820


def test_speed_step_validation():
    """复审 §5-2：非法分箱步长必须抛 FreqOfflineError，不得裸异常或静默负分箱。"""
    for bad in (0.0, -1.0, float("nan"), float("inf"), True, "1"):
        with pytest.raises(FreqOfflineError, match="分箱步长"):
            compute_speeds_number(10.0, speed_step=bad)  # type: ignore[arg-type]
        with pytest.raises(FreqOfflineError, match="分箱步长"):
            find_speed_interval(1.0, speeds_number=10, speed_step=bad)  # type: ignore[arg-type]


def test_compute_frequency_row_sum_and_percentages():
    """测试多样本合成数据：行和 1000‰ 守恒、百分比求和 100% 守恒。"""
    speeds = [0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5] * 20
    directions = [0.0, 22.5, 45.0, 67.5, 90.0, 112.5, 135.0, 157.5] * 20

    res = compute_frequency(speeds, directions)
    assert res.total_count == 160
    assert res.speeds_number == 8

    # 百分比总和必须为 100%
    pct_sum = sum(res.percentages.values())
    assert abs(pct_sum - 100.0) < 1e-4

    # 每个有样本的风向，风速条件频率之和必须为 1000‰
    for d, dc in res.dir_counts.items():
        if dc > 0:
            val_sum = sum(res.frequencies[(float(s), d)] for s in range(1, res.speeds_number + 1))
            assert abs(val_sum - 1000.0) < 1e-3


def test_zero_sample_direction_special_case():
    """测试 0 样本风向特判：第一箱为 0.0001，其余箱为 0.0。"""
    speeds = [5.0, 5.0, 5.0]
    directions = [0.0, 0.0, 0.0]  # 仅扇区 0 有数据

    res = compute_frequency(speeds, directions)
    assert res.dir_counts[0.0] == 3
    assert res.dir_counts[22.5] == 0

    # 扇区 0 频次和为 1000‰
    s0_sum = sum(res.frequencies[(float(s), 0.0)] for s in range(1, res.speeds_number + 1))
    assert abs(s0_sum - 1000.0) < 1e-3

    # 无样本的扇区 22.5
    assert res.frequencies[(1.0, 22.5)] == 0.0001
    for s in range(2, res.speeds_number + 1):
        assert res.frequencies[(float(s), 22.5)] == 0.0


def test_natural_binning_below_speed_max_bin():
    """IL 复核 2026-11-08：max ≤ speed_max_bin(60) 时无任何特殊处理——

    每个样本（含 >40 m/s）都落自然箱 ceil(V) 并以正常 ‰ 行输出；40 不是分箱边界。
    """
    speeds = [10.0, 45.0, 60.0]  # 含 >40 样本，但 ≤ 60
    directions = [0.0, 0.0, 0.0]
    res = compute_frequency(speeds, directions)
    assert res.speed_max_bin == 60.0
    assert res.speeds_number == 60
    # 自然箱：45→箱 45、60→箱 60（无钳顶、无截断）
    assert res.matrix_counts[(45.0, 0.0)] == 1
    assert res.matrix_counts[(60.0, 0.0)] == 1
    assert res.matrix_counts[(10.0, 0.0)] == 1
    # 恰 60.0 不算超限（严格 >）→ over_bin_count = 0
    assert res.over_bin_count == 0
    # 行 1..60 全部 ‰ 归一，方向 0 行和守恒 1000‰
    val_sum = sum(res.frequencies[(float(s), 0.0)] for s in range(1, 61))
    assert abs(val_sum - 1000.0) < 1e-3


def test_over_bin_raw_count_rows():
    """IL 复核 2026-11-08 §2.6：max > 60 时行 61..speeds_number 以原始计数输出。

    被跳过的行不经 ‰ 归一（MUP quirk）；行 1..60 正常 ‰；pct 分母含全部样本。
    """
    speeds = [10.0, 45.0, 65.0]
    directions = [0.0, 0.0, 0.0]
    res = compute_frequency(speeds, directions)
    assert res.speeds_number == 65
    assert res.over_bin_count == 1  # 仅 65.0 > 60（严格 >）
    # 行 61..65：原始计数（65 箱=1.0，61..64=0.0），非 ‰
    assert res.frequencies[(65.0, 0.0)] == 1.0
    for s in range(61, 65):
        assert res.frequencies[(float(s), 0.0)] == 0.0
    # 行 1..60 正常 ‰ 归一：份额只含 ≤60 的 2/3 样本（65.0 样本的份额在
    # raw-count 行里，不计入 ‰ 和）→ 行和 = 666.67‰ < 1000‰（IL quirk 直接体现）
    val_sum = sum(res.frequencies[(float(s), 0.0)] for s in range(1, 61))
    assert abs(val_sum - (2.0 / 3.0) * 1000.0) < 1e-3
    # 65 箱样本仍按自然箱计数（无丢弃、无钳顶）
    assert res.matrix_counts[(65.0, 0.0)] == 1
    # pct 分母含全部样本（含 >60）：风向 0 = 100%
    assert abs(res.percentages[0.0] - 100.0) < 1e-4
    # 0 样本方向：行 61..65 保留原始计数 0（continue 先于 0.0001 特判）
    assert res.frequencies[(65.0, 22.5)] == 0.0
    assert res.frequencies[(1.0, 22.5)] == 0.0001


def test_max_plausible_speed_guard_fail_closed():
    """复审整改 A：样本最大风速超过合理上限必须 fail-closed，不得静默钳顶。

    去 40 截断后 speedsNumber 失去上限，一根坏通道（如 999 m/s）曾会被钳顶
    掩盖，现在必须显式报错。
    """
    with pytest.raises(FreqOfflineError, match="疑似脏数据/配置异常"):
        compute_frequency([10.0, 999.0], [0.0, 22.5])
    with pytest.raises(FreqOfflineError, match="不得静默钳顶"):
        compute_frequency([200.0], [0.0])

    # 恰等于阈值不触发（严格 >），可正常计算
    res_edge = compute_frequency([10.0, 150.0], [0.0, 22.5])
    assert res_edge.speeds_number == 150

    # 护栏可覆盖：确认数据真实时调高阈值即可
    res_ok = compute_frequency([10.0, 999.0], [0.0, 22.5], max_plausible_speed=1000.0)
    assert res_ok.speeds_number == 999

    # 护栏参数自身非法（NaN 会使比较恒 False、护栏失效）也必须 fail-closed
    with pytest.raises(FreqOfflineError, match="max_plausible_speed"):
        compute_frequency([10.0], [0.0], max_plausible_speed=float("nan"))


def test_max_freq_cells_guard_fail_closed():
    """复审整改 A：矩阵格数超 MAX_FREQ_CELLS 必须 fail-closed（防 step 过小爆炸）。"""
    # speed_step=2^-6 保证 f32 整除：6250 行 ×16 扇区 = 100_000 格，恰好不超
    res_edge = compute_frequency([97.65625], [0.0], speed_step=0.015625)
    assert res_edge.speeds_number == 6250

    # 6251×16 = 100_016 > 100_000 → 抛
    with pytest.raises(FreqOfflineError, match="MAX_FREQ_CELLS"):
        compute_frequency([97.671875], [0.0], speed_step=0.015625)

    # 常规脏配置场景：max=10、step=0.001 → 10000×16=160_000 格
    with pytest.raises(FreqOfflineError, match="不得静默钳顶"):
        compute_frequency([5.0, 10.0], [0.0, 22.5], speed_step=0.001)


def test_row_filter_f32_semantics():
    """复审整改 D：行过滤按 C# Single（bgt.un）语义 _f32(sf) > _f32(speed_max_bin)。

    speed_max_bin=59.9999995 折成 Single 即 60.0f；行标签 60.0 的 Single 比较
    相等（不 >）→ ‰ 行。double 比较会误判 60.0 > 59.9999995 而多跳一行。
    """
    speeds = [0.05, 59.96, 60.0]
    directions = [0.0, 0.0, 0.0]
    res = compute_frequency(speeds, directions, speed_step=0.1, speed_max_bin=59.9999995)
    assert res.speeds_number == 600
    # 行 60.0（含 59.96 与 60.0 两个样本）：‰ 归一（double 实现此处会输出 raw 计数 2.0）
    assert abs(res.frequencies[(60.0, 0.0)] - (2.0 / 3.0) * 1000.0) < 1e-3
    # 行 0.1 正常 ‰
    assert abs(res.frequencies[(0.1, 0.0)] - (1.0 / 3.0) * 1000.0) < 1e-3
    # 无任何样本落入 raw-count 行（double 实现会误计 60.0 样本）
    assert res.over_bin_count == 0


def test_speed_max_bin_below_speed_step_all_raw_count():
    """测试 speed_max_bin < speed_step 边界：所有行超限，全矩阵退化为原始计数（raw-count）。

    锁住的 IL 语义（2026-11-08-g3-40ms-il-antigravity.md §2.6）：
    1. speeds_number = max(1, ceil(maxSpeed / speed_step))，与 speed_max_bin 无关，
       分箱完全 uncapped；
    2. 样本分箱按右闭区间落自然箱，不因 speed_max_bin 钳顶或丢弃；
    3. 输出装配循环中 `_f32(sf) > _f32(speed_max_bin)` 为 C# Single 比较（bgt.un.s continue）；
       当 speed_max_bin < speed_step 时，所有行标签 sf = s * speed_step >= speed_step > speed_max_bin，
       所有行均被 continue 跳过 ‰ 归一化覆写，输出保留计数阶段写入的原始计数；
    4. over_bin_count 统计落入超限行（标签 > speed_max_bin）的样本数，所有样本（含 0.4）均在超限行；
    5. pct.bin 百分比分母仍包含全量样本；
    6. 装配循环中 continue 先于 0 样本方向特判（dc == 0.0），故 0 样本方向行 1..speeds_number
       也均为原始计数 0.0（而非 0.0001）。
    """
    speeds = [0.4, 1.2, 2.0]
    directions = [0.0, 0.0, 0.0]
    res = compute_frequency(speeds, directions, speed_step=1.0, speed_max_bin=0.5)

    # 1. speeds_number == 2 (ceil(2.0/1.0)，与 speed_max_bin=0.5 无关)
    assert res.speeds_number == 2

    # 2. 分箱：0.4 -> 箱 1.0 (区间 (0.0, 1.0])；1.2 与 2.0 -> 箱 2.0 (区间 (1.0, 2.0])
    assert res.matrix_counts[(1.0, 0.0)] == 1
    assert res.matrix_counts[(2.0, 0.0)] == 2

    # 3. 输出行 1..2 全部 > 0.5 -> 全部为原始计数（行 1=1.0、行 2=2.0），不是 ‰
    assert res.frequencies[(1.0, 0.0)] == 1.0
    assert res.frequencies[(2.0, 0.0)] == 2.0
    # 明确证明与 ‰ 归一化值（1/3*1000 ≈ 333.33‰ 与 2/3*1000 ≈ 666.67‰）不同
    assert abs(res.frequencies[(1.0, 0.0)] - (1.0 / 3.0) * 1000.0) > 10.0
    assert abs(res.frequencies[(2.0, 0.0)] - (2.0 / 3.0) * 1000.0) > 10.0

    # 4. over_bin_count == 3 (含 0.4 那份——它落入标签为 1.0 > 0.5 的箱)
    assert res.over_bin_count == 3

    # 5. pct[0] == 100.0 (分母仍是全部 3 个样本)
    assert abs(res.percentages[0.0] - 100.0) < 1e-4

    # 6. 0 样本方向：行 1..2 均为原始计数 0.0（不是 0.0001，因为 continue 先于 0 样本特判）
    assert res.frequencies[(1.0, 22.5)] == 0.0
    assert res.frequencies[(2.0, 22.5)] == 0.0
    for s in range(1, res.speeds_number + 1):
        for i in range(1, res.nb_sectors):
            d = float(i) * (360.0 / float(res.nb_sectors))
            assert res.frequencies[(float(s), d)] == 0.0


def test_speed_max_bin_control_exact_boundary():
    """锁住 C# IL bgt.un.s「严格大于」边界语义（标签恰等于 speed_max_bin 不算超限）。

    对照用例：speed_max_bin=1.0、相同样本 [0.4, 1.2, 2.0]：
    - 箱 1.0（标签 1.0 == speed_max_bin 1.0）不超限：正常 ‰ 归一（1/3 * 1000 ≈ 333.33‰）；
      0 样本方向第一箱保留 0.0001 特判；
    - 箱 2.0（标签 2.0 > speed_max_bin 1.0）超限：以原始计数 2.0 输出；
      0 样本方向第二箱为原始计数 0.0；
    - over_bin_count == 2（仅箱 2.0 的 2 个样本超限，箱 1.0 的 0.4 样本不算）。
    证明不是「所有值都 raw」，锁住严格大于（>）而非大于等于（>=）。
    """
    speeds = [0.4, 1.2, 2.0]
    directions = [0.0, 0.0, 0.0]
    res = compute_frequency(speeds, directions, speed_step=1.0, speed_max_bin=1.0)

    assert res.speeds_number == 2
    assert res.over_bin_count == 2

    # 箱 1.0 为正常 ‰ 行（1/3 * 1000 ≈ 333.33‰）
    assert abs(res.frequencies[(1.0, 0.0)] - (1.0 / 3.0) * 1000.0) < 1e-3
    # 箱 2.0 为 raw 计数 2.0
    assert res.frequencies[(2.0, 0.0)] == 2.0

    # 0 样本方向：箱 1.0 未被 continue，触发 0 样本特判第一箱 0.0001；箱 2.0 continue raw 计数 0.0
    assert res.frequencies[(1.0, 22.5)] == 0.0001
    assert res.frequencies[(2.0, 22.5)] == 0.0


def test_speed_max_bin_validation():
    """测试 speed_max_bin 校验：0.5 被接受，0 / 负数 / NaN / Inf 抛 FreqOfflineError。"""
    # 0.5 < speed_step=1.0 仍为合法正有限数值，被正常接受
    res = compute_frequency([1.0], [0.0], speed_step=1.0, speed_max_bin=0.5)
    assert res.speed_max_bin == 0.5

    # 非法值（0、负数、NaN、Inf、-Inf、bool、类型错误）必须 fail-closed
    for bad in (0.0, -1.0, -0.5, float("nan"), float("inf"), float("-inf"), True, False, "0.5"):
        with pytest.raises(FreqOfflineError, match="speed_max_bin"):
            compute_frequency([1.0], [0.0], speed_max_bin=bad)  # type: ignore[arg-type]


def test_invalid_and_nan_inputs():
    """测试输入长度不匹配或包含 NaN 时的检验策略。"""
    with pytest.raises(FreqOfflineError, match="长度不一致"):
        compute_frequency([1.0, 2.0], [0.0])

    with pytest.raises(FreqOfflineError, match="空值或 NaN/Inf"):
        compute_frequency([1.0, float("nan")], [0.0, 22.5], skip_invalid=False)

    # 复审 P2-3：Inf 必须与 NaN 同等 fail-closed（此前会静默塌缩成 1 箱）
    with pytest.raises(FreqOfflineError, match="空值或 NaN/Inf"):
        compute_frequency([1.0, float("inf")], [0.0, 22.5], skip_invalid=False)
    with pytest.raises(FreqOfflineError, match="空值或 NaN/Inf"):
        compute_frequency([1.0, 2.0], [0.0, float("-inf")], skip_invalid=False)

    # 启用 skip_invalid
    res = compute_frequency([1.0, float("nan")], [0.0, 22.5], skip_invalid=True)
    assert res.total_count == 1
    res_inf = compute_frequency([1.0, float("inf")], [0.0, 22.5], skip_invalid=True)
    assert res_inf.total_count == 1

    with pytest.raises(FreqOfflineError, match="有效样本"):
        compute_frequency([float("nan")], [0.0], skip_invalid=True)


@pytest.mark.parametrize(
    "s, d",
    [
        (float("inf"), 180.0),
        (float("-inf"), 180.0),
        (5.0, float("inf")),
        (5.0, float("-inf")),
        (float("inf"), float("inf")),
        (float("inf"), float("-inf")),
        (float("-inf"), float("inf")),
        (float("-inf"), float("-inf")),
    ],
)
def test_inf_combinations_fail_closed_and_skip(s: float, d: float):
    """测试 ±Inf 在 speed/direction 四组合及笛卡尔积下的对称守卫。

    默认抛出 FreqOfflineError (fail-closed)；启用 skip_invalid 时正确过滤跳过。
    """
    speeds = [5.0, s, 6.0]
    directions = [0.0, d, 45.0]

    # 1. 默认 fail-closed
    with pytest.raises(FreqOfflineError, match="空值或 NaN/Inf"):
        compute_frequency(speeds, directions, skip_invalid=False)

    # 2. skip_invalid 跳过无效样本
    res = compute_frequency(speeds, directions, skip_invalid=True)
    assert res.total_count == 2


@pytest.mark.parametrize("invalid_sectors", [0, -1, -16, 16.5, "16", True, False])
def test_nb_sectors_validation_in_compute_frequency(invalid_sectors: Any):
    """测试 compute_frequency 对非法 nb_sectors 抛出明确 FreqOfflineError。"""
    with pytest.raises(FreqOfflineError, match="正整数"):
        compute_frequency([5.0], [180.0], nb_sectors=invalid_sectors)


@pytest.mark.skipif(not _have_powershell(), reason="系统未安装 PowerShell")
def test_serialization_culture_invariance_de_de():
    """测试在 de-DE（逗号小数点）文化下执行序列化，产物仍保持 0 字节差异。"""
    import json
    import subprocess

    speeds = [0.5, 1.5, 2.5, 3.5, 8.2, 15.6] * 10
    directions = [0.0, 22.5, 45.0, 67.5, 180.0, 270.0] * 10
    res = compute_frequency(speeds, directions)

    ps_exe = shutil.which("powershell")
    assert ps_exe is not None

    with tempfile.TemporaryDirectory(prefix="culture_test_inv_") as dir_inv, \
         tempfile.TemporaryDirectory(prefix="culture_test_dede_") as dir_dede:

        # 1. 标准序列化（默认当前环境）
        freq_inv, pct_inv = serialize_offline_frequency(res, dir_inv, locale_lcid=30724)
        bytes_freq_inv = freq_inv.read_bytes()
        bytes_pct_inv = pct_inv.read_bytes()

        # 2. 显式切换 PowerShell 宿主线程文化至 de-DE (German - Germany)
        payload = res.to_powershell_payload()
        json_path = Path(dir_dede) / "payload.json"
        json_path.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")

        ps_script = Path(__file__).resolve().parent.parent / "tools" / "mup_freq.ps1"
        cmd = [
            ps_exe,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            f"[System.Threading.Thread]::CurrentThread.CurrentCulture = [System.Globalization.CultureInfo]::GetCultureInfo('de-DE'); "
            f"[System.Threading.Thread]::CurrentThread.CurrentUICulture = [System.Globalization.CultureInfo]::GetCultureInfo('de-DE'); "
            f"& '{ps_script}' -InputJson '{json_path}' -OutDir '{dir_dede}' -LocaleLcid 30724"
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        assert proc.returncode == 0, f"de-DE 序列化失败:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"

        freq_dede = (Path(dir_dede) / "freq.bin").read_bytes()
        pct_dede = (Path(dir_dede) / "pct.bin").read_bytes()

        # 3. 断言 0 字节差异
        assert bytes_freq_inv == freq_dede, "de-DE 文化下 freq.bin 出现字节差异！"
        assert bytes_pct_inv == pct_dede, "de-DE 文化下 pct.bin 出现字节差异！"


# --- 2. 双金样字节回归测试（只读） -------------------------------------------


@pytest.mark.skipif(not _have_powershell(), reason="系统未安装 PowerShell")
def test_gold_testmeso_byte_exact():
    """testMESO 生产金样端到端计算与序列化回归：0 字节差异。"""
    freq_b64_path = FIXTURES_DIR / "testmeso_freq.bin.b64"
    pct_b64_path = FIXTURES_DIR / "testmeso_pct.bin.b64"
    assert freq_b64_path.is_file(), f"缺少金样 fixture: {freq_b64_path}"
    assert pct_b64_path.is_file(), f"缺少金样 fixture: {pct_b64_path}"

    gold_freq_bytes = base64.b64decode(freq_b64_path.read_text(encoding="ascii"))
    gold_pct_bytes = base64.b64decode(pct_b64_path.read_text(encoding="ascii"))
    assert len(gold_freq_bytes) == 17085
    assert len(gold_pct_bytes) == 222

    tim_path = _resolve_tim_path("MUP_TIM_TESTMESO", MESO_TIM_GUID)
    if not tim_path:
        pytest.skip("金样 .tim 文件不存在 (可通过环境变量 MUP_TIM_TESTMESO 指定，或本机 MUP vault 缺失)")

    records = parse_tim(tim_path.read_bytes())
    assert len(records) == 51961

    speeds = [float(dict(p)[DATASENS_WIND_SPEED]) for t, p in records]
    dirs = [float(dict(p)[DATASENS_WIND_DIRECTION]) for t, p in records]

    res = compute_frequency(speeds, dirs)
    assert res.speeds_number == 23
    assert res.total_count == 51961

    with tempfile.TemporaryDirectory(prefix="test_meso_offline_") as tmp_dir:
        # 复审 P2-1：fixture 直接取自生产库 blob（Locale=30724），必须用 30724 序列化，
        # 此前用 2052 本地重生成的产物充当金样，属来源性错误。
        freq_path, pct_path = serialize_offline_frequency(res, tmp_dir, locale_lcid=30724)
        gen_freq = freq_path.read_bytes()
        gen_pct = pct_path.read_bytes()

    assert len(gen_freq) == len(gold_freq_bytes), f"freq.bin 长度不匹配: {len(gen_freq)} vs {len(gold_freq_bytes)}"
    assert len(gen_pct) == len(gold_pct_bytes), f"pct.bin 长度不匹配: {len(gen_pct)} vs {len(gold_pct_bytes)}"
    assert gen_freq == gold_freq_bytes, "testMESO freq.bin 字节内容不一致！"
    assert gen_pct == gold_pct_bytes, "testMESO pct.bin 字节内容不一致！"


@pytest.mark.skipif(not _have_powershell(), reason="系统未安装 PowerShell")
def test_gold_c1831_byte_exact():
    """C1831 生产金样端到端计算与序列化回归：0 字节差异。"""
    freq_b64_path = FIXTURES_DIR / "c1831_freq.bin.b64"
    pct_b64_path = FIXTURES_DIR / "c1831_pct.bin.b64"
    assert freq_b64_path.is_file(), f"缺少金样 fixture: {freq_b64_path}"
    assert pct_b64_path.is_file(), f"缺少金样 fixture: {pct_b64_path}"

    gold_freq_bytes = base64.b64decode(freq_b64_path.read_text(encoding="ascii"))
    gold_pct_bytes = base64.b64decode(pct_b64_path.read_text(encoding="ascii"))
    assert len(gold_freq_bytes) == 20058
    assert len(gold_pct_bytes) == 217

    tim_path = _resolve_tim_path("MUP_TIM_C1831", C1831_TIM_GUID)
    if not tim_path:
        pytest.skip("金样 .tim 文件不存在 (可通过环境变量 MUP_TIM_C1831 指定，或本机 MUP vault 缺失)")

    records = parse_tim(tim_path.read_bytes())
    assert len(records) == 60335

    speeds = [float(dict(p)[DATASENS_WIND_SPEED]) for t, p in records]
    dirs = [float(dict(p)[DATASENS_WIND_DIRECTION]) for t, p in records]

    res = compute_frequency(speeds, dirs)
    assert res.speeds_number == 28
    assert res.total_count == 60335

    with tempfile.TemporaryDirectory(prefix="test_c1831_offline_") as tmp_dir:
        freq_path, pct_path = serialize_offline_frequency(res, tmp_dir, locale_lcid=30724)
        gen_freq = freq_path.read_bytes()
        gen_pct = pct_path.read_bytes()

    assert len(gen_freq) == len(gold_freq_bytes), f"freq.bin 长度不匹配: {len(gen_freq)} vs {len(gold_freq_bytes)}"
    assert len(gen_pct) == len(gold_pct_bytes), f"pct.bin 长度不匹配: {len(gen_pct)} vs {len(gold_pct_bytes)}"
    assert gen_freq == gold_freq_bytes, "C1831 freq.bin 字节内容不一致！"
    assert gen_pct == gold_pct_bytes, "C1831 pct.bin 字节内容不一致！"


def test_datasens_constants():
    """验证从 mup_tim_convert 引用的气象通道公开常量数值。"""
    assert DATASENS_WIND_SPEED == 44
    assert DATASENS_WIND_DIRECTION == 92
