# encoding: utf-8
"""MUP 离线风频矩阵计算与序列化模块（纯算法计算 + .NET DataSet 辅助序列化）。

本模块用于替代 MUP C# 宿主内的 ``FillStatisticsFromTimeSeries`` 调用，
彻底解决由于 MTD 复杂泛型时序容器在 Windows 本机内存不足导致的间歇性导入失败。

算法规格源自 MUP 核心程序集（MTDClimatologyServices / MTDClimatologyAlgorithms）
的 IL 级反编译取证，并通过 testMESO (51,961 行) 与 C1831 (60,335 行) 双生产金样
逐格复算（100.00% 一致率）与 0 字节差异验证。

2026-11-08 IL 复核（H:/Rea/rea-main/99_synthesis/2026-11-08-g3-40ms-il-antigravity.md）
修正了此前的两处误读：
1. 分箱完全 uncapped：``ComputeSpeedsNumber`` 无 speedMaxBin、无任何截断，
   样本恒落自然箱 ceil(V)；
2. ``speedMaxBin`` 生产实参为 60.0（6 个调用点；40.0 只是导入向导 UI 默认值），
   其唯一作用是输出装配循环跳过 ``speedLabel > speedMaxBin`` 的行——被跳过行
   保留原始计数（不经 ‰ 归一），``pct.bin`` 分母仍包含全部样本。

适用范围与前置条件（2026-11-08 独立复核整改 B，见
H:/Rea/rea-main/99_synthesis/2026-11-08-g3-40ms-il-review-codebuddy.md §2.7/§3）：
- 仅适用 speedFactor=1（MUP mast 批处理路径实参 1.0）；MESO 路径的中尺度订正
  系数（speedFactor≠1）未实现，接入前不得将本模块用于 MESO 数据。
- 输入风速/风向须已按 Round(x, 2)（AwayFromZero）量化，本模块不做任何舍入；
  3 位小数数据或非 1 系数会改变箱号（Round(·,2) 预处理为 P3 单列，暂不实现）。
- 去截断后 speedsNumber 无上限，脏数据护栏见 ``MAX_FREQ_CELLS`` 与
  ``compute_frequency`` 的 ``max_plausible_speed``（fail-closed，不得静默钳顶）。
"""
from __future__ import annotations

import json
import math
import os
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

__all__ = [
    "FreqOfflineError",
    "FreqResult",
    "compute_frequency",
    "compute_speeds_number",
    "find_direction_interval",
    "find_speed_interval",
    "serialize_offline_frequency",
]

DEFAULT_PS_SCRIPT = Path(__file__).resolve().parent / "tools" / "mup_freq.ps1"
TOLERANCE = 1e-5
# 复审整改 A（P2）：去截断后 speedsNumber 失去上限，原 40 截断实为脏数据保险。
# 矩阵格数（speeds_number*nb_sectors）超过该值即 fail-closed，防 speed_step 过小
# 导致矩阵爆炸（生产 28*16=448）。
MAX_FREQ_CELLS = 100_000


class FreqOfflineError(RuntimeError):
    """离线风频矩阵计算或序列化异常。"""


def find_direction_interval(direction: float, nb_sectors: int = 16) -> float:
    """根据风向角度确定所属风向扇区中心角。

    MUP 算法规格：
    - 步长: 360.0 / nb_sectors (16 扇区为 22.5°)
    - 半步长: 11.25°
    - 0° 扇区（北向）跨 0° 边界: (348.75°, 360°] U [0°, 11.25°]，含 1e-5 上界容差吸收。
    - 其它扇区 i (1..15，中心角 i * 22.5°): 左开右闭 (center - 11.25°, center + 11.25°]，
      含 1e-5 上界容差吸收。
    - 风向必须在 [0.0, 360.0] 范围内。
    """
    if isinstance(nb_sectors, bool) or not isinstance(nb_sectors, int) or nb_sectors <= 0:
        raise FreqOfflineError(f"扇区数 nb_sectors 必须为正整数: {nb_sectors}")

    if not math.isfinite(direction) or direction < 0.0 or direction > 360.0:
        raise FreqOfflineError(f"风向角度超出有效范围 [0, 360]: {direction}")

    step = 360.0 / float(nb_sectors)
    half = step / 2.0

    # 扇区 0 (北向) 跨越 0° 边界
    if (
        direction > (360.0 - half)
        or direction < half
        or abs(direction - half) <= TOLERANCE
    ):
        return 0.0

    for i in range(1, nb_sectors):
        center = i * step
        lower = center - half
        upper = center + half
        if (lower < direction < upper) or abs(direction - upper) <= TOLERANCE or direction == upper:
            return center

    raise FreqOfflineError(f"风向角度无法归入任何扇区: {direction}")


def _validate_speed_step(speed_step: Any) -> None:
    """分箱步长必须是正有限数值；与 nb_sectors 校验同类，避免裸异常/负分箱。"""
    if (
        isinstance(speed_step, bool)
        or not isinstance(speed_step, (int, float))
        or not math.isfinite(float(speed_step))
        or float(speed_step) <= 0.0
    ):
        raise FreqOfflineError(f"分箱步长 speed_step 必须为正有限数值: {speed_step!r}")


def _validate_speed_max_bin(speed_max_bin: Any) -> None:
    """输出行过滤上限必须是正有限数值；与 speed_step 校验同风格。"""
    if (
        isinstance(speed_max_bin, bool)
        or not isinstance(speed_max_bin, (int, float))
        or not math.isfinite(float(speed_max_bin))
        or float(speed_max_bin) <= 0.0
    ):
        raise FreqOfflineError(f"输出上限 speed_max_bin 必须为正有限数值: {speed_max_bin!r}")


def _validate_max_plausible_speed(max_plausible_speed: Any) -> None:
    """合理风速护栏必须是正有限数值；NaN/Inf 会使护栏比较恒 False 而失效。"""
    if (
        isinstance(max_plausible_speed, bool)
        or not isinstance(max_plausible_speed, (int, float))
        or not math.isfinite(float(max_plausible_speed))
        or float(max_plausible_speed) <= 0.0
    ):
        raise FreqOfflineError(
            f"合理风速上限 max_plausible_speed 必须为正有限数值: {max_plausible_speed!r}"
        )


def find_speed_interval(
    speed: float, speeds_number: int, speed_step: float = 1.0
) -> float:
    """根据风速值确定所属风速箱标签（上界）。

    MUP 算法规格：
    - 静风（Calm）: 若 speed == 0 (或在 1e-5 内)，直接归入第一个风速箱 (speed_step, 如 1.0 m/s)。
    - 常规风速分箱: 第 i 箱 (i = 1..speeds_number)，区间为 ( (i-1)*step, i*step ]，左开右闭，
      含 1e-5 上界容差吸收。
    """
    _validate_speed_step(speed_step)
    if not math.isfinite(speed) or speed < 0.0:
        raise FreqOfflineError(f"风速值必须为非负有限数值: {speed}")

    if abs(speed - 0.0) <= TOLERANCE:
        return speed_step

    for i in range(1, speeds_number + 1):
        upper = float(i) * speed_step
        lower = upper - speed_step
        if (lower < speed < upper) or abs(speed - upper) <= TOLERANCE or speed == upper:
            return upper

    max_allowed = float(speeds_number) * speed_step
    raise FreqOfflineError(
        f"风速值 {speed} 超出当前最大箱上界 {max_allowed} (speeds_number={speeds_number})"
    )


def compute_speeds_number(max_speed: float, speed_step: float = 1.0) -> int:
    """计算时序所需的风速箱数量。

    MUP 算法规格（IL 2026-11-08-g3-40ms-il-antigravity.md §2.2）：
    - speedsNumber = (int)(maxSpeed / speedStep)   —— conv.i4 向零截断
    - 若 speedsNumber == 0 或 speedsNumber * speedStep < maxSpeed，则 speedsNumber += 1
    - 无任何上限截断：speedMaxBin 不参与本计算（方法体无该引用）。
    """
    _validate_speed_step(speed_step)
    if not math.isfinite(max_speed) or max_speed <= 0.0:
        return 1

    # 复审 P3-1：IL 里没有 1e-5 容差；C# 侧 maxSpeed/speedStep 是 Single，先按
    # conv.r4 折成 float32 再判，才能在整数边界上与 C# 对齐：
    #   22.000002  → f32 22.000001907 → floor 22，22 < max ⇒ +1 = 23（C# 同）
    #   11.0000001 → f32 11.0         → floor 11，11 == max ⇒ 不 +1 = 11（C# 同）
    # 金样最大风速 22.4/27.1 不受影响（已有双金样字节回归锁）。
    step_f32 = _f32(speed_step)
    max_f32 = _f32(max_speed)
    num = int(_f32(max_f32 / step_f32))
    if num == 0 or _f32(float(num) * step_f32) < max_f32:
        num += 1
    return num


def _f32(x: float) -> float:
    """模拟 C# conv.r4 单精度浮点舍入。"""
    return struct.unpack("<f", struct.pack("<f", float(x)))[0]


@dataclass
class FreqResult:
    """离线风频矩阵计算结果数据对象。"""

    nb_sectors: int
    speed_step: float
    speed_max_bin: float
    speeds_number: int
    total_count: int
    percentages: dict[float, float]
    frequencies: dict[tuple[float, float], float]  # (speed, direction) -> frequency (‰)
    dir_counts: dict[float, int] = field(default_factory=dict)
    matrix_counts: dict[tuple[float, float], int] = field(default_factory=dict)
    # 复审整改 D：落入 raw-count 行的样本数——按 C# Single（bgt.un）语义比较
    # _f32(箱标签) > _f32(speed_max_bin)（严格 >；恰等于上限标签的样本不算）。
    # 调用方应据此发告警，标记输出将含 raw-count 行。
    over_bin_count: int = 0

    def to_powershell_payload(self) -> dict[str, Any]:
        """生成传递给 tools/mup_freq.ps1 的结构化 JSON 载荷。

        数值传递采用 IEEE 754 32位单精度浮点 bit 模式（uint32），
        交由 .NET 使用 Single.ToString("R") 与 Single.ToString() 进行保真格式化，
        避免跨语言浮点转字符串引入差异。
        """
        pct_list: list[dict[str, Any]] = []
        step = 360.0 / float(self.nb_sectors)
        for i in range(self.nb_sectors):
            d = float(i) * step
            pct_val = self.percentages.get(d, 0.0)
            # 转为 32-bit float uint32 位模式
            pct_bits = struct.unpack("<I", struct.pack("<f", float(pct_val)))[0]
            pct_list.append({"direction": d, "pct_bits": pct_bits})

        matrix_list: list[dict[str, Any]] = []
        for s in range(1, self.speeds_number + 1):
            sf = float(s) * self.speed_step
            for i in range(self.nb_sectors):
                d = float(i) * step
                val = self.frequencies.get((sf, d), 0.0)
                val_bits = struct.unpack("<I", struct.pack("<f", float(val)))[0]
                matrix_list.append({
                    "speed": sf,
                    "direction": d,
                    "val_bits": val_bits,
                })

        return {
            "nb_sectors": self.nb_sectors,
            "speeds_number": self.speeds_number,
            "speed_step": self.speed_step,
            "percentages": pct_list,
            "matrix": matrix_list,
        }


def compute_frequency(
    speeds: Sequence[float],
    directions: Sequence[float],
    *,
    nb_sectors: int = 16,
    speed_step: float = 1.0,
    speed_max_bin: float = 60.0,
    max_plausible_speed: float = 150.0,
    skip_invalid: bool = False,
) -> FreqResult:
    """计算风向百分比与条件风速风频矩阵。

    前置条件（复审整改 B，仅声明、暂不实现对应逻辑）：
    - 仅适用 speedFactor=1（MESO 路径的中尺度订正系数未实现，见模块 docstring）；
    - 输入风速/风向须已按 Round(x, 2)（AwayFromZero）量化，本模块不做舍入。

    :param speeds: 风速数值序列 (m/s)
    :param directions: 风向数值序列 (度)
    :param nb_sectors: 风向扇区数（默认 16）
    :param speed_step: 风速分箱步长（默认 1.0 m/s）
    :param speed_max_bin: 输出行过滤上限（默认 60.0 m/s，与 MUP 生产实参一致）；
        分箱本身 uncapped，仅 label > speed_max_bin 的行以原始计数输出
    :param max_plausible_speed: 合理风速护栏（默认 150.0 m/s，地球实测极值
        113.3 m/s 留余量）。样本最大风速严格超过即抛 FreqOfflineError，
        不得静默钳顶；确认数据真实时可调高覆盖。
    :param skip_invalid: 是否跳过 NaN/无效值（默认 False 报错 fail-closed）
    """
    if isinstance(nb_sectors, bool) or not isinstance(nb_sectors, int) or nb_sectors <= 0:
        raise FreqOfflineError(f"扇区数 nb_sectors 必须为正整数: {nb_sectors}")

    _validate_speed_max_bin(speed_max_bin)
    speed_max_bin = float(speed_max_bin)
    _validate_max_plausible_speed(max_plausible_speed)
    max_plausible_speed = float(max_plausible_speed)

    if len(speeds) != len(directions):
        raise FreqOfflineError(
            f"风速与风向序列长度不一致: speeds={len(speeds)}, directions={len(directions)}"
        )

    clean_samples: list[tuple[float, float]] = []
    for idx, (s, d) in enumerate(zip(speeds, directions)):
        # 复审 P2-3：NaN 与 ±Inf 都按「非有限值」同等 fail-closed。此前只查
        # math.isnan，Inf 会绕过校验、被 compute_speeds_number 塌缩成 1 箱，
        # 静默产出整表错误的风频矩阵。
        if s is None or d is None or not math.isfinite(s) or not math.isfinite(d):
            if skip_invalid:
                continue
            raise FreqOfflineError(f"第 {idx} 处样本包含空值或 NaN/Inf: speed={s}, dir={d}")
        if s < 0.0:
            if skip_invalid:
                continue
            raise FreqOfflineError(f"第 {idx} 处风速为负值: {s}")
        if d < 0.0 or d > 360.0:
            if skip_invalid:
                continue
            raise FreqOfflineError(f"第 {idx} 处风向超出 [0, 360] 范围: {d}")
        clean_samples.append((float(s), float(d)))

    if not clean_samples:
        raise FreqOfflineError("没有可用于计算的有效样本")

    step_deg = 360.0 / float(nb_sectors)
    max_speed = max(s for s, d in clean_samples)
    # 复审整改 A（P2）：去截断后 speedsNumber 不再有上限，原 40 截断是一道脏数据
    # 保险。两道护栏均 fail-closed，禁止静默钳顶回退。
    if max_speed > max_plausible_speed:
        raise FreqOfflineError(
            f"样本最大风速 {max_speed} 超过合理上限 {max_plausible_speed} m/s: "
            "疑似脏数据/配置异常，不得静默钳顶（确认数据真实可调高 max_plausible_speed 覆盖）"
        )
    speeds_number = compute_speeds_number(max_speed, speed_step)
    if speeds_number * nb_sectors > MAX_FREQ_CELLS:
        raise FreqOfflineError(
            f"风频矩阵格数 {speeds_number}*{nb_sectors}={speeds_number * nb_sectors}"
            f" 超过 MAX_FREQ_CELLS={MAX_FREQ_CELLS} (speed_step 过小或风速异常): "
            "疑似脏数据/配置异常，不得静默钳顶"
        )

    # 1. 频数计数初始化
    matrix_counts: dict[tuple[float, float], int] = {}
    dir_counts: dict[float, int] = {float(i) * step_deg: 0 for i in range(nb_sectors)}
    for s in range(1, speeds_number + 1):
        sf = float(s) * speed_step
        for i in range(nb_sectors):
            matrix_counts[(sf, float(i) * step_deg)] = 0

    # 2. 遍历统计
    # IL 复核 2026-11-08 §2.5：分箱完全 uncapped——计数循环无条件先执行，每个样本
    # 恒落自然箱 ceil(V)（FindSpeedInterval 无 clamp，throw 在本链不可达）。
    # 复审整改 D：行归属判定按 C# Single（bgt.un）语义比较——
    # _f32(箱标签) > _f32(speed_max_bin)；over_bin_count 即「落入 raw-count 行的
    # 样本数」，恰等于上限标签的样本（如 60.0）不算。double 比较在 step 不可
    # 精确表示（如 0.1）时会误跳行。
    smb_f32 = _f32(speed_max_bin)
    over_bin_count = 0
    for s, d in clean_samples:
        d_bin = find_direction_interval(d, nb_sectors)
        s_bin = find_speed_interval(s, speeds_number, speed_step)
        if _f32(s_bin) > smb_f32:
            over_bin_count += 1
        matrix_counts[(s_bin, d_bin)] += 1
        dir_counts[d_bin] += 1

    total_count = len(clean_samples)

    # 3. 计算风向边缘百分比 (pct.bin)
    # 严格对齐 C# IL: (float)dirCount / (float)totalCount * 100f (单精度除法与乘法)
    percentages: dict[float, float] = {}
    for i in range(nb_sectors):
        d = float(i) * step_deg
        dc = float(dir_counts[d])
        div = _f32(dc / float(total_count))
        pct_f32 = _f32(div * 100.0)
        percentages[d] = pct_f32

    # 4. 计算风速条件频率 (freq.bin, ‰)
    # 严格对齐 C# IL（2026-11-08 复核 §2.6）: (float)cnt / (float)dirCount * 1000f；
    # 装配循环里 speedLabel > speedMaxBin 的行被 continue 跳过归一化覆写——该行
    # 保留计数阶段写入的原始计数值（MUP quirk），且 0 样本方向特判只发生在
    # 未被跳过的行上（continue 先于特判）。
    frequencies: dict[tuple[float, float], float] = {}
    for i in range(nb_sectors):
        d = float(i) * step_deg
        dc = float(dir_counts[d])
        for s in range(1, speeds_number + 1):
            sf = float(s) * speed_step
            if _f32(sf) > smb_f32:
                # >speed_max_bin 行（C# Single 比较）：原始计数经 f32 折算输出
                val_f32 = _f32(float(matrix_counts[(sf, d)]))
            elif dc == 0.0:
                # MUP 特判: 该风向无数据时，第一箱为 0.0001，其余为 0.0
                val_f32 = 0.0001 if s == 1 else 0.0
            else:
                cnt = float(matrix_counts[(sf, d)])
                div = _f32(cnt / dc)
                val_f32 = _f32(div * 1000.0)
            frequencies[(sf, d)] = val_f32

    return FreqResult(
        nb_sectors=nb_sectors,
        speed_step=speed_step,
        speed_max_bin=speed_max_bin,
        speeds_number=speeds_number,
        total_count=total_count,
        percentages=percentages,
        frequencies=frequencies,
        dir_counts=dir_counts,
        matrix_counts=matrix_counts,
        over_bin_count=over_bin_count,
    )


def serialize_offline_frequency(
    result: FreqResult,
    out_dir: Path | str,
    *,
    locale_lcid: int = 30724,
    ps_script: Optional[Path] = None,
) -> tuple[Path, Path]:
    """调用 tools/mup_freq.ps1 将计算结果序列化为 freq.bin 与 pct.bin。

    :param result: FreqResult 实例
    :param out_dir: 输出目录
    :param locale_lcid: DataSet 语言环境代码（默认 30724 zh，也可传 2052 zh-CN）
    :param ps_script: mup_freq.ps1 脚本路径（默认自动定位）
    :return: (freq.bin 路径, pct.bin 路径)
    """
    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    script = Path(ps_script) if ps_script else DEFAULT_PS_SCRIPT
    if not script.is_file():
        raise FreqOfflineError(f"未找到 PowerShell 辅助脚本: {script}")

    payload = result.to_powershell_payload()

    ps_exe = shutil.which("powershell")
    if not ps_exe:
        raise FreqOfflineError("未在系统 PATH 中找到 powershell 可执行程序")

    with tempfile.TemporaryDirectory(prefix="mup_freq_ser_") as tmp_dir:
        json_path = Path(tmp_dir) / "payload.json"
        json_path.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")

        cmd = [
            ps_exe,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-InputJson",
            str(json_path),
            "-OutDir",
            str(out_path),
            "-LocaleLcid",
            str(locale_lcid),
        ]

        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                             errors="replace",
                             # GUI（pythonw）下不弹控制台窗口
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if res.returncode != 0:
            raise FreqOfflineError(
                f"mup_freq.ps1 执行失败 (code={res.returncode}):\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
            )

    freq_path = out_path / "freq.bin"
    pct_path = out_path / "pct.bin"

    if not freq_path.is_file() or not pct_path.is_file():
        raise FreqOfflineError(f"序列化产物缺失: freq={freq_path.exists()}, pct={pct_path.exists()}")

    return freq_path, pct_path
