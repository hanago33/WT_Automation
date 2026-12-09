# encoding: utf-8
"""项目文件夹 → Excel 全链工作簿注入（纯数据模块）。

职责：把 wt_project_workdir_parser 解析出的项目参数，按固定映射表写进
samples/e2e_fullchain_sample.xlsx 的模板副本，产出一份可直接交给
mup_excel_build.run_chain 的工作簿。不 import tkinter、不连库、不启动 MUP、不计算。

三条边界：
  · 模板优先：与项目无关的默认值（CFD 参数、综合开关、绘图步长…）一律沿用模板里那一行，
    只覆盖本模块明确映射的列，不另造一套默认。
  · 不猜：映射表没定义的列不填；拿不准的取值只进 warnings / missing，不静默编造。
  · 不留半成品：写盘后用 mup_excel_build.parse_workbook + validate_tables 回读校验，
    任何硬错误都删掉输出文件并返回 ok=False。

与写者口径的三处必要换算（均为「照字面写会被写者拒绝」的换算，理由见各自注释）：
  · weather 时序来源：Windographer *-tim.txt 走 mast-txt 列（写者 --tim 只收内部 .tim）；
  · synthesis 机型：给 element-types 时不能同时给 wind-turbine-type（写者判互斥）；
  · mapping 角点：跨度按模板步长取整（Quad_Edge*_NbStep 是整数列，非整数倍直接 input_invalid）。
"""
from __future__ import annotations

import math
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import mup_excel_build as eb
import mup_terrain_import as terrain_io
import mup_text_decode as mtd
import mup_tim_convert as timc
import wt_project_workdir_parser as wp
import wt_wizard_defaults as wwd

ROOT = Path(__file__).resolve().parent
DEFAULT_TEMPLATE = ROOT / "samples" / "e2e_fullchain_sample.xlsx"

# 本入口生成的板块（其余板块不生成行，见 DROPPED_SHEETS）。
# 注：这是历史生成顺序，与 mup_excel_build.SHEET_COLUMNS 的 schema 键序、以及
# CHAIN 链序（element→mapping→config）都不同；成员与顺序逐字保持不变（改动会改变
# 既有工作簿的板块顺序），未擅自调整。
GENERATED_SHEETS = ("project", "site", "terrain", "roughness", "weather", "turbine",
                    "element", "config", "mapping", "cfd", "synthesis", "export-result")
# 模板里有、但本入口不生成行的板块：整张 sheet 删掉。
# 留一张「有表头零数据行」的空 sheet 等于声明了这一步却产不出东西（run_chain 会当
# skipped 的空声明记一笔）；模板里的行又指向 E2E_SYNTHESIS 等本项目不存在的对象，
# 留着只会让校验和写者一起拦下来。
DROPPED_SHEETS = ("curtailment", "large-park")
# export-result 会按标准版式自动生成综合 1–3 的行；生成前也必须先把模板样例行删掉
# （模板行指向 E2E_SYNTHESIS），非标准版式没有导出行时保持删除。
_PURGED_SHEETS = DROPPED_SHEETS + ("export-result",)

DEFAULT_AIR_DENSITY = 1.225
# 写者 --source 只认库内粗糙度流（dbo.OgcStream 的 IdOgcData「rough:xxx」或 DisplayName），
# 所以映射表里的 builtin/file 语义要落成**真实源名**：内置索引恒为 ESA2020.txt
# （wt_project_workdir_parser.DEFAULT_ROUGHNESS_INDEX_FILE），其 GUI 默认源名是 ESA10m_2020。
DEFAULT_ROUGHNESS_SOURCE = "ESA10m_2020"
# 与 mup_roughness_import.DEFAULT_TARGET_EPSG 同一口径（tif 登记的缺省投影）。
DEFAULT_ROUGHNESS_EPSG = 4531

_PROJECT_SOURCE_NOTE = "（映射表未定义取值来源）"


@dataclass
class FillResult:
    """注入结果。rows 的键是 mup_excel_build.SHEET_COLUMNS 的列名。"""

    ok: bool = False
    workbook_path: Optional[Path] = None
    rows: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    errors: list = field(default_factory=list)


# ---------------------------------------------------------------------------
# 取值小工具（全部不抛异常：脏值一律当「缺」处理，缺什么由调用方记 missing/errors）
# ---------------------------------------------------------------------------

def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _num(value: Any) -> Optional[float]:
    try:
        if value is None or str(value).strip() == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _epsg_from_selection(selection: Any) -> Optional[int]:
    """terrain_selection（如 crs_4531 / unique）→ EPSG 号。解析不到返回 None。"""
    text = _text(selection).lower()
    if not text:
        return None
    marker = text.rfind("crs_")
    digits = ""
    if marker >= 0:
        digits = text[marker + 4:marker + 10]
    else:
        digits = text
    digits = "".join(ch for ch in digits if ch.isdigit())
    return int(digits) if digits else None


def _epsg_value(value: Any) -> Optional[int]:
    """人工/解析出的 EPSG 值 → 正整数；空值或脏值返回 None。"""
    text = _text(value)
    if not text.isdigit():
        return None
    number = int(text)
    return number if number > 0 else None


def resolve_project_epsg(
    summary: Optional[dict], target_epsg: Any = None
) -> tuple[Optional[int], str, list[str]]:
    """统一解析工程投影 EPSG → (epsg: int|None, basis: str, warnings: list[str])。

    优先级：
      1. 显式 target_epsg（仅当它是平面投影；若为经纬度如 4326/4490 则不能当工程投影，
         有中心 X 带号时推断并告警，否则返回 None）
      2. summary.terrain_epsg / terrain_selection（仅当它是平面投影）
      3. 经纬度 tif 时按站点中心 X 带号前缀推断（例如 40 带 → 4528）
      4. 无投影声明时按站点中心 X 带号前缀推断
      5. 以上均无法确定 → (None, "unresolved", warnings)
    """
    data = summary if isinstance(summary, dict) else {}
    domain_x = _num(data.get("domain_center_x"))
    override_epsg = _epsg_value(target_epsg)
    declared_epsg = (_epsg_value(data.get("terrain_epsg"))
                     or _epsg_from_selection(data.get("terrain_selection")))
    warnings: list[str] = []

    if override_epsg is not None:
        if int(override_epsg) in terrain_io.GEOGRAPHIC_EPSGS:
            inferred = (terrain_io.prefixed_epsg_from_easting(domain_x)
                        if domain_x is not None else None)
            if inferred is not None:
                warnings.append(
                    "工程投影：显式指定的 target_epsg 是经纬度 EPSG:{}，不能当工程投影；"
                    "已按站点坐标 X={:g} 的带号前缀推断为 EPSG:{}".format(
                        override_epsg, domain_x, inferred))
                return inferred, "inferred_from_center_x", warnings
            return None, "geographic_target_unresolved", warnings
        return override_epsg, "explicit", warnings

    if declared_epsg is not None:
        if int(declared_epsg) in terrain_io.GEOGRAPHIC_EPSGS:
            # 经纬度 tif（如 NASADEM EPSG:4326）只描述地形文件自身，不能当工程
            # 投影：站点写者只收 CGCS2000 带前缀平面 GK。站点坐标带号前缀才是
            # 工程投影的权威来源（内网 2026-12-07/08 实测）。
            inferred = (terrain_io.prefixed_epsg_from_easting(domain_x)
                        if domain_x is not None else None)
            if inferred is not None:
                warnings.append(
                    "工程投影：地形 tif 声明的是经纬度 EPSG:{}，而站点坐标 X={:g} "
                    "是带前缀平面坐标；工程投影按带号推断为 EPSG:{}（该 tif 只用"
                    "于地形/采样，不决定工程投影）".format(
                        declared_epsg, domain_x, inferred))
                return inferred, "inferred_from_center_x", warnings
            return None, "geographic_terrain_unresolved", warnings
        return declared_epsg, "terrain_declared", warnings

    if domain_x is not None:
        inferred = terrain_io.prefixed_epsg_from_easting(domain_x)
        if inferred is not None:
            warnings.append(
                "工程投影：tif/资料库没有 EPSG 声明，已按站点中心 X={:g} 的带号前缀"
                "推断为 EPSG:{}；如与地形文件不符请在预览⑤改正".format(domain_x, inferred))
            return inferred, "inferred_from_center_x", warnings

    return None, "unresolved", warnings


def _layer_tif_epsg(path: str) -> tuple[Optional[int], Optional[int], str, str]:
    """本地 tif → (自动 EPSG, 文件声明的 EPSG, 依据码, 依据说明)。

    自动值：GeoKeys 声明优先（依据码 geokeys）；文件**无投影声明**但角点量级像
    经纬度 → 4326（依据码 degrees，**推断**）。声明值只看 GeoKeys（写者一致性判据
    同口径），供预览阶段提前报冲突。
    解析失败/无法判断 → (None, None, "", "")，调用方保留写者默认并给告警。
    """
    text = _text(path)
    if not text:
        return None, None, "", ""
    try:
        parsed = terrain_io.parse_geotiff(Path(text))
    except Exception as exc:  # noqa: BLE001 —— 预览阶段不因单份 tif 崩掉整张表
        return None, None, "", "tif 解析失败（{}）；target-epsg 用工程 EPSG 兜底（同带，需核对）".format(exc)
    if not parsed.ok:
        return None, None, "", "tif 解析失败（{}）；target-epsg 用工程 EPSG 兜底（同带，需核对）".format(parsed.message)
    meta = parsed.data["meta_obj"]
    declared = terrain_io.detect_tif_epsg(meta)
    auto, basis = terrain_io.infer_tif_epsg(meta)
    if auto is None:
        return None, declared, "", ""
    declared_geo = int(getattr(meta, "geographic_epsg", 0) or 0)
    if basis == "degrees":
        note = ("tif 无投影声明，角点量级像经纬度，按 EPSG:{} 推断（WGS 84）".format(auto))
    elif declared_geo == 4490 and auto == 4326:
        note = ("tif 声明 EPSG:4490（CGCS2000 经纬度）；MUP 投影目录没有 4490，"
                "按 EPSG:4326 登记（经纬度数值不变）")
    else:
        note = "按 tif GeoKeys 声明 EPSG:{}".format(auto)
    return auto, declared, basis, note


def _layer_epsg_problem(override: Any, auto: Optional[int], declared: Optional[int],
                        basis: str, path: str) -> str:
    """人工 target-epsg 与 tif 声明/推断冲突 → 错误文本；一致或无人工值返回空串。"""
    if not override:
        return ""
    if declared is not None and int(override) != int(declared):
        return ("粗糙度：人工目标 EPSG({}) 与 tif 声明({}) 不一致（{}）；写者会拒绝，"
                "请改正".format(override, declared, _basename(path)))
    if declared is None and basis == "degrees" and auto is not None \
            and int(override) != int(auto):
        return ("粗糙度：人工目标 EPSG({}) 与 tif 角点量级推断({}) 不一致（{}）；"
                "tif 无投影声明但坐标像经纬度，按投影 EPSG 计算会被写者拒绝"
                .format(override, auto, _basename(path)))
    return ""


def _tim_measure_height(path: Any) -> Optional[float]:
    """从 tim 文件头解析**测量数据高度**（m）；解析不到返回 None。

    表头识别归 `mup_tim_convert.parse_measure_height` 一个 owner，同时认：
    · Windographer 无分隔通道名 ``Ch2_Anem_180.00m_SE_Avg_m/s``；
    · 可读表头 ``Speed 180 m Synthesized Revised [m/s]``（2026-12-07 内网 CS1802）。
    取不到返回 None（由调用方报错，不拿轮毂高顶替——那是另一个概念，见 build_rows
    的 weather 段注释）。
    """
    text = _text(path)
    if not text or not os.path.isfile(text):
        return None
    try:
        head = mtd.read_text_auto(text, max_bytes=65536)[0]
    except (OSError, mtd.TextDecodeError):
        return None
    return timc.parse_measure_height(head or "")


# 风向列记号：不用裸 "deg"（温度列 "Deg C" 会先被当成风向，2026-11-26 复审已记）；
# "°" 兜住只在单位里写方向的导出，如 `WD_140m_Avg_Revised [°]`。
_DIR_CHANNEL_HINTS = ("vane", "wind dir", "direction", "wdir", "wd", "风向", "°")
_SECTOR_COUNT = 16          # MUP 固定 16 扇区（22.5°）；库内风频矩阵实测同为 16


def _tim_sector_directions(path: Any) -> Optional[list]:
    """从 tim 的风向通道实测统计 16 扇区，返回有数据的扇区终点角（升序）。

    为什么由本入口算而不是留给 CFD 写者自动解析：写者的自动风向靠
    `Climatologies.Name == Elements.Label` 这条同名纽带（见
    mup_section_readiness.weather_sector_linkage_rows 记录的 D4 断点），而本入口按
    用户既有命名规则把气象对象命名为 `<塔>_<轮毂高>_Auto`，两者必然不同名 ⇒ 自动
    扇区为空、CFD 步 fail-closed。这里从实测风向直接推导，不依赖那条纽带。

    扇区口径与写者一致（mup_cfd_import._sector_directions）：16 扇区、取有数据的扇区、
    角度 = floor(扇区起点 + 22.5)。实测校验：本项目算出的集合与库内风频矩阵
    （ClimatologyFrequenciesContainers）逐项相同。

    解析不到风向通道返回 None（调用方留空并告警，交给写者 fail-closed，不编造）。
    """
    text = _text(path)
    if not text or not os.path.isfile(text):
        return None
    # 编码识别统一归 mup_text_decode：中文列名（如「风向」）在 GBK 源里此前会被
    # errors="replace" 改成 U+FFFD，_DIR_CHANNEL_HINTS 永远匹配不到。
    try:
        lines = mtd.read_text_auto(text)[0].splitlines()
    except (OSError, mtd.TextDecodeError):
        return None
    # 表头行与分隔符归 mup_tim_convert（与高度/自动识别同一口径）：Windographer
    # 第 13 行只是最常见布局，第二套项目的 .tim 可以是别的行数或空格对齐。
    layout = timc.tim_header_layout(lines)
    if layout is None:
        return None
    header_index, separator, headers = layout
    # 非风向记号先排除：`Temp 50 m [Deg C]` 含 "deg"/"°"，不能当风向列。
    _non_wind = ("temp", "pres", "hum", "deg c", "°c", "rh")
    dir_index = None
    for index, header in enumerate(headers):
        low = header.lower()
        if any(token in low for token in _non_wind):
            continue
        if any(hint in low for hint in _DIR_CHANNEL_HINTS):
            dir_index = index
            break
    if dir_index is None or dir_index == 0:
        return None

    counts = [0] * _SECTOR_COUNT
    for line in lines[header_index + 1:]:
        parts = timc.split_tim_row(line, separator)
        if len(parts) <= dir_index:
            continue
        try:
            degree = float(parts[dir_index])
        except ValueError:
            continue
        if not (0.0 <= degree <= 360.0):
            continue
        counts[int(degree % 360.0 // 22.5)] += 1
    step = 360.0 / _SECTOR_COUNT
    return [int(math.floor(index * step + step + 1e-6))
            for index, count in enumerate(counts) if count > 0]


def tim_sector_directions(path: Any) -> Optional[list]:
    """公开包装：参考塔 tim → 实测扇区方向（详细设置 CFD 页复用同一解析逻辑）。

    详细设置的「参考塔实测扇区」必须与工作簿生成用的是同一份解析，否则界面显示
    12 个扇区、写者却按 16 个跑。这里只转发，不复制解析实现。
    """
    return _tim_sector_directions(path)


def _is_internal_tim(path: Any) -> bool:
    """内部 .tim 首行是 VERSION2.0；Windographer *-tim.txt 是文本导出（判据归 mup_tim_convert）。"""
    text = _text(path)
    if not text or not os.path.isfile(text):
        return False
    return timc.is_internal_tim(text)


def _snap_corners(nw_x: float, nw_y: float, se_x: float, se_y: float,
                  step: Optional[float], warnings: list) -> tuple:
    """把绘图跨度按模板步长取整到整数倍（写者要求跨度是 step 的整数倍）。

    Quad_Edge*_NbStep 是整数列，写者对「跨度 / 步长」非整数直接 input_invalid 硬拒。
    这里只做一件事：**以绘图框中心为基准**把两角对称内缩不到一个步长，跨度落到整数倍。

    不能只动一个角（旧实现的 NW 不动、SE 内缩）：那会把框中心整体挪开「缩掉的半个跨度」
    ——内网实测缩 27.4 m 时中心偏 (−13.8, +13.7) m，正方形只有 19 m 半径余量，结果一角
    超出站点内圆 R 0.3 m，MUP 高程作业报 `State=WrongMainPointPosition` 并把全部 CFD
    作业 Cancel（2026-11-27）。对称内缩保持中心 = 站点中心，四角到中心距离只会变小。
    step 缺失/非法时原样返回（不制造第二套默认）。
    """
    if step is None or step <= 0:
        return nw_x, nw_y, se_x, se_y
    # NW 角点 = (西, 北)，SE 角点 = (东, 南)：宽度 = se_x - nw_x，南北向 = nw_y - se_y
    span_x, span_y = se_x - nw_x, nw_y - se_y
    if span_x <= 0 or span_y <= 0:
        return nw_x, nw_y, se_x, se_y  # 角点顺序异常：交给写者报错，不在这里改写
    snapped_x = math.floor(span_x / step + 1e-9) * step
    snapped_y = math.floor(span_y / step + 1e-9) * step
    if snapped_x <= 0 or snapped_y <= 0:
        return nw_x, nw_y, se_x, se_y
    if abs(snapped_x - span_x) < 1e-6 and abs(snapped_y - span_y) < 1e-6:
        return nw_x, nw_y, se_x, se_y
    center_x, center_y = (nw_x + se_x) / 2.0, (nw_y + se_y) / 2.0
    warnings.append(
        "mapping 跨度按步长 {:g}m 取整：东西 {:.1f}→{:.1f}、南北 {:.1f}→{:.1f} m"
        "（写者要求跨度是步长整数倍；以绘图框中心为基准两角对称内缩，中心不动）".format(
            step, span_x, snapped_x, span_y, snapped_y))
    return (center_x - snapped_x / 2.0, center_y + snapped_y / 2.0,
            center_x + snapped_x / 2.0, center_y - snapped_y / 2.0)


def _basename(path: Any) -> str:
    text = _text(path)
    return os.path.basename(text) if text else ""


def _selection_selector(item: Any) -> str:
    """资料库选择项 → GeoData 选择器（Id 优先，其次 Title）。

    UI 存的是 `mup_environment_library.LibraryEntry.to_dict()`（也允许裸字符串），
    写者 `--mount-geodata` / `--geodata` 按 Id 或 Title 精确解析。**不回退到
    label**：label 是给人看的展示串（带 `[文件]`/`[在线]` 前缀与 EPSG 后缀），
    写者按它精确匹配必然查不到——回退到 label 会把「看着有值」变成「写库失败」。
    """
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        for key in ("selector", "id", "title"):
            value = _text(item.get(key))
            if value:
                return value
    return ""


def _selection_list(overrides: dict, key: str) -> list[str]:
    """读取并去重（保序）一份资料库选择清单；空/非法项直接忽略。"""
    raw = overrides.get(key) or []
    if isinstance(raw, str):
        raw = [raw]
    result: list[str] = []
    for item in raw:
        selector = _selection_selector(item)
        if selector and selector not in result:
            result.append(selector)
    return result


def _file_list(overrides: dict, key: str) -> list[str]:
    """读取并去重（保序）一份本地文件路径清单（多分幅 tif 输入用）。"""
    raw = overrides.get(key) or []
    if isinstance(raw, str):
        raw = [raw]
    result: list[str] = []
    for item in raw:
        path = _text(item)
        if path and path not in result:
            result.append(path)
    return result


def _layer_list(overrides: dict, key: str) -> list[dict]:
    """读取有序挂载计划（Launcher 的 terrainLayers / roughnessLayers）。

    列表顺序 = 挂载顺序（preview② 的唯一真相）；每层只保留
    kind=local(path) / kind=library(selector) + title。
    """
    raw = overrides.get(key) or []
    if not isinstance(raw, list):
        return []
    result: list[dict] = []
    seen: set = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = _text(item.get("kind")).lower()
        title = _text(item.get("title"))
        if kind == "local":
            path = _text(item.get("path"))
            if not path:
                continue
            layer = {"kind": "local", "path": path,
                     "title": title or os.path.splitext(_basename(path))[0]}
            dedupe = ("local", os.path.normcase(os.path.abspath(path)))
        elif kind == "library":
            selector = _text(item.get("selector"))
            if not selector:
                continue
            layer = {"kind": "library", "selector": selector,
                     "title": title or selector}
            dedupe = ("library", selector.lower())
        else:
            continue
        if dedupe in seen:
            continue
        seen.add(dedupe)
        result.append(layer)
    return result


# ---------------------------------------------------------------------------
# 映射（纯函数：summary + points → 各 sheet 的行）
# ---------------------------------------------------------------------------

# CFD 16 扇区默认风向：扇区起角 0/22.5/…/337.5 + 22.5 = 22/45/…/360
# （与写者 mup_cfd_import 的 22.5° 扇区口径一致；GUI 默认也是 16 风向）。
DEFAULT_CFD_DIRECTIONS = "22,45,67,90,112,135,157,180,202,225,247,270,292,315,337,360"


def _bool_override(value: Any, default: bool) -> bool:
    """override 里的布尔开关：空 = 默认；true/1/是 = True；其余 = False。"""
    text = _text(value).lower()
    if not text:
        return default
    return text in ("true", "1", "yes", "y", "是")


def _element_override_list(value: Any) -> list:
    """元素清单 override：列表原样，文本按逗号/分号/换行拆分（保持用户顺序）。"""
    if isinstance(value, (list, tuple)):
        items = [str(item or "").strip() for item in value]
    else:
        text = _text(value)
        items = [item.strip() for item in re.split(r"[,，;；\n]+", text)] if text else []
    return [item for item in items if item]


def _parse_directions(text: str) -> tuple[Optional[list], Optional[str]]:
    """人工风向文本 → 整数列表；逗号/中文逗号/分号/空白都当分隔符。

    写者只收 0..360 的 int（小数会被拒），所以这里先按同一判据给出行级错误，
    不把脏值带到接口的 exit 2。返回 (directions, error)。
    """
    parts = [p for p in re.split(r"[,，;；\s]+", _text(text)) if p]
    if not parts:
        return None, None
    values: list = []
    for part in parts:
        try:
            number = int(float(part))
        except (ValueError, OverflowError):
            return None, "CFD 风向必须是整数（度）：{!r}".format(part)
        if not 0 <= number <= 360:
            return None, "CFD 风向超出 [0,360]：{}".format(number)
        if number not in values:
            values.append(number)
    return values, None


def build_rows(summary: dict, points: list, overrides: Optional[dict] = None
               ) -> tuple[dict, list, list, list]:
    """按映射表生成各 sheet 的行：返回 (rows, warnings, missing, errors)。

    summary = wt_project_workdir_parser.summarize_project_work_dir 的返回值；
    points  = wt_project_workdir_parser.collect_points 的返回值；
    overrides 支持：
      · site_name / synthesis_name —— Launcher 的「站点名 / 综合名覆盖」；
      · cfd_threads —— CFD 计算核数（写者 --threads → DAS_NumberThreads）；
      · synthesis_parallel_core —— 综合并行核数（synthesis sheet 的 parallel-core）；
      · roughness_source / roughness_index —— 粗糙度库内源名与索引文件；
      · terrain_layers / roughness_layers —— 有序挂载计划（preview②）；
        列表顺序=挂载顺序，local 层在前（项目实测）、库内补充在后；
      · terrain_selections / roughness_selections —— 资料库扫描/选择结果
        （GeoData 条目列表；旧键兼容，新键缺席时生效）；
      · terrain_files —— 项目文件夹里的多份地形 tif（多选=多层挂载）；
      · elevation_tifs —— **仅用于高程采样**的参考 tif（资料库文件条目只读取回的
        缓存）；不生成 terrain 行、不改变挂载计划；
      · mapping_step —— 绘图步长（角点跨度按它取整）。

    CFD 细节（预览⑤ → 详细设置子弹窗）：
      · cfd_directions —— 风向（度，逗号/分号分隔；空=按 TIM 实测扇区，再缺省 16 风向）；
      · cfd_stability —— 热稳定度 -1..9（2=中性；-1=全部）；
      · cfd_min_h_res / cfd_min_v_res / cfd_exp_coef_h —— 建模区域分辨率与水平扩展；
      · cfd_exp_coef_v / cfd_cells_per_axis / cfd_sky_max —— 走 --set 的 blob 键；
      · cfd_convergence_threshold / cfd_iterations / cfd_turbulence_model /
        cfd_meso_micro_coupling —— 写者具名参数；
      · cfd_set —— 额外 键=值;…（写者白名单校验）。

    综合细节：
      · synthesis_layout_standard —— true=3×Nomapping（m=1/4/10）+1×Mapping；false=单张；
        标准版式四个综合名都带 Wohler 后缀（首个也为 <综合>-m1，避免与克隆源同名歧义）；
      · synthesis_nomapping_config / synthesis_mapping_config / synthesis_mapping_label
        —— 与 config sheet / mapping sheet 联动的配置名与绘图元素 label；
      · synthesis_nomapping_elements / synthesis_mapping_elements
        —— 人工挑的配置元素清单（label 列表或逗号/分号/换行分隔文本）；空=默认
        全部点元素。子集清单会同步过滤种子行的 element-types/高度/气象映射；
      · synthesis_wohler_list（默认 "1,4,10"）/ synthesis_mapping_wohler —— Wohler 指数；
      · synthesis_drawing_type —— 仅混排时的人工「绘图默认机型」；单机型项目忽略
        （必须与风机元素的机型一致）；
      · mapping_types / mapping_versions —— {绘图元素: 机型/版本}，即「应用于绘图
        的风机类型/版本」；最优先（人工）。未给出时：本配置风机元素恰 1 种机型
        就自动取它，多机型（混排）则报错要求人工指定——生成期不猜默认机型。
        只允许标准版式的绘图元素 label（工作簿写 mapping-types / mapping-versions，
        写者 --mapping-type / --mapping-version 逐绘图元素选快照）；
      · synthesis_wt_type_version —— seed 的机型版本（WTTypeVersion Name/Id，可空）；
      · synthesis_stability / synthesis_density / synthesis_altitude /
        synthesis_sector_step / synthesis_compute_* —— 综合运算参数；
      · synthesis_extreme_wind_reference / _type（0=平均风速10分钟,1=阵风3秒）/
        _speed（50年）/ _speed_100 —— 极风参照与回归风速；
      · synthesis_wake_mapping_computation —— 「计算绘图尾流响应」开关（默认不勾 =
        写 0；只落在单综合或 Mapping 行，Nomapping 种子恒 0、克隆行不写）；
      · synthesis_wake_large_park_computation / synthesis_strong_wind_threshold /
        synthesis_rews_rotor_segments / synthesis_large_park_z0 /
        synthesis_iec_turbulence_curtailment_coeff —— 综合详细设置的尾流/大风场/
        限功率系数，落到 synthesis 行的同名列（wake-large-park-computation /
        strong-wind-threshold / rews-rotor-segments / large-park-z0 /
        iec-turbulence-curtailment-coeff）；留空 = 不写该列 = 写者默认，
        非法值计入 errors（整次生成失败）。
    不读文件、不写盘，纯映射——单测直接喂合成 dict 即可。
    """
    summary = summary or {}
    overrides = overrides or {}
    warnings: list = []
    missing: list = []
    errors: list = []
    rows: dict = {name: [] for name in GENERATED_SHEETS}

    project_name = _text(summary.get("project_name")) or \
        os.path.basename(_text(summary.get("work_dir")).rstrip("\\/"))
    if not project_name:
        errors.append("无法确定工程名（summary 无 project_name，工作目录名也为空）")
        return rows, warnings, missing, errors
    site_name = _text(overrides.get("site_name")) or project_name
    synthesis_name = _text(overrides.get("synthesis_name")) or project_name
    # 综合标准版式（3×Nomapping + 1×Mapping）与元素配置名：生产项目口径。
    standard_layout = _bool_override(overrides.get("synthesis_layout_standard"), True)
    nomapping_config = _text(overrides.get("synthesis_nomapping_config")) or "Nomapping"
    mapping_config = _text(overrides.get("synthesis_mapping_config")) or "Mapping"
    mapping_label = _text(overrides.get("synthesis_mapping_label")) or "Mapping(1)"
    wt_type_version = _text(overrides.get("synthesis_wt_type_version"))

    masts = [item for item in (summary.get("masts") or [])
             if _text(item.get("mastName"))]
    if not masts:
        errors.append("项目文件夹没有测风塔条目：缺 03-WT输入/01-测风塔及机位点坐标/CFT信息.txt")
    # 本文件夹「真实存在」的测风塔名（与 config 的 element 清单同源：两者都取自
    # CFT信息.txt 的 mast 行）。凡是按名字引用测风塔的参数都必须与它对上。
    mast_names = [_text(item.get("mastName")) for item in masts]
    reference = masts[0] if masts else {}
    reference_mast = _text(reference.get("mastName"))
    reference_hub = _num(reference.get("hubHeight"))
    reference_meteo = _text(reference.get("meteoName")) or reference_mast

    def _mast_hub(entry: dict) -> Optional[float]:
        return _num(entry.get("hubHeight")) or reference_hub

    # --- 项目投影（统一由 resolve_project_epsg 解析）--------------------------
    domain_x = _num(summary.get("domain_center_x"))
    domain_y = _num(summary.get("domain_center_y"))
    override_epsg = _epsg_value(overrides.get("target_epsg"))
    declared_epsg = (_epsg_value(summary.get("terrain_epsg"))
                     or _epsg_from_selection(summary.get("terrain_selection")))
    project_epsg, _epsg_basis, _epsg_warnings = resolve_project_epsg(
        summary, overrides.get("target_epsg"))
    warnings.extend(_epsg_warnings)
    if project_epsg is None:
        geo_epsg = None
        if override_epsg is not None and int(override_epsg) in terrain_io.GEOGRAPHIC_EPSGS:
            geo_epsg = override_epsg
        elif declared_epsg is not None and int(declared_epsg) in terrain_io.GEOGRAPHIC_EPSGS:
            geo_epsg = declared_epsg
        if geo_epsg is not None:
            errors.append(
                "工程投影不能是经纬度 EPSG:{}：站点写者要求 CGCS2000 带前缀平面 GK。"
                "请在项目参数预览里填目标 EPSG（按站点坐标带号，例如 40 带 = 4528）"
                .format(geo_epsg))
        else:
            errors.append(
                "无法确定工程投影 EPSG：地形 tif 没有可解析的 EPSG 声明，也没有人工指定。"
                "请在项目参数预览里填目标 EPSG（例如 40 带 = 4528），或换用带 GeoKeys 的 tif")
    else:
        problem = terrain_io.coordinate_band_problem(domain_x, project_epsg) \
            if domain_x is not None else None
        if problem:
            errors.append("工程投影与坐标不一致：" + problem +
                          "。请确认目标 EPSG（预览⑤）与坐标/地形文件是否同一带")
        if terrain_io.build_prefixed_gk_wkt(project_epsg) is None:
            warnings.append(
                "工程投影 EPSG:{} 没有内置的 MUP 目录同款 WKT 模板（仅 CGCS2000 带前缀 "
                "3°/6° 系列）：站点步会要求 --wkt-file，请在 site 页填官方 WKT 文件".format(
                    project_epsg))

    # --- project：工程名 + 地图定位（中心点转 WGS84，与站点同源）--------------
    project_row = {"name": project_name}
    project_location = None
    params = terrain_io.resolve_epsg_params(project_epsg) if project_epsg else None
    if domain_x is not None and domain_y is not None and params is not None:
        try:
            lat, lon = terrain_io.tm_inverse(float(domain_x), float(domain_y), params)
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                project_location = {"lat": round(lat, 6), "lon": round(lon, 6)}
        except (TypeError, ValueError, ZeroDivisionError):
            project_location = None
    if project_location:
        project_row["latitude"] = project_location["lat"]
        project_row["longitude"] = project_location["lon"]
        warnings.append(
            "project 行的 latitude/longitude 由站点中心按工程投影 {} 反算 WGS84（仅决定工程在"
            "地图上标在哪，与算例无关）".format(project_epsg))
    else:
        warnings.append("project 行的 latitude/longitude 是模板占位值（缺可用投影/中心，"
                        "无法反算 WGS84；写者的 Projects.Lat/Lon 只是地图标记）"
                        + _PROJECT_SOURCE_NOTE)
    rows["project"] = [project_row]

    # --- site：工程名 + 空间计算域中心/内圆半径 ------------------------------
    center_x = _num(summary.get("domain_center_x"))
    center_y = _num(summary.get("domain_center_y"))
    radius = _num(summary.get("domain_radius_r"))
    if center_x is None or center_y is None or radius is None:
        errors.append("无法从测风点/机位点坐标推导空间计算域（中心或内圆半径 R 缺失）")
    site_row = {"name": site_name,
                "description": "{}（项目文件夹自动生成）".format(project_name)}
    if center_x is not None:
        site_row["center-x"] = center_x
    if center_y is not None:
        site_row["center-y"] = center_y
    if radius is not None:
        site_row["radius"] = int(round(radius))
    if project_epsg is not None:
        # 站点投影 = 项目投影（同一 EPSG）：写者按 MUP 目录同款模板生成 WKT，并复核
        # 中心 X 的带号；不再无条件写 EPSG:4531。
        site_row["epsg"] = project_epsg
    rows["site"] = [site_row]

    # --- terrain：资料库选择优先；否则 tif 全局库模式 + 挂站点 -------------
    # 用户口径（2026-11-23）：内网仓库里有分幅地形/粗糙度时不必再输入本地文件；
    # 资料库扫描/选择的结果直接挂库内 GeoData 条目（已登记文件或 OGC 都行）。
    # 多分幅 = 多行：第 2 层起 stack=True，FileOrderIndex 按选择顺序 0,1,2…
    # 有序挂载计划（preview②）：列表顺序 = 挂载顺序，项目实测层在前。
    # 新键优先；缺席时才回落到 2026-11-23 的 selections/files 旧口径。
    terrain_layers = _layer_list(overrides, "terrain_layers")
    terrain_selections = _selection_list(overrides, "terrain_selections")
    terrain_files = _file_list(overrides, "terrain_files")
    terrain_file = _text(summary.get("terrain_file"))
    # 人工覆盖（预览⑤）> 解析出的 tif GeoKeys EPSG > terrain_selection 里的 crs_xxxx。
    # 只有后两者时，单份 tif 的 selection 是 "unique"（不含数字），以前会留空 target-epsg，
    # 写者只能回落到 4531，和文件真实投影不一致时被拒或静默错投影。
    target_epsg_override = _epsg_value(overrides.get("target_epsg"))
    parsed_terrain_epsg = _epsg_value(summary.get("terrain_epsg"))
    terrain_epsg = (target_epsg_override
                    or parsed_terrain_epsg
                    or _epsg_from_selection(summary.get("terrain_selection"))
                    # 与工程投影同口径兜底（错带已在上方硬拦）：地形 target-epsg
                    # 留空会让 terrain 写者回落 4531 —— 和站点声明不是同一个带时，
                    # 要么被 tif GeoKeys 拒，要么按错投影解释 tif。
                    or project_epsg)
    # 写者要求 target-epsg 与 tif GeoKeys 一致（user-defined 除外）：提前拦住，
    # 别等写完工作簿到 apply 阶段才被拒。
    terrain_plan_has_local = any(layer["kind"] == "local" for layer in terrain_layers)
    uses_project_tif = (terrain_plan_has_local
                        if terrain_layers else not terrain_selections)
    if (uses_project_tif and target_epsg_override and parsed_terrain_epsg
            and target_epsg_override != parsed_terrain_epsg):
        errors.append(
            "地形：人工目标 EPSG({}) 与 tif GeoKeys({}) 不一致，写者会拒绝；"
            "请改正（tif 无可用 EPSG 时才会用人工值）".format(
                target_epsg_override, parsed_terrain_epsg))
    terrain_name_override = _text(overrides.get("terrain_name"))
    if terrain_layers:
        # 挂载计划：逐层产行，列表顺序即 FileOrderIndex；第 1 层不叠加。
        # 本地层走 tif 模式（项目实测），库内条目走 geodata 模式（补充分幅）。
        if terrain_file and any(layer["kind"] == "library" for layer in terrain_layers):
            warnings.append("地形：已按挂载计划选择资料库条目，项目文件夹里的 .tif 不再使用")
        local_total = sum(1 for layer in terrain_layers
                          if layer["kind"] == "local")
        if local_total:
            warnings.append("地形：使用挂载计划里的 {} 份项目本地 .tif（项目实测层）"
                            .format(local_total))
            if terrain_epsg is None:
                warnings.append("terrain target-epsg 留空：terrain_selection={!r} 解析不出 EPSG 号"
                                .format(_text(summary.get("terrain_selection"))))
            if terrain_name_override and local_total > 1:
                warnings.append("地形：多分幅时忽略人工地形名称（{}），各幅用文件名".format(
                    terrain_name_override))
        rows["terrain"] = []
        for index, layer in enumerate(terrain_layers):
            if layer["kind"] == "library":
                rows["terrain"].append({
                    "site": site_name,
                    "mount-stream": None,
                    "tif": None,
                    "mount-site": None,
                    "wkt-file": None,
                    "access-level": None,
                    "geodata": layer["selector"],
                    "file-order-index": index,
                    "stack": True if index else None,
                })
                continue
            name = layer["title"]
            if local_total == 1 and terrain_name_override:
                name = terrain_name_override
            rows["terrain"].append({
                "site": site_name,
                "mount-stream": None,
                "tif": layer["path"],
                "terrain-name": name,
                "target-epsg": terrain_epsg,
                "mount-site": True,
                "access-level": 2,
                "file-order-index": index,
                "stack": True if index else None,
            })
    elif terrain_selections:
        if terrain_file:
            warnings.append("地形：已选择资料库条目 {} 个，项目文件夹里的 .tif 不再使用"
                            .format(len(terrain_selections)))
        rows["terrain"] = [{
            "site": site_name,
            "mount-stream": None,
            # 库内条目（geodata）模式：tif 专属列必须显式清空，否则模板第 2 行的
            # 默认值会经 merged=dict(defaults) 合并进来 → validate_tables 判
            # 「mount-stream / tif / tiles / geodata 必须四选一」。
            # mount-site / wkt-file 同属 tif 模式（库内条目不支持这两列）；
            # access-level 在库内条目模式下只会被判「不支持」并忽略 → 一并清掉。
            "tif": None,
            "mount-site": None,
            "wkt-file": None,
            "access-level": None,
            "geodata": selector,
            "file-order-index": index,
            "stack": True if index else None,
        } for index, selector in enumerate(terrain_selections)]
    elif terrain_files:
        # 项目文件夹多分幅：每份 tif 一行，各自导入全局库并挂到同一站点。
        # 第 2 份起 stack=True（不删既有层）；顺序按用户在预览/参数里的勾选顺序。
        warnings.append("地形：使用项目文件夹里的 {} 份 .tif（多分幅按顺序叠加）"
                        .format(len(terrain_files)))
        if terrain_epsg is None:
            warnings.append("terrain target-epsg 留空：terrain_selection={!r} 解析不出 EPSG 号"
                            .format(_text(summary.get("terrain_selection"))))
        if terrain_name_override and len(terrain_files) > 1:
            warnings.append("地形：多分幅时忽略人工地形名称（{}），各幅用文件名".format(
                terrain_name_override))
            terrain_name_override = ""
        rows["terrain"] = [{
            "site": site_name,
            "mount-stream": None,
            "tif": path,
            "terrain-name": (terrain_name_override
                             or os.path.splitext(_basename(path))[0] or _basename(path)),
            "target-epsg": terrain_epsg,
            "mount-site": True,
            "access-level": 2,
            "file-order-index": index,
            "stack": True if index else None,
        } for index, path in enumerate(terrain_files)]
    else:
        if not terrain_file:
            errors.append("缺地形来源：03-WT输入/02-地形图 下没有可用 .tif，"
                          "且「项目参数预览」里没有选择资料库地形条目")
        if terrain_epsg is None:
            warnings.append("terrain target-epsg 留空：terrain_selection={!r} 解析不出 EPSG 号"
                            .format(_text(summary.get("terrain_selection"))))
        rows["terrain"] = [{
            "site": site_name,
            # 模板行是 mount-stream（OGC 流目录名）模式；这里走 tif，必须清掉它
            # （validate_tables 判「--mount-stream 与 --tif 必须四选一」）。
            "mount-stream": None,
            "tif": terrain_file or None,
            "terrain-name": (terrain_name_override
                             or _text(summary.get("terrain_name"))
                             or _basename(terrain_file)),
            "target-epsg": terrain_epsg,
            "mount-site": True,
            "access-level": 2,
        }]

    # --- roughness：资料库选择优先；否则 site + source + index-file ----------
    # 默认口径：无项目文件时用库内 Geoserver 内置源（GUI 默认项），项目不需要
    # 单独准备「粗糙度输入文件夹」。人工在「项目参数预览」里显式指定 source/index
    # 或选择资料库条目时以人工值为准。
    rough_kind = _text(summary.get("roughness_source")).lower()
    rough_override_source = _text(overrides.get("roughness_source"))
    rough_override_index = _text(overrides.get("roughness_index"))
    rough_index = rough_override_index or _text(summary.get("roughness_index"))
    rough_source = rough_override_source or DEFAULT_ROUGHNESS_SOURCE
    # 有序挂载计划（preview②）：本地 tif 层在前（项目实测），库内分幅只是补充。
    roughness_layers = _layer_list(overrides, "roughness_layers")
    roughness_selections = _selection_list(overrides, "roughness_selections")
    if roughness_layers:
        # 本地层 → rough-sheet 的 tif 行（写者 --tif：登记进副本 vault + 挂载，
        # 一步完成；默认 RoughValue，不强制索引对照表）。
        # 库内层 → geodata 行（与旧 selections 分支同列形状）。
        local_total = sum(1 for layer in roughness_layers
                          if layer["kind"] == "local")
        if local_total:
            warnings.append("粗糙度：使用挂载计划里的 {} 份项目本地 .tif"
                            "（登记进副本 vault 并挂载）".format(local_total))
        rows["roughness"] = []
        missing_epsg: list[str] = []
        for index, layer in enumerate(roughness_layers):
            if layer["kind"] == "local":
                auto_epsg, declared_epsg, epsg_basis, note = _layer_tif_epsg(layer["path"])
                if note:
                    warnings.append("粗糙度：{}（{}）".format(
                        note, _basename(layer["path"])))
                epsg_problem = _layer_epsg_problem(
                    target_epsg_override, auto_epsg, declared_epsg, epsg_basis,
                    layer["path"])
                if epsg_problem:
                    errors.append(epsg_problem)
                if not target_epsg_override and auto_epsg is None and project_epsg is None:
                    missing_epsg.append(_basename(layer["path"]))
                rows["roughness"].append({
                    "site": site_name,
                    "source": None,
                    "geodata": None,
                    "tif": layer["path"],
                    "title": layer["title"],
                    # tif 自身没声明投影时用工程 EPSG（同带），不再让写者回落 4531
                    "target-epsg": target_epsg_override or auto_epsg or project_epsg,
                    "info-type": "roughvalue",
                    "file-order-index": index,
                    "stack": True if index else None,
                    "replace": False,
                })
                continue
            row: dict = {
                "site": site_name,
                # 模板第 2 行的默认 source/replace 会经 merged 合并进每一行：
                # source 与 geodata 互斥、replace 与 stack 互斥，必须显式清掉。
                "source": None,
                "replace": False,
                "geodata": layer["selector"],
                "file-order-index": index,
                "stack": True if index else None,
            }
            # 只认人工显式指定的对照表（summary 的默认索引名不能套到库内条目上）。
            if rough_override_index:
                row["index-file"] = rough_override_index
            rows["roughness"].append(row)
        if missing_epsg and not target_epsg_override:
            warnings.append(
                "粗糙度：{} 份本地 tif 识别不出 EPSG，按写者默认 EPSG:{}；若 tif 带投影，"
                "请在预览⑤填目标 EPSG 或在工作簿 target-epsg 列改正（写者会拒绝不一致的投影）"
                .format(len(missing_epsg), DEFAULT_ROUGHNESS_EPSG))
    elif roughness_selections:
        rows["roughness"] = []
        for index, selector in enumerate(roughness_selections):
            row: dict = {
                "site": site_name,
                # 模板第 2 行的默认 source/replace 会经 _write_workbook 的
                # merged=dict(defaults) 合并进每一行：source 与 geodata 互斥
                # （validate_tables 必报「二选一」）、replace 与 stack 互斥
                # （写者 exit INPUT）。选择行必须显式清掉（照 terrain 行清
                # mount-stream 的形状）。
                "source": None,
                "replace": False,
                "geodata": selector,
                "file-order-index": index,
                "stack": True if index else None,
            }
            # 文件型条目 + Index/Code/RGB 数值信息时写者要求显式对照表；
            # 人工给的索引文件对所有选中层共用（与 MUP 逐层选同一份对照表同构）。
            # 只认**人工显式指定**的对照表：summary["roughness_index"] 是解析器
            # 默认值/项目文件推断值（典型 ESA2020.txt），套到库内条目（如
            # CLC100m_2018）上会让写者按错表解码数值（W6 复审 P1-1）。
            if rough_override_index:
                row["index-file"] = rough_override_index
            rows["roughness"].append(row)
    else:
        # 项目自带栅格就是本次的粗糙度输入：写者 --tif 一步完成「登记进副本 vault +
        # 挂载」，不依赖库内官方 Geoserver 目录。此前这里发现文件却只写内置源，内网
        # MUPDB 的 MTDOGCStreamRoughness 为空时第 4 步 precondition 失败并整链回滚
        # （2026-11-25）。写者只实现 GeoTIFF 登记（.asc 等 fail-closed），所以这里
        # 只把 .tif/.tiff 变成 tif 行，其余仍留在提示里。
        rough_rasters = [str(p) for p in (summary.get("roughness_raster_files") or [])
                         if _text(p)]
        tif_rasters = [p for p in rough_rasters
                       if os.path.splitext(p)[1].lower() in (".tif", ".tiff")]
        skipped_rasters = [p for p in rough_rasters if p not in tif_rasters]
        if tif_rasters and not rough_override_source:
            rows["roughness"] = []
            missing_epsg: list[str] = []
            for index, path in enumerate(tif_rasters):
                auto_epsg, declared_epsg, epsg_basis, note = _layer_tif_epsg(path)
                if note:
                    warnings.append("粗糙度：{}（{}）".format(note, _basename(path)))
                epsg_problem = _layer_epsg_problem(
                    target_epsg_override, auto_epsg, declared_epsg, epsg_basis, path)
                if epsg_problem:
                    errors.append(epsg_problem)
                if not target_epsg_override and auto_epsg is None and project_epsg is None:
                    missing_epsg.append(_basename(path))
                rows["roughness"].append({
                    "site": site_name,
                    "source": None,
                    "geodata": None,
                    "tif": path,
                    "title": os.path.splitext(_basename(path))[0],
                    "target-epsg": target_epsg_override or auto_epsg or project_epsg,
                    "info-type": "roughvalue",
                    "file-order-index": index,
                    "stack": True if index else None,
                    "replace": False,
                })
            warnings.append(
                "粗糙度：使用项目自带的 {} 份 tif（逐份登记进副本 vault 并挂载，"
                "不依赖库内官方源）；如需叠加坡度更粗的库内补充层，请在预览②选择"
                .format(len(tif_rasters)))
            if missing_epsg and not target_epsg_override:
                warnings.append(
                    "粗糙度：{} 份本地 tif 识别不出 EPSG，按写者默认 EPSG:{}；若 tif 带投影，"
                    "请在预览⑤填目标 EPSG 或在工作簿 target-epsg 列改正"
                    .format(len(missing_epsg), DEFAULT_ROUGHNESS_EPSG))
            if skipped_rasters:
                warnings.append(
                    "粗糙度：{} 份非 GeoTIFF 栅格未自动登记（写者只实现 .tif/.tiff）：{}"
                    .format(len(skipped_rasters),
                            "、".join(_basename(p) for p in skipped_rasters[:3])))
        else:
            if not rough_kind or rough_kind == "none":
                missing.append("粗糙度：项目无索引文件且未指定内置源")
                warnings.append("roughness.source 用内置默认 {}（解析结果为 none）"
                                .format(rough_source))
            elif rough_kind != "builtin":
                # project / explicit：项目自带索引文件，但「索引文件 → 库内源名」的配对归写者
                # 的官方配置（mup_roughness_import.official_pairs），本入口不解析安装目录。
                if rough_override_source:
                    warnings.append("粗糙度来自项目索引文件（{}）：source 使用人工指定 {}，"
                                    "运行前请核对它对应的库内索引文件族"
                                    .format(rough_index or "(未命名)", rough_source))
                else:
                    warnings.append("粗糙度来自项目索引文件（{}）：本入口不解析「索引文件 → 库内源名」"
                                    "配对，source 暂写内置默认 {}；可在「项目参数预览」里改"
                                    .format(rough_index or "(未命名)", rough_source))
            rows["roughness"] = [{
                "site": site_name,
                "source": rough_source,
                "index-file": rough_index or None,
            }]
            # 本地粗糙度 tif 不能直接挂载（数据层只认资料库已登记的 GeoData）；
            # 走到这里说明有人显式指定了 source 或没有可自动登记的 GeoTIFF。
            if rough_rasters:
                unsupported = ("；其中 {} 份不是 GeoTIFF（写者只实现 .tif/.tiff 登记）"
                               .format(len(skipped_rasters)) if skipped_rasters else "")
                warnings.append(
                    "粗糙度：发现 {} 份本地栅格但未挂载（{}）{}：本地栅格需登记进资料库"
                    "后才能挂载；本次仍用 source={}".format(
                        len(rough_rasters),
                        _basename(rough_rasters[0]), unsupported, rough_source))

    # --- weather：每塔一行 --------------------------------------------------
    # weather.height 是**气象数据对象的测量高度**（厂商口径：导入气象数据时设置的数据高度，
    # 大气稳定度评估等处要用，必须正确填写），必须等于 tim 里风速通道的实际高度，
    # 不是轮毂高。element 行的 z（测风点相对地表高度）才是轮毂高——两个高度是两个概念，
    # 本项目就是「180 m 测量 / 125 m 轮毂」的典型。
    mast_data = {_text(item.get("mastName")): item
                 for item in (summary.get("mast_data") or []) if _text(item.get("mastName"))}

    def _mast_has_ti_and_tisd(mast_name) -> bool:
        """该塔在项目文件夹里是否同时有 TI 与 TISD 数据文件。

        用户口径（2026-12-01）：文件夹里有 TI/TISD，综合对应气象参考点就必须
        勾选「使用湍流数据」。此前的自动判定只看**库内**是否已有矩阵：导入失败或
        挂到别的高度时该塔会静默保持未勾选。这里按文件夹事实显式写 true，写者的
        显式 true 闸门会核对库内矩阵——缺数据时链在写库前报错，而不是悄悄不勾。
        """
        entry = mast_data.get(_text(mast_name)) or {}
        return bool(_text(entry.get("ti")) and _text(entry.get("tis")))
    mast_measure_heights: dict = {}
    for entry in masts:
        mast_name = _text(entry.get("mastName"))
        meteo_name = _text(entry.get("meteoName")) or mast_name
        data = mast_data.get(mast_name) or {}
        tim = _text(data.get("tim")) or _text(summary.get("mast_tim") if len(masts) == 1 else "")
        ti = _text(data.get("ti"))
        tisd = _text(data.get("tis"))
        row = {"name": meteo_name, "access-level": "private",
               # 模板行用 tim-from（按库内气象名反查 .tim）指示例对象；本项目自带时序文件，
               # 这两列必须清掉，否则和 tim/mast-txt 冲突（validate_tables 直接拦）。
               "tim-from": None, "source-db": None}
        hub = _mast_hub(entry)
        if hub is None:
            errors.append("测风塔 {} 缺轮毂高度（CFT信息.txt 第 5 列）".format(mast_name))
        measured = _tim_measure_height(tim) if tim else None
        if measured is None:
            # 不拿轮毂高顶替：那会把「测量高度」写成一个看似有据、实则错位的数字
            errors.append(
                "测风塔 {} 的 tim 表头没有可识别的测量高度（{}）：weather.height 是"
                "「气象测量数据高度」，不能拿轮毂高顶替，请人工确认后手工填".format(
                    mast_name, _basename(tim) or "无 tim 文件"))
        else:
            row["height"] = measured
            mast_measure_heights[mast_name] = measured
            if hub is not None and abs(hub - measured) > 1e-6:
                # 测风塔高度与气象数据高度**本应一致**（厂商问答第12期问题2：不一致时
                # 综合配置会提醒）。不一致通常说明 CFT信息.txt 的轮毂高填错，或 tim
                # 通道高度与塔实际测风高度不符——必须让人核对，不能当常态放过。
                warnings.append(
                    "测风塔 {}：气象测量高度 {:g} m 与 CFT信息.txt 的测风塔高度 {:g} m "
                    "不一致——两者本应一致（MUP 综合配置在测风塔高度与气象数据高度不符时"
                    "会提醒）。请核对是 CFT信息.txt 高度填错，还是 tim 通道高度与实际测风"
                    "高度不符；已按 tim 通道（{:g} m）写 weather.height，按 CFT 高度写元素 z"
                    .format(mast_name, measured, hub, measured))
        lat = _num(entry.get("latitude"))
        lon = _num(entry.get("longitude"))
        if lat is None or lon is None:
            errors.append("测风塔 {} 缺经纬度（CFT信息.txt / tim 头）".format(mast_name))
        else:
            row["lat"] = lat
            row["lon"] = lon
        elev = _num(entry.get("elevation"))
        if elev is not None:
            row["elev"] = elev
        if not (tim or ti or tisd):
            errors.append("测风塔 {} 没有 tim/TI/TISD 数据（weather 行必填）".format(mast_name))
        elif not (ti and tisd):
            # 用户口径：文件夹里同时有 TI/TISD，综合才显式勾选「使用湍流数据」。
            # 只有其中一个/一个都没找到时说清楚，避免「另一座塔勾了、这座没勾」无解释。
            warnings.append(
                "测风塔 {} 没有同时找到 TI 与 TISD 文件（已找到：{}）：综合不会为它"
                "显式勾选「使用湍流数据」（库内已有矩阵时仍由写者自动判定）。文件命名"
                "按项目约定 *-TI.txt / *-TISD.txt（也接受 -tis / 空格 / 下划线 / 年份后缀）"
                .format(
                    mast_name,
                    "、".join(name for name, path in (("TI", ti), ("TISD", tisd),
                                                      ("tim", tim)) if path) or "无"))
        if tim:
            # 写者 --tim 只收 MUP 内部 .tim（首行 VERSION2.0）；Windographer 文本必须走
            # --mast-txt（自动调 mup_tim_convert 转内部 .tim）。按文件头判，不看文件名。
            if _is_internal_tim(tim):
                row["tim"] = tim
            else:
                row["mast-txt"] = tim
                warnings.append("测风塔 {} 的时序文件是 Windographer 文本，写入 mast-txt 列"
                                "（写者 --tim 只收内部 .tim）：{}".format(
                                    mast_name, _basename(tim)))
        if ti:
            row["ti"] = ti
        if tisd:
            row["tisd"] = tisd
        # 按塔配置 XML：写者的 config-xml 列「仅 mast-txt 行有效」，而 Windographer 文本
        # 正是走 mast-txt，所以这里必须给每塔自己的那份。用 summary["config_file"]
        # 顶替是错的——它只按选中塔解析一次，多塔项目下其余塔会全空且无声。
        config_xml = _text(data.get("config_xml"))
        if config_xml and _text(row.get("mast-txt")):
            row["config-xml"] = config_xml
        elif _text(row.get("mast-txt")):
            # 内网「测风数据」目录常态只有 tim/TI/TISD 三个 txt，没有配置 XML——
            # 这不是缺件（2026-11-26 用户口径）：无 XML 时 mup_tim_convert 走自动识别
            # （表头找 Date/Time、分 Tab、风速/风向按名称+单位归类、高度取表头 …140m…
            # 记号、可识别的温度/气压等非风列按忽略 0 并逐列告警）。XML 只在多高度
            # 歧义/非标准表头时人工提供，所以要告警「按自动推断，建议核对」，但**不能**
            # 记进 missing——missing 是「缺必填」的口径，报错会让人以为链走不通。
            warnings.append(
                "测风塔 {} 有时序文本但没有「{}配置信息.xml」：weather.config-xml 留空，"
                "mup_tim_convert 按默认布局自动推断列映射与高度（内网常态，可正常写入），"
                "请在写库前核对推断出的高度/列映射；多高度或表头不规范时建议补齐该塔"
                "配置 XML".format(mast_name, mast_name))
        rows["weather"].append(row)

    # --- turbine：机型本体 --------------------------------------------------
    # W19：项目文件夹里的**每一份** .wtg 都进 turbine sheet；同一机型的多份 = 同名多行
    # （行序 = 版本建立顺序，链侧首行建型/归档重建、后续行自动 add-version；
    #   同版本多行 = 多密度，一次 --curves-json 写完）。
    # 引用模式（预览⑤机型库选择）：不给 .wtg，改用 existing-type/version 只校验存在。
    turbine_entries = [dict(item) for item in (summary.get("turbine_curves") or [])
                       if _text(item.get("wtg"))]
    if not turbine_entries:
        turbine_curve = _text(summary.get("turbine_curve"))
        if turbine_curve:
            turbine_entries = [{
                "wtg": turbine_curve,
                "model": _text(summary.get("turbine_type")),
                "version": _text(summary.get("cp_version")),
                "air_density": _text(summary.get("turbine_air_density")),
                "description": _text(summary.get("turbine_description")),
            }]
    summary_density = _num(summary.get("turbine_air_density"))
    # 机型/Cp 版本允许人工覆盖（预览⑤）：文件名不符合约定时仍可继续。
    override_type = _text(overrides.get("turbine_type"))
    override_cp = _text(overrides.get("cp_version"))
    library_mode = _text(overrides.get("turbine_source")).lower() == "library"

    # 机型本体「必填」项：模板第 2 行这些列是 NULL，不显式给值就会带着空列进链
    # （写者虽各有缺省，但 GUI 机型对话框要求用户填；工作簿不能靠写者隐式兜底）。
    # 取值与 mup_turbine_import 的 DESIGN_DEFAULTS / CERT_DEFAULTS / TurbineSpec
    # 默认同源，保证「工作簿生成 → 直接落库」两条入口给出同一套值。
    turbine_base = {
        "blades": 3, "power-control": 1, "cert-norm": 3, "wohler-exponent": 1,
        "speed-class": 1, "turbulence-class": 1, "access-level": 2,
        "currency": "EUR", "cost-by-kw": 0.0,
    }

    if library_mode:
        if not override_type or not override_cp:
            errors.append("机型库引用模式需要机型名与版本名（请在预览⑤机型库选择后保存）")
        else:
            reference_row = dict(turbine_base)
            reference_row.update({
                "name": override_type,
                "version-name": override_cp,
                "model": override_type,
                "description": _text(overrides.get("turbine_description")) or override_type,
                "existing-type": override_type,
                "existing-version": override_cp,
            })
            type_id = _text(overrides.get("turbine_type_id"))
            version_id = _text(overrides.get("turbine_version_id"))
            if type_id:
                reference_row["existing-type-id"] = type_id
            if version_id:
                reference_row["existing-version-id"] = version_id
            rows["turbine"] = [reference_row]
            warned_db = _text(overrides.get("turbine_source_db"))
            warnings.append(
                "机型直接引用库内既有类型/版本（{} / {}{}）：turbine 行走 --verify-existing，"
                "只校验存在、不写库；项目文件夹里的 .wtg 本次不导入".format(
                    override_type, override_cp,
                    "（库 {}）".format(warned_db) if warned_db else ""))
    else:
        if not turbine_entries:
            errors.append("缺机型功率曲线（.wtg）：04-功率曲线 下没有 .wtg")
        model_keys = {_text(item.get("model")).casefold() for item in turbine_entries}
        version_keys = {_text(item.get("version")).casefold() for item in turbine_entries}
        if override_type and len(model_keys) > 1:
            warnings.append(
                "项目里有 {} 个不同机型（{}）：预览⑤的机型覆盖只对单机型项目生效，"
                "已按各 .wtg 解析出的机型名生成行".format(
                    len(model_keys),
                    "、".join(sorted(_text(item.get("model")) or "（未解析）"
                                    for item in turbine_entries))))
            override_type = ""
        if override_cp and len(version_keys) > 1:
            warnings.append(
                "项目里有 {} 个不同性能曲线版本（{}）：预览⑤的 Cp 版本覆盖只对单版本项目"
                "生效，已按多版本生成行（行序 = 版本建立顺序）".format(
                    len(version_keys),
                    "、".join(sorted(_text(item.get("version")) or "（未解析）"
                                    for item in turbine_entries))))
            override_cp = ""
        # 轮毂高：CFT信息.txt 的 reference_hub 优先，其次 .wtg SuggestedHeights（masts 为空
        # 时 reference_hub 为 None，此前会误报「CFT 与 .wtg 都没给」）。
        turbine_hub = reference_hub
        if turbine_hub is None:
            turbine_hub = _num(summary.get("turbine_hub_height"))
        turbine_rows: list[dict] = []
        default_density_rows: list[str] = []
        for entry in turbine_entries:
            wtg_name = _basename(entry.get("wtg")) or "（未命名 .wtg）"
            model_name = (override_type or _text(entry.get("model"))
                          or _text(summary.get("turbine_type")))
            if not model_name:
                errors.append("缺机型名：{} 解析不出机型，且没有人工指定".format(wtg_name))
                continue
            version_name = (override_cp or _text(entry.get("version"))
                            or _text(summary.get("cp_version")))
            if not version_name:
                errors.append("缺 Cp 版本名（{}）：--version-name 必填；可在预览⑤人工"
                              "指定或按「机型_版本.wtg」命名".format(wtg_name))
                continue
            row = dict(turbine_base)
            row.update({
                "wtg": _text(entry.get("wtg")) or None,
                "name": model_name,
                "version-name": version_name,
                "model": model_name,
                "description": (_text(entry.get("description"))
                                or _text(summary.get("turbine_description"))
                                or model_name),
            })
            # 曲线空气密度：优先该份 .wtg 的 PerformanceTable@AirDensity（内网真值），
            # 缺才回落项目级解析值与既有默认 1.225（不静默改变老项目行为）。
            wtg_density = _num(entry.get("air_density"))
            if (wtg_density is None or wtg_density <= 0) and summary_density:
                wtg_density = summary_density
            row["air-density"] = (wtg_density if wtg_density is not None
                                  and wtg_density > 0 else DEFAULT_AIR_DENSITY)
            if wtg_density is None or wtg_density <= 0:
                default_density_rows.append("{} / {}".format(model_name, version_name))
            if turbine_hub is not None:
                row["hub-height"] = turbine_hub
            turbine_rows.append(row)
        if turbine_hub is None and turbine_rows:
            missing.append("机型轮毂高：CFT信息.txt 与 .wtg 都没给（turbine.hub-height 留空）")
        if len(turbine_rows) > 1:
            versions = []
            for row in turbine_rows:
                if row["version-name"] not in versions:
                    versions.append(row["version-name"])
            sources = "、".join(
                "第 {} 行 {}".format(
                    index + 2, _basename(row.get("wtg")) or "（未命名 .wtg）")
                for index, row in enumerate(turbine_rows))
            warnings.append(
                "turbine 行 {} 行 / {} 个机型 / 版本 {}（行序 = 版本建立顺序；源文件："
                "{}）：链侧首个版本按 on-existing 策略建型或归档重建，第 2 个版本起"
                "自动 add-version（同版本多行 = 多密度，一次写完）".format(
                    len(turbine_rows), len({row["name"] for row in turbine_rows}),
                    "、".join(versions), sources))
        if default_density_rows:
            warnings.append(
                "机型曲线空气密度：{} 的 .wtg/CFT 都没给 AirDensity，按标准空气密度 "
                "{:g} kg/m³ 填写——这是物理默认值、不是项目值；Cp 曲线随密度标定，"
                "实际空气密度不同时必须核对".format(
                    "、".join(default_density_rows), DEFAULT_AIR_DENSITY))
        rows["turbine"] = turbine_rows
        if not _text(summary.get("thrust_curve")):
            if summary.get("thrust_curve_from_wtg") or any(
                    item.get("has_thrust") for item in turbine_entries):
                # 数据层「新建风机类型」从同一份 .wtg 解析功率 + 推力两条曲线
                # （mup_turbine_import），没有独立推力文件不影响本入口。
                warnings.append("推力曲线：无独立文件，随功率曲线 .wtg 内置 "
                                "ThrustCoEfficient（数据层直接使用；旧 GUI 分步流程仍需独立文件）")
            elif turbine_entries:
                missing.append(
                    "推力曲线：项目无独立推力曲线文件，且 .wtg 里没识别到 ThrustCoEfficient"
                    "（DataPoint 属性或子元素）；请确认功率曲线 .wtg 是否含推力系数")
    # 下游（mapping 的默认绘图风机类型 / synthesis 绘图默认）统一取 turbine 首行的机型名：
    # 多机型项目里「默认绘图类型」只能有一个，取行序第一个与链侧建型顺序一致。
    turbine_type = _text((rows["turbine"] or [{}])[0].get("name"))

    # --- element：每个 CFT / JWD 点一行 -------------------------------------
    if not points:
        errors.append("缺机位点/测风点坐标：03-WT输入/01-测风塔及机位点坐标 下没有可解析的坐标文件")
    mast_hubs = {_text(item.get("mastName")): _mast_hub(item) for item in masts}
    mast_elevs = {_text(item.get("mastName")): _num(item.get("elevation")) for item in masts}
    for point in points or []:
        name = _text(point.get("name"))
        category = _text(point.get("category")).upper() or "CFT"
        kind = "mast" if category == "CFT" else "turbine"
        x = _num(point.get("x"))
        y = _num(point.get("y"))
        if x is None or y is None:
            errors.append("元素点 {} 缺平面坐标（x/y）".format(name))
            continue
        z = mast_hubs.get(name) if kind == "mast" else reference_hub
        if z is None:
            z = _num(point.get("z"))
        if z is None:
            errors.append("元素点 {} 缺高度（z）：测风塔轮毂高与坐标文件第 4 列都为空".format(name))
            continue
        row = {"kind": kind, "label": name, "x": x, "y": y, "z": z, "site": site_name}
        # 地面高程两路来源，pcm 一律由本入口显式决定（不靠模板第 2 行兜底）：
        #   · 测风塔：CFT信息.txt 的 elev，有就填；
        #   · 风机：项目文件夹没有海拔来源（JWD 坐标文件只有 name/x/y/轮毂高）。
        # 两路都**不声明 pcm**：模板那一格是 true，静默继承会让 validate_tables 因
        # 「pcm=true 缺地面高程」整表拒绝，或者更糟——带着编出来的高程去写 PCM 点。
        # 而且 PCM 键源要求全站 mast/turbine 齐备，风机行必然缺高程，
        # 只有测风塔声明 pcm 也凑不出完整键源，不如一致留空由工程师显式开启。
        if kind == "mast":
            row["ground-elevation"] = mast_elevs.get(name)
        else:
            row["ground-elevation"] = None
        row["pcm"] = None
        rows["element"].append(row)
    if points and not any(_text(item.get("category")).upper() != "CFT" for item in points):
        missing.append("机位点：坐标文件里没有 JWD（风机）行，元素表只有测风点")

    # --- 地面高程补齐：项目地形 tif 采样 ---------------------------------------
    # ground-elevation 与 z（轮毂高）是两个概念：PCM 点的绝对高度 = 地面高程 + 相对高度。
    # JWD 坐标文件只有 name/x/y/轮毂高，风机没有海拔来源；零综合首种子需要 PCM 键源，
    # 而 PCM 必须逐元素给地面高程。项目地形 tif 是本项目自己的 DEM，是唯一有据的来源：
    # 采样值 + 可见 provenance（分幅/最近邻/垂直基准假定），采样不到的元素保持缺值，
    # 绝不编造 0 或轮毂高。
    element_mast_turbine = [row for row in rows["element"]
                            if row["kind"] in ("mast", "turbine")]
    terrain_tifs: list[str] = []
    seen_tifs: set[str] = set()

    def _add_terrain_tif(value):
        path_text = _text(value)
        if not path_text or not path_text.lower().endswith((".tif", ".tiff")):
            return
        if not os.path.isfile(path_text):
            return
        key = os.path.normcase(os.path.abspath(path_text))
        if key in seen_tifs:
            return
        seen_tifs.add(key)
        terrain_tifs.append(path_text)

    # 采样源优先级 = 实际挂载顺序里的本地层（预览②计划，项目实测层在前）；
    # 没有本地层时才回落到项目文件夹解析出的 tif。库内地形（GeoData/OGC）
    # 在离线生成工作簿时拿不到像元 → 不采样（由缺失告警兜底，绝不猜）。
    planned_local = [layer.get("path") for layer in terrain_layers
                     if layer.get("kind") == "local" and layer.get("path")]
    for candidate in planned_local:
        _add_terrain_tif(candidate)
    if not terrain_tifs and uses_project_tif and not terrain_selections:
        for candidate in ([summary.get("terrain_file")]
                          + list(summary.get("terrain_candidates") or [])):
            _add_terrain_tif(candidate)
    # 资料库地形文件条目的只读参考 tif：仅追加到采样池，**不写 terrain 行、不改
    # 挂载计划**。调用方（Launcher）在用户确认后从 vault 取回并校验，路径经
    # overrides["elevation_tifs"] 传入。
    ref_candidates = _file_list(overrides, "elevation_tifs")
    ref_added = 0
    for candidate in ref_candidates:
        before = len(terrain_tifs)
        _add_terrain_tif(candidate)
        if len(terrain_tifs) > before:
            ref_added += 1
    if ref_added:
        warnings.append(
            "地面高程采样：使用资料库只读取回的 {} 份地形 tif（仅采样，不参与挂载）"
            .format(ref_added))
    elif ref_candidates:
        # 取回阶段说成功、这里却一份都没进采样池：只可能是路径后缀/存在性不符。
        warnings.append(
            "地面高程采样：资料库只读参考 tif 全部未被接受（需 .tif/.tiff 且文件存在），"
            "候选 {} 份：{}".format(
                len(ref_candidates),
                "、".join(str(item) for item in ref_candidates[:4])
                + ("…" if len(ref_candidates) > 4 else "")))

    missing_ground = [row for row in element_mast_turbine
                      if row.get("ground-elevation") is None]
    if missing_ground and terrain_tifs:
        try:
            sampled = terrain_io.sample_ground_elevations(
                terrain_tifs,
                [{"label": row["label"], "x": row["x"], "y": row["y"]}
                 for row in missing_ground],
                # 元素坐标的投影 = 工程投影；不能传 terrain_epsg（它可能是 tif
                # 自身声明的经纬度 4326，传进来就跳过换算、全部判越界）。
                target_epsg=project_epsg)
        except Exception as exc:  # noqa: BLE001 —— 采样失败只降级为「缺值 + 告警」
            sampled = {"values": {}, "notes": [], "problems": [str(exc)],
                       "used_tifs": []}
        filled = 0
        for row in missing_ground:
            hit = (sampled.get("values") or {}).get(row["label"])
            if not hit:
                continue
            row["ground-elevation"] = round(float(hit["value"]), 2)
            filled += 1
        for note in sampled.get("notes") or []:
            warnings.append("地面高程采样：" + note)
        # 逐点「越界/NoData」在分幅多、机位多时会刷满日志；压成一条带元素名的
        # 汇总，分幅级原因（EPSG/基准/解析/像元类型）仍逐条保留。
        problems = [str(item) for item in (sampled.get("problems") or [])]
        uncovered = [item for item in problems if "不在任何候选地形 tif" in item]
        for problem in problems:
            if problem not in uncovered:
                warnings.append("地面高程采样：" + problem)
        if uncovered:
            uncovered_labels = []
            for text in uncovered:
                match = re.match(r"点 (\S+) ", text)
                if match:
                    uncovered_labels.append(match.group(1))
            names = ""
            if uncovered_labels:
                names = "（{}）".format(
                    "、".join(uncovered_labels[:8])
                    + ("…" if len(uncovered_labels) > 8 else ""))
            warnings.append(
                "地面高程采样：{} 个元素不在任何候选地形 tif 的覆盖范围或落在 NoData{}"
                .format(len(uncovered), names))
        if filled:
            warnings.append(
                "地面高程采样：{} 个元素的地面高程由地形 tif 采样并写入 element 表"
                "（挂载层/资料库参考，最近邻像元；假定 DEM 垂直基准与 MUP 地面高程一致）——"
                "请在项目参数预览/工作簿里复核异常值".format(filled))
    elif missing_ground and not terrain_tifs:
        warnings.append(
            "地面高程采样：没有可读的地形 tif（本地挂载层/资料库只读参考均不可用），"
            "{} 个元素的地面高程无自动来源".format(len(missing_ground)))

    # 全部 mast/turbine 都有地面高程时，自动开启 PCM（零综合首种子键源）。
    # pcm=true 才让 element 写者生成 PersistentComputationModel；缺任一元素高程则
    # 整组保持关闭（写者会拒绝只写一部分的键源），并给出可执行的补法。
    still_missing = [row["label"] for row in element_mast_turbine
                     if row.get("ground-elevation") is None]
    if element_mast_turbine and not still_missing:
        for row in element_mast_turbine:
            row["pcm"] = True
        warnings.append(
            "零综合首种子：element 全部 mast/turbine 都有地面高程，已自动开启 pcm=true"
            "（element 步骤将写入 PCM 键源；综合分析据此从零建卡，不需要既有综合卡）")
    else:
        for row in rows["element"]:
            row["pcm"] = None
        if still_missing:
            missing.append(
                "地面高程：以下元素没有高程来源（CFT信息.txt 的 elev 为空，且地形 "
                "tif 未覆盖/采样失败）：{}。零综合首种子需要 PCM 键源，element.pcm 保持"
                "关闭——请补 CFT信息.txt 高程，或换用覆盖这些点的地形 tif 后重新生成"
                "工作簿（地形来自资料库文件条目时，构建会经用户确认后只读取回对应 tif "
                "用于采样）"
                .format("、".join(still_missing)))

    # --- mapping：角点式（nw/se） -------------------------------------------
    nw_x = _num(summary.get("domain_nw_x"))
    nw_y = _num(summary.get("domain_nw_y"))
    se_x = _num(summary.get("domain_se_x"))
    se_y = _num(summary.get("domain_se_y"))
    if None in (nw_x, nw_y, se_x, se_y):
        errors.append("无法推导绘图范围角点（spatial_domain.square_domain.nw/se 缺失）")
        mapping_step = None
    else:
        mapping_step = _num(overrides.get("mapping_step"))
        nw_x, nw_y, se_x, se_y = _snap_corners(
            nw_x, nw_y, se_x, se_y, mapping_step, warnings)
    mapping_row = {"site": site_name, "nw-x": nw_x, "nw-y": nw_y,
                   "se-x": se_x, "se-y": se_y}
    # 取整用的步长必须同时写进 mapping 行：写者的 --step 缺省是 100，若模板步长不是 100，
    # 按模板步长取整的跨度未必是 100 的整数倍 → 写者 input_invalid。两者只用一份来源。
    if mapping_step is not None and mapping_step > 0:
        mapping_row["step"] = float(mapping_step)
    # 绘图高度 = 想看的图谱高度（美迪问答第12期：例如风机轮毂高度；同范围步长下，
    # 不同高度对网格加密作用相同）。旧版不填 → 写者落到金样默认 125 m，项目轮毂
    # 140 m 时图谱高度就错了（内网 2026-11-27 实测）。
    mapping_height = _num(overrides.get("mapping_height"))
    height_source = "预览⑤人工指定"
    if mapping_height is None:
        # 绘图高度 = 想要的资源图谱高度；业务口径是风机轮毂高（美迪问答第12期）。
        # 优先用解析摘要里的「机位多数轮毂高」（JWD 混排时按机位数量取多数；
        # JWD 缺失时由 .wtg SuggestedHeights 多数值兜底），再退 CFT 测风塔高度。
        # ⑤ 人工值始终最优先（上面的 overrides）。
        majority_hub = _num(summary.get("drawing_hub_height"))
        if majority_hub is not None:
            source = _text(summary.get("drawing_hub_height_source"))
            height_source = ("JWD 机位多数轮毂高" if source == "JWD"
                             else ".wtg SuggestedHeights 多数轮毂高"
                             if source == ".wtg" else "解析的多数轮毂高")
            mapping_height = majority_hub
        else:
            turbine_hub = next((_num(item.get("hub_height")) for item in turbine_entries
                                if _num(item.get("hub_height")) is not None), None)
            if turbine_hub is not None:
                mapping_height, height_source = turbine_hub, ".wtg SuggestedHeights"
            elif reference_hub is not None:
                mapping_height, height_source = reference_hub, "CFT信息.txt 测风塔高度（无轮毂高，兜底）"
            else:
                mapping_height = _num(summary.get("turbine_hub_height"))
                height_source = "CFT信息.txt 轮毂高"
    if mapping_height is not None:
        mapping_row["height"] = float(mapping_height)
        warnings.append(
            "mapping.height={:g} m（{}）：绘图高度取「希望出图谱的高度」，项目口径为"
            "轮毂高；如需另取高度请在预览⑤或 mapping 页改".format(
                float(mapping_height), height_source))
    else:
        missing.append(
            "绘图高度：CFT信息.txt 与 .wtg 都没给轮毂高，也没有人工指定——mapping.height "
            "留空会让写者拒绝（旧默认 125 m 是金样值，不能当项目值用）")
    if standard_layout:
        # 绘图元素显式命名（生产金样 Mapping(1)）。成员关系写在 config 页：
        # 2026-11-26 起 config 步排在 mapping 之后，Mapping 布局的清单可以直接带上
        # 绘图 label（此前靠 mapping 的 config-name 事后追加）。
        mapping_row["label"] = mapping_label
    rows["mapping"] = [mapping_row]

    # --- config：用户自定义元素配置（Nomapping / Mapping） ---------------------
    # 配置是「元素清单」，不是元素归属：点元素由 element 步建好、绘图元素由前一步
    # mapping 建好，本步按清单建配置。所以 Mapping 清单 = 点元素 + 绘图 label。
    # 默认两条：Nomapping=全部点元素（SYNTH m=1/4/10 共用这一条配置，靠 clone-from 变
    # Wohler），Mapping=全部点元素+绘图 label。override 里给了元素清单就按清单收紧——
    # 写者的 element-types 等逐元素映射要求「恰好覆盖本配置的元素」，所以子集配置的
    # 种子行也必须同步过滤（见 _apply_seed_mappings 的 elements 参数）。
    point_labels = [row["label"] for row in rows["element"]]
    config_elements: dict = {}
    if standard_layout and point_labels:
        if len(set(point_labels)) != len(point_labels):
            errors.append("元素 label 重复，无法生成唯一配置清单: "
                          + "、".join(point_labels))
        if nomapping_config == mapping_config:
            errors.append(
                "Nomapping 与 Mapping 的配置名相同：{!r}（两条元素配置必须能区分）"
                .format(nomapping_config))
        if mapping_label in point_labels:
            errors.append(
                "绘图元素 label {!r} 与点元素同名（config 清单无法区分）".format(
                    mapping_label))
        extreme_reference = _text(overrides.get("synthesis_extreme_wind_reference"))

        def _config_element_list(tag: str, override_key: str,
                                 default: list, allow_drawing: bool) -> list:
            """把 override 的元素清单校验成「本配置真实可选」的 label 列表。

            空/未给 = 用默认清单（全部点元素）；显式给清单就必须是点元素的子集，
            Mapping 额外允许绘图 label。测风塔是气象/参考塔的载体，写者会按配置里的
            测风塔校验 reference-element / element-climatology / 极风参照，缺了会在
            综合写者侧 LookupError——这里提前拦在生成工作簿的边界。
            """
            raw = overrides.get(override_key)
            labels = _element_override_list(raw)
            if not labels:
                return list(default)
            allowed = list(point_labels) + ([mapping_label] if allow_drawing else [])
            # 绘图 label 放进 Nomapping 由下面「不能包含绘图元素」专门报错，不混进
            # 「本文件夹不存在」的未知元素里（它确实存在，只是进错了配置）。
            unknown = [item for item in labels if item not in allowed
                       and not (not allow_drawing and item == mapping_label)]
            if unknown:
                errors.append(
                    "{} 元素清单里有本文件夹不存在的元素：{}（可选：{}）".format(
                        tag, "、".join(unknown), "、".join(allowed)))
            duplicates = sorted({item for item in labels if labels.count(item) > 1})
            if duplicates:
                errors.append("{} 元素清单重复：{}".format(tag, "、".join(duplicates)))
            if allow_drawing and mapping_label not in labels:
                errors.append(
                    "{} 元素清单必须包含绘图元素 {!r}（否则写者按无绘图元素配置处理，"
                    "wake-mapping-computation=1 会 PRECONDITION）".format(
                        tag, mapping_label))
            if not allow_drawing and mapping_label in labels:
                errors.append(
                    "{} 是 Nomapping 配置，不能包含绘图元素 {!r}（绘图元素只能进 "
                    "Mapping 配置）".format(tag, mapping_label))
            if reference_mast and reference_mast not in labels:
                errors.append(
                    "{} 元素清单缺参考测风塔 {!r}：写者按配置里的测风塔校验气象/参考"
                    "元素，缺了会在综合写者侧失败".format(tag, reference_mast))
            if extreme_reference and extreme_reference in mast_names \
                    and extreme_reference not in labels:
                errors.append(
                    "{} 元素清单缺极风参照测风塔 {!r}（详细设置→极风里选的那座）；"
                    "写者要求极风参照在本配置的测风塔里".format(
                        tag, extreme_reference))
            return [item for item in labels if item in allowed]

        nomapping_elements = _config_element_list(
            "Nomapping（{}）".format(nomapping_config),
            "synthesis_nomapping_elements", point_labels, allow_drawing=False)
        mapping_elements = _config_element_list(
            "Mapping（{}）".format(mapping_config),
            "synthesis_mapping_elements", point_labels + [mapping_label],
            allow_drawing=True)
        config_elements = {nomapping_config: nomapping_elements,
                           mapping_config: mapping_elements}
        rows["config"] = [
            {"site": site_name, "name": nomapping_config,
             "elements": ",".join(nomapping_elements)},
            {"site": site_name, "name": mapping_config,
             "elements": ",".join(mapping_elements)},
        ]
        if nomapping_elements != point_labels or \
                mapping_elements != point_labels + [mapping_label]:
            warnings.append(
                "元素配置按人工清单生成：Nomapping {} 个元素、Mapping {} 个元素"
                "（默认是全项目 {} 个点元素；种子行的 element-types/高度/气象映射"
                "已按各配置清单过滤）".format(
                    len(nomapping_elements), len(mapping_elements), len(point_labels)))

    # --- cfd：稳定性 / 风向 / 建模区域参数（可人工覆盖） --------------------
    # 风向不能留空：写者的自动风向靠「Climatologies.Name == Elements.Label」同名纽带
    # （D4 断点），而本入口按既有规则把气象命名为 <塔>_<轮毂高>_Auto，必然不同名，
    # 留空会让 CFD 步在真库上 fail-closed（全链 E2E 实测：exit 7）。人工填了就用人工值；
    # 否则沿用参考塔实测扇区；再否则用 16 风向默认（22.5° 间隔，GUI 默认口径）。
    reference_tim = _text((mast_data.get(reference_mast) or {}).get("tim"))
    reference_dirs = _tim_sector_directions(reference_tim) if reference_tim else None
    cfd_row = {"site": site_name, "stability": 2,
               "climatology": reference_meteo or None}
    stability_text = _text(overrides.get("cfd_stability"))
    if stability_text:
        try:
            stability_value = int(float(stability_text))
        except (ValueError, OverflowError):
            stability_value = None
            errors.append("CFD 热稳定度必须是整数 -1..9：{!r}".format(stability_text))
        if stability_value is not None:
            if -1 <= stability_value <= 9:
                cfd_row["stability"] = stability_value
            else:
                errors.append("CFD 热稳定度超出 -1..9：{}".format(stability_value))
    directions_text = _text(overrides.get("cfd_directions"))
    if directions_text:
        parsed_dirs, direction_error = _parse_directions(directions_text)
        if direction_error:
            errors.append(direction_error)
        elif parsed_dirs:
            cfd_row["directions"] = ",".join(str(value) for value in parsed_dirs)
            warnings.append("cfd.directions 由「项目参数预览」指定（{} 个风向）"
                            .format(len(parsed_dirs)))
    elif reference_dirs:
        cfd_row["directions"] = ",".join(str(item) for item in reference_dirs)
        warnings.append(
            "cfd.directions 由参考塔 {} 的实测风向推导（{} 个非零扇区）；"
            "climatology={}，其余 CFD 参数沿用模板".format(
                reference_mast, len(reference_dirs), reference_meteo))
    else:
        cfd_row["directions"] = DEFAULT_CFD_DIRECTIONS
        warnings.append(
            "cfd.directions 使用默认 16 风向（22.5° 间隔，22…360）：参考塔 {} 的时序文件"
            "里没有可识别的风向通道；climatology={}".format(
                reference_mast, reference_meteo))
    cfd_threads = _text(overrides.get("cfd_threads"))
    if cfd_threads:
        try:
            threads_value = int(cfd_threads)
        except ValueError:
            threads_value = 0
        if threads_value <= 0:
            errors.append("CFD 计算核数必须是正整数：{!r}".format(cfd_threads))
        else:
            cfd_row["threads"] = str(threads_value)
            warnings.append("cfd.threads 由「项目参数预览」指定为 {}（写者 --threads → "
                            "DAS_NumberThreads）".format(threads_value))
    # 有专用 flag 的 CFD 字段：文本原样落单元格，数值/枚举判据归写者。
    for override_key, column in (
            ("cfd_convergence_threshold", "convergence-threshold"),
            ("cfd_min_h_res", "min-h-res"),
            ("cfd_min_v_res", "min-v-res"),
            ("cfd_exp_coef_h", "exp-coef-h"),
            ("cfd_iterations", "iterations"),
            ("cfd_convergence_monitoring", "convergence-monitoring"),
            ("cfd_meso_micro_coupling", "meso-micro-coupling"),
            ("cfd_turbulence_model", "turbulence-model")):
        value = _text(overrides.get(override_key))
        if value:
            cfd_row[column] = value
    # 建模区域里没有专用 flag 的参数走 --set（键必须在写者金样快照键集合内）。
    set_pairs = []
    for override_key, key in (
            ("cfd_exp_coef_v", "DAS_ExpansionCoefficient_Vertical"),
            ("cfd_cells_per_axis", "DAS_DefaultNbCellsPerAxis"),
            ("cfd_sky_max", "DAS_ZSkyMax")):
        value = _text(overrides.get(override_key))
        if value:
            set_pairs.append("{}={}".format(key, value))
    extra_set = _text(overrides.get("cfd_set"))
    if extra_set:
        for token in re.split(r"[;；]+", extra_set):
            token = token.strip()
            if token:
                set_pairs.append(token)
    if set_pairs:
        cfd_row["set"] = ";".join(set_pairs)
    rows["cfd"] = [cfd_row]

    # --- synthesis：标准版式（3×Nomapping + 1×Mapping）与每元素映射 ----------
    # 综合的「设置」拆成两路：
    #   · 写者已有的专用列（stability/density/altitude/sector-step/开关/极风/机型映射）；
    #   · Wohler 指数（--wohler-exponent）：首个 Nomapping 用 m=1 自建，其余两个克隆
    #     首个后只改这一列；Mapping 综合自建并同时配绘图/风机两套默认机型。
    turbine_points = [p for p in (points or [])
                      if _text(p.get("category")).upper() != "CFT"
                      and _text(p.get("name"))]

    # 综合「计算绘图尾流响应」开关（2026-11-30 用户口径）：默认不勾选 = 写 0；
    # 用户显式打开才写 1。它不能进 _apply_common：写者要求开关=1 的配置必须有
    # 绘图元素（Nomapping 配置永远写 0，否则 PRECONDITION），克隆行也不接受该列。
    wake_mapping_override = None
    raw_wake_mapping = _text(overrides.get("synthesis_wake_mapping_computation"))
    if raw_wake_mapping:
        try:
            wake_mapping_value = int(float(raw_wake_mapping))
        except (ValueError, OverflowError):
            wake_mapping_value = -1
        if wake_mapping_value not in (0, 1):
            errors.append("综合 wake-mapping-computation 只能是 0 或 1：{!r}"
                          .format(raw_wake_mapping))
        else:
            wake_mapping_override = wake_mapping_value

    # 逐元素机型/版本（P1-4）：element_types/element_versions 是 {元素: 值} ，
    # 只含显式覆盖；未显式设置的元素继承全局机型（写者要求 element-types 覆盖
    # 全部风机元素，所以这里必须展开成完整的 name=type 列表）。版本只列显式项，
    # 其余元素由 --wt-type-version 兜底。未知元素/无机型可继承是硬错误：宁可不
    # 生成工作簿，也不能让字符串拼接出一个写者看不懂的元素名。
    element_types_override = wwd.mixed_mapping(overrides.get("element_types"))
    element_versions_override = wwd.mixed_mapping(overrides.get("element_versions"))
    point_names = [_text(p.get("name")) for p in turbine_points]
    has_element_override = bool(element_types_override or element_versions_override)
    unknown_elements = sorted(
        (set(element_types_override) | set(element_versions_override))
        - set(point_names))
    if unknown_elements:
        errors.append(
            "逐元素机型/版本含本项目不存在的元素（{} 个）：{}".format(
                len(unknown_elements),
                "、".join(unknown_elements[:10])
                + ("…" if len(unknown_elements) > 10 else "")))
    missing_types = [name for name in point_names
                     if not (element_types_override.get(name) or turbine_type)]
    if has_element_override and missing_types:
        errors.append(
            "逐元素机型未覆盖 {} 个风机元素，且没有可继承的全局机型：{}".format(
                len(missing_types),
                "、".join(missing_types[:10])
                + ("…" if len(missing_types) > 10 else "")))
    element_type_pairs = []
    if not unknown_elements and not (has_element_override and missing_types):
        element_type_pairs = [
            "{}={}".format(name, element_types_override.get(name) or turbine_type)
            for name in point_names]
    element_version_pairs = [
        "{}={}".format(name, element_versions_override[name])
        for name in point_names if name in element_versions_override]

    # 「风机对应的风机类型」在本配置里的实际取值（显式逐元素覆盖优先，否则全局机型）。
    element_effective_types = {
        name: element_types_override.get(name) or turbine_type
        for name in point_names}

    def _config_element_names(elements) -> list:
        if elements is None:
            return list(point_names)
        member = set(elements)
        return [name for name in point_names if name in member]

    def _single_effective_type(elements) -> Optional[str]:
        """本配置风机元素的唯一机型；混排（>1 种）返回 None。"""
        types = {element_effective_types.get(name)
                 for name in _config_element_names(elements)}
        types.discard("")
        return next(iter(types)) if len(types) == 1 else None

    def _single_effective_version(elements) -> Optional[str]:
        """本配置风机元素的唯一版本（显式逐元素优先、否则 --wt-type-version）；
        任一元素版本未知、或存在多个版本时返回 None（绘图版本留给写者回退，不猜）。"""
        versions = {element_versions_override.get(name) or wt_type_version
                    for name in _config_element_names(elements)}
        if len(versions) != 1:
            return None
        only = next(iter(versions))
        return only or None

    # 绘图元素（2026-12-01 用户口径修订）：「应用于绘图的风机类型」必须与
    # 「风机对应的风机类型」一致。同一配置里风机元素只有一种机型时自动取它；
    # 混排（多种机型）才由人工在机型页签逐绘图元素指定——生成期不猜默认机型，
    # 否则会出现「实际导入 WT5000D220CS，绘图却挂库内同名 WT5000D220」的错配。
    # 逐绘图显式映射仍然最优先（人工选择，允许刻意不同）。
    mapping_types_override = wwd.mixed_mapping(overrides.get("mapping_types"))
    mapping_versions_override = wwd.mixed_mapping(overrides.get("mapping_versions"))
    if not standard_layout:
        if mapping_types_override or mapping_versions_override:
            errors.append(
                "逐绘图机型/版本（应用于绘图的风机类型）只在标准版式"
                "（3 Nomapping + 1 Mapping，绘图元素有 label）下可用；"
                "当前版式已关闭，请先恢复标准版式或清空该设置")
    else:
        unknown_drawing = sorted(
            (set(mapping_types_override) | set(mapping_versions_override))
            - {mapping_label})
        if unknown_drawing:
            errors.append(
                "逐绘图机型/版本含本项目不存在的绘图元素：{}（本项目绘图元素：{}）"
                .format("、".join(unknown_drawing), mapping_label))

    def _apply_common(row: dict) -> None:
        """所有综合行共用的可修改项（seed/clone 写者都接受）。"""
        parallel_core = _text(overrides.get("synthesis_parallel_core"))
        if parallel_core:
            try:
                parallel_value = int(parallel_core)
            except ValueError:
                parallel_value = 0
            if parallel_value <= 0:
                errors.append("综合并行核数必须是正整数：{!r}".format(parallel_core))
            else:
                row["parallel-core"] = parallel_value
                warnings.append("synthesis.parallel-core 由「项目参数预览」指定为 {}"
                                .format(parallel_value))
        stability_override = _text(overrides.get("synthesis_stability"))
        if stability_override:
            try:
                stability_value = int(float(stability_override))
            except (ValueError, OverflowError):
                errors.append("综合热稳定度必须是整数：{!r}".format(stability_override))
            else:
                if stability_value < 0:
                    errors.append("综合热稳定度必须为非负整数：{}".format(stability_value))
                else:
                    row["stability"] = stability_value
        for override_key, column in (("synthesis_density", "density"),
                                     ("synthesis_altitude", "altitude"),
                                     ("synthesis_sector_step", "sector-step")):
            raw = _text(overrides.get(override_key))
            if not raw:
                continue
            value = _num(raw)
            if value is None:
                errors.append("综合 {} 必须是数值：{!r}".format(column, raw))
            else:
                row[column] = value
        for override_key, column in (
                ("synthesis_compute_profiles", "compute-profiles"),
                ("synthesis_compute_wake", "compute-wake"),
                ("synthesis_compute_curtailment", "compute-curtailment"),
                ("synthesis_compute_temporal", "compute-temporal")):
            raw = _text(overrides.get(override_key)).lower()
            if not raw:
                continue
            if raw in ("true", "1", "yes", "y", "是"):
                row[column] = True
            elif raw in ("false", "0", "no", "n", "否"):
                row[column] = False
            else:
                errors.append("综合 {} 必须是 true/false：{!r}".format(column, raw))
        for override_key, column in (("synthesis_compute_iec", "compute-iec"),
                                     ("synthesis_compute_extreme_wind",
                                      "compute-extreme-wind")):
            raw = _text(overrides.get(override_key))
            if not raw:
                continue
            try:
                value = int(float(raw))
            except (ValueError, OverflowError):
                value = -1
            if value not in (0, 1):
                errors.append("综合 {} 只能是 0 或 1：{!r}".format(column, raw))
            else:
                row[column] = value
        # P1（2026-11-28 综合详细设置波）：尾流/大风场基础参数。留空 = 不写该列 =
        # 写者默认；非法值 fail-closed（本函数产生的 errors 会让整次生成失败）。
        # wake-mapping-computation 不在这里：它逐行语义（Nomapping 必须 0、克隆行
        # 不写、Mapping 行默认 0 且可被用户开关覆盖），由各行走廊单独处理。
        for override_key, column in (
                ("synthesis_wake_large_park_computation", "wake-large-park-computation"),):
            raw_wake = _text(overrides.get(override_key))
            if raw_wake:
                try:
                    wake_value = int(float(raw_wake))
                except (ValueError, OverflowError):
                    wake_value = -1
                if wake_value not in (0, 1):
                    errors.append("综合 {} 只能是 0 或 1：{!r}"
                                  .format(column, raw_wake))
                else:
                    row[column] = wake_value
        strong_wind = _text(overrides.get("synthesis_strong_wind_threshold"))
        if strong_wind:
            value = _num(strong_wind)
            if value is None or not math.isfinite(value) or value < 0:
                errors.append("综合 strong-wind-threshold 必须是非负有限数值：{!r}"
                              .format(strong_wind))
            else:
                row["strong-wind-threshold"] = value
        rews = _text(overrides.get("synthesis_rews_rotor_segments"))
        if rews:
            try:
                rews_value = int(float(rews))
            except (ValueError, OverflowError):
                rews_value = 0
            if rews_value <= 0 or float(rews) != rews_value:
                errors.append("综合 rews-rotor-segments 必须是正整数：{!r}".format(rews))
            else:
                row["rews-rotor-segments"] = rews_value
        z0 = _text(overrides.get("synthesis_large_park_z0"))
        if z0:
            value = _num(z0)
            if value is None or not math.isfinite(value) or value <= 0:
                errors.append("综合 large-park-z0 必须是正有限数值：{!r}".format(z0))
            else:
                row["large-park-z0"] = value
        iec_coeff = _text(overrides.get("synthesis_iec_turbulence_curtailment_coeff"))
        if iec_coeff:
            value = _num(iec_coeff)
            # 写者 validate() 拒负数（--iec-turbulence-curtailment-coeff 必须为非负数）；
            # 生成期同口径拦下，避免链在综合步才失败。
            if value is None or not math.isfinite(value) or value < 0:
                errors.append("综合 iec-turbulence-curtailment-coeff 必须是非负有限数值：{!r}"
                              .format(iec_coeff))
            else:
                row["iec-turbulence-curtailment-coeff"] = value
        # 极风：类型/50 年/100 年回归风速对所有行有效（克隆行也接受）。
        for override_key, column in (
                ("synthesis_extreme_wind_speed", "extreme-wind-speed"),
                ("synthesis_extreme_wind_speed_100", "extreme-wind-speed-100-years")):
            raw = _text(overrides.get(override_key))
            if not raw:
                continue
            value = _num(raw)
            if value is None:
                errors.append("综合 {} 必须是数值：{!r}".format(column, raw))
            else:
                row[column] = value
        extreme_type = _text(overrides.get("synthesis_extreme_wind_type"))
        if extreme_type:
            try:
                type_value = int(float(extreme_type))
            except (ValueError, OverflowError):
                type_value = -1
            if type_value not in (0, 1):
                errors.append("极风类型只能是 0（平均风速 10 分钟）或 1（阵风 3 秒）：{!r}"
                              .format(extreme_type))
            else:
                row["extreme-wind-type"] = type_value
        # 输入了 50 年回归风速就默认打开极风计算（用户仍可显式覆盖开关）。
        if row.get("extreme-wind-speed") is not None \
                and "compute-extreme-wind" not in row:
            row["compute-extreme-wind"] = 1

    def _apply_seed_mappings(row: dict, seed: bool,
                             elements: Optional[list] = None) -> None:
        """首种子行：机型/气象/高度/参考塔 + 极风参照对象（写者 seed-only）。

        elements：本配置的元素 label 清单（用户自定义元素配置时传入）。写者对
        `--element-type` 等逐元素映射要求「恰好覆盖本配置的元素」，所以这里必须按
        配置清单过滤，不能把全项目的元素映射原样带到子集配置上（写者会 fail-closed）。
        None = 未自定义（CaseElementConfiguration/全部点元素）。
        """
        member = None if elements is None else set(elements)
        turbines_in_config = [p for p in turbine_points
                              if member is None or _text(p.get("name")) in member]
        masts_in_config = [item for item in masts
                           if member is None or _text(item.get("mastName")) in member]
        if wt_type_version:
            row["wt-type-version"] = wt_type_version
        if turbines_in_config:
            config_names = {_text(p.get("name")) for p in turbines_in_config}
            # 写者要求 element-types/versions 恰好覆盖「本配置」的元素：全局映射按配置过滤。
            config_type_pairs = [pair for pair in element_type_pairs
                                 if pair.split("=", 1)[0] in config_names]
            config_version_pairs = [pair for pair in element_version_pairs
                                    if pair.split("=", 1)[0] in config_names]
            if config_type_pairs:
                row["element-types"] = ";".join(config_type_pairs)
                # 模板默认机型名（示例机型）必须清掉：不清就会与 element-types 同时出现。
                row["wind-turbine-type"] = None
                if element_types_override:
                    distinct = sorted({pair.split("=", 1)[1]
                                       for pair in config_type_pairs})
                    warnings.append(
                        "synthesis.element-types 已按元素写入 {} 种机型（逐元素混排）；"
                        "wind-turbine-type 留空".format(len(distinct)))
                else:
                    warnings.append(
                        "synthesis.wind-turbine-type 留空：写者与 element-types 互斥，"
                        "机型已按元素写入 element-types")
            if config_version_pairs:
                row["element-versions"] = ";".join(config_version_pairs)
                warnings.append(
                    "synthesis.element-versions 显式指定 {} 个元素；其余元素继承 "
                    "wt-type-version（留空则自动取 TOP1 曲线）".format(
                        len(config_version_pairs)))
        else:
            row["wind-turbine-type"] = turbine_type or None
        if masts_in_config:
            # 气象按塔：写者只给测风塔建气象行（turbine 元素没有气象映射），
            # 所以这里只列 CFT；参考塔同时用 reference-element 显式钉住，不靠「省略谁」猜。
            # element-height 选的是**气象高度**（写者按 ClimatologyHeights 校验），与
            # weather.height 同源；它不是轮毂高——两者不同时写轮毂高会被写者 LookupError。
            height_pairs = ["{}={:g}".format(_text(item.get("mastName")),
                                             mast_measure_heights[_text(item.get("mastName"))])
                            for item in masts_in_config
                            if _text(item.get("mastName")) in mast_measure_heights]
            if height_pairs:
                row["element-height"] = ";".join(height_pairs)
                # synthesis.height 是「单塔且不给 element-height」时才生效的兜底标量。
                # 模板里它是 80（示例数值，实际业务必然不同），本入口显式覆盖成参考塔的
                # 气象高度：这样即便有人删掉 element-height 单元格，也不会让 80 这个
                # 测试数字静默顶上（写者会按 ClimatologyHeights 校验，80 不在层位表里
                # 直接 LookupError——错得响，而不是错得安静）。
                if reference_mast in mast_measure_heights:
                    row["height"] = mast_measure_heights[reference_mast]
            row["element-climatology"] = ";".join(
                "{}={}".format(_text(item.get("mastName")),
                               _text(item.get("meteoName")) or _text(item.get("mastName")))
                for item in masts_in_config)
            if reference_mast:
                row["reference-element"] = reference_mast
            if len(masts_in_config) > 1:
                warnings.append(
                    "synthesis.element-climatology 只覆盖测风塔（写者只对测风塔建气象行）；"
                    "映射表里的「JWD→参考塔」没有对应列可写，风机元素按配置继承参考塔气象")
            # 使用湍流数据（2026-12-01 用户口径）：文件夹里有该塔的 TI + TISD，
            # 综合里对应气象参考点就勾选。逐塔显式写 true（写者显式 true 但库内
            # 该气象该高度没有 TI/TISD 行时只提示并把 UseTurbulence 降级为 0，
            # 不阻断综合计算——2026-12-01 软降级口径，取代旧硬门）。
            # 只给有 TI+TISD 的塔；其余塔留给写者按库内矩阵自动判定。
            turbulence_pairs = [
                "{}={}".format(_text(item.get("mastName")), "true")
                for item in masts_in_config
                if _mast_has_ti_and_tisd(item.get("mastName"))]
            if turbulence_pairs:
                row["element-use-turbulence"] = ";".join(turbulence_pairs)
                message = (
                    "综合使用湍流数据：项目文件夹里 {} 同时有 TI/TISD 文件，已按塔勾选"
                    "（element-use-turbulence）；若库内该气象该高度还没有矩阵，写者会"
                    "逐塔提示并自动取消勾选（UseTurbulence=0），综合计算照常进行".format(
                        "、".join(pair.split("=", 1)[0] for pair in turbulence_pairs)))
                if message not in warnings:
                    warnings.append(message)
        if seed:
            extreme_reference = _text(overrides.get("synthesis_extreme_wind_reference"))
            # 极风参照对象必须是本文件夹里真实存在的测风塔（与 config 清单同源）。
            # 该值来自 project.params.json 的人工保存；项目文件夹换名/沿用旧参数时会
            # 残留旧塔名（内网 2026-11-30：W2512960 不在 CS2512960/CS2536 里），到综合
            # 写者才 LookupError——那时导入/建库/发 CFD 都已发生。这里在生成工作簿的
            # 边界就 fail-closed，报错同时列可选塔名，链在第一次写库前停下。
            if extreme_reference and extreme_reference not in mast_names:
                errors.append(
                    "极风参照测风对象 {!r} 不是本文件夹里的测风塔（{}）。该值来自"
                    "「详细设置 → 极风」保存的 synthesisExtremeWindReference，"
                    "多为项目文件夹更换/沿用旧参数留下的旧塔名；请改选或清空后重试。"
                    .format(extreme_reference,
                            "、".join(mast_names) if mast_names else "无测风塔条目"))
            elif extreme_reference:
                row["extreme-wind-reference"] = extreme_reference
                if not _text(overrides.get("synthesis_extreme_wind_speed")):
                    warnings.append(
                        "极风参照测风对象选了 {}，但 50 年回归风速留空——写者仍会写入"
                        "参照对象；风速请在工作簿里补".format(extreme_reference))
            else:
                warnings.append(
                    "极风参照测风对象留空：写者保持 (NULL, 0) 形状（综合1/3 口径）；"
                    "业务上一般要选一座测风塔 + 平均风速（10 分钟）再填 50 年回归风速")

    def _make_seed_row(name: str, config: str, purpose: str,
                       elements: Optional[list] = None) -> dict:
        row: dict = {"site": site_name, "name": name,
                     "description": "{}（项目文件夹自动生成；{}）".format(
                         project_name, purpose),
                     "seed": True, "configuration": config,
                     "reference-climatology": reference_meteo or None}
        _apply_common(row)
        _apply_seed_mappings(row, seed=True, elements=elements)
        return row

    if not standard_layout:
        # 兼容旧行为：单张首种子，不建元素配置、不改 Wohler。
        synthesis_row = _make_seed_row(synthesis_name, "CaseElementConfiguration",
                                       "单综合")
        # 用户口径默认不勾选；显式打开才写 1（无绘图元素的配置由写者 fail-closed）。
        synthesis_row["wake-mapping-computation"] = (
            0 if wake_mapping_override is None else wake_mapping_override)
        rows["synthesis"] = [synthesis_row]
    else:
        wohler_raw = _text(overrides.get("synthesis_wohler_list")) or "1,4,10"
        wohler_values: list = []
        for part in re.split(r"[,，;；\s]+", wohler_raw):
            if not part:
                continue
            value = _num(part)
            if value is None or value <= 0:
                errors.append("综合 Wohler 指数必须是正数：{!r}".format(part))
            else:
                wohler_values.append(value)
        if len(wohler_values) < 3:
            errors.append(
                "综合标准版式需要 3 个 Nomapping Wohler 指数（默认 1,4,10），"
                "当前只解析出 {} 个：{!r}".format(len(wohler_values), wohler_raw))
            wohler_values = (wohler_values + [1.0, 4.0, 10.0])[:3]
        else:
            wohler_values = wohler_values[:3]
        # 名称口径（2026-12-01 用户口径）：四个综合都带 Wohler 后缀，
        # 首个也写 -m1，不写裸综合名——否则「第二/第三个带 m4/m10、第一个不带」
        # 在库里看不出第一个是哪条 Wohler 曲线。
        names = ["{}-m{:g}".format(synthesis_name, value) for value in wohler_values]
        mapping_name = "{}-Mapping".format(synthesis_name)
        if len(set(names + [mapping_name])) != 4:
            errors.append("综合名称重复（Wohler 指数不能相同）：" + "、".join(names))
        mapping_wohler = _num(_text(overrides.get("synthesis_mapping_wohler")) or "1")
        if mapping_wohler is None or mapping_wohler <= 0:
            errors.append("Mapping 综合的 Wohler 指数必须是正数")
            mapping_wohler = 1.0
        nomapping_seed = _make_seed_row(
            names[0], nomapping_config, "Nomapping m=1",
            elements=config_elements.get(nomapping_config))
        nomapping_seed["wohler-exponent"] = wohler_values[0]
        # Nomapping 配置没有绘图元素：绘图计算开关必须显式 0（否则写者 PRECONDITION）。
        nomapping_seed["wake-mapping-computation"] = 0
        rows["synthesis"] = [nomapping_seed]
        for index, wohler in enumerate(wohler_values[1:], start=1):
            # 2026-12-01（内网克隆配置不一致）：克隆行必须与克隆源同一配置
            # （Nomapping：14 风机 + 2 塔，不含绘图元素）。不显式给 configuration
            # 会继承模板第 2 行的 CaseElementConfiguration（本 case 17 个，含
            # Mapping1）→ 写者「克隆源元素快照未覆盖所选配置」。
            # 第 1–3 个综合（m=1/4/10）都不带绘图：wake-mapping-computation 不在
            # 克隆行里 → 综合页不合并模板默认 → 克隆继承源行（Nomapping 源=0），
            # 不会继承模板第 2 行的样例值 1。
            clone_row: dict = {"site": site_name, "name": names[index],
                               "description": "{}（克隆 {}，只改 Wohler 指数）".format(
                                   project_name, names[0]),
                               "configuration": nomapping_config,
                               "clone-from": names[0], "wohler-exponent": wohler}
            _apply_common(clone_row)
            rows["synthesis"].append(clone_row)
        mapping_seed = _make_seed_row(
            mapping_name, mapping_config, "Mapping",
            elements=config_elements.get(mapping_config))
        mapping_seed["wohler-exponent"] = mapping_wohler
        # 「计算绘图尾流响应」默认 0（2026-11-30 用户口径）；用户在综合详细设置里
        # 显式勾选才写 1——Mapping 配置必有绘图元素，写者不会 PRECONDITION。
        mapping_seed["wake-mapping-computation"] = (
            0 if wake_mapping_override is None else wake_mapping_override)
        # 绘图元素机型/版本（2026-12-01 用户口径）：默认必须等于「风机对应的风机类型」。
        # 解析顺序：逐绘图显式映射（人工）→ 本配置风机元素唯一机型（自动）→
        # 详细设置里的绘图默认机型（仅混排时作为人工默认）；混排且没有人工选择时
        # 生成期报错，不交给写者才 fail-closed。
        auto_drawing_type = _single_effective_type(config_elements.get(mapping_config))
        auto_drawing_version = _single_effective_version(
            config_elements.get(mapping_config))
        explicit_drawing_type = mapping_types_override.get(mapping_label)
        explicit_drawing_version = mapping_versions_override.get(mapping_label)
        declared_drawing_type = _text(overrides.get("synthesis_drawing_type"))
        if explicit_drawing_type:
            drawing_choice = explicit_drawing_type
        elif auto_drawing_type:
            drawing_choice = auto_drawing_type
            if declared_drawing_type and declared_drawing_type != auto_drawing_type:
                warnings.append(
                    "综合「应用于绘图的风机类型」按风机元素的唯一机型 {!r} 生成；"
                    "详细设置里的绘图默认机型 {!r} 已忽略（单机型项目两者必须一致；"
                    "需要不同机型时请在混排机型页签逐绘图元素指定）".format(
                        auto_drawing_type, declared_drawing_type))
        elif declared_drawing_type:
            drawing_choice = declared_drawing_type
            warnings.append(
                "综合项目存在多种风机机型（混排）：绘图机型按详细设置「绘图上的默认"
                "风机类型」{!r} 生成——这是人工默认值，请确认它属于本项目的机型".format(
                    declared_drawing_type))
        else:
            drawing_choice = None
            errors.append(
                "综合项目存在多种风机机型（混排），无法自动确定绘图元素 {!r} 的"
                "「应用于绘图的风机类型」：请在混排机型页签为该绘图元素选择机型"
                "（写者不会猜默认机型；混排方案由人工确定）".format(mapping_label))
        if drawing_choice:
            mapping_seed["mapping-types"] = "{}={}".format(
                mapping_label, drawing_choice)
        # 绘图版本：显式优先；自动机型时若本配置风机元素版本唯一，则同版本，
        # 保证「应用于绘图」与「风机对应」机型+版本同源。
        drawing_version = explicit_drawing_version
        if not drawing_version and drawing_choice == auto_drawing_type:
            drawing_version = auto_drawing_version
        if drawing_version:
            mapping_seed["mapping-versions"] = "{}={}".format(
                mapping_label, drawing_version)
        rows["synthesis"].append(mapping_seed)

        # 导出结果步（2026-12-01 用户口径）：全链自动导出综合 1–3（三条 Nomapping），
        # Mapping（第 4 条）不自动导出。产物口径：
        #   · 综合1（m1）：Excel 总表 + IEC 总结 + 湍流强度 TXT + 风频矩阵 TXT；
        #   · 综合2/3（m4/m10）：只 Excel 总表 + IEC 总结。
        # products 列显式写出（用户可在工作簿里直接改）；name 用综合名，保证同一输出
        # 目录下三个综合的交付物/manifest 不重名。
        export_output_dir = _text(overrides.get("export_output_dir")) or os.path.join(
            _text(summary.get("work_dir")) or _text(overrides.get("work_dir")) or "",
            "04-WT输出")
        products_by_number = {
            1: "excel,iec,turbulence,frequency",
            2: "excel,iec",
            3: "excel,iec",
        }
        # 服务器库/FTP vault：.wrp 不在本机可遍历目录里，导出必须先走 fetch 通道
        # （server-result=true）。Launcher 按 vault_root 是否 ftp:// 显式给出；
        # 未给出时留空，保持「本地 vault 直接读」的旧语义。
        server_result = overrides.get("export_server_result")
        rows["export-result"] = [
            {
                "case": site_name,
                "synthesis": number,
                "output-dir": export_output_dir,
                "name": names[number - 1],
                "products": products_by_number[number],
                "server-result": (bool(server_result)
                                  if server_result is not None else None),
                # 重跑全链时重新生成同名交付物；导出只读（无库写），覆盖的是上一次
                # 由同一份综合计算结果导出的产物。
                "overwrite": True,
            }
            for number in (1, 2, 3)
        ]
        warnings.append(
            "导出结果步：已自动生成综合 1–3 的导出行（输出目录 {}；综合1 含 Excel 总表/"
            "IEC 总结/湍流强度/风频矩阵，综合2–3 只含 Excel 总表/IEC 总结；Mapping 不"
            "自动导出——其风速云图只能走 MUP GUI 的「导出 Google Earth」）。重跑会"
            "覆盖同名交付物".format(export_output_dir))

    # P0（2026-11-28）：本入口不生成 curtailment / large-park 板块（见 DROPPED_SHEETS）。
    # 开关=1 时提前把“输入不完整”说清楚——预览层只提示、不阻断；写者与写后探针仍
    # fail-closed（限功率规则由 mup_turbine_import --curtailment-json 写，大风场场区/
    # 推力曲线由 mup_largepark_import 写）。
    seed_row = (rows.get("synthesis") or [{}])[0]
    if seed_row.get("compute-curtailment") is True:
        warnings.append(
            "综合「计算限功率」=1，但本入口不生成 curtailment 板块：请用限功率数据层/"
            "curtailment sheet 写规则；否则写后探针会报缺规则或开关未启用。")
    if seed_row.get("wake-large-park-computation") == 1:
        warnings.append(
            "综合大风场尾流=1，但本入口不生成 large-park 板块：请先用大风场数据层写入"
            "场区参数、推力曲线与多边形文件（激活后三者缺一：推力曲线走 GetCurveValues、"
            "多边形走 ReadLargeParkFile，MUP 对 null 均无保护）。")

    return rows, warnings, missing, errors


# ---------------------------------------------------------------------------
# 写盘（只覆盖映射列，其余单元格保留模板值）
# ---------------------------------------------------------------------------

def _norm(value: Any) -> str:
    return _text(value).lower().replace("_", "-")


def _cell_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return value if value.strip() else None
    return value


# ---------------------------------------------------------------------------
# 排版：只加样式与批注，不动任何单元格值
# ---------------------------------------------------------------------------
# parse_workbook 用 iter_rows(values_only=True) 读值，样式/批注对校验零影响；
# 这一层唯一目的是让工程师打开工作簿时能一眼分清「自动化算出来的」和「模板默认的」，
# 而不是逐个单元格反推来源。

# 单元格取值状态（决定底色）
STATE_WRITTEN = "written"      # 本入口按项目文件夹算出来的值
STATE_CLEARED = "cleared"      # 本入口显式清空（模板有值但不适用于本项目）
STATE_TEMPLATE = "template"    # 沿用模板默认（非本项目实测）
STATE_EMPTY = "empty"          # 空且本入口未定义来源

_STATE_FILL = {
    STATE_WRITTEN: "E8F5E9",   # 浅绿
    STATE_CLEARED: "FFE0B2",   # 浅橙
    STATE_TEMPLATE: "F2F2F2",  # 浅灰
}
_HEADER_FILL = "1F3864"
_HEADER_FONT_COLOR = "FFFFFF"
# 板块分类 → 标签页颜色（工程师按颜色就能找到要改的页）
_TAB_COLORS = {
    "project": "1F3864", "site": "1F3864",
    "terrain": "2E7D32", "roughness": "2E7D32",
    "weather": "1565C0", "turbine": "1565C0",
    "element": "1565C0", "mapping": "1565C0",
    "cfd": "6A1B9A", "synthesis": "6A1B9A",
}

_LEGEND = (
    "REA · 项目文件夹 → 全链工作簿（mup_project_excel_fill 生成）\n"
    "绿底 = 本入口按项目文件夹算出的值（核对来源后可直接改）\n"
    "橙底 = 本入口显式清空（模板有值但不适用于本项目）\n"
    "灰底 = 沿用模板默认（不是本项目实测值，运行前请核对）\n"
    "无底色 = 空（本入口未定义来源）\n"
    "表头批注 = 该列的类型/必填/候选值与取值说明（源自 mup_excel_build.SHEET_COLUMNS）"
)


def _cell_state(key: str, row: dict, defaults: dict) -> str:
    """某列在某行的取值来源（决定底色）。纯函数，单测直接喂 dict。"""
    if key in row:
        return STATE_WRITTEN if _cell_value(row[key]) is not None else STATE_CLEARED
    if _cell_value(defaults.get(key)) is not None:
        return STATE_TEMPLATE
    return STATE_EMPTY


def _display_width(text: Any) -> int:
    """终端/Excel 显示宽度：CJK 与全角字符按 2 计（openpyxl 的列宽单位近似字符宽）。"""
    width = 0
    for char in str(text):
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def _header_comment(sheet: str, key: str, states: set) -> str:
    """表头批注：schema 文档 + 本表该列的实际取值来源。"""
    spec = (eb.SHEET_COLUMNS.get(sheet) or {}).get(key) or {}
    lines = []
    marks = ["必填"] if spec.get("required") else []
    lines.append("【{}】{}".format("·".join(marks) or "选填",
                                   spec.get("type") or "未知类型"))
    choices = spec.get("choices")
    if choices:
        lines.append("候选值：" + " / ".join(str(item) for item in choices))
    note = _text(spec.get("note"))
    if note:
        lines.append(note)
    source = {
        STATE_WRITTEN: "本入口写入（项目文件夹解析结果）",
        STATE_CLEARED: "本入口清空（模板值不适用于本项目）",
        STATE_TEMPLATE: "沿用模板默认（非本项目实测，请核对）",
        STATE_EMPTY: "空（本入口未定义来源）",
    }
    present = [source[state] for state in (STATE_WRITTEN, STATE_CLEARED, STATE_TEMPLATE)
               if state in states]
    if present:
        lines.append("取值来源：" + "；".join(present))
    return "\n".join(lines)


def _style_sheet(ws, sheet: str, header: list, originals: list,
                 sheet_rows: list, defaults: dict) -> None:
    """给一张已写好值的 sheet 加排版（表头/底色/批注/列宽/冻结/筛选/标签色）。"""
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    last_col = get_column_letter(len(header))
    header_font = Font(bold=True, color=_HEADER_FONT_COLOR)
    header_fill = PatternFill("solid", start_color=_HEADER_FILL, end_color=_HEADER_FILL)
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

    # 每列在本表的取值来源集合（写进表头批注）
    states_by_key: dict = {key: set() for key in header}
    for row in sheet_rows:
        for key in header:
            states_by_key[key].add(_cell_state(key, row, defaults))

    widths = [_display_width(_text(originals[index - 1]) or key)
              for index, key in enumerate(header, start=1)]

    for index, key in enumerate(header, start=1):
        cell = ws.cell(row=1, column=index)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
        comment_text = _header_comment(sheet, key, states_by_key[key])
        if index == 1:
            # 图例只挂在每张表第一列表头：悬停即可读到配色含义，且不新建 sheet
            # （未知 sheet 会被 parse_workbook 记警告、被 build_workbook 判硬错误）。
            comment_text = comment_text + "\n\n" + "─" * 20 + "\n" + _LEGEND
        cell.comment = Comment(comment_text, "REA")
        for row_offset, row in enumerate(sheet_rows, start=2):
            value = _cell_value(row.get(key)) if key in row else _cell_value(
                defaults.get(key))
            state = _cell_state(key, row, defaults)
            fill = _STATE_FILL.get(state)
            if fill:
                ws.cell(row=row_offset, column=index).fill = PatternFill(
                    "solid", start_color=fill, end_color=fill)
            if value is not None:
                widths[index - 1] = max(widths[index - 1],
                                        _display_width(value))

    for index, key in enumerate(header, start=1):
        ws.column_dimensions[get_column_letter(index)].width = min(
            max(10, widths[index - 1] + 2), 46)

    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "B2" if len(header) > 1 else "A2"
    ws.auto_filter.ref = "A1:{}{}".format(last_col, max(ws.max_row, 2))
    tab_color = _TAB_COLORS.get(sheet)
    if tab_color:
        ws.sheet_properties.tabColor = tab_color


def _template_mapping_step(template: Path) -> Optional[float]:
    """读模板 mapping 行的步长（角点跨度必须是它的整数倍）。读不到就返回 None。"""
    try:
        import openpyxl
        book = openpyxl.load_workbook(str(template), read_only=True, data_only=True)
        try:
            if "mapping" not in book.sheetnames:
                return None
            rows = [list(row) for row in book["mapping"].iter_rows(values_only=True) if row]
        finally:
            book.close()
    except Exception:  # noqa: BLE001 - 模板读不动时由 _write_workbook/回读校验报错
        return None
    if len(rows) < 2:
        return None
    header = [_norm(value) for value in rows[0]]
    if "step" not in header:
        return None
    index = header.index("step")
    if index >= len(rows[1]):
        return None
    return _num(rows[1][index])


# 库内条目模式（geodata）下必须压空的「文件导入专属列」：
#   terrain  —— tif 专属（mount-site / wkt-file / access-level 同属 tif 模式）；
#   roughness —— index-file 专属（对照表只属于 source 口径或人工显式指定的条目）。
# 模板第 2 行的默认值会经 merged=dict(defaults) 合并进每一行，这些列若不在行里
# 显式给值，就会被继承（模板可能是「上一轮生成的工作簿」）→ 详见 _write_workbook。
_TEMPLATE_SHADOW_COLUMNS = {
    "terrain": ("tif", "mount-site", "wkt-file", "access-level"),
    "roughness": ("index-file",),
    # W19：机型库引用模式（existing-type）不导入 .wtg——模板第 2 行的 wtg/密度/金样
    # 不能被继承（否则「引用 + 又给曲线文件」自相矛盾，validate 会直接拦）。
    "turbine": ("wtg", "air-density", "golden-power", "golden-thrust"),
}


# 综合页不走「压空清单」：模板第 2 行是样例综合行，它的每个参数都可能是样例
# （速度网格 55/0.5/0.2、Weibull 3/4、compute-iec 0、compute-curtailment TRUE、
# 极风 42.5/50.5、altitude 50、parallel-core 3 …）。只压空 IEC 六列不足以挡住
# 泄漏——2026-12-04 内网重建 m1 后速度/Weibull 被写回样例值，综合再次失败。
# 唯一可靠的口径是综合页**整页不合并**模板第 2 行（见 `_write_workbook`）：
# 行里没出现的列一律留空，由写者继承（clone=克隆源行，seed=dbo.Parameters 默认键；
# IEC 方法另由 PARAM_PINS 钉 0）。


def _shadow_template_defaults(sheet: str, row: dict) -> dict:
    """库内条目行（geodata/existing-type）把「文件导入专属列」显式压空。

    这些 sheet 仍会合并模板第 2 行的默认值；模板可能是「上一轮生成的工作簿」，
    上一轮的 tif / index-file / wtg 就在那一行里 → 继承进选择行 → validate 判
    「四选一」失败，或写者拿到错的对照表按错表解码（W6 复审 P1-1 / P2-6）。
    综合页不经过本函数：样例综合行的每个参数都不可信，整页不合并模板默认值。
    行里显式给的值（含 None）优先，这里不覆盖。

    返回新 dict：调用方的行字典不被改写（build_rows 的输出保持干净）。
    """
    library_row = bool(row.get("geodata")) or bool(
        row.get("existing-type") or row.get("existing-type-id"))
    shadowed = dict(row)
    changed = False
    if library_row:
        for key in _TEMPLATE_SHADOW_COLUMNS.get(sheet, ()):
            if key not in row:
                shadowed[key] = None
                changed = True
    return shadowed if changed else row


def _write_workbook(template: Path, target: Path, rows: dict, warnings: list) -> None:
    """把 rows 写进模板副本；未出现在 rows 里的列/单元格保留模板原值。"""
    import openpyxl

    book = openpyxl.load_workbook(str(template))
    try:
        for name in _PURGED_SHEETS:
            if name in book.sheetnames:
                del book[name]
        for sheet in GENERATED_SHEETS:
            sheet_rows = rows.get(sheet) or []
            if not sheet_rows:
                continue
            if sheet not in book.sheetnames:
                ws = book.create_sheet(title=sheet)
                header = list(eb.SHEET_COLUMNS[sheet].keys())
                ws.append(header)
                for row in sheet_rows:
                    ws.append([_cell_value(row.get(column)) for column in header])
                _style_sheet(ws, sheet, header, header, sheet_rows, {})
                warnings.append("模板缺 sheet「{}」：已按 schema 新建表头".format(sheet))
                continue
            ws = book[sheet]
            originals = [cell.value for cell in ws[1]]
            header = [_norm(value) for value in originals]
            defaults: dict = {}
            # 综合页的模板第 2 行是**样例综合行**，不是本项目默认值：它带着速度网格
            # 55/0.5/0.2、Weibull 3/4、compute-iec 0、compute-curtailment TRUE、
            # 极风 42.5/50.5、altitude 50、parallel-core 3 等样例值。合并进生成行
            # 就是「样例值成为生产综合参数」——2026-12-04 内网重建 m1 后参数被写回
            # 速度 0.5/0.2/55、Weibull 3/0，综合再次失败。综合行的默认值 owner 是
            # 写者（clone=源行，seed=dbo.Parameters 默认键），不是模板样例行。
            if ws.max_row >= 2 and sheet != "synthesis":
                for key, value in zip(header, [cell.value for cell in ws[2]]):
                    if key:
                        defaults[key] = value
            # 行里出现、模板表头没有的 schema 列：追加到表尾（不丢值，也不产生表外列）
            for row in sheet_rows:
                for key in row:
                    if key not in header:
                        header.append(key)
                        originals.append(key)
            if ws.max_row >= 2:
                ws.delete_rows(2, ws.max_row - 1)
            for index, value in enumerate(originals, start=1):
                ws.cell(row=1, column=index, value=value)
            effective_rows = [_shadow_template_defaults(sheet, row)
                              for row in sheet_rows]
            for offset, row in enumerate(effective_rows, start=2):
                merged = dict(defaults)
                merged.update(row)
                for index, key in enumerate(header, start=1):
                    ws.cell(row=offset, column=index, value=_cell_value(merged.get(key)))
            # 排版在值写完、且必须发生在回读校验之前之外——它只加样式/批注/列宽，
            # 不碰单元格值，parse_workbook(values_only) 看不到任何差异。
            _style_sheet(ws, sheet, header, originals, effective_rows, defaults)
        # 图例写进文档属性（不能新建 sheet：未知 sheet 会被 parse_workbook 记警告，
        # build_workbook 把它当硬错误）。
        book.properties.description = _LEGEND
        book.properties.title = "MUP 全链工作簿（项目文件夹自动生成）"
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + ".tmp")
        book.save(str(temp))
        book.close()
    except Exception:
        book.close()
        # 只清临时文件：target 可能是用户已存在的旧工作簿，写失败不该连它一起删
        _discard(target.with_name(target.name + ".tmp"))
        raise
    os.replace(str(temp), str(target))


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def build_workbook(work_dir: str, out_xlsx: Path, *, template: Optional[Path] = None,
                   overrides: Optional[dict] = None) -> FillResult:
    """项目文件夹 → 全链工作簿。失败不留下半成品文件。

    overrides 支持：
      · site_name / synthesis_name —— Launcher 的「站点名 / 综合名覆盖」；
      · terrain_layers / roughness_layers —— 有序挂载计划（preview② 的新键；
        列表顺序=挂载顺序，local 层在前/库内补充层在后；优先于下面的旧键）；
      · terrain_selections / roughness_selections —— 资料库扫描/选择结果（旧键兼容）；
      · mapping_step —— 绘图步长（缺省从模板 mapping 行读）；角点跨度按它取整；
      · export_output_dir / export_server_result —— 自动生成的导出结果行：
        输出目录（缺省 <项目>/04-WT输出）与是否走服务器结果下载通道；
      · 其余键与 `build_rows` 的文档一致（CFD 细节 / 综合标准版式 / 极风），
        空值表示「不覆盖」，由生成器与写者按各自默认口径兜底。
    """
    result = FillResult()
    work = _text(work_dir)
    out_path = Path(out_xlsx)
    template_path = Path(template) if template else DEFAULT_TEMPLATE

    if not work or not os.path.isdir(work):
        result.errors.append("项目文件夹无效：{!r}".format(work))
        return result
    if not template_path.is_file():
        result.errors.append("模板工作簿不存在：{}".format(template_path))
        return result

    summary = wp.summarize_project_work_dir(work)
    if not summary:
        result.errors.append("无法解析项目文件夹（需含 03-WT输入 且文件名符合命名规则）：{}"
                             .format(work))
        return result
    points = wp.collect_points(work)

    # 模板的绘图步长要参与映射（角点跨度必须是它的整数倍），所以先读模板再建行；
    # 调用方显式给 mapping_step 时以调用方为准。
    merged_overrides = dict(overrides or {})
    if not merged_overrides.get("mapping_step"):
        merged_overrides["mapping_step"] = _template_mapping_step(template_path)

    rows, warnings, missing, errors = build_rows(summary, points, merged_overrides)
    result.rows = rows
    result.warnings = warnings
    result.missing = missing
    result.errors = errors
    if errors:
        return result
    # 输入文件本体在不在是「材料」问题：build_rows 只管映射（保持纯函数可单测），
    # 落盘前在这里统一核一次，报错信息带上真实路径（早于写盘，不留半成品）。
    # 已选资料库地形条目时，项目里的 .tif 不再参与，不能拿它的存在性拦链。
    terrain_layers_ov = _layer_list(merged_overrides, "terrain_layers")
    roughness_layers_ov = _layer_list(merged_overrides, "roughness_layers")
    # 有挂载计划时按层核对本地文件（库内条目只查库，不查文件）；
    # 完全没有新键时才走旧口径（selections/files/单份 summary tif）。
    if terrain_layers_ov:
        terrain_inputs = [layer["path"] for layer in terrain_layers_ov
                          if layer["kind"] == "local"]
    elif _selection_list(merged_overrides, "terrain_selections"):
        terrain_inputs = []
    else:
        terrain_inputs = _file_list(merged_overrides, "terrain_files") \
            or ([_text(summary.get("terrain_file"))]
                if _text(summary.get("terrain_file")) else [])
    for path in terrain_inputs:
        if not os.path.isfile(path):
            result.errors.append("地形文件不存在：{}".format(path))
    for layer in roughness_layers_ov:
        if layer["kind"] == "local" and not os.path.isfile(layer["path"]):
            result.errors.append("粗糙度文件不存在：{}".format(layer["path"]))
    # 机型曲线文件本体核存在：多 .wtg 时逐份核（同机型多版本/多密度）；引用库内机型
    # 时不导入 .wtg，也就不核它的存在性。
    library_mode = _text(merged_overrides.get("turbine_source")).lower() == "library"
    curve_paths = [] if library_mode else [
        _text(item.get("wtg")) for item in (summary.get("turbine_curves") or [])
        if _text(item.get("wtg"))]
    if not curve_paths and not library_mode:
        curve_path = _text(summary.get("turbine_curve"))
        if curve_path:
            curve_paths = [curve_path]
    for curve_path in curve_paths:
        if not os.path.isfile(curve_path):
            result.errors.append("机型功率曲线文件不存在：{}".format(curve_path))
    if result.errors:
        return result

    try:
        _write_workbook(template_path, out_path, rows, result.warnings)
    except Exception as exc:  # noqa: BLE001 - 写盘失败必须变成可读错误
        result.errors.append("写入工作簿失败：{}".format(exc))
        _discard(out_path)
        return result

    try:
        tables, parse_warnings, base_dirs = eb.parse_workbook(out_path)
        validate_errors, validate_warnings = eb.validate_tables(tables, base_dirs)
    except Exception as exc:  # noqa: BLE001 - 回读失败与写盘失败同等处理
        result.errors.append("回读校验失败：{}".format(exc))
        _discard(out_path)
        return result

    # schema 外列/未知 sheet 是「模板与 schema 分叉」的信号，不能只当告警
    schema_out = [text for text in parse_warnings if "未知列" in text or "未知 sheet" in text]
    result.errors.extend(schema_out)
    result.errors.extend(validate_errors)
    result.warnings.extend(text for text in parse_warnings if text not in schema_out)
    result.warnings.extend(validate_warnings)
    if result.errors:
        _discard(out_path)
        return result

    result.ok = True
    result.workbook_path = out_path
    return result


def _discard(path: Path) -> None:
    """删掉半成品（含临时文件）；删除失败不掩盖原始错误。"""
    for candidate in (path, path.with_name(path.name + ".tmp")):
        try:
            if candidate.exists():
                candidate.unlink()
        except OSError:
            pass
