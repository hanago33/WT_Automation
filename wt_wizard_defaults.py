# encoding: utf-8
"""开始建站向导的纯默认值 / 候选列表助手（无 Tk、无 SQL、无文件写入）。

三件事从界面里抽出来，便于单测与复用：
  · 风向扇区生成（MUP 口径：整数度、22.5° 即 16 扇区、末项 360）；
  · 预览⑤「本次有效值」与来源提示（params > 解析值 > MUP 默认）；
  · 目标库 / 目标 vault 候选的排序、去重与自动配对。

界面只负责摆放控件；凡是「值从哪来、该选哪个」的判据都在这里，
避免预览、详细设置、状态栏各写一套互相漂移的规则。
"""
from __future__ import annotations

import math
import os
import re

# 与 WT_Launcher 现有口径一致（这里不 import 界面模块，避免循环依赖）。
DEFAULT_EPSG = 4531
COPY_DB_SUFFIXES = ("_verify", "_test", "_sandbox")
SYSTEM_DATABASES = ("master", "model", "msdb", "tempdb", "distribution")

# 预览⑤ 的默认口径。
PREVIEW_DEFAULT_CFD_THREADS = "4"          # 用户明确要求 4（MUP 默认 1）
PREVIEW_DEFAULT_SYNTHESIS_PARALLEL_CORE = "1"  # MUP 写者默认 1
PREVIEW_DEFAULT_ROUGHNESS_SOURCE = "ESA10m_2020"
PREVIEW_DEFAULT_ROUGHNESS_INDEX = "ESA2020.txt"
PREVIEW_DEFAULT_MAPPING_STEP = "100"       # mup_mapping_import.MappingSpec 默认 100 m

# 风向来源模式（详细设置 CFD 页）。
WIND_MODE_MEASURED = "参考塔实测扇区（推荐）"
WIND_MODE_STEP = "按步长生成"
WIND_MODE_MANUAL = "手工输入"
WIND_MODE_CHOICES = (WIND_MODE_MEASURED, WIND_MODE_STEP, WIND_MODE_MANUAL)
# 至少覆盖 MUP 常用步长；22.5° 是 MUP/写者默认的 16 扇区口径。
SECTOR_STEP_CHOICES = ("22.5", "30", "15", "10", "5", "45")
DEFAULT_SECTOR_STEP = 22.5

# 解析值缺失时，粗糙度「源类型」这些值不是库内显示名，不能当作 roughnessSource。
_ROUGHNESS_SOURCE_KINDS = ("", "none", "project", "explicit", "builtin")

# 预览⑤里「解析值/默认值」类字段：预填只是展示，未编辑不写 project.params.json。
# 一旦冻结成显式覆盖，后续换 tif/改文件名/补放本地粗糙度栅格都会被旧值压住
# （典型：粗糙度 source 被冻结成内置源，本地栅格层就再也进不了挂载计划）。
TRANSIENT_PREVIEW_KEYS = (
    "roughnessSource", "roughnessIndexFile", "terrainName",
    "targetEpsg", "turbineType", "cpVersion",
)

# 机型库直接选用（预览⑤ → 目标库扫描到的 WTType/版本）。
# 与 .wtg 解析是互斥的两种来源：turbineSource=library 时工作簿写现有类型/版本引用
# （existing-type/existing-version，只校验存在不写行），清除后回到 .wtg 解析。
TURBINE_SOURCE_LIBRARY = "library"
TURBINE_SOURCE_WTG = "wtg"
TURBINE_LIBRARY_KEYS = (
    "turbineSource", "turbineType", "cpVersion",
    "turbineTypeId", "turbineVersionId", "turbineSourceDb",
)


def library_selection_active(params) -> bool:
    """project.params.json 里是否已保存「机型库直接选用」。"""
    return _text((params or {}).get("turbineSource")).lower() == TURBINE_SOURCE_LIBRARY


def _object_name(obj) -> str:
    """名字取值：字符串原样，库对象取 .name（未知类型按字符串化，不静默变空）。"""
    if obj is None:
        return ""
    if isinstance(obj, str):
        return _text(obj)
    return _text(getattr(obj, "name", "")) or _text(obj)


def library_selection_params(entry, version, db="", type_id="", version_id="") -> dict:
    """一次机型库选择 → project.params.json 键值（界面与 fill 共用同一份口径）。

    `entry`/`version` 可以给名字字符串，也可以给 `mup_turbine_library` 的
    TurbineEntry/TurbineVersion 对象（按属性取名字与 Id）。
    """
    return {
        "turbineSource": TURBINE_SOURCE_LIBRARY,
        "turbineType": _object_name(entry),
        "cpVersion": _object_name(version),
        "turbineTypeId": _text(type_id) or _text(getattr(entry, "id", "")),
        "turbineVersionId": _text(version_id) or _text(getattr(version, "id", "")),
        "turbineSourceDb": _text(db) or _text(getattr(entry, "source_db", "")),
    }


def library_selection_label(params) -> str:
    """状态栏/预览提示用一句话（空串 = 当前不是库内选择）。"""
    params = params or {}
    if not library_selection_active(params):
        return ""
    type_name = _text(params.get("turbineType"))
    version = _text(params.get("cpVersion"))
    db_name = _text(params.get("turbineSourceDb"))
    return "库内机型 {}{}（{}）".format(
        type_name or "（未命名）", " / " + version if version else "",
        "库 " + db_name if db_name else "目标库")


# ---------------------------------------------------------------------------
# 逐元素机型/版本（综合机型混排，P1-4）
#
# 写者契约（mup_synthesis_import._resolve_seed_element_types）：--element-type
# 必须覆盖该综合的全部风机元素；--element-version 可选，未给的元素回退到
# --wt-type-version；两者都只作用于首种子，克隆行继承首种子、不接受单独版本。
# 这里只维护「显式覆盖」：未显式设置的元素由工作簿生成器用全局机型补齐；
# 界面表格、计数与启动门禁共用同一份 mixed_type_plan，不允许各写一套判据。
# ---------------------------------------------------------------------------
MIXED_TYPE_MODE_KEY = "elementTypeMode"
MIXED_TYPE_MODE_GLOBAL = "global"
MIXED_TYPE_MODE_MIXED = "mixed"
MIXED_TYPE_PARAM_TYPES = "elementTypes"
MIXED_TYPE_PARAM_VERSIONS = "elementVersions"
# 绘图元素（MTDElementMapping）的两套设置与风机元素分开落盘（2026-11-30 用户口径：
# MUP 自定义风场里「应用于绘图的风机类型」与「风机对应的风机类型」是两个设置）。
# 工作簿把它们搬到 mapping-types / mapping-versions（写者 --mapping-type /
# --mapping-version 逐绘图元素选快照）；未显式设置时由绘制器按「绘图默认机型」
# （synthesisDrawingType → 全局机型）或唯一机型自动挂。
MIXED_TYPE_PARAM_MAPPING_TYPES = "mappingTypes"
MIXED_TYPE_PARAM_MAPPING_VERSIONS = "mappingVersions"
MIXED_KIND_TURBINE = "turbine"
MIXED_KIND_DRAWING = "drawing"

MIXED_STATUS_READY = "就绪"
MIXED_STATUS_NO_TYPE = "未覆盖：无机型"
MIXED_STATUS_VERSION_NOT_IN_TYPE = "版本不属于机型"
MIXED_STATUS_VERSION_UNUSABLE = "版本不可用（缺曲线）"
MIXED_STATUS_VERSION_NOT_IN_PROJECT = "项目 .wtg 无此版本"
MIXED_STATUS_TYPE_NOT_FOUND = "机型不在项目 .wtg / 库内"
MIXED_STATUS_TYPE_NOT_IN_LIBRARY = "机型不在目标库"
MIXED_STATUS_VERSION_UNVERIFIED = "版本未校验（机型库未扫描）"
MIXED_STATUS_TYPE_UNVERIFIED = "机型未校验（机型库未扫描）"
MIXED_STATUS_GLOBAL_VERSION_NOT_IN_TYPE = "全局固定版本不属于机型"
MIXED_STATUS_GLOBAL_VERSION_NOT_IN_PROJECT = "全局固定版本不在项目 .wtg"
MIXED_STATUS_DRAWING_AUTO = "自动：全部风机同一机型"
MIXED_STATUS_DRAWING_UNRESOLVED = "绘图机型未指定：存在多个机型"


def mixed_mapping(value) -> dict:
    """逐元素覆盖的两种落盘形态 → 有序 dict：JSON 对象或 "元素=值;..." 文本。

    文本只在第一个 "=" 处切分（机型/版本名里可以再出现 "="）；空键/空值跳过
    （写者会按非法选择器拒绝，界面不替它猜）；同一元素重复出现时后者生效，
    与工作簿的 element-types 列同口径。
    """
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            name = _text(key)
            text = _text(item)
            if name and text:
                out[name] = text
        return out
    out = {}
    for chunk in re.split(r"[;；\n]", _text(value)):
        name, sep, text = chunk.partition("=")
        name = name.strip()
        text = text.strip()
        if sep and name and text:
            out[name] = text
    return out


def mixed_type_params(params):
    """(mode, types_map, versions_map)。

    有任一显式映射就按 mixed 处理（旧项目/手改 JSON 没写 elementTypeMode 时
    不能因为缺开关就丢掉映射）；没有映射时只认显式 "mixed"，其余一律 global。
    绘图元素映射（mappingTypes/mappingVersions）也参与模式判定，见
    mapping_type_params。
    """
    params = params if isinstance(params, dict) else {}
    types_map = mixed_mapping(params.get(MIXED_TYPE_PARAM_TYPES))
    versions_map = mixed_mapping(params.get(MIXED_TYPE_PARAM_VERSIONS))
    drawing_types_map, drawing_versions_map = mapping_type_params(params)
    mode = _text(params.get(MIXED_TYPE_MODE_KEY)).lower()
    if (mode == MIXED_TYPE_MODE_MIXED or types_map or versions_map
            or drawing_types_map or drawing_versions_map):
        mode = MIXED_TYPE_MODE_MIXED
    else:
        mode = MIXED_TYPE_MODE_GLOBAL
    return mode, types_map, versions_map


def mapping_type_params(params):
    """(绘图元素机型映射, 绘图元素版本映射)——「应用于绘图的风机类型/版本」。"""
    params = params if isinstance(params, dict) else {}
    return (mixed_mapping(params.get(MIXED_TYPE_PARAM_MAPPING_TYPES)),
            mixed_mapping(params.get(MIXED_TYPE_PARAM_MAPPING_VERSIONS)))


def project_type_versions(summary) -> dict:
    """解析摘要里的项目机型索引 {机型: {版本}}（与工作簿 turbine 行同源口径）。

    多 .wtg：turbine_curves 每份曲线的 model/version；没有任何 .wtg 曲线时回退
    turbine_type/cp_version。名字或版本缺失的条目不入索引——未知保持未知，
    门禁只对确实解析出的项目版本做硬校验。
    """
    summary = summary if isinstance(summary, dict) else {}
    curves = [item for item in (summary.get("turbine_curves") or [])
              if isinstance(item, dict) and _text(item.get("wtg"))]
    index = {}
    for item in curves:
        model = _text(item.get("model"))
        version = _text(item.get("version"))
        if model and version:
            index.setdefault(model, set()).add(version)
    if not curves:
        curve = _text(summary.get("turbine_curve"))
        model = _text(summary.get("turbine_type"))
        version = _text(summary.get("cp_version"))
        if curve and model and version:
            index[model] = {version}
    return index


def _mixed_row_status(type_name, explicit_version, global_version,
                      library_mode, project_index, library_index):
    """单行校验状态与是否冲突。未扫描的库只给「未校验」，不升级成冲突。"""
    version = explicit_version or global_version
    pinned = bool(version) and not explicit_version

    def _version_conflict(explicit_text, pinned_text):
        return (pinned_text if pinned else explicit_text), True

    if library_mode:
        if library_index is None:
            return (MIXED_STATUS_VERSION_UNVERIFIED if version
                    else MIXED_STATUS_TYPE_UNVERIFIED), False
        info = library_index.get(type_name)
        if info is None:
            return MIXED_STATUS_TYPE_NOT_IN_LIBRARY, True
        if version:
            if version not in info.get("versions", ()):
                return _version_conflict(MIXED_STATUS_VERSION_NOT_IN_TYPE,
                                         MIXED_STATUS_GLOBAL_VERSION_NOT_IN_TYPE)
            if version not in info.get("usable", ()):
                return MIXED_STATUS_VERSION_UNUSABLE, True
        return MIXED_STATUS_READY, False
    if type_name in project_index:
        if version and version not in project_index[type_name]:
            return _version_conflict(MIXED_STATUS_VERSION_NOT_IN_PROJECT,
                                     MIXED_STATUS_GLOBAL_VERSION_NOT_IN_PROJECT)
        return MIXED_STATUS_READY, False
    if library_index is not None:
        info = library_index.get(type_name)
        if info is None:
            return MIXED_STATUS_TYPE_NOT_FOUND, True
        if version:
            if version not in info.get("versions", ()):
                return _version_conflict(MIXED_STATUS_VERSION_NOT_IN_TYPE,
                                         MIXED_STATUS_GLOBAL_VERSION_NOT_IN_TYPE)
            if version not in info.get("usable", ()):
                return MIXED_STATUS_VERSION_UNUSABLE, True
        return MIXED_STATUS_READY, False
    if version:
        return MIXED_STATUS_VERSION_UNVERIFIED, False
    return MIXED_STATUS_TYPE_UNVERIFIED, False


def mixed_type_plan(elements, params, project_index=None, library_index=None,
                    global_type=None, global_version=None,
                    library_mode=None, drawing_elements=None,
                    drawing_default_type=None) -> dict:
    """逐元素混排的完整判定（界面表格、状态栏与启动门禁共用）。

    `library_index` 为 None 表示目标库还没扫描（只按项目 .wtg 校验）；传 dict
    表示已扫描，机型/版本按目标库硬校验。未知一律停在「未校验」，不升级为冲突
    ——写者仍会 fail-closed，界面不越权替写者裁决。

    `drawing_elements`（绘图元素 label 清单；None = 不参与计划，门禁用不到）：
    「应用于绘图的风机类型」必须与「风机对应的风机类型」一致（2026-12-01 用户
    口径）。解析顺序与工作簿/写者同源：显式 mappingTypes → 全部风机元素恰 1 个
    机型时自动挂 → 混排时用绘图默认机型（synthesisDrawingType，人工默认）→
    仍无法确定才 fail-closed。`drawing_default_type` 由调用方只传
    synthesisDrawingType（未保存时为空）；本模块不猜界面默认值。
    """
    params = params if isinstance(params, dict) else {}
    mode, types_map, versions_map = mixed_type_params(params)
    drawing_types_map, drawing_versions_map = mapping_type_params(params)
    names = []
    for name in elements or []:
        text = _text(name)
        if text and text not in names:
            names.append(text)
    drawing_names = []
    for name in drawing_elements or []:
        text = _text(name)
        if text and text not in drawing_names and text not in names:
            drawing_names.append(text)
    if global_type is None:
        global_type = _text(params.get("turbineType"))
    if global_version is None:
        global_version = _text(params.get("synthesisWtTypeVersion"))
    if library_mode is None:
        library_mode = (
            _text(params.get("turbineSource")).lower() == TURBINE_SOURCE_LIBRARY)
    project_index = project_index if isinstance(project_index, dict) else {}
    if library_index is not None and not isinstance(library_index, dict):
        library_index = None
    stale_keys = (set(types_map) | set(versions_map)) - set(names)
    if drawing_elements is not None:
        # 只有调用方给了绘图元素清单才判绘图键是否遗留；门禁（没有绘图清单）
        # 不能把已保存的 mappingTypes 错报成「本文件夹不存在」。
        stale_keys |= ((set(drawing_types_map) | set(drawing_versions_map))
                       - set(drawing_names))
    stale = sorted(stale_keys)
    rows = []
    type_set = set()
    snapshots = set()
    covered = 0
    uncovered = 0
    conflicts = 0
    for name in names:
        explicit_type = types_map.get(name, "")
        explicit_version = versions_map.get(name, "")
        eff_type = explicit_type or global_type
        eff_version = explicit_version or global_version
        if mode == MIXED_TYPE_MODE_GLOBAL:
            source = "统一机型"
            status = MIXED_STATUS_READY if eff_type else "统一机型（未填机型）"
            problem = False
            row_uncovered = not bool(eff_type)
        elif not eff_type:
            source = ("显式版本（机型继承全局）" if explicit_version
                      else "继承全局")
            status = MIXED_STATUS_NO_TYPE
            problem = True
            row_uncovered = True
        else:
            if explicit_type and explicit_version:
                source = "显式机型+版本"
            elif explicit_type:
                source = "显式机型"
            elif explicit_version:
                source = "显式版本（机型继承全局）"
            else:
                source = "继承全局"
            status, problem = _mixed_row_status(
                eff_type, explicit_version, global_version, library_mode,
                project_index, library_index)
            row_uncovered = False
        if eff_type:
            covered += 1
            type_set.add(eff_type)
            snapshots.add((eff_type, eff_version))
        if row_uncovered:
            uncovered += 1
        elif problem:
            conflicts += 1
        rows.append({
            "element": name,
            "kind": MIXED_KIND_TURBINE,
            "type": eff_type,
            "version": eff_version,
            "explicit_type": explicit_type,
            "explicit_version": explicit_version,
            "source": source,
            "status": status,
            "problem": problem,
            "uncovered": row_uncovered,
        })
    if drawing_names:
        # 绘图机型解析顺序与工作簿 fill 同源（2026-12-01 用户口径）：
        #   显式逐绘图映射（人工）→ 全部风机元素恰 1 个机型（自动）→
        #   绘图默认机型（仅混排时的人工默认）→ 无法确定（fail-closed）。
        # 单机型项目里绘图默认机型若与风机机型不同必须被忽略：MUP 的
        # 「应用于绘图的风机类型」必须与「风机对应的风机类型」一致。
        element_types = set(type_set)
        drawing_default = _text(drawing_default_type)
        for name in drawing_names:
            explicit_type = drawing_types_map.get(name, "")
            explicit_version = drawing_versions_map.get(name, "")
            auto_by_elements = False
            if explicit_type:
                eff_type = explicit_type
                source = ("显式机型+版本（绘图）" if explicit_version
                          else "显式机型（绘图）")
            elif len(element_types) == 1:
                eff_type = next(iter(element_types))
                auto_by_elements = True
                source = "自动：唯一机型"
                if drawing_default and drawing_default != eff_type:
                    source = ("自动：全部风机同一机型（忽略绘图默认机型 {}）".format(
                        drawing_default))
            elif drawing_default:
                eff_type = drawing_default
                source = "绘图默认机型（混排人工指定）"
            else:
                eff_type = ""
                source = "未指定"
            eff_version = explicit_version or global_version
            if not eff_type:
                # 全局模式与风机行同口径：还没填机型 = 未覆盖，不算冲突。
                status = ("统一机型（未填机型）"
                          if mode == MIXED_TYPE_MODE_GLOBAL
                          else MIXED_STATUS_DRAWING_UNRESOLVED)
                problem = mode != MIXED_TYPE_MODE_GLOBAL
                row_uncovered = True
            else:
                status, problem = _mixed_row_status(
                    eff_type, explicit_version, global_version, library_mode,
                    project_index, library_index)
                if (not problem and auto_by_elements):
                    status = MIXED_STATUS_DRAWING_AUTO
                row_uncovered = False
            if eff_type:
                covered += 1
                type_set.add(eff_type)
                snapshots.add((eff_type, eff_version))
            if row_uncovered:
                uncovered += 1
            elif problem:
                conflicts += 1
            rows.append({
                "element": name,
                "kind": MIXED_KIND_DRAWING,
                "type": eff_type,
                "version": eff_version,
                "explicit_type": explicit_type,
                "explicit_version": explicit_version,
                "source": source,
                "status": status,
                "problem": problem,
                "uncovered": row_uncovered,
            })
    conflicts += len(stale)
    return {
        "mode": mode,
        "rows": rows,
        "stale": stale,
        "type_count": len(type_set),
        "snapshot_count": len(snapshots),
        "covered": covered,
        "total": len(names) + len(drawing_names),
        "uncovered": uncovered,
        "conflicts": conflicts,
        "problems": uncovered + conflicts,
    }


def mixed_type_gate_issues(params, summary) -> list:
    """全链启动前的硬门禁：逐元素映射必须无未覆盖/无冲突才放行。

    只拦「离线可判定」的问题：旧项目遗留元素键、未覆盖风机元素、项目 .wtg
    已解析出的版本不属于所选机型。机型名不在项目解析结果里（例如换成库内机型）
    留作「未校验」——写者仍会按目标库 fail-closed。
    """
    mode, _types_map, _versions_map = mixed_type_params(params)
    if mode != MIXED_TYPE_MODE_MIXED:
        return []
    summary = summary if isinstance(summary, dict) else {}
    elements = []
    for item in summary.get("turbines") or []:
        name = _text((item or {}).get("name")) if isinstance(item, dict) else _text(item)
        if name and name not in elements:
            elements.append(name)
    plan = mixed_type_plan(elements, params,
                           project_index=project_type_versions(summary),
                           library_index=None)
    issues = []
    if plan["stale"]:
        shown = "、".join(plan["stale"][:10])
        issues.append(
            "逐元素机型/版本含本项目不存在的元素（可能来自切换前的旧项目）：{}"
            "{}".format(shown, "…" if len(plan["stale"]) > 10 else ""))
    uncovered = [row["element"] for row in plan["rows"] if row["uncovered"]]
    if uncovered:
        shown = "、".join(uncovered[:10])
        issues.append(
            "逐元素混排未覆盖 {} 个风机元素（需逐元素补机型，或在第 1 步「全局机型」"
            "填一个默认机型）：{}{}".format(
                len(uncovered), shown, "…" if len(uncovered) > 10 else ""))
    conflicts = [row for row in plan["rows"]
                 if row["problem"] and not row["uncovered"]]
    if conflicts:
        detail = "；".join("{}（{}）".format(row["status"], row["element"])
                          for row in conflicts[:10])
        issues.append("逐元素机型/版本有 {} 个冲突：{}{}".format(
            len(conflicts), detail, "…" if len(conflicts) > 10 else ""))
    return issues


def generate_sector_directions(step) -> list[int]:
    """按步长生成整数度风向列表（MUP 口径，floor 到整数）。

    对 i=1..n（n=360/步长）取 int(step*i)，末项必须正好 360。22.5° 时得到
    `22,45,67,...,337,360`（16 个），与 mup_project_excel_fill.DEFAULT_CFD_DIRECTIONS
    逐项相同；30/45/15/10/5 分别是 12/8/24/36/72 个。

    非法步长（非数字、<=0、不能整除 360、产生重复方向）一律 ValueError：
    写者按整数列消费，界面不能静默生成一张写不进库的方向表。
    """
    try:
        value = float(str(step).strip())
    except (TypeError, ValueError):
        raise ValueError("扇区步长必须是数字：{!r}".format(step))
    if not math.isfinite(value) or value <= 0:
        raise ValueError("扇区步长必须大于 0：{!r}".format(step))
    count = 360.0 / value
    rounded = int(round(count))
    if rounded < 1 or abs(count - rounded) > 1e-9:
        raise ValueError("扇区步长必须能整除 360：{!r}".format(step))
    directions = [int(value * index) for index in range(1, rounded + 1)]
    if directions[-1] != 360:
        raise ValueError("扇区步长 {!r} 无法落到 360°".format(step))
    if len(set(directions)) != len(directions):
        raise ValueError("扇区步长 {!r} 会生成重复方向".format(step))
    return directions


def format_sector_directions(directions) -> str:
    """整数方向列表 → 界面/工作簿共用的逗号串；非法值原样跳过。"""
    values = []
    for item in directions or []:
        try:
            values.append(str(int(item)))
        except (TypeError, ValueError):
            continue
    return ",".join(values)


def sector_step_for_directions(directions) -> float:
    """若方向串恰好等于某个候选步长的生成结果，返回该步长；否则 0。"""
    text = format_sector_directions(directions)
    if not text:
        return 0.0
    for step_text in SECTOR_STEP_CHOICES:
        try:
            if format_sector_directions(
                    generate_sector_directions(step_text)) == text:
                return float(step_text)
        except ValueError:
            continue
    return 0.0


def direction_defaults(saved_text="", reference_directions=None) -> dict:
    """详细设置 CFD 页的初始风向状态。

    返回 {"mode", "step", "directions", "count", "reference_directions"}：
      · 已保存的方向优先；恰好等于实测/某步长生成结果时自动标成对应模式；
      · 没有保存值：有实测扇区 → 参考塔实测；否则 22.5° 步长 → 16 扇区。
    """
    reference = [int(value) for value in (reference_directions or [])
                 if str(value).strip().lstrip("-").isdigit()]
    reference_text = format_sector_directions(reference)
    # 旧 project.params.json 可能用逗号/分号/空白分隔；三种都认，避免静默丢已保存值。
    saved_tokens = [token for token in
                    re.split(r"[,，;；\s]+", str(saved_text or "")) if token]
    saved = format_sector_directions(
        [token for token in saved_tokens if token.lstrip("-").isdigit()])
    if saved:
        if reference_text and saved == reference_text:
            return {"mode": WIND_MODE_MEASURED, "step": DEFAULT_SECTOR_STEP,
                    "directions": saved, "count": len(saved.split(",")),
                    "reference_directions": reference_text}
        matched_step = sector_step_for_directions(saved.split(","))
        if matched_step:
            return {"mode": WIND_MODE_STEP, "step": matched_step,
                    "directions": saved, "count": len(saved.split(",")),
                    "reference_directions": reference_text}
        return {"mode": WIND_MODE_MANUAL, "step": DEFAULT_SECTOR_STEP,
                "directions": saved, "count": len(saved.split(",")),
                "reference_directions": reference_text}
    if reference_text:
        return {"mode": WIND_MODE_MEASURED, "step": DEFAULT_SECTOR_STEP,
                "directions": reference_text, "count": len(reference),
                "reference_directions": reference_text}
    generated = format_sector_directions(
        generate_sector_directions(DEFAULT_SECTOR_STEP))
    return {"mode": WIND_MODE_STEP, "step": DEFAULT_SECTOR_STEP,
            "directions": generated, "count": len(generated.split(",")),
            "reference_directions": ""}


def _text(value) -> str:
    return str(value if value is not None else "").strip()


def preview_param_defaults(summary=None, params=None, epsg=None,
                           epsg_source="", library_roughness=False) -> dict:
    """预览⑤ 每个字段的本次有效值 + 来源提示。

    `params`（project.params.json 已保存覆盖）优先；否则用解析值；再否则用 MUP/
    写者默认。返回 {key: {"value", "hint"}}，界面只负责把 value 填进输入框、hint
    放到右侧标签。清空输入框再保存 = 删除覆盖，回到这里给出的解析值/默认值。
    """
    summary = summary or {}
    params = params or {}

    def saved(key):
        return _text(params.get(key))

    if epsg is None:
        raw_epsg = _text(summary.get("target_epsg")) or _text(summary.get("terrain_epsg"))
        try:
            epsg = int(raw_epsg) if raw_epsg else DEFAULT_EPSG
        except (TypeError, ValueError):
            epsg = DEFAULT_EPSG
        if not epsg_source:
            epsg_source = ("tif GeoKeys" if _text(summary.get("terrain_epsg")).isdigit()
                           else "默认 {}".format(DEFAULT_EPSG))
    epsg = int(epsg)

    def entry(value, hint):
        return {"value": _text(value), "hint": hint}

    def saved_hint(fallback):
        return "当前：project.params.json 已保存覆盖；清空回到{}".format(fallback)

    rows = {}

    value = saved("cfdThreads")
    rows["cfdThreads"] = entry(
        value or PREVIEW_DEFAULT_CFD_THREADS,
        saved_hint("默认 4（MUP 默认 1，本项目建议 4；写入 DAS_NumberThreads）")
        if value else
        "默认 4（MUP 默认 1，本项目建议 4；写入 DAS_NumberThreads）")

    value = saved("synthesisParallelCore")
    rows["synthesisParallelCore"] = entry(
        value or PREVIEW_DEFAULT_SYNTHESIS_PARALLEL_CORE,
        saved_hint("MUP 默认 1")
        if value else "MUP 默认 1（写入 synthesis 的 parallel-core）")

    parsed_source = _text(summary.get("roughness_source"))
    if parsed_source.lower() in _ROUGHNESS_SOURCE_KINDS:
        parsed_source = ""
    value = saved("roughnessSource")
    rough_hint = ""
    if value:
        rough_hint = saved_hint(
            "解析值" if parsed_source else PREVIEW_DEFAULT_ROUGHNESS_SOURCE)
    elif parsed_source:
        rough_hint = "解析值（项目文件夹）；库内没有该源时请改回 {}".format(
            PREVIEW_DEFAULT_ROUGHNESS_SOURCE)
    else:
        rough_hint = "默认 {}".format(PREVIEW_DEFAULT_ROUGHNESS_SOURCE)
    rows["roughnessSource"] = entry(
        value or parsed_source or PREVIEW_DEFAULT_ROUGHNESS_SOURCE, rough_hint)

    parsed_index = _text(summary.get("roughness_index"))
    value = saved("roughnessIndexFile")
    if library_roughness and not value:
        # 库内粗糙度层不吃“默认/解析出来的 ESA2020.txt”：填充器的库内分支只认
        # 人工显式覆盖（W6 P1-1），把默认值显示成有效值会让用户以为它已生效，
        # dry-run 放行、apply 才因缺 index-file 失败（内网 2026-12-08）。
        # OGC 源由写者按官方 ini 自动配对，可以留空；文件型层必须在这里填。
        rows["roughnessIndexFile"] = entry(
            "",
            "库内粗糙度层：OGC 源按官方 ini 自动配对，可留空；"
            "文件型条目（MTDFileRoughness）必须显式填与源匹配的对照表"
            "（例如 ESA2020.txt），默认值不会自动套用于库内条目")
    else:
        rows["roughnessIndexFile"] = entry(
            value or parsed_index or PREVIEW_DEFAULT_ROUGHNESS_INDEX,
            saved_hint("解析值" if parsed_index else PREVIEW_DEFAULT_ROUGHNESS_INDEX)
            if value else
            ("解析：{}".format(parsed_index) if parsed_index else
             "默认 {}".format(PREVIEW_DEFAULT_ROUGHNESS_INDEX)))

    if summary.get("roughness_raster_files"):
        # 项目自带栅格由②的挂载计划管理；这里不要把「项目无文件」写进 hint，
        # 也不要暗示本字段会覆盖本地栅格层。
        supplement = "项目粗糙度栅格由②的挂载计划管理；此处的源/索引仅用于库内补充层"
        rows["roughnessSource"]["hint"] += "；" + supplement
        rows["roughnessIndexFile"]["hint"] += "；" + supplement

    value = saved("mappingStep")
    rows["mappingStep"] = entry(
        value or PREVIEW_DEFAULT_MAPPING_STEP,
        saved_hint("默认 100 m（MUP MappingSpec）")
        if value else
        "默认 100 m（MUP MappingSpec）；角点跨度不能被步长整除时写者会拒绝")

    # 绘图高度：美迪问答第12期 Q4——绘图高度是绘图相对地表的高度，取决于希望
    # 得到哪个高度的风资源图谱（通常轮毂高度）。默认优先取机位点（JWD）轮毂高
    # 的多数值（混排时按机位数量取多数），其次 .wtg SuggestedHeights，再退 CFT。
    # 没有跨项目默认值（旧 125 m 是 test 站金样）；⑤ 里仍可人工覆盖。
    parsed_hub = _text(summary.get("drawing_hub_height"))
    hub_source = _text(summary.get("drawing_hub_height_source"))
    if not parsed_hub:
        parsed_hub = next((_text(item.get("hub_height"))
                           for item in (summary.get("turbine_curves") or [])
                           if _text(item.get("hub_height"))), "")
        hub_source = ".wtg"
    if not parsed_hub:
        parsed_hub = _text(summary.get("turbine_hub_height"))
        hub_source = "CFT信息.txt"
    hub_label = {"JWD": "JWD 机位多数轮毂高",
                 ".wtg": ".wtg SuggestedHeights",
                 "CFT信息.txt": "CFT信息.txt"}.get(hub_source, "轮毂高")
    value = saved("mappingHeight")
    rows["mappingHeight"] = entry(
        value or parsed_hub,
        saved_hint("解析的轮毂高度 {} m".format(parsed_hub) if parsed_hub else "必填")
        if value else
        ("解析：{} {} m".format(hub_label, parsed_hub) if parsed_hub else
         "必填：绘图高度=想要的资源图谱高度（美迪问答第12期，通常轮毂高）；"
         "CFT信息.txt/.wtg 未给出时必须手工填"))

    parsed_terrain = _text(summary.get("terrain_name"))
    value = saved("terrainName")
    rows["terrainName"] = entry(
        value or parsed_terrain,
        saved_hint("解析值" if parsed_terrain else "文件名解析/模板")
        if value else
        ("解析值（文件名）" if parsed_terrain else
         "未解析到；可手工填写（留空 = 按文件名/模板）"))

    value = saved("targetEpsg")
    epsg_hint = epsg_source or "默认 {}".format(DEFAULT_EPSG)
    rows["targetEpsg"] = entry(
        value or str(epsg),
        saved_hint("{} 的解析值".format(epsg_hint))
        if value else
        "{}；人工值必须与 tif GeoKeys 一致，否则工作簿生成阶段会拒绝".format(epsg_hint))

    parsed_turbine = _text(summary.get("turbine_type"))
    library_selected = library_selection_active(params)
    value = saved("turbineType")
    rows["turbineType"] = entry(
        value or parsed_turbine,
        "库内选择（点「清除选择」回到 .wtg 解析；直接改名 = 按手填名字）"
        if library_selected else
        (saved_hint("解析值") if value else
         ("解析值" if parsed_turbine else "未解析到；可手工填写或从机型库选用")))

    parsed_cp = _text(summary.get("cp_version"))
    value = saved("cpVersion")
    rows["cpVersion"] = entry(
        value or parsed_cp,
        "库内选择（点「清除选择」回到 .wtg 解析；直接改名 = 按手填名字）"
        if library_selected else
        (saved_hint("解析值") if value else
         ("解析值" if parsed_cp else "未解析到；可手工填写或从机型库选用")))

    return rows


def merge_param_values(current, values) -> dict:
    """保存语义：非空写入、空值删除（回到解析值/默认），不新增并行键。"""
    merged = dict(current or {})
    for key, value in (values or {}).items():
        text = _text(value)
        if text:
            merged[key] = text
        else:
            merged.pop(key, None)
    return merged


def preview_override_values(entered, initial, baseline,
                            transient_keys=TRANSIENT_PREVIEW_KEYS) -> dict:
    """预览⑤保存时要写入/删除的覆盖（未列出的键保持原样）。

    · 未编辑 + 解析值类字段：不写（保持动态解析，避免冻结旧值、压住后续自动识别）；
    · 未编辑 + 操作项（CFD/综合核数、绘图步长）：写入当前显示值（所见即所用）；
    · 编辑后等于本次解析值/默认值：写空串（调用方删键，回到动态解析）；
    · 其它编辑：写入输入值。
    """
    changed = {}
    for key, text in (entered or {}).items():
        value = _text(text)
        shown = _text((initial or {}).get(key))
        base = _text((baseline or {}).get(key))
        if value == shown:
            if key in transient_keys:
                continue
            changed[key] = value
            continue
        changed[key] = "" if value == base else value
    return changed


def target_db_candidates(names, active_db="", copy_suffixes=COPY_DB_SUFFIXES,
                         system_databases=SYSTEM_DATABASES) -> list[dict]:
    """目标库候选：当前连接配置的主库置顶，副本库其次，其他用户库最后。

    · 系统库（master/model/msdb/tempdb/distribution）一律排除；
    · 大小写不敏感去重；组内按名称稳定排序；
    · 当前配置的 database 即使 SQL 列不出来（连不上/权限不足）也要出现在第一位，
      否则用户看到主库名却选不到，只能手输。
    """
    system = {str(name).strip().lower() for name in system_databases}
    suffixes = tuple(str(item).lower() for item in copy_suffixes)
    ordered = []
    seen = set()

    def _kind(name):
        low = name.lower()
        if low.endswith(suffixes):
            return "copy"
        if main and low == main.lower():
            return "main"
        return "user"

    def _add(name, kind=None):
        text = _text(name)
        low = text.lower()
        if not text or low in system or low in seen:
            return
        seen.add(low)
        ordered.append({"name": text, "kind": kind or _kind(text)})

    main = _text(active_db)
    if main:
        _add(main)
    cleaned = []
    for item in names or []:
        text = _text(item)
        if text and text.lower() not in seen:
            cleaned.append(text)
    for name in sorted(cleaned, key=str.lower):
        if name.lower().endswith(suffixes):
            _add(name, "copy")
    for name in sorted(cleaned, key=str.lower):
        _add(name, "user")
    return ordered


def target_db_hint(rows) -> str:
    """状态栏用一句话：主库是谁、副本库/其他用户库各几个。"""
    rows = list(rows or [])
    if not rows:
        return "候选列表为空（连不上 SQL 时仍可手输库名）。"
    main = next((row["name"] for row in rows if row["kind"] == "main"), "")
    copies = sum(1 for row in rows if row["kind"] == "copy")
    users = sum(1 for row in rows if row["kind"] == "user")
    if main:
        text = "候选：主库 {}（连接配置，置顶）；副本库 {} 个；其他用户库 {} 个。".format(
            main, copies, users)
    else:
        text = "候选：当前连接配置未识别主库；副本库 {} 个；其他用户库 {} 个。".format(
            copies, users)
    return text


def profile_vault_value(profile) -> str:
    """配置的 vault 值：local/shared 用 root，ftp 用 uri；不猜不拼。"""
    vault = (profile or {}).get("vault") or {}
    kind = _text(vault.get("kind")).lower()
    if kind == "ftp":
        return _text(vault.get("uri"))
    return _text(vault.get("root"))


def is_ftp_vault(value) -> bool:
    """FTP URI 不是 Windows 路径；调用方必须先判类型再 isdir。"""
    return _text(value).lower().startswith("ftp://")


def _dedupe_key(value: str) -> str:
    text = _text(value)
    if is_ftp_vault(text):
        return text.lower().rstrip("/")
    return text.replace("\\", "/").rstrip("/").lower()


def vault_candidates(profiles, active_profile=None, prod_root="",
                     copy_default="") -> list[dict]:
    """目标 vault 候选（按优先级去重，值本身即界面/启动逻辑使用的路径或 URI）。

    顺序：当前连接配置 → 其他已保存配置 → 生产 vault → 副本 vault 默认值。
    """
    rows = []
    seen = set()

    def _add(value, label):
        text = _text(value)
        key = _dedupe_key(text)
        if not text or not key or key in seen:
            return
        seen.add(key)
        rows.append({"value": text, "label": label, "ftp": is_ftp_vault(text)})

    ordered = []
    if active_profile:
        ordered.append(active_profile)
    active_name = _text((active_profile or {}).get("name")).lower()
    for profile in profiles or []:
        if active_name and _text((profile or {}).get("name")).lower() == active_name:
            continue
        ordered.append(profile)
    for profile in ordered:
        name = _text((profile or {}).get("name")) or "未命名配置"
        value = profile_vault_value(profile)
        if not value:
            continue
        suffix = "，FTP 可写" if is_ftp_vault(value) else ""
        label = ("当前连接配置（{}{}）".format(name, suffix)
                 if profile is active_profile else "配置 {}（只读{}）".format(name, suffix))
        _add(value, label)
    _add(prod_root, "生产 vault（主库用）")
    _add(copy_default, "副本 vault（产物目录）")
    return rows


def vault_candidate_label(rows, value) -> str:
    """候选行里该值的展示标签（当前配置/生产/副本）；手输值返回空串。"""
    key = _dedupe_key(value)
    if not key:
        return ""
    for row in rows or []:
        if _dedupe_key((row or {}).get("value")) == key:
            return _text((row or {}).get("label"))
    return ""


def vault_for_target_db(target_db, profiles, prod_root="", is_main=False,
                        copy_suffixes=COPY_DB_SUFFIXES, active_profile=None):
    """目标库 → 自动选中的 vault。

    返回 None = 不自动改（保留用户手选或留空走副本默认）；
    返回 ""/路径/URI = 应自动选中。

    主库：配置声明了就用配置的 vault，否则生产 vault。
    副本库：**生产 vault 是共享 FTP 时主副库共用同一个**（2026-11-26 用户口径：
    内网只有一个 .50 vault，副本库测试也写它）；副本库自己的连接条目声明了 FTP
    vault 时优先用它。本地/UNC 生产 vault 仍不自动配给副本库，避免副本写入落进
    生产本地目录。
    """
    text = _text(target_db)
    if not text:
        return None
    if text.lower().endswith(tuple(str(item).lower() for item in copy_suffixes)):
        # 副本库自己也有连接配置时，优先用它声明的 FTP vault（内网
        # 「Sandbox SQL Server」这类条目）；其次当前连接的 FTP、生产 vault。
        for profile in profiles or []:
            database = _text(((profile or {}).get("db") or {}).get("database"))
            if database and database.lower() == text.lower():
                value = profile_vault_value(profile)
                if is_ftp_vault(value):
                    return value
        value = profile_vault_value(active_profile) if active_profile else ""
        if not is_ftp_vault(value):
            value = _text(prod_root)
        return value if is_ftp_vault(value) else None
    for profile in profiles or []:
        database = _text(((profile or {}).get("db") or {}).get("database"))
        if database and database.lower() == text.lower():
            return profile_vault_value(profile) or _text(prod_root)
    if is_main:
        return _text(prod_root)
    return None


def prod_db_env_append(existing, database) -> str:
    """把 database 追加进 MUP_PROD_DBS 分号列表（去重、保序）；已存在返回原串。"""
    target = _text(database)
    if not target:
        return _text(existing)
    names = [item.strip() for item in str(existing or "").split(";") if item.strip()]
    if any(item.lower() == target.lower() for item in names):
        return _text(existing)
    names.append(target)
    return ";".join(names)


def path_is_under(candidate, root) -> bool:
    """Windows 路径包含判断（大小写不敏感）；空值/URI 不参与。"""
    left = _text(candidate)
    right = _text(root)
    if not left or not right or is_ftp_vault(left) or is_ftp_vault(right):
        return False

    def _norm(value):
        return os.path.normcase(
            os.path.normpath(value.replace("/", os.sep)))

    try:
        return os.path.commonpath([_norm(left), _norm(right)]) == _norm(right)
    except (ValueError, OSError):
        return False