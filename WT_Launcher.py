# encoding: utf-8

import json
import glob
import hashlib
import math
import importlib.util
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import re
import tkinter as tk
import zipfile
import uuid
import ctypes
import contextlib
import io
from datetime import datetime
from tkinter import filedialog, messagebox, simpledialog, ttk

import wt_dpi
import wt_theme
import wt_logging
import wt_log_query
import wt_wheel_router
from flow_excel_io import (
    DEFAULT_FLOW_XLSX,
    audit_flow_excel_roundtrip,
    export_flow_to_excel,
    load_flow_payload_from_excel,
)
from flow_recorder_converter import convert_recorder_script_to_flow
from pywinauto import Desktop
from WT_Flow_Editor import sync_flow_package_registry
from wt_action_schema import ALLOWED_RELATIVE_REGION_ANCHORS
from wt_flow_validation import validate_flow_definition
from wt_flow_editor_utils import normalize_control_window_title
import wt_task_queue_window
import wt_queue_selfcheck
import wt_project_workdir_parser
import wt_wizard_defaults as wwd
import mup_environment_plan as mep
import mup_input_contract
import mup_section_readiness
import mup_sql
import wt_simple_options
import wt_mast_config_xml
import wt_ui_state
from wt_flow_graph import FlowGraphWindow


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
AUTOMATION_SCRIPT = os.path.join(BASE_DIR, "WT_AUT_recorded.py")
TEMPLATE_BUILDER_SCRIPT = os.path.join(BASE_DIR, "build_image_template_library.py")
CONTROL_MAP_BUILDER_SCRIPT = os.path.join(BASE_DIR, "build_control_map_library.py")
FLOW_EDITOR_SCRIPT = os.path.join(BASE_DIR, "WT_Flow_Editor.py")
FLOW_DEFINITION_FILE = os.path.join(BASE_DIR, "workspace", "flow_definition.json")
FLOW_PACKAGE_STORE_DIR = os.path.join(BASE_DIR, "flow_packages")
FLOW_PACKAGE_REGISTRY_FILE = os.path.join(FLOW_PACKAGE_STORE_DIR, "flow_package_registry.json")
FLOW_EDITOR_STARTUP_SIGNAL = os.path.join(BASE_DIR, "flow_editor_startup.signal")
PROJECT_CONFIG_RESOURCE = os.path.join(BASE_DIR, "resources", "project_config.resource")
LOG_FILE = os.path.join(BASE_DIR, "wt_automation.log")
# 「运行日志」页保留的行数上限。比监视器窗口（400 行）大得多 ——
# 监视器是小号常驻窗（只看最近动态），总控台是主窗口，用户需要一次运行的完整上下文
# 才能用过滤条筛出某个步骤/某个错误，故取 2000 行（111 步运行约 350 行，含 DEBUG 也够用）。
LOG_VIEW_MAX_LINES = 2000
TEMPLATE_ROOT_DIR = os.path.join(BASE_DIR, "image_templates")
CONTROL_MAP_DIR = os.path.join(BASE_DIR, "control_maps")
TEMPLATE_INDEX_FILE = os.path.join(TEMPLATE_ROOT_DIR, "templates_index.json")
TEMPLATE_DIR = os.path.join(TEMPLATE_ROOT_DIR, "projection")
LOG_ARCHIVE_DIR = os.path.join(BASE_DIR, "debug_archives")
RUN_REPORT_DIR = os.path.join(BASE_DIR, "logs", "run_reports")
LAST_RUN_REPORT_FILE = os.path.join(BASE_DIR, "logs", "last_run_report.json")
LAUNCHER_STATE_FILE = os.path.join(BASE_DIR, "launcher_state.json")
# UI-TARS 桌面端仓库默认位置：按当前用户主目录推导（写死 C:\Users\<某人> 换机即失效，
# 且属「本机绝对路径入库」）；仍可被 launcher_state / 环境变量 / project_settings 覆盖。
DEFAULT_UI_TARS_REPO_ROOT = os.path.join(os.path.expanduser("~"), "UI-TARS-desktop")
DEFAULT_UI_TARS_CONFIG = os.path.join(os.path.expanduser("~"), ".ui-tars-cli.json")
MAX_RECENT_MODELS = 8
DEFAULT_RECORDER_DIR = r"D:\Pywinauto Recorder\pywinauto_recorder"
DEFAULT_RECORDER_SCRIPT = "pywinauto_recorder.py"
SERVER_MONITOR_SCRIPT = os.path.join(BASE_DIR, "wt_server_monitor.py")
SERVER_MONITOR_DEFAULT_URL = "http://127.0.0.1:8767"
SERVER_MONITOR_PORT = 8767
TASK_SERVER_SCRIPT = os.path.join(BASE_DIR, "wt_task_server.py")
TASK_SERVER_DEFAULT_URL = "http://127.0.0.1:8768"
TASK_SERVER_PORT = 8768
# 服务器一键会话修复（原 服务器一键会话修复.bat 的 2-4 步，收编进总控台按钮）
SESSION_DIAGNOSE_SCRIPT = os.path.join(BASE_DIR, "diagnose_session.py")
QUEUE_SELFCHECK_SCRIPT = os.path.join(BASE_DIR, "wt_queue_selfcheck.py")
SERVER_GM_EXE_FIX_SCRIPT = os.path.join(BASE_DIR, "fix_server_gm_exe.py")
FLOW_DEFINITION_ENV_KEY = "WT_FLOW_DEFINITION_FILE"
RECORDER_LAUNCH_CMD_FILE = os.path.join(BASE_DIR, "_launch_pywinauto_recorder.cmd")
_PYAUTOGUI_MODULE = None
_PYAUTOGUI_IMPORT_ERROR = None


class _SimpleGateCancelled(Exception):
    """Simple 段间完成门被「停止排队」打断（后台线程内控制流信号，不外泄）。"""


class _SimpleGateAborted(Exception):
    """完成门被外部证据判定"不可能完成"（如 DB 报取消）——提前 fail-closed，不等超时。

    与 `_SimpleGateCancelled` 区分：那个是用户停队列，发布 state=cancelled；
    这个说明**计算本身**被取消，门按 failed 返回，每号状态仍是 cancelled。
    """

    def __init__(self, reason=""):
        Exception.__init__(self, reason)
        self.reason = str(reason or "")


def _completion_gate_module():
    """完成门模块（惰性导入；单测可替换此函数注入脚本化门）。"""
    import mup_completion
    return mup_completion


def _compute_wait_module():
    """DB 状态面等待器（惰性导入；单测可替换此函数注入脚本化等待器）。"""
    import mup_compute_wait
    return mup_compute_wait


def _weather_source_db() -> str:
    """数据层录入的时序来源库（tim_from 的内部 .tim 从哪个库取，见
    mup_weather_import.resolve_internal_tim）：MUP_SOURCE_DB 显式指定（内网生产库
    设为 MUPDB），缺省回落 mup_sql.default_db_name()（本机即 MUPLocalDb，行为不变）。
    """
    return (os.environ.get("MUP_SOURCE_DB") or "").strip() or mup_sql.default_db_name()


# 综合门 LocalDB 只读探测的统一入口（P1-10）：可执行文件/实例/库名/认证全部走 mup_sql，
# 不再写死 (localdb)\Meteodyn + MUPLocalDb。失败原因词表：
#   sqlcmd_missing   —— 未配置 MUP_SQLCMD 且自动发现（PATH / 默认安装路径）也找不到，
#                      或运行期可执行文件消失（FileNotFoundError/OSError）；
#   sql_config_error —— MUP_SQLCMD 指向不存在文件、MUP_SQL_USER/MUP_SQL_PASSWORD_FILE
#                      只设一半、密码文件不可读等 mup_sql 抛出的 RuntimeError；
#   timeout          —— 子进程超过探测窗口；
#   exit_code        —— sqlcmd 正常退出但返回码非 0。
_SIMPLE_DB_TIMEOUT_SECONDS = 5


def _simple_run_db_query(sql, column_sep=None, timeout=_SIMPLE_DB_TIMEOUT_SECONDS):
    """综合门 LocalDB 只读查询的最小执行器（模块级，便于单测与接线层复用）。

    唯一 SQL 出口 = `mup_sql.run_sql`：尊重 `MUP_SQL_BACKEND=sqlcmd|dotnet`，
    内网无 sqlcmd 时走 .NET SqlClient（PowerShell）后端。`column_sep` 仅为调用方
    契约保留（`run_sql` 固定 `|` 分列），传其它值说明调用方越界，直接报错。

    返回 (stdout, error)：error == "" 表示成功；失败时 error 以原因词表 token 开头
    （sqlcmd_missing / sql_config_error / timeout / exit_code），后缀带人读上下文。
    密码只经环境变量/凭据文件传递，不出现在 argv 与返回值里。
    """
    if column_sep not in (None, "|"):
        raise ValueError("column_sep 仅支持 '|'（mup_sql.run_sql 的固定契约）")
    try:
        backend = mup_sql.sql_backend()
    except RuntimeError as exc:
        return "", "sql_config_error: %s" % exc
    try:
        ok, stdout, stderr = mup_sql.run_sql(
            mup_sql.default_db_name(), sql, timeout=int(timeout))
    except RuntimeError as exc:
        # MUP_SQLCMD 显式配置坏了 → 配置错误；未配置且到处找不到 → 缺失。
        # dotnet 后端没有 sqlcmd 可谈，配置/脚本问题一律算配置错误。
        configured = os.environ.get("MUP_SQLCMD", "").strip()
        token = ("sql_config_error"
                 if (configured or backend == mup_sql.SQL_BACKEND_DOTNET)
                 else "sqlcmd_missing")
        return "", "%s: %s" % (token, exc)
    if ok:
        return stdout or "", ""
    detail = str(stderr or "").strip()
    low = detail.lower()
    if "timed out" in low:
        return "", "timeout: %s" % (detail or "SQL execution timed out")
    if ("winerror" in low or "no such file" in low or "cannot find" in low
            or "not recognized" in low):
        token = ("sql_config_error"
                 if backend == mup_sql.SQL_BACKEND_DOTNET else "sqlcmd_missing")
        return "", "%s: %s" % (token, detail)
    return "", "exit_code: %s" % (detail or "SQL execution failed")


def _inject_mast_config_xml_override(flow_path, text_ovr, rc, log_fn=None):
    """「配置导入」链路专用：按塔生成/覆盖导入配置 XML，并把其路径注入 text_overrides。

    仅当 flow 副本含默认配置文本（DEFAULT_MAST_CONFIG_XML_TEXT）时生效；
    普通链路不含该文本则原样返回 text_ovr（零副作用）。
    返回合并后的 text_overrides。
    """
    try:
        if not flow_path or not os.path.isfile(flow_path):
            return text_ovr
        with open(flow_path, "r", encoding="utf-8", errors="ignore") as fobj:
            blob = fobj.read(2 ** 20)
    except OSError:
        return text_ovr
    # flow 是 JSON：反斜杠路径在文件里以 \\ 转义存储；需用 ensure_ascii=False
    # 保留中文原样后再取转义字面，才能与文件文本匹配。
    _needle_json = json.dumps(wt_mast_config_xml.DEFAULT_MAST_CONFIG_XML_TEXT, ensure_ascii=False)[1:-1]
    if _needle_json not in blob:
        return text_ovr
    mast = str((rc or {}).get("mastName", "") or "").strip()
    tim = str((rc or {}).get("mastImportFilePath", "") or "").strip()
    hub = str((rc or {}).get("hubHeight", "") or "").strip()
    if not (mast and tim and hub) or not os.path.isfile(tim):
        if log_fn:
            try:
                log_fn("配置导入链路：缺 mast/tim/hub 参数，跳过 XML 生成 mast={}".format(mast or "?"))
            except TypeError:
                pass
        return text_ovr
    try:
        xml_path = wt_mast_config_xml.save_mast_config_xml(
            tim, mast, hub, output_dir=os.path.dirname(tim)
        )
    except Exception as exc:
        if log_fn:
            try:
                log_fn("生成测风塔配置 XML 失败 mast={}: {}".format(mast, exc), "warning")
            except TypeError:
                pass
        return text_ovr
    if not xml_path:
        return text_ovr
    if log_fn:
        try:
            log_fn("已生成/覆盖导入配置 XML: {}".format(xml_path))
        except TypeError:
            pass
    _ovr = dict(text_ovr or {})
    _ovr[wt_mast_config_xml.DEFAULT_MAST_CONFIG_XML_TEXT] = xml_path
    return _ovr


def load_project_settings():
    settings = {}
    if not os.path.exists(PROJECT_CONFIG_RESOURCE):
        return settings

    try:
        with open(PROJECT_CONFIG_RESOURCE, "r", encoding="utf-8", errors="ignore") as file_obj:
            for raw_line in file_obj:
                line = raw_line.strip()
                if not line.startswith("${") or "}" not in line:
                    continue
                key_end = line.find("}")
                key = line[2:key_end]
                value = line[key_end + 1 :].strip()
                if value:
                    settings[key] = value.replace("\\\\", "\\")
    except OSError:
        return settings

    return settings


def get_pyautogui():
    global _PYAUTOGUI_MODULE, _PYAUTOGUI_IMPORT_ERROR
    if _PYAUTOGUI_MODULE is not None:
        return _PYAUTOGUI_MODULE, None
    if _PYAUTOGUI_IMPORT_ERROR is not None:
        return None, _PYAUTOGUI_IMPORT_ERROR
    try:
        import pyautogui as imported_pyautogui

        _PYAUTOGUI_MODULE = imported_pyautogui
        return _PYAUTOGUI_MODULE, None
    except Exception as exc:
        _PYAUTOGUI_IMPORT_ERROR = exc
        return None, exc


def load_json_file(file_path):
    if not file_path or not os.path.exists(file_path):
        return None, f"未找到配置文件：{file_path}"
    try:
        with open(file_path, "r", encoding="utf-8") as file_obj:
            return json.load(file_obj), None
    except Exception as exc:
        return None, f"读取配置失败：{exc}"


def save_json_file(file_path, payload):
    tmp_path = file_path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as file_obj:
            json.dump(payload, file_obj, ensure_ascii=False, indent=2)
        os.replace(tmp_path, file_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _read_log_tail(path, max_lines=20):
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as file_obj:
            lines = file_obj.read().splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


def load_flow_runtime_config(flow_definition_path=None):
    payload, _error = load_json_file(flow_definition_path or FLOW_DEFINITION_FILE)
    payload = payload or {}
    runtime_config = payload.get("runtimeConfig", {}) if isinstance(payload, dict) else {}
    if not isinstance(runtime_config, dict):
        runtime_config = {}
    return {
        "gmExe": str(runtime_config.get("gmExe", "")).strip() or DEFAULT_GM_EXE,
        "sourceFilePath": str(runtime_config.get("sourceFilePath", "")).strip() or DEFAULT_SOURCE_FILE_PATH,
        "outputDir": str(runtime_config.get("outputDir", "")).strip() or DEFAULT_OUTPUT_DIR,
        "projectionFilePath": str(runtime_config.get("projectionFilePath", "")).strip() or DEFAULT_PROJECTION_FILE_PATH,
    }


def _normalize_flow_payload(payload):
    payload = payload if isinstance(payload, dict) else {}
    runtime_config = payload.get("runtimeConfig", {})
    flow_packages = payload.get("flowPackages", [])
    steps = payload.get("steps", [])
    if not isinstance(runtime_config, dict):
        runtime_config = {}
    if not isinstance(flow_packages, list):
        flow_packages = []
    if not isinstance(steps, list):
        steps = []
    steps = [item for item in steps if isinstance(item, dict)]
    for step in steps:
        controls = step.get("controls")
        if isinstance(controls, list):
            for control in controls:
                normalize_control_window_title(control)
    return {
        "runtimeConfig": runtime_config,
        "flowPackages": [item for item in flow_packages if isinstance(item, dict)],
        "steps": steps,
        "sourceDefinitionPath": str(payload.get("sourceDefinitionPath", "")).strip(),
    }


def _has_flow_content(payload):
    normalized = _normalize_flow_payload(payload)
    return bool(normalized["flowPackages"] or normalized["steps"])


def _build_flow_package_map(flow_packages):
    package_map = {}
    for package in flow_packages:
        if not isinstance(package, dict):
            continue
        package_id = str(package.get("id", "")).strip()
        if package_id:
            package_map[package_id] = package
    return package_map


def _build_step_map(steps):
    step_map = {}
    for step in steps:
        if not isinstance(step, dict):
            continue
        step_id = str(step.get("id", "")).strip()
        if step_id:
            step_map[step_id] = step
    return step_map


def _collect_package_refs(steps):
    package_ids = []
    seen_package_ids = set()
    for step in steps:
        if not isinstance(step, dict):
            continue
        package_id = str(step.get("packageRef", "")).strip()
        if not package_id or package_id in seen_package_ids:
            continue
        package_ids.append(package_id)
        seen_package_ids.add(package_id)
    return package_ids


def _collect_package_step_ids(flow_packages):
    step_ids = []
    seen_step_ids = set()
    for package in flow_packages:
        if not isinstance(package, dict):
            continue
        for item in package.get("stepIds", []):
            step_id = str(item).strip()
            if not step_id or step_id in seen_step_ids:
                continue
            step_ids.append(step_id)
            seen_step_ids.add(step_id)
    return step_ids


def _merge_target_with_registry(target_payload, registry_payload):
    normalized_target = _normalize_flow_payload(target_payload)
    normalized_registry = _normalize_flow_payload(registry_payload)
    if not _has_flow_content(normalized_target):
        return normalized_registry

    merged_runtime = dict(normalized_registry.get("runtimeConfig", {}))
    merged_runtime.update(normalized_target.get("runtimeConfig", {}))

    target_packages = normalized_target.get("flowPackages", [])
    registry_package_map = _build_flow_package_map(normalized_registry.get("flowPackages", []))
    merged_packages = list(target_packages)
    existing_package_ids = {str(package.get("id", "")).strip() for package in target_packages if str(package.get("id", "")).strip()}
    for package_id in _collect_package_refs(normalized_target.get("steps", [])):
        if package_id in existing_package_ids:
            continue
        registry_package = registry_package_map.get(package_id)
        if isinstance(registry_package, dict):
            merged_packages.append(registry_package)
            existing_package_ids.add(package_id)

    target_steps = normalized_target.get("steps", [])
    registry_step_map = _build_step_map(normalized_registry.get("steps", []))
    merged_steps = list(target_steps)
    existing_step_ids = {str(step.get("id", "")).strip() for step in target_steps if str(step.get("id", "")).strip()}
    for step_id in _collect_package_step_ids(merged_packages):
        if step_id in existing_step_ids:
            continue
        registry_step = registry_step_map.get(step_id)
        if isinstance(registry_step, dict):
            merged_steps.append(registry_step)
            existing_step_ids.add(step_id)

    return {
        "runtimeConfig": merged_runtime,
        "flowPackages": merged_packages,
        "steps": merged_steps,
        "sourceDefinitionPath": normalized_target.get("sourceDefinitionPath", "") or normalized_registry.get("sourceDefinitionPath", ""),
    }


def load_effective_flow_payload(flow_definition_path=None):
    target_path = flow_definition_path or FLOW_DEFINITION_FILE
    target_payload, _target_error = load_json_file(target_path)
    normalized_target = _normalize_flow_payload(target_payload)
    registry_payload, _registry_error = load_json_file(FLOW_PACKAGE_REGISTRY_FILE)
    normalized_registry = _normalize_flow_payload(registry_payload)
    if _has_flow_content(normalized_target):
        merged_payload = _merge_target_with_registry(normalized_target, normalized_registry)
        source_definition_path = normalized_registry.get("sourceDefinitionPath", "") if _has_flow_content(normalized_registry) else ""
        return merged_payload, target_path, source_definition_path
    if _has_flow_content(normalized_registry):
        source_definition_path = normalized_registry.get("sourceDefinitionPath", "")
        return normalized_registry, FLOW_PACKAGE_REGISTRY_FILE, source_definition_path

    return normalized_target, target_path, ""


def validate_effective_flow_payload(flow_definition_path=None):
    payload, effective_path, source_definition_path = load_effective_flow_payload(flow_definition_path)
    validation_errors = validate_flow_definition(payload)
    return payload, effective_path, source_definition_path, validation_errors


def validate_imported_flow_payload_or_raise(payload, source_label="导入流程"):
    normalized_payload = _normalize_flow_payload(payload)
    validation_errors = validate_flow_definition(normalized_payload)
    if validation_errors:
        raise ValueError(f"{source_label}校验未通过：\n- " + "\n- ".join(validation_errors[:12]))
    return normalized_payload


# 综合数据层「高级映射」输入的解析（2026-11-13 接线写者 seed 多塔/多机型参数；
# 2026-11-13 同日补 P1-5 极风忽略方向与 P1-4 信任系数/权重区）：
# 键名与 Excel synthesis sheet 的对应列同名，值是 SynthesisSpec 的关键字实参名
# （构造参数以写者签名为准）。键名白名单、重复键、空段/空项由本解析器 fail-closed；
# 元素/气象是否存在、高度是否唯一、三参数是否同给等库内语义仍归写者
# spec.validate() 与 build 阶段，Launcher 不复制第二套判定。
SYNTHESIS_ADVANCED_MAPPING_KEYS = {
    "element-types": "element_type",
    "element-climatology": "element_climatology",
    "element-height": "element_height",
    "element-use-turbulence": "element_use_turbulence",
    "temporal-elements": "temporal_element",
    # 2026-11-24（W12 综合绘图默认机型）：每绘图元素挂哪个默认机型。列名/键名与
    # Excel synthesis sheet 同名、写者 flag 名单数（--mapping-type，可重复）；
    # 单机型配置可留空由写者自动挂，多机型未给全由写者 fail-closed。
    "mapping-types": "mapping_type",
    "ignore-dirs": "extreme_wind_ignore_dirs",
    "zone-name": "weighting_zone_name",
    "zone-weights": "weighting_zone_weights",
    "zone-elements": "weighting_zone_elements",
}

# 前 6 个键是 seed-only（写者在克隆路径以 INPUT 拒）；克隆分支必须拒绝它们，
# 但后 4 个键不是 seed-only：ignore-dirs 在 clone 与源忽略行取并集，weighting
# 三列在 clone 源无组时可新建一组（源有组时写者 INPUT）。clone 流程不主动询问
# 这 4 个键，但显式给出时照常转发，语义由写者处理。
SYNTHESIS_SEED_ONLY_MAPPING_KWARGS = frozenset({
    "element_type", "element_climatology", "element_height",
    "element_use_turbulence", "temporal_element", "mapping_type",
})
# zone-name 是组名（单值字符串），其余键的值是 list[str]；分号只对其余键是分隔符。
SYNTHESIS_SCALAR_MAPPING_KWARGS = frozenset({"weighting_zone_name"})


def parse_synthesis_advanced_mapping(text):
    """「高级映射」输入 → SynthesisSpec 关键字实参（参数名与写者签名一致）。

    格式（段间 | 分隔，值内多条映射 ; 分隔）：
      element-types=W1=WT_A;W2=WT_B | element-climatology=M1=M1_80m | temporal-elements=W1;W2
      | mapping-types=Mapping(1)=WT_A;Mapping(2)=WT_B
      | ignore-dirs=22.5;45 | zone-name=第一组 | zone-weights=M1=1;M2=0 | zone-elements=WT1;WT2
    整体留空 → {}（全部不传：未填 = 继承写者语义，不为新增参数发明默认值）。
    拆分后按原文本顺序保留；element-use-turbulence 的 true/false 与 P1-5/P1-4 的
    方向/权重/元素文本都原样转发，由写者解释（Launcher 不解析数值或做三参数同给判定）。
    mapping-types 的绘图元素是否存在/重复、机型是否存在、多机型是否给全同样归写者
    fail-closed——Launcher 只按 `;` 分段搬运原文，不解析绘图存在性。
    除 zone-name 是单值字符串外，其余键的值为 list[str]；zone-name 的分号不是分隔符
    （组名按整段原样保留）。空段 / 缺 = / 拆分后空项 / 未知键 / 同一键出现第二次 →
    ValueError（GUI 在 spec.validate() 之前弹出该错误，不进入写库路径）。
    重复键拒绝与写者 _parse_seed_pairs 的「不允许后写覆盖先写」口径一致
    （2026-11-13 P2-1）：Excel 通道同形输入会发两个 flag 由写者拒绝，这里提前同口径拦。
    """
    if text is None or not text.strip():
        return {}
    kwargs = {}
    for segment in text.split("|"):
        segment = segment.strip()
        if not segment:
            raise ValueError("存在空的映射段（| 之间不能为空）")
        key, sep, value = segment.partition("=")
        key = key.strip()
        if not sep or not key:
            raise ValueError("映射段格式错误（必须为 键=值）: {!r}".format(segment))
        spec_key = SYNTHESIS_ADVANCED_MAPPING_KEYS.get(key)
        if spec_key is None:
            raise ValueError("未知映射键 {!r}（可用：{}）".format(
                key, "、".join(SYNTHESIS_ADVANCED_MAPPING_KEYS)))
        if spec_key in kwargs:
            raise ValueError("重复的映射键 {!r}（同一键出现第二次即拒，"
                             "不允许后写覆盖先写）".format(key))
        if spec_key in SYNTHESIS_SCALAR_MAPPING_KWARGS:
            scalar = value.strip()
            if not scalar:
                raise ValueError("映射段值为空（键=值 的值为空）: {!r}".format(segment))
            kwargs[spec_key] = scalar
            continue
        items = [item.strip() for item in value.split(";")]
        if any(not item for item in items):
            raise ValueError("映射段含空项（分号分隔后不能为空）: {!r}".format(segment))
        kwargs[spec_key] = items
    return kwargs


SYNTHESIS_MAPPING_KWARGS = set(SYNTHESIS_ADVANCED_MAPPING_KEYS.values())


def _parse_synthesis_compute_temporal(text):
    """「是否计算时序合成」输入 → True/False/None（None = 不传，沿用写者缺省）。

    seed 模式缺省 False（写者 `seed_compute_temporal = bool(spec.compute_temporal)`），
    所以 y/n 与留空在 seed 下等价，显式 n 只是把选择写清楚；克隆模式留空 = 沿用
    克隆源有效值（写者 `compute_temporal=None` 的三态语义）。
    """
    text = (text or "").strip().lower()
    if not text:
        return None
    if text in ("y", "yes", "true", "1", "是"):
        return True
    if text in ("n", "no", "false", "0", "否"):
        return False
    raise ValueError("时序合成开关只接受 y/n（留空 = 沿用写者缺省）: {!r}".format(text))


def build_synthesis_spec_kwargs(mode, *, clone_from="", reference_climatology="",
                                reference_element="", height_text="",
                                mapping_text="", compute_temporal_text="",
                                ignore_dirs_text=""):
    """「新建方式 + GUI 输入」→ SynthesisSpec 其余关键字实参（模块级纯函数，2026-11-13 P1-1）。

    mode="clone"（克隆既有综合）：传 clone_from（可空 = 写者自动选源）；6 个
    每塔/每绘图映射参数在克隆路径会被写者 spec.validate() 以「只在 --seed 下有效」INPUT
    拒绝，所以克隆分支不询问、也拒绝转发任何 seed-only 映射键（非空即 ValueError）。
    非 seed-only 的映射键（ignore-dirs / zone-name / zone-weights / zone-elements）
    与 compute_temporal 一样接受并转发，但 GUI 克隆路径不主动询问（留空 = 写者按
    克隆源语义处理：ignore-dirs 与源忽略行取并集；weighting 三列在源无组时可新建）。
    mode="seed"（表单首建）：传 seed=True、必填 reference_climatology（缺失即
    ValueError）、可选 reference_element 与 height（留空 = 不传，由写者判定：
    参考气象有多个高度且未显式给高度时会 fail-closed 报「--height 必填」，GUI 把
    写者错误原样展示）、可选 compute_temporal（y/n）、可选「极风忽略方向」专用
    提示（文本原样转发），再加「高级映射」解析结果。
    `temporal-elements` 映射需要 compute_temporal 打开：写者会对 seed +
    temporal_elements + 未打开 compute_temporal 报 INPUT（mup_synthesis_import.py
    `if self.seed and self.temporal_elements and not self.compute_temporal`），
    这里提前以同一口径 ValueError，免得 GUI 问了必然被拒的一组输入。
    `ignore_dirs_text` 与高级映射的 `ignore-dirs` 同时给出 → ValueError（不静默
    后写覆盖先写）。
    `mapping-types`（2026-11-24 W12）只在 seed 下有效、作为 list[str] 原样转发给
    写者 `--mapping-type`：单机型配置可留空（写者自动挂唯一机型），多机型配置未给全
    由写者 fail-closed。Launcher 不解析绘图元素存在性/重复/机型存在性，只搬运行文本。
    全部格式错误（缺参考气象 / 高度非数值 / 开关非 y/n / 映射段非法）统一
    ValueError，GUI 在 spec.validate() 之前弹 showerror，不进入写库路径。
    """
    compute_temporal = _parse_synthesis_compute_temporal(compute_temporal_text)
    ignore_dirs_text = (ignore_dirs_text or "").strip()
    mapping = parse_synthesis_advanced_mapping(mapping_text)
    if ignore_dirs_text and "extreme_wind_ignore_dirs" in mapping:
        raise ValueError(
            "极风忽略方向被指定了两次（「极风忽略方向」提示与高级映射 ignore-dirs），"
            "请只保留一处")
    if mode == "clone":
        for name, value in (("参考气象", reference_climatology),
                            ("参考塔元素", reference_element),
                            ("气象高度", height_text)):
            if value and str(value).strip():
                raise ValueError(
                    "克隆通道不支持{}（这些输入只在 seed（表单首建）下有效）：{!r}".format(
                        name, value))
        seed_only_keys = [key for key, spec_key in SYNTHESIS_ADVANCED_MAPPING_KEYS.items()
                          if spec_key in mapping
                          and spec_key in SYNTHESIS_SEED_ONLY_MAPPING_KWARGS]
        if seed_only_keys:
            raise ValueError(
                "克隆通道不支持高级映射键 {}（这些输入只在 seed（表单首建）下有效）".format(
                    "、".join(seed_only_keys)))
        kwargs = {"clone_from": (clone_from or "").strip()}
        if compute_temporal is not None:
            kwargs["compute_temporal"] = compute_temporal
        if ignore_dirs_text:
            kwargs["extreme_wind_ignore_dirs"] = ignore_dirs_text
        kwargs.update(mapping)
        return kwargs
    if mode != "seed":
        raise ValueError("未知新建方式 {!r}（只支持 clone / seed）".format(mode))
    kwargs = {"seed": True}
    reference_climatology = (reference_climatology or "").strip()
    if not reference_climatology:
        raise ValueError("seed 模式必填参考气象（--reference-climatology）")
    kwargs["reference_climatology"] = reference_climatology
    reference_element = (reference_element or "").strip()
    if reference_element:
        kwargs["reference_element"] = reference_element
    height_text = (height_text or "").strip()
    if height_text:
        try:
            kwargs["height"] = float(height_text)
        except ValueError:
            raise ValueError("气象高度必须是数值（米）: {!r}".format(height_text)) from None
    if "temporal_element" in mapping and not compute_temporal:
        raise ValueError(
            "高级映射 temporal-elements 需要同时打开时序合成（上一问回答 y，"
            "即 --compute-temporal）；未打开时写者会以 INPUT 拒绝"
            "「--temporal-element 只在 --compute-temporal 打开时有效」")
    if compute_temporal is not None:
        kwargs["compute_temporal"] = compute_temporal
    if ignore_dirs_text:
        kwargs["extreme_wind_ignore_dirs"] = ignore_dirs_text
    kwargs.update(mapping)
    return kwargs


# --- 资料库选择（项目参数预览②）的纯逻辑 helper -------------------------------
# 这些函数刻意做成**模块级纯函数**：UI 只负责画控件，判定逻辑在这里，
# 单测不需要真窗口（tests/test_launcher_wizard_ui.py 直接喂合成数据）。

_CREDENTIAL_RE = re.compile(
    r"(?i)\b(password|pwd|user\s*id|uid|username)\s*=\s*[^;,\s\"']+")


def _redact_credentials(text, limit: int = 300) -> str:
    """异常文本 → 可安全展示的一行（脱敏凭据 + 截断，不回显完整 SQL）。"""
    value = str(text if text is not None else "").strip()
    value = _CREDENTIAL_RE.sub(
        lambda match: "{}={}".format(match.group(1), "<REDACTED>"), value)
    value = value.replace("\r", " ").replace("\n", " ")
    if len(value) > limit:
        value = value[:limit] + "…"
    return value


def _library_label_title(label) -> str:
    """从列表标签里取出「标题」部分。

    标签形状：`[文件]地形 名称 · file.tif · EPSG:4321`。这里去掉前缀标记、
    类别词与 ` · ` 之后的补充信息，剩下的才是 GeoData.Title。
    """
    text = str(label or "").strip()
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        if end >= 0:
            text = text[end + 1:].strip()
    for word in ("地形", "粗糙度"):
        if text.startswith(word):
            text = text[len(word):].strip()
            break
    return text.split(" · ")[0].strip()


def _render_library_candidates(box, rows, text="", only_hit=False,
                               center_known=True, count_var=None):
    """把过滤后的候选行写入 Listbox，返回与插入行一一对应的 visible 列表。

    `lib_visible` 必须严格等于本函数的返回值（「加入选中」按 Listbox 索引
    取行）；空结果插入一条占位行，占位行**不进** visible。
    """
    box.delete(0, tk.END)
    total = len(rows or [])
    visible = mep.filter_library_rows(
        rows, text, only_hit, center_known=center_known)
    for row in visible:
        box.insert(tk.END, row["label"])
    if count_var is not None:
        count_text = "显示 {} / 共 {} 条".format(len(visible), total)
        # 中心/投影未知时故意不按 MUP 清空整表，但必须让用户看见
        # 「空间过滤没有生效」，不能只在空结果里提示。
        if only_hit and not center_known:
            count_text += " · 区域过滤未启用（中心/投影未知）"
        count_var.set(count_text)
    if not visible:
        if not total:
            hint = "尚未扫描资料库（先点上方「扫描资料库」）"
        else:
            hint = "无匹配（共 {} 条，已隐藏 {} 条）".format(
                total, total - len(visible))
        box.insert(tk.END, hint)
    return visible


def _match_saved_selection_indices(rows, wanted):
    """已保存选择 → 需要勾选的行号集合。

    rows   = [(selector, label)] 或 [(selector, label, title)]
    wanted = 已保存的选择器/标题列表（大小写不敏感比较）
    命中口径：**id 与标题都算**——旧参数里存的是标题式选择时也要能勾回来。
    """
    wanted_keys = set()
    for item in wanted or []:
        text = str(item or "").strip().lower()
        if text:
            wanted_keys.add(text)
    matched = set()
    for index, row in enumerate(rows or []):
        selector = row[0] if len(row) > 0 else ""
        label = row[1] if len(row) > 1 else ""
        title = row[2] if len(row) > 2 else ""
        # 有精确 title 就只认 id/精确 title；`_library_label_title` 会切掉
        # 「地形/粗糙度」前缀与 ` · ` 之后内容（Title 本身可能就含 ` · `），
        # 仅作旧数据（两元组行）的兜底，不参与新登记回勾。
        if str(title or "").strip():
            values = (selector, title)
        else:
            values = (selector, _library_label_title(label))
        keys = set()
        for value in values:
            text = str(value or "").strip().lower()
            if text:
                keys.add(text)
        if keys & wanted_keys:
            matched.add(index)
    return matched


def _build_library_rows(entries, saved_selectors):
    """扫描结果 → 列表行 [(selector, label, title)]。

    第三列是 **精确 GeoData.Title**：勾选只认 id/精确 title，避免从标签文本
    反推标题（`_library_label_title` 会切掉「地形/粗糙度」前缀与 ` · ` 之后
    内容，Title 里本身就带 ` · ` 的条目会漏勾）。
    **只收 kind in (ogc, file)**：vault 里未入库的文件没有 GeoData 行（不可挂载），
    unknown 行既无 OGCStream_Id 也无 File_Id（没有可挂载的来源）——两者都不可选。
    已保存但本次没扫到的选择补一行占位，避免用户以为自己的选择丢了。
    """
    rows = []
    known = set()
    for entry in entries or []:
        if str(getattr(entry, "kind", "") or "") not in ("ogc", "file"):
            continue
        selector = str(getattr(entry, "id", "") or "").strip()
        if not selector:
            continue
        label = entry.label() if hasattr(entry, "label") else selector
        known.add(selector.lower())
        rows.append((selector, label, str(getattr(entry, "title", "") or "")))
    for selector in saved_selectors or []:
        text = str(selector or "").strip()
        if not text or text.lower() in known:
            continue
        known.add(text.lower())
        rows.append((text, "[已保存] {}（当前扫描未找到）".format(text)))
    return rows


def _library_scan_notes(terrain_entries, roughness_entries):
    """扫描结果 → 状态栏一句话（可选条数 / vault 未入库数 / 扫描上限提示）。"""
    terrain_entries = list(terrain_entries or [])
    roughness_entries = list(roughness_entries or [])
    vault_entries = [entry for entry in (terrain_entries + roughness_entries)
                     if str(getattr(entry, "kind", "") or "") == "vault"]
    text = "已扫描：地形 {} 条、粗糙度 {} 条可选{}".format(
        sum(1 for entry in terrain_entries
            if str(getattr(entry, "kind", "") or "") != "vault"),
        sum(1 for entry in roughness_entries
            if str(getattr(entry, "kind", "") or "") != "vault"),
        "；vault 另有 {} 个未入库文件（可在这里登记：只写副本库，"
        "原文件不复制、不删除）".format(len(vault_entries))
        if vault_entries else "")
    # vault 扫描有上限：达到上限时明确说「只显示前 N 个」，别让用户把
    # 「只看到这些」误读成「库里就这些」。
    for entry in vault_entries:
        match = re.search(r"只显示前\s*(\d+)\s*个",
                           str(getattr(entry, "note", "") or ""))
        if match:
            text += ("；vault 扫描达到上限，仅显示前 {} 个文件（其余未列出）"
                     .format(match.group(1)))
            break
    return text


def _merge_local_paths(existing, added):
    """本地地形路径合并：按规范化绝对路径去重，保持原顺序，新加的排在后面。"""
    merged = []
    seen = set()
    for path in list(existing or []) + list(added or []):
        text = str(path or "").strip()
        if not text:
            continue
        try:
            key = os.path.normcase(os.path.abspath(text))
        except Exception:  # noqa: BLE001 —— 路径异常就按原样去重
            key = os.path.normcase(text)
        if key in seen:
            continue
        seen.add(key)
        merged.append(text)
    return merged


def _validate_selection_rows(picked, resolve, db_guard_code=None):
    """逐条解析已选资料库条目 → (errors, warnings)。

    picked  = {"terrain": [selector, ...], "roughness": [selector, ...]}
    resolve = resolve(kind, selector) → 条目（拿不到就抛异常）
    errors   = 条目不可用（库里没有 / 多义 / 没有可挂载的来源）：阻止保存
    warnings = 库不可达（异常 code == db_guard_code）：提示但允许保存（离线场景）
    """
    errors = []
    warnings = []
    for kind, selectors in (picked or {}).items():
        for selector in selectors or []:
            text = str(selector or "").strip()
            if not text:
                continue
            try:
                entry = resolve(kind, text)
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "code", None)
                message = _redact_credentials(exc)
                if db_guard_code is not None and code == db_guard_code:
                    warnings.append(
                        "资料库不可达，跳过校验：{}（{}）".format(text, message))
                else:
                    errors.append("资料库条目 {!r} 不可用：{}".format(text, message))
                continue
            if entry is None:
                errors.append(
                    "资料库条目 {!r} 不存在（请先扫描/导入后再选）".format(text))
    return errors, warnings


# --- 预览②「vault 未入库文件」一键登记（纯逻辑 helper）------------------------
# 背景：扫描后 vault 里存在、但 GeoData 目录没有登记的文件（kind="vault"）
# 以前只能提示「需先在 MUP 导入」，用户拿它没办法。现在预览②多一个专门列表，
# 可以把选中的文件登记进**当前目标库**：写者走 --adopt-vault-file（采用模式），
# **只写 Files + GeoData 两行，不复制、不删除原文件**。
# 目标库就是第 2 步选的那个：副本库直接写；主库须勾选「允许写入主库」并逐次
# 输入库名确认（与全链构建同一道门），写者仍要求 --danger-write-prod。

REGISTER_CATEGORY_TERRAIN = "terrain"
REGISTER_CATEGORY_ROUGHNESS = "roughness"
REGISTER_CATEGORY_LABEL = {
    REGISTER_CATEGORY_TERRAIN: "地形",
    REGISTER_CATEGORY_ROUGHNESS: "粗糙度",
}
# 类别 → 写者 CLI + 登记名参数（地形叫 --terrain-name，粗糙度叫 --title）。
REGISTER_WRITER_SCRIPT = {
    REGISTER_CATEGORY_TERRAIN: "mup_terrain_import.py",
    REGISTER_CATEGORY_ROUGHNESS: "mup_roughness_import.py",
}
REGISTER_NAME_OPTION = {
    REGISTER_CATEGORY_TERRAIN: "--terrain-name",
    REGISTER_CATEGORY_ROUGHNESS: "--title",
}
# 登记结果对话框里每个文件最多展示的 warnings 条数（其余折成「…共 N 条」）。
REGISTER_WARNING_DISPLAY_LIMIT = 3
# 两个写者的登记通路都只落地 GeoTIFF（其它扩展名的 footprint 口径只在 MUP
# 程序集内，本仓无等价实现 → 写者 fail-closed 拒绝）。这里只做**提示**，
# 真正能不能登记仍以写者返回的 code/message 为准。
REGISTER_GEOTIFF_SUFFIXES = (".tif", ".tiff")
DEFAULT_REGISTER_EPSG = 4531
# vault 未入库条目的**本仓口径**提示语：库里的 note 写的是「需先在 MUP 资料库
# 导入」，在预览②里已经能直接登记，口径要跟着改（只写副本库、不复制不删）。
REGISTER_VAULT_NOTE = (
    "vault 中已存在但 GeoData 目录未登记（可在这里登记：写当前目标库；"
    "主库需勾选「允许写入主库」并输入库名确认；原文件不复制、不删除）")


def _vault_entry_note(entry):
    """vault 未入库条目的提示语（把库口径「需先在 MUP 资料库导入」换成本仓口径）。

    库里的 note 形如「……（需先在 MUP 资料库导入）」，扫描被截断时还会追加
    「；扫描只显示前 N 个文件」——只换前半句，后半句原样保留。
    """
    note = str(getattr(entry, "note", "") or "").strip()
    if not note:
        return REGISTER_VAULT_NOTE
    head, sep, tail = note.partition("；")
    return REGISTER_VAULT_NOTE + (sep + tail if sep else "")


def _split_scan_entries(entries):
    """扫描结果 → (库内条目, vault 未入库条目)。

    kind=="vault" = vault 里已有、GeoData 目录未登记（**可登记**）；
    其余 = 库里已登记的条目（可选、可挂载）。
    """
    db_entries = []
    vault_entries = []
    for entry in entries or []:
        if str(getattr(entry, "kind", "") or "") == "vault":
            vault_entries.append(entry)
        else:
            db_entries.append(entry)
    return db_entries, vault_entries


def _vault_row(entry, category):
    """vault 未入库条目 → 列表行（显示标签 + 登记所需字段）。"""
    file_name = str(getattr(entry, "file_name", "") or "")
    rel_path = str(getattr(entry, "file_path", "") or "")
    absolute_path = str(getattr(entry, "absolute_path", "") or "")
    sub_dir = os.path.dirname(rel_path.replace("/", "\\"))
    title = os.path.splitext(file_name)[0] or str(getattr(entry, "title", "") or "")
    suffix = os.path.splitext(file_name)[1].lower()
    # vault 里混着 .asc/.shp 等非 GeoTIFF；两个写者的登记通路只落地 GeoTIFF，
    # 这类文件点了会被写者拒（code=input）——列表里先标出来，别让用户白点。
    hint = "" if suffix in REGISTER_GEOTIFF_SUFFIXES else " · 非 GeoTIFF（写者只收 GeoTIFF）"
    label = "[{}] {} · {}".format(
        REGISTER_CATEGORY_LABEL.get(str(category), str(category)),
        file_name or title,
        sub_dir or "（vault 根目录）") + hint
    return {
        "category": str(category),
        "label": label,
        "file_name": file_name,
        "title": title,
        "rel_path": rel_path,
        "absolute_path": absolute_path,
        "note": _vault_entry_note(entry),
    }


def _vault_rows_for_scan(terrain_entries, roughness_entries):
    """扫描结果 → vault 未入库文件列表行（按类别：地形 / 粗糙度）。"""
    rows = []
    for category, entries in ((REGISTER_CATEGORY_TERRAIN, terrain_entries),
                              (REGISTER_CATEGORY_ROUGHNESS, roughness_entries)):
        _db_entries, vault_entries = _split_scan_entries(entries)
        for entry in vault_entries:
            rows.append(_vault_row(entry, category))
    return rows


def _build_register_command(category, file_path, db, vault_root, epsg, name=None,
                            python_executable=None, script_dir=None,
                            allow_prod=False):
    """→ 写者「采用 vault 内既有文件」的 argv（纯函数，可测）。

    地形：mup_terrain_import.py --adopt-vault-file … --terrain-name（可选）
    粗糙度：mup_roughness_import.py --adopt-vault-file … --title（可选）
    两条都带 --db / --vault-root / --apply / --target-epsg / --json；
    主库还要 --danger-write-prod（界面侧的授权/逐次确认由调用方先行完成）。
    """
    key = str(category or "")
    script = REGISTER_WRITER_SCRIPT.get(key)
    if not script:
        raise ValueError("未知登记类别: {!r}".format(category))
    base = str(script_dir or BASE_DIR)
    argv = [
        str(python_executable or sys.executable),
        os.path.join(base, script),
        "--adopt-vault-file", str(file_path),
        "--db", str(db),
        "--vault-root", str(vault_root),
        "--apply",
        "--target-epsg", str(int(epsg)),
    ]
    title = str(name or "").strip()
    if title:
        argv += [REGISTER_NAME_OPTION[key], title]
    if allow_prod:
        argv.append("--danger-write-prod")
    argv.append("--json")
    return argv


def _parse_writer_json(text):
    """写者 --json 出口 → dict（容错：前后有杂音时截取第一段 {...}）。"""
    raw = str(text or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(raw[start:end + 1])
            except ValueError:
                data = {}
    return data if isinstance(data, dict) else {}


def _run_writer_json(argv, runner=None, timeout=1800, work_dir=None):
    """跑一个写者 CLI（--json 出口）→ 结果 dict。

    runner 可注入（测试用假 subprocess）：runner(argv) → (exit_code, stdout)。
    凭据只从环境继承，命令行与返回值都不含密码/连接串。
    """
    command = [str(item) for item in (argv or [])]
    try:
        if runner is not None:
            exit_code, stdout = runner(command)
        else:
            child_env = os.environ.copy()
            child_env["PYTHONIOENCODING"] = "utf-8"
            child_env["PYTHONUTF8"] = "1"
            completed = subprocess.run(
                command, capture_output=True,
                cwd=str(work_dir or BASE_DIR), timeout=timeout, check=False,
                env=child_env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            raw = completed.stdout
            stdout = (raw.decode("utf-8", "replace")
                      if isinstance(raw, bytes) else (raw or ""))
            exit_code = completed.returncode
    except Exception as exc:  # noqa: BLE001 —— 写者起不来也算一条失败结果
        return {"ok": False, "code": "launcher", "message": _redact_credentials(exc),
                "issues": [], "data": {}, "exit_code": -1}
    payload = _parse_writer_json(stdout)
    ok = bool(payload.get("ok")) and exit_code == 0
    return {
        "ok": ok,
        "code": str(payload.get("code") or ""),
        "message": _redact_credentials(payload.get("message") or ""),
        "issues": payload.get("issues") or [],
        "data": payload.get("data") or {},
        "exit_code": exit_code,
    }


def _register_warning_texts(warnings):
    """写者 data.warnings → 可展示文本行（脱敏 + 单条截断）。

    兼容两种 payload 口径：
      - 粗糙度/天气：list[str]；
      - 地形 rebuild：list[dict]（ImportIssue.to_dict()，取 message）；
      - 也接受 data dict（取 data["warnings"]）或单个 str/dict，方便复用。
    空 message 的 dict 直接丢弃，不拿 code/detail 糊在用户眼前。
    """
    if isinstance(warnings, dict):
        if "warnings" in warnings:
            warnings = warnings.get("warnings")
            if warnings is None:
                return []
        else:
            warnings = [warnings]
    elif isinstance(warnings, (str, bytes)):
        warnings = [warnings]
    if not isinstance(warnings, (list, tuple)):
        return []
    texts = []
    for item in warnings:
        if isinstance(item, dict):
            text = item.get("message") or ""
        else:
            text = item
        text = _redact_credentials(text)
        if text:
            texts.append(text)
    return texts


def _register_warning_lines(warnings, indent="    ",
                            limit=REGISTER_WARNING_DISPLAY_LIMIT):
    """warnings → 结果对话框的缩进行：最多前 N 条 +「…共 M 条」。"""
    texts = _register_warning_texts(warnings)
    lines = ["{}- {}".format(indent, text) for text in texts[:limit]]
    if len(texts) > limit:
        lines.append("{}…共 {} 条".format(indent, len(texts)))
    return lines


def _summarize_register_results(results):
    """逐文件登记结果 → 汇总（成功 / 成功有告警 / 失败；失败带 code+message）。

    成功但带写者 warnings 的条目单列 `ok_warn`，既保留「登记成功」的事实，
    又让对话框能把它和「干净成功」分开显示。`ok_count` 仍是成功总数（含告警），
    无 warnings 时结构与旧版一致（`ok_warn` 为空）。
    """
    ok_items = []
    warn_items = []
    failed_items = []
    for item in results or []:
        record = {
            "name": str(item.get("name") or ""),
            "title": str(item.get("title") or ""),
            "category": str(item.get("category") or ""),
            "warnings": _register_warning_texts(item.get("warnings")),
        }
        if item.get("ok"):
            if record["warnings"]:
                warn_items.append(record)
            else:
                ok_items.append(record)
        else:
            record["code"] = str(item.get("code") or "")
            record["message"] = _redact_credentials(item.get("message") or "")
            failed_items.append(record)
    return {
        "total": len(results or []),
        "ok_count": len(ok_items) + len(warn_items),
        "ok_warn_count": len(warn_items),
        "fail_count": len(failed_items),
        "ok": ok_items,
        "ok_warn": warn_items,
        "failed": failed_items,
    }


def _register_confirm_message(rows, db, vault_root, epsg, allow_prod=False):
    """登记前的确认文案（类别 / 数量 / 目标库 / vault 根 / EPSG）。"""
    counts = {}
    for row in rows or []:
        category = str(row.get("category") or "")
        counts[category] = counts.get(category, 0) + 1
    categories = "、".join(
        "{} {} 个".format(REGISTER_CATEGORY_LABEL.get(key, key), count)
        for key, count in sorted(counts.items()))
    target_line = "目标库：{}".format(db)
    if allow_prod:
        target_line += "（⚠ 主库/生产库：本次会直接写入）"
    return (
        "即将把 {} 个 vault 未入库文件登记到资料库：\n"
        "类别：{}\n"
        "{}\n"
        "vault 根：{}\n"
        "登记 EPSG：{}\n\n"
        "登记只往目标库写 Files + GeoData 两行；"
        "vault 原文件不复制、不删除。\n"
        "继续？".format(len(rows or []), categories or "—", target_line,
                       vault_root, epsg))


def _register_db_allowed(db, allow_prod=False):
    """目标库是否可以登记：副本库白名单，或显式授权的主库。

    与写者的守门口径一致（mup_weather_import.apply_ok / mup_sql.is_prod_db）：
    这里先拦一道，免得逐个文件跑子进程再全部被 DB_GUARD 拒。主库只认显式
    allow_prod（界面「允许写入主库」+ 逐次库名确认）；其它未知库名一律拒绝。
    """
    name = str(db or "").strip().lower()
    if not name:
        return False
    try:
        import mup_weather_import as mw
        prod = bool(mw.is_prod_db(name))
        copy_ok = bool(mw.apply_ok(name))
    except Exception:  # noqa: BLE001 —— 写者模块读不到就按同一口径自己判
        try:
            import mup_sql
            prod = name in {str(item).strip().lower()
                            for item in mup_sql.prod_db_names()}
        except Exception:  # noqa: BLE001 —— 生产名单也不可用：不把任何库认成主库
            prod = False
        copy_ok = name.endswith(("_verify", "_test", "_sandbox"))
    if prod:
        return bool(allow_prod)
    return copy_ok


def _register_vault_files(rows, db, vault_root, epsg, runner=None, name=None,
                          on_progress=None, allow_prod=False):
    """逐个登记 vault 未入库文件（串行）→ 每文件结果列表。

    rows   = [_vault_row(...), ...]
    runner = 注入的假 subprocess（测试用）：runner(argv) → (exit_code, stdout)
    on_progress(done, total, row, record) —— 进度回调（后台线程里调用）。
    单个文件失败不打断其余文件：写者返回的 code/message 原样带出（脱敏）。
    """
    results = []
    total = len(rows or [])
    for index, row in enumerate(rows or []):
        category = str(row.get("category") or "")
        file_path = str(row.get("absolute_path") or "")
        record = {
            "name": str(row.get("file_name") or ""),
            "title": str(row.get("title") or ""),
            "category": category,
            "ok": False,
            "code": "",
            "message": "",
            "warnings": [],
        }
        try:
            argv = _build_register_command(category, file_path, db, vault_root,
                                           epsg, name=name,
                                           allow_prod=allow_prod)
            outcome = _run_writer_json(argv, runner=runner)
        except Exception as exc:  # noqa: BLE001 —— 命令构建失败也算一条失败
            outcome = {"ok": False, "code": "launcher",
                       "message": _redact_credentials(exc)}
        record["ok"] = bool(outcome.get("ok"))
        record["code"] = str(outcome.get("code") or "")
        record["message"] = _redact_credentials(outcome.get("message") or "")
        # 写者的重要提示（子目录扁平解析口径、vault 复制守卫降级等）在
        # data.warnings；只留 ok/code/message 会让用户看不到这些边界。
        record["warnings"] = _register_warning_texts(outcome.get("data"))
        results.append(record)
        if on_progress is not None:
            try:
                on_progress(index + 1, total, row, record)
            except Exception:  # noqa: BLE001 —— 进度回调不该拖垮登记
                pass
    return results


def _project_target_epsg(summary=None, crs_reader=None, default=DEFAULT_REGISTER_EPSG):
    """项目解析出的目标 EPSG（取不到就用 default=4531）。

    crs_reader 可注入（测试用假实现）：crs_reader(path) → {"epsg": int|None}。
    """
    data = summary or {}
    for key in ("target_epsg", "terrain_epsg"):
        value = data.get(key)
        try:
            if value not in (None, ""):
                return int(value)
        except (TypeError, ValueError):
            pass
    path = str(data.get("terrain_file") or "").strip()
    if path and crs_reader is not None:
        try:
            info = crs_reader(path) or {}
        except Exception:  # noqa: BLE001 —— 读不到投影就按默认走
            info = {}
        epsg = info.get("epsg")
        try:
            epsg = int(epsg)
        except (TypeError, ValueError):
            epsg = 0
        # user-defined（32767）不是可用的目标投影，按「取不到」处理。
        if epsg > 0 and epsg != 32767:
            return epsg
    return int(default)


PROJECT_SETTINGS = load_project_settings()
DEFAULT_GM_EXE = PROJECT_SETTINGS.get("GM_EXE", "")
DEFAULT_SOURCE_FILE_PATH = PROJECT_SETTINGS.get("SOURCE_FILE_PATH", "")
DEFAULT_OUTPUT_DIR = PROJECT_SETTINGS.get("OUTPUT_DIR", "")
DEFAULT_PROJECTION_FILE_PATH = PROJECT_SETTINGS.get("PROJECTION_FILE_PATH", "")
DEFAULT_MODEL_NAME = PROJECT_SETTINGS.get("MODEL_NAME", "")
DEFAULT_BASE_URL = PROJECT_SETTINGS.get("UI_TARS_VLM_BASE_URL", "")
# 项目计算参数默认值（人工确认项；打开「项目参数」弹窗时预填，可按项目修改）
DEFAULT_PROJECT_PARAMS = {
    "radius": "5000",
    "cfdHRes": "22.5",
    "cfdBuf": "25",
    "cfdMax": "4",
    "cfdMin": "4",
    "cpVersion": "Cp0.429",
    "mastId": "M1",
    # 默认值与 发送综合计算 流程模板写死值对齐（step_25=35.0 / step_21=1.220）：
    # 项目参数弹窗预填这些值、保存即固化进 project_params；解析器 build_text_overrides 会
    # 把模板写死值替换为 project_params 值。若默认值与模板不一致，用户只改海拔没动极风时
    # 保存会把"预填默认值"静默替换进流程（如 35.0 变 50），造成非预期覆盖。
    "wind50": "35.0",
    # 综合计算设置：海拔/空气密度依项目而定，人工确认（海拔预留 0，空气密度按需人工填）
    "elevation": "0",
    "airDensity": "1.220",
    # 风机类型（环节4 新建风机类型）：人工定义
    "turbineType": "",
    # 空间计算域与绘图范围（若选择项目文件夹，将根据测风塔与机位坐标自动计算并填入，亦支持人工直接编辑）
    "domainCenterX": "",
    "domainCenterY": "",
    "domainNwX": "",
    "domainNwY": "",
    "domainSeX": "",
    "domainSeY": "",
    "domainOuterRadius": "",
}


class RelativeRegionHelperDialog:
    def __init__(self, parent, theme):
        self.parent = parent
        self.theme = dict(theme or {})
        self.window_rect = None
        self.overlay_window = None
        self.overlay_canvas = None
        self.overlay_rect_id = None
        self.overlay_hint_id = None
        self.overlay_start = None
        self.capture_after_id = None
        self.preview_refresh_after_id = None
        # 批量画框采集状态：一个界面内连续框选多个控件，最后导出校准数据
        self.multi_regions = []
        self.multi_overlay_window = None
        self.multi_overlay_canvas = None
        self.multi_overlay_rect_id = None
        self.multi_overlay_start = None
        self.multi_overlay_region_items = []
        self.multi_toolbar_window = None
        self.var_multi_region_count = tk.StringVar(value="批量采集：0 个区域")
        self.var_capture_delay_seconds = tk.StringVar(value="3")
        self.status_var = tk.StringVar(value="建议先延时抓父窗口，再手动画框；鼠标中心建议用延时记录，避免点按钮后位置偏移。")
        self.preview_metrics_var = tk.StringVar(value="预览摘要：尚未抓取父窗口")
        self.var_parent_title = tk.StringVar()
        self.var_parent_class = tk.StringVar()
        self.var_parent_framework = tk.StringVar(value="WPF")
        self.var_window_rect = tk.StringVar(value="未捕获")
        self.var_center_x = tk.StringVar(value="0")
        self.var_center_y = tk.StringVar(value="0")
        self.var_region_x = tk.StringVar(value="0.45")
        self.var_region_y = tk.StringVar(value="0.45")
        self.var_region_width = tk.StringVar(value="0.32")
        self.var_region_height = tk.StringVar(value="0.08")
        self.var_anchor = tk.StringVar(value="center")
        self.var_action_name = tk.StringVar(value="type_text_relative")
        self.var_text = tk.StringVar(value="${runtime.sourceFilePath}")

        self.window = tk.Toplevel(parent)
        self.window.title("父窗口相对区域取点助手")
        wt_dpi.geometry(self.window, 980, 760)
        self.window.minsize(wt_dpi.scale(860), wt_dpi.scale(680))
        self.window.configure(bg=self.theme.get("bg", "#eef3f9"))
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build_ui()
        self._bind_preview_traces()
        self._refresh_preview()

    def _build_ui(self):
        container = tk.Frame(self.window, bg=self.theme.get("bg", "#eef3f9"), padx=14, pady=14)
        container.pack(fill=tk.BOTH, expand=True)

        header = tk.Frame(
            container,
            bg=self.theme.get("card", "#ffffff"),
            padx=12,
            pady=8,
            highlightthickness=1,
            highlightbackground=self.theme.get("border", "#d7e0ee"),
        )
        header.pack(fill=tk.X, pady=(0, 10))

        banner_top = tk.Frame(header, bg=self.theme.get("card", "#ffffff"))
        banner_top.pack(fill=tk.X)

        tk.Label(
            banner_top,
            text="💡 提示：先抓取目标父窗口，再手动画框或延时记录鼠标中心；右侧实时透视工程坐标，支持一键导出与校准。",
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("text", "#1f2d3d"),
            font=("Microsoft YaHei UI", 9, "bold"),
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._help_detail_frame = tk.Frame(header, bg=self.theme.get("card", "#ffffff"), pady=6)

        def _toggle_help():
            if self._help_detail_frame.winfo_viewable():
                self._help_detail_frame.pack_forget()
                self._help_btn.config(text="▼ 展开说明")
            else:
                self._help_detail_frame.pack(fill=tk.X, pady=(6, 0))
                self._help_btn.config(text="▲ 收起说明")

        self._help_btn = wt_theme.create_flat_button(
            banner_top,
            "▼ 展开说明",
            _toggle_help,
            tone="secondary",
            font=("Microsoft YaHei UI", 8),
            padx=8,
            pady=2,
        )
        self._help_btn.pack(side=tk.RIGHT)

        tk.Label(
            self._help_detail_frame,
            text="1. 可直接抓前台父窗口，也可用延时抓取让总控台先最小化。\n"
                 "2. 抓到父窗口后，优先用“手动画框选择区域”框出目标输入框或按钮。\n"
                 "3. 鼠标中心建议用延时记录，避免点击按钮时鼠标已偏移。\n"
                 "4. 右侧会实时显示父窗口和相对区域高对比可视化工程预览及生成的 JSON 配置。",
            justify=tk.LEFT,
            anchor="w",
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("muted", "#5f6f82"),
            font=("Microsoft YaHei UI", 8),
        ).pack(fill=tk.X)

        body = tk.Frame(container, bg=self.theme.get("bg", "#eef3f9"))
        body.pack(fill=tk.BOTH, expand=True)

        left = tk.Frame(body, bg=self.theme.get("bg", "#eef3f9"))
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        right = tk.LabelFrame(
            body,
            text="预览结果",
            padx=10,
            pady=10,
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("text", "#1f2d3d"),
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(12, 0))

        # --- 卡片 1：🎯 窗口抓取与选区 ---
        card_capture = tk.LabelFrame(
            left,
            text="🎯 窗口抓取与选区",
            padx=10,
            pady=8,
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("text", "#1f2d3d"),
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        card_capture.pack(fill=tk.X, pady=(0, 10))

        btn_box = tk.Frame(card_capture, bg=self.theme.get("card", "#ffffff"))
        btn_box.pack(fill=tk.X, pady=(0, 6))
        wt_theme.create_flat_button(btn_box, "🎯 抓取当前窗口", self.capture_foreground_window, tone="secondary", font=("Microsoft YaHei UI", 9), padx=8, pady=4).pack(side=tk.LEFT, padx=(0, 4))
        wt_theme.create_flat_button(btn_box, "⏱️ 延时抓取父窗口", self.capture_foreground_window_with_delay, tone="primary", font=("Microsoft YaHei UI", 9), padx=8, pady=4).pack(side=tk.LEFT, padx=4)
        wt_theme.create_flat_button(btn_box, "✏️ 手动画框选择", self.start_region_overlay_capture, tone="primary", font=("Microsoft YaHei UI", 9), padx=8, pady=4).pack(side=tk.LEFT, padx=4)
        wt_theme.create_flat_button(btn_box, "🗕 最小化", self.minimize_launcher, tone="secondary", font=("Microsoft YaHei UI", 9), padx=6, pady=4).pack(side=tk.LEFT, padx=4)
        wt_theme.create_flat_button(btn_box, "🔄 刷新", self._refresh_preview, tone="secondary", font=("Microsoft YaHei UI", 9), padx=6, pady=4).pack(side=tk.RIGHT)

        mouse_box = tk.Frame(card_capture, bg=self.theme.get("card", "#ffffff"))
        mouse_box.pack(fill=tk.X, pady=(4, 2))
        tk.Label(mouse_box, text="延时(秒):", font=("Microsoft YaHei UI", 9), bg=self.theme.get("card", "#ffffff"), fg=self.theme.get("text", "#1f2d3d")).pack(side=tk.LEFT)
        tk.Entry(mouse_box, textvariable=self.var_capture_delay_seconds, width=4, font=("Microsoft YaHei UI", 9), relief=tk.FLAT, highlightthickness=1, highlightbackground=self.theme.get("border", "#d7e0ee")).pack(side=tk.LEFT, padx=(4, 8), ipady=2)
        wt_theme.create_flat_button(mouse_box, "⏱️ 延时记录鼠标中心", self.capture_mouse_center_with_delay, tone="warning", font=("Microsoft YaHei UI", 8), padx=6, pady=3).pack(side=tk.LEFT, padx=(0, 4))
        wt_theme.create_flat_button(mouse_box, "📍 当前鼠标", self.capture_mouse_center, tone="secondary", font=("Microsoft YaHei UI", 8), padx=6, pady=3).pack(side=tk.LEFT, padx=4)
        tk.Label(mouse_box, text="中心 X:", font=("Microsoft YaHei UI", 8), bg=self.theme.get("card", "#ffffff"), fg=self.theme.get("muted", "#5f6f82")).pack(side=tk.LEFT, padx=(6, 2))
        tk.Entry(mouse_box, textvariable=self.var_center_x, width=6, font=("Microsoft YaHei UI", 8), relief=tk.FLAT, highlightthickness=1, highlightbackground=self.theme.get("border", "#d7e0ee")).pack(side=tk.LEFT, padx=2, ipady=1)
        tk.Label(mouse_box, text="Y:", font=("Microsoft YaHei UI", 8), bg=self.theme.get("card", "#ffffff"), fg=self.theme.get("muted", "#5f6f82")).pack(side=tk.LEFT, padx=(4, 2))
        tk.Entry(mouse_box, textvariable=self.var_center_y, width=6, font=("Microsoft YaHei UI", 8), relief=tk.FLAT, highlightthickness=1, highlightbackground=self.theme.get("border", "#d7e0ee")).pack(side=tk.LEFT, padx=2, ipady=1)

        # --- 卡片 2：📐 相对比例与动作参数 ---
        card_params = tk.LabelFrame(
            left,
            text="📐 相对比例与动作参数",
            padx=10,
            pady=8,
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("text", "#1f2d3d"),
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        card_params.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        for col in (1, 3, 5):
            card_params.columnconfigure(col, weight=1)

        r = 0
        self._grid_label_entry(card_params, "父窗口标题 *", self.var_parent_title, r, 0)
        self._grid_label_entry(card_params, "父窗口类名", self.var_parent_class, r, 2)
        r += 1
        self._grid_label_entry(card_params, "框架类型", self.var_parent_framework, r, 0)
        self._grid_label_entry(card_params, "窗口矩形", self.var_window_rect, r, 2)
        r += 1
        self._grid_label_entry(card_params, "区域 X(0-1) *", self.var_region_x, r, 0)
        self._grid_label_entry(card_params, "区域 Y(0-1) *", self.var_region_y, r, 2)
        r += 1
        self._grid_label_entry(card_params, "区域宽度 *", self.var_region_width, r, 0)
        self._grid_label_entry(card_params, "区域高度 *", self.var_region_height, r, 2)
        r += 1
        self.action_name_label = tk.Label(
            card_params,
            text="动作类型",
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("text", "#1f2d3d"),
            font=("Microsoft YaHei UI", 9),
        )
        self.action_name_label.grid(row=r, column=0, sticky="w", pady=4)
        self.action_combo = ttk.Combobox(
            card_params,
            textvariable=self.var_action_name,
            values=("type_text_relative", "click_relative_region"),
            state="readonly",
        )
        self.action_combo.grid(row=r, column=1, sticky="ew", padx=(8, 12), pady=4)
        self.action_combo.bind("<<ComboboxSelected>>", self._on_action_name_change)

        self.anchor_label = tk.Label(
            card_params,
            text="点击锚点",
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("text", "#1f2d3d"),
            font=("Microsoft YaHei UI", 9),
        )
        self.anchor_label.grid(row=r, column=2, sticky="w", pady=4)
        self.anchor_combo = ttk.Combobox(
            card_params,
            textvariable=self.var_anchor,
            values=("center", "top_left", "top_right", "bottom_left", "bottom_right"),
            state="readonly",
        )
        self.anchor_combo.grid(row=r, column=3, sticky="ew", padx=(8, 12), pady=4)

        self.default_text_label = tk.Label(
            card_params,
            text="输入文本",
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("text", "#1f2d3d"),
            font=("Microsoft YaHei UI", 9),
        )
        self.default_text_label.grid(row=r, column=4, sticky="w", pady=4)
        self.default_text_entry = tk.Entry(
            card_params,
            textvariable=self.var_text,
            font=("Microsoft YaHei UI", 9),
            relief=tk.FLAT,
            bd=0,
            highlightthickness=1,
            highlightbackground=self.theme.get("border", "#d7e0ee"),
        )
        self.default_text_entry.grid(row=r, column=5, sticky="ew", padx=(8, 12), pady=4, ipady=2)

        # --- 卡片 3：📦 批量采集与数据导出 ---
        card_export = tk.LabelFrame(
            left,
            text="📦 批量采集与数据导出",
            padx=10,
            pady=8,
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("text", "#1f2d3d"),
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        card_export.pack(fill=tk.X)

        copy_row = tk.Frame(card_export, bg=self.theme.get("card", "#ffffff"))
        copy_row.pack(fill=tk.X, pady=(0, 6))
        wt_theme.create_flat_button(copy_row, "📋 复制 actionConfig", self.copy_action_config, tone="secondary", font=("Microsoft YaHei UI", 9), padx=10, pady=4).pack(side=tk.LEFT, fill=tk.X, expand=True)
        wt_theme.create_flat_button(copy_row, "📋 复制完整步骤样例", self.copy_step_template, tone="secondary", font=("Microsoft YaHei UI", 9), padx=10, pady=4).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))

        multi_row = tk.Frame(card_export, bg=self.theme.get("card", "#ffffff"))
        multi_row.pack(fill=tk.X, pady=(0, 6))
        wt_theme.create_flat_button(multi_row, "🔲 批量画框采集", self.start_multi_region_capture, tone="primary", font=("Microsoft YaHei UI", 9), padx=10, pady=4).pack(side=tk.LEFT, fill=tk.X, expand=True)
        wt_theme.create_flat_button(multi_row, "💾 导出校准数据", self.export_multi_region_calibration, tone="success", font=("Microsoft YaHei UI", 9), padx=10, pady=4).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))
        tk.Label(
            multi_row,
            textvariable=self.var_multi_region_count,
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("muted", "#5f6f82"),
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(10, 0))

        tk.Label(
            card_export,
            textvariable=self.status_var,
            justify=tk.LEFT,
            anchor="w",
            wraplength=460,
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("muted", "#5f6f82"),
            font=("Microsoft YaHei UI", 8),
        ).pack(fill=tk.X, pady=(4, 0))

        # --- 右侧预览面板 ---
        right_header = tk.Frame(right, bg=self.theme.get("card", "#ffffff"))
        right_header.pack(fill=tk.X, pady=(0, 6))
        tk.Label(
            right_header,
            text="📐 相对区域工程可视化",
            font=("Microsoft YaHei UI", 9, "bold"),
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("text", "#1f2d3d"),
        ).pack(side=tk.LEFT)
        wt_theme.create_flat_button(
            right_header,
            "📋 复制预览 JSON",
            self.copy_preview_json,
            tone="secondary",
            font=("Microsoft YaHei UI", 8),
            padx=8,
            pady=2,
        ).pack(side=tk.RIGHT)

        self.region_preview_canvas = tk.Canvas(
            right,
            height=260,
            bg="#0f172a",
            highlightthickness=1,
            highlightbackground=self.theme.get("border", "#d7e0ee"),
        )
        self.region_preview_canvas.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            right,
            textvariable=self.preview_metrics_var,
            justify=tk.LEFT,
            anchor="w",
            wraplength=430,
            bg=self.theme.get("card", "#ffffff"),
            fg=self.theme.get("muted", "#5f6f82"),
            font=("Microsoft YaHei UI", 8),
        ).pack(fill=tk.X, pady=(0, 6))

        code_box = tk.Frame(right, bg=self.theme.get("card", "#ffffff"))
        code_box.pack(fill=tk.BOTH, expand=True)

        self.preview_text = tk.Text(
            code_box,
            wrap=tk.WORD,
            font=("Consolas", 10),
            bg="#fbfdff",
            fg=self.theme.get("text", "#1f2d3d"),
            relief=tk.FLAT,
            bd=1,
            insertbackground=self.theme.get("text", "#1f2d3d"),
        )
        self.preview_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        preview_scrollbar = tk.Scrollbar(code_box, command=self.preview_text.yview, relief=tk.FLAT)
        preview_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.preview_text.config(yscrollcommand=preview_scrollbar.set)

    def _grid_label_entry(self, parent, label, variable, row, column):
        tk.Label(parent, text=label, font=("Microsoft YaHei UI", 9), bg=self.theme.get("card", "#ffffff"), fg=self.theme.get("text", "#1f2d3d")).grid(
            row=row, column=column, sticky="w", pady=4
        )
        tk.Entry(
            parent,
            textvariable=variable,
            font=("Microsoft YaHei UI", 9),
            relief=tk.FLAT,
            bd=0,
            highlightthickness=1,
            highlightbackground=self.theme.get("border", "#d7e0ee"),
        ).grid(row=row, column=column + 1, sticky="ew", padx=(8, 12), pady=4, ipady=2)

    def _bind_preview_traces(self):
        for variable in (
            self.var_parent_title,
            self.var_parent_class,
            self.var_parent_framework,
            self.var_window_rect,
            self.var_center_x,
            self.var_center_y,
            self.var_region_x,
            self.var_region_y,
            self.var_region_width,
            self.var_region_height,
            self.var_anchor,
            self.var_action_name,
            self.var_text,
        ):
            variable.trace_add("write", self._schedule_preview_refresh)

    def _schedule_preview_refresh(self, *_args):
        if self.preview_refresh_after_id is not None:
            return
        try:
            self.preview_refresh_after_id = self.window.after_idle(self._run_scheduled_preview_refresh)
        except Exception:
            self.preview_refresh_after_id = None

    def _run_scheduled_preview_refresh(self):
        self.preview_refresh_after_id = None
        self._refresh_preview()

    def _on_close(self):
        self._cancel_overlay_capture()
        self._cancel_multi_region_capture()
        if self.capture_after_id:
            try:
                self.window.after_cancel(self.capture_after_id)
            except Exception:
                pass
            self.capture_after_id = None
        if self.preview_refresh_after_id:
            try:
                self.window.after_cancel(self.preview_refresh_after_id)
            except Exception:
                pass
            self.preview_refresh_after_id = None
        try:
            self.window.destroy()
        except Exception:
            pass

    def minimize_launcher(self):
        try:
            self.window.iconify()
        except Exception:
            pass
        try:
            self.parent.iconify()
        except Exception:
            pass

    def _get_foreground_handle(self):
        try:
            return int(ctypes.windll.user32.GetForegroundWindow() or 0)
        except Exception:
            return 0

    def _get_foreground_window_wrapper(self):
        handle = self._get_foreground_handle()
        if not handle:
            return None
        try:
            return Desktop(backend="uia").window(handle=handle)
        except Exception:
            return None

    def _set_window_capture_from_wrapper(self, wrapper, status_text):
        rect = wrapper.rectangle()
        self.window_rect = {
            "left": int(rect.left),
            "top": int(rect.top),
            "right": int(rect.right),
            "bottom": int(rect.bottom),
            "width": max(0, int(rect.right) - int(rect.left)),
            "height": max(0, int(rect.bottom) - int(rect.top)),
        }
        self.var_parent_title.set(str(wrapper.window_text() or "").strip())
        self.var_parent_class.set(str(wrapper.class_name() or "").strip())
        self.var_parent_framework.set(str(getattr(wrapper.element_info, "framework_id", "") or "").strip() or "WPF")
        self.var_window_rect.set(
            "{left},{top},{right},{bottom}".format(
                left=self.window_rect["left"],
                top=self.window_rect["top"],
                right=self.window_rect["right"],
                bottom=self.window_rect["bottom"],
            )
        )
        self.status_var.set(status_text)
        self._refresh_preview()

    def capture_foreground_window(self):
        wrapper = self._get_foreground_window_wrapper()
        if wrapper is None:
            self.status_var.set("未能读取当前前台窗口，请先把目标窗口切到最前面。")
            return
        try:
            self._set_window_capture_from_wrapper(wrapper, "已抓取当前前台窗口，可继续画框选择相对区域。")
        except Exception as exc:
            self.status_var.set(f"抓取前台窗口失败：{exc}")

    def capture_foreground_window_with_delay(self):
        delay_seconds = max(1.0, self._parse_float(self.var_capture_delay_seconds.get(), 3.0))
        if self.capture_after_id:
            try:
                self.window.after_cancel(self.capture_after_id)
            except Exception:
                pass
            self.capture_after_id = None
        self.status_var.set(f"将在 {delay_seconds:.1f} 秒后抓取当前前台父窗口，助手和总控台将暂时隐藏。")
        try:
            self.window.withdraw()
        except Exception:
            pass
        try:
            self.parent.iconify()
        except Exception:
            pass
        self.capture_after_id = self.parent.after(int(delay_seconds * 1000), self._finish_delayed_foreground_capture)

    def _finish_delayed_foreground_capture(self):
        self.capture_after_id = None
        wrapper = self._get_foreground_window_wrapper()
        try:
            self.parent.deiconify()
        except Exception:
            pass
        try:
            self.window.deiconify()
            self.window.lift()
            self.window.focus_force()
        except Exception:
            pass
        if wrapper is None:
            self.status_var.set("延时抓取失败：未读取到当前前台窗口，请重试。")
            return
        try:
            self._set_window_capture_from_wrapper(wrapper, "已按延时方式抓取父窗口，可继续手动画框选择区域。")
        except Exception as exc:
            self.status_var.set(f"延时抓取前台窗口失败：{exc}")

    def capture_mouse_center_with_delay(self):
        if not self.window_rect or not self.window_rect.get("width") or not self.window_rect.get("height"):
            self.status_var.set("请先抓取父窗口，再延时记录鼠标中心点。")
            messagebox.showinfo("请先抓父窗口", "手动画框和鼠标中心记录都依赖父窗口矩形。\n请先点“抓取当前前台窗口”或“延时抓取父窗口”。")
            return
        delay_seconds = max(1.0, self._parse_float(self.var_capture_delay_seconds.get(), 3.0))
        if self.capture_after_id:
            try:
                self.window.after_cancel(self.capture_after_id)
            except Exception:
                pass
            self.capture_after_id = None
        self.status_var.set(f"将在 {delay_seconds:.1f} 秒后记录当前鼠标中心，助手和总控台将暂时隐藏。")
        try:
            self.window.withdraw()
        except Exception:
            pass
        try:
            self.parent.iconify()
        except Exception:
            pass
        self.capture_after_id = self.parent.after(int(delay_seconds * 1000), self._finish_delayed_mouse_capture)

    def _finish_delayed_mouse_capture(self):
        self.capture_after_id = None
        self._capture_mouse_center_impl(restore_window=True, status_text="已按延时方式记录鼠标中心，并同步更新相对区域。")

    def capture_mouse_center(self):
        self._capture_mouse_center_impl(restore_window=False, status_text="已按当前鼠标位置计算相对区域左上角，可微调后复制。")

    def _capture_mouse_center_impl(self, restore_window, status_text):
        if not self.window_rect or not self.window_rect.get("width") or not self.window_rect.get("height"):
            self.status_var.set("请先抓取父窗口，再记录鼠标中心点。")
            return
        pyautogui_module, import_error = get_pyautogui()
        if restore_window:
            try:
                self.parent.deiconify()
            except Exception:
                pass
            try:
                self.window.deiconify()
                self.window.lift()
                self.window.focus_force()
            except Exception:
                pass
        if pyautogui_module is None:
            self.status_var.set(f"鼠标定位依赖加载失败：{import_error}")
            messagebox.showerror("依赖加载失败", f"无法加载 pyautogui，暂时不能记录鼠标中心点：\n{import_error}")
            return
        x, y = pyautogui_module.position()
        self.var_center_x.set(str(int(x)))
        self.var_center_y.set(str(int(y)))
        rel_x = (float(x) - float(self.window_rect["left"])) / float(self.window_rect["width"])
        rel_y = (float(y) - float(self.window_rect["top"])) / float(self.window_rect["height"])
        rel_width = self._parse_float(self.var_region_width.get(), 0.32)
        rel_height = self._parse_float(self.var_region_height.get(), 0.08)
        self.var_region_x.set(f"{max(0.0, min(1.0, rel_x - rel_width / 2.0)):.4f}")
        self.var_region_y.set(f"{max(0.0, min(1.0, rel_y - rel_height / 2.0)):.4f}")
        self.status_var.set(status_text)
        self._refresh_preview()

    def start_region_overlay_capture(self):
        if not self.window_rect or not self.window_rect.get("width") or not self.window_rect.get("height"):
            self.status_var.set("手动画框前必须先抓到父窗口，因为需要用父窗口矩形换算相对比例。")
            messagebox.showinfo(
                "请先抓父窗口",
                "手动画框选择区域前，需要先拿到父窗口矩形。\n\n建议顺序：\n1. 点“延时抓取父窗口”\n2. 切到目标弹窗\n3. 抓到后再点“手动画框选择区域”",
            )
            return
        if self.overlay_window is not None:
            self.status_var.set("画框选择窗口已打开，请直接在屏幕上拖动选择。")
            return
        self.overlay_start = None
        self.overlay_rect_id = None
        try:
            self.window.withdraw()
        except Exception:
            pass
        overlay = tk.Toplevel(self.parent)
        self.overlay_window = overlay
        overlay.overrideredirect(True)
        overlay.attributes("-topmost", True)
        try:
            overlay.attributes("-alpha", 0.22)
        except Exception:
            pass
        screen_width = overlay.winfo_screenwidth()
        screen_height = overlay.winfo_screenheight()
        # 全屏遮罩用真实屏幕像素，绕过 DPI 自动缩放，否则会超出屏幕、框选坐标错位
        wt_dpi.raw_geometry(overlay, f"{screen_width}x{screen_height}+0+0")
        overlay.configure(bg="#0f172a")
        canvas = tk.Canvas(overlay, bg="#0f172a", highlightthickness=0, cursor="crosshair")
        canvas.pack(fill=tk.BOTH, expand=True)
        self.overlay_canvas = canvas
        parent_rect = self.window_rect or {}
        canvas.create_rectangle(
            parent_rect.get("left", 0),
            parent_rect.get("top", 0),
            parent_rect.get("right", 0),
            parent_rect.get("bottom", 0),
            outline="#60a5fa",
            width=3,
        )
        self.overlay_hint_id = canvas.create_text(
            max(220, parent_rect.get("left", 0) + 180),
            max(40, parent_rect.get("top", 0) - 20),
            text="请在父窗口内拖动画框选择区域，Esc 取消，松开鼠标后自动回到助手。",
            fill="#ffffff",
            font=("TkDefaultFont", 11, "bold"),
        )
        canvas.bind("<ButtonPress-1>", self._on_overlay_mouse_down)
        canvas.bind("<B1-Motion>", self._on_overlay_mouse_drag)
        canvas.bind("<ButtonRelease-1>", self._on_overlay_mouse_up)
        overlay.bind("<Escape>", lambda _event=None: self._cancel_overlay_capture(restore_status=True))
        overlay.focus_force()
        self.status_var.set("请在父窗口内拖动画框选择相对区域，按 Esc 可取消。")

    def _cancel_overlay_capture(self, restore_status=False):
        overlay = self.overlay_window
        self.overlay_window = None
        self.overlay_canvas = None
        self.overlay_rect_id = None
        self.overlay_hint_id = None
        self.overlay_start = None
        if overlay is not None:
            try:
                overlay.destroy()
            except Exception:
                pass
        try:
            if self.window.winfo_exists():
                self.window.deiconify()
                self.window.lift()
        except Exception:
            pass
        if restore_status:
            self.status_var.set("已取消画框选择区域。")

    def _clamp_overlay_point(self, x_value, y_value):
        rect = self.window_rect or {}
        left = int(rect.get("left", 0))
        top = int(rect.get("top", 0))
        right = int(rect.get("right", left))
        bottom = int(rect.get("bottom", top))
        clamped_x = min(max(int(x_value), left), right)
        clamped_y = min(max(int(y_value), top), bottom)
        return clamped_x, clamped_y

    def _on_overlay_mouse_down(self, event):
        if self.overlay_canvas is None:
            return
        start_x, start_y = self._clamp_overlay_point(event.x_root, event.y_root)
        self.overlay_start = (start_x, start_y)
        if self.overlay_rect_id is not None:
            self.overlay_canvas.delete(self.overlay_rect_id)
        self.overlay_rect_id = self.overlay_canvas.create_rectangle(
            start_x,
            start_y,
            start_x,
            start_y,
            outline="#facc15",
            width=3,
            dash=(6, 4),
        )

    def _on_overlay_mouse_drag(self, event):
        if self.overlay_canvas is None or self.overlay_rect_id is None or self.overlay_start is None:
            return
        current_x, current_y = self._clamp_overlay_point(event.x_root, event.y_root)
        self.overlay_canvas.coords(self.overlay_rect_id, self.overlay_start[0], self.overlay_start[1], current_x, current_y)

    def _on_overlay_mouse_up(self, event):
        if self.overlay_start is None:
            return
        end_x, end_y = self._clamp_overlay_point(event.x_root, event.y_root)
        start_x, start_y = self.overlay_start
        left = min(start_x, end_x)
        top = min(start_y, end_y)
        right = max(start_x, end_x)
        bottom = max(start_y, end_y)
        self._cancel_overlay_capture()
        if right - left < 4 or bottom - top < 4:
            self.status_var.set("画框区域过小，请重新框选。")
            return
        self._apply_absolute_region(left, top, right, bottom, "已按画框结果生成相对区域，可继续微调后复制。")

    def _apply_absolute_region(self, left, top, right, bottom, status_text):
        if not self.window_rect or not self.window_rect.get("width") or not self.window_rect.get("height"):
            self.status_var.set("请先抓取父窗口，再应用画框区域。")
            return
        parent_left = float(self.window_rect["left"])
        parent_top = float(self.window_rect["top"])
        parent_width = float(self.window_rect["width"])
        parent_height = float(self.window_rect["height"])
        rel_x = max(0.0, min(1.0, (float(left) - parent_left) / parent_width))
        rel_y = max(0.0, min(1.0, (float(top) - parent_top) / parent_height))
        rel_width = max(0.0, min(1.0, (float(right) - float(left)) / parent_width))
        rel_height = max(0.0, min(1.0, (float(bottom) - float(top)) / parent_height))
        center_x = int(round((float(left) + float(right)) / 2.0))
        center_y = int(round((float(top) + float(bottom)) / 2.0))
        self.var_center_x.set(str(center_x))
        self.var_center_y.set(str(center_y))
        self.var_region_x.set(f"{rel_x:.4f}")
        self.var_region_y.set(f"{rel_y:.4f}")
        self.var_region_width.set(f"{rel_width:.4f}")
        self.var_region_height.set(f"{rel_height:.4f}")
        self.status_var.set(status_text)
        self._refresh_preview()

    def _parse_float(self, value, default_value):
        try:
            return float(value)
        except Exception:
            return float(default_value)

    def _set_widget_visible(self, widget, visible):
        if widget is None:
            return
        if visible:
            widget.grid()
        else:
            widget.grid_remove()

    def _is_input_relative_action(self):
        return (self.var_action_name.get().strip() or "type_text_relative") == "type_text_relative"

    def _refresh_action_specific_fields(self):
        show_text_input = self._is_input_relative_action()
        self._set_widget_visible(getattr(self, "default_text_label", None), show_text_input)
        self._set_widget_visible(getattr(self, "default_text_entry", None), show_text_input)

    def _on_action_name_change(self, _event=None):
        if self._is_input_relative_action() and not self.var_text.get().strip():
            self.var_text.set("${runtime.sourceFilePath}")
        self._refresh_action_specific_fields()
        self._refresh_preview()

    def build_action_config(self):
        action_name = self.var_action_name.get().strip() or "type_text_relative"
        payload = {
            "action": action_name,
            "timeoutSeconds": 3.0 if action_name == "type_text_relative" else 2.5,
            "waitBefore": 0.0,
            "waitAfter": 0.15 if action_name == "type_text_relative" else 0.12,
            "parentWindow": {
                "title": self.var_parent_title.get().strip(),
                "className": self.var_parent_class.get().strip(),
                "frameworkId": self.var_parent_framework.get().strip(),
            },
            "relativeRegion": {
                "x": round(self._parse_float(self.var_region_x.get(), 0.45), 4),
                "y": round(self._parse_float(self.var_region_y.get(), 0.45), 4),
                "width": round(self._parse_float(self.var_region_width.get(), 0.32), 4),
                "height": round(self._parse_float(self.var_region_height.get(), 0.08), 4),
                "anchor": self.var_anchor.get().strip() or "center",
            },
        }
        if action_name == "type_text_relative":
            payload["text"] = self.var_text.get().strip() or "${runtime.sourceFilePath}"
        return payload

    def build_step_template(self):
        parent_title = self.var_parent_title.get().strip() or "请补充父窗口标题"
        action_name = self.var_action_name.get().strip() or "type_text_relative"
        return {
            "id": f"{action_name}_step",
            "name": "父窗口区域输入" if action_name == "type_text_relative" else "父窗口区域点击",
            "stage": "custom",
            "strategy": "action",
            "actionType": "action",
            "windowTitle": parent_title,
            "description": "通过父窗口相对区域点击输入文本。" if action_name == "type_text_relative" else "通过父窗口相对区域点击目标位置。",
            "actionConfig": self.build_action_config(),
        }

    def _refresh_preview(self):
        self._refresh_action_specific_fields()
        self._refresh_region_preview()
        preview = {
            "actionConfig": self.build_action_config(),
            "stepExample": self.build_step_template(),
        }
        self.preview_text.delete("1.0", tk.END)
        self.preview_text.insert("1.0", json.dumps(preview, ensure_ascii=False, indent=2))

    def _refresh_region_preview(self):
        canvas = getattr(self, "region_preview_canvas", None)
        if canvas is None:
            return
        canvas.delete("all")
        canvas_width = max(int(canvas.winfo_width() or 0), 520)
        canvas_height = max(int(canvas.winfo_height() or 0), 260)

        # 绘制暗色工程 CAD 网格底纹
        canvas.create_rectangle(0, 0, canvas_width, canvas_height, fill="#0f172a", outline="")
        grid_step = 24
        for gx in range(0, canvas_width, grid_step):
            canvas.create_line(gx, 0, gx, canvas_height, fill="#1e293b", width=1)
        for gy in range(0, canvas_height, grid_step):
            canvas.create_line(0, gy, canvas_width, gy, fill="#1e293b", width=1)

        if not self.window_rect or not self.window_rect.get("width") or not self.window_rect.get("height"):
            self.preview_metrics_var.set("预览摘要：尚未抓取父窗口，暂无像素尺寸与中心点信息")
            canvas.create_text(
                canvas_width / 2,
                canvas_height / 2,
                text="尚未抓取父窗口\n请先抓取父窗口后再画框或记录鼠标中心",
                fill="#94a3b8",
                font=("Microsoft YaHei UI", 11),
                justify=tk.CENTER,
            )
            return

        padding = 32
        preview_left = padding
        preview_top = padding
        preview_width = canvas_width - padding * 2
        preview_height = canvas_height - padding * 2
        parent_width_px = max(int(self.window_rect.get("width", 0) or 0), 1)
        parent_height_px = max(int(self.window_rect.get("height", 0) or 0), 1)

        # 绘制父窗口工程外框
        canvas.create_rectangle(
            preview_left,
            preview_top,
            preview_left + preview_width,
            preview_top + preview_height,
            fill="#1e293b",
            outline="#38bdf8",
            width=2,
        )

        region_x = max(0.0, min(1.0, self._parse_float(self.var_region_x.get(), 0.45)))
        region_y = max(0.0, min(1.0, self._parse_float(self.var_region_y.get(), 0.45)))
        region_width = max(0.0, min(1.0, self._parse_float(self.var_region_width.get(), 0.32)))
        region_height = max(0.0, min(1.0, self._parse_float(self.var_region_height.get(), 0.08)))
        region_width_px = max(1, int(round(parent_width_px * region_width)))
        region_height_px = max(1, int(round(parent_height_px * region_height)))
        region_left_px = int(round(parent_width_px * region_x))
        region_top_px = int(round(parent_height_px * region_y))
        region_center_x_px = int(round(region_left_px + region_width_px / 2.0))
        region_center_y_px = int(round(region_top_px + region_height_px / 2.0))

        region_left = preview_left + preview_width * region_x
        region_top = preview_top + preview_height * region_y
        region_right = min(preview_left + preview_width, region_left + preview_width * region_width)
        region_bottom = min(preview_top + preview_height, region_top + preview_height * region_height)

        # 绘制目标相对选区
        canvas.create_rectangle(
            region_left,
            region_top,
            region_right,
            region_bottom,
            fill="#1d4ed8",
            outline="#60a5fa",
            width=2,
        )

        center_x = (region_left + region_right) / 2.0
        center_y = (region_top + region_bottom) / 2.0

        # 高对比中心准星与标点
        canvas.create_line(center_x - 12, center_y, center_x + 12, center_y, fill="#f59e0b", width=2)
        canvas.create_line(center_x, center_y - 12, center_x, center_y + 12, fill="#f59e0b", width=2)
        canvas.create_oval(center_x - 3, center_y - 3, center_x + 3, center_y + 3, fill="#f59e0b", outline="#ffffff", width=1)

        anchor_text = self.var_anchor.get().strip() or "center"
        parent_title = self.var_parent_title.get().strip() or "目标父窗口"
        if len(parent_title) > 24:
            parent_title = parent_title[:22] + "..."

        canvas.create_text(
            preview_left + 8,
            preview_top - 12,
            text=f"🪟 父窗口: {parent_title} ({parent_width_px}×{parent_height_px}px)",
            anchor="w",
            fill="#38bdf8",
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        canvas.create_text(
            region_left + 6,
            max(preview_top + 14, region_top - 10),
            text=f"🎯 选区: {region_width:.3f}×{region_height:.3f} ({region_width_px}×{region_height_px}px) · {anchor_text}",
            anchor="w",
            fill="#93c5fd",
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        canvas.create_text(
            preview_left,
            preview_top + preview_height + 12,
            text=f"窗口矩形: {self.var_window_rect.get() or '未捕获'}",
            anchor="w",
            fill="#94a3b8",
            font=("Microsoft YaHei UI", 8),
        )
        canvas.create_text(
            preview_left,
            preview_top + preview_height + 26,
            text=f"中心点: ({region_center_x_px}, {region_center_y_px})   左上角: ({region_left_px}, {region_top_px})   相对比例: x={region_x:.4f}, y={region_y:.4f}",
            anchor="w",
            fill="#cbd5e1",
            font=("Microsoft YaHei UI", 8),
        )
        self.preview_metrics_var.set(
            "预览摘要："
            f"父窗口 {parent_width_px} x {parent_height_px}px；"
            f"区域 {region_width_px} x {region_height_px}px；"
            f"中心点 ({region_center_x_px}, {region_center_y_px})；"
            f"左上角比例 ({region_x:.4f}, {region_y:.4f})"
        )

    def _copy_payload(self, payload, label):
        self.parent.clipboard_clear()
        self.parent.clipboard_append(json.dumps(payload, ensure_ascii=False, indent=2))
        self.parent.update_idletasks()
        self.status_var.set(f"已复制 {label} 到剪贴板。")

    def copy_action_config(self):
        self._refresh_preview()
        self._copy_payload(self.build_action_config(), "actionConfig")

    def copy_step_template(self):
        self._refresh_preview()
        self._copy_payload(self.build_step_template(), "完整步骤样例")

    def copy_preview_json(self):
        try:
            content = self.preview_text.get("1.0", tk.END).strip()
            if content:
                self.parent.clipboard_clear()
                self.parent.clipboard_append(content)
                self.status_var.set(f"已复制预览配置 JSON 到剪贴板（{len(content)} 字符）。")
        except Exception:
            self.status_var.set("复制预览 JSON 失败。")

    # ---------- 批量画框采集：一个界面内连续框选多个控件，导出校准数据 ----------

    def start_multi_region_capture(self):
        if not self.window_rect or not self.window_rect.get("width") or not self.window_rect.get("height"):
            self.status_var.set("批量画框前必须先抓到父窗口，因为需要父窗口矩形换算相对比例。")
            messagebox.showinfo(
                "请先抓父窗口",
                "批量画框采集前，需要先拿到父窗口矩形。\n\n建议顺序：\n1. 点“延时抓取父窗口”\n2. 切到目标弹窗\n3. 抓到后再点“批量画框采集”",
                parent=self.window,
            )
            return
        if self.overlay_window is not None:
            self.status_var.set("单框画框窗口已打开，请先完成或取消它。")
            return
        if self.multi_overlay_window is not None:
            self.status_var.set("批量画框窗口已打开，请继续框选。")
            return
        self.multi_regions = []
        self._update_multi_region_count()
        self.multi_overlay_start = None
        self.multi_overlay_rect_id = None
        self.multi_overlay_region_items = []
        try:
            self.window.withdraw()
        except Exception:
            pass
        overlay = tk.Toplevel(self.parent)
        self.multi_overlay_window = overlay
        overlay.overrideredirect(True)
        overlay.attributes("-topmost", True)
        try:
            overlay.attributes("-alpha", 0.22)
        except Exception:
            pass
        screen_width = overlay.winfo_screenwidth()
        screen_height = overlay.winfo_screenheight()
        wt_dpi.raw_geometry(overlay, f"{screen_width}x{screen_height}+0+0")
        overlay.configure(bg="#0f172a")
        canvas = tk.Canvas(overlay, bg="#0f172a", highlightthickness=0, cursor="crosshair")
        canvas.pack(fill=tk.BOTH, expand=True)
        self.multi_overlay_canvas = canvas
        parent_rect = self.window_rect or {}
        canvas.create_rectangle(
            parent_rect.get("left", 0),
            parent_rect.get("top", 0),
            parent_rect.get("right", 0),
            parent_rect.get("bottom", 0),
            outline="#60a5fa",
            width=3,
        )
        canvas.create_text(
            max(240, parent_rect.get("left", 0) + 200),
            max(40, parent_rect.get("top", 0) - 20),
            text="批量画框：拖动框选控件，松开后输入名称继续；Del 撤销上一个；F2 完成；Esc 取消",
            fill="#ffffff",
            font=("TkDefaultFont", 11, "bold"),
        )
        canvas.bind("<ButtonPress-1>", self._on_multi_overlay_mouse_down)
        canvas.bind("<B1-Motion>", self._on_multi_overlay_mouse_drag)
        canvas.bind("<ButtonRelease-1>", self._on_multi_overlay_mouse_up)
        overlay.bind("<F2>", lambda _event=None: self._finish_multi_region_capture())
        overlay.bind("<Delete>", lambda _event=None: self._undo_last_multi_region())
        overlay.bind("<BackSpace>", lambda _event=None: self._undo_last_multi_region())
        overlay.bind("<Escape>", lambda _event=None: self._cancel_multi_region_capture(restore_status=True, clear_regions=True))
        overlay.focus_force()
        self._build_multi_toolbar()
        self.status_var.set("批量画框采集：连续框选各控件，松开鼠标后输入名称继续；Del 撤销；F2 完成。")

    def _on_multi_overlay_mouse_down(self, event):
        canvas = self.multi_overlay_canvas
        if canvas is None:
            return
        start_x, start_y = self._clamp_overlay_point(event.x_root, event.y_root)
        self.multi_overlay_start = (start_x, start_y)
        if self.multi_overlay_rect_id is not None:
            canvas.delete(self.multi_overlay_rect_id)
        self.multi_overlay_rect_id = canvas.create_rectangle(
            start_x, start_y, start_x, start_y, outline="#facc15", width=3, dash=(6, 4),
        )

    def _on_multi_overlay_mouse_drag(self, event):
        canvas = self.multi_overlay_canvas
        if canvas is None or self.multi_overlay_rect_id is None or self.multi_overlay_start is None:
            return
        current_x, current_y = self._clamp_overlay_point(event.x_root, event.y_root)
        canvas.coords(
            self.multi_overlay_rect_id,
            self.multi_overlay_start[0],
            self.multi_overlay_start[1],
            current_x,
            current_y,
        )

    def _on_multi_overlay_mouse_up(self, event):
        if self.multi_overlay_start is None:
            return
        end_x, end_y = self._clamp_overlay_point(event.x_root, event.y_root)
        start_x, start_y = self.multi_overlay_start
        left = min(start_x, end_x)
        top = min(start_y, end_y)
        right = max(start_x, end_x)
        bottom = max(start_y, end_y)
        self.multi_overlay_start = None
        if self.multi_overlay_rect_id is not None:
            try:
                self.multi_overlay_canvas.delete(self.multi_overlay_rect_id)
            except Exception:
                pass
            self.multi_overlay_rect_id = None
        if right - left < 4 or bottom - top < 4:
            self.status_var.set("画框区域过小，请重新框选。")
            return
        self._prompt_multi_region_tag(left, top, right, bottom)

    def _prompt_multi_region_tag(self, left, top, right, bottom):
        overlay = self.multi_overlay_window
        try:
            overlay.withdraw()
        except Exception:
            pass
        self._destroy_multi_toolbar()
        try:
            self.window.deiconify()
            self.window.lift()
        except Exception:
            pass
        tag = simpledialog.askstring(
            "控件名称",
            "这个框选的是哪个控件/区域？\n（如：Date/Time、默认高度、风速通道、风向通道、应用、开始校验、添加到数据…）",
            parent=self.window,
        )
        try:
            self.window.withdraw()
        except Exception:
            pass
        try:
            overlay.deiconify()
            overlay.lift()
            overlay.focus_force()
        except Exception:
            pass
        tag = (tag or "").strip()
        if not tag:
            self.status_var.set("已跳过该框选区域（未命名）。")
            self._build_multi_toolbar()
            return
        region = self._make_multi_region_record(tag, left, top, right, bottom)
        self.multi_regions.append(region)
        self._update_multi_region_count()
        if self.multi_overlay_canvas is not None:
            rect_id = self.multi_overlay_canvas.create_rectangle(
                left, top, right, bottom, outline="#ef4444", width=2,
            )
            text_id = self.multi_overlay_canvas.create_text(
                left + 6, top - 6, text=tag, anchor="w",
                fill="#ffffff", font=("TkDefaultFont", 9, "bold"),
            )
            self.multi_overlay_region_items.append((rect_id, text_id, tag, left, top, right, bottom))
        self.status_var.set(f"已记录 {tag}，继续框选下一个；Del 撤销上一个；F2 完成。")
        self._build_multi_toolbar()

    def _make_multi_region_record(self, tag, left, top, right, bottom):
        parent = self.window_rect or {}
        parent_width = max(float(parent.get("width", 0) or 0), 1.0)
        parent_height = max(float(parent.get("height", 0) or 0), 1.0)
        parent_left = float(parent.get("left", 0) or 0)
        parent_top = float(parent.get("top", 0) or 0)
        return {
            "tag": tag,
            "left": int(left),
            "top": int(top),
            "right": int(right),
            "bottom": int(bottom),
            "width": int(right - left),
            "height": int(bottom - top),
            "center_x": int(round((left + right) / 2.0)),
            "center_y": int(round((top + bottom) / 2.0)),
            "rel_x": round(max(0.0, min(1.0, (float(left) - parent_left) / parent_width)), 4),
            "rel_y": round(max(0.0, min(1.0, (float(top) - parent_top) / parent_height)), 4),
            "rel_width": round(max(0.0, min(1.0, (float(right) - float(left)) / parent_width)), 4),
            "rel_height": round(max(0.0, min(1.0, (float(bottom) - float(top)) / parent_height)), 4),
        }

    def _finish_multi_region_capture(self):
        self._cancel_multi_region_capture(restore_status=False)
        count = len(self.multi_regions)
        if not count:
            self.status_var.set("批量画框采集已退出（未记录任何区域），可重新开始。")
            return
        if messagebox.askyesno(
            "批量采集完成",
            f"已采集 {count} 个区域。\n\n是否立即将校准数据复制到剪贴板？\n（可直接粘贴发给 AI 做坐标校正，同时保存到 workspace/relative_region_calibration.json）",
            parent=self.window,
        ):
            self._copy_multi_region_calibration()
            self.status_var.set(f"批量画框采集完成，共 {count} 个区域，校准数据已复制到剪贴板。")
        else:
            self.status_var.set(f"批量画框采集完成，共 {count} 个区域，可点“导出校准数据”复制。")

    def _cancel_multi_region_capture(self, restore_status=False, clear_regions=False):
        overlay = self.multi_overlay_window
        self.multi_overlay_window = None
        self.multi_overlay_canvas = None
        self.multi_overlay_rect_id = None
        self.multi_overlay_start = None
        self.multi_overlay_region_items = []
        if overlay is not None:
            try:
                overlay.destroy()
            except Exception:
                pass
        self._destroy_multi_toolbar()
        if clear_regions:
            self.multi_regions = []
            self._update_multi_region_count()
        try:
            if self.window.winfo_exists():
                self.window.deiconify()
                self.window.lift()
        except Exception:
            pass
        if restore_status:
            if clear_regions:
                self.status_var.set("已取消批量画框采集并清空已采区域。")
            else:
                self.status_var.set("已取消批量画框采集。")

    # ---------- 批量画框采集：底部工具栏 / 撤销 / 一键复制校准数据 ----------

    def _build_multi_toolbar(self):
        """在屏幕底部中央创建不透明工具栏：完成采集 / 撤销上一个 / 取消。"""
        toolbar = tk.Toplevel(self.parent)
        self.multi_toolbar_window = toolbar
        toolbar.overrideredirect(True)
        toolbar.attributes("-topmost", True)
        toolbar.configure(bg="#1e293b")
        toolbar_width = wt_dpi.scale(640)
        toolbar_height = wt_dpi.scale(54)
        try:
            screen_width = toolbar.winfo_screenwidth()
            screen_height = toolbar.winfo_screenheight()
            x = max(0, (screen_width - toolbar_width) // 2)
            y = max(0, screen_height - wt_dpi.scale(88))
            wt_dpi.raw_geometry(toolbar, f"{toolbar_width}x{toolbar_height}+{x}+{y}")
        except Exception:
            pass
        tk.Label(
            toolbar,
            textvariable=self.var_multi_region_count,
            bg="#1e293b",
            fg="#e2e8f0",
            font=("TkDefaultFont", 10, "bold"),
        ).pack(side=tk.LEFT, padx=(14, 8), pady=8)
        tk.Button(
            toolbar,
            text="完成采集 (F2)",
            command=self._finish_multi_region_capture,
            bg="#22c55e",
            fg="#ffffff",
            relief=tk.FLAT,
            cursor="hand2",
            padx=14,
            pady=6,
        ).pack(side=tk.LEFT, padx=4)
        tk.Button(
            toolbar,
            text="撤销上一个 (Del)",
            command=self._undo_last_multi_region,
            bg="#f59e0b",
            fg="#ffffff",
            relief=tk.FLAT,
            cursor="hand2",
            padx=14,
            pady=6,
        ).pack(side=tk.LEFT, padx=4)
        tk.Button(
            toolbar,
            text="取消 (Esc)",
            command=lambda: self._cancel_multi_region_capture(restore_status=True, clear_regions=True),
            bg="#ef4444",
            fg="#ffffff",
            relief=tk.FLAT,
            cursor="hand2",
            padx=14,
            pady=6,
        ).pack(side=tk.LEFT, padx=4)
        # 无论焦点在 overlay 还是工具栏，F2 / Del / Esc 都生效
        toolbar.bind("<F2>", lambda _event=None: self._finish_multi_region_capture())
        toolbar.bind("<Delete>", lambda _event=None: self._undo_last_multi_region())
        toolbar.bind("<BackSpace>", lambda _event=None: self._undo_last_multi_region())
        toolbar.bind("<Escape>", lambda _event=None: self._cancel_multi_region_capture(restore_status=True, clear_regions=True))
        try:
            toolbar.lift()
        except Exception:
            pass

    def _destroy_multi_toolbar(self):
        toolbar = self.multi_toolbar_window
        self.multi_toolbar_window = None
        if toolbar is not None:
            try:
                toolbar.destroy()
            except Exception:
                pass

    def _undo_last_multi_region(self):
        """撤销最近一个框选区域：删除 overlay 上的图形并移出记录。"""
        if not self.multi_regions:
            self.status_var.set("没有可撤销的区域。")
            return
        self.multi_regions.pop()
        if self.multi_overlay_region_items and self.multi_overlay_canvas is not None:
            rect_id, text_id, _tag, _l, _t, _r, _b = self.multi_overlay_region_items.pop()
            try:
                self.multi_overlay_canvas.delete(rect_id)
            except Exception:
                pass
            try:
                self.multi_overlay_canvas.delete(text_id)
            except Exception:
                pass
        self._update_multi_region_count()
        remaining = len(self.multi_regions)
        self.status_var.set(f"已撤销上一个区域，剩余 {remaining} 个；继续框选或按 F2 完成。")
        if self.multi_toolbar_window is not None:
            self._destroy_multi_toolbar()
            self._build_multi_toolbar()

    def _update_multi_region_count(self):
        try:
            self.var_multi_region_count.set(f"批量采集：{len(self.multi_regions)} 个区域")
        except Exception:
            pass

    def _build_multi_region_calibration_payload(self):
        return {
            "windowRect": self.window_rect,
            "regionCount": len(self.multi_regions),
            "regions": self.multi_regions,
        }

    def _copy_multi_region_calibration(self):
        """构建校准数据，保存到 workspace 并复制到剪贴板。返回是否成功。"""
        data = self._build_multi_region_calibration_payload()
        try:
            payload = json.dumps(data, ensure_ascii=False, indent=2)
        except Exception as exc:
            self.status_var.set(f"导出序列化失败：{exc}")
            return False
        out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "workspace")
        try:
            os.makedirs(out_dir, exist_ok=True)
        except Exception:
            out_dir = os.path.dirname(os.path.abspath(__file__))
        out_path = os.path.join(out_dir, "relative_region_calibration.json")
        try:
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except Exception as exc:
            self.status_var.set(f"导出保存失败：{exc}")
            return False
        try:
            self.parent.clipboard_clear()
            self.parent.clipboard_append(payload)
            self.parent.update_idletasks()
        except Exception:
            pass
        return True

    def export_multi_region_calibration(self):
        if not self.window_rect or not self.multi_regions:
            self.status_var.set("请先抓父窗口并批量画框采集，再导出校准数据。")
            messagebox.showinfo("无数据", "请先抓取父窗口并批量画框采集，再导出校准数据。", parent=self.window)
            return
        if self._copy_multi_region_calibration():
            self.status_var.set(
                f"已导出 {len(self.multi_regions)} 个区域到 workspace/relative_region_calibration.json，并已复制到剪贴板。"
            )
        else:
            self.status_var.set("导出校准数据失败，请查看状态提示。")


class ServerMonitorWindow:
    """只读服务器监控窗口（现代化运维仪表盘）。"""
    def __init__(self, master, initial_url, on_url_change=None):
        self.on_url_change = on_url_change
        self.base_url = (initial_url or SERVER_MONITOR_DEFAULT_URL).strip().rstrip("/")
        self._fetching = False
        self._after_id = None
        self._closing = False
        self._raw_error = ""
        self._cached_log_lines = []

        self.window = tk.Toplevel(master)
        self.window.title("服务器监控（只读仪表盘）")
        pal = wt_theme.get_palette()
        self.window.configure(bg=pal["bg"])
        self.window.geometry("880x680")
        self.window.minsize(760, 520)
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)

        # ── 顶部控制栏 ──
        top = tk.Frame(
            self.window,
            bg=pal["surface"],
            highlightthickness=1,
            highlightbackground=pal["border"],
            padx=12,
            pady=8,
        )
        top.pack(fill=tk.X, padx=10, pady=(10, 6))

        tk.Label(
            top,
            text="服务器地址",
            bg=pal["surface"],
            fg=pal["text"],
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)
        self.url_var = tk.StringVar(value=self.base_url)
        url_entry = tk.Entry(
            top,
            textvariable=self.url_var,
            width=36,
            font=("Consolas", 9),
            relief=tk.SOLID,
            bd=1,
            highlightthickness=0,
        )
        url_entry.pack(side=tk.LEFT, padx=(8, 10))

        wt_theme.create_flat_button(
            top,
            text="🔄 刷新探测",
            command=self._apply_url_and_refresh,
            tone="primary",
            padx=12,
            pady=3,
        ).pack(side=tk.LEFT)

        self.auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            top,
            text="自动刷新 (2s)",
            variable=self.auto_var,
            bg=pal["surface"],
            fg=pal["text"],
            activebackground=pal["surface"],
            selectcolor=pal["surface"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.LEFT, padx=(12, 0))

        # 顶部右侧网络延迟徽标
        self.ping_badge = wt_theme.create_badge(top, "⏱️ 等待探测", tone="muted")
        self.ping_badge.pack(side=tk.RIGHT)

        # ── 4 块现代化指标卡片网格 ──
        cards_frame = tk.Frame(self.window, bg=pal["bg"])
        cards_frame.pack(fill=tk.X, padx=10, pady=(0, 6))
        for col_idx in range(4):
            cards_frame.columnconfigure(col_idx, weight=1, uniform="metric_card")

        self.conn_var = tk.StringVar(value="未连接")
        self.ping_var = tk.StringVar(value="等待探测")
        self.run_status_var = tk.StringVar(value="未知")
        self.activity_var = tk.StringVar(value="-")
        self.updated_var = tk.StringVar(value="-")
        self.heartbeat_var = tk.StringVar(value="轮询周期 2s")
        self.health_var = tk.StringVar(value="待检测")
        self.error_var = tk.StringVar(value="-")

        # 卡片 1：服务连接
        card0 = wt_theme.create_card_frame(cards_frame, padx=10, pady=8)
        card0.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        tk.Label(
            card0,
            text="🔌 服务连接",
            bg=pal["card"],
            fg=pal["muted"],
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w")
        self.conn_lbl = tk.Label(
            card0,
            textvariable=self.conn_var,
            bg=pal["card"],
            fg=pal["text"],
            font=("Microsoft YaHei UI", 11, "bold"),
            anchor="w",
        )
        self.conn_lbl.pack(anchor="w", pady=(3, 1))
        tk.Label(
            card0,
            textvariable=self.ping_var,
            bg=pal["card"],
            fg=pal["muted"],
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        ).pack(anchor="w")

        # 卡片 2：运行状态
        card1 = wt_theme.create_card_frame(cards_frame, padx=10, pady=8)
        card1.grid(row=0, column=1, sticky="nsew", padx=4)
        tk.Label(
            card1,
            text="⚡ 任务运行状态",
            bg=pal["card"],
            fg=pal["muted"],
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w")
        self.run_status_lbl = tk.Label(
            card1,
            textvariable=self.run_status_var,
            bg=pal["card"],
            fg=pal["text"],
            font=("Microsoft YaHei UI", 11, "bold"),
            anchor="w",
        )
        self.run_status_lbl.pack(anchor="w", pady=(3, 1))
        tk.Label(
            card1,
            textvariable=self.activity_var,
            bg=pal["card"],
            fg=pal["text_secondary"],
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        ).pack(anchor="w")

        # 卡片 3：状态心跳
        card2 = wt_theme.create_card_frame(cards_frame, padx=10, pady=8)
        card2.grid(row=0, column=2, sticky="nsew", padx=4)
        tk.Label(
            card2,
            text="⏱️ 状态心跳监测",
            bg=pal["card"],
            fg=pal["muted"],
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w")
        tk.Label(
            card2,
            textvariable=self.updated_var,
            bg=pal["card"],
            fg=pal["text"],
            font=("Consolas", 10, "bold"),
            anchor="w",
        ).pack(anchor="w", pady=(3, 1))
        tk.Label(
            card2,
            textvariable=self.heartbeat_var,
            bg=pal["card"],
            fg=pal["muted"],
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        ).pack(anchor="w")

        # 卡片 4：健康诊断
        card3 = wt_theme.create_card_frame(cards_frame, padx=10, pady=8)
        card3.grid(row=0, column=3, sticky="nsew", padx=(4, 0))
        tk.Label(
            card3,
            text="🛡️ 系统健康诊断",
            bg=pal["card"],
            fg=pal["muted"],
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w")
        self.health_lbl = tk.Label(
            card3,
            textvariable=self.health_var,
            bg=pal["card"],
            fg=pal["text"],
            font=("Microsoft YaHei UI", 11, "bold"),
            anchor="w",
        )
        self.health_lbl.pack(anchor="w", pady=(3, 1))
        err_row = tk.Frame(card3, bg=pal["card"])
        err_row.pack(fill=tk.X)
        tk.Label(
            err_row,
            textvariable=self.error_var,
            bg=pal["card"],
            fg=pal["muted"],
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        wt_theme.create_flat_button(
            err_row,
            text="📋 复制",
            command=self._copy_error_detail,
            tone="subtle",
            padx=4,
            pady=1,
            font=("Microsoft YaHei UI", 7),
        ).pack(side=tk.RIGHT)

        # ── 运行日志卡片与智能工具栏 ──
        log_card = wt_theme.create_card_frame(self.window, padx=8, pady=8)
        log_card.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        log_toolbar = tk.Frame(log_card, bg=pal["card"])
        log_toolbar.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            log_toolbar,
            text="📋 运行日志 (最后 300 行)",
            font=("Microsoft YaHei UI", 9, "bold"),
            bg=pal["card"],
            fg=pal["text"],
        ).pack(side=tk.LEFT, padx=(0, 10))

        # 搜索过滤
        tk.Label(
            log_toolbar,
            text="🔍",
            bg=pal["card"],
            fg=pal["muted"],
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.LEFT)
        self.log_search_var = tk.StringVar(value="")
        search_entry = tk.Entry(
            log_toolbar,
            textvariable=self.log_search_var,
            width=16,
            font=("Microsoft YaHei UI", 8),
            relief=tk.SOLID,
            bd=1,
        )
        search_entry.pack(side=tk.LEFT, padx=(2, 2))
        self.log_search_var.trace_add("write", lambda *_: self._filter_and_render_logs())
        wt_theme.create_flat_button(
            log_toolbar,
            text="✕",
            command=lambda: self.log_search_var.set(""),
            tone="subtle",
            padx=4,
            pady=1,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.LEFT, padx=(0, 10))

        # 级别筛选
        self.level_filter_var = tk.StringVar(value="全部")
        level_cb = ttk.Combobox(
            log_toolbar,
            textvariable=self.level_filter_var,
            values=["全部", "仅错误", "仅警告", "仅信息"],
            width=8,
            state="readonly",
            font=("Microsoft YaHei UI", 8),
        )
        level_cb.pack(side=tk.LEFT, padx=(0, 10))
        level_cb.bind("<<ComboboxSelected>>", lambda _: self._filter_and_render_logs())

        # 右侧操作
        self.pause_scroll_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            log_toolbar,
            text="⏸ 暂停滚屏",
            variable=self.pause_scroll_var,
            bg=pal["card"],
            fg=pal["text"],
            activebackground=pal["card"],
            selectcolor=pal["card"],
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.LEFT, padx=(0, 10))

        wt_theme.create_flat_button(
            log_toolbar,
            text="📋 复制可见日志",
            command=self._copy_visible_logs,
            tone="secondary",
            padx=8,
            pady=2,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT, padx=(4, 0))

        wt_theme.create_flat_button(
            log_toolbar,
            text="🧹 清屏",
            command=self._clear_logs_view,
            tone="subtle",
            padx=6,
            pady=2,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT)

        text_frame = tk.Frame(log_card, bg=pal["terminal_bg"])
        text_frame.pack(fill=tk.BOTH, expand=True)
        self.log_text = tk.Text(
            text_frame,
            wrap=tk.WORD,
            state=tk.DISABLED,
            bg=pal["terminal_bg"],
            fg=pal["terminal_fg"],
            insertbackground=pal["terminal_fg"],
            font=("Consolas", 9),
            relief=tk.FLAT,
            padx=8,
            pady=8,
        )
        scrollbar = tk.Scrollbar(text_frame, command=self.log_text.yview, relief=tk.FLAT)
        self.log_text.config(yscrollcommand=scrollbar.set)
        # 滚动条先 pack（防止内容长行挤压滚动条，与队列窗口日志区修复保持一致）
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # 日志配色统一从 wt_theme 取（深底变体），保持 1 处调用
        wt_logging.configure_log_tags(
            self.log_text, dark=True, font_family="Consolas", font_size=9
        )

        self._after_id = self.window.after(2000, self._poll_loop)

    @staticmethod
    def _friendly_error(error_text):
        text = str(error_text or "").strip()
        lowered = text.lower()
        if "10061" in text or "actively refused" in lowered or "connection refused" in lowered:
            return "监控服务未启动 (8767端口未监听)"
        if "timed out" in lowered or "10060" in text:
            return "连接超时：8767 端口未响应"
        if "10054" in text or "reset by peer" in lowered:
            return "连接被重置：服务器已重启"
        if "name or service not known" in lowered or "getaddrinfo" in lowered:
            return "无法解析监控服务地址"
        return text

    def _apply_url_and_refresh(self):
        url = self.url_var.get().strip().rstrip("/")
        if url:
            self.base_url = url
            if self.on_url_change:
                self.on_url_change(url)
        self.refresh()

    def refresh(self):
        if self._fetching:
            return
        self._fetching = True
        threading.Thread(target=self._fetch_worker, daemon=True).start()

    def _fetch_worker(self):
        t0 = time.perf_counter()
        try:
            status_payload = self._get_json("/api/status")
            ping_ms = int(max(0, (time.perf_counter() - t0) * 1000))
            logs_payload = self._get_json("/api/logs?tail=300")
        except Exception as exc:
            self._post_ui(lambda: self._mark_offline(str(exc)))
            self._fetching = False
            return
        self._post_ui(lambda: self._apply_payload(status_payload, logs_payload, ping_ms=ping_ms))
        self._fetching = False

    def _get_json(self, path):
        url = self.base_url + path
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=3) as response:
            return json.loads(response.read().decode("utf-8"))

    def _post_ui(self, callback):
        try:
            self.window.after(0, callback)
        except Exception:
            pass

    def _apply_payload(self, status_payload, logs_payload, ping_ms=None):
        pal = wt_theme.get_palette()
        self.conn_var.set("已连接")
        if ping_ms is not None:
            self.ping_var.set(f"延迟: {ping_ms} ms")
            tone = "success" if ping_ms < 60 else ("warning" if ping_ms < 300 else "danger")
            if hasattr(self, "ping_badge") and hasattr(self.ping_badge, "set_badge"):
                self.ping_badge.set_badge(f"⏱️ {ping_ms} ms", tone)
        status = str(status_payload.get("status", "unknown"))
        labels = {
            "idle": "空闲",
            "running": "运行中",
            "success": "成功",
            "failed": "失败",
            "unknown": "未知",
        }
        status_text = labels.get(status, status)
        self.run_status_var.set(status_text)
        if hasattr(self, "run_status_lbl"):
            st_color = pal["success_text"] if status in ("idle", "success") else (
                pal["primary_text"] if status == "running" else (
                    pal["danger_text"] if status == "failed" else pal["text"]
                )
            )
            self.run_status_lbl.configure(fg=st_color)

        self.activity_var.set(str(status_payload.get("activity") or "-"))
        raw_err = str(status_payload.get("error") or "").strip()
        self._raw_error = raw_err
        if raw_err and raw_err != "-":
            clean_err = self._friendly_error(raw_err)
            self.error_var.set(clean_err)
            self.health_var.set("⚠️ 存在异常")
            if hasattr(self, "health_lbl"):
                self.health_lbl.configure(fg=pal["danger_text"])
        else:
            self.error_var.set("无异常")
            self.health_var.set("✓ 运行正常")
            if hasattr(self, "health_lbl"):
                self.health_lbl.configure(fg=pal["success_text"])

        self.updated_var.set(str(status_payload.get("updatedAt") or "-"))
        self.heartbeat_var.set("实时同步正常")
        self._cached_log_lines = list(logs_payload.get("lines", []))
        self._filter_and_render_logs()

    def _render_logs(self, lines):
        self._cached_log_lines = list(lines)
        self._filter_and_render_logs()

    def _filter_and_render_logs(self):
        query = (self.log_search_var.get() or "").strip().lower()
        level_filter = (self.level_filter_var.get() or "全部").strip()

        filtered = []
        for line in self._cached_log_lines:
            s_line = str(line)
            if query and query not in s_line.lower():
                continue
            if level_filter == "仅错误":
                if self._classify_line(s_line) != "error":
                    continue
            elif level_filter == "仅警告":
                if self._classify_line(s_line) not in ("warning", "error"):
                    continue
            elif level_filter == "仅信息":
                if self._classify_line(s_line) not in ("info", "success", "system"):
                    continue
            filtered.append(s_line)

        current_content = self.log_text.get("1.0", "end-1c")
        new_content = "\n".join(filtered)
        if current_content == new_content:
            return

        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        for line in filtered:
            self.log_text.insert(tk.END, line + "\n", self._classify_line(line))
        self.log_text.config(state=tk.DISABLED)
        if not self.pause_scroll_var.get():
            self.log_text.see(tk.END)

    def _copy_visible_logs(self):
        text = self.log_text.get("1.0", "end-1c")
        if not text:
            return
        self.window.clipboard_clear()
        self.window.clipboard_append(text)

    def _copy_error_detail(self):
        err = self._raw_error or self.error_var.get()
        if err and err != "-":
            self.window.clipboard_clear()
            self.window.clipboard_append(err)

    def _clear_logs_view(self):
        self._cached_log_lines = []
        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.config(state=tk.DISABLED)

    @staticmethod
    def _classify_line(line):
        # 统一委托给 wt_logging：优先读写入方显式级别，缺失时关键字兜底。
        # 改造前此处与 _tag_for_line / 队列窗口各有一套规则，互不一致。
        return wt_logging.tag_for_line(line)

    def _mark_offline(self, error_text):
        pal = wt_theme.get_palette()
        self._raw_error = error_text
        friendly = self._friendly_error(error_text)
        self.conn_var.set(f"未连接")
        self.ping_var.set("服务离线")
        if hasattr(self, "ping_badge") and hasattr(self.ping_badge, "set_badge"):
            self.ping_badge.set_badge("⏱️ 离线", "danger")
        self.run_status_var.set("未知")
        if hasattr(self, "run_status_lbl"):
            self.run_status_lbl.configure(fg=pal["muted"])
        self.activity_var.set("-")
        self.error_var.set(friendly)
        self.health_var.set("⚠️ 服务离线")
        if hasattr(self, "health_lbl"):
            self.health_lbl.configure(fg=pal["danger_text"])
        self.updated_var.set("-")
        self.heartbeat_var.set("等待服务启动")

    def _poll_loop(self):
        if self._closing:
            return
        if self.auto_var.get():
            self.refresh()
        self._after_id = self.window.after(2000, self._poll_loop)

    def _on_close(self):
        self._closing = True
        if self._after_id is not None:
            try:
                self.window.after_cancel(self._after_id)
            except Exception:
                pass
        self.window.destroy()


# ---------------------------------------------------------------------------
# 统一鼠标滚轮路由（wt_wheel_router 共享模块）
# ---------------------------------------------------------------------------
# 历史问题：Simple 模式滚动区、左侧面板、步骤区各自 bind_all("<MouseWheel>")，
# 其中两处还用 Enter/Leave 动态 bind/unbind —— unbind_all 会把其他区域的
# 常驻绑定一并拆掉，导致滚轮时滚错区域或无响应（ttkbootstrap 2.0 源码
# 注释独立证实了同一坑）。统一方案与路由细节（含高精度触控板精细 delta
# 的余数累积，修复 |delta|<120 被 int(delta/120) 截断为 0 的零响应问题）
# 见 wt_wheel_router.py 模块文档。
_WHEEL_ROUTER = wt_wheel_router.ROUTER


class StepTimelineBar(tk.Frame):
    """可视化步骤水平进度时间线组件。
    
    展示自动化流程当前勾选执行的步骤链，实时反映当前进行中步骤、耗时与通过状态。
    """
    def __init__(self, parent, theme=None, **kwargs):
        bg_col = theme.get("card", "#ffffff") if theme else "#ffffff"
        super().__init__(parent, bg=bg_col, **kwargs)
        self.theme = theme or {}
        self.steps = []  # list of {"id": sid, "name": sname, "status": "pending"|"running"|"success"|"failed"|"skipped", "elapsed": 0.0}
        self.active_step_id = None
        self.step_start_time = None
        self._timer_id = None
        # 运行态：idle / running / finished / aborted / remote_running / remote_finished。
        # 之前只用 steps 是否为空推断看板文案，导致“进程在跑但没有步骤信息”时看板
        # 一直显示“待启动/暂无步骤”，与日志页不同步。
        self.run_state = "idle"
        self.run_started_at = None
        self.run_note = ""
        self.run_exit_code = None

        # 顶部微型摘要行
        summary_row = tk.Frame(self, bg=bg_col)
        summary_row.pack(fill=tk.X, padx=4, pady=(2, 4))

        self.summary_var = tk.StringVar(value="流程待启动")
        tk.Label(
            summary_row,
            textvariable=self.summary_var,
            font=("Microsoft YaHei UI", 9, "bold"),
            bg=bg_col,
            fg=self.theme.get("primary", "#1e40af"),
        ).pack(side=tk.LEFT)

        self.timer_var = tk.StringVar(value="")
        tk.Label(
            summary_row,
            textvariable=self.timer_var,
            font=("Consolas", 9),
            bg=bg_col,
            fg=self.theme.get("muted", "#64748b"),
        ).pack(side=tk.RIGHT)

        # 进度胶囊画布 (支持水平滚动)
        self.canvas = tk.Canvas(
            self,
            height=46,
            bg=self.theme.get("panel_soft", "#f8fafc"),
            highlightthickness=1,
            highlightbackground=self.theme.get("border", "#e2e8f0"),
            bd=0,
        )
        self.canvas.pack(fill=tk.X, expand=True, padx=4, pady=(0, 4))
        self.canvas.bind("<Configure>", lambda _e: self._render())

    def set_steps(self, step_list):
        """初始化要执行的步骤列表。"""
        self.steps = []
        for s in step_list:
            sid = str(s.get("id", "")).strip() if isinstance(s, dict) else str(s).strip()
            sname = str(s.get("name", "")).strip() if isinstance(s, dict) else ""
            if sid:
                self.steps.append({
                    "id": sid,
                    "name": sname,
                    "status": "pending",
                    "elapsed": 0.0,
                })
        self.active_step_id = None
        self.step_start_time = None
        self._update_summary()
        self._render()

    def begin_run(self, note=""):
        """标记一次本地运行开始：即使暂时没有步骤信息也要进入运行态并计时。"""
        self.run_state = "running"
        self.run_started_at = time.time()
        self.run_note = str(note or "")
        self.active_step_id = None
        self.step_start_time = None
        self._start_tick()
        self._update_summary()
        self._render()

    def abort_run(self, reason=""):
        """运行在启动进程前就被拦下（配置有误/文件缺失）：看板必须显式说明。"""
        self.run_state = "aborted"
        self.run_note = str(reason or "")
        self.active_step_id = None
        self.step_start_time = None
        self._stop_tick()
        self.timer_var.set("")
        self._update_summary()
        self._render()

    def begin_remote(self, count=0):
        """远程任务（服务器执行）：本机没有步骤输出，用任务数表达进度。

        清空上一轮本地运行的步骤：否则看板会拿旧步骤冒充远程任务的进度。
        """
        self.steps = []
        self.active_step_id = None
        self.step_start_time = None
        self.run_state = "remote_running"
        self.run_started_at = time.time()
        self.run_note = int(count or 0)
        self.run_exit_code = None
        self._start_tick()
        self._update_summary()
        self._render()

    def finish_remote(self, ok=0, failed=0, note=""):
        self.run_state = "remote_finished"
        self.run_note = str(note or "成功 {} / 失败 {}".format(int(ok), int(failed)))
        self._stop_tick()
        self.timer_var.set("")
        self._update_summary()
        self._render()

    def set_running(self, step_id):
        """将某一步置为正在执行态。"""
        step_id = str(step_id).strip()
        matched = False
        for s in self.steps:
            if s["id"] == step_id:
                s["status"] = "running"
                matched = True
                self.active_step_id = step_id
                self.step_start_time = time.time()
            elif s["status"] == "running":
                s["status"] = "success"
        if not matched and step_id:
            self.steps.append({
                "id": step_id,
                "name": "",
                "status": "running",
                "elapsed": 0.0,
            })
            self.active_step_id = step_id
            self.step_start_time = time.time()

        self._start_tick()
        self._update_summary()
        self._render()

    def set_step_finished(self, step_id, status="success", elapsed=0.0):
        """将某一步标记为完成态。"""
        step_id = str(step_id).strip()
        for s in self.steps:
            if s["id"] == step_id:
                s["status"] = status
                s["elapsed"] = elapsed or (time.time() - self.step_start_time if self.step_start_time else 0.0)
                break
        if self.active_step_id == step_id:
            self.active_step_id = None
            self.step_start_time = None
        self._update_summary()
        self._render()

    def finish_all(self, return_code=0):
        """流程结束，收尾所有步骤。"""
        self._stop_tick()
        for s in self.steps:
            if s["status"] == "running":
                s["status"] = "success" if return_code == 0 else "failed"
        self.active_step_id = None
        self.step_start_time = None
        self.run_state = "finished"
        self.run_exit_code = int(return_code) if return_code is not None else None
        self._update_summary()
        self._render()

    def sync_with_report(self, report):
        """根据最新运行报告校准所有步骤状态与耗时。"""
        if not isinstance(report, dict):
            return
        results = report.get("stepResults", [])
        if not results:
            return
        res_map = {}
        for r in results:
            if isinstance(r, dict):
                sid = str(r.get("stepId") or r.get("id") or "").strip()
                if sid:
                    res_map[sid] = r

        for s in self.steps:
            sid = s["id"]
            if sid in res_map:
                r = res_map[sid]
                st = str(r.get("status", "")).strip().lower()
                s["status"] = "success" if st in ("success", "passed") else ("failed" if st in ("failed", "error") else ("skipped" if st in ("skipped", "timeout") else st))
                s["elapsed"] = float(r.get("elapsedSeconds", 0.0) or 0.0)
                if not s["name"] and r.get("stepName"):
                    s["name"] = str(r["stepName"])
        self._update_summary()
        self._render()

    def _start_tick(self):
        self._stop_tick()
        self._tick()

    def _stop_tick(self):
        if self._timer_id:
            try:
                self.after_cancel(self._timer_id)
            except Exception:
                pass
            self._timer_id = None

    def _tick(self):
        if self.active_step_id and self.step_start_time:
            elapsed = time.time() - self.step_start_time
            self.timer_var.set(f"当前步耗时: {elapsed:.1f}s")
            self._timer_id = self.after(500, self._tick)
            return
        state = getattr(self, "run_state", "idle")
        started_at = getattr(self, "run_started_at", None)
        if state in ("running", "remote_running") and started_at:
            # 还没有具体步骤在跑（如无步骤信息/远程任务）：显示整轮已运行时长，
            # 避免看板“冻住”而日志页在持续输出。
            self.timer_var.set(f"已运行: {time.time() - started_at:.1f}s")
            self._timer_id = self.after(500, self._tick)
            return
        self.timer_var.set("")

    def _update_summary(self):
        state = getattr(self, "run_state", "idle")
        run_note = getattr(self, "run_note", "")
        if not self.steps:
            if state == "running":
                self.summary_var.set("执行中 · 已启动，等待步骤信息（详见运行日志）")
            elif state == "remote_running":
                self.summary_var.set(
                    "远程任务执行中（服务器侧，共 {} 个）".format(run_note or "-")
                )
            elif state == "remote_finished":
                self.summary_var.set("远程任务已结束：{}".format(run_note or "-"))
            elif state == "aborted":
                self.summary_var.set("未启动" + ("：" + run_note if run_note else ""))
            elif state == "finished":
                exit_code = getattr(self, "run_exit_code", None)
                if exit_code not in (0, None):
                    self.summary_var.set(
                        "运行失败（本次未执行任何步骤，退出码 {}）".format(exit_code)
                    )
                else:
                    self.summary_var.set("运行结束（本次未执行任何步骤）")
            else:
                self.summary_var.set("暂无执行流程步骤")
            return
        total = len(self.steps)
        done = sum(1 for s in self.steps if s["status"] in ("success", "failed", "skipped"))
        running = sum(1 for s in self.steps if s["status"] == "running")
        if state == "running" and done == 0 and running == 0:
            self.summary_var.set(f"已启动 · 共 {total} 步，等待第一步执行")
            return
        pct = int((done / total) * 100) if total > 0 else 0
        if running:
            self.summary_var.set(f"执行中: {done}/{total} 步 ({pct}%) · 正在执行第 {done + 1} 步")
        elif done > 0 and total > 0:
            failed = sum(1 for s in self.steps if s["status"] == "failed")
            if done == total:
                if failed:
                    self.summary_var.set(f"流程执行完成: {total} 步中 {failed} 步失败")
                else:
                    self.summary_var.set(f"流程执行完成: 全部 {total} 步成功 (100%)")
            else:
                if failed:
                    self.summary_var.set(f"流程中断: 已执行 {done}/{total} 步，其中 {failed} 步失败")
                else:
                    self.summary_var.set(f"流程提前结束: 已完成 {done}/{total} 步")
        else:
            self.summary_var.set(f"就绪待执行: 共 {total} 步")

    def _render(self):
        self.canvas.delete("all")
        if not self.steps:
            self.canvas.create_text(
                12, 23,
                anchor="w",
                text="点击 [启动自动化] 或 [仅执行所选步骤] 开始监控执行流水线",
                fill=self.theme.get("muted", "#94a3b8"),
                font=("Microsoft YaHei UI", 9),
            )
            return

        x = 10
        y = 8
        h = 30
        active_x = 0

        for idx, s in enumerate(self.steps):
            status = s["status"]
            sid = s["id"]
            name = s.get("name", "")
            elapsed = s.get("elapsed", 0.0)

            if status == "running":
                bg = "#dbeafe"
                fg = "#1e40af"
                border = "#3b82f6"
                dot = "🔵 "
                time_str = f" ({time.time() - self.step_start_time:.0f}s)" if self.step_start_time else ""
            elif status == "success":
                bg = "#dcfce7"
                fg = "#15803d"
                border = "#86efac"
                dot = "🟢 "
                time_str = f" ({elapsed:.1f}s)" if elapsed else ""
            elif status == "failed":
                bg = "#fee2e2"
                fg = "#b91c1c"
                border = "#fca5a5"
                dot = "🔴 "
                time_str = " (失败)"
            elif status == "skipped":
                bg = "#fef3c7"
                fg = "#b45309"
                border = "#fde68a"
                dot = "🟡 "
                time_str = " (跳过)"
            else:
                bg = "#ffffff"
                fg = "#64748b"
                border = "#cbd5e1"
                dot = "⚪ "
                time_str = ""

            label_text = f"{dot}{idx + 1}. {name or sid}{time_str}"
            text_width = len(label_text) * 7 + 20
            w = max(70, min(240, text_width))

            r = 6
            x1, y1, x2, y2 = x, y, x + w, y + h
            pts = [
                x1 + r, y1, x2 - r, y1, x2, y1,
                x2, y1 + r, x2, y2 - r, x2, y2,
                x2 - r, y2, x1 + r, y2, x1, y2,
                x1, y2 - r, x1, y1 + r, x1, y1,
            ]
            self.canvas.create_polygon(pts, smooth=True, fill=bg, outline=border, width=1.2)
            self.canvas.create_text(
                x + w / 2, y + h / 2,
                text=label_text,
                fill=fg,
                font=("Microsoft YaHei UI", 8, "bold" if status == "running" else "normal"),
            )

            if status == "running":
                active_x = x

            if idx < len(self.steps) - 1:
                arrow_x = x + w + 4
                self.canvas.create_line(
                    arrow_x, y + h / 2,
                    arrow_x + 12, y + h / 2,
                    fill="#cbd5e1",
                    arrow=tk.LAST,
                    arrowshape=(6, 8, 4),
                    width=1.5,
                )
                x = arrow_x + 18
            else:
                x = x + w + 10

        self.canvas.configure(scrollregion=(0, 0, max(x, self.canvas.winfo_width()), h + 16))
        if active_x > 0 and self.canvas.winfo_width() > 0:
            total_w = max(x, self.canvas.winfo_width())
            fraction = max(0.0, min(1.0, (active_x - self.canvas.winfo_width() / 3) / total_w))
            self.canvas.xview_moveto(fraction)


class _WizardProgressBar(tk.Canvas):
    """全链构建自绘进度条（纯 Canvas，无新依赖）。

    为什么不用 ttk.Progressbar：Windows 的 indeterminate 是默认「方块来回跑」，
    与总控台自绘卡片的视觉不搭。这里用一条圆角轨道 + 语义色填充：

      · determinate：填充缓动到目标值（30~50ms 一帧，到点自动吸附），
        完成后停在 100%；
      · indeterminate：低亮「扫光 + 呼吸」的收敛动效，链在后台跑、还没有逐步
        结果时使用（不再是方块撞墙）；
      · 中央药丸显示「第 n/14 步 · p%」，深浅底都可读；
      · 失败态由 set_tone("danger") 显式给出，不靠隐式规则自己变红。

    调用面与 ttk.Progressbar 保持兼容（既有调用点不用改）：
    config(value=…, maximum=…, mode=…)、start(interval)、stop()、
    pack/pack_forget（继承 Canvas）、cget("value"/"maximum")。
    """

    FRAME_MS = 33        # ≈30fps：肉眼平滑、CPU 占用可忽略
    EASE = 0.28          # 每帧向目标逼近比例（收尾吸附到整值）
    SWEEP_STEP = 0.022   # 扫光相位增量；相位走满一圈约 1.5s

    def __init__(self, master, theme=None, maximum=1, value=0, height=None, **kwargs):
        self._theme = dict(theme or {})
        px_height = height if height is not None else max(20, wt_dpi.scale(20))
        kwargs.setdefault("bg", self._theme.get("bg", "#f8fafc"))
        kwargs.setdefault("highlightthickness", 0)
        kwargs.setdefault("bd", 0)
        super().__init__(master, height=px_height, **kwargs)
        self._maximum = max(1.0, float(maximum or 1))
        self._value = min(self._maximum, max(0.0, float(value or 0)))
        self._target = self._value
        self._shown = self._value
        self._indeterminate = False
        self._phase = 0.0
        self._tone = "progress"
        self._timer_id = None
        self._destroyed = False
        self.bind("<Configure>", self._on_configure)
        self.bind("<Destroy>", self._on_destroy, add="+")

    # ── ttk.Progressbar 兼容调用面 ────────────────────────────────────────
    def configure(self, cnf=None, **kwargs):
        options = dict(cnf or {})
        options.update(kwargs)
        maximum = options.pop("maximum", None)
        if maximum is not None:
            self._maximum = max(1.0, float(maximum))
            self._value = min(self._value, self._maximum)
            self._target = min(self._target, self._maximum)
            self._shown = min(self._shown, self._maximum)
        mode = options.pop("mode", None)
        value = options.pop("value", None)
        if value is not None:
            self._value = min(self._maximum, max(0.0, float(value)))
            self._target = self._value
            self._ensure_animating()
        if mode is not None:
            if str(mode).strip().lower() == "indeterminate":
                self.start()
            else:
                self.stop()
        if options:
            super().configure(**options)
        self._redraw()

    config = configure

    def cget(self, key):
        name = str(key or "").strip().lower()
        if name == "value":
            return self._value
        if name == "maximum":
            return self._maximum
        if name == "mode":
            return "indeterminate" if self._indeterminate else "determinate"
        return super().cget(key)

    def start(self, interval=None):
        """进入 indeterminate 扫光态（interval 仅为兼容 ttk 调用面，节奏由本类定）。"""
        self._indeterminate = True
        self._tone = "progress"
        self._ensure_animating()

    def stop(self):
        """退出扫光态，填充缓动收敛到当前 value（重复调用幂等）。"""
        self._indeterminate = False
        self._target = self._value
        self._ensure_animating()

    def set_tone(self, tone):
        """显式设置语义色：progress / success / danger / warning / info。"""
        tone = str(tone or "").strip().lower()
        if tone in ("progress", "success", "danger", "warning", "info"):
            self._tone = tone
            self._redraw()

    # ── 动画 ──────────────────────────────────────────────────────────────
    def _ensure_animating(self):
        if self._destroyed or self._timer_id is not None:
            return
        try:
            self._timer_id = self.after(self.FRAME_MS, self._tick)
        except tk.TclError:  # 窗口已销毁：不再排帧
            self._timer_id = None
            self._destroyed = True

    def _cancel_timer(self):
        if self._timer_id is not None:
            try:
                self.after_cancel(self._timer_id)
            except Exception:  # noqa: BLE001 —— 已销毁的 after id 取消失败无需上报
                pass
            self._timer_id = None

    def _tick(self):
        self._timer_id = None
        if self._destroyed:
            return
        changed = False
        if self._indeterminate:
            self._phase = (self._phase + self.SWEEP_STEP) % 1.0
            changed = True
        delta = self._target - self._shown
        if abs(delta) <= 0.004:
            if self._shown != self._target:
                self._shown = self._target
                changed = True
        else:
            self._shown += delta * self.EASE
            changed = True
        if changed:
            self._redraw()
        if self._indeterminate or abs(self._target - self._shown) > 1e-9:
            self._ensure_animating()

    def _on_configure(self, _event=None):
        self._redraw()

    def _on_destroy(self, event=None):
        # <Destroy> 也会派发给子控件；只认自己的销毁，避免父窗口还在时误停
        if event is not None and getattr(event, "widget", None) is not self:
            return
        self._destroyed = True
        self._cancel_timer()

    def destroy(self):
        self._destroyed = True
        self._cancel_timer()
        super().destroy()

    @staticmethod
    def _round_rect_points(x0, y0, x1, y1, radius):
        """Canvas 圆角矩形：smoothed polygon 的经典取点法。"""
        x0, y0, x1, y1 = min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)
        r = max(0.0, min(float(radius), (x1 - x0) / 2.0, (y1 - y0) / 2.0))
        return [
            x0 + r, y0, x1 - r, y0, x1, y0,
            x1, y0 + r, x1, y1 - r, x1, y1,
            x1 - r, y1, x0 + r, y1, x0, y1,
            x0, y1 - r, x0, y0 + r, x0, y0,
        ]

    def _tone_color(self):
        key = {"progress": "info", "success": "success", "danger": "danger",
               "warning": "warning", "info": "info"}.get(self._tone, "info")
        return self._theme.get(key, "#0284c7")

    def display_text(self):
        """当前中央文字（测试与可访问性共用；不读 Tk item）。"""
        steps = int(round(self._value))
        total = int(round(self._maximum))
        steps = max(0, min(total, steps))
        if self._indeterminate:
            return "第 {}/{} 步 · 构建中…".format(steps, total)
        pct = int(round(100.0 * self._value / self._maximum)) if self._maximum else 0
        return "第 {}/{} 步 · {}%".format(steps, total, max(0, min(100, pct)))

    def _redraw(self):
        if self._destroyed:
            return
        try:
            self.delete("all")
            width = max(1, int(self.winfo_width()))
            height = max(1, int(self.winfo_height()))
            if width <= 4 or height <= 6:
                return  # 还没完成布局；<Configure> 会再来一次
            theme = self._theme
            track = theme.get("border", "#e2e8f0")
            pad = 1
            x0, y0, x1, y1 = pad, pad, width - pad, height - pad
            radius = (y1 - y0) / 2.0
            self.create_polygon(
                self._round_rect_points(x0, y0, x1, y1, radius),
                smooth=True, splinesteps=24,
                fill=track, outline=theme.get("border_dark", track))
            fill = self._tone_color()
            if self._indeterminate:
                self._draw_sweep(x0, x1, y0, y1, radius, fill, theme)
            else:
                span = (x1 - x0) * max(0.0, min(1.0, self._shown / self._maximum))
                if span >= 2.0:
                    self.create_polygon(
                        self._round_rect_points(x0, y0, x0 + span, y1,
                                                min(radius, span / 2.0)),
                        smooth=True, splinesteps=24, fill=fill, outline="")
            self._draw_caption(width, height, theme)
        except tk.TclError:  # 窗口正在销毁：本帧丢弃
            self._destroyed = True

    def _draw_sweep(self, x0, x1, y0, y1, radius, fill, theme):
        """低亮扫光：宽软带 + 窄亮芯，cosine 缓入缓出，不做方块撞墙。"""
        total = max(1.0, x1 - x0)
        band = total * (0.18 + 0.05 * math.sin(4 * math.pi * self._phase))
        band = max(total * 0.12, min(total * 0.30, band))
        travel = max(0.0, total - band)
        pos = 0.5 - 0.5 * math.cos(2 * math.pi * self._phase)
        left = x0 + travel * pos
        right = left + band
        soft = theme.get("info_soft", fill)
        self.create_polygon(
            self._round_rect_points(left, y0, right, y1, min(radius, band / 2.0)),
            smooth=True, splinesteps=16, fill=soft, outline="")
        core_w = band * 0.45
        core_left = left + (band - core_w) / 2.0
        self.create_polygon(
            self._round_rect_points(core_left, y0 + 1, core_left + core_w, y1 - 1,
                                    min(radius, core_w / 2.0)),
            smooth=True, splinesteps=16, fill=fill, outline="")

    def _draw_caption(self, width, height, theme):
        """中央药丸：先落文字再按 bbox 垫底，浅/深底都可读。"""
        text_id = self.create_text(
            width / 2.0, height / 2.0, text=self.display_text(),
            fill=theme.get("text", "#0f172a"),
            font=("Microsoft YaHei UI", 8, "bold"))
        box = self.bbox(text_id)
        if not box:
            return
        pad_x, pad_y = 7, 2
        px0 = max(2, box[0] - pad_x)
        py0 = max(2, box[1] - pad_y)
        px1 = min(width - 2, box[2] + pad_x)
        py1 = min(height - 2, box[3] + pad_y)
        pill_h = max(2.0, float(py1 - py0))
        self.create_polygon(
            self._round_rect_points(px0, py0, px1, py1, min(pill_h / 2.0, 8.0)),
            smooth=True, splinesteps=16,
            fill=theme.get("card", "#ffffff"),
            outline=theme.get("border", "#e2e8f0"), width=1)
        self.tag_raise(text_id)


class LauncherApp:
    def __init__(self, root):
        self.root = root
        self.root.title("WT 自动化项目总控台")
        wt_dpi.geometry(self.root, 1320, 860)
        self.root.minsize(wt_dpi.scale(1140), wt_dpi.scale(760))
        self.theme = wt_theme.get_palette()
        self.root.configure(bg=self.theme["bg"])

        self.process = None
        self.output_queue = queue.Queue()
        # 多塔串行队列生命周期标志：队列运行中为 True，全部结束（或停止）置 False
        self._mast_queue_active = False
        # 多塔队列停止请求：置 True 后队列在塔间隙中止
        self._mast_queue_stop = False
        self.status_var = tk.StringVar(value="状态：准备就绪")
        self.current_step_var = tk.StringVar(value="当前步骤：等待启动")
        self.process_var = tk.StringVar(value="流程进程：未运行")
        self.config_summary_var = tk.StringVar(value="配置概览：尚未检查")
        self.template_summary_var = tk.StringVar(value="模板库概览：尚未检查")
        self.template_category_var = tk.StringVar(value="")
        self.run_report_summary_var = tk.StringVar(value="运行报告：尚未生成")
        self.run_report_meta_var = tk.StringVar(value="最近一次流程执行后，会在这里展示结构化运行结果。")
        # 「运行日志」页的完整行缓冲与过滤条件。缓冲独立于 Text 控件保存 ——
        # 切换过滤条件时要能重新筛选全量行，而不只是当前可见的那部分。
        self._log_all_lines = []
        self._log_filter = wt_log_query.LogFilter()
        self.log_quick_mode_var = tk.StringVar(value="all")
        self.step_timeline = None
        self.skip_setup_var = tk.BooleanVar(value=False)
        self.pre_raise_var = tk.BooleanVar(value=True)
        self.show_monitor_var = tk.BooleanVar(value=True)
        self.flow_steps = []
        self.flow_step_display_map = {}
        self.step_check_vars = {}
        self.step_selection_count_var = tk.StringVar(value="已选 0/0 步")
        self.step_filter_var = tk.StringVar(value="")
        self.step_only_selected_var = tk.BooleanVar(value=False)
        self.flow_packages = []
        self.selected_flow_package_var = tk.StringVar(value="")
        self.step_scroll_hint_var = tk.StringVar(value="步骤列表位置：顶部")
        self.flow_definition_path_var = tk.StringVar(value=FLOW_DEFINITION_FILE)
        self.template_categories = []
        self._task_server_process = None
        self._launcher_subprocess_log_handles = []

        launcher_state, _state_error = load_json_file(LAUNCHER_STATE_FILE)
        launcher_state = launcher_state or {}
        self.simple_mode_flows = {}
        simple_flows = launcher_state.get("simpleModeFlows", {})
        if isinstance(simple_flows, dict):
            self.simple_mode_flows.update(simple_flows)
        self.simple_mode_enabled = {}
        simple_enabled = launcher_state.get("simpleModeEnabled", {})
        if isinstance(simple_enabled, dict):
            self.simple_mode_enabled.update(simple_enabled)
        # 环节绑定契约（P0-A1）：state 里没有绑定时用 chain_manifest 的默认流程，
        # 有绑定但文件/流程包/占位符不匹配时启动即 fail-closed。
        self.chain_manifest, self._chain_manifest_error = mup_input_contract.load_chain_manifest(BASE_DIR)
        self._chain_manifest_problems = []
        self._active_simple_section_key = ""
        raw_monitor_url = launcher_state.get("serverMonitorUrl") or SERVER_MONITOR_DEFAULT_URL
        self.server_monitor_url = str(raw_monitor_url).strip().rstrip("/") or SERVER_MONITOR_DEFAULT_URL
        raw_task_url = launcher_state.get("taskQueueUrl") or TASK_SERVER_DEFAULT_URL
        self.task_queue_url = str(raw_task_url).strip().rstrip("/") or TASK_SERVER_DEFAULT_URL
        self.task_queue_user = str(launcher_state.get("taskQueueUser") or "").strip()
        self.task_queue_token = str(launcher_state.get("taskQueueToken") or "").strip()
        # 记住最近一次使用的远程服务器地址：Simple 界面“切远程”时本机要变成提交客户端，
        # 没有这一项就只能停在 127.0.0.1 上（出现“以为提交到服务器、其实提交到本机”的问题）。
        self.simple_remote_task_url = (
            str(launcher_state.get("simpleRemoteTaskUrl") or "").strip().rstrip("/")
        )
        raw_history_urls = launcher_state.get("historyServerUrls") or []
        self.history_server_urls = [str(u).strip() for u in raw_history_urls if str(u).strip()]
        self.simple_remote_var = tk.BooleanVar(value=bool(launcher_state.get("simpleModeRemote", False)))
        # 段间完成门判据面：False=本地 Vault 文件面（默认，行为不变）；
        # True=数据库状态面（内网模式 B：服务器 Vault 不可见，只有 SQL 可达）。
        # 首次运行且当前配置的 Vault 本机不可达时，默认勾选库面门，避免
        # “文件面永远等不到产物、看起来像卡死”；用户显式保存过的选择始终优先。
        _gate_db_default = False
        try:
            import mup_profiles as _mup_profiles
            _vault = (_mup_profiles.active_profile() or {}).get("vault") or {}
            _vault_kind = str(_vault.get("kind") or "").lower()
            _vault_root = str(_vault.get("root") or "").strip()
            if _vault_kind == "ftp" or (_vault_root and not os.path.isdir(_vault_root)):
                _gate_db_default = True
        except Exception:  # noqa: BLE001 —— 探测失败沿用旧默认
            pass
        self.simple_gate_db_var = tk.BooleanVar(
            value=bool(launcher_state.get("simpleGateDbFace", _gate_db_default)))
        # Simple 远程队列共享状态：轮询线程与主线程都会读写，用可重入锁保护
        self._simple_remote_lock = threading.RLock()
        self._simple_remote_task_ids = {}
        self._simple_remote_stop = False
        # 段间完成门（cfd/comprehensive）的停止信号：背景门线程轮询它提前退出
        self._simple_gate_cancel = False
        self._simple_remote_outcomes = {}
        self._simple_remote_total = 0
        # 市场项目工作文件夹（自动解析键入值，仅在选择后对 Simple 环节运行生效；未指定不影响现有流程）
        self.project_work_dir = str(launcher_state.get("projectWorkDir") or "").strip()
        self.project_params = launcher_state.get("projectParams") or {}
        if not isinstance(self.project_params, dict):
            self.project_params = {}
        # 恢复时校验「路径 + 参数」是一对：目录已不存在（删除/改名/换机）或根本没选
        # 项目文件夹时，参数一并作废，否则旧文件夹的解析结果与挂载层会在重启后继续
        # 显示、继续参与构建。
        if not self.project_work_dir or not os.path.isdir(self.project_work_dir):
            self.project_work_dir = ""
            self.project_params = {}
        # 参数里的本地挂载层若已失效（旧路径/换机），内存里先剔除；向导刷新时摘要会带
        # 「已忽略 N 个失效的本地层」，预览②也只展示真实存在的层。
        self._project_layer_notice = self._project_layer_notice_text(
            self._drop_invalid_project_layers(self.project_params))
        # 下拉选项列表（Cp 版本 / 风机类型型号）：固定种子 + 用户自行新建/删除，持久化到 launcher_state。
        # 加载语义见 wt_simple_options.load_options：仅「键缺失」时播种默认项；
        # 已存在显式列表（含用户主动删空后的空列表）即完全尊重，避免删掉又被默认值复活。
        for _opt_kind, _opt_meta in wt_simple_options.OPTION_KINDS.items():
            setattr(
                self,
                _opt_meta["attr"],
                wt_simple_options.load_options(
                    launcher_state.get(_opt_meta["state_key"]),
                    _opt_meta["defaults"],
                ),
            )
        # 当前项目识别出的测风塔编号（供「测风塔对象编号」下拉选项）
        self.project_mast_ids = []
        # 加载项目文件夹时解析出的「解析参数」摘要（供「项目计算参数」对话框的「解析参数」标签页查看）
        self.parsed_project_info = None
        self.parsed_diag = None
        # 若 launcher_state 已保存过项目文件夹，则启动时即预解析摘要，便于直接查看
        if str(getattr(self, "project_work_dir", "") or "").strip():
            try:
                self.parsed_project_info = wt_project_workdir_parser.summarize_project_work_dir(
                    self.project_work_dir, self.project_params or {})
            except Exception as exc:
                self.parsed_project_info = None
                self.parsed_diag = {"error": str(exc)}
            if self.parsed_project_info is None and self.parsed_diag is None:
                self.parsed_diag = wt_project_workdir_parser.diagnose_project_work_dir(self.project_work_dir)
            # 摘要里已带 mast_ids：顺手恢复「测风塔对象编号」下拉，不必等用户重选文件夹
            if isinstance(self.parsed_project_info, dict):
                self.project_mast_ids = [
                    str(item) for item in (self.parsed_project_info.get("mast_ids") or [])]
        # 顶层模式：wizard=全链构建（默认）、simple=分步执行、advanced=专家模式。
        # 2026-11-23 改版：老的“simple”用户一次性迁到“全链构建”，之后完全尊重用户选择。
        saved_mode = str(launcher_state.get("uiMode") or "").strip().lower()
        if saved_mode == "advanced":
            self._initial_ui_mode = "advanced"
        elif saved_mode in ("wizard", "simple"):
            if saved_mode == "simple" and launcher_state.get("uiModeV2") is not True:
                self._initial_ui_mode = "wizard"
            else:
                self._initial_ui_mode = saved_mode
        else:
            self._initial_ui_mode = "wizard"
        self.enable_ai_intervention_var = tk.BooleanVar(value=bool(launcher_state.get("enableAiIntervention", False)))
        # 执行中自动更新控件模板开关：勾选后每次运行截图并与上次模板对比、不一致才替换，
        # 自动关联步骤兜底；不勾选则完全不采集/不更新模板（默认关闭，防止假成功污染模板库）
        self.template_auto_update_var = tk.BooleanVar(value=bool(launcher_state.get("templateAutoUpdate", False)))
        self.ui_scale_var = tk.StringVar(value=wt_dpi.scale_to_label(wt_dpi.load_scale_config()))
        self.flow_definition_path_var.set(launcher_state.get("flowDefinitionPath") or FLOW_DEFINITION_FILE)
        state_step_order = launcher_state.get("stepOrderByFlowPath", {})
        self.step_order_by_flow_path = state_step_order if isinstance(state_step_order, dict) else {}

        initial_repo_root = launcher_state.get("repoRoot") or os.environ.get("UI_TARS_REPO_ROOT") or PROJECT_SETTINGS.get(
            "UI_TARS_REPO_ROOT", DEFAULT_UI_TARS_REPO_ROOT
        )
        initial_config_path = launcher_state.get("configPath") or os.environ.get("UI_TARS_CLI_CONFIG") or PROJECT_SETTINGS.get(
            "UI_TARS_CLI_CONFIG", DEFAULT_UI_TARS_CONFIG
        )
        config_data, _error = load_json_file(initial_config_path)
        config_data = config_data or {}

        self.ui_tars_repo_var = tk.StringVar(value=initial_repo_root)
        self.ui_tars_config_path_var = tk.StringVar(value=initial_config_path)
        self.api_key_var = tk.StringVar(
            value=launcher_state.get("apiKey")
            or os.environ.get("VOLC_API_KEY")
            or os.environ.get("UI_TARS_API_KEY")
            or config_data.get("apiKey", "")
        )
        self.model_name_var = tk.StringVar(
            value=launcher_state.get("model")
            or os.environ.get("MODEL_NAME")
            or os.environ.get("UI_TARS_MODEL")
            or config_data.get("model", "")
            or DEFAULT_MODEL_NAME
        )
        self.base_url_var = tk.StringVar(
            value=launcher_state.get("baseURL")
            or os.environ.get("UI_TARS_VLM_BASE_URL")
            or config_data.get("baseURL", "")
            or DEFAULT_BASE_URL
        )
        self.use_responses_api_var = tk.BooleanVar(
            value=bool(launcher_state.get("useResponsesApi", config_data.get("useResponsesApi", False)))
        )
        self.show_api_key_var = tk.BooleanVar(value=False)
        self.recent_models = self._normalize_recent_models(launcher_state.get("recentModels", []))
        self.model_history_var = tk.StringVar(value="")
        self.model_history_values = []

        self._configure_styles()
        self._build_ui()
        self._refresh_api_entry_mode()
        self._refresh_model_history_options(select_current=True)
        self._refresh_config_summary()
        self._refresh_template_library_summary()
        self._load_recent_log()
        self.current_run_report = None
        self.run_report_step_items = []
        self._refresh_run_report_view()
        self._refresh_flow_steps()
        # 启动即校验环节绑定（A1）：绑错文件/流程包/占位符不匹配 → 日志报错并阻止运行。
        self._chain_validate(log=True)
        if self.ui_mode_var.get() == "wizard":
            # 进主循环后再刷新，避免启动时同步解析项目/查库拖慢首屏
            self.root.after(150, self._wizard_refresh)
        self.root.after(120, self._poll_output_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self):
        container = tk.Frame(self.root, padx=16, pady=16, bg=self.theme["bg"])
        container.pack(fill=tk.BOTH, expand=True)

        # ── 头部：标题 + 模式切换 ──
        header = tk.Frame(container, bg=self.theme["primary"], padx=20, pady=14)
        header.pack(fill=tk.X)
        header.columnconfigure(0, weight=1)

        title_frame = tk.Frame(header, bg=self.theme["primary"])
        title_frame.grid(row=0, column=0, sticky="w")
        tk.Label(
            title_frame,
            text="WT 自动化项目总控台",
            font=("Microsoft YaHei UI", 16, "bold"),
            bg=self.theme["primary"],
            fg="white",
        ).pack(anchor="w")
        tk.Label(
            title_frame,
            text="集成流程运行监测、模板制作、运行检测、模型配置编辑与日志打包",
            fg="#dbeafe",
            bg=self.theme["primary"],
        ).pack(anchor="w", pady=(2, 0))

        # 模式切换胶囊（顶部右侧）
        mode_frame = tk.Frame(
            header,
            bg="#1d4ed8",
            padx=3,
            pady=3,
            highlightthickness=1,
            highlightbackground="#3b82f6",
        )
        mode_frame.grid(row=0, column=1, sticky="e", padx=(20, 0))
        self.ui_mode_var = tk.StringVar(value=self._initial_ui_mode)

        self.btn_wizard_mode = tk.Button(
            mode_frame,
            text="🚀 全链构建",
            font=("Microsoft YaHei UI", 10, "bold"),
            command=lambda: self._switch_ui_mode("wizard"),
            relief=tk.FLAT,
            bd=0,
            padx=14,
            pady=5,
            cursor="hand2",
        )
        self.btn_wizard_mode.pack(side=tk.LEFT, padx=(0, 2))

        self.btn_simple_mode = tk.Button(
            mode_frame,
            text="🧩 分步执行",
            font=("Microsoft YaHei UI", 10, "bold"),
            command=lambda: self._switch_ui_mode("simple"),
            relief=tk.FLAT,
            bd=0,
            padx=14,
            pady=5,
            cursor="hand2",
        )
        self.btn_simple_mode.pack(side=tk.LEFT, padx=(0, 2))

        self.btn_advanced_mode = tk.Button(
            mode_frame,
            text="⚙ 专家模式",
            font=("Microsoft YaHei UI", 10, "bold"),
            command=lambda: self._switch_ui_mode("advanced"),
            relief=tk.FLAT,
            bd=0,
            padx=14,
            pady=5,
            cursor="hand2",
        )
        self.btn_advanced_mode.pack(side=tk.LEFT)
        self._update_mode_button_styles()

        # ── 模式内容主容器（使用 grid 空间复用，避免 pack_forget 造成全量重排与黑闪） ──
        self.content_box = tk.Frame(container, bg=self.theme["bg"])
        self.content_box.pack(fill=tk.BOTH, expand=True, pady=(12, 0))
        self.content_box.grid_rowconfigure(0, weight=1)
        self.content_box.grid_columnconfigure(0, weight=1)

        # ── 全链构建（默认）内容区：面向现场人员的三步向导 ──
        self.wizard_frame = tk.Frame(self.content_box, bg=self.theme["bg"])
        self.wizard_frame.grid(row=0, column=0, sticky="nsew")
        self._build_wizard_panel(self.wizard_frame)

        # ── Simple/分步执行内容区 ──
        self.simple_frame = tk.Frame(self.content_box, bg=self.theme["bg"])
        self.simple_frame.grid(row=0, column=0, sticky="nsew")
        self._build_simple_panel(self.simple_frame)

        # ── Advanced 模式内容区（原界面） ──
        self.advanced_frame = tk.Frame(self.content_box, bg=self.theme["bg"])
        self.advanced_frame.grid(row=0, column=0, sticky="nsew")

        self.main_paned = tk.PanedWindow(
            self.advanced_frame,
            orient=tk.HORIZONTAL,
            sashwidth=4,
            sashrelief=tk.FLAT,
            showhandle=False,
            bd=0,
            bg=self.theme["border"],
            sashcursor="sb_h_double_arrow",
            opaqueresize=False,
        )
        self.main_paned.pack(fill=tk.BOTH, expand=True)

        left_frame = tk.Frame(
            self.main_paned,
            width=430,
            padx=14,
            pady=14,
            bg=self.theme["card"],
            highlightthickness=1,
            highlightbackground=self.theme["border"],
        )
        left_frame.pack_propagate(False)

        right_frame = tk.Frame(
            self.main_paned,
            padx=14,
            pady=14,
            bg=self.theme["card"],
            highlightthickness=1,
            highlightbackground=self.theme["border"],
        )

        self.main_paned.add(left_frame, minsize=wt_dpi.scale(360))
        self.main_paned.add(right_frame, minsize=wt_dpi.scale(760))
        self.root.after(120, lambda: self._set_left_panel_width(430))

        self._build_left_panel(left_frame)
        self._build_right_panel(right_frame)

        # 初始模式显示与隐藏设置（使用 grid_remove 保留几何计算与底层资源，不占主窗 resize 计算）
        self._show_ui_mode(self.ui_mode_var.get())

    # ── 模式切换 ──────────────────────────────────────────────────────────────

    def _update_mode_button_styles(self):
        active_bg = "#ffffff"
        inactive_bg = "#1d4ed8"
        active_fg = self.theme["primary"]
        inactive_fg = "#bfdbfe"
        mode = self.ui_mode_var.get()
        for button, key in (
            (getattr(self, "btn_wizard_mode", None), "wizard"),
            (self.btn_simple_mode, "simple"),
            (self.btn_advanced_mode, "advanced"),
        ):
            if button is None:
                continue
            button.config(
                bg=active_bg if mode == key else inactive_bg,
                fg=active_fg if mode == key else inactive_fg,
            )

    def _show_ui_mode(self, mode):
        """只显示指定顶层模式；另外两个 grid_remove（保留布局与状态）。"""
        if mode not in ("wizard", "simple", "advanced"):
            mode = "wizard"
        for key, frame in (
            ("wizard", getattr(self, "wizard_frame", None)),
            ("simple", getattr(self, "simple_frame", None)),
            ("advanced", getattr(self, "advanced_frame", None)),
        ):
            if frame is None:
                continue
            if key == mode:
                frame.grid()
            else:
                frame.grid_remove()

    def _switch_ui_mode(self, mode, focus_section=None):
        if mode not in ("wizard", "simple", "advanced"):
            return
        self.ui_mode_var.set(mode)
        self._update_mode_button_styles()

        # 使用 tk busy 遮罩拦截用户交互并防止半途未完成布局渲染暴露
        try:
            self.root.tk.call("tk", "busy", "hold", self.root)
        except Exception:
            pass

        try:
            self._show_ui_mode(mode)
            if mode == "wizard":
                try:
                    self._wizard_refresh()
                except Exception:  # noqa: BLE001 —— 刷新失败不阻断切换
                    pass
            self.root.update_idletasks()
            try:
                self._simple_save_state()
            except Exception:
                pass
        finally:
            try:
                self.root.tk.call("tk", "busy", "forget", self.root)
            except Exception:
                pass
        if mode == "simple" and focus_section:
            try:
                self.root.after(120, lambda: self._simple_focus_section(focus_section))
            except Exception:  # noqa: BLE001 —— 跳转失败不影响模式切换
                pass

    # 报告里的工作表键 → 分步执行卡片键（失败后“到分步执行修复”按此定位）
    SHEET_TO_SIMPLE_SECTION = {
        "project": "project", "site": "project",
        "terrain": "terrain", "roughness": "terrain",
        "weather": "weather", "turbine": "turbine",
        "element": "element", "mapping": "element",
        "cfd": "cfd",
        "synthesis": "comprehensive", "curtailment": "comprehensive",
        "large-park": "comprehensive",
        "export-result": "export_result",
    }

    def _simple_focus_section(self, section_key):
        """把分步执行页滚动到指定环节并短暂高亮，用于从全链构建失败处继续。"""
        if not section_key:
            return
        widgets = getattr(self, "_simple_section_widgets", {}) or {}
        entry = widgets.get(section_key)
        canvas = getattr(self, "_simple_canvas", None)
        scrollable = getattr(self, "_simple_scrollable", None)
        if not entry or canvas is None or scrollable is None:
            return
        frame = entry.get("frame")
        if frame is None:
            return
        try:
            self.root.update_idletasks()
            total = max(1, int(scrollable.winfo_height()))
            fraction = max(0.0, min(0.98, float(frame.winfo_y()) / float(total)))
            canvas.yview_moveto(fraction)
            original = frame.cget("highlightbackground")
            frame.config(highlightbackground=self.theme["primary"], highlightthickness=2)
            self.root.after(
                1600, lambda: frame.config(highlightbackground=original, highlightthickness=1))
        except Exception:  # noqa: BLE001 —— 定位失败不影响使用
            pass

    # ── Simple 模式界面 ──────────────────────────────────────────────────────

    # ── Simple 模式环节执行序（列表即执行序驱动点，见 _run_simple_mode/_start_simple_queue）──
    # 冷启动"全勾"时按下方依赖拓扑顺序执行：每个环节依赖上一步落盘/驻留于 MUP 库的产物，
    # 若前序未完成（站点未建、投影未设、元素未挂），后续标签页在界面中根本不存在，会停在错误现场。
    # 调整某环节顺序 = 调整此列表位置；勾选由 simple_section_vars 单独控制，互不影响。
    #
    #  · terrain(新建地形信息数据) 必须最先：新项目库中尚无地形对象，project 检索需要它，
    #    地形对象是后续 project/weather/turbine/element 共同的地图基座。
    #  · project(新建工程项目/站点) 次之：站点与投影确定后，气象/元素标签页才在站点编辑器
    #    （MUP.MSC ...SiteEditorViewModel）下存在；此前强行进入 weather/element 会因标签缺失失败。
    #  · weather(新建气象数据) → turbine(新建风机类型) → element(新增及配置元素)：顺序相依，
    #    气象数据挂到站点，元素（测风点/风机）挂到已建的塔/机位上。
    #  · cfd(发送 CFD 计算) → comprehensive(发送综合计算) → export_result(导出计算结果)：串行收尾。
    SIMPLE_SECTIONS = [
        {"key": "terrain", "title": "新建地形信息数据", "icon": "🗺️"},
        {"key": "project", "title": "新建工程项目", "icon": "📋"},
        {"key": "weather", "title": "新建气象数据", "icon": "🌤️"},
        {"key": "turbine", "title": "新建风机类型", "icon": "🌬️"},
        {"key": "element", "title": "新增及配置元素", "icon": "🧩"},
        {"key": "cfd", "title": "发送 CFD 计算", "icon": "⚙️"},
        {"key": "comprehensive", "title": "发送综合计算", "icon": "📊"},
        {"key": "export_result", "title": "导出计算结果", "icon": "📤"},
    ]

    # 全链构建向导的进度行：键必须与 mup_excel_build.SHEET_ORDER 一致（连字符不做归一）。
    # 工作簿里没有的页不会出现在报告 steps 里，行会显示“未执行”，不会被误报为成功。
    WIZARD_STAGES = [
        ("project", "工程项目"),
        ("site", "站点"),
        ("terrain", "地形"),
        ("roughness", "粗糙度"),
        ("weather", "气象"),
        ("turbine", "风机"),
        ("element", "元素"),
        # 2026-11-24（综合细节波）：元素配置独立一步（Nomapping/Mapping 等
        # 用户自定义配置），排在绘图之前——绘图步把绘图元素挂进 Mapping 配置。
        ("config", "元素配置"),
        ("mapping", "绘图 / 计算域"),
        ("cfd", "CFD 对象"),
        ("synthesis", "综合分析"),
        ("curtailment", "限功率"),
        ("large-park", "大风场"),
        ("export-result", "导出结果"),
    ]
    WIZARD_STAGE_LABELS = dict(WIZARD_STAGES)

    # ── 环节绑定契约与输入闸（P0 A1/A2/A4/A5/粗糙度）──────────────────────

    def _chain_default_flow(self, section_key):
        """manifest 声明的默认流程（state 未绑定时使用）。"""
        return mup_input_contract.section_flow_path(
            BASE_DIR, self.chain_manifest, section_key
        )

    def _chain_bound_flows(self):
        flows = {}
        for sec in self.SIMPLE_SECTIONS:
            key = sec["key"]
            info = getattr(self, "simple_section_vars", {}).get(key) or {}
            path = str(info.get("path") or "").strip()
            if not path:
                path = str(getattr(self, "simple_mode_flows", {}).get(key) or "").strip()
            if path:
                flows[key] = path
        return flows

    def _chain_validate(self, log=True):
        """校验环节绑定契约；结果缓存到 self._chain_manifest_problems。"""
        problems = []
        if self.chain_manifest is None:
            problems.append(self._chain_manifest_error or "环节绑定清单不可用")
        else:
            problems = mup_input_contract.validate_chain_manifest(
                self.chain_manifest,
                BASE_DIR,
                section_keys=[sec["key"] for sec in self.SIMPLE_SECTIONS],
                bound_flows=self._chain_bound_flows(),
            )
        self._chain_manifest_problems = problems
        if log:
            for problem in problems:
                self._append_log("环节绑定校验失败：" + problem, tag="error")
            if problems:
                self._simple_set_status_safe(
                    "环节绑定校验失败（{} 项），已阻止运行".format(len(problems)), "error"
                )
        return problems

    @staticmethod
    def _chain_problem_is_fatal(problem):
        """区分契约校验致命问题 vs 可降级问题。

        致命（真绑定错误，必须阻止运行）：
          · 绑定清单不可用 / 环节未声明 / 未知环节 / 未配置流程
          · 流程文件不存在 / 非法 JSON —— 文件层面缺漏，运行必挂
        可降级（manifest 与 flow 契约不一致，多半是 flow 被还原或 manifest 待更新）：
          · flowPackageId 不匹配（"不含 flowPackages.id="）
          · ${runtime.*} 未消费（"未消费"）
        原则：flow 存在且合法、仅契约元数据错位 → 降级为告警，不改写校验逻辑本身，
        也不吞掉正常运行时不应出现的真文件级错误。
        """
        return (
            "无法读取" in problem or "不可用" in problem
            or "未在" in problem or "未知环节" in problem
            or "未配置流程" in problem or "文件不存在" in problem
            or "不是合法 JSON" in problem
        )

    def _chain_block_if_invalid(self):
        """运行/提交前拦截：致命绑定问题阻止运行（fail-closed），契约不一致仅告警。

        设计（2026-11-03 修订）：flow 文件可能被还原/回滚，或 chain_manifest.json 仍
        声明旧 id/旧 runtime 键，这种情况下「环节与实际流程文件不一致」若一味硬断会让
        自动化无法启动。故分为两层：
          · 致命（文件/清单缺漏）→ 仍 messagebox 硬断，禁止继续；
          · 可降级（flowPackageId / runtime 键错位）→ 仅写入日志 + 状态提示，不阻断，
            保证绑定关系更新前自动化仍可跑。
        """
        problems = self._chain_validate(log=True)
        if not problems:
            return False
        fatal = [p for p in problems if self._chain_problem_is_fatal(p)]
        degraded = [p for p in problems if not self._chain_problem_is_fatal(p)]
        # 可降级问题先记录，但不断言（它们不影响文件存在性与合法性）
        if degraded:
            self._append_log(
                "环节绑定契约警告（不阻断）：{}".format("；".join(degraded[:10])), tag="warning"
            )
        if not fatal:
            # 只有契约元数据不一致，不阻断运行；校验精确性仍由 _chain_validate 保留。
            self._simple_set_status_safe(
                "环节绑定契约存在 {} 项警告（不阻断运行）".format(len(degraded)), "warning"
            )
            return False
        messagebox.showerror(
            "环节绑定校验未通过",
            "以下环节绑定存在致命问题，已阻止运行：\n\n{}\n\n"
            "请在对应环节重新选择正确的流程文件（或修正 chain_manifest.json）。".format(
                "\n".join("· " + p for p in fatal[:10])
            ),
        )
        return True

    def _input_contract_problems(self, section_key, flow_path, runtime_config):
        """运行前输入契约检查（地形 CRS / 曲线 / 粗糙度 / 必需 runtime 键）。"""
        manifest = getattr(self, "chain_manifest", None)
        key = str(section_key or "").strip()
        if not key:
            key = mup_input_contract.find_section_key_for_flow(manifest, BASE_DIR, flow_path)
        spec = mup_input_contract.section_spec(manifest, key) if key else None
        if not spec:
            return []
        problems = mup_input_contract.check_run_contract(
            key, spec, runtime_config, getattr(self, "project_work_dir", "")
        )
        # 粗糙度索引名存在性（资产可探测时才判）
        if spec.get("requireRoughness"):
            index_file = str((runtime_config or {}).get("roughnessIndexFile") or "").strip()
            if index_file:
                verdict = mup_input_contract.roughness_asset_status(index_file)
                if verdict.get("checked") and not verdict.get("found"):
                    problems.append("环节 {}：{}".format(key, verdict.get("message")))
                elif verdict.get("message"):
                    self._append_log("粗糙度索引校验：" + verdict["message"], tag="warning")
        return problems

    def _config_import_fallback_flow(self, section_key, flow_path, runtime_config):
        """配置导入分支：该塔无配置时改用基础氣象流程，显式跳过配置导入。

        返回实际要跑的流程路径；不做任何文件改写。只在 manifest 声明 configImport
        且当前绑定的是配置导入变体、configSource=none 时切换。
        """
        spec = mup_input_contract.section_spec(getattr(self, "chain_manifest", None), section_key)
        if not spec or not spec.get("configImport"):
            return flow_path
        if str((runtime_config or {}).get("configSource") or "").strip().lower() != "none":
            return flow_path
        # 同名「_配置导入」变体优先去掉后缀（内网/外网各自回各自的基础流程）
        stem, ext = os.path.splitext(str(flow_path or ""))
        sibling = stem.replace("_配置导入", "") + ext
        if sibling != flow_path and os.path.isfile(sibling):
            self._append_log(
                "环节 {} config_source=none：跳过配置导入，改用基础流程 {}".format(
                    section_key, os.path.basename(sibling)
                ),
                tag="system",
            )
            return sibling
        fallback = mup_input_contract.section_fallback_flow_path(
            BASE_DIR, self.chain_manifest, section_key
        )
        if not fallback or not os.path.isfile(fallback):
            self._append_log(
                "环节 {} 无配置且未找到基础流程，仍按配置导入流程启动（可能失败）".format(section_key),
                tag="warning",
            )
            return flow_path
        self._append_log(
            "环节 {} config_source=none：跳过配置导入，改用基础流程 {}".format(
                section_key, os.path.basename(fallback)
            ),
            tag="system",
        )
        return fallback

    def _log_input_preflight(self, summary):
        """选完项目文件夹即做一次输入前置体检（A2/A4/A5/粗糙度），早暴露早修正。"""
        summary = summary if isinstance(summary, dict) else {}
        terrain = str(summary.get("terrain_file") or "").strip()
        if terrain:
            verdict = mup_input_contract.describe_terrain_crs(terrain)
            self._append_log(
                verdict.get("message") or "地形 CRS 检查完成",
                tag="system" if verdict.get("ok") else "warning",
            )
        elif summary.get("terrain_ambiguous"):
            self._append_log(
                "地形文件不唯一（{} 份），未自动选择；请在项目参数指定 terrainFile".format(
                    len(summary.get("terrain_candidates") or [])
                ),
                tag="warning",
            )
        elif summary.get("terrain_file") == "":
            self._append_log("未解析到地形文件（输入目录下未发现地形 tif）", tag="warning")
        missing = list(summary.get("missing_turbine_files") or [])
        if missing:
            labels = {"power": "功率曲线", "thrust": "推力曲线"}
            self._append_log(
                "风机曲线槽位缺失：" + "、".join(labels.get(m, m) for m in missing),
                tag="warning",
            )
        if summary.get("thrust_curve_from_wtg") and not str(
                summary.get("thrust_curve") or "").strip():
            # 数据层「新建风机类型」从同一份 .wtg 解析功率 + 推力两条曲线；
            # 旧 GUI 流程的推力导入步骤仍要独立文件，这里把差异说清楚。
            self._append_log(
                "推力曲线：随功率曲线 .wtg 内置（数据层直接使用；旧 GUI 分步流程仍需独立推力文件）",
                tag="system",
            )
        config_source = str(summary.get("config_source") or "").strip()
        if config_source:
            self._append_log(
                "配置导入：config_source={}（{}）".format(
                    config_source,
                    os.path.basename(str(summary.get("config_file") or "")) or "不导入配置",
                ),
                tag="system",
            )
        roughness_source = str(summary.get("roughness_source") or "").strip()
        if roughness_source:
            self._append_log(
                "粗糙度槽位：source={}，index={}".format(
                    roughness_source, summary.get("roughness_index") or "(空)"
                ),
                tag="system",
            )
        roughness_rasters = list(summary.get("roughness_raster_files") or [])
        if roughness_rasters:
            # 数据层只能挂资料库里已登记的粗糙度（vault/GeoData）；本地 tif
            # 不会被自动上传，这里明确提示，避免「放了文件却没生效」的误解。
            self._append_log(
                "发现 {} 份本地粗糙度栅格，但未挂载：本地 tif 不能直接使用，"
                "需先放入 vault 再在②登记到资料库，或继续使用内置粗糙度源。".format(
                    len(roughness_rasters)),
                tag="warning",
            )

    def _build_simple_panel(self, parent):
        """构建 Simple 模式界面：响应式卡片网格 + 顶部操作栏 + 底部状态行。"""
        theme = self.theme

        # ── 顶部操作栏 ──
        toolbar = tk.Frame(
            parent, bg=theme["toolbar"], padx=14, pady=8,
            highlightthickness=1, highlightbackground=theme["border"],
        )
        toolbar.pack(fill=tk.X, pady=(0, 12))

        # ── 第一行：项目工程区（左） + 远程协同区（右） ──
        toolbar_top = tk.Frame(toolbar, bg=theme["toolbar"])
        toolbar_top.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            toolbar_top, text="📁 项目文件夹:", font=("Microsoft YaHei UI", 9, "bold"),
            bg=theme["toolbar"], fg=theme["text"],
        ).pack(side=tk.LEFT, padx=(0, 6))

        self.btn_simple_workdir = tk.Button(
            toolbar_top, text="选择项目文件夹", command=self._simple_select_work_dir,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        )
        self.btn_simple_workdir.pack(side=tk.LEFT, padx=(0, 4))
        self.simple_workdir_label = tk.Label(
            toolbar_top, text="", bg=theme["toolbar"], fg=theme["muted"],
            font=("Microsoft YaHei UI", 9),
        )
        self.simple_workdir_label.pack(side=tk.LEFT, padx=(0, 8))
        self.btn_simple_params = tk.Button(
            toolbar_top, text="⚙ 项目参数", command=self._simple_edit_project_params,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        )
        self.btn_simple_params.pack(side=tk.LEFT, padx=(0, 4))
        self.btn_simple_clear_workdir = tk.Button(
            toolbar_top, text="清除", command=self._simple_clear_work_dir,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=9, pady=4, cursor="hand2", state=tk.DISABLED, font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        )
        self.btn_simple_clear_workdir.pack(side=tk.LEFT, padx=(0, 4))

        # 全链构建（高级参数）：与顶部「全链构建」同一执行体，这里保留完整参数面，
        # 供专家核对模板/工作簿/产物目录；常规整站构建走顶部入口即可。
        self.btn_simple_excel_chain = tk.Button(
            toolbar_top, text="⚡ 全链构建（高级参数）…", command=self._simple_excel_chain,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9, "bold"),
            activebackground=theme["secondary_active"],
        )
        self.btn_simple_excel_chain.pack(side=tk.LEFT, padx=(0, 4))
        self._simple_update_work_dir_label()


        # 远程协同与扩展工具（右对齐）
        self.btn_simple_flow_graph = tk.Button(
            toolbar_top, text="🗺 流程图", command=self._open_flow_graph,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        )
        self.btn_simple_flow_graph.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn_simple_submit_chain = tk.Button(
            toolbar_top, text="🔗 提交链路", command=self._submit_chain_to_remote_queue,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        )
        self.btn_simple_submit_chain.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn_simple_test_conn = tk.Button(
            toolbar_top, text="⚡ 测试连接", command=self._simple_test_connection,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        )
        self.btn_simple_test_conn.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn_task_monitor = tk.Button(
            toolbar_top, text="📊 任务与监控", command=self.open_task_queue,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9, "bold"),
            activebackground=theme["secondary_active"],
        )
        self.btn_task_monitor.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn_independent_tools = tk.Button(
            toolbar_top, text="🧰 独立工具", command=self.open_independent_tools,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        )
        self.btn_independent_tools.pack(side=tk.RIGHT, padx=(4, 0))

        # MUP 连接配置：数据库 / Vault / HPC 一处切换。
        # 与右边“测试连接”（测远程任务队列）区分开，这里管的是 MUP 自己那套连接。
        self.btn_mup_profile = tk.Button(
            toolbar_top, text="🔌 连接配置", command=self.open_mup_profile_dialog,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9, "bold"),
            activebackground=theme["secondary_active"],
        )
        self.btn_mup_profile.pack(side=tk.RIGHT, padx=(4, 0))
        if not hasattr(self, "mup_profile_var"):
            self.mup_profile_var = tk.StringVar(value="")
        self.mup_profile_label = tk.Label(
            toolbar_top, textvariable=self.mup_profile_var, bg=theme["toolbar"],
            fg=theme["muted"], font=("Microsoft YaHei UI", 8), anchor="e",
        )
        self.mup_profile_label.pack(side=tk.RIGHT, padx=(4, 8))

        def _toggle_simple_remote_mode():
            new_val = not self.simple_remote_var.get()
            self.simple_remote_var.set(new_val)
            try:
                self._simple_save_state()
            except Exception:
                pass

        self.btn_simple_remote = tk.Button(
            toolbar_top,
            text="💻 本机模式 (点击切远程)",
            command=_toggle_simple_remote_mode,
            bg=theme["secondary"],
            fg=theme["text"],
            relief=tk.FLAT,
            padx=14,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
            activebackground=theme["secondary_active"],
            activeforeground=theme["text"],
            highlightthickness=1,
            highlightbackground=theme.get("border_dark", "#cbd5e1"),
        )
        self.btn_simple_remote.pack(side=tk.RIGHT, padx=(8, 4))

        # ── 中间柔和分割线 ──
        toolbar_sep = tk.Frame(toolbar, height=1, bg=theme["border"])
        toolbar_sep.pack(fill=tk.X, pady=4)

        # ── 第二行：环节运行主控台 ──
        toolbar_bottom = tk.Frame(toolbar, bg=theme["toolbar"])
        toolbar_bottom.pack(fill=tk.X, pady=(2, 0))

        tk.Label(
            toolbar_bottom, text="运行控制", font=("Microsoft YaHei UI", 12, "bold"),
            bg=theme["toolbar"], fg=theme["text"],
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Label(
            toolbar_bottom, text="按环节执行 GUI 流程；⚡ 单步写入仅用于修复",
            font=("Microsoft YaHei UI", 8), bg=theme["toolbar"], fg=theme["muted"],
        ).pack(side=tk.LEFT, padx=(0, 10))

        tk.Button(
            toolbar_bottom, text="全选", command=lambda: self._simple_toggle_all(True),
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.LEFT, padx=(0, 4))

        tk.Button(
            toolbar_bottom, text="取消全选", command=lambda: self._simple_toggle_all(False),
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.LEFT, padx=4)

        sep2 = tk.Frame(toolbar_bottom, width=1, bg=theme["border"])
        sep2.pack(side=tk.LEFT, fill=tk.Y, padx=10)

        self.btn_simple_run = tk.Button(
            toolbar_bottom, text="▶ 执行所选环节", command=self._run_simple_mode,
            bg="#059669", fg="white", font=("Microsoft YaHei UI", 11, "bold"),
            relief=tk.FLAT, padx=24, pady=6, cursor="hand2",
            activebackground="#047857",
        )
        self.btn_simple_run.pack(side=tk.LEFT)

        self.btn_simple_stop = tk.Button(
            toolbar_bottom, text="■ 停止排队", command=self._simple_stop_queue,
            bg=theme["danger"], fg="white", font=("Microsoft YaHei UI", 10, "bold"),
            relief=tk.FLAT, padx=18, pady=6, cursor="hand2",
            activebackground=theme["danger_active"], state=tk.DISABLED,
        )
        self.btn_simple_stop.pack(side=tk.LEFT, padx=(8, 0))

        # 完成门判据面：勾选后 cfd/comprehensive 段间门改查库（内网 Vault 不可见时用）。
        # 默认不勾 = 沿用本地 Vault 文件面，现有行为零变化。
        # UI 测试替身用 object.__new__ 建实例、不走 __init__，这里惰性补齐变量。
        if not hasattr(self, "simple_gate_db_var"):
            self.simple_gate_db_var = tk.BooleanVar(value=False)
        self.simple_gate_db_check = tk.Checkbutton(
            toolbar_bottom, text="内网：库面完成门",
            variable=self.simple_gate_db_var, bg=theme["toolbar"], fg=theme["text"],
            selectcolor=theme["toolbar"], activebackground=theme["toolbar"],
            activeforeground=theme["text"], font=("Microsoft YaHei UI", 9),
            cursor="hand2",
        )
        self.simple_gate_db_check.pack(side=tk.LEFT, padx=(12, 0))

        self.btn_simple_submit_remote = tk.Button(
            toolbar_bottom, text="提交所选环节到远程队列",
            command=self._submit_simple_to_remote_queue,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=16, pady=6, cursor="hand2", font=("Microsoft YaHei UI", 10, "bold"),
            activebackground=theme["secondary_active"],
        )

        self.simple_status_var = tk.StringVar(value="就绪")
        self.simple_status_label = tk.Label(
            toolbar_bottom, textvariable=self.simple_status_var, bg=theme["toolbar"],
            fg=theme["muted"], font=("Microsoft YaHei UI", 9), anchor="e",
        )
        self.simple_status_label.pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=(12, 0))

        # 放在状态栏创建之后：首次同步会改写状态栏文案（远程模式/本机服务未启动提示），
        # 先绑 trace 再手动触发一次，让启动时按钮与状态栏都与已保存的模式一致。
        self.simple_remote_var.trace_add("write", self._on_simple_remote_mode_changed)
        self._on_simple_remote_mode_changed()

        # ── 运行/计算进度卡（只展示，不参与判据）──
        self.compute_progress_card = None
        try:
            from wt_progress_card import ComputeProgressCard
            self.compute_progress_card = ComputeProgressCard(parent, theme=theme)
            self.compute_progress_card.pack(fill=tk.X, pady=(0, 10))
        except Exception as exc:  # noqa: BLE001 —— 展示面坏了不卡业务
            self._append_log("进度卡未启用：{}".format(exc), tag="warning")
        self._simple_started_at = None
        self._simple_last_completed = None
        self._simple_update_profile_label()
        try:
            self.root.after(1000, self._poll_compute_progress)
        except Exception:  # noqa: BLE001
            pass

        # ── 卡片滚动容器 ──
        canvas_frame = tk.Frame(parent, bg=theme["bg"])
        canvas_frame.pack(fill=tk.BOTH, expand=True)

        canvas = tk.Canvas(canvas_frame, bg=theme["bg"], highlightthickness=0)
        h_scroll = tk.Scrollbar(canvas_frame, orient="vertical", command=canvas.yview)
        scrollable = tk.Frame(canvas, bg=theme["bg"])

        def _on_canvas_configure(event):
            new_w = getattr(event, "width", 0) or canvas.winfo_width()
            if new_w > 0 and new_w != getattr(canvas, "_last_width", -1):
                canvas._last_width = new_w
                canvas.itemconfigure("inner", width=new_w)

        _scrollregion_scheduled = [False]

        def _schedule_scrollregion_update():
            # resize 期间 <Configure> 每帧多次触发，bbox("all") 是全量子树遍历；
            # after_idle 语义（Tk doc/after.n）：回调在事件队列排空、
            # 无事件可处理时执行一次。Configure 风暴期间不执行，风暴
            # 结束才跑一次 —— 效果即合帧：风暴 N 次触发只做 1 次
            # bbox("all") 全量重算（每帧调用会造成 resize 迟滞）
            if _scrollregion_scheduled[0]:
                return
            _scrollregion_scheduled[0] = True
            def _apply():
                _scrollregion_scheduled[0] = False
                try:
                    canvas.configure(scrollregion=canvas.bbox("all"))
                except Exception:
                    pass
            canvas.after_idle(_apply)

        def _on_scrollable_configure(event):
            _schedule_scrollregion_update()
            self._simple_relayout_cards(scrollable, event_width=event.width)

        canvas.bind("<Configure>", _on_canvas_configure)
        scrollable.bind("<Configure>", _on_scrollable_configure)
        canvas.create_window((0, 0), window=scrollable, anchor="nw", tags="inner")
        canvas.configure(yscrollcommand=h_scroll.set)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        h_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._simple_canvas = canvas
        self._simple_scrollable = scrollable

        # 注册进统一滚轮路由器（root 上一次绑定，按指针位置分发，
        # 不再各自 bind_all 互相覆盖；详见模块级 _WheelRouter 注释）
        _WHEEL_ROUTER.register(canvas)
        _WHEEL_ROUTER.bind_root(self.root)

        # ── 环节卡片 ──
        self.simple_section_vars = {}
        section_widgets = {}
        self._simple_cards = []

        for i, sec in enumerate(self.SIMPLE_SECTIONS):
            key = sec["key"]
            enabled_var = tk.BooleanVar(value=bool(self.simple_mode_enabled.get(key, True)))
            path_key = "simple_{}_path".format(key)
            flow_path = (
                getattr(self, path_key, "")
                or self.simple_mode_flows.get(key, "")
                or self._chain_default_flow(key)
            )

            self.simple_section_vars[key] = {
                "enabled": enabled_var,
                "path": flow_path,
            }

            card = tk.Frame(
                scrollable, bg=theme["card"],
                highlightthickness=1, highlightbackground=theme.get("border_dark", "#cbd5e1"),
                padx=18, pady=14,
            )

            # 顶部彩色辨识指示条 (Top Accent Bar)：3px 高度，未配置深灰，已配置科技蓝
            top_bar = tk.Frame(
                card, height=3,
                bg=theme["primary"] if flow_path else theme.get("border_dark", "#cbd5e1"),
            )
            top_bar.pack(fill=tk.X, pady=(0, 10))

            # 标题行：序号 + 勾选 + 图标 + 名称 + 配置徽标
            title_row = tk.Frame(card, bg=theme["card"])
            title_row.pack(fill=tk.X, anchor="w")

            seq_badge = tk.Label(
                title_row,
                text="{:02d}".format(i + 1),
                font=("Microsoft YaHei UI", 9, "bold"),
                bg=theme["primary_soft"],
                fg=theme["primary_text"],
                padx=7,
                pady=2,
            )
            seq_badge.pack(side=tk.LEFT, padx=(0, 6))

            tk.Checkbutton(
                title_row, variable=enabled_var, bg=theme["card"],
                font=("Microsoft YaHei UI", 11, "bold"), cursor="hand2",
                command=lambda k=key: self._simple_on_toggle(k),
            ).pack(side=tk.LEFT)
            tk.Label(title_row, text="{} {}".format(sec["icon"], sec["title"]),
                     font=("Microsoft YaHei UI", 12, "bold"), bg=theme["card"],
                     fg=theme["text"]).pack(side=tk.LEFT, padx=(4, 0))

            badge_label = wt_theme.create_badge(
                title_row, text="未配置", tone="muted"
            )
            badge_label.pack(side=tk.RIGHT)

            data_badge_label = tk.Label(
                title_row,
                text="",
                font=("Microsoft YaHei UI", 8, "bold"),
                bg=theme["card"],
                fg="#059669",
            )
            data_badge_label.pack(side=tk.RIGHT, padx=(0, 6))

            # 标题与内容区之间的细微分割线
            title_sep = tk.Frame(card, height=1, bg=theme["border"])
            title_sep.pack(fill=tk.X, pady=(8, 0))

            # 悬停聚焦反馈：鼠标滑入时边界高亮为科技蓝
            def _bind_card_hover(wgt, c=card):
                def _on_enter(_e):
                    try:
                        c.configure(highlightbackground=theme["primary"])
                    except Exception:
                        pass
                def _on_leave(_e):
                    try:
                        c.configure(highlightbackground=theme.get("border_dark", "#cbd5e1"))
                    except Exception:
                        pass
                wgt.bind("<Enter>", _on_enter, add="+")
                wgt.bind("<Leave>", _on_leave, add="+")

            _bind_card_hover(card)
            _bind_card_hover(top_bar)
            _bind_card_hover(title_row)

            # 路径行：放入微缩卡片槽中
            path_card = tk.Frame(
                card, bg=theme.get("panel_soft", "#f8fafc"),
                padx=12, pady=8,
                highlightthickness=1, highlightbackground=theme["border"],
            )
            path_card.pack(fill=tk.X, anchor="w", pady=(10, 0))

            path_row = tk.Frame(path_card, bg=theme.get("panel_soft", "#f8fafc"))
            path_row.pack(fill=tk.X, anchor="w")

            tk.Label(path_row, text="流程:", font=("Microsoft YaHei UI", 9, "bold"),
                     bg=path_card["bg"], fg=theme["muted"]).pack(side=tk.LEFT)
            path_label = tk.Label(
                path_row, text="（未设置）",
                font=("Microsoft YaHei UI", 9, "bold"), bg=path_card["bg"],
                fg="#9ca3af", anchor="w",
            )
            path_label.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))

            dir_label = tk.Label(
                path_card, text="", font=("Consolas", 8), bg=path_card["bg"],
                fg=theme["muted"], anchor="w", justify="left",
            )
            dir_label.pack(fill=tk.X, anchor="w", pady=(2, 0))

            # 操作行 1：核心高频动作
            btn_row = tk.Frame(card, bg=theme["card"])
            btn_row.pack(fill=tk.X, anchor="w", pady=(10, 0))

            # 操作行 2：辅助配置动作
            btn_row2 = tk.Frame(card, bg=theme["card"])
            btn_row2.pack(fill=tk.X, anchor="w", pady=(6, 0))

            def _make_import_flow(k=key):
                return lambda: self._simple_import_flow(k)

            def _make_import_excel(k=key):
                return lambda: self._simple_import_excel(k)

            def _make_export(k=key):
                return lambda: self._simple_export_flow(k)

            def _make_edit(k=key):
                return lambda: self._simple_edit_flow(k)

            def _make_clear(k=key):
                return lambda: self._simple_clear_flow(k)

            def _make_run_one(k=key):
                return lambda: self._simple_run_one(k)

            wt_theme.create_flat_button(
                btn_row, text="▶ 执行此环节", command=_make_run_one(),
                tone="success", font=("Microsoft YaHei UI", 9, "bold"), padx=16, pady=4
            ).pack(side=tk.LEFT, padx=(0, 6))
            wt_theme.create_flat_button(
                btn_row, text="✎ 编辑流程", command=_make_edit(),
                tone="secondary", font=("Microsoft YaHei UI", 9), padx=12, pady=4
            ).pack(side=tk.LEFT, padx=2)
            wt_theme.create_flat_button(
                btn_row, text="清空", command=_make_clear(),
                tone="subtle", font=("Microsoft YaHei UI", 8), padx=8, pady=4
            ).pack(side=tk.RIGHT)

            wt_theme.create_flat_button(
                btn_row2, text="导入流程", command=_make_import_flow(),
                tone="subtle", font=("Microsoft YaHei UI", 8), padx=9, pady=3
            ).pack(side=tk.LEFT, padx=(0, 4))
            wt_theme.create_flat_button(
                btn_row2, text="导入Excel", command=_make_import_excel(),
                tone="subtle", font=("Microsoft YaHei UI", 8), padx=9, pady=3
            ).pack(side=tk.LEFT, padx=3)
            wt_theme.create_flat_button(
                btn_row2, text="导出", command=_make_export(),
                tone="subtle", font=("Microsoft YaHei UI", 8), padx=9, pady=3
            ).pack(side=tk.LEFT, padx=3)

            # ── 操作区 3：单步数据层入口（默认折叠） ──
            # 这一页的主路径是 GUI 流程；⚡ 数据层是“修某一步”的高级工具。
            # 先给一条明确的折叠开关，默认不展开，避免 8 张卡片各挂一排按钮。
            dl_toggle_row = tk.Frame(card, bg=theme["card"])
            dl_toggle_row.pack(fill=tk.X, anchor="w", pady=(8, 0))
            toggle_scope = "离线导出" if key == "export_result" else "数据层写入 · 写副本库"
            dl_toggle = wt_theme.create_flat_button(
                dl_toggle_row,
                text="▸ 单步修复（{}）".format(toggle_scope),
                command=lambda k=key: self._toggle_datalayer_section(k),
                tone="subtle", font=("Microsoft YaHei UI", 8), padx=8, pady=3,
            )
            dl_toggle.pack(side=tk.LEFT)

            dl_card = tk.Frame(
                card, bg=theme.get("panel_soft", "#f8fafc"),
                padx=10, pady=8,
                highlightthickness=1, highlightbackground=theme["border"],
            )
            _bind_card_hover(dl_card)

            # 数据层信息行：标题强调条 + 作用域说明 + 状态徽标
            dl_header = tk.Frame(dl_card, bg=dl_card["bg"])
            dl_header.pack(fill=tk.X, anchor="w")
            _bind_card_hover(dl_header)

            tk.Label(
                dl_header, text="数据层写入",
                font=("Microsoft YaHei UI", 9, "bold"),
                bg=dl_card["bg"], fg=theme["primary"],
            ).pack(side=tk.LEFT)

            scope_desc = " · 离线导出 · 拒绝生产库" if key == "export_result" else " · 写副本库 · 拒绝生产库"
            tk.Label(
                dl_header, text=scope_desc,
                font=("Microsoft YaHei UI", 8),
                bg=dl_card["bg"], fg=theme["muted"],
            ).pack(side=tk.LEFT, padx=(2, 0))

            dl_badge = wt_theme.create_badge(
                dl_header, text="未运行", tone="muted"
            )
            dl_badge.pack(side=tk.RIGHT)

            # 数据层按钮行
            dl_actions = tk.Frame(dl_card, bg=dl_card["bg"])
            dl_actions.pack(fill=tk.X, anchor="w", pady=(6, 0))
            _bind_card_hover(dl_actions)
            dl_buttons = []

            if key == "export_result":
                # 离线导出：与 46 步 GUI 流程并列的新入口，不改动原流程文件。
                btn = wt_theme.create_flat_button(
                    dl_actions, text="⚡ 离线导出", command=self._simple_offline_export,
                    tone="primary", font=("Microsoft YaHei UI", 9), padx=10, pady=4
                )
                btn.pack(side=tk.LEFT)
                dl_buttons.append(btn)
                self._wrap_datalayer_button(key, btn, "_simple_offline_export")
            if key == "weather":
                # 数据层录入：C# 服务算矩阵 + 写副本库；默认拒绝生产库。
                btn = wt_theme.create_flat_button(
                    dl_actions, text="⚡ 数据层写入", command=self._simple_weather_data_layer,
                    tone="primary", font=("Microsoft YaHei UI", 9), padx=10, pady=4
                )
                btn.pack(side=tk.LEFT)
                dl_buttons.append(btn)
                self._wrap_datalayer_button(key, btn, "_simple_weather_data_layer")
            if key == "turbine":
                # 数据层录入：.wtg 解析 + blob 重建（byte-exact）+ 12 行落库；默认拒绝生产库。
                btn = wt_theme.create_flat_button(
                    dl_actions, text="⚡ 数据层写入", command=self._simple_turbine_data_layer,
                    tone="primary", font=("Microsoft YaHei UI", 9), padx=10, pady=4
                )
                btn.pack(side=tk.LEFT)
                dl_buttons.append(btn)
                self._wrap_datalayer_button(key, btn, "_simple_turbine_data_layer")
            if key == "terrain":
                # 数据层录入：GeoTIFF 元数据 + footprint + GeoData/Files 两行落库；默认拒绝生产库。
                btn = wt_theme.create_flat_button(
                    dl_actions, text="⚡ 数据层写入", command=self._simple_terrain_data_layer,
                    tone="primary", font=("Microsoft YaHei UI", 9), padx=10, pady=4
                )
                btn.pack(side=tk.LEFT)
                dl_buttons.append(btn)
                self._wrap_datalayer_button(key, btn, "_simple_terrain_data_layer")
            if key == "project":
                # 数据层录入：新建建模站点（Sites+Cases+Configurations 三表落库）；默认拒绝生产库。
                # 地形挂载/粗糙度挂载不在本接口范围（见方法确认框与预检的 D2/粗糙度边界）。
                btn = wt_theme.create_flat_button(
                    dl_actions, text="⚡ 数据层写入", command=self._simple_site_data_layer,
                    tone="primary", font=("Microsoft YaHei UI", 9), padx=10, pady=4
                )
                btn.pack(side=tk.LEFT)
                dl_buttons.append(btn)
                self._wrap_datalayer_button(key, btn, "_simple_site_data_layer")
            if key == "element":
                # 数据层录入：测风点/风机/结果点元素走 mup_element_import。
                # 绘图（Mapping）是元素模块里的一个元素类别，不是独立 tab，故同在本环节；
                # 但它是独立接口 mup_mapping_import（Quad_* 几何），所以另给一个并列按钮。
                btn_elem = wt_theme.create_flat_button(
                    dl_actions, text="⚡ 元素数据层写入", command=self._simple_element_data_layer,
                    tone="primary", font=("Microsoft YaHei UI", 9), padx=10, pady=4
                )
                btn_elem.pack(side=tk.LEFT, padx=(0, 6))
                dl_buttons.append(btn_elem)
                self._wrap_datalayer_button(key, btn_elem, "_simple_element_data_layer")

                btn_map = wt_theme.create_flat_button(
                    dl_actions, text="⚡ 绘图数据层写入", command=self._simple_mapping_data_layer,
                    tone="secondary", font=("Microsoft YaHei UI", 9), padx=10, pady=4
                )
                btn_map.pack(side=tk.LEFT)
                dl_buttons.append(btn_map)
                self._wrap_datalayer_button(key, btn_map, "_simple_mapping_data_layer")
            if key == "cfd":
                # 数据层录入：只建 CFD 计算对象与参数快照，绝不触发求解器/HPC。
                btn = wt_theme.create_flat_button(
                    dl_actions, text="⚡ 数据层写入", command=self._simple_cfd_data_layer,
                    tone="primary", font=("Microsoft YaHei UI", 9), padx=10, pady=4
                )
                btn.pack(side=tk.LEFT)
                dl_buttons.append(btn)
                self._wrap_datalayer_button(key, btn, "_simple_cfd_data_layer")
            if key == "comprehensive":
                # 数据层录入：只建综合对象与 CFD 扇区引用，绝不提交计算、不写 vault 产物。
                btn = wt_theme.create_flat_button(
                    dl_actions, text="⚡ 数据层写入", command=self._simple_comprehensive_data_layer,
                    tone="primary", font=("Microsoft YaHei UI", 9), padx=10, pady=4
                )
                btn.pack(side=tk.LEFT)
                dl_buttons.append(btn)
                self._wrap_datalayer_button(key, btn, "_simple_comprehensive_data_layer")

            # ── 低频数据层入口：默认折叠，「更多 ▾」在本卡片内展开/收起（不持久化） ──
            extra = self._build_datalayer_extra_controls(key, dl_card, dl_actions)

            section_widgets[key] = {
                "frame": card,
                "top_bar": top_bar,
                "path_label": path_label,
                "dir_label": dir_label,
                "badge_label": badge_label,
                "data_badge_label": data_badge_label,
                "datalayer_frame": dl_card,
                "datalayer_badge": dl_badge,
                "datalayer_buttons": dl_buttons,
                "datalayer_extra": extra,
                "datalayer_toggle": dl_toggle,
                "datalayer_visible": False,
            }
            self._simple_cards.append((sec, card))

        self._simple_section_widgets = section_widgets
        for sec in self.SIMPLE_SECTIONS:
            self._simple_update_path_label(sec["key"])

        # ── 底部状态行 ──
        footer = tk.Frame(parent, bg=theme["bg"])
        footer.pack(fill=tk.X, pady=(10, 0))
        self.simple_summary_var = tk.StringVar(value="")
        tk.Label(footer, textvariable=self.simple_summary_var, bg=theme["bg"],
                 fg=theme["muted"], font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT)
        tk.Button(
            footer, text="整站构建 →", command=lambda: self._switch_ui_mode("wizard"),
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=10, pady=3, cursor="hand2", font=("Microsoft YaHei UI", 8, "bold"),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.RIGHT, padx=(8, 0))
        tk.Label(footer, text="本页只执行所选环节；整站请用顶部「全链构建」",
                 bg=theme["bg"], fg=theme["muted"],
                 font=("Microsoft YaHei UI", 8)).pack(side=tk.RIGHT)

        self._simple_grid_columns = 0
        self._simple_refresh_summary()
        self.root.after(80, lambda: self._simple_relayout_cards(scrollable))

    # ── 全链构建向导（数据层全链）────────────────────────────────────────────
    # 设计目标（2026-11-23）：现场人员只看到“选项目文件夹 → 确认副本库 → 开始”，
    # 不再面对 8 个环节卡片和一堆 ⚡ 单步按钮。单步入口仍在“分步执行”页，且默认折叠。
    # 底层复用 mup_excel_build.run_chain（与「⚡ 全链构建（高级参数）」同一条链、同一套守卫）。

    _WIZARD_STEP_RE = re.compile(r"^\[STEP\]\s+(\S+)\s+rows=(\d+)\s+(.*)$")
    # 步开始事件（2026-11-25）：run_chain 的 on_step_start 逐事件发出，用来把
    # 「正在执行 第 N/M 步」和确定态进度条同步到真实执行位置。
    _WIZARD_STEP_START_RE = re.compile(
        r"^\[STEP-START\]\s+(\S+)\s+order=(\d+)\s+total=(\d+)$")

    @staticmethod
    def _wizard_safe_tag(value):
        """项目文件夹名 → 可放进 SQL 库名的 ASCII 段。

        纯中文名没有可保留的 ASCII 字符；用短哈希区分不同项目，避免所有中文项目
        静默共用同一个副本库（否则 A 项目的“可用”状态会误导 B 项目）。
        """
        raw = str(value or "").strip()
        text = re.sub(r"[^0-9A-Za-z_]+", "_", raw).strip("_")
        if text:
            return text[:32]
        digest = hashlib.md5(raw.encode("utf-8", "replace")).hexdigest()[:6]
        return "project_" + digest

    @classmethod
    def _wizard_default_db(cls, work_dir):
        base = os.path.basename(str(work_dir or "").rstrip("\\/"))
        return cls._copy_db_default_name(cls._wizard_safe_tag(base))

    @classmethod
    def _wizard_default_site_name(cls, work_dir):
        return os.path.basename(str(work_dir or "").rstrip("\\/")).strip()

    def _wizard_card(self, parent, number, title, subtitle):
        theme = self.theme
        card = tk.Frame(
            parent, bg=theme["card"], padx=16, pady=12,
            highlightthickness=1, highlightbackground=theme.get("border_dark", "#cbd5e1"),
        )
        card.pack(fill=tk.X, pady=(0, 10))
        head = tk.Frame(card, bg=theme["card"])
        head.pack(fill=tk.X, anchor="w")
        tk.Label(
            head, text=str(number), font=("Microsoft YaHei UI", 10, "bold"),
            bg=theme["primary_soft"], fg=theme["primary_text"], padx=8, pady=2,
        ).pack(side=tk.LEFT, padx=(0, 8))
        tk.Label(
            head, text=title, font=("Microsoft YaHei UI", 12, "bold"),
            bg=theme["card"], fg=theme["text"],
        ).pack(side=tk.LEFT)
        if subtitle:
            tk.Label(
                head, text=subtitle, font=("Microsoft YaHei UI", 8),
                bg=theme["card"], fg=theme["muted"],
            ).pack(side=tk.LEFT, padx=(10, 0))
        body = tk.Frame(card, bg=theme["card"])
        body.pack(fill=tk.X, anchor="w", pady=(8, 0))
        return card, body

    def _build_wizard_panel(self, parent):
        """全链构建页：三步向导 + 进度行 + 人话结果。

        内容比窗口高时用 Canvas 纵向滚动（与“分步执行”页同一套滚轮路由），
        这样 125% DPI / 小窗口下不会把“开始”按钮裁到屏幕外。
        """
        theme = self.theme
        canvas = tk.Canvas(parent, bg=theme["bg"], highlightthickness=0)
        vbar = tk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        inner = tk.Frame(canvas, bg=theme["bg"], padx=18, pady=14)
        window_id = canvas.create_window((0, 0), window=inner, anchor="nw", tags="wizard_inner")

        def _on_inner_configure(_event):
            try:
                canvas.configure(scrollregion=canvas.bbox("all"))
            except Exception:
                pass

        def _on_canvas_configure(event):
            try:
                canvas.itemconfigure(window_id, width=max(1, event.width))
            except Exception:
                pass

        inner.bind("<Configure>", _on_inner_configure)
        canvas.bind("<Configure>", _on_canvas_configure)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vbar.pack(side=tk.RIGHT, fill=tk.Y)
        try:
            _WHEEL_ROUTER.register(canvas)
            _WHEEL_ROUTER.bind_root(self.root)
        except Exception:  # noqa: BLE001 —— 滚轮路由失败不阻断页面
            pass
        self._wizard_canvas = canvas
        self._wizard_inner = inner
        outer = inner

        # 顶部标题 + 连接配置入口
        top = tk.Frame(outer, bg=theme["bg"])
        top.pack(fill=tk.X, pady=(0, 12))
        left = tk.Frame(top, bg=theme["bg"])
        left.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(
            left, text="🚀 全链构建", font=("Microsoft YaHei UI", 18, "bold"),
            bg=theme["bg"], fg=theme["text"],
        ).pack(anchor="w")
        tk.Label(
            left,
            text="一次执行：项目文件夹 → 校验副本库 → 运行全部环节（直接写数据库，不操作 MUP 界面）。",
            font=("Microsoft YaHei UI", 9), bg=theme["bg"], fg=theme["muted"],
        ).pack(anchor="w", pady=(2, 0))
        right = tk.Frame(top, bg=theme["bg"])
        right.pack(side=tk.RIGHT)
        if not hasattr(self, "mup_profile_var"):
            self.mup_profile_var = tk.StringVar(value="")
        self.wizard_profile_label = tk.Label(
            right, textvariable=self.mup_profile_var, bg=theme["bg"],
            fg=theme["muted"], font=("Microsoft YaHei UI", 8), anchor="e",
        )
        self.wizard_profile_label.pack(side=tk.RIGHT, padx=(8, 0))
        self.btn_wizard_profile = tk.Button(
            right, text="🔌 连接配置", command=self.open_mup_profile_dialog,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9, "bold"),
            activebackground=theme["secondary_active"],
        )
        self.btn_wizard_profile.pack(side=tk.RIGHT)

        # ── 1. 项目文件夹 ──
        self._wizard_step1_card, step1 = self._wizard_card(
            outer, "1", "选择项目文件夹",
            "程序读取 03-WT输入 里的地形 / 气象 / 机位文件；站点名默认取文件夹名。")
        row1 = tk.Frame(step1, bg=theme["card"])
        row1.pack(fill=tk.X)
        tk.Button(
            row1, text="📁 选择项目文件夹…", command=self._wizard_pick_work_dir,
            bg=theme["primary"], fg="#ffffff", relief=tk.FLAT, padx=16, pady=5,
            cursor="hand2", font=("Microsoft YaHei UI", 9, "bold"),
            activebackground=theme["primary_hover"],
        ).pack(side=tk.LEFT)
        self.wizard_workdir_var = tk.StringVar(value="")
        tk.Label(
            row1, textvariable=self.wizard_workdir_var, bg=theme["card"],
            fg=theme["muted"], font=("Microsoft YaHei UI", 9), anchor="w",
        ).pack(side=tk.LEFT, padx=(10, 0), fill=tk.X, expand=True)
        row1b = tk.Frame(step1, bg=theme["card"])
        row1b.pack(fill=tk.X, pady=(7, 0))
        self.btn_wizard_preview = tk.Button(
            row1b, text="🔎 项目参数预览（默认值可改）",
            command=self._wizard_open_project_preview,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
            padx=12, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9, "bold"),
            activebackground=theme["secondary_active"], state=tk.DISABLED,
        )
        self.btn_wizard_preview.pack(side=tk.LEFT)
        self.btn_wizard_clear = tk.Button(
            row1b, text="🗑 清除项目选择", command=self._wizard_clear_project_selection,
            bg=theme["card"], fg=theme["muted"], relief=tk.FLAT,
            padx=10, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"], state=tk.DISABLED,
        )
        self.btn_wizard_clear.pack(side=tk.LEFT, padx=(8, 0))
        tk.Label(
            row1b, text="预览会列出输入材料、解析值、产物位置；CFD 计算核数等参数可在此修改。",
            bg=theme["card"], fg=theme["muted"], font=("Microsoft YaHei UI", 8),
            anchor="w",
        ).pack(side=tk.LEFT, padx=(10, 0))
        self.wizard_project_summary_var = tk.StringVar(value="尚未选择项目文件夹。")
        tk.Label(
            step1, textvariable=self.wizard_project_summary_var, bg=theme["panel_soft"],
            fg=theme["text_secondary"], font=("Microsoft YaHei UI", 8),
            anchor="w", justify="left", padx=10, pady=6, wraplength=980,
            highlightthickness=1, highlightbackground=theme["border"],
        ).pack(fill=tk.X, pady=(8, 0))

        # ── 2. 目标库 / 目标 vault ──
        self._wizard_step2_card, step2 = self._wizard_card(
            outer, "2", "确认目标库",
            "副本库（*_verify / *_test / *_sandbox）不存在会自动建“含现有数据”副本；"
            "主库（当前连接配置的 db.database）在下拉里置顶，默认只读——确需写入"
            "（CFD/综合发送依赖主库）时勾选下方「允许写入主库」并逐次确认。"
            "目标 vault 与目标库配对：主库用生产 vault，副本库留空即用产物目录下的 vault。")
        row2 = tk.Frame(step2, bg=theme["card"])
        row2.pack(fill=tk.X)
        tk.Label(
            row2, text="目标库：", bg=theme["card"], fg=theme["text"],
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)
        self.wizard_db_var = tk.StringVar(value="")
        self.wizard_db_var.trace_add("write", self._wizard_db_text_changed)
        self.wizard_db_combo = ttk.Combobox(
            row2, textvariable=self.wizard_db_var, width=42,
            font=("Microsoft YaHei UI", 9),
        )
        self.wizard_db_combo.pack(side=tk.LEFT, padx=(4, 6))
        tk.Button(
            row2, text="检查", command=self._wizard_check_db,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=12, pady=4,
            cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.LEFT, padx=(0, 4))
        tk.Button(
            row2, text="刷新列表", command=self._wizard_refresh_db_list,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=10, pady=4,
            cursor="hand2", font=("Microsoft YaHei UI", 8),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.LEFT)
        self.wizard_db_hint_var = tk.StringVar(value="候选加载中…")
        tk.Label(
            step2, textvariable=self.wizard_db_hint_var, bg=theme["card"],
            fg=theme["muted"], font=("Microsoft YaHei UI", 8), anchor="w",
            justify="left", wraplength=980,
        ).pack(fill=tk.X, pady=(5, 0))

        row2b = tk.Frame(step2, bg=theme["card"])
        row2b.pack(fill=tk.X, pady=(7, 0))
        tk.Label(
            row2b, text="目标 vault：", bg=theme["card"], fg=theme["text"],
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)
        self.wizard_vault_var = tk.StringVar(value="")
        self.wizard_vault_var.trace_add("write", self._wizard_vault_text_changed)
        self.wizard_vault_combo = ttk.Combobox(
            row2b, textvariable=self.wizard_vault_var, width=58,
            font=("Microsoft YaHei UI", 9),
        )
        self.wizard_vault_combo.pack(side=tk.LEFT, padx=(4, 6))
        tk.Button(
            row2b, text="浏览…",
            command=lambda: self._wizard_pick_dir(self.wizard_vault_var),
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=10, pady=4,
            cursor="hand2", font=("Microsoft YaHei UI", 8),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.LEFT)
        self.wizard_vault_hint_var = tk.StringVar(value="")
        tk.Label(
            step2, textvariable=self.wizard_vault_hint_var, bg=theme["card"],
            fg=theme["muted"], font=("Microsoft YaHei UI", 8), anchor="w",
            justify="left", wraplength=980,
        ).pack(fill=tk.X, pady=(4, 0))
        self.wizard_prod_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            step2, text="允许写入主库（危险：每次执行前须输入库名确认）",
            variable=self.wizard_prod_var, command=self._wizard_db_text_changed,
            bg=theme["card"], fg=theme["danger"], selectcolor=theme["card"],
            activebackground=theme["card"], activeforeground=theme["danger"],
            font=("Microsoft YaHei UI", 9, "bold"), cursor="hand2",
        ).pack(anchor="w", pady=(7, 0))
        self.wizard_db_status_var = tk.StringVar(value="尚未检查。")
        self.wizard_db_status_label = tk.Label(
            step2, textvariable=self.wizard_db_status_var, bg=theme["card"],
            fg=theme["muted"], font=("Microsoft YaHei UI", 9), anchor="w",
            justify="left", wraplength=980,
        )
        self.wizard_db_status_label.pack(fill=tk.X, pady=(7, 0))

        # ── 3. 运行 ──
        self._wizard_step3_card, step3 = self._wizard_card(
            outer, "3", "执行全链构建",
            "一次执行完整数据链；仅需校验工作簿时勾选“试运行”。")
        row3 = tk.Frame(step3, bg=theme["card"])
        row3.pack(fill=tk.X)
        self.wizard_dry_run_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            row3, text="试运行（dry-run，不写库）", variable=self.wizard_dry_run_var,
            bg=theme["card"], fg=theme["text"], selectcolor=theme["card"],
            activebackground=theme["card"], activeforeground=theme["text"],
            font=("Microsoft YaHei UI", 9), cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 12))
        # 运行前全面预检（用户 2026-11-25 第 2 条）：写任何库行/文件之前，检查目标库
        # 同名与 vault 既有文件；命中时停下让用户选「跳过上传/覆盖」，不静默覆盖。
        self.wizard_vault_preflight_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            row3, text="运行前全面预检（库/vault/机型同名检查）",
            variable=self.wizard_vault_preflight_var,
            bg=theme["card"], fg=theme["text"], selectcolor=theme["card"],
            activebackground=theme["card"], activeforeground=theme["text"],
            font=("Microsoft YaHei UI", 9), cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 12))
        self.wizard_skip_synthesis_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            row3, text="跳过综合分析（只建 CFD，之后单独补综合）",
            variable=self.wizard_skip_synthesis_var,
            bg=theme["card"], fg=theme["text"], selectcolor=theme["card"],
            activebackground=theme["card"], activeforeground=theme["text"],
            font=("Microsoft YaHei UI", 9), cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 12))
        self.btn_wizard_start = tk.Button(
            row3, text="🚀 开始全链构建", command=self._wizard_start,
            bg=theme["success"], fg="#ffffff", relief=tk.FLAT, padx=24, pady=6,
            cursor="hand2", font=("Microsoft YaHei UI", 10, "bold"),
            activebackground=theme["success_hover"],
        )
        self.btn_wizard_start.pack(side=tk.LEFT)
        tk.Button(
            row3, text="打开输出目录", command=self._wizard_open_out_dir,
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=12, pady=5,
            cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.LEFT, padx=(8, 0))
        tk.Label(
            step3,
            text="说明：新站点从零建综合走「首种子 + PCM 键源」，不需要库里已有综合卡。"
                 "生成工作簿时会用项目地形 tif 采样每个机位/测风点的地面高程并自动开启 "
                 "element.pcm；采样不到的元素会在预检里列出，按提示补齐后重试即可。"
                 "「运行前全面预检」会在写任何东西之前检查目标库同名记录与 vault 既有文件，"
                 "发现同名时停下来让你选「跳过上传/覆盖」，不会静默覆盖；不想检查可取消勾选。"
                 "只有想先算 CFD、稍后单独补建综合时才勾选「跳过综合分析」。",
            bg=theme["card"], fg=theme["muted"], font=("Microsoft YaHei UI", 8),
            anchor="w", justify="left", wraplength=980,
        ).pack(fill=tk.X, pady=(4, 0))
        self.wizard_run_status_var = tk.StringVar(value="等待开始。")
        self.wizard_run_status_label = tk.Label(
            step3, textvariable=self.wizard_run_status_var, bg=theme["card"],
            fg=theme["muted"], font=("Microsoft YaHei UI", 9), anchor="w",
            justify="left", wraplength=980,
        )
        self.wizard_run_status_label.pack(fill=tk.X, pady=(7, 0))
        # 自绘进度条（Canvas）：圆角轨道 + 语义色填充 + 「第 n/14 步 · p%」文字。
        # 兼容 ttk.Progressbar 调用面（config/start/stop/pack/cget），见 _WizardProgressBar。
        self.wizard_progress = _WizardProgressBar(
            step3, theme=theme, maximum=len(self.WIZARD_STAGES), value=0,
        )
        self.wizard_progress.pack(fill=tk.X, pady=(6, 0))
        # 计算状态卡（2026-11-25）：嵌在进度条下面，复用 Simple 模式那张卡片的
        # 语义（wt_progress_card.build_compute_view），不另开窗口。CFD/综合计算的
        # 真实进度由 wt_gate_state 落盘，这里只显示，不做判据。
        self.wizard_compute_card = None
        try:
            from wt_progress_card import ComputeProgressCard
            self.wizard_compute_card = ComputeProgressCard(step3, theme=theme)
            self.wizard_compute_card.pack(fill=tk.X, pady=(6, 0))
        except Exception as exc:  # noqa: BLE001 —— 卡片只是装饰，失败不挡向导
            self._append_log("计算状态卡未启用：{}".format(exc), tag="warning")

        # 进度行：13 个环节，3 列。工作簿没有的页显示“未执行”，不谎报成功。
        stage_wrap = tk.Frame(step3, bg=theme["panel_soft"],
                              highlightthickness=1, highlightbackground=theme["border"])
        stage_wrap.pack(fill=tk.X, pady=(8, 0))
        self._wizard_stage_widgets = {}
        for idx, (key, label) in enumerate(self.WIZARD_STAGES):
            row, col = divmod(idx, 3)
            cell = tk.Frame(stage_wrap, bg=theme["panel_soft"])
            cell.grid(row=row, column=col, sticky="ew", padx=8, pady=3)
            stage_wrap.columnconfigure(col, weight=1)
            dot = tk.Label(cell, text="●", bg=theme["panel_soft"],
                           fg=theme["border_dark"], font=("Microsoft YaHei UI", 8))
            dot.pack(side=tk.LEFT)
            tk.Label(cell, text=label, bg=theme["panel_soft"], fg=theme["text"],
                     font=("Microsoft YaHei UI", 8, "bold")).pack(side=tk.LEFT, padx=(4, 0))
            status = tk.Label(cell, text="等待", bg=theme["panel_soft"], fg=theme["muted"],
                              font=("Microsoft YaHei UI", 8))
            status.pack(side=tk.RIGHT)
            self._wizard_stage_widgets[key] = {"dot": dot, "status": status}

        # 结果（成功后展开）
        self.wizard_result_var = tk.StringVar(value="")
        self.wizard_result_frame = tk.Frame(
            outer, bg=theme["success_soft"], padx=14, pady=10,
            highlightthickness=1, highlightbackground=theme["success"],
        )
        self.wizard_result_label = tk.Label(
            self.wizard_result_frame, textvariable=self.wizard_result_var,
            bg=theme["success_soft"], fg=theme["success_text"],
            font=("Microsoft YaHei UI", 9), anchor="w", justify="left",
            wraplength=980,
        )
        self.wizard_result_label.pack(fill=tk.X)
        # 结果动作行：失败时直接跳到分步执行对应环节，或打开运行日志
        self.wizard_actions_frame = tk.Frame(
            self.wizard_result_frame, bg=theme["success_soft"])
        self.wizard_actions_frame.pack(fill=tk.X, pady=(7, 0))
        self.btn_wizard_goto_fix = tk.Button(
            self.wizard_actions_frame, text="🛠 到分步执行修复",
            command=self._wizard_goto_fix, bg=theme["secondary"], fg=theme["text"],
            relief=tk.FLAT, padx=12, pady=4, cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
            activebackground=theme["secondary_active"],
        )
        tk.Button(
            self.wizard_actions_frame, text="📋 打开运行日志",
            command=self.open_log_file, bg=theme["secondary"], fg=theme["text"],
            relief=tk.FLAT, padx=12, pady=4, cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.LEFT, padx=(6, 0))

        # 高级选项：默认折叠，避免主流程被参数淹没
        adv_toggle_row = tk.Frame(outer, bg=theme["bg"])
        adv_toggle_row.pack(fill=tk.X, pady=(4, 0))
        self._wizard_adv_visible = False
        self.btn_wizard_advanced = tk.Button(
            adv_toggle_row, text="▸ 高级选项（站点名 / 输出目录）",
            command=self._wizard_toggle_advanced, bg=theme["bg"], fg=theme["muted"],
            relief=tk.FLAT, padx=0, pady=2, cursor="hand2",
            font=("Microsoft YaHei UI", 8), activebackground=theme["bg"],
            activeforeground=theme["text"], anchor="w",
        )
        self.btn_wizard_advanced.pack(side=tk.LEFT)
        self.wizard_advanced_frame = tk.Frame(
            outer, bg=theme["card"], padx=14, pady=10,
            highlightthickness=1, highlightbackground=theme["border"],
        )
        self.wizard_advanced_frame.columnconfigure(1, weight=1)
        self.wizard_site_var = tk.StringVar(value="")
        self.wizard_out_var = tk.StringVar(value="")
        self._wizard_adv_entry(self.wizard_advanced_frame, 0, "站点名覆盖（可空）", self.wizard_site_var)
        self._wizard_adv_entry(self.wizard_advanced_frame, 1, "输出目录（可空）", self.wizard_out_var, browse=True)

        # 底部导航：让用户知道单步和专家入口在哪
        footer = tk.Frame(outer, bg=theme["bg"])
        footer.pack(fill=tk.X, pady=(6, 0))
        tk.Label(
            footer, text="需要只补某一环节，去「分步执行」；需要原生流程界面，去「专家模式」。",
            bg=theme["bg"], fg=theme["muted"], font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.LEFT)
        tk.Button(
            footer, text="🧩 分步执行", command=lambda: self._switch_ui_mode("simple"),
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=12, pady=4,
            cursor="hand2", font=("Microsoft YaHei UI", 8),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.RIGHT)

        self._wizard_running = False
        self._wizard_preparing = False
        self._wizard_last_out_dir = ""
        self._wizard_last_error = ""
        self._wizard_done_steps = 0
        self.root.after(120, self._wizard_refresh)

    def _wizard_adv_entry(self, parent, row, label, variable, browse=False):
        theme = self.theme
        tk.Label(parent, text=label, bg=theme["card"], fg=theme["text"],
                 font=("Microsoft YaHei UI", 8, "bold"), anchor="w").grid(
            row=row, column=0, sticky="w", padx=(0, 8), pady=3)
        entry = tk.Entry(parent, textvariable=variable, font=("Microsoft YaHei UI", 9),
                         bg=theme["card"], fg=theme["text"], relief=tk.FLAT,
                         highlightthickness=1, highlightbackground=theme["border"])
        entry.grid(row=row, column=1, sticky="ew", pady=3, ipady=2)
        if browse:
            tk.Button(parent, text="浏览…", command=lambda v=variable: self._wizard_pick_dir(v),
                      bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
                      padx=8, pady=2, cursor="hand2", font=("Microsoft YaHei UI", 8),
                      activebackground=theme["secondary_active"]).grid(
                row=row, column=2, padx=(6, 0))

    def _wizard_toggle_advanced(self):
        self._wizard_adv_visible = not getattr(self, "_wizard_adv_visible", False)
        if self._wizard_adv_visible:
            self.wizard_advanced_frame.pack(fill=tk.X, pady=(4, 0))
            self.btn_wizard_advanced.config(text="▾ 高级选项（站点名 / 输出目录）")
        else:
            self.wizard_advanced_frame.pack_forget()
            self.btn_wizard_advanced.config(text="▸ 高级选项（站点名 / 输出目录）")

    def _wizard_pick_dir(self, variable):
        chosen = self._simple_pick_directory()
        if chosen:
            variable.set(chosen)

    def _wizard_pick_work_dir(self):
        # 选择/解析/全部派生状态刷新都在 _simple_select_work_dir → _apply_project_selection
        # 一个 owner 里完成；这里不再补第二次 _wizard_refresh（会重复触发库列表刷新）。
        self._simple_select_work_dir()

    @staticmethod
    def _wizard_param_overrides(project_params):
        """project.params.json 键 → build_workbook overrides 键。

        只传用户显式保存过的值；缺省时由工作簿生成器/写者使用各自的默认值，
        不在界面里伪造一套“默认值”写进项目文件。
        """
        params = project_params if isinstance(project_params, dict) else {}
        mapping = (
            ("cfdThreads", "cfd_threads"),
            ("synthesisParallelCore", "synthesis_parallel_core"),
            ("roughnessSource", "roughness_source"),
            ("roughnessIndexFile", "roughness_index"),
            ("mappingStep", "mapping_step"),
            # 解析值的人工覆盖（预览⑤）：文件名/tif 投影不符合约定时使用。
            ("terrainName", "terrain_name"),
            ("targetEpsg", "target_epsg"),
            ("turbineType", "turbine_type"),
            ("cpVersion", "cp_version"),
            # 详细设置（预览⑤ → 子弹窗）：CFD 业务参数。
            ("cfdDirections", "cfd_directions"),
            ("cfdStability", "cfd_stability"),
            ("cfdMinHRes", "cfd_min_h_res"),
            ("cfdMinVRes", "cfd_min_v_res"),
            ("cfdExpCoefH", "cfd_exp_coef_h"),
            ("cfdExpCoefV", "cfd_exp_coef_v"),
            ("cfdCellsPerAxis", "cfd_cells_per_axis"),
            ("cfdSkyMax", "cfd_sky_max"),
            ("cfdConvergenceThreshold", "cfd_convergence_threshold"),
            ("cfdIterations", "cfd_iterations"),
            ("cfdTurbulenceModel", "cfd_turbulence_model"),
            ("cfdMesoMicroCoupling", "cfd_meso_micro_coupling"),
            ("cfdSet", "cfd_set"),
            # 综合：配置联动 + 生产口径的 3 Nomapping / 1 Mapping 版式。
            ("synthesisLayoutStandard", "synthesis_layout_standard"),
            ("synthesisNomappingConfig", "synthesis_nomapping_config"),
            ("synthesisMappingConfig", "synthesis_mapping_config"),
            ("synthesisMappingLabel", "synthesis_mapping_label"),
            ("synthesisWohlerList", "synthesis_wohler_list"),
            ("synthesisMappingWohler", "synthesis_mapping_wohler"),
            ("synthesisDrawingType", "synthesis_drawing_type"),
            ("synthesisWtTypeVersion", "synthesis_wt_type_version"),
            ("synthesisStability", "synthesis_stability"),
            ("synthesisDensity", "synthesis_density"),
            ("synthesisAltitude", "synthesis_altitude"),
            ("synthesisSectorStep", "synthesis_sector_step"),
            ("synthesisComputeProfiles", "synthesis_compute_profiles"),
            ("synthesisComputeWake", "synthesis_compute_wake"),
            ("synthesisComputeCurtailment", "synthesis_compute_curtailment"),
            ("synthesisComputeTemporal", "synthesis_compute_temporal"),
            ("synthesisComputeIec", "synthesis_compute_iec"),
            ("synthesisComputeExtremeWind", "synthesis_compute_extreme_wind"),
            # 极风：参照测风对象 + 平均风速（10 分钟）+ 50/100 年回归风速。
            ("synthesisExtremeWindReference", "synthesis_extreme_wind_reference"),
            ("synthesisExtremeWindType", "synthesis_extreme_wind_type"),
            ("synthesisExtremeWindSpeed", "synthesis_extreme_wind_speed"),
            ("synthesisExtremeWindSpeed100", "synthesis_extreme_wind_speed_100"),
        )
        overrides = {}
        for source_key, override_key in mapping:
            value = str(params.get(source_key) or "").strip()
            if value:
                overrides[override_key] = value
        # 有序挂载计划（新键）：列表顺序 = 挂载顺序，层里附带 file-order-index/stack，
        # 写者/工作簿按行消费（本地层已排在最前，fill 不再重排）。
        for source_key, override_key in (("terrainLayers", "terrain_layers"),
                                         ("roughnessLayers", "roughness_layers")):
            value = params.get(source_key)
            if isinstance(value, list):
                cleaned = mep.ordered_layers(value)
                if cleaned:
                    overrides[override_key] = cleaned
        # 旧键兼容：没有新计划时仍按旧选择/本地文件列表传递（脚本与旧项目文件）。
        if "terrain_layers" not in overrides:
            value = params.get("terrainSelections")
            if isinstance(value, list):
                cleaned = [item for item in value if item]
                if cleaned:
                    overrides["terrain_selections"] = cleaned
            value = params.get("terrainFiles")
            if isinstance(value, list):
                cleaned = [str(item).strip() for item in value
                           if str(item or "").strip()]
                if cleaned:
                    overrides["terrain_files"] = cleaned
        if "roughness_layers" not in overrides:
            value = params.get("roughnessSelections")
            if isinstance(value, list):
                cleaned = [item for item in value if item]
                if cleaned:
                    overrides["roughness_selections"] = cleaned
        return overrides

    def _reset_project_selection(self):
        """清空项目选择的内存字段（低层原语；UI/持久化刷新由 _apply_project_selection 负责）。

        只被 _apply_project_selection 调用。历史上两个清除入口各自调用它再各自补一半
        刷新（向导只刷向导、工具栏只刷工具栏），导致另一半界面与 launcher_state.json
        继续留着旧项目，所以这里不再直接挂任何 UI 动作。
        """
        self.project_work_dir = ""
        self.project_params = {}
        self.project_mast_ids = []
        self.parsed_project_info = None
        self.parsed_diag = None
        self._project_layer_notice = ""

    def _apply_project_selection(self, work_dir, project_params=None):
        """项目选择的唯一归属点：设置/清除 + 一次性刷新全部派生状态。

        work_dir 为空 = 清除；非空 = 选择/重选。所有派生状态都在这里收口：
        project_work_dir / project_params / project_mast_ids / parsed_project_info /
        parsed_diag / 失效本地层提示 / 站点自动值 / 向导摘要 / 工具栏回显 /
        launcher_state 持久化。两个清除入口、两个选择入口都只调它，不允许各清一半。

        project_params=None：按项目文件夹重新读取 project.params.json；
        传 dict：调用方已确定参数（启动恢复等）。
        重选同一目录且没有参数文件时保留手填值（既有语义：再点一次不丢 Cp 版本）。
        """
        target = str(work_dir or "").strip()
        previous = str(getattr(self, "project_work_dir", "") or "").strip()
        previous_params = getattr(self, "project_params", None)
        # 目录已不存在（删除/改名/恢复的旧路径）：按清除处理，避免把旧项目的解析
        # 结果和挂载层继续挂在一个不存在的文件夹上。
        if target and not os.path.isdir(target):
            target = ""

        if not target:
            # 清除 = 连手填站点名一起归零（它只属于被清掉的那个项目），
            # 否则紧接着选 B 会继承 A 的站点名。
            self._reset_project_selection()
            self._reset_wizard_site_name()
            self._refresh_project_selection_views()
            return

        if project_params is not None:
            selected = dict(project_params)
        else:
            loaded = wt_project_workdir_parser.load_project_params_from_work_dir(target)
            if loaded:
                selected = dict(loaded)
            elif os.path.normcase(previous) == os.path.normcase(target):
                selected = dict(previous_params or {})
            else:
                selected = {}
        # 换项目时旧参数不能继承（新目录没有 project.params.json 时尤其重要）；
        # 同一目录重选保留手填值，见上方 loaded 分支。
        self.project_work_dir = target
        self.project_params = selected
        self.project_mast_ids = []
        self.parsed_project_info = None
        self.parsed_diag = None
        dropped = self._drop_invalid_project_layers(self.project_params)
        self._project_layer_notice = self._project_layer_notice_text(dropped)
        try:
            parsed = wt_project_workdir_parser.parse_project_work_dir(
                target, self.project_params)
            if parsed:
                mast_ids = parsed.get("runtime_config", {}).get("mastIds") or []
                if isinstance(mast_ids, list):
                    self.project_mast_ids = [str(item) for item in mast_ids]
        except Exception:  # noqa: BLE001 —— 解析失败不阻断选择，摘要里会提示
            self.project_mast_ids = []
        try:
            self.parsed_project_info = wt_project_workdir_parser.summarize_project_work_dir(
                target, self.project_params)
        except Exception as exc:  # noqa: BLE001
            self.parsed_project_info = None
            self.parsed_diag = {"error": str(exc)}
        if self.parsed_project_info is None and self.parsed_diag is None:
            self.parsed_diag = wt_project_workdir_parser.diagnose_project_work_dir(target)
        self._log_input_preflight(self.parsed_project_info)
        self._refresh_project_selection_views()

    def _refresh_project_selection_views(self):
        """项目选择变化后的统一刷新面（owner 专用；各入口不要再自己补一半）。"""
        self._simple_update_work_dir_label()
        self._wizard_refresh()
        self._simple_save_state()

    @staticmethod
    def _local_layer_usable(path):
        """本地挂载层可用性：文件存在且可读（不可读按失效处理，不静默保留）。"""
        path = str(path or "").strip()
        if not path:
            return False
        try:
            return os.path.isfile(path) and os.access(path, os.R_OK)
        except OSError:
            return False

    def _drop_invalid_project_layers(self, project_params):
        """剔除 project.params.json 里指向不存在/不可读文件的本地挂载层。

        只清参数里的引用（不删用户文件）；库内层原样保留（存在性由库校验）。
        返回被剔除的路径列表，供预览/摘要给人话提示。
        """
        dropped = []
        if not isinstance(project_params, dict):
            return dropped
        for key in ("terrainLayers", "roughnessLayers"):
            layers = project_params.get(key)
            if not isinstance(layers, list) or not layers:
                continue
            kept = []
            changed = False
            for item in layers:
                layer = mep.normalize_layer(item)
                if layer is None:
                    changed = True   # 坏条目（缺 path/selector）没有引用价值
                    continue
                if layer.get("kind") == "local" and not self._local_layer_usable(
                        layer.get("path")):
                    dropped.append(str(layer.get("path") or "").strip())
                    changed = True
                    continue
                kept.append(item)
            if changed:
                if kept:
                    project_params[key] = kept
                else:
                    project_params.pop(key, None)
        return dropped

    @staticmethod
    def _project_layer_notice_text(dropped):
        """失效本地层 → 人话提示（空列表返回空串：不占界面）。"""
        dropped = [str(item).strip() for item in (dropped or []) if str(item).strip()]
        if not dropped:
            return ""
        names = "、".join(os.path.basename(path) or path for path in dropped[:3])
        if len(dropped) > 3:
            names += " 等 {} 个".format(len(dropped))
        return "已忽略 {} 个失效的本地层（文件不存在或不可读）：{}".format(
            len(dropped), names)

    def _refresh_wizard_site_name(self):
        """站点名自动值：用户没手改时跟随项目文件夹（与库名 _wizard_db_auto_value 同思路）。

        手改值（!= 自动值）保留；清除项目时由 _apply_project_selection 一并清掉，
        避免 B 项目继承 A 项目手填的站点名。
        """
        site_var = getattr(self, "wizard_site_var", None)
        if site_var is None:
            return
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        derived = self._wizard_default_site_name(work_dir) if work_dir else ""
        try:
            current = str(site_var.get() or "").strip()
        except Exception:  # noqa: BLE001
            return
        auto_value = getattr(self, "_wizard_site_auto_value", None)
        if not current or current == auto_value:
            if current != derived:
                site_var.set(derived)
            self._wizard_site_auto_value = derived

    def _reset_wizard_site_name(self):
        """清除项目时把站点名（含手填值）归零；自动值记录同时作废。"""
        self._wizard_site_auto_value = ""
        site_var = getattr(self, "wizard_site_var", None)
        if site_var is None:
            return
        try:
            site_var.set("")
        except Exception:  # noqa: BLE001 —— 变量已销毁不阻断清除流程
            pass

    def _wizard_clear_project_selection(self):
        """清除向导里的项目文件夹选择；目标副本库由第 2 步单独管理，不被连带清空。"""
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if not work_dir:
            return
        if not messagebox.askyesno(
            "清除项目选择",
            "确定清除当前项目选择吗？\n"
            "项目文件夹、已解析的测风塔/机位点参数、以及“项目参数预览”里的覆盖值都会清空。\n"
            "目标副本库不会被删除，第 2 步的库名保持不变。",
        ):
            return
        self._apply_project_selection("")
        self._wizard_set_status("已清除项目选择。请重新选择项目文件夹后再开始构建。", "muted")

    def _wizard_project_summary_or_none(self, work_dir):
        try:
            return wt_project_workdir_parser.summarize_project_work_dir(
                work_dir, getattr(self, "project_params", {}) or {})
        except Exception:  # noqa: BLE001 —— 解析失败在预览里给出人话原因
            return None

    def _wizard_open_project_preview(self):
        """项目参数预览：输入材料 / 解析结果 / 输出去向 + 可修改的运行参数。

        这里的“默认值”来自解析器与写者默认口径，不是界面另造的一套：
        · CFD 计算核数 = CFD sheet 的 threads（写者 --threads → DAS_NumberThreads）；
        · 综合并行核数 = synthesis sheet 的 parallel-core；
        · 粗糙度默认使用库内 Geoserver 源 ESA10m_2020 + ESA2020.txt，无需项目输入文件夹。
        """
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if not work_dir or not os.path.isdir(work_dir):
            self._datalayer_dlg("showinfo", "项目参数预览",
                                "请先在第 1 步选择项目文件夹。")
            return
        summary = self._wizard_project_summary_or_none(work_dir)
        if not summary:
            diag = {}
            try:
                diag = wt_project_workdir_parser.diagnose_project_work_dir(work_dir) or {}
            except Exception:  # noqa: BLE001
                diag = {}
            hints = "；".join(diag.get("hints") or []) or "缺少 03-WT输入 或文件名不符合命名规则"
            self._datalayer_dlg(
                "showerror", "项目参数预览",
                "无法解析项目文件夹：\n{}\n\n{}".format(work_dir, hints))
            return

        theme = self.theme
        project_name = str(summary.get("project_name") or "").strip() or \
            os.path.basename(work_dir.rstrip("\\/"))
        params = dict(getattr(self, "project_params", {}) or {})
        site_name = str(self.wizard_site_var.get() or "").strip() or \
            self._wizard_default_site_name(work_dir)

        dialog = tk.Toplevel(self.root)
        dialog.title("项目参数预览 — {}".format(project_name))
        dialog.transient(self.root)
        try:
            dialog.geometry("1000x760")
            dialog.minsize(820, 560)
        except Exception:  # noqa: BLE001
            pass
        dialog.configure(bg=theme["bg"])

        header = tk.Frame(dialog, bg=theme["bg"], padx=16, pady=10)
        header.pack(fill=tk.X)
        tk.Label(header, text="🔎 项目参数预览", bg=theme["bg"], fg=theme["text"],
                 font=("Microsoft YaHei UI", 15, "bold")).pack(anchor="w")
        tk.Label(header, text=work_dir, bg=theme["bg"], fg=theme["muted"],
                 font=("Microsoft YaHei UI", 8), anchor="w",
                 wraplength=940, justify="left").pack(anchor="w", pady=(2, 0))
        tk.Label(
            header,
            text="上半部分是只读预览；最下方“可修改参数”保存后会写入 "
                 "<项目文件夹>/project.params.json，并用于本次及以后的全链构建。",
            bg=theme["bg"], fg=theme["muted"], font=("Microsoft YaHei UI", 8),
            anchor="w", justify="left", wraplength=940,
        ).pack(anchor="w", pady=(4, 0))

        body = tk.Frame(dialog, bg=theme["bg"])
        body.pack(fill=tk.BOTH, expand=True, padx=10)
        canvas = tk.Canvas(body, bg=theme["bg"], highlightthickness=0)
        vbar = tk.Scrollbar(body, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        inner = tk.Frame(canvas, bg=theme["bg"], padx=8, pady=4)
        window_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(window_id, width=max(1, e.width)))
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vbar.pack(side=tk.RIGHT, fill=tk.Y)
        try:
            _WHEEL_ROUTER.register(canvas)
        except Exception:  # noqa: BLE001
            pass

        def _section(title, subtitle=""):
            box = tk.LabelFrame(
                inner, text=title, bg=theme["bg"], fg=theme["text"],
                font=("Microsoft YaHei UI", 10, "bold"), padx=12, pady=8,
                labelanchor="nw", bd=1, relief=tk.GROOVE,
            )
            box.pack(fill=tk.X, pady=(0, 8))
            if subtitle:
                tk.Label(box, text=subtitle, bg=theme["bg"], fg=theme["muted"],
                         font=("Microsoft YaHei UI", 8), anchor="w", justify="left",
                         wraplength=900).pack(fill=tk.X, pady=(0, 5))
            return box

        def _kv(parent, key, value):
            row = tk.Frame(parent, bg=theme["bg"])
            row.pack(fill=tk.X, pady=1)
            tk.Label(row, text=key, width=16, anchor="w", bg=theme["bg"],
                     fg=theme["muted"], font=("Microsoft YaHei UI", 8, "bold")).pack(side=tk.LEFT)
            tk.Label(row, text=str(value if value not in (None, "") else "—"), anchor="w",
                     bg=theme["bg"], fg=theme["text"], font=("Microsoft YaHei UI", 8),
                     justify="left", wraplength=760).pack(side=tk.LEFT, fill=tk.X, expand=True)

        # ── ① 输入 ──
        inputs = _section(
            "① 输入：项目文件夹里识别到的材料",
            "扫描范围：<项目文件夹>/03-WT输入（兼容 03-WT输入文件 等前缀变体）。"
            "项目里的地形/粗糙度 .tif 会作为挂载计划的第一层；库内源只做补充。")
        input_root = str(summary.get("input_root") or "").strip()
        if not input_root:
            input_root = wt_project_workdir_parser.resolve_input_root(work_dir)[0]
        input_label = os.path.basename(os.path.normpath(input_root)) or "03-WT输入"
        if summary.get("input_root_alias"):
            input_label += "（目录别名）"
        _kv(inputs, input_label, input_root if os.path.isdir(input_root) else
            "{}（不存在）".format(input_root))
        terrain = str(summary.get("terrain_file") or "").strip()
        terrain_line = os.path.basename(terrain) if terrain else "未识别"
        if summary.get("terrain_selection"):
            terrain_line += "（选择：{}）".format(summary.get("terrain_selection"))
        if summary.get("terrain_ambiguous"):
            terrain_line += "；发现 {} 个候选，需人工确认".format(
                len(summary.get("terrain_candidates") or []))
        _kv(inputs, "地形图", terrain_line)
        cft = str(summary.get("cft_info_file") or "").strip()
        _kv(inputs, "测风塔清单", os.path.basename(cft) if cft else "未识别（CFT信息.txt）")
        masts = list(summary.get("masts") or [])
        mast_names = [str(m.get("mastName") or "").strip() for m in masts]
        mast_names = [m for m in mast_names if m]
        _kv(inputs, "测风塔", "{} 个：{}".format(len(mast_names), "、".join(mast_names) or "—"))
        for entry in (summary.get("mast_data") or []):
            _kv(inputs, "· {}".format(entry.get("mastName") or "?"),
                "主数据={}   TI={}   TISD={}   配置={}".format(
                    os.path.basename(str(entry.get("tim") or "")) or "—",
                    os.path.basename(str(entry.get("ti") or "")) or "—",
                    os.path.basename(str(entry.get("tis") or "")) or "—",
                    os.path.basename(str(entry.get("config_xml") or "")) or "—"))
        turbines = [str(t.get("name") or "").strip() for t in (summary.get("turbines") or [])]
        turbines = [t for t in turbines if t]
        shown = "、".join(turbines[:10]) + ("…" if len(turbines) > 10 else "")
        _kv(inputs, "机位坐标", "{} 个：{}".format(len(turbines), shown or "—"))
        _kv(inputs, "功率曲线", os.path.basename(str(summary.get("turbine_curve") or "")) or "未识别")
        thrust_line = os.path.basename(str(summary.get("thrust_curve") or "")).strip()
        if not thrust_line:
            thrust_line = ("随功率曲线 .wtg（文件内含 ThrustCoEfficient，数据层直接使用）"
                           if summary.get("thrust_curve_from_wtg") else "—")
        _kv(inputs, "推力曲线", thrust_line)
        rough_source_kind = str(summary.get("roughness_source") or "").lower()
        rough_file = str(summary.get("roughness_file") or "").strip()
        rough_index = str(summary.get("roughness_index") or "").strip()
        rough_rasters = list(summary.get("roughness_raster_files") or [])
        rough_parts = []
        if rough_rasters:
            names = "、".join(os.path.basename(str(path)) for path in rough_rasters[:5])
            rough_parts.append("项目本地栅格 {} 份（挂载计划第一层）：{}{}".format(
                len(rough_rasters), names,
                "…" if len(rough_rasters) > 5 else ""))
        if rough_source_kind == "project" and rough_file:
            rough_parts.append("项目索引文件 {}（索引：{}）；库内源名请在下方确认".format(
                os.path.basename(rough_file), rough_index or "—"))
        elif rough_source_kind == "explicit":
            rough_parts.append("手工索引 {}".format(rough_index or "—"))
        elif not rough_rasters:
            rough_parts.append("内置默认 {}（无需项目输入文件夹）".format(
                rough_index or "ESA2020.txt"))
        _kv(inputs, "粗糙度", "；".join(rough_parts) or "—")

        # ── ② 地形/粗糙度挂载计划：扫描 → 选分幅 → 排序 ──
        library = _section(
            "② 地形 / 粗糙度：扫描资料库 → 选分幅 → 排挂载顺序",
            "计算域按 MUP 建站口径（外圆 Router=1.2√2·R+2000 m）。项目本地文件自动"
            "排在最前（项目实测）；库内分幅只补计算域缺口。左栏「可用资料库」选分幅 →"
            "「加入选中」；右侧「挂载顺序」用 ↑/↓ 调顺序（第 1 层不叠加）。"
            "扫描在后台线程跑；保存时逐条核对资料库条目，库里没有会拦住不让存。")

        vault_default = ""
        try:
            import mup_paths as _mp
            vault_default = _mp.vault_root() or ""
        except Exception:  # noqa: BLE001 — 读不到就只扫库
            vault_default = ""
        # 优先跟随第 2 步选的 vault（含 FTP URI）：登记进哪个库，就核对哪个库
        # 实际读的那个 vault；没有选过才退回本机解析的 vault 根。
        wizard_vault = ""
        _wizard_vault_var = getattr(self, "wizard_vault_var", None)
        if _wizard_vault_var is not None:
            try:
                wizard_vault = str(_wizard_vault_var.get() or "").strip()
            except Exception:  # noqa: BLE001
                wizard_vault = ""
        vault_var = tk.StringVar(value=str(
            wizard_vault or params.get("libraryVaultRoot") or vault_default))
        scan_row = tk.Frame(library, bg=theme["bg"])
        scan_row.pack(fill=tk.X, pady=(0, 4))
        tk.Label(scan_row, text="vault 根（只读；留空=只扫库）", bg=theme["bg"],
                 fg=theme["muted"], font=("Microsoft YaHei UI", 8, "bold")).pack(side=tk.LEFT)
        tk.Entry(scan_row, textvariable=vault_var, width=58,
                 font=("Microsoft YaHei UI", 8), relief=tk.FLAT, highlightthickness=1,
                 highlightbackground=theme["border"]).pack(side=tk.LEFT, padx=(6, 8), ipady=2)
        notes_var = tk.StringVar(value="尚未扫描。")
        tk.Label(scan_row, textvariable=notes_var, bg=theme["bg"], fg=theme["muted"],
                 font=("Microsoft YaHei UI", 8), anchor="w", justify="left").pack(
                     side=tk.LEFT, fill=tk.X, expand=True)

        # 覆盖判定用的目标 EPSG（与③同口径：人工覆盖 > tif GeoKeys > 默认 4531）。
        try:
            import mup_input_contract as _mic_epsg
            _crs_reader_for_plan = _mic_epsg.read_geotiff_crs
        except Exception:  # noqa: BLE001 —— 读不到投影就按默认 EPSG 走
            _crs_reader_for_plan = None
        _epsg_text = str(params.get("targetEpsg") or "").strip()
        if _epsg_text.isdigit() and int(_epsg_text) > 0:
            plan_epsg = int(_epsg_text)
        else:
            plan_epsg = _project_target_epsg(summary, _crs_reader_for_plan)

        # ── 两栏：左=可用资料库（扫描结果），右=挂载顺序（上=先）────────────
        # 地形/粗糙度各一组。项目本地文件自动进右栏最上方（项目实测）；库内分幅
        # 只补缺口。顺序就是挂载顺序，保存为 terrainLayers / roughnessLayers。
        plan_state = {"terrain": [], "roughness": []}
        plan_boxes: dict = {}
        # 每类被丢弃的失效本地层（文件不存在/不可读）：只在预览里提示，不动用户文件
        ignored_layers: dict = {"terrain": [], "roughness": []}
        lib_boxes: dict = {}
        # 左栏「当前显示出来的行」与扫描结果一一对应（过滤后索引会变）。
        lib_visible: dict = {"terrain": [], "roughness": []}
        lib_rows_state: dict = {"terrain": [], "roughness": []}
        # MUP 的「定义半径内可用的数据」开关默认未勾选（CaseFilter 仅在勾选时生效），
        # 这里默认跟随 MUP；用户勾选后按中心点是否落在 footprint 内过滤。
        lib_filter_vars = {"terrain": tk.BooleanVar(value=False),
                           "roughness": tk.BooleanVar(value=False)}
        lib_text_vars = {"terrain": tk.StringVar(value=""),
                         "roughness": tk.StringVar(value="")}
        lib_count_vars = {"terrain": tk.StringVar(value="显示 0 / 共 0 条"),
                          "roughness": tk.StringVar(value="显示 0 / 共 0 条")}
        coverage_vars = {"terrain": tk.StringVar(value="地形覆盖：计算中…"),
                         "roughness": tk.StringVar(value="粗糙度覆盖：计算中…")}
        plan_domain = mep.domain_bbox(summary, plan_epsg)
        domain_text = "计算域：中心 X={} Y={}；内圆 R={}；外圆 Router={}；EPSG:{}".format(
            summary.get("domain_center_x") or "?",
            summary.get("domain_center_y") or "?",
            summary.get("domain_radius_r") or "?",
            summary.get("domain_outer_radius") or "?",
            plan_epsg)
        if plan_domain.get("bbox_wgs84") is None:
            domain_text += "（{}）".format(plan_domain.get("note") or "覆盖结论未知")
        tk.Label(library, text=domain_text, bg=theme["bg"], fg=theme["muted"],
                 font=("Microsoft YaHei UI", 8), anchor="w",
                 justify="left", wraplength=980).pack(fill=tk.X, pady=(2, 4))

        # 失效本地层提示：有内容才占位（插在第一组之前），不静默吞掉
        layer_notice_var = tk.StringVar(
            value=str(getattr(self, "_project_layer_notice", "") or "").strip())
        layer_notice_label = tk.Label(
            library, textvariable=layer_notice_var, bg=theme["bg"],
            fg=theme["warning"], font=("Microsoft YaHei UI", 8, "bold"),
            anchor="w", justify="left", wraplength=980)
        first_group = {"frame": None}

        def _set_layer_notice(text):
            text = str(text or "").strip()
            layer_notice_var.set(text)
            if not text:
                if layer_notice_label.winfo_manager():
                    layer_notice_label.pack_forget()
                return
            if layer_notice_label.winfo_manager():
                return
            try:
                anchor = first_group.get("frame")
                if anchor is not None:
                    layer_notice_label.pack(fill=tk.X, pady=(2, 4), before=anchor)
                else:
                    layer_notice_label.pack(fill=tk.X, pady=(2, 4))
            except Exception:  # noqa: BLE001 —— 布局异常不阻断预览
                pass

        def _plan_keys(nature):
            return {mep.layer_key(layer) for layer in plan_state[nature]}

        def _coverage_state_for(layer):
            bounds = layer.get("bounds_wgs84")
            if not bounds:
                return "unknown"
            return mep.coverage_state(
                plan_domain.get("bbox_wgs84"), [bounds])["state"]

        def _coverage_tag(state):
            return {"covers": "覆盖计算域", "partial": "部分覆盖",
                    "outside": "计算域外", "unknown": "覆盖未知"}.get(state, "覆盖未知")

        def _render_plan(nature):
            box = plan_boxes[nature]
            box.delete(0, tk.END)
            for index, layer in enumerate(plan_state[nature]):
                tag = "项目实测" if layer.get("kind") == "local" else "库内补充"
                state = _coverage_state_for(layer)
                missing = ""
                if layer.get("kind") == "local" and layer.get("path") \
                        and not self._local_layer_usable(layer.get("path")):
                    missing = " · 文件不可用"
                box.insert(tk.END, "{:>2}. [{}] {} · {}{}".format(
                    index + 1, tag, layer.get("title") or "",
                    _coverage_tag(state), missing))
            dropped_n = len(ignored_layers.get(nature) or [])
            dropped_text = ("；已忽略 {} 个失效的本地层".format(dropped_n)
                            if dropped_n else "")
            if not plan_state[nature]:
                coverage_vars[nature].set(
                    ("地形：未设置挂载层（构建时按自动识别的 .tif 处理）"
                     if nature == "terrain" else
                     "粗糙度：未设置本地层（构建时使用库内默认源）") + dropped_text)
            else:
                boxes = [layer.get("bounds_wgs84") for layer in plan_state[nature]]
                label = "地形" if nature == "terrain" else "粗糙度"
                coverage_vars[nature].set(mep.coverage_text(
                    label, plan_domain.get("bbox_wgs84"), boxes) + dropped_text)
            _render_lib(nature)

        def _render_lib(nature):
            lib_visible[nature] = _render_library_candidates(
                lib_boxes[nature], lib_rows_state[nature],
                lib_text_vars[nature].get(),
                bool(lib_filter_vars[nature].get()),
                center_known=plan_domain.get("center_wgs84") is not None,
                count_var=lib_count_vars[nature])

        def _scan_rows(nature, entries):
            rows = []
            planned = _plan_keys(nature)
            scanned_bounds = {}
            center = plan_domain.get("center_wgs84")
            for entry in entries or []:
                if getattr(entry, "kind", "") == "vault":
                    continue   # 未入库文件走下方「登记」流程，不进可用列表
                bounds = getattr(entry, "bounds_wgs84", None)
                footprint = getattr(entry, "footprint_wgs84", None)
                hit = mep.library_row_hit(center, footprint)
                scanned_bounds["library:" + str(entry.id).lower()] = bounds
                state = ("unknown" if not bounds else
                         mep.coverage_state(plan_domain.get("bbox_wgs84"),
                                            [bounds])["state"])
                label = entry.label() + " · " + _coverage_tag(state)
                if ("library:" + str(entry.id).lower()) in planned:
                    label += "（已加入）"
                rows.append({"selector": str(entry.id), "title": str(entry.title),
                             "label": label, "state": state,
                             "bounds": bounds, "footprint": footprint,
                             "hit": hit, "entry": entry})
            # 已保存的计划层不带边界（params 只存 kind/path/selector/title）；
            # 扫描后按 selector 回填，覆盖结论才能从「未知」变成真实判定。
            for layer in plan_state[nature]:
                if layer.get("kind") != "library" or layer.get("bounds_wgs84"):
                    continue
                key = mep.layer_key(layer)
                if key in scanned_bounds:
                    layer["bounds_wgs84"] = scanned_bounds[key]
            scanned = {row["selector"].lower() for row in rows}
            for layer in plan_state[nature]:
                if layer.get("kind") != "library":
                    continue
                selector = str(layer.get("selector") or "")
                if selector.lower() in scanned:
                    continue
                rows.append({"selector": selector,
                             "title": str(layer.get("title") or selector),
                             "label": "[已保存] {}（本次扫描未找到）".format(
                                 layer.get("title") or selector),
                             "state": "unknown", "bounds": None, "footprint": None,
                             "hit": None, "entry": None})
            lib_rows_state[nature] = rows
            _render_plan(nature)

        def _add_library_selected(nature):
            visible = lib_visible.get(nature) or []
            picked = [visible[i] for i in lib_boxes[nature].curselection()
                      if 0 <= i < len(visible)]
            if not picked:
                notes_var.set("请先在左侧「可用资料库」里选中要加入的分幅。")
                return
            added = 0
            keys = _plan_keys(nature)
            for row in picked:
                key = "library:" + row["selector"].lower()
                if key in keys:
                    continue
                plan_state[nature].append({
                    "kind": "library", "selector": row["selector"],
                    "title": row["title"], "origin": "library",
                    "bounds_wgs84": row.get("bounds"),
                })
                keys.add(key)
                added += 1
            _render_plan(nature)
            notes_var.set("已加入 {} 层；右侧顺序即挂载顺序（第 1 层不叠加）。".format(added))

        def _auto_recommend(nature):
            if plan_domain.get("bbox_wgs84") is None:
                notes_var.set("覆盖未知（缺少计算域投影参数），不做自动推荐；"
                              "可在左侧手工选择分幅。")
                return
            candidates = []
            for row in lib_rows_state[nature]:
                if row.get("entry") is None or not row.get("bounds"):
                    continue
                candidates.append({"selector": row["selector"],
                                   "title": row["title"],
                                   "bounds_wgs84": row["bounds"]})
            picked = mep.recommend_layers(
                candidates, plan_domain.get("bbox_wgs84"),
                existing_keys=_plan_keys(nature))
            if not picked:
                notes_var.set("没有能新增覆盖的库内分幅（缺口可能已被现有层覆盖）。")
                return
            for item in picked:
                plan_state[nature].append({
                    "kind": "library", "selector": item["selector"],
                    "title": item["title"], "origin": "library",
                    "bounds_wgs84": item.get("bounds_wgs84"),
                })
            _render_plan(nature)
            notes_var.set("已自动加入 {} 个分幅（按新增覆盖比例排序）。".format(len(picked)))

        def _add_local_files(nature):
            title = "选择本地地形文件（.tif / .tiff）" if nature == "terrain" \
                else "选择本地粗糙度文件（.tif / .tiff）"
            try:
                chosen = filedialog.askopenfilenames(
                    parent=dialog, title=title,
                    filetypes=[("栅格", "*.tif *.tiff"), ("所有文件", "*.*")])
            except Exception as exc:  # noqa: BLE001
                self._datalayer_dlg("showerror", "添加本地文件失败",
                                    _redact_credentials(exc))
                return
            paths = [str(p) for p in (chosen or []) if str(p or "").strip()]
            if not paths:
                return
            before = len(mep.dedupe_layers(plan_state[nature]))
            # 项目实测层必须在库内补充层之前（MUP 建站口径）；插到最前，
            # 用户仍可用 ↑/↓ 调整。
            plan_state[nature][:] = mep.add_local_layers(plan_state[nature], paths)
            added = len(mep.dedupe_layers(plan_state[nature])) - before
            _render_plan(nature)
            _refresh_local_bounds_async(nature)
            notes_var.set("已添加 {} 个本地文件到挂载清单最前（项目实测）。".format(added))

        def _make_group(parent, nature, title, hint):
            group = tk.Frame(parent, bg=theme["bg"])
            group.pack(fill=tk.X, pady=(4, 2))
            head = tk.Frame(group, bg=theme["bg"])
            head.pack(fill=tk.X)
            tk.Label(head, text=title, bg=theme["bg"], fg=theme["text"],
                     font=("Microsoft YaHei UI", 9, "bold"), anchor="w").pack(side=tk.LEFT)
            tk.Label(head, textvariable=coverage_vars[nature], bg=theme["bg"],
                     fg=theme["muted"], font=("Microsoft YaHei UI", 8),
                     anchor="w").pack(side=tk.LEFT, padx=(10, 0))
            tk.Label(group, text=hint, bg=theme["bg"], fg=theme["muted"],
                     font=("Microsoft YaHei UI", 8), anchor="w").pack(fill=tk.X)

            body = tk.Frame(group, bg=theme["bg"])
            body.pack(fill=tk.X)
            left = tk.Frame(body, bg=theme["bg"])
            left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))
            left_head = tk.Frame(left, bg=theme["bg"])
            left_head.pack(fill=tk.X)
            tk.Label(left_head, text="可用资料库（扫描后；可多选）", bg=theme["bg"],
                     fg=theme["muted"], font=("Microsoft YaHei UI", 8),
                     anchor="w").pack(side=tk.LEFT)
            tk.Label(left_head, textvariable=lib_count_vars[nature],
                     bg=theme["bg"], fg=theme["muted"],
                     font=("Microsoft YaHei UI", 8), anchor="e").pack(
                         side=tk.RIGHT)
            search_row = tk.Frame(left, bg=theme["bg"])
            search_row.pack(fill=tk.X, pady=(2, 2))
            tk.Label(search_row, text="检索", bg=theme["bg"], fg=theme["muted"],
                     font=("Microsoft YaHei UI", 8, "bold")).pack(side=tk.LEFT)
            search_entry = tk.Entry(
                search_row, textvariable=lib_text_vars[nature],
                font=("Microsoft YaHei UI", 8), relief=tk.FLAT,
                highlightthickness=1, highlightbackground=theme["border"])
            search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True,
                              padx=(6, 4), ipady=1)
            tk.Button(search_row, text="清空",
                      command=lambda: lib_text_vars[nature].set(""),
                      bg=theme["card"], fg=theme["muted"], relief=tk.FLAT,
                      padx=6, pady=1, cursor="hand2",
                      font=("Microsoft YaHei UI", 8),
                      activebackground=theme["secondary_active"]).pack(side=tk.LEFT)
            left_holder = tk.Frame(left, bg=theme["bg"])
            left_holder.pack(fill=tk.BOTH, expand=True)
            lib_box = tk.Listbox(left_holder, selectmode=tk.EXTENDED, height=6,
                                 font=("Microsoft YaHei UI", 8), activestyle="none",
                                 exportselection=False, bg=theme["card"],
                                 fg=theme["text"], highlightthickness=1,
                                 highlightbackground=theme["border"])
            lib_bar = tk.Scrollbar(left_holder, orient=tk.VERTICAL,
                                   command=lib_box.yview)
            lib_box.configure(yscrollcommand=lib_bar.set)
            lib_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            lib_bar.pack(side=tk.RIGHT, fill=tk.Y)
            lib_boxes[nature] = lib_box
            # 输入即重绘：trace_add 在用户每次键入时重建 Listbox，保证
            # lib_visible 与显示行严格一一对应（不能按旧索引取选中项）。
            # 必须在 lib_boxes 就绪后注册，避免构造期回调拿不到控件。
            lib_text_vars[nature].trace_add(
                "write", lambda *_args, n=nature: _render_lib(n))
            left_ctrl = tk.Frame(left, bg=theme["bg"])
            left_ctrl.pack(fill=tk.X, pady=(3, 0))
            tk.Button(left_ctrl, text="加入选中 →",
                      command=lambda: _add_library_selected(nature),
                      bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
                      padx=8, pady=2, cursor="hand2",
                      font=("Microsoft YaHei UI", 8),
                      activebackground=theme["secondary_active"]).pack(side=tk.LEFT)
            tk.Button(left_ctrl, text="自动推荐缺口",
                      command=lambda: _auto_recommend(nature),
                      bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
                      padx=8, pady=2, cursor="hand2",
                      font=("Microsoft YaHei UI", 8),
                      activebackground=theme["secondary_active"]).pack(
                          side=tk.LEFT, padx=(6, 0))
            # MUP 的 CaseFilter 实际判定的是「计算域中心点是否在 footprint
            # 内」，不是绘图框/外包框相交；文案跟随 MUP 的「定义半径内」。
            tk.Checkbutton(left_ctrl, text="只显示定义半径内可用的数据",
                           variable=lib_filter_vars[nature],
                           command=lambda: _render_lib(nature),
                           bg=theme["bg"], fg=theme["muted"], selectcolor=theme["card"],
                           activebackground=theme["bg"], activeforeground=theme["text"],
                           font=("Microsoft YaHei UI", 8),
                           highlightthickness=0).pack(side=tk.LEFT, padx=(8, 0))

            right = tk.Frame(body, bg=theme["bg"])
            right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            tk.Label(right, text="挂载顺序（上=先；第 1 层不叠加）", bg=theme["bg"],
                     fg=theme["muted"], font=("Microsoft YaHei UI", 8),
                     anchor="w").pack(fill=tk.X)
            right_holder = tk.Frame(right, bg=theme["bg"])
            right_holder.pack(fill=tk.BOTH, expand=True)
            plan_box = tk.Listbox(right_holder, selectmode=tk.EXTENDED, height=6,
                                  font=("Microsoft YaHei UI", 8), activestyle="none",
                                  exportselection=False, bg=theme["card"],
                                  fg=theme["text"], highlightthickness=1,
                                  highlightbackground=theme["border"])
            plan_bar = tk.Scrollbar(right_holder, orient=tk.VERTICAL,
                                    command=plan_box.yview)
            plan_box.configure(yscrollcommand=plan_bar.set)
            plan_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            plan_bar.pack(side=tk.RIGHT, fill=tk.Y)
            plan_boxes[nature] = plan_box
            right_ctrl = tk.Frame(right, bg=theme["bg"])
            right_ctrl.pack(fill=tk.X, pady=(3, 0))

            def _selected_plan_index():
                picked = plan_box.curselection()
                return int(picked[0]) if picked else -1

            def _move(delta):
                index = _selected_plan_index()
                if index < 0:
                    notes_var.set("请先在右侧选中要调整的层。")
                    return
                plan_state[nature][:] = mep.move_layer(
                    plan_state[nature], index, delta)
                _render_plan(nature)
                if 0 <= index + delta < len(plan_state[nature]):
                    plan_box.selection_set(index + delta)

            def _remove():
                indices = sorted((int(i) for i in plan_box.curselection()), reverse=True)
                if not indices:
                    notes_var.set("请先在右侧选中要移除的层。")
                    return
                for index in indices:
                    plan_state[nature][:] = mep.remove_layer(plan_state[nature], index)
                _render_plan(nature)

            def _clear():
                plan_state[nature][:] = []
                _render_plan(nature)

            for text, command in (("↑ 上移", lambda: _move(-1)),
                                  ("↓ 下移", lambda: _move(1)),
                                  ("移除", _remove),
                                  ("清空", _clear)):
                tk.Button(right_ctrl, text=text, command=command,
                          bg=theme["card"], fg=theme["muted"], relief=tk.FLAT,
                          padx=8, pady=2, cursor="hand2",
                          font=("Microsoft YaHei UI", 8),
                          activebackground=theme["secondary_active"]).pack(
                              side=tk.LEFT, padx=(0, 5))
            tk.Button(right_ctrl, text="添加本地文件…",
                      command=lambda: _add_local_files(nature),
                      bg=theme["card"], fg=theme["muted"], relief=tk.FLAT,
                      padx=8, pady=2, cursor="hand2",
                      font=("Microsoft YaHei UI", 8),
                      activebackground=theme["secondary_active"]).pack(side=tk.LEFT)
            return group

        def _refresh_local_bounds_async(nature):
            """本地 tif 边界解析要读 tif 头/整文件，放后台线程；完成后刷新覆盖结论。"""
            targets = [layer for layer in plan_state[nature]
                       if layer.get("kind") == "local"
                       and "bounds_wgs84" not in layer]
            if not targets:
                return

            def _work():
                results = []
                for layer in targets:
                    try:
                        bounds = mep.local_raster_bounds(layer.get("path"), plan_epsg)
                    except Exception:  # noqa: BLE001
                        bounds = None
                    results.append((layer, bounds))

                def _apply():
                    for layer, bounds in results:
                        layer["bounds_wgs84"] = bounds
                    _render_plan(nature)

                try:
                    self.root.after(0, _apply)
                except Exception:  # noqa: BLE001 —— 窗口已关就放弃回填
                    pass

            threading.Thread(target=_work, daemon=True).start()

        def _initial_layers(nature):
            """初始挂载计划：已保存层 > 旧键兼容 > 项目本地文件自动预填。

            kind=local 的层在展示前校验文件存在/可读：旧文件夹（或换机/改名后）
            留下的路径直接丢弃并计数，不静默保留；库内层保留（存在性由库校验）。
            """
            saved_key = "terrainLayers" if nature == "terrain" else "roughnessLayers"
            layers = mep.dedupe_layers(params.get(saved_key) or [])
            if layers:
                kept = []
                for layer in layers:
                    if layer.get("kind") == "local" \
                            and not self._local_layer_usable(layer.get("path")):
                        ignored_layers[nature].append(
                            str(layer.get("path") or "").strip())
                        continue
                    kept.append(layer)
                return kept
            local_paths_ = []
            legacy = []
            if nature == "terrain":
                local_paths_ = [str(p) for p in (params.get("terrainFiles") or [])
                                if str(p or "").strip()]
                if not local_paths_:
                    local_paths_ = [str(p) for p in
                                    (summary.get("terrain_candidates") or [])
                                    if str(p or "").strip()]
                if not local_paths_:
                    single = str(summary.get("terrain_file") or "").strip()
                    if single:
                        local_paths_ = [single]
                legacy = list(params.get("terrainSelections") or [])
            else:
                local_paths_ = [str(p) for p in
                                (summary.get("roughness_raster_files") or [])
                                if str(p or "").strip()]
                legacy = list(params.get("roughnessSelections") or [])
            plan = [mep.normalize_layer({"kind": "local", "path": path})
                    for path in local_paths_]
            plan += [mep.normalize_layer(item) for item in legacy]
            return [layer for layer in plan if layer]

        for nature, title, hint in (
                ("terrain", "地形（Nature=1）",
                 "项目本地地形自动排最前（项目实测）；库内分幅只补计算域缺口。"
                 "左栏选分幅 →「加入选中」；右侧 ↑/↓ 调顺序。"),
                ("roughness", "粗糙度（Nature=2）",
                 "项目「03-WT输入/粗糙度」里的 tif 自动排最前；本地层优先，"
                 "库内源只做补充。没有本地层时留空 = 走库内默认源。"),
        ):
            plan_state[nature] = _initial_layers(nature)
            group = _make_group(library, nature, title, hint)
            if first_group["frame"] is None:
                first_group["frame"] = group
            _render_plan(nature)
            _refresh_local_bounds_async(nature)

        # ② 组头显式说明被丢弃的失效本地层（owner 已剔除；这里给最终人话结论）
        dropped_all = []
        for nature in ("terrain", "roughness"):
            dropped_all.extend(ignored_layers.get(nature) or [])
        notice = self._project_layer_notice_text(dropped_all) \
            or str(getattr(self, "_project_layer_notice", "") or "").strip()
        _set_layer_notice(notice)
        if notice:
            notes_var.set(notice)

        def _scan_lib_rows(nature, entries):
            _scan_rows(nature, entries)

        # ── vault 未入库文件（第三个列表）：可在这里登记到资料库 ──
        # 与上面两个「资料库条目」多选列表**分开**：这里只列 kind=="vault"
        # 的文件（vault 里已有、GeoData 目录没登记），登记动作由按钮驱动。
        vault_row = tk.Frame(library, bg=theme["bg"])
        vault_row.pack(fill=tk.X, pady=(8, 0))
        vault_left = tk.Frame(vault_row, bg=theme["bg"])
        vault_left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tk.Label(vault_left, text="vault 未入库文件（地形/粗糙度）",
                 bg=theme["bg"], fg=theme["text"],
                 font=("Microsoft YaHei UI", 9, "bold"), anchor="w").pack(fill=tk.X)
        tk.Label(vault_left,
                 text="vault 里已有、但资料库目录还没登记的文件；"
                      "可在这里登记（写当前目标库的登记行；主库需授权确认；"
                      "原文件不复制、不删除）",
                 bg=theme["bg"], fg=theme["muted"], font=("Microsoft YaHei UI", 8),
                 anchor="w").pack(fill=tk.X)
        vault_holder = tk.Frame(vault_left, bg=theme["bg"])
        vault_holder.pack(fill=tk.BOTH, expand=True)
        vault_box = tk.Listbox(vault_holder, selectmode=tk.EXTENDED, height=5,
                               font=("Microsoft YaHei UI", 8), activestyle="none",
                               exportselection=False, bg=theme["card"],
                               fg=theme["text"], highlightthickness=1,
                               highlightbackground=theme["border"])
        vault_bar = tk.Scrollbar(vault_holder, orient=tk.VERTICAL,
                                  command=vault_box.yview)
        vault_box.configure(yscrollcommand=vault_bar.set)
        vault_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vault_bar.pack(side=tk.RIGHT, fill=tk.Y)
        # vault_state["rows"] 与列表行一一对应（登记时按行号取路径/类别）。
        vault_state = {"rows": []}
        vault_note_var = tk.StringVar(value=REGISTER_VAULT_NOTE)
        tk.Label(vault_left, textvariable=vault_note_var, bg=theme["bg"],
                 fg=theme["muted"], font=("Microsoft YaHei UI", 8), anchor="w",
                 justify="left", wraplength=520).pack(fill=tk.X, pady=(3, 0))

        register_ctrl = tk.Frame(vault_row, bg=theme["bg"])
        register_ctrl.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0))
        try:
            import mup_input_contract as _mic
            _crs_reader = _mic.read_geotiff_crs
        except Exception:  # noqa: BLE001 —— 读不到投影就按默认 EPSG 走
            _crs_reader = None
        epsg_var = tk.StringVar(
            value=str(_project_target_epsg(summary, _crs_reader)))
        tk.Label(register_ctrl, text="登记 EPSG", bg=theme["bg"], fg=theme["muted"],
                 font=("Microsoft YaHei UI", 8, "bold"), anchor="w").pack(fill=tk.X)
        tk.Entry(register_ctrl, textvariable=epsg_var, width=12,
                 font=("Microsoft YaHei UI", 8), relief=tk.FLAT, highlightthickness=1,
                 highlightbackground=theme["border"]).pack(fill=tk.X, pady=(2, 6))
        register_status = tk.StringVar(value="")
        tk.Label(register_ctrl, textvariable=register_status, bg=theme["bg"],
                 fg=theme["muted"], font=("Microsoft YaHei UI", 8), anchor="w",
                 justify="left", wraplength=220).pack(fill=tk.X, pady=(0, 4))

        def _refresh_vault_rows(terrain_entries, roughness_entries):
            """扫描结果 → 「vault 未入库文件」列表（与资料库条目列表分开）。"""
            rows = _vault_rows_for_scan(terrain_entries, roughness_entries)
            vault_state["rows"] = rows
            vault_box.delete(0, tk.END)
            for row in rows:
                vault_box.insert(tk.END, row["label"])
            vault_note_var.set(REGISTER_VAULT_NOTE)
            return rows

        def _on_vault_select(_event=None):
            """选中 vault 未入库文件 → 下方显示该条目的提示语（notes）。"""
            rows = vault_state.get("rows") or []
            indices = [int(i) for i in vault_box.curselection()]
            notes = [str(rows[i].get("note") or "") for i in indices
                     if 0 <= i < len(rows)]
            vault_note_var.set("；".join(notes) if notes else REGISTER_VAULT_NOTE)

        vault_box.bind("<<ListboxSelect>>", _on_vault_select)

        def _scan_library(extra_titles=None):
            """扫描资料库（后台线程）。

            extra_titles = {"terrain": [标题...], "roughness": [标题...]}：
            「一键登记」成功后重新扫描时用它把刚登记的条目勾回对应列表。
            """
            db_name = str(self.wizard_db_var.get() or "").strip()
            if not db_name:
                self._datalayer_dlg("showinfo", "资料库扫描",
                                    "请先在第 2 步选择目标库。")
                return
            root = str(vault_var.get() or "").strip() or None
            ftp_note = ""
            if root and wwd.is_ftp_vault(root):
                ftp_note = ("；当前 vault 是 FTP 扁平根：未入库文件列表暂不扫描"
                            "（拍平名无法唯一反解），全链写入的文件由写者自行登记")
            # 扫描 = DB 查询 + vault 目录遍历，耗时不可控：放后台线程，界面不卡。
            scan_button.config(state=tk.DISABLED, text="扫描中…")
            notes_var.set("正在扫描资料库（后台线程，界面不卡）…")

            def _work():
                try:
                    import mup_environment_library as mel
                    terrain_entries = mel.scan(db_name, mel.NATURE_TERRAIN,
                                               vault_root=root)
                    roughness_entries = mel.scan(db_name, mel.NATURE_ROUGHNESS,
                                                 vault_root=root)
                    payload = {"ok": True, "terrain": terrain_entries,
                               "roughness": roughness_entries}
                except Exception as exc:  # noqa: BLE001
                    payload = {"ok": False, "error": exc}

                def _apply():
                    try:
                        scan_button.config(state=tk.NORMAL, text="🔎 扫描资料库")
                        if not payload.get("ok"):
                            # 只显示一行原因（脱敏+截断），完整信息仍在弹窗里；
                            # 之前只写「资料库扫描失败。」，用户看不出是连不上库、
                            # vault 路径不对还是没权限。
                            detail = _redact_credentials(payload.get("error"))
                            notes_var.set("资料库扫描失败：{}".format(
                                detail or "未知原因"))
                            self._datalayer_dlg(
                                "showerror", "资料库扫描失败",
                                _redact_credentials(payload.get("error")))
                            return
                        terrain_entries = payload.get("terrain") or []
                        roughness_entries = payload.get("roughness") or []
                        for key, entries in (("terrain", terrain_entries),
                                             ("roughness", roughness_entries)):
                            _scan_rows(key, entries)
                            wanted = {str(title).lower() for title in
                                      (extra_titles or {}).get(key) or []}
                            if not wanted:
                                continue
                            box = lib_boxes[key]
                            for index, row in enumerate(lib_visible.get(key) or []):
                                if str(row.get("title") or "").lower() in wanted:
                                    box.selection_set(index)
                        _refresh_vault_rows(terrain_entries, roughness_entries)
                        notes_var.set(_library_scan_notes(
                            terrain_entries, roughness_entries) + ftp_note)
                    except Exception as exc:  # noqa: BLE001
                        notes_var.set("资料库扫描结果回填失败。")
                        self._datalayer_dlg("showerror", "资料库扫描失败",
                                            _redact_credentials(exc))

                try:
                    self.root.after(0, _apply)
                except Exception:  # noqa: BLE001 —— 窗口已关就放弃回填
                    pass

            threading.Thread(target=_work, daemon=True).start()

        scan_button = tk.Button(scan_row, text="🔎 扫描资料库", command=_scan_library,
                                bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
                                padx=10, pady=2, cursor="hand2",
                                font=("Microsoft YaHei UI", 8),
                                activebackground=theme["secondary_active"])
        scan_button.pack(side=tk.LEFT, padx=(8, 0))
        tk.Button(scan_row, text="清空左侧勾选",
                  command=lambda: [lib_boxes["terrain"].selection_clear(0, tk.END),
                                   lib_boxes["roughness"].selection_clear(0, tk.END)],
                  bg=theme["card"], fg=theme["muted"], relief=tk.FLAT,
                  padx=8, pady=2, cursor="hand2",
                  font=("Microsoft YaHei UI", 8),
                  activebackground=theme["secondary_active"]).pack(side=tk.LEFT, padx=(6, 0))

        # ── 一键登记：把 vault 未入库文件登记进资料库（当前目标库）──────────
        # 写者走 --adopt-vault-file（采用模式）：只写 Files + GeoData 两行，
        # vault 原文件不复制、不删除。主库须先勾选「允许写入主库」并逐次确认，
        # 且扫描的 vault 必须与主库配对（_register_vault_pairing_problem）。
        def _register_vault_selected():
            """把「vault 未入库文件」里选中的文件登记到当前目标库。"""
            db_name = str(self.wizard_db_var.get() or "").strip()
            if not db_name:
                self._datalayer_dlg(
                    "showinfo", "登记到资料库",
                    "请先在第 2 步选择目标库（副本库，或授权后的主库）。")
                return
            prod_target = self._wizard_db_is_prod(db_name)
            allow_prod = bool(self.wizard_prod_var.get()) \
                if hasattr(self, "wizard_prod_var") else False
            if not _register_db_allowed(db_name, allow_prod=allow_prod):
                if prod_target:
                    self._datalayer_dlg(
                        "showinfo", "登记到资料库",
                        "目标库 {} 是 MUP 主库（生产库）：请先在第 2 步勾选"
                        "「允许写入主库」，登记前还会要求输入库名确认。"
                        .format(db_name))
                else:
                    self._datalayer_dlg(
                        "showerror", "登记到资料库",
                        "目标库不在允许列表：副本库库名须以 _verify / _test / "
                        "_sandbox 结尾；主库须勾选「允许写入主库」。"
                        "当前目标库：{}".format(db_name))
                return
            vault_root = str(vault_var.get() or "").strip()
            if not vault_root:
                self._datalayer_dlg(
                    "showinfo", "登记到资料库",
                    "请先在上方填写 vault 根目录（扫描资料库用的那个 vault 根）。")
                return
            rows_all = vault_state.get("rows") or []
            indices = [int(i) for i in vault_box.curselection()]
            rows = [rows_all[i] for i in indices if 0 <= i < len(rows_all)]
            if not rows:
                self._datalayer_dlg(
                    "showinfo", "登记到资料库",
                    "请先扫描资料库，并在「vault 未入库文件」列表里选中要登记的文件。")
                return
            # EPSG 非法不得静默回落：非空且解析不出来的输入一定是用户笔误，
            # 悄悄换成 4531 会让「登记进去的投影」与用户以为的不一致。留空才用默认。
            epsg_text = str(epsg_var.get() or "").strip()
            if epsg_text:
                try:
                    epsg = int(epsg_text)
                except (TypeError, ValueError):
                    self._datalayer_dlg(
                        "showerror", "登记到资料库",
                        "登记 EPSG 必须是整数（当前输入：{}）；"
                        "留空则使用默认 {}。".format(epsg_text, DEFAULT_REGISTER_EPSG))
                    return
            else:
                epsg = DEFAULT_REGISTER_EPSG
            if prod_target:
                # 主库登记必须扫的是 MUP 实际读的那个 vault；副本 vault 的登记行
                # 在主库站点里会变成「文件不存在」。
                problem = self._register_vault_pairing_problem(
                    db_name, vault_root, work_dir)
                if problem:
                    self._datalayer_dlg(
                        "showerror", "登记到资料库",
                        "主库登记的 vault 不匹配：\n{}".format(problem))
                    return
                if not self._wizard_confirm_prod_write(
                        db_name,
                        detail="本次会把选中的 vault 文件登记行写入主库 "
                               "Files + GeoData 两行；原文件不复制、不删除。"
                               "单个文件登记失败只回滚该文件本次写入的库行。"):
                    return
            if not self._datalayer_dlg(
                    "askyesno", "登记到资料库",
                    _register_confirm_message(rows, db_name, vault_root, epsg,
                                              allow_prod=allow_prod)):
                return

            register_button.config(state=tk.DISABLED, text="登记中…")
            register_status.set("正在登记 0/{} …".format(len(rows)))

            def _work():
                def _progress(done, total, row, record):
                    def _apply():
                        try:
                            register_status.set(
                                "已处理 {}/{}（{} {}）".format(
                                    done, total,
                                    "成功" if record.get("ok") else "失败",
                                    row.get("file_name") or ""))
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        self.root.after(0, _apply)
                    except Exception:  # noqa: BLE001 —— 窗口已关就放弃回填
                        pass

                results = _register_vault_files(
                    rows, db_name, vault_root, epsg, on_progress=_progress,
                    allow_prod=allow_prod)
                summary = _summarize_register_results(results)

                def _apply():
                    try:
                        register_button.config(state=tk.NORMAL,
                                               text="➕ 登记选中到资料库")
                    except Exception:  # noqa: BLE001
                        pass
                    warn_items = summary.get("ok_warn") or []
                    warn_count = len(warn_items)
                    status_text = "登记完成：成功 {} 个，失败 {} 个".format(
                        summary["ok_count"], summary["fail_count"])
                    if warn_count:
                        status_text += "（其中 {} 个有告警）".format(warn_count)
                    register_status.set(status_text)
                    head = "共 {} 个，成功 {} 个，失败 {} 个。".format(
                        summary["total"], summary["ok_count"], summary["fail_count"])
                    if warn_count:
                        head += "成功中有 {} 个带告警（见下方）。".format(warn_count)
                    lines = [head]
                    for item in summary["ok"]:
                        lines.append("  ✓ [{}] {}".format(
                            REGISTER_CATEGORY_LABEL.get(item["category"],
                                                        item["category"]),
                            item["name"] or item["title"]))
                    for item in warn_items:
                        lines.append("  ⚠ [{}] {}（成功，有告警）".format(
                            REGISTER_CATEGORY_LABEL.get(item["category"],
                                                        item["category"]),
                            item["name"] or item["title"]))
                        lines.extend(_register_warning_lines(item.get("warnings")))
                    for item in summary["failed"]:
                        lines.append("  ✗ [{}] {}（{}：{}）".format(
                            REGISTER_CATEGORY_LABEL.get(item["category"],
                                                        item["category"]),
                            item["name"] or item["title"],
                            item["code"] or "-", item["message"] or "无说明"))
                        lines.extend(_register_warning_lines(item.get("warnings")))
                    self._datalayer_dlg(
                        "showerror" if (summary["failed"]
                                        and not (summary["ok"] or warn_items))
                        else "showinfo",
                        "登记到资料库", "\n".join(lines))
                    # 重新扫描，并把刚登记成功的条目（含带告警的）按标题勾回对应列表。
                    extra = {}
                    for item in list(summary["ok"]) + list(warn_items):
                        extra.setdefault(item["category"], []).append(
                            item["title"] or item["name"])
                    _scan_library(extra_titles=extra)

                try:
                    self.root.after(0, _apply)
                except Exception:  # noqa: BLE001 —— 窗口已关就放弃回填
                    pass

            threading.Thread(target=_work, daemon=True).start()

        register_button = tk.Button(
            register_ctrl, text="➕ 登记选中到资料库",
            command=_register_vault_selected,
            bg=theme["primary"], fg="#ffffff", relief=tk.FLAT,
            padx=10, pady=4, cursor="hand2",
            font=("Microsoft YaHei UI", 8, "bold"),
            activebackground=theme["primary_hover"])
        register_button.pack(fill=tk.X, pady=(0, 4))

        # ── ③ 解析 ──
        parsed = _section("③ 解析：将写入工作簿的关键值")
        # 目标 EPSG 的判定口径与写者一致：人工覆盖 > tif GeoKeys > 默认 4531。
        epsg_override = str(params.get("targetEpsg") or "").strip()
        if epsg_override.isdigit() and int(epsg_override) > 0:
            resolved_epsg = int(epsg_override)
            epsg_source = "（人工指定）"
        else:
            resolved_epsg = _project_target_epsg(summary, _crs_reader)
            epsg_source = ("（tif GeoKeys）"
                           if str(summary.get("terrain_epsg") or "").strip().isdigit()
                           else "（默认 {}）".format(DEFAULT_REGISTER_EPSG))
        terrain_name_override = str(params.get("terrainName") or "").strip()
        resolved_terrain_name = terrain_name_override or str(
            summary.get("terrain_name") or "").strip()
        _kv(parsed, "工程名", summary.get("project_name") or project_name)
        _kv(parsed, "站点名", site_name)
        _kv(parsed, "工况", "WT")
        _kv(parsed, "中心 X / Y", "{} / {}".format(
            summary.get("utm_x") or "?", summary.get("utm_y") or "?"))
        _kv(parsed, "内圆半径 R", summary.get("domain_radius_r") or "?")
        _kv(parsed, "外圆半径", summary.get("domain_outer_radius") or "—")
        _kv(parsed, "绘图角点 NW / SE", "({}, {}) / ({}, {})".format(
            summary.get("domain_nw_x") or "?", summary.get("domain_nw_y") or "?",
            summary.get("domain_se_x") or "?", summary.get("domain_se_y") or "?"))
        _kv(parsed, "地形名称", "{}（人工指定）".format(resolved_terrain_name)
            if terrain_name_override else (resolved_terrain_name or "—"))
        _kv(parsed, "目标 EPSG", "EPSG:{}{}".format(resolved_epsg, epsg_source))
        _kv(parsed, "机型 / Cp 版本", "{} / {}".format(
            summary.get("turbine_type") or "—", summary.get("cp_version") or "—"))
        _kv(parsed, "粗糙度源", str(params.get("roughnessSource") or "ESA10m_2020（默认）"))
        _kv(parsed, "粗糙度索引", rough_index or "ESA2020.txt（默认）")
        _kv(parsed, "地形挂载计划", mep.plan_summary(plan_state["terrain"]))
        _kv(parsed, "粗糙度挂载计划", mep.plan_summary(plan_state["roughness"]))
        _kv(parsed, "CFD / 综合核数", "{} / {}".format(
            params.get("cfdThreads") or "4（默认）",
            params.get("synthesisParallelCore") or "1（默认）"))

        # ── ④ 输出 ──
        outputs = _section("④ 输出：本次构建的产物与目标")
        stamp = self._excel_chain_stamp()
        workbook = self._excel_chain_default_xlsx(work_dir, project_name, stamp)
        out_dir = str(self.wizard_out_var.get() or "").strip() or \
            self._excel_chain_default_out_dir(work_dir, stamp)
        vault_root = str(self.wizard_vault_var.get() or "").strip() or \
            self._excel_chain_default_vault(out_dir)
        target_db = str(self.wizard_db_var.get() or "").strip()
        target_is_main = bool(target_db) and self._wizard_db_is_prod(target_db)
        if target_is_main:
            vault_text = str(self.wizard_vault_var.get() or "").strip() or \
                "未填写（启动时按 MUP_PROD_VAULT_ROOT/内容启发式解析；必须是本地/共享）"
        else:
            vault_text = vault_root
        if bool(self.wizard_dry_run_var.get()):
            dry_run = "是（不写库）"
        elif target_is_main:
            dry_run = "否（写入主库）"
        else:
            dry_run = "否（写入副本库）"
        skip_syn = "是（本次不建综合）" if bool(self.wizard_skip_synthesis_var.get()) else "否"
        _kv(outputs, "工作簿", workbook)
        _kv(outputs, "产物目录", out_dir)
        _kv(outputs, "目标 vault", vault_text)
        _kv(outputs, "目标库", target_db or "未填写（第 2 步）")
        _kv(outputs, "试运行 / 跳过综合", "{} / {}".format(dry_run, skip_syn))

        # ── ⑤ 可修改参数 ──
        # 输入框直接填「本次有效值」（params > 解析值 > MUP/写者默认），不再用空框 +
        # 右侧 hint 暗示默认：用户要求默认值/解析值一眼可见；清空才回到自动口径。
        editable = _section(
            "⑤ 可修改参数（保存后写入 project.params.json）",
            "已填入本次有效值；可直接修改；清空 = 回到解析值/默认值。CFD 计算核数写入 "
            "CFD 参数 DAS_NumberThreads；综合并行核数写入 synthesis 的 parallel-core；"
            "地形名称/EPSG/机型/Cp 版本用于覆盖解析结果（文件名或 tif 投影不符合约定时）。")
        # 预览⑤ 的 EPSG 取「解析值」而不是已保存的人工覆盖：helper 自己按
        # params > 解析值 > 默认 的顺序填值，已保存覆盖由它给出「清空回到…」提示。
        parsed_epsg = _project_target_epsg(summary, _crs_reader)
        parsed_epsg_source = (
            "tif GeoKeys"
            if str(summary.get("terrain_epsg") or "").strip().isdigit()
            else "默认 {}".format(DEFAULT_REGISTER_EPSG))
        resolved = wwd.preview_param_defaults(
            summary, params, epsg=parsed_epsg, epsg_source=parsed_epsg_source)
        # 未编辑时与「本次解析值/默认值」对比用：预填值不落 project.params.json，
        # 否则会把解析结果冻结成人工覆盖（换 tif 后 EPSG/机型不跟随；粗糙度 source
        # 被冻结还会压住本地的粗糙度栅格层）。
        baseline = wwd.preview_param_defaults(
            summary, {}, epsg=parsed_epsg, epsg_source=parsed_epsg_source)
        labels = {
            "cfdThreads": "CFD 计算核数",
            "synthesisParallelCore": "综合并行核数",
            "roughnessSource": "粗糙度源（库内显示名）",
            "roughnessIndexFile": "粗糙度索引文件",
            "mappingStep": "绘图步长（米）",
            "terrainName": "地形名称",
            "targetEpsg": "目标 EPSG",
            "turbineType": "机型名称",
            "cpVersion": "Cp 版本名",
        }
        defaults = {
            key: (label, resolved[key]["value"], resolved[key]["hint"])
            for key, label in labels.items()
        }
        entries = {}
        for key, spec in defaults.items():
            label, default, hint = spec
            row = tk.Frame(editable, bg=theme["bg"])
            row.pack(fill=tk.X, pady=2)
            tk.Label(row, text=label, width=22, anchor="w", bg=theme["bg"],
                     fg=theme["text"], font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
            var = tk.StringVar(value=default)
            entry = tk.Entry(row, textvariable=var, width=28,
                             font=("Microsoft YaHei UI", 9), relief=tk.FLAT,
                             highlightthickness=1, highlightbackground=theme["border"])
            entry.pack(side=tk.LEFT, padx=(6, 8), ipady=2)
            tk.Label(row, text=hint, bg=theme["bg"],
                     fg=theme["muted"], font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)
            entries[key] = var

        # 详细设置入口：CFD 风向/稳定度/建模区域、综合标准版式与 Wohler、极风参照对象。
        # 独立弹窗（Notebook 三页）而不是继续往本页堆字段：预览页已有四段材料摘要，
        # 再塞 30 个输入框会把「保存」按钮挤出屏幕。
        def _advanced_summary():
            advanced = dict(getattr(self, "project_params", {}) or {})
            directions = str(advanced.get("cfdDirections") or "").strip()
            direction_text = "{} 个风向".format(len(
                [item for item in directions.replace("，", ",").split(",") if item.strip()])) \
                if directions else "按参考塔实测/默认 16 风向"
            layout = "3 Nomapping + 1 Mapping" \
                if str(advanced.get("synthesisLayoutStandard") or "true").lower() \
                not in ("false", "0", "no", "否") else "单张首种子"
            extreme_ref = str(advanced.get("synthesisExtremeWindReference") or "").strip()
            extreme_speed = str(advanced.get("synthesisExtremeWindSpeed") or "").strip()
            extreme_text = "{} / {} m/s".format(extreme_ref or "未选参照", extreme_speed or "未填风速") \
                if (extreme_ref or extreme_speed) else "未设置"
            return "CFD：{}；稳定度 {}；综合：{}；Wohler {}；极风：{}".format(
                direction_text,
                str(advanced.get("cfdStability") or "2（中性）"),
                layout,
                str(advanced.get("synthesisWohlerList") or "1,4,10"),
                extreme_text)

        advanced_hint_var = tk.StringVar(value=_advanced_summary())

        def _refresh_advanced_hint():
            advanced_hint_var.set(_advanced_summary())

        advanced_row = tk.Frame(editable, bg=theme["bg"])
        advanced_row.pack(fill=tk.X, pady=(8, 2))
        tk.Button(
            advanced_row, text="详细设置：CFD / 综合 / 极风…",
            command=lambda: self._wizard_open_advanced_settings(
                work_dir, summary, dict(getattr(self, "project_params", {}) or {}),
                _refresh_advanced_hint),
            bg=theme["card"], fg=theme["text"], relief=tk.FLAT, padx=12, pady=4,
            cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"]).pack(side=tk.LEFT)
        tk.Label(advanced_row, textvariable=advanced_hint_var, bg=theme["bg"],
                 fg=theme["muted"], font=("Microsoft YaHei UI", 8),
                 anchor="w", justify="left").pack(side=tk.LEFT, padx=(10, 0), fill=tk.X,
                                                 expand=True)

        actions = tk.Frame(dialog, bg=theme["bg"], padx=16, pady=10)
        actions.pack(fill=tk.X)

        def _save_and_close():
            current = dict(getattr(self, "project_params", {}) or {})
            initial_values = {key: defaults[key][1] for key in defaults}
            baseline_values = {key: baseline[key]["value"] for key in defaults}
            current = wwd.merge_param_values(
                current, wwd.preview_override_values(
                    {key: entries[key].get() for key in defaults},
                    initial_values, baseline_values))
            for key, label in (("cfdThreads", "CFD 计算核数"),
                               ("synthesisParallelCore", "综合并行核数")):
                value = str(current.get(key) or "").strip()
                if value:
                    try:
                        number = int(value)
                    except ValueError:
                        number = 0
                    if number <= 0:
                        self._datalayer_dlg("showerror", "项目参数预览",
                                            "{}必须是正整数：{}".format(label, value))
                        return
            step = str(current.get("mappingStep") or "").strip()
            if step:
                try:
                    step_value = float(step)
                except ValueError:
                    step_value = 0.0
                if step_value <= 0:
                    self._datalayer_dlg("showerror", "项目参数预览",
                                        "绘图步长必须是正数：{}".format(step))
                    return
            epsg_text = str(current.get("targetEpsg") or "").strip()
            if epsg_text:
                try:
                    epsg_ok = int(epsg_text) > 0
                except ValueError:
                    epsg_ok = False
                if not epsg_ok:
                    self._datalayer_dlg("showerror", "项目参数预览",
                                        "目标 EPSG 必须是正整数：{}".format(epsg_text))
                    return
            # 挂载计划：右侧列表顺序即挂载顺序（本地层在前，库内分幅补充在后）。
            # 资料库条目在保存前逐条 resolve；本地 tif 只做路径存在性提示，不拦保存
            # （离线/换机场景仍允许把计划带走）。
            plan_layers = {
                nature: mep.dedupe_layers(plan_state[nature])
                for nature in ("terrain", "roughness")
            }
            picked = {
                nature: [layer["selector"] for layer in plan_layers[nature]
                         if layer.get("kind") == "library"]
                for nature in ("terrain", "roughness")
            }
            missing_local = [
                layer.get("path") for nature in ("terrain", "roughness")
                for layer in plan_layers[nature]
                if layer.get("kind") == "local"
                and not os.path.isfile(str(layer.get("path") or ""))
            ]
            if missing_local and not self._datalayer_dlg(
                    "askyesno", "项目参数预览",
                    "以下本地文件当前不存在，仍要保存计划吗？\n{}".format(
                        "\n".join(str(path) for path in missing_local[:8]))):
                return
            # 保存前校验资料库选择：库可达时逐条 resolve（找不到就拦住不让存），
            # 库不可达（DB_GUARD）只提示，允许保存（离线场景）。
            db_name = str(self.wizard_db_var.get() or "").strip()
            if db_name and (picked["terrain"] or picked["roughness"]):
                save_button.config(state=tk.DISABLED, text="校验中…")

                def _work():
                    import mup_environment_library as mel
                    import mup_weather_import as mw

                    def resolve(kind, selector):
                        nature = (mel.NATURE_ROUGHNESS if kind == "roughness"
                                  else mel.NATURE_TERRAIN)
                        return mel.resolve_entry(db_name, selector, nature)

                    errors, warnings = _validate_selection_rows(
                        picked, resolve, db_guard_code=mw.ImportCode.DB_GUARD)

                    def _apply():
                        try:
                            save_button.config(state=tk.NORMAL,
                                               text="保存并用于构建")
                        except Exception:  # noqa: BLE001
                            pass
                        if errors:
                            self._datalayer_dlg("showerror", "资料库选择无效",
                                                "\n".join(errors))
                            return
                        if warnings:
                            self._datalayer_dlg("showinfo", "资料库不可达（已跳过校验）",
                                                "\n".join(warnings))
                        _write_params(current, plan_layers)

                    try:
                        self.root.after(0, _apply)
                    except Exception:  # noqa: BLE001 —— 窗口已关就放弃回填
                        pass

                threading.Thread(target=_work, daemon=True).start()
                return
            _write_params(current, plan_layers)

        def _write_params(current, plan_layers):
            """把挂载计划写进 project.params.json 并收口（保存按钮路径共用）。"""
            for nature, key in (("terrain", "terrainLayers"),
                                ("roughness", "roughnessLayers")):
                cleaned = []
                for layer in mep.dedupe_layers(plan_layers.get(nature) or []):
                    if layer.get("kind") == "local":
                        cleaned.append({"kind": "local",
                                        "path": layer.get("path") or "",
                                        "title": layer.get("title") or ""})
                    else:
                        cleaned.append({"kind": "library",
                                        "selector": layer.get("selector") or "",
                                        "title": layer.get("title") or ""})
                if cleaned:
                    current[key] = cleaned
                else:
                    current.pop(key, None)
            # 旧键迁移：计划已经是唯一真相，旧键继续留着会让 fill 看到两套选择。
            # 旧项目第一次保存时自动升级（读取端仍兼容旧键，见 _wizard_param_overrides）。
            for legacy_key in ("terrainSelections", "roughnessSelections",
                               "terrainFiles"):
                current.pop(legacy_key, None)
            vault_text = str(vault_var.get() or "").strip()
            if vault_text:
                current["libraryVaultRoot"] = vault_text
            else:
                current.pop("libraryVaultRoot", None)
            ok, message = wt_project_workdir_parser.save_project_params_to_work_dir(
                work_dir, current)
            if not ok:
                self._datalayer_dlg("showerror", "项目参数预览",
                                    "保存 project.params.json 失败：{}".format(message))
                return
            self.project_params = current
            # 计划已落盘：失效层提示完成使命（用户若明确选择“仍要保存”缺失文件，
            # 这里也不重复警告——那是他知情的决定）。
            self._project_layer_notice = ""
            self.wizard_project_summary_var.set(self._wizard_project_summary_text(work_dir))
            self._wizard_set_status("项目参数已保存，本次构建将使用这些值。", "info")
            dialog.destroy()

        save_button = tk.Button(actions, text="保存并用于构建", command=_save_and_close,
                                bg=theme["primary"], fg="#ffffff", relief=tk.FLAT,
                                padx=18, pady=5,
                                cursor="hand2", font=("Microsoft YaHei UI", 9, "bold"),
                                activebackground=theme["primary_hover"])
        save_button.pack(side=tk.RIGHT)
        tk.Button(actions, text="关闭", command=dialog.destroy,
                  bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=14, pady=5,
                  cursor="hand2", font=("Microsoft YaHei UI", 9),
                  activebackground=theme["secondary_active"]).pack(side=tk.RIGHT, padx=(0, 8))
        tk.Button(actions, text="恢复默认值",
                  command=lambda: [entries[key].set(defaults[key][1])
                                   for key in defaults],
                  bg=theme["card"], fg=theme["muted"], relief=tk.FLAT, padx=12, pady=5,
                  cursor="hand2", font=("Microsoft YaHei UI", 9),
                  activebackground=theme["secondary_active"]).pack(side=tk.LEFT)

        try:
            dialog.grab_set()
        except Exception:  # noqa: BLE001 —— 非模态也可用
            pass

    def _wizard_open_advanced_settings(self, work_dir, summary, params, on_saved=None):
        """详细设置弹窗：CFD / 综合 / 极风三页，保存进 project.params.json。

        输入框预填 MUP/写者默认值（DAS_* 快照与写者常量），`current` 里已有的人工值
        优先。保存仍只写非空值，清空 = 删除该覆盖、回到模板/写者默认。数值合法性只做
        界面级粗校验（挡明显手误），真正的枚举/键集合/业务判据仍归写者
        （mup_cfd_import / mup_synthesis_import）。
        """
        theme = self.theme
        summary = summary or {}
        current = dict(params or {})
        mast_entries = [item for item in (summary.get("masts") or [])
                        if str(item.get("mastName") or "").strip()]
        mast_names = [str(item.get("mastName") or "").strip() for item in mast_entries]
        # 写者/workbook 的参考塔是 CFT 表第一座；实测扇区必须与它同源同解析。
        reference_mast = mast_names[0] if mast_names else ""
        mast_data = {str(item.get("mastName") or "").strip(): item
                     for item in (summary.get("mast_data") or [])
                     if str(item.get("mastName") or "").strip()}
        reference_tim = str((mast_data.get(reference_mast) or {}).get("tim") or "").strip()
        reference_directions = None
        try:
            import mup_project_excel_fill as _fill
            if reference_tim:
                reference_directions = _fill.tim_sector_directions(reference_tim)
        except Exception:  # noqa: BLE001 —— 解析不到就回退到步长模式，不拦保存
            reference_directions = None
        direction_state = wwd.direction_defaults(
            current.get("cfdDirections") or "", reference_directions)

        dialog = tk.Toplevel(self.root)
        dialog.title("详细设置 — CFD / 综合 / 极风")
        dialog.transient(self.root)
        try:
            dialog.geometry("1000x660")
            dialog.minsize(860, 560)
        except Exception:  # noqa: BLE001
            pass

        notebook = ttk.Notebook(dialog)
        notebook.pack(fill=tk.BOTH, expand=True, padx=12, pady=(10, 0))
        entries: dict = {}

        def _tab(title):
            frame = tk.Frame(notebook, bg=theme["bg"])
            notebook.add(frame, text=title)
            return frame

        def _field(parent, key, label, kind, default, hint, choices=None,
                   readonly=False):
            row = tk.Frame(parent, bg=theme["bg"])
            row.pack(fill=tk.X, pady=2)
            tk.Label(row, text=label, width=26, anchor="w", bg=theme["bg"],
                     fg=theme["text"], font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
            value = str(current.get(key) or default or "").strip()
            var = tk.StringVar(value=value)
            if kind == "combo":
                widget = ttk.Combobox(row, textvariable=var, values=list(choices or []),
                                      width=25, font=("Microsoft YaHei UI", 9),
                                      state="readonly" if readonly else "normal")
            else:
                widget = tk.Entry(row, textvariable=var, width=27,
                                  font=("Microsoft YaHei UI", 9), relief=tk.FLAT,
                                  highlightthickness=1, highlightbackground=theme["border"])
            widget.pack(side=tk.LEFT, padx=(6, 8), ipady=2)
            tk.Label(row, text=hint, bg=theme["bg"], fg=theme["muted"],
                     font=("Microsoft YaHei UI", 8), anchor="w", justify="left",
                     wraplength=560).pack(side=tk.LEFT, fill=tk.X, expand=True)
            entries[key] = var

        # ── 数值枚举 → 带中文标签的下拉 ──
        # 用户口径：不要在界面上摆 0/1 让操作员自己对照，直接显示业务含义；
        # 保存时再映射回写者认识的数值（手输的旧数值/别名原样保留）。
        label_maps: dict = {}

        def _labels(key, pairs):
            mapping = {}
            choices = []
            for value, label in pairs:
                mapping[label] = value
                choices.append(label)
            label_maps[key] = mapping
            return choices

        STABILITY_CHOICES = _labels("cfdStability", [
            ("-1", "全部层（-1）"),
            ("0", "不稳定（0）"),
            ("2", "中性（2）"),
            ("4", "近稳定（4）"),
            ("6", "稳定（6）"),
            ("7", "强稳定第 1 层（7）"),
            ("8", "强稳定第 2 层（8）"),
            ("9", "强稳定第 3 层（9）"),
        ])
        SYN_STABILITY_CHOICES = _labels("synthesisStability", [
            ("0", "不稳定（0）"),
            ("2", "中性（2）"),
            ("4", "近稳定（4）"),
            ("6", "稳定（6）"),
            ("7", "强稳定第 1 层（7）"),
            ("8", "强稳定第 2 层（8）"),
            ("9", "强稳定第 3 层（9）"),
        ])
        LAYOUT_CHOICES = _labels("synthesisLayoutStandard", [
            ("true", "标准：3×Nomapping + 1×Mapping"),
            ("false", "单张首种子"),
        ])
        COMPUTE_CHOICES = {}
        for _key, _prefix in (
                ("synthesisComputeProfiles", "计算风廓线"),
                ("synthesisComputeWake", "计算尾流"),
                ("synthesisComputeCurtailment", "计算限功率"),
                ("synthesisComputeTemporal", "时序合成")):
            COMPUTE_CHOICES[_key] = _labels(
                _key, [("", "留空（写者默认）"),
                       ("true", "{}：计算".format(_prefix)),
                       ("false", "{}：不计算".format(_prefix))])
        IEC_CHOICES = _labels("synthesisComputeIec", [
            ("", "留空（写者默认）"), ("0", "不计算（0）"), ("1", "计算（1）")])
        EXTREME_COMPUTE_CHOICES = _labels("synthesisComputeExtremeWind", [
            ("", "留空（由 50 年风速自动决定）"), ("0", "不计算（0）"), ("1", "计算（1）")])
        EXTREME_TYPE_CHOICES = _labels("synthesisExtremeWindType", [
            ("0", "平均风速（10 分钟）"), ("1", "阵风（3 秒）")])
        # 已保存的旧值（"2"/"true"）→ 对应标签；认不出的值保持原样（不猜）。
        for _key, _mapping in label_maps.items():
            _raw = str(current.get(_key) or "").strip()
            if not _raw:
                continue
            for _label, _value in _mapping.items():
                if _value == _raw:
                    current[_key] = _label
                    break

        # ── CFD ──
        cfd_tab = _tab("CFD 设置")
        # 风向来源：仿 MUP 输入步长（22.5° = 16 扇区），不再只给一个自由文本框。
        # 三种模式共用同一个 cfdDirections 变量/键，project.params.json 只有一套真相。
        wind_row = tk.Frame(cfd_tab, bg=theme["bg"])
        wind_row.pack(fill=tk.X, pady=2)
        tk.Label(wind_row, text="风向来源", width=26, anchor="w", bg=theme["bg"],
                 fg=theme["text"], font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
        wind_mode_var = tk.StringVar(value=direction_state["mode"])
        mode_choices = [wwd.WIND_MODE_STEP, wwd.WIND_MODE_MANUAL]
        if direction_state["reference_directions"]:
            mode_choices.insert(0, wwd.WIND_MODE_MEASURED)
        mode_combo = ttk.Combobox(wind_row, textvariable=wind_mode_var,
                                  values=mode_choices, width=22, state="readonly",
                                  font=("Microsoft YaHei UI", 9))
        mode_combo.pack(side=tk.LEFT, padx=(6, 8))
        tk.Label(wind_row, text="参考塔：{}".format(reference_mast or "未识别"),
                 bg=theme["bg"], fg=theme["muted"],
                 font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)

        step_row = tk.Frame(cfd_tab, bg=theme["bg"])
        step_row.pack(fill=tk.X, pady=2)
        tk.Label(step_row, text="步长（°）", width=26, anchor="w", bg=theme["bg"],
                 fg=theme["text"], font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
        step_var = tk.StringVar(value="{:g}".format(float(direction_state["step"])))
        step_combo = ttk.Combobox(step_row, textvariable=step_var,
                                  values=list(wwd.SECTOR_STEP_CHOICES), width=10,
                                  font=("Microsoft YaHei UI", 9))
        step_combo.pack(side=tk.LEFT, padx=(6, 8))
        count_var = tk.StringVar()
        tk.Label(step_row, textvariable=count_var, bg=theme["bg"], fg=theme["muted"],
                 font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)

        dir_row = tk.Frame(cfd_tab, bg=theme["bg"])
        dir_row.pack(fill=tk.X, pady=2)
        tk.Label(dir_row, text="风向（度，逗号分隔）", width=26, anchor="w",
                 bg=theme["bg"], fg=theme["text"],
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
        directions_var = tk.StringVar(value=direction_state["directions"])
        directions_entry = tk.Entry(dir_row, textvariable=directions_var, width=47,
                                    font=("Microsoft YaHei UI", 9), relief=tk.FLAT,
                                    highlightthickness=1, highlightbackground=theme["border"])
        directions_entry.pack(side=tk.LEFT, padx=(6, 8), ipady=2)
        wind_hint_var = tk.StringVar()
        tk.Label(dir_row, textvariable=wind_hint_var, bg=theme["bg"], fg=theme["muted"],
                 font=("Microsoft YaHei UI", 8), anchor="w", justify="left",
                 wraplength=420).pack(side=tk.LEFT, fill=tk.X, expand=True)
        entries["cfdDirections"] = directions_var
        wind_setting = {"busy": False}

        def _set_wind_hint():
            tokens = [token for token in re.split(
                r"[,，;；\s]+", directions_var.get() or "") if token]
            mode = wind_mode_var.get()
            if mode == wwd.WIND_MODE_MEASURED:
                wind_hint_var.set("{} 个实测扇区（参考塔 {}）；保存时写入该列表".format(
                    len(tokens), reference_mast or "—"))
            elif mode == wwd.WIND_MODE_STEP:
                wind_hint_var.set("按 {}° 步长生成 {} 个扇区；保存时写入该列表".format(
                    step_var.get(), len(tokens)))
            elif tokens:
                wind_hint_var.set("手工输入；整数度 0..360，逗号分隔")
            else:
                # 空文本框 = 保存时删键，回到写者的「实测扇区 → 16 风向」自动口径。
                wind_hint_var.set("留空 = 按参考塔实测扇区；解析不到再用 16 风向默认")
            count_var.set("{} 个扇区{}".format(
                len(tokens), "" if tokens else "（留空=自动）"))

        def _apply_directions(text):
            wind_setting["busy"] = True
            try:
                directions_var.set(text)
            finally:
                wind_setting["busy"] = False
            _set_wind_hint()

        def _apply_step(*_args):
            if wind_mode_var.get() != wwd.WIND_MODE_STEP:
                return
            try:
                generated = wwd.generate_sector_directions(step_var.get())
            except ValueError as exc:
                count_var.set("步长非法：{}".format(exc))
                return
            _apply_directions(wwd.format_sector_directions(generated))

        def _apply_mode(*_args):
            mode = wind_mode_var.get()
            if mode == wwd.WIND_MODE_STEP:
                step_combo.config(state="readonly")
                _apply_step()
            else:
                step_combo.config(state="disabled")
                if mode == wwd.WIND_MODE_MEASURED:
                    _apply_directions(direction_state["reference_directions"])
            _set_wind_hint()

        def _directions_edited(*_args):
            if wind_setting["busy"]:
                return
            # 用户手改方向：切到「手工输入」，避免步长/实测标签与文本框内容不一致。
            if wind_mode_var.get() != wwd.WIND_MODE_MANUAL:
                wind_setting["busy"] = True
                try:
                    wind_mode_var.set(wwd.WIND_MODE_MANUAL)
                    step_combo.config(state="disabled")
                finally:
                    wind_setting["busy"] = False
            _set_wind_hint()

        wind_mode_var.trace_add("write", _apply_mode)
        step_var.trace_add("write", _apply_step)
        directions_var.trace_add("write", _directions_edited)
        step_combo.config(state="readonly"
                          if direction_state["mode"] == wwd.WIND_MODE_STEP
                          else "disabled")
        _set_wind_hint()

        _field(cfd_tab, "cfdStability", "热稳定度", "combo", "中性（2）",
               "MUP 默认中性（2）；-1 表示全部类别；7-9 是强稳定三层",
               STABILITY_CHOICES, readonly=True)
        _field(cfd_tab, "cfdMinHRes", "最小水平分辨率", "entry", "25",
               "写 DAS_InitialResolution_Horizontal；MUP 默认 25")
        _field(cfd_tab, "cfdMinVRes", "最小垂直分辨率", "entry", "4",
               "写 DAS_InitialResolution_Vertical；MUP 默认 4")
        _field(cfd_tab, "cfdExpCoefH", "水平扩展系数", "entry", "1.1",
               "写 DAS_ExpansionCoefficient_Horizontal；MUP 默认 1.1")
        _field(cfd_tab, "cfdExpCoefV", "垂直扩展系数", "entry", "1.2",
               "走 --set DAS_ExpansionCoefficient_Vertical；MUP 默认 1.2")
        _field(cfd_tab, "cfdCellsPerAxis", "每轴默认网格数", "entry", "0",
               "走 --set DAS_DefaultNbCellsPerAxis；MUP 默认 0（0=按自动网格）")
        _field(cfd_tab, "cfdSkyMax", "天空顶高度 ZSkyMax", "entry", "230",
               "走 --set DAS_ZSkyMax（计算域顶部）；MUP 默认 230")
        _field(cfd_tab, "cfdConvergenceThreshold", "收敛阈值（%）", "entry", "95",
               "DAS_ConvergenceThreshold；MUP 默认 95（应用下限 90，区间 (0,100]）")
        _field(cfd_tab, "cfdIterations", "最大迭代次数", "entry", "25",
               "DAS_NumberIterations；MUP 默认 25")
        _field(cfd_tab, "cfdTurbulenceModel", "湍流模型", "combo", "KL",
               "MUP 生产库实测只有 KL；留空=模板默认；KEPS 需工作簿 allow-unknown-enum",
               ["", "KL", "KEPS"])
        _field(cfd_tab, "cfdMesoMicroCoupling", "中微尺度耦合模式", "entry", "None",
               "DAS_MesoMicroCouplingMode；MUP 默认 None=不勾")
        _field(cfd_tab, "cfdSet", "额外 CFD 参数", "entry", "",
               "键=值，分号分隔（如 NSParameters_nfirst=10;DAS_NumberIterations=30）；"
               "键须在写者金样键集合里")

        # ── 综合 ──
        syn_tab = _tab("综合设置")
        _field(syn_tab, "synthesisLayoutStandard", "标准版式", "combo",
               "标准：3×Nomapping + 1×Mapping",
               "标准版式=3 张 Nomapping（m=1/4/10）+1 张 Mapping；单张首种子=只建一张",
               LAYOUT_CHOICES, readonly=True)
        _field(syn_tab, "synthesisNomappingConfig", "Nomapping 配置名", "entry",
               "Nomapping", "元素配置名（由 config sheet 创建；只含点元素）")
        _field(syn_tab, "synthesisMappingConfig", "Mapping 配置名", "entry",
               "Mapping", "元素配置名（config sheet 创建后，绘图步把绘图元素挂进来）")
        _field(syn_tab, "synthesisMappingLabel", "绘图元素 label", "entry",
               "Mapping(1)", "生产金样命名；综合的「绘图上的默认机型」按它映射")
        _field(syn_tab, "synthesisWohlerList", "Nomapping Wohler 指数", "entry",
               "1,4,10",
               "3 个，逗号分隔；首个自建（m=1），其余两个克隆首个后只改这一列")
        _field(syn_tab, "synthesisMappingWohler", "Mapping Wohler 指数", "entry",
               "1", "Mapping 综合自建，默认 m=1")
        _field(syn_tab, "synthesisDrawingType", "绘图上的默认风机类型", "entry",
               str(summary.get("turbine_type") or "").strip(),
               "解析出的机型（summary.turbine_type）；留空 = 与风机元素相同")
        _field(syn_tab, "synthesisWtTypeVersion", "机型版本", "entry", "",
               "可选：WTTypeVersion Name/Id；仅首种子有效。留空=按 Name TOP1，"
               "多版本时告警；克隆行不可填（版本来自克隆源）")
        _field(syn_tab, "synthesisStability", "综合热稳定度", "combo", "中性（2）",
               "MUP 默认中性（2）；留空 = 写者默认",
               SYN_STABILITY_CHOICES, readonly=True)
        _field(syn_tab, "synthesisDensity", "参考空气密度", "entry", "1.225",
               "MUP 默认 1.225（dbo.Parameters ReferenceAirDensity）；留空 = 写者默认")
        _field(syn_tab, "synthesisAltitude", "参考密度海拔", "entry", "0",
               "MUP 默认 0；留空 = 写者默认")
        _field(syn_tab, "synthesisSectorStep", "扇区步长（度）", "entry", "22.5",
               "MUP 默认 22.5°（16 扇区）；留空 = 写者默认")
        for key, label in (
                ("synthesisComputeProfiles", "计算风廓线"),
                ("synthesisComputeWake", "计算尾流"),
                ("synthesisComputeCurtailment", "计算限功率"),
                ("synthesisComputeTemporal", "时序合成")):
            _field(syn_tab, key, label, "combo",
                   "{}：不计算".format(label),
                   "MUP seed 默认不计算；留空 = 写者默认",
                   COMPUTE_CHOICES[key], readonly=True)
        _field(syn_tab, "synthesisComputeIec", "计算 IEC", "combo", "不计算（0）",
               "发送前置要求非 NULL；MUP seed 默认不计算；留空 = 写者默认",
               IEC_CHOICES, readonly=True)

        # ── 极风 ──
        extreme_tab = _tab("极风设置")
        _field(extreme_tab, "synthesisExtremeWindReference", "参照测风对象", "combo",
               reference_mast,
               "默认第一座测风塔；留空 = 写者保持 (NULL,0) 形状",
               [""] + mast_names)
        _field(extreme_tab, "synthesisExtremeWindType", "极风类型", "combo",
               "平均风速（10 分钟）",
               "平均风速=10 分钟平均（常用）；阵风=3 秒阵风",
               EXTREME_TYPE_CHOICES, readonly=True)
        _field(extreme_tab, "synthesisExtremeWindSpeed", "50 年回归风速（m/s）",
               "entry", "",
               "支持小数（如 38.7）；填了会自动把「计算极风」改为计算；"
               "写者列 ExtremeWind_ReferenceSpeed")
        _field(extreme_tab, "synthesisExtremeWindSpeed100", "100 年回归风速（m/s）",
               "entry", "",
               "支持小数（如 42.3），可留空；写者列 ExtremeWind_ReferenceSpeed100Years")
        _field(extreme_tab, "synthesisComputeExtremeWind", "计算极风", "combo",
               "不计算（0）",
               "默认关闭；填了 50 年风速会自动改为计算（仍可在这里显式改回）",
               EXTREME_COMPUTE_CHOICES, readonly=True)

        def _extreme_speed_edited(*_args):
            speed = str(entries["synthesisExtremeWindSpeed"].get() or "").strip()
            compute = str(entries["synthesisComputeExtremeWind"].get() or "").strip()
            # readonly 下拉里存的是标签；兼容旧项目里可能残留的裸数值。
            if speed and compute in ("", "0", "不计算（0）"):
                entries["synthesisComputeExtremeWind"].set("计算（1）")

        entries["synthesisExtremeWindSpeed"].trace_add(
            "write", _extreme_speed_edited)

        actions = tk.Frame(dialog, bg=theme["bg"], padx=16, pady=10)
        actions.pack(fill=tk.X)

        def _save():
            values = {key: str(var.get() or "").strip()
                      for key, var in entries.items()}
            # 标签 → 写者数值（readonly 下拉；手输的旧数值/别名原样保留）。
            for _key, _mapping in label_maps.items():
                _chosen = values.get(_key, "")
                if _chosen in _mapping:
                    values[_key] = _mapping[_chosen]
            # 写者约定字面 None（大小写敏感）；用户手输 none/NONE 也归一成它。
            if values.get("cfdMesoMicroCoupling", "").lower() == "none":
                values["cfdMesoMicroCoupling"] = "None"
            problems: list = []

            def _number(key, label, minimum=None, maximum=None):
                text = values.get(key) or ""
                if not text:
                    return None
                try:
                    number = float(text)
                except ValueError:
                    problems.append("{}必须是数值：{!r}".format(label, text))
                    return None
                if minimum is not None and number < minimum:
                    problems.append("{}不能小于 {}：{}".format(label, minimum, text))
                if maximum is not None and number > maximum:
                    problems.append("{}不能大于 {}：{}".format(label, maximum, text))
                return number

            stability = _number("cfdStability", "CFD 热稳定度", -1, 9)
            if stability is not None and int(stability) != stability:
                problems.append("CFD 热稳定度必须是整数：{}".format(stability))
            directions = values.get("cfdDirections") or ""
            for token in [t for t in re.split(r"[,，;；\s]+", directions) if t]:
                try:
                    number = int(float(token))
                except ValueError:
                    problems.append("CFD 风向必须是整数（度）：{!r}".format(token))
                    break
                if not 0 <= number <= 360:
                    problems.append("CFD 风向超出 0..360：{}".format(number))
                    break
            for key, label, minimum in (
                    ("cfdMinHRes", "最小水平分辨率", 0),
                    ("cfdMinVRes", "最小垂直分辨率", 0),
                    ("cfdExpCoefH", "水平扩展系数", 0),
                    ("cfdExpCoefV", "垂直扩展系数", 0),
                    ("cfdCellsPerAxis", "每轴默认网格数", 0),
                    ("cfdSkyMax", "天空顶高度", 0),
                    ("cfdConvergenceThreshold", "收敛阈值", 0),
                    ("cfdIterations", "最大迭代次数", 1),
                    ("synthesisDensity", "参考空气密度", 0),
                    ("synthesisAltitude", "参考密度海拔", 0),
                    ("synthesisSectorStep", "扇区步长", 0)):
                _number(key, label, minimum)
            wohler_values = []
            for token in [t for t in re.split(
                    r"[,，;；\s]+", values.get("synthesisWohlerList") or "") if t]:
                try:
                    number = float(token)
                except ValueError:
                    problems.append("Wohler 指数必须是数值：{!r}".format(token))
                    continue
                if number <= 0:
                    problems.append("Wohler 指数必须为正数：{}".format(token))
                else:
                    wohler_values.append(number)
            standard = str(values.get("synthesisLayoutStandard") or "true").lower() \
                not in ("false", "0", "no", "否")
            if standard and len(wohler_values) != 3:
                problems.append(
                    "标准版式需要 3 个 Nomapping Wohler 指数（当前 {} 个）"
                    .format(len(wohler_values)))
            _number("synthesisMappingWohler", "Mapping Wohler 指数", 0.000001)
            _number("synthesisExtremeWindSpeed", "50 年回归风速", -1)
            _number("synthesisExtremeWindSpeed100", "100 年回归风速", -1)
            for token in re.split(r"[;；]+", values.get("cfdSet") or ""):
                token = token.strip()
                if token and "=" not in token:
                    problems.append("额外 CFD 参数必须是 键=值：{!r}".format(token))
            if problems:
                self._datalayer_dlg("showerror", "详细设置", "\n".join(problems))
                return
            for key, value in values.items():
                if value:
                    current[key] = value
                else:
                    current.pop(key, None)
            ok, message = wt_project_workdir_parser.save_project_params_to_work_dir(
                work_dir, current)
            if not ok:
                self._datalayer_dlg("showerror", "详细设置",
                                    "保存 project.params.json 失败：{}".format(message))
                return
            self.project_params = current
            if on_saved is not None:
                try:
                    on_saved()
                except Exception:  # noqa: BLE001 —— 刷新只影响提示文本
                    pass
            self._wizard_set_status("详细设置已保存，本次构建将使用这些值。", "info")
            dialog.destroy()

        tk.Button(actions, text="保存详细设置", command=_save,
                  bg=theme["primary"], fg="#ffffff", relief=tk.FLAT,
                  padx=18, pady=5, cursor="hand2",
                  font=("Microsoft YaHei UI", 9, "bold"),
                  activebackground=theme["primary_hover"]).pack(side=tk.RIGHT)
        tk.Button(actions, text="关闭", command=dialog.destroy,
                  bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
                  padx=14, pady=5, cursor="hand2",
                  font=("Microsoft YaHei UI", 9),
                  activebackground=theme["secondary_active"]).pack(
                      side=tk.RIGHT, padx=(0, 8))

        try:
            dialog.grab_set()
        except Exception:  # noqa: BLE001 —— 非模态也可用
            pass

    def _wizard_apply_db_rows(self, rows):
        """候选行 → 下拉值 + 状态提示；空列表不清空用户已手输的库名。"""
        try:
            self.wizard_db_combo.config(values=[row["name"] for row in (rows or [])])
        except Exception:
            pass
        hint_var = getattr(self, "wizard_db_hint_var", None)
        if hint_var is not None:
            try:
                hint_var.set(wwd.target_db_hint(rows))
            except Exception:
                pass

    def _wizard_refresh_db_list(self):
        try:
            rows = self._target_db_rows()
        except Exception:  # noqa: BLE001 —— 列表拿不到不影响手输
            rows = []
        self._wizard_apply_db_rows(rows)

    def _wizard_refresh_db_list_async(self, force=False):
        """后台读目标库候选，避免启动/切换配置时同步查 SQL 卡住界面。

        force=True 用于连接配置切换后强制重读；启动时只自动跑一次。
        """
        if getattr(self, "_wizard_db_list_loading", False):
            if force:
                self._wizard_db_list_pending = True
            return
        if not force and getattr(self, "_wizard_db_list_loaded", False):
            return
        self._wizard_db_list_loading = True

        def _work():
            rows = []
            try:
                rows = self._target_db_rows()
            except Exception:  # noqa: BLE001
                rows = []

            def _apply():
                self._wizard_db_list_loading = False
                self._wizard_db_list_loaded = True
                self._wizard_apply_db_rows(rows)
                if getattr(self, "_wizard_db_list_pending", False):
                    self._wizard_db_list_pending = False
                    self._wizard_refresh_db_list_async(force=True)

            try:
                self.root.after(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_work, daemon=True).start()

    # ── 目标 vault 候选与配对 ────────────────────────────────────────
    def _wizard_current_out_dir(self):
        """本次产物目录（与启动逻辑同口径）；未选项目时返回空串。"""
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if not work_dir:
            return ""
        out_var = getattr(self, "wizard_out_var", None)
        value = str(out_var.get() or "").strip() if out_var is not None else ""
        return value or self._excel_chain_default_out_dir(
            work_dir, self._excel_chain_stamp())

    def _wizard_vault_rows(self):
        """vault 候选：当前配置 → 其他配置 → 生产 vault → 副本默认值。

        生产 vault 的解析（physical base + 内容启发式）可能扫目录，这里连同配置
        列表一起缓存；连接配置切换/刷新列表时重算，不在每次敲库名时重扫。
        """
        profiles = []
        try:
            import mup_profiles
            profiles = mup_profiles.effective_profiles()
        except Exception:  # noqa: BLE001 —— 读不到就只剩生产/副本候选
            profiles = []
        profile = self._wizard_active_profile()
        prod_root = ""
        try:
            import mup_paths
            prod_root = str(mup_paths.production_vault_root() or "").strip()
        except Exception:  # noqa: BLE001
            prod_root = ""
        out_dir = self._wizard_current_out_dir()
        copy_default = self._excel_chain_default_vault(out_dir) if out_dir else ""
        self._wizard_profiles_cache = profiles
        self._wizard_prod_vault_root = prod_root
        return wwd.vault_candidates(profiles, profile, prod_root, copy_default)

    def _wizard_refresh_vault_candidates(self):
        """重读 vault 候选、刷新下拉，并按当前目标库重算配对 vault。"""
        if not hasattr(self, "wizard_vault_combo"):
            return
        try:
            rows = self._wizard_vault_rows()
        except Exception:  # noqa: BLE001
            rows = []
        self._wizard_vault_rows_cache = rows
        try:
            self.wizard_vault_combo.config(
                values=[row["value"] for row in rows])
        except Exception:
            pass
        db_var = getattr(self, "wizard_db_var", None)
        db = str(db_var.get() or "").strip() if db_var is not None else ""
        try:
            self._wizard_apply_vault_for_db(db)
        except Exception:  # noqa: BLE001 —— 自动配对失败不阻断候选展示
            pass
        self._wizard_update_vault_hint()

    def _wizard_set_vault(self, value, auto):
        """程序化设置 vault（auto=True 表示可被下次目标库切换覆盖）。"""
        vault_var = getattr(self, "wizard_vault_var", None)
        if vault_var is None:
            return
        text = str(value or "").strip()
        self._wizard_vault_setting = True
        try:
            vault_var.set(text)
        finally:
            self._wizard_vault_setting = False
        self._wizard_vault_auto_active = bool(auto)
        self._wizard_vault_auto_value = text if auto else ""
        self._wizard_update_vault_hint()

    def _wizard_vault_text_changed(self, *_args):
        """用户手输/手选 vault：记为手动值，目标库切到副本库时不再清掉它。"""
        if getattr(self, "_wizard_vault_setting", False):
            return
        self._wizard_vault_auto_active = False
        self._wizard_vault_auto_value = ""
        self._wizard_update_vault_hint()

    def _wizard_update_vault_hint(self):
        hint_var = getattr(self, "wizard_vault_hint_var", None)
        vault_var = getattr(self, "wizard_vault_var", None)
        if hint_var is None or vault_var is None:
            return
        value = str(vault_var.get() or "").strip()
        if wwd.is_ftp_vault(value):
            hint_var.set("FTP vault（可写）：地形/粗糙度/气象文件会直接上传到该 FTP"
                         "（写后按 SIZE 校核；MUP_FTP_VERIFY=bytes 时再算 MD5）。"
                         "口令只经 MUP_FTP_PW / MUP_FTP_PW_FILE。")
            return
        if not value:
            profile_ftp = ""
            try:
                profile = self._wizard_active_profile() or {}
                candidate = wwd.profile_vault_value(profile)
                if wwd.is_ftp_vault(candidate):
                    profile_ftp = candidate
            except Exception:  # noqa: BLE001 —— 提示失败不阻断
                profile_ftp = ""
            if profile_ftp:
                hint_var.set("留空：副本库会回落到产物目录下的本地 vault；当前连接配置的 "
                             "vault 是 FTP（{}），本地空壳会被写者拒绝——请在候选里选择"
                             "该 FTP。".format(profile_ftp))
                return
            hint_var.set("留空：副本库自动用产物目录下 vault/；主库按生产 vault"
                         "（MUP_PROD_VAULT_ROOT / 内容启发式）解析。")
            return
        label = wwd.vault_candidate_label(
            getattr(self, "_wizard_vault_rows_cache", []), value)
        text = label or "手工路径"
        if "生产" in text:
            text += "；执行前必须真实存在（不会自动创建）"
        hint_var.set("目标 vault：{}".format(text))

    def _wizard_apply_vault_for_db(self, db):
        """目标库 → vault 自动配对。

        主库：配置声明了 vault 就用它，否则用生产 vault（覆盖旧值，避免把副本
        vault 配给主库）；副本库/未知库：不自动改，只有当前值本身是自动选中的
        时候才清空（回到留空 = 副本默认），用户手选值保留。
        """
        vault_var = getattr(self, "wizard_vault_var", None)
        if vault_var is None:
            return
        profiles = list(getattr(self, "_wizard_profiles_cache", []) or [])
        profile = self._wizard_active_profile()
        if profile:
            name = str(profile.get("name") or "").strip().lower()
            profiles = [profile] + [
                item for item in profiles
                if str((item or {}).get("name") or "").strip().lower() != name]
        prod_root = str(getattr(self, "_wizard_prod_vault_root", "") or "").strip()
        value = wwd.vault_for_target_db(
            db, profiles, prod_root=prod_root, is_main=self._wizard_db_is_prod(db))
        if value is None:
            if getattr(self, "_wizard_vault_auto_active", False):
                self._wizard_set_vault("", auto=True)
            else:
                self._wizard_update_vault_hint()
            return
        self._wizard_set_vault(value, auto=True)

    def _wizard_refresh(self):
        if not hasattr(self, "wizard_workdir_var"):
            return
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if work_dir and os.path.isdir(work_dir):
            self.wizard_workdir_var.set(work_dir)
        else:
            self.wizard_workdir_var.set("尚未选择（点左边的按钮）")
        # 站点名自动值：用户没手改时跟随项目文件夹（清除/重选都走这里收敛）
        self._refresh_wizard_site_name()
        self.wizard_project_summary_var.set(self._wizard_project_summary_text(work_dir))
        has_project = bool(work_dir) and os.path.isdir(work_dir)
        for button in (getattr(self, "btn_wizard_preview", None),
                       getattr(self, "btn_wizard_clear", None)):
            if button is not None:
                try:
                    button.config(state=tk.NORMAL if has_project else tk.DISABLED)
                except Exception:  # noqa: BLE001 —— 按钮状态不阻断解析
                    pass
        derived = self._wizard_default_db(work_dir) if work_dir else self._copy_db_default_name()
        current = self.wizard_db_var.get().strip()
        auto_value = getattr(self, "_wizard_db_auto_value", None)
        if not current or current == auto_value:
            # 用户没动过库名时，跟着项目文件夹自动更新；用户改过就保持原值
            self.wizard_db_var.set(derived)
            self._wizard_db_auto_value = derived
            self.wizard_db_status_var.set("尚未检查。")
            self.wizard_db_status_label.config(fg=self.theme["muted"])
        self._wizard_refresh_db_list_async()
        self._wizard_refresh_vault_candidates()

    def _wizard_project_summary_text(self, work_dir):
        if not work_dir or not os.path.isdir(work_dir):
            return "尚未选择项目文件夹。站点名、中心 X/Y、半径 R 会自动从项目文件夹解析。"
        summary = None
        try:
            summary = wt_project_workdir_parser.summarize_project_work_dir(
                work_dir, getattr(self, "project_params", {}) or {})
        except Exception:
            summary = None
        if not summary:
            return ("未识别到项目输入（可能缺少 03-WT输入 或参数文件）。\n"
                    "仍可继续，但生成工作簿时可能因缺少输入文件而停下。")
        project = str(summary.get("project_name") or "").strip() or os.path.basename(work_dir.rstrip("\\/"))
        site = self._wizard_default_site_name(work_dir)
        x = str(summary.get("utm_x") or "?").strip()
        y = str(summary.get("utm_y") or "?").strip()
        r = str(summary.get("domain_radius_r") or "?").strip()
        terrain = os.path.basename(str(summary.get("terrain_file") or "").strip()) or "未识别"
        mast_count = len(summary.get("mast_ids") or [])
        turbine_count = len(summary.get("turbines") or [])
        text = ("项目：{}    站点：{}\n中心：X={}  Y={}    半径 R={}\n"
                "地形：{}    测风塔：{} 个    机位：{} 个").format(
            project, site, x, y, r, terrain, mast_count, turbine_count)
        # 失效本地挂载层的提示（owner 在重选/恢复时剔除，见 _drop_invalid_project_layers）
        notice = str(getattr(self, "_project_layer_notice", "") or "").strip()
        if notice:
            text += "\n⚠ " + notice
        return text

    def _wizard_db_text_changed(self, *_args):
        """库名一改，旧的“可用”结论立刻作废，避免把 A 库的绿字挂在 B 库上。"""
        if not hasattr(self, "wizard_db_status_label"):
            return
        # 目标库或主库开关一变，上次的主库确认立即作废（确认只对当次执行有效）。
        self._wizard_prod_confirmed_for = ""
        try:
            self.wizard_db_status_var.set("尚未检查。")
            self.wizard_db_status_label.config(fg=self.theme["muted"])
        except Exception:
            pass
        # 主库/配置库变化时配对 vault；副本库不动用户手选值（见 _wizard_apply_vault_for_db）。
        try:
            self._wizard_apply_vault_for_db(
                str(self.wizard_db_var.get() or "").strip())
        except Exception:  # noqa: BLE001 —— 候选联动失败不阻断库名编辑
            pass

    def _wizard_check_db(self):
        """后台检查目标库（SQL 可能慢/超时），回主线程更新状态。"""
        db = str(self.wizard_db_var.get() or "").strip()
        allow_prod = bool(self.wizard_prod_var.get()) \
            if hasattr(self, "wizard_prod_var") else False
        self.wizard_db_status_var.set("正在检查 {}…".format(db or "（空库名）"))
        self.wizard_db_status_label.config(fg=self.theme["muted"])

        def _work():
            health = self._wizard_db_health(db, allow_prod=allow_prod)
            try:
                self.root.after(0, lambda: self._wizard_apply_db_health(health))
            except Exception:
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _wizard_apply_db_health(self, health):
        state = health.get("state")
        colors = {
            "usable": self.theme["success"],
            "missing": self.theme["info"],
            "empty": self.theme["danger"],
            "unknown": self.theme["danger"],
            "invalid": self.theme["danger"],
        }
        self.wizard_db_status_var.set(health.get("message") or "")
        self.wizard_db_status_label.config(fg=colors.get(state, self.theme["muted"]))

    def _wizard_db_health(self, db, allow_prod=False):
        """只读检查目标库。state: usable / missing / empty / unknown / invalid。

        allow_prod：勾选「允许写入主库」后，生产库也按目标库检查（探测本身仍只读）。
        主库判定同时看当前连接配置与写者生产名单（_wizard_db_identity）：配置声明的
        主库即使不在默认名单里，也按主库门禁处理，不会「下拉能看到、检查判非法」。
        真正写入还要过 _wizard_start 的逐次库名确认；主库缺失绝不自动创建。
        """
        text = str(db or "").strip()
        if not text:
            return {
                "state": "invalid", "exists": None, "identity_count": None,
                "prod": False,
                "message": "库名不合法：请在第 2 步填写目标库名。",
            }
        prod, basis = self._wizard_db_identity(text)
        basis_text = "连接配置" if basis == "profile" else "生产名单"
        if prod:
            if not allow_prod:
                return {
                    "state": "invalid", "exists": None, "identity_count": None,
                    "prod": True, "prod_basis": basis,
                    "message": "主库 {}（{}）默认只读。确需对主库执行全链构建（CFD/综合发送"
                               "依赖主库）时，请勾选下方「允许写入主库」，执行前还会要求"
                               "输入库名确认。".format(text, basis_text),
                }
        elif not text.lower().endswith(self.COPY_DB_SUFFIXES):
            return {
                "state": "invalid", "exists": None, "identity_count": None,
                "prod": False,
                "message": "库 {} 既不是当前连接配置的主库，也不是副本库名"
                           "（必须以 _verify / _test / _sandbox 结尾）。为避免误写，"
                           "不允许作为目标；请用副本库名，或把「连接配置」指向该主库"
                           "并勾选「允许写入主库」。".format(text),
            }
        label = "主库（{}）".format(basis_text) if prod else "副本库"
        exists = self._copy_db_exists(text)
        if exists is None:
            return {
                "state": "unknown", "exists": None, "identity_count": None, "prod": prod,
                "prod_basis": basis,
                "message": "连不上数据库，无法确认 {} 是否存在。请先点右上角「连接配置」检查数据库连接。".format(text),
            }
        if not exists:
            return {
                "state": "missing", "exists": False, "identity_count": None, "prod": prod,
                "prod_basis": basis,
                "message": (
                    "{} {} 不存在：不会自动创建主库，请核对库名与连接配置。".format(
                        label, text)
                    if prod else
                    "副本库 {} 不存在；点「开始全链构建」会自动创建一份含现有数据的副本。"
                    "生产库只读，不会被修改。".format(text)),
            }
        count = self._copy_db_identity_count(text)
        if count is None:
            return {
                "state": "unknown", "exists": True, "identity_count": None, "prod": prod,
                "message": "{} {} 存在，但读不到 MUP 身份行。请确认这是 MUP 库，且当前账号有查询权限。".format(label, text),
            }
        if count <= 0:
            return {
                "state": "empty", "exists": True, "identity_count": 0, "prod": prod,
                "prod_basis": basis,
                "message": "{} {} 是空结构库（缺 MUP 身份行：MUPUserObject 0 条），跑不了全链。\n"
                           "{}".format(label, text,
                                       "请核对生产库名。" if prod else
                                       "请换一个库名（推荐），或删掉它后重建为含数据副本。"),
            }
        return {
            "state": "usable", "exists": True, "identity_count": count, "prod": prod,
            "prod_basis": basis,
            "message": "{} {} 可用（已含 MUP 身份行 {} 条）。{}".format(
                label, text, count, "⚠ 本次将写入主库。" if prod else ""),
        }

    def _wizard_confirm_prod_write(self, db, detail=None):
        """主库写入的逐次确认：必须原样输入库名。返回 True=确认执行。

        detail 只替换中间的业务说明（全链构建与资料库登记共用同一道门）。
        """
        detail = detail or (
            "本次全链构建会直接写主库：新建的站点/元素/绘图/CFD/综合都进主库；"
            "链失败时自动回滚只撤本次运行写入的对象。")
        typed = simpledialog.askstring(
            "确认写入主库",
            "⚠ 目标库 {} 是 MUP 主库（生产库）。\n{}\n\n"
            "确认请输入库名 {}（取消=不执行）：".format(db, detail, db),
            parent=getattr(self, "root", None))
        if typed is None:
            return False
        if str(typed).strip().lower() != str(db).strip().lower():
            self._datalayer_dlg(
                "showwarning", "确认写入主库",
                "输入的库名与目标库不一致，已取消：没有写任何东西。")
            return False
        return True

    @classmethod
    def _register_vault_pairing_problem(cls, db, vault_root, work_dir=""):
        """主库登记的 vault 配对检查（通过返回 None，否则返回可读原因）。

        与全链构建设置 `_prod_vault_guard` 同一 owner：FTP 比 host/port/user，
        本地比 MUP_PROD_VAULT_ROOT，且不得落在本项目产物目录内。
        """
        try:
            import mup_excel_build as mb
            from pathlib import Path as _Path
            return mb._prod_vault_guard(
                db, vault_root, _Path(work_dir) if work_dir else None)
        except Exception as exc:  # noqa: BLE001 —— 检查不可用按失败处理
            return "配对检查不可用：{}".format(exc)

    def _wizard_start(self):
        label = "全链构建"
        if getattr(self, "_wizard_running", False) or getattr(self, "_wizard_preparing", False):
            return
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if not work_dir or not os.path.isdir(work_dir):
            self._datalayer_dlg("showinfo", label, "请先在第 1 步选择项目文件夹。")
            return
        db = str(self.wizard_db_var.get() or "").strip()
        if not db:
            self._datalayer_dlg("showinfo", label, "请在第 2 步填写目标库名。")
            return
        allow_prod = bool(self.wizard_prod_var.get()) \
            if hasattr(self, "wizard_prod_var") else False
        prod_target = self._wizard_db_is_prod(db)
        # 主库 apply 前先做逐次确认（dry-run 不写库，只勾选开关即可）；确认早于任何
        # SQL 探测，用户取消时连只读检查都不发生。
        if prod_target and allow_prod and not bool(self.wizard_dry_run_var.get()):
            if not self._wizard_confirm_prod_write(db):
                self._wizard_set_status("已取消：没有写任何东西。", "muted")
                return
            self._wizard_prod_confirmed_for = db
        if getattr(self, "_excel_chain_running", False):
            self._datalayer_dlg(
                "showinfo", label,
                "已有一条全链构建在运行（入口可能是「全链构建」或「专家模式 → 高级参数」），"
                "请等它结束再开始。")
            return
        # SQL 检查放到后台：实例停着时一次检查可能等几十秒，不能冻住窗口
        self._wizard_preparing = True
        self._wizard_set_busy(True)
        self._wizard_set_status("正在检查目标库 {}…".format(db), "info")
        self._wizard_set_progress_indeterminate(True)

        def _worker():
            health = self._wizard_db_health(db, allow_prod=allow_prod)
            try:
                self.root.after(0, lambda: self._wizard_after_health(db, health, allow_prod))
            except Exception:  # noqa: BLE001 —— 主窗口已关闭
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _wizard_after_health(self, db, health, allow_prod=False):
        """后台库检查回到主线程后的分流：拒绝 / 建库后起链 / 直接起链。"""
        self._wizard_preparing = False
        self._wizard_set_progress_indeterminate(False)
        self._wizard_apply_db_health(health)
        state = health.get("state")
        if state in ("invalid", "unknown", "empty"):
            self._wizard_set_busy(False)
            self._datalayer_dlg("showerror", "全链构建",
                                health.get("message") or "目标库不可用。")
            return
        if state == "missing":
            if health.get("prod"):
                # 主库缺失绝不自动创建：复制来源就是它自己，且创建主库超出授权范围。
                self._wizard_set_busy(False)
                self._wizard_set_status("主库不存在：未做任何操作。", "danger")
                self._datalayer_dlg(
                    "showerror", "全链构建",
                    "主库 {} 不存在。\n不会自动创建主库；请核对库名与「连接配置」里的"
                    "服务器/实例。".format(db))
                return
            message = (
                "目标副本库 {} 还不存在。\n\n"
                "程序会从生产库 {} 复制一份“含现有数据”的副本：\n"
                "  · 生产库只做只读备份（COPY_ONLY），不会被修改；\n"
                "  · 副本里会有生产库现有的站点/工程数据，验收时注意区分；\n"
                "  · 首次建库可能需要几分钟。\n\n"
                "现在创建副本并开始全链构建？"
            ).format(db, self._copy_db_copy_source())
            if not self._datalayer_dlg("askyesno", "全链构建", message):
                self._wizard_set_busy(False)
                self._wizard_set_status("已取消建库，没有写任何东西。", "muted")
                return
            self._wizard_create_then_start(db)
            return
        if getattr(self, "_excel_chain_running", False):
            self._wizard_set_busy(False)
            self._datalayer_dlg(
                "showinfo", "全链构建",
                "已有一条全链构建在运行，请等它结束再开始。")
            return
        if allow_prod:
            self._wizard_launch_chain(db, allow_prod=True)
        else:
            self._wizard_launch_chain(db)

    def _wizard_create_then_start(self, db):
        label = "全链构建"
        self._wizard_preparing = True
        self._wizard_set_busy(True)
        self._wizard_set_status("正在创建副本库 {}（首次可能需要几分钟）…".format(db), "info")
        self._wizard_set_progress_indeterminate(True)

        def _worker():
            ok, message = self._copy_db_build(db)
            try:
                self.root.after(0, lambda: self._wizard_after_create(db, ok, message))
            except Exception:  # noqa: BLE001 —— 主窗口已关闭
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _wizard_after_create(self, db, ok, message):
        self._wizard_preparing = False
        self._wizard_set_progress_indeterminate(False)
        if not ok:
            self._wizard_set_busy(False)
            self._wizard_set_status("创建副本库失败：{}".format(message), "danger")
            self._datalayer_dlg("showerror", "全链构建",
                                "创建副本库失败：\n{}".format(message))
            return
        self._append_log("副本库创建完成：{}".format(db), tag="success")
        self._wizard_set_status("副本库已创建，正在开始全链构建…", "info")
        self._wizard_launch_chain(db)

    def _wizard_launch_chain(self, db, allow_prod=False, vault_on_existing="",
                             turbine_on_existing=""):
        requested = bool(allow_prod)          # 用户是否勾选「允许写入主库」
        prod_target = self._wizard_db_is_prod(db)
        refusal = self._wizard_prod_grant_refusal(db, requested)
        if refusal:
            # 勾选了授权但目标不是主库：明确拒绝，不再静默降级让写者报
            # 误导性的「目标库不在允许列表」。
            self._wizard_set_busy(False)
            self._datalayer_dlg("showerror", "全链构建", refusal)
            return
        allow_prod = bool(requested and prod_target)
        apply = not bool(self.wizard_dry_run_var.get())
        if allow_prod and apply and \
                getattr(self, "_wizard_prod_confirmed_for", "") != db:
            self._wizard_set_busy(False)
            self._datalayer_dlg(
                "showerror", "全链构建",
                "主库写入未经过本次库名确认，已拒绝启动；请重新点「开始全链构建」。")
            return
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        project_name = os.path.basename(work_dir.rstrip("\\/")) or "项目"
        site_name = str(self.wizard_site_var.get() or "").strip() or self._wizard_default_site_name(work_dir)
        stamp = self._excel_chain_stamp()
        template = os.path.join(BASE_DIR, "samples", "e2e_fullchain_sample.xlsx")
        if not os.path.isfile(template):
            self._wizard_set_busy(False)
            self._datalayer_dlg("showerror", "全链构建",
                                "模板工作簿不存在：{}".format(template))
            return
        out_dir = str(self.wizard_out_var.get() or "").strip() or \
            self._excel_chain_default_out_dir(work_dir, stamp)
        if allow_prod:
            # 主库场景：文件必须落在 MUP 实际读取的生产 vault；产物目录下的副本 vault
            # 是错的（MUP 读不到）。留空时用 MUP_PROD_VAULT_ROOT / 内容启发式解析。
            vault_root = str(self.wizard_vault_var.get() or "").strip()
            if not vault_root:
                try:
                    import mup_paths
                    vault_root = str(mup_paths.production_vault_root() or "").strip()
                except Exception:  # noqa: BLE001
                    vault_root = ""
            # FTP vault 现在可写（线路 C）：各写者直接上传并做 SIZE 校核，跳过
            # 「本地目录必须存在」的检查；空/非法 URI 由写者 fail-closed。
            if not wwd.is_ftp_vault(vault_root) and (
                    not vault_root or not os.path.isdir(vault_root)):
                self._wizard_set_busy(False)
                self._wizard_set_progress_indeterminate(False)
                self._wizard_set_status("主库写入缺少可用的生产 vault 路径。", "danger")
                self._datalayer_dlg(
                    "showerror", "全链构建",
                    ("主库写入必须指定 MUP 实际使用的生产 vault（地形/气象文件落点，"
                     "导出也从这里读 .wrp）。\n\n请在第 2 步「目标 vault」选择/填写"
                     "生产 vault 路径（内网为 FTP 地址，形如 "
                     "ftp://<用户>@<主机>:21），或设置环境变量 "
                     "MUP_PROD_VAULT_ROOT 后重启总控台。\n\n本次没有写任何东西。")
                    + ("\n\n当前路径不可访问：{}".format(vault_root) if vault_root else ""))
                return
        else:
            # 副本库同样允许 FTP vault（内网只有一个 FTP，副本库测试也写它）；
            # 空值仍回落到产物目录下的本地副本 vault。
            vault_root = str(self.wizard_vault_var.get() or "").strip() or \
                self._excel_chain_default_vault(out_dir)
        params = {
            "work_dir": work_dir,
            "mode": "build",
            "template": template,
            "xlsx": self._excel_chain_default_xlsx(work_dir, project_name, stamp),
            "db": db,
            "out_dir": out_dir,
            "vault_root": vault_root,
            "site_name": site_name if str(self.wizard_site_var.get() or "").strip() else "",
            "synthesis_name": "",
            "skip_synthesis": bool(self.wizard_skip_synthesis_var.get()),
            "apply": apply,
            "allow_prod": allow_prod,
            "vault_preflight": bool(
                getattr(self, "wizard_vault_preflight_var", None)
                and self.wizard_vault_preflight_var.get()),
            "vault_on_existing": str(vault_on_existing or "fail"),
            "turbine_on_existing": str(turbine_on_existing or "fail"),
        }
        # 项目参数预览里保存的覆盖值（CFD 核数 / 综合并行核数 / 粗糙度源与索引 / 绘图步长）
        params.update(self._wizard_param_overrides(
            getattr(self, "project_params", {}) or {}))
        self._wizard_last_out_dir = out_dir
        self._wizard_last_error = ""
        self._wizard_last_db = db
        self._wizard_last_site = site_name
        self._wizard_last_apply = bool(params["apply"])
        self._wizard_last_allow_prod = bool(params.get("allow_prod"))
        self._wizard_last_skip_synthesis = bool(params.get("skip_synthesis"))
        self._wizard_last_blocker = ""
        self._wizard_done_steps = 0
        # 本次链的启动时刻：计算状态卡靠它判断 wt_gate_state 快照是不是本轮写的
        # （上一轮残留的 gate 不能显示成「本次计算中」）。
        self._wizard_started_at = time.time()
        self._wizard_reset_stages()
        self.wizard_result_frame.pack_forget()
        self._wizard_set_busy(True)
        self.wizard_progress.config(maximum=len(self.WIZARD_STAGES), value=0)
        # 计算状态卡回到「等待计算任务…」：上一轮的门状态不该带进新一轮。
        try:
            from wt_progress_card import build_compute_view
            if getattr(self, "wizard_compute_card", None) is not None:
                self.wizard_compute_card.update_view(
                    build_compute_view(None, running=True))
        except Exception:  # noqa: BLE001 —— 展示面不卡启动
            pass
        # 链在后台跑，报告要等结束才有：先转圈表示“在干活”，结束再按 13 行落定
        self._wizard_set_progress_indeterminate(True)
        if not params["apply"]:
            mode_text = "试运行（不写库）"
        elif params.get("allow_prod"):
            mode_text = "写入主库（危险）"
        else:
            mode_text = "写入副本库"
        self._wizard_set_status(
            "正在生成工作簿并{}：{}\n站点：{}".format(mode_text, db, site_name), "info")
        started = self._excel_chain_start(
            "全链构建", params,
            on_log=self._wizard_on_log,
            on_finish=self._wizard_on_finish,
        )
        if started is False:
            self._wizard_set_busy(False)
            self._wizard_set_progress_indeterminate(False)
            self._wizard_set_status("已有一条全链在运行，本次没有启动。", "warning")

    def _wizard_set_busy(self, busy):
        self._wizard_running = bool(busy)
        try:
            self.btn_wizard_start.config(
                state=tk.DISABLED if busy else tk.NORMAL,
                text="全链构建进行中…" if busy else "🚀 开始全链构建",
                bg=self.theme["text_disabled"] if busy else self.theme["success"],
            )
        except Exception:
            pass

    def _wizard_set_status(self, text, tone="muted"):
        colors = {
            "success": self.theme["success"], "danger": self.theme["danger"],
            "warning": self.theme["warning"], "info": self.theme["info"],
            "muted": self.theme["muted"],
        }
        self.wizard_run_status_var.set(str(text))
        self.wizard_run_status_label.config(fg=colors.get(tone, self.theme["muted"]))

    def _wizard_set_progress_indeterminate(self, on):
        self._wizard_progress_indeterminate = bool(on)
        try:
            if on:
                self.wizard_progress.config(mode="indeterminate")
                self.wizard_progress.start(12)
            else:
                self.wizard_progress.stop()
                self.wizard_progress.config(mode="determinate")
        except Exception:
            pass

    def _wizard_reset_stages(self):
        for key, _label in self.WIZARD_STAGES:
            self._wizard_set_stage(key, "等待", "muted")

    def _wizard_set_stage(self, sheet, text, tone="muted"):
        widget = getattr(self, "_wizard_stage_widgets", {}).get(sheet)
        if not widget:
            return
        colors = {
            "success": self.theme["success"], "danger": self.theme["danger"],
            "warning": self.theme["warning"], "info": self.theme["info"],
            "muted": self.theme["muted"],
        }
        color = colors.get(tone, self.theme["muted"])
        try:
            widget["status"].config(text=str(text), fg=color)
            widget["dot"].config(fg=color if tone != "muted" else self.theme["border_dark"])
        except Exception:
            pass

    def _wizard_advance_progress(self):
        self._wizard_done_steps = min(
            len(self.WIZARD_STAGES), getattr(self, "_wizard_done_steps", 0) + 1)
        # skipped 步没有 [STEP-START]（它一开始就是终态）：这里兜底切回确定态，
        # 否则整条链只有跳过步时进度条会一直空转。
        if getattr(self, "_wizard_progress_indeterminate", False):
            self._wizard_set_progress_indeterminate(False)
        try:
            self.wizard_progress.config(value=self._wizard_done_steps)
        except Exception:
            pass

    def _wizard_is_dry_run(self, report=None):
        """本次是否 dry-run：报告 mode 优先；否则用启动时捕获的勾选值。"""
        if isinstance(report, dict):
            if str(report.get("mode") or "").strip().lower() == "dry-run":
                return True
            if str(report.get("mode") or "").strip().lower() == "apply":
                return False
        last_apply = getattr(self, "_wizard_last_apply", None)
        if isinstance(last_apply, bool):
            return not last_apply
        dry_var = getattr(self, "wizard_dry_run_var", None)
        try:
            return bool(dry_var is not None and dry_var.get())
        except Exception:
            return False

    @staticmethod
    def _wizard_stage_text(status, rows, dry_run):
        """(文字, 色调)。dry-run 的 ok 不是“写入”，不能标成绿色完成。"""
        status = str(status or "").strip().lower()
        rows = int(rows or 0)
        if status == "ok":
            if dry_run:
                return "试运行 · {} 行".format(rows), "info"
            return "完成 · {} 行".format(rows), "success"
        if status == "failed":
            return "失败", "danger"
        if status == "skipped":
            return "跳过", "muted"
        if status == "expected-dry-run":
            return "试运行", "info"
        return status or "未执行", "muted"

    def _wizard_on_log(self, message, tag):
        """主线程日志回调（_excel_chain_start 已用 after 派发）。"""
        text = str(message or "")
        start = self._WIZARD_STEP_START_RE.match(text)
        if start:
            # 链里真有一步开始跑了：从「构建中…」的不确定态切到确定态，并把
            # 进度条钉在**已完成**步数上（本步还在跑，不算完成）。
            sheet = start.group(1)
            order = int(start.group(2))
            total = int(start.group(3))
            self._wizard_set_progress_indeterminate(False)
            try:
                self.wizard_progress.config(value=getattr(self, "_wizard_done_steps", 0))
            except Exception:
                pass
            label = self.WIZARD_STAGE_LABELS.get(sheet, sheet)
            done = getattr(self, "_wizard_done_steps", 0)
            self._wizard_set_status(
                "正在执行 第 {}/{} 步：{}（已完成 {} 步）".format(
                    order, total, label, done), "info")
            return
        match = self._WIZARD_STEP_RE.match(text)
        if match:
            sheet, rows, status = match.group(1), int(match.group(2)), match.group(3).strip()
            label, tone = self._wizard_stage_text(status, rows, self._wizard_is_dry_run())
            self._wizard_set_stage(sheet, label, tone)
            self._wizard_advance_progress()
            return
        if text.startswith("[OK] 工作簿已生成"):
            if self._wizard_is_dry_run():
                self._wizard_set_status("工作簿已生成，正在按试运行模式校验（不写库）…", "info")
            else:
                self._wizard_set_status("工作簿已生成，正在写入副本库…", "info")
        elif text.startswith("[WARN] [预检-blocking]"):
            # 预检在写任何行之前跑；把真正卡住的原因留给失败总结，别只显示 exit code
            self._wizard_last_blocker = text
            self._wizard_set_status("预检发现阻断项，正在停止…", "danger")
        elif text.startswith("[FAIL]"):
            self._wizard_last_error = text
            self._wizard_set_status(text, "danger")

    def _wizard_on_finish(self, label, code, manifest):
        self._wizard_running = False
        self._wizard_preparing = False
        self._wizard_set_busy(False)
        self._wizard_set_progress_indeterminate(False)
        report = getattr(self, "_excel_chain_last_report", None) or {}
        # 运行前预检命中（vault 同名文件 / 库内同名机型）：先让用户决断，
        # 再按同一目标/同一库名重跑；此时链还没写任何库行/文件。
        if isinstance(report, dict) and report.get("failure_stage") == "preflight" \
                and self._wizard_vault_choice_possible(report):
            db = str(getattr(self, "_wizard_last_db", "") or report.get("db") or "")
            policy = self._wizard_ask_vault_policy(
                "全链构建", db, report.get("vault_collisions") or {},
                turbine_collisions=report.get("turbine_collisions") or {},
                allow_prod=bool(getattr(self, "_wizard_last_allow_prod", False)),
                dry_run=not bool(getattr(self, "_wizard_last_apply", True)))
            if policy:
                self._append_log(
                    "预检处置：{}；按同一目标重跑…".format(
                        "覆盖/重建（vault 旧字节 journal 备份；同名机型旧行改名归档）"
                        if policy == "replace"
                        else "跳过（沿用既有 vault 文件与库内同名机型）"),
                    tag="warning")
                self._wizard_launch_chain(
                    db, allow_prod=bool(getattr(self, "_wizard_last_allow_prod", False)),
                    vault_on_existing=policy, turbine_on_existing=policy)
                return
            self._wizard_set_status("已取消：没有写任何东西。", "muted")
            try:
                self.wizard_progress.config(value=0)
                set_tone = getattr(self.wizard_progress, "set_tone", None)
                if callable(set_tone):
                    set_tone("info")
            except Exception:
                pass
            # 取消后本次链一步都没跑：计算状态卡不能停在「等待计算任务…」。
            try:
                from wt_progress_card import build_compute_view
                if getattr(self, "wizard_compute_card", None) is not None:
                    self.wizard_compute_card.update_view(
                        build_compute_view(None, running=False))
            except Exception:  # noqa: BLE001 —— 展示面不卡收尾
                pass
            self._datalayer_dlg(
                "showinfo", "全链构建",
                "已取消：运行前预检发现 vault 已有同名文件或库内已有同名机型，"
                "本次没有写入任何库行/文件。\n"
                "如需继续，可重新点「开始全链构建」并在预检提示里选择跳过或覆盖。")
            return
        steps = report.get("steps") or []
        dry_run = self._wizard_is_dry_run(report)
        self._wizard_reset_stages()
        self._wizard_done_steps = 0
        seen = set()
        for step in steps:
            sheet = str(step.get("sheet") or "")
            seen.add(sheet)
            label, tone = self._wizard_stage_text(
                step.get("status"), step.get("rows"), dry_run)
            self._wizard_set_stage(sheet, label, tone)
            self._wizard_done_steps += 1
        for key, _label in self.WIZARD_STAGES:
            if key not in seen:
                self._wizard_set_stage(key, "未执行", "muted")
        try:
            self.wizard_progress.config(
                value=min(len(self.WIZARD_STAGES), self._wizard_done_steps))
            # 语义色：完成=成功色、试运行=信息色、失败=危险色；值仍是报告里真实
            # 完成的步数（失败不伪装 100%，停在 0/部分进度以免谎报）。
            set_tone = getattr(self.wizard_progress, "set_tone", None)
            if callable(set_tone):
                set_tone("success" if code == 0 and not dry_run else
                         ("info" if code == 0 else "danger"))
        except Exception:
            pass
        failed_sheet = ""
        for step in steps:
            if str(step.get("status") or "").lower() == "failed":
                failed_sheet = str(step.get("sheet") or "")
                break
        self._wizard_last_failed_sheet = failed_sheet
        # 计算状态卡定格一次：链已结束（_wizard_running=False），但本次运行的门状态
        # 仍应留在卡上，不能因为轮询切回 Simple 分支就闪成「就绪」。
        try:
            self._wizard_update_compute_card(final=True)
        except Exception:  # noqa: BLE001 —— 展示面不卡收尾
            pass
        text = self._wizard_plain_summary(code, report)
        self.wizard_result_var.set(text)
        if code == 0:
            if dry_run:
                status_text, soft, strong, strong_text, tag = (
                    "试运行完成（本次没有写库）。", self.theme["info_soft"],
                    self.theme["info"], self.theme["info_text"], "info")
            else:
                status_text, soft, strong, strong_text, tag = (
                    "全链构建完成。", self.theme["success_soft"],
                    self.theme["success"], self.theme["success_text"], "success")
            self._wizard_set_status(status_text, tag)
            self.wizard_result_frame.config(bg=soft, highlightbackground=strong)
            label_widget = getattr(self, "wizard_result_label", None)
            if label_widget is not None:
                try:
                    label_widget.config(bg=soft, fg=strong_text)
                except Exception:
                    pass
            try:
                self.wizard_actions_frame.config(bg=soft)
                self.btn_wizard_goto_fix.pack_forget()
            except Exception:
                pass
            self.wizard_result_frame.pack(fill=tk.X, pady=(8, 0), before=self.btn_wizard_advanced.master)
            self._append_log("全链构建完成：{}".format(text.splitlines()[0] if text else ""), tag=tag)
            self._datalayer_dlg("showinfo", "全链构建", text)
        else:
            self._wizard_set_status("全链构建没有完成。", "danger")
            self.wizard_result_frame.config(
                bg=self.theme["danger_soft"],
                highlightbackground=self.theme["danger"])
            label_widget = getattr(self, "wizard_result_label", None)
            if label_widget is not None:
                try:
                    label_widget.config(bg=self.theme["danger_soft"],
                                        fg=self.theme["danger_text"])
                except Exception:
                    pass
            try:
                self.wizard_actions_frame.config(bg=self.theme["danger_soft"])
                self.btn_wizard_goto_fix.pack(side=tk.LEFT, padx=(0, 6))
            except Exception:
                pass
            self.wizard_result_frame.pack(fill=tk.X, pady=(8, 0), before=self.btn_wizard_advanced.master)
            self._append_log("全链构建失败：{}".format(self._wizard_last_error or text), tag="error")
            self._datalayer_dlg("showerror", "全链构建", text)

    @staticmethod
    def _wizard_vault_choice_possible(report):
        """预检失败是否属于「可用跳过/覆盖解决」的同名冲突。

        覆盖两类：vault 已有同名文件（可跳过上传/覆盖），库内已有同名机型（可沿用/
        改名归档后重建）。任何换策略也解决不了的阻断（库内 Files.Path/GeoData.Title
        同名、探测失败、同名机型行不唯一）都返回 False，照旧直接展示失败原因。
        """
        report = report or {}
        vault = report.get("vault_collisions") or {}
        if vault.get("error") and vault.get("requires_vault"):
            return False
        vault_targets = [t for t in (vault.get("targets") or []) if t.get("exists")]
        if any(t.get("db_conflicts") or t.get("db_check_error")
               for t in vault_targets):
            return False
        turbine = report.get("turbine_collisions") or {}
        turbine_targets = [t for t in (turbine.get("targets") or [])
                           if t.get("exists")]
        if any(not t.get("checked", True) for t in turbine_targets):
            return False
        if any(t.get("duplicate") for t in turbine_targets):
            # 同名行不唯一：skip 与 replace 都被写者拒绝，换策略解决不了。
            return False
        return bool(vault_targets or turbine_targets)

    def _wizard_ask_vault_policy(self, label, db, collisions,
                                 turbine_collisions=None, allow_prod=False,
                                 dry_run=False):
        """运行前预检对话框：skip / replace / 取消（缺省取消，绝不静默覆盖）。

        vault 文件与库内同名机型共用一次决断：
          · 跳过：不重传既有 vault 文件 + 不导入同名机型，沿用库内既有数据；
          · 覆盖/重建：vault 旧字节 journal 备份后覆盖；同名机型旧行改名归档后重建。
        任一类不能跳过/不能安全重建时，对应按钮禁用并写明原因。
        """
        vault_targets = [t for t in (collisions.get("targets") or [])
                         if t.get("exists")]
        turbine_targets = [t for t in
                           ((turbine_collisions or {}).get("targets") or [])
                           if t.get("exists")]
        lines = []
        for target in vault_targets:
            kind = {"terrain": "地形", "roughness": "粗糙度",
                    "weather": "气象"}.get(str(target.get("kind")), str(target.get("kind")))
            state = "大小与本次源文件一致" if target.get("size_matches") \
                else "大小与本次源文件不一致"
            lines.append("· {}「{}」：{}\n  （{}）".format(
                kind, target.get("title") or "", target.get("uri") or "",
                state))
        for target in turbine_targets:
            if target.get("duplicate"):
                state = "同名行不唯一，不能自动覆盖"
            elif target.get("skip_ok"):
                state = "可直接沿用库内既有数据"
            else:
                state = "不能直接沿用：{}".format(
                    target.get("reason") or "无法确认可用性")
            lines.append(
                "· 机型「{}」：库内已有同名 WTType（Id={}，版本 {} 个，"
                "功率/推力曲线 {} / {} 条）\n  （{}）".format(
                    target.get("name") or "", target.get("id") or "",
                    int(target.get("version_count") or 0),
                    int(target.get("power_curve_rows") or 0),
                    int(target.get("thrust_curve_rows") or 0), state))
        skip_ok = all(t.get("skip_ok") for t in vault_targets + turbine_targets)
        replace_ok = not any(t.get("duplicate") for t in turbine_targets)
        target_db = "主库" if allow_prod else "副本库"
        if dry_run:
            intro = ("本次是试运行（不写库）。检查到 vault 里已有同名文件或库内已有"
                     "同名机型；选择处置方式后会用同一设置再跑一遍试运行：\n\n")
        else:
            intro = ("本次准备写入{} {}。写任何东西之前检查到 vault 里已有同名文件或"
                     "库内已有同名机型：\n\n".format(target_db, db or "（目标库）"))
        message = intro + (
            "{}\n\n请选择处置方式：\n"
            "· 跳过：不重传既有 vault 文件、不导入同名机型，沿用库内既有数据"
            "（vault 要求大小一致，机型要求认证/设计/曲线齐全）；\n"
            "· 覆盖/重建：vault 旧字节先备份进 journal；同名机型旧行改名归档"
            "（旧 Id 与既有引用保留）后用本次 .wtg 重建；\n"
            "· 取消：本次什么都不写。"
        ).format("\n".join(lines))
        if getattr(self, "root", None) is None:
            answer = self._datalayer_dlg("askyesno", label, message)
            if not answer:
                return ""
            return "skip" if skip_ok else ("replace" if replace_ok else "")
        theme = self.theme
        dialog = tk.Toplevel(self.root)
        dialog.title(label)
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.configure(bg=theme["bg"])
        wt_dpi.geometry(dialog, 860, 520)
        body = tk.Frame(dialog, bg=theme["bg"], padx=18, pady=16)
        body.pack(fill=tk.BOTH, expand=True)
        tk.Label(
            body, text="运行前预检：发现同名资料/机型",
            font=("Microsoft YaHei UI", 14, "bold"),
            bg=theme["bg"], fg=theme["text"], anchor="w",
        ).pack(fill=tk.X)
        tk.Label(
            body, text=message, font=("Microsoft YaHei UI", 9), bg=theme["bg"],
            fg=theme["text_secondary"], anchor="w", justify="left", wraplength=800,
        ).pack(fill=tk.X, pady=(8, 12))
        result = {"value": ""}

        def _choose(value):
            result["value"] = value
            try:
                dialog.grab_release()
            except Exception:
                pass
            dialog.destroy()

        buttons = tk.Frame(body, bg=theme["bg"])
        buttons.pack(fill=tk.X, side=tk.BOTTOM)
        tk.Button(
            buttons, text="取消（什么都不写）", command=lambda: _choose(""),
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=16, pady=6,
            cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.RIGHT, padx=(6, 0))
        replace_button = tk.Button(
            buttons, text="覆盖/重建（旧数据安全保留）",
            command=lambda: _choose("replace"),
            bg=theme["warning_soft"], fg=theme["warning_text"], relief=tk.FLAT,
            padx=14, pady=6, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["warning_soft"],
        )
        replace_button.pack(side=tk.RIGHT, padx=(6, 0))
        skip_button = tk.Button(
            buttons, text="跳过（沿用库内已有）", command=lambda: _choose("skip"),
            bg=theme["success"], fg="#ffffff", relief=tk.FLAT, padx=20, pady=6,
            cursor="hand2", font=("Microsoft YaHei UI", 10, "bold"),
            activebackground=theme["success_hover"],
        )
        skip_button.pack(side=tk.RIGHT)
        if not skip_ok:
            skip_button.config(
                state=tk.DISABLED, bg=theme["text_disabled"], cursor="arrow")
        if not replace_ok:
            replace_button.config(
                state=tk.DISABLED, bg=theme["text_disabled"], cursor="arrow")
        hints = []
        if not skip_ok:
            hints.append("既有 vault 文件与本次源文件大小不一致，或库内同名机型"
                         "认证/设计/曲线不齐——不能跳过，只能覆盖/重建。")
        if not replace_ok:
            hints.append("库内同名机型行不唯一，不能自动改名归档；请先人工清理。")
        if hints:
            tk.Label(
                body, text="提示：" + " ".join(hints),
                font=("Microsoft YaHei UI", 8), bg=theme["bg"],
                fg=theme["warning_text"], anchor="w", justify="left", wraplength=800,
            ).pack(fill=tk.X, pady=(6, 0))
        dialog.protocol("WM_DELETE_WINDOW", lambda: _choose(""))
        dialog.bind("<Escape>", lambda _event: _choose(""))
        self.root.wait_window(dialog)
        return result["value"]

    def _wizard_plain_summary(self, code, report):
        """退出码 + 报告 → 人话总结（不堆 exit code / manifest 路径）。

        只用本次启动时捕获的库名/站点名/是否演练，不读运行中可被改动的控件；
        报告里有 mode（apply/dry-run）时以报告为准。
        """
        db_var = getattr(self, "wizard_db_var", None)
        db = str(getattr(self, "_wizard_last_db", "") or "").strip() or \
            (str(db_var.get() or "").strip() if db_var is not None else "")
        prod = bool(getattr(self, "_wizard_last_allow_prod", False))
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        project_name = os.path.basename(work_dir.rstrip("\\/")) or "项目"
        site_var = getattr(self, "wizard_site_var", None)
        site = str(getattr(self, "_wizard_last_site", "") or "").strip() or \
            (str(site_var.get() or "").strip() if site_var is not None else "")
        site = site or self._wizard_default_site_name(work_dir) or project_name
        steps = (report or {}).get("steps") or []
        ok_steps = [s for s in steps if str(s.get("status") or "").lower() == "ok"]
        skipped = [s for s in steps if str(s.get("status") or "").lower() == "skipped"]
        dry_run = self._wizard_is_dry_run(report)
        site_ok = any(str(s.get("sheet") or "") == "site" and
                      str(s.get("status") or "").lower() == "ok" for s in steps)
        db_write_sheets = {key for key, _label in self.WIZARD_STAGES if key != "export-result"}
        wrote_db = any(str(s.get("sheet") or "") in db_write_sheets for s in ok_steps)
        if code == 0:
            if dry_run:
                lines = [
                    "试运行完成：本次只生成并校验了工作簿，没有写目标库，MUP 里看不到新站点。",
                    "确认没问题后，取消勾选「试运行」再点一次「开始全链构建」才会真正写入。",
                ]
            else:
                if wrote_db:
                    lines = ["全链构建完成：已写入{} {}。".format(
                        "主库" if prod else "副本库", db or "（目标库）")]
                else:
                    lines = ["全链构建完成：本次没有写数据库（工作簿里只有离线导出页或为空）。"]
                if site_ok:
                    lines.append(
                        ("站点「{}」已写入主库。MUP 连接的就是这个库，重开后"
                         "在站点列表/站点编辑器里能看到它。".format(site))
                        if prod else
                        ("站点「{}」已写入副本库。把 MUP 切到该库并重开后，"
                         "在站点列表/站点编辑器里能看到它。".format(site)))
                else:
                    lines.append(
                        "本次没有执行站点写入（工作簿里没有站点页或该页为空），"
                        "所以该库里不会出现新站点「{}」。".format(site))
                ok_rows = {str(s.get("sheet") or ""): int(s.get("rows") or 0)
                           for s in ok_steps}
                details = []
                if "element" in ok_rows:
                    details.append(
                        "· 元素：{} 个 —— 写入{}；{}".format(
                            ok_rows["element"],
                            "主库" if prod else "副本库",
                            "重开后可在站点编辑器看到" if prod
                            else "MUP 切到该库后可在站点编辑器看到"))
                if "cfd" in ok_rows:
                    details.append("· CFD 对象：{} 个 —— 还没有提交计算".format(
                        ok_rows["cfd"]))
                if "synthesis" in ok_rows:
                    details.append("· 综合分析：{} 个 —— 还没有提交计算".format(
                        ok_rows["synthesis"]))
                if details:
                    lines.append("主要产物：")
                    lines.extend(details)
                if getattr(self, "_wizard_last_skip_synthesis", False):
                    lines.append(
                        "综合分析：按设置跳过。先发送 CFD 计算，算完后再单独补建综合分析。")
            lines.extend([
                "",
                "本次完成 {} 个环节{}。".format(
                    len(ok_steps),
                    "，{} 个环节未执行（工作簿里没有该页或页为空）".format(len(skipped))
                    if skipped else ""),
                "每个环节的{}行数见上面的进度列表。".format(
                    "校验" if dry_run else "写入"),
            ])
            warnings = (report or {}).get("warnings") or []
            if warnings:
                lines.append("有 {} 条提醒，需要时看主窗口「运行日志」。".format(len(warnings)))
            return "\n".join(lines)
        failed = None
        for step in steps:
            if str(step.get("status") or "").lower() == "failed":
                failed = step
                break
        head_prefix = "试运行没有完成（本次没有写库）" if dry_run else "全链构建没有完成"
        if failed is not None:
            sheet = str(failed.get("sheet") or "")
            label = self.WIZARD_STAGE_LABELS.get(sheet, sheet or "某一步")
            reason = str(failed.get("reason") or "").strip() or "接口没有给出原因"
            stage_keys = [key for key, _label in self.WIZARD_STAGES]
            ordinal = stage_keys.index(sheet) + 1 if sheet in stage_keys else len(ok_steps) + 1
            head = "{}：第 {} 步「{}」失败。\n原因：{}".format(
                head_prefix, ordinal, label, reason)
        else:
            head = "{}：{}".format(
                head_prefix,
                getattr(self, "_wizard_last_error", "") or
                (report or {}).get("stopped") or "链在准备阶段停下，具体原因见运行日志")
        lines = [head]
        if str((report or {}).get("failure_stage") or "") == "preflight":
            preflight_errors = [str(e) for e in (report or {}).get("errors") or []]
            if preflight_errors:
                lines.append("运行前预检发现（未写任何库行/文件）：")
                lines.extend("· " + item for item in preflight_errors[:8])
        blocker = str(getattr(self, "_wizard_last_blocker", "") or "").strip()
        if blocker:
            text_body = blocker.replace("[WARN] [预检-blocking]", "").strip()
            first_sentence = text_body.split("。")[0].strip()
            if first_sentence:
                lines.append("卡住的预检项：{}。".format(first_sentence))
            if "综合" in text_body:
                lines.append(
                    "零综合首种子需要 PCM 键源：element 行必须全部有地面高程且 pcm=true。"
                    "生成工作簿时会用地形 tif 自动采样；如果仍有元素缺高程，按运行日志里的"
                    "「地面高程采样」提示补齐后重试。也可以勾选「跳过综合分析」先完成其余"
                    "环节，算完 CFD 后再补建。")
        summary = (report or {}).get("rollback_summary")
        if not dry_run and isinstance(summary, dict) and summary:
            if summary.get("ok"):
                lines.append("本次已写入的内容已自动回滚，目标库回到开始前的状态。")
            else:
                lines.append("自动回滚没有完全成功，需要人工检查目标库；详见运行日志。")
        lines.append("修好上面的问题后，可以直接再点一次「开始全链构建」；"
                     "也可以点「到分步执行修复」只补失败的那个环节。")
        return "\n".join(lines)

    def _wizard_goto_fix(self):
        """失败后跳到分步执行的对应环节，带上上下文继续修。"""
        sheet = str(getattr(self, "_wizard_last_failed_sheet", "") or "")
        section = self.SHEET_TO_SIMPLE_SECTION.get(sheet)
        self._switch_ui_mode("simple", focus_section=section)

    def _wizard_open_out_dir(self):
        path = str(getattr(self, "_wizard_last_out_dir", "") or "").strip()
        if not path or not os.path.isdir(path):
            self._datalayer_dlg("showinfo", "全链构建", "还没有输出目录；先执行一次全链构建。")
            return
        try:
            os.startfile(path)
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", "全链构建", "打不开输出目录：{}".format(exc))

    def _toggle_datalayer_section(self, section_key):
        """展开/收起某环节的“高级 / 单步修复”数据层区（默认收起，不持久化）。"""
        widgets = getattr(self, "_simple_section_widgets", {}).get(section_key)
        if not widgets:
            return
        frame = widgets.get("datalayer_frame")
        toggle = widgets.get("datalayer_toggle")
        if frame is None:
            return
        visible = not bool(widgets.get("datalayer_visible", False))
        if visible:
            frame.pack(fill=tk.X, anchor="w", pady=(8, 0))
        else:
            frame.pack_forget()
        widgets["datalayer_visible"] = visible
        if toggle is not None:
            text = str(toggle.cget("text") or "")
            if text.startswith("▸") or text.startswith("▾"):
                text = text[1:]
            try:
                toggle.config(text=("▾" if visible else "▸") + text)
            except Exception:
                pass

    def _set_datalayer_status(self, section_key, text, tone):
        w = getattr(self, "_simple_section_widgets", {}).get(section_key)
        if not w:
            return
        badge = w.get("datalayer_badge")
        if badge and hasattr(badge, "set_badge"):
            badge.set_badge(text, tone)
        elif badge:
            try:
                badge.config(text=text)
            except Exception:
                pass

    def _wrap_datalayer_button(self, section_key, button, method_name):
        def _on_click():
            self._set_datalayer_status(section_key, "执行中", "info")
            if hasattr(self, "root") and hasattr(self.root, "update_idletasks"):
                try:
                    self.root.update_idletasks()
                except Exception:
                    pass
            handler = getattr(self, method_name, None)
            if not handler:
                return
            res = None
            try:
                res = handler()
            except Exception as exc:
                self._set_datalayer_status(section_key, "失败", "danger")
                raise
            if res is not None and hasattr(res, "ok"):
                self._set_datalayer_status(
                    section_key,
                    "完成" if res.ok else "失败",
                    "success" if res.ok else "danger",
                )
            elif res is True:
                self._set_datalayer_status(section_key, "完成", "success")
            elif res is False:
                self._set_datalayer_status(section_key, "失败", "danger")
            else:
                running_flags = (
                    "_weather_import_running", "_turbine_import_running", "_terrain_import_running",
                    "_site_import_running", "_element_import_running", "_mapping_import_running",
                    "_cfd_import_running", "_synthesis_import_running", "_offline_export_running",
                    "_roughness_import_running", "_project_import_running",
                    "_curtailment_import_running", "_largepark_import_running",
                )
                if not any(bool(getattr(self, flag, False)) for flag in running_flags):
                    self._set_datalayer_status(section_key, "未运行", "muted")

        button.configure(command=_on_click)

    # 低频数据层入口（环节 key → (方法名, 按钮文案)）：默认折叠进「更多」，点开才显示。
    # 收进字典而不是 if key == 分支：每张卡片的 if 链保持「一个主入口」的原样语义，
    # 主入口按钮金样（datalayer_buttons 计数与接线断言）不因加按钮而变。
    EXTRA_DATALAYER_BUTTONS = {
        "terrain": (("_simple_roughness_data_layer", "⚡ 粗糙度数据层"),),
        "project": (("_simple_project_container_data_layer", "⚡ 工程容器"),),
        "comprehensive": (("_simple_curtailment_data_layer", "⚡ 限功率数据层"),
                          ("_simple_largepark_data_layer", "⚡ 大风场数据层"),),
    }

    @staticmethod
    def _datalayer_toggle_extra(is_open, show, hide):
        """「更多」折叠状态机（pack/unpack 可注入，测试不起 Tk）。

        返回切换后的展开态；show/hide 由调用方注入（真实界面传 frame.pack/.pack_forget，
        测试传计数桩），状态与文案的映射在调用点，展开/收起的判断只有这一处。
        """
        open_next = not is_open
        if open_next:
            show()
        else:
            hide()
        return open_next

    def _build_datalayer_extra_controls(self, section_key, dl_card, dl_actions):
        """低频数据层入口的折叠区：卡片内追加「更多」切换按钮 + 默认隐藏的按钮框。

        折叠交互（默认收起、不持久化，每次启动都收起）：extra_frame 创建后不 pack
        （收起态在布局里根本不存在，不是 disabled 假折叠）；点「更多 ▾」pack 到
        dl_actions 之下并显示本环节的额外按钮，文案变「收起 ▴」，再点 pack_forget 收起。
        低频按钮不进 datalayer_buttons（主入口按钮计数金样不变），但同样包
        _wrap_datalayer_button，让环节徽标照常反映执行状态。

        返回 (extra_frame, more_btn)，无额外入口的环节返回 None。
        """
        extras = self.EXTRA_DATALAYER_BUTTONS.get(section_key)
        if not extras:
            return None
        extra_frame = tk.Frame(dl_card, bg=dl_card["bg"])

        for method_name, text in extras:
            btn = wt_theme.create_flat_button(
                extra_frame, text=text,
                command=getattr(self, method_name, None),
                tone="secondary", font=("Microsoft YaHei UI", 9), padx=10, pady=4)
            btn.pack(side=tk.LEFT, padx=(0, 6))
            self._wrap_datalayer_button(section_key, btn, method_name)

        state = {"open": False}

        def _show_extra():
            # 不用 after=dl_actions 定位：它要求参照框必须已被 pack 管理，徒增依赖。
            # dl_header/dl_actions 在构建时已 pack 且从不 unpack，这里 pack 永远排在
            # 两者之后（pack_forget 再 pack 也一样），视觉位置稳定。
            extra_frame.pack(fill=tk.X, anchor="w", pady=(6, 0))

        def _toggle_more():
            state["open"] = self._datalayer_toggle_extra(
                state["open"], _show_extra, extra_frame.pack_forget)
            more_btn.config(text="收起 ▴" if state["open"] else "更多 ▾")

        more_btn = wt_theme.create_flat_button(
            dl_actions, text="更多 ▾", command=_toggle_more,
            tone="subtle", font=("Microsoft YaHei UI", 8), padx=9, pady=3)
        more_btn.pack(side=tk.LEFT, padx=(6, 0))
        return extra_frame, more_btn

    def _simple_update_path_label(self, section_key):
        w = self._simple_section_widgets.get(section_key)
        if not w:
            return
        path = self.simple_section_vars[section_key]["path"]
        short, parent_dir = self._simple_short_path(path)
        w["path_label"].config(
            text=short,
            fg=self.theme["primary"] if path else "#9ca3af",
        )
        w["dir_label"].config(text=parent_dir or "")
        top_bar = w.get("top_bar")
        if top_bar:
            top_bar.configure(
                bg=self.theme["primary"] if path else self.theme.get("border_dark", "#cbd5e1")
            )
        self._simple_update_badge(section_key)
        self._simple_refresh_summary()

    def _simple_short_path(self, path):
        if not path:
            return "（未设置）", ""
        base = os.path.basename(path)
        if len(base) > 42:
            base = base[:39] + "..."
        return base, os.path.dirname(path)

    def _check_flow_data_readiness(self, path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            rt = data.get("runtimeConfig", {}) if isinstance(data, dict) else {}
            src = str(rt.get("sourceFilePath", "")).strip()
            if src:
                if os.path.exists(src) or any(glob.glob(src)):
                    return True, "数据源就绪"
                else:
                    return False, "数据源待配置"
            return True, "流程就绪"
        except Exception:
            return True, "就绪"

    def _simple_update_badge(self, section_key):
        w = self._simple_section_widgets.get(section_key)
        if not w:
            return
        path = self.simple_section_vars.get(section_key, {}).get("path", "")
        badge = w.get("badge_label")
        data_badge = w.get("data_badge_label")
        if not badge:
            return
        if path and os.path.isfile(path):
            if hasattr(badge, "set_badge"):
                badge.set_badge("已配置", "success")
            else:
                badge.config(text="已配置", fg="#059669")
            if data_badge:
                data_badge.config(text="● 检测中...", fg="#9ca3af")

                def _bg_check(target_path=path, target_sec=section_key):
                    data_ready, data_msg = self._check_flow_data_readiness(target_path)

                    def _update_ui():
                        cur_path = self.simple_section_vars.get(target_sec, {}).get("path", "")
                        if cur_path == target_path:
                            cur_w = self._simple_section_widgets.get(target_sec)
                            if cur_w:
                                cur_data_badge = cur_w.get("data_badge_label")
                                if cur_data_badge:
                                    try:
                                        cur_data_badge.config(
                                            text=f"● {data_msg}",
                                            fg="#059669" if data_ready else "#d97706",
                                        )
                                    except Exception:
                                        pass

                    try:
                        self.root.after(0, _update_ui)
                    except Exception:
                        pass

                threading.Thread(target=_bg_check, daemon=True).start()
        elif path:
            if hasattr(badge, "set_badge"):
                badge.set_badge("文件缺失", "danger")
            else:
                badge.config(text="文件缺失", fg=self.theme["danger"])
            if data_badge:
                data_badge.config(text="", fg="#9ca3af")
        else:
            if hasattr(badge, "set_badge"):
                badge.set_badge("未配置", "muted")
            else:
                badge.config(text="未配置", fg="#9ca3af")
            if data_badge:
                data_badge.config(text="", fg="#9ca3af")

    def _simple_refresh_summary(self):
        if not hasattr(self, "simple_summary_var"):
            return
        total = len(self.SIMPLE_SECTIONS)
        configured = 0
        checked = 0
        missing = 0
        for sec in self.SIMPLE_SECTIONS:
            info = self.simple_section_vars.get(sec["key"], {})
            path = info.get("path", "")
            if path:
                configured += 1
                if not os.path.isfile(path):
                    missing += 1
            enabled_var = info.get("enabled")
            if enabled_var is not None and enabled_var.get():
                checked += 1
        parts = ["已配置 {}/{}".format(configured, total), "勾选 {}/{}".format(checked, total)]
        if missing:
            parts.append("文件缺失 {}".format(missing))
        self.simple_summary_var.set(" · ".join(parts))

    def _simple_enabled_state(self):
        result = {}
        for sec in self.SIMPLE_SECTIONS:
            key = sec["key"]
            enabled_var = self.simple_section_vars.get(key, {}).get("enabled")
            result[key] = bool(enabled_var.get()) if enabled_var is not None else True
        return result

    def _simple_on_toggle(self, section_key):
        self._simple_save_state()
        self._simple_refresh_summary()

    def _simple_toggle_all(self, checked):
        for sec in self.SIMPLE_SECTIONS:
            self.simple_section_vars[sec["key"]]["enabled"].set(checked)
        self._simple_refresh_summary()
        self._simple_save_state()

    def _simple_set_status(self, text, kind="idle"):
        self.simple_status_var.set(text)
        colors = {
            "idle": self.theme["muted"],
            "running": "#1d4ed8",
            "success": "#059669",
            "warning": "#b45309",
            "error": self.theme["danger"],
        }
        self.simple_status_label.config(fg=colors.get(kind, self.theme["muted"]))

    def _simple_save_state(self):
        """将 Simple 相关配置持久化到 launcher_state.json。

        统一委托 _save_launcher_state（唯一全量写入实现）：此前两套实现
        （本方法「读改写」+ _save_launcher_state「全量覆盖」）分别写同一文件，
        字段集不同、异常策略不同，存在字段漂移与互相覆盖风险。
        全量实现已覆盖本方法所需全部字段（simpleModeFlows / simpleModeEnabled /
        simpleModeRemote / projectWorkDir / projectParams / cpVersionOptions /
        turbineTypeOptions / uiMode）。
        保存失败保持静默（原行为），避免打断 Simple 操作。
        """
        try:
            self._save_launcher_state()
        except Exception:
            pass

    def _simple_update_work_dir_label(self):
        """更新工具栏上的项目工作文件夹路径回显。"""
        if not hasattr(self, "simple_workdir_label"):
            return
        path = str(getattr(self, "project_work_dir", "") or "").strip()
        if path and os.path.isdir(path):
            self.simple_workdir_label.config(
                text="📁 {}".format(path),
                fg="#059669",
            )
            self.btn_simple_params.config(state=tk.NORMAL)
            self.btn_simple_clear_workdir.config(state=tk.NORMAL)
        else:
            self.simple_workdir_label.config(text="未指定（按原配置运行）", fg=self.theme["muted"])
            self.btn_simple_params.config(state=tk.DISABLED)
            self.btn_simple_clear_workdir.config(state=tk.DISABLED)

    def _simple_clear_work_dir(self):
        """取消选择项目工作文件夹，回到「未指定（按原配置运行）」状态。"""
        if not str(getattr(self, "project_work_dir", "") or "").strip():
            return
        if not messagebox.askyesno(
            "清除项目文件夹",
            "确定取消选择当前项目文件夹吗？\n清除后运行将恢复为按原流程配置执行，\n同时清除已解析的项目参数信息（测风塔/机位点等）。",
        ):
            return
        self._apply_project_selection("")
        self._simple_set_status("已清除项目文件夹，恢复按原配置运行", "idle")

    def _open_flow_graph(self):
        """打开流程链路可视化窗口（只读），默认示范「发送综合计算」环节。"""
        FlowGraphWindow(self.root, BASE_DIR, default_section="comprehensive",
                        theme=self.theme)

    def _simple_select_work_dir(self):
        """选择市场项目工作文件夹（含 03-WT输入 / 04-WT输出）。"""
        path = self._simple_pick_directory()
        if not path:
            return
        # 选择/解析/参数读取/全部派生状态刷新都收敛到 _apply_project_selection；
        # 任何入口（工具栏、向导、启动恢复）都不再各写一套。
        self._apply_project_selection(path)
        self._simple_set_status("已选择项目文件夹：{}".format(path), "idle")

    def _simple_pick_directory(self):
        """自绘目录选择对话框。

        不用 filedialog.askdirectory：本进程已声明 Per-Monitor DPI Aware V2，
        在部分 Windows + Tk 8.6 组合下原生目录对话框会出现“弹不出 / 主线程挂起”的
        兼容性问题（askopenfilename/asksaveasfilename 走新版 IFileDialog 不受影响）。
        此处用 Toplevel + 目录列表自行实现，完全绕开原生对话框。
        """
        initial = str(getattr(self, "project_work_dir", "") or "").strip()
        saved_state = wt_ui_state.load("project_dir_picker")
        if not initial or not os.path.isdir(initial):
            last_dir = str(saved_state.get("last_dir") or "").strip()
            if last_dir and os.path.isdir(last_dir):
                initial = last_dir
            else:
                initial = os.path.expanduser("~")
        result = {"path": ""}

        dialog = tk.Toplevel(self.root)
        dialog.title("选择市场项目工作文件夹（含 03-WT输入 / 04-WT输出）")
        dialog.transient(self.root)
        dialog.grab_set()
        saved_geom = saved_state.get("geometry")
        if saved_geom:
            wt_ui_state.apply_window_geometry(dialog, saved_geom)
        else:
            wt_dpi.geometry(dialog, 740, 560)
        dialog.minsize(wt_dpi.scale(600), wt_dpi.scale(440))
        dialog.configure(bg=self.theme["bg"])
        theme = self.theme

        def _save_picker_state():
            try:
                wt_ui_state.save("project_dir_picker", {
                    "geometry": wt_ui_state.capture_window_geometry(dialog),
                    "last_dir": path_var.get().strip(),
                })
            except Exception:
                pass

        path_var = tk.StringVar(value=initial)

        # ── 1. 顶部快捷跳转芯片栏 ──
        chip_bar = tk.Frame(dialog, bg=theme["bg"])
        chip_bar.pack(fill=tk.X, padx=14, pady=(10, 4))
        tk.Label(
            chip_bar, text="快捷跳转:", font=("Microsoft YaHei UI", 9, "bold"),
            bg=theme["bg"], fg=theme["muted"]
        ).pack(side=tk.LEFT, padx=(0, 6))

        def _jump_to(target_dir):
            if target_dir and os.path.isdir(target_dir):
                path_var.set(target_dir)
                _refresh()

        # 可用盘符
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            drive_root = "{}:\\".format(letter)
            if os.path.isdir(drive_root):
                tk.Button(
                    chip_bar, text="{}: 盘".format(letter),
                    command=lambda d=drive_root: _jump_to(d),
                    bg=theme["secondary"], fg=theme["text"],
                    font=("Microsoft YaHei UI", 8),
                    relief=tk.FLAT, padx=6, pady=2, cursor="hand2"
                ).pack(side=tk.LEFT, padx=2)

        # 桌面快捷
        desktop_path = os.path.join(os.path.expanduser("~"), "Desktop")
        if os.path.isdir(desktop_path):
            tk.Button(
                chip_bar, text="🖥️ 桌面",
                command=lambda: _jump_to(desktop_path),
                bg=theme["secondary"], fg=theme["text"],
                font=("Microsoft YaHei UI", 8),
                relief=tk.FLAT, padx=8, pady=2, cursor="hand2"
            ).pack(side=tk.LEFT, padx=(6, 2))

            # 智能探测桌面下的 WT 工程候选
            desktop_candidates = []
            try:
                for sub in sorted(os.listdir(desktop_path)):
                    sub_full = os.path.join(desktop_path, sub)
                    if os.path.isdir(sub_full) and (
                        os.path.isdir(os.path.join(sub_full, "03-WT输入")) or
                        os.path.isdir(os.path.join(sub_full, "04-WT输出"))
                    ):
                        desktop_candidates.append(sub_full)
            except OSError:
                pass
            for cand in desktop_candidates[:2]:
                cand_name = os.path.basename(cand)
                chip_text = "⚡ {}…".format(cand_name[:10]) if len(cand_name) > 10 else "⚡ {}".format(cand_name)
                tk.Button(
                    chip_bar, text=chip_text,
                    command=lambda d=cand: _jump_to(d),
                    bg="#ecfdf5", fg="#059669",
                    font=("Microsoft YaHei UI", 8, "bold"),
                    relief=tk.FLAT, padx=8, pady=2, cursor="hand2"
                ).pack(side=tk.LEFT, padx=2)

        # ── 2. 路径输入与导航栏 ──
        top_row = tk.Frame(dialog, bg=theme["bg"])
        top_row.pack(fill=tk.X, padx=14, pady=(4, 4))
        tk.Label(top_row, text="当前路径", width=8, anchor="w",
                 bg=theme["bg"], fg=theme["text"], font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
        entry = tk.Entry(top_row, textvariable=path_var, font=("Microsoft YaHei UI", 10),
                         bg=theme["card"], fg=theme["text"], relief=tk.FLAT, bd=0,
                         highlightthickness=1, highlightbackground=theme.get("border", "#d7e0ee"))
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=3)

        # ── 3. 目录列表容器 ──
        list_wrap = tk.Frame(dialog, bg=theme["bg"])
        list_wrap.pack(fill=tk.BOTH, expand=True, padx=14, pady=(4, 4))
        listbox = tk.Listbox(
            list_wrap, font=("Microsoft YaHei UI", 10), bg=theme["card"], fg=theme["text"],
            selectbackground=theme["primary"], selectforeground="#ffffff", activestyle="none",
            relief=tk.FLAT, bd=0, highlightthickness=1, highlightbackground=theme.get("border", "#d7e0ee"),
        )
        scroll = tk.Scrollbar(list_wrap, orient=tk.VERTICAL, command=listbox.yview, relief=tk.FLAT)
        listbox.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # ── 4. 合规性即时探针 (Live Compliance Badge) ──
        badge_frame = tk.Frame(dialog, bg=theme["bg"])
        badge_frame.pack(fill=tk.X, padx=14, pady=(4, 2))
        badge_icon = tk.Label(badge_frame, text="●", font=("Microsoft YaHei UI", 10), bg=theme["bg"], fg=theme["muted"])
        badge_icon.pack(side=tk.LEFT, padx=(0, 4))
        badge_text = tk.Label(
            badge_frame, text="正在检测目录…", font=("Microsoft YaHei UI", 9),
            bg=theme["bg"], fg=theme["muted"], anchor="w"
        )
        badge_text.pack(side=tk.LEFT, fill=tk.X, expand=True)

        def _update_compliance_badge(target_dir, is_selected_child=False):
            prefix = "所选子目录：" if is_selected_child else "当前目录："
            if not target_dir or not os.path.isdir(target_dir):
                badge_icon.config(fg=theme.get("danger", "#dc2626"))
                badge_text.config(text="{}目录不存在或无法访问".format(prefix), fg=theme.get("danger", "#dc2626"))
                return
            try:
                diag = wt_project_workdir_parser.diagnose_project_work_dir(target_dir)
                if diag.get("input_root_exists") and diag.get("output_root_exists"):
                    counts = diag.get("file_counts") or {}
                    info_str = " (含 {} txt, {} wtg, {} tif)".format(
                        counts.get("txt", 0), counts.get("wtg", 0), counts.get("tif", 0)
                    ) if counts else ""
                    badge_icon.config(fg="#059669")
                    badge_text.config(text="{}✓ 标准项目目录（含 03-WT输入 与 04-WT输出{}）".format(prefix, info_str), fg="#059669")
                elif diag.get("input_root_exists"):
                    badge_icon.config(fg="#b45309")
                    badge_text.config(text="{}⚠️ 包含 03-WT输入（未发现 04-WT输出，运行时可自动生成）".format(prefix), fg="#b45309")
                elif diag.get("output_root_exists"):
                    badge_icon.config(fg="#b45309")
                    badge_text.config(text="{}⚠️ 包含 04-WT输出（缺少 03-WT输入）".format(prefix), fg="#b45309")
                else:
                    badge_icon.config(fg=theme["muted"])
                    badge_text.config(text="{}普通文件夹（未检测到 03-WT输入 / 04-WT输出）".format(prefix), fg=theme["muted"])
            except Exception as exc:
                badge_icon.config(fg=theme["muted"])
                badge_text.config(text="{}检测异常: {}".format(prefix, exc), fg=theme["muted"])

        def _normalize_dir_path(p):
            p = str(p or "").strip()
            if not p:
                return os.path.expanduser("~")
            # 盘符根目录（如 "D:" 或 "D:\"）必须保留反斜杠，避免被转成 Windows 驱动器相对路径
            if len(p) == 2 and p[1] == ":":
                return p + "\\"
            p_stripped = p.rstrip("\\/")
            if len(p_stripped) == 2 and p_stripped[1] == ":":
                return p_stripped + "\\"
            return p_stripped or "\\"

        def _refresh():
            cur = _normalize_dir_path(path_var.get())
            entries = []
            try:
                if cur and os.path.isdir(cur):
                    entries = sorted(
                        d for d in os.listdir(cur)
                        if os.path.isdir(os.path.join(cur, d))
                    )
            except Exception:
                entries = []
            listbox.delete(0, tk.END)
            for d in entries:
                listbox.insert(tk.END, "📁 {}".format(d))
            path_var.set(cur)
            _update_compliance_badge(cur, is_selected_child=False)

        def _get_selected_name():
            sel = listbox.curselection()
            if not sel:
                return None
            item = listbox.get(sel[0])
            return item[2:].strip() if item.startswith("📁 ") else item.strip()

        def _enter():
            name = _get_selected_name()
            if not name:
                return
            cur = _normalize_dir_path(path_var.get())
            path_var.set(_normalize_dir_path(os.path.join(cur, name)))
            _refresh()

        def _go_up():
            cur = os.path.abspath(path_var.get().strip() or os.path.expanduser("~"))
            parent = os.path.dirname(cur)
            if parent and parent != cur:
                path_var.set(_normalize_dir_path(parent))
                _refresh()

        def _on_entry_return(_event=None):
            _refresh()

        def _on_listbox_select(_event=None):
            name = _get_selected_name()
            cur = _normalize_dir_path(path_var.get())
            if name:
                sub_dir = _normalize_dir_path(os.path.join(cur, name))
                _update_compliance_badge(sub_dir, is_selected_child=True)
            else:
                _update_compliance_badge(cur, is_selected_child=False)

        entry.bind("<Return>", _on_entry_return)
        listbox.bind("<<ListboxSelect>>", _on_listbox_select)
        listbox.bind("<Double-Button-1>", lambda _e: _enter())
        listbox.bind("<Return>", lambda _e: _enter())

        tk.Button(top_row, text="↑ 上一级", command=_go_up,
                  bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
                  padx=10, pady=3, cursor="hand2").pack(side=tk.LEFT, padx=(6, 0))
        tk.Button(top_row, text="⟳ 刷新", command=_refresh,
                  bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
                  padx=8, pady=3, cursor="hand2").pack(side=tk.LEFT, padx=(4, 0))

        def _ok():
            path = _normalize_dir_path(path_var.get())
            if not path or not os.path.isdir(path):
                messagebox.showwarning("提示", "目录不存在：\n{}".format(path), parent=dialog)
                return
            # 校验是否为市场项目工作文件夹（含 03-WT输入 / 04-WT输出 子目录）
            input_root = os.path.join(path, "03-WT输入")
            output_root = os.path.join(path, "04-WT输出")
            if not os.path.isdir(input_root) and not os.path.isdir(output_root):
                if not messagebox.askyesno(
                    "目录结构提示",
                    "所选目录下未找到 03-WT输入 / 04-WT输出 子目录：\n{}\n\n"
                    "确定要将此目录作为「项目工作文件夹」吗？\n"
                    "（通常应该选择包含 03-WT输入 的项目根目录，"
                    "而非其上级目录如 Desktop）".format(path),
                    parent=dialog,
                ):
                    return
            result["path"] = path
            _save_picker_state()
            dialog.destroy()

        def _cancel():
            _save_picker_state()
            dialog.destroy()

        def _on_close():
            _save_picker_state()
            dialog.destroy()

        # ── 5. 底部操作栏 ──
        bottom = tk.Frame(dialog, bg=theme["bg"])
        bottom.pack(fill=tk.X, padx=14, pady=(6, 12))
        tk.Button(
            bottom, text="选择此目录", command=_ok,
            bg="#059669", fg="white", font=("Microsoft YaHei UI", 10, "bold"),
            relief=tk.FLAT, padx=20, pady=6, cursor="hand2"
        ).pack(side=tk.LEFT)
        tk.Button(
            bottom, text="进入子目录", command=_enter,
            bg=theme["secondary"], fg=theme["text"], font=("Microsoft YaHei UI", 9),
            relief=tk.FLAT, padx=12, pady=6, cursor="hand2"
        ).pack(side=tk.LEFT, padx=(8, 0))
        tk.Button(
            bottom, text="取消", command=_cancel,
            bg=theme["secondary"], fg=theme["text"], font=("Microsoft YaHei UI", 9),
            relief=tk.FLAT, padx=14, pady=6, cursor="hand2"
        ).pack(side=tk.RIGHT)

        dialog.protocol("WM_DELETE_WINDOW", _on_close)
        _refresh()
        self.root.wait_window(dialog)
        return result["path"] or ""

    def _simple_edit_project_params(self):
        """编辑项目计算参数（人工确认项：半径 / CFD网格 / Cp版本 / 测风对象 / 50年风速）。"""
        if not str(getattr(self, "project_work_dir", "") or "").strip():
            messagebox.showinfo("提示", "请先选择项目工作文件夹。")
            return
        # 按环节分组，便于辨识：(标题, 字段列表, 说明文字)
        sections = [
            ("空间计算域与建模范围（自动推导 / 支持人工修改）", [
                ("domainCenterX", "建模中心 X"),
                ("domainCenterY", "建模中心 Y"),
                ("radius", "计算域半径 R (m)"),
                ("domainNwX", "绘图西北角 X"),
                ("domainNwY", "绘图西北角 Y"),
                ("domainSeX", "绘图东南角 X"),
                ("domainSeY", "绘图东南角 Y"),
                ("domainOuterRadius", "规范外圆半径 (m)"),
            ], "基于机位点与测风塔坐标自动推导（2500m 缓冲正方形与外接圆），修改后可直接覆盖"),
            ("新建风机类型", [
                ("turbineType", "风机类型/型号"),
            ], "同时用于发送综合计算的「全文检索」检索并选中风机型号"),
            ("发送 CFD 计算", [
                ("cfdHRes", "CFD 水平分辨率"),
                ("cfdBuf", "CFD 边界缓冲"),
                ("cfdMax", "CFD 最大网格"),
                ("cfdMin", "CFD 最小网格"),
            ], None),
            ("发送综合计算", [
                ("cpVersion", "Cp 版本"),
                ("mastId", "测风对象编号"),
                ("wind50", "50年回归风速"),
                ("elevation", "海拔 (m)"),
                ("airDensity", "空气密度 (kg/m³)"),
            ], None),
        ]
        saved_state = wt_ui_state.load("project_params_dialog")
        saved_geom = saved_state.get("geometry")
        saved_tab = saved_state.get("active_tab", 0)

        dialog = tk.Toplevel(self.root)
        dialog.title("项目计算参数（人工确认与空间推导）")
        dialog.transient(self.root)
        dialog.grab_set()
        if saved_geom:
            wt_ui_state.apply_window_geometry(dialog, saved_geom)
        else:
            wt_dpi.geometry(dialog, 840, 860)
        dialog.minsize(wt_dpi.scale(700), wt_dpi.scale(640))
        dialog.configure(bg=self.theme["bg"])
        theme = self.theme

        def _save_params_dialog_state():
            try:
                active_idx = notebook.index(notebook.select()) if notebook.tabs() else 0
                wt_ui_state.save("project_params_dialog", {
                    "geometry": wt_ui_state.capture_window_geometry(dialog),
                    "active_tab": int(active_idx),
                })
            except Exception:
                pass

        notebook = ttk.Notebook(dialog)
        notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=(10, 2))

        # ── 标签页 1：人工确认参数（表单支持滚动）──
        confirm_tab = tk.Frame(notebook, bg=self.theme["bg"])
        notebook.add(confirm_tab, text="① 人工确认与空间参数")

        tab1_canvas = tk.Canvas(confirm_tab, bg=self.theme["bg"], highlightthickness=0)
        tab1_scroll = tk.Scrollbar(confirm_tab, orient=tk.VERTICAL, command=tab1_canvas.yview, relief=tk.FLAT)
        form_wrapper = tk.Frame(tab1_canvas, bg=self.theme["bg"])
        tab1_win = tab1_canvas.create_window((0, 0), window=form_wrapper, anchor="nw")

        _tab1_sr_scheduled = [False]

        def _schedule_tab1_scrollregion():
            if _tab1_sr_scheduled[0]:
                return
            _tab1_sr_scheduled[0] = True

            def _apply():
                _tab1_sr_scheduled[0] = False
                try:
                    tab1_canvas.configure(scrollregion=tab1_canvas.bbox("all"))
                except Exception:
                    pass

            tab1_canvas.after_idle(_apply)

        def _on_tab1_form_configure(_e=None):
            _schedule_tab1_scrollregion()

        def _on_tab1_canvas_configure(_e=None):
            new_w = tab1_canvas.winfo_width()
            if new_w > 0 and new_w != getattr(tab1_canvas, "_last_width", -1):
                tab1_canvas._last_width = new_w
                tab1_canvas.itemconfig(tab1_win, width=new_w)

        form_wrapper.bind("<Configure>", _on_tab1_form_configure)
        tab1_canvas.bind("<Configure>", _on_tab1_canvas_configure)
        tab1_canvas.configure(yscrollcommand=tab1_scroll.set)
        tab1_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        tab1_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        _WHEEL_ROUTER.register(tab1_canvas)
        _WHEEL_ROUTER.bind_root(dialog)

        entries = {}
        tk.Label(
            form_wrapper, text="项目计算参数配置", font=("Microsoft YaHei UI", 12, "bold"),
            bg=self.theme["bg"], fg=self.theme["text"],
        ).pack(pady=(10, 2))
        tk.Label(
            form_wrapper, text="按业务环节卡片化排布；空间计算域自动推导并预填，支持人工直接微调后保存",
            font=("Microsoft YaHei UI", 9), bg=self.theme["bg"], fg=self.theme["muted"],
        ).pack(pady=(0, 6))
        form = tk.Frame(form_wrapper, bg=self.theme["bg"])
        form.pack(fill=tk.BOTH, expand=True, padx=14)

        # ── 标签页 2：解析参数（加载项目文件夹时自动解析，只读）──
        parsed_tab = tk.Frame(notebook, bg=self.theme["bg"])
        notebook.add(parsed_tab, text="② 解析参数（只读）")
        self._build_parsed_params_view(parsed_tab)

        if saved_tab and 0 <= saved_tab < len(notebook.tabs()):
            try:
                notebook.select(saved_tab)
            except Exception:
                pass

        current = dict(getattr(self, "project_params", {}) or {})
        parsed_info = getattr(self, "parsed_project_info", None) or {}
        # 自动预填空间计算域字段（若人工未显式覆盖，使用解析值）
        spatial_defaults = [
            ("domainCenterX", "domain_center_x"),
            ("domainCenterY", "domain_center_y"),
            ("radius", "domain_radius_r"),
            ("domainNwX", "domain_nw_x"),
            ("domainNwY", "domain_nw_y"),
            ("domainSeX", "domain_se_x"),
            ("domainSeY", "domain_se_y"),
            ("domainOuterRadius", "domain_outer_radius"),
        ]
        for p_key, info_key in spatial_defaults:
            if not str(current.get(p_key, "")).strip() and parsed_info.get(info_key):
                current[p_key] = str(parsed_info.get(info_key)).strip()

        combo_widgets = {}

        def _make_card(parent, title, note=None):
            card = tk.LabelFrame(
                parent, text="  {}  ".format(title), font=("Microsoft YaHei UI", 10, "bold"),
                bg=theme["card"], fg=theme["primary"],
                bd=1, relief=tk.GROOVE
            )
            card.pack(fill=tk.X, padx=4, pady=6)
            if note:
                tk.Label(
                    card, text=note, font=("Microsoft YaHei UI", 8),
                    bg=theme["card"], fg=theme["muted"], anchor="w"
                ).pack(fill=tk.X, padx=10, pady=(2, 6))
            return card

        # ── 卡片 1：空间计算域与建模范围 ──
        sp_card = _make_card(
            form, "空间计算域与建模范围（自动推导 / 支持人工修改）",
            note="基于机位点与测风塔坐标自动推导（2500m 缓冲正方形与外接圆），修改后可直接覆盖"
        )
        sp_grid = tk.Frame(sp_card, bg=theme["card"])
        sp_grid.pack(fill=tk.X, padx=10, pady=(0, 8))
        sp_grid.columnconfigure(1, weight=1)
        sp_grid.columnconfigure(3, weight=1)

        def _add_grid_field(grid_parent, r, c, key, label, unit="m"):
            tk.Label(
                grid_parent, text=label, font=("Microsoft YaHei UI", 9),
                bg=theme["card"], fg=theme["text"], anchor="w"
            ).grid(row=r, column=c * 2, sticky="w", padx=(10 if c > 0 else 2, 4), pady=3)
            cell_f = tk.Frame(grid_parent, bg=theme["card"])
            cell_f.grid(row=r, column=c * 2 + 1, sticky="ew", padx=(0, 6), pady=3)
            var = tk.StringVar(value=str(current.get(key, DEFAULT_PROJECT_PARAMS.get(key, ""))))
            entry = tk.Entry(
                cell_f, textvariable=var, font=("Microsoft YaHei UI", 9),
                relief=tk.FLAT, bd=0, highlightthickness=1,
                highlightbackground=theme.get("border", "#d7e0ee"),
                bg="#ffffff", fg=theme["text"]
            )
            entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=3)
            if unit:
                tk.Label(
                    cell_f, text=unit, font=("Microsoft YaHei UI", 8),
                    bg=theme["card"], fg=theme["muted"]
                ).pack(side=tk.LEFT, padx=(4, 0))
            entries[key] = var

        _add_grid_field(sp_grid, 0, 0, "domainCenterX", "建模中心 X", unit="m")
        _add_grid_field(sp_grid, 0, 1, "domainCenterY", "建模中心 Y", unit="m")
        _add_grid_field(sp_grid, 1, 0, "domainNwX", "绘图西北角 X", unit="m")
        _add_grid_field(sp_grid, 1, 1, "domainNwY", "绘图西北角 Y", unit="m")
        _add_grid_field(sp_grid, 2, 0, "domainSeX", "绘图东南角 X", unit="m")
        _add_grid_field(sp_grid, 2, 1, "domainSeY", "绘图东南角 Y", unit="m")
        _add_grid_field(sp_grid, 3, 0, "radius", "计算域半径 R", unit="m")
        _add_grid_field(sp_grid, 3, 1, "domainOuterRadius", "规范外圆半径 Router", unit="m")

        # ── 卡片 2：新建风机类型 ──
        turb_card = _make_card(
            form, "新建风机类型",
            note="同时用于发送综合计算的「全文检索」检索并选中风机型号"
        )
        t_row = tk.Frame(turb_card, bg=theme["card"])
        t_row.pack(fill=tk.X, padx=10, pady=(0, 8))
        tk.Label(t_row, text="风机类型/型号", width=14, anchor="w",
                 bg=theme["card"], fg=theme["text"], font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT)
        turb_var = tk.StringVar(value=str(current.get("turbineType", DEFAULT_PROJECT_PARAMS.get("turbineType", ""))))
        turb_combo = ttk.Combobox(
            t_row, textvariable=turb_var, values=self._simple_option_values("turbineType"),
            state="normal", font=("Microsoft YaHei UI", 9)
        )
        turb_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        combo_widgets["turbineType"] = turb_combo
        entries["turbineType"] = turb_var
        for _btn_text, _btn_width, _btn_cmd in (
            ("＋", 3, lambda: self._simple_add_option("turbineType", turb_var, turb_combo)),
            ("－", 3, lambda: self._simple_remove_current_option("turbineType", turb_var, turb_combo)),
            ("管理", 5, lambda: self._simple_manage_options("turbineType", turb_var, turb_combo)),
        ):
            tk.Button(
                t_row, text=_btn_text, width=_btn_width, cursor="hand2", command=_btn_cmd,
                bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, font=("Microsoft YaHei UI", 8)
            ).pack(side=tk.LEFT, padx=(4, 0))

        # ── 卡片 3：发送 CFD 计算 ──
        cfd_card = _make_card(form, "发送 CFD 计算")
        cfd_grid = tk.Frame(cfd_card, bg=theme["card"])
        cfd_grid.pack(fill=tk.X, padx=10, pady=(0, 8))
        cfd_grid.columnconfigure(1, weight=1)
        cfd_grid.columnconfigure(3, weight=1)
        _add_grid_field(cfd_grid, 0, 0, "cfdHRes", "CFD 水平分辨率", unit="")
        _add_grid_field(cfd_grid, 0, 1, "cfdBuf", "CFD 边界缓冲", unit="")
        _add_grid_field(cfd_grid, 1, 0, "cfdMax", "CFD 最大网格", unit="")
        _add_grid_field(cfd_grid, 1, 1, "cfdMin", "CFD 最小网格", unit="")

        # ── 卡片 4：发送综合计算 ──
        comp_card = _make_card(form, "发送综合计算")
        comp_grid = tk.Frame(comp_card, bg=theme["card"])
        comp_grid.pack(fill=tk.X, padx=10, pady=(0, 8))
        comp_grid.columnconfigure(1, weight=1)
        comp_grid.columnconfigure(3, weight=1)

        # Cp 版本 (row 0, col 0)
        tk.Label(comp_grid, text="Cp 版本", font=("Microsoft YaHei UI", 9),
                 bg=theme["card"], fg=theme["text"], anchor="w").grid(row=0, column=0, sticky="w", padx=(2, 4), pady=3)
        cp_f = tk.Frame(comp_grid, bg=theme["card"])
        cp_f.grid(row=0, column=1, sticky="ew", padx=(0, 6), pady=3)
        cp_var = tk.StringVar(value=str(current.get("cpVersion", DEFAULT_PROJECT_PARAMS.get("cpVersion", ""))))
        cp_combo = ttk.Combobox(
            cp_f, textvariable=cp_var, values=self._simple_option_values("cpVersion"),
            state="normal", font=("Microsoft YaHei UI", 9)
        )
        cp_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        combo_widgets["cpVersion"] = cp_combo
        entries["cpVersion"] = cp_var
        for _btn_text, _btn_width, _btn_cmd in (
            ("＋", 3, lambda: self._simple_add_option("cpVersion", cp_var, cp_combo)),
            ("－", 3, lambda: self._simple_remove_current_option("cpVersion", cp_var, cp_combo)),
            ("管理", 5, lambda: self._simple_manage_options("cpVersion", cp_var, cp_combo)),
        ):
            tk.Button(
                cp_f, text=_btn_text, width=_btn_width, cursor="hand2", command=_btn_cmd,
                bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, font=("Microsoft YaHei UI", 8)
            ).pack(side=tk.LEFT, padx=(3, 0))

        # 测风塔对象编号 (row 0, col 1)
        tk.Label(comp_grid, text="测风对象编号", font=("Microsoft YaHei UI", 9),
                 bg=theme["card"], fg=theme["text"], anchor="w").grid(row=0, column=2, sticky="w", padx=(10, 4), pady=3)
        mast_var = tk.StringVar(value=str(current.get("mastId", DEFAULT_PROJECT_PARAMS.get("mastId", ""))))
        mast_combo = ttk.Combobox(
            comp_grid, textvariable=mast_var, values=list(self.project_mast_ids or []),
            state="normal", font=("Microsoft YaHei UI", 9)
        )
        mast_combo.grid(row=0, column=3, sticky="ew", padx=(0, 6), pady=3)
        combo_widgets["mastId"] = mast_combo
        entries["mastId"] = mast_var

        # 50年风速 / 海拔 / 空气密度
        _add_grid_field(comp_grid, 1, 0, "wind50", "50年回归风速", unit="m/s")
        _add_grid_field(comp_grid, 1, 1, "elevation", "海拔高度", unit="m")
        _add_grid_field(comp_grid, 2, 0, "airDensity", "空气密度", unit="kg/m³")

        # ── 实时操作反馈栏 ──
        feedback_bar = tk.Frame(dialog, bg=theme["bg"])
        feedback_bar.pack(fill=tk.X, padx=14, pady=(4, 2))
        feedback_icon = tk.Label(feedback_bar, text="ℹ", font=("Microsoft YaHei UI", 10), bg=theme["bg"], fg=theme["muted"])
        feedback_icon.pack(side=tk.LEFT, padx=(0, 4))
        feedback_text = tk.Label(
            feedback_bar, text="就绪：可修改参数并保存，或点击重新按坐标计算更新空间域。",
            font=("Microsoft YaHei UI", 9), bg=theme["bg"], fg=theme["muted"], anchor="w"
        )
        feedback_text.pack(side=tk.LEFT, fill=tk.X, expand=True)

        def _save():
            new_params = dict(getattr(self, "project_params", {}) or {})
            for key, var in entries.items():
                value = var.get().strip()
                if value:
                    new_params[key] = value
                else:
                    new_params.pop(key, None)
            self.project_params = new_params
            self._simple_save_state()
            # 同步落到 <项目>/project.params.json：让"读取项目文件夹 + 保存"成为一份
            # 可持久复用的项目参数（此前只写本机 launcher_state，换会话/换机器或远程
            # 队列 worker 都拿不到，表现为"界面设了 Cp 版本，跑起来还是参数表默认值"）
            persist_ok, persist_info = wt_project_workdir_parser.save_project_params_to_work_dir(
                getattr(self, "project_work_dir", "") or "", new_params
            )
            if persist_ok:
                persist_suffix = "，并已写入项目目录 project.params.json"
            elif str(getattr(self, "project_work_dir", "") or "").strip():
                persist_suffix = "（项目目录写入失败：{}）".format(persist_info)
            else:
                persist_suffix = ""
            _save_params_dialog_state()
            dialog.destroy()
            # 手输了下拉列表里没有的值时给个提示，引导用「＋」把它固化成选项
            pending_new = []
            for key in wt_simple_options.OPTION_KIND_KEYS:
                var = entries.get(key)
                if var is None:
                    continue
                value = var.get().strip()
                if value and value not in self._simple_option_values(key):
                    pending_new.append((key, value))
            if pending_new:
                self._simple_set_status(
                    "项目计算参数已保存（{} 项）；{} 不在下拉列表中，可点该行「＋」加入{}".format(
                        len(new_params),
                        "、".join("{}={}".format(wt_simple_options.OPTION_KINDS[k]["title"], v)
                                  for k, v in pending_new),
                        persist_suffix,
                    ),
                    "warning",
                )
            else:
                self._simple_set_status(
                    "项目计算参数已保存（{} 项）{}".format(len(new_params), persist_suffix), "idle"
                )

        def _recalculate_spatial():
            work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
            if not work_dir or not os.path.isdir(work_dir):
                feedback_icon.config(fg=theme.get("danger", "#dc2626"))
                feedback_text.config(text="✗ 未找到有效的项目工作目录", fg=theme.get("danger", "#dc2626"))
                messagebox.showinfo("提示", "未找到有效的项目工作目录。")
                return
            try:
                import wt_spatial_domain_calc
                pts = wt_spatial_domain_calc.parse_points_from_input_dir(os.path.join(work_dir, "03-WT输入"))
                if not pts:
                    feedback_icon.config(fg=theme.get("danger", "#dc2626"))
                    feedback_text.config(text="⚠️ 未在项目 03-WT输入 目录下找到机位点或测风塔坐标文件！", fg=theme.get("danger", "#dc2626"))
                    messagebox.showwarning("提示", "未在项目 03-WT输入 目录下找到机位点或测风塔坐标文件！")
                    return
                calc = wt_spatial_domain_calc.calculate_spatial_domain(pts, buffer_m=2500.0)
                sq = calc["square_domain"]
                cir = calc["circles"]
                if "domainCenterX" in entries: entries["domainCenterX"].set("{:.3f}".format(sq["center_x"]))
                if "domainCenterY" in entries: entries["domainCenterY"].set("{:.3f}".format(sq["center_y"]))
                if "radius" in entries: entries["radius"].set(str(int(round(cir["inner_radius_R"]))))
                if "domainNwX" in entries: entries["domainNwX"].set("{:.1f}".format(sq["nw_corner"]["x"]))
                if "domainNwY" in entries: entries["domainNwY"].set("{:.1f}".format(sq["nw_corner"]["y"]))
                if "domainSeX" in entries: entries["domainSeX"].set("{:.1f}".format(sq["se_corner"]["x"]))
                if "domainSeY" in entries: entries["domainSeY"].set("{:.1f}".format(sq["se_corner"]["y"]))
                if "domainOuterRadius" in entries: entries["domainOuterRadius"].set("{:.1f}".format(cir["outer_radius_Router"]))
                msg = "已基于 {} 个坐标点重新推导完成：边长 {:.1f}m，内圆R {:.0f}m，外圆Router {:.1f}m".format(
                    len(pts), sq["side_length"], cir["inner_radius_R"], cir["outer_radius_Router"]
                )
                feedback_icon.config(fg="#059669")
                feedback_text.config(text="✓ " + msg, fg="#059669")
                messagebox.showinfo("计算完成", msg)
            except Exception as e:
                feedback_icon.config(fg=theme.get("danger", "#dc2626"))
                feedback_text.config(text="✗ 重新推导空间域失败：{}".format(e), fg=theme.get("danger", "#dc2626"))
                messagebox.showerror("计算异常", "重新推导空间域失败：{}".format(e))

        def _inject_to_json():
            try:
                import wt_spatial_domain_calc
                sq_res = {
                    "square_domain": {
                        "center_x": float(entries["domainCenterX"].get().strip() or 0.0),
                        "center_y": float(entries["domainCenterY"].get().strip() or 0.0),
                        "side_length": 0.0,
                        "nw_corner": {
                            "x": float(entries["domainNwX"].get().strip() or 0.0),
                            "y": float(entries["domainNwY"].get().strip() or 0.0),
                        },
                        "se_corner": {
                            "x": float(entries["domainSeX"].get().strip() or 0.0),
                            "y": float(entries["domainSeY"].get().strip() or 0.0),
                        },
                    },
                    "circles": {
                        "inner_radius_R": float(entries["radius"].get().strip() or 0.0),
                        "outer_radius_Router": float(entries["domainOuterRadius"].get().strip() or 0.0),
                    }
                }
                flow_imp = os.path.join(BASE_DIR, "flow_packages", "flow_definition_导入并配置元素.json")
                flow_mod = os.path.join(BASE_DIR, "flow_packages", "flow_definition_创建一个新建模.json")
                res = wt_spatial_domain_calc.inject_into_flow_definitions(
                    sq_res, flow_imp, flow_mod, in_place=True
                )
                feedback_icon.config(fg="#2563eb")
                feedback_text.config(text="✓ 已将空间坐标成功写入流程定义 JSON 文件", fg="#2563eb")
                messagebox.showinfo(
                    "写入成功",
                    "已将当前空间坐标直接写入流程定义 JSON 文件：\n\n" +
                    "1. 导入并配置元素.json:\n   西北角: ({}, {})\n   东南角: ({}, {})\n\n".format(
                        entries['domainNwX'].get(), entries['domainNwY'].get(),
                        entries['domainSeX'].get(), entries['domainSeY'].get()
                    ) +
                    "2. 创建一个新建模.json:\n   中心: ({}, {})\n   半径R: {} m".format(
                        entries['domainCenterX'].get(), entries['domainCenterY'].get(),
                        entries['radius'].get()
                    )
                )
            except Exception as e:
                feedback_icon.config(fg=theme.get("danger", "#dc2626"))
                feedback_text.config(text="✗ 写入流程文件失败：{}".format(e), fg=theme.get("danger", "#dc2626"))
                messagebox.showerror("写入失败", "参数写入流程文件失败：{}".format(e))

        def _cancel():
            _save_params_dialog_state()
            dialog.destroy()

        def _on_close():
            _save_params_dialog_state()
            dialog.destroy()

        dialog.protocol("WM_DELETE_WINDOW", _on_close)

        btn_row = tk.Frame(dialog, bg=self.theme["bg"])
        btn_row.pack(fill=tk.X, padx=14, pady=12)
        tk.Button(btn_row, text="保存参数", command=_save,
                  bg="#059669", fg="white", font=("Microsoft YaHei UI", 10, "bold"),
                  relief=tk.FLAT, padx=16, pady=6, cursor="hand2").pack(side=tk.LEFT)
        tk.Button(btn_row, text="重新按坐标计算", command=_recalculate_spatial,
                  bg=self.theme["primary"], fg="white", font=("Microsoft YaHei UI", 9),
                  relief=tk.FLAT, padx=12, pady=6, cursor="hand2").pack(side=tk.LEFT, padx=6)
        tk.Button(btn_row, text="写入流程文件", command=_inject_to_json,
                  bg="#2563eb", fg="white", font=("Microsoft YaHei UI", 9),
                  relief=tk.FLAT, padx=12, pady=6, cursor="hand2").pack(side=tk.LEFT, padx=6)
        tk.Button(btn_row, text="取消", command=_cancel,
                  bg=self.theme["secondary"], fg=self.theme["text"], font=("Microsoft YaHei UI", 9),
                  relief=tk.FLAT, padx=16, pady=6, cursor="hand2").pack(side=tk.LEFT, padx=6)
        tk.Button(
            btn_row, text="生成测风塔配置文件（自动生成 XML）",
            command=self._generate_mast_config_xml_for_project,
            bg=self.theme["secondary"], fg=self.theme["text"], font=("Microsoft YaHei UI", 9),
            relief=tk.FLAT, padx=12, pady=6, cursor="hand2"
        ).pack(side=tk.RIGHT)

    def _generate_mast_config_xml_for_project(self):
        """人工触发：为项目内全部测风塔生成/覆盖导入配置文件（<塔>配置信息.xml）。

        供 Simple「参数配置」对话框使用：逐塔调用 wt_mast_config_xml 以固定模板
        注入轮毂高度 + tim 实际列名生成配置，写回测风塔数据目录。
        """
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if not work_dir or not os.path.isdir(work_dir):
            messagebox.showinfo("提示", "请先选择项目工作文件夹。")
            return
        project_params = dict(getattr(self, "project_params", {}) or {})
        parsed_list = wt_project_workdir_parser.parse_all_masts(work_dir, project_params)
        if not parsed_list:
            messagebox.showwarning(
                "未生成",
                "未能解析到测风塔数据。\n请确认项目文件夹包含 CFT信息.txt 与各塔测风数据目录。",
            )
            return
        ok = []
        skipped = []
        failed = []
        for parsed in parsed_list:
            rc = (parsed or {}).get("runtime_config") or {}
            mast = str(rc.get("mastName", "") or "").strip() or "(无名塔)"
            hub = str(rc.get("hubHeight", "") or "").strip()
            tim = str(rc.get("mastImportFilePath", "") or "").strip()
            if not hub:
                skipped.append("{}（缺轮毂高度）".format(mast))
                continue
            if not tim or not os.path.isfile(tim):
                skipped.append("{}（未找到 tim 文件）".format(mast))
                continue
            try:
                xml_path = wt_mast_config_xml.save_mast_config_xml(
                    tim, mast, hub, output_dir=os.path.dirname(tim)
                )
            except Exception as exc:
                failed.append("{}（异常：{}）".format(mast, exc))
                continue
            if xml_path:
                ok.append(mast)
                self._append_log("人工生成导入配置 XML: {}".format(xml_path), tag="system")
            else:
                failed.append("{}（tim 第 13 行非标准列头，未生成）".format(mast))
        summary = "成功 {} 塔；跳过 {} 塔；失败 {} 塔".format(len(ok), len(skipped), len(failed))
        self._append_log("生成测风塔配置文件：{}".format(summary), tag="system")
        detail = []
        if ok:
            detail.append("成功：" + "、".join(ok))
        if skipped:
            detail.append("跳过：" + "；".join(skipped))
        if failed:
            detail.append("失败：" + "；".join(failed))
        messagebox.showinfo("生成测风塔配置文件", summary + ("\n\n" + "\n".join(detail) if detail else ""))

    def _build_parsed_params_view(self, parent):
        """构建「解析参数」标签页：展示加载项目文件夹时解析出的测风塔/机位点/文件信息（只读）。"""
        theme = self.theme
        info = getattr(self, "parsed_project_info", None)
        if not info or not isinstance(info, dict):
            diag = getattr(self, "parsed_diag", None) or {}
            lines = ["未解析到项目参数，可能原因："]
            if isinstance(diag, dict):
                err = diag.get("error")
                if err:
                    lines.append("· 解析异常：{}".format(err))
                work_dir = diag.get("work_dir") or str(getattr(self, "project_work_dir", "") or "").strip()
                if work_dir:
                    lines.append("· 当前项目文件夹：{}".format(work_dir))
                for hint in (diag.get("hints") or []):
                    lines.append("· {}".format(hint))
            else:
                lines.append("· 请确认项目文件夹包含 03-WT输入 / 04-WT输出，并重新选择项目文件夹后再打开本窗口")
            tk.Label(
                parent, text="\n".join(lines),
                bg=theme["bg"], fg=theme["muted"], justify=tk.LEFT,
                font=("Microsoft YaHei UI", 10), wraplength=640,
            ).pack(anchor="w", padx=18, pady=(18, 8))
            return

        # 滚动容器，避免内容超出窗口高度
        canvas = tk.Canvas(parent, bg=theme["bg"], highlightthickness=0)
        scrollbar = tk.Scrollbar(parent, orient=tk.VERTICAL, command=canvas.yview, relief=tk.FLAT)
        content = tk.Frame(canvas, bg=theme["bg"])
        canvas_window = canvas.create_window((0, 0), window=content, anchor="nw")

        _sr_scheduled = [False]

        def _on_content_configure(_event=None):
            # after_idle 语义（Tk doc/after.n）：回调在事件队列排空、
            # 无事件可处理时执行一次。Configure 风暴期间不执行，风暴
            # 结束才跑一次 —— 效果即合帧：风暴 N 次触发只做 1 次
            # bbox("all") 全量重算（每帧调用会造成 resize 迟滞）
            if _sr_scheduled[0]:
                return
            _sr_scheduled[0] = True
            def _apply():
                _sr_scheduled[0] = False
                try:
                    canvas.configure(scrollregion=canvas.bbox("all"))
                except Exception:
                    pass
            canvas.after_idle(_apply)

        def _on_canvas_configure(_event=None):
            new_w = canvas.winfo_width()
            if new_w > 0 and new_w != getattr(canvas, "_last_width", -1):
                canvas._last_width = new_w
                canvas.itemconfig(canvas_window, width=new_w)

        content.bind("<Configure>", _on_content_configure)
        canvas.bind("<Configure>", _on_canvas_configure)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        def _info_row(parent_frame, label, value):
            row = tk.Frame(parent_frame, bg=theme["bg"])
            row.pack(fill=tk.X, pady=1)
            tk.Label(row, text=label, width=10, anchor="w",
                     bg=theme["bg"], fg=theme["muted"], font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT)
            tk.Label(row, text=value or "未解析", anchor="w", justify=tk.LEFT,
                     bg=theme["bg"], fg=theme["text"], font=("Microsoft YaHei UI", 9),
                     wraplength=600).pack(side=tk.LEFT, fill=tk.X, expand=True)

        def _section(title):
            frame = tk.LabelFrame(content, text=title, padx=8, pady=6,
                                  bg=theme["bg"], fg=theme["text"], bd=1, relief=tk.GROOVE)
            frame.pack(fill=tk.X, padx=12, pady=6)
            return frame

        # ── 项目信息 ──
        proj = _section("项目信息")
        _info_row(proj, "项目名称", info.get("project_name", ""))
        _info_row(proj, "项目文件夹", info.get("work_dir", ""))
        _info_row(proj, "投影缩写", info.get("projection_abbrev", ""))
        utm = "{}, {}".format(str(info.get("utm_x", "")).strip(), str(info.get("utm_y", "")).strip()).strip(", ")
        _info_row(proj, "UTM 坐标", utm)

        # ── 测风塔信息 ──
        mast = _section("测风塔信息")
        mast_entries = info.get("masts") or []
        if mast_entries:
            tree = ttk.Treeview(mast, columns=("name", "lon", "lat", "elev", "hub", "utm_x", "utm_y"),
                                show="headings", height=min(6, max(1, len(mast_entries))))
            for col, title, width in (
                ("name", "名称", 90), ("lon", "经度", 80), ("lat", "纬度", 80),
                ("elev", "海拔", 60), ("hub", "轮毂高", 70),
                ("utm_x", "UTM X", 100), ("utm_y", "UTM Y", 100),
            ):
                tree.heading(col, text=title)
                tree.column(col, width=width, minwidth=50, anchor="center")
            for ent in mast_entries:
                tree.insert("", tk.END, values=(
                    ent.get("mastName", ""), ent.get("longitude", ""), ent.get("latitude", ""),
                    ent.get("elevation", ""), ent.get("hubHeight", ""),
                    ent.get("utmX", ""), ent.get("utmY", ""),
                ))
            tree.pack(fill=tk.X)
            _info_row(mast, "数据来源", info.get("cft_info_file", ""))
        else:
            mast_ids = info.get("mast_ids") or []
            if mast_ids:
                _info_row(mast, "测风塔编号", "、".join(str(i) for i in mast_ids))

        # ── 气象数据文件（全部测风塔的 tim/TI/TISD）──
        mast_data = info.get("mast_data") or []
        if mast_data:
            mdata = _section("气象数据文件")
            mtree = ttk.Treeview(mdata, columns=("name", "tim", "ti", "tis"),
                                 show="headings", height=min(6, max(1, len(mast_data))))
            mtree.heading("name", text="测风塔")
            mtree.column("name", width=80, minwidth=60, anchor="center")
            mtree.heading("tim", text="主数据 (tim)")
            mtree.column("tim", width=250, minwidth=120, anchor="w")
            mtree.heading("ti", text="湍流强度 (TI)")
            mtree.column("ti", width=200, minwidth=100, anchor="w")
            mtree.heading("tis", text="湍流相对标准偏差 (TISD)")
            mtree.column("tis", width=200, minwidth=100, anchor="w")
            for md in mast_data:
                mtree.insert("", tk.END, values=(
                    md.get("mastName", ""), md.get("tim", ""), md.get("ti", ""), md.get("tis", ""),
                ))
            mtree.pack(fill=tk.X)
        else:
            mdata_fallback = _section("气象数据文件")
            _info_row(mdata_fallback, "主数据 (tim)", info.get("mast_tim", ""))
            _info_row(mdata_fallback, "湍流强度 (TI)", info.get("mast_ti", ""))
            _info_row(mdata_fallback, "湍流相对标准偏差 (TISD)", info.get("mast_tis", ""))

        # ── 风机类型 / 功率曲线（机型 / 性能曲线版本）──
        turb = _section("风机类型 / 功率曲线")
        _info_row(turb, "机型", info.get("turbine_type", ""))
        _info_row(turb, "性能曲线版本", info.get("cp_version", ""))
        _info_row(turb, "风轮直径 (m)", info.get("rotor_diameter", ""))
        _info_row(turb, "制造商", info.get("turbine_manufacturer", ""))
        _info_row(turb, "功率曲线文件", info.get("turbine_curve", ""))

        # ── 机位点信息 ──
        turb_pos = _section("机位点信息")
        turbines = info.get("turbines") or []
        if turbines:
            _info_row(turb_pos, "机位点编号", "、".join(str(t.get("name", "")) for t in turbines if t.get("name")))
        _info_row(turb_pos, "坐标文件", info.get("turbine_pos_file", ""))

        # ── 解析到的文件 ──
        files = _section("解析到的文件")
        _info_row(files, "地形图", info.get("terrain_file", ""))
        _info_row(files, "输出目录", info.get("output_dir", ""))
        _info_row(files, "输出分目录", "、".join(str(m) for m in (info.get("output_masts") or [])))

        # ── 空间计算域与双圆包络 ──
        sp = info.get("spatial_domain") or {}
        sp_frame = _section("空间计算域与双圆包络（Buffer 2500m）")
        if sp:
            ext = sp.get("extremes") or {}
            raw_b = sp.get("raw_bounding_box") or {}
            sq_d = sp.get("square_domain") or {}
            cir_d = sp.get("circles") or {}
            w_pt = ext.get("west_min_x") or {}
            e_pt = ext.get("east_max_x") or {}
            s_pt = ext.get("south_min_y") or {}
            n_pt = ext.get("north_max_y") or {}
            _info_row(sp_frame, "极西元素 (Min X)", f"{w_pt.get('name', '')} (X={w_pt.get('x', '')}, Y={w_pt.get('y', '')})")
            _info_row(sp_frame, "极东元素 (Max X)", f"{e_pt.get('name', '')} (X={e_pt.get('x', '')}, Y={e_pt.get('y', '')})")
            _info_row(sp_frame, "极南元素 (Min Y)", f"{s_pt.get('name', '')} (X={s_pt.get('x', '')}, Y={s_pt.get('y', '')})")
            _info_row(sp_frame, "极北元素 (Max Y)", f"{n_pt.get('name', '')} (X={n_pt.get('x', '')}, Y={n_pt.get('y', '')})")
            _info_row(sp_frame, "原始要素跨度", f"东西向 ΔX={raw_b.get('span_x', 0):.2f} m, 南北向 ΔY={raw_b.get('span_y', 0):.2f} m")
            nw_pt = sq_d.get("nw_corner") or {}
            se_pt = sq_d.get("se_corner") or {}
            _info_row(sp_frame, "正方形边长 (L)", f"{sq_d.get('side_length', 0):.2f} m ({sq_d.get('side_length', 0)/1000.0:.3f} km)")
            _info_row(sp_frame, "中心坐标 (Xc, Yc)", f"({sq_d.get('center_x', '')}, {sq_d.get('center_y', '')})")
            _info_row(sp_frame, "绘图西北角 (NW)", f"X={nw_pt.get('x', '')}, Y={nw_pt.get('y', '')}")
            _info_row(sp_frame, "绘图东南角 (SE)", f"X={se_pt.get('x', '')}, Y={se_pt.get('y', '')}")
            _info_row(sp_frame, "WT 内圆半径 (R)", f"{cir_d.get('inner_radius_R', '')} m (正方形外接圆)")
            _info_row(sp_frame, "WT 规范外圆半径", f"{cir_d.get('outer_radius_Router', '')} m (风程标准 Router=1.2*√2*R+2000m)")
        elif info.get("domain_center_x"):
            _info_row(sp_frame, "中心坐标 (Xc, Yc)", f"({info.get('domain_center_x', '')}, {info.get('domain_center_y', '')})")
            _info_row(sp_frame, "绘图西北角 (NW)", f"X={info.get('domain_nw_x', '')}, Y={info.get('domain_nw_y', '')}")
            _info_row(sp_frame, "绘图东南角 (SE)", f"X={info.get('domain_se_x', '')}, Y={info.get('domain_se_y', '')}")
            _info_row(sp_frame, "WT 内圆半径 (R)", f"{info.get('domain_radius_r', '')} m")
            _info_row(sp_frame, "WT 规范外圆半径", f"{info.get('domain_outer_radius', '')} m")
        else:
            _info_row(sp_frame, "状态", "未解析到机位点或测风塔坐标")

    # ── 下拉选项（Cp 版本 / 风机类型型号）的新建、删除与管理 ────────────────
    # 规则本体在 wt_simple_options（纯函数、可单测）；这里只做「取列表 → 调规则 →
    # 写回并持久化 → 同步界面」的接线，避免把业务判断散落在 GUI 代码里。

    def _simple_option_values(self, kind):
        """取指定字段当前的下拉选项列表（返回副本，避免调用方误改内部状态）。"""
        meta = wt_simple_options.OPTION_KINDS.get(kind) or {}
        return list(getattr(self, meta.get("attr", ""), []) or [])

    def _simple_set_option_values(self, kind, options):
        """写回选项列表（规范化去重）并持久化到 launcher_state。"""
        meta = wt_simple_options.OPTION_KINDS.get(kind) or {}
        attr = meta.get("attr")
        if not attr:
            return
        setattr(self, attr, wt_simple_options.normalize_options(options))
        try:
            self._simple_save_state()
        except Exception:
            pass

    def _simple_refresh_option_combo(self, kind, combo):
        """把最新选项同步进 Combobox。

        原实现只在构建时把 values 传一次快照，新增/删除后下拉列表不会变，
        必须关掉弹窗重开才生效；这里改为每次变更后立即刷新。
        """
        options = self._simple_option_values(kind)
        if combo is not None:
            try:
                combo.configure(values=options)
            except Exception:
                pass
        return options

    def _simple_report_option_result(self, kind, status, value="", count=1):
        """把结果码写到 Simple 状态栏（文案与配色都取自 wt_simple_options）。"""
        self._simple_set_status(
            wt_simple_options.describe_result(kind, status, value, count),
            wt_simple_options.status_kind_for(status),
        )

    def _simple_confirm_remove_options(self, kind, values, target_var=None):
        """删除前二次确认：列出待删项、说明是否清空当前字段、说明影响范围。"""
        meta = wt_simple_options.OPTION_KINDS.get(kind) or {}
        current = str(target_var.get() or "").strip() if target_var is not None else ""
        lines = ["确定从「{}」下拉选项中删除以下 {} 项吗？".format(
            meta.get("title", "下拉选项"), len(values))]
        lines.append("")
        lines.extend("  · {}".format(value) for value in values)
        lines.append("")
        if current and current in values:
            lines.append("注意：当前字段正在使用该值，删除后字段将被清空。")
        lines.append("（下拉选项列表为全局配置，对本机所有项目生效）")
        return bool(messagebox.askyesno("删除下拉选项", "\n".join(lines)))

    def _simple_remove_options(self, kind, values, target_var=None, combo=None, confirm=True):
        """从下拉选项中删除若干项。

        :return: 是否真的发生了删除（调用方据此决定后续动作）。
        """
        if not wt_simple_options.OPTION_KINDS.get(kind):
            return False
        cleaned_values = []
        for item in values or ():
            cleaned = wt_simple_options.clean_value(item)
            if cleaned and cleaned not in cleaned_values:
                cleaned_values.append(cleaned)
        if not cleaned_values:
            messagebox.showinfo("提示", "请先选择要删除的选项。")
            return False
        options, status = wt_simple_options.remove_options(
            self._simple_option_values(kind), cleaned_values)
        if status != wt_simple_options.RESULT_REMOVED:
            messagebox.showinfo(
                "提示", wt_simple_options.describe_result(kind, status, cleaned_values[0]))
            return False
        if confirm and not self._simple_confirm_remove_options(kind, cleaned_values, target_var):
            return False
        self._simple_set_option_values(kind, options)
        self._simple_refresh_option_combo(kind, combo)
        # 被删掉的选项若正是当前字段的值，字段一并清空（确认框里已提示）
        current = str(target_var.get() or "").strip() if target_var is not None else ""
        if current and current in cleaned_values:
            target_var.set("")
        self._simple_report_option_result(
            kind, wt_simple_options.RESULT_REMOVED, cleaned_values[0], len(cleaned_values))
        return True

    def _simple_add_option(self, kind, target_var=None, combo=None):
        """新建一个下拉选项：输入 → 校验 → 入库 → 同步下拉框 → 持久化。"""
        meta = wt_simple_options.OPTION_KINDS.get(kind)
        if not meta:
            return
        # 预填当前字段值：多数场景是「微调已有取值后固化成新选项」
        initial = str(target_var.get() or "").strip() if target_var is not None else ""
        value = simpledialog.askstring(
            "新建{}".format(meta["title"]), meta["prompt"],
            initialvalue=initial, parent=self.root,
        )
        if value is None:  # 用户取消
            return
        options, status = wt_simple_options.add_option(self._simple_option_values(kind), value)
        if status in (wt_simple_options.RESULT_EMPTY, wt_simple_options.RESULT_TOO_LONG):
            messagebox.showinfo("提示", wt_simple_options.describe_result(kind, status))
            return
        cleaned = wt_simple_options.clean_value(value)
        if status == wt_simple_options.RESULT_ADDED:
            self._simple_set_option_values(kind, options)
        self._simple_refresh_option_combo(kind, combo)
        if target_var is not None and cleaned:
            target_var.set(cleaned)
        self._simple_report_option_result(kind, status, cleaned)

    def _simple_remove_current_option(self, kind, target_var=None, combo=None):
        """删除下拉框中当前选中的选项（－ 按钮）。"""
        meta = wt_simple_options.OPTION_KINDS.get(kind)
        if not meta:
            return False
        value = str(target_var.get() or "").strip() if target_var is not None else ""
        if not value:
            messagebox.showinfo("提示", "请先在下拉框中选择要删除的{}。".format(meta["title"]))
            return False
        return self._simple_remove_options(kind, [value], target_var, combo)

    def _simple_manage_options(self, kind, target_var=None, combo=None):
        """下拉选项管理对话框：新建 / 重命名 / 删除（支持多选）/ 上移下移 / 恢复默认。

        所有编辑即时写回 LauncherApp 的选项列表与 launcher_state，并同步主对话框的
        Combobox，避免「改完还要重开弹窗才生效」。
        """
        meta = wt_simple_options.OPTION_KINDS.get(kind)
        if not meta:
            return
        theme = self.theme
        defaults_set = set(meta.get("defaults", ()))
        dialog = tk.Toplevel(self.root)
        dialog.title("管理下拉预设 — {}".format(meta["title"]))
        dialog.transient(self.root)
        dialog.grab_set()
        wt_dpi.geometry(dialog, 640, 600)
        dialog.minsize(wt_dpi.scale(560), wt_dpi.scale(500))
        dialog.configure(bg=theme.get("bg", "#f8fafc"))

        container = tk.Frame(dialog, bg=theme.get("bg", "#f8fafc"), padx=16, pady=14)
        container.pack(fill=tk.BOTH, expand=True)

        # ── 顶栏标题与统计徽标 ──
        header_frame = tk.Frame(container, bg=theme.get("bg", "#f8fafc"))
        header_frame.pack(fill=tk.X, pady=(0, 8))

        tk.Label(
            header_frame,
            text="🏷️ {} 预设管理".format(meta["title"]),
            font=("Microsoft YaHei UI", 12, "bold"),
            bg=theme.get("bg", "#f8fafc"),
            fg=theme.get("text", "#1f2d3d"),
        ).pack(side=tk.LEFT)

        stats_var = tk.StringVar(value="")
        stats_label = tk.Label(
            header_frame,
            textvariable=stats_var,
            font=("Microsoft YaHei UI", 9),
            bg=theme.get("card", "#ffffff"),
            fg=theme.get("primary", "#2563eb"),
            padx=8,
            pady=2,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=theme.get("border", "#e2e8f0"),
        )
        stats_label.pack(side=tk.RIGHT)

        # ── 快捷操作卡片（即时筛选 + 内联快速添加） ──
        action_card = tk.Frame(
            container,
            bg=theme.get("card", "#ffffff"),
            padx=12,
            pady=10,
            highlightthickness=1,
            highlightbackground=theme.get("border", "#e2e8f0"),
        )
        action_card.pack(fill=tk.X, pady=(0, 10))
        action_card.columnconfigure(1, weight=1)
        action_card.columnconfigure(3, weight=1)

        # 筛选栏
        tk.Label(
            action_card,
            text="🔍 筛选",
            font=("Microsoft YaHei UI", 9),
            bg=theme.get("card", "#ffffff"),
            fg=theme.get("muted", "#64748b"),
        ).grid(row=0, column=0, sticky="w", padx=(0, 6), pady=2)

        search_var = tk.StringVar()
        search_entry = tk.Entry(
            action_card,
            textvariable=search_var,
            font=("Microsoft YaHei UI", 9),
            relief=tk.FLAT,
            bd=0,
            highlightthickness=1,
            highlightbackground=theme.get("border", "#e2e8f0"),
            bg=theme.get("bg", "#f8fafc"),
        )
        search_entry.grid(row=0, column=1, sticky="ew", padx=(0, 6), pady=2, ipady=3)

        def _clear_search():
            search_var.set("")
            search_entry.focus_set()

        wt_theme.create_flat_button(
            action_card,
            "✕ 清除",
            _clear_search,
            tone="secondary",
            font=("Microsoft YaHei UI", 8),
            padx=6,
            pady=2,
        ).grid(row=0, column=2, padx=(0, 12), pady=2)

        # 快速添加栏
        tk.Label(
            action_card,
            text="➕ 新增",
            font=("Microsoft YaHei UI", 9),
            bg=theme.get("card", "#ffffff"),
            fg=theme.get("muted", "#64748b"),
        ).grid(row=0, column=3, sticky="w", padx=(0, 6), pady=2)

        add_var = tk.StringVar()
        add_entry = tk.Entry(
            action_card,
            textvariable=add_var,
            font=("Microsoft YaHei UI", 9),
            relief=tk.FLAT,
            bd=0,
            highlightthickness=1,
            highlightbackground=theme.get("border", "#e2e8f0"),
            bg=theme.get("bg", "#f8fafc"),
        )
        add_entry.grid(row=0, column=4, sticky="ew", padx=(0, 6), pady=2, ipady=3)

        # ── 选项列表区 ──
        list_card = tk.Frame(
            container,
            bg=theme.get("card", "#ffffff"),
            highlightthickness=1,
            highlightbackground=theme.get("border", "#e2e8f0"),
        )
        list_card.pack(fill=tk.BOTH, expand=True)

        listbox = tk.Listbox(
            list_card,
            selectmode=tk.EXTENDED,
            activestyle="none",
            exportselection=False,
            font=("Microsoft YaHei UI", 9),
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            bg=theme.get("card", "#ffffff"),
            fg=theme.get("text", "#1f2d3d"),
            selectbackground=theme.get("primary", "#2563eb"),
            selectforeground="#ffffff",
        )
        scroll = ttk.Scrollbar(list_card, orient=tk.VERTICAL, command=listbox.yview)
        listbox.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=4, pady=4)

        # ── 状态与提示区 ──
        status_var = tk.StringVar(value="")
        status_label = tk.Label(
            container,
            textvariable=status_var,
            font=("Microsoft YaHei UI", 9),
            bg=theme.get("bg", "#f8fafc"),
            fg=theme.get("muted", "#64748b"),
            justify=tk.LEFT,
            anchor="w",
            wraplength=580,
        )
        status_label.pack(anchor="w", fill=tk.X, pady=(6, 4))

        # 当前展示列表与原始真实选项的对应缓存
        displayed_items = []

        def _current_options():
            return self._simple_option_values(kind)

        def _selected():
            sel = listbox.curselection()
            return [displayed_items[i] for i in sel if 0 <= i < len(displayed_items)]

        def _set_local_status(text, kind_name="idle"):
            colors = {
                "idle": theme.get("muted", "#64748b"),
                "success": theme.get("success", "#059669"),
                "warning": theme.get("warning", "#b45309"),
                "error": theme.get("danger", "#dc2626"),
            }
            status_var.set(text)
            status_label.config(fg=colors.get(kind_name, theme.get("muted", "#64748b")))

        def _refresh():
            del displayed_items[:]
            listbox.delete(0, tk.END)
            options = _current_options()
            filter_kw = search_var.get().strip().lower()
            builtin_cnt = sum(1 for x in options if x in defaults_set)
            custom_cnt = len(options) - builtin_cnt
            stats_var.set("共 {} 项（内置 {} / 自定义 {}）".format(len(options), builtin_cnt, custom_cnt))

            for item in options:
                if filter_kw and filter_kw not in item.lower():
                    continue
                displayed_items.append(item)
                tag_label = " [内置]" if item in defaults_set else " [自定义]"
                listbox.insert(tk.END, "  {} {}".format(item, tag_label))

            if filter_kw:
                _set_local_status("筛选中：已匹配 {} / {} 项".format(len(displayed_items), len(options)), "idle")
            elif not options:
                _set_local_status("当前暂无选项，可在上方输入框快速新增或点「恢复默认」。", "warning")
            else:
                _set_local_status("就绪。双击项可重命名，Delete 键删除选中项，拖动或使用上下移调整顺序。", "idle")

        def _apply(status, value="", count=1, report=True):
            self._simple_refresh_option_combo(kind, combo)
            _refresh()
            text = wt_simple_options.describe_result(kind, status, value, count)
            _set_local_status(text, wt_simple_options.status_kind_for(status))
            if report:
                self._simple_report_option_result(kind, status, value, count)

        def _on_quick_add(_event=None):
            value = add_var.get().strip()
            if not value:
                _set_local_status("新增选项名称不能为空", "warning")
                add_entry.focus_set()
                return
            options, status = wt_simple_options.add_option(_current_options(), value)
            cleaned = wt_simple_options.clean_value(value)
            if status == wt_simple_options.RESULT_ADDED:
                self._simple_set_option_values(kind, options)
                add_var.set("")
                if search_var.get():
                    search_var.set("")
            elif status in (wt_simple_options.RESULT_EMPTY, wt_simple_options.RESULT_TOO_LONG):
                _set_local_status(
                    wt_simple_options.describe_result(kind, status),
                    wt_simple_options.status_kind_for(status),
                )
                return
            _apply(status, cleaned)
            if target_var is not None and cleaned and status == wt_simple_options.RESULT_ADDED:
                target_var.set(cleaned)
            # 选中并滚动到新增项
            try:
                idx = displayed_items.index(cleaned)
                listbox.selection_clear(0, tk.END)
                listbox.selection_set(idx)
                listbox.see(idx)
            except ValueError:
                pass

        wt_theme.create_flat_button(
            action_card,
            "➕ 添加",
            _on_quick_add,
            tone="primary",
            font=("Microsoft YaHei UI", 9),
            padx=10,
            pady=2,
        ).grid(row=0, column=5, pady=2)
        add_entry.bind("<Return>", _on_quick_add)

        def _on_rename():
            selected = _selected()
            if len(selected) != 1:
                _set_local_status("请先在列表中选中恰好一项再进行重命名。", "warning")
                return
            old_value = selected[0]
            new_value = simpledialog.askstring(
                "重命名{}".format(meta["title"]),
                "输入新的名称：",
                initialvalue=old_value,
                parent=dialog,
            )
            if new_value is None:
                return
            options, status = wt_simple_options.rename_option(
                _current_options(), old_value, new_value,
            )
            if status == wt_simple_options.RESULT_RENAMED:
                self._simple_set_option_values(kind, options)
                if target_var is not None and str(target_var.get() or "").strip() == old_value:
                    target_var.set(wt_simple_options.clean_value(new_value))
                _apply(status, new_value)
                try:
                    idx = displayed_items.index(wt_simple_options.clean_value(new_value))
                    listbox.selection_clear(0, tk.END)
                    listbox.selection_set(idx)
                    listbox.see(idx)
                except ValueError:
                    pass
            else:
                _set_local_status(
                    wt_simple_options.describe_result(kind, status, new_value),
                    wt_simple_options.status_kind_for(status),
                )

        def _on_delete():
            selected = _selected()
            if not selected:
                _set_local_status("请先选中要删除的选项（可按住 Ctrl / Shift 多选）。", "warning")
                return
            if self._simple_remove_options(kind, selected, target_var, combo, confirm=True):
                _apply(wt_simple_options.RESULT_REMOVED, selected[0], len(selected), report=False)

        def _on_move(delta):
            selected = _selected()
            if len(selected) != 1:
                _set_local_status("请先选中恰好一项再调整顺序。", "warning")
                return
            value = selected[0]
            options, status = wt_simple_options.move_option(_current_options(), value, delta)
            if status == wt_simple_options.RESULT_MOVED:
                self._simple_set_option_values(kind, options)
                _apply(status)
                try:
                    index = displayed_items.index(value)
                    listbox.selection_clear(0, tk.END)
                    listbox.selection_set(index)
                    listbox.see(index)
                except ValueError:
                    pass
            else:
                _set_local_status(
                    wt_simple_options.describe_result(kind, status, value),
                    wt_simple_options.status_kind_for(status),
                )

        def _on_reset():
            defaults = list(meta.get("defaults", ()))
            if not messagebox.askyesno(
                "恢复默认选项",
                "将「{}」下拉选项恢复为内置默认 {} 项：\n\n{}\n\n"
                "当前自定义选项（含新增与排序）会被替换，是否继续？".format(
                    meta["title"], len(defaults), "、".join(defaults)
                ),
                parent=dialog,
            ):
                return
            self._simple_set_option_values(kind, wt_simple_options.reset_options(defaults))
            _apply(wt_simple_options.RESULT_RESET, "、".join(defaults), len(defaults))

        def _on_close():
            dialog.destroy()

        # ── 底部操作工具栏 ──
        btns_row = tk.Frame(container, bg=theme.get("bg", "#f8fafc"))
        btns_row.pack(fill=tk.X, pady=(6, 0))

        wt_theme.create_flat_button(
            btns_row,
            "✏️ 重命名",
            _on_rename,
            tone="secondary",
            font=("Microsoft YaHei UI", 9),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT)

        wt_theme.create_flat_button(
            btns_row,
            "⬆ 上移",
            lambda: _on_move(-1),
            tone="secondary",
            font=("Microsoft YaHei UI", 9),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=(6, 0))

        wt_theme.create_flat_button(
            btns_row,
            "⬇ 下移",
            lambda: _on_move(1),
            tone="secondary",
            font=("Microsoft YaHei UI", 9),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=(6, 0))

        wt_theme.create_flat_button(
            btns_row,
            "🔄 恢复默认",
            _on_reset,
            tone="secondary",
            font=("Microsoft YaHei UI", 9),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=(6, 0))

        wt_theme.create_flat_button(
            btns_row,
            "关闭",
            _on_close,
            tone="secondary",
            font=("Microsoft YaHei UI", 9),
            padx=14,
            pady=4,
        ).pack(side=tk.RIGHT)

        wt_theme.create_flat_button(
            btns_row,
            "🗑️ 删除",
            _on_delete,
            tone="danger",
            font=("Microsoft YaHei UI", 9),
            padx=12,
            pady=4,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        search_var.trace_add("write", lambda *_a: _refresh())
        listbox.bind("<Double-Button-1>", lambda _e: _on_rename())
        listbox.bind("<Delete>", lambda _e: _on_delete())
        listbox.bind("<Return>", lambda _e: _on_rename())
        dialog.bind("<Escape>", lambda _e: _on_close())
        dialog.protocol("WM_DELETE_WINDOW", _on_close)
        _refresh()

    def _on_simple_remote_mode_changed(self, *args):
        """当「远程模式」状态变化时，动态更新 Simple 远程切换按钮、主运行按钮文案与主题，并消除冗余按钮。"""
        is_remote = bool(self.simple_remote_var.get())
        prev_mode = getattr(self, "_simple_remote_mode_applied", None)
        # 远程任务在飞时不切换连接目标：中途改地址会把后续环节发到另一台机器（甚至本机）
        if (
            prev_mode is not None
            and prev_mode != is_remote
            and (
                getattr(self, "_simple_remote_submitting", False)
                or bool(getattr(self, "_simple_remote_task_ids", None))
            )
        ):
            try:
                messagebox.showwarning(
                    "切换模式",
                    "Simple 远程队列正在提交或运行中，请先停止，再切换本机/远程模式。",
                    parent=getattr(self, "root", None),
                )
            except Exception:
                pass
            # 静默回退：先记录已应用值再 set，避免 set 触发的回调再次进入本分支
            self._simple_remote_mode_applied = prev_mode
            self.simple_remote_var.set(prev_mode)
            return
        self._simple_remote_mode_applied = is_remote
        if hasattr(self, "btn_simple_remote"):
            if is_remote:
                self.btn_simple_remote.config(
                    text="☁ 远程提交中 (点击切回本机)",
                    bg="#2563eb",
                    fg="#ffffff",
                    activebackground="#1d4ed8",
                    activeforeground="#ffffff",
                    highlightbackground="#1d4ed8",
                )
            else:
                self.btn_simple_remote.config(
                    text="💻 本机模式 (点击切远程)",
                    bg=self.theme["secondary"],
                    fg=self.theme["text"],
                    activebackground=self.theme["secondary_active"],
                    activeforeground=self.theme["text"],
                    highlightbackground=self.theme.get("border_dark", "#cbd5e1"),
                )
        if hasattr(self, "btn_simple_run"):
            if is_remote:
                self.btn_simple_run.config(
                    text="☁ 提交远程队列",
                    bg="#2563eb",
                    activebackground="#1d4ed8",
                )
            else:
                self.btn_simple_run.config(
                    text="▶ 执行所选环节",
                    bg="#059669",
                    activebackground="#047857",
                )
        if hasattr(self, "btn_simple_submit_remote"):
            self.btn_simple_submit_remote.pack_forget()
        # 只有用户真正切换时才改动连接目标：每次启动都强制改写会覆盖用户已配好的地址。
        if prev_mode is None:
            # 启动自愈：Simple 界面 + 上次停在远程模式却仍连本机 → 切回记住的服务器地址。
            # 仅在 Simple 界面生效，避免 Advanced 界面里被历史遗留的 simpleModeRemote 改写地址。
            if self._simple_remote_client_active() and self._is_local_queue_url(
                getattr(self, "task_queue_url", "")
            ):
                self._sync_simple_remote_target(True, quiet=True)
            else:
                self._sync_task_queue_window()
        elif prev_mode != is_remote:
            self._sync_simple_remote_target(is_remote)
        else:
            self._sync_task_queue_window()

    # ── 「本机 / 远程」模式与连接目标联动 ─────────────────────────────────
    @staticmethod
    def _queue_url_host(url):
        import urllib.parse as _urlparse  # 局部导入，避免依赖 urllib.request 的副导入

        try:
            return (_urlparse.urlsplit(str(url or "")).hostname or "").strip().lower()
        except ValueError:
            return ""

    def _local_queue_hosts(self):
        """本机 IPv4 集合（30s 缓存）。

        本方法会被地址栏逐键输入的保存回调间接触发；不缓存则每次按键都要做
        getaddrinfo(hostname)，域环境 / VPN 下可能耗时数百毫秒，明显拖慢输入。
        """
        import time as _time

        cached = getattr(self, "_local_queue_hosts_cache", None)
        now = _time.time()
        if cached is not None and (now - cached[0]) < 30:
            return cached[1]
        try:
            hosts = frozenset(wt_queue_selfcheck.get_lan_ip_list())
        except Exception:
            hosts = frozenset()
        self._local_queue_hosts_cache = (now, hosts)
        return hosts

    def _is_local_queue_url(self, url):
        """任务服务地址是否指向本机（回环地址或本机任一 IPv4）。"""
        host = self._queue_url_host(url)
        if not host or host in ("127.0.0.1", "localhost"):
            return True
        return host in self._local_queue_hosts()

    def _known_remote_queue_url(self):
        """挑一个已知的远程服务器地址：优先上次远程目标，其次历史记录里的非本机地址。"""
        remembered = str(getattr(self, "simple_remote_task_url", "") or "").strip().rstrip("/")
        if remembered and not self._is_local_queue_url(remembered):
            return remembered
        for url in getattr(self, "history_server_urls", []) or []:
            candidate = str(url or "").strip().rstrip("/")
            if candidate and not self._is_local_queue_url(candidate):
                return candidate
        return ""

    def _simple_set_status_safe(self, text, kind="idle"):
        if not (hasattr(self, "simple_status_var") and hasattr(self, "simple_status_label")):
            return
        try:
            self._simple_set_status(text, kind)
        except Exception:
            pass

    def _simple_remote_client_active(self):
        """Simple 界面 + 远程模式 = 本机只作为任务提交客户端。"""
        try:
            if not bool(getattr(self, "simple_remote_var", tk.BooleanVar(value=False)).get()):
                return False
            mode_var = getattr(self, "ui_mode_var", None)
            return str(mode_var.get() if mode_var is not None else "simple") == "simple"
        except Exception:
            return False

    def _sync_task_queue_window(self, is_remote=None):
        """让已打开的「任务与服务监控」窗口立刻跟随模式：连接地址 + 客户端/服务器角色。"""
        win = getattr(self, "_task_queue_window", None)
        if win is None:
            return
        try:
            if not win.window.winfo_exists():
                return
            if is_remote is None:
                is_remote = self._simple_remote_client_active()
            url = str(getattr(self, "task_queue_url", "") or "").strip()
            if url and url != getattr(win, "base_url", ""):
                win.url_var.set(url)
                win.monitor_url_var.set(
                    getattr(self, "server_monitor_url", SERVER_MONITOR_DEFAULT_URL)
                )
                win.set_client_mode(bool(is_remote))
                win._apply_settings_and_refresh()
            else:
                win.set_client_mode(bool(is_remote))
        except Exception:
            pass

    def _sync_simple_remote_target(self, is_remote, quiet=False):
        """把 Simple 的「本机/远程」选择落到任务服务地址上。

        远程模式：本机只做提交客户端，地址切到记住的服务器；
        本机模式：地址切回 127.0.0.1，任务在本机执行。
        """
        if is_remote:
            target = self._known_remote_queue_url()
            if not target:
                self._simple_set_status_safe(
                    "远程模式：还没有可用的服务器地址，请点「📊 任务与监控」填写服务器 IP",
                    "warning",
                )
                # 角色仍按“远程提交客户端”呈现，提示用户去补地址
                self._sync_task_queue_window(True)
                return
            hint = "远程模式：任务提交到 {}（本机只提交不执行）".format(target)
            kind = "running"
        else:
            target = TASK_SERVER_DEFAULT_URL
            hint = "本机模式：连接本机 {}，任务在本机执行".format(target)
            kind = "idle"
            try:
                running = bool(
                    wt_queue_selfcheck.get_local_service_status().get("task_running")
                )
            except Exception:
                running = True
            if not running:
                hint = "本机模式：本机队列服务未启动，点「📊 任务与监控」→「🚀 一键启动内网服务」"
                kind = "warning"
        self.task_queue_url = target
        self.server_monitor_url = wt_task_queue_window._derive_monitor_url(target)
        if is_remote:
            self.simple_remote_task_url = target
        try:
            self._schedule_launcher_state_save()
        except Exception:
            pass
        self._simple_set_status_safe(hint, kind)
        self._sync_task_queue_window(is_remote)
        if not quiet:
            try:
                self._append_log("已切换到 {}".format(hint), tag="info")
            except Exception:
                pass

    def _run_simple_mode(self):
        """运行 Simple 模式中勾选的环节（顺序执行，线程安全）。"""
        selected = []
        missing = []
        for sec in self.SIMPLE_SECTIONS:
            key = sec["key"]
            info = self.simple_section_vars.get(key, {})
            enabled_var = info.get("enabled")
            enabled = bool(enabled_var.get()) if enabled_var is not None else False
            if not enabled:
                continue
            path = info.get("path", "")
            if not path or not os.path.isfile(path):
                missing.append(sec["title"])
                continue
            selected.append(key)

        if not selected:
            hint = "请先勾选要运行的环节，并确保每个环节已设置流程文件。"
            if missing:
                hint += "\n\n未就绪：" + "、".join(missing[:5])
            messagebox.showinfo("提示", hint)
            return
        if missing:
            skip = messagebox.askyesno(
                "部分环节未就绪",
                "以下环节缺少流程文件，将跳过：\n- {}\n\n是否继续运行其余环节？".format("\n- ".join(missing[:8])),
            )
            if not skip:
                return
        if self.simple_remote_var.get():
            self._start_simple_remote(selected)
            return
        self._start_simple_queue(selected)

    def _post_ui(self, callback):
        """把回调投递到主线程执行；窗口已关闭时静默忽略。

        语义对齐 ServerMonitorWindow._post_ui。LauncherApp 的 Simple 远程轮询
        （后台线程）依赖它在主线程更新状态/按钮，缺失会导致线程抛 AttributeError
        死亡、状态永久卡住。
        """
        try:
            self.root.after(0, callback)
        except Exception:
            pass

    def _remote_submit_ready(self):
        """远程提交前的公共检查：远程队列空闲、服务器配置完整、本地无流程占用界面。"""
        if getattr(self, "_simple_remote_submitting", False):
            messagebox.showinfo("提示", "正在提交远程任务，请稍候。")
            return False
        if getattr(self, "_simple_remote_task_ids", None):
            messagebox.showinfo("提示", "Simple 远程队列正在运行中，请先停止或等待完成。")
            return False
        if not self.task_queue_url or not self.task_queue_user or not self.task_queue_token:
            messagebox.showwarning(
                "提示",
                "远程提交需要先配置服务器地址、用户名和服务令牌。\n请先打开任务队列窗口填写连接参数。",
            )
            return False
        # 本地流程与远程任务会争抢同一套目标软件界面，提交前先确认本地空闲
        if self.process and self.process.poll() is None:
            messagebox.showinfo("提示", "本地已有自动化流程正在运行，请先等待其完成或停止。")
            return False
        if getattr(self, "_mast_queue_active", False):
            messagebox.showinfo("提示", "多塔串行队列正在运行中，请先停止或等待完成。")
            return False
        # 提交前实际连通检测：失败明确提示，避免"点了没反应"或失败信息被隐藏
        ok, message = self._test_queue_connection()
        if not ok:
            messagebox.showwarning(
                "无法连接任务队列服务",
                "{}\n\n请确认：\n1) 服务器已运行 start_queue_service.bat；\n"
                "2) 地址正确（本地为 http://127.0.0.1:8768）；\n"
                "3) 令牌与服务端 --auth-token 一致；\n"
                "4) 服务器防火墙放行 8768 入站。".format(message),
            )
            return False
        return True

    def _test_queue_connection(self):
        """实测与任务队列服务的连通性 + 鉴权（同步，最多约 6s）。

        用需要鉴权的 /api/queue/stats 探测：能同时验证"服务可达"与"令牌正确"
        （/api/health 不走鉴权，错误令牌也会返回 200，无法暴露令牌错误）。
        返回 (ok, message)：ok=False 时 message 说明失败原因。
        """
        import urllib.error  # 局部导入，确保 HTTPError 引用可靠

        url = (getattr(self, "task_queue_url", "") or "").strip().rstrip("/")
        token = (getattr(self, "task_queue_token", "") or "").strip()
        if not url:
            return False, "未配置服务器地址：请先打开「任务与服务器监控」填写地址/用户名/令牌。"
        if not token:
            return False, "未配置服务令牌：令牌须与服务端启动时的 --auth-token 一致。"
        probe_url = url + "/api/queue/stats"
        request = urllib.request.Request(
            probe_url, headers={"Authorization": "Bearer " + token}
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return False, "认证失败（401）：令牌与服务端 --auth-token 不一致。"
            return False, "服务返回错误 {}：{}".format(exc.code, exc.reason)
        except Exception as exc:
            return False, "无法连接 {}：{}".format(probe_url, exc)
        if not isinstance(payload, dict) or "total" not in payload:
            return False, "服务响应异常：{}".format(str(payload)[:80])
        total = payload.get("total", "?")
        text = "连接成功：队列服务正常（总任务 {} 个）".format(total)
        statuses = payload.get("byStatus")
        if isinstance(statuses, dict):
            parts = []
            for key in ("pending", "running", "paused", "success", "failed",
                        "canceled", "terminated"):
                count = statuses.get(key, 0)
                if count:
                    parts.append("{} {}".format(count, key))
            text += "\n状态分布：" + (" / ".join(parts) if parts else "全部 0")
        return True, text

    def _simple_test_connection(self):
        """Simple 界面"测试连接"按钮：立即测连通并弹窗反馈。"""
        if not getattr(self, "task_queue_url", "") or not getattr(self, "task_queue_token", ""):
            messagebox.showinfo(
                "测试连接",
                "请先打开「任务与服务器监控」填写服务器地址、用户名和服务令牌，再点测试连接。",
            )
            self.open_task_queue()
            return
        ok, message = self._test_queue_connection()
        messagebox.showinfo(
            "测试连接 - {}".format("成功" if ok else "失败"),
            message,
        )

    def _validate_sections_for_remote(self, sections):
        """提交前校验流程定义，返回问题列表 [(环节标题, 原因), ...]。"""
        problems = []
        for sec in sections or []:
            path = sec.get("path") or ""
            title = sec.get("title") or sec.get("key") or ""
            if not path or not os.path.isfile(path):
                problems.append((title, "流程文件不存在"))
                continue
            payload, err = load_json_file(path)
            if err or not isinstance(payload, dict):
                problems.append((title, "流程文件无法解析：{}".format(err or "内容不是 JSON 对象")))
                continue
            try:
                issues = validate_flow_definition(payload)
            except Exception as exc:
                issues = ["校验异常：{}".format(exc)]
            if issues:
                problems.append((title, "；".join(str(item) for item in issues[:3])))
        return problems

    def _drop_invalid_sections(self, sections, problems):
        """提示存在校验问题的环节，确认后剔除；返回剔除后的列表，None 表示用户取消。"""
        detail = "\n".join("- {}：{}".format(title, reason) for title, reason in problems[:8])
        if not messagebox.askyesno(
            "流程校验未通过",
            "以下环节的流程定义存在问题，提交后很可能直接在服务器上失败：\n\n{}\n\n"
            "是否跳过这些环节，仅提交其余环节？".format(detail),
        ):
            return None
        bad_titles = {title for title, _ in problems}
        return [s for s in sections if (s.get("title") or s.get("key")) not in bad_titles]

    def _submit_sections_to_remote(self, sections, use_dialog=False):
        """统一的远程提交入口：打开队列窗口、置按钮状态、跟踪提交结果与执行进度。

        提交期间置 _simple_remote_submitting 标志并禁用提交按钮，防止重复点击产生
        重复排队任务；每成功入队一个任务经 on_task_submitted 增量登记，使"停止排队"
        在提交进行中也能终止已提交的任务（避免孤儿任务）。
        """
        # 环节绑定契约：绑错流程文件不允许提交（fail-closed）
        if self._chain_block_if_invalid():
            return False
        # 项目解析注入（对齐本地 Simple 运行）：应用覆盖、按塔展开、附带 runtimeConfig
        sections = self._prepare_remote_sections(sections)
        # 为每个环节注入客户端幂等标记，防止快速重复提交或网络重试导致任务重复创建
        batch_prefix = "bat_{}".format(uuid.uuid4().hex[:8])
        for idx, sec in enumerate(sections or []):
            if isinstance(sec, dict) and not sec.get("clientToken"):
                sec["clientToken"] = "{}_{}_{}".format(batch_prefix, sec.get("key", "sec"), idx)
        self.open_task_queue()
        window = getattr(self, "_task_queue_window", None)
        if window is None:
            # 窗口创建失败（如构建中途异常）时复位标志与按钮，否则永久卡"正在提交"
            with self._simple_remote_lock:
                self._simple_remote_submitting = False
            try:
                self.btn_simple_run.config(state=tk.NORMAL)
                self.btn_simple_submit_remote.config(state=tk.NORMAL)
                self.btn_simple_stop.config(state=tk.DISABLED)
            except Exception:
                pass
            self._simple_set_status("远程提交失败：任务队列窗口创建异常，请查看控制台日志", "error")
            return False
        with self._simple_remote_lock:
            self._simple_remote_submitting = True
            self._simple_remote_stop = False
            self._simple_remote_task_ids = {}
            self._simple_remote_outcomes = {}
            self._simple_remote_total = 0
        self.btn_simple_run.config(state=tk.DISABLED)
        self.btn_simple_submit_remote.config(state=tk.DISABLED)
        self.btn_simple_stop.config(state=tk.NORMAL)
        self._simple_set_status("正在提交 {} 个环节到远程队列".format(len(sections)), "running")
        callback = lambda ids, results: self._simple_remote_submitted(ids, results)

        def on_task_submitted(task_id):
            with self._simple_remote_lock:
                self._simple_remote_task_ids[str(task_id)] = True

        if use_dialog:
            # 弹窗可勾选环节、追加链路文件、设置"跳过内容未变化的流程"等选项
            window.submit_simple_sections_dialog(
                sections,
                completed_callback=callback,
                on_task_submitted=on_task_submitted,
            )
        else:
            window.submit_simple_sections(
                sections,
                completed_callback=callback,
                on_task_submitted=on_task_submitted,
            )
        return True

    def _submit_simple_to_remote_queue(self):
        """把 Simple 界面勾选且已配置流程文件的环节提交到远程任务队列。"""
        selected = []
        missing = []
        for sec in self.SIMPLE_SECTIONS:
            key = sec["key"]
            info = self.simple_section_vars.get(key, {})
            enabled_var = info.get("enabled")
            enabled = bool(enabled_var.get()) if enabled_var is not None else False
            if not enabled:
                continue
            path = info.get("path", "")
            if not path or not os.path.isfile(path):
                missing.append(sec["title"])
                continue
            selected.append(
                {"key": key, "title": sec["title"], "path": path}
            )
        if not selected:
            hint = "请先勾选要提交的环节，并确保每个环节已设置流程文件。"
            if missing:
                hint += "\n\n未配置：" + "、".join(missing[:5])
            messagebox.showinfo("提示", hint)
            return
        if missing:
            skip = messagebox.askyesno(
                "部分环节未配置",
                "以下环节缺少流程文件，将跳过：\n- {}\n\n是否继续提交其余环节？".format(
                    "\n- ".join(missing[:8])
                ),
            )
            if not skip:
                return
        if not self._remote_submit_ready():
            return
        problems = self._validate_sections_for_remote(selected)
        if problems:
            selected = self._drop_invalid_sections(selected, problems)
            if selected is None:
                return
        if not selected:
            messagebox.showinfo("提示", "没有可提交的环节（校验通过的环节为空）。")
            return
        # 直接提交（不弹环节勾选对话框）：Simple 界面已勾选即视为确认，
        # 一次点击即提交；提交完成后会弹窗反馈并刷新队列窗口。
        self._submit_sections_to_remote(selected, use_dialog=False)

    def _submit_chain_to_remote_queue(self):
        if not self.task_queue_url or not self.task_queue_user or not self.task_queue_token:
            messagebox.showwarning(
                "提示",
                "请先打开任务队列窗口填写服务器地址、用户名和服务令牌（--auth-token）。",
            )
            return
        self.open_task_queue()
        window = getattr(self, "_task_queue_window", None)
        if window is not None:
            window.submit_local_flow_file()

    def _start_simple_remote(self, keys):
        if not self._remote_submit_ready():
            return False
        sections = []
        for key in keys:
            sec = next(s for s in self.SIMPLE_SECTIONS if s["key"] == key)
            sections.append({
                "key": key,
                "title": sec["title"],
                "path": self.simple_section_vars.get(key, {}).get("path", ""),
            })
        problems = self._validate_sections_for_remote(sections)
        if problems:
            sections = self._drop_invalid_sections(sections, problems)
            if sections is None:
                return False
        if not sections:
            messagebox.showinfo("提示", "没有可提交的环节（校验通过的环节为空）。")
            return False
        return self._submit_sections_to_remote(sections, use_dialog=False)

    def _simple_remote_submitted(self, task_ids, results):
        with self._simple_remote_lock:
            self._simple_remote_submitting = False
        if self._simple_remote_stop:
            # 提交期间用户点了停止：把已增量登记的任务交给后台线程逐个终止，
            # 避免提交进行中停止产生无人管理的孤儿任务。
            with self._simple_remote_lock:
                to_terminate = list(self._simple_remote_task_ids)
                self._simple_remote_task_ids = {}
                self._simple_remote_outcomes = {}
            self._simple_finish_remote_run("已停止提交")
            window = getattr(self, "_task_queue_window", None)
            if to_terminate and window is not None:
                threading.Thread(
                    target=self._terminate_remote_tasks,
                    args=(list(to_terminate), window),
                    daemon=True,
                ).start()
            return
        submitted = 0
        failed = 0
        for result in results or []:
            # "已提交" / "已提交（内容未变化，跳过上传）" 都算成功
            if str(result[1]).startswith("已提交"):
                submitted += 1
            else:
                failed += 1
        if not task_ids:
            # results 为空说明是对话框取消/未选环节，属正常中止而非错误
            note = "已取消提交" if not results else "远程提交失败，未获取到任务 ID"
            self._simple_finish_remote_run(note)
            return
        with self._simple_remote_lock:
            for task_id in task_ids:
                self._simple_remote_task_ids[task_id] = True
            self._simple_remote_outcomes = {}
            # 总数在提交时固定，供轮询显示"已完成 X / 共 Y"
            self._simple_remote_total = len(task_ids)
        # 远程运行态：时间线与报告页统一切到“服务器执行”，避免与本地报告混读
        self._mark_remote_run_state("running", len(task_ids))
        if failed:
            self._append_log(
                "远程提交：成功 {} 个，失败 {} 个".format(submitted, failed), tag="warning"
            )
        else:
            self._append_log(
                "远程提交成功：{} 个任务已被服务器接受".format(len(task_ids)), tag="success"
            )
        self._simple_set_status(
            "已提交 {} 个任务，等待执行".format(len(task_ids)),
            "running",
        )
        # 提交成功明确反馈：弹窗 + 强制刷新队列窗口，让任务立即可见
        window = getattr(self, "_task_queue_window", None)
        if window is not None:
            try:
                window.refresh()
            except Exception:
                pass
            try:
                messagebox.showinfo(
                    "远程提交",
                    "已提交 {} 个任务到服务器队列，服务器已接受并排队执行。\n"
                    "可在「任务与服务器监控」窗口查看进度。".format(len(task_ids))
                    + ("\n\n{} 个提交失败，详见日志区。".format(failed) if failed else ""),
                )
            except Exception:
                pass
        # 提交后快照确认：用一次批量查询核实任务已被服务端接收。
        # 若服务端刚重启导致任务丢失，立即发现并止损，避免轮询空转卡死。
        missing = self._confirm_remote_tasks(task_ids, window) if window is not None else []
        if missing:
            detail = "、".join(missing[:5]) + ("…" if len(missing) > 5 else "")
            self._append_log(
                "远程快照确认：{} 个任务未在服务端找到（可能服务端重启丢失）：{}".format(
                    len(missing), detail
                ),
                tag="error",
            )
            if len(missing) == len(task_ids):
                self._simple_finish_remote_run(
                    "提交的任务均未在服务端找到，请检查队列服务是否重启过"
                )
                return
            self._simple_set_status(
                "已提交 {} 个任务，其中 {} 个未在服务端找到".format(
                    len(task_ids) - len(missing), len(missing)
                ),
                "warning",
            )
        threading.Thread(target=self._simple_remote_poll, daemon=True).start()

    def _simple_remote_poll(self):
        """远程轮询入口：包一层顶层异常兜底，避免轮询线程静默死亡导致按钮卡死。"""
        try:
            self._simple_remote_poll_impl()
        except Exception as exc:
            self._append_log("远程轮询异常终止：{}".format(exc), tag="error")
            self._post_ui(
                lambda: self._simple_finish_remote_run(
                    "远程轮询异常终止，请检查任务队列服务"
                )
            )

    def _simple_remote_poll_impl(self):
        """轮询已提交的远程任务状态（后台线程）。

        - 用 _simple_remote_lock 保护任务集合，避免与"停止排队"并发读写；
        - 优先用 1 次批量查询替代 N 次单查（服务端不支持时自动降级为逐个查询）；
        - 查询连续失败时按 2→4→8→16→30 秒退避，成功一轮后归零；
        - 进度按"已完成 X / 共 Y"展示，Y 在提交时固定，避免每轮分母跳变。
        """
        window = getattr(self, "_task_queue_window", None)
        if window is None:
            self._post_ui(lambda: self._simple_finish_remote_run("任务队列窗口已关闭"))
            return
        with self._simple_remote_lock:
            self._simple_remote_outcomes = getattr(self, "_simple_remote_outcomes", None) or {}
            total = int(getattr(self, "_simple_remote_total", 0) or 0)
        fail_streak = 0
        batch_enabled = True  # 服务端不支持批量查询时降级为逐个查询，不再重试批量
        degraded_notified = False
        while True:
            if self._simple_remote_stop:
                return
            with self._simple_remote_lock:
                remaining = list(self._simple_remote_task_ids)
            if not remaining:
                return
            if not total:
                total = len(remaining)
            running_detail = None
            query_failed = False
            # 批量查询（1 次请求替代 N 次）；不支持时降级为逐个查询
            details = None
            if batch_enabled:
                try:
                    details = window.get_tasks_batch(remaining)
                    if details is None:
                        # 服务端不识别 ids 参数，后续轮次不再尝试批量
                        batch_enabled = False
                        if not degraded_notified:
                            degraded_notified = True
                            self._post_ui(
                                lambda: self._simple_set_status(
                                    "队列服务版本过旧，已切换为逐个查询（建议升级服务端）",
                                    "warning",
                                )
                            )
                except Exception as exc:
                    query_failed = True
                    self._post_ui(
                        lambda e=exc: self._simple_set_status(
                            "远程查询失败：{}".format(e), "warning"
                        )
                    )
            if details is None and not query_failed:
                # 降级路径：逐个查询
                for task_id in remaining:
                    try:
                        payload = window.get_task_detail(task_id)
                        task = payload.get("task") or {} if isinstance(payload, dict) else {}
                        _finished, detail = self._consume_simple_remote_result(task_id, task)
                    except Exception as exc:
                        query_failed = True
                        self._post_ui(
                            lambda e=exc: self._simple_set_status(
                                "远程查询失败：{}".format(e), "warning"
                            )
                        )
                        break
                    if running_detail is None and detail is not None:
                        running_detail = detail
            elif details is not None:
                # 批量路径：直接取用结果
                for task_id in remaining:
                    _finished, detail = self._consume_simple_remote_result(
                        task_id, details.get(task_id) or {}
                    )
                    if running_detail is None and detail is not None:
                        running_detail = detail
            if query_failed:
                fail_streak += 1
                time.sleep(self._remote_poll_delay(fail_streak))
                continue
            fail_streak = 0
            with self._simple_remote_lock:
                left = len(self._simple_remote_task_ids)
                stop_requested = bool(self._simple_remote_stop)
            if running_detail is not None:
                step = str(running_detail.get("currentStepName") or "").strip()
                percent = running_detail.get("progressPercent")
                status_text = str(running_detail.get("status") or "")
                if isinstance(percent, (int, float)):
                    info = "{:.0f}%".format(percent)
                else:
                    info = status_text
                if step:
                    info += " {}".format(step)
                done = max(0, total - left)
                self._post_ui(
                    lambda i=info, d=done, t=total: self._simple_set_status(
                        "远程执行中 {}/{}：{}".format(d, t, i),
                        "running",
                    )
                )
            if not left and not stop_requested:
                self._post_ui(lambda: self._simple_finish_remote_run())
                return
            # 自适应节流：有运行中/排队中任务时 2s 刷新进度；全部排队等待时
            # 拉长到 5s，减少无进展时的空转请求。
            time.sleep(2 if running_detail is not None else 5)

    def _confirm_remote_tasks(self, task_ids, window):
        """提交后立即用一次批量查询确认任务已被服务端接收。

        返回未在服务端找到的 task_id 列表。服务端版本过旧（批量接口不可用）
        或查询失败时返回 []（跳过确认，不影响正常运行）。
        """
        if not task_ids or window is None:
            return []
        try:
            details = window.get_tasks_batch(task_ids)
        except Exception:
            return []
        if details is None:
            return []
        return [t for t in task_ids if t not in details]

    def _consume_simple_remote_result(self, task_id, task):
        """消费一条远程轮询结果（批量/逐个查询共用）。

        任务进入终态（成功/失败/取消/终止）时移出待查集合并记录结果；
        处于排队/运行/暂停时返回该任务供进度展示。

        返回 (finished, running_detail)：
        - finished：任务是否已结束；
        - running_detail：运行中的任务 dict，否则 None。
        """
        status = str(task.get("status") or "") if isinstance(task, dict) else ""
        if status in ("success", "failed", "canceled", "terminated"):
            with self._simple_remote_lock:
                self._simple_remote_task_ids.pop(task_id, None)
                self._simple_remote_outcomes[task_id] = {
                    "status": status,
                    "error": str(task.get("error") or ""),
                    "flow": os.path.basename(str(task.get("flowPath") or "")),
                }
            return True, None
        if status in ("pending", "running", "paused"):
            return False, task
        return False, None

    @staticmethod
    def _remote_poll_delay(streak):
        """轮询失败退避秒数：2 → 4 → 8 → 16 → 30 封顶，与任务队列窗口策略一致。"""
        return float(min(30, 2 ** min(max(0, int(streak)), 5)))

    def _simple_finish_remote_run(self, note=""):
        """远程任务全部结束：汇总成功/失败数量，并为失败任务提供重试入口。"""
        with self._simple_remote_lock:
            outcomes = dict(self._simple_remote_outcomes or {})
            self._simple_remote_task_ids = {}
            self._simple_remote_outcomes = {}
        self._simple_remote_stop = False
        self.btn_simple_run.config(state=tk.NORMAL)
        self.btn_simple_submit_remote.config(state=tk.NORMAL)
        self.btn_simple_stop.config(state=tk.DISABLED)
        # 时间线收尾：远程任务结束也要落到明确状态，不能停在“执行中”
        ok_count = sum(1 for v in outcomes.values() if v.get("status") == "success")
        fail_count = len(outcomes) - ok_count
        if outcomes:
            self._mark_remote_run_state(
                "finished",
                len(outcomes),
                ok_count,
                fail_count,
                "成功 {} / 失败 {}".format(ok_count, fail_count),
            )
        else:
            self._mark_remote_run_state("finished", 0, 0, 0, note or "无任务")
        if note:
            self._simple_set_status(note, "idle")
            return
        if not outcomes:
            self._simple_set_status("全部远程任务完成", "success")
            return
        success = [k for k, v in outcomes.items() if v.get("status") == "success"]
        failed = [(k, v) for k, v in outcomes.items() if v.get("status") != "success"]
        # 服务端 resume 仅对 failed / terminated / paused 生效，canceled 不支持重跑
        retryable = [(k, v) for k, v in failed if v.get("status") in ("failed", "terminated")]
        text = "远程任务完成：成功 {} / 失败 {}".format(len(success), len(failed))
        self._simple_set_status(text, "success" if not failed else "warning")
        self._append_log(text, tag="success" if not failed else "warning")
        if not failed:
            return
        detail = "\n".join(
            "- {}：{}{}".format(
                v.get("flow") or k,
                v.get("status"),
                "（{}）".format(v.get("error")) if v.get("error") else "",
            )
            for k, v in failed[:8]
        )
        if retryable and messagebox.askyesno(
            "远程任务有失败项",
            "{}\n\n{}\n\n是否重试这些失败任务？".format(text, detail),
        ):
            self._retry_failed_remote_tasks([k for k, _ in retryable])

    def _terminate_remote_tasks(self, task_ids, window):
        """后台逐个终止已提交到服务器的任务（提交期间停止时使用，避免孤儿任务）。"""
        terminated = 0
        for task_id in task_ids:
            try:
                if window.control_task(task_id, "terminate"):
                    terminated += 1
            except Exception:
                pass
        if terminated:
            self._append_log(
                "已终止 {} 个已提交的远程任务".format(terminated), tag="warning"
            )

    def _retry_failed_remote_tasks(self, task_ids):
        """对失败的远程任务调用 resume（后台线程），服务端会把任务回退到 pending。

        原实现同步循环 control_task（每个最多阻塞 6s），N 个失败任务会卡死 UI 线程；
        改为后台线程执行，结果经 _post_ui 回主线程更新状态。
        """
        task_ids = list(task_ids or [])
        if not task_ids:
            return
        window = getattr(self, "_task_queue_window", None)
        if window is None:
            self.open_task_queue()
            window = getattr(self, "_task_queue_window", None)
        if window is None:
            self._simple_set_status("重试失败：任务队列窗口不可用", "error")
            return
        self._simple_set_status(
            "正在重试 {} 个失败任务...".format(len(task_ids)), "running"
        )

        def _worker(win):
            ok = 0
            fail = 0
            for task_id in task_ids:
                try:
                    if win.control_task(task_id, "resume"):
                        ok += 1
                    else:
                        fail += 1
                except Exception:
                    fail += 1
            self._post_ui(lambda: self._retry_finished(ok, fail))

        threading.Thread(target=_worker, args=(window,), daemon=True).start()

    def _retry_finished(self, ok, fail):
        """重试后台线程完成后的主线程收尾：日志 + 状态。"""
        self._append_log(
            "远程任务重试：成功 {} 个，失败 {} 个".format(ok, fail),
            tag="success" if not fail else "warning",
        )
        self._simple_set_status(
            "已重试 {} 个任务，失败 {} 个".format(ok, fail),
            "success" if not fail else "warning",
        )

    def _simple_run_one(self, section_key):
        info = self.simple_section_vars.get(section_key, {})
        path = info.get("path", "")
        if not path or not os.path.isfile(path):
            messagebox.showinfo("提示", "该环节尚未设置可用的流程文件，请先导入流程或 Excel。")
            return
        self._start_simple_queue([section_key])

    def _chain_preflight_site_name(self):
        """预检用站点名：与数据层按钮同口径（工程目录基名），不另起一套解析。"""
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        return os.path.basename(work_dir.rstrip("\\/")).strip()

    def _chain_preflight_block(self, keys, when="start"):
        """起跑前/段间「输入就绪」预检：按 chain_manifest 的 dependsOn/readyProbe 只读探针。

        when="start"：起跑前全队列预检，弹窗提示"已拒绝起跑"；
        when="segment"：段间复查剩余切片，弹窗提示"已中止排队（当前段未启动）"。

        为什么要它（链审计断点 D6）：`_simple_wait_for_next` 只认「子进程退出码 0 +
        报告无 failed 步」，前一个环节流程跑绿但库没写对时，要跑到 cfd 才由接口闸门
        抛 exit 7，且一次只炸一个。本预检把「谁缺谁的哪个 DB 对象」一次报清。

        边界（诚实声明）：
          · 只读：探针全是 SELECT COUNT，绝不写库；读的是既有只读上下文库
            （mup_context_db.DEFAULT_DB_NAME），与 `_simple_query_synthesis_numbers` 同口径；
          · 不放宽既有闸门：判 ready 也照样跑退出码门、报告 failed 步门与 `_GATE_SECTIONS`
            运行时门（那些集合的语义本轮一个字没改）；预检只会「提前拦」；
          · fail-closed 只用于「查到且对象为 0」：DB 连不上/站点解析不出来 → unknown →
            只写警告不拦。否则 sqlcmd 不在 PATH 的机器就再也起不了队列，那才是新 regress。
        """
        manifest = getattr(self, "chain_manifest", None)
        if not manifest:
            return False  # 清单不可用已由 _chain_block_if_invalid 致命拦截，这里不重复表态
        site = self._chain_preflight_site_name()
        titles = {str(key): str((spec or {}).get("title") or key)
                  for key, spec in ((manifest.get("sections") or {}).items())}
        try:
            blocking, advisories = mup_section_readiness.run_preflight(
                manifest, keys, site_name=site, titles=titles)
        except Exception as exc:  # noqa: BLE001 - 预检自身失败不得变成第二套硬门
            self._append_log("输入就绪预检未能执行（不阻断，交由各接口闸门）：{}".format(exc),
                             tag="warning")
            return False
        for item in advisories:
            self._append_log("预检提示·{}".format(item["message"]), tag="warning")
        if not blocking:
            if advisories:
                self._simple_set_status("预检：{} 项提示（不阻断）".format(len(advisories)),
                                        "warning")
            return False
        lines = []
        for item in blocking[:12]:
            lines.append("· [{}] {}".format(item["kind"], item["message"]))
        if len(blocking) > 12:
            lines.append("… 另有 {} 项".format(len(blocking) - 12))
        self._append_log("输入就绪预检未通过（{} 项）：{}".format(
            len(blocking), "；".join(item["message"] for item in blocking[:6])), tag="error")
        self._simple_set_status("预检未通过：{} 项缺块".format(len(blocking)), "warning")
        title = "输入就绪预检未通过（段间复查）" if when == "segment" else "输入就绪预检未通过"
        lead = (
            "以下环节的前置 DB 对象缺失，已中止排队（当前段未启动）："
            if when == "segment"
            else "以下环节的前置 DB 对象缺失，已拒绝起跑（一次报全，不跑到 CFD 才 exit 7）："
        )
        messagebox.showerror(
            title,
            lead + "\n\n"
            + "\n".join(lines)
            + "\n\n站点名按工程目录基名解析：{}。预检只读库，不写任何数据；"
              "补齐后可重新起跑。".format(site or "（未选择项目目录）"),
        )
        return True

    def _start_simple_queue(self, keys):
        if getattr(self, "_simple_run_queue", None):
            messagebox.showinfo("提示", "Simple 队列正在运行中，请先停止或等待完成。")
            return False
        if self.process and self.process.poll() is None:
            messagebox.showinfo("提示", "已有自动化流程正在运行，请先等待其完成或停止。")
            return False
        if self._chain_block_if_invalid():
            return False
        if self._chain_preflight_block(keys):
            return False
        self.btn_simple_run.config(state=tk.DISABLED)
        self.btn_simple_stop.config(state=tk.NORMAL)
        self._simple_set_status("准备运行 {} 个环节".format(len(keys)), "running")
        self._simple_gate_cancel = False
        self._simple_run_queue = list(keys)
        self._simple_run_index = 0
        self._simple_started_at = time.time()
        self._simple_last_completed = None
        self._simple_run_next()
        return True

    def _simple_stop_queue(self):
        """停止 Simple 排队。

        除清空待跑队列外，还终止正在运行的本地子进程（多塔串行队列则置停止标志并
        终止当前塔）与已提交的远程任务。按钮在进程真正退出后才恢复，避免"点了停止
        但当前环节仍在后台运行、且按钮已置灰无法再次停止"的问题。
        """
        with self._simple_remote_lock:
            task_ids = list(self._simple_remote_task_ids or [])
            self._simple_remote_task_ids = {}
        window = getattr(self, "_task_queue_window", None)
        self._simple_remote_stop = True
        self._simple_gate_cancel = True
        self._simple_run_queue = []
        self._simple_run_index = 0
        self._simple_started_at = None
        self._simple_last_completed = None
        # 联动：多塔串行队列运行中时一并请求停止
        mast_active = bool(getattr(self, "_mast_queue_active", False))
        if mast_active:
            self._mast_queue_stop = True
            self._append_log("正在停止多塔串行队列...", tag="warning")
        # 本地子进程 / 多塔当前塔：复用与"停止流程"一致的终止逻辑（terminate → kill）
        local_running = bool(self.process) and self.process.poll() is None
        if local_running or mast_active:
            self._simple_set_status("正在停止当前环节...", "warning")
            threading.Thread(target=self._stop_process_worker, daemon=True).start()
            threading.Thread(target=self._simple_wait_stopped, daemon=True).start()
        else:
            self.btn_simple_run.config(state=tk.NORMAL)
            self.btn_simple_stop.config(state=tk.DISABLED)
            self._simple_set_status("已停止排队", "idle")
        if task_ids and window is not None:
            def _terminate_tasks():
                for task_id in task_ids:
                    try:
                        window.control_task(task_id, "terminate")
                    except Exception:
                        pass
            threading.Thread(target=_terminate_tasks, daemon=True).start()

    def _simple_wait_stopped(self, timeout=20.0):
        """等待本地进程/多塔队列真正退出（后台线程），超时也放行以便恢复按钮。"""
        deadline = time.time() + max(1.0, float(timeout))
        while time.time() < deadline:
            queue_active = bool(getattr(self, "_mast_queue_active", False))
            proc = self.process
            proc_running = bool(proc) and proc.poll() is None
            if not queue_active and not proc_running:
                break
            time.sleep(0.2)
        still_running = bool(getattr(self, "_mast_queue_active", False)) or (
            bool(self.process) and self.process.poll() is None
        )
        self._post_ui(lambda: self._simple_after_stopped(still_running))

    def _simple_after_stopped(self, still_running):
        """停止收尾：恢复 Simple 按钮并按实际退出情况提示。"""
        self.btn_simple_run.config(state=tk.NORMAL)
        self.btn_simple_stop.config(state=tk.DISABLED)
        if still_running:
            self._simple_set_status("⚠ 停止超时，进程可能仍在运行", "warning")
        else:
            self._simple_set_status("已停止排队", "idle")

    def _simple_run_next(self):
        """启动下一个待运行环节（由 after 在主线程中调度，线程安全）。"""
        if not getattr(self, "_simple_run_queue", None):
            return
        if self._simple_run_index >= len(self._simple_run_queue):
            self._simple_last_completed = len(self._simple_run_queue)
            self._simple_run_queue = []
            self._simple_run_index = 0
            self._simple_started_at = None
            self.btn_simple_run.config(state=tk.NORMAL)
            self.btn_simple_stop.config(state=tk.DISABLED)
            self._simple_set_status(
                "全部运行完成 ✓ {}".format(datetime.now().strftime("%H:%M:%S")),
                "success",
            )
            return

        # 段间复查：index == 0 不重复探（_start_simple_queue 已对全队列探过）；
        # index > 0 时对剩余切片复查（前置已跑完不再视为"未来生产者"，真实探测其 DB 产物）
        if self._simple_run_index > 0:
            remaining = list(self._simple_run_queue[self._simple_run_index:])
            if self._chain_preflight_block(remaining, when="segment"):
                self._simple_abort_queue()
                return

        key = self._simple_run_queue[self._simple_run_index]
        sec = next(s for s in self.SIMPLE_SECTIONS if s["key"] == key)
        # 运行期覆盖：综合门后生成的残余 GUI flow 只在本队列生效，不污染用户配置/落盘状态。
        runtime_overrides = getattr(self, "_simple_runtime_flow_overrides", None) or {}
        flow_path = (runtime_overrides.get(key)
                     or self.simple_section_vars.get(key, {}).get("path", ""))
        idx = self._simple_run_index + 1
        total = len(self._simple_run_queue)

        if not flow_path or not os.path.isfile(flow_path):
            self._simple_set_status("⚠ {}/{} {}：流程文件缺失，跳过".format(idx, total, sec["title"]), "warning")
            self._simple_run_index += 1
            self.root.after(500, self._simple_run_next)
            return

        self._simple_set_status("▶ {}/{} {} 启动中".format(idx, total, sec["title"]), "running")
        # 段间完成门上下文：发送前拍摄基线（cfdId 号源 / 综合期望号集合），
        # 写入侧进程与判据侧 gate 共用同一份「本次运行」事实。
        gate_ctx = self._simple_gate_build_context(key, flow_path)
        original_path = self._get_flow_definition_path()
        # 环节身份：运行前输入契约（地形 CRS / 曲线 / 粗糙度 / 配置导入分支）按它取 manifest 契约。
        self._active_simple_section_key = key
        self.flow_definition_path_var.set(flow_path)
        # 仅当指定了项目工作文件夹时，本次运行启用自动解析注入；未指定则完全保持原逻辑
        self._simple_run_project_inject = bool(str(getattr(self, "project_work_dir", "") or "").strip())
        try:
            self._launch_automation([], banner="========== Simple: {} ==========".format(sec["title"]))
        except Exception as exc:
            self._simple_set_status("⚠ {}/{} 启动失败：{}".format(idx, total, exc), "error")
            self._simple_run_index += 1
            self.root.after(800, self._simple_run_next)
            return
        self.flow_definition_path_var.set(original_path)
        self._active_simple_section_key = ""

        self._simple_run_index += 1
        import threading as _th
        _th.Thread(
            target=self._simple_wait_for_next,
            args=(idx, total, sec["title"]),
            kwargs={"section_key": key, "gate_ctx": gate_ctx},
            daemon=True,
        ).start()

    # ── Simple 段间完成门（P0-1/P0-2）────────────────────────────────────
    # 语义：RPA 子进程退出 ≠ 计算完成。cfd/comprehensive 环节退出后必须过完成门，
    # 门不过（含子进程失败/报告失败步骤）→ 中止排队，绝不把下一段跑在空结果上。
    _GATE_SECTIONS = ("cfd", "comprehensive")
    _GATE_ID_DISCOVERY_SECONDS = 600.0        # 等"发送后新 logout"出现的窗口
    _GATE_CFD_TIMEOUT_SECONDS = 3600.0
    _GATE_COMPREHENSIVE_TIMEOUT_SECONDS = 3600.0

    def _simple_gate_cancelled(self):
        return bool(getattr(self, "_simple_gate_cancel", False))

    def _simple_gate_log(self, message, tag="system"):
        """后台线程写日志：走 output_queue（Tk 控件只能在主线程碰）。"""
        try:
            self.output_queue.put(("log", (str(message), tag)))
        except Exception:
            pass

    def _simple_gate_sleep(self, seconds):
        """完成门轮询间隔：可被「停止排队」立即打断（抛 _SimpleGateCancelled）。

        同时每 30 秒回写一次"完成门等待中"，避免长算例期间界面看似卡死
        （原实现只在子进程存活期更新，门等待期会静默）。
        """
        end = time.time() + max(0.0, float(seconds))
        while True:
            if self._simple_gate_cancelled():
                raise _SimpleGateCancelled()
            abort_reason = str(getattr(self, "_simple_gate_abort_reason", "") or "")
            if abort_reason:
                # 取消已确认：不必再等到 stalled/timeout，直接 fail-closed 退出等待。
                raise _SimpleGateAborted(abort_reason)
            now = time.time()
            if now >= end:
                return
            started = float(getattr(self, "_simple_gate_wait_started", 0.0) or 0.0)
            if started and now - float(getattr(self, "_simple_gate_last_hint", 0.0) or 0.0) >= 30.0:
                self._simple_gate_last_hint = now
                # 等待期心跳：发现窗口没有门回调，靠这里把 updatedAt 顶到 ≤30s，
                # 消费端才能用“waiting 静默 > 2 分钟”判失联（E5 §2.1.1）。
                self._simple_publish_gate_state("waiting", "", None)
                minutes = int((now - started) // 60)
                hint = self._simple_gate_wait_hint(minutes)
                self._post_ui(
                    lambda text=hint: self._simple_set_status(text, "running")
                )
            time.sleep(0.2)

    def _simple_gate_wait_hint(self, minutes):
        """门等待期状态栏文案：有 CFD 百分比就带上，没有就只报已等待时长。"""
        try:
            import wt_gate_state
            return wt_gate_state.format_wait_hint(
                minutes, getattr(self, "_simple_gate_progress_snapshot", None))
        except Exception:
            return "⏳ 完成门等待中，已等待 {} 分钟".format(minutes)

    def _simple_on_gate_progress(self, snapshot):
        """门线程回调（非 Tk 线程）：只更新快照 + 落盘，绝不碰控件。

        只看不做：进度面坏了不能反过来卡住门（publish 自身吞异常）。
        """
        if not isinstance(snapshot, dict):
            return
        snapshot = dict(snapshot)
        if str(snapshot.get("stage") or "") == "comprehensive":
            # DB 面归接线层：取消只有 WROutputs.ErrorCode 知道（综合没有文件面取消标记）。
            self._simple_probe_synthesis_cancels()
            snapshot = self._simple_apply_cancel_states(snapshot)
            states = (snapshot.get("progress") or {}).get("states") or {}
            cancelled = sorted(str(key) for key, value in states.items()
                               if value == "cancelled")
            if cancelled and not getattr(self, "_simple_gate_abort_reason", ""):
                # 已确认取消：让门在下一拍睡眠里提前退出，而不是干等到 stalled/timeout。
                self._simple_gate_abort_reason = (
                    "综合计算被取消（DB ErrorCode 含 Cancelled）：综合号={}".format(
                        ",".join(cancelled)))
        self._simple_gate_progress_snapshot = snapshot
        self._simple_publish_gate_state(
            "waiting", str(snapshot.get("stage") or ""), None)

    def _simple_publish_gate_state(self, state, key, ctx, reason=""):
        """把门状态投影到 logs/gate_state.json（UI 之外的只读控制面）。"""
        try:
            import wt_gate_state
            snapshot = getattr(self, "_simple_gate_progress_snapshot", None)
            snapshot = dict(snapshot) if isinstance(snapshot, dict) else {}
            snapshot = self._simple_apply_cancel_states(snapshot)
            stage = str(snapshot.pop("stage", "") or key or "")
            fields = {}
            for name in ("target", "progress", "evidence", "status"):
                if name in snapshot:
                    fields[name] = snapshot[name]
            if "elapsedSeconds" in snapshot:
                fields["elapsed_seconds"] = snapshot["elapsedSeconds"]
            else:
                # 心跳/早失败没有门回吐的段内时长：用段落钟兜底，保证
                # “等了多久”从等待一开始就有值（发现窗口最长 600s 也能答）。
                started = float(getattr(self, "_simple_gate_wait_started", 0.0) or 0.0)
                if started:
                    fields["elapsed_seconds"] = max(0.0, time.time() - started)
            if not fields.get("target") and isinstance(ctx, dict):
                # 门还没回吐过进度：至少把"在等谁"写出来
                if key == "cfd":
                    fields["target"] = {"casePrefix": ctx.get("case_prefix") or None}
                else:
                    fields["target"] = {
                        "expectedNs": list(ctx.get("expected_ns") or ()),
                        "casePrefix": ctx.get("case_prefix") or None}
            # 心跳不带 stage 时传 None：空串会把上一段（cfd/综合）的 stage 抹掉。
            wt_gate_state.publish(state=state, stage=(stage or None),
                                  reason=reason, **fields)
        except Exception:
            pass

    def _simple_gate_snapshot_bin(self):
        """发送前 BIN 快照（基线 {文件名: mtime}）。

        只认本次运行新增或**被重写**的 `CALCUL_log_out_*.xml`：cfdId 是 MUP 进程内
        计数器、跨会话从 1 重启，同名文件可能被覆盖，故不能只按"文件名不在基线"判新。
        """
        try:
            import mup_paths
            root = mup_paths.vault_root()
            bin_dir = os.path.join(root, "BIN") if root else ""
            if not bin_dir or not os.path.isdir(bin_dir):
                return {}
            snapshot = {}
            for name in os.listdir(bin_dir):
                try:
                    snapshot[name] = os.path.getmtime(os.path.join(bin_dir, name))
                except OSError:
                    continue
            return snapshot
        except Exception:
            return {}

    def _simple_gate_snapshot_case_cfds(self, ctx):
        """发送前库面基线：Case 下已有 CFD 对象 Id 列表（库不可达 → None）。

        库面 CFD 门发送后取差集，只等本轮新建的 CFD；基线缺失时门退回
        「等 Case 下全部对象」的旧行为（不放宽也不新增拦阻）。
        """
        try:
            wait_mod = _compute_wait_module()
            import mup_sql
            token = self._simple_gate_db_case_token(ctx)
            if not token:
                return None
            return wait_mod.list_case_cfd_ids(mup_sql.default_db_name(), token)
        except Exception as exc:  # noqa: BLE001 —— 基线不可得只降级
            self._simple_gate_log(
                "库面完成门：CFD 基线快照失败（{}），本次退回等 Case 下全部 CFD".format(exc),
                "warning")
            return None

    def _simple_read_param_rows(self, flow_path):
        """读取综合流程 paramTable（委托 export_s7_wiring → mup_vault_export）。"""
        try:
            import export_s7_wiring as wiring
            return list(wiring.read_param_rows(flow_path) or [])
        except Exception as exc:
            self._simple_gate_log(
                "综合完成门：参数表读取失败（{}），期望集合退化为自动发现".format(exc),
                "warning")
            return []

    def _simple_is_case_guid(self, value):
        try:
            import mup_case_identity
            return mup_case_identity.is_case_guid(value)
        except Exception:
            return False

    def _simple_synthesis_row_cancelled(self, row):
        try:
            import export_s7_wiring as wiring
            return wiring.is_cancelled_row(row)
        except Exception:
            return "cancel" in str((row or {}).get("error") or "").lower()

    def _simple_synthesis_signatures(self, rows):
        """执行记录指纹 {n: "error|date|hour"}：区分"本轮写的"与"上一轮残留"。"""
        out = {}
        for row in rows or ():
            try:
                number = int(row.get("n"))
            except (TypeError, ValueError, AttributeError):
                continue
            out[number] = "{}|{}|{}".format(
                str(row.get("error") or ""), str(row.get("date") or ""),
                str(row.get("hour") or ""))
        return out

    def _simple_probe_synthesis_cancels(self, force=False):
        """等综合时每 60s 只读查一次 WROutputs，抓本轮取消（ErrorCode 含 Cancelled）。

        采信规则：只有**相对发送前基线发生变化**（新卡出现，或 error/date/hour 变了）
        才认；基线拿不到（发送前 DB 查询失败）就完全不信——宁可晚报，也不把上一轮
        的取消按到这一次头上。每次探测对门线程是一次几百 ms 的 sqlcmd，故 60s 节流。
        """
        case_prefix = str(getattr(self, "_simple_gate_case_prefix", "") or "")
        baseline = getattr(self, "_simple_gate_cancel_baseline", None)
        if not case_prefix or baseline is None:
            return
        now = time.time()
        last_at = float(getattr(self, "_simple_gate_cancel_probe_at", 0.0) or 0.0)
        if not force and now - last_at < 60.0:
            return
        self._simple_gate_cancel_probe_at = now
        rows = self._simple_query_synthesis_numbers(case_prefix)
        if not isinstance(rows, list):
            return
        cancelled = set()
        for number, signature in self._simple_synthesis_signatures(rows).items():
            if baseline.get(number) == signature:
                continue                      # 与发送前完全一致：上一轮残留
            if "cancel" in signature.split("|", 1)[0].lower():
                cancelled.add(number)
        previous = list(getattr(self, "_simple_gate_cancelled_ns", []) or [])
        self._simple_gate_cancelled_ns = sorted(cancelled)
        if self._simple_gate_cancelled_ns != previous and cancelled:
            # 只记变化，避免每 60s 刷同一行；句柄/队列写入在门线程是安全的。
            self._simple_gate_log(
                "综合完成门：DB 报取消（ErrorCode 含 Cancelled）综合号={}".format(
                    sorted(cancelled)), "warning")

    def _simple_apply_cancel_states(self, snapshot):
        """把 DB 确认的取消覆盖到每号状态；已完成（completed）不被覆盖。"""
        if not isinstance(snapshot, dict):
            return snapshot
        progress = snapshot.get("progress")
        if not isinstance(progress, dict):
            return snapshot
        states = progress.get("states")
        cancelled = set(getattr(self, "_simple_gate_cancelled_ns", ()) or ())
        if not isinstance(states, dict) or not states or not cancelled:
            return snapshot
        merged = dict(states)
        for key, value in states.items():
            try:
                number = int(key)
            except (TypeError, ValueError):
                continue
            if number in cancelled and value != "completed":
                merged[key] = "cancelled"
        if merged == states:
            return snapshot
        return dict(snapshot, progress=dict(progress, states=merged))

    def _simple_expected_synthesis_numbers(self, flow_path, case_prefix="",
                                           baseline_numbers=None,
                                           excluded_ns=None):
        """按 paramTable 行 + 基线 max 推导“实际创建卡号集合”（U-1/U-6/U-10）。

        `synthesisName=综合N` 取 N；空名（copy/copyfull）按 MUP 自动命名
        `综合{max+1}` 递增。绝不假设 [1..N]：DEMO 综合1 被 Cancel 时由
        `excluded_ns` 剔除，期望集合是 2/3/4。
        """
        rows = self._simple_read_param_rows(flow_path)
        baseline = list(baseline_numbers or [])
        baseline_max = max(baseline or [0] or [0])
        try:
            import export_s7_wiring as wiring
            numbers = wiring.actual_card_numbers(
                rows, baseline_max=baseline_max, excluded_ns=excluded_ns or ())
        except Exception as exc:
            self._simple_gate_log(
                "综合完成门：实际卡号推导失败（{}），期望集合退化为自动发现".format(exc),
                "warning")
            return []
        self._simple_gate_log(
            "综合完成门：paramTable {} 行 → 实际卡号 {}（基线 max={}，排除={}）".format(
                len(rows), numbers or "-", baseline_max,
                sorted({int(n) for n in (excluded_ns or ())}) or "-"))
        return numbers

    def _simple_gate_build_context(self, key, flow_path):
        """构建完成门上下文（发送前调用；构建失败不阻塞启动，门在等待期 fail-closed）。

        综合环节额外解析**产物前缀** `case_prefix`（`Cases.Id`）：真实 Vault 的综合
        产物叫 `{CaseGUID}_synthesis_{n}.wri/.wrp`，人类站点名只作 `site_label`
        （2026-11-02 蓝图 §5.5-b-7）。解析必须在发送前完成，否则首轮 watcher 会用错前缀。

        同时在发送前落账基线综合号（LocalDB 快照）；发送后由完成门等待段取
        “新增且未取消”的实际建卡集合，直取与残余 GUI 共用该集合。
        """
        if key not in self._GATE_SECTIONS:
            return None
        ctx = {
            "section": key,
            "site": "",
            "site_label": "",
            "case_prefix": "",
            "case_source": "",
            "expected_ns": [],
            "expected_ns_source": "",
            "cancelled_ns": [],
            "created_ns": None,
            "param_rows": [],
            "baseline_synthesis": None,
            "baseline_synthesis_rows": None,
            "flow_path": flow_path,
            "bin_baseline": {},
            "cfd_ids_baseline": None,
            "launch_wall": time.time(),
            "build_error": "",
        }
        try:
            work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
            if work_dir:
                # siteName 由「新建工程项目」键入的项目名生成（flow 只键入 projectName）
                ctx["site"] = os.path.basename(work_dir.rstrip("\\/"))
                ctx["site_label"] = ctx["site"]
            if key == "cfd":
                ctx["bin_baseline"] = self._simple_gate_snapshot_bin()
                if self._simple_gate_db_face_enabled():
                    # 库面 CFD 门只等「本轮新建」的对象：发送前拍 Case 下 CFD Id 基线，
                    # 发送后取差集（审计 U3；基线不可得时门退回等全部，不新增拦阻）。
                    ctx["cfd_ids_baseline"] = self._simple_gate_snapshot_case_cfds(ctx)
            else:
                # 先解析身份（产物前缀），再按该前缀查基线；顺序不能反。
                if ctx["site"]:
                    identity = self._simple_resolve_case_identity(ctx["site"])
                    ctx["case_prefix"] = identity.case_prefix
                    ctx["case_source"] = identity.source
                    self._simple_gate_log(
                        "综合完成门：站点={} → 产物前缀={}（解析来源={}，候选={}）".format(
                            ctx["site"], identity.case_prefix or "-",
                            identity.source, list(identity.candidates) or "-"))
                ctx["param_rows"] = self._simple_read_param_rows(flow_path)
                baseline_rows = None
                if ctx["case_prefix"] and self._simple_is_case_guid(ctx["case_prefix"]):
                    baseline_rows = self._simple_query_synthesis_numbers(ctx["case_prefix"])
                ctx["baseline_synthesis_rows"] = baseline_rows
                ctx["baseline_synthesis"] = (
                    [row["n"] for row in baseline_rows]
                    if isinstance(baseline_rows, list) else None)
                cancelled = [row["n"] for row in (baseline_rows or [])
                             if self._simple_synthesis_row_cancelled(row)]
                baseline_max = max([row["n"] for row in (baseline_rows or [])] or [0])
                ctx["expected_ns"] = self._simple_expected_synthesis_numbers(
                    flow_path, ctx["case_prefix"],
                    baseline_numbers=ctx["baseline_synthesis"],
                    excluded_ns=cancelled)
                ctx["expected_ns_source"] = "param-table"
                if baseline_rows is None:
                    self._simple_gate_log(
                        "综合完成门：LocalDB 基线不可用，按 paramTable 推导期望号 {}"
                        "（无法排除历史取消卡）".format(ctx["expected_ns"] or "-"),
                        "warning")
        except Exception as exc:
            ctx["build_error"] = str(exc)
        return ctx

    def _simple_resolve_case_identity(self, site):
        """站点名 → 产物前缀（`Cases.Id`）。DB 查询在接线层注入，leaf 保持纯 stdlib。"""
        import mup_case_identity
        vault_root = ""
        try:
            import mup_paths
            vault_root = mup_paths.vault_root()
        except Exception:
            vault_root = ""
        return mup_case_identity.resolve_case_identity(
            site, vault_root=vault_root, query_case_id=self._simple_query_case_guid)

    def _simple_report_db_error(self, error):
        """失败原因变化时经 `_simple_gate_log` 记一次，避免每次探测刷屏。

        `error` 为 `_simple_run_db_query` 返回的原因词表 token（非空）；查询恢复成功
        时传 ""，让下一次失败能重新上报。"""
        last = getattr(self, "_simple_last_db_error", "")
        if str(error or "") == last:
            return
        self._simple_last_db_error = str(error or "")
        if not self._simple_last_db_error:
            return
        self._simple_gate_log("LocalDB 只读查询失败：%s" % self._simple_last_db_error,
                              "warning")

    def _simple_query_case_guid(self, site):
        """LocalDB 查询 `Sites.Name -> Cases.Id`（仅接线层可 spawn sqlcmd）。

        失败/超时/未装 sqlcmd 一律返回 ""（由 leaf 降级到下一级，不阻塞发送）；
        配置类失败经 `_simple_report_db_error` 记一次原因，不当成"查无数据"吞掉。
        站点名来自项目文件夹名，单引号按 SQL 字面量转义（`''`）。
        """
        literal = str(site or "").replace("'", "''")
        if not literal:
            return ""
        sql = ("SET NOCOUNT ON; SELECT TOP 1 c.Id FROM Cases c "
               "JOIN Sites s ON c.Parent_Id = s.Id WHERE s.Name = '%s';" % literal)
        stdout, error = _simple_run_db_query(sql)
        self._simple_report_db_error(error)
        if error:
            return ""
        lines = [line.strip() for line in str(stdout or "").splitlines() if line.strip()]
        return lines[-1] if lines else ""

    def _simple_query_synthesis_numbers(self, case_prefix):
        """只读查询某 Case 的综合卡号与最后一次执行记录。

        返回 `[{"n": int, "error": str, "date": str, "hour": str}, ...]`；
        `None` 表示 DB 不可用/查询失败，与“查询成功但没有卡”的 `[]` 严格区分
        （前者不得用于“全量当新增”）。配置类失败经 `_simple_report_db_error`
        记一次原因。`date`/`hour` 是**执行记录的时间戳**，
        用来判断一条 ErrorCode 是本次运行写下的、还是上一轮的残留。
        """
        literal = str(case_prefix or "").replace("'", "''")
        if not literal or not self._simple_is_case_guid(case_prefix):
            return None
        sql = (
            "SET NOCOUNT ON; SELECT w.SynthesisNumber, "
            "ISNULL(o.ErrorCode, ''), "
            "ISNULL(CONVERT(varchar(30), o.Date, 120), ''), "
            "ISNULL(o.Hour_Start, '') "
            "FROM WRAAnalysis w JOIN ComputationObject co "
            "ON w.ComputationObject_Id = co.Id "
            "OUTER APPLY (SELECT TOP 1 o2.ErrorCode, o2.Date, o2.Hour_Start "
            "FROM WROutputs o2 WHERE o2.WRAnalysis_Id = w.Id "
            "ORDER BY o2.Date DESC) o "
            "WHERE co.Parent_Id = '%s' ORDER BY w.SynthesisNumber;" % literal
        )
        stdout, error = _simple_run_db_query(sql, column_sep="|")
        self._simple_report_db_error(error)
        if error:
            return None
        rows = []
        for line in str(stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("|")
            if len(parts) < 2:
                parts = line.split(None, 1)
            try:
                number = int(parts[0].strip())
            except (ValueError, IndexError):
                continue
            error = parts[1].strip() if len(parts) > 1 else ""
            date = parts[2].strip() if len(parts) > 2 else ""
            hour = parts[3].strip() if len(parts) > 3 else ""
            rows.append({"n": number, "error": error, "date": date, "hour": hour})
        return rows

    def _simple_wait_new_cfd_ids(self, root, baseline, send_wall, expected_count):
        """cfdId 自动发现：BIN 里「发送后新出现/被重写 + mtime 新鲜」的 logout 数字 id。

        单一归一 owner：委托 mup_vault_names.discover_fresh_cfd_ids 处理新鲜度与基线，
        消除与完成门内联判据的漂移。等不到 → 空（调用方 fail-closed）。
        """
        import mup_vault_names
        completion = _completion_gate_module()
        deadline = time.time() + float(self._GATE_ID_DISCOVERY_SECONDS)
        bin_dir = os.path.join(root, "BIN")
        baseline = baseline if isinstance(baseline, dict) else {}
        clock_grace = getattr(completion, "DEFAULT_CLOCK_GRACE", mup_vault_names.DEFAULT_CLOCK_GRACE)
        while time.time() < deadline:
            if self._simple_gate_cancelled():
                raise _SimpleGateCancelled()
            try:
                names = os.listdir(bin_dir)
            except OSError:
                names = []
            entries = {}
            for name in names:
                try:
                    entries[name] = os.path.getmtime(os.path.join(bin_dir, name))
                except OSError:
                    continue
            picked, all_ids = mup_vault_names.discover_fresh_cfd_ids(
                entries, send_wall, baseline=baseline,
                clock_grace=clock_grace,
                expected_count=expected_count)
            if len(picked) >= int(expected_count):
                if len(all_ids) > len(picked):
                    self._simple_gate_log(
                        "CFD 完成门：发现 {} 个新 cfdId {}，本波只对最新 {} 个过门"
                        "（多方向批量等待金样口径）".format(
                            len(all_ids), all_ids, picked), "warning")
                return picked
            # 走门睡眠而不是裸 time.sleep：发现窗口最长 600s，期间同样要能
            # 「停止排队」立即打断，并每 30s 刷新一次等待文案。
            self._simple_gate_sleep(2.0)
        return []

    # CFD 结果登记交叉校验的读节流：探针在「未齐」时每轮都问一次 sqlcmd 太贵（一次几百 ms），
    # 60s 一次足够——文件面才是主通道，DB 面只是补 §7-① 那个前缀假设落空的缺口。
    _GATE_RESULT_PROBE_MIN_INTERVAL_SECONDS = 60.0

    def _simple_gate_cfd_result_channels(self, ctx):
        """给 CFD 完成门准备两条结果登记通道：Case GUID 前缀 + 9 族只读指纹探针。

        为什么必须接线（监控探查 §7-①）：真实 `RESULT_FILES` 前缀是 `Cases.Id`，
        门里第三条判据过去只认 `{cfdId}_`（进程内计数器）⇒ named 模式零命中、永不
        completed、只会 timeout。这里同时补两个口子：
          · `case_prefix`：文件面按真实命名族 `{CaseGUID}_*` 收窄；
          · `result_probe`：DB 面 `CFDResultFiles × Files.Discriminator` 的 9 族齐套指纹，
            按「发送后新增的齐套 CFD 数」判断，所以它不依赖文件名、也不依赖 id 空间对齐。

        两个通道都是**可选**的：站点/Case 身份解析不出、或库读不到 → 返回空前缀 + None 探针，
        门退化成改动前的文件面行为（不放宽、也不新增拦阻）。
        返回 `(case_prefix, result_probe)`。
        """
        case_prefix = str(ctx.get("case_prefix") or "")
        site = str(ctx.get("site") or "")
        if not case_prefix and site:
            try:
                identity = self._simple_resolve_case_identity(site)
                case_prefix = str(identity.case_prefix or "")
                ctx["case_prefix"] = case_prefix
                ctx["case_source"] = identity.source
            except Exception as exc:  # noqa: BLE001 - 身份解析失败只降级，不改判据
                self._simple_gate_log(
                    "CFD 完成门：站点 {} 的 Case 身份解析失败（{}），结果登记退回文件面旧前缀"
                    "假设".format(site, exc), "warning")
                return "", None
        if not case_prefix or not self._simple_is_case_guid(case_prefix):
            # 非 GUID 前缀（mock/未解析）：不注入探针，也别把可疑串当 Case GUID 去查库
            return "", None
        try:
            import mup_cfd_import
            import mup_context_db
        except Exception as exc:  # noqa: BLE001
            self._simple_gate_log("CFD 完成门：结果登记探针不可用（{}）".format(exc), "warning")
            return case_prefix, None

        def _complete_count():
            """只读问一次「本 Case 名下 9 族齐套的 CFD 数」；判不了返回 None。"""
            try:
                res = mup_cfd_import.probe_case_result_families(
                    mup_context_db.DEFAULT_DB_NAME, case_prefix)
            except Exception as exc:  # noqa: BLE001 - 探针炸了 = unknown，不是 0
                self._simple_gate_log(
                    "CFD 完成门：结果登记探针失败（{}）→ 本轮不表态".format(exc), "warning")
                return None
            if not res.ok:
                self._simple_gate_log(
                    "CFD 完成门：结果登记探针无法判定（{}）→ 本轮不表态".format(
                        res.message), "warning")
                return None
            return int(res.data.get("complete_count") or 0)

        baseline = _complete_count()
        if baseline is None:
            return case_prefix, None
        self._simple_gate_log(
            "CFD 完成门：结果登记基线 = {} 个 CFD 已 9 族齐套（Case {}）".format(
                baseline, case_prefix))
        state = {"at": 0.0, "count": baseline}

        def _probe(_cfd_id):
            """齐套 CFD 数比发送前基线多 → True；没多 → False；读不到 → None（不表态）。

            归因粒度如实是「本 Case 本轮有没有新齐套的 CFD」，不是 per-cfdId：
            数字计数器与 CFD GUID 之间没有映射（三套 id 空间互不相通），这里不假装能对齐。
            """
            now = time.time()
            if now - state["at"] < self._GATE_RESULT_PROBE_MIN_INTERVAL_SECONDS:
                return None
            state["at"] = now
            count = _complete_count()
            if count is None:
                return None
            state["count"] = count
            return count > baseline

        return case_prefix, _probe

    def _simple_gate_wait_section(self, key, ctx):
        """段间完成门 + 结构化状态落盘（只读控制面：任务队列 /api/gate）。

        只做投影落盘：判据与放行仍在 mup_completion_watch / CompletionGate；
        写状态失败不改变判定（wt_gate_state.publish 自身吞异常）。
        """
        if key not in self._GATE_SECTIONS:
            return True, ""
        self._simple_gate_progress_snapshot = {}
        # 取消归因只对本次等待有效：上一段/上一次的取消集合与基线必须清掉，
        # 否则综合段会把 60s 前那一段的取消记到新段落头上。
        self._simple_gate_case_prefix = ""
        self._simple_gate_cancel_baseline = None
        self._simple_gate_cancelled_ns = []
        self._simple_gate_cancel_probe_at = 0.0
        self._simple_gate_abort_reason = ""
        # 段落钟在首次落盘前就位：elapsedSeconds 才不会沿用上一段/上一次运行的旧值。
        self._simple_gate_wait_started = time.time()
        self._simple_gate_last_hint = self._simple_gate_wait_started
        self._simple_publish_gate_state("waiting", key, ctx)
        ok, reason = False, ""
        terminal = "failed"
        try:
            ok, reason = self._simple_gate_wait_section_impl(key, ctx)
            terminal = "passed" if ok else "failed"
            return ok, reason
        except _SimpleGateCancelled:
            terminal = "cancelled"
            reason = reason or "用户停止排队：完成门等待被打断"
            raise
        except Exception as exc:  # noqa: BLE001 —— 终态照原样上抛，但要落一次 failed
            reason = "完成门异常：{}".format(exc)
            raise
        finally:
            if key == "comprehensive":
                # 终态补一次强制探测：取消/失败归因不能等到下一拍 60s。
                self._simple_probe_synthesis_cancels(force=True)
            self._simple_publish_gate_state(terminal, key, ctx, reason=reason)

    def _simple_gate_wait_section_impl(self, key, ctx):
        """后台线程：跑段间完成门，返回 (ok, 诊断)。不碰 Tk 控件。"""
        if key not in self._GATE_SECTIONS:
            return True, ""
        ctx = ctx or {}
        if ctx.get("build_error"):
            return False, "完成门上下文构建失败：{}".format(ctx["build_error"])
        if self._simple_gate_db_face_enabled():
            return self._simple_gate_wait_section_db(key, ctx)
        try:
            import mup_paths
            completion = _completion_gate_module()
        except Exception as exc:
            return False, "完成门模块不可用：{}".format(exc, _import_error_hint(exc))
        root = mup_paths.vault_root()
        if not root:
            return False, "完成门无法定位 MUP vault 根（mup_paths.data_root 不可用）"
        # 段落钟已由 _simple_gate_wait_section 在首次落盘前设好（勿覆盖，否则
        # 第一次心跳的 elapsed 会从 impl 起点重新计时，与 startedAt 脱节）。
        send_wall = float(ctx.get("launch_wall") or time.time())
        if key == "cfd":
            case_prefix, result_probe = self._simple_gate_cfd_result_channels(ctx)
            gate = completion.CompletionGate(
                root, timeout_seconds=self._GATE_CFD_TIMEOUT_SECONDS,
                sleep=self._simple_gate_sleep,
                case_prefix=case_prefix or None, result_probe=result_probe,
                on_progress=self._simple_on_gate_progress)
            self._simple_gate_log(
                "CFD 完成门：基线 logout {} 个，等待发送后新 cfdId（窗口 {:.0f}s）".format(
                    len(ctx.get("bin_baseline") or ()), self._GATE_ID_DISCOVERY_SECONDS))
            if case_prefix or result_probe is not None:
                self._simple_gate_log(
                    "CFD 完成门：结果登记走双通道（文件面前缀={}；DB 9 族探针={}）".format(
                        case_prefix or "未解析", "已接" if result_probe else "未接"))
            ids = self._simple_wait_new_cfd_ids(
                root, ctx.get("bin_baseline") or {}, send_wall, 1)
            if not ids:
                return False, ("CFD 完成门：发送后未发现新的 CALCUL_log_out_<id>.xml"
                               "（发送未发生或落盘失败，cfdId 无从确认）")
            failures = []
            for cfd_id in ids:
                self._simple_gate_log(
                    "CFD 完成门：等待 cfdId={}（logout 新鲜 + 结果登记齐套）".format(cfd_id))
                frame = gate.wait_cfd(cfd_id, send_wall=send_wall)
                self._simple_gate_log("CFD 完成门 cfdId={} → {}｜{}".format(
                    cfd_id, frame.get("status"), frame.get("reason")))
                if not frame.get("ok"):
                    failures.append("cfdId={} status={} {}".format(
                        cfd_id, frame.get("status"), frame.get("reason")))
            if failures:
                return False, "CFD 完成门未通过：" + "；".join(failures)
            return True, "CFD 完成门通过：cfdId={}".format(ids)

        gate = completion.CompletionGate(
            root, timeout_seconds=self._GATE_COMPREHENSIVE_TIMEOUT_SECONDS,
            sleep=self._simple_gate_sleep,
            on_progress=self._simple_on_gate_progress)
        site = str(ctx.get("site") or "")
        site_label = str(ctx.get("site_label") or site)
        case_prefix = str(ctx.get("case_prefix") or "")
        expected_ns, expected_source, created_ns, cancelled, ns_error = (
            self._simple_resolve_expected_ns(ctx))
        if ns_error:
            return False, ns_error

        # 取消归因基线：发送前那次查询的执行记录指纹（ctx 里是发送前快照）。
        # DB 当时不可用 → None → 本轮不做取消采信（宁可晚报，不误判）。
        self._simple_gate_case_prefix = case_prefix
        baseline_rows = ctx.get("baseline_synthesis_rows")
        self._simple_gate_cancel_baseline = (
            self._simple_synthesis_signatures(baseline_rows)
            if isinstance(baseline_rows, list) else None)
        self._simple_gate_cancelled_ns = []
        self._simple_gate_cancel_probe_at = 0.0

        self._simple_gate_log(
            "综合完成门：站点={} 产物前缀={}（来源={}）期望综合号={}（来源={}）".format(
                site_label or "自动发现", case_prefix or "-",
                ctx.get("case_source") or "-", expected_ns or "自动发现",
                expected_source))
        try:
            frame = gate.wait_comprehensive(site, send_wall=send_wall,
                                            expected_ns=expected_ns or None,
                                            case_prefix=case_prefix or None,
                                            site_label=site_label or None)
        except _SimpleGateAborted as exc:
            # 取消已确认：不等超时，直接 fail-closed；每号状态仍是 cancelled。
            return False, "综合完成门提前终止：{}".format(
                exc.reason or "外部证据判定不可完成")
        self._simple_gate_log("综合完成门 → {}｜{}".format(frame.get("status"), frame.get("reason")))
        if not frame.get("ok"):
            return False, "综合完成门未通过：{} {}".format(frame.get("status"), frame.get("reason"))

        # 门通过后才允许直取；直取失败同样 fail-closed，不推进残余 GUI。
        export_ok, export_detail = self._simple_export_after_gate(
            ctx, frame, root, expected_ns)
        if not export_ok:
            return False, export_detail
        return True, "综合完成门通过：站点={} 产物前缀={} 综合号={}；{}".format(
            frame.get("siteLabel") or site_label,
            frame.get("casePrefix") or frame.get("targetSite") or case_prefix,
            frame.get("expectedNs") or expected_ns or frame.get("targetN"),
            export_detail)

    # ── 库面完成门（内网模式 B：服务器 Vault 不可见，只有 SQL 可达）──────────
    def _simple_gate_db_face_enabled(self):
        var = getattr(self, "simple_gate_db_var", None)
        try:
            return bool(var is not None and var.get())
        except Exception:  # noqa: BLE001 —— 界面变量异常时保持旧行为（Vault 面）
            return False

    def _simple_gate_db_case_token(self, ctx):
        """库面判据的 Case 令牌：优先产物前缀 GUID；否则退回站点名（由等待器验唯一）。"""
        token = str(ctx.get("case_prefix") or "").strip()
        if token and self._simple_is_case_guid(token):
            return token
        site = str(ctx.get("site") or "").strip()
        if not site:
            return ""
        try:
            identity = self._simple_resolve_case_identity(site)
            prefix = str(identity.case_prefix or "")
            if prefix and self._simple_is_case_guid(prefix):
                ctx["case_prefix"] = prefix
                ctx["case_source"] = identity.source
                return prefix
        except Exception as exc:  # noqa: BLE001 —— 解析失败退回站点名，等待器会明确报错
            self._simple_gate_log(
                "库面完成门：Case 身份解析失败（{}），退回按站点名唯一匹配".format(exc),
                "warning")
        return site

    def _simple_resolve_expected_ns(self, ctx):
        """发送后确定「本次要等的综合号」集合（Vault 面与库面共用，唯一 owner）。

        返回 `(expected_ns, source, created_ns, cancelled, error)`；`error` 非空表示
        本次发送没有可等的产物（如新建卡全被取消），调用方按失败处理。
        以 LocalDB 实际新增卡号为准（U-6 n 漂移 / U-10 DEMO 综合1 Cancel）。
        """
        expected_ns = list(ctx.get("expected_ns") or [])
        expected_source = str(ctx.get("expected_ns_source") or "param-table")
        cancelled = list(ctx.get("cancelled_ns") or [])
        created_ns = ctx.get("created_ns")
        case_prefix = str(ctx.get("case_prefix") or "")
        if case_prefix and self._simple_is_case_guid(case_prefix):
            current_rows = self._simple_query_synthesis_numbers(case_prefix)
            baseline = ctx.get("baseline_synthesis")
            if isinstance(current_rows, list) and isinstance(baseline, list):
                import export_s7_wiring as wiring
                new_ns, db_source, cancelled = wiring.db_expected_numbers(
                    current_rows, baseline)
                if db_source == "db-new":
                    expected_ns = new_ns
                    expected_source = "db-new"
                    created_ns = sorted(set(new_ns) | set(cancelled))
                elif db_source == "db-new-all-cancelled":
                    return [], expected_source, None, cancelled, (
                        "综合完成门：发送后新建综合卡均被取消（{}），无产物可等".format(
                            cancelled))
                else:
                    baseline_max = max([int(n) for n in baseline] or [0])
                    expected_ns = wiring.actual_card_numbers(
                        ctx.get("param_rows") or [], baseline_max=baseline_max,
                        excluded_ns=cancelled)
                    expected_source = "param-table-minus-cancelled"
                    created_ns = sorted(set(expected_ns) | set(cancelled))
                self._simple_gate_log(
                    "综合完成门：实际建卡号={}（来源={}；基线={}；取消={}）".format(
                        expected_ns or "-", expected_source,
                        sorted(int(n) for n in baseline) or "-",
                        cancelled or "-"))
            elif current_rows is None:
                self._simple_gate_log(
                    "综合完成门：LocalDB 不可用，沿用 paramTable 期望号 {}".format(
                        expected_ns or "自动发现"), "warning")
        ctx["expected_ns"] = list(expected_ns)
        ctx["expected_ns_source"] = expected_source
        ctx["cancelled_ns"] = list(cancelled)
        ctx["created_ns"] = created_ns
        return expected_ns, expected_source, created_ns, cancelled, ""

    def _simple_gate_wait_section_db(self, key, ctx):
        """库面完成门：只读轮询 DB 状态，不依赖本地 Vault。

        判据 owner = `mup_compute_wait`（与 Vault 文件面不等价，见其模块 docstring）：
          · CFD：**本轮新建** DASCFDObject 的 ExecutionStatus/ErrorCode + 9 族
            （发送前拍 Id 基线、发送后取差集；基线不可得才退回等 Case 下全部）；
          · 综合：按 `_simple_resolve_expected_ns` 得到的综合号集合等待。
        综合门通过后**不做 Vault 直取**：内网客户端看不到服务器 Vault，
        直取必然失败；只放行到下一段，导出由 export_result 环节/可访问 Vault 的环境负责。
        """
        try:
            wait_mod = _compute_wait_module()
            import mup_sql
        except Exception as exc:  # noqa: BLE001
            return False, "库面完成门模块不可用：{}".format(exc, _import_error_hint(exc))
        db = mup_sql.default_db_name()
        token = self._simple_gate_db_case_token(ctx)
        if not token:
            return False, "库面完成门：无法确定 Case（项目文件夹/站点名为空，且无产物前缀）"
        timeout_seconds = (self._GATE_CFD_TIMEOUT_SECONDS if key == "cfd"
                           else self._GATE_COMPREHENSIVE_TIMEOUT_SECONDS)
        if db.lower().endswith(self.COPY_DB_SUFFIXES):
            self._simple_gate_log(
                "库面完成门：目标库 {} 是副本库；真实计算不会写回副本，等待可能永不完成"
                "（内网主库测试请把 MUP_LOCALDB_NAME 指向实际计算库）".format(db),
                "warning")

        expected_ns = []
        source = ""
        cancelled = []
        if key != "cfd":
            try:
                expected_ns, source, _created, cancelled, ns_error = (
                    self._simple_resolve_expected_ns(ctx))
            except Exception as exc:  # noqa: BLE001 —— 判定面异常一律 fail-closed
                return False, "库面完成门异常：{}".format(exc)
            if ns_error:
                return False, ns_error
            if not expected_ns:
                return False, (
                    "库面完成门：没有可等待的综合号（来源={}）；"
                    "若发送未建卡请检查综合环节".format(source))
            self._simple_gate_log(
                "库面完成门：等待综合号 {}（来源={}；取消={}）".format(
                    expected_ns, source, cancelled or "-"))

        def _on_event(frame):
            self._simple_gate_log("库面完成门[{}]：{}".format(
                key, frame.get("reason") or ""))
            try:
                target = {"casePrefix": frame.get("caseId") or token}
                if key == "cfd":
                    states = {
                        str(t.get("id") or t.get("label")): t.get("state")
                        for t in frame.get("targets") or []}
                else:
                    # 与 Vault 面共用键空间：键必须是综合号，取消覆盖
                    # （`_simple_apply_cancel_states` 按 int(key) 匹配）才生效。
                    target["expectedNs"] = [int(n) for n in expected_ns]
                    states = {}
                    for t in frame.get("targets") or []:
                        number = t.get("synthesisNumber")
                        label = (str(number) if number is not None
                                 else str(t.get("id") or t.get("label") or ""))
                        states[label] = t.get("state")
                self._simple_gate_progress_snapshot = {
                    "stage": key,
                    "status": frame.get("status"),
                    "target": target,
                    "progress": {"states": states},
                    "evidence": {"db": db, "counts": frame.get("counts"),
                                 "targets": frame.get("targets")},
                }
                self._simple_publish_gate_state("waiting", key, ctx)
            except Exception:  # noqa: BLE001 —— 观察面失败不改变判定
                pass

        # 审计 U3：只等「本轮新建」的 CFD，而不是 Case 下全部 CFD 对象。
        # 基线由发送前 `_simple_gate_build_context` 拍摄；拍不到 → 退回旧行为。
        cfd_ids = None
        if key == "cfd":
            baseline = ctx.get("cfd_ids_baseline")
            if isinstance(baseline, (list, tuple, set)):
                try:
                    current = wait_mod.list_case_cfd_ids(db, token)
                except Exception as exc:  # noqa: BLE001 —— 拿不到本轮目标就不能放行
                    return False, "库面完成门：读取本轮新建 CFD 失败：{}".format(exc)
                known = {str(x) for x in baseline}
                cfd_ids = [x for x in current if str(x) not in known]
                if not cfd_ids:
                    return False, (
                        "库面完成门：发送后未发现新的 CFD 对象（基线 {} 个）；"
                        "创建/发送可能未发生".format(len(known)))
                self._simple_gate_log(
                    "库面完成门：发送前基线 {} 个 CFD，发送后新增 {} 个，"
                    "本轮只等新增对象".format(len(known), len(cfd_ids)))
            else:
                self._simple_gate_log(
                    "库面完成门：无发送前 CFD 基线（库不可达或旧流程），"
                    "退回等 Case 下全部 CFD（历史 pending 对象会拖到超时）",
                    "warning")

        poll_seconds = float(getattr(wait_mod, "DEFAULT_POLL_SECONDS", 30.0))
        self._simple_gate_log(
            "库面完成门[{}]：db={} case={} timeout={:.0f}s poll={:.0f}s（只读 SELECT）".format(
                key, db, token, timeout_seconds, poll_seconds))
        waiter = wait_mod.ComputeWaiter(sleep=self._simple_gate_sleep)
        try:
            if key == "cfd":
                frame = waiter.wait(
                    db=db, kind=wait_mod.KIND_CFD, case_token=token,
                    cfd_ids=cfd_ids,
                    timeout_seconds=timeout_seconds, poll_seconds=poll_seconds,
                    on_event=_on_event)
            else:
                frame = waiter.wait(
                    db=db, kind=wait_mod.KIND_SYNTHESIS, case_token=token,
                    synthesis_numbers=[int(n) for n in expected_ns],
                    timeout_seconds=timeout_seconds, poll_seconds=poll_seconds,
                    on_event=_on_event)
        except _SimpleGateCancelled:
            raise
        except _SimpleGateAborted as exc:
            return False, "库面完成门提前终止：{}".format(
                exc.reason or "外部证据判定不可完成")
        except Exception as exc:  # noqa: BLE001 —— 门自身异常一律 fail-closed
            return False, "库面完成门异常：{}".format(exc)
        self._simple_gate_log("库面完成门[{}] → {}｜{}".format(
            key, frame.get("status"), frame.get("reason")))
        if not frame.get("ok"):
            return False, "库面完成门未通过：{} {}".format(
                frame.get("status"), frame.get("reason"))
        if key == "comprehensive":
            self._simple_gate_log(
                "库面完成门：跳过 Vault 直取（客户端不可见服务器 Vault）；"
                "导出请走 export_result 环节，或把结果目录同步到本机后离线导出",
                "warning")
        return True, "库面完成门通过：{}（db={}）".format(frame.get("reason"), db)

    def _simple_weather_data_layer(self):
        """数据层录入气象对象（模式 B）：MUP C# 服务算矩阵 → 副本 LocalDB。

        与「新建气象数据」GUI 流程并列，不改动原流程文件：
          · TI/TISD 矩阵：C# 服务导入（已与 GUI 金样逐格一致）；
          · 风频矩阵：FillStatisticsFromTimeSeries（内网正常；本机受限时仅告警）；
          · 写入：默认只允许 *_verify / *_test / *_sandbox 副本库，生产库需 CLI 显式授权。
        """
        try:
            import mup_weather_import
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("数据层录入", "mup_weather_import 不可用：{}".format(exc, _import_error_hint(exc)),
                                 parent=getattr(self, "root", None))
            return
        if getattr(self, "_weather_import_running", False):
            messagebox.showinfo("数据层录入", "上一次录入仍在进行，请稍候。",
                                parent=getattr(self, "root", None))
            return
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if not work_dir or not os.path.isdir(work_dir):
            messagebox.showinfo("数据层录入", "请先选择项目工作目录。",
                                parent=getattr(self, "root", None))
            return
        try:
            entries = wt_project_workdir_parser.parse_all_masts(
                work_dir, project_params=getattr(self, "project_params", {}) or {})
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("数据层录入", "测风塔解析失败：{}".format(exc),
                                 parent=getattr(self, "root", None))
            return
        if not entries:
            messagebox.showinfo("数据层录入", "项目目录下未解析到测风塔（03-测风塔数据）。",
                                parent=getattr(self, "root", None))
            return
        db = self._datalayer_ask_copy_db("数据层录入", self._copy_db_default_name("weather"))
        if not db:
            return
        vault_root = filedialog.askdirectory(
            title="选择配对副本 vault 根（不得指向生产 vault）",
            initialdir="H:/ProgramData/Meteodyn",
            parent=getattr(self, "root", None))
        if not vault_root:
            return
        plan_names = []
        jobs = []
        for ent in entries:
            mast = str(ent.get("mastName") or "").strip() or "mast"
            name = "{}_副本".format(mast)
            try:
                height = float(str(ent.get("hubHeight") or "125").strip() or 125)
            except ValueError:
                height = 125.0
            try:
                lat = float(str(ent.get("latitude") or "0").strip() or 0)
                lon = float(str(ent.get("longitude") or "0").strip() or 0)
                elev = float(str(ent.get("elevation") or "0").strip() or 0)
            except ValueError:
                messagebox.showerror("数据层录入", "塔 {} 的经纬度/海拔不是数值。".format(mast),
                                     parent=getattr(self, "root", None))
                return
            from pathlib import Path as _Path
            tim_path = str(ent.get("mastImportFilePath") or "").strip()
            tim_is_internal = False
            if tim_path and os.path.isfile(tim_path):
                try:
                    with open(tim_path, "rb") as _fh:
                        tim_is_internal = b"VERSION2.0" in _fh.read(32)
                except OSError:
                    tim_is_internal = False
            files = mup_weather_import.SourceFiles(
                tim=_Path(tim_path) if tim_is_internal else None,
                ti=_Path(ent["tiFilePath"]) if ent.get("tiFilePath") else None,
                tisd=_Path(ent["tisFilePath"]) if ent.get("tisFilePath") else None,
            )
            tim_from = None if tim_is_internal else mast
            spec = mup_weather_import.MastSpec(
                name=name, latitude=lat, longitude=lon, elevation=elev,
                height=height, access_level=mup_weather_import.ACCESS_LEVELS["private"],
            )
            jobs.append((spec, files, tim_from))
            plan_names.append(name)
        if not messagebox.askyesno(
                "数据层录入",
                "将向副本库 {} 写入 {} 个气象对象：\n{}\n副本 vault：{}\n\n继续？".format(
                    db, len(jobs), "、".join(plan_names), vault_root),
                parent=getattr(self, "root", None)):
            return
        self._weather_import_running = True
        self._append_log("数据层录入开始：db={} masts={}".format(db, len(jobs)), tag="system")

        def _worker():
            results = []
            for spec, files, tim_from in jobs:
                out_dir = os.path.join(work_dir, "04-WT输出", "weather_import", spec.name)
                try:
                    res = mup_weather_import.run(
                        spec, files, db, apply=True, out_dir=out_dir,
                        vault_root=vault_root,
                        tim_from=tim_from, source_db=_weather_source_db())
                except Exception as exc:  # noqa: BLE001
                    results.append((spec.name, False, "异常：{}".format(exc)))
                    continue
                detail = res.message
                if res.data.get("verify"):
                    detail += " counts={}".format(res.data["verify"].get("counts"))
                for w in res.data.get("warnings") or []:
                    self.root.after(0, lambda w=w, n=spec.name: self._append_log(
                        "{} 警告：{}".format(n, w), tag="warning"))
                results.append((spec.name, res.ok, detail))

            def _finish():
                self._weather_import_running = False
                for name, ok, detail in results:
                    self._append_log(
                        "数据层录入 {}：{}".format(name, detail),
                        tag="success" if ok else "error")
                ok_count = sum(1 for _, ok, _ in results if ok)
                all_ok = (ok_count == len(results) and len(results) > 0)
                self._set_datalayer_status("weather", "完成" if all_ok else "失败", "success" if all_ok else "danger")
                messagebox.showinfo(
                    "数据层录入",
                    "完成：{}/{} 成功\n\n{}".format(
                        ok_count, len(results),
                        "\n".join("{}: {}".format(n, d) for n, _, d in results)),
                    parent=getattr(self, "root", None))

            self.root.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _simple_turbine_data_layer(self):
        """数据层录入风机类型（模式 B）：.wtg 解析 → blob 重建 → 副本 LocalDB。

        与「新建风机类型」GUI 向导并列，不改动原流程文件（对标气象数据层录入）：
          · 曲线 blob：BinaryFormatter DataSet（RemotingFormat=Binary + CultureInfo(30724)），
            已与 GUI 金样逐字节一致（6491/6491 diff=0，2026-11-04 双验证）；
          · 写入：默认只允许 *_verify / *_test / *_sandbox 副本库，生产库需 CLI 显式授权；
          · .wtg 原文不留存（与 GUI 一致）；轮毂高度/海拔无库级落点，仅记入 plan.json。
        """
        try:
            import mup_turbine_import
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("数据层录入", "mup_turbine_import 不可用：{}".format(exc, _import_error_hint(exc)),
                                 parent=getattr(self, "root", None))
            return
        if getattr(self, "_turbine_import_running", False):
            messagebox.showinfo("数据层录入", "上一次录入仍在进行，请稍候。",
                                parent=getattr(self, "root", None))
            return
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        initial_dir = os.path.join(work_dir, "03-WT输入") if work_dir and os.path.isdir(
            os.path.join(work_dir, "03-WT输入")) else (work_dir or None)
        wtg_path = filedialog.askopenfilename(
            title="选择风机 .wtg 文件（原文不留存）",
            filetypes=[("Windographer 风机文件", "*.wtg"), ("所有文件", "*.*")],
            initialdir=initial_dir, parent=getattr(self, "root", None))
        if not wtg_path:
            return
        parsed = mup_turbine_import.parse_wtg(wtg_path)
        if not parsed.ok:
            messagebox.showerror("数据层录入", "解析 .wtg 失败：{}".format(parsed.message),
                                 parent=getattr(self, "root", None))
            return
        meta = parsed.data["wtg_meta"]
        from pathlib import Path as _Path
        prefix = mup_turbine_import.description_prefix(meta["description"]) or \
            _Path(wtg_path).stem
        name = simpledialog.askstring(
            "数据层录入", "风机类型名称（WTType.Name）：",
            initialvalue="{}-Test".format(prefix), parent=getattr(self, "root", None))
        if not name or not name.strip():
            return
        model = simpledialog.askstring(
            "数据层录入", "风机型号 TurbineModel（GUI 亦为用户输入）：",
            initialvalue=prefix, parent=getattr(self, "root", None))
        if model is None:
            return
        version_name = simpledialog.askstring(
            "数据层录入", "曲线版本名（如 Cp0.429，必填）：",
            parent=getattr(self, "root", None))
        if not version_name or not version_name.strip():
            return
        db = self._datalayer_ask_copy_db("数据层录入", self._copy_db_default_name("turbine"))
        if not db:
            return
        if not messagebox.askyesno(
                "数据层录入",
                "将向副本库 {} 写入风机类型：\n  名称：{}\n  型号：{}\n  曲线版本：{}\n"
                "  点位：{} 个（功率+推力）\n\n继续？".format(
                    db, name.strip(), model.strip() or "（空）", version_name.strip(),
                    len(parsed.data["points"])),
                parent=getattr(self, "root", None)):
            return
        spec = mup_turbine_import.TurbineSpec(
            name=name.strip(), version_name=version_name.strip(),
            turbine_model=model.strip(),
            access_level=2,  # Private（GUI 建型默认，MTDAccessLevel.Private=2）
        )
        self._turbine_import_running = True
        self._append_log("风机类型数据层录入开始：db={} name={}".format(db, spec.name), tag="system")

        def _worker():
            out_dir = os.path.join(work_dir or os.getcwd(), "04-WT输出", "turbine_import", spec.name)
            try:
                res = mup_turbine_import.run(spec, wtg_path, db, apply=True, out_dir=out_dir)
            except Exception as exc:  # noqa: BLE001
                res = None
                detail = "异常：{}".format(exc)
            else:
                detail = res.message
                if res.data.get("verify"):
                    detail += " counts={}".format(res.data["verify"].get("counts"))
                for issue in res.issues:
                    self.root.after(0, lambda i=issue: self._append_log(
                        "风机类型数据层录入 issue：{} {}".format(i.code, i.message), tag="warning"))

            def _finish():
                self._turbine_import_running = False
                ok = bool(res and res.ok)
                self._set_datalayer_status("turbine", "完成" if ok else "失败", "success" if ok else "danger")
                self._append_log("风机类型数据层录入 {}：{}".format(
                    spec.name, detail), tag="success" if ok else "error")
                if ok:
                    messagebox.showinfo(
                        "数据层录入",
                        "风机类型 {} 已写入 {} 并通过写后校验。\n\nwttype_id={}".format(
                            spec.name, db, res.data.get("plan", {}).get("wttype_id", "")),
                        parent=getattr(self, "root", None))
                else:
                    rollback = res.data.get("rollback", "") if res else ""
                    messagebox.showerror(
                        "数据层录入",
                        "风机类型 {} 写入失败：{}\n{} ".format(
                            spec.name, detail,
                            "\n回滚脚本：{}".format(rollback) if rollback else ""),
                        parent=getattr(self, "root", None))

            self.root.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _simple_terrain_data_layer(self):
        """数据层录入地形图（模式 B，对标气象/风机数据层录入）：GeoTIFF 元数据解析
        → WGS84 footprint → GeoData+Files 两行落库 + vault 原样复制。

        与「新建地形信息数据」GUI 流程并列，不改动原流程文件：
          · 与 GUI 金样逐字段同构（WktProjection=NULL、FileExtension=5、Nature=1、
            Longitude/Latitude=0.0、AccessLevel=2，2026-11-04 生产金样观测）；
          · 默认只允许副本库 *_verify/_test/_sandbox + 配对副本 vault（生产 vault 拒写）；
          · 站点挂载（--site）为 CLI 扩展，此处走 GeoData 全局库路线。
        """
        try:
            import mup_terrain_import
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("数据层录入", "mup_terrain_import 不可用：{}".format(exc, _import_error_hint(exc)),
                                 parent=getattr(self, "root", None))
            return
        if getattr(self, "_terrain_import_running", False):
            messagebox.showinfo("数据层录入", "上一次录入仍在进行，请稍候。",
                                parent=getattr(self, "root", None))
            return
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        initial_dir = os.path.join(work_dir, "03-WT输入", "02-地形图") if work_dir and os.path.isdir(
            os.path.join(work_dir, "03-WT输入", "02-地形图")) else (work_dir or None)
        tif_path = filedialog.askopenfilename(
            title="选择地形 GeoTIFF（原样字节复制进副本 vault）",
            filetypes=[("GeoTIFF", "*.tif *.tiff"), ("所有文件", "*.*")],
            initialdir=initial_dir, parent=getattr(self, "root", None))
        if not tif_path:
            return
        parsed = mup_terrain_import.parse_geotiff(tif_path)
        if not parsed.ok:
            messagebox.showerror("数据层录入", "解析 GeoTIFF 失败：{}".format(parsed.message),
                                 parent=getattr(self, "root", None))
            return
        meta = parsed.data["meta_obj"]
        from pathlib import Path as _Path
        name = simpledialog.askstring(
            "数据层录入", "地形名称（GeoData.Title）：",
            initialvalue=_Path(tif_path).stem, parent=getattr(self, "root", None))
        if not name or not name.strip():
            return
        db = self._datalayer_ask_copy_db("数据层录入", self._copy_db_default_name("terrain"))
        if not db:
            return
        vault_root = filedialog.askdirectory(
            title="选择配对副本 vault 根（不得指向生产 vault）",
            initialdir="H:/ProgramData/Meteodyn",
            parent=getattr(self, "root", None))
        if not vault_root:
            return
        if not messagebox.askyesno(
                "数据层录入",
                "将向副本库 {} 写入地形资产：\n  名称：{}\n  文件：{}\n  尺寸：{} x {} 像元\n"
                "  投影：EPSG:{}（tif GeoKeys）\n  MD5：{}\n  副本 vault：{}\n\n继续？".format(
                    db, name.strip(), _Path(tif_path).name, meta.width, meta.height,
                    meta.epsg if meta.epsg else "--", meta.md5.hex().upper()[:16] + "…",
                    vault_root),
                parent=getattr(self, "root", None)):
            return
        spec = mup_terrain_import.TerrainSpec(
            terrain_name=name.strip(),
            access_level=2,  # Private（GUI「地理信息数据」金样默认，MTDAccessLevel.Project=2）
        )
        self._terrain_import_running = True
        self._append_log("地形数据层录入开始：db={} name={}".format(db, spec.terrain_name),
                         tag="system")

        def _worker():
            out_dir = os.path.join(work_dir or os.getcwd(), "04-WT输出", "terrain_import",
                                   spec.terrain_name)
            try:
                res = mup_terrain_import.run(spec, tif_path, db, apply=True,
                                             out_dir=out_dir, vault_root=vault_root)
            except Exception as exc:  # noqa: BLE001
                res = None
                detail = "异常：{}".format(exc)
            else:
                detail = res.message
                if res.data.get("verify"):
                    detail += " counts={}".format(res.data["verify"].get("counts"))
                for issue in res.issues:
                    self.root.after(0, lambda i=issue: self._append_log(
                        "地形数据层录入 issue：{} {}".format(i.code, i.message), tag="warning"))

            def _finish():
                self._terrain_import_running = False
                ok = bool(res and res.ok)
                self._set_datalayer_status("terrain", "完成" if ok else "失败", "success" if ok else "danger")
                self._append_log("地形数据层录入 {}：{}".format(
                    spec.terrain_name, detail), tag="success" if ok else "error")
                if ok:
                    messagebox.showinfo(
                        "数据层录入",
                        "地形 {} 已写入 {} 并通过写后校验（GeoData+Files 两行，与 GUI 金样同构）。\n\n"
                        "geodata_id={}".format(spec.terrain_name, db,
                                               res.data.get("plan", {}).get("geodata_id", "")),
                        parent=getattr(self, "root", None))
                else:
                    rollback = res.data.get("rollback", "") if res else ""
                    messagebox.showerror(
                        "数据层录入",
                        "地形 {} 写入失败：{}\n{} ".format(
                            spec.terrain_name, detail,
                            "\n回滚脚本：{}".format(rollback) if rollback else ""),
                        parent=getattr(self, "root", None))

            self.root.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

    # ── 表单四接口数据层录入（元素/绘图/CFD/综合）：共用骨架 ──────────────────
    #
    # 与气象/风机/地形三个按钮同一条红线：生产 MUPLocalDb 一律拒写，只允许
    # *_verify / _test / _sandbox 副本库（与 mup_weather_import.apply_ok 白名单同口径）。
    # 闸门在 GUI 侧无条件先跑一遍，不靠接口自己的守卫兜底 —— 总控台永远没有写生产库的权限。
    #
    # 这四个接口都只写库、不写 vault（mup_*_import 里没有 vault 落点），
    # 所以这里不弹「选副本 vault 根」：拿一个没人用的目录只会让人以为它会写进去。
    COPY_DB_SUFFIXES = ("_verify", "_test", "_sandbox")

    # 副本库默认名：由生产库名 + 后缀派生，而不是写死一串 `MUPLocalDb_xxx_verify`。
    # 为什么改（2026-11-15 用户实测）：原来 10 处入口各自写死一个默认名
    # （MUPLocalDb_cfd_verify / _site_verify / ...），这些库**在本机一个都不存在**，
    # 用户点「开始」只会拿到 `Login failed ... Cannot open database`，而界面从不提示
    # 「这个库需要先建」。对「从零开始建站」的业务流程来说，让用户面对一个凭空出现的
    # 库名是错的——默认值应当是**可推导的**，并且在不存在时给出建库入口。
    @classmethod
    def _prod_db_name(cls):
        """生产库名（mup_sql.default_db_name 是唯一权威来源，此处不再写死）。"""
        try:
            import mup_sql
            return str(mup_sql.default_db_name() or "").strip() or "MUPLocalDb"
        except Exception:  # noqa: BLE001
            return "MUPLocalDb"

    @classmethod
    def _copy_db_default_name(cls, purpose=""):
        """副本库默认名：<生产库名>_<用途>_verify（无用途则 <生产库名>_verify）。"""
        prod = cls._prod_db_name()
        tag = str(purpose or "").strip()
        return "{}_{}_verify".format(prod, tag) if tag else "{}_verify".format(prod)

    # 编排契约（99_synthesis/2026-11-05-form-fix-codex.md §5）：退出码 → 用户下一步做什么。
    DATALAYER_EXIT_HINTS = {
        0: "成功",
        2: "输入不合法（含非整数跨度、选择器歧义）：改参数再来",
        3: "计算/生成失败",
        4: "库守卫或读写失败：核对副本库名与连接",
        5: "写后校验失败（已自动回滚）：看校验原因，别原样重试",
        6: "同名/同(风向,稳定度)对象已存在：换名字或换参数再来",
        7: "缺前置条件：先补地形/绘图/元素/工况，再回来重试同一份输入",
    }

    # 绘图表单的 GUI 侧默认值，与 mup_mapping_import.MappingSpec 的字段默认同口径。
    MAPPING_DEFAULT_HEIGHT = 125.0
    MAPPING_DEFAULT_STEP = 100.0

    _ELEMENT_KIND_LABEL = {"mast": "测风点", "turbine": "风机", "result": "结果点"}

    def _datalayer_dlg(self, kind, label, message, **kwargs):
        """统一弹窗出口（parent 用 root，与气象/风机/地形范式一致）。"""
        return getattr(messagebox, kind)(label, message,
                                         parent=getattr(self, "root", None), **kwargs)

    def _datalayer_busy(self, lock_attr, label):
        """防重入：同一接口上一次录入没结束就不再开第二个（各自独立持锁）。"""
        if getattr(self, lock_attr, False):
            self._datalayer_dlg("showinfo", label, "上一次录入仍在进行，请稍候。")
            return True
        return False

    def _datalayer_work_dir(self, label):
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if not work_dir or not os.path.isdir(work_dir):
            self._datalayer_dlg("showinfo", label, "请先选择项目工作目录。")
            return ""
        return work_dir

    @classmethod
    def _copy_db_exists(cls, db):
        """只读探测副本库是否存在。返回 True/False；探测不了返回 None（未知）。

        走 mup_sql.run_sql（唯一 SQL 出口），只查 master 的 DB_ID，不碰任何业务表。
        """
        name = str(db or "").strip()
        if not name:
            return None
        try:
            import mup_sql
            escaped = name.replace("'", "''")
            ok, out, _err = mup_sql.run_sql(
                "master",
                "SET NOCOUNT ON; SELECT CASE WHEN DB_ID(N'{}') IS NULL "
                "THEN '0' ELSE '1' END;".format(escaped),
                timeout=30)
        except Exception:  # noqa: BLE001
            return None
        if not ok:
            return None
        value = (out or "").strip().splitlines()
        if not value:
            return None
        return value[-1].strip() == "1"

    @classmethod
    def _copy_db_identity_count(cls, db):
        """只读：副本库里 MUPUserObject 身份行数量。None = 无法确认。

        空库/空壳库的判定依据（2026-11-15 实测）：MUP 写者启动时从 dbo.Identities
        读 Discriminator='MUPUserObject' 的身份行；0 行时每个写者都报
        「无法确定 OwnerId」，全链 10 个步骤全部失败。存在性检查不够，必须查身份行。
        """
        name = str(db or "").strip()
        if not name:
            return None
        try:
            import mup_sql
            ok, out, _err = mup_sql.run_sql(
                name,
                "SET NOCOUNT ON; SELECT CAST(COUNT(*) AS VARCHAR(20)) "
                "FROM dbo.Identities WHERE Discriminator = N'MUPUserObject';",
                timeout=30)
        except Exception:  # noqa: BLE001
            return None
        if not ok:
            return None
        lines = [line.strip() for line in (out or "").strip().splitlines() if line.strip()]
        if not lines:
            return None
        try:
            return int(lines[-1])
        except (TypeError, ValueError):
            return None

    @classmethod
    def _wizard_active_profile(cls):
        """当前连接的配置；读不到返回 None（界面/检查都按不可用降级，不崩）。"""
        try:
            import mup_profiles
            return mup_profiles.active_profile()
        except Exception:  # noqa: BLE001
            return None

    @classmethod
    def _target_db_rows(cls):
        """目标库候选：本机在线用户库（排除系统库），主库置顶、副本库其次。

        主库（当前连接配置的 db.database）**即使连不上 SQL 也出现在第一位**：
        用户先看到别人告诉他/她在用的库，才谈得上选择；副本库/其他用户库来自
        sys.databases 的只读枚举，失败时退化为「只有主库」或空列表。
        """
        names = []
        try:
            import mup_sql
            ok, out, _err = mup_sql.run_sql(
                "master",
                "SET NOCOUNT ON; SELECT name FROM sys.databases "
                "WHERE state_desc = N'ONLINE' AND database_id > 4 "
                "AND name NOT IN (N'master', N'model', N'msdb', N'tempdb', "
                "N'distribution') ORDER BY name;",
                timeout=30)
            if ok:
                names = [line.strip() for line in (out or "").splitlines()
                         if line.strip()]
        except Exception:  # noqa: BLE001 —— SQL 不可用不能把主库一起丢掉
            names = []
        profile = cls._wizard_active_profile()
        active_db = str(((profile or {}).get("db") or {}).get("database") or "").strip()
        return wwd.target_db_candidates(
            names, active_db=active_db,
            copy_suffixes=cls.COPY_DB_SUFFIXES,
            system_databases=wwd.SYSTEM_DATABASES)

    @classmethod
    def _copy_db_list(cls):
        """目标库候选名（保持旧调用方签名）：主库置顶 + 副本库 + 其他用户库。"""
        return [row["name"] for row in cls._target_db_rows()]

    @classmethod
    def _wizard_db_identity(cls, db):
        """返回 (是否主库, 依据)。依据：profile=连接配置，default=写者生产名单。

        主库判定必须同时看两处：`mup_weather_import.is_prod_db()`（写者门禁口径）
        与当前配置的 `mup_profiles.is_prod_database()`。只看一边会出现「界面放行、
        写者拒绝」或反过来。副本后缀永不按主库处理（避免配置误指副本库时放宽门禁）。
        """
        text = str(db or "").strip()
        if not text:
            return False, ""
        if text.lower().endswith(tuple(str(item).lower()
                                      for item in cls.COPY_DB_SUFFIXES)):
            return False, "copy"
        profile = cls._wizard_active_profile()
        if profile:
            try:
                import mup_profiles
                if mup_profiles.is_prod_database(profile, text):
                    return True, "profile"
            except Exception:  # noqa: BLE001 —— 配置判定不可用仍可走写者口径
                pass
            active = str((profile.get("db") or {}).get("database") or "").strip()
            if active and active.lower() == text.lower():
                return True, "profile"
        try:
            import mup_weather_import as mw
            if mw.is_prod_db(text):
                return True, "default"
        except Exception:  # noqa: BLE001
            pass
        return False, ""

    @classmethod
    def _wizard_db_is_prod(cls, db):
        """主库判定（界面检查/启动/链执行共用同一个口径）。"""
        return bool(cls._wizard_db_identity(db)[0])

    @classmethod
    def _wizard_prod_grant_refusal(cls, db, requested):
        """勾选「允许写入主库」时的启动前判定：返回拒绝文案，None=可继续。

        勾选授权但目标既不是主库、也不是副本库后缀时，旧实现把 allow_prod 静默降成
        False，最后由写者报一个误导性的「目标库不在允许列表」。这里提前拒绝并说清
        两条出路（把库名加进连接配置的 prodDbNames，或改用副本库），不启动任何步骤。
        """
        text = str(db or "").strip()
        if not requested:
            return None
        if cls._wizard_db_is_prod(text):
            return None
        if text.lower().endswith(tuple(str(item).lower()
                                      for item in cls.COPY_DB_SUFFIXES)):
            return None
        shown = text or "（空库名）"
        return ("目标库 {} 未被识别为主库，无法按主库授权写入；请在连接配置的生产库"
                "名单（prodDbNames）里加入 {}，或改用 _verify/_test/_sandbox 副本库。"
                "本次没有写任何东西。".format(shown, shown))

    @classmethod
    def _copy_db_copy_source(cls):
        """副本的实际来源库（建库工具里的常量；拿不到时退回环境配置名）。"""
        try:
            from tools.verify_form_fill_datalayer import PROD_DB
            return str(PROD_DB or "MUPLocalDb")
        except Exception:  # noqa: BLE001
            return cls._prod_db_name()

    @classmethod
    def _copy_db_build(cls, db):
        """仅执行“含数据副本”的复制，不碰 Tk 控件；供向导后台线程使用。

        建库工具本身不做库名白名单；这里 fail-closed 再挡一次，防止任何调用方
        把生产库名传进来导致 RESTORE ... REPLACE 覆盖生产库。
        """
        name = str(db or "").strip()
        if not name or not name.lower().endswith(cls.COPY_DB_SUFFIXES):
            return False, "拒绝建库：{} 不是副本库名（必须以 _verify / _test / _sandbox 结尾）。".format(
                name or "（空库名）")
        try:
            from tools.verify_form_fill_datalayer import build_copy_db
        except Exception as exc:  # noqa: BLE001
            return False, "建库工具不可用：{}{}".format(exc, _import_error_hint(exc))
        import tempfile
        bak_dir = os.path.join(tempfile.gettempdir(), "mup_copy_db_bak")
        try:
            return build_copy_db(name, __import__("pathlib").Path(bak_dir))
        except Exception as exc:  # noqa: BLE001
            return False, "建库失败（异常）：{}".format(exc)

    def _copy_db_prepare(self, label, db, auto_data=False):
        """确认副本库可用；不存在时按用户选择创建。返回 True=可用。

        语义（2026-11-23 改版）：
          · 库已存在：必须查 MUPUserObject 身份行；0 行 = 空壳库，直接拒绝并让用户
            换名/删除。旧行为只看“库存在”就放行，结果用户把空壳库一路带到全链，
            10 个步骤全报「无法确定 OwnerId」。
          · 库不存在：默认只提供「带现有数据（推荐）」；「只要空结构」只告警、不创建。
            auto_data=True 时（向导已在上一步确认过）直接建含数据副本。
        """
        exists = self._copy_db_exists(db)
        if exists is True:
            count = self._copy_db_identity_count(db)
            if count is None:
                self._datalayer_dlg(
                    "showerror", label,
                    "副本库 {} 存在，但读不到 MUP 身份行。\n"
                    "请确认：① 这是 MUP 库；② 当前账号有查询权限；③ 库没有处于恢复中。".format(db))
                return False
            if count <= 0:
                self._datalayer_dlg(
                    "showerror", label,
                    "副本库 {} 存在，但是空结构副本库：dbo.Identities 里 MUPUserObject 是 0 行。\n\n"
                    "空结构副本库跑不了全链：MUP 每个写者都要读这行身份，缺了它每一步都会报\n"
                    "「无法确定 OwnerId: no MUPUserObject in Identities」。\n\n"
                    "请换一个副本库名（推荐），或删掉 {} 后重建为含数据的副本库。".format(db, db))
                return False
            return True
        if exists is None:
            self._datalayer_dlg(
                "showerror", label,
                "无法确认副本库 {} 是否存在（连不上库或读不到 master）。\n"
                "请确认 MUP 的 LocalDB 实例已启动后再试。".format(db))
            return False
        if auto_data:
            return self._copy_db_create(label, db, "data")
        choice = self._copy_db_ask_mode(label, db)
        if not choice:
            return False
        if choice == "schema":
            # 兼容旧的调用方/测试：空结构不再由 GUI 创建，只告警并退回。
            messagebox.showwarning(
                "空结构副本跑不了全链",
                self._copy_db_schema_warning_text(db),
                parent=getattr(self, "root", None))
            return False
        return self._copy_db_create(label, db, choice)

    @classmethod
    def _copy_db_mode_text(cls, db):
        return (
            "副本库 {} 还不存在。\n\n"
            "数据层写入只允许落在副本库；生产库 {} 严格只读，不会被修改。\n\n"
            "请选择建库方式（两个按钮在下方）：\n\n"
            "· 带现有数据（推荐）：复制生产库的表结构和现有数据。\n"
            "  MUP 写者需要的身份行也在，能跑通全链。\n\n"
            "· 只要空结构（仅表结构，不能构建）：没有 MUP 身份行。\n"
            "  跑不了全链；本次不会创建它。"
        ).format(db, cls._copy_db_copy_source())

    @classmethod
    def _copy_db_schema_warning_text(cls, db):
        return (
            "空结构副本 {} 没有 MUP 身份行（dbo.Identities 里的 MUPUserObject 是 0 条），\n"
            "全链的每一步都会失败，报「无法确定 OwnerId」。\n\n"
            "本次不会创建空库。\n"
            "如果只是检查表结构，请使用命令行工具；\n"
            "要建站，请返回选择「带现有数据（推荐）」。".format(db)
        )

    def _copy_db_ask_mode(self, label, db):
        """询问建库方式。只返回 "data"（含数据）或 ""（取消）。

        2026-11-23：不再用 askyesnocancel（“是/否”没人看得懂，且“否”会真建出一个
        跑不通的空库）。这里改成两个明确按钮；点“空结构”只弹告警并留在对话框，
        不创建任何东西。
        """
        message = self._copy_db_mode_text(db)
        if getattr(self, "root", None) is None:
            # 无 Tk 环境（测试/纯逻辑调用）保留一个可预测的默认：含数据。
            answer = self._datalayer_dlg("askyesno", label, message)
            return "data" if answer else ""
        theme = self.theme
        dialog = tk.Toplevel(self.root)
        dialog.title(label)
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.configure(bg=theme["bg"])
        wt_dpi.geometry(dialog, 760, 430)

        body = tk.Frame(dialog, bg=theme["bg"], padx=18, pady=16)
        body.pack(fill=tk.BOTH, expand=True)
        tk.Label(
            body, text="副本库不存在", font=("Microsoft YaHei UI", 14, "bold"),
            bg=theme["bg"], fg=theme["text"], anchor="w",
        ).pack(fill=tk.X)
        tk.Label(
            body, text=message, font=("Microsoft YaHei UI", 9), bg=theme["bg"],
            fg=theme["text_secondary"], anchor="w", justify="left", wraplength=700,
        ).pack(fill=tk.X, pady=(8, 12))

        result = {"value": ""}

        def _choose(value):
            result["value"] = value
            try:
                dialog.grab_release()
            except Exception:
                pass
            dialog.destroy()

        buttons = tk.Frame(body, bg=theme["bg"])
        buttons.pack(fill=tk.X, side=tk.BOTTOM)
        tk.Button(
            buttons, text="取消", command=lambda: _choose(""),
            bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=16, pady=6,
            cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["secondary_active"],
        ).pack(side=tk.RIGHT, padx=(6, 0))
        tk.Button(
            buttons, text="只要空结构（仅表结构，不能构建）",
            command=lambda: messagebox.showwarning(
                "空结构副本跑不了全链",
                self._copy_db_schema_warning_text(db),
                parent=dialog),
            bg=theme["secondary"], fg=theme["warning_text"], relief=tk.FLAT,
            padx=14, pady=6, cursor="hand2", font=("Microsoft YaHei UI", 9),
            activebackground=theme["warning_soft"],
        ).pack(side=tk.RIGHT, padx=(6, 0))
        tk.Button(
            buttons, text="带现有数据（推荐）", command=lambda: _choose("data"),
            bg=theme["success"], fg="#ffffff", relief=tk.FLAT, padx=20, pady=6,
            cursor="hand2", font=("Microsoft YaHei UI", 10, "bold"),
            activebackground=theme["success_hover"],
        ).pack(side=tk.RIGHT)
        dialog.protocol("WM_DELETE_WINDOW", lambda: _choose(""))
        dialog.bind("<Escape>", lambda _event: _choose(""))
        self.root.wait_window(dialog)
        return result["value"]

    def _copy_db_create(self, label, db, mode="data"):
        """建库。mode="data" 走 COPY_ONLY 还原；"schema" 还原后清空数据行。"""
        if mode == "schema":
            return self._copy_db_create_schema_only(label, db)
        ok, message = self._copy_db_build(db)
        if not ok:
            self._datalayer_dlg("showerror", label,
                                "建库失败：{}".format(message))
            return False
        self._datalayer_dlg("showinfo", label, message)
        return True

    def _copy_db_create_schema_only(self, label, db):
        """建**空副本库**：完整表结构 + 零数据行。

        为什么不用 DBCC CLONEDATABASE（本机实测不可用，别照抄网上的写法）：
          本机 SQL Server 是 **Express Edition 16.0**，`DBCC CLONEDATABASE` 在
          Express 上不提供（实测报 Msg 615 "Could not find database ID"，三种重试
          全失败）；而且它本来也不接受 `COPY_ONLY` 选项（Msg 195）。
          手册里那条 `DBCC CLONEDATABASE(...) WITH COPY_ONLY` 是错的，已一并修正。

        实际做法（已在本机验证：100 张表、总行数 0）：
          1) 用既有的 build_copy_db 从生产库 COPY_ONLY 还原一个完整副本
             （生产库只读，只做 SELECT + BACKUP WITH COPY_ONLY）；
          2) 在副本里禁用全部外键 → 逐表 DELETE → 恢复外键（WITH CHECK CHECK），
             得到「结构完整、零数据」的空库。

        实测限制（2026-11-15，别把它当默认推荐）：
          空库建出来是干净的，但**跑不通全链**。MUP 每个写者启动时都要从
          Identities 表读 `MUPUserObject` 身份行，空库没有它，10 个步骤会全部报
          「无法确定 OwnerId: no MUPUserObject in Identities」，站点类步骤再报
          「站点不存在」。所以默认建法是「含数据」，空库只作结构检查/待补身份行时用。
        """
        try:
            from tools.verify_form_fill_datalayer import build_copy_db
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", label,
                                "建库工具不可用：{}{}".format(exc, _import_error_hint(exc)))
            return False
        prod = self._prod_db_name()
        import tempfile
        bak_dir = os.path.join(tempfile.gettempdir(), "mup_copy_db_bak")
        try:
            ok, message = build_copy_db(db, __import__("pathlib").Path(bak_dir))
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", label,
                                "还原副本失败（异常）：{}".format(exc))
            return False
        if not ok:
            self._datalayer_dlg("showerror", label, "还原副本失败：{}".format(message))
            return False
        cleared, detail = self._copy_db_clear_rows(db)
        if not cleared:
            self._datalayer_dlg(
                "showerror", label,
                "副本已还原但清空数据失败：{}\n\n"
                "该库现处于「含数据」状态。若你就是要含数据的副本，可直接使用；\n"
                "否则请删掉 {} 重来。".format(detail, db))
            return False
        self._datalayer_dlg(
            "showwarning", label,
            "空副本库 {} 已建好：结构完整、零数据行。\n\n"
            "生产库 {} 未被修改（只做了 COPY_ONLY 备份）。\n"
            "{}\n\n"
            "⚠ 重要：这个空库**现在还不能跑全链**。MUP 的写者要从 Identities 表读\n"
            "身份行 MUPUserObject，空库里没有它，各步骤会报\n"
            "「无法确定 OwnerId: no MUPUserObject in Identities」。\n"
            "要真正建站，请删掉 {} 后重建为「含数据」的副本库。".format(
                db, prod, detail, db))
        return True

    @staticmethod
    def _copy_db_clear_rows(db):
        """清空副本库全部用户表的数据行，保留结构。返回 (ok, 说明)。

        必须先禁用外键再逐表 DELETE（表间有引用，直接删会撞约束），删完
        `WITH CHECK CHECK CONSTRAINT ALL` 把外键恢复为可信状态——只用
        `CHECK CONSTRAINT ALL` 会把外键留在「不可信」状态，后续写入不校验。
        """
        try:
            import mup_sql
        except Exception as exc:  # noqa: BLE001
            return False, "SQL 层不可用：{}".format(exc)
        sql = """
SET NOCOUNT ON;
DECLARE @sql NVARCHAR(MAX) = N'';
SELECT @sql = @sql + N'ALTER TABLE ' + QUOTENAME(SCHEMA_NAME(t.schema_id)) + N'.'
    + QUOTENAME(t.name) + N' NOCHECK CONSTRAINT ALL;' + CHAR(10)
FROM sys.tables t WHERE t.is_ms_shipped = 0;
EXEC sp_executesql @sql;
SET @sql = N'';
SELECT @sql = @sql + N'DELETE FROM ' + QUOTENAME(SCHEMA_NAME(t.schema_id)) + N'.'
    + QUOTENAME(t.name) + N';' + CHAR(10)
FROM sys.tables t WHERE t.is_ms_shipped = 0;
EXEC sp_executesql @sql;
SET @sql = N'';
SELECT @sql = @sql + N'ALTER TABLE ' + QUOTENAME(SCHEMA_NAME(t.schema_id)) + N'.'
    + QUOTENAME(t.name) + N' WITH CHECK CHECK CONSTRAINT ALL;' + CHAR(10)
FROM sys.tables t WHERE t.is_ms_shipped = 0;
EXEC sp_executesql @sql;
SELECT CAST((SELECT COUNT(*) FROM sys.tables WHERE is_ms_shipped = 0) AS VARCHAR(20));
"""
        try:
            ok, out, err = mup_sql.run_sql(db, sql, timeout=900)
        except Exception as exc:  # noqa: BLE001
            return False, "清空异常：{}".format(exc)
        if not ok:
            return False, (err or out).strip()[:600]
        tables = (out or "").strip().splitlines()
        return True, "已清空 {} 张用户表的数据行（结构保留）".format(
            tables[-1].strip() if tables else "?")

    def _datalayer_ask_copy_db(self, label, initialvalue):
        """副本库名输入 + 白名单守卫 + 存在性检查。取消/被拒/建库失败都返回 ""。"""
        db = simpledialog.askstring(
            label,
            "目标数据库（只允许副本库 *_verify/_test/_sandbox；不存在会提示创建）：",
            initialvalue=initialvalue, parent=getattr(self, "root", None))
        if not db:
            return ""
        db = db.strip()
        if not db.lower().endswith(self.COPY_DB_SUFFIXES):
            self._datalayer_dlg(
                "showerror", label,
                "拒绝写入 {}：只允许副本库（*_verify/_test/_sandbox）。\n"
                "总控台与这四个数据层接口都不支持写生产库，CLI 侧也没有生产放行开关。".format(db))
            return ""
        if not self._copy_db_prepare(label, db):
            return ""
        return db

    def _datalayer_ask_site(self, label, work_dir, default=""):
        """站点名：默认取工程目录基名（与离线导出同一解析口径），允许用户改。

        `default` 非空时以它为首选值（综合接口用 "DEMO"：只有 DEMO 站有 CFD 结果金样）。
        """
        base = os.path.basename(str(work_dir or "").rstrip("\\/")).strip()
        value = simpledialog.askstring(
            label, "站点名（dbo.Sites.Name，默认取工程目录基名）：",
            initialvalue=default or base, parent=getattr(self, "root", None))
        if value is None:
            return ""
        value = value.strip() or (default or base)
        if not value:
            self._datalayer_dlg("showinfo", label, "无法从工程目录名得到站点名，请重新填写。")
            return ""
        return value

    def _datalayer_result_text(self, res):
        """ImportResult → 可操作摘要：直接展示负载里的 rollback/clash/verify/产物目录。

        接口已把失败原因结构化（data["rollback"]/["verify_message"]/["clash"]/["issues"]），
        总控台不再从消息文本里猜该做哪一步（§5 编排契约）。校验事实有两种落点：顶层
        （编排侧自己拼的负载）与 data["verify"] 下（四个接口 apply_plan 的真负载），都取。
        """
        lines = [str(res.message)]
        code = res.exit_code()
        if not res.ok and code in self.DATALAYER_EXIT_HINTS:
            lines.append("exit={}：{}".format(code, self.DATALAYER_EXIT_HINTS[code]))
        data = res.data or {}
        # 真负载把校验细节嵌在 data["verify"]（apply_plan 的返回）里，顶层只剩 .sql 路径：
        # 只读顶层会让界面写着「看校验原因」却不给原因（把关 P2-4），所以两处都认。
        verify = data.get("verify") if isinstance(data.get("verify"), dict) else {}
        verify_message = data.get("verify_message") or verify.get("verify_message")
        if verify_message:
            lines.append("校验原因：{}".format(verify_message))
        checks = verify.get("checks")
        if not isinstance(checks, dict):
            checks = data.get("checks") if isinstance(data.get("checks"), dict) else {}
        failed = sorted(str(name) for name, ok in checks.items() if not ok)
        if failed:
            # 元素多时 checks 可能有上百个键： messagebox 里铺满名字就没法读了，取前 12 个 + 总数
            head = "、".join(failed[:12])
            more = "" if len(failed) <= 12 else " 等 {} 项".format(len(failed))
            lines.append("校验不一致：{}{}".format(head, more))
        rollback = data.get("rollback")
        if isinstance(rollback, dict) and rollback.get("executed"):
            lines.append("自动回滚：{}".format(
                "已执行且成功" if rollback.get("ok") else "失败（需人工介入）"))
        elif rollback:
            lines.append("回滚脚本：{}".format(rollback))
            nested = verify.get("rollback")
            if isinstance(nested, dict) and nested.get("executed"):
                lines.append("自动回滚：{}".format(
                    "已执行且成功" if nested.get("ok") else "失败（需人工介入）"))
        clash = data.get("clash")
        if clash:
            lines.append("冲突项：{}".format("；".join(str(item) for item in clash)))
        for issue in res.issues or []:
            lines.append("  {} {}".format(issue.code, issue.message))
        for key in ("counts", "element_count"):
            if verify.get(key) is not None:
                lines.append("写后校验 {}={}".format(key, verify[key]))
        for key in ("work_dir", "out_dir"):
            if data.get(key):
                lines.append("产物目录：{}".format(data[key]))
                break
        return "\n".join(lines)

    def _datalayer_start(self, lock_attr, label, work_dir, artifact_dir, call):
        """后台线程跑 call(out_dir)，回主线程汇报（沿用气象范式）。

        call 收到 pathlib.Path 的独占产物目录：接口默认的 %TEMP% 目录在并发下会互相
        覆盖 plan.json/apply.sql（CFD 已修，其余仍是共享），总控台统一显式传 out_dir。
        """
        from pathlib import Path as _Path
        setattr(self, lock_attr, True)
        self._append_log("{}开始".format(label), tag="system")

        def _worker():
            out_dir = _Path(os.path.join(work_dir or os.getcwd(), "04-WT输出", artifact_dir))
            res = None
            crash = ""
            try:
                res = call(out_dir)
            except Exception as exc:  # noqa: BLE001
                crash = "异常：{}".format(exc)
            self.root.after(0, lambda: self._datalayer_finish(lock_attr, label, res, crash))

        threading.Thread(target=_worker, daemon=True).start()

    def _datalayer_plain_summary(self, lock_attr, res):
        """把接口结果翻译成一句人话（不重复 exit code / 字段名）。

        每个写者的 data 形状不同，这里只认几个稳定键（plan / verify / cfd_id /
        element_count）；认不出就返回空串，绝不编造数量。
        """
        if not res or not getattr(res, "ok", False):
            return ""
        data = getattr(res, "data", None) or {}
        if not isinstance(data, dict) or not data:
            return ""
        verify = data.get("verify") if isinstance(data.get("verify"), dict) else {}
        plan = data.get("plan") if isinstance(data.get("plan"), dict) else {}

        def _first(*values):
            for value in values:
                if value not in (None, ""):
                    return value
            return ""

        if lock_attr in ("_site_import_running", "_project_import_running"):
            site = _first(plan.get("name"), verify.get("site_name"), data.get("site_name"))
            case_id = _first(plan.get("case_id"), verify.get("case_id"), data.get("case_id"))
            if lock_attr == "_project_import_running":
                name = _first(plan.get("name"), data.get("project_name"), data.get("name"))
                return ("已写入工程项目{}；MUP 切到该副本库并重开后，在工程列表里能看到。".format(
                    "「{}」".format(name) if name else ""))
            return ("已写入站点{}和 1 个工况{}；MUP 切到该副本库并重开后，在站点列表里能看到它。".format(
                "「{}」".format(site) if site else "",
                "（{}）".format(str(case_id)[:8]) if case_id else ""))
        if lock_attr == "_element_import_running":
            count = _first(verify.get("element_count"), plan.get("element_count"),
                           len(plan.get("elements") or []) or None)
            return "已写入 {} 个元素；MUP 切到该副本库并重开后，在站点编辑器里能看到。".format(
                count or "?")
        if lock_attr == "_mapping_import_running":
            return "已写入绘图 / 计算域；MUP 切到该副本库并重开后，在绘图视图里能看到。"
        if lock_attr == "_cfd_import_running":
            cfd_id = _first(data.get("cfd_id"), verify.get("cfd_id"), plan.get("cfd_id"))
            return ("已创建 1 个 CFD 计算对象{}；还没有提交计算，"
                    "需要计算请用「发送 CFD 计算」。".format(
                        "（{}）".format(str(cfd_id)[:8]) if cfd_id else ""))
        if lock_attr == "_synthesis_import_running":
            name = _first(plan.get("name"), plan.get("analysis_name"),
                          verify.get("analysis_name"), data.get("name"))
            return "已创建综合分析{}；还没有提交计算。".format(
                "「{}」".format(name) if name else "")
        if lock_attr == "_roughness_import_running":
            return "已写入地表粗糙度；MUP 切到该副本库并重开后，在站点环境数据里能看到。"
        if lock_attr == "_curtailment_import_running":
            return "已写入限功率配置；MUP 切到该副本库并重开后，在综合设置里能看到。"
        if lock_attr == "_largepark_import_running":
            return "已写入大风场配置；MUP 切到该副本库并重开后，在综合设置里能看到。"
        return ""

    def _datalayer_finish(self, lock_attr, label, res, crash):
        setattr(self, lock_attr, False)
        lock_to_sec = {
            "_site_import_running": "project",
            "_element_import_running": "element",
            "_mapping_import_running": "element",
            "_cfd_import_running": "cfd",
            "_synthesis_import_running": "comprehensive",
            "_roughness_import_running": "terrain",
            "_project_import_running": "project",
            "_curtailment_import_running": "comprehensive",
            "_largepark_import_running": "comprehensive",
        }
        sec = lock_to_sec.get(lock_attr)
        if sec:
            ok = bool(res and res.ok and not crash)
            self._set_datalayer_status(sec, "完成" if ok else "失败", "success" if ok else "danger")
        if res is None:
            self._append_log("{}：{}".format(label, crash), tag="error")
            self._datalayer_dlg("showerror", label, "{}失败\n{}".format(label, crash))
            return
        for issue in res.issues or []:
            self._append_log("{} issue：{} {}".format(label, issue.code, issue.message),
                             tag="warning")
        self._append_log("{}：{}".format(label, res.message),
                         tag="success" if res.ok else "error")
        text = self._datalayer_result_text(res)
        if res.ok:
            plain = self._datalayer_plain_summary(lock_attr, res)
            if plain:
                text = plain + "\n\n" + text
            self._datalayer_dlg("showinfo", label, "{}完成\n\n{}".format(label, text))
        else:
            self._datalayer_dlg("showerror", label, "{}失败\n\n{}".format(label, text))

    # ── ⚡ 全链构建（高级参数）：项目文件夹 → 注入工作簿 → mup_excel_build.run_chain ──
    # 与「数据层录入」共享同一条红线（只写 *_verify/_test/_sandbox 副本库、默认 dry-run、
    # 生产库一律拒），但入口放在顶部工具条：它吃的是整个项目的参数，不属于某一个环节。
    # 退出码 → 用户下一步。注意 dry-run 与 apply 的产物不同：**manifest 只在 apply
    # 模式写**（dry-run 不落 manifest），所以 dry-run 失败时让用户「看 manifest」
    # 是空指向——2026-11-15 用户实测就被这条文案带到空目录。
    EXCEL_CHAIN_EXIT_HINTS = {
        0: "成功",
        2: "输入/校验失败：工作簿未生成或没通过回读校验，改输入再来",
        3: "链中某步失败：看上方日志里第一个 failed 步骤的原因"
           "（apply 模式下还可看 manifest 的 rollback_summary；dry-run 不写 manifest）",
    }

    @staticmethod
    def _excel_chain_stamp(now=None):
        from datetime import datetime as _datetime
        return (now or _datetime.now()).strftime("%Y%m%d_%H%M%S")

    @classmethod
    def _excel_chain_default_xlsx(cls, work_dir, project_name, stamp=None):
        """默认生成路径：<工作目录>/04-WT输出/<项目名>_全链_<时间戳>.xlsx。"""
        name = str(project_name or "").strip() or \
            os.path.basename(str(work_dir or "").rstrip("\\/"))
        return os.path.join(
            str(work_dir or ""), "04-WT输出",
            "{}_全链_{}.xlsx".format(name or "项目", stamp or cls._excel_chain_stamp()))

    @classmethod
    def _excel_chain_default_out_dir(cls, work_dir, stamp=None):
        """默认产物目录（manifest 与各步 plan/rollback 落这里）。"""
        return os.path.join(str(work_dir or ""), "04-WT输出",
                            "excel_chain_{}".format(stamp or cls._excel_chain_stamp()))

    @classmethod
    def _excel_chain_default_vault(cls, out_dir):
        """默认副本 vault：落在产物目录下的 vault/ 子目录。

        apply 时 terrain（tif）与 weather（mast-txt）都要求 `--vault-root`，且副本库
        必须配对**副本** vault（不得指向生产 vault，写者 fail-closed）。留空会让这两步
        在真库上直接失败；默认值给出一个与本项目产物同处的独立目录，用户可改。
        """
        return os.path.join(str(out_dir or ""), "vault")

    @classmethod
    def _excel_chain_copy_db_ok(cls, db):
        """副本库白名单（与 _datalayer_ask_copy_db / 写者 apply_ok 同口径）。"""
        text = str(db or "").strip()
        return bool(text) and text.lower().endswith(cls.COPY_DB_SUFFIXES)

    @classmethod
    def _excel_chain_status_text(cls, code, manifest_path=None):
        """退出码 → 状态栏/日志文案（0 成功 / 2 输入校验失败 / 3 链中失败）。"""
        hint = cls.EXCEL_CHAIN_EXIT_HINTS.get(code, "未知退出码")
        text = "全链构建 exit={}：{}".format(code, hint)
        if manifest_path:
            text += "；manifest={}".format(manifest_path)
        return text

    def _simple_excel_chain(self):
        """全链构建（高级参数）：按项目文件夹生成工作簿并跑整链。"""
        label = "全链构建（高级参数）"
        try:
            import mup_excel_build  # noqa: F401
            import mup_project_excel_fill  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", label,
                                "全链模块不可用：{}{}".format(exc, _import_error_hint(exc)))
            return
        if self._datalayer_busy("_excel_chain_running", label):
            return
        if getattr(self, "_wizard_preparing", False):
            self._datalayer_dlg(
                "showinfo", label,
                "「全链构建」正在检查/创建副本库，请等它进入构建再启动另一条链。")
            return
        params = self._excel_chain_ask(label)
        if not params:
            return
        # 目标库不存在时在这里建（含数据），存在时也复核身份行；空壳库直接拒绝。
        if not self._copy_db_prepare(label, params["db"]):
            return
        self._excel_chain_start(label, params)

    def _excel_chain_ask(self, label):
        """参数对话框：项目文件夹 / 模式 / 模板 / 生成路径 / 副本库 / 产物目录 / 名字覆盖 / apply。

        返回参数字典；取消或校验不过返回 None。刻意不复用 _datalayer_ask_copy_db：
        那里是「一次问一个字段」，这里 8 个字段必须能一起看见、一起改。
        """
        from pathlib import Path as _Path
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if not work_dir or not os.path.isdir(work_dir):
            self._datalayer_dlg("showinfo", label,
                                "请先在顶部「选择项目文件夹」选定项目工作目录。")
            return None
        theme = self.theme
        project_name = os.path.basename(work_dir.rstrip("\\/"))
        stamp = self._excel_chain_stamp()
        dialog = tk.Toplevel(self.root)
        dialog.title("⚡ 全链构建（高级参数：项目文件夹 → 工作簿 → 全链）")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.configure(bg=theme["bg"])
        wt_dpi.geometry(dialog, 780, 470)

        form = tk.Frame(dialog, bg=theme["bg"])
        form.pack(fill=tk.BOTH, expand=True, padx=14, pady=(12, 4))
        form.columnconfigure(1, weight=1)

        work_var = tk.StringVar(value=work_dir)
        mode_var = tk.StringVar(value="build")
        template_var = tk.StringVar(
            value=str(_Path(__file__).resolve().parent / "samples" / "e2e_fullchain_sample.xlsx"))
        xlsx_var = tk.StringVar(value=self._excel_chain_default_xlsx(work_dir, project_name, stamp))
        wizard_db_var = getattr(self, "wizard_db_var", None)
        default_db = str(wizard_db_var.get() or "").strip() if wizard_db_var is not None else ""
        db_var = tk.StringVar(value=default_db or "MUPLocalDb_verify")
        out_var = tk.StringVar(value=self._excel_chain_default_out_dir(work_dir, stamp))
        site_var = tk.StringVar(value="")
        synth_var = tk.StringVar(value="")
        # 默认勾选「真正写库」：用户点「Excel 全链 → 开始」的意图就是建站，
        # 默认跑 dry-run 会让人以为「点了运行却什么都没建」。
        # 想先看 plan/rollback 演练的，取消勾选即可（下方标签写明区别）。
        apply_var = tk.BooleanVar(value=True)

        row = 0

        def _label(text):
            tk.Label(form, text=text, anchor="w", bg=theme["bg"], fg=theme["text"],
                     font=("Microsoft YaHei UI", 9, "bold")).grid(
                row=row, column=0, sticky="w", padx=(0, 8), pady=3)

        def _field(text, variable, browse=None):
            nonlocal row
            _label(text)
            entry = tk.Entry(
                form, textvariable=variable, font=("Microsoft YaHei UI", 9),
                bg=theme["card"], fg=theme["text"], relief=tk.FLAT,
                highlightthickness=1, highlightbackground=theme.get("border", "#d7e0ee"))
            entry.grid(row=row, column=1, sticky="ew", pady=3, ipady=3)
            if browse is not None:
                tk.Button(
                    form, text="浏览…", command=browse, bg=theme["secondary"],
                    fg=theme["text"], relief=tk.FLAT, padx=8, cursor="hand2",
                    font=("Microsoft YaHei UI", 9),
                    activebackground=theme["secondary_active"]).grid(
                    row=row, column=2, padx=(6, 0))
            row += 1
            return entry

        def _pick_dir(variable):
            chosen = filedialog.askdirectory(
                parent=dialog, initialdir=variable.get() or work_dir)
            if chosen:
                variable.set(chosen)

        def _pick_template():
            chosen = filedialog.askopenfilename(
                parent=dialog, title="选择模板工作簿",
                initialdir=os.path.dirname(template_var.get()) or work_dir,
                filetypes=[("Excel 工作簿", "*.xlsx")])
            if chosen:
                template_var.set(chosen)

        def _pick_xlsx():
            chosen = filedialog.asksaveasfilename(
                parent=dialog, title="选择工作簿路径", defaultextension=".xlsx",
                initialdir=os.path.dirname(xlsx_var.get()) or work_dir,
                initialfile=os.path.basename(xlsx_var.get()),
                filetypes=[("Excel 工作簿", "*.xlsx")])
            if chosen:
                xlsx_var.set(chosen)

        work_entry = _field("项目文件夹", work_var, lambda: _pick_dir(work_var))

        _label("模式")
        mode_frame = tk.Frame(form, bg=theme["bg"])
        mode_frame.grid(row=row, column=1, columnspan=2, sticky="w", pady=3)
        row += 1
        radio_build = tk.Radiobutton(
            mode_frame, text="按项目生成（默认）", variable=mode_var, value="build",
            bg=theme["bg"], fg=theme["text"], selectcolor=theme["card"],
            activebackground=theme["bg"], activeforeground=theme["text"],
            font=("Microsoft YaHei UI", 9), anchor="w")
        radio_build.pack(side=tk.LEFT, padx=(0, 16))
        radio_run = tk.Radiobutton(
            mode_frame, text="直接运行已有 xlsx", variable=mode_var, value="run",
            bg=theme["bg"], fg=theme["text"], selectcolor=theme["card"],
            activebackground=theme["bg"], activeforeground=theme["text"],
            font=("Microsoft YaHei UI", 9), anchor="w")
        radio_run.pack(side=tk.LEFT)

        template_entry = _field("模板 xlsx（模式 1）", template_var, _pick_template)
        xlsx_entry = _field("工作簿路径（模式 1 生成 / 模式 2 已有）", xlsx_var, _pick_xlsx)
        _field("目标副本库", db_var)
        out_entry = _field("产物目录", out_var, lambda: _pick_dir(out_var))
        vault_var = tk.StringVar(value=self._excel_chain_default_vault(out_var.get()))
        _field("副本 vault（apply 必填）", vault_var, lambda: _pick_dir(vault_var))
        _field("站点名覆盖（可空）", site_var)
        _field("综合名覆盖（可空）", synth_var)

        tk.Checkbutton(
            form, text="apply（勾选 = 真正写库｜取消勾选 = 试运行，只出 plan/rollback 不写库）",
            variable=apply_var, bg=theme["bg"], fg=theme["text"],
            selectcolor=theme["card"], activebackground=theme["bg"],
            activeforeground=theme["text"], font=("Microsoft YaHei UI", 9),
            anchor="w").grid(row=row, column=1, columnspan=2, sticky="w", pady=(6, 0))
        row += 1

        def _sync_mode():
            # 模板只在模式 1 有意义；工作簿路径两种模式都要用（模式 2 直接指已有 xlsx）。
            template_entry.config(state=tk.NORMAL if mode_var.get() == "build" else tk.DISABLED)

        radio_build.config(command=_sync_mode)
        radio_run.config(command=_sync_mode)

        result = {"value": None}

        def _confirm():
            db = db_var.get().strip()
            if not os.path.isdir(work_var.get().strip()):
                self._datalayer_dlg("showerror", label, "项目文件夹不存在，请重新选择。")
                return
            if not self._excel_chain_copy_db_ok(db):
                self._datalayer_dlg(
                    "showerror", label,
                    "拒绝写入 {}：本对话框只支持副本库（*_verify/_test/_sandbox）。\n"
                    "确需写主库请用「🚀 全链构建」向导：勾选「允许写入主库」并逐次"
                    "输入库名确认。".format(db or "(空)"))
                return
            if mode_var.get() == "build":
                if not os.path.isfile(template_var.get().strip()):
                    self._datalayer_dlg("showerror", label, "模板工作簿不存在，请重新选择。")
                    return
            elif not os.path.isfile(xlsx_var.get().strip()):
                self._datalayer_dlg("showerror", label, "要运行的工作簿不存在，请重新选择。")
                return
            result["value"] = {
                "work_dir": work_var.get().strip(),
                "mode": mode_var.get(),
                "template": template_var.get().strip() if mode_var.get() == "build" else "",
                "xlsx": xlsx_var.get().strip(),
                "db": db,
                "out_dir": out_var.get().strip(),
                "vault_root": vault_var.get().strip(),
                "site_name": site_var.get().strip(),
                "synthesis_name": synth_var.get().strip(),
                "apply": bool(apply_var.get()),
            }
            dialog.destroy()

        buttons = tk.Frame(dialog, bg=theme["bg"])
        buttons.pack(fill=tk.X, padx=14, pady=(0, 12))
        tk.Button(buttons, text="取消", command=dialog.destroy, bg=theme["secondary"],
                  fg=theme["text"], relief=tk.FLAT, padx=16, pady=4, cursor="hand2",
                  font=("Microsoft YaHei UI", 9),
                  activebackground=theme["secondary_active"]).pack(side=tk.RIGHT, padx=(6, 0))
        tk.Button(buttons, text="开始", command=_confirm, bg=theme["primary"],
                  fg="#ffffff", relief=tk.FLAT, padx=20, pady=4, cursor="hand2",
                  font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.RIGHT)

        work_entry.focus_set()
        _sync_mode()
        self.root.wait_window(dialog)
        return result["value"]

    def _excel_chain_start(self, label, params, on_log=None, on_finish=None):
        """起后台线程（不阻塞 Tk 主线程），日志按行回主线程追加。

        on_log/on_finish 供「全链构建」向导复用同一条链（不复制执行体）。
        两者都只在主线程调用；worker 线程里只做 after 派发。
        返回 False = 已有另一条链在跑，本次没有启动。
        """
        if getattr(self, "_excel_chain_running", False):
            message = "已有一条全链构建在执行，请等它结束再启动新的链。"
            self._append_log("{}：{}".format(label, message), tag="warning")
            self._datalayer_dlg("showinfo", label, message)
            return False
        setattr(self, "_excel_chain_running", True)
        self._excel_chain_last_report = None
        self._excel_chain_first_failure = ""
        self._append_log(
            "{}开始：mode={} db={} apply={} allow_prod={} 工作簿={}".format(
                label, params.get("mode"), params.get("db"),
                bool(params.get("apply")), bool(params.get("allow_prod")),
                params.get("xlsx")),
            tag="system")
        self._simple_set_status_safe("全链构建执行中…", "running")
        pending = []

        def _flush(message, tag):
            pending.append(message)
            # Tk 控件只能在主线程改：worker 里发 after，主线程统一落日志/进度。
            try:
                self.root.after(0, lambda m=message, t=tag: self._append_log(m, tag=t))
                if on_log is not None:
                    self.root.after(0, lambda m=message, t=tag: on_log(m, t))
            except Exception:
                # 主线程已退出/窗口已销毁：日志丢失可以接受，不能让后台线程崩。
                pass

        def _worker():
            code, manifest = 3, ""
            try:
                code, manifest = self._excel_chain_worker(params, _flush)
            except Exception as exc:  # noqa: BLE001 - 线程里任何异常都要变成可见失败
                _flush("[FAIL] 异常：{}".format(exc), "error")
                code = 3
            self.root.after(0, lambda: self._excel_chain_finished(label, code, manifest, on_finish))

        threading.Thread(target=_worker, daemon=True).start()
        return True

    def _excel_chain_finished(self, label, code, manifest, on_finish=None):
        """主线程统一收尾：先释放运行标志，再交给对话框或向导回调。"""
        setattr(self, "_excel_chain_running", False)
        if on_finish is not None:
            on_finish(label, code, manifest)
        else:
            self._excel_chain_finish(label, code, manifest)

    @staticmethod
    def _drop_workbook_sheet(xlsx_path, sheet_name):
        """从生成的工作簿里删掉一页（只用于“按设置跳过某阶段”）。返回 (是否删除, 错误)。"""
        try:
            import openpyxl
            workbook = openpyxl.load_workbook(str(xlsx_path))
            target = None
            for name in workbook.sheetnames:
                if str(name).strip().lower() == str(sheet_name).strip().lower():
                    target = name
                    break
            if target is None:
                return False, ""
            del workbook[target]
            workbook.save(str(xlsx_path))
            return True, ""
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    @staticmethod
    @contextlib.contextmanager
    def _prod_db_env_scope(db, allow_prod):
        """主库执行期间把目标库并入 MUP_PROD_DBS，让写者的生产库门禁认得它。

        连接配置声明的主库可能不在 DEFAULT_PROD_DBS / MUP_PROD_DBS 里：界面已按主库
        门禁确认过，但写者的 `is_prod_db` 只认环境变量清单。只在显式 allow_prod 且
        目标不是副本库时追加；运行结束恢复原值（同一进程只允许一条链）。
        """
        import os
        original = os.environ.get("MUP_PROD_DBS")
        changed = False
        try:
            text = str(db or "").strip()
            if allow_prod and text and not text.lower().endswith(
                    tuple(str(item).lower() for item in wwd.COPY_DB_SUFFIXES)):
                updated = wwd.prod_db_env_append(original, text)
                if updated != str(original or ""):
                    os.environ["MUP_PROD_DBS"] = updated
                    changed = True
            yield changed
        finally:
            if changed:
                if original is None:
                    os.environ.pop("MUP_PROD_DBS", None)
                else:
                    os.environ["MUP_PROD_DBS"] = original

    def _excel_chain_worker(self, params, log):
        """后台执行体：模式 1 先注入工作簿，再 run_chain。返回 (退出码, manifest 路径)。"""
        from pathlib import Path as _Path

        import mup_excel_build
        import mup_project_excel_fill

        xlsx = _Path(params["xlsx"])
        if params.get("mode") == "build":
            overrides = {
                "site_name": params.get("site_name", ""),
                "synthesis_name": params.get("synthesis_name", ""),
            }
            # 项目参数预览的可修改值：未保存的键不传，交给生成器/写者的默认口径。
            for key in ("cfd_threads", "synthesis_parallel_core",
                        "roughness_source", "roughness_index", "mapping_step",
                        "terrain_name", "target_epsg", "turbine_type", "cp_version",
                        # 详细设置（子弹窗）→ 工作簿生成器；空值不传 = 走默认口径。
                        "cfd_directions", "cfd_stability", "cfd_min_h_res",
                        "cfd_min_v_res", "cfd_exp_coef_h", "cfd_exp_coef_v",
                        "cfd_cells_per_axis", "cfd_sky_max",
                        "cfd_convergence_threshold", "cfd_iterations",
                        "cfd_turbulence_model", "cfd_meso_micro_coupling", "cfd_set",
                        "synthesis_layout_standard", "synthesis_nomapping_config",
                        "synthesis_mapping_config", "synthesis_mapping_label",
                        "synthesis_wohler_list", "synthesis_mapping_wohler",
                        "synthesis_drawing_type", "synthesis_wt_type_version",
                        "synthesis_stability",
                        "synthesis_density", "synthesis_altitude",
                        "synthesis_sector_step", "synthesis_compute_profiles",
                        "synthesis_compute_wake", "synthesis_compute_curtailment",
                        "synthesis_compute_temporal", "synthesis_compute_iec",
                        "synthesis_compute_extreme_wind",
                        "synthesis_extreme_wind_reference",
                        "synthesis_extreme_wind_type", "synthesis_extreme_wind_speed",
                        "synthesis_extreme_wind_speed_100"):
                if str(params.get(key) or "").strip():
                    overrides[key] = params.get(key)
            # 有序挂载计划 / 资料库选择 / 本地分幅清单：**原样转发**（列表不清空、不字符串化）。
            # terrain_layers/roughness_layers 是预览② 的唯一真相：漏转发时 fill 会退化到
            # 「内置源」分支（本地 tif 与库内分幅都丢），内网 2026-11-25 粗糙度第 4 步
            # 正是因此拿 --source ESA10m_2020 去查空目录，整链写完再回滚。
            for key in ("terrain_layers", "roughness_layers",
                        "terrain_selections", "roughness_selections", "terrain_files"):
                value = params.get(key)
                if isinstance(value, list) and value:
                    overrides[key] = list(value)
            result = mup_project_excel_fill.build_workbook(
                params["work_dir"], xlsx,
                template=_Path(params["template"]) if params.get("template") else None,
                overrides=overrides)
            for message in result.warnings:
                log("[WARN] {}".format(message), "warning")
            for message in result.missing:
                log("[MISS] {}".format(message), "system")
            if not result.ok:
                for message in result.errors:
                    log("[FAIL] {}".format(message), "error")
                self._excel_chain_last_report = {}
                return 2, ""
            log("[OK] 工作簿已生成：{}（{} 个环节）".format(
                result.workbook_path, len(result.rows)), "success")
            if params.get("skip_synthesis"):
                dropped, drop_error = self._drop_workbook_sheet(xlsx, "synthesis")
                if drop_error:
                    log("[FAIL] 无法跳过综合分析页：{}".format(drop_error), "error")
                    self._excel_chain_last_report = {}
                    return 2, ""
                if dropped:
                    log("[WARN] 已按设置删除综合分析页：本次不创建综合；"
                        "先算 CFD，之后再单独补建。", "warning")
        elif not xlsx.is_file():
            log("[FAIL] 工作簿不存在：{}".format(xlsx), "error")
            self._excel_chain_last_report = {}
            return 2, ""

        out_dir = _Path(params["out_dir"])
        manifest = out_dir / "excel_build_manifest.json"
        allow_prod = bool(params.get("allow_prod"))
        # 副本 vault：apply 时 terrain(tif) 与 weather(mast-txt) 必填，且不得指向生产
        # vault（写者 fail-closed）。给不出就不传，让写者按自己的口径报错，不伪造路径。
        # 主库场景：vault 必须是已存在的生产 vault——不自动 mkdir（打错路径时创建空目录
        # 只会让人误以为配置成功，文件却仍然进不了 MUP 的读取面）。
        vault_root = params.get("vault_root") or ""
        ftp_vault = wwd.is_ftp_vault(vault_root)
        if ftp_vault:
            # FTP URI 不是 Windows 路径：跳过 isdir/mkdir，由各写者上传并做 SIZE 校核。
            log("[INFO] vault 为 FTP 地址，文件由写者直接上传（不做本地目录检查）：{}"
                .format(vault_root), "system")
        elif vault_root:
            if allow_prod:
                if not _Path(vault_root).is_dir():
                    log("[FAIL] 主库写入的 vault 根不存在：{}（不会自动创建）".format(
                        vault_root), "error")
                    self._excel_chain_last_report = {}
                    return 2, str(manifest)
            else:
                try:
                    _Path(vault_root).mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    log("[FAIL] 副本 vault 目录不可用：{}（{}）".format(vault_root, exc), "error")
                    self._excel_chain_last_report = {}
                    return 2, str(manifest)
        with self._prod_db_env_scope(params["db"], allow_prod) as prod_scope:
            if prod_scope:
                log("[INFO] 目标库 {} 由连接配置声明为主库；本次运行临时并入 "
                    "MUP_PROD_DBS（写者门禁口径），结束后恢复。".format(params["db"]),
                    "system")
            try:
                report = mup_excel_build.run_chain(
                    xlsx, params["db"], bool(params.get("apply")), out_dir,
                    vault_root=vault_root or None, allow_prod=allow_prod,
                    vault_preflight=bool(params.get("vault_preflight")),
                    vault_on_existing=str(
                        params.get("vault_on_existing") or "fail"),
                    turbine_on_existing=str(
                        params.get("turbine_on_existing") or "fail"),
                    # 逐事件进度（2026-11-25）：链执行中就把「第 N/M 步开始」「某步
                    # 终态」送到主线程。此前只在 run_chain 返回后一次性补打 [STEP]，
                    # 向导整段停在 0/14，最后一步才跳数——用户实测过。
                    on_step_start=lambda sheet, order, total: log(
                        "[STEP-START] {} order={} total={}".format(sheet, order, total),
                        "info"),
                    on_step=lambda step: log(
                        "[STEP] {:<10} rows={:<3} {}".format(
                            step.get("sheet"), step.get("rows", 0),
                            step.get("status", "")), "info"))
            except mup_excel_build.BuildError as exc:
                log("[FAIL] 输入/校验失败：{}".format(exc), "error")
                self._excel_chain_last_report = {}
                return 2, str(manifest)
            except Exception as exc:  # noqa: BLE001
                log("[FAIL] 全链异常：{}".format(exc), "error")
                self._excel_chain_last_report = {}
                return 3, str(manifest)

        self._excel_chain_last_report = report
        for message in report.get("warnings") or []:
            log("[WARN] {}".format(message), "warning")
        # [STEP] 行已在链执行中由 on_step 逐事件发出（见上面的 run_chain 调用），
        # 这里只补每次调用的明细，不再重打步骤行——否则向导会按报告再数一遍。
        for step in report.get("steps") or []:
            for call in step.get("calls") or []:
                log("        [{}] {}".format("OK" if call.get("ok") else "FAIL",
                                            call.get("message")), "info")
        if report.get("stopped"):
            log("[FAIL] {}".format(report["stopped"]), "error")
        summary = report.get("rollback_summary")
        if isinstance(summary, dict) and summary:
            log("[ROLLBACK] ok={} 段={}{}".format(
                summary.get("ok"), len(summary.get("segments") or []),
                "；" + str(summary.get("stopped")) if summary.get("stopped") else ""),
                "warning" if not summary.get("ok") else "info")
        # 失败时把「第一个 failed 步骤 + 它自己的原因」带回去，让弹窗能直接说清
        # 哪一步坏了、为什么——只给 exit=3 会让用户去翻日志翻 manifest，
        # 而 dry-run 根本不会写 manifest（2026-11-15 用户实测踩过）。
        first_failure = ""
        for step in report.get("steps") or []:
            if step.get("status") == "failed":
                reason = str(step.get("reason") or "").strip()
                first_failure = "{}：{}".format(step.get("sheet"), reason or "（接口未给原因）")
                break
        if not first_failure and report.get("stopped"):
            first_failure = str(report.get("stopped"))
        self._excel_chain_first_failure = first_failure
        return (0 if report.get("ok") else 3), str(manifest)

    def _excel_chain_finish(self, label, code, manifest):
        """主线程收尾：状态栏 + 弹窗写明退出码、失败步骤与 manifest 路径。"""
        setattr(self, "_excel_chain_running", False)
        text = self._excel_chain_status_text(code, manifest)
        self._append_log(text, tag="success" if code == 0 else "error")
        self._simple_set_status_safe(text, "success" if code == 0 else "error")
        if code == 0:
            self._datalayer_dlg("showinfo", label, "全链构建完成\n\n" + text)
            return
        detail = str(getattr(self, "_excel_chain_first_failure", "") or "").strip()
        lines = ["全链构建失败", "", text]
        if detail:
            lines += ["", "第一个失败的步骤：", detail]
        lines += ["", "完整的逐步骤日志见主窗口「运行日志」。"]
        self._datalayer_dlg("showerror", label, "\n".join(lines))


    def _simple_site_data_layer(self):
        """数据层新建建模站点（模式 B）：mup_site_import → Sites+Cases+Configurations → 副本库。

        与「新建工程项目」GUI 流程（创建一个新建模 24 步）并列，不改动原流程文件：
          · 覆盖 GUI 的建站（0-6）/投影（7-10）/域参数（21-23）三段，中心与半径的
            Sites↔Cases 双写联动由接口保证；
          · 投影固定用官方 EPSG:4531 WKT（接口内嵌常量 + 同目录 wkt_4531_official.txt 双保险）；
          · 地形挂载（GUI 11-14 步）与粗糙度挂载（15-20 步）**不在本接口范围**：站点级
            挂载走 mup_terrain_import --mount-site（CLI；Launcher 的地形数据层按钮只写
            GeoData 全局库，不挂站点）与 mup_roughness_import（Launcher 侧入口在
            terrain 卡片的「更多 ▾」折叠区，本接口不代劳），
            确认框里直说，不承诺接口没有的能力；
          · 只写库、不写 vault（站点三表是纯库操作），所以不弹「副本 vault 根」；
          · 写入仍只允许 *_verify/_test/_sandbox 副本库，与其余按钮同口径（不加新后缀）。
        """
        label = "站点数据层录入"
        try:
            import mup_site_import
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", label, "mup_site_import 不可用：{}".format(exc, _import_error_hint(exc)))
            return
        if self._datalayer_busy("_site_import_running", label):
            return
        work_dir = self._datalayer_work_dir(label)
        if not work_dir:
            return
        db = self._datalayer_ask_copy_db(label, self._copy_db_default_name("site"))
        if not db:
            return
        site = self._datalayer_ask_site(label, work_dir)
        if not site:
            return
        description = simpledialog.askstring(
            label, "项目说明（dbo.Sites.Description，可留空）：",
            initialvalue="", parent=getattr(self, "root", None))
        if description is None:
            return
        defaults = self._datalayer_site_domain_defaults(work_dir)
        center_x = self._datalayer_ask_number_required(
            label, "计算域中心 X（EPSG:4531 东坐标，dbo.Sites.CenterX）",
            defaults["center_x"])
        if center_x is None:
            return
        center_y = self._datalayer_ask_number_required(
            label, "计算域中心 Y（EPSG:4531 北坐标，dbo.Sites.CenterY）",
            defaults["center_y"])
        if center_y is None:
            return
        radius = self._datalayer_ask_number_required(
            label, "计算域半径 R（米，必须大于 0；Sites/Cases 双写）", defaults["radius"])
        if radius is None:
            return
        try:
            projection_wkt = mup_site_import.load_official_wkt(
                mup_site_import.DEFAULT_WKT_PATH)
        except Exception as exc:  # noqa: BLE001 - WKT 资产缺失是硬前置，不能带着空投影写库
            self._datalayer_dlg("showerror", label,
                                "官方 EPSG:4531 WKT 不可用：{}".format(exc))
            return
        spec = mup_site_import.SiteSpec(
            name=site,
            description=str(description),
            projection_wkt=projection_wkt,
            center_x=center_x,
            center_y=center_y,
            radius=radius,
            access_level=2,                                # Private，与 terrain/turbine 同口径
            case_name=mup_site_import.DEFAULT_CASE_NAME,   # "WT"，与 element/cfd 默认同链
        )
        issues = spec.validate()
        if issues:
            self._datalayer_dlg(
                "showerror", label,
                "输入不合法（exit=2，不会写库）：\n" + "\n".join(
                    "{}：{}".format(issue.code, issue.message) for issue in issues))
            return
        if not self._datalayer_dlg(
                "askyesno", label,
                "目标副本库：{}\n站点名：{}\n项目说明：{}\n投影：EPSG:4531（{} 字符官方 WKT）\n"
                "域中心：{}, {}\n域半径：{}\n访问级别：2（私有分组）\n工况名：{}（默认值，勿改，"
                "改了会断 element/cfd 的默认链）\n\n"
                "本接口只写库不写 vault；地形挂载走 mup_terrain_import --mount-site"
                "（CLI），粗糙度挂载走「地形」卡片的「更多 ▾」→「⚡ 粗糙度数据层」。\n继续？".format(
                    db, spec.name, spec.description or "（空）",
                    len(spec.projection_wkt), spec.center_x, spec.center_y,
                    spec.radius, spec.case_name)):
            return

        def _call(out_dir):
            return mup_site_import.run(spec, db, apply=True, out_dir=out_dir)

        self._datalayer_start("_site_import_running", label, work_dir,
                              os.path.join("site_import", site, self._datalayer_stamp()),
                              _call)

    def _simple_element_data_layer(self):
        """数据层录入站点元素（测风点/风机/结果点）→ 副本 LocalDB。

        与「新增及配置元素」GUI 流程并列，不改动原流程文件：
          · 测风点/风机坐标自动取 03-WT输入 的 CFT/JWD 坐标文件（投影米，与站点同带号），
            第 4 列缺失时测风点退回 CFT信息.txt 的海拔、风机退回项目参数轮毂高度；
          · 结果点判别值 MTDElementPoint 属推断判别值（生产 0 行、未经 MUP 渲染验收），
            默认不写，只有在确认框里显式放行才映射到 --allow-unverified-result-point；
          · 只写库，不写 vault，也不触发任何计算。
        """
        try:
            import mup_element_import
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", "元素数据层录入",
                                "mup_element_import 不可用：{}".format(exc, _import_error_hint(exc)))
            return
        label = "元素数据层录入"
        if self._datalayer_busy("_element_import_running", label):
            return
        work_dir = self._datalayer_work_dir(label)
        if not work_dir:
            return
        db = self._datalayer_ask_copy_db(label, self._copy_db_default_name("element"))
        if not db:
            return
        site = self._datalayer_ask_site(label, work_dir)
        if not site:
            return
        case = simpledialog.askstring(
            label, "计算案例名（站点下的 dbo.Cases.Name）：",
            initialvalue=mup_element_import.DEFAULT_CASE_NAME,
            parent=getattr(self, "root", None))
        if not case or not case.strip():
            return
        config = simpledialog.askstring(
            label, "挂载配置名（dbo.Configurations.Name）：",
            initialvalue=mup_element_import.DEFAULT_CONFIG_NAME,
            parent=getattr(self, "root", None))
        if config is None:
            return
        case = case.strip()
        config = config.strip() or mup_element_import.DEFAULT_CONFIG_NAME

        try:
            import wt_spatial_domain_calc
            points = wt_spatial_domain_calc.parse_points_from_input_dir(
                os.path.join(work_dir, "03-WT输入"))
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", label, "解析 CFT/JWD 坐标文件失败：{}".format(exc))
            return
        elevations = {}
        for ent in wt_project_workdir_parser.list_mast_entries(work_dir):
            mast = str(ent.get("mastName") or "").strip()
            if mast:
                elevations[mast] = str(ent.get("elevation") or "").strip()
        default_hub = str((getattr(self, "project_params", {}) or {}).get("hubHeight") or "").strip()

        def _fallback_z(kind, name):
            text = elevations.get(name, "") if kind == "mast" else default_hub
            try:
                return float(text) if text else 0.0
            except ValueError:
                return 0.0

        specs = []
        rows = []
        for pt in points:
            kind = "mast" if pt.category == "CFT" else "turbine"
            z = float(pt.z or 0.0) or _fallback_z(kind, str(pt.name))
            specs.append(mup_element_import.ElementSpec(
                kind=kind, label=str(pt.name), x=float(pt.x), y=float(pt.y), z=z))
            rows.append(self._element_row_text(specs[-1], ""))
        if not specs:
            self._datalayer_dlg(
                "showinfo", label,
                "项目 03-WT输入 下未解析到测风点/风机坐标（CFT*/JWD* 坐标文件）。")
            return

        extra = simpledialog.askstring(
            label,
            "追加元素（可选，一段一条：kind,label,x,y,z[,wtg]，kind 取 mast|turbine|result；"
            "多条之间用分号 ; 隔开）\n留空则只用上面自动解析的 {} 条：".format(len(specs)),
            parent=getattr(self, "root", None))
        if extra is None:
            return
        # 分号分隔而不是换行：本机 tkinter 的 simpledialog.askstring 是单行 Entry，
        # 收不到多行文本；元素段内部只用逗号，所以分号是安全的记录分隔符。
        # 全角逗号按接口 CLI 同一口径归一（mup_cfd_import.main 也这么做）。
        for line in re.split(r"[;\n；]+", str(extra).replace("，", ",")):
            line = line.strip()
            if not line:
                continue
            head, sep, tail = line.partition(",")
            if not sep:
                self._datalayer_dlg("showerror", label,
                                    "追加行格式不对：{}（需要 kind,label,x,y,z[,wtg]）".format(line))
                return
            spec, err = mup_element_import.parse_element_arg(head.strip().lower(), tail)
            if err:
                self._datalayer_dlg("showerror", label, "追加行解析失败：{}\n{}".format(line, err))
                return
            specs.append(spec)
            rows.append(self._element_row_text(spec, "（手工）"))

        # 结果点判别值属推断：默认不写（对应 --allow-unverified-result-point 默认不勾）。
        dropped = [s for s in specs if s.kind == "result"]
        allow_result = False
        if dropped:
            allow_result = self._datalayer_dlg(
                "askyesno", label,
                "本批含结果点 {} 个：{}\n\n结果点判别值 MTDElementPoint 属推断值"
                "（EF6「判别值=类名」惯例 + 类型层次观测，生产库 0 行，尚未经 MUP "
                "打开站点渲染验收）。\n\n确认接受这份未验证写入？\n"
                "选「否」将剔除结果点，只写测风点/风机。".format(
                    len(dropped), "、".join(s.label for s in dropped)))
            if not allow_result:
                specs = [s for s in specs if s.kind != "result"]
                rows = [self._element_row_text(s, "") for s in specs]
                self._append_log("{}：用户未放行，已剔除 {} 个结果点".format(
                    label, len(dropped)), tag="warning")
        if not specs:
            self._datalayer_dlg("showinfo", label, "剔除结果点后没有可写入的元素。")
            return

        if not self._datalayer_dlg(
                "askyesno", label,
                "将向副本库 {} 写入元素：\n站点 {} / 案例 {} / 配置 {}\n\n{}\n\n"
                "本接口只写副本库，不写 vault、不触发计算。\n继续？".format(
                    db, site, case, config, "\n".join(rows))):
            return

        def _call(out_dir):
            return mup_element_import.run(
                specs, db, site=site, case=case, config_name=config, apply=True,
                out_dir=out_dir, allow_unverified_result=allow_result)

        self._datalayer_start("_element_import_running", label, work_dir,
                              os.path.join("element_import", site, self._datalayer_stamp()),
                              _call)

    def _element_row_text(self, spec, suffix):
        """元素行的一行摘要（仅供确认框展示，解释仍归 mup_element_import）。"""
        def _num(value):
            return "{:.1f}".format(value) if value is not None else "(空)"
        return "{} {} (X={}, Y={}) Z={}{}".format(
            self._ELEMENT_KIND_LABEL.get(spec.kind, spec.kind), spec.label,
            _num(spec.x), _num(spec.y), _num(spec.z), suffix)

    def _datalayer_mapping_default_bounds(self, work_dir):
        """绘图范围默认值：项目已解析的计算域角点 → 站点中心 ±1km → None。

        一律向步长整倍数吸附：非整数跨度现在在计划期硬拒（exit 2），
        默认值就给整倍数比让用户撞墙省事。返回 (x_min, x_max, y_min, y_max)。
        """
        import math
        summary = None
        try:
            summary = wt_project_workdir_parser.summarize_project_work_dir(
                work_dir, getattr(self, "project_params", {}) or {})
        except Exception:  # noqa: BLE001 - 默认值解析失败不该阻断，交给用户填
            summary = None
        if not summary:
            return None
        box = None
        try:
            box = (float(summary["domain_nw_x"]), float(summary["domain_se_x"]),
                   float(summary["domain_se_y"]), float(summary["domain_nw_y"]))
        except (TypeError, ValueError, KeyError):
            box = None
        if box is None:
            try:
                cx = float(summary["utm_x"])
                cy = float(summary["utm_y"])
            except (TypeError, ValueError, KeyError):
                return None
            box = (cx - 1000.0, cx + 1000.0, cy - 1000.0, cy + 1000.0)
        step = self.MAPPING_DEFAULT_STEP
        cx = (box[0] + box[1]) / 2.0
        cy = (box[2] + box[3]) / 2.0
        half_x = math.ceil((box[1] - box[0]) / 2.0 / step) * step
        half_y = math.ceil((box[3] - box[2]) / 2.0 / step) * step
        return (cx - half_x, cx + half_x, cy - half_y, cy + half_y)

    def _simple_mapping_data_layer(self):
        """数据层新增绘图（Mapping）元素 → 副本 LocalDB。

        绘图不是独立 tab，是「元素」模块里的 Mapping 类别（见
        99_synthesis/2026-11-04-calibration-for-form-agents.md），所以按钮放在 element
        环节；但它是独立接口 mup_mapping_import（Quad_* 几何），所以单独一个入口。

        默认范围取项目已解析的计算域角点（与站点同投影同带号），并吸附到步长整倍数：
        跨度不是步长整数倍现在会在计划期就硬拒（exit 2），不会再「照给定角点写库、
        到写后校验才报角点反算失配」。
        """
        try:
            import mup_mapping_import
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", "绘图数据层录入",
                                "mup_mapping_import 不可用：{}".format(exc, _import_error_hint(exc)))
            return
        label = "绘图数据层录入"
        if self._datalayer_busy("_mapping_import_running", label):
            return
        work_dir = self._datalayer_work_dir(label)
        if not work_dir:
            return
        db = self._datalayer_ask_copy_db(label, self._copy_db_default_name("mapping"))
        if not db:
            return
        site = self._datalayer_ask_site(label, work_dir)
        if not site:
            return
        bounds = self._datalayer_mapping_default_bounds(work_dir)
        initial = ",".join("{:.1f}".format(v) for v in bounds) if bounds else ""
        text = simpledialog.askstring(
            label,
            "绘图范围 XMin,XMax,YMin,YMax（投影米，与站点同带号）：",
            initialvalue=initial, parent=getattr(self, "root", None))
        if text is None:
            return
        chunks = [chunk for chunk in re.split(r"[,\s，]+", str(text).strip()) if chunk]
        if len(chunks) != 4:
            self._datalayer_dlg("showerror", label,
                                "需要 4 个数 XMin,XMax,YMin,YMax（收到 {} 个）".format(len(chunks)))
            return
        try:
            x_min, x_max, y_min, y_max = [float(chunk) for chunk in chunks]
        except ValueError:
            self._datalayer_dlg("showerror", label, "四个角点值必须都是数值：{}".format(text))
            return
        height = self._datalayer_ask_number(
            label, "高度 m（Quad_Origin_Z，GUI 属性行 _Height）", self.MAPPING_DEFAULT_HEIGHT)
        if height is None:
            return
        step = self._datalayer_ask_number(
            label, "步长 m（两条边同值，须整除跨度）", self.MAPPING_DEFAULT_STEP)
        if step is None:
            return
        name = simpledialog.askstring(
            label, "绘图名称（Elements.Label，留空自动 Mapping(n)）：",
            initialvalue="", parent=getattr(self, "root", None))
        if name is None:
            return
        spec = mup_mapping_import.MappingSpec.from_bounds(
            site, x_min, x_max, y_min, y_max, height=height, step=step, label=name.strip())
        # 输入门用接口自己的解释者（MappingSpec.validate）：非整数跨度在这里就说清楚，
        # 而不是让用户到写库那一轮才看到 exit 2/5。
        issues = spec.validate()
        if issues:
            self._datalayer_dlg(
                "showerror", label,
                "输入不合法（exit=2，不会写库）：\n" +
                "\n".join("{}：{}".format(i.code, i.message) for i in issues))
            return
        link = self._datalayer_dlg(
            "askyesno", label,
            "同时把绘图挂到风机配置（dbo.Configuration_Element）？\n"
            "选「否」只写 Elements 一行，配置里看不到它。")
        if not self._datalayer_dlg(
                "askyesno", label,
                "将向副本库 {} 新增绘图：\n站点 {}\nXMin={} XMax={} YMin={} YMax={}\n"
                "高度 {} m / 步长 {} m（{} x {} 步）\n名称 {}\n挂载配置 {}\n\n"
                "本接口只写副本库，不写 vault、不触发计算。\n"
                "前置：站点需已有 0-9000 m 的测风/风机元素，否则 exit 7。\n继续？".format(
                    db, site, x_min, x_max, y_min, y_max, height, step,
                    int(round(spec.width / step)), int(round(spec.north_south / step)),
                    name.strip() or "自动 Mapping(n)", "是" if link else "否")):
            return

        def _call(out_dir):
            return mup_mapping_import.run(spec, db, apply=True,
                                          link_configuration=bool(link), out_dir=out_dir)

        self._datalayer_start("_mapping_import_running", label, work_dir,
                              os.path.join("mapping_import", site, self._datalayer_stamp()),
                              _call)

    def _datalayer_ask_number(self, label, prompt, default):
        """带默认值的数值输入；取消返回 None，留空返回默认值。"""
        value = simpledialog.askstring(
            label, prompt + "（留空用默认 {}）：".format(
                ("%g" % default) if isinstance(default, float) else default),
            initialvalue="" if default is None else ("%g" % default),
            parent=getattr(self, "root", None))
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return float(default)
        try:
            return float(text)
        except ValueError:
            self._datalayer_dlg("showerror", label, "{} 不是数值。".format(prompt))
            return None

    def _datalayer_ask_number_required(self, label, prompt, default):
        """`_datalayer_ask_number` 的「没有默认值」补位：default 为 None 时必须让用户填。

        `_datalayer_ask_number` 留空走 `float(default)`，default=None 会直接 TypeError；
        站点域参数正是这种场景（工程目录解析不到 utm/半径时没有可靠默认值可给）。
        取消与非法都返回 None，调用方一律 return —— 与既有数值输入同语义。
        """
        if default is not None:
            return self._datalayer_ask_number(label, prompt, default)
        value = simpledialog.askstring(
            label, prompt + "（解析不到默认值，必须填写数值）：",
            initialvalue="", parent=getattr(self, "root", None))
        if value is None:
            return None
        text = str(value).strip()
        try:
            return float(text)
        except ValueError:
            self._datalayer_dlg("showerror", label,
                                "{} 需要数值：{}".format(prompt, text or "（空）"))
            return None

    def _datalayer_site_domain_defaults(self, work_dir):
        """站点域参数默认值：与绘图按钮同一数据源（工程目录已解析的计算域）。

        center_x/center_y ← summary["utm_x"]/["utm_y"]，radius ← summary["domain_radius_r"]；
        任一项解析不到就是 None（交给 `_datalayer_ask_number_required` 弹空框），绝不填 0 ——
        EPSG:4531 下中心 (0,0) 与 radius<=0 都是 `SiteSpec.validate` 的硬门（exit 2）。
        """
        out = {"center_x": None, "center_y": None, "radius": None}
        try:
            summary = wt_project_workdir_parser.summarize_project_work_dir(
                work_dir, getattr(self, "project_params", {}) or {})
        except Exception:  # noqa: BLE001 - 默认值解析失败不该阻断，交给用户填
            return out
        if not summary:
            return out
        for key, name in (("center_x", "utm_x"), ("center_y", "utm_y"),
                          ("radius", "domain_radius_r")):
            try:
                out[key] = float(str(summary.get(name) or "").strip())
            except (TypeError, ValueError):
                continue
        return out

    def _datalayer_ask_int(self, label, prompt, minimum=1):
        """整数输入收口（把关 P1-2）：返回 (是否中止, 值)。

        留空 = (False, None)：沿用快照默认、不写覆盖键；取消 = (True, None)：调用方直接 return；
        非整数或低于下限 = (True, None)，且已经把错误弹回去。`_form_value` 原样透传非数字，
        所以 GUI 必须自己挡住「abc 进参数快照」；接口侧 CfdSpec.validate() 有同口径的正整数门。
        """
        value = simpledialog.askstring(
            label, prompt + "（留空 = 沿用表单默认，不覆盖快照）：",
            initialvalue="", parent=getattr(self, "root", None))
        if value is None:
            return True, None
        text = str(value).strip()
        if not text:
            return False, None
        try:
            number = int(text)
        except ValueError:
            self._datalayer_dlg("showerror", label,
                                "{} 需要是整数：{}".format(prompt, text))
            return True, None
        if number < minimum:
            self._datalayer_dlg("showerror", label,
                                "{} 需要不小于 {}：{}".format(prompt, minimum, text))
            return True, None
        return False, number

    @staticmethod
    def _datalayer_stamp():
        return datetime.now().strftime("%Y%m%d-%H%M%S")

    def _simple_cfd_data_layer(self):
        """数据层新建 CFD 计算对象 → 副本 LocalDB（只建对象与参数快照，绝不触发计算）。

        与「发送 CFD 计算」GUI 流程并列，不改动原流程文件：
          · 站点取工程目录基名；工况留空时单工况自动取，多工况必须选（否则 exit 7）；
          · 风向留空 = 按气象风频矩阵自动取非零扇区；稳定度留空 = 表单默认；
          · 迭代/线程/收敛阈值留空 = 沿用快照默认，给了就覆盖对应 DAS_ 键；
            迭代与核数按整数解释，非整数（含 0 与 1.5）在 GUI 就弹回，接口 validate 同口径；
          · Atlas 不勾（本库 CFDAtlas 0 行、无金样），也不提交 HPC/本地求解、不写计算结果
            （CFDOutputs/PostCFDOutputs 仅创建期占位行，ExecutionStatus=0）；
          · (风向, 稳定度) 与既有对象重复会拒（exit 6）并给出 clash 明细。
        """
        try:
            import mup_cfd_import
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", "CFD 数据层录入",
                                "mup_cfd_import 不可用：{}".format(exc, _import_error_hint(exc)))
            return
        label = "CFD 数据层录入"
        if self._datalayer_busy("_cfd_import_running", label):
            return
        work_dir = self._datalayer_work_dir(label)
        if not work_dir:
            return
        db = self._datalayer_ask_copy_db(label, self._copy_db_default_name("cfd"))
        if not db:
            return
        site = self._datalayer_ask_site(label, work_dir)
        if not site:
            return
        case = simpledialog.askstring(
            label, "工况名或 Cases.Id（站点只有一个工况时留空自动取；"
                   "多个工况必须选，否则 exit 7）：",
            initialvalue="", parent=getattr(self, "root", None))
        if case is None:
            return
        direction_text = simpledialog.askstring(
            label, "风向列表（逗号分隔，如 10,30,50；留空 = 按气象风频矩阵自动取"
                   "全部非零扇区）：",
            initialvalue="", parent=getattr(self, "root", None))
        if direction_text is None:
            return
        directions = None
        if str(direction_text).strip():
            try:
                directions = [int(chunk) for chunk
                              in re.split(r"[,\s，]+", str(direction_text).strip()) if chunk]
            except ValueError:
                self._datalayer_dlg("showerror", label, "风向必须是整数角度：{}".format(direction_text))
                return
            if not directions:
                self._datalayer_dlg("showerror", label, "风向列表为空不会生成任何计算对象。")
                return
        stability_text = simpledialog.askstring(
            label, "热稳定度类别号（留空 = 表单默认，本机 2=“2 - 中性”；-1 = 不分桶）：",
            initialvalue="", parent=getattr(self, "root", None))
        if stability_text is None:
            return
        stability = None
        if str(stability_text).strip():
            try:
                stability = int(str(stability_text).strip())
            except ValueError:
                self._datalayer_dlg("showerror", label,
                                    "热稳定度需要整数类别号：{}".format(stability_text))
                return
        overrides = {}
        # 迭代次数/核数在快照里按整数解释：这两个框走整数收口，非数字在这里就弹回。
        for attr, prompt in (("iterations", "最大迭代次数"),
                             ("threads", "每方向核数")):
            aborted, number = self._datalayer_ask_int(label, prompt, minimum=1)
            if aborted:
                return
            if number is not None:
                overrides[mup_cfd_import.FORM_KEY_MAP[attr]] = str(number)
        value = simpledialog.askstring(
            label, "收敛阈值（百分数，默认表 95 / 应用下限 90）"
                   "（留空 = 沿用表单默认，不覆盖快照）：",
            initialvalue="", parent=getattr(self, "root", None))
        if value is None:
            return
        if str(value).strip():
            key = mup_cfd_import.FORM_KEY_MAP["convergence_threshold"]
            # 百分数口径沿用接口自己的解释者与校验（_convergence_threshold_issues），
            # GUI 不重实现；上面两个整数框的口径由 _positive_int_issues 兜底。
            overrides[key] = mup_cfd_import._form_value(key, value)
        spec = mup_cfd_import.CfdSpec(
            site=site, case=case.strip() or None, directions=directions,
            stability=stability, overrides=overrides)
        issues = spec.validate()
        if issues:
            self._datalayer_dlg(
                "showerror", label,
                "输入不合法（exit=2，不会写库）：\n" +
                "\n".join("{}：{}".format(i.code, i.message) for i in issues))
            return
        summary = "{} 个风向".format(len(spec.directions) if spec.directions else "自动判定")
        if not self._datalayer_dlg(
                "askyesno", label,
                "将向副本库 {} 新建 CFD 计算对象：\n站点 {} / 工况 {}\n风向 {} / 稳定度 {}\n"
                "覆盖的表单键：{}\n\n"
                "红线：只建 CFD 对象与参数快照，绝不提交 HPC/本地求解、不写计算结果"
                "（CFDOutputs/PostCFDOutputs 仅创建期占位行，ExecutionStatus=0）、"
                "不启动 MUP。与既有 (风向, 稳定度) 重复会被拒（exit 6）。\n"
                "前置：需已有地形/绘图/元素/气象，否则 exit 7。\n继续？".format(
                    db, site, case.strip() or "（单工况自动取）", summary,
                    stability if stability is not None else "表单默认",
                    "、".join(sorted(overrides)) or "（无，全部沿用快照默认）")):
            return

        def _call(out_dir):
            return mup_cfd_import.run(spec, db, apply=True, out_dir=out_dir)

        # 每次调用独占产物目录：CFD 的 blob 构建是 build→读回同一文件，并发共用会互相污染。
        self._datalayer_start("_cfd_import_running", label, work_dir,
                              os.path.join("cfd_import", site, self._datalayer_stamp()), _call)

    def _simple_comprehensive_data_layer(self):
        """数据层新建综合（WRA Analysis）对象 → 副本 LocalDB（只建对象/引用，绝不实跑）。

        与「发送综合计算」GUI 流程并列，不改动原流程文件：
          · 综合对象要承接 CFD 结果扇区，本轮只在 DEMO 站验证过该形状，故默认站点 DEMO，
            改成别的站点需用户再确认一次（多半返回 exit 7 缺前置）；
          · 新建方式二选一（2026-11-13 P1-1）：克隆既有综合（既有路径，不问高级映射）
            或表单首建 seed（必填参考气象，可选参考塔元素/高度，高级映射只在 seed 下
            询问与转发）；两条路径都先过 spec.validate()，不自己判断库内前置条件；
          · EWR（ExtremeWindReference）保真克隆：默认原样克隆源行的两列，
            只有在接口侧的清空开关下才成对写 (NULL, 0)，不会造生产未观测的半清空形状；
          · 只建对象/引用，不提交计算、不产生/删除 vault 产物；不支持 --replace，
            同名/同序号一律 fail-closed。
        """
        try:
            import mup_synthesis_import
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", "综合数据层录入",
                                "mup_synthesis_import 不可用：{}".format(exc, _import_error_hint(exc)))
            return
        label = "综合数据层录入"
        if self._datalayer_busy("_synthesis_import_running", label):
            return
        work_dir = self._datalayer_work_dir(label)
        if not work_dir:
            return
        db = self._datalayer_ask_copy_db(label, self._copy_db_default_name("synth"))
        if not db:
            return
        site = self._datalayer_ask_site(label, work_dir, default="DEMO")
        if not site:
            return
        if site.upper() != "DEMO":
            if not self._datalayer_dlg(
                    "askyesno", label,
                    "站点 {} 不是 DEMO。\n综合对象要承接 CFD 结果扇区，本轮只在 DEMO 站"
                    "验证过「有 CFD 结果」的形状；非 DEMO 站点大概率返回 exit 7"
                    "（缺前置条件）。\n\n仍要继续？".format(site)):
                return
        case = simpledialog.askstring(
            label, "工况名或 Cases.Id（站点只有一个工况时留空自动取）：",
            initialvalue="", parent=getattr(self, "root", None))
        if case is None:
            return
        # 新建方式（2026-11-13 P1-1）：高级映射 6 参数（2026-11-24 加 mapping-types）
        # 只在 --seed 下有效，写者会把
        # 克隆 + 非空映射直接 INPUT 拒掉，所以克隆分支不再询问映射；seed 分支补
        # 参考气象三件套后仍走同一套 spec.validate() 前置拦截与红线文案。
        mode_text = simpledialog.askstring(
            label, "新建方式（1=克隆既有综合，2=新建首种子 seed；留空=1）：",
            initialvalue="1", parent=getattr(self, "root", None))
        if mode_text is None:
            return
        mode = mode_text.strip() or "1"
        if mode not in ("1", "2"):
            self._datalayer_dlg("showerror", label,
                                "新建方式只接受 1（克隆）或 2（seed）：{!r}".format(mode_text))
            return
        seed_inputs = {}
        clone = ""
        if mode == "1":
            clone = simpledialog.askstring(
                label, "克隆源综合（名称/序号/Id；留空 = 自动选元素集与配置一致的那个）：",
                initialvalue="", parent=getattr(self, "root", None))
            if clone is None:
                return
        else:
            for prompt, key, initial in (
                    ("参考气象（名称/Id；seed 必填）：", "reference_climatology", ""),
                    ("参考塔元素（名称/Id，可留空）：", "reference_element", ""),
                    ("气象高度（米，可留空；参考气象有多个高度且留空时由写者报错）：",
                     "height_text", ""),
                    # P1-5 接线：seed 流程的极风输入。写者只在有效
                    # Global_ComputeExtremeWind=1 时接受非空方向；开关为 0 时由写者
                    # fail-closed 并在 spec.validate() 之后原样展示错误。
                    ("极风忽略方向（--extreme-wind-ignore-dirs，逗号/分号；留空=不忽略）：",
                     "extreme_wind_ignore_dirs_text", ""),
                    ("是否计算时序合成（--compute-temporal，y/N；默认 N）：",
                     "compute_temporal_text", "")):
                value = simpledialog.askstring(
                    label, prompt, initialvalue=initial,
                    parent=getattr(self, "root", None))
                if value is None:
                    return
                seed_inputs[key] = value
        configuration = simpledialog.askstring(
            label, "风机配置名（dbo.Configurations.Name）：",
            initialvalue=mup_synthesis_import.DEFAULT_CONFIGURATION,
            parent=getattr(self, "root", None))
        if configuration is None:
            return
        name = simpledialog.askstring(
            label, "综合名称（留空 = 综合{max+1} 自动编号）：",
            initialvalue="", parent=getattr(self, "root", None))
        if name is None:
            return
        mapping_text = ""
        if mode == "2":
            mapping_text = simpledialog.askstring(
                label, "高级映射（可留空；映射段之间用 | 分隔）：\n"
                       "element-types=W1=WT_A;W2=WT_B\n"
                       "| element-climatology=塔=气象名\n"
                       "| element-height=塔=米\n"
                       "| element-use-turbulence=塔=true 或 false\n"
                       "| temporal-elements=塔1;塔2（需上面「时序合成」回答 y）\n"
                       "| mapping-types=Mapping(1)=WT_A;Mapping(2)=WT_B（多机型时必须给全）\n"
                       "| ignore-dirs=22.5;45（也可用上面专用提示）\n"
                       "| zone-name=组名 | zone-weights=塔=权重 | zone-elements=元素1;元素2\n"
                       "（信任系数三键必须同时给；每塔/每绘图映射 6 键只在 seed 下生效；"
                       "mapping-types 单机型可留空由写者自动挂）",
                initialvalue="", parent=getattr(self, "root", None))
            if mapping_text is None:
                return
        try:
            spec_kwargs = build_synthesis_spec_kwargs(
                "clone" if mode == "1" else "seed",
                clone_from=clone,
                reference_climatology=seed_inputs.get("reference_climatology", ""),
                reference_element=seed_inputs.get("reference_element", ""),
                height_text=seed_inputs.get("height_text", ""),
                mapping_text=mapping_text,
                compute_temporal_text=seed_inputs.get("compute_temporal_text", ""),
                ignore_dirs_text=seed_inputs.get("extreme_wind_ignore_dirs_text", ""))
        except ValueError as exc:
            self._datalayer_dlg("showerror", label,
                                "输入不合法（不会写库）：\n{}".format(exc))
            return
        spec = mup_synthesis_import.SynthesisSpec(
            site=site, case=case, name=name,
            configuration=configuration.strip() or mup_synthesis_import.DEFAULT_CONFIGURATION,
            **spec_kwargs)
        issues = spec.validate()
        if issues:
            self._datalayer_dlg(
                "showerror", label,
                "输入不合法（exit=2，不会写库）：\n" +
                "\n".join("{}：{}".format(i.code, i.message) for i in issues))
            return
        mapping_echo = ""
        if spec.seed:
            # 映射值多数是 list[str]，zone-name 是单值字符串——回显时区分，
            # 别把组名按字符拆开（2026-11-13 P1-4 接线）。
            echo_rows = []
            for key in spec_kwargs:
                if key not in SYNTHESIS_MAPPING_KWARGS:
                    continue
                value = spec_kwargs[key]
                echo_rows.append("  {}: {}".format(
                    key, value if isinstance(value, str) else ";".join(value)))
            if echo_rows:
                mapping_echo = "\n\n高级映射（传给写者）：\n" + "\n".join(echo_rows)
        if spec.seed:
            confirm_text = (
                "将向副本库 {} 新建综合对象（表单首建 seed）：\n"
                "站点 {} / 工况 {} / 配置 {}\n"
                "参考气象 {} / 时序合成 {} / 名称 {}{}\n\n"
                "红线：只建综合对象与 CFD 扇区引用；seed 走表单首建"
                "（不克隆源综合、不提交计算、不产生/删除 vault 产物、不启动 MUP）；"
                "不支持 --replace，同名/同序号一律拒。\n"
                "前置：站点需已有带结果的 CFD，否则 exit 7。\n继续？".format(
                    db, site, case.strip() or "（单工况自动取）",
                    spec.configuration, spec.reference_climatology,
                    {True: "开", False: "关", None: "关（缺省）"}[spec.compute_temporal],
                    name.strip() or "综合{max+1}", mapping_echo))
        else:
            confirm_text = (
                "将向副本库 {} 新建综合对象：\n站点 {} / 工况 {} / 配置 {}\n"
                "克隆源 {} / 名称 {}{}\n\n"
                "红线：只建综合对象与 CFD 扇区引用，绝不提交计算、不产生/删除 vault 产物、"
                "不启动 MUP；EWR 两列原样克隆源行；不支持 --replace，同名/同序号一律拒。\n"
                "前置：站点需已有带结果的 CFD，否则 exit 7。\n继续？".format(
                    db, site, case.strip() or "（单工况自动取）",
                    spec.configuration, clone.strip() or "（自动选）",
                    name.strip() or "综合{max+1}", mapping_echo))
        if not self._datalayer_dlg("askyesno", label, confirm_text):
            return

        def _call(out_dir):
            return mup_synthesis_import.run(spec, db, apply=True, out_dir=out_dir)

        self._datalayer_start("_synthesis_import_running", label, work_dir,
                              os.path.join("synthesis_import", site, self._datalayer_stamp()),
                              _call)

    def _datalayer_ask_int_value(self, label, prompt, default):
        """整数输入（带默认值，浮点不收）：取消/非法返回 None，调用方一律 return。

        复用 `_datalayer_ask_number` 的「留空用默认」语义，再补一道整数收口：
        粗糙度的单位/密度/数值信息与工程容器的访问级别都是离散整数枚举，
        10000.5 这类输入不该被静默截断成 10000。
        """
        value = self._datalayer_ask_number(label, prompt, default)
        if value is None:
            return None
        rounded = int(round(value))
        if abs(value - rounded) > 1e-9:
            self._datalayer_dlg("showerror", label,
                                "{} 需要整数，收到 {}".format(prompt, value))
            return None
        return rounded

    def _simple_roughness_data_layer(self):
        """数据层挂载站点粗糙度（模式 B）：mup_roughness_import → EnvironmentData +
        DataSource(OgcStream) + Case_EnvironmentDatas 三行 → 副本库。

        与站点 GUI 的「粗糙度挂载」（新建建模 15-20 步）并列，不改动原流程文件：
          · 粗糙度数据来自 Geoserver OGC 流（零 vault/零数据文件写入）；「来源」下拉
            只决定索引文件怎么给：builtin = 官方内置 ESA2020.txt（source 默认
            rough:WC10_2020，与官方 ini 配对一致）；file = 自选本地 .txt 索引文件
            （取基名进 Files 配对），source 仍需用户给出——写者没有「本地粗糙度
            数据文件」这个概念，本地文件只有索引文件一种；
          · 同站点已有粗糙度挂载会被拒（exit 6），本入口不给 --replace（换源走 CLI）；
          · 数值信息与索引文件族不一致默认拒绝，勾选放行才映射 --allow-info-mismatch；
          · 只写库、不写 vault、不触发计算；只允许 *_verify/_test/_sandbox 副本库。
        """
        try:
            import mup_roughness_import
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", "粗糙度数据层录入",
                                "mup_roughness_import 不可用：{}".format(exc, _import_error_hint(exc)))
            return
        label = "粗糙度数据层录入"
        if self._datalayer_busy("_roughness_import_running", label):
            return
        work_dir = self._datalayer_work_dir(label)
        if not work_dir:
            return
        db = self._datalayer_ask_copy_db(label, self._copy_db_default_name("roughness"))
        if not db:
            return
        site = self._datalayer_ask_site(label, work_dir)
        if not site:
            return
        case = simpledialog.askstring(
            label, "工况名（站点下有多个 Case 时必填，留空单工况自动取）：",
            initialvalue="", parent=getattr(self, "root", None))
        if case is None:
            return
        case = case.strip() or None
        mode_text = simpledialog.askstring(
            label, "索引文件来源（builtin=官方内置，默认 ESA2020.txt / file=自选索引文件）：",
            initialvalue="builtin", parent=getattr(self, "root", None))
        if mode_text is None:
            return
        source_mode = str(mode_text).strip().lower()
        if source_mode not in ("builtin", "file"):
            self._datalayer_dlg("showerror", label,
                                "索引文件来源只接受 builtin 或 file：{!r}".format(mode_text))
            return
        source = simpledialog.askstring(
            label, "粗糙度源（dbo.OgcStream 粗糙度流名，rough:WC10_2020 / "
                   "ESA10m_2020 写法均可）：",
            initialvalue="rough:WC10_2020" if source_mode == "builtin" else "",
            parent=getattr(self, "root", None))
        if source is None:
            return
        source = source.strip()
        if not source:
            self._datalayer_dlg("showerror", label,
                                "粗糙度源不能为空（接口按它解析库内 OGC 流）。")
            return
        if source_mode == "builtin":
            index_file = simpledialog.askstring(
                label, "索引文件名（dbo.Files.Display_Name）：",
                initialvalue="ESA2020.txt", parent=getattr(self, "root", None))
            if index_file is None:
                return
            index_file = index_file.strip() or "ESA2020.txt"
        else:
            picked = filedialog.askopenfilename(
                title=label, parent=getattr(self, "root", None),
                filetypes=[("索引文件", "*.txt"), ("所有文件", "*.*")])
            if not picked:
                return
            index_file = os.path.basename(picked)
        unit = self._datalayer_ask_int_value(label, "单位（LengthUnit 数值，米=10000）", 10000)
        if unit is None:
            return
        density = self._datalayer_ask_int_value(label, "森林密度（1=低 / 2=中 / 3=高）", 2)
        if density is None:
            return
        info_type = self._datalayer_ask_int_value(label, "数值信息（0..4，Index=3）", 3)
        if info_type is None:
            return
        allow_info_mismatch = self._datalayer_dlg(
            "askyesno", label,
            "数值信息与索引文件族不一致时是否放行写入？\n"
            "默认不放行（对应 CLI --allow-info-mismatch，不勾就是默认口径）。")
        spec = mup_roughness_import.RoughnessSpec(
            site=site, source=source, case=case, index_file=index_file,
            unit=unit, density=density, info_type=info_type,
            file_order_index=0, use_rasterization=0,
            allow_info_mismatch=bool(allow_info_mismatch), replace=False)
        issues = spec.validate()
        if issues:
            self._datalayer_dlg(
                "showerror", label,
                "输入不合法（exit=2，不会写库）：\n" +
                "\n".join("{}：{}".format(i.code, i.message) for i in issues))
            return
        if not self._datalayer_dlg(
                "askyesno", label,
                "将向副本库 {} 挂载站点粗糙度：\n站点 {} / 工况 {}\n"
                "源 {} / 索引文件 {}\n单位 {} / 森林密度 {} / 数值信息 {}\n"
                "信息不一致放行 {}\n\n"
                "红线：粗糙度数据来自 Geoserver OGC 流（零 vault/零文件写入），"
                "只写库、不触发计算；同站点已有挂载会被拒（exit 6，本入口不提供"
                " --replace）。\n继续？".format(
                    db, site, case or "（单工况自动取）", source, index_file,
                    unit, density, info_type,
                    "是" if allow_info_mismatch else "否")):
            return

        def _call(out_dir):
            return mup_roughness_import.run(spec, db, apply=True, out_dir=out_dir)

        self._datalayer_start("_roughness_import_running", label, work_dir,
                              os.path.join("roughness_import", site, self._datalayer_stamp()),
                              _call)

    def _simple_project_container_data_layer(self):
        """数据层新建工程容器（模式 B）：mup_project_import → dbo.Projects 单行 → 副本库。

        与「新建工程项目」GUI 的工程对话框（Name/AccessLevel/Latitude/Longitude）并列，
        不改动原流程文件：
          · 只写 dbo.Projects 一行，不建 Sites/Cases/Configurations——库里两件事互相
            独立（mup_project_import 的外键全扫结论），站点三表是「数据层录入」
            站点按钮（mup_site_import）的写面；
          · 访问级别 0/1/2（枚举成员语义未经 GUI 验证，默认 0 与 Projects.Access
            列默认约束一致）；
          · 同名 Projects 行默认拒绝（本入口不给 --replace）；只写库、不写 vault、
            不触发计算；只允许 *_verify/_test/_sandbox 副本库。
        """
        try:
            import mup_project_import
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", "工程容器数据层录入",
                                "mup_project_import 不可用：{}".format(exc, _import_error_hint(exc)))
            return
        label = "工程容器数据层录入"
        if self._datalayer_busy("_project_import_running", label):
            return
        work_dir = self._datalayer_work_dir(label)
        if not work_dir:
            return
        db = self._datalayer_ask_copy_db(label, self._copy_db_default_name("project"))
        if not db:
            return
        base = os.path.basename(str(work_dir).rstrip("\\/")).strip()
        name = simpledialog.askstring(
            label, "工程名称（dbo.Projects.Name，默认取工程目录基名）：",
            initialvalue=base, parent=getattr(self, "root", None))
        if name is None:
            return
        name = name.strip() or base
        if not name:
            self._datalayer_dlg("showinfo", label,
                                "无法从工程目录名得到工程名称，请重新填写。")
            return
        latitude = self._datalayer_ask_number(label, "纬度（dbo.Projects.Latitude，[-90,90]）",
                                              0.0)
        if latitude is None:
            return
        longitude = self._datalayer_ask_number(label, "经度（dbo.Projects.Longitude，[-180,180]）",
                                               0.0)
        if longitude is None:
            return
        access_level = self._datalayer_ask_int_value(
            label, "访问级别（0=public / 1=group / 2=private）", 0)
        if access_level is None:
            return
        spec = mup_project_import.ProjectSpec(
            name=name, access_level=access_level,
            latitude=latitude, longitude=longitude)
        issues = spec.validate()
        if issues:
            self._datalayer_dlg(
                "showerror", label,
                "输入不合法（exit=2，不会写库）：\n" +
                "\n".join("{}：{}".format(i.code, i.message) for i in issues))
            return
        if not self._datalayer_dlg(
                "askyesno", label,
                "将向副本库 {} 新建工程容器：\n名称 {}\n访问级别 {}（0=public / "
                "1=group / 2=private，成员语义未经 GUI 验证）\n纬度 {} / 经度 {}\n\n"
                "红线：只写 dbo.Projects 一行，不建站点/案例/配置（用「数据层录入」"
                "站点按钮），不写 vault、不触发计算；同名工程会被拒。\n继续？".format(
                    db, spec.name, spec.access_level, spec.latitude, spec.longitude)):
            return

        def _call(out_dir):
            return mup_project_import.run(spec, db, apply=True, out_dir=out_dir)

        self._datalayer_start("_project_import_running", label, work_dir,
                              os.path.join("project_import", name, self._datalayer_stamp()),
                              _call)

    def _simple_curtailment_data_layer(self):
        """数据层写限功率规则（模式 B，综合作用域）：mup_turbine_import.run_curtailment
        → CurtailmentConstraints + Conditions + OperationModes → 副本库。

        与风机 GUI 的限功率配置并列，不改动原流程文件：
          · 规则来自 --curtailment-json 同形状的 JSON 文件（analysis / bind_elements /
            rules[]），文件读入先 json.loads 校验，再进接口；
          · 两段式：先 apply=False dry-run（只读建计划，不写库），把计划摘要（综合名 /
            规则数 / 绑定）给用户确认后才 apply=True 写库——比其它按钮多一道人工闸；
          · 绑定解析、同名冲突、OwnerId 都由接口负责；本入口不给 --danger-write-prod；
          · 只写库、不写 vault、不触发计算；只允许 *_verify/_test/_sandbox 副本库。
        """
        try:
            import mup_turbine_import
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", "限功率数据层录入",
                                "mup_turbine_import 不可用：{}".format(exc, _import_error_hint(exc)))
            return
        label = "限功率数据层录入"
        if self._datalayer_busy("_curtailment_import_running", label):
            return
        work_dir = self._datalayer_work_dir(label)
        if not work_dir:
            return
        db = self._datalayer_ask_copy_db(label, self._copy_db_default_name("curtailment"))
        if not db:
            return
        path = filedialog.askopenfilename(
            title=label, parent=getattr(self, "root", None),
            filetypes=[("限功率规则 JSON", "*.json"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                payload = json.loads(fh.read())
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            self._datalayer_dlg("showerror", label, "规则 JSON 读取/解析失败：{}".format(exc))
            return
        if not isinstance(payload, dict):
            self._datalayer_dlg(
                "showerror", label,
                "规则 JSON 顶层必须是对象（analysis / bind_elements / rules[]）。")
            return

        # 两段式的第一段（dry-run）也走后台线程：计划要连库解析综合与元素，不能卡界面。
        # 锁贯穿两段：dry-run 失败/用户不写库时在收口处解锁，apply 段由 _datalayer_finish 解锁。
        setattr(self, "_curtailment_import_running", True)
        self._append_log("{}：dry-run 开始（未写库）".format(label), tag="system")

        def _dry_worker():
            from pathlib import Path as _Path
            out_dir = _Path(os.path.join(work_dir, "04-WT输出", "curtailment_import",
                                         "dryrun", self._datalayer_stamp()))
            res = None
            crash = ""
            try:
                res = mup_turbine_import.run_curtailment(payload, db, apply=False,
                                                         out_dir=out_dir)
            except Exception as exc:  # noqa: BLE001
                crash = "异常：{}".format(exc)
            self.root.after(0, lambda: self._curtailment_dry_done(
                label, payload, db, work_dir, res, crash))

        threading.Thread(target=_dry_worker, daemon=True).start()

    def _curtailment_dry_done(self, label, payload, db, work_dir, res, crash):
        """限功率 dry-run 收口（主线程）：失败走 _datalayer_finish；成功给摘要再问是否写库。"""
        if res is None or not getattr(res, "ok", False):
            # 失败（含崩溃）与其它按钮的收口同路径：日志 + 弹窗 + 解锁 + 徽标。
            self._datalayer_finish("_curtailment_import_running", label, res, crash)
            return
        plan = (getattr(res, "data", None) or {}).get("plan") or {}
        rules = plan.get("rules") or []
        binds = "；".join("{}→{}".format(r.get("name") or "规则{}".format(i + 1),
                                         r.get("bind_elements") or "all")
                          for i, r in enumerate(rules[:6]))
        if len(rules) > 6:
            binds += " 等 {} 条".format(len(rules))
        if not self._datalayer_dlg(
                "askyesno", label,
                "dry-run 完成（未写库）。计划摘要：\n综合 {}：规则数 {} / 绑定元素 {} / "
                "join 行数 {}\n绑定：{}\n\n是否把以上规则写入副本库 {}？".format(
                    payload.get("analysis") or "（payload 未给 analysis）",
                    plan.get("rule_count"), plan.get("element_count"),
                    plan.get("join_count"), binds or "（无规则）", db)):
            setattr(self, "_curtailment_import_running", False)
            self._append_log("{}：用户在 dry-run 后取消，未写库".format(label), tag="warning")
            self._set_datalayer_status("comprehensive", "未运行", "muted")
            return
        analysis = str(payload.get("analysis") or "curtailment").strip() or "curtailment"

        def _call(out_dir):
            import mup_turbine_import
            return mup_turbine_import.run_curtailment(payload, db, apply=True,
                                                      out_dir=out_dir)

        # 第二段走标准后台线程收尾（日志/徽标/结果弹窗与其它按钮同一路径）。
        self._datalayer_start("_curtailment_import_running", label, work_dir,
                              os.path.join("curtailment_import", analysis,
                                           self._datalayer_stamp()),
                              _call)

    def _simple_largepark_data_layer(self):
        """数据层写大风场尾流配置（模式 B）：mup_largepark_import → WRA 大风场对象 +
        场区多边形文件（DATAFILES\\LARGEPARK）→ 副本库。

        与 MUP GUI 的大风场（LargePark）配置并列，不改动原流程文件：
          · spec.validate() 有错（含 GeoJSON 结构问题）就拒绝，不调 run；
          · 场区多边形 GeoJSON 必选；vault-root 是 MUP 用户工作区 local_<用户>_<GUID>
            （MUP 实际读 Files.Path 的地方），不给时接口从 data_root 候选自行裁决；
          · 写盘面只有场区多边形一个文件（写前留中断恢复 journal，失败自动回滚）；
            只写库与这一个文件、不触发计算；只允许 *_verify/_test/_sandbox 副本库。
        """
        try:
            import mup_largepark_import
        except Exception as exc:  # noqa: BLE001
            self._datalayer_dlg("showerror", "大风场数据层录入",
                                "mup_largepark_import 不可用：{}".format(exc, _import_error_hint(exc)))
            return
        label = "大风场数据层录入"
        if self._datalayer_busy("_largepark_import_running", label):
            return
        work_dir = self._datalayer_work_dir(label)
        if not work_dir:
            return
        db = self._datalayer_ask_copy_db(label, self._copy_db_default_name("largepark"))
        if not db:
            return
        analysis = simpledialog.askstring(
            label, "目标综合（名称/序号/GUID，必填）：",
            initialvalue="", parent=getattr(self, "root", None))
        if analysis is None:
            return
        analysis = analysis.strip()
        if not analysis:
            self._datalayer_dlg("showerror", label, "目标综合不能为空。")
            return
        park_name = simpledialog.askstring(
            label, "场区名称（大风场对象名）：",
            initialvalue=mup_largepark_import.DEFAULT_PARK_NAME,
            parent=getattr(self, "root", None))
        if park_name is None:
            return
        park_name = park_name.strip() or mup_largepark_import.DEFAULT_PARK_NAME
        h_mean = self._datalayer_ask_number(label, "平均轮毂高度 m（--h-mean）", 100.0)
        if h_mean is None:
            return
        d_mean = self._datalayer_ask_number(label, "平均风轮直径 m（--d-mean）", 100.0)
        if d_mean is None:
            return
        z0 = self._datalayer_ask_number(label, "中尺度粗糙度 z0 m（--z0）", 0.05)
        if z0 is None:
            return
        h_start = self._datalayer_ask_number(label, "内边界层起始高度 m（--h-start）", 0.0)
        if h_start is None:
            return
        ibl1 = self._datalayer_ask_number(label, "内边界层增长率 1（--ibl1）", 0.05)
        if ibl1 is None:
            return
        ibl2 = self._datalayer_ask_number(label, "内边界层增长率 2（--ibl2）", 0.3)
        if ibl2 is None:
            return
        polygon = filedialog.askopenfilename(
            title=label, parent=getattr(self, "root", None),
            filetypes=[("场区多边形 GeoJSON", "*.json *.geojson"), ("所有文件", "*.*")])
        if not polygon:
            self._datalayer_dlg("showinfo", label, "场区多边形 GeoJSON 是必填项。")
            return
        vault_root = filedialog.askdirectory(
            title=label + "：MUP 用户工作区（可取消跳过，留空由接口自行裁决）",
            parent=getattr(self, "root", None))
        from pathlib import Path as _Path
        spec = mup_largepark_import.LargeParkSpec(
            db=db, analysis=analysis, park_name=park_name,
            h_mean=h_mean, d_mean=d_mean, z0=z0, h_start=h_start, ibl1=ibl1, ibl2=ibl2,
            thrust_curve=None, polygon_geojson=_Path(polygon),
            vault_root=(_Path(vault_root) if vault_root else None))
        issues = spec.validate()
        if issues:
            self._datalayer_dlg(
                "showerror", label,
                "输入不合法（不会写库）：\n" +
                "\n".join("{}：{}".format(i.code, i.message) for i in issues))
            return
        if not self._datalayer_dlg(
                "askyesno", label,
                "将向副本库 {db} 写大风场尾流配置：\n综合 {analysis} / 场区 {park}\n"
                "h_mean={h_mean} d_mean={d_mean} z0={z0} h_start={h_start}\n"
                "ibl1={ibl1} ibl2={ibl2}\n多边形 {polygon}\nvault 根 {vault}\n\n"
                "红线：只写库与场区多边形文件（写前留中断恢复 journal，失败自动回滚），"
                "不触发计算、不启动 MUP。\n继续？".format(
                    db=db, analysis=analysis, park=park_name, h_mean=h_mean,
                    d_mean=d_mean, z0=z0, h_start=h_start, ibl1=ibl1, ibl2=ibl2,
                    polygon=polygon, vault=vault_root or "（不给，接口自行裁决）")):
            return

        def _call(out_dir):
            import mup_file_journal
            import mup_largepark_import
            # 中断恢复 journal 与文件 journal 都落独占产物目录：写库/写盘前先留撤销面。
            journal = out_dir / "largepark_journal.json"
            file_journal = mup_file_journal.unique_journal_path(out_dir)
            return mup_largepark_import.run(spec, dry_run=False, journal_path=journal,
                                            file_journal=file_journal)

        self._datalayer_start("_largepark_import_running", label, work_dir,
                              os.path.join("largepark_import", analysis,
                                           self._datalayer_stamp()),
                              _call)

    def _simple_offline_export(self):
        """离线导出（不启动 MUP）：先确认项目身份与输出名，再从 .wrp 生成交付文件。

        与「导出综合计算结果」46 步 GUI 流程并列：不改动任何原步骤，只把同一批交付物
        （风频/湍流/发电量矩阵 + 综合总表 + IEC 总结）改为离线生成。

        身份链：工程目录名 → LocalDB CaseGUID → Vault 的 {CaseGUID}_synthesis_{n}.wrp。
        解析不到时列出 Vault 中真实存在的项目让用户选，绝不"只剩一个就默认用它"。
        MUP 的导出文件名由用户保存时输入，因此这里也把名字交给用户确认。
        """
        try:
            import mup_context_db
            import mup_excel_export_p1
            import mup_matrix_expander
            import mup_offline_export
            import mup_vault_export
        except Exception as exc:  # noqa: BLE001 — 缺模块时给出可读原因
            messagebox.showerror("离线导出", "离线导出模块不可用：{}".format(exc, _import_error_hint(exc)),
                                 parent=getattr(self, "root", None))
            return

        if getattr(self, "_offline_export_running", False):
            messagebox.showinfo("离线导出", "上一次离线导出仍在进行，请稍候。",
                                parent=getattr(self, "root", None))
            return

        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if not work_dir:
            messagebox.showinfo("离线导出", "请先选择项目工作目录。",
                                parent=getattr(self, "root", None))
            return
        site = os.path.basename(work_dir.rstrip("\\/")) or "site"
        out_dir = os.path.join(work_dir, "04-WT输出")
        synthesis = simpledialog.askinteger(
            "离线导出", "综合号（如 2 / 3 / 4）", initialvalue=2, minvalue=1,
            parent=getattr(self, "root", None))
        if not synthesis:
            return

        try:
            vault_root = mup_vault_export.resolve_vault_root()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("离线导出", "无法定位 MUP Vault：{}".format(exc),
                                 parent=getattr(self, "root", None))
            return

        # ---- 1) 项目身份：站点名 → CaseGUID（解析不到就列出来让用户选）----
        case_prefix, case_note = mup_offline_export.resolve_case_prefix(site, vault_root)
        if not case_prefix:
            try:
                cases = mup_offline_export.list_vault_cases(vault_root)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("离线导出", "无法读取 Vault 项目列表：{}".format(exc),
                                     parent=getattr(self, "root", None))
                return
            if not cases:
                messagebox.showerror(
                    "离线导出",
                    "Vault 里没有任何综合产物（{} 下的 SYNTHESIS_FILES）。\n"
                    "该项目可能只在天河/HPC 上算过，请改用 GUI 导出。".format(vault_root),
                    parent=getattr(self, "root", None))
                return
            if len(cases) == 1:
                target = cases[0]
                stamp = datetime.fromtimestamp(target["latest_mtime"]).strftime("%Y-%m-%d %H:%M")
                if not messagebox.askyesno(
                        "项目名未匹配",
                        "按项目名「{}」在 LocalDB 中没有找到对应 Case。\n\n"
                        "Vault 里只有 1 个综合项目：\n"
                        "CaseGUID：{}\n综合卡：{}\n最近修改：{}\n\n"
                        "是否改为导出这个项目？".format(
                            site, target["case"], target["syntheses"], stamp),
                        parent=getattr(self, "root", None)):
                    return
                case_prefix = target["case"]
                case_note = "用户确认 Vault 唯一项目"
            else:
                rows = []
                for index, item in enumerate(cases, start=1):
                    stamp = datetime.fromtimestamp(item["latest_mtime"]).strftime("%Y-%m-%d %H:%M")
                    rows.append("{}. {}   综合{}   {}".format(
                        index, item["case"], item["syntheses"], stamp))
                choice = simpledialog.askstring(
                    "选择要导出的项目",
                    "按项目名「{}」没有匹配到 Case。Vault 中有 {} 个项目：\n\n{}\n\n"
                    "请输入序号或粘贴 CaseGUID：".format(site, len(cases), "\n".join(rows)),
                    parent=getattr(self, "root", None))
                if not choice:
                    return
                token = choice.strip()
                if token.isdigit() and 1 <= int(token) <= len(cases):
                    case_prefix = cases[int(token) - 1]["case"]
                elif mup_offline_export.is_case_guid(token):
                    case_prefix = token.lower()
                else:
                    messagebox.showerror("离线导出", "无效的选择：{}".format(token),
                                         parent=getattr(self, "root", None))
                    return
                case_note = "用户手动选择"

        # ---- 2) 定位源 .wrp，拿到真实的综合卡与机位信息 ----
        try:
            wrp_path = mup_matrix_expander.discover_wrp(
                case=case_prefix, synthesis=synthesis, vault=vault_root)
            wrp = mup_matrix_expander.open_wrp(wrp_path)
            turbines = wrp.wind_turbine_labels()
            stamp = datetime.fromtimestamp(wrp_path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            available = sorted({
                int(name.rsplit("_synthesis_", 1)[1].split(".")[0])
                for name in os.listdir(os.path.dirname(str(wrp_path)))
                if name.startswith(case_prefix + "_synthesis_") and name.endswith(".wrp")
            })
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(
                "离线导出",
                "没有找到该项目的综合产物：\n{}\n\n解析：{}".format(exc, case_note),
                parent=getattr(self, "root", None))
            return

        # ---- 3) LocalDB 元数据（失败只降级，不阻断矩阵）----
        context = None
        context_note = ""
        try:
            build = mup_context_db.build_context(case_prefix, synthesis)
            context = mup_excel_export_p1.ExportContext.from_dict(build.data)
            db_name = str((build.data or {}).get("case_name") or "").strip()
            if build.missing:
                context_note = "；元数据缺项 {} 项".format(len(build.missing))
        except Exception as exc:  # noqa: BLE001
            db_name = ""
            context_note = "；LocalDB 元数据不可用（{}）".format(exc)

        # ---- 4) 身份 + 输出名确认（MUP 的文件名本来就是导出时输入的）----
        prompt = (
            "项目（LocalDB）：{db}\n"
            "CaseGUID：{guid}\n"
            "综合号：{n}（Vault 里该 Case 有：{all_n}）\n"
            "源文件：{src}\n"
            "文件时间：{stamp}\n"
            "机位数：{count} 台\n"
            "输出目录：{out}\n\n"
            "输出文件名前缀（可修改）："
        ).format(
            db=db_name or "（未取到）",
            guid=case_prefix,
            n=synthesis,
            all_n=available,
            src=wrp_path.name,
            stamp=stamp,
            count=len(turbines),
            out=out_dir,
        )
        name = simpledialog.askstring("确认导出项目与名称", prompt,
                                      initialvalue=site,
                                      parent=getattr(self, "root", None))
        if name is None:
            return
        name = name.strip() or site

        # ---- 5) 覆盖确认 ----
        overwrite = False
        existing = [
            filename
            for filename in mup_offline_export.build_output_names(name, synthesis).values()
            if os.path.isfile(os.path.join(out_dir, filename))
        ]
        if existing:
            preview = "\n".join(existing[:4])
            if not messagebox.askyesno(
                    "目标已存在",
                    "输出目录已有同名交付文件：\n{}\n{}\n\n是否覆盖？".format(
                        preview, "…" if len(existing) > 4 else ""),
                    parent=getattr(self, "root", None)):
                return
            overwrite = True

        self._offline_export_running = True
        self._offline_export_result = None
        self._simple_gate_log(
            "离线导出开始：case={} synthesis={} name={} → {}".format(
                case_prefix, synthesis, name, out_dir))

        def _poll():
            payload = getattr(self, "_offline_export_result", None)
            if payload is None:
                if getattr(self, "_offline_export_running", False):
                    self.root.after(200, _poll)
                return
            self._offline_export_result = None
            result, error, note = payload
            self._offline_export_finished(result, error, note)

        self.root.after(200, _poll)

        def _worker():
            try:
                result = mup_offline_export.export_case(
                    out_dir,
                    case=case_prefix,
                    synthesis=synthesis,
                    name=name,
                    context=context,
                    overwrite=overwrite,
                    vault=vault_root,
                    wrp_path=wrp_path,
                )
            except Exception as exc:  # noqa: BLE001 — 统一回报，不让后台线程静默死掉
                self._offline_export_result = (None, str(exc), "")
                return
            self._offline_export_result = (result, "", context_note)

        threading.Thread(target=_worker, daemon=True).start()

    def _offline_export_finished(self, result, error, context_note=""):
        """后台导出结束后的主线程收尾：恢复按钮状态并汇报结果。"""
        self._offline_export_running = False
        ok = bool(not error and result is not None)
        self._set_datalayer_status("export_result", "完成" if ok else "失败", "success" if ok else "danger")
        if error or result is None:
            self._simple_gate_log("离线导出失败：{}".format(error), "error")
            messagebox.showerror("离线导出失败", str(error),
                                 parent=getattr(self, "root", None))
            return

        self._simple_gate_log(
            "离线导出完成：{} 个文件，manifest={}".format(
                len(result.files), result.manifest_path), "success")

        gate = result.gate or {}
        freshness = ("PASS" if gate.get("freshness_ok") else "FAIL") \
            if gate.get("freshness_checked") else "未校验"
        lines = ["输出目录：{}".format(result.output_dir), ""]
        for role, path in result.files.items():
            lines.append("· {}：{}".format(role, path.name))
        lines.append("")
        lines.append("源文件：{}".format(result.source_wrp.name))
        lines.append("门禁：格式 {}｜新鲜度 {}{}".format(
            "PASS" if gate.get("format_ok") else "FAIL", freshness, context_note))
        if result.warnings:
            lines.append("提示：" + "；".join(result.warnings[:2]))
        messagebox.showinfo("离线导出完成", "\n".join(lines),
                            parent=getattr(self, "root", None))

    def _simple_export_after_gate(self, ctx, frame, root, expected_ns):
        """综合门通过后：Vault 直取 → manifest 双计数 → 生成并挂载残余 GUI 流。

        只调用 `export_s7` / `mup_vault_export`，不重写其直取实现。任何必出
        `.wri/.wrp` 缺失或期望卡未齐套 → 返回 False，调用方中止队列（fail-closed）。
        """
        try:
            import export_s7_wiring as wiring
        except Exception as exc:
            return False, "导出接线模块不可用：{}".format(exc, _import_error_hint(exc))

        site_label = str(ctx.get("site_label") or frame.get("siteLabel")
                         or ctx.get("site") or "")
        case_prefix = str(frame.get("casePrefix") or frame.get("targetSite")
                          or ctx.get("case_prefix") or "")
        work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        output_dir = (os.path.join(work_dir, "04-WT输出") if work_dir
                      else os.path.join(BASE_DIR, "04-WT输出"))
        param_rows = list(ctx.get("param_rows") or [])
        baseline = ctx.get("baseline_synthesis") or []
        baseline_max = max([int(n) for n in baseline] or [0])
        safe_site = "".join(c if c.isalnum() else "_" for c in (site_label or "site"))
        flow_path = os.path.join(
            BASE_DIR, "workspace",
            "flow_definition_export_residual_{}.json".format(safe_site))

        res = wiring.export_and_build_residual(
            site_label=site_label,
            case_prefix=case_prefix,
            param_rows=param_rows,
            expected_ns=expected_ns,
            output_dir=output_dir,
            vault_root=root,
            baseline_max=baseline_max,
            flow_output_path=flow_path,
            include_matrix=True,
            copy=True,
            diagnostics={},
            created_ns=ctx.get("created_ns"),
        )
        if not res.get("ok"):
            return False, "综合直取未通过：{}".format(
                res.get("failure_reason") or "unknown")

        self._simple_gate_log(
            "综合直取完成：完成集合={}（含 copyfull/无导出），交付集合={}（mN 非空），"
            "拷贝 {} 个文件；manifest={}".format(
                res.get("completed_cases_count", 0),
                res.get("delivered_cases_count", 0),
                res.get("copied_count", 0),
                res.get("manifest_path", "")), "success")
        self._simple_gate_log(
            "综合直取：期望综合号={}（来源={}）；manifest cases={}；丢弃号={}".format(
                expected_ns or "自动发现",
                ctx.get("expected_ns_source") or "-",
                [c.get("index") for c in (res.get("manifest") or {}).get("cases") or []],
                res.get("dropped_ns") or "-"), "system")

        if flow_path and os.path.isfile(flow_path):
            overrides = getattr(self, "_simple_runtime_flow_overrides", None)
            if not isinstance(overrides, dict):
                overrides = {}
                self._simple_runtime_flow_overrides = overrides
            overrides["export_result"] = flow_path
            queued = "export_result" in (getattr(self, "_simple_run_queue", None) or [])
            if queued:
                self._simple_gate_log(
                    "残余 GUI 已挂载到 export_result（运行期覆盖）：{} 步"
                    "（Excel/IEC + 矩阵块保留），flow={}".format(
                        (res.get("residual_flow") or {}).get("totalSteps", 0),
                        flow_path), "success")
            else:
                self._simple_gate_log(
                    "残余 GUI flow 已生成，但 export_result 未在本次队列，未自动执行：{}".format(
                        flow_path), "warning")

        ctx["export_manifest"] = res.get("manifest")
        ctx["export_manifest_path"] = res.get("manifest_path")
        ctx["residual_flow_path"] = flow_path
        return True, "直取完成：完成集合={} 交付集合={}".format(
            res.get("completed_cases_count", 0),
            res.get("delivered_cases_count", 0))

    def _simple_report_failed_steps(self, since_wall):
        """读本次运行报告里的失败步骤；报告不是本次的（mtime 过旧）返回 (None, 诊断)。"""
        try:
            if not os.path.isfile(LAST_RUN_REPORT_FILE):
                return None, "运行报告不存在"
            if os.path.getmtime(LAST_RUN_REPORT_FILE) < float(since_wall) - 5.0:
                return None, "运行报告 mtime 早于本次启动，非本次产物"
            report, error = load_json_file(LAST_RUN_REPORT_FILE)
        except OSError as exc:
            return None, str(exc)
        if error or not isinstance(report, dict):
            return None, error or "运行报告格式不正确"
        failed = []
        for item in report.get("stepResults") or []:
            if isinstance(item, dict) and str(item.get("status", "")).lower() == "failed":
                failed.append("{} {}".format(
                    str(item.get("stepId") or "?").strip(),
                    str(item.get("stepName") or "").strip()).strip())
        summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
        if not failed and int(summary.get("failedCount", 0) or 0) > 0:
            failed.append("failedCount={}".format(summary.get("failedCount")))
        return failed, ""

    def _simple_eval_section_result(self, key, ctx, exit_code, since_wall):
        """段间放行判定：进程退出码 + 运行报告失败步骤 + 完成门（fail-closed）。"""
        if exit_code is None:
            return False, "{} 环节未启动子进程（启动被拒绝或提前返回），判定失败".format(key)
        if exit_code != 0:
            return False, "{} 环节进程退出码 {}，判定失败".format(key, exit_code)
        failed, report_error = self._simple_report_failed_steps(since_wall)
        if report_error:
            self._simple_gate_log(
                "段间门：无法核对运行报告失败步骤（{}），仅凭退出码/完成门判定".format(report_error),
                "warning")
        if failed:
            return False, "{} 环节运行报告含失败步骤：{}".format(key, "；".join(failed))
        return self._simple_gate_wait_section(key, ctx)

    def _simple_wait_for_next(self, idx, total, title, timeout=14400.0,
                              section_key=None, gate_ctx=None):
        """等待当前环节/多塔队列完成，然后调度下一个环节（后台线程）。

        多塔串行队列需等待队列整体完成（_mast_queue_active 置 False），而非单个塔退出，
        否则 Simple 队列会在第一塔结束时提前推进下一个环节，与后续塔并发运行。
        等待期间周期性回写"已等待时长"，避免长时间无提示被误判为卡死；
        timeout 用于兜底（默认 4 小时），超时则中止排队并明确提示。

        退出后依次做段间判定（P0-1/P0-2，全部 fail-closed）：
          1) 子进程退出码非 0 → 中止排队；
          2) 本次运行报告含 failed 步骤 → 中止排队；
          3) cfd/comprehensive 环节跑完成门（mup_completion），门不过 → 中止排队。
        只有全部通过才调度下一环节——不再"点完发送就当完成"。
        """
        deadline = time.time() + max(1.0, float(timeout))
        started = time.time()
        last_hint = 0.0
        timed_out = False
        last_proc = None
        try:
            while True:
                queue_active = bool(getattr(self, "_mast_queue_active", False))
                proc = self.process
                if proc is not None:
                    last_proc = proc
                proc_running = bool(proc) and proc.poll() is None
                if not queue_active and not proc_running:
                    break
                if time.time() > deadline:
                    timed_out = True
                    break
                elapsed = time.time() - started
                if elapsed - last_hint >= 30.0:
                    last_hint = elapsed
                    self._post_ui(
                        lambda e=int(elapsed // 60), i=idx, n=total, t=title: self._simple_set_status(
                            "⏳ {}/{} {} 运行中，已等待 {} 分钟".format(i, n, t, e),
                            "running",
                        )
                    )
                time.sleep(0.5)
        except Exception:
            pass
        time.sleep(0.5)
        # 用户已请求停止：队列已清空，不再做判定/推进（避免把"停止"报成"失败"）
        if self._simple_gate_cancelled() or not getattr(self, "_simple_run_queue", None):
            return
        if timed_out:
            self._mast_queue_stop = True
            self._post_ui(
                lambda t=title: self._simple_abort_queue("等待 {} 超时，已停止排队".format(t))
            )
            return
        exit_code = last_proc.returncode if last_proc is not None else None
        try:
            ok, reason = self._simple_eval_section_result(
                section_key or "", gate_ctx, exit_code,
                float((gate_ctx or {}).get("launch_wall") or started))
        except _SimpleGateCancelled:
            return
        except Exception as exc:  # noqa: BLE001 —— 门自身异常一律不放行
            self._post_ui(
                lambda t=title, e=exc: self._simple_abort_queue(
                    "{} 段间判定异常，已停止排队：{}".format(t, e))
            )
            return
        if not ok:
            reason_full = "{} 未完成，已停止后续环节：{}".format(title, reason)
            self._simple_gate_log("❌ " + reason_full, "error")
            self._post_ui(
                lambda r=reason_full: self._simple_abort_queue(r)
            )
            return
        if section_key in self._GATE_SECTIONS:
            self._simple_gate_log("✅ {} 段间完成门通过".format(title), "success")
        self.root.after(0, self._simple_run_next)

    def _simple_abort_queue(self, reason=None):
        """中止 Simple 排队：清空待跑队列、恢复按钮并提示原因。"""
        self._simple_gate_cancel = True
        self._simple_run_queue = []
        self._simple_run_index = 0
        self._simple_started_at = None
        self._simple_last_completed = None
        self.btn_simple_run.config(state=tk.NORMAL)
        self.btn_simple_stop.config(state=tk.DISABLED)
        if reason:
            self._simple_set_status("⚠ {}".format(reason), "error")
            self._append_log("Simple 排队已中止：{}".format(reason), tag="warning")
        else:
            self._simple_set_status("已中止排队：输入就绪预检未通过", "warning")


    # ── MUP 连接配置（数据库 / Vault / HPC 一处切换）─────────────────
    def _simple_busy(self):
        """是否有任何写库/计算批次在跑：运行中禁止切连接配置。"""
        if getattr(self, "_simple_run_queue", None):
            return True
        if getattr(self, "_mast_queue_active", False):
            return True
        proc = getattr(self, "process", None)
        try:
            return bool(proc) and proc.poll() is None
        except Exception:  # noqa: BLE001
            return bool(proc)

    def _simple_update_profile_label(self):
        """工具条右侧的连接配置摘要（只读；读不到就显示未配置）。"""
        try:
            import mup_profiles as _mup_profiles
            profile = _mup_profiles.active_profile()
        except Exception:  # noqa: BLE001
            try:
                self.mup_profile_var.set("连接：未配置")
                self.mup_profile_label.configure(fg=self.theme["danger"])
            except Exception:  # noqa: BLE001
                pass
            return
        db = profile.get("db") or {}
        name = str(profile.get("name") or "?")
        db_name = str(db.get("database") or "?")
        supported = bool(db.get("supported", True))
        text = "连接：{} · {}".format(name, db_name)
        if len(text) > 40:
            text = text[:39] + "…"
        try:
            self.mup_profile_var.set(("⚠ " if not supported else "") + text)
            self.mup_profile_label.configure(
                fg=self.theme["warning_text"] if not supported else self.theme["muted"])
        except Exception:  # noqa: BLE001
            pass

    def open_independent_tools(self):
        """打开独立工具窗（气象/地形/机型录入 + 活站点综合结果导出）。

        单例：重复点击只把已有窗口提到前面；窗口关闭后再次点击可重建。
        工具窗自己读当前连接配置，切换配置后点它的「刷新配置」即可。
        """
        existing = getattr(self, "_independent_tools_window", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    existing.focus_force()
                    return
            except Exception:  # noqa: BLE001
                pass
        try:
            import wt_independent_tools
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("独立工具窗", "模块不可用：{}".format(exc))
            return
        try:
            window = tk.Toplevel(self.root)
            wt_independent_tools.IndependentToolsApp(window)
            self._independent_tools_window = window
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("独立工具窗", "打开失败：{}".format(exc))

    def open_mup_profile_dialog(self):
        try:
            from wt_mup_profile_dialog import open_dialog
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("连接配置", "对话框模块不可用：{}".format(exc))
            return
        open_dialog(
            self.root,
            on_applied=self._on_mup_profile_applied,
            can_apply=lambda: not self._simple_busy(),
            theme=self.theme,
        )

    def _on_mup_profile_applied(self, info):
        self._simple_update_profile_label()
        info = info or {}
        name = str(info.get("name") or "")
        database = str((info.get("db") or {}).get("database") or "")
        warning = str(info.get("warning") or "").strip()
        message = "已切换连接配置：{}（库：{}）".format(name, database)
        if warning:
            message += "；" + warning
        self._simple_set_status_safe(message, "warning" if warning else "success")
        self._append_log(message, tag="warning" if warning else "system")
        # 配置切换后目标库/vault 候选必须跟着换：主库名、副本库列表、生产 vault
        # 都可能随连接配置变化，只在窗口启动时刷一次会把旧候选挂在新配置上。
        try:
            self._wizard_refresh_db_list_async(force=True)
            self._wizard_refresh_vault_candidates()
        except Exception:  # noqa: BLE001 —— 候选刷新失败不阻断已切换的配置
            pass
        self._warn_if_vault_unreachable()

    def show_startup_profile_note(self, result):
        """main() 启动加载配置后的提示：不弹窗，只进状态栏与日志。"""
        if not isinstance(result, dict):
            return
        error = str(result.get("error") or "").strip()
        if error:
            self._simple_set_status_safe("⚠ 连接配置未加载：{}".format(error), "warning")
            self._append_log(
                "连接配置未加载：{}（沿用环境变量/默认值）".format(error), tag="warning")
            return
        name = str(result.get("name") or "")
        database = str((result.get("db") or {}).get("database") or "")
        note = str(result.get("note") or "").strip()
        text = "连接配置：{}（库：{}）".format(name, database)
        if note:
            text = note + "；" + text
        self._simple_set_status_safe(text, "warning" if note else "success")
        self._append_log(text, tag="warning" if note else "system")
        warning = str(result.get("warning") or "").strip()
        if warning:
            self._append_log("连接配置提示：" + warning, tag="warning")
        self._warn_if_vault_unreachable()

    def _warn_if_vault_unreachable(self):
        """Vault 本机不可达且未勾库面门时，明确提示（否则文件面像卡死）。"""
        try:
            if self.simple_gate_db_var.get():
                return
            import mup_paths
            if mup_paths.vault_root():
                return
        except Exception:  # noqa: BLE001
            return
        self._append_log(
            "当前 Vault 本机不可达；内网请在「快捷运行」勾选「内网：库面完成门」，"
            "否则 CFD/综合段间门会一直等不到文件产物。", tag="warning")

    # ── 进度卡轮询（只读；异常只影响展示）───────────────────────────
    def _poll_compute_progress(self):
        try:
            self._update_compute_progress()
        except Exception:  # noqa: BLE001 —— 展示面不卡业务
            pass
        try:
            self.root.after(1000, self._poll_compute_progress)
        except Exception:  # noqa: BLE001
            pass

    def _gate_matches_current_run(self, gate, started_at=None):
        """只展示「本次运行」的门状态，避免把上一次运行的 passed/failed 当当前。

        ``started_at`` 缺省取 Simple 队列的启动时刻；向导运行传自己的
        ``_wizard_started_at``——两套流程共用同一份 gate_state 文件。
        """
        started = started_at if started_at is not None else \
            getattr(self, "_simple_started_at", None)
        if not started:
            return False
        stamp = str(gate.get("startedAt") or gate.get("updatedAt") or "").strip()
        if not stamp:
            return False
        try:
            from datetime import datetime as _dt
            return _dt.fromisoformat(stamp).timestamp() >= float(started) - 5.0
        except Exception:  # noqa: BLE001
            return False

    def _wizard_update_compute_card(self, final=False):
        """向导运行中的「计算状态」卡：只读 wt_gate_state / wt_run_status。

        ``final`` = 链刚结束，按本次运行的门状态定格一次（否则收尾后卡会退回「就绪」）。
        """
        card = getattr(self, "wizard_compute_card", None)
        if card is None:
            return
        running = bool(getattr(self, "_wizard_running", False))
        gate = None
        activity = ""
        if running or final:
            try:
                import wt_gate_state
                snapshot = wt_gate_state.load()
                if (isinstance(snapshot, dict) and snapshot.get("available")
                        and self._gate_matches_current_run(
                            snapshot, getattr(self, "_wizard_started_at", None))):
                    gate = snapshot
            except Exception:  # noqa: BLE001
                gate = None
            if gate is None:
                try:
                    import wt_run_status
                    status = wt_run_status.load_status()
                    if isinstance(status, dict):
                        activity = str(status.get("activity") or "").strip()
                except Exception:  # noqa: BLE001
                    activity = ""
        from wt_progress_card import build_compute_view
        view = build_compute_view(gate, running=running, fallback_title="全链构建")
        if gate is None and running and activity:
            # 没有门状态时，用运行状态的活动文案补一句「现在在做什么」；
            # 这只是说明，不参与任何判据。
            view["detail"] = activity
        card.update_view(view)

    def _update_compute_progress(self):
        # 向导运行期间：Simple 卡与向导卡各看各的，绝不互相喂队列状态
        # （向导链不在 _simple_run_queue 里，混用会显示成 0/0）。
        if getattr(self, "_wizard_running", False):
            self._wizard_update_compute_card()
        card = getattr(self, "compute_progress_card", None)
        if card is None:
            return
        if getattr(self, "_wizard_running", False):
            # Simple 卡保留上一批结果（不闪回 0）；向导卡已在上方刷新。
            return
        queue = list(getattr(self, "_simple_run_queue", None) or [])
        running = bool(queue)
        index = int(getattr(self, "_simple_run_index", 0) or 0)
        total = len(queue)
        # 队列刚跑完：保留一次「全部环节完成 100%」，下一批启动时清空。
        if not running and int(getattr(self, "_simple_last_completed", 0) or 0) > 0:
            total = int(self._simple_last_completed)
            index = total
        title = ""
        if running and 1 <= index <= total:
            key = queue[index - 1]
            title = next(
                (str(section.get("title") or key) for section in self.SIMPLE_SECTIONS
                 if section.get("key") == key), str(key))
        gate = None
        if running:
            try:
                import wt_gate_state
                snapshot = wt_gate_state.load()
                if (isinstance(snapshot, dict) and snapshot.get("available")
                        and self._gate_matches_current_run(snapshot)):
                    gate = snapshot
            except Exception:  # noqa: BLE001
                gate = None
        elapsed = None
        if running and getattr(self, "_simple_started_at", None):
            elapsed = time.time() - self._simple_started_at
        from wt_progress_card import build_progress_view
        card.update_view(build_progress_view(
            section_total=total, section_index=index, section_title=title,
            running=running, elapsed_seconds=elapsed, gate=gate))


    def _simple_import_flow(self, section_key):
        """为某个环节导入流程链路文件（JSON）。"""
        path = filedialog.askopenfilename(
            title="导入流程链路文件 - {}".format(section_key),
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        info = self.simple_section_vars.get(section_key, {})
        if info:
            info["path"] = path
        self._simple_update_path_label(section_key)
        self._simple_save_state()

    def _simple_import_excel(self, section_key):
        """为某个环节导入 Excel 流程定义，自动转换为流程文件并设为默认。"""
        path = filedialog.askopenfilename(
            title="导入流程 Excel - {}".format(section_key),
            filetypes=[("Excel 文件", "*.xlsx"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            flow_payload = load_flow_payload_from_excel(path)
            if not flow_payload:
                messagebox.showwarning("导入失败", "Excel 文件未能解析为有效的流程定义。")
                return
            target_dir = os.path.join(BASE_DIR, "flow_packages")
            os.makedirs(target_dir, exist_ok=True)
            base_name = "simple_{}_{}.json".format(
                section_key, datetime.now().strftime("%Y%m%d_%H%M%S")
            )
            target_path = os.path.join(target_dir, base_name)
            with open(target_path, "w", encoding="utf-8") as f:
                json.dump(flow_payload, f, ensure_ascii=False, indent=2)
            info = self.simple_section_vars.get(section_key, {})
            if info:
                info["path"] = target_path
            self._simple_update_path_label(section_key)
            self._simple_save_state()
            messagebox.showinfo("导入完成", "已将 Excel 转换为流程文件并设为默认:\n{}".format(target_path))
        except Exception as exc:
            messagebox.showerror("导入失败", "导入 Excel 时出错:\n{}".format(exc))

    def _simple_export_flow(self, section_key):
        """导出某个环节的默认流程文件。"""
        flow_path = self.simple_section_vars.get(section_key, {}).get("path", "")
        if not flow_path:
            messagebox.showinfo("提示", "该环节尚未设置默认流程，无法导出。")
            return
        out_path = filedialog.asksaveasfilename(
            title="导出流程 - {}".format(section_key),
            initialfile=os.path.basename(flow_path),
            defaultextension=".json",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
        )
        if not out_path:
            return
        try:
            shutil.copy2(flow_path, out_path)
            messagebox.showinfo("导出完成", "已导出到:\n{}".format(out_path))
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))

    def _simple_edit_flow(self, section_key):
        flow_path = self.simple_section_vars.get(section_key, {}).get("path", "")
        if not flow_path or not os.path.isfile(flow_path):
            messagebox.showinfo("提示", "该环节尚未设置可用的流程文件，请先导入流程或 Excel。")
            return
        self.flow_definition_path_var.set(flow_path)
        try:
            self._save_launcher_state()
        except Exception:
            pass
        self.open_flow_editor()

    def _simple_clear_flow(self, section_key):
        info = self.simple_section_vars.get(section_key, {})
        path = info.get("path", "")
        if not path:
            self._simple_set_status("该环节尚未配置流程", "idle")
            return
        sec = next(s for s in self.SIMPLE_SECTIONS if s["key"] == section_key)
        if not messagebox.askyesno(
            "清空配置",
            "确定清空 {} 的默认流程配置吗？".format(sec["title"]),
        ):
            return
        info["path"] = ""
        self.simple_mode_flows.pop(section_key, None)
        self._simple_update_path_label(section_key)
        self._simple_save_state()
        self._simple_set_status("已清空 {} 的流程配置".format(sec["title"]), "idle")

    def _simple_relayout_cards(self, parent, event_width=None):
        if not hasattr(self, "_simple_cards") or not self._simple_cards:
            return
        try:
            width = event_width or parent.winfo_width()
        except Exception:
            width = 0
        if width <= 720:
            cols = 1
        elif width <= 1360:
            cols = 2
        else:
            cols = 3
        if cols == getattr(self, "_simple_grid_columns", 0) and getattr(self, "_simple_grid_laid_out", False):
            return
        for child in parent.winfo_children():
            child.grid_forget()
        for idx, (sec, card) in enumerate(self._simple_cards):
            row, col = divmod(idx, cols)
            card.grid(row=row, column=col, sticky="nsew", padx=8, pady=8)
        for col in range(cols):
            parent.columnconfigure(col, weight=1, uniform="simple_cards")
        row_count = (len(self._simple_cards) + cols - 1) // cols
        for row in range(row_count):
            parent.rowconfigure(row, weight=1)
        self._simple_grid_columns = cols
        self._simple_grid_laid_out = True


    def _configure_styles(self):
        wt_theme.get_theme_manager().init_theme(self.root, "flatly")

    def _create_secondary_button(self, parent, text, command):
        return wt_theme.create_flat_button(
            parent,
            text=text,
            command=command,
            tone="secondary",
            padx=12,
            pady=6,
            font=("Microsoft YaHei UI", 9),
        )

    def _build_tool_section(self, parent, title, buttons):
        frame = tk.LabelFrame(
            parent,
            text="  {}  ".format(title),
            padx=8,
            pady=8,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            bd=1,
            relief=tk.SOLID,
            font=("Microsoft YaHei UI", 9, "bold"),
            highlightthickness=0,
        )
        frame.pack(fill=tk.X, pady=(8, 0))
        frame.columnconfigure(0, weight=1)
        frame.columnconfigure(1, weight=1)
        total_btns = len(buttons)
        for idx, item in enumerate(buttons):
            text = item[0]
            handler = item[1]
            is_hot = item[2] if len(item) > 2 else False
            if is_hot:
                btn = wt_theme.create_flat_button(
                    frame,
                    text="★ " + text,
                    command=handler,
                    tone="secondary",
                    padx=10,
                    pady=5,
                    font=("Microsoft YaHei UI", 9, "bold"),
                )
                btn.configure(
                    bg=self.theme.get("primary_soft", "#dbeafe"),
                    fg=self.theme.get("primary_text", "#1e40af"),
                    activebackground=self.theme.get("primary", "#2563eb"),
                    activeforeground="#ffffff",
                )
            else:
                btn = self._create_secondary_button(frame, text, handler)
            if idx == total_btns - 1 and total_btns % 2 == 1:
                btn.grid(row=idx // 2, column=0, columnspan=2, sticky="ew", padx=2, pady=2)
            else:
                r = idx // 2
                c = idx % 2
                btn.grid(row=r, column=c, sticky="ew", padx=2, pady=2)
        return frame

    def _apply_lan_service_status_ui(self, q_open, m_open):
        """更新内网服务状态徽标文本与样式。"""
        if hasattr(self, "lan_status_badge_queue") and self.lan_status_badge_queue is not None:
            try:
                if q_open:
                    self.lan_status_badge_queue.config(
                        text="队列: ● 8768 运行中",
                        bg=self.theme.get("success_soft", "#d1fae5"),
                        fg=self.theme.get("success_text", "#065f46"),
                    )
                else:
                    self.lan_status_badge_queue.config(
                        text="队列: ○ 未启动",
                        bg=self.theme.get("toolbar", "#f1f5f9"),
                        fg=self.theme.get("muted", "#64748b"),
                    )
            except Exception:
                pass
        if hasattr(self, "lan_status_badge_monitor") and self.lan_status_badge_monitor is not None:
            try:
                if m_open:
                    self.lan_status_badge_monitor.config(
                        text="监控: ● 8767 运行中",
                        bg=self.theme.get("success_soft", "#d1fae5"),
                        fg=self.theme.get("success_text", "#065f46"),
                    )
                else:
                    self.lan_status_badge_monitor.config(
                        text="监控: ○ 未启动",
                        bg=self.theme.get("toolbar", "#f1f5f9"),
                        fg=self.theme.get("muted", "#64748b"),
                    )
            except Exception:
                pass

    def _refresh_lan_service_status(self, async_probe=True):
        """探测本地内网队列 (8768) 与监控服务 (8767) 端口状态并更新指示徽标。"""
        def _do_probe():
            try:
                import wt_queue_selfcheck
                q_open = wt_queue_selfcheck.port_open("127.0.0.1", 8768, timeout=0.15)
                m_open = wt_queue_selfcheck.port_open("127.0.0.1", 8767, timeout=0.15)
            except Exception:
                q_open, m_open = False, False
            return q_open, m_open

        if not async_probe:
            q_open, m_open = _do_probe()
            self._apply_lan_service_status_ui(q_open, m_open)
            return None

        def _worker():
            q_open, m_open = _do_probe()
            if hasattr(self, "output_queue") and self.output_queue is not None:
                self.output_queue.put(("lan_status", (q_open, m_open)))
            try:
                self.root.after(0, lambda: self._apply_lan_service_status_ui(q_open, m_open))
            except Exception:
                try:
                    self._apply_lan_service_status_ui(q_open, m_open)
                except Exception:
                    pass

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return t

    def _build_lan_service_control_card(self, parent):
        """构建内网协同与运维服务控制卡片（状态实时透视 + 聚合启停 + 减法收纳）。"""
        card = tk.LabelFrame(
            parent,
            text="  🌐 内网协同与服务运维  ",
            padx=10,
            pady=10,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            bd=1,
            relief=tk.SOLID,
            font=("Microsoft YaHei UI", 9, "bold"),
            highlightthickness=0,
        )
        card.pack(fill=tk.X, pady=(8, 0))

        # ── 1. 顶部状态胶囊与刷新栏 ──
        status_row = tk.Frame(card, bg=self.theme["card"])
        status_row.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            status_row,
            text="服务状态：",
            bg=self.theme["card"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)

        self.lan_status_badge_queue = wt_theme.create_badge(
            status_row, "队列: 检测中...", tone="muted"
        )
        self.lan_status_badge_queue.pack(side=tk.LEFT, padx=(0, 6))

        self.lan_status_badge_monitor = wt_theme.create_badge(
            status_row, "监控: 检测中...", tone="muted"
        )
        self.lan_status_badge_monitor.pack(side=tk.LEFT, padx=(0, 8))

        wt_theme.create_flat_button(
            status_row,
            "🔄 刷新",
            self._refresh_lan_service_status,
            tone="secondary",
            font=("Microsoft YaHei UI", 8),
            padx=8,
            pady=2,
        ).pack(side=tk.RIGHT)

        # ── 2. 主控按钮栏 ──
        action_row = tk.Frame(card, bg=self.theme["card"])
        action_row.pack(fill=tk.X, pady=(0, 6))

        btn_start_all = wt_theme.create_flat_button(
            action_row,
            "🚀 一键启动内网服务",
            self.start_all_lan_services,
            tone="primary",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=10,
            pady=5,
        )
        btn_start_all.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))

        btn_stop_all = wt_theme.create_flat_button(
            action_row,
            "⏹️ 一键停止内网服务",
            self.stop_all_lan_services,
            tone="secondary",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=10,
            pady=5,
        )
        btn_stop_all.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 0))

        # ── 3. 诊断与运维快捷动作胶囊 ──
        diag_row = tk.Frame(card, bg=self.theme["card"])
        diag_row.pack(fill=tk.X, pady=(0, 4))

        wt_theme.create_flat_button(
            diag_row,
            "🩺 连通性自检",
            self.open_lan_connection_diag,
            tone="secondary",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 3))

        wt_theme.create_flat_button(
            diag_row,
            "📊 任务与监控看板",
            self.open_task_queue,
            tone="secondary",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(3, 3))

        wt_theme.create_flat_button(
            diag_row,
            "🛠️ 会话修复",
            self.run_server_session_repair,
            tone="secondary",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(3, 0))

        # ── 4. 高级/独立服务控制（折叠区） ──
        adv_header = tk.Frame(card, bg=self.theme["card"])
        adv_header.pack(fill=tk.X, pady=(4, 0))

        self._lan_adv_frame = tk.Frame(card, bg=self.theme["card"])

        def _toggle_adv():
            if self._lan_adv_frame.winfo_viewable():
                self._lan_adv_frame.pack_forget()
                self._lan_adv_btn.config(text="▼ 独立服务控制")
            else:
                self._lan_adv_frame.pack(fill=tk.X, pady=(6, 0))
                self._lan_adv_btn.config(text="▲ 收起独立控制")

        self._lan_adv_btn = wt_theme.create_flat_button(
            adv_header,
            "▼ 独立服务控制",
            _toggle_adv,
            tone="secondary",
            font=("Microsoft YaHei UI", 8),
            padx=6,
            pady=2,
        )
        self._lan_adv_btn.pack(side=tk.LEFT)

        wt_theme.create_flat_button(
            self._lan_adv_frame,
            "启动监控(8767)",
            self.start_server_monitor_service,
            tone="secondary",
            font=("Microsoft YaHei UI", 8),
            padx=6,
            pady=3,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 2))

        wt_theme.create_flat_button(
            self._lan_adv_frame,
            "启动队列(8768)",
            self.start_task_queue_service,
            tone="secondary",
            font=("Microsoft YaHei UI", 8),
            padx=6,
            pady=3,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(2, 2))

        wt_theme.create_flat_button(
            self._lan_adv_frame,
            "停止队列",
            self.stop_task_queue_service,
            tone="secondary",
            font=("Microsoft YaHei UI", 8),
            padx=6,
            pady=3,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(2, 0))

        # 界面初始化后轻量延迟探查一次服务状态
        self.root.after(400, self._refresh_lan_service_status)
        return card

    def open_text_data_tools(self):
        """打开文本与数据处理工作台（TXT 合并 / CSV 转换 / 文本清洗）。"""
        script_path = os.path.join(BASE_DIR, "text_tools.py")
        if not os.path.exists(script_path):
            messagebox.showerror("启动失败", f"未找到文本处理工具脚本：\n{script_path}", parent=self.root)
            return
        try:
            subprocess.Popen(
                [sys.executable, script_path],
                cwd=BASE_DIR,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._append_log("已启动文本与数据处理工作台。", tag="system")
            self.status_var.set("状态：文本与数据处理工作台已启动")
            self.current_step_var.set("当前步骤：可进行 TXT 合并、CSV 转换及文本批量清洗")
        except Exception as exc:
            messagebox.showerror("启动失败", f"启动文本处理工具失败：\n{exc}", parent=self.root)
            self._append_log(f"启动文本处理工具失败：{exc}", tag="error")

    def _build_left_panel(self, parent):
        outer = tk.Frame(parent, bg=self.theme["card"])
        outer.pack(fill=tk.BOTH, expand=True)

        # ── 顶层常驻启停控制区 (Pinned Top Bar) ──
        pinned_top = tk.Frame(outer, bg=self.theme["card"], padx=10, pady=8)
        pinned_top.pack(fill=tk.X, side=tk.TOP)

        action_frame = tk.Frame(pinned_top, bg=self.theme["card"])
        action_frame.pack(fill=tk.X)

        self.start_button = tk.Button(
            action_frame,
            text="▶ 启动自动化流程",
            command=self.start_automation,
            bg=self.theme["primary"],
            fg="white",
            activebackground=self.theme["primary_active"],
            activeforeground="white",
            relief=tk.FLAT,
            bd=0,
            font=("Microsoft YaHei UI", 11, "bold"),
            cursor="hand2",
            pady=8,
        )
        self.start_button.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.stop_button = tk.Button(
            action_frame,
            text="■ 停止当前流程",
            command=self.stop_automation,
            state=tk.DISABLED,
            bg=self.theme["danger"],
            fg="white",
            activebackground=self.theme["danger_active"],
            activeforeground="white",
            relief=tk.FLAT,
            bd=0,
            font=("Microsoft YaHei UI", 10, "bold"),
            cursor="hand2",
            pady=8,
            padx=14,
        )
        self.stop_button.pack(side=tk.RIGHT, fill=tk.X, padx=(0, 0))

        status_strip = tk.Frame(
            pinned_top,
            bg=self.theme.get("panel_soft", "#f8fafc"),
            padx=8,
            pady=4,
            highlightthickness=1,
            highlightbackground=self.theme["border"],
        )
        status_strip.pack(fill=tk.X, pady=(6, 0))
        tk.Label(
            status_strip,
            text="状态:",
            font=("Microsoft YaHei UI", 8, "bold"),
            bg=status_strip["bg"],
            fg=self.theme["muted"],
        ).pack(side=tk.LEFT)
        tk.Label(
            status_strip,
            textvariable=self.status_var,
            font=("Microsoft YaHei UI", 8),
            bg=status_strip["bg"],
            fg=self.theme["text"],
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 0))

        # ── 3-Tab 现代化功能分页 (Notebook) ──
        notebook = ttk.Notebook(outer)
        notebook.pack(fill=tk.BOTH, expand=True, padx=4, pady=(4, 4))

        def _make_tab_page():
            page_frame = tk.Frame(notebook, bg=self.theme["card"])
            canvas = tk.Canvas(page_frame, highlightthickness=0, borderwidth=0, bg=self.theme["card"])
            canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            scrollbar = wt_theme.create_modern_scrollbar(
                page_frame,
                orient=tk.VERTICAL,
                command=canvas.yview,
            )
            scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
            canvas.configure(yscrollcommand=scrollbar.set)

            content_frame = tk.Frame(canvas, bg=self.theme["card"], padx=8, pady=6)
            canvas_window = canvas.create_window((0, 0), window=content_frame, anchor="nw")

            sr_scheduled = [False]

            def _apply_scrollregion():
                sr_scheduled[0] = False
                try:
                    canvas.configure(scrollregion=canvas.bbox("all"))
                except Exception:
                    pass

            def _update_canvas_window_width():
                new_w = canvas.winfo_width()
                if new_w > 0 and new_w != getattr(canvas, "_last_width", -1):
                    canvas._last_width = new_w
                    canvas.itemconfig(canvas_window, width=new_w)

            def on_content_configure(_event=None):
                if not sr_scheduled[0]:
                    sr_scheduled[0] = True
                    canvas.after_idle(_apply_scrollregion)
                _update_canvas_window_width()

            def on_canvas_configure(_event=None):
                _update_canvas_window_width()

            content_frame.bind("<Configure>", on_content_configure)
            canvas.bind("<Configure>", on_canvas_configure)

            _WHEEL_ROUTER.register(canvas)
            _WHEEL_ROUTER.bind_root(self.root)
            return page_frame, content_frame

        # ==========================================
        # Tab 1: 🚀 步骤编排与测试
        # ==========================================
        tab1_page, tab1_content = _make_tab_page()
        notebook.add(tab1_page, text=" 🚀 步骤编排与测试 ")

        # 1. 链路定义文件
        flow_file_frame = tk.LabelFrame(
            tab1_content,
            text="  链路定义文件  ",
            padx=10,
            pady=8,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            font=("Microsoft YaHei UI", 9, "bold"),
            bd=1,
            relief=tk.GROOVE,
        )
        flow_file_frame.pack(fill=tk.X, pady=(2, 0))

        tk.Label(
            flow_file_frame,
            textvariable=self.flow_definition_path_var,
            justify=tk.LEFT,
            anchor="w",
            wraplength=340,
            bg=self.theme["card"],
            fg=self.theme["muted"],
        ).pack(fill=tk.X, anchor="w")

        flow_btn_row = tk.Frame(flow_file_frame, bg=self.theme["card"])
        flow_btn_row.pack(fill=tk.X, pady=(6, 0))
        tk.Button(
            flow_btn_row,
            text="📂 加载链路文件",
            command=self.select_flow_definition_file,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=12,
            pady=4,
        ).pack(side=tk.LEFT)
        tk.Button(
            flow_btn_row,
            text="🔄 刷新步骤",
            command=self._refresh_flow_steps,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=12,
            pady=4,
        ).pack(side=tk.RIGHT)

        # 2. 步骤列表与编排
        test_frame = tk.LabelFrame(
            tab1_content,
            text="  步骤列表与执行  ",
            padx=10,
            pady=8,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            font=("Microsoft YaHei UI", 9, "bold"),
            bd=1,
            relief=tk.GROOVE,
        )
        test_frame.pack(fill=tk.X, pady=(8, 0))

        step_toolbar = tk.Frame(test_frame, bg=self.theme["card"])
        step_toolbar.pack(fill=tk.X, pady=(2, 0))
        tk.Button(
            step_toolbar,
            text="全选",
            command=lambda: self._set_all_step_checks(True),
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT)
        tk.Button(
            step_toolbar,
            text="全不选",
            command=lambda: self._set_all_step_checks(False),
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=(4, 0))
        tk.Button(
            step_toolbar,
            text="🔀 反选",
            command=self._invert_step_checks,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=(4, 0))
        tk.Button(
            step_toolbar,
            text="❌ 仅选失败",
            command=self._select_failed_step_checks,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=(4, 0))
        tk.Button(
            step_toolbar,
            text="↑ 上移",
            command=lambda: self._move_selected_steps(-1),
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=(4, 0))
        tk.Button(
            step_toolbar,
            text="↓ 下移",
            command=lambda: self._move_selected_steps(1),
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=(4, 0))
        tk.Button(
            step_toolbar,
            text="📐 范围选择",
            command=self.open_step_range_selector_dialog,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=4,
        ).pack(side=tk.LEFT, padx=(4, 0))

        tk.Label(
            step_toolbar,
            textvariable=self.step_selection_count_var,
            bg=self.theme["card"],
            fg=self.theme.get("primary_text", "#1e40af"),
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.RIGHT, padx=(4, 0))

        # 步骤过滤与仅看已选工具条
        step_filter_bar = tk.Frame(test_frame, bg=self.theme["card"])
        step_filter_bar.pack(fill=tk.X, pady=(6, 0))
        tk.Label(
            step_filter_bar,
            text="🔍 查找:",
            bg=self.theme["card"],
            fg=self.theme.get("muted", "#6b7280"),
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.LEFT)
        step_filter_entry = tk.Entry(
            step_filter_bar,
            textvariable=self.step_filter_var,
            font=("Microsoft YaHei UI", 8),
            bg="#ffffff",
            relief=tk.SOLID,
            bd=1,
            width=16,
        )
        step_filter_entry.pack(side=tk.LEFT, padx=(4, 4))
        self.step_filter_var.trace_add("write", lambda *_: self._render_flow_step_list())
        tk.Button(
            step_filter_bar,
            text="✕",
            command=lambda: self.step_filter_var.set(""),
            bg=self.theme["secondary"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
            padx=4,
            pady=1,
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Checkbutton(
            step_filter_bar,
            text="仅看已选",
            variable=self.step_only_selected_var,
            command=self._render_flow_step_list,
            bg=self.theme["card"],
            activebackground=self.theme["card"],
            font=("Microsoft YaHei UI", 8),
            cursor="hand2",
        ).pack(side=tk.LEFT)

        steps_box = tk.Frame(test_frame, bg=self.theme["card"])
        steps_box.pack(fill=tk.X, pady=(8, 0))
        self.steps_canvas = tk.Canvas(
            steps_box,
            height=310,
            highlightthickness=1,
            highlightbackground=self.theme["border"],
            borderwidth=0,
            bg="#fbfdff",
        )
        self.steps_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.steps_scrollbar = tk.Scrollbar(
            steps_box,
            orient=tk.VERTICAL,
            command=self.steps_canvas.yview,
            relief=tk.FLAT,
            width=16,
            bg=self.theme["secondary"],
            activebackground=self.theme["primary_soft"],
            troughcolor=self.theme.get("toolbar", self.theme["bg"]),
            highlightthickness=0,
            bd=0,
        )
        self.steps_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.steps_canvas.configure(yscrollcommand=self._on_steps_canvas_scroll)

        self.steps_inner = tk.Frame(self.steps_canvas, bg="#fbfdff")
        self.steps_canvas_window = self.steps_canvas.create_window((0, 0), window=self.steps_inner, anchor="nw")

        _steps_sr_scheduled = [False]

        def on_steps_inner_configure(_event=None):
            # after_idle 语义（Tk doc/after.n）：回调在事件队列排空、
            # 无事件可处理时执行一次。Configure 风暴期间不执行，风暴
            # 结束才跑一次 —— 效果即合帧：风暴 N 次触发只做 1 次
            # bbox("all") 全量重算（每帧调用会造成 resize 迟滞）
            if _steps_sr_scheduled[0]:
                return
            _steps_sr_scheduled[0] = True
            def _apply():
                _steps_sr_scheduled[0] = False
                try:
                    self.steps_canvas.configure(scrollregion=self.steps_canvas.bbox("all"))
                except Exception:
                    pass
            self.steps_canvas.after_idle(_apply)

        def on_steps_canvas_configure(_event=None):
            new_w = self.steps_canvas.winfo_width()
            if new_w > 0 and new_w != getattr(self.steps_canvas, "_last_width", -1):
                self.steps_canvas._last_width = new_w
                self.steps_canvas.itemconfig(self.steps_canvas_window, width=new_w)

        _WHEEL_ROUTER.register(self.steps_canvas)
        _WHEEL_ROUTER.bind_root(self.root)

        self.steps_inner.bind("<Configure>", on_steps_inner_configure)
        self.steps_canvas.bind("<Configure>", on_steps_canvas_configure)
        tk.Label(
            test_frame,
            textvariable=self.step_scroll_hint_var,
            bg=self.theme["card"],
            fg=self.theme["muted"],
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, anchor="w", pady=(6, 0))

        action_row = tk.Frame(test_frame, bg=self.theme["card"])
        action_row.pack(fill=tk.X, pady=(8, 0))
        tk.Button(
            action_row,
            text="▶ 运行所选步骤",
            command=self.start_selected_steps,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            font=("Microsoft YaHei UI", 10, "bold"),
            cursor="hand2",
            pady=7,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Button(
            action_row,
            text="⏩ 从所选开始",
            command=self.start_from_selected_step,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            font=("Microsoft YaHei UI", 10, "bold"),
            cursor="hand2",
            pady=7,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))

        package_row = tk.Frame(test_frame, bg=self.theme["card"])
        package_row.pack(fill=tk.X, pady=(8, 0))
        tk.Label(
            package_row,
            text="流程包",
            bg=self.theme["card"],
            fg=self.theme["text"],
        ).pack(side=tk.LEFT)
        self.flow_package_combo = ttk.Combobox(
            package_row,
            textvariable=self.selected_flow_package_var,
            state="readonly",
            style="Modern.TCombobox",
        )
        self.flow_package_combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 8))
        tk.Button(
            package_row,
            text="测试流程包",
            command=self.start_selected_flow_package,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            font=("Microsoft YaHei UI", 9, "bold"),
            cursor="hand2",
            padx=14,
            pady=5,
        ).pack(side=tk.RIGHT)

        # 3. 执行控制选项
        options_frame = tk.LabelFrame(
            tab1_content,
            text="  执行控制选项  ",
            padx=10,
            pady=8,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            font=("Microsoft YaHei UI", 9, "bold"),
            bd=1,
            relief=tk.GROOVE,
        )
        options_frame.pack(fill=tk.X, pady=(8, 0))
        tk.Checkbutton(
            options_frame,
            text="跳过启动/导入（假定 WT 已处于测试界面）",
            variable=self.skip_setup_var,
            bg=self.theme["card"],
            fg=self.theme["text"],
            activebackground=self.theme["card"],
        ).pack(anchor="w")
        tk.Checkbutton(
            options_frame,
            text="运行前置顶 WT 主窗口（流程包/步骤测试前自动置顶）",
            variable=self.pre_raise_var,
            bg=self.theme["card"],
            fg=self.theme["text"],
            activebackground=self.theme["card"],
        ).pack(anchor="w", pady=(4, 0))
        tk.Checkbutton(
            options_frame,
            text="显示流程监视器",
            variable=self.show_monitor_var,
            bg=self.theme["card"],
            fg=self.theme["text"],
            activebackground=self.theme["card"],
        ).pack(anchor="w", pady=(4, 0))
        tk.Checkbutton(
            options_frame,
            text="启用 AI 失效介入（仅在普通执行和模板兜底都失败后调用 UI-TARS）",
            variable=self.enable_ai_intervention_var,
            command=self._refresh_config_summary,
            bg=self.theme["card"],
            fg=self.theme["text"],
            activebackground=self.theme["card"],
            wraplength=340,
            justify=tk.LEFT,
            anchor="w",
        ).pack(anchor="w", pady=(4, 0))
        tk.Checkbutton(
            options_frame,
            text="自动更新控件模板（每次运行截图与上次对比，不一致才替换，并自动关联步骤模板兜底）",
            variable=self.template_auto_update_var,
            command=self._refresh_config_summary,
            bg=self.theme["card"],
            fg=self.theme["text"],
            activebackground=self.theme["card"],
            wraplength=340,
            justify=tk.LEFT,
            anchor="w",
        ).pack(anchor="w", pady=(4, 0))

        # ==========================================
        # Tab 2: 🧰 常用工具箱
        # ==========================================
        tab2_page, tab2_content = _make_tab_page()
        notebook.add(tab2_page, text=" 🧰 常用工具箱 ")

        # ── 顶层常用推荐卡片 (Quick Launch Featured) ──
        featured_frame = tk.LabelFrame(
            tab2_content,
            text="  ★ 核心常用推荐  ",
            padx=10,
            pady=10,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            bd=1,
            relief=tk.SOLID,
            font=("Microsoft YaHei UI", 9, "bold"),
            highlightthickness=1,
            highlightbackground=self.theme.get("primary_soft", "#dbeafe"),
        )
        featured_frame.pack(fill=tk.X, pady=(2, 4))
        featured_frame.columnconfigure(0, weight=1)
        featured_frame.columnconfigure(1, weight=1)

        featured_tools = [
            ("🚀 打开流程链路编辑", self.open_flow_editor, "primary"),
            ("🎨 进入模板制作", self.open_template_builder, "primary"),
            ("🎯 进入控件库采集", self.open_control_map_builder, "primary"),
            ("⚡ 实时控件检测", self.open_live_detector, "primary"),
            ("📊 任务与服务器监控", self.open_task_queue, "success"),
            ("📝 打开运行日志", self.open_log_file, "secondary"),
        ]
        for idx, (text, handler, tone) in enumerate(featured_tools):
            btn = wt_theme.create_flat_button(
                featured_frame,
                text=text,
                command=handler,
                tone=tone,
                padx=10,
                pady=6,
                font=("Microsoft YaHei UI", 9, "bold"),
            )
            r = idx // 2
            c = idx % 2
            btn.grid(row=r, column=c, sticky="ew", padx=3, pady=3)

        self._build_tool_section(
            tab2_content,
            "流程编排与数据处理",
            [
                ("启动 WT AI Agent（自然语言编排）", self.open_wt_agent, True),
                ("启动 pywinauto recorder", self.open_pywinauto_recorder, True),
                ("同步录制脚本(增量·最新)", self.sync_recorded_scripts),
                ("打开流程链路编辑", self.open_flow_editor, True),
                ("发送 CFD/综合计算（数据层宿主）", self.open_mup_send_console, True),
                ("📑 文本与数据处理工作台", self.open_text_data_tools, True),
                ("相对区域取点", self.open_relative_region_helper),
                ("📐 测风塔按需排队向导 (高级)", self.open_batch_mast_queue),
                ("转换 Recorder 脚本", self.convert_recorder_script),
                ("导出流程 Excel", self.export_flow_excel),
                ("导入流程 Excel", self.import_flow_excel),
            ],
        )
        self._build_tool_section(
            tab2_content,
            "模板与资源库",
            [
                ("进入模板制作", self.open_template_builder, True),
                ("打开控件库", self.open_control_import_standalone),
                ("进入控件库采集", self.open_control_map_builder, True),
                ("实时控件检测", self.open_live_detector, True),
                ("外部控件采集(uia-peek/axe)", self.open_external_capture),
                ("打开模板库目录", self.open_template_root_dir),
                ("刷新模板库概览", self.refresh_template_library_summary_action),
            ],
        )
        # 内网协同与服务运维控制台（聚合卡片 + 状态实时透视 + 减法收纳）
        self._build_lan_service_control_card(tab2_content)

        # 系统诊断与日志分析（纯粹的分析诊断工具收纳）
        self._build_tool_section(
            tab2_content,
            "系统诊断与日志分析",
            [
                ("运行环境检测", self.run_environment_check, True),
                ("模型配置检查", self.run_model_check),
                ("打开 UI-TARS 配置", self.open_ui_tars_config),
                ("打开运行日志", self.open_log_file, True),
                ("分析运行日志·最近一次", self.analyze_run_logs_last),
                ("分析运行日志·汇总趋势", self.analyze_run_logs_aggregate),
                ("一键日志打包", self.package_debug_logs),
            ],
        )

        # ==========================================
        # Tab 3: ⚙️ 环境与配置
        # ==========================================
        tab3_page, tab3_content = _make_tab_page()
        notebook.add(tab3_page, text=" ⚙️ 环境与配置 ")

        # 界面缩放
        scale_card = tk.LabelFrame(
            tab3_content,
            text="  界面缩放  ",
            padx=10,
            pady=8,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            font=("Microsoft YaHei UI", 9, "bold"),
            bd=1,
            relief=tk.GROOVE,
        )
        scale_card.pack(fill=tk.X, pady=(2, 0))
        scale_row = tk.Frame(scale_card, bg=self.theme["card"])
        scale_row.pack(fill=tk.X, pady=2)
        tk.Label(
            scale_row,
            text="缩放比例",
            bg=self.theme["card"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)
        ttk.Combobox(
            scale_row,
            textvariable=self.ui_scale_var,
            values=[label for label, _ in wt_dpi.SCALE_PRESETS],
            state="readonly",
            width=8,
        ).pack(side=tk.LEFT, padx=(8, 4))
        tk.Label(
            scale_row,
            text="（修改后本窗口即时生效，其余窗口重启生效）",
            bg=self.theme["card"],
            fg=self.theme.get("muted", self.theme["text"]),
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.LEFT)
        self.ui_scale_var.trace_add("write", lambda *_args: self._on_ui_scale_changed())

        # 模型参数
        model_frame = tk.LabelFrame(
            tab3_content,
            text="  UI-TARS / VLM 参数  ",
            padx=10,
            pady=10,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            font=("Microsoft YaHei UI", 9, "bold"),
            bd=1,
            relief=tk.GROOVE,
        )
        model_frame.pack(fill=tk.X, pady=(8, 0))
        model_frame.columnconfigure(1, weight=1)

        tk.Label(model_frame, text="最近模型", bg=self.theme["card"], fg=self.theme["text"]).grid(row=0, column=0, sticky="w", pady=4)
        self.model_history_combo = ttk.Combobox(
            model_frame,
            textvariable=self.model_history_var,
            state="readonly",
            style="Modern.TCombobox",
        )
        self.model_history_combo.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=4)
        self.model_history_combo.bind("<<ComboboxSelected>>", self._on_recent_model_selected)

        tk.Label(model_frame, text="API Key", bg=self.theme["card"], fg=self.theme["text"]).grid(row=1, column=0, sticky="w", pady=4)
        self.api_key_entry = tk.Entry(model_frame, textvariable=self.api_key_var, show="*", width=30)
        self.api_key_entry.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=4)
        tk.Checkbutton(
            model_frame,
            text="显示",
            variable=self.show_api_key_var,
            command=self._refresh_api_entry_mode,
            bg=self.theme["card"],
            fg=self.theme["text"],
            activebackground=self.theme["card"],
        ).grid(row=1, column=2, sticky="w", padx=(8, 0))

        tk.Label(model_frame, text="模型名称", bg=self.theme["card"], fg=self.theme["text"]).grid(row=2, column=0, sticky="w", pady=4)
        tk.Entry(model_frame, textvariable=self.model_name_var).grid(row=2, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=4)

        tk.Label(model_frame, text="BaseURL", bg=self.theme["card"], fg=self.theme["text"]).grid(row=3, column=0, sticky="w", pady=4)
        tk.Entry(model_frame, textvariable=self.base_url_var).grid(row=3, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=4)

        tk.Label(model_frame, text="仓库路径", bg=self.theme["card"], fg=self.theme["text"]).grid(row=4, column=0, sticky="w", pady=4)
        tk.Entry(model_frame, textvariable=self.ui_tars_repo_var).grid(row=4, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=4)

        tk.Label(model_frame, text="配置文件", bg=self.theme["card"], fg=self.theme["text"]).grid(row=5, column=0, sticky="w", pady=4)
        tk.Entry(model_frame, textvariable=self.ui_tars_config_path_var).grid(row=5, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=4)

        tk.Checkbutton(
            model_frame,
            text="useResponsesApi",
            variable=self.use_responses_api_var,
            bg=self.theme["card"],
            fg=self.theme["text"],
            activebackground=self.theme["card"],
        ).grid(row=6, column=0, columnspan=3, sticky="w", pady=(6, 4))

        model_action_frame = tk.Frame(model_frame, bg=self.theme["card"])
        model_action_frame.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        tk.Button(
            model_action_frame,
            text="保存模型配置",
            command=self.save_model_config,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=14,
            pady=6,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Button(
            model_action_frame,
            text="重新加载配置",
            command=self.reload_model_config,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=14,
            pady=6,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))

        # 运行时状态详情
        info_frame = tk.LabelFrame(
            tab3_content,
            text="  运行时状态详情  ",
            padx=10,
            pady=10,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            font=("Microsoft YaHei UI", 9, "bold"),
            bd=1,
            relief=tk.GROOVE,
        )
        info_frame.pack(fill=tk.X, pady=(8, 0))
        tk.Label(info_frame, textvariable=self.status_var, justify=tk.LEFT, anchor="w", wraplength=370, fg=self.theme["muted"]).pack(fill=tk.X, anchor="w")
        tk.Label(info_frame, textvariable=self.current_step_var, justify=tk.LEFT, anchor="w", wraplength=370, pady=6, fg=self.theme["muted"]).pack(fill=tk.X, anchor="w")
        tk.Label(info_frame, textvariable=self.process_var, justify=tk.LEFT, anchor="w", wraplength=370, fg=self.theme["muted"]).pack(fill=tk.X, anchor="w")

        for child in info_frame.winfo_children():
            child.configure(bg=self.theme["card"], fg=self.theme["text"])

        # 配置概览
        config_frame = tk.LabelFrame(
            tab3_content,
            text="  配置概览  ",
            padx=10,
            pady=10,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            font=("Microsoft YaHei UI", 9, "bold"),
            bd=1,
            relief=tk.GROOVE,
        )
        config_frame.pack(fill=tk.X, pady=(8, 0))
        tk.Label(
            config_frame,
            textvariable=self.config_summary_var,
            justify=tk.LEFT,
            anchor="w",
            wraplength=370,
            fg=self.theme["muted"],
            bg=self.theme["card"],
        ).pack(fill=tk.X, anchor="w")

        # 模板库概览
        template_frame = tk.LabelFrame(
            tab3_content,
            text="  模板库概览  ",
            padx=10,
            pady=10,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            font=("Microsoft YaHei UI", 9, "bold"),
            bd=1,
            relief=tk.GROOVE,
        )
        template_frame.pack(fill=tk.X, pady=(8, 0))
        tk.Label(
            template_frame,
            textvariable=self.template_summary_var,
            justify=tk.LEFT,
            anchor="w",
            wraplength=370,
            fg=self.theme["muted"],
            bg=self.theme["card"],
        ).pack(fill=tk.X, anchor="w")
        category_box = tk.Frame(template_frame, bg=self.theme["card"])
        category_box.pack(fill=tk.X, pady=(10, 0))
        tk.Label(
            category_box,
            text="分类列表",
            bg=self.theme["card"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w")
        category_list_wrap = tk.Frame(category_box, bg=self.theme["card"])
        category_list_wrap.pack(fill=tk.X, pady=(6, 0))
        self.template_category_listbox = tk.Listbox(
            category_list_wrap,
            height=6,
            exportselection=False,
            activestyle="none",
            relief=tk.FLAT,
            bg="#fbfdff",
            fg=self.theme["text"],
            highlightthickness=1,
            highlightbackground=self.theme["border"],
            selectbackground=self.theme["primary"],
            selectforeground="white",
        )
        self.template_category_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.template_category_listbox.bind("<<ListboxSelect>>", self._on_template_category_selected)
        category_scrollbar = tk.Scrollbar(category_list_wrap, command=self.template_category_listbox.yview, relief=tk.FLAT)
        category_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.template_category_listbox.config(yscrollcommand=category_scrollbar.set)
        tk.Label(
            category_box,
            textvariable=self.template_category_var,
            justify=tk.LEFT,
            anchor="w",
            wraplength=340,
            fg=self.theme["muted"],
            bg=self.theme["card"],
        ).pack(fill=tk.X, anchor="w", pady=(8, 0))
        category_button_row = tk.Frame(category_box, bg=self.theme["card"])
        category_button_row.pack(fill=tk.X, pady=(8, 0))
        self._create_secondary_button(
            category_button_row,
            "打开所选分类",
            self.open_selected_template_category,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._create_secondary_button(
            category_button_row,
            "打开模板根目录",
            self.open_template_root_dir,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))


    def _set_left_panel_width(self, target_width):
        if not hasattr(self, "main_paned"):
            return
        try:
            total_width = int(self.main_paned.winfo_width() or 0)
            safe_width = int(target_width)
            if total_width > 0:
                safe_width = max(360, min(safe_width, total_width - 760))
            self.main_paned.sash_place(0, safe_width, 1)
        except Exception:
            pass

    def _on_steps_canvas_scroll(self, first, last):
        if hasattr(self, "steps_scrollbar"):
            self.steps_scrollbar.set(first, last)
        try:
            first_value = float(first)
            last_value = float(last)
        except Exception:
            self.step_scroll_hint_var.set("步骤列表位置：滚动中")
            return
        if first_value <= 0.001 and last_value >= 0.999:
            self.step_scroll_hint_var.set("步骤列表位置：全部可见")
        elif first_value <= 0.001:
            self.step_scroll_hint_var.set("步骤列表位置：顶部")
        elif last_value >= 0.999:
            self.step_scroll_hint_var.set("步骤列表位置：底部")
        else:
            self.step_scroll_hint_var.set(
                f"步骤列表位置：{int(round(first_value * 100))}% - {int(round(last_value * 100))}%"
            )

    def _build_right_panel(self, parent):
        top_info = tk.Frame(parent, bg=self.theme["card"])
        top_info.pack(fill=tk.X)
        tk.Label(
            top_info,
            text="流程运行监测",
            font=("Microsoft YaHei UI", 12, "bold"),
            bg=self.theme["card"],
            fg=self.theme["text"],
        ).pack(side=tk.LEFT)
        tk.Label(
            top_info,
            text="实时输出 / 运行报告 / 检测回显 / 打包结果",
            fg=self.theme["muted"],
            bg=self.theme["card"],
        ).pack(side=tk.LEFT, padx=(8, 0))

        # 步骤时间线看板
        self.step_timeline = StepTimelineBar(parent, theme=self.theme)
        self.step_timeline.pack(fill=tk.X, pady=(6, 0))

        action_row = tk.Frame(parent, bg=self.theme["card"])
        action_row.pack(fill=tk.X, pady=(10, 0))
        self._create_secondary_button(action_row, "刷新运行报告", self._refresh_run_report_view).pack(side=tk.LEFT)
        self._create_secondary_button(action_row, "打开报告 JSON", self.open_last_run_report).pack(side=tk.LEFT, padx=(8, 0))
        self._create_secondary_button(action_row, "打开报告目录", self.open_run_report_dir).pack(side=tk.LEFT, padx=(8, 0))
        self._create_secondary_button(action_row, "导出步骤结果 Excel", self.export_run_report_steps_excel).pack(side=tk.LEFT, padx=(8, 0))

        notebook = ttk.Notebook(parent)
        notebook.pack(fill=tk.BOTH, expand=True, pady=(10, 0))

        log_tab = tk.Frame(notebook, bg=self.theme["card"])
        report_tab = tk.Frame(notebook, bg=self.theme["card"])
        notebook.add(log_tab, text="运行日志")
        notebook.add(report_tab, text="运行报告")
        # 保存引用：报告页点某步骤时要联动切到日志页并筛出该步日志。
        self.report_notebook = notebook
        self.log_tab = log_tab

        self._build_log_filter_bar(log_tab)

        text_frame = tk.Frame(log_tab, bg=self.theme["card"])
        text_frame.pack(fill=tk.BOTH, expand=True)

        self.log_text = tk.Text(
            text_frame,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Consolas", 10),
            bg=self.theme["terminal_bg"],
            fg=self.theme["terminal_fg"],
            insertbackground=self.theme["terminal_fg"],
            relief=tk.FLAT,
            padx=12,
            pady=12,
        )
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        scrollbar = wt_theme.create_modern_scrollbar(text_frame, command=self.log_text.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.config(yscrollcommand=scrollbar.set)

        # 同「运行日志」页：统一由 wt_logging 从 wt_theme 取色（深底变体）。
        wt_logging.configure_log_tags(
            self.log_text, dark=True, font_family="Consolas", font_size=10
        )

        # 运行来源提示条：远程任务不产生本机报告，必须显式说明，
        # 否则本页看起来“有报告”，实际是上一次本地运行的结果。
        self.run_report_note_var = tk.StringVar(value="")
        self.run_report_note_lbl = tk.Label(
            report_tab,
            textvariable=self.run_report_note_var,
            justify=tk.LEFT,
            anchor="w",
            wraplength=760,
            bg=self.theme["warning_soft"],
            fg=self.theme["warning_text"],
            padx=10,
            pady=6,
            font=("Microsoft YaHei UI", 9, "bold"),
        )

        summary_frame = tk.LabelFrame(
            report_tab,
            text="  最近一次运行摘要  ",
            padx=12,
            pady=10,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            bd=1,
            relief=tk.SOLID,
            font=("Microsoft YaHei UI", 9, "bold"),
            highlightthickness=0,
        )
        self.run_report_summary_frame = summary_frame
        summary_frame.pack(fill=tk.X, pady=(0, 10))
        tk.Label(
            summary_frame,
            textvariable=self.run_report_summary_var,
            justify=tk.LEFT,
            anchor="w",
            wraplength=760,
            bg=self.theme["card"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(fill=tk.X, anchor="w")
        tk.Label(
            summary_frame,
            textvariable=self.run_report_meta_var,
            justify=tk.LEFT,
            anchor="w",
            wraplength=760,
            bg=self.theme["card"],
            fg=self.theme["muted"],
        ).pack(fill=tk.X, anchor="w", pady=(6, 0))

        report_split = tk.PanedWindow(report_tab, orient=tk.VERTICAL, sashrelief=tk.FLAT, sashwidth=4, bg=self.theme["border"], bd=0)
        report_split.pack(fill=tk.BOTH, expand=True)

        report_list_frame = tk.LabelFrame(
            report_split,
            text="  步骤结果  ",
            padx=8,
            pady=8,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            bd=1,
            relief=tk.SOLID,
            font=("Microsoft YaHei UI", 9, "bold"),
            highlightthickness=0,
        )
        # 本次运行没有新报告时，标题改成“上一次运行”，避免与日志页互相打架
        self.run_report_steps_frame = report_list_frame
        report_detail_frame = tk.LabelFrame(
            report_split,
            text="  步骤详情  ",
            padx=8,
            pady=8,
            bg=self.theme["card"],
            fg=self.theme["primary"],
            bd=1,
            relief=tk.SOLID,
            font=("Microsoft YaHei UI", 9, "bold"),
            highlightthickness=0,
        )
        report_split.add(report_list_frame, stretch="always")
        report_split.add(report_detail_frame, stretch="always")

        report_tree_wrap = tk.Frame(report_list_frame, bg=self.theme["card"])
        report_tree_wrap.pack(fill=tk.BOTH, expand=True)
        self.run_report_tree = ttk.Treeview(
            report_tree_wrap,
            columns=("seq", "stepName", "status", "elapsed", "strategy"),
            show="headings",
            height=10,
            style="RunReport.Treeview",
        )
        self.run_report_tree.heading("seq", text="#")
        self.run_report_tree.heading("stepName", text="步骤")
        self.run_report_tree.heading("status", text="结果")
        self.run_report_tree.heading("elapsed", text="耗时(秒)")
        self.run_report_tree.heading("strategy", text="策略")
        self.run_report_tree.column("seq", width=40, minwidth=40, stretch=False, anchor="center")
        self.run_report_tree.column("stepName", width=320, minwidth=180, stretch=False, anchor="w")
        self.run_report_tree.column("status", width=90, minwidth=80, stretch=False, anchor="center")
        self.run_report_tree.column("elapsed", width=90, minwidth=80, stretch=False, anchor="center")
        self.run_report_tree.column("strategy", width=260, minwidth=160, stretch=False, anchor="w")
        self.run_report_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.run_report_tree.bind("<<TreeviewSelect>>", self._on_run_report_step_select)
        # 日志联动绑定在「用户点击」上，而不是 <<TreeviewSelect>>：
        # 实测 selection_set() 同样会触发该虚拟事件，且是**异步**到达的
        # （调用后要跑一次事件循环才到）。而 _refresh_run_report_view 每次刷新都会
        # selection_set("0") 定位首行 —— 若绑在选中事件上，每次刷新都会把用户正在看
        # 的页签切走、并把日志筛到第 1 步。绑 ButtonRelease-1 与事件时序无关。
        self.run_report_tree.bind("<ButtonRelease-1>", self._on_run_report_tree_click)
        self.run_report_tree.tag_configure("success", foreground="#059669")
        self.run_report_tree.tag_configure("failed", foreground="#dc2626")
        self.run_report_tree.tag_configure("skipped", foreground="#d97706")

        report_tree_scrollbar = wt_theme.create_modern_scrollbar(report_tree_wrap, orient=tk.VERTICAL, command=self.run_report_tree.yview)
        report_tree_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        report_tree_h_scrollbar = wt_theme.create_modern_scrollbar(report_list_frame, orient=tk.HORIZONTAL, command=self.run_report_tree.xview)
        report_tree_h_scrollbar.pack(fill=tk.X, pady=(6, 0))
        self.run_report_tree.config(yscrollcommand=report_tree_scrollbar.set, xscrollcommand=report_tree_h_scrollbar.set)

        # 步骤详情快捷操作工具条
        report_action_bar = tk.Frame(report_detail_frame, bg=self.theme["card"])
        report_action_bar.pack(fill=tk.X, pady=(0, 6))

        tk.Button(
            report_action_bar,
            text="▶ 仅重跑此步",
            command=self._on_click_rerun_report_step,
            bg=self.theme["primary"],
            fg="#ffffff",
            activebackground=self.theme.get("primary_active", "#1d4ed8"),
            activeforeground="#ffffff",
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            report_action_bar,
            text="✏️ 在编辑器中打开",
            command=self._on_click_open_report_step_in_editor,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            report_action_bar,
            text="📂 现场截图/目录",
            command=self._on_click_open_report_step_screenshot,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT)

        self.run_report_detail_text = tk.Text(
            report_detail_frame,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Consolas", 10),
            bg=self.theme["panel_soft"],
            fg=self.theme["text"],
            relief=tk.FLAT,
            padx=10,
            pady=10,
            insertbackground=self.theme["text"],
        )
        self.run_report_detail_text.pack(fill=tk.BOTH, expand=True)

    def _refresh_api_entry_mode(self):
        self.api_key_entry.config(show="" if self.show_api_key_var.get() else "*")

    # ── 运行日志页：过滤条与渲染 ─────────────────────────────────────────────
    def _build_log_filter_bar(self, parent):
        """构建日志过滤条（快捷视图 / 级别 / 关键字 / 步骤）。

        动机：一次运行上百步、近百行日志，若只能看尾部且无法按级别或步骤筛选，
        定位「第一个出问题的步骤」就只能靠肉眼滚屏；而「运行报告」页虽然列出每步
        结果，却与日志视图互不相通。过滤条把两者接上。
        """
        label_font = ("Microsoft YaHei UI", 9)
        entry_font = ("Consolas", 10)

        # 顶层快捷降噪模式栏
        if not hasattr(self, "log_quick_mode_var"):
            self.log_quick_mode_var = tk.StringVar(value="all")

        quick_row = tk.Frame(parent, bg=self.theme["card"])
        quick_row.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            quick_row, text="降噪视图：", bg=self.theme["card"], fg=self.theme["muted"], font=label_font
        ).pack(side=tk.LEFT)

        self._quick_mode_buttons = {}
        quick_modes = [
            ("all", "全部日志 (All)"),
            ("milestones", "⭐ 关键里程碑 (Milestones)"),
            ("errors", "❌ 仅看异常与报错 (Errors)"),
        ]

        for m_key, m_label in quick_modes:
            btn = tk.Button(
                quick_row,
                text=m_label,
                font=("Microsoft YaHei UI", 8),
                relief=tk.FLAT,
                bd=0,
                padx=9,
                pady=2,
                cursor="hand2",
                command=lambda k=m_key: self._set_log_quick_mode(k),
            )
            btn.pack(side=tk.LEFT, padx=(0, 6))
            self._quick_mode_buttons[m_key] = btn

        row = tk.Frame(parent, bg=self.theme["card"])
        row.pack(fill=tk.X, pady=(0, 8))

        def _label(text):
            tk.Label(
                row, text=text, bg=self.theme["card"], fg=self.theme["muted"], font=label_font
            ).pack(side=tk.LEFT)

        def _entry(variable, width):
            widget = tk.Entry(
                row,
                textvariable=variable,
                width=width,
                font=entry_font,
                relief=tk.FLAT,
                bg=self.theme["panel_soft"],
                fg=self.theme["text"],
                insertbackground=self.theme["text"],
            )
            widget.pack(side=tk.LEFT, padx=(4, 12), ipady=3)
            widget.bind("<Return>", lambda _event: self._apply_log_filter())
            return widget

        _label("级别")
        self.log_level_var = tk.StringVar(value=wt_log_query.LEVEL_CHOICES[0][0])
        self.log_level_combo = ttk.Combobox(
            row,
            textvariable=self.log_level_var,
            values=[label for label, _value in wt_log_query.LEVEL_CHOICES],
            state="readonly",
            width=12,
            font=label_font,
        )
        self.log_level_combo.pack(side=tk.LEFT, padx=(4, 12))
        self.log_level_combo.bind(
            "<<ComboboxSelected>>", lambda _event: self._apply_log_filter()
        )

        _label("关键字")
        self.log_keyword_var = tk.StringVar(value="")
        _entry(self.log_keyword_var, 16)

        _label("步骤")
        self.log_step_var = tk.StringVar(value="")
        _entry(self.log_step_var, 22)

        self._create_secondary_button(row, "应用筛选", self._apply_log_filter).pack(side=tk.LEFT)
        self._create_secondary_button(row, "清除", self._clear_log_filter).pack(
            side=tk.LEFT, padx=(6, 0)
        )

        self.log_filter_status_var = tk.StringVar(value="未过滤 · 共 0 行")
        tk.Label(
            row,
            textvariable=self.log_filter_status_var,
            bg=self.theme["card"],
            fg=self.theme["muted"],
            font=label_font,
        ).pack(side=tk.RIGHT)
        self._update_quick_mode_ui()

    def _set_log_quick_mode(self, mode):
        if hasattr(self, "log_quick_mode_var"):
            self.log_quick_mode_var.set(mode)
        if mode == "all":
            self.log_level_var.set(wt_log_query.LEVEL_CHOICES[0][0])
            self.log_keyword_var.set("")
            self.log_step_var.set("")
        elif mode == "milestones":
            self.log_level_var.set(wt_log_query.LEVEL_CHOICES[0][0])
            self.log_keyword_var.set("里程碑|步骤|落盘|完成|失败|成功|start|finish")
            self.log_step_var.set("")
        elif mode == "errors":
            self.log_level_var.set("ERROR 及以上")
            self.log_keyword_var.set("")
            self.log_step_var.set("")
        self._update_quick_mode_ui()
        self._apply_log_filter()

    def _update_quick_mode_ui(self):
        buttons = getattr(self, "_quick_mode_buttons", None)
        if not buttons:
            return
        curr = self.log_quick_mode_var.get() if hasattr(self, "log_quick_mode_var") else "all"
        active_colors = {
            "all": ("#2563eb", "#ffffff"),
            "milestones": ("#0284c7", "#ffffff"),
            "errors": ("#dc2626", "#ffffff"),
        }
        theme = getattr(self, "theme", {}) or {}
        inactive_bg = theme.get("panel_soft", "#f1f5f9")
        inactive_fg = theme.get("text", "#334155")
        for k, btn in buttons.items():
            if k == curr:
                bg, fg = active_colors.get(k, ("#2563eb", "#ffffff"))
            else:
                bg, fg = inactive_bg, inactive_fg
            try:
                btn.configure(bg=bg, fg=fg, activebackground=bg, activeforeground=fg)
            except Exception:
                pass

    def _build_log_filter(self):
        """从界面控件读出当前过滤条件。"""
        selected_label = self.log_level_var.get()
        min_level = ""
        for label, value in wt_log_query.LEVEL_CHOICES:
            if label == selected_label:
                min_level = value
                break
        return wt_log_query.LogFilter(
            min_level=min_level or None,
            keyword=self.log_keyword_var.get(),
            step_id=self.log_step_var.get(),
        )

    def _apply_log_filter(self):
        self._log_filter = self._build_log_filter()
        self._render_log_view()

    def _clear_log_filter(self):
        if hasattr(self, "log_quick_mode_var"):
            self.log_quick_mode_var.set("all")
        self.log_level_var.set(wt_log_query.LEVEL_CHOICES[0][0])
        self.log_keyword_var.set("")
        self.log_step_var.set("")
        self._update_quick_mode_ui()
        self._log_filter = wt_log_query.LogFilter()
        self._render_log_view()

    def _filter_log_by_step(self, step_id):
        """筛出指定步骤的日志，并切到「运行日志」页。

        由 `_on_run_report_tree_click` 在**用户点击报告表格行**时调用；
        程序化选中（刷新后定位首行）不会走到这里，以免把用户正在看的页签切走。
        """
        if not step_id:
            return
        self.log_step_var.set(str(step_id))
        self._log_filter = self._build_log_filter()
        self._render_log_view()
        try:
            self.report_notebook.select(self.log_tab)
        except Exception:
            pass

    def _render_log_view(self):
        """按当前过滤条件重渲染整个日志视图（切换筛选条件时调用）。"""
        widget = getattr(self, "log_text", None)
        if widget is None:
            return
        visible = [
            (text, tag)
            for text, tag in self._log_all_lines
            if self._log_filter.matches(text)
        ]
        widget.config(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        for text, tag in visible:
            widget.insert(tk.END, text + "\n", tag)
        widget.config(state=tk.DISABLED)
        widget.see(tk.END)
        self._update_log_filter_status()

    def _count_visible_log_lines(self):
        widget = getattr(self, "log_text", None)
        if widget is None:
            return 0
        try:
            return max(0, int(widget.index("end-1c").split(".")[0]) - 1)
        except Exception:
            return 0

    def _update_log_filter_status(self):
        if not hasattr(self, "log_filter_status_var"):
            return
        self.log_filter_status_var.set(
            self._log_filter.describe(
                len(self._log_all_lines), self._count_visible_log_lines()
            )
        )

    def _trim_log_view(self):
        """头部裁剪：日志视图行数不超过 LOG_VIEW_MAX_LINES。"""
        widget = getattr(self, "log_text", None)
        if widget is None:
            return
        try:
            row = int(widget.index("end-1c").split(".")[0] or 0)
            excess = max(0, row - 1) - LOG_VIEW_MAX_LINES
            if excess > 0:
                widget.delete("1.0", "%d.0" % (excess + 1))
        except Exception:
            pass

    def _append_log(self, message, tag="info"):
        """追加一行日志：先入缓冲，再按当前过滤条件决定是否上屏。

        缓冲独立于 Text 控件 —— 切换过滤条件时要能重新筛选**全量**行，
        而不只是当前可见的那部分。
        """
        text = str(message).rstrip()
        if not text:
            return

        buffer = self._log_all_lines
        buffer.append((text, tag))
        if len(buffer) > LOG_VIEW_MAX_LINES:
            del buffer[: len(buffer) - LOG_VIEW_MAX_LINES]

        widget = getattr(self, "log_text", None)
        if widget is None:
            return
        if self._log_filter.matches(text):
            widget.config(state=tk.NORMAL)
            widget.insert(tk.END, text + "\n", tag)
            self._trim_log_view()
            widget.see(tk.END)
            widget.config(state=tk.DISABLED)
        self._update_log_filter_status()

    def _log_block(self, title, lines):
        self._append_log(f"========== {title} ==========", tag="system")
        for line, tag in lines:
            self._append_log(line, tag=tag)

    def _tag_for_line(self, line):
        # 同 _classify_line：统一委托 wt_logging，消除同系统内多套分类规则。
        return wt_logging.tag_for_line(line)

    def _load_recent_log(self, max_lines=300):
        # 重新载入前清空缓冲，避免重复调用时旧行累积。
        self._log_all_lines = []
        if not os.path.exists(LOG_FILE):
            self._append_log("尚未检测到历史运行日志。", tag="system")
            return

        # 载入行数由 15 提到 300：过滤条要能筛「一次运行的完整上下文」才有意义，
        # 15 行连一个步骤都装不下。日志文件是追加写的，300 行可能跨多天/多次运行；
        # 头部必须给出真实时间范围，否则用户会把历史记录当成"刚才那次运行"。
        lines = wt_log_query.read_log_lines(LOG_FILE, tail=max_lines)
        stamps = []
        for line in lines:
            match = re.match(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
            if match:
                stamps.append(match.group(1))
        if stamps:
            header = ("已载入历史日志最后 {} 行（{} → {}；可能跨多次运行，"
                      "随后才是本次会话输出）：".format(len(lines), stamps[0], stamps[-1]))
        else:
            header = ("已载入历史日志最后 {} 行（无时间戳；随后才是本次会话输出）："
                      .format(len(lines)))
        self._append_log(header, tag="system")
        for line in lines:
            self._append_log(line, tag=self._tag_for_line(line))

    def _set_run_report_detail_text(self, text):
        if not hasattr(self, "run_report_detail_text"):
            return
        self.run_report_detail_text.config(state=tk.NORMAL)
        self.run_report_detail_text.delete("1.0", tk.END)
        self.run_report_detail_text.insert("1.0", text)
        self.run_report_detail_text.config(state=tk.DISABLED)

    def _load_last_run_report(self):
        payload, error = load_json_file(LAST_RUN_REPORT_FILE)
        if error or not isinstance(payload, dict):
            return None, error or "运行报告格式不正确"
        return payload, None

    # ── 运行会话：日志 / 报告 / 步骤耗时三块共用同一事实来源 ────────────────
    def _report_mtime(self):
        try:
            return float(os.path.getmtime(LAST_RUN_REPORT_FILE))
        except OSError:
            return 0.0

    def _set_report_steps_frame_label(self, text):
        frame = getattr(self, "run_report_steps_frame", None)
        if frame is None:
            return
        try:
            frame.config(text=text)
        except Exception:
            pass

    def _set_run_report_note(self, text):
        """运行来源提示条（远程任务 / 本次未生成报告）。"""
        var = getattr(self, "run_report_note_var", None)
        lbl = getattr(self, "run_report_note_lbl", None)
        if var is None or lbl is None:
            return
        text = str(text or "").strip()
        var.set(text)
        try:
            if text:
                if not lbl.winfo_manager():
                    anchor = getattr(self, "run_report_summary_frame", None)
                    if anchor is not None:
                        lbl.pack(fill=tk.X, pady=(0, 8), before=anchor)
                    else:
                        lbl.pack(fill=tk.X, pady=(0, 8))
            elif lbl.winfo_manager():
                lbl.pack_forget()
        except Exception:
            pass

    def _begin_run_session(self):
        """一次本地运行真正开始：记录起点与该时刻的报告 mtime，供退出时判定新鲜度。"""
        self._run_session = {
            "state": "running",
            "started_at": time.time(),
            "report_mtime": self._report_mtime(),
            "return_code": None,
            "abort_reason": "",
        }
        # 运行中报告页仍是上一次结果：用提示条说明，而不是靠用户自己猜
        self._set_run_report_note(
            "本次运行进行中：下方步骤结果与耗时来自上一次运行，流程结束后自动刷新。"
        )
        self._set_report_steps_frame_label("  步骤结果（上一次运行）  ")
        if getattr(self, "step_timeline", None):
            self.step_timeline.begin_run()

    def _abort_run_session(self, reason):
        """启动前被拦下（配置/文件校验失败）：三块面板一起标注“本次未启动”。

        原先这些分支只弹窗 + 写日志，报告页仍显示上一次运行结果、看板停在“待启动”，
        看起来像“报告和日志对不上”。
        """
        reason = str(reason or "").strip()
        self._run_session = {
            "state": "aborted",
            "started_at": time.time(),
            "report_mtime": self._report_mtime(),
            "return_code": None,
            "abort_reason": reason,
        }
        if getattr(self, "step_timeline", None):
            self.step_timeline.abort_run(reason)
        self._refresh_run_report_view(
            report_is_fresh=False,
            note=("本次未启动：" + reason) if reason else "本次未启动",
        )

    def _session_report_is_fresh(self):
        """本次运行是否真的落盘了新报告（进程崩溃/未 finalize 时为 False）。"""
        session = getattr(self, "_run_session", None) or {}
        started_mtime = float(session.get("report_mtime") or 0.0)
        return self._report_mtime() > started_mtime + 1e-6

    def _mark_remote_run_state(self, state, count=0, ok=0, failed=0, note=""):
        """远程任务运行态：让日志/时间线/报告页对同一轮运行给出一致说法。

        远程任务在服务器执行、报告也落在服务器；本机这三块面板不参与本次结果，
        必须显式标注，避免把本机历史报告误读为远程任务结果。
        """
        session = getattr(self, "_run_session", None) or {}
        session["state"] = "remote_{}".format(state)
        session["remote_count"] = int(count or 0)
        session.setdefault("started_at", time.time())
        self._run_session = session
        timeline = getattr(self, "step_timeline", None)
        if timeline is not None:
            try:
                if state == "running":
                    timeline.begin_remote(count)
                else:
                    timeline.finish_remote(ok, failed, note)
            except Exception:
                pass
        if state == "running":
            self._set_run_report_note(
                "本次为远程任务：{} 个任务提交到服务器执行，本机不产生运行日志/运行报告；"
                "远程日志与报告请在「任务与服务器监控」窗口查看，下方为本机历史报告。".format(
                    int(count or 0)
                )
            )
        else:
            self._set_run_report_note(
                "本次为远程任务（服务器执行）：{}。下方为本机历史报告，"
                "远程报告见「任务与服务器监控」。".format(note or "已结束")
            )

    def _refresh_run_report_view(self, report_is_fresh=None, return_code=None, note=""):
        """刷新运行报告页。

        report_is_fresh=False 表示“本次运行没有产生新报告”（启动被拦、进程崩溃、
        未 finalize）：此时仍展示上一次报告便于对比，但必须显式标注为“上一次运行”，
        不能让用户误以为是本次结果。
        """
        report, error = self._load_last_run_report()
        self.current_run_report = report if isinstance(report, dict) else None
        self.run_report_step_items = []
        if hasattr(self, "run_report_tree"):
            self.run_report_tree.delete(*self.run_report_tree.get_children())
        stale = report_is_fresh is False
        if not report:
            if stale:
                self.run_report_summary_var.set(note or "运行状态：本次未生成运行报告")
                self.run_report_meta_var.set(
                    "本机暂无可用运行报告：{}".format(LAST_RUN_REPORT_FILE)
                )
                self._set_run_report_note(note or "本次运行没有产生新的运行报告。")
            else:
                self.run_report_summary_var.set("运行报告：尚未生成")
                self.run_report_meta_var.set(f"未找到最近一次运行报告：{LAST_RUN_REPORT_FILE}" if error else "最近一次流程执行后，会在这里展示结构化运行结果。")
                self._set_run_report_note("")
            self._set_run_report_detail_text("当前还没有可展示的结构化运行报告。")
            self._set_report_steps_frame_label("  步骤结果  ")
            return

        summary = report.get("summary", {}) if isinstance(report.get("summary"), dict) else {}
        base_summary = (
            "运行状态：{status} | 请求 {requested} 步 | 实际记录 {executed} 步 | 成功 {success} | 失败 {failed} | 跳过 {skipped} | fallback {fallback}".format(
                status=report.get("status", "unknown"),
                requested=summary.get("requestedCount", len(report.get("stepsRequested", []) or [])),
                executed=summary.get("executedCount", len(report.get("stepResults", []) or [])),
                success=summary.get("successCount", 0),
                failed=summary.get("failedCount", 0),
                skipped=summary.get("skippedCount", 0),
                fallback=summary.get("fallbackCount", 0),
            )
        )
        # MUP 数据落盘铁证：展示运行前后数据文件变化
        mup_files = report.get("mupDataFiles") if isinstance(report.get("mupDataFiles"), dict) else None
        if mup_files:
            parts = []
            new_map = mup_files.get("new", {}) or {}
            _dir_label = {"terrain": "地形", "timeseries": "气象", "roughness": "粗糙度", "results": "计算", "synthesis": "合成",
                          "bin": "CFD日志", "information": "信息", "projects": "工程", "geosys": "地形系统", "multimeso": "中尺度"}
            for key, files in sorted(new_map.items()):
                if files:
                    parts.append("{label}新增{count}个".format(label=_dir_label.get(key, key), count=len(files)))
            if parts:
                base_summary += " | 数据落盘：{}".format("、".join(parts))
            else:
                base_summary += " | 数据落盘：未检测到新增文件"
        _mast_name = ""
        _report_rc = report.get("runtimeConfig")
        if isinstance(_report_rc, dict):
            _mast_name = str(_report_rc.get("mastName", "") or "").strip()
        base_meta = (
            "开始：{started} | 结束：{ended} | 总耗时：{elapsed:.3f} 秒 | 报告：{path}".format(
                started=report.get("startedAt", "") or "-",
                ended=report.get("endedAt", "") or "-",
                elapsed=float(summary.get("totalElapsedSeconds", 0.0) or 0.0),
                path=report.get("reportPath", "") or LAST_RUN_REPORT_FILE,
            )
            + (f" | 测风塔：{_mast_name}" if _mast_name else "")
        )
        if stale:
            status_text = note or "运行状态：本次未生成运行报告{}".format(
                "（退出码 {}）".format(return_code) if return_code is not None else ""
            )
            self.run_report_summary_var.set(status_text)
            self.run_report_meta_var.set(
                "下方是上一次运行（{}）的结果，仅供对比；本次详情见「运行日志」。".format(
                    report.get("startedAt", "") or "-"
                )
            )
            self._set_report_steps_frame_label("  步骤结果（上一次运行）  ")
            self._set_run_report_note(
                "本次运行没有产生新的运行报告：下方步骤与耗时来自上一次运行。"
            )
        else:
            self.run_report_summary_var.set(base_summary)
            self.run_report_meta_var.set(base_meta)
            self._set_report_steps_frame_label("  步骤结果  ")
            self._set_run_report_note("")

        step_results = report.get("stepResults", []) if isinstance(report.get("stepResults"), list) else []
        for index, item in enumerate(step_results, start=1):
            if not isinstance(item, dict):
                continue
            self.run_report_step_items.append(item)
            self.run_report_tree.insert(
                "",
                tk.END,
                iid=str(index - 1),
                values=(
                    index,
                    str(item.get("stepName", "")).strip() or str(item.get("stepId", "")).strip(),
                    str(item.get("status", "")).strip() or "-",
                    f"{float(item.get('elapsedSeconds', 0.0) or 0.0):.3f}",
                    str(item.get("strategy", "")).strip() or "-",
                ),
                tags=(str(item.get("status", "")).strip(),),
            )
        if self.run_report_step_items:
            self.run_report_tree.selection_set("0")
            self._on_run_report_step_select()
        else:
            self._set_run_report_detail_text("当前报告没有记录任何步骤结果。")
        if hasattr(self, "_render_flow_step_list"):
            try:
                self._render_flow_step_list()
            except Exception:
                pass

    def _format_report_step_diagnostic(self, item):
        """生成易读的结构化诊断报告与启发式排查建议。"""
        if not isinstance(item, dict):
            return "当前步骤详情读取失败或格式不正确。"

        step_id = item.get("stepId", "") or "-"
        step_name = item.get("stepName", "") or "-"
        status = str(item.get("status", "")).strip().lower()
        elapsed = item.get("elapsedSeconds", 0.0)
        action_type = item.get("actionType", "") or "-"
        strategy = item.get("strategy", "") or "-"
        error = str(item.get("error", "") or "").strip()
        extra = item.get("extra", {})

        status_text_map = {
            "success": "🟢 执行成功 (SUCCESS)",
            "passed": "🟢 执行成功 (PASSED)",
            "failed": "🔴 执行失败 (FAILED)",
            "error": "🔴 发生异常 (ERROR)",
            "skipped": "🟡 已跳过 (SKIPPED)",
            "timeout": "🟡 执行超时 (TIMEOUT)",
        }
        status_disp = status_text_map.get(status, f"⚪ {status.upper() if status else '未知'}")

        lines = [
            "━" * 58,
            f"【步骤详情诊断报告】 {step_id} - {step_name}",
            "━" * 58,
            f"● 执行结果: {status_disp}",
            f"● 执行耗时: {float(elapsed or 0.0):.3f} 秒",
            f"● 动作类型: {action_type}",
            f"● 调度策略: {strategy}",
        ]

        if error:
            lines.append("\n" + "─" * 20 + " ❌ 错误分析 " + "─" * 20)
            lines.append(f"错误信息: {error}")
            advice = []
            err_lower = error.lower()
            if "timeout" in err_lower or "超时" in error:
                advice.append("界面响应较慢或等待目标元素出现超时，可尝试增加超时时间或前置等待延迟。")
            if "not found" in err_lower or "找不到" in error or "未找到" in error or "none" in err_lower:
                advice.append("未能检测到目标窗口或控件，请检查控件特征名称、图像模板相似度或窗口标题是否匹配。")
            if "file" in err_lower or "path" in err_lower or "文件" in error or "路径" in error:
                advice.append("可能涉及数据文件或脚本路径不存在，请检查数据配置与输入文件路径。")
            if "permission" in err_lower or "拒绝" in error:
                advice.append("文件或进程访问受限，请确认是否有文件被占用或需要管理员权限。")
            if not advice:
                advice.append("建议检查此步骤的控件定位配置或在流程编辑器中单独重放调试。")

            lines.append("\n💡 启发式排查建议:")
            for adv in advice:
                lines.append(f"  • {adv}")

        lines.append("\n" + "─" * 20 + " 📦 完整执行数据 " + "─" * 20)
        full_payload = {
            "stepId": step_id,
            "stepName": step_name,
            "status": status,
            "actionType": action_type,
            "strategy": strategy,
            "elapsedSeconds": elapsed,
            "error": error,
            "extra": extra,
        }
        lines.append(json.dumps(full_payload, ensure_ascii=False, indent=2))
        return "\n".join(lines)

    def _get_current_selected_report_step_item(self):
        """获取运行报告表格中当前选中的步骤数据字典。"""
        if not hasattr(self, "run_report_tree"):
            return None
        selected = self.run_report_tree.selection()
        if not selected:
            return None
        return self._run_report_item_by_iid(selected[-1])

    def _on_click_rerun_report_step(self):
        """点击快捷条：仅重跑当前选中的步骤。"""
        item = self._get_current_selected_report_step_item()
        if not item:
            messagebox.showinfo("提示", "请先在上方表格中选中要重跑的步骤。", parent=self.root)
            return
        step_id = str(item.get("stepId", "")).strip()
        if not step_id:
            messagebox.showwarning("警告", "所选步骤未包含有效 stepId，无法执行重跑。", parent=self.root)
            return
        self.start_single_step(step_id)

    def _on_click_open_report_step_in_editor(self):
        """点击快捷条：在流程编辑器中定位并打开当前步骤。"""
        item = self._get_current_selected_report_step_item()
        step_id = str(item.get("stepId", "")).strip() if item else ""
        self.open_step_in_flow_editor(step_id=step_id)

    def _on_click_open_report_step_screenshot(self):
        """点击快捷条：打开当前步骤的现场截图或相关目录。"""
        item = self._get_current_selected_report_step_item()
        self.open_step_screenshot(step_item=item)

    def _on_run_report_step_select(self, _event=None):
        if not hasattr(self, "run_report_tree"):
            return
        selected = self.run_report_tree.selection()
        if not selected:
            self._set_run_report_detail_text("请选择一条步骤结果查看详情。")
            return
        try:
            item = self.run_report_step_items[int(selected[-1])]
        except Exception:
            self._set_run_report_detail_text("当前步骤详情读取失败。")
            return
        self._set_run_report_detail_text(self._format_report_step_diagnostic(item))

    def _run_report_item_by_iid(self, iid):
        """按 Treeview iid 取回步骤结果条目（插入时 iid = 列表下标）。"""
        try:
            index = int(iid)
        except (TypeError, ValueError):
            return None
        if 0 <= index < len(self.run_report_step_items):
            return self.run_report_step_items[index]
        return None

    def _on_run_report_tree_click(self, event=None):
        """用户点击报告表格某行 → 把「运行日志」页筛到该步骤并切过去。

        这正是「回溯到 UI 首次未按预期变化的那一步」的操作路径 ——
        改造前两个页签互不相通，只能靠肉眼在几百行日志里找。
        """
        if not hasattr(self, "run_report_tree"):
            return
        if event is not None:
            try:
                if not self.run_report_tree.identify_row(event.y):
                    return  # 点在空白区：不改动筛选，避免误触发
            except Exception:
                return
        selected = self.run_report_tree.selection()
        if not selected:
            return
        item = self._run_report_item_by_iid(selected[-1])
        if not item:
            return
        self._filter_log_by_step(item.get("stepId", ""))

    def open_last_run_report(self):
        if not os.path.exists(LAST_RUN_REPORT_FILE):
            messagebox.showinfo("提示", "当前还没有生成运行报告。")
            return
        os.startfile(LAST_RUN_REPORT_FILE)

    def open_run_report_dir(self):
        os.makedirs(RUN_REPORT_DIR, exist_ok=True)
        os.startfile(RUN_REPORT_DIR)

    def _load_run_log_analyzer(self):
        """惰性加载 tools/analyze_run_logs.py（只读分析工具），并缓存模块。"""
        module = getattr(self, "_run_log_analyzer_module", None)
        if module is not None:
            return module
        tool_path = os.path.join(BASE_DIR, "tools", "analyze_run_logs.py")
        spec = importlib.util.spec_from_file_location("wt_analyze_run_logs", tool_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self._run_log_analyzer_module = module
        return module

    def _render_run_log_analysis(self, print_callable, analysis):
        """把分析工具的文本输出捕获后填入运行报告详情面板。"""
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            print_callable(analysis)
        self._set_run_report_detail_text(buffer.getvalue())

    def analyze_run_logs_last(self):
        """诊断最近一次运行：首因定位 + 软成功 + 耗时热点，结果显示在报告面板。"""
        try:
            analyzer = self._load_run_log_analyzer()
            report = analyzer.resolve_single_report("last", RUN_REPORT_DIR)
            if report is None:
                self._append_log("未找到可分析的运行报告，先跑一次自动化流程后再试。", tag="warning")
                self._set_run_report_detail_text("未找到可分析的运行报告。先跑一次自动化流程后再试。")
                return
            analysis = analyzer.build_single_analysis(report)
            self._render_run_log_analysis(analyzer.print_single_analysis, analysis)
            root_cause = analysis.get("rootCause")
            if root_cause:
                self._append_log(
                    f"运行日志分析(最近一次)：首因 {root_cause.get('stepId', '')} "
                    f"{root_cause.get('stepName', '')}",
                    tag="error",
                )
            else:
                self._append_log(
                    f"运行日志分析(最近一次)：{analysis.get('runId', '')} 无失败步 ✅",
                    tag="success",
                )
        except Exception as exc:
            self._append_log(f"分析运行日志失败：{exc}", tag="error")

    def analyze_run_logs_aggregate(self):
        """聚合最近若干次运行：失败频次 / 错误签名聚类 / fallback 高频步 / 慢步。"""
        try:
            analyzer = self._load_run_log_analyzer()
            paths = analyzer.iter_report_paths(RUN_REPORT_DIR)
            if not paths:
                self._append_log("报告目录为空，暂无可聚合的运行日志。", tag="warning")
                self._set_run_report_detail_text("报告目录为空。先跑几次自动化流程后再试。")
                return
            recent_paths = paths[-40:]
            reports = [r for r in (analyzer.load_report(p) for p in recent_paths) if r is not None]
            analysis = analyzer.build_aggregate_analysis(reports, top_n=10)
            self._render_run_log_analysis(analyzer.print_aggregate_analysis, analysis)
            self._append_log(
                f"运行日志分析(汇总)：纳入最近 {analysis.get('runCount', 0)} 次运行",
                tag="system",
            )
        except Exception as exc:
            self._append_log(f"分析运行日志失败：{exc}", tag="error")

    def _get_run_report_for_export(self):
        report = self.current_run_report if isinstance(getattr(self, "current_run_report", None), dict) else None
        if report:
            return report
        report, _error = self._load_last_run_report()
        return report if isinstance(report, dict) else None

    def export_run_report_steps_excel(self):
        report = self._get_run_report_for_export()
        if not report:
            messagebox.showinfo("提示", "当前没有可导出的运行报告。")
            return
        step_results = report.get("stepResults", []) if isinstance(report.get("stepResults"), list) else []
        if not step_results:
            messagebox.showinfo("提示", "当前运行报告没有步骤结果可导出。")
            return
        default_name = f"{str(report.get('runId', 'wt_run')).strip() or 'wt_run'}_步骤结果.xlsx"
        target_path = filedialog.asksaveasfilename(
            title="导出步骤结果 Excel",
            initialdir=RUN_REPORT_DIR,
            initialfile=default_name,
            defaultextension=".xlsx",
            filetypes=[("Excel 文件", "*.xlsx")],
        )
        if not target_path:
            return
        try:
            from openpyxl import Workbook
        except Exception:
            messagebox.showerror("导出失败", "当前环境缺少 openpyxl，无法导出 Excel。请先执行: py -3.11 -m pip install openpyxl")
            return
        try:
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.title = "步骤结果"
            worksheet.append(["编号", "步骤ID", "步骤", "结果", "耗时(秒)", "策略"])
            for index, item in enumerate(step_results, start=1):
                if not isinstance(item, dict):
                    continue
                worksheet.append([
                    index,
                    str(item.get("stepId", "")).strip(),
                    str(item.get("stepName", "")).strip() or str(item.get("stepId", "")).strip(),
                    str(item.get("status", "")).strip() or "-",
                    float(item.get("elapsedSeconds", 0.0) or 0.0),
                    str(item.get("strategy", "")).strip() or "-",
                ])
            workbook.save(target_path)
        except Exception as exc:
            messagebox.showerror("导出失败", f"导出步骤结果 Excel 失败：\n{exc}")
            self._append_log(f"导出步骤结果 Excel 失败：{exc}", tag="error")
            return
        self._append_log(f"已导出步骤结果 Excel：{target_path}", tag="success")
        self.status_var.set("状态：步骤结果 Excel 导出完成")
        messagebox.showinfo("导出完成", f"步骤结果已导出到：\n{target_path}")

    def _get_config_path(self):
        return self.ui_tars_config_path_var.get().strip()

    def _get_flow_definition_path(self):
        return self.flow_definition_path_var.get().strip() or FLOW_DEFINITION_FILE

    def _get_effective_flow_definition_path(self):
        _payload, effective_path, _source_definition_path = load_effective_flow_payload(self._get_flow_definition_path())
        return effective_path

    def _get_repo_root(self):
        return self.ui_tars_repo_var.get().strip()

    def _get_model_config_values(self):
        return {
            "apiKey": self.api_key_var.get().strip(),
            "model": self.model_name_var.get().strip(),
            "baseURL": self.base_url_var.get().strip(),
            "useResponsesApi": bool(self.use_responses_api_var.get()),
            "repoRoot": self._get_repo_root(),
            "configPath": self._get_config_path(),
        }

    def _normalize_recent_models(self, raw_items):
        normalized = []
        if not isinstance(raw_items, list):
            return normalized

        for item in raw_items:
            if not isinstance(item, dict):
                continue
            normalized.append(
                {
                    "apiKey": str(item.get("apiKey", "")).strip(),
                    "model": str(item.get("model", "")).strip(),
                    "baseURL": str(item.get("baseURL", "")).strip(),
                    "useResponsesApi": bool(item.get("useResponsesApi", False)),
                    "repoRoot": str(item.get("repoRoot", "")).strip(),
                    "configPath": str(item.get("configPath", "")).strip(),
                    "lastUsedAt": str(item.get("lastUsedAt", "")).strip(),
                }
            )
        return normalized

    def _build_recent_model_label(self, item):
        model = item.get("model") or "未命名模型"
        base_url = item.get("baseURL") or "未配置BaseURL"
        return f"{model} | {base_url}"

    def _find_recent_model_match_index(self, values):
        for index, item in enumerate(self.recent_models):
            if (
                item.get("model", "") == values.get("model", "")
                and item.get("baseURL", "") == values.get("baseURL", "")
                and item.get("repoRoot", "") == values.get("repoRoot", "")
                and item.get("configPath", "") == values.get("configPath", "")
            ):
                return index
        return None

    def _refresh_model_history_options(self, select_current=False):
        self.model_history_values = [self._build_recent_model_label(item) for item in self.recent_models]
        self.model_history_combo["values"] = self.model_history_values

        if not self.model_history_values:
            self.model_history_var.set("")
            return

        if select_current:
            current_values = self._get_model_config_values()
            match_index = self._find_recent_model_match_index(current_values)
            if match_index is not None:
                self.model_history_var.set(self.model_history_values[match_index])
                return

        current_label = self.model_history_var.get().strip()
        if current_label in self.model_history_values:
            self.model_history_var.set(current_label)
        else:
            self.model_history_var.set(self.model_history_values[0])

    def _add_current_config_to_recent_models(self):
        values = self._get_model_config_values()
        if not values["model"]:
            return

        record = {
            "apiKey": values["apiKey"],
            "model": values["model"],
            "baseURL": values["baseURL"],
            "useResponsesApi": values["useResponsesApi"],
            "repoRoot": values["repoRoot"],
            "configPath": values["configPath"],
            "lastUsedAt": datetime.now().isoformat(timespec="seconds"),
        }

        deduped = [record]
        for item in self.recent_models:
            if (
                item.get("model", "") == record["model"]
                and item.get("baseURL", "") == record["baseURL"]
                and item.get("repoRoot", "") == record["repoRoot"]
                and item.get("configPath", "") == record["configPath"]
            ):
                continue
            deduped.append(item)

        self.recent_models = deduped[:MAX_RECENT_MODELS]
        self._refresh_model_history_options(select_current=True)

    def _apply_recent_model_record(self, item):
        self.api_key_var.set(item.get("apiKey", ""))
        self.model_name_var.set(item.get("model", ""))
        self.base_url_var.set(item.get("baseURL", ""))
        self.use_responses_api_var.set(bool(item.get("useResponsesApi", False)))
        self.ui_tars_repo_var.set(item.get("repoRoot", "") or self.ui_tars_repo_var.get())
        self.ui_tars_config_path_var.set(item.get("configPath", "") or self.ui_tars_config_path_var.get())
        self._apply_model_env()
        self._refresh_config_summary()

    def _on_recent_model_selected(self, _event=None):
        selected_label = self.model_history_var.get().strip()
        if not selected_label or selected_label not in self.model_history_values:
            return

        selected_index = self.model_history_values.index(selected_label)
        selected_item = self.recent_models[selected_index]
        self._apply_recent_model_record(selected_item)
        self._append_log(f"已切换到最近使用模型：{selected_item.get('model', '未命名模型')}", tag="system")
        self.status_var.set("状态：已切换最近使用模型")
        self.current_step_var.set("当前步骤：模型参数已从历史记录回填")

    def _on_ui_scale_changed(self):
        """界面缩放变更：写入共享配置并即时应用到主窗口。"""
        try:
            value = wt_dpi.label_to_scale(self.ui_scale_var.get())
            wt_dpi.apply_scale(self.root, value, 1320, 860)
        except Exception as exc:
            self._append_log(f"应用界面缩放失败：{exc}", tag="warning")

    def _save_launcher_state(self):
        values = self._get_model_config_values()
        self._add_current_config_to_recent_models()
        simple_flows = {}
        if hasattr(self, "simple_section_vars"):
            for sec in self.SIMPLE_SECTIONS:
                key = sec["key"]
                path = self.simple_section_vars.get(key, {}).get("path", "")
                if path:
                    simple_flows[key] = path
        save_json_file(
            LAUNCHER_STATE_FILE,
            {
                "apiKey": values["apiKey"],
                "model": values["model"],
                "baseURL": values["baseURL"],
                "useResponsesApi": values["useResponsesApi"],
                "repoRoot": values["repoRoot"],
                "configPath": values["configPath"],
                "enableAiIntervention": bool(self.enable_ai_intervention_var.get()),
                "templateAutoUpdate": bool(self.template_auto_update_var.get()),
                "flowDefinitionPath": self._get_flow_definition_path(),
                "stepOrderByFlowPath": self.step_order_by_flow_path,
                "recentModels": self.recent_models,
                "simpleModeFlows": simple_flows,
                "simpleModeEnabled": self._simple_enabled_state() if hasattr(self, "simple_section_vars") else {},
                "simpleModeRemote": bool(getattr(self, "simple_remote_var", tk.BooleanVar(value=False)).get()),
                "simpleGateDbFace": bool(getattr(self, "simple_gate_db_var", tk.BooleanVar(value=False)).get()),
                "projectWorkDir": getattr(self, "project_work_dir", ""),
                "projectParams": getattr(self, "project_params", {}),
                "cpVersionOptions": getattr(self, "cp_version_options", []),
                "turbineTypeOptions": getattr(self, "turbine_type_options", []),
                "serverMonitorUrl": getattr(self, "server_monitor_url", SERVER_MONITOR_DEFAULT_URL),
                "taskQueueUrl": getattr(self, "task_queue_url", TASK_SERVER_DEFAULT_URL),
                "taskQueueUser": getattr(self, "task_queue_user", ""),
                "taskQueueToken": getattr(self, "task_queue_token", ""),
                "historyServerUrls": getattr(self, "history_server_urls", []),
                "simpleRemoteTaskUrl": getattr(self, "simple_remote_task_url", ""),
                "uiMode": self.ui_mode_var.get() if hasattr(self, "ui_mode_var") else "wizard",
                "uiModeV2": True,
                "updatedAt": datetime.now().isoformat(timespec="seconds"),
            },
        )

    def _apply_model_env(self, env=None):
        target_env = env if env is not None else os.environ
        values = self._get_model_config_values()
        target_env["UI_TARS_REPO_ROOT"] = values["repoRoot"]
        target_env["UI_TARS_CLI_CONFIG"] = values["configPath"]
        target_env["MODEL_NAME"] = values["model"]
        target_env["UI_TARS_MODEL"] = values["model"]
        target_env["UI_TARS_VLM_BASE_URL"] = values["baseURL"]
        target_env["UI_TARS_USE_RESPONSES_API"] = "true" if values["useResponsesApi"] else "false"
        target_env["WT_ENABLE_AI_INTERVENTION"] = "true" if self.enable_ai_intervention_var.get() else "false"
        target_env["WT_TEMPLATE_AUTO_UPDATE"] = "true" if self.template_auto_update_var.get() else "false"
        target_env["WT_AI_INTERVENTION_LOG_LINES"] = "10"
        if values["apiKey"]:
            target_env["VOLC_API_KEY"] = values["apiKey"]
            target_env["UI_TARS_API_KEY"] = values["apiKey"]
        return target_env

    def _set_running_state(self, running):
        self.start_button.config(state=tk.DISABLED if running else tk.NORMAL)
        if hasattr(self, "stop_button"):
            self.stop_button.config(
                text="⏹ 停止当前",
                state=tk.NORMAL if running else tk.DISABLED,
            )

    def _mask_secret(self, value):
        if not value:
            return "未配置"
        if len(value) <= 8:
            return "*" * len(value)
        return value[:4] + "*" * max(4, len(value) - 8) + value[-4:]

    def _refresh_config_summary(self):
        values = self._get_model_config_values()
        target_flow_definition_path = self._get_flow_definition_path()
        effective_flow_definition_path = self._get_effective_flow_definition_path()
        flow_definition_lines = [f"链路文件：{target_flow_definition_path}"]
        if effective_flow_definition_path != target_flow_definition_path:
            flow_definition_lines.append(f"运行读取：{effective_flow_definition_path}")
        flow_definition_lines.append(f"流程包仓库：{FLOW_PACKAGE_REGISTRY_FILE}")
        summary = (
            "\n".join(flow_definition_lines)
            + "\n"
            f"程序路径：{'已配置' if DEFAULT_GM_EXE else '未配置'}\n"
            f"UI-TARS仓库：{values['repoRoot'] or '未配置'}\n"
            f"配置文件：{values['configPath'] or '未配置'}\n"
            f"模型：{values['model'] or '未配置'}\n"
            f"BaseURL：{values['baseURL'] or '未配置'}\n"
            f"API Key：{self._mask_secret(values['apiKey'])}\n"
            f"失败后 AI 介入：{'已开启' if self.enable_ai_intervention_var.get() else '未开启'}\n"
            f"自动更新模板：{'已开启' if self.template_auto_update_var.get() else '未开启'}"
        )
        self.config_summary_var.set(summary)

    def _collect_template_category_rows(self):
        rows = []
        category_counts = {}
        if os.path.exists(TEMPLATE_INDEX_FILE):
            payload, error = load_json_file(TEMPLATE_INDEX_FILE)
            if not error and isinstance(payload, dict):
                categories = payload.get("categories", [])
                for item in categories:
                    if not isinstance(item, dict):
                        continue
                    category_id = str(item.get("id", "")).strip()
                    if not category_id:
                        continue
                    try:
                        count = int(item.get("count", 0))
                    except Exception:
                        count = 0
                    category_counts[category_id] = max(count, 0)
        if os.path.isdir(TEMPLATE_ROOT_DIR):
            for entry in os.listdir(TEMPLATE_ROOT_DIR):
                entry_path = os.path.join(TEMPLATE_ROOT_DIR, entry)
                if not os.path.isdir(entry_path):
                    continue
                category_counts.setdefault(entry, 0)
        for category_id in sorted(category_counts.keys()):
            rows.append(
                {
                    "id": category_id,
                    "count": category_counts.get(category_id, 0),
                    "path": os.path.join(TEMPLATE_ROOT_DIR, category_id),
                }
            )
        return rows

    def _refresh_template_category_list(self):
        self.template_categories = self._collect_template_category_rows()
        if not hasattr(self, "template_category_listbox"):
            return
        listbox = self.template_category_listbox
        listbox.delete(0, tk.END)
        for item in self.template_categories:
            listbox.insert(tk.END, f"{item['id']} ({item['count']})")
        if self.template_categories:
            listbox.selection_set(0)
            listbox.see(0)
            self._update_template_category_detail(0)
        else:
            self.template_category_var.set("当前没有可展示的模板分类。")

    def _update_template_category_detail(self, index):
        if index < 0 or index >= len(self.template_categories):
            self.template_category_var.set("当前没有可展示的模板分类。")
            return
        item = self.template_categories[index]
        path_exists = os.path.isdir(item["path"])
        self.template_category_var.set(
            f"当前分类：{item['id']}\n"
            f"模板数量：{item['count']}\n"
            f"目录状态：{'已存在' if path_exists else '索引存在但目录缺失'}\n"
            f"目录路径：{item['path']}"
        )

    def _on_template_category_selected(self, _event=None):
        if not hasattr(self, "template_category_listbox"):
            return
        selected = self.template_category_listbox.curselection()
        if not selected:
            self._update_template_category_detail(-1)
            return
        self._update_template_category_detail(selected[-1])

    def _refresh_template_library_summary(self):
        if not os.path.isdir(TEMPLATE_ROOT_DIR):
            self.template_summary_var.set("模板库概览：模板根目录尚未创建")
            self.template_categories = []
            if hasattr(self, "template_category_listbox"):
                self.template_category_listbox.delete(0, tk.END)
            self.template_category_var.set("当前没有可展示的模板分类。")
            return

        categories = sorted(
            entry for entry in os.listdir(TEMPLATE_ROOT_DIR) if os.path.isdir(os.path.join(TEMPLATE_ROOT_DIR, entry))
        )
        if os.path.exists(TEMPLATE_INDEX_FILE):
            payload, error = load_json_file(TEMPLATE_INDEX_FILE)
            if error or not isinstance(payload, dict):
                self.template_summary_var.set(
                    f"模板库概览：已发现模板目录 {len(categories)} 个，但索引读取失败\n"
                    f"根目录：{TEMPLATE_ROOT_DIR}"
                )
                return
            meta = payload.get("meta", {}) if isinstance(payload.get("meta", {}), dict) else {}
            category_rows = payload.get("categories", []) if isinstance(payload.get("categories", []), list) else []
            category_text = ", ".join(
                f"{str(item.get('id', '')).strip()}:{int(item.get('count', 0))}"
                for item in category_rows[:6]
                if isinstance(item, dict) and str(item.get("id", "")).strip()
            ) or "暂无"
            suffix = f" 等{len(category_rows)}类" if len(category_rows) > 6 else ""
            self.template_summary_var.set(
                f"模板总数：{meta.get('templateCount', 0)}\n"
                f"分类数量：{meta.get('categoryCount', len(category_rows))}\n"
                f"分类分布：{category_text}{suffix}\n"
                f"根目录：{TEMPLATE_ROOT_DIR}"
            )
            self._refresh_template_category_list()
            return

        self.template_summary_var.set(
            f"模板库概览：索引尚未建立\n"
            f"已有分类目录：{', '.join(categories[:6]) if categories else '暂无'}\n"
            f"根目录：{TEMPLATE_ROOT_DIR}"
        )
        self._refresh_template_category_list()

    def refresh_template_library_summary_action(self):
        self._refresh_template_library_summary()
        self._append_log("已刷新模板库概览。", tag="system")
        self.status_var.set("状态：模板库概览已刷新")
        self.current_step_var.set("当前步骤：模板分类与索引统计已更新")

    def open_selected_template_category(self):
        if not self.template_categories:
            messagebox.showinfo("提示", "当前没有可打开的模板分类。")
            return
        selected_index = 0
        if hasattr(self, "template_category_listbox"):
            selected = self.template_category_listbox.curselection()
            if selected:
                selected_index = selected[-1]
        selected_index = min(max(selected_index, 0), len(self.template_categories) - 1)
        target = self.template_categories[selected_index]
        os.makedirs(target["path"], exist_ok=True)
        os.startfile(target["path"])
        self._append_log(f"已打开模板分类目录：{target['id']}", tag="system")

    def reload_model_config(self):
        config_path = self._get_config_path()
        config_data, error = load_json_file(config_path)
        if error:
            messagebox.showerror("读取失败", error)
            self._append_log(error, tag="error")
            return

        self.api_key_var.set(config_data.get("apiKey", ""))
        self.model_name_var.set(config_data.get("model", "") or DEFAULT_MODEL_NAME)
        self.base_url_var.set(config_data.get("baseURL", "") or DEFAULT_BASE_URL)
        self.use_responses_api_var.set(bool(config_data.get("useResponsesApi", False)))
        self._apply_model_env()
        self._save_launcher_state()
        self._refresh_config_summary()
        self._append_log(f"已从配置文件重新加载模型参数：{config_path}", tag="success")

    def save_model_config(self):
        values = self._get_model_config_values()
        config_path = values["configPath"]
        if not config_path:
            messagebox.showerror("保存失败", "请先填写 UI-TARS 配置文件路径。")
            return

        try:
            os.makedirs(os.path.dirname(config_path), exist_ok=True)
            save_json_file(
                config_path,
                {
                    "baseURL": values["baseURL"],
                    "apiKey": values["apiKey"],
                    "model": values["model"],
                    "useResponsesApi": values["useResponsesApi"],
                },
            )
        except Exception as exc:
            messagebox.showerror("保存失败", f"写入配置文件失败：\n{exc}")
            return

        self._apply_model_env()
        self._save_launcher_state()
        self._refresh_config_summary()
        self._append_log(f"已保存模型配置到：{config_path}", tag="success")
        self.status_var.set("状态：模型配置已保存")
        self.current_step_var.set("当前步骤：模型配置已更新")

    def start_automation(self):
        self._launch_automation([], banner="========== 启动新的自动化流程 ==========")

    def _absolutize_param_table(self, flow_path, payload):
        """将 payload 中 paramTable 相对路径基于原流程文件目录转为绝对路径。

        子进程按 FLOW_DEFINITION_FILE 所在目录解析相对 paramTable；Simple 模式会把
        流程写到 workspace/ 临时文件，导致相对 paramTable 在临时文件目录下找不到
        （如 param_table_发送综合计算.xlsx 实际在 flow_packages/）。写临时文件前调用。
        """
        if not isinstance(payload, dict):
            return payload
        param = str(payload.get("paramTable", "") or "").strip()
        if param and not os.path.isabs(param):
            abs_param = os.path.normpath(
                os.path.join(os.path.dirname(os.path.abspath(flow_path or "")), param)
            )
            if os.path.isfile(abs_param):
                payload["paramTable"] = abs_param
        return payload

    # 项目参数覆盖的必需键：它们是「创建一个新建模」的键入占位符，
    # 不走 text_overrides 的 required_keys，故单独做键缺失检查。
    _REQUIRED_PROJECT_KEYS = ("projectName", "terrainName", "projectionAbbrev")

    def _override_audit_problem(self, text_overrides, runtime_config):
        """覆盖审计硬失败判据：返回拒绝启动的诊断串；空串表示通过。

        判据（任一命中即拒绝启动）：
          1) `__override_audit__.zero_hit` 非空：必需旧文本在流程步骤里 0 命中，
             覆盖会静默不生效（模板改版/旧值漂移），跑起来也是错的；
          2) `projectName`/`terrainName`/`projectionAbbrev` 任一键缺失：项目/地形/投影
             根本没被解析出来，后续流程会用模板里的旧值。
        """
        audit_key = wt_project_workdir_parser.OVERRIDE_AUDIT_KEY
        audit = (text_overrides or {}).get(audit_key) or {}
        zero_hit = [str(k) for k in (audit.get("zero_hit") or []) if str(k)]
        missing = [
            key for key in self._REQUIRED_PROJECT_KEYS
            if not str((runtime_config or {}).get(key, "") or "").strip()
        ]
        if not zero_hit and not missing:
            return ""
        parts = []
        if zero_hit:
            parts.append("覆盖 0 命中（{} 个）：{}".format(len(zero_hit), "、".join(zero_hit)))
        if missing:
            parts.append("项目参数键缺失：{}".format("、".join(missing)))
        return "；".join(parts)

    def _write_project_tmp_flow(self, flow_path, text_overrides, path_prefix_overrides,
                                absolutize_param_table=True,
                                tmp_name="flow_definition_project_tmp.json"):
        """将项目解析覆盖应用到流程 payload，写临时流程文件供子进程读取；原文件不动。

        absolutize_param_table：本地运行传 True（paramTable 转绝对路径，避免临时文件
        所在目录解析不到相对参数表）；远程提交传 False（保留相对路径——上传到服务器
        后，worker 按服务器端流程文件所在目录解析，与服务器 flow_packages 资产对齐）。
        """
        try:
            payload, _err = load_json_file(flow_path)
            if not isinstance(payload, dict):
                return None
            new_payload = wt_project_workdir_parser.apply_overrides_to_payload(
                payload, text_overrides, path_prefix_overrides
            )
            if absolutize_param_table:
                self._absolutize_param_table(flow_path, new_payload)
            tmp_dir = os.path.join(BASE_DIR, "workspace")
            os.makedirs(tmp_dir, exist_ok=True)
            tmp_path = os.path.join(tmp_dir, tmp_name)
            save_json_file(tmp_path, new_payload)
            return tmp_path
        except Exception as exc:
            self._append_log("写入临时流程文件失败，按原流程运行：{}".format(exc), tag="warning")
            return None

    def _write_project_tmp_flow_for_mast(self, flow_path, text_overrides, path_prefix_overrides, mast_name,
                                         absolutize_param_table=True):
        """多塔：按 mastName 写独立临时文件，避免覆盖。"""
        try:
            payload, _err = load_json_file(flow_path)
            if not isinstance(payload, dict):
                return None
            new_payload = wt_project_workdir_parser.apply_overrides_to_payload(
                payload, text_overrides, path_prefix_overrides
            )
            if absolutize_param_table:
                self._absolutize_param_table(flow_path, new_payload)
            tmp_dir = os.path.join(BASE_DIR, "workspace")
            os.makedirs(tmp_dir, exist_ok=True)
            safe = "".join(c if c.isalnum() else "_" for c in str(mast_name or "mast"))
            tmp_path = os.path.join(tmp_dir, f"flow_definition_project_tmp_{safe}.json")
            save_json_file(tmp_path, new_payload)
            return tmp_path
        except Exception as exc:
            self._append_log(f"写入多塔临时流程失败 mast={mast_name}: {exc}", tag="warning")
            return None

    def _prepare_remote_sections(self, sections):
        """远程提交前的环节准备：对齐本地 Simple 运行的项目解析注入。

        - 指定项目工作文件夹时，逐环节解析项目并应用覆盖（文本/路径前缀），写远程
          临时流程文件（paramTable 保持相对路径——上传后由服务器 worker 按
          flow_packages 目录解析）；未指定项目文件夹时原样返回（行为与旧版一致）。
        - 逐塔录入类流程（如新建气象数据）按 CFT 全量塔展开为多个环节任务
          （towerMode=single），与本地多塔串行队列语义一致；缺数据塔跳过。
        - 每个环节附带 runtimeConfig（业务参数/塔信息），随任务提交、由服务端
          worker 启动时注入，使远程执行拿到与本地相同的项目参数。
        """
        project_work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
        if not project_work_dir or not os.path.isdir(project_work_dir):
            return sections
        project_params = dict(getattr(self, "project_params", {}) or {})
        prepared = []
        for sec in sections or []:
            flow_path = str(sec.get("path") or "").strip()
            if not flow_path or not os.path.isfile(flow_path):
                prepared.append(sec)
                continue
            try:
                prepared.extend(
                    self._prepare_remote_section(sec, flow_path, project_work_dir, project_params)
                )
            except Exception as exc:
                self._append_log(
                    "环节 {} 项目解析失败，按原流程提交：{}".format(sec.get("title"), exc),
                    tag="warning",
                )
                prepared.append(sec)
        return prepared

    def _prepare_remote_section(self, sec, flow_path, project_work_dir, project_params):
        """单个环节的远程准备；返回环节列表（多塔展开时多于一个）。"""
        payload, _err = load_json_file(flow_path)
        payload_text = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else ""
        payload_rc = (payload or {}).get("runtimeConfig") if isinstance(payload, dict) else {}
        is_meteo_flow = (
            "气象" in flow_path
            or "气象" in payload_text
            or (isinstance(payload_rc, dict) and bool(payload_rc.get("multiMast")))
        )
        is_meteo_entry_flow = (
            "新建气象数据" in flow_path
            or "气象数据录入" in flow_path
            or "气象数据录入" in payload_text
        )
        try:
            mast_entries = wt_project_workdir_parser.list_mast_entries(project_work_dir)
        except Exception:
            mast_entries = []
        want_mast = str((project_params or {}).get("mastId", "") or "").strip()
        mast_names = {str(e.get("mastName", "") or "").strip() for e in mast_entries}
        want_single = (not is_meteo_entry_flow) and want_mast in mast_names
        if is_meteo_flow and len(mast_entries) > 1 and not want_single:
            if is_meteo_entry_flow and want_mast in mast_names:
                self._append_log(
                    "气象数据录入流程：忽略 mastId={} 的单塔选择，按 CFT 全量 {} 座测风塔逐塔提交".format(
                        want_mast, len(mast_entries)
                    ),
                    tag="system",
                )
            mast_parsed_list = wt_project_workdir_parser.parse_all_masts(
                project_work_dir, project_params=project_params, flow_path=flow_path
            ) or []
            if len(mast_parsed_list) > 1:
                return self._expand_remote_mast_sections(sec, flow_path, mast_parsed_list)
        # 单塔/默认塔：与本地 _launch_automation 单塔分支同构
        parsed = wt_project_workdir_parser.parse_project_work_dir(
            project_work_dir, project_params=project_params, flow_path=flow_path
        )
        runtime_config = load_flow_runtime_config(flow_path)
        text_ovr, path_ovr = {}, {}
        if parsed:
            parsed_rc = parsed.get("runtime_config") or {}
            if isinstance(parsed_rc, dict):
                runtime_config.update(parsed_rc)
            # 配置导入分支（A5）+ 输入契约（A2/A4/粗糙度）：不通过则不提交该环节。
            flow_path = self._config_import_fallback_flow(sec.get("key"), flow_path, runtime_config)
            if flow_path != str(sec.get("path") or ""):
                _base_runtime = load_flow_runtime_config(flow_path)
                if isinstance(parsed_rc, dict):
                    _base_runtime.update(parsed_rc)
                runtime_config = _base_runtime
            contract_problems = self._input_contract_problems(
                sec.get("key"), flow_path, runtime_config
            )
            if contract_problems:
                self._append_log(
                    "环节 {} 输入契约未通过，已从远程提交中剔除：{}".format(
                        sec.get("title") or sec.get("key"), "；".join(contract_problems[:4])
                    ),
                    tag="error",
                )
                return []
            text_ovr = parsed.get("text_overrides") or {}
            path_ovr = parsed.get("path_prefix_overrides") or {}
        self._apply_tower_mode(runtime_config, project_work_dir)
        out = dict(sec)
        out["name"] = os.path.basename(flow_path)
        if text_ovr or path_ovr:
            safe_key = "".join(
                c if c.isalnum() else "_"
                for c in str(sec.get("key") or sec.get("title") or "sec")
            )
            tmp_path = self._write_project_tmp_flow(
                flow_path, text_ovr, path_ovr,
                absolutize_param_table=False,
                tmp_name="flow_definition_remote_tmp_{}.json".format(safe_key),
            )
            if tmp_path:
                out["path"] = tmp_path
        if runtime_config:
            out["runtimeConfig"] = runtime_config
        return [out]

    def _expand_remote_mast_sections(self, sec, flow_path, mast_parsed_list):
        """逐塔录入流程的多塔展开：每塔一个环节任务（towerMode=single）。"""
        out = []
        title = str(sec.get("title") or sec.get("key") or "环节")
        for idx, parsed in enumerate(mast_parsed_list, 1):
            if not parsed:
                continue
            rc_parsed = parsed.get("runtime_config") or {}
            mast = str(
                rc_parsed.get("mastName") or rc_parsed.get("selectedMast") or "mast{}".format(idx)
            )
            missing = rc_parsed.get("missingMastFiles") or []
            if missing:
                self._append_log(
                    "环节 {} 塔 {} 缺少气象数据文件({})，跳过该塔".format(
                        title, mast, ", ".join(missing)
                    ),
                    tag="warning",
                )
                continue
            cur_runtime = dict(load_flow_runtime_config(flow_path))
            cur_runtime.update(rc_parsed)
            cur_runtime["towerMode"] = "single"
            # 配置导入分支（A5）：本塔无配置 → 提交基础气象流程，config_source=none 入报告。
            _mast_flow = self._config_import_fallback_flow(
                sec.get("key"), flow_path, cur_runtime
            )
            _mast_contract = self._input_contract_problems(
                sec.get("key"), _mast_flow, cur_runtime
            )
            if _mast_contract:
                self._append_log(
                    "环节 {} 塔 {} 输入契约未通过，跳过该塔：{}".format(
                        title, mast, "；".join(_mast_contract[:4])
                    ),
                    tag="error",
                )
                continue
            text_ovr = _inject_mast_config_xml_override(
                _mast_flow, parsed.get("text_overrides") or {}, rc_parsed, self._append_log
            )
            path_ovr = parsed.get("path_prefix_overrides") or {}
            tmp_path = self._write_project_tmp_flow_for_mast(
                _mast_flow, text_ovr, path_ovr, mast,
                absolutize_param_table=False,
            )
            item = dict(sec)
            item["title"] = "{}·{}".format(title, mast)
            # 上传名按塔区分：多塔临时流程内容互不相同，若共用原始文件名会
            # 在服务器端互相覆盖/产生混淆的版本归档
            stem, ext = os.path.splitext(os.path.basename(_mast_flow))
            item["name"] = "{}{}{}".format(stem, mast, ext)
            if tmp_path:
                item["path"] = tmp_path
            item["runtimeConfig"] = cur_runtime
            out.append(item)
        if not out:
            self._append_log(
                "环节 {} 所有塔均缺数据，按原流程提交单任务兜底".format(title), tag="warning"
            )
            return [sec]
        return out

    def _apply_tower_mode(self, runtime_config, project_work_dir):
        """按项目解析出的测风塔数量补 towerMode/synthesisDesc（与本地单塔运行一致）。"""
        try:
            mast_entries = wt_project_workdir_parser.list_mast_entries(project_work_dir)
        except Exception:
            mast_entries = []
        mast_ids = runtime_config.get("mastIds")
        mast_count = len(mast_ids) if isinstance(mast_ids, list) and mast_ids else len(mast_entries)
        if mast_count > 0:
            runtime_config["towerMode"] = "multi" if mast_count >= 2 else "single"
            turbine = str(runtime_config.get("turbineType", "") or "").strip()
            tower_cn = "多塔" if runtime_config["towerMode"] == "multi" else "单塔"
            runtime_config["synthesisDesc"] = (
                "{} {}".format(turbine, tower_cn).strip() if turbine else tower_cn
            )

    def _launch_meteo_mast_queue(self, flow_definition_path, mast_parsed_list, base_runtime_config, banner, extra_args):
        """Simple 多塔串行：每塔一临时流程，串行等待子进程退出。

        队列生命周期内只发一次 exit 事件（全部完成/停止时），由 _handle_process_exit
        统一刷新运行状态；塔间日志经 output_queue 回主线程输出（Tk 线程安全）。
        """
        total = len(mast_parsed_list)
        self._append_log(f"检测到多塔 {total} 个，启动串行队列", tag="system")
        self._mast_queue_active = True
        self._mast_queue_stop = False

        def _enqueue_log(message, tag="info"):
            self.output_queue.put(("log", (message, tag)))

        def _run_queue():
            last_rc = 0
            # 结果汇总：结束时按"成功/失败/跳过"播报，避免只上报一个退出码而丢失整体结果
            done_ok = []
            done_fail = []
            done_skip = []
            try:
                for idx, parsed in enumerate(mast_parsed_list, 1):
                    if self._mast_queue_stop:
                        _enqueue_log("[launcher] 多塔队列已收到停止请求，中止后续塔", "warning")
                        last_rc = -1
                        break
                    if not parsed:
                        done_skip.append(f"mast{idx}")
                        continue
                    rc = parsed.get("runtime_config", {}) or {}
                    mast = rc.get("mastName") or rc.get("selectedMast") or f"mast{idx}"
                    _enqueue_log(f"[{idx}/{total}] 塔 {mast} 开始", "system")
                    # ── 缺数据塔保护：未精确匹配到该塔气象数据时跳过，避免错塔数据入库 ──
                    missing = rc.get("missingMastFiles") or []
                    if missing:
                        _enqueue_log(
                            f"[{idx}/{total}] 塔 {mast} 缺少气象数据文件({', '.join(missing)})，跳过该塔",
                            "warning",
                        )
                        last_rc = -1
                        done_skip.append(mast)
                        continue
                    # 合并 runtime
                    cur_runtime = dict(base_runtime_config)
                    cur_runtime.update(rc)
                    # 每塔独立跑「新建气象数据」：显式单塔，避免 mastIds 全量被下游误判为 multi
                    cur_runtime["towerMode"] = "single"
                    # 配置导入分支（A5）：本塔无配置 → 改跑基础气象流程，报告 config_source=none。
                    _mast_section = str(getattr(self, "_active_simple_section_key", "") or "").strip()
                    if not _mast_section:
                        _mast_section = mup_input_contract.find_section_key_for_flow(
                            self.chain_manifest, BASE_DIR, flow_definition_path
                        )
                    _mast_flow = self._config_import_fallback_flow(
                        _mast_section, flow_definition_path, cur_runtime
                    )
                    _enqueue_log(
                        "[{}/{}] 塔 {} 配置来源={}（{}）".format(
                            idx, total, mast,
                            cur_runtime.get("configSource") or "none",
                            os.path.basename(str(cur_runtime.get("configFilePath") or "")) or "不导入配置",
                        ),
                        "system",
                    )
                    _mast_contract = self._input_contract_problems(_mast_section, _mast_flow, cur_runtime)
                    if _mast_contract:
                        _enqueue_log(
                            f"[{idx}/{total}] 塔 {mast} 输入契约未通过，跳过该塔：" + "；".join(_mast_contract[:4]),
                            "error",
                        )
                        last_rc = -1
                        done_skip.append(mast)
                        continue
                    text_ovr = _inject_mast_config_xml_override(
                        _mast_flow, parsed.get("text_overrides", {}) or {}, rc, self._append_log
                    )
                    path_ovr = parsed.get("path_prefix_overrides", {}) or {}
                    tmp_path = self._write_project_tmp_flow_for_mast(_mast_flow, text_ovr, path_ovr, mast)
                    if not tmp_path:
                        tmp_path = _mast_flow
                    # 启动单塔子进程并等待
                    process_env = self._apply_model_env(os.environ.copy())
                    process_env["GM_RUNTIME_CONFIG_JSON"] = json.dumps(cur_runtime, ensure_ascii=False)
                    process_env[FLOW_DEFINITION_ENV_KEY] = tmp_path
                    command = [sys.executable, "-u", AUTOMATION_SCRIPT]
                    if not self.show_monitor_var.get():
                        command.append("--no-monitor")
                    if not self.pre_raise_var.get():
                        command.append("--no-pre-raise")
                    command.extend(extra_args or [])
                    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    try:
                        proc = subprocess.Popen(
                            command, cwd=BASE_DIR, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="ignore", bufsize=1, creationflags=creationflags, env=process_env,
                        )
                    except Exception as exc:
                        _enqueue_log(f"[{idx}/{total}] 塔 {mast} 启动失败: {exc}", "error")
                        last_rc = -1
                        done_fail.append(f"{mast}(启动失败)")
                        continue
                    self.process = proc
                    # 同步读取输出到队列并等待结束（与单塔读取协议一致）
                    for line in proc.stdout:
                        self.output_queue.put(("line", line.rstrip()))
                    rc2 = proc.wait()
                    if rc2 != 0:
                        _enqueue_log(f"[{idx}/{total}] 塔 {mast} 结束 退出码 {rc2}，继续下一塔", "warning")
                        last_rc = rc2
                        done_fail.append(f"{mast}(退出码 {rc2})")
                    else:
                        _enqueue_log(f"[{idx}/{total}] 塔 {mast} 完成", "success")
                        done_ok.append(mast)
                    if self._mast_queue_stop:
                        _enqueue_log("[launcher] 多塔队列已停止", "warning")
                        last_rc = -1
                        break
                    time.sleep(0.8)
            finally:
                self._mast_queue_active = False
                self._mast_queue_stop = False
                # 清理本次队列产生的临时流程文件
                try:
                    tmp_dir = os.path.join(BASE_DIR, "workspace")
                    if os.path.isdir(tmp_dir):
                        for fname in os.listdir(tmp_dir):
                            if fname.startswith("flow_definition_project_tmp_") and fname.endswith(".json"):
                                try:
                                    os.remove(os.path.join(tmp_dir, fname))
                                except OSError:
                                    pass
                except OSError:
                    pass
                if total:
                    _enqueue_log(
                        "多塔队列执行结束：成功 {} / 失败 {} / 跳过 {}（共 {} 塔）".format(
                            len(done_ok), len(done_fail), len(done_skip), total
                        ),
                        "success" if not done_fail and not done_skip else "warning",
                    )
                    if done_fail:
                        _enqueue_log("  失败塔：" + "、".join(done_fail), "warning")
                    if done_skip:
                        _enqueue_log("  跳过塔：" + "、".join(done_skip), "warning")
                # 列出各塔报告路径（finalize 已按塔名落盘 logs/run_reports/run_report_<mast>.json）
                _report_dir = os.path.join(BASE_DIR, "logs", "run_reports")
                for _parsed in mast_parsed_list:
                    _rc = (_parsed or {}).get("runtime_config", {}) or {}
                    _mast = str(_rc.get("mastName", "") or "").strip()
                    if not _mast:
                        continue
                    _safe = "".join(c if c.isalnum() else "_" for c in _mast) or "mast"
                    _rpath = os.path.join(_report_dir, f"run_report_{_safe}.json")
                    if os.path.isfile(_rpath):
                        _enqueue_log(f"  塔 {_mast} 报告: {_rpath}", "info")
                self.output_queue.put(("exit", last_rc))
        threading.Thread(target=_run_queue, daemon=True).start()

    def _launch_automation(self, extra_args, banner="========== 启动新的自动化流程 =========="):
        # Simple 环节运行前设置的一次性注入标志：读取后立即清除，避免残留影响后续运行
        self._simple_run_project_inject = bool(getattr(self, "_simple_run_project_inject", False))
        if getattr(self, "_mast_queue_active", False):
            messagebox.showinfo("提示", "多塔串行队列正在运行中，请先停止或等待完成。")
            return
        if self.process and self.process.poll() is None:
            messagebox.showinfo("提示", "自动化流程已经在运行中。")
            return

        if not os.path.exists(AUTOMATION_SCRIPT):
            messagebox.showerror("启动失败", f"未找到自动化脚本：\n{AUTOMATION_SCRIPT}")
            self._abort_run_session("未找到自动化脚本")
            return

        _payload, flow_definition_path, _source_definition_path, validation_errors = validate_effective_flow_payload(
            self._get_flow_definition_path()
        )
        if not os.path.exists(flow_definition_path):
            messagebox.showerror("启动失败", f"未找到流程链路文件：\n{flow_definition_path}")
            self._abort_run_session("未找到流程链路文件")
            return
        if validation_errors:
            preview_errors = "\n".join(f"- {item}" for item in validation_errors[:8])
            remaining_count = max(0, len(validation_errors) - 8)
            if remaining_count:
                preview_errors += f"\n- 其余 {remaining_count} 项请先在编辑器中修正"
            messagebox.showerror(
                "启动失败",
                "当前流程链路配置存在错误，已阻止启动。\n"
                f"读取文件：\n{flow_definition_path}\n\n"
                f"{preview_errors}",
            )
            self.status_var.set("状态：流程链路配置有误，未启动")
            self._abort_run_session(
                "流程链路配置有误（{} 项）".format(len(validation_errors))
            )
            return

        values = self._get_model_config_values()
        if not values["apiKey"] or not values["model"] or not values["baseURL"]:
            should_continue = messagebox.askyesno(
                "配置不完整",
                "当前 API Key、模型名称或 BaseURL 未填写完整。\n是否仍然继续启动自动化流程？",
            )
            if not should_continue:
                self._abort_run_session("模型配置不完整，已取消启动")
                return

        try:
            self._save_launcher_state()
        except Exception as exc:
            self._append_log(f"保存上次使用配置失败：{exc}", tag="warning")

        # 从这里开始才算“本次运行”：记录报告基准 mtime，供退出时判断是否真的产生了新报告
        self._begin_run_session()

        try:
            if os.path.exists(LOG_FILE):
                os.remove(LOG_FILE)
        except OSError:
            pass

        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.config(state=tk.DISABLED)
        self._append_log(banner, tag="system")

        self.status_var.set("状态：正在启动自动化流程")
        self.current_step_var.set("当前步骤：初始化中")
        self.process_var.set("流程进程：启动中")
        self.run_report_summary_var.set("运行报告：等待本次流程执行完成后刷新")
        self.run_report_meta_var.set("当前展示的仍可能是上一次结果；流程退出后会自动重新加载 `last_run_report.json`。")
        self._set_running_state(True)
        self._refresh_config_summary()

        # 解析本次执行将要涉及的步骤，初始化时间线进度看板
        steps_for_timeline = []
        target_step_ids = None
        if extra_args and "--steps" in extra_args:
            try:
                idx = extra_args.index("--steps")
                if idx + 1 < len(extra_args):
                    target_step_ids = [s.strip() for s in extra_args[idx + 1].split(",") if s.strip()]
            except Exception:
                target_step_ids = None

        step_name_map = {}
        for s in (getattr(self, "flow_steps", []) or []):
            if isinstance(s, dict) and "id" in s:
                step_name_map[str(s["id"]).strip()] = str(s.get("name", s["id"])).strip()

        if target_step_ids:
            for sid in target_step_ids:
                steps_for_timeline.append({
                    "id": sid,
                    "name": step_name_map.get(sid, sid),
                    "status": "pending",
                })
        elif getattr(self, "flow_steps", []):
            for s in self.flow_steps:
                sid = str(s["id"]).strip()
                steps_for_timeline.append({
                    "id": sid,
                    "name": step_name_map.get(sid, sid),
                    "status": "pending",
                })

        if getattr(self, "step_timeline", None):
            self.step_timeline.set_steps(steps_for_timeline)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        process_env = self._apply_model_env(os.environ.copy())
        runtime_config = load_flow_runtime_config(flow_definition_path)
        effective_flow_path = flow_definition_path
        # ── 项目工作文件夹自动解析（仅 Simple 环节运行且指定了项目文件夹时启用，未指定不影响现有流程）──
        if getattr(self, "_simple_run_project_inject", False):
            self._simple_run_project_inject = False
            project_work_dir = str(getattr(self, "project_work_dir", "") or "").strip()
            if project_work_dir and os.path.isdir(project_work_dir):
                # 多塔串行：若为气象流程且 CFT信息.txt 有多塔，则展开队列
                # 判定支持流程 runtimeConfig 显式 multiMast 标记，避免依赖"气象"字符串改名后静默失效
                _is_meteo_flow = ("气象" in flow_definition_path) or (
                    isinstance(_payload, dict)
                    and (
                        "气象" in json.dumps(_payload, ensure_ascii=False)
                        or bool((_payload.get("runtimeConfig") or {}).get("multiMast"))
                    )
                )
                _mast_entries = wt_project_workdir_parser.list_mast_entries(project_work_dir)
                if len(_mast_entries) > 1 and not _is_meteo_flow:
                    self._append_log(
                        "项目含多座测风塔，但当前流程未标记为多塔气象流程，仅运行默认塔",
                        tag="warning",
                    )
                # 逐塔录入类流程（如"新建气象数据"）：每座塔都要完整录入一遍，
                # project_params.mastId（测风对象编号）主要供发送综合计算等下游消费，
                # 不应压制本类流程的多塔展开——恒按 CFT 全量塔逐塔录入。
                _payload_text = json.dumps(_payload, ensure_ascii=False) if isinstance(_payload, dict) else ""
                _is_meteo_entry_flow = (
                    "新建气象数据" in flow_definition_path
                    or "气象数据录入" in flow_definition_path
                    or "气象数据录入" in _payload_text
                )
                # 用户在 project_params 指定了具体塔（mastId）时尊重单塔选择，不展开队列；
                # 但对逐塔录入类流程不生效（录入必须覆盖全部测风塔）。
                _want_mast = str((getattr(self, "project_params", {}) or {}).get("mastId", "") or "").strip()
                _mast_names = {str(e.get("mastName", "")).strip() for e in _mast_entries}
                _want_single = (not _is_meteo_entry_flow) and (_want_mast in _mast_names)
                if _is_meteo_entry_flow and _want_mast in _mast_names and len(_mast_entries) > 1:
                    self._append_log(
                        "气象数据录入流程：忽略 mastId={} 的单塔选择，按 CFT 全量 {} 座测风塔逐塔录入".format(
                            _want_mast, len(_mast_entries)
                        ),
                        tag="system",
                    )
                if _is_meteo_flow and not _want_single and len(_mast_entries) > 1:
                    try:
                        _all_parsed = wt_project_workdir_parser.parse_all_masts(
                            project_work_dir,
                            project_params=getattr(self, "project_params", {}) or {},
                            flow_path=flow_definition_path,
                        )
                    except Exception as exc:
                        self._append_log(f"多塔解析失败，按单塔运行：{exc}", tag="warning")
                        _all_parsed = []
                    if _all_parsed and len(_all_parsed) > 1:
                        # 串行队列接管后续启动，当前 _launch_automation 直接返回
                        self._launch_meteo_mast_queue(flow_definition_path, _all_parsed, runtime_config, banner, extra_args)
                        self.status_var.set("状态：多塔队列已启动")
                        self.process_var.set(f"流程进程：多塔队列 {len(_all_parsed)} 个")
                        self._set_running_state(True)
                        self._refresh_config_summary()
                        return
                # 单塔/非气象：原逻辑
                try:
                    parsed = wt_project_workdir_parser.parse_project_work_dir(
                        project_work_dir,
                        project_params=getattr(self, "project_params", {}) or {},
                        flow_path=flow_definition_path,
                    )
                except Exception as exc:
                    self._append_log("项目文件夹解析失败，按原流程运行：{}".format(exc), tag="warning")
                    parsed = None
                if parsed:
                    parsed_rc = parsed.get("runtime_config", {}) or {}
                    if isinstance(parsed_rc, dict):
                        runtime_config.update(parsed_rc)
                    # ── 环节输入契约（A2 CRS 闸 / A4 曲线 / 粗糙度 / A5 配置分支）──
                    _sec_key = str(getattr(self, "_active_simple_section_key", "") or "").strip()
                    if not _sec_key:
                        _sec_key = mup_input_contract.find_section_key_for_flow(
                            self.chain_manifest, BASE_DIR, self._get_flow_definition_path()
                        )
                    _origin_flow = flow_definition_path
                    if _sec_key:
                        _origin_flow = str(
                            (self.simple_section_vars.get(_sec_key) or {}).get("path") or ""
                        ).strip() or flow_definition_path
                    _swapped_flow = self._config_import_fallback_flow(
                        _sec_key, _origin_flow, runtime_config
                    )
                    if _swapped_flow != _origin_flow:
                        flow_definition_path = _swapped_flow
                        _base_runtime = load_flow_runtime_config(flow_definition_path)
                        _base_runtime.update(parsed_rc)
                        runtime_config = _base_runtime
                    contract_problems = self._input_contract_problems(
                        _sec_key, flow_definition_path, runtime_config
                    )
                    if contract_problems:
                        detail = "\n".join("· " + item for item in contract_problems[:8])
                        self._append_log(
                            "启动已阻止（输入契约未通过）：\n" + detail, tag="error"
                        )
                        self._set_running_state(False)
                        self.status_var.set("状态：输入契约未通过，未启动")
                        messagebox.showerror(
                            "启动失败",
                            "输入契约未通过，已阻止启动（避免把错数据/空路径送进 MUP）。\n\n"
                            "{}\n\n请修正项目输入后重试。".format(detail),
                        )
                        return
                    # ── 单塔/多塔自动决定 + 综合描述注入 ──
                    # 按项目解析出的测风塔数量决定 towerMode：≥2 → multi，否则 single。
                    # 仅当确实解析到测风塔列表时才注入，避免干扰未指定项目文件夹的默认行为。
                    try:
                        _mast_entries = wt_project_workdir_parser.list_mast_entries(project_work_dir)
                    except Exception:
                        _mast_entries = []
                    _mast_ids = runtime_config.get("mastIds")
                    if isinstance(_mast_ids, list) and _mast_ids:
                        _mast_count = len(_mast_ids)
                    else:
                        _mast_count = len(_mast_entries)
                    if _mast_count > 0:
                        _tower_mode = "multi" if _mast_count >= 2 else "single"
                        runtime_config["towerMode"] = _tower_mode
                        _turbine = str(runtime_config.get("turbineType", "") or "").strip()
                        _tower_cn = "多塔" if _tower_mode == "multi" else "单塔"
                        runtime_config["synthesisDesc"] = (
                            f"{_turbine} {_tower_cn}".strip()
                            if _turbine else _tower_cn
                        )
                        self._append_log(
                            f"项目条件：测风塔 {_mast_count} 座 → {_tower_cn}，综合描述={runtime_config.get('synthesisDesc')}",
                            tag="system",
                        )
                    # 生效参数汇总：把本次实际注入运行期的关键项目参数打印出来，
                    # 避免"界面新建/选择的值是否真的生效"需要翻覆盖日志才能确认
                    # （实测曾因未点项目参数弹窗"保存"，cpVersion 仍为旧值）。
                    self._append_log(
                        "项目参数生效：机型={}，Cp版本={}，测风塔={}，轮毂高度={}，空气密度={}".format(
                            runtime_config.get("turbineType", "") or "(空)",
                            runtime_config.get("cpVersion", "") or "(空)",
                            runtime_config.get("mastName", "") or "(空)",
                            runtime_config.get("hubHeight", "") or "(空)",
                            runtime_config.get("airDensity", "") or "(空)",
                        ),
                        tag="system",
                    )
                    text_ovr = _inject_mast_config_xml_override(
                        flow_definition_path, parsed.get("text_overrides", {}) or {}, parsed_rc, self._append_log
                    )
                    path_ovr = parsed.get("path_prefix_overrides", {}) or {}
                    # P0-4：覆盖审计硬失败 —— 写临时流程前先验「覆盖真的会生效」。
                    # 0 命中 = 模板改版/旧值漂移导致静默 no-op；关键项目参数键缺失 =
                    # 项目/地形/投影没配置。任一命中都拒绝启动，不再带着空覆盖跑。
                    audit_problem = self._override_audit_problem(text_ovr, runtime_config)
                    if audit_problem:
                        self._append_log(
                            "启动已阻止（项目参数覆盖校验未通过）：{}".format(audit_problem),
                            tag="error",
                        )
                        self._set_running_state(False)
                        self.status_var.set("状态：项目参数覆盖校验未通过，未启动")
                        messagebox.showerror(
                            "启动失败",
                            "项目参数覆盖校验未通过，已阻止启动（避免静默 no-op）。\n\n"
                            "{}\n\n请检查项目文件夹与流程模板后重试。".format(audit_problem),
                        )
                        return
                    if text_ovr or path_ovr:
                        tmp_path = self._write_project_tmp_flow(flow_definition_path, text_ovr, path_ovr)
                        if tmp_path:
                            effective_flow_path = tmp_path
        process_env["GM_RUNTIME_CONFIG_JSON"] = json.dumps(runtime_config, ensure_ascii=False)
        process_env[FLOW_DEFINITION_ENV_KEY] = effective_flow_path
        # -u：python 无缓冲运行，子进程日志按行实时输出到主控台
        # （否则对管道 stdout 默认块缓冲，Simple 等场景主控台迟迟看不到日志）。
        command = [sys.executable, "-u", AUTOMATION_SCRIPT]
        if not self.show_monitor_var.get():
            command.append("--no-monitor")
        # 运行前置顶开关（默认开启）：关闭时跳过启动前把 WT 主窗口置顶的动作。
        if not self.pre_raise_var.get():
            command.append("--no-pre-raise")
        command.extend(extra_args or [])
        try:
            self.process = subprocess.Popen(
                command,
                cwd=BASE_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="ignore",
                bufsize=1,
                creationflags=creationflags,
                env=process_env,
            )
        except Exception as exc:
            # 启动失败必须把三块面板一起收尾，否则时间线会一直停在“执行中”
            self._append_log(f"启动自动化进程失败：{exc}", tag="error")
            self.status_var.set("状态：流程启动失败")
            self.process_var.set("流程进程：启动失败")
            self._set_running_state(False)
            self._abort_run_session("自动化进程启动失败：{}".format(exc))
            return

        threading.Thread(target=self._read_process_output, daemon=True).start()
        threading.Thread(target=self._wait_for_process_exit, daemon=True).start()

    def _read_process_output(self):
        if not self.process or not self.process.stdout:
            return
        for line in self.process.stdout:
            self.output_queue.put(("line", line.rstrip()))

    def _wait_for_process_exit(self):
        if not self.process:
            return
        return_code = self.process.wait()
        self.output_queue.put(("exit", return_code))

    def _poll_output_queue(self):
        try:
            while True:
                try:
                    item_type, payload = self.output_queue.get_nowait()
                except queue.Empty:
                    break
                if item_type == "line":
                    self._handle_output_line(payload)
                elif item_type == "log":
                    message, tag = payload
                    self._append_log(message, tag=tag)
                elif item_type == "status":
                    status_text, step_text = payload
                    self.status_var.set(status_text)
                    self.current_step_var.set(step_text)
                elif item_type == "lan_status":
                    q_open, m_open = payload
                    self._apply_lan_service_status_ui(q_open, m_open)
                elif item_type == "exit":
                    self._handle_process_exit(payload)
        finally:
            self.root.after(120, self._poll_output_queue)

    def _handle_output_line(self, line):
        line = line.strip()
        if not line:
            return
        self._append_log(line, tag=self._tag_for_line(line))
        self.process_var.set("流程进程：运行中")
        if line.startswith("[") and "] " in line:
            self.current_step_var.set(f"当前步骤：{line.split('] ', 1)[1]}")
        if "错误" in line:
            self.status_var.set("状态：流程运行异常")
        elif "完成" in line:
            self.status_var.set("状态：流程执行中，已完成部分步骤")
        else:
            self.status_var.set("状态：流程运行中")

        if getattr(self, "step_timeline", None):
            step_id, _ = wt_logging.extract_step_fields(line)
            if not step_id:
                m = re.search(r"\[(step[_\-][a-zA-Z0-9_\-]+)\]", line, re.I)
                if m:
                    step_id = m.group(1)
            if step_id:
                if any(k in line for k in ("失败", "failed", "error", "异常")):
                    self.step_timeline.set_step_finished(step_id, status="failed")
                elif any(k in line for k in ("完成", "success", "成功", "finished")):
                    self.step_timeline.set_step_finished(step_id, status="success")
                else:
                    self.step_timeline.set_running(step_id)

    def _handle_process_exit(self, return_code):
        self._set_running_state(False)
        self.process_var.set(f"流程进程：已结束（退出码 {return_code}）")
        if return_code == 0:
            self.status_var.set("状态：流程完成")
            self.current_step_var.set("当前步骤：自动化流程已完成")
            self._append_log("========== 自动化流程执行完成 ==========", tag="success")
            self.root.bell()
        else:
            self.status_var.set("状态：流程失败")
            self._append_log("========== 自动化流程执行失败 ==========", tag="error")
            self.root.bell()
        if getattr(self, "step_timeline", None):
            self.step_timeline.finish_all(return_code=return_code)
        # 本次是否真的落盘了新报告：进程崩溃/未 finalize 时不能把上一次报告当成本次结果
        fresh = self._session_report_is_fresh()
        session = getattr(self, "_run_session", None) or {}
        session["state"] = "finished" if return_code == 0 else "failed"
        session["return_code"] = return_code
        self._run_session = session
        self._refresh_run_report_view(
            report_is_fresh=fresh, return_code=return_code
        )
        if fresh and getattr(self, "step_timeline", None) and getattr(self, "current_run_report", None):
            self.step_timeline.sync_with_report(self.current_run_report)
        if not fresh:
            self._append_log(
                "本次运行未生成新的运行报告（日志已记录完整输出）；"
                "运行报告页展示的是上一次运行结果，仅供对比。",
                tag="warning",
            )
        self.process = None

    def stop_automation(self):
        process = self.process
        queue_active = bool(getattr(self, "_mast_queue_active", False))
        process_running = bool(process) and process.poll() is None
        if not process_running and not queue_active:
            messagebox.showinfo("提示", "当前没有正在运行的流程。")
            return
        if queue_active and not process_running:
            # 多塔队列处于塔间隙（当前子进程已退出、下一塔未启动）：直接请求停止队列
            self._mast_queue_stop = True
            self._append_log("正在停止多塔串行队列...", tag="warning")
            self.status_var.set("状态：正在停止多塔队列")
            return
        should_stop = messagebox.askyesno(
            "停止流程",
            "确定要停止当前自动化流程吗？\n停止后可能需要你手动检查目标软件当前界面状态。",
        )
        if not should_stop:
            return
        if hasattr(self, "stop_button"):
            self.stop_button.config(text="⏳ 正在停止...", state=tk.DISABLED)
        self._append_log("正在停止自动化流程...", tag="warning")
        self.status_var.set("状态：正在停止流程")
        self.current_step_var.set("当前步骤：等待进程退出")
        threading.Thread(target=self._stop_process_worker, daemon=True).start()

    def _stop_process_worker(self):
        process = self.process
        # 多塔队列：请求停止后，队列在当前塔结束后中止（不启动下一塔）
        if getattr(self, "_mast_queue_active", False):
            self._mast_queue_stop = True
        if not process:
            return
        try:
            process.terminate()
        except Exception:
            pass
        deadline = time.time() + 2.0
        while time.time() < deadline:
            if process.poll() is not None:
                return
            time.sleep(0.1)
        try:
            process.kill()
            self.output_queue.put(("line", "[launcher] 已强制结束自动化流程进程。"))
        except Exception as exc:
            self.output_queue.put(("line", f"[launcher] 强制结束进程失败：{exc}"))

    def _refresh_flow_steps(self):
        self.flow_steps = []
        self.flow_step_display_map = {}
        self.flow_packages = []
        target_path = self._get_flow_definition_path()
        effective_payload, effective_path, source_definition_path = load_effective_flow_payload(target_path)
        if not os.path.exists(effective_path):
            self._render_flow_step_list()
            self._render_flow_package_list()
            return
        payload = effective_payload
        if effective_path != target_path:
            source_hint = f"（原链路：{source_definition_path}）" if source_definition_path else ""
            self._append_log(
                f"当前链路文件没有可读取的步骤/流程包，已回退读取流程包仓库：{effective_path}{source_hint}",
                tag="warning",
            )
        raw_steps = payload.get("steps", []) if isinstance(payload, dict) else []
        step_map = {}
        for step in raw_steps:
            if not isinstance(step, dict):
                continue
            step_id = str(step.get("id", "")).strip()
            if step_id:
                step_map[step_id] = step
        seen_step_ids = set()
        for step in raw_steps:
            if not isinstance(step, dict):
                continue
            if not bool(step.get("topLevel", True)):
                continue
            step_id = str(step.get("id", "")).strip()
            if not step_id:
                continue
            self.flow_steps.append({"id": step_id, "name": str(step.get("name", "")).strip(), "source": "top_level"})
            seen_step_ids.add(step_id)
        raw_packages = payload.get("flowPackages", []) if isinstance(payload, dict) else []
        for pkg in raw_packages:
            if not isinstance(pkg, dict):
                continue
            pkg_id = str(pkg.get("id", "")).strip()
            if not pkg_id:
                continue
            self.flow_packages.append({
                "id": pkg_id,
                "name": str(pkg.get("name", pkg_id)).strip(),
                "description": str(pkg.get("description", "")).strip(),
                "stepIds": pkg.get("stepIds", [])
            })
            for child_step_id in pkg.get("stepIds", []) or []:
                child_step_id = str(child_step_id).strip()
                if not child_step_id or child_step_id in seen_step_ids:
                    continue
                child_step = step_map.get(child_step_id, {})
                self.flow_steps.append(
                    {
                        "id": child_step_id,
                        "name": str(child_step.get("name", "")).strip(),
                        "source": "package",
                        "packageId": pkg_id,
                        "packageName": str(pkg.get("name", pkg_id)).strip(),
                    }
                )
                seen_step_ids.add(child_step_id)
        self._apply_saved_step_order()
        self._render_flow_step_list()
        self._render_flow_package_list()

    def _normalize_flow_path_key(self, file_path=None):
        target_path = file_path or self._get_flow_definition_path()
        return os.path.normcase(os.path.normpath(str(target_path or "").strip()))

    def _apply_saved_step_order(self):
        if not self.flow_steps:
            return
        flow_path_key = self._normalize_flow_path_key()
        saved_order = self.step_order_by_flow_path.get(flow_path_key, [])
        if not isinstance(saved_order, list) or not saved_order:
            return
        item_map = {}
        for item in self.flow_steps:
            step_id = str(item.get("id", "")).strip()
            if step_id and step_id not in item_map:
                item_map[step_id] = item
        reordered = []
        seen_step_ids = set()
        for step_id in saved_order:
            normalized_step_id = str(step_id or "").strip()
            if normalized_step_id and normalized_step_id in item_map and normalized_step_id not in seen_step_ids:
                reordered.append(item_map[normalized_step_id])
                seen_step_ids.add(normalized_step_id)
        for item in self.flow_steps:
            step_id = str(item.get("id", "")).strip()
            if step_id and step_id not in seen_step_ids:
                reordered.append(item)
                seen_step_ids.add(step_id)
        self.flow_steps = reordered

    def _persist_current_step_order(self):
        flow_path_key = self._normalize_flow_path_key()
        if not flow_path_key:
            return
        self.step_order_by_flow_path[flow_path_key] = [
            str(item.get("id", "")).strip()
            for item in self.flow_steps
            if str(item.get("id", "")).strip()
        ]

    def _move_selected_steps(self, direction):
        selected_step_ids = self._get_selected_step_ids()
        if not selected_step_ids:
            messagebox.showinfo("提示", "请先勾选一个或多个步骤，再执行上移或下移。")
            return
        normalized_direction = -1 if int(direction or 0) < 0 else 1
        selected_set = set(selected_step_ids)
        moved = False
        if normalized_direction < 0:
            for index in range(1, len(self.flow_steps)):
                current_id = str(self.flow_steps[index].get("id", "")).strip()
                previous_id = str(self.flow_steps[index - 1].get("id", "")).strip()
                if current_id in selected_set and previous_id not in selected_set:
                    self.flow_steps[index - 1], self.flow_steps[index] = self.flow_steps[index], self.flow_steps[index - 1]
                    moved = True
        else:
            for index in range(len(self.flow_steps) - 2, -1, -1):
                current_id = str(self.flow_steps[index].get("id", "")).strip()
                next_id = str(self.flow_steps[index + 1].get("id", "")).strip()
                if current_id in selected_set and next_id not in selected_set:
                    self.flow_steps[index], self.flow_steps[index + 1] = self.flow_steps[index + 1], self.flow_steps[index]
                    moved = True
        if not moved:
            messagebox.showinfo("提示", "当前所选步骤已经在边界位置，无法继续移动。")
            return
        self._persist_current_step_order()
        try:
            self._save_launcher_state()
        except Exception as exc:
            self._append_log(f"保存步骤测试顺序失败：{exc}", tag="warning")
        self._render_flow_step_list()
        direction_text = "上移" if normalized_direction < 0 else "下移"
        moved_text = "，".join(selected_step_ids[:5])
        if len(selected_step_ids) > 5:
            moved_text += " 等"
        self._append_log(f"已{direction_text}步骤测试顺序：{moved_text}", tag="system")
        self.status_var.set(f"状态：已{direction_text}步骤测试顺序")
        self.current_step_var.set(f"当前步骤：可按新顺序执行所选步骤")

    def _render_flow_step_list(self):
        if not hasattr(self, "steps_inner"):
            return
        for child in self.steps_inner.winfo_children():
            child.destroy()
        preserved = dict(self.step_check_vars)
        self.step_check_vars = {}
        self.flow_step_display_map = {}

        # 尝试从最新运行报告中读取步骤执行状态（成功/失败/跳过）
        step_status_map = {}
        try:
            report = getattr(self, "current_run_report", None)
            if not isinstance(report, dict):
                report, _ = self._load_last_run_report()
            if isinstance(report, dict):
                for res in report.get("stepResults", []):
                    if isinstance(res, dict):
                        sid = str(res.get("stepId") or res.get("id") or "").strip()
                        st = str(res.get("status", "")).strip().lower()
                        if sid:
                            step_status_map[sid] = st
        except Exception:
            step_status_map = {}

        status_symbols = {
            "success": "🟢 ",
            "passed": "🟢 ",
            "failed": "🔴 ",
            "error": "🔴 ",
            "skipped": "🟡 ",
            "timeout": "🟡 ",
        }

        query = self.step_filter_var.get().strip().lower() if hasattr(self, "step_filter_var") else ""
        only_selected = bool(self.step_only_selected_var.get()) if hasattr(self, "step_only_selected_var") else False

        rendered_count = 0
        for item in self.flow_steps:
            step_id = item["id"]
            name = item.get("name", "")
            is_new = step_id not in preserved or not isinstance(preserved[step_id], tk.BooleanVar)
            var = tk.BooleanVar(value=False) if is_new else preserved[step_id]
            if is_new:
                try:
                    var.trace_add("write", lambda *_args: self._update_step_selection_count())
                except Exception:
                    pass
            self.step_check_vars[step_id] = var

            if item.get("source") == "package":
                package_name = item.get("packageName") or item.get("packageId") or "未命名流程包"
                base_display = f"[流程包] {package_name} / {step_id}" + (f" | {name}" if name else "")
            else:
                package_name = ""
                base_display = f"{step_id} | {name}" if name else step_id

            # 筛选过滤判断
            if query and (query not in step_id.lower() and query not in name.lower() and query not in package_name.lower()):
                continue
            if only_selected and not var.get():
                continue

            status_key = step_status_map.get(step_id, "")
            dot = status_symbols.get(status_key, "")
            display = f"{dot}{base_display}"

            self.flow_step_display_map[display] = step_id
            self.flow_step_display_map[base_display] = step_id

            tk.Checkbutton(
                self.steps_inner,
                text=display,
                variable=var,
                anchor="w",
                justify=tk.LEFT,
                bg="#fbfdff",
                fg=self.theme["text"],
                activebackground="#fbfdff",
                wraplength=340,
            ).pack(fill=tk.X, anchor="w")
            rendered_count += 1

        if rendered_count == 0 and len(self.flow_steps) > 0:
            tk.Label(
                self.steps_inner,
                text="无匹配步骤（请检查搜索或仅看已选）",
                bg="#fbfdff",
                fg="#9ca3af",
                font=("Microsoft YaHei UI", 9),
            ).pack(pady=16)

        self._update_step_selection_count()

    def _render_flow_package_list(self):
        if not hasattr(self, "flow_package_combo"):
            return
        values = []
        current_label = self.selected_flow_package_var.get().strip()
        for package in self.flow_packages:
            package_id = package["id"]
            package_name = package.get("name", "")
            step_count = len(package.get("stepIds", []) or [])
            values.append(f"{package_id} | {package_name} | {step_count} steps")
        self.flow_package_combo["values"] = values
        if current_label in values:
            self.selected_flow_package_var.set(current_label)
        elif values:
            self.selected_flow_package_var.set(values[0])
        else:
            self.selected_flow_package_var.set("")

    def _get_selected_flow_package(self):
        selected_label = self.selected_flow_package_var.get().strip()
        if not selected_label:
            return None
        package_id = selected_label.split("|", 1)[0].strip()
        for package in self.flow_packages:
            if package.get("id") == package_id:
                return package
        return None

    def _format_flow_step_display(self, item):
        step_id = str(item.get("id", "")).strip()
        name = str(item.get("name", "")).strip()
        if item.get("source") == "package":
            package_name = item.get("packageName") or item.get("packageId") or "未命名流程包"
            return f"[流程包] {package_name} / {step_id}" + (f" | {name}" if name else "")
        return f"{step_id} | {name}" if name else step_id

    def _format_flow_package_display(self, package):
        package_id = str(package.get("id", "")).strip()
        package_name = str(package.get("name", package_id)).strip()
        step_count = len(package.get("stepIds", []) or [])
        return f"{package_id} | {package_name} | {step_count} steps"

    def _prompt_export_flow_scope(self):
        if not self.flow_steps:
            self._refresh_flow_steps()
        step_items = [item for item in self.flow_steps if str(item.get("id", "")).strip()]
        if not step_items:
            messagebox.showinfo("提示", "当前链路文件里没有可导出的步骤。")
            return None

        result = {}
        dialog = tk.Toplevel(self.root)
        dialog.title("选择导出范围")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.configure(bg=self.theme["bg"])
        wt_dpi.geometry(dialog, 760, 560)
        dialog.minsize(wt_dpi.scale(680), wt_dpi.scale(500))

        mode_var = tk.StringVar(value="all")
        selected_step_ids = self._get_selected_step_ids()
        selected_package = self._get_selected_flow_package()

        root_frame = tk.Frame(dialog, bg=self.theme["bg"], padx=16, pady=16)
        root_frame.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            root_frame,
            text="导出流程 Excel",
            bg=self.theme["bg"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            root_frame,
            text="选择这次要导出的范围。当前模式支持全部步骤、按流程包多选导出，以及手工勾选步骤导出。",
            bg=self.theme["bg"],
            fg=self.theme["muted"],
            justify=tk.LEFT,
            wraplength=700,
        ).pack(anchor="w", pady=(4, 10))

        mode_frame = tk.Frame(root_frame, bg=self.theme["card"], padx=12, pady=10, highlightthickness=1, highlightbackground=self.theme["border"])
        mode_frame.pack(fill=tk.X)
        for value, label in (
            ("all", "全部步骤"),
            ("package", "按流程包"),
            ("manual", "手工勾选步骤"),
        ):
            tk.Radiobutton(
                mode_frame,
                text=label,
                value=value,
                variable=mode_var,
                bg=self.theme["card"],
                fg=self.theme["text"],
                activebackground=self.theme["card"],
                anchor="w",
            ).pack(side=tk.LEFT, padx=(0, 18))

        content_holder = tk.Frame(root_frame, bg=self.theme["bg"])
        content_holder.pack(fill=tk.BOTH, expand=True, pady=(10, 0))

        bottom_frame = tk.Frame(root_frame, bg=self.theme["bg"])
        bottom_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=(12, 0))

        summary_var = tk.StringVar(value="将导出当前链路文件中的全部步骤。")
        tk.Label(
            bottom_frame,
            textvariable=summary_var,
            bg=self.theme["bg"],
            fg=self.theme["muted"],
            justify=tk.LEFT,
            wraplength=700,
        ).pack(anchor="w")

        button_row = tk.Frame(bottom_frame, bg=self.theme["bg"])
        button_row.pack(fill=tk.X, pady=(10, 0))

        package_frame = tk.Frame(content_holder, bg=self.theme["card"], padx=12, pady=12, highlightthickness=1, highlightbackground=self.theme["border"])
        tk.Label(
            package_frame,
            text="按流程包导出",
            bg=self.theme["card"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w")
        tk.Label(
            package_frame,
            text="可多选流程包，导出时会按所选流程包内的 stepIds 汇总步骤。",
            bg=self.theme["card"],
            fg=self.theme["muted"],
            justify=tk.LEFT,
            wraplength=660,
        ).pack(anchor="w", pady=(4, 8))
        package_listbox = tk.Listbox(package_frame, selectmode=tk.EXTENDED, exportselection=False, height=8)
        package_listbox.pack(fill=tk.BOTH, expand=False)
        package_display_to_ids = []
        for package in self.flow_packages:
            package_listbox.insert(tk.END, self._format_flow_package_display(package))
            package_display_to_ids.append(str(package.get("id", "")).strip())
        if selected_package:
            selected_package_id = str(selected_package.get("id", "")).strip()
            for index, package_id in enumerate(package_display_to_ids):
                if package_id == selected_package_id:
                    package_listbox.selection_set(index)
                    break
        package_button_row = tk.Frame(package_frame, bg=self.theme["card"])
        package_button_row.pack(fill=tk.X, pady=(8, 0))
        tk.Button(package_button_row, text="全选流程包", command=lambda: package_listbox.selection_set(0, tk.END)).pack(side=tk.LEFT)
        tk.Button(package_button_row, text="清空流程包", command=lambda: package_listbox.selection_clear(0, tk.END)).pack(side=tk.LEFT, padx=(8, 0))

        manual_frame = tk.Frame(content_holder, bg=self.theme["card"], padx=12, pady=12, highlightthickness=1, highlightbackground=self.theme["border"])
        tk.Label(
            manual_frame,
            text="手工勾选步骤导出",
            bg=self.theme["card"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w")
        tk.Label(
            manual_frame,
            text="可多选步骤。若你已经在主界面的步骤区勾选了步骤，这里会自动带入当前勾选结果。",
            bg=self.theme["card"],
            fg=self.theme["muted"],
            justify=tk.LEFT,
            wraplength=660,
        ).pack(anchor="w", pady=(4, 8))
        manual_listbox = tk.Listbox(manual_frame, selectmode=tk.EXTENDED, exportselection=False, height=14)
        manual_listbox.pack(fill=tk.BOTH, expand=True)
        manual_step_ids = []
        selected_step_id_set = set(selected_step_ids)
        for index, item in enumerate(step_items):
            manual_listbox.insert(tk.END, self._format_flow_step_display(item))
            manual_step_id = str(item.get("id", "")).strip()
            manual_step_ids.append(manual_step_id)
            if manual_step_id in selected_step_id_set:
                manual_listbox.selection_set(index)
        manual_button_row = tk.Frame(manual_frame, bg=self.theme["card"])
        manual_button_row.pack(fill=tk.X, pady=(8, 0))
        tk.Button(manual_button_row, text="全选步骤", command=lambda: manual_listbox.selection_set(0, tk.END)).pack(side=tk.LEFT)
        tk.Button(manual_button_row, text="清空步骤", command=lambda: manual_listbox.selection_clear(0, tk.END)).pack(side=tk.LEFT, padx=(8, 0))

        def _update_scope_summary():
            mode = mode_var.get().strip()
            if mode == "package":
                count = len(package_listbox.curselection())
                summary_var.set(f"当前模式：按流程包导出，已选 {count} 个流程包。")
            elif mode == "manual":
                count = len(manual_listbox.curselection())
                summary_var.set(f"当前模式：手工勾选步骤导出，已选 {count} 个步骤。")
            else:
                summary_var.set(f"当前模式：全部步骤导出，共 {len(step_items)} 个步骤。")

        def _refresh_scope_panels(*_args):
            for child in content_holder.winfo_children():
                child.pack_forget()
            current_mode = mode_var.get().strip()
            if current_mode == "package":
                package_frame.pack(fill=tk.BOTH, expand=True)
            elif current_mode == "manual":
                manual_frame.pack(fill=tk.BOTH, expand=True)
            _update_scope_summary()

        mode_var.trace_add("write", _refresh_scope_panels)
        package_listbox.bind("<<ListboxSelect>>", lambda _event: _update_scope_summary())
        manual_listbox.bind("<<ListboxSelect>>", lambda _event: _update_scope_summary())
        _refresh_scope_panels()

        def _confirm():
            mode = mode_var.get().strip()
            if mode == "all":
                result.update({
                    "mode": "all",
                    "step_ids": None,
                    "scope_label": f"全部步骤（{len(step_items)} 个）",
                })
            elif mode == "package":
                selected_package_indices = list(package_listbox.curselection())
                if not selected_package_indices:
                    messagebox.showinfo("提示", "请先选择一个或多个流程包。", parent=dialog)
                    return
                ordered_step_ids = []
                seen_step_ids = set()
                selected_package_names = []
                for index in selected_package_indices:
                    package = self.flow_packages[index]
                    package_id = str(package.get("id", "")).strip()
                    package_name = str(package.get("name", package_id)).strip() or package_id
                    selected_package_names.append(package_name)
                    for step_id in package.get("stepIds", []) or []:
                        normalized_step_id = str(step_id).strip()
                        if normalized_step_id and normalized_step_id not in seen_step_ids:
                            ordered_step_ids.append(normalized_step_id)
                            seen_step_ids.add(normalized_step_id)
                if not ordered_step_ids:
                    messagebox.showinfo("提示", "所选流程包里没有可导出的步骤。", parent=dialog)
                    return
                result.update({
                    "mode": "package",
                    "step_ids": ordered_step_ids,
                    "scope_label": f"流程包导出（{', '.join(selected_package_names)}）",
                })
            else:
                selected_indices = list(manual_listbox.curselection())
                if not selected_indices:
                    messagebox.showinfo("提示", "请先勾选一个或多个步骤。", parent=dialog)
                    return
                ordered_step_ids = [manual_step_ids[index] for index in selected_indices if 0 <= index < len(manual_step_ids)]
                result.update({
                    "mode": "manual",
                    "step_ids": ordered_step_ids,
                    "scope_label": f"手工勾选步骤（{len(ordered_step_ids)} 个）",
                })
            dialog.destroy()

        def _cancel():
            result.clear()
            dialog.destroy()

        tk.Button(
            button_row,
            text="取消",
            command=_cancel,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
        ).pack(side=tk.RIGHT)
        tk.Button(
            button_row,
            text="确认导出",
            command=_confirm,
            bg=self.theme["primary"],
            fg="white",
            activebackground=self.theme["primary_active"],
            activeforeground="white",
        ).pack(side=tk.RIGHT, padx=(0, 8))

        dialog.protocol("WM_DELETE_WINDOW", _cancel)
        dialog.wait_window()
        return result or None

    def _prompt_import_flow_target(self, source_path):
        current_path = self._get_flow_definition_path()
        suggested_dir = os.path.dirname(current_path) if current_path else BASE_DIR
        suggested_name = os.path.splitext(os.path.basename(source_path or DEFAULT_FLOW_XLSX))[0] + ".json"
        default_package_name = self._build_default_import_package_name(source_path)
        default_package_id = self._build_default_import_package_id(source_path)

        result = {}
        dialog = tk.Toplevel(self.root)
        dialog.title("选择导入方式")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.configure(bg=self.theme["bg"])
        wt_dpi.geometry(dialog, 760, 580)
        dialog.minsize(wt_dpi.scale(700), wt_dpi.scale(520))

        save_as_path_var = tk.StringVar(value=os.path.join(suggested_dir, suggested_name))
        package_id_var = tk.StringVar(value=default_package_id)
        package_name_var = tk.StringVar(value=default_package_name)
        package_description_var = tk.StringVar(value=f"由 Excel 导入生成，来源：{os.path.basename(source_path)}")
        summary_var = tk.StringVar(
            value=(
                "覆盖模式：Excel 将直接写入当前链路文件\n"
                f"{current_path}"
            )
        )

        root_frame = tk.Frame(dialog, bg=self.theme["bg"], padx=16, pady=16)
        root_frame.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            root_frame,
            text="导入流程 Excel",
            bg=self.theme["bg"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            root_frame,
            text=(
                "当前导入支持三种方式：\n"
                "1. 覆盖当前链路：直接写到当前选中的链路 JSON。\n"
                "2. 另存为新链路：生成一个新的 JSON，并自动切换为当前链路，方便立刻测试。\n"
                "3. 追加为流程包：把 Excel 内容合并进当前链路，并生成可直接测试的流程包。"
            ),
            bg=self.theme["bg"],
            fg=self.theme["muted"],
            justify=tk.LEFT,
            wraplength=700,
        ).pack(anchor="w", pady=(4, 12))

        info_frame = tk.Frame(
            root_frame,
            bg=self.theme["card"],
            padx=12,
            pady=12,
            highlightthickness=1,
            highlightbackground=self.theme["border"],
        )
        info_frame.pack(fill=tk.X)
        tk.Label(
            info_frame,
            text=f"Excel 文件：{source_path}",
            bg=self.theme["card"],
            fg=self.theme["text"],
            justify=tk.LEFT,
            wraplength=680,
        ).pack(anchor="w")
        tk.Label(
            info_frame,
            text=f"当前链路：{current_path}",
            bg=self.theme["card"],
            fg=self.theme["text"],
            justify=tk.LEFT,
            wraplength=680,
        ).pack(anchor="w", pady=(6, 0))

        save_as_frame = tk.Frame(
            root_frame,
            bg=self.theme["card"],
            padx=12,
            pady=12,
            highlightthickness=1,
            highlightbackground=self.theme["border"],
        )
        save_as_frame.pack(fill=tk.X, pady=(12, 0))
        tk.Label(
            save_as_frame,
            text="另存为新链路文件",
            bg=self.theme["card"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w")
        tk.Label(
            save_as_frame,
            text="建议用于导入新流程或试运行，避免直接覆盖现有稳定链路。",
            bg=self.theme["card"],
            fg=self.theme["muted"],
            justify=tk.LEFT,
            wraplength=680,
        ).pack(anchor="w", pady=(4, 8))

        path_row = tk.Frame(save_as_frame, bg=self.theme["card"])
        path_row.pack(fill=tk.X)
        tk.Entry(path_row, textvariable=save_as_path_var).pack(side=tk.LEFT, fill=tk.X, expand=True)

        def _browse_save_as():
            selected_path = filedialog.asksaveasfilename(
                parent=dialog,
                title="保存为新的流程链路文件",
                initialdir=os.path.dirname(save_as_path_var.get().strip()) or suggested_dir or BASE_DIR,
                initialfile=os.path.basename(save_as_path_var.get().strip()) or suggested_name,
                defaultextension=".json",
                filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
            )
            if selected_path:
                save_as_path_var.set(selected_path)
                summary_var.set(f"另存为模式：Excel 将写入新链路文件\n{selected_path}")

        tk.Button(path_row, text="浏览...", command=_browse_save_as).pack(side=tk.LEFT, padx=(8, 0))

        package_frame = tk.Frame(
            root_frame,
            bg=self.theme["card"],
            padx=12,
            pady=12,
            highlightthickness=1,
            highlightbackground=self.theme["border"],
        )
        package_frame.pack(fill=tk.X, pady=(12, 0))
        tk.Label(
            package_frame,
            text="追加为流程包",
            bg=self.theme["card"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w")
        tk.Label(
            package_frame,
            text=(
                "会把 Excel 追加到当前链路文件中，并在步骤 / 流程包测试区域里立即可选。"
                "如果 Excel 已自带 flow_packages，会保留导入包；若 ID 冲突会自动改名。"
            ),
            bg=self.theme["card"],
            fg=self.theme["muted"],
            justify=tk.LEFT,
            wraplength=680,
        ).pack(anchor="w", pady=(4, 8))

        tk.Label(package_frame, text="流程包 ID", bg=self.theme["card"], fg=self.theme["text"]).pack(anchor="w")
        tk.Entry(package_frame, textvariable=package_id_var).pack(fill=tk.X, pady=(4, 8))
        tk.Label(package_frame, text="流程包名称", bg=self.theme["card"], fg=self.theme["text"]).pack(anchor="w")
        tk.Entry(package_frame, textvariable=package_name_var).pack(fill=tk.X, pady=(4, 8))
        tk.Label(package_frame, text="流程包说明", bg=self.theme["card"], fg=self.theme["text"]).pack(anchor="w")
        tk.Entry(package_frame, textvariable=package_description_var).pack(fill=tk.X, pady=(4, 0))

        tk.Label(
            root_frame,
            textvariable=summary_var,
            bg=self.theme["bg"],
            fg=self.theme["muted"],
            justify=tk.LEFT,
            wraplength=700,
        ).pack(anchor="w", pady=(12, 0))

        button_row = tk.Frame(root_frame, bg=self.theme["bg"])
        button_row.pack(side=tk.BOTTOM, fill=tk.X, pady=(16, 0))

        def _cancel():
            result.clear()
            dialog.destroy()

        def _confirm_overwrite():
            result.update({"mode": "overwrite", "target_path": current_path})
            dialog.destroy()

        def _confirm_save_as():
            target_path = save_as_path_var.get().strip()
            if not target_path:
                messagebox.showinfo("提示", "请先选择新的链路文件保存位置。", parent=dialog)
                return
            result.update({"mode": "save_as", "target_path": target_path})
            dialog.destroy()

        def _confirm_append_package():
            package_id = package_id_var.get().strip()
            package_name = package_name_var.get().strip()
            if not package_id:
                messagebox.showinfo("提示", "请先填写流程包 ID。", parent=dialog)
                return
            if not package_name:
                messagebox.showinfo("提示", "请先填写流程包名称。", parent=dialog)
                return
            result.update(
                {
                    "mode": "append_package",
                    "target_path": current_path,
                    "package_id": package_id,
                    "package_name": package_name,
                    "package_description": package_description_var.get().strip(),
                }
            )
            dialog.destroy()

        tk.Button(
            button_row,
            text="取消",
            command=_cancel,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
        ).pack(side=tk.RIGHT)
        tk.Button(
            button_row,
            text="另存为新链路",
            command=_confirm_save_as,
            bg=self.theme["primary"],
            fg="white",
            activebackground=self.theme["primary_active"],
            activeforeground="white",
        ).pack(side=tk.RIGHT, padx=(0, 8))
        tk.Button(
            button_row,
            text="追加为流程包",
            command=_confirm_append_package,
        ).pack(side=tk.RIGHT, padx=(0, 8))
        tk.Button(
            button_row,
            text="覆盖当前链路",
            command=_confirm_overwrite,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        dialog.protocol("WM_DELETE_WINDOW", _cancel)
        dialog.wait_window()
        return result or None

    def _build_default_import_package_name(self, source_path):
        source_name = os.path.splitext(os.path.basename(source_path or DEFAULT_FLOW_XLSX))[0].strip()
        return source_name or "导入流程包"

    def _build_default_import_package_id(self, source_path):
        raw_name = self._build_default_import_package_name(source_path)
        chars = []
        last_was_separator = False
        for char in raw_name:
            if char.isalnum():
                chars.append(char.lower())
                last_was_separator = False
                continue
            if last_was_separator:
                continue
            chars.append("_")
            last_was_separator = True
        normalized = "".join(chars).strip("_")
        return f"pkg_{normalized or 'imported'}"

    def _ensure_unique_identifier(self, preferred_id, used_ids, fallback_prefix):
        base_id = str(preferred_id).strip() or str(fallback_prefix).strip() or "item"
        if base_id not in used_ids:
            used_ids.add(base_id)
            return base_id
        suffix = 2
        while True:
            candidate = f"{base_id}_{suffix}"
            if candidate not in used_ids:
                used_ids.add(candidate)
                return candidate
            suffix += 1

    def _merge_runtime_config_for_import(self, current_runtime, imported_runtime):
        merged = dict(current_runtime or {})
        imported_runtime = imported_runtime if isinstance(imported_runtime, dict) else {}
        for key, value in imported_runtime.items():
            current_value = str(merged.get(key, "")).strip()
            imported_value = str(value).strip()
            if not current_value and imported_value:
                merged[key] = imported_value
        return merged

    def _prepare_imported_payload_for_package(self, imported_payload, source_path, target_payload, package_options):
        normalized_import = _normalize_flow_payload(imported_payload)
        imported_steps = json.loads(json.dumps(normalized_import.get("steps", []), ensure_ascii=False))
        imported_packages = json.loads(json.dumps(normalized_import.get("flowPackages", []), ensure_ascii=False))
        if not imported_steps:
            raise ValueError("导入的 Excel 中没有可追加的步骤。")

        package_options = package_options if isinstance(package_options, dict) else {}
        default_package_id = str(package_options.get("package_id", "")).strip() or self._build_default_import_package_id(source_path)
        default_package_name = str(package_options.get("package_name", "")).strip() or self._build_default_import_package_name(source_path)
        default_package_description = (
            str(package_options.get("package_description", "")).strip()
            or f"由 Excel 导入生成，来源：{os.path.basename(source_path)}"
        )

        used_step_ids = {
            str(step.get("id", "")).strip()
            for step in target_payload.get("steps", [])
            if isinstance(step, dict) and str(step.get("id", "")).strip()
        }
        used_package_ids = {
            str(package.get("id", "")).strip()
            for package in target_payload.get("flowPackages", [])
            if isinstance(package, dict) and str(package.get("id", "")).strip()
        }

        step_id_map = {}
        for index, step in enumerate(imported_steps, start=1):
            original_step_id = str(step.get("id", "")).strip()
            fallback_step_id = f"{default_package_id}_step_{index}"
            unique_step_id = self._ensure_unique_identifier(original_step_id or fallback_step_id, used_step_ids, fallback_step_id)
            step["id"] = unique_step_id
            if original_step_id:
                step_id_map[original_step_id] = unique_step_id

        package_id_map = {}
        prepared_packages = []
        if imported_packages:
            multiple_packages = len(imported_packages) > 1
            for index, package in enumerate(imported_packages, start=1):
                original_package_id = str(package.get("id", "")).strip()
                fallback_package_id = f"{default_package_id}_{index}" if multiple_packages else default_package_id
                preferred_package_id = original_package_id or fallback_package_id
                if not multiple_packages:
                    preferred_package_id = str(package_options.get("package_id", "")).strip() or preferred_package_id
                unique_package_id = self._ensure_unique_identifier(preferred_package_id, used_package_ids, fallback_package_id)
                package_id_map[original_package_id] = unique_package_id

                package_name = str(package.get("name", "")).strip() or unique_package_id
                package_description = str(package.get("description", "")).strip()
                if not multiple_packages:
                    package_name = str(package_options.get("package_name", "")).strip() or package_name
                    package_description = str(package_options.get("package_description", "")).strip() or package_description

                prepared_packages.append(
                    {
                        "id": unique_package_id,
                        "name": package_name or unique_package_id,
                        "description": package_description or default_package_description,
                        "stepIds": [
                            step_id_map.get(str(step_id).strip(), str(step_id).strip())
                            for step_id in (package.get("stepIds") or [])
                            if str(step_id).strip()
                        ],
                    }
                )
        else:
            synthesized_package_id = self._ensure_unique_identifier(default_package_id, used_package_ids, default_package_id)
            prepared_packages.append(
                {
                    "id": synthesized_package_id,
                    "name": default_package_name or synthesized_package_id,
                    "description": default_package_description,
                    "stepIds": [str(step.get("id", "")).strip() for step in imported_steps if str(step.get("id", "")).strip()],
                }
            )

        for step in imported_steps:
            package_ref = str(step.get("packageRef", "")).strip()
            if package_ref and package_ref in package_id_map:
                step["packageRef"] = package_id_map[package_ref]

        step_ids_by_package_ref = {}
        for step in imported_steps:
            package_ref = str(step.get("packageRef", "")).strip()
            step_id = str(step.get("id", "")).strip()
            if package_ref and step_id:
                step_ids_by_package_ref.setdefault(package_ref, []).append(step_id)

        for package in prepared_packages:
            package_id = str(package.get("id", "")).strip()
            step_ids = [str(step_id).strip() for step_id in (package.get("stepIds") or []) if str(step_id).strip()]
            if not step_ids:
                step_ids = step_ids_by_package_ref.get(package_id, [])
            if not step_ids and len(prepared_packages) == 1:
                step_ids = [str(step.get("id", "")).strip() for step in imported_steps if str(step.get("id", "")).strip()]
            package["stepIds"] = step_ids

        return {
            "steps": imported_steps,
            "flowPackages": prepared_packages,
            "packageLabels": [self._format_flow_package_display(package) for package in prepared_packages],
        }

    def _append_imported_excel_as_package(self, source_path, target_path, package_options, imported_payload=None):
        imported_payload = imported_payload if isinstance(imported_payload, dict) else load_flow_payload_from_excel(source_path)
        target_payload, _target_error = load_json_file(target_path)
        target_payload = target_payload if isinstance(target_payload, dict) else {}
        normalized_target = _normalize_flow_payload(target_payload)
        prepared_payload = self._prepare_imported_payload_for_package(
            imported_payload,
            source_path,
            normalized_target,
            package_options,
        )

        merged_payload = json.loads(json.dumps(target_payload, ensure_ascii=False)) if isinstance(target_payload, dict) else {}
        merged_payload["version"] = str(merged_payload.get("version", "")).strip() or str(imported_payload.get("version", "")).strip() or "1.0"
        merged_payload["project"] = str(merged_payload.get("project", "")).strip() or str(imported_payload.get("project", "")).strip() or "WT_Automation"
        merged_payload["description"] = (
            str(merged_payload.get("description", "")).strip()
            or str(imported_payload.get("description", "")).strip()
            or "WT 自动化流程定义"
        )
        merged_payload["lastUpdated"] = datetime.now().isoformat(timespec="seconds")
        merged_payload["runtimeConfig"] = self._merge_runtime_config_for_import(
            normalized_target.get("runtimeConfig", {}),
            imported_payload.get("runtimeConfig", {}),
        )
        merged_payload["flowPackages"] = list(normalized_target.get("flowPackages", [])) + prepared_payload["flowPackages"]
        merged_payload["steps"] = list(normalized_target.get("steps", [])) + prepared_payload["steps"]

        validation_errors = validate_flow_definition(merged_payload)
        if validation_errors:
            raise ValueError("导入后的链路校验未通过：\n- " + "\n- ".join(validation_errors[:12]))

        save_json_file(target_path, merged_payload)
        return prepared_payload

    def _show_text_report_dialog(self, title, summary_text, detail_text):
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        wt_dpi.geometry(dialog, 860, 640)
        dialog.minsize(wt_dpi.scale(720), wt_dpi.scale(520))
        dialog.configure(bg=self.theme["bg"])
        dialog.transient(self.root)
        try:
            dialog.grab_set()
        except Exception:
            pass

        container = tk.Frame(dialog, bg=self.theme["bg"], padx=16, pady=16)
        container.pack(fill=tk.BOTH, expand=True)
        tk.Label(
            container,
            text=title,
            bg=self.theme["bg"],
            fg=self.theme["text"],
            font=("Microsoft YaHei UI", 11, "bold"),
            anchor="w",
            justify=tk.LEFT,
        ).pack(fill=tk.X)
        tk.Label(
            container,
            text=summary_text,
            bg=self.theme["bg"],
            fg=self.theme["muted"],
            justify=tk.LEFT,
            anchor="w",
            wraplength=800,
        ).pack(fill=tk.X, pady=(6, 12))

        text_frame = tk.Frame(
            container,
            bg=self.theme["card"],
            highlightthickness=1,
            highlightbackground=self.theme["border"],
        )
        text_frame.pack(fill=tk.BOTH, expand=True)
        report_text = tk.Text(
            text_frame,
            wrap=tk.WORD,
            font=("Consolas", 10),
            bg="#fbfdff",
            fg=self.theme["text"],
            relief=tk.FLAT,
            bd=0,
            padx=10,
            pady=10,
            insertbackground=self.theme["text"],
        )
        report_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        report_scrollbar = tk.Scrollbar(text_frame, command=report_text.yview, relief=tk.FLAT)
        report_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        report_text.config(yscrollcommand=report_scrollbar.set)
        report_text.insert("1.0", detail_text or "")
        report_text.config(state=tk.DISABLED)

        button_row = tk.Frame(container, bg=self.theme["bg"])
        button_row.pack(fill=tk.X, pady=(12, 0))

        def _copy_report():
            report_body = detail_text or ""
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(report_body)
                self._append_log("已复制回灌审计报告到剪贴板", tag="system")
            except Exception as exc:
                messagebox.showerror("复制失败", f"复制审计报告失败：\n{exc}", parent=dialog)

        tk.Button(
            button_row,
            text="复制报告",
            command=_copy_report,
            bg=self.theme["secondary"],
            activebackground=self.theme["secondary_active"],
        ).pack(side=tk.RIGHT, padx=(8, 0))
        tk.Button(
            button_row,
            text="关闭",
            command=dialog.destroy,
            bg=self.theme["primary"],
            fg="white",
            activebackground=self.theme["primary_active"],
            activeforeground="white",
        ).pack(side=tk.RIGHT)

        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        dialog.wait_window()

    def _show_roundtrip_audit_result(self, audit_result, source_path, target_path, import_mode, mode_label):
        if not isinstance(audit_result, dict):
            return
        baseline_path = str(audit_result.get("baselinePath", "")).strip()
        candidate_label = str(audit_result.get("candidateLabel", "")).strip() or os.path.basename(source_path)
        baseline_hint = f"\n审计基线：{baseline_path}" if baseline_path else ""
        if not audit_result.get("available"):
            reason = str(audit_result.get("reason", "")).strip() or "缺少基线信息，未执行关键回灌字段审计。"
            summary_text = (
                f"导入方式：{mode_label}\n"
                f"Excel：{source_path}\n"
                f"目标链路：{target_path}\n"
                f"结果：导入已完成，但自动回灌审计未执行。{baseline_hint}"
            )
            report_text = str(audit_result.get("report", "")).strip() or reason
            self._append_log(f"导入完成，但回灌审计未执行：{reason}", tag="warning")
            self._show_text_report_dialog("导入完成：回灌审计未执行", summary_text, report_text)
            return
        if audit_result.get("hasIssues"):
            issue_count = len(audit_result.get("issues", []) or [])
            summary_text = (
                f"导入方式：{mode_label}\n"
                f"Excel：{source_path}\n"
                f"目标链路：{target_path}\n"
                f"结果：检测到 {issue_count} 项关键回灌字段差异。{baseline_hint}\n"
                f"对比结果：{candidate_label}"
            )
            self._append_log(
                f"导入完成，但回灌审计发现 {issue_count} 项差异：{source_path} -> {target_path}",
                tag="warning",
            )
            self._show_text_report_dialog(
                "导入完成：发现回灌差异",
                summary_text,
                str(audit_result.get("report", "")).strip(),
            )
            return
        self._append_log(
            f"导入完成，关键回灌字段检查通过：{source_path} -> {target_path}",
            tag="success",
        )
        messagebox.showinfo(
            "导入完成",
            "导入完成，关键回灌字段检查通过。\n"
            f"导入方式：{mode_label}\n"
            f"Excel：{source_path}\n"
            f"目标链路：{target_path}{baseline_hint}",
        )

    def _sync_flow_package_registry_for_definition(self, file_path):
        payload, error = load_json_file(file_path)
        if error:
            raise ValueError(error)
        if not isinstance(payload, dict):
            raise ValueError(f"链路文件结构无效：{file_path}")
        sync_flow_package_registry(
            file_path,
            payload.get("runtimeConfig", {}),
            payload.get("flowPackages", []),
            payload.get("steps", []),
        )

    def select_flow_definition_file(self):
        current_path = self._get_flow_definition_path()
        file_path = filedialog.askopenfilename(
            title="加载流程链路文件",
            initialdir=os.path.dirname(current_path) if current_path else BASE_DIR,
            initialfile=os.path.basename(current_path) if current_path else os.path.basename(FLOW_DEFINITION_FILE),
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
        )
        if not file_path:
            return
        self.flow_definition_path_var.set(file_path)
        try:
            self._save_launcher_state()
        except Exception as exc:
            self._append_log(f"保存当前链路文件状态失败：{exc}", tag="warning")
        self._refresh_flow_steps()
        self._refresh_config_summary()
        self._append_log(f"已加载流程链路文件：{file_path}", tag="system")
        self.status_var.set("状态：流程链路文件已加载")
        self.current_step_var.set("当前步骤：可直接测试所选链路文件中的步骤和流程包")

    def _set_all_step_checks(self, value):
        for var in self.step_check_vars.values():
            try:
                var.set(bool(value))
            except Exception:
                pass
        self._update_step_selection_count()

    def _invert_step_checks(self):
        """反选所有步骤的勾选状态。"""
        for var in self.step_check_vars.values():
            try:
                var.set(not bool(var.get()))
            except Exception:
                pass
        self._update_step_selection_count()

    def _select_failed_step_checks(self):
        """仅勾选上一次运行中失败、异常或跳过的步骤。"""
        report, _ = self._load_last_run_report()
        failed_step_ids = set()
        if isinstance(report, dict):
            results = report.get("stepResults", [])
            for res in results:
                if isinstance(res, dict) and str(res.get("status", "")).lower() in ("failed", "error", "skipped", "timeout"):
                    sid = str(res.get("stepId") or res.get("id") or "")
                    if sid:
                        failed_step_ids.add(sid)
        if not failed_step_ids:
            self._append_log("最近一次运行报告中未检测到失败步骤，或尚未生成运行报告。", tag="info")
            messagebox.showinfo("提示", "未检测到最近一次运行的失败步骤记录。", parent=self.root)
            return
        matched = 0
        for step_id, var in self.step_check_vars.items():
            is_failed = str(step_id) in failed_step_ids
            var.set(is_failed)
            if is_failed:
                matched += 1
        self._update_step_selection_count()
        self._append_log(f"已根据最近一次运行报告自动勾选 {matched} 个失败步骤。", tag="system")

    def _update_step_selection_count(self):
        """动态更新步骤列表工具栏上的已选计数徽标。"""
        total = len(self.step_check_vars)
        selected = sum(1 for v in self.step_check_vars.values() if hasattr(v, "get") and bool(v.get()))
        query = (self.step_filter_var.get().strip() if hasattr(self, "step_filter_var") else "")
        only_selected = (bool(self.step_only_selected_var.get()) if hasattr(self, "step_only_selected_var") else False)
        if hasattr(self, "step_selection_count_var"):
            if query or only_selected:
                self.step_selection_count_var.set(f"已选 {selected}/{total} 步 (过滤中)")
            else:
                self.step_selection_count_var.set(f"已选 {selected}/{total} 步")

    def select_step_range(self, start_index, end_index, mode="replace"):
        """按步骤序号闭区间进行批量范围选择。"""
        if not self.flow_steps:
            return 0
        total = len(self.flow_steps)
        start_index = max(0, min(total - 1, int(start_index)))
        end_index = max(0, min(total - 1, int(end_index)))
        low = min(start_index, end_index)
        high = max(start_index, end_index)
        target_ids = {str(self.flow_steps[i].get("id", "")).strip() for i in range(low, high + 1)}
        if mode == "replace":
            for sid, var in self.step_check_vars.items():
                var.set(sid in target_ids)
        else:
            for sid in target_ids:
                if sid in self.step_check_vars:
                    self.step_check_vars[sid].set(True)
        self._update_step_selection_count()
        return len(target_ids)

    def open_step_range_selector_dialog(self):
        """弹出范围选择器对话框，支持闭区间起止选择与模式切换。"""
        if not self.flow_steps:
            messagebox.showinfo("提示", "当前链路暂无可用步骤。", parent=self.root)
            return

        dialog = tk.Toplevel(self.root)
        dialog.title("步骤范围选择器")
        dialog.geometry("480x280")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.grab_set()

        try:
            dialog.update_idletasks()
            w = dialog.winfo_width()
            h = dialog.winfo_height()
            x = self.root.winfo_x() + max(0, (self.root.winfo_width() - w) // 2)
            y = self.root.winfo_y() + max(0, (self.root.winfo_height() - h) // 2)
            dialog.geometry(f"+{x}+{y}")
        except Exception:
            pass

        content = tk.Frame(dialog, padx=16, pady=16)
        content.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            content,
            text="选择起始与结束步骤（闭区间），将批量设置勾选状态：",
            font=("Microsoft YaHei UI", 9, "bold"),
            fg=self.theme.get("primary", "#1e40af"),
        ).pack(anchor="w", pady=(0, 12))

        step_options = []
        for idx, s in enumerate(self.flow_steps):
            sid = s.get("id", "")
            sname = s.get("name", "")
            step_options.append(f"{idx + 1}. {sid}" + (f" | {sname}" if sname else ""))

        # 起始步骤
        row_start = tk.Frame(content)
        row_start.pack(fill=tk.X, pady=4)
        tk.Label(row_start, text="起始步骤:", width=10, anchor="w", font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT)
        start_combo = ttk.Combobox(row_start, values=step_options, state="readonly", width=38)
        start_combo.current(0)
        start_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # 结束步骤
        row_end = tk.Frame(content)
        row_end.pack(fill=tk.X, pady=4)
        tk.Label(row_end, text="结束步骤:", width=10, anchor="w", font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT)
        end_combo = ttk.Combobox(row_end, values=step_options, state="readonly", width=38)
        end_combo.current(len(step_options) - 1)
        end_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # 模式选择
        row_mode = tk.Frame(content)
        row_mode.pack(fill=tk.X, pady=8)
        tk.Label(row_mode, text="勾选模式:", width=10, anchor="w", font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT)
        mode_var = tk.StringVar(value="replace")
        tk.Radiobutton(
            row_mode,
            text="替换当前勾选",
            variable=mode_var,
            value="replace",
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.LEFT, padx=(0, 12))
        tk.Radiobutton(
            row_mode,
            text="追加到当前勾选",
            variable=mode_var,
            value="append",
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.LEFT)

        # 底部按钮
        btn_box = tk.Frame(content)
        btn_box.pack(fill=tk.X, pady=(16, 0))

        def _on_confirm():
            s_idx = start_combo.current()
            e_idx = end_combo.current()
            if s_idx < 0 or e_idx < 0:
                messagebox.showwarning("提示", "请选择有效的起始与结束步骤。", parent=dialog)
                return
            count = self.select_step_range(s_idx, e_idx, mode=mode_var.get())
            low = min(s_idx, e_idx) + 1
            high = max(s_idx, e_idx) + 1
            self._append_log(f"已按范围勾选第 {low} 至 {high} 步（共 {count} 步）。", tag="system")
            dialog.destroy()

        tk.Button(
            btn_box,
            text="取消",
            command=dialog.destroy,
            font=("Microsoft YaHei UI", 9),
            padx=12,
            pady=4,
        ).pack(side=tk.RIGHT, padx=(8, 0))

        tk.Button(
            btn_box,
            text="✔ 确定勾选",
            command=_on_confirm,
            bg=self.theme["primary"],
            fg="#ffffff",
            activebackground=self.theme.get("primary_active", "#1d4ed8"),
            activeforeground="#ffffff",
            font=("Microsoft YaHei UI", 9, "bold"),
            relief=tk.FLAT,
            padx=14,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.RIGHT)

    def _get_selected_step_ids(self):
        selected = []
        for item in self.flow_steps:
            step_id = item["id"]
            var = self.step_check_vars.get(step_id)
            if var is not None and bool(var.get()):
                selected.append(step_id)
        return selected

    def start_selected_steps(self):
        step_ids = self._get_selected_step_ids()
        if not step_ids:
            messagebox.showinfo("提示", "请先在步骤列表中选择一个或多个步骤。")
            return
        extra_args = ["--steps", ",".join(step_ids)]
        if self.skip_setup_var.get():
            extra_args.append("--skip-setup")
        self._launch_automation(extra_args, banner=f"========== 启动步骤测试：{','.join(step_ids)} ==========")

    def start_from_selected_step(self):
        step_ids = self._get_selected_step_ids()
        if not step_ids:
            messagebox.showinfo("提示", "请先在步骤列表中选择一个步骤。")
            return
        start_step = step_ids[0]
        extra_args = ["--from-step", start_step]
        if self.skip_setup_var.get():
            extra_args.append("--skip-setup")
        self._launch_automation(extra_args, banner=f"========== 从步骤开始执行：{start_step} ==========")

    def _load_fresh_flow_package(self, package_id):
        """从磁盘实时读取流程包定义，避免使用内存中可能陈旧的 stepIds。"""
        try:
            payload, _effective_path, _source_definition_path = load_effective_flow_payload(
                self._get_flow_definition_path()
            )
            raw_packages = payload.get("flowPackages", []) if isinstance(payload, dict) else []
            for pkg in raw_packages:
                if not isinstance(pkg, dict):
                    continue
                if str(pkg.get("id", "")).strip() == package_id:
                    return pkg
        except Exception as exc:
            self._append_log(f"读取最新流程包定义失败，回退内存数据：{exc}", tag="warning")
        return None

    def start_selected_flow_package(self):
        package = self._get_selected_flow_package()
        if not package:
            messagebox.showinfo("提示", "请先选择一个流程包。")
            return
        package_id = str(package.get("id", "")).strip()
        fresh_package = self._load_fresh_flow_package(package_id)
        if fresh_package is not None:
            step_ids = [str(item).strip() for item in (fresh_package.get("stepIds") or []) if str(item).strip()]
            if step_ids:
                package = fresh_package
            else:
                self._append_log(
                    f"最新流程包 {package_id} 的 stepIds 为空，仍使用内存数据",
                    tag="warning",
                )
        else:
            self._append_log(
                f"未在磁盘找到流程包 {package_id}，仍使用内存数据启动",
                tag="warning",
            )
        step_ids = [str(item).strip() for item in (package.get("stepIds") or []) if str(item).strip()]
        if not step_ids:
            messagebox.showinfo("提示", f"流程包 {package_id} 里还没有可测试的步骤。")
            return
        extra_args = ["--steps", ",".join(step_ids)]
        if self.skip_setup_var.get():
            extra_args.append("--skip-setup")
        package_name = package.get("name") or package_id
        self._launch_automation(
            extra_args,
            banner=f"========== 启动流程包测试：{package_name} ({package_id}) ==========",
        )

    def open_mup_send_console(self):
        """打开 MUP 发送控制台（CFD 重算 / 综合发送的 GUI 入口）。

        用当前解释器起独立进程（与总控台同一 Python，依赖一致），
        无窗口启动，不阻塞总控台。控制台自身的默认模式是 dry-run。
        """
        script = os.path.join(BASE_DIR, "mup_send_console.py")
        if not os.path.exists(script):
            messagebox.showerror(
                "打开失败",
                f"未找到 MUP 发送控制台脚本：\n{script}",
            )
            return
        try:
            subprocess.Popen(
                [sys.executable, script],
                cwd=BASE_DIR,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._append_log("已打开 MUP 发送控制台。", tag="success")
            self.status_var.set("状态：MUP 发送控制台已启动")
            self.current_step_var.set("当前步骤：在发送控制台里选择 CFD / 综合并先做 dry-run")
        except Exception as exc:
            messagebox.showerror("打开失败", f"启动 MUP 发送控制台失败：\n{exc}")
            self._append_log(f"启动 MUP 发送控制台失败：{exc}", tag="error")

    def open_template_builder(self):
        existing = getattr(self, "_template_builder_process", None)
        if existing is not None and existing.poll() is None:
            self._append_log("模板制作器已经在运行中，请勿重复打开。", tag="warning")
            return
        if not os.path.exists(TEMPLATE_BUILDER_SCRIPT):
            messagebox.showerror("打开失败", f"未找到模板制作脚本：\n{TEMPLATE_BUILDER_SCRIPT}")
            return
        missing_modules = self._get_missing_template_builder_modules()
        if missing_modules:
            missing_text = "、".join(missing_modules)
            install_hint = f'py -3.11 -m pip install {" ".join(self._map_module_to_package_name(name) for name in missing_modules)}'
            message = (
                "模板制作器启动失败，当前环境缺少以下依赖：\n"
                f"{missing_text}\n\n"
                f"建议安装命令：\n{install_hint}"
            )
            messagebox.showerror("依赖缺失", message)
            self._append_log(message, tag="error")
            self.status_var.set("状态：模板制作器启动失败")
            self.current_step_var.set("当前步骤：缺少模板制作器依赖")
            return

        try:
            builder_process = subprocess.Popen(
                [sys.executable, TEMPLATE_BUILDER_SCRIPT],
                cwd=BASE_DIR,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._template_builder_process = builder_process
        except Exception as exc:
            messagebox.showerror("打开失败", f"启动模板制作器失败：\n{exc}")
            self._append_log(f"启动模板制作器失败：{exc}", tag="error")
            return

        self.root.after(1200, lambda: self._check_template_builder_startup(builder_process))

    def _get_missing_template_builder_modules(self):
        required_modules = ["cv2", "numpy", "PIL"]
        return [module_name for module_name in required_modules if importlib.util.find_spec(module_name) is None]

    def _map_module_to_package_name(self, module_name):
        package_map = {
            "cv2": "opencv-python",
            "PIL": "Pillow",
        }
        return package_map.get(module_name, module_name)

    def _check_template_builder_startup(self, process):
        return_code = process.poll()
        if return_code is None:
            self._append_log("已打开模板制作器。", tag="system")
            self.status_var.set("状态：模板制作器已启动")
            self.current_step_var.set("当前步骤：模板制作器运行中")
            return

        stdout, stderr = process.communicate()
        error_output = (stderr or stdout or "").strip()
        if not error_output:
            error_output = f"模板制作器已退出，退出码：{return_code}"

        messagebox.showerror("打开失败", f"模板制作器未能正常启动：\n{error_output}")
        self._append_log(f"模板制作器启动失败：{error_output}", tag="error")
        self.status_var.set("状态：模板制作器启动失败")
        self.current_step_var.set("当前步骤：请检查模板制作器依赖或启动日志")

    def open_control_import_standalone(self):
        """直接打开导入控件界面（独立窗口，不加载流程编辑器）"""
        existing = getattr(self, "_control_import_process", None)
        if existing is not None and existing.poll() is None:
            self._append_log("导入控件窗口已经在运行中，请勿重复打开。", tag="warning")
            return
        if not os.path.exists(FLOW_EDITOR_SCRIPT):
            messagebox.showerror("打开失败", f"未找到流程链路编辑器：\n{FLOW_EDITOR_SCRIPT}")
            return

        try:
            if os.path.exists(FLOW_EDITOR_STARTUP_SIGNAL):
                os.remove(FLOW_EDITOR_STARTUP_SIGNAL)
        except OSError:
            pass

        try:
            editor_process = subprocess.Popen(
                [sys.executable, FLOW_EDITOR_SCRIPT, "--startup-ping", FLOW_EDITOR_STARTUP_SIGNAL, "--control-library-standalone"],
                cwd=BASE_DIR,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._control_import_process = editor_process
        except Exception as exc:
            messagebox.showerror("打开失败", f"启动导入控件失败：\n{exc}")
            self._append_log(f"启动导入控件失败：{exc}", tag="error")
            return

        self.root.after(1600, lambda: self._check_control_import_standalone_startup(editor_process))

    def _check_control_import_standalone_startup(self, process):
        if os.path.exists(FLOW_EDITOR_STARTUP_SIGNAL):
            self._append_log("已打开导入控件。", tag="system")
            self.status_var.set("状态：导入控件已启动")
            self.current_step_var.set("当前步骤：可查看/导入控件库中的控件")
            return

        return_code = process.poll()
        if return_code is None:
            # 日志去重：进程存活期间的反复轮询不再刷屏，只提示一次"等待窗口就绪"
            # （启动本身需扫描控件库文件，可能耗时数秒）。
            if not getattr(self, "_control_import_wait_logged", False):
                self._append_log("导入控件进程已启动，正在等待窗口就绪。", tag="system")
                self._control_import_wait_logged = True
            self.status_var.set("状态：导入控件启动中")
            self.current_step_var.set("当前步骤：等待导入控件窗口就绪")
            self.root.after(1000, lambda: self._check_control_import_standalone_startup(process))
            return

        error_output = ""
        if not error_output:
            error_output = f"导入控件已退出，退出码：{return_code}"

        messagebox.showerror("打开失败", f"导入控件未能正常启动：\n{error_output}")
        self._append_log(f"导入控件启动失败：{error_output}", tag="error")
        self.status_var.set("状态：导入控件启动失败")
        self.current_step_var.set("当前步骤：请检查流程编辑器启动日志")

    def _new_launcher_subprocess_log_path(self, name):
        log_dir = os.path.join(BASE_DIR, "logs")
        os.makedirs(log_dir, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return os.path.join(log_dir, "launcher_{}_{}.log".format(name, timestamp))

    def _open_launcher_subprocess_log(self, name):
        log_path = self._new_launcher_subprocess_log_path(name)
        log_handle = open(log_path, "a", encoding="utf-8", errors="ignore")
        self._launcher_subprocess_log_handles.append(log_handle)
        return log_path, log_handle

    def open_control_map_builder(self):
        """打开控件库采集器（用于采集新窗口的控件信息）"""
        existing = getattr(self, "_control_map_builder_process", None)
        if existing is not None and existing.poll() is None:
            self._append_log("控件库采集器已经在运行中，请勿重复打开。", tag="warning")
            return
        if not os.path.exists(CONTROL_MAP_BUILDER_SCRIPT):
            messagebox.showerror("打开失败", f"未找到控件库采集器：\n{CONTROL_MAP_BUILDER_SCRIPT}")
            return

        log_handle = None
        try:
            log_path, log_handle = self._open_launcher_subprocess_log("control_map_builder")
            builder_process = subprocess.Popen(
                [sys.executable, CONTROL_MAP_BUILDER_SCRIPT],
                cwd=BASE_DIR,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._control_map_builder_process = builder_process
        except Exception as exc:
            if log_handle is not None:
                try:
                    log_handle.close()
                except OSError:
                    pass
                try:
                    self._launcher_subprocess_log_handles.remove(log_handle)
                except ValueError:
                    pass
            messagebox.showerror("打开失败", f"启动控件库采集器失败：\n{exc}")
            self._append_log(f"启动控件库采集器失败：{exc}", tag="error")
            return

        self.root.after(1200, lambda: self._check_control_map_builder_startup(builder_process, log_path))

    def _check_control_map_builder_startup(self, process, log_path=None):
        return_code = process.poll()
        if return_code is None:
            self._append_log("已打开控件库采集器。", tag="system")
            self.status_var.set("状态：控件库采集器已启动")
            self.current_step_var.set("当前步骤：可扫描窗口控件树并保存控件库")
            return

        error_output = _read_log_tail(log_path)
        if not error_output:
            error_output = f"控件库采集器已退出，退出码：{return_code}"

        messagebox.showerror("打开失败", f"控件库采集器未能正常启动：\n{error_output}")
        self._append_log(f"控件库采集器启动失败：{error_output}", tag="error")
        self.status_var.set("状态：控件库采集器启动失败")
        self.current_step_var.set("当前步骤：请检查控件库采集器依赖或启动日志")

    def open_live_detector(self):
        """打开实时控件检测器 - 鼠标悬停时自动捕获控件并匹配控件库"""
        existing = getattr(self, "_live_detector_window", None)
        if existing is not None:
            try:
                if existing.window.winfo_exists():
                    existing.window.deiconify()
                    existing.window.lift()
                    return
            except Exception:
                self._live_detector_window = None
        try:
            from control_live_detector import ControlLiveDetectorWindow
            
            # 创建检测器窗口
            detector = ControlLiveDetectorWindow(self.root)
            self._live_detector_window = detector
            detector.window.protocol("WM_DELETE_WINDOW", detector.on_close)
            self._append_log("已打开实时控件检测器。", tag="system")
            self.status_var.set("状态：实时控件检测器已启动")
            self.current_step_var.set("当前步骤：将鼠标移到目标软件上，自动捕获并匹配控件")
        except ImportError as exc:
            messagebox.showerror("打开失败", f"缺少实时检测器依赖：\n{exc}", parent=self.root)
            self._append_log(f"打开实时控件检测器失败：{exc}", tag="error")
        except Exception as exc:
            # UI 构建失败（如 TclError）也要明确提示，避免只剩一个空窗口
            messagebox.showerror("打开失败", f"实时检测器初始化失败：\n{exc}", parent=self.root)
            self._append_log(f"实时控件检测器初始化失败：{exc}", tag="error")

    def open_step_in_flow_editor(self, step_id=None):
        """在流程链路编辑器中打开并聚焦特定步骤。"""
        if not step_id:
            item = self._get_current_selected_report_step_item()
            if item:
                step_id = item.get("stepId", "")
        self.open_flow_editor(step_id=step_id)

    def start_single_step(self, step_id):
        """单独重新执行某个步骤。"""
        step_id = str(step_id or "").strip()
        if not step_id:
            messagebox.showinfo("提示", "未指定要执行的步骤ID。", parent=self.root)
            return
        extra_args = ["--steps", step_id]
        if hasattr(self, "skip_setup_var") and self.skip_setup_var.get():
            extra_args.append("--skip-setup")
        self._launch_automation(extra_args, banner=f"========== 重新执行单个步骤：{step_id} ==========")

    def open_step_screenshot(self, step_item=None):
        """打开步骤现场截图或相关截图目录。"""
        if step_item is None:
            step_item = self._get_current_selected_report_step_item()
        if not step_item:
            messagebox.showinfo("提示", "请先在列表中选中一个步骤结果。", parent=self.root)
            return

        candidates = []
        if isinstance(step_item, dict):
            for key in ("screenshotPath", "screenshot", "errorScreenshot", "image_path"):
                p = step_item.get(key)
                if p and isinstance(p, str):
                    candidates.append(p)
            extra = step_item.get("extra", {})
            if isinstance(extra, dict):
                for key in ("screenshotPath", "screenshot", "errorScreenshot"):
                    p = extra.get(key)
                    if p and isinstance(p, str):
                        candidates.append(p)
            step_id = str(step_item.get("stepId", "")).strip()
            if step_id:
                for s_dir in [
                    os.path.join(BASE_DIR, "debug_screenshots"),
                    os.path.join(BASE_DIR, "tools", "generic_flow", "debug_screenshots"),
                    RUN_REPORT_DIR,
                ]:
                    if os.path.isdir(s_dir):
                        matched = [
                            os.path.join(s_dir, fn)
                            for fn in os.listdir(s_dir)
                            if step_id in fn and fn.lower().endswith((".png", ".jpg", ".jpeg"))
                        ]
                        if matched:
                            matched.sort(key=lambda x: os.path.getmtime(x), reverse=True)
                            candidates.extend(matched)

        found_file = None
        for c in candidates:
            abs_c = os.path.join(BASE_DIR, c) if not os.path.isabs(c) else c
            if os.path.isfile(abs_c):
                found_file = abs_c
                break

        if found_file:
            try:
                os.startfile(found_file)
                self._append_log(f"已打开现场截图：{os.path.basename(found_file)}", tag="system")
            except Exception as exc:
                messagebox.showerror("打开失败", f"无法打开截图文件：{found_file}\n{exc}", parent=self.root)
        else:
            for d in [
                os.path.join(BASE_DIR, "debug_screenshots"),
                os.path.join(BASE_DIR, "tools", "generic_flow", "debug_screenshots"),
                RUN_REPORT_DIR,
            ]:
                if os.path.isdir(d):
                    try:
                        os.startfile(d)
                        self._append_log(f"未找到该步骤单独截图文件，已打开截图/日志目录：{d}", tag="info")
                        return
                    except Exception:
                        pass
            messagebox.showinfo("提示", "未找到该步骤的现场截图记录。", parent=self.root)

    def open_flow_editor(self, flow_file=None, step_id=None):
        if getattr(self, "_editor_process", None) is not None and self._editor_process.poll() is None:
            if step_id:
                self._append_log(f"流程链路编辑器已经在运行中。若需定位步骤 {step_id}，请先切换到编辑器或关闭后重试。", tag="warning")
                messagebox.showinfo("提示", f"流程链路编辑器已经在运行中。\n若需重新定位步骤，请先关闭已打开的编辑器窗口。", parent=self.root)
                return
            self._append_log("流程链路编辑器已经在运行中，请勿重复打开。", tag="warning")
            return

        if not os.path.exists(FLOW_EDITOR_SCRIPT):
            messagebox.showerror("打开失败", f"未找到流程链路编辑器：\n{FLOW_EDITOR_SCRIPT}")
            return

        try:
            self._save_launcher_state()
        except Exception as exc:
            self._append_log(f"同步当前链路文件到编辑器失败：{exc}", tag="warning")

        try:
            if os.path.exists(FLOW_EDITOR_STARTUP_SIGNAL):
                os.remove(FLOW_EDITOR_STARTUP_SIGNAL)
        except OSError:
            pass

        log_handle = None
        try:
            log_path, log_handle = self._open_launcher_subprocess_log("flow_editor")
            cmd = [sys.executable, FLOW_EDITOR_SCRIPT, "--startup-ping", FLOW_EDITOR_STARTUP_SIGNAL]
            target_flow = flow_file or self._get_flow_definition_path()
            if target_flow and os.path.exists(target_flow):
                cmd.append(target_flow)
            if step_id:
                cmd.extend(["--step-id", str(step_id).strip()])

            self._editor_process = subprocess.Popen(
                cmd,
                cwd=BASE_DIR,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            if log_handle is not None:
                try:
                    log_handle.close()
                except OSError:
                    pass
                try:
                    self._launcher_subprocess_log_handles.remove(log_handle)
                except ValueError:
                    pass
            messagebox.showerror("打开失败", f"启动流程链路编辑器失败：\n{exc}")
            self._append_log(f"启动流程链路编辑器失败：{exc}", tag="error")
            return

        self.root.after(1600, lambda: self._check_flow_editor_startup(self._editor_process, log_path))

    def _check_flow_editor_startup(self, process, log_path=None):
        if os.path.exists(FLOW_EDITOR_STARTUP_SIGNAL):
            self._append_log("已打开流程链路编辑器。", tag="system")
            self.status_var.set("状态：流程链路编辑器已启动")
            self.current_step_var.set("当前步骤：可查看/编辑项目流程链路")
            return

        return_code = process.poll()
        if return_code is None:
            self._append_log("流程链路编辑器进程已启动，但尚未收到窗口就绪信号，请检查是否被其他窗口遮挡。", tag="warning")
            self.status_var.set("状态：流程链路编辑器启动中")
            self.current_step_var.set("当前步骤：等待链路编辑器窗口就绪")
            return

        error_output = _read_log_tail(log_path)
        if not error_output:
            error_output = f"流程链路编辑器已退出，退出码：{return_code}"

        messagebox.showerror("打开失败", f"流程链路编辑器未能正常启动：\n{error_output}")
        self._append_log(f"流程链路编辑器启动失败：{error_output}", tag="error")
        self.status_var.set("状态：流程链路编辑器启动失败")
        self.current_step_var.set("当前步骤：请检查链路编辑器启动日志")

    def open_control_library(self):
        """打开流程链路编辑器并自动进入控件库维护对话框"""
        if getattr(self, "_editor_process", None) is not None and self._editor_process.poll() is None:
            self._append_log("流程链路编辑器/控件库已经在运行中，请勿重复打开。", tag="warning")
            return

        if not os.path.exists(FLOW_EDITOR_SCRIPT):
            messagebox.showerror("打开失败", f"未找到流程链路编辑器：\n{FLOW_EDITOR_SCRIPT}")
            return

        try:
            self._save_launcher_state()
        except Exception as exc:
            self._append_log(f"同步当前链路文件到编辑器失败：{exc}", tag="warning")

        try:
            if os.path.exists(FLOW_EDITOR_STARTUP_SIGNAL):
                os.remove(FLOW_EDITOR_STARTUP_SIGNAL)
        except OSError:
            pass

        try:
            self._editor_process = subprocess.Popen(
                [sys.executable, FLOW_EDITOR_SCRIPT, "--startup-ping", FLOW_EDITOR_STARTUP_SIGNAL, "--open-control-import"],
                cwd=BASE_DIR,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            messagebox.showerror("打开失败", f"启动控件库维护失败：\n{exc}")
            self._append_log(f"启动控件库维护失败：{exc}", tag="error")
            return

        self.root.after(1600, lambda: self._check_control_library_startup(self._editor_process))

    def _check_control_library_startup(self, process):
        if os.path.exists(FLOW_EDITOR_STARTUP_SIGNAL):
            self._append_log("已打开控件库维护。", tag="system")
            self.status_var.set("状态：控件库维护已启动")
            self.current_step_var.set("当前步骤：可查看/导入/维护控件库中的控件")
            return

        return_code = process.poll()
        if return_code is None:
            self._append_log("控件库维护进程已启动，正在等待窗口就绪。", tag="system")
            self.status_var.set("状态：控件库维护启动中")
            self.current_step_var.set("当前步骤：等待控件库维护窗口就绪")
            self.root.after(500, lambda: self._check_control_library_startup(process))
            return

        error_output = ""
        if not error_output:
            error_output = f"控件库维护已退出，退出码：{return_code}"

        messagebox.showerror("打开失败", f"控件库维护未能正常启动：\n{error_output}")
        self._append_log(f"控件库维护启动失败：{error_output}", tag="error")
        self.status_var.set("状态：控件库维护启动失败")
        self.current_step_var.set("当前步骤：请检查链路编辑器启动日志")

    def open_relative_region_helper(self):
        existing = getattr(self, "_relative_region_helper", None)
        if existing is not None:
            try:
                if existing.window.winfo_exists():
                    existing.window.deiconify()
                    existing.window.lift()
                    return
            except Exception:
                self._relative_region_helper = None
        try:
            self._relative_region_helper = RelativeRegionHelperDialog(self.root, self.theme)
            self._append_log("已打开父窗口相对区域取点助手。", tag="system")
            self.status_var.set("状态：相对区域取点助手已打开")
            self.current_step_var.set("当前步骤：可抓取父窗口和输入框相对区域")
        except Exception as exc:
            messagebox.showerror("打开失败", f"打开相对区域取点助手失败：\n{exc}")
            self._append_log(f"打开相对区域取点助手失败：{exc}", tag="error")
            self.status_var.set("状态：相对区域取点助手启动失败")

    def open_external_capture(self):
        """打开外部控件采集对话框（实验性功能）。"""
        existing = getattr(self, "_external_capture_dialog", None)
        if existing is not None:
            try:
                if existing.window.winfo_exists():
                    existing.window.deiconify()
                    existing.window.lift()
                    return
            except Exception:
                self._external_capture_dialog = None
        try:
            from tools.external_capture.launcher_panel import ExternalCaptureDialog

            self._external_capture_dialog = ExternalCaptureDialog(self.root, self.theme, log_callback=self._append_log)
            self._append_log("已打开外部控件采集对话框（实验性功能：uia-peek / axe-windows）。", tag="system")
            self.status_var.set("状态：外部控件采集已打开 (实验性)")
            self.current_step_var.set("当前步骤：实验性功能，建议优先使用原生控件采集和实时监测")
        except ImportError as exc:
            messagebox.showerror("打开失败", f"缺少外部采集模块：\n{exc}", parent=self.root)
            self._append_log(f"打开外部控件采集失败：{exc}", tag="error")
        except Exception as exc:
            messagebox.showerror("打开失败", f"打开外部控件采集失败：\n{exc}", parent=self.root)
            self._append_log(f"打开外部控件采集失败：{exc}", tag="error")

    def run_environment_check(self):
        values = self._get_model_config_values()
        runtime_config = load_flow_runtime_config(self._get_flow_definition_path())
        lines = []
        checks = [
            ("自动化脚本", AUTOMATION_SCRIPT, os.path.exists(AUTOMATION_SCRIPT)),
            ("流程链路文件", self._get_flow_definition_path(), os.path.exists(self._get_flow_definition_path())),
            ("模板制作器", TEMPLATE_BUILDER_SCRIPT, os.path.exists(TEMPLATE_BUILDER_SCRIPT)),
            ("模板根目录", TEMPLATE_ROOT_DIR, os.path.isdir(TEMPLATE_ROOT_DIR)),
            ("投影模板目录", TEMPLATE_DIR, os.path.isdir(TEMPLATE_DIR)),
            ("WT 程序", runtime_config.get("gmExe", ""), bool(runtime_config.get("gmExe", "") and os.path.exists(runtime_config.get("gmExe", "")))),
            ("源数据文件", runtime_config.get("sourceFilePath", ""), bool(runtime_config.get("sourceFilePath", "") and os.path.exists(runtime_config.get("sourceFilePath", "")))),
            ("输出目录", runtime_config.get("outputDir", ""), bool(runtime_config.get("outputDir", "") and os.path.isdir(runtime_config.get("outputDir", "")))),
            ("投影文件", runtime_config.get("projectionFilePath", ""), bool(runtime_config.get("projectionFilePath", "") and os.path.exists(runtime_config.get("projectionFilePath", "")))),
            ("UI-TARS 仓库", values["repoRoot"], bool(values["repoRoot"] and os.path.isdir(values["repoRoot"]))),
            ("UI-TARS 配置", values["configPath"], bool(values["configPath"] and os.path.exists(values["configPath"]))),
        ]
        # MUP 资产目录（粗糙度索引文件选项源）—— 自动探测，缺失时仅提示增强不可用
        try:
            from mup_assets import configure_mup_install_dir, status
            configure_mup_install_dir(runtime_config.get("gmExe", ""))
            mup_status = status()
        except Exception:
            mup_status = {"found": False, "install_dir": "", "option_count": 0, "detect_source": ""}
        checks.append(
            (
                "MUP 资产目录(粗糙度索引)",
                mup_status.get("install_dir", "") or "未探测到",
                bool(mup_status.get("found")),
            )
        )
        ok_count = 0
        for label, path, passed in checks:
            lines.append((f"[{'OK' if passed else '缺失'}] {label}: {path or '未配置'}", "success" if passed else "error"))
            if passed:
                ok_count += 1
        python_ok = bool(sys.executable and os.path.exists(sys.executable))
        node_path = shutil.which("node")
        template_modules = ["cv2", "numpy", "PIL"]
        lines.append((f"[{'OK' if python_ok else '缺失'}] Python: {sys.executable}", "success" if python_ok else "error"))
        lines.append((f"[{'OK' if node_path else '缺失'}] Node.js: {node_path or '未检测到 node 命令'}", "success" if node_path else "error"))
        for module_name in template_modules:
            installed = importlib.util.find_spec(module_name) is not None
            package_name = self._map_module_to_package_name(module_name)
            lines.append(
                (
                    f"[{'OK' if installed else '缺失'}] 模板制作依赖 {package_name}: {'已安装' if installed else '未安装'}",
                    "success" if installed else "error",
                )
            )
        self._log_block("运行环境检测", lines)
        dependency_ok_count = sum(1 for module_name in template_modules if importlib.util.find_spec(module_name) is not None)
        total_checks = len(checks) + 2 + len(template_modules)
        self.status_var.set(
            f"状态：环境检测完成（{ok_count + int(python_ok) + int(bool(node_path)) + dependency_ok_count}/{total_checks} 通过）"
        )
        self.current_step_var.set("当前步骤：已完成运行环境检测")

    def run_model_check(self):
        values = self._get_model_config_values()
        config_data, error = load_json_file(values["configPath"])
        lines = [
            (f"仓库路径: {values['repoRoot'] or '未配置'}", "success" if values["repoRoot"] else "error"),
            (f"配置文件: {values['configPath'] or '未配置'}", "success" if values["configPath"] else "error"),
            (f"表单 API Key: {'已配置' if values['apiKey'] else '未配置'}", "success" if values["apiKey"] else "error"),
            (f"表单模型名称: {values['model'] or '未配置'}", "success" if values["model"] else "error"),
            (f"表单 BaseURL: {values['baseURL'] or '未配置'}", "success" if values["baseURL"] else "error"),
            (f"表单 useResponsesApi: {values['useResponsesApi']}", "info"),
        ]
        if error:
            lines.append((error, "warning"))
        else:
            lines.append((f"配置文件模型: {config_data.get('model', '') or '未配置'}", "info"))
            lines.append((f"配置文件 BaseURL: {config_data.get('baseURL', '') or '未配置'}", "info"))
            lines.append((f"配置文件 API Key: {'已配置' if config_data.get('apiKey') else '未配置'}", "info"))
            lines.append((f"配置文件 useResponsesApi: {config_data.get('useResponsesApi')}", "info"))

        repo_ok = bool(values["repoRoot"] and os.path.isdir(values["repoRoot"]))
        config_ok = bool(values["configPath"])
        model_ok = bool(values["model"])
        base_url_ok = bool(values["baseURL"])
        api_key_ok = bool(values["apiKey"])
        self._apply_model_env()
        self._refresh_config_summary()
        self._log_block("模型配置检查", lines)
        if all([repo_ok, config_ok, model_ok, base_url_ok, api_key_ok]):
            self.status_var.set("状态：模型配置检查完成")
            self.current_step_var.set("当前步骤：模型配置可用")
        else:
            self.status_var.set("状态：模型配置不完整")
            self.current_step_var.set("当前步骤：请补齐模型配置")

    def open_ui_tars_config(self):
        config_path = self._get_config_path()
        if not config_path or not os.path.exists(config_path):
            messagebox.showerror("打开失败", f"未找到 UI-TARS 配置文件：\n{config_path}")
            return
        os.startfile(config_path)
        self._append_log(f"已打开 UI-TARS 配置：{config_path}", tag="system")

    def export_flow_excel(self):
        scope_selection = self._prompt_export_flow_scope()
        if not scope_selection:
            return
        default_path = os.path.join(BASE_DIR, os.path.basename(DEFAULT_FLOW_XLSX))
        target_path = filedialog.asksaveasfilename(
            title="导出流程 Excel",
            defaultextension=".xlsx",
            initialfile=os.path.basename(default_path),
            initialdir=os.path.dirname(default_path),
            filetypes=[("Excel 文件", "*.xlsx")],
        )
        if not target_path:
            return
        try:
            export_flow_to_excel(
                self._get_flow_definition_path(),
                target_path,
                selected_step_ids=scope_selection.get("step_ids"),
            )
        except Exception as exc:
            messagebox.showerror("导出失败", f"导出流程 Excel 失败：\n{exc}")
            self._append_log(f"导出流程 Excel 失败：{exc}", tag="error")
            return
        scope_label = scope_selection.get("scope_label", "全部步骤")
        self._append_log(f"已导出流程 Excel：{target_path} | 范围：{scope_label}", tag="success")
        self.status_var.set("状态：流程 Excel 导出完成")
        self.current_step_var.set(f"当前步骤：已导出 {scope_label}")
        if os.path.exists(target_path):
            os.startfile(os.path.dirname(target_path))

    def import_flow_excel(self):
        source_path = filedialog.askopenfilename(
            title="导入流程 Excel",
            initialdir=BASE_DIR,
            filetypes=[("Excel 文件", "*.xlsx")],
        )
        if not source_path:
            return
        import_target = self._prompt_import_flow_target(source_path)
        if not import_target:
            return
        target_path = import_target.get("target_path", "").strip() or self._get_flow_definition_path()
        import_mode = import_target.get("mode", "overwrite")
        try:
            imported_payload = load_flow_payload_from_excel(source_path)
            audit_result = audit_flow_excel_roundtrip(
                source_path,
                candidate_payload=imported_payload,
                candidate_label=os.path.basename(source_path),
            )
            package_result = None
            if import_mode == "append_package":
                package_result = self._append_imported_excel_as_package(
                    source_path,
                    target_path,
                    import_target,
                    imported_payload=imported_payload,
                )
            else:
                imported_payload = validate_imported_flow_payload_or_raise(
                    imported_payload,
                    source_label=f"Excel 导入 {os.path.basename(source_path)}",
                )
                save_json_file(target_path, imported_payload)
            try:
                self._sync_flow_package_registry_for_definition(target_path)
            except Exception as exc:
                self._append_log(f"流程包仓库同步失败：{exc}", tag="warning")
            self.flow_definition_path_var.set(target_path)
            try:
                self._save_launcher_state()
            except Exception as exc:
                self._append_log(f"保存当前链路文件状态失败：{exc}", tag="warning")
            self._refresh_flow_steps()
            self._refresh_config_summary()
        except Exception as exc:
            messagebox.showerror("导入失败", f"导入流程 Excel 失败：\n{exc}")
            self._append_log(f"导入流程 Excel 失败：{exc}", tag="error")
            return
        if import_mode == "overwrite":
            mode_label = "覆盖当前链路"
        elif import_mode == "save_as":
            mode_label = "另存为新链路"
        else:
            mode_label = "追加为流程包"
        detail_suffix = ""
        if import_mode == "append_package" and package_result:
            detail_suffix = f" | 新流程包：{'；'.join(package_result.get('packageLabels', []))}"
        self._append_log(f"已导入流程 Excel：{source_path} -> {target_path} | 方式：{mode_label}{detail_suffix}", tag="success")
        self.status_var.set("状态：流程 Excel 导入完成")
        if import_mode == "append_package":
            self.current_step_var.set("当前步骤：已追加为流程包，可在流程包测试区直接选择并测试")
        else:
            self.current_step_var.set("当前步骤：导入结果已切换到当前链路，可直接测试步骤和流程包")
        self._show_roundtrip_audit_result(audit_result, source_path, target_path, import_mode, mode_label)

    def convert_recorder_script(self):
        script_path = filedialog.askopenfilename(
            title="选择 Recorder Python 脚本",
            initialdir=BASE_DIR,
            filetypes=[("Python 文件", "*.py")],
        )
        if not script_path:
            return
        default_name = os.path.splitext(os.path.basename(script_path))[0] + "_converted_flow.json"
        output_path = filedialog.asksaveasfilename(
            title="保存转换结果",
            initialdir=BASE_DIR,
            initialfile=default_name,
            defaultextension=".json",
            filetypes=[("JSON 文件", "*.json")],
        )
        if not output_path:
            return
        try:
            # 自动检测截图目录：脚本同目录下的 screenshots 子目录
            screenshot_dir = None
            script_dir = os.path.dirname(script_path)
            candidate_screenshot_dirs = [
                os.path.join(script_dir, "screenshots"),
                os.path.join(script_dir, "screens"),
                os.path.join(BASE_DIR, "debug_screenshots"),
            ]
            for cand in candidate_screenshot_dirs:
                if os.path.isdir(cand):
                    screenshot_dir = cand
                    break
            payload = convert_recorder_script_to_flow(script_path, output_path, screenshot_dir=screenshot_dir)
        except Exception as exc:
            messagebox.showerror("转换失败", f"Recorder 脚本转换失败：\n{exc}")
            self._append_log(f"Recorder 脚本转换失败：{exc}", tag="error")
            return
        meta = payload.get("conversionMeta", {})
        log_msg = (
            "已完成 Recorder 转换："
            f"steps={meta.get('totalSteps', 0)}, "
            f"action={meta.get('actionSteps', 0)}, "
            f"placeholder={meta.get('placeholderSteps', 0)}"
        )
        screenshot_count = meta.get("screenshotLinkedCount", 0)
        if screenshot_count:
            log_msg += f", screenshots={screenshot_count}"
        elif screenshot_dir:
            log_msg += ", screenshots=0"
        log_msg += f", output={output_path}"
        self._append_log(log_msg, tag="success")
        self.status_var.set("状态：Recorder 转换完成")
        self.current_step_var.set("当前步骤：已生成 action 流程骨架")
        if os.path.exists(output_path):
            os.startfile(os.path.dirname(output_path))

    def open_log_file(self):
        if not os.path.exists(LOG_FILE):
            messagebox.showinfo("提示", "当前还没有生成运行日志。")
            return
        os.startfile(LOG_FILE)

    def start_server_monitor_service(self):
        if not os.path.exists(SERVER_MONITOR_SCRIPT):
            messagebox.showerror(
                "启动失败",
                f"未找到服务器监控脚本：\n{SERVER_MONITOR_SCRIPT}",
            )
            return
        try:
            subprocess.Popen(
                [sys.executable, SERVER_MONITOR_SCRIPT, "--host", "0.0.0.0", "--port", str(SERVER_MONITOR_PORT)],
                cwd=BASE_DIR,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._append_log("已启动服务器监控服务（只读，端口 8767）。", tag="success")
            self.status_var.set("状态：服务器监控服务已启动")
            self.current_step_var.set("当前步骤：可打开“任务与服务器监控”窗口查看")
            messagebox.showinfo("服务器监控", "服务器监控服务已启动，默认监听 0.0.0.0:8767。")
        except Exception as exc:
            messagebox.showerror("启动失败", f"启动服务器监控服务失败：\n{exc}")
            self._append_log(f"启动服务器监控服务失败：{exc}", tag="error")

    def open_server_monitor(self):
        existing = getattr(self, "_server_monitor_window", None)
        if existing is not None:
            try:
                if existing.window.winfo_exists():
                    existing.window.deiconify()
                    existing.window.lift()
                    return
            except Exception:
                self._server_monitor_window = None
        self._server_monitor_window = ServerMonitorWindow(
            self.root,
            getattr(self, "server_monitor_url", SERVER_MONITOR_DEFAULT_URL),
            on_url_change=self._save_server_monitor_url,
        )

    def _save_server_monitor_url(self, url):
        url = (url or SERVER_MONITOR_DEFAULT_URL).strip().rstrip("/")
        self.server_monitor_url = url
        self._schedule_launcher_state_save()

    def start_task_queue_service(self):
        self.start_task_monitor_service("task")

    def stop_task_queue_service(self):
        self.stop_task_monitor_service("task")

    def start_task_monitor_service(self, service):
        if service == "monitor":
            script, port, label = SERVER_MONITOR_SCRIPT, SERVER_MONITOR_PORT, "监控服务"
        else:
            script, port, label = TASK_SERVER_SCRIPT, TASK_SERVER_PORT, "任务队列服务"
        if not os.path.exists(script):
            messagebox.showerror(
                "启动失败",
                "未找到{}脚本：\n{}".format(label, script),
            )
            return
        token = str(getattr(self, "task_queue_token", "") or "").strip()
        if service == "task" and not token:
            token = simpledialog.askstring(
                "任务队列服务",
                "请输入服务令牌（--auth-token）：",
                parent=self.root,
            )
            if not token:
                return
            self.task_queue_token = token.strip()
            self._save_launcher_state()
        attr = "_task_server_process" if service == "task" else "_monitor_server_process"
        existing = getattr(self, attr, None)
        if existing is not None and existing.poll() is None:
            messagebox.showinfo(label, "{}已在运行（端口 {}）。".format(label, port))
            return
        command = [sys.executable, script, "--host", "0.0.0.0", "--port", str(port)]
        if service == "task":
            command += ["--auth-token", self.task_queue_token]
        try:
            proc = subprocess.Popen(
                command,
                cwd=BASE_DIR,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            setattr(self, attr, proc)
            self._append_log("已启动{}（端口 {}）。".format(label, port), tag="success")
            self.status_var.set("状态：{}已启动".format(label))
            self.current_step_var.set("当前步骤：可打开“任务与服务器监控”窗口查看")
            messagebox.showinfo(label, "{}已启动，默认监听 0.0.0.0:{}。".format(label, port))
        except Exception as exc:
            setattr(self, attr, None)
            messagebox.showerror("启动失败", "启动{}失败：\n{}".format(label, exc))
            self._append_log("启动{}失败：{}".format(label, exc), tag="error")

    def stop_task_monitor_service(self, service):
        if service == "monitor":
            attr, port, label = "_monitor_server_process", SERVER_MONITOR_PORT, "监控服务"
        else:
            attr, port, label = "_task_server_process", TASK_SERVER_PORT, "任务队列服务"
        proc = getattr(self, attr, None)
        if proc is None or proc.poll() is not None:
            killed = wt_queue_selfcheck._kill_by_port(port)
            setattr(self, attr, None)
            if killed > 0:
                self._append_log("已停止{}（按端口 {} 清理了 {} 个外部相关进程）。".format(label, port, killed), tag="warning")
                self.status_var.set("状态：{}已停止".format(label))
                messagebox.showinfo("停止{}".format(label), "{}已停止（已释放端口 {}）。".format(label, port))
            else:
                messagebox.showinfo("停止{}".format(label), "当前未检测到运行中的{}（端口 {} 未被占用）。".format(label, port))
            return
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception as exc:
                messagebox.showerror("停止失败", "停止{}失败：\n{}".format(label, exc))
                self._append_log("停止{}失败：{}".format(label, exc), tag="error")
                return
        setattr(self, attr, None)
        self._append_log("已停止{}（端口 {}）。".format(label, port), tag="warning")
        self.status_var.set("状态：{}已停止".format(label))
        messagebox.showinfo("停止{}".format(label), "{}已停止。".format(label))

    def run_server_session_repair(self):
        """服务器一键会话修复：诊断 → 当前会话重启队列服务 → WT 程序路径校验修复。

        等价于 服务器一键会话修复.bat 的 2-4 步（部署发布包仍走 bat 拖 zip /
        deploy_release.py），收编为总控台按钮后无需再单独找 bat 执行。
        """
        scripts = [
            ("会话诊断脚本", SESSION_DIAGNOSE_SCRIPT),
            ("队列服务自检脚本", QUEUE_SELFCHECK_SCRIPT),
            ("WT 程序路径修复脚本", SERVER_GM_EXE_FIX_SCRIPT),
        ]
        missing = [label for label, path in scripts if not os.path.exists(path)]
        if missing:
            messagebox.showerror(
                "一键会话修复",
                "未找到必需脚本：\n" + "\n".join(missing),
            )
            return
        if getattr(self, "_session_repair_running", False):
            messagebox.showinfo("一键会话修复", "会话修复正在运行中，请等待完成。")
            return
        if not messagebox.askyesno(
            "一键会话修复（服务器）",
            "将依次执行：\n"
            "1) 会话诊断（SessionId / UIPI 权限一致性）\n"
            "2) 停止 8767/8768 旧服务，并在当前会话重启（--force 幂等）\n"
            "3) WT 程序（MUP）路径校验与修复（.lnk → .exe）\n\n"
            "确认执行？",
            parent=self.root,
        ):
            return
        token = str(getattr(self, "task_queue_token", "") or "").strip()
        if not token:
            from wt_queue_selfcheck import DEFAULT_TOKEN
            token = DEFAULT_TOKEN
        self._session_repair_running = True
        self.status_var.set("状态：一键会话修复运行中…")
        self.current_step_var.set("当前步骤：一键会话修复（服务器）")
        threading.Thread(target=self._session_repair_worker, args=(token,), daemon=True).start()

    def _session_repair_worker(self, token):
        def log(message, tag="info"):
            self.output_queue.put(("log", (message, tag)))

        # 子进程 stdout 统一按 UTF-8 输出（捕获管道下 Python 默认跟随 GBK，中文会乱码）。
        # 注意不要设 PYTHONUTF8=1：diagnose_session 内部按 locale 编码解码 PowerShell
        # 输出，UTF-8 模式会同时改掉那份解码，反而造成二次乱码。
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        steps = [
            ("1/3 会话诊断", [sys.executable, SESSION_DIAGNOSE_SCRIPT]),
            ("2/3 重启队列/监控服务",
             [sys.executable, QUEUE_SELFCHECK_SCRIPT, "--server", "--force", "--token", token]),
            ("3/3 WT 程序路径校验修复", [sys.executable, SERVER_GM_EXE_FIX_SCRIPT]),
        ]
        log("========== 一键会话修复（服务器）开始 ==========", tag="system")
        ok_count = 0
        try:
            for title, command in steps:
                log("---- {} ----".format(title), tag="system")
                try:
                    completed = subprocess.run(
                        command,
                        cwd=BASE_DIR,
                        env=env,
                        capture_output=True,
                        timeout=180,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except Exception as exc:
                    log("[{}] 执行失败：{}".format(title, exc), tag="error")
                    continue
                for line in completed.stdout.decode("utf-8", errors="replace").splitlines():
                    if line.strip():
                        log(line, tag=wt_logging.tag_for_line(line))
                for line in completed.stderr.decode("utf-8", errors="replace").splitlines():
                    if line.strip():
                        log(line, tag="warning")
                step_ok = completed.returncode == 0
                if step_ok:
                    ok_count += 1
                log("[{}] 退出码 {}".format(title, completed.returncode),
                    tag="success" if step_ok else "warning")
            log("========== 一键会话修复（服务器）结束 ==========", tag="system")
            log(
                "下一步：① 确认上方诊断无 [MISMATCH] / [UIPI 风险]；"
                "② 提交远程任务，健康检查应看到 size=1920x1040（而非 160x28）。",
                tag="info",
            )
            summary = "会话修复完成：{}/3 步成功".format(ok_count)
            log(summary, tag="success" if ok_count == len(steps) else "warning")
            self.output_queue.put((
                "status",
                (
                    "状态：{}".format(summary),
                    "当前步骤：一键会话修复（服务器）已完成",
                ),
            ))
        finally:
            self._session_repair_running = False

    def _save_history_server_urls(self, urls):
        self.history_server_urls = list(urls or [])
        self._schedule_launcher_state_save()

    def start_all_lan_services(self):
        """一键启动内网服务（队列 8768 + 监控 8767），带 --force 孤儿端口清理与就绪验证。"""
        token = str(getattr(self, "task_queue_token", "") or "").strip() or "wt2026"
        self.task_queue_token = token
        self.status_var.set("状态：正在启动内网队列与监控服务…")
        self.current_step_var.set("当前步骤：启动内网服务（队列 8768 + 监控 8767）")
        self._append_log("正在启动内网队列与监控服务（端口 8768/8767）...", tag="info")

        def _work():
            res = wt_queue_selfcheck.start_lan_services(token=token, force=True, timeout=15)
            if res.get("ok"):
                primary_ip = res.get("primary_ip") or "127.0.0.1"
                task_url = "http://127.0.0.1:8768"
                share_url = "http://{}:8768".format(primary_ip)
                self.task_queue_url = task_url
                self.server_monitor_url = "http://127.0.0.1:8767"
                cur_history = list(getattr(self, "history_server_urls", []))
                for u in [task_url, share_url]:
                    if u not in cur_history:
                        cur_history.insert(0, u)
                self.history_server_urls = cur_history[:12]
                self._schedule_launcher_state_save()

                self.output_queue.put(("log", ("内网队列与监控服务已全部启动成功！本机服务地址: " + share_url, "success")))
                self.output_queue.put(("status", ("状态：内网队列与监控服务已就绪", "当前步骤：服务就绪，可随时提交远程任务")))
                try:
                    self.root.clipboard_clear()
                    self.root.clipboard_append(share_url)
                    self.root.update()
                except Exception:
                    pass
                self.root.after(300, self._refresh_lan_service_status)
                self.root.after(0, lambda: messagebox.showinfo(
                    "内网服务已启动",
                    "✅ 内网队列与监控服务已成功启动！\n\n"
                    "• 任务队列服务：http://0.0.0.0:8768 (运行中)\n"
                    "• 监控管理服务：http://0.0.0.0:8767 (运行中)\n"
                    "• 服务访问令牌：{}\n\n"
                    "📌 本机对外服务地址：\n{}\n\n"
                    "（该地址已自动复制到剪贴板，其他电脑可在总控台填入此地址提交任务）".format(token, share_url),
                    parent=self.root,
                ))
            else:
                err = res.get("error") or "未知错误"
                self.output_queue.put(("log", ("内网服务启动异常：" + err, "error")))
                self.output_queue.put(("status", ("状态：内网服务启动失败", "当前步骤：请排查端口占用或日志")))
                self.root.after(300, self._refresh_lan_service_status)
                self.root.after(0, lambda: messagebox.showerror(
                    "启动失败",
                    "内网服务启动失败：\n{}\n\n可查看 logs/task_server.log 或使用「内网自检」排查。".format(err),
                    parent=self.root,
                ))

        threading.Thread(target=_work, daemon=True).start()

    def stop_all_lan_services(self):
        """一键停止本机全部内网服务（队列 8768 + 监控 8767），释放端口。"""
        if not messagebox.askyesno(
            "停止内网服务",
            "确定要停止本机运行的队列服务与监控服务吗？\n"
            "停止后正在运行的远程任务可能中断，其他电脑将无法提交任务。",
            parent=self.root,
        ):
            return
        killed = wt_queue_selfcheck.stop_lan_services()
        setattr(self, "_task_server_process", None)
        setattr(self, "_monitor_server_process", None)
        self.root.after(200, self._refresh_lan_service_status)
        if killed > 0:
            self._append_log("已停止全部内网服务（共清理 {} 个进程，端口 8768/8767 已释放）。".format(killed), tag="warning")
            self.status_var.set("状态：内网服务已停止")
            messagebox.showinfo("服务已停止", "已成功停止内网服务，释放了 {} 个进程。".format(killed), parent=self.root)
        else:
            self._append_log("内网服务未在运行（8768/8767 端口均未被占用）。", tag="info")
            messagebox.showinfo("服务未运行", "当前未检测到运行中的内网服务（端口 8768/8767 未被占用）。", parent=self.root)

    def open_lan_connection_diag(self):
        """打开内网服务与网络连通性一键交互式诊断窗口。"""
        def _on_apply(chosen_url, tok):
            self.task_queue_url = chosen_url
            if tok:
                self.task_queue_token = tok
            self.server_monitor_url = wt_task_queue_window._derive_monitor_url(chosen_url)
            cur_history = list(getattr(self, "history_server_urls", []))
            if chosen_url not in cur_history:
                cur_history.insert(0, chosen_url)
            self.history_server_urls = cur_history[:12]
            self._schedule_launcher_state_save()
            self._append_log("已将任务服务连接地址切换为: {}".format(chosen_url), tag="info")
            win = getattr(self, "_task_queue_window", None)
            if win is not None:
                try:
                    if win.window.winfo_exists():
                        win.url_var.set(chosen_url)
                        win.monitor_url_var.set(self.server_monitor_url)
                        win.token_var.set(tok)
                        win._record_history_url(chosen_url)
                        win._apply_settings_and_refresh()
                except Exception:
                    pass

        wt_task_queue_window.open_network_diag_dialog(
            self.root,
            default_target=getattr(self, "task_queue_url", TASK_SERVER_DEFAULT_URL),
            default_token=getattr(self, "task_queue_token", "") or "wt2026",
            history_urls=getattr(self, "history_server_urls", []),
            on_apply=_on_apply,
        )

    def open_task_queue(self, open_batch_mast=False):
        existing = getattr(self, "_task_queue_window", None)
        if existing is not None:
            try:
                if existing.window.winfo_exists():
                    existing.window.deiconify()
                    existing.window.lift()
                    # 复用已有窗口时同步当前模式与地址，避免窗口停留在旧角色（服务器/客户端）
                    self._sync_task_queue_window()
                    if open_batch_mast:
                        existing.open_batch_mast_queue_dialog(getattr(self, "project_work_dir", ""))
                    return
            except Exception:
                self._task_queue_window = None
        self._task_queue_window = wt_task_queue_window.TaskQueueWindow(
            self.root,
            getattr(self, "task_queue_url", TASK_SERVER_DEFAULT_URL),
            getattr(self, "task_queue_user", ""),
            getattr(self, "task_queue_token", ""),
            on_settings_change=self._save_task_queue_settings,
            initial_monitor_url=getattr(self, "server_monitor_url", SERVER_MONITOR_DEFAULT_URL),
            on_monitor_url_change=self._save_server_monitor_url,
            on_start_service=self.start_task_monitor_service,
            on_stop_service=self.stop_task_monitor_service,
            history_urls=getattr(self, "history_server_urls", []),
            on_history_urls_change=self._save_history_server_urls,
            initial_project_dir=getattr(self, "project_work_dir", ""),
            # Simple 远程模式：本地只是提交客户端，监控窗口按客户端角色呈现（服务端则保持自动推断）
            initial_client_mode=True if self._simple_remote_client_active() else None,
        )
        if open_batch_mast:
            self.root.after(
                100,
                lambda: self._task_queue_window.open_batch_mast_queue_dialog(
                    getattr(self, "project_work_dir", "")
                ),
            )

    def open_batch_mast_queue(self):
        """调出测风塔按需排队向导（高级/补充排队）"""
        self.open_task_queue(open_batch_mast=True)

    def _schedule_launcher_state_save(self, delay_ms=400):
        """去抖保存统一入口：高频调用（设置逐键变化等）合并为一次写盘。

        任务队列地址/用户名/令牌与监控地址输入框均为逐键触发保存回调，原先每敲
        一键就全量构造并写一次 launcher_state.json；改为 400ms 去抖，连续输入只
        落盘最后一次。关窗时 _on_close 会先取消防抖定时器并立即 flush。
        """
        pending = getattr(self, "_state_save_after_id", None)
        if pending is not None:
            try:
                self.root.after_cancel(pending)
            except Exception:
                pass
        try:
            self._state_save_after_id = self.root.after(delay_ms, self._flush_launcher_state_save)
        except Exception:
            # 根窗口不可用（如退出过程中）：改为同步保存，保证改动不丢
            self._state_save_after_id = None
            self._flush_launcher_state_save()

    def _flush_launcher_state_save(self):
        self._state_save_after_id = None
        try:
            self._save_launcher_state()
        except Exception:
            pass

    def _save_task_queue_settings(self, url, user, token):
        url = (url or TASK_SERVER_DEFAULT_URL).strip().rstrip("/")
        self.task_queue_url = url
        self.task_queue_user = user
        self.task_queue_token = token
        # 远程地址留一份记忆，供 Simple 界面“切远程”一键回到该服务器
        if url and not self._is_local_queue_url(url):
            self.simple_remote_task_url = url
        self._schedule_launcher_state_save()


    def open_wt_agent(self):
        """启动 WT AI Agent（自然语言 → 自动化步骤的对话式 GUI）。

        以独立进程运行 `python -m WT_AUTOMATION_Agent.cli --gui`，
        GUI 服务器自动选择空闲端口并打开浏览器，不影响总控台。
        启动前会用当前解释器探测 Agent 第三方依赖，缺失时自动 pip 安装，
        避免因 Python 环境缺 requests 等依赖导致"测试连接/调用 LLM 失败"。
        """
        agent_script = os.path.join(BASE_DIR, "WT_AUTOMATION_Agent", "gui.py")
        if not os.path.exists(agent_script):
            messagebox.showerror(
                "打开失败",
                f"未找到 WT AI Agent 脚本：\n{agent_script}\n"
                "请确认 WT_AUTOMATION_Agent 目录完整。",
            )
            return
        try:
            ok, dep_msg = self._ensure_agent_dependencies()
            if not ok:
                messagebox.showerror(
                    "依赖检查失败",
                    f"WT AI Agent 所需依赖未就绪：\n{dep_msg}\n"
                    "请手动执行：pip install requests",
                )
                return
            self._append_log(f"WT AI Agent 依赖检查：{dep_msg}", tag="success" if "就绪" in dep_msg else "system")
            subprocess.Popen(
                [sys.executable, "-m", "WT_AUTOMATION_Agent.cli", "--gui"],
                cwd=BASE_DIR,
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
            self._append_log(
                "已启动 WT AI Agent（自然语言流程编排 GUI），浏览器将自动打开。",
                tag="success",
            )
            self.status_var.set("状态：WT AI Agent 已启动")
            self.current_step_var.set("当前步骤：WT AI Agent 界面已打开")
        except Exception as exc:
            messagebox.showerror("打开失败", f"启动 WT AI Agent 失败：\n{exc}")
            self._append_log(f"启动 WT AI Agent 失败：{exc}", tag="error")

    def _ensure_agent_dependencies(self):
        """检查 WT AI Agent 所需第三方依赖，缺失时用当前解释器自动安装。

        用与启动子进程相同的 sys.executable 探测（总控台可能跑在 py-3.11、
        而其他方式可能用不同 Python，探测必须与最终启动一致），
        返回 (ok, message)。
        """
        required = ("requests",)  # Agent 调用 LLM 的核心依赖
        probe = (
            "import importlib.util;"
            "mods=%r;"
            "miss=[m for m in mods if importlib.util.find_spec(m) is None];"
            "print('MISSING:' + ','.join(miss))" % (list(required),)
        )
        try:
            r = subprocess.run(
                [sys.executable, "-c", probe],
                capture_output=True, text=True, cwd=BASE_DIR, timeout=60,
            )
        except Exception as exc:
            return False, f"依赖探测失败：{exc}"
        out = (r.stdout or "").strip()
        missing = [m for m in out.replace("MISSING:", "").split(",") if m] if out.startswith("MISSING:") else []
        if not missing:
            return True, "依赖就绪"
        self._append_log(
            f"WT AI Agent 依赖缺失：{', '.join(missing)}，正在自动安装…",
            tag="system",
        )
        try:
            inst = subprocess.run(
                [sys.executable, "-m", "pip", "install", *missing],
                capture_output=True, text=True, cwd=BASE_DIR, timeout=300,
            )
        except Exception as exc:
            return False, f"自动安装依赖失败：{exc}"
        if inst.returncode != 0:
            tail = (inst.stderr or inst.stdout or "").strip().splitlines()[-3:]
            return False, "自动安装依赖失败：\n" + "\n".join(tail)
        self._append_log(f"已自动安装依赖：{', '.join(missing)}", tag="success")
        return True, f"依赖已自动安装：{', '.join(missing)}"

    def open_pywinauto_recorder(self):
        recorder_dir = DEFAULT_RECORDER_DIR
        recorder_script = os.path.join(recorder_dir, DEFAULT_RECORDER_SCRIPT)

        if not os.path.exists(recorder_dir):
            messagebox.showerror("打开失败", f"未找到 pywinauto recorder 目录：\n{recorder_dir}")
            return
        if not os.path.exists(recorder_script):
            messagebox.showerror("打开失败", f"未找到 pywinauto recorder 脚本：\n{recorder_script}")
            return

        try:
            launch_script = (
                "@echo off\n"
                f'cd /d "{recorder_dir}"\n'
                f'python "{DEFAULT_RECORDER_SCRIPT}"\n'
            )
            with open(RECORDER_LAUNCH_CMD_FILE, "w", encoding="utf-8", newline="\r\n") as file_obj:
                file_obj.write(launch_script)
            subprocess.Popen(
                [
                    "cmd.exe",
                    "/k",
                    RECORDER_LAUNCH_CMD_FILE,
                ],
                cwd=recorder_dir,
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
            self._append_log(
                "已按两条命令启动 pywinauto recorder：\n"
                f'1. cd /d "{recorder_dir}"\n'
                f'2. python "{DEFAULT_RECORDER_SCRIPT}"',
                tag="system",
            )
            self.status_var.set("状态：pywinauto recorder 已启动")
            self.current_step_var.set("当前步骤：录制器窗口已打开")
        except Exception as exc:
            messagebox.showerror("打开失败", f"启动 pywinauto recorder 失败：\n{exc}")
            self._append_log(f"启动 pywinauto recorder 失败：{exc}", tag="error")

    def sync_recorded_scripts(self):
        """把 pywinauto recorder 输出目录里“这次新录的那一个”增量同步到项目。

        采用清单增量：已同步过的源文件即使在项目里被改名/删除，也不会被搬回。
        """
        try:
            from tools import sync_recorded as _sync_mod
            importlib.reload(_sync_mod)
            result = _sync_mod.sync(mode="latest")
        except Exception as exc:
            messagebox.showerror("同步失败", f"同步录制脚本时出错：\n{exc}")
            self._append_log(f"同步录制脚本失败：{exc}", tag="error")
            return

        log_text = result.get("log_text") or result.get("message", "")
        if not result.get("ok", True):
            self._append_log(f"同步录制脚本：{result.get('message', '')}", tag="error")
            messagebox.showwarning("同步录制脚本", result.get("message", "同步未完成"))
            return

        copied = result.get("copied", [])
        self._append_log("同步录制脚本结果：\n" + log_text, tag="success" if copied else "system")
        self.status_var.set("状态：录制脚本已同步" if copied else "状态：无新录制脚本")

        if copied:
            newest = copied[-1]
            self.current_step_var.set(f"当前步骤：已同步 {newest}")
            if messagebox.askyesno(
                "同步完成",
                f"已同步最新录制脚本：\n{newest}\n\n是否打开收录目录查看？",
            ):
                dest_dir = result.get("dest", "")
                if dest_dir and os.path.isdir(dest_dir):
                    os.startfile(dest_dir)
        else:
            self.current_step_var.set("当前步骤：无新录制脚本可同步")
            messagebox.showinfo("同步录制脚本", result.get("message", "没有新文件需要同步。"))

    def open_template_root_dir(self):
        os.makedirs(TEMPLATE_ROOT_DIR, exist_ok=True)
        os.startfile(TEMPLATE_ROOT_DIR)

    def open_control_map_dir(self):
        os.makedirs(CONTROL_MAP_DIR, exist_ok=True)
        os.startfile(CONTROL_MAP_DIR)

    def open_template_dir(self):
        os.makedirs(TEMPLATE_DIR, exist_ok=True)
        os.startfile(TEMPLATE_DIR)

    def package_debug_logs(self):
        os.makedirs(LOG_ARCHIVE_DIR, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        archive_path = os.path.join(LOG_ARCHIVE_DIR, f"gm_debug_bundle_{timestamp}.zip")
        candidates = []
        for file_name in os.listdir(BASE_DIR):
            lower_name = file_name.lower()
            if lower_name.endswith((".log", ".xml", ".html", ".json")) and (
                lower_name.startswith("ui_tars_")
                or lower_name in {"wt_automation.log", "gm_automation.log", "output.xml", "log.html", "report.html", "templates_index.json"}
            ):
                candidates.append(os.path.join(BASE_DIR, file_name))
        root_index = os.path.join(TEMPLATE_ROOT_DIR, "templates_index.json")
        if os.path.exists(root_index):
            candidates.append(root_index)
        if os.path.exists(LAST_RUN_REPORT_FILE):
            candidates.append(LAST_RUN_REPORT_FILE)
        if os.path.isdir(RUN_REPORT_DIR):
            for file_name in os.listdir(RUN_REPORT_DIR):
                if file_name.lower().endswith(".json"):
                    candidates.append(os.path.join(RUN_REPORT_DIR, file_name))
        config_path = self._get_config_path()
        if config_path and os.path.exists(config_path):
            candidates.append(config_path)

        existing_files = [path for path in candidates if os.path.isfile(path)]
        if not existing_files:
            messagebox.showinfo("提示", "当前没有可打包的调试日志文件。")
            return

        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zip_obj:
            for file_path in existing_files:
                try:
                    arcname = os.path.relpath(file_path, BASE_DIR)
                except ValueError:
                    arcname = os.path.basename(file_path)
                zip_obj.write(file_path, arcname)

        self._append_log(f"已完成日志打包：{archive_path}", tag="success")
        self.status_var.set("状态：日志打包完成")
        self.current_step_var.set("当前步骤：调试归档已生成")
        os.startfile(LOG_ARCHIVE_DIR)

    def _on_close(self):
        # 先取消挂起的去抖保存并立即 flush，避免退出时丢最后一次设置改动
        pending = getattr(self, "_state_save_after_id", None)
        if pending is not None:
            try:
                self.root.after_cancel(pending)
            except Exception:
                pass
            self._state_save_after_id = None
        try:
            self._save_launcher_state()
        except Exception:
            pass
        if self.process and self.process.poll() is None:
            should_close = messagebox.askyesno(
                "退出总控台",
                "当前自动化流程仍在运行中，确定退出并停止流程吗？",
            )
            if not should_close:
                return
            try:
                self.process.terminate()
            except OSError:
                pass
        for log_handle in getattr(self, "_launcher_subprocess_log_handles", []):
            try:
                log_handle.close()
            except OSError:
                pass
        self.root.destroy()


# ── 自动提权（UIPI 内容树隔离处置，2026-08-25）────────────────────────
# 背景：MUP(MUPSmartClient) 以管理员/高完整性运行，普通权限 WT 对它的 UIA 内容树
# 被 UIPI 整棵隔离（窗口能枚举到但 descendants=0，全部步骤报"未命中控件"）。
# Launcher 启动时若检测到"MUP 高完整性 + 本进程非高完整性"，用 ShellExecute runas
# 以管理员身份重启自身，使后续 Launcher/采集/Run 子进程继承提权令牌、能读到 MUP 内容。
# 使用 --no-elevate 可禁用；提权后的子进程带 _ELEVATED_RELAUNCH_FLAG 防死循环。
_ELEVATED_RELAUNCH_FLAG = "--wt-launched-elevated"
_ELEVATION_HINT_SHOWN = False


def _process_integrity_tier(pid):
    """进程完整性级别：'high'/'medium'/'low'/''（未知）。读取失败按未知处理。"""
    if not pid:
        return ""
    try:
        import re as _re
        import win32api as _wa
        import win32security as _ws
        h = _wa.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            th = _ws.OpenProcessToken(h, _ws.TOKEN_QUERY)
            info = _ws.GetTokenInformation(th, _ws.TokenIntegrityLevel)
            sid = info[0]
            s = _ws.ConvertSidToStringSid(sid)
            m = _re.search(r"S-1-16-(\d+)", s or "")
            rid = int(m.group(1)) if m else 0
        finally:
            try:
                _wa.CloseHandle(h)
            except Exception:
                pass
        if rid >= 0x3000:
            return "high"
        if rid >= 0x2000:
            return "medium"
        if rid > 0:
            return "low"
        return ""
    except Exception:
        return ""


def _runs_target_elevated():
    """是否存在以高完整性运行的 MUPSmartClient(MUP) 目标进程。"""
    try:
        import psutil
    except Exception:
        return False
    try:
        for p in psutil.process_iter(["pid", "name", "exe"]):
            try:
                name = (p.info.get("name") or "").lower()
                exe = (p.info.get("exe") or "").lower()
            except Exception:
                continue
            if "smartclient" not in name and not ("meteodyn" in exe and "universe" in exe):
                continue
            if _process_integrity_tier(p.info.get("pid")) == "high":
                return True
    except Exception:
        return False
    return False


def _should_relaunch_elevated():
    """需要自动提权的条件：未显式禁用、自身非高完整性、且存在高完整性的 MUP 目标。"""
    if _ELEVATED_RELAUNCH_FLAG in sys.argv or "--no-elevate" in sys.argv:
        return False
    if _process_integrity_tier(os.getpid()) == "high":
        return False
    if not _runs_target_elevated():
        return False
    return True


def _relaunch_elevated():
    """ShellExecute runas 以管理员身份重启自身（保留原命令行参数），返回是否已投递。"""
    try:
        if getattr(sys, "frozen", False):
            argv = subprocess.list2cmdline(sys.argv) + " " + _ELEVATED_RELAUNCH_FLAG
            target = sys.executable
        else:
            args = sys.argv if sys.argv else [os.path.basename(sys.argv[0])]
            argv = subprocess.list2cmdline(args) + " " + _ELEVATED_RELAUNCH_FLAG
            target = sys.executable
        result = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", target, argv, os.getcwd(), 1
        )
        return result > 32
    except Exception:
        return False


def _show_elevation_hint():
    """用户拒绝了提权（或提权失败）时，用 MessageBox 说明后果，避免静默失败再被误判。"""
    ctypes.windll.user32.MessageBoxW(
        None,
        "检测到目标软件(MUPSmartClient/Meteodyn Universe)以管理员权限运行，"
        "而本工具当前是普通权限。\n\n"
        "Windows 的 UIPI 隔离会阻止普通权限进程读取 MUP 的控件内容树，"
        "导致所有步骤报“未命中控件”。\n\n"
        "建议：以管理员身份启动本工具，或将 MUP 改为普通权限启动。\n\n"
        "（可先继续运行；若步骤失败，请按上述方式调整权限）",
        "WT Automation - 权限提示",
        0x40 | 0x1000,  # MB_ICONINFORMATION | MB_SYSTEMMODAL
    )


def _import_error_hint(exc):
    """把「模块 import 失败」区分为环境问题与真实缺陷，给出可执行的下一步。

    背景：各入口用 try/except 包住 import 并提示「XX 模块不可用：<异常>」。
    这个兜底本身是对的（fail-closed，不崩窗口），但它会把「解释器版本不对」
    显示成和「代码有 bug」一模一样的样子——用户看到
    `f-string: unmatched '('` 只会以为功能坏了。这里按异常特征补一句人话。
    """
    text = str(exc)
    version_related = (
        isinstance(exc, SyntaxError)
        or "f-string" in text
        or "unmatched" in text
        or "is_integer" in text
    )
    if version_related:
        return (
            "\n\n—— 这更像是解释器版本不匹配，不是功能缺陷。本项目兼容基线是 "
            "Python {}.{}（启动 bat 固定跑 py -3.11），当前是 {}.{}。\n"
            "请用「启动WT自动化总控台.bat」启动，或手动：py -3.11 WT_Launcher.py"
            .format(MIN_PYTHON[0], MIN_PYTHON[1],
                    sys.version_info[0], sys.version_info[1]))
    return ""


def _maybe_relaunch_elevated():
    """启动早期的自动提权入口：需要时先弹 UAC 以管理员重启，否则返回 False 正常启动。"""
    global _ELEVATION_HINT_SHOWN
    if not _should_relaunch_elevated():
        return False
    if _relaunch_elevated():
        return True  # 已投递提权重启，本进程退出
    if not _ELEVATION_HINT_SHOWN:
        _ELEVATION_HINT_SHOWN = True
        _show_elevation_hint()
    return False


MIN_PYTHON = (3, 11)


def _check_python_version():
    """启动即校验解释器版本，把「版本不对」直说成版本问题。

    为什么需要这道闸：启动 bat 固定跑 `py -3.11`，但开发者本地可能装了 3.14，
    于是代码里一旦用了 3.12+ 才有的语法/API（PEP 701 的 f-string 引号复用、
    `int.is_integer()`），在 3.14 下测全绿、在 3.11 下点按钮才炸，而且报错被
    各入口的 try/except 包成「XX 模块不可用：f-string: unmatched '('」——
    看起来像功能坏了，其实是解释器不对。这道闸让它一眼可见。

    低于下限：直接弹框退出（模块多半 import 不了，继续跑没意义）。
    高于下限：只警告——3.12+ 能跑，但代码必须保持 3.11 兼容，否则用户
    换回 bat 启动就炸。这条警告是给改代码的人看的。
    """
    if sys.version_info[:2] < MIN_PYTHON:
        message = (
            "Python 版本过低：当前 {}.{}，需要 {}.{} 或更高。\n\n"
            "请用「启动WT自动化总控台.bat」启动（它会选 py -3.11），"
            "或手动运行：py -3.11 WT_Launcher.py".format(
                sys.version_info[0], sys.version_info[1], *MIN_PYTHON))
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("Python 版本过低", message)
            root.destroy()
        except Exception:
            pass
        sys.stderr.write(message + "\n")
        return False
    if sys.version_info[:2] > MIN_PYTHON:
        # 不阻断，但必须留痕：全仓代码以 3.11 为兼容基线（见 MIN_PYTHON 注释）。
        sys.stderr.write(
            "[WARN] 当前 Python {}.{}，本项目兼容基线是 {}.{}；"
            "用更高版本验证过的代码不一定能在 bat 启动的 3.11 下运行。\n".format(
                sys.version_info[0], sys.version_info[1], *MIN_PYTHON))
    return True


def _apply_mup_profile_on_startup():
    """启动时把 MUP 命名连接灌进环境变量（数据库 / Vault / HPC 一处默认）。

    唯一实现在 ``mup_profiles.apply_startup_profile``（发送控制台共用）；
    这里只做导入失败的降级，不阻断启动。
    """
    try:
        import mup_profiles
        return mup_profiles.apply_startup_profile()
    except Exception as exc:  # noqa: BLE001
        return {"error": "连接配置模块不可用：{}".format(exc)}


def main():
    if not _check_python_version():
        return
    if _maybe_relaunch_elevated():
        return
    profile_result = _apply_mup_profile_on_startup()
    wt_dpi.enable_process_dpi_awareness()
    root = tk.Tk()
    wt_dpi.compute_scale(root)
    app = LauncherApp(root)
    try:
        app.show_startup_profile_note(profile_result)
    except Exception:  # noqa: BLE001 —— 提示失败不阻断启动
        pass
    root.mainloop()


if __name__ == "__main__":
    main()
