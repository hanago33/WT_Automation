# encoding: utf-8
"""结构化提取 MUP 安装目录 PROD_default_parameters.ini（软件行为参数库）。

价值（对自动化流程）：
- roughness_pairs()：官方"粗糙度源 ↔ 索引文件"映射（实测 8 组，含 Config_5 并列
  WC10_2020↔ESA2020.txt / WC10_2021↔ESA2021.txt）。可用于"选择粗糙度索引文件"
  步骤的后置一致性校验（选了 ESA2020.txt 应对应 rough:WC10_2020 源）。
  同段并列多值按**段内出现顺序位置配对**，不再被 get_parameter() 的「后出现者覆盖」
  吃掉一组（2026-11-06 修复；修复前实测只回 7 组，GUI 默认源 WC10_2020↔ESA2020.txt 丢失）。
  段内两个键数量不等时整段不配对，理由落 roughness_pair_notes()，宁可少一组不给错位的。
- roughness_source_to_correspondance() / correspondance_to_roughness_source()：
  正/反向查询，供 Agent 编排与运行校验。
- rough_layers()：GeoData_RoughLayers 可用图层清单。
- get_parameter()：按需取任意参数（CFD/DAS/NS/OPT、IO 目录、Cluster 等）。

安装目录复用 mup_assets 的探测（configure_mup_install_dir / install_dir），
零外部依赖；缺失时全部降级为空，不阻塞自动化。
"""
import os
from functools import lru_cache

from mup_assets import configure_mup_install_dir, install_dir, clear_cache as _clear_asset_cache

PROD_FILE_NAME = "PROD_default_parameters.ini"
CUSTOM_FILE_NAME = "Customer_default_parameters.ini"

# 粗糙度配对用的两个键后缀（段名 = 键去掉后缀，如 MTDSiteGeoServerConfig_5）。
SRC_KEY_SUFFIX = "_RoughnessSourceName"
FILE_KEY_SUFFIX = "_CorrespondanceFileName"


def _prod_path():
    d = install_dir()
    return os.path.join(d, PROD_FILE_NAME) if d else ""


def _custom_path():
    d = install_dir()
    return os.path.join(d, CUSTOM_FILE_NAME) if d else ""


def _read_lines(path):
    """读取 INI 有效行（去空行/注释），返回 [(key, value)]（保留重复键顺序）。"""
    if not path or not os.path.exists(path):
        return []
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith(";") or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if k:
                    out.append((k, v))
    except OSError:
        return []
    return out


@lru_cache(maxsize=2)
def _prod_lines():
    return _read_lines(_prod_path())


@lru_cache(maxsize=2)
def _custom_lines():
    return _read_lines(_custom_path())


def _merged_lines():
    """PROD 为基座，Customer 覆盖（后出现者覆盖前者）。"""
    lines = list(_prod_lines())
    seen = {k for k, _ in lines}
    for k, v in _custom_lines():
        if k in seen:
            lines = [(k2, v2) for k2, v2 in lines if k2 != k]
        lines.append((k, v))
        seen.add(k)
    return lines


def roughness_pairs():
    """官方"粗糙度源 ↔ 索引文件"配对列表（按段出现顺序、段内出现顺序）。

    返回 [(source, correspondance_file), ...]；source 形如 "rough:WC10_2020"。
    官方 PROD_default_parameters.ini 实测 8 组：MTDSiteGeoServer（默认段）+ Config_0~5，
    其中 MTDSiteGeoServerConfig_5 一段**并列两组**（:36-39
    WC10_2020↔ESA2020.txt / WC10_2021↔ESA2021.txt）。

    为什么必须按段内位置配对，而不是 get_parameter() 取值：get_parameter() 的约定是
    「同键后出现者覆盖」，于是 Config_5 只剩最后一组，GUI 默认源 WC10_2020↔ESA2020.txt
    整组消失（2026-11-05 实测只回 7 组，见 roughness 写者报告 §1.6）。粗糙度流行是
    按源名反查索引文件的，少一组就等于「官方配置里查不到这个源」。

    配对仍然按配置段分组，而不是把两个独立列表整体按序号对齐——后者在某段只出现
    一个键（RoughnessSourceName 或 CorrespondanceFileName 缺失）时，后续所有配对会
    整体错位且无任何告警。段内数量不等的处理见 _roughness_pairing()。
    """
    return _roughness_pairing()[0]


def roughness_pair_notes():
    """配对降级说明：哪些段因两个键数量不等而整段不配对（空列表 = 官方配置完整）。"""
    return _roughness_pairing()[1]


def _roughness_pairing():
    """段内位置配对的正体，返回 (pairs, notes)。

    notes 只在「这一段自己就不完整」时出现：官方/Customer 配置里 RoughnessSourceName 与
    CorrespondanceFileName 条数不等 ⇒ 无法判断哪条对哪条，整段跳过（不猜、不凑、不静默）。
    Customer 覆盖是同键整体替换（见 _merged_lines），一个键被覆盖成单值就会造成这种不等，
    所以这条 note 是配置问题，不是解析问题——调用方（status/Agent）该把它带给用户看。
    """
    sections = {}
    order = []
    for key, value in _merged_lines():
        if key.endswith(SRC_KEY_SUFFIX):
            section, bucket = key[: -len(SRC_KEY_SUFFIX)], "src"
        elif key.endswith(FILE_KEY_SUFFIX):
            section, bucket = key[: -len(FILE_KEY_SUFFIX)], "file"
        else:
            continue
        if section not in sections:
            sections[section] = {"src": [], "file": []}
            order.append(section)
        if value:
            sections[section][bucket].append(value)
    pairs, notes = [], []
    for section in order:
        srcs = sections[section]["src"]
        files = sections[section]["file"]
        if not srcs and not files:
            continue        # 两键都只写了空值：这段本来就没有粗糙度配置，不算降级
        if len(srcs) != len(files):
            notes.append(
                "官方段 {} 的 RoughnessSourceName({}) 与 CorrespondanceFileName({}) 数量不等，"
                "该段不配对".format(section, len(srcs), len(files)))
            continue
        for src, file_name in zip(srcs, files):
            pairs.append((src, file_name))
    return pairs, notes


def roughness_default():
    """默认粗糙度源配置（MTDSiteGeoServer_RoughnessSourceName / CorrespondanceFileName）。"""
    src = ""
    f = ""
    for k, v in _merged_lines():
        if k == "MTDSiteGeoServer_RoughnessSourceName":
            src = v
        elif k == "MTDSiteGeoServer_CorrespondanceFileName":
            f = v
    return {"source": src, "correspondance_file": f}


def roughness_source_to_correspondance(source):
    """粗糙度源 → 索引文件；source 可带/不带 "rough:" 前缀，返回文件名字符串或 None。

    修复前这里查不到 rough:WC10_2020（Config_5 并列两组被「后出现者覆盖」剩一组），
    mup_roughness_import 的官方口径对照因此对 GUI 默认源永远沉默。
    同一源在多段给出不同文件时返回**首个**，要全量请用 roughness_pairs()。
    """
    s = str(source or "").strip()
    if not s:
        return None
    if not s.lower().startswith("rough:"):
        s = "rough:" + s
    for src, f in roughness_pairs():
        if src.strip().lower() == s.lower():
            return f
    return None


def correspondance_to_roughness_source(correspondance_file):
    """索引文件 → 粗糙度源（含 "rough:" 前缀）；返回源名或 None。

    多段给出同一个文件名时返回**首个**匹配（ESA2010_Rough.txt 同时在默认段与 Config_0）。
    """
    v = str(correspondance_file or "").strip()
    if not v:
        return None
    low_v = v.lower()
    for src, f in roughness_pairs():
        if f.strip().lower() == low_v:
            return src
    return None


def rough_layers():
    """解析 GeoData_RoughLayers 可用图层清单，返回 [(source, code), ...]。"""
    for k, v in _merged_lines():
        if k == "GeoData_RoughLayers":
            layers = []
            for part in v.split(","):
                part = part.strip()
                if not part or "|" not in part:
                    continue
                src, code = part.split("|", 1)
                layers.append((src.strip(), code.strip()))
            return layers
    return []


def get_parameter(key):
    """按 key 取参数值（后出现者覆盖），不存在返回 None。

    注意：同键在文件里**并列多次**是官方配置的正常写法（MTDSiteGeoServerConfig_5 就给两组
    粗糙度源/索引文件），这里只会回最后一条。凡是要把并列多值成对读出来的地方
    （粗糙度配对是唯一已知场景）都不能用它，改走 _roughness_pairing() 的位置配对。
    """
    val = None
    for k, v in _merged_lines():
        if k == key:
            val = v
    return val


def all_parameters():
    """全部参数 dict（后者覆盖；仅 PROD 键）。"""
    d = {}
    for k, v in _merged_lines():
        d[k] = v
    return d


def status():
    """诊断：配置来源与关键映射数量。"""
    pairs, notes = _roughness_pairing()
    return {
        "install_dir": install_dir(),
        "prod_found": bool(os.path.exists(_prod_path())),
        "custom_found": bool(os.path.exists(_custom_path())),
        "total_keys": len({k for k, _ in _prod_lines()}),
        "roughness_pairs": len(pairs),
        "roughness_default": roughness_default(),
        "rough_layers": len(rough_layers()),
        "roughness_pair_notes": notes,
    }


def clear_cache():
    """清空解析缓存（配置更新后调用）。"""
    _prod_lines.cache_clear()
    _custom_lines.cache_clear()
    _clear_asset_cache()
