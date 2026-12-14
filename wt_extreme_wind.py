# encoding: utf-8
"""极风评估：五倍风速法与一年一遇法（基于测风塔 TIM 时序）。

口径对标 MicroSitingDecisionAnalyst `app/core/extreme_wind.py`：

* 五倍风速法
  - 经验口径：``V50 = 5.0 * 年均风速``（EWTS II）；
  - 威布尔解析口径：由 10 分钟风速做双参数 Weibull MLE，按
    ``V50 = A * [ln(N50)] ** (1/k)`` 反解，``N50 = 2,629,800``
    （50 年 × 52596 个 10 分钟段）；样本足够时优先用解析值，
    拟合失败才回退经验 5 倍。
* 一年一遇法
  - ``V1 = 年最大 10 分钟风速``，按 IEC 61400-1:2019 EWM 稳态关系
    ``V1 = 0.8 * V50`` 反推 ``V50 = 1.25 * V1``。
* 3 秒阵风：无实测阵风时按 IEC 默认 ``Ve50 = 1.4 * V50``；
  仅当界面「极风类型 = 阵风」时取 Ve50 填入。

模块只依赖标准库与仓库内的 TIM 文本解析 helper（mup_tim_convert /
mup_text_decode），不 import Qt/Tk/NumPy，便于单测和 GUI 复用。
解析失败不抛异常：``evaluate_project`` 把原因放进 ``errors``，
调用方据此回退手动输入。
"""
from __future__ import annotations

import math
import os
from typing import Any, Dict, List, Optional, Sequence

import mup_text_decode as mtd
import mup_tim_convert as timc
import mup_weather_files as mwf

#: 50 年 10 分钟段数（365.25 × 144 × 50，与参考项目 N_50_YEARS 一致）
N_50_YEARS = 2629800
#: IEC EWM 稳态关系 V1 = 0.8 × V50
ONE_YEAR_TO_50 = 1.25
#: 无实测阵风时的 IEC 默认阵风系数 Ve50 = 1.4 × V50
IEC_GUST_FACTOR = 1.4
#: Weibull MLE 最少样本数（与参考项目 metrics.fit_weibull 同口径）
MIN_WEIBULL_SAMPLES = 50
#: 10 分钟平均风速的物理上限；超出视为传感器故障码，不参与评估
MAX_PHYSICAL_SPEED = 60.0

_METHOD_KEYS = ("five_times", "one_year")
_METHOD_NAMES = {"five_times": "五倍风速法", "one_year": "一年一遇法"}

# 文件解析缓存：{(绝对路径, mtime_ns, size): layers}。GUI 每次打开详细设置都会
# 评估一次；TIM 文件一年数据约 5 万行，缓存后重复打开不再重复解析。
# 上限 8 份，避免长时间运行切换很多项目后无界增长。
_LAYER_CACHE: Dict[tuple, List[Dict[str, Any]]] = {}
_LAYER_CACHE_LIMIT = 8


def _cache_key(path: str) -> tuple:
    stat = os.stat(path)
    return (os.path.abspath(path), stat.st_mtime_ns, stat.st_size)


def parse_tim_speeds(path: Any) -> List[Dict[str, Any]]:
    """解析 Windographer 文本 TIM，返回每个风速通道的 10 分钟序列。

    返回 ``[{"height": float|None, "header": str, "speeds": [float, ...]}, ...]``。
    只保留可解析、有限、0..60 m/s 的样本；内部二进制 .tim 与无法识别表头的文件
    抛 ``ValueError``（由 evaluate_project 收敛为 errors，不向上冒泡）。
    """
    text_path = str(path or "").strip()
    if not text_path or not os.path.isfile(text_path):
        raise ValueError("TIM 文件不存在: {}".format(text_path or "（空路径）"))
    if timc.is_internal_tim(text_path):
        raise ValueError("内部二进制 .tim 不支持直接评估: {}".format(
            os.path.basename(text_path)))
    try:
        key = _cache_key(text_path)
    except OSError as exc:
        raise ValueError("TIM 文件不可读: {}".format(exc)) from exc
    cached = _LAYER_CACHE.get(key)
    if cached is not None:
        return cached

    try:
        text = mtd.read_text_auto(text_path)[0]
    except (OSError, mtd.TextDecodeError) as exc:
        raise ValueError("TIM 文件解码失败: {}".format(exc)) from exc
    lines = text.splitlines()
    layout = timc.tim_header_layout(lines)
    if layout is None:
        raise ValueError("TIM 表头识别失败（缺少 Date/Time 行）")
    header_index, separator, headers = layout
    speed_columns = timc.speed_header_indices(headers)
    if not speed_columns:
        raise ValueError("TIM 表头里识别不到风速列（m/s / Anem / Speed）")

    layers = [{
        "height": timc.header_height(headers[col]),
        "header": headers[col],
        "column": col,
        "speeds": [],
    } for col in speed_columns]
    last_col = max(speed_columns)
    for line in lines[header_index + 1:]:
        parts = timc.split_tim_row(line, separator)
        if len(parts) <= last_col:
            continue
        for layer in layers:
            try:
                value = float(parts[layer["column"]])
            except (ValueError, IndexError):
                continue
            if math.isfinite(value) and 0.0 <= value <= MAX_PHYSICAL_SPEED:
                layer["speeds"].append(value)

    result = [layer for layer in layers if layer["speeds"]]
    if not result:
        raise ValueError("TIM 没有有效风速样本")
    for layer in result:
        layer.pop("column", None)
    if len(_LAYER_CACHE) >= _LAYER_CACHE_LIMIT:
        _LAYER_CACHE.pop(next(iter(_LAYER_CACHE)))
    _LAYER_CACHE[key] = result
    return result


def fit_weibull(speeds: Sequence[float]) -> Optional[Dict[str, float]]:
    """双参数 Weibull MLE（Windographer 口径），返回 ``{"a", "k"}`` 或 None。

    迭代式与参考项目 ``metrics.fit_weibull_mle_windographer`` 一致：
    ``k = 1 / (Σ v^k·ln v / Σ v^k − mean(ln v))``，初值 2、相对容差 0.1%、
    最多 100 次、k 上限 10；尺度参数 ``A = (mean(v^k)) ** (1/k)``。
    """
    valid = [float(v) for v in speeds
             if math.isfinite(float(v)) and float(v) > 0.0]
    n = len(valid)
    if n < MIN_WEIBULL_SAMPLES:
        return None
    mean = math.fsum(valid) / n
    variance = math.fsum((v - mean) ** 2 for v in valid) / (n - 1)
    if variance <= (1e-9 * max(1.0, mean)) ** 2:
        return None

    ln_v = [math.log(v) for v in valid]
    mean_ln_v = math.fsum(ln_v) / n
    k = 2.0
    for _ in range(100):
        try:
            vk = [v ** k for v in valid]
            sum_vk = math.fsum(vk)
        except (OverflowError, ValueError):
            return None
        if sum_vk <= 0.0 or not math.isfinite(sum_vk):
            break
        ratio = math.fsum(x * y for x, y in zip(vk, ln_v)) / sum_vk
        denom = ratio - mean_ln_v
        if denom <= 0.0 or not math.isfinite(denom):
            break
        k_new = 1.0 / denom
        if not math.isfinite(k_new) or k_new <= 0.0:
            break
        k_new = min(k_new, 10.0)
        relative = abs(k_new - k) / k
        k = k_new
        if relative < 1e-3:
            break

    if not (math.isfinite(k) and k > 0.0):
        return None
    try:
        a = (math.fsum(v ** k for v in valid) / n) ** (1.0 / k)
    except (OverflowError, ValueError, ZeroDivisionError):
        return None
    if not (math.isfinite(a) and a > 0.0):
        return None
    return {"a": float(a), "k": float(k)}


def assess_speeds(speeds: Sequence[float]) -> Optional[Dict[str, Any]]:
    """单个风速通道的极风评估；无有效样本返回 None。"""
    valid = [float(v) for v in speeds
             if math.isfinite(float(v)) and float(v) >= 0.0]
    if not valid:
        return None
    n = len(valid)
    mean_speed = math.fsum(valid) / n
    max_speed = max(valid)
    five_empirical = 5.0 * mean_speed

    fit = fit_weibull(valid)
    if fit is not None:
        five_weibull = fit["a"] * math.log(N_50_YEARS) ** (1.0 / fit["k"])
        five_value = five_weibull
    else:
        five_weibull = None
        five_value = five_empirical

    one_year_value = ONE_YEAR_TO_50 * max_speed
    return {
        "sample_count": n,
        "mean_speed": mean_speed,
        "max_speed": max_speed,
        "weibull_a": fit["a"] if fit else None,
        "weibull_k": fit["k"] if fit else None,
        "five_times_empirical": five_empirical,
        "five_times_weibull": five_weibull,
        "five_times_v50": five_value,
        "five_times_ve50": five_value * IEC_GUST_FACTOR,
        "one_year_v1": max_speed,
        "one_year_v50": one_year_value,
        "one_year_ve50": one_year_value * IEC_GUST_FACTOR,
    }


#: 项目目录兜底扫描时跳过的子目录：输出目录里有大量文件且与输入无关。
_SKIP_WALK_DIRS = {"04-WT输出", ".git", "__pycache__", "release_out"}


def _mast_name_in_filename(name: str, mast: str) -> bool:
    """文件名是否含完整的塔名（前后不能紧邻字母/数字，避免 CS1801 串 CS18010）。"""
    lower_name = str(name or "").lower()
    lower_mast = str(mast or "").strip().lower()
    if not lower_name or not lower_mast:
        return False
    start = lower_name.find(lower_mast)
    while start >= 0:
        end = start + len(lower_mast)
        before_ok = start == 0 or not lower_name[start - 1].isalnum()
        after_ok = end == len(lower_name) or not lower_name[end].isalnum()
        if before_ok and after_ok:
            return True
        start = lower_name.find(lower_mast, start + 1)
    return False


def find_project_tim(work_dir: Any, mast_name: str) -> str:
    """在项目目录里按测风塔名兜底查找文本 TIM。

    已构建项目常把 ``-tim.txt`` 留在 ``00-原始输入``，而 ``summary.mast_data``
    的 ``tim`` 指向 ``03-WT输入``（那里没有 TIM）。此时按塔名在
    ``00-原始输入`` 与项目根下浅层扫描（深度 < 3），命中即返回绝对路径；
    找不到返回空串。
    """
    root = str(work_dir or "").strip()
    mast = str(mast_name or "").strip()
    if not root or not mast or not os.path.isdir(root):
        return ""
    roots = []
    raw = os.path.join(root, "00-原始输入")
    if os.path.isdir(raw):
        roots.append(raw)
    roots.append(root)
    for base in roots:
        for dirpath, dirnames, filenames in os.walk(base):
            relative = os.path.relpath(dirpath, base)
            depth = 0 if relative == "." else relative.count(os.sep) + 1
            if depth >= 3:
                dirnames[:] = []
            else:
                dirnames[:] = [name for name in dirnames
                               if name not in _SKIP_WALK_DIRS]
            for name in filenames:
                if mwf.weather_file_kind(name) != "mast-txt":
                    continue
                if mwf.mast_name_prefix_matches(name, mast) \
                        or _mast_name_in_filename(name, mast):
                    return os.path.join(dirpath, name)
    return ""


def evaluate_project(mast_data: Any, work_dir: Any = "") -> Dict[str, Any]:
    """评估项目全部测风塔的 TIM，返回两种方法各自的最大值。

    ``mast_data`` 接受 ``summary["mast_data"]`` 的列表形式
    （``[{"mastName": ..., "tim": ...}, ...]``）或 ``{mastName: {...}}`` 字典。
    每座塔、每个测量高度分别评估；方法的取值 = 所有结果中的最大值
    （与参考项目「全场包络取最大」口径一致）。

    ``work_dir`` 非空时，``tim`` 为空或解析失败的塔会按塔名在项目目录
    （优先 ``00-原始输入``）兜底查找文本 TIM，兼容已构建项目只保留
    原始 TIM 的情况。
    """
    if isinstance(mast_data, dict):
        entries = []
        for name, item in mast_data.items():
            row = dict(item or {})
            row.setdefault("mastName", name)
            entries.append(row)
    else:
        entries = list(mast_data or [])

    rows: List[Dict[str, Any]] = []
    errors: List[str] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        mast = str(item.get("mastName") or "").strip() or "未命名测风塔"
        tim_path = str(item.get("tim") or "").strip()
        layers: Optional[List[Dict[str, Any]]] = None
        last_error = ""
        if tim_path:
            try:
                layers = parse_tim_speeds(tim_path)
            except ValueError as exc:
                last_error = str(exc)
        else:
            last_error = "没有 tim 文件"
        if layers is None:
            fallback = find_project_tim(work_dir, mast)
            if fallback and os.path.normcase(fallback) != os.path.normcase(
                    tim_path):
                try:
                    layers = parse_tim_speeds(fallback)
                except ValueError as exc:
                    last_error = "{}（兜底 {}）".format(
                        exc, os.path.basename(fallback))
        if layers is None:
            errors.append("{}: {}".format(mast, last_error))
            continue
        for layer in layers:
            assessment = assess_speeds(layer["speeds"])
            if assessment is None:
                continue
            row = {
                "mast": mast,
                "height": layer.get("height"),
                "header": layer.get("header") or "",
            }
            row.update(assessment)
            rows.append(row)

    result: Dict[str, Any] = {
        "rows": rows,
        "errors": errors,
        "mast_count": len({row["mast"] for row in rows}),
        "layer_count": len(rows),
    }
    for method in _METHOD_KEYS:
        key = method + "_v50"
        values = [row[key] for row in rows if row.get(key) is not None]
        best = max(values) if values else None
        result[method + "_v50"] = best
        result[method + "_ve50"] = (
            best * IEC_GUST_FACTOR if best is not None else None)
    return result


def method_value(result: Dict[str, Any], method: str,
                 gust: bool = False) -> Optional[float]:
    """按方法与极风类型取填入值；无评估结果返回 None。"""
    if method not in _METHOD_KEYS:
        return None
    key = method + ("_ve50" if gust else "_v50")
    value = (result or {}).get(key)
    return float(value) if value is not None else None


def format_evaluation(result: Dict[str, Any], method: str,
                      gust: bool = False) -> str:
    """生成界面「评估依据」一行文案；无数据时说明回退原因。"""
    rows = (result or {}).get("rows") or []
    if not rows:
        text = "未找到可用的测风塔 tim 时序数据，请手动输入。"
        errors = (result or {}).get("errors") or []
        if errors:
            text += "（" + "；".join(str(item) for item in errors[:2]) + "）"
        return text
    if method not in _METHOD_KEYS:
        return ("手动输入；参考评估：五倍风速法最大值 {:.1f} m/s，"
                "一年一遇法最大值 {:.1f} m/s").format(
                    result["five_times_v50"], result["one_year_v50"])

    key = method + "_v50"
    per_mast: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        value = row.get(key)
        if value is None:
            continue
        mast = row.get("mast") or "测风塔"
        if mast not in per_mast or value > per_mast[mast][key]:
            per_mast[mast] = row
    if not per_mast:
        return "未找到可用的测风塔 tim 时序数据，请手动输入。"

    pieces = []
    for mast, row in sorted(
            per_mast.items(), key=lambda item: -(item[1].get(key) or 0.0)):
        height = row.get("height")
        height_text = "{:.0f} m".format(height) if height else "未标高度"
        if method == "five_times":
            detail = "年均 {:.2f} m/s，k={}".format(
                row["mean_speed"],
                "{:.2f}".format(row["weibull_k"])
                if row.get("weibull_k") else "—")
            if row.get("mean_speed"):
                detail += "，解析倍数 {:.2f}×".format(
                    row["five_times_v50"] / row["mean_speed"])
        else:
            detail = "年最大 {:.1f} m/s".format(row["one_year_v1"])
        pieces.append("{} {}（{}）→ {:.1f} m/s".format(
            mast, height_text, detail, row[key]))

    best = max(row[key] for row in per_mast.values())
    text = "{}：{}。取最大值 {:.1f} m/s".format(
        _METHOD_NAMES[method], "；".join(pieces), best)
    if gust:
        text += "；当前类型=阵风，按 IEC Ve50=1.4×V50={:.1f} m/s 填入".format(
            best * IEC_GUST_FACTOR)
    else:
        text += "（10 分钟平均风速口径）"
    errors = (result or {}).get("errors") or []
    if errors:
        text += "；跳过：" + "；".join(str(item) for item in errors[:2])
    return text
