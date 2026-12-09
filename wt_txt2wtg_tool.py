# -*- coding: utf-8 -*-
"""功率曲线 TXT → `.wtg` 的界面无关服务层（2026-12-07）。

界面（专家模式 → 常用工具箱）只负责人选文件/填参数/展示结果；解析、校验、
生成、落盘、写后自检都在本模块，便于单测与后续 CLI 复用。

数据源与 XML 生成规则仍归 ``txt2wtg/txt2wtg_core.py``（唯一 owner）；本模块
只做「输入校验 + 安全落盘 + 用 MUP 数据层同款解析器自检」，不复制曲线格式。
"""

import importlib.util
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_CORE_PATH = os.path.join(_BASE_DIR, "txt2wtg", "txt2wtg_core.py")
_CORE = None


def _core():
    """惰性加载 txt2wtg_core（避免启动时增加无谓导入）。"""
    global _CORE
    if _CORE is None:
        if not os.path.isfile(_CORE_PATH):
            raise FileNotFoundError("未找到 txt2wtg 核心模块：{}".format(_CORE_PATH))
        spec = importlib.util.spec_from_file_location("wt_txt2wtg_core", _CORE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _CORE = module
    return _CORE


def generate_wtg_text(points, rotor_diameter, rated_power, cut_in, cut_out,
                      air_density=1.225, hub_height=120.0, manufacturer="User"):
    """纯生成入口：供其他模块复用 txt2wtg 的 XML 规则（不落盘）。

    ``points`` 为 ``[(风速, 功率, 推力系数), …]``。生成规则仍由
    ``txt2wtg/txt2wtg_core.generate_wtg`` 唯一负责，这里只做参数类型转换。
    """
    return _core().generate_wtg(
        list(points or []), float(rotor_diameter), float(rated_power),
        float(cut_in), float(cut_out), air_density=float(air_density),
        hub_height=float(hub_height),
        manufacturer=str(manufacturer or "").strip() or "User")


def default_output_path(input_path):
    """输入 TXT → 同目录同名 `.wtg`；输入为空时返回空串。"""
    text = str(input_path or "").strip().strip('"')
    if not text:
        return ""
    root, _ext = os.path.splitext(text)
    return root + ".wtg"


def guess_params_from_name(input_path):
    """从文件名粗猜机型参数（10MW_D230 → rated=10000, rotor=230）。

    只用于界面预填，用户可改；猜不到返回空 dict。不参与生成逻辑。
    """
    import re

    base = os.path.splitext(os.path.basename(str(input_path or "")))[0]
    out = {}
    match = re.search(r"(?i)(\d+(?:\.\d+)?)\s*MW", base)
    if match:
        try:
            value = float(match.group(1)) * 1000.0
            if value > 0:
                out["rated_power"] = value
        except ValueError:
            pass
    match = re.search(r"(?i)(?:^|[^A-Za-z0-9])D\s*(\d+(?:\.\d+)?)", base)
    if match:
        try:
            value = float(match.group(1))
            if value > 0:
                out["rotor_diameter"] = value
        except ValueError:
            pass
    return out


def load_curve(input_path):
    """读取并清洗三列曲线，返回 ``{ok, points, warnings, encoding, error}``。

    ``warnings`` 只做数据提示（不阻断）；无可解析点时 ``ok=False``。
    """
    path = str(input_path or "").strip().strip('"')
    if not path:
        return {"ok": False, "points": [], "warnings": [], "encoding": "", "error": "请选择 TXT 文件"}
    if not os.path.isfile(path):
        return {"ok": False, "points": [], "warnings": [], "encoding": "",
                "error": "文件不存在：{}".format(path)}
    try:
        core = _core()
        points = core.parse_txt(path, verbose=False)
        _text, encoding = core._read_text(path)
    except (OSError, UnicodeError, ValueError) as exc:
        return {"ok": False, "points": [], "warnings": [], "encoding": "",
                "error": "读取失败：{}".format(exc)}
    if not points:
        return {"ok": False, "points": [], "warnings": [], "encoding": encoding,
                "error": "没有可用数据点（需要三列：风速 功率 推力系数）"}
    return {"ok": True, "points": points, "warnings": [], "encoding": encoding,
            "error": ""}


def validate_params(rotor_diameter, rated_power, cut_in, cut_out,
                    air_density, hub_height):
    """参数范围校验；返回错误文本列表（空 = 通过）。"""
    errors = []

    def _number(name, value, low, high, allow_zero=False):
        try:
            number = float(value)
        except (TypeError, ValueError):
            errors.append("{} 不是数值".format(name))
            return None
        if number < low or (number == low and not allow_zero) or number > high:
            errors.append("{} 超出合理范围 [{}, {}]".format(name, low, high))
            return None
        return number

    _number("风轮直径", rotor_diameter, 0.1, 1000.0)
    _number("额定功率", rated_power, 0.1, 100000.0)
    ci = _number("切入风速", cut_in, 0.0, 100.0, allow_zero=True)
    co = _number("切出风速", cut_out, 0.0, 100.0, allow_zero=True)
    _number("空气密度", air_density, 0.5, 2.0)
    _number("轮毂高度", hub_height, 0.0, 500.0, allow_zero=True)
    if ci is not None and co is not None and ci >= co:
        errors.append("切入风速必须小于切出风速")
    return errors


def generate_file(input_path, output_path, rotor_diameter, rated_power,
                  cut_in=3.0, cut_out=25.0, air_density=1.225,
                  hub_height=120.0, manufacturer="User", overwrite=False):
    """解析 → 校验 → 生成 → 写后自检 → 原子替换。

    返回 dict：``{ok, path, points, warnings, encoding, backup, error, reason}``。
    ``reason`` 供界面区分 ``exists``（需询问覆盖）与真正失败。
    写后自检复用 MUP 数据层的 ``mup_turbine_import.parse_wtg``：生成的文件
    必须能被实际写库链路解析，才算成功；自检失败不会覆盖原文件。
    """
    errors = validate_params(rotor_diameter, rated_power, cut_in, cut_out,
                             air_density, hub_height)
    if errors:
        return {"ok": False, "path": "", "points": 0, "warnings": [],
                "encoding": "", "backup": "", "error": "；".join(errors),
                "reason": "params"}
    loaded = load_curve(input_path)
    if not loaded["ok"]:
        return {"ok": False, "path": "", "points": 0, "warnings": [],
                "encoding": loaded.get("encoding", ""), "backup": "",
                "error": loaded["error"], "reason": "input"}

    target = str(output_path or "").strip().strip('"')
    if not target:
        return {"ok": False, "path": "", "points": 0, "warnings": [],
                "encoding": "", "backup": "", "error": "请填写输出 .wtg 路径",
                "reason": "output"}
    if not os.path.splitext(target)[1]:
        target += ".wtg"
    if os.path.splitext(target)[1].lower() != ".wtg":
        return {"ok": False, "path": target, "points": 0, "warnings": [],
                "encoding": "", "backup": "", "error": "输出文件必须是 .wtg",
                "reason": "output"}
    source = os.path.normcase(os.path.abspath(str(input_path).strip().strip('"')))
    if os.path.normcase(os.path.abspath(target)) == source:
        return {"ok": False, "path": target, "points": 0, "warnings": [],
                "encoding": "", "backup": "", "error": "输出不能覆盖输入 TXT",
                "reason": "output"}
    if os.path.isfile(target) and not overwrite:
        return {"ok": False, "path": target, "points": len(loaded["points"]),
                "warnings": [], "encoding": loaded["encoding"], "backup": "",
                "error": "输出文件已存在", "reason": "exists"}

    core = _core()
    points = loaded["points"]
    warnings = list(core.validate_data(points, float(rated_power),
                                       float(cut_in), float(cut_out)))
    try:
        xml_text = core.generate_wtg(
            points, float(rotor_diameter), float(rated_power),
            float(cut_in), float(cut_out), air_density=float(air_density),
            hub_height=float(hub_height),
            manufacturer=str(manufacturer or "").strip() or "User")
    except ValueError as exc:
        return {"ok": False, "path": target, "points": len(points),
                "warnings": warnings, "encoding": loaded["encoding"], "backup": "",
                "error": "生成失败：{}".format(exc), "reason": "generate"}

    target_dir = os.path.dirname(os.path.abspath(target))
    try:
        os.makedirs(target_dir, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "path": target, "points": len(points),
                "warnings": warnings, "encoding": loaded["encoding"], "backup": "",
                "error": "无法创建输出目录：{}".format(exc), "reason": "output"}

    backup = ""
    if os.path.isfile(target) and overwrite:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = "{}.bak.{}".format(target, stamp)
        try:
            shutil.copy2(target, backup)
        except OSError as exc:
            return {"ok": False, "path": target, "points": len(points),
                    "warnings": warnings, "encoding": loaded["encoding"],
                    "backup": "", "error": "备份原文件失败：{}".format(exc),
                    "reason": "backup"}

    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".wtg_", suffix=".tmp",
                                        dir=target_dir)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(xml_text)
        verify_error = _verify_with_mup(tmp_path, len(points))
        if verify_error:
            return {"ok": False, "path": target, "points": len(points),
                    "warnings": warnings, "encoding": loaded["encoding"],
                    "backup": backup,
                    "error": "生成后自检失败（{}）；原文件未覆盖".format(verify_error),
                    "reason": "verify"}
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        return {"ok": False, "path": target, "points": len(points),
                "warnings": warnings, "encoding": loaded["encoding"],
                "backup": backup, "error": "写入失败：{}".format(exc),
                "reason": "write"}
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    return {"ok": True, "path": target, "points": len(points),
            "warnings": warnings, "encoding": loaded["encoding"],
            "backup": backup, "error": "", "reason": ""}


def _verify_with_mup(path, expected_points):
    """用 MUP 数据层同款解析器复核生成文件；返回错误文本或空串。"""
    try:
        from mup_turbine_import import parse_wtg
        result = parse_wtg(Path(path))
    except Exception as exc:  # noqa: BLE001 —— 自检不可用时不静默放行
        return "无法调用 MUP 解析器：{}".format(exc)
    if not getattr(result, "ok", False):
        return getattr(result, "message", "MUP 解析器拒绝该文件")
    actual = len((getattr(result, "data", {}) or {}).get("points") or [])
    if actual != int(expected_points):
        return "数据点数不一致（写入 {}，解析 {}）".format(expected_points, actual)
    return ""
