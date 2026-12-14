# encoding: utf-8
"""原始输入 → 标准工作包（``03-WT输入`` / ``04-WT输出``）生成器。

设计目标（2026-12-09 用户口径）：
    现场只给一个「原始输入」目录（命名、格式都可能不规范），本模块负责扫描、
    解析、改名、补 ``CFT信息.txt``、生成按塔配置 XML、把功率曲线 xlsx 转成
    ``.wtg``，最后落成一个自动化总控台可直接选择的标准项目文件夹。

输入识别（只看内容/文件名，不要求固定目录）：
    · 坐标文件：文件名含 ``CFT`` / ``JWD`` / ``测风塔`` / ``机位点``；
      每行 ``名称 X Y [高度]``，X 的前导数字是 CGCS2000 3 度带号。
    · tim：文件名含 ``tim`` 或内容含 ``Date/Time`` + ``Latitude``；
      规范成三列 ``日期时间 / 风速 / 风向``，列序不对按表头/数值特征交换；
      风速/风向列名高度不一致时，按 CFT 轮毂高统一修正。
    · TI / TISD：文件名按 ``mup_weather_files.weather_file_kind`` 识别，内容原样。
    · 功率曲线：``.xlsx``；解析机型、额定功率、叶轮直径、风速、功率、推力、
      Cp 与空气密度，默认丢弃 2.5 m/s 行、切入 3.0、切出=最大风速。
    · 地形/粗糙度：有就复制，没有就留空目录（不凭空生成）。

输出：
    项目根/                     （用户口径：00-原始输入 与 03/04 同级）
        00-原始输入/            原始材料（只读）
        03-WT输入/
            测风塔及机位点坐标/  CFT信息.txt, CFT_CGCS2000 <带号>.txt, JWD_...
            测风数据/<塔>/       <塔>-<起>-<止>-<高度>m-{tim,TI,TISD}.txt
                                 <塔>配置信息.xml
            功率曲线/            <机型>CS_AT-Cp<最大Cp>.wtg
                                 实际密度另出 <机型>CS_AT-Cp<最大Cp>_<密度>.wtg
            地形图/ 粗糙度/       用户预置资料保留
        04-WT输出/

安全：
    · 目标非空时按「合并」处理：只替换三个生成目录（旧目录备份到
      ``_生成备份_<时间戳>``），地形图/粗糙度只覆盖同名文件，04-WT输出不动；
    · 先在临时目录生成，全部成功才落盘，失败不留半成品；
    · 生成后用 ``mup_turbine_import.parse_wtg`` 回读 wtg，并回读 CFT信息/配置 XML。

本模块是纯服务层（无 Tk、无数据库），CLI 与 Launcher 共用。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

try:
    import mup_text_decode as mtd
except Exception:  # noqa: BLE001 —— 单测/独立 CLI 缺依赖时退回本地解码
    mtd = None

import mup_weather_files as weather_files
import wt_mast_config_xml
import wt_txt2wtg_tool


INPUT_ROOT_NAME = "03-WT输入"
OUTPUT_ROOT_NAME = "04-WT输出"
RAW_INPUT_DIR_NAME = "00-原始输入"
COORD_DIR_NAME = "测风塔及机位点坐标"
MASTDATA_DIR_NAME = "测风数据"
CURVE_DIR_NAME = "功率曲线"
TERRAIN_DIR_NAME = "地形图"
ROUGHNESS_DIR_NAME = "粗糙度"
CFT_INFO_NAME = "CFT信息.txt"

# 自动化测试机型与内网既有 WT10000D230 区分用（用户口径：CS=测试，AT=Automation）。
DEFAULT_VARIANT = "CS"
DEFAULT_CURVE_TAG = "AT"
DEFAULT_MANUFACTURER = "CRRC"
DEFAULT_CUT_IN = 3.0
DEFAULT_STANDARD_DENSITY = 1.225

_FIELD_SEP_RE = re.compile(r"[\s,，;；]+")
_MAST_TOKEN_RE = re.compile(
    r"^(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
# 平台原始气象文件名前缀可能是纯数字测风塔编号（如 010410）或带 #（如 1#），
# 不能要求必须含 ASCII 字母；仍排除日期（20251201）、小数/表头/纯高度值。
_PLATFORM_MAST_TOKEN_RE = re.compile(r"^[A-Za-z0-9#][A-Za-z0-9#_-]{0,31}$")
_DATE_LIKE_TOKEN_RE = re.compile(r"^(?:19|20)\d{6}$")


def _is_mast_token(token):
    """是否为合法测风塔编号 token（兼容平台纯数字/带 # 前缀）。"""
    name = str(token or "").strip()
    if not name:
        return False
    if _DATE_LIKE_TOKEN_RE.match(name):
        return False
    if re.fullmatch(r"\d+(?:\.\d+)?m?", name.lower()):
        # 纯数字短值/高度（140、180m）不作为塔号；平台 4–12 位纯数字编号除外。
        if not (name.isdigit() and 4 <= len(name) <= 12):
            return False
    if _MAST_TOKEN_RE.match(name):
        return True
    if not _PLATFORM_MAST_TOKEN_RE.match(name):
        return False
    return bool(re.search(r"[A-Za-z0-9]", name))
_TIM_LAT_RE = re.compile(
    r"^\s*Latitude\s*=\s*([NS])\s*([+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_TIM_LON_RE = re.compile(
    r"^\s*Longitude\s*=\s*([EW])\s*([+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_TIM_ELEV_RE = re.compile(
    r"^\s*Elevation\s*=\s*([+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_TIM_HEIGHT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:m|米)(?![A-Za-z])", re.IGNORECASE)
# tim 列名里的高度记号（`140 m` / `140.00m`）；`m/s` 不算高度。
_TIM_HEADER_HEIGHT_RE = re.compile(
    r"(\d+(?:\.\d+)?)(\s*)m(?![A-Za-z/])", re.IGNORECASE)
_TIM_SPEED_RE = re.compile(
    r"(m/s|anem|speed|风速|(?<![A-Za-z])ws(?![A-Za-z]))", re.IGNORECASE)
_TIM_DIR_RE = re.compile(
    r"(direction|wind.?dir|vane|风向|(?<![A-Za-z])wd(?![A-Za-z])|\[°\]|\[deg\])",
    re.IGNORECASE)
_TIM_NON_WIND_RE = re.compile(r"(temp|pres|hum|rh|°c|deg\s*c)", re.IGNORECASE)
_DT_FORMATS = (
    "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S",
    "%Y.%m.%d %H:%M", "%Y.%m.%d %H:%M:%S",
)
_MODEL_RE = re.compile(r"(WT\s*\d+\s*D\s*\d+)", re.IGNORECASE)
_SKIP_DIRS = {".git", "__pycache__", INPUT_ROOT_NAME, OUTPUT_ROOT_NAME,
              "03-输入", "04-输出"}


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class RawInventory:
    root: str
    cft_files: list = field(default_factory=list)
    jwd_files: list = field(default_factory=list)
    tim_files: list = field(default_factory=list)
    ti_files: list = field(default_factory=list)
    tisd_files: list = field(default_factory=list)
    power_curves: list = field(default_factory=list)
    terrain_files: list = field(default_factory=list)
    roughness_files: list = field(default_factory=list)
    ignored: list = field(default_factory=list)

    @property
    def has_any(self):
        return bool(self.cft_files or self.jwd_files or self.tim_files
                    or self.power_curves)


@dataclass
class CoordRow:
    name: str
    x: float
    y: float
    height: float | None = None
    source: str = ""


@dataclass
class TimData:
    path: str
    encoding: str
    metadata: dict
    header_cells: list
    speed_index: int
    direction_index: int
    rows: list
    height: float | None
    first_dt: datetime
    last_dt: datetime


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _read_text(path):
    if mtd is not None:
        try:
            text, encoding, _warning = mtd.read_text_auto(path)
            return text, encoding
        except Exception:  # noqa: BLE001 —— 退回本地探测
            pass
    last = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin-1"):
        try:
            with open(path, "r", encoding=encoding) as handle:
                return handle.read(), encoding
        except (UnicodeDecodeError, UnicodeError) as exc:
            last = exc
    with open(path, "rb") as handle:
        return handle.read().decode("utf-8", errors="replace"), "utf-8(replace)"


def _write_text(path, text, encoding="utf-8", newline=""):
    """写文本；默认 ``newline=""``，调用方自行决定 ``\\r\\n`` / ``\\n``。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding=encoding, newline=newline) as handle:
        handle.write(text)


def _write_bytes(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)


def _fmt_num(value, digits=None):
    if value is None:
        return ""
    number = float(value)
    if digits is None:
        text = "{:.6f}".format(number).rstrip("0").rstrip(".")
        return text or "0"
    return ("{:.%df}" % digits).format(number)


def _safe_name(text):
    cleaned = "".join(ch for ch in str(text or "")
                      if ch.isalnum() or ch in ("-", "_", "#", "（", "）", "(", ")"))
    return cleaned or "未命名"


def _majority_value(values):
    """返回出现次数最多的数值（并列时取最先出现的）；无数值返回 None。"""
    counts = {}
    order = []
    for value in values or []:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number <= 0:
            continue
        key = round(number, 3)
        if key not in counts:
            counts[key] = 0
            order.append(key)
        counts[key] += 1
    if not order:
        return None
    # 次数优先；次数相同取先出现的（-index 越大越优先）。
    return max(order, key=lambda key: (counts[key], -order.index(key)))


def _looks_like_header(parts):
    if not parts:
        return True
    try:
        float(parts[0])
        return False
    except (TypeError, ValueError):
        return True


# ---------------------------------------------------------------------------
# 原始输入扫描
# ---------------------------------------------------------------------------
def _is_cft_name(name):
    low = str(name or "").lower()
    return ("cft" in low or "测风塔" in low or "mast" in low)


def _is_jwd_name(name):
    low = str(name or "").lower()
    return ("jwd" in low or "机位" in low or "turbine" in low)


def _is_cft_info_name(name):
    low = str(name or "").lower()
    return any(key in low for key in ("cft信息", "cft_info", "cftinfo"))


def _sniff_tim(path):
    try:
        text, _encoding = _read_text_prefix(path, 65536)
    except OSError:
        return False
    low = text.lower()
    return "date/time" in low and ("latitude" in low or "longitude" in low)


def _read_text_prefix(path, max_bytes):
    if mtd is not None:
        try:
            text, encoding, _warning = mtd.read_text_auto(path, max_bytes=max_bytes)
            return text, encoding
        except Exception:  # noqa: BLE001
            pass
    with open(path, "rb") as handle:
        raw = handle.read(max_bytes)
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin-1"):
        try:
            return raw.decode(encoding), encoding
        except (UnicodeDecodeError, UnicodeError):
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8(replace)"


def scan_raw_input(root):
    """递归扫描原始输入目录，按内容/文件名分类。只读，不写任何文件。"""
    root = str(root or "").strip().strip('"')
    inventory = RawInventory(root=root)
    if not root or not os.path.isdir(root):
        return inventory
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames
            if name not in _SKIP_DIRS and not name.startswith("."))
        for filename in sorted(filenames):
            if filename.startswith("~$"):
                inventory.ignored.append(os.path.join(dirpath, filename))
                continue
            path = os.path.join(dirpath, filename)
            low = filename.lower()
            suffix = os.path.splitext(low)[1]
            if suffix in (".xlsx", ".xlsm", ".xls"):
                if _looks_like_power_curve_xlsx(path):
                    inventory.power_curves.append(path)
                    continue
                coord_kind = _coordinate_xlsx_kind(path, filename)
                if coord_kind == "cft":
                    inventory.cft_files.append(path)
                    continue
                if coord_kind == "jwd":
                    inventory.jwd_files.append(path)
                    continue
                inventory.ignored.append(path)
                continue
            if suffix in (".tif", ".tiff", ".asc"):
                if _is_roughness_name(filename):
                    inventory.roughness_files.append(path)
                else:
                    inventory.terrain_files.append(path)
                continue
            if suffix == ".xml":
                # 原始配置 XML 由生成器按 tim 重新生成，不直接沿用。
                inventory.ignored.append(path)
                continue
            # 平台输入合同允许测风塔文件直接用 .tim / .ti / .tis / .tid 后缀；
            # .tim/.tid 只有表头能识别成 TIM 时才进主时序，否则按 TI 处理。
            if suffix == ".tim":
                inventory.tim_files.append(path)
                continue
            if suffix == ".tid":
                if _sniff_tim(path):
                    inventory.tim_files.append(path)
                else:
                    inventory.ti_files.append(path)
                continue
            if suffix == ".ti":
                inventory.ti_files.append(path)
                continue
            if suffix == ".tis":
                inventory.tisd_files.append(path)
                continue
            if suffix != ".txt":
                inventory.ignored.append(path)
                continue
            kind = weather_files.weather_file_kind(filename)
            if kind == "mast-txt":
                inventory.tim_files.append(path)
                continue
            if kind == "ti":
                inventory.ti_files.append(path)
                continue
            if kind == "tisd":
                inventory.tisd_files.append(path)
                continue
            if kind == "ambiguous":
                inventory.ti_files.append(path)
                inventory.tisd_files.append(path)
                continue
            if _is_cft_info_name(filename):
                inventory.ignored.append(path)
                continue
            if _is_cft_name(filename):
                inventory.cft_files.append(path)
                continue
            if _is_jwd_name(filename):
                inventory.jwd_files.append(path)
                continue
            if _sniff_tim(path):
                inventory.tim_files.append(path)
                continue
            inventory.ignored.append(path)
    return inventory


def _is_roughness_name(name):
    low = str(name or "").lower()
    return any(key in low for key in ("粗糙度", "roughness", "rough"))


def _looks_like_power_curve_xlsx(path):
    """xlsx 是否是功率曲线表（避免把项目里无关的 Excel 当曲线）。

    先看文件名（用户命名含「功率曲线」），文件名没有记号时再读前 12 行找
    「功率」+「风速/风叶直径/推力」。只读首表，开销可控。
    """
    low = os.path.basename(str(path or "")).lower()
    if any(key in low for key in ("功率", "power", "curve")):
        return True
    if re.search(r"wt\d+d\d+", low):
        return True
    try:
        import openpyxl
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = workbook.worksheets[0]
            for row in sheet.iter_rows(min_row=1, max_row=12, values_only=True):
                text = " ".join(str(value) for value in row if value is not None)
                if "功率" in text and ("风速" in text or "风叶直径" in text
                                       or "叶轮直径" in text or "推力" in text):
                    return True
        finally:
            workbook.close()
    except Exception:  # noqa: BLE001 —— 读不了就不是功率曲线
        return False
    return False


def looks_like_raw_input(root):
    """目录是否像「原始输入」（而不是已经标准化的项目文件夹）。

    判定要足够保守，避免把普通文件夹误当原始输入：至少要有坐标文件、
    tim 或功率曲线 xlsx 中的一类，且本身不是 ``03-WT输入`` 项目根。
    """
    root = str(root or "").strip().strip('"')
    if not root or not os.path.isdir(root):
        return False
    if os.path.basename(root.rstrip("\\/")) in (
            INPUT_ROOT_NAME, OUTPUT_ROOT_NAME, "03-输入", "04-输出"):
        return False
    if os.path.isdir(os.path.join(root, INPUT_ROOT_NAME)):
        return False
    inventory = scan_raw_input(root)
    return bool(inventory.cft_files or inventory.jwd_files
                or inventory.tim_files or inventory.power_curves)


def find_raw_input_dir(root):
    """选中目录里的原始输入：优先同级 ``00-原始输入``，其次目录本身。

    用户口径（2026-12-09）：``00-原始输入`` 与 ``03-WT输入`` / ``04-WT输出``
    放在同一级项目目录下；生成结果写回同一级的 ``03-WT输入``，保留用户预置的
    地形图/粗糙度等目录。
    """
    root = str(root or "").strip().strip('"')
    if not root or not os.path.isdir(root):
        return ""
    candidate = os.path.join(root, RAW_INPUT_DIR_NAME)
    if os.path.isdir(candidate) and looks_like_raw_input(candidate):
        return candidate
    if looks_like_raw_input(root):
        return root
    return ""


def resolve_project_target(path):
    """选中目录 → ``{raw_input, project_root, mode}``；不是原始输入返回 ``{}``。

    · 选中项目目录（含 ``00-原始输入``）→ 生成到该目录的 ``03-WT输入``；
    · 选中 ``00-原始输入`` 本身 → 生成到它的父目录；
    · 选中普通原始输入目录 → 父目录已有 03/04 就写回父目录，否则仍生成
      同级 ``自动化工作包``（兼容旧用法）。
    """
    path = str(path or "").strip().strip('"')
    raw_dir = find_raw_input_dir(path)
    if not raw_dir:
        return {}
    raw_abs = os.path.abspath(raw_dir)
    parent = os.path.dirname(raw_abs)
    if os.path.basename(raw_abs) == RAW_INPUT_DIR_NAME:
        return {"raw_input": raw_abs, "project_root": parent, "mode": "merge"}
    if (os.path.isdir(os.path.join(parent, INPUT_ROOT_NAME))
            or os.path.isdir(os.path.join(parent, OUTPUT_ROOT_NAME))):
        return {"raw_input": raw_abs, "project_root": parent, "mode": "merge"}
    return {"raw_input": raw_abs,
            "project_root": os.path.join(parent, "自动化工作包"),
            "mode": "create"}


# ---------------------------------------------------------------------------
# 坐标文件
# ---------------------------------------------------------------------------
def parse_coordinate_file(path):
    """解析坐标文件；返回 CoordRow 列表（只保留合理 UTM）。

    兼容纯文本 ``名称 X Y [高度]``（平台 txt 原始输入）与 xlsx 坐标表
    （平台 51 机位点.xlsx / 55 测风塔坐标.xlsx）。xlsx 支持 X/Y 投影坐标或
    经度/纬度列（按 CGCS2000 3 度带反算成带号前缀的东坐标）。
    """
    suffix = os.path.splitext(str(path or "").lower())[1]
    if suffix in (".xlsx", ".xlsm"):
        return parse_coordinate_xlsx(path)
    if suffix == ".xls":
        return []
    text, _encoding = _read_text(path)
    rows = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part for part in _FIELD_SEP_RE.split(line) if part]
        if len(parts) < 3:
            continue
        name = parts[0]
        if not _is_mast_token(name):
            continue
        try:
            x = float(parts[1])
            y = float(parts[2])
        except ValueError:
            continue
        if x < 100000.0 or y < 1000000.0:
            continue
        height = None
        if len(parts) >= 4:
            try:
                height = float(parts[3])
            except ValueError:
                height = None
        rows.append(CoordRow(name=name, x=x, y=y, height=height, source=path))
    return rows


def _utm_from_lonlat(lon, lat):
    """经纬度 → (带号前缀东坐标, 北坐标)，CGCS2000 3 度带高斯投影。

    与 ``_approx_lonlat_from_utm`` 互逆（米级），供 xlsx 只给经纬度列的
    平台坐标表使用；带号取 round(lon/3) 对应的 3 度带。
    """
    lon_value = float(lon)
    lat_value = float(lat)
    zone = int(round(lon_value / 3.0))
    if zone < 1:
        zone += 60
    elif zone > 60:
        zone -= 60
    lon0 = math.radians(zone * 3.0)
    lat_r = math.radians(lat_value)
    lon_r = math.radians(lon_value)
    a = 6378137.0
    f = 1.0 / 298.257222101
    e2 = 2.0 * f - f * f
    ep2 = e2 / (1.0 - e2)
    k0 = 1.0
    sin_phi = math.sin(lat_r)
    cos_phi = math.cos(lat_r)
    tan_phi = math.tan(lat_r)
    n1 = a / math.sqrt(1.0 - e2 * sin_phi ** 2)
    t1 = tan_phi ** 2
    c1 = ep2 * cos_phi ** 2
    a_term = cos_phi * (lon_r - lon0)
    m = a * (
        (1.0 - e2 / 4.0 - 3.0 * e2 ** 2 / 64.0 - 5.0 * e2 ** 3 / 256.0)
        * lat_r
        - (3.0 * e2 / 8.0 + 3.0 * e2 ** 2 / 32.0 + 45.0 * e2 ** 3 / 1024.0)
        * math.sin(2.0 * lat_r)
        + (15.0 * e2 ** 2 / 256.0 + 45.0 * e2 ** 3 / 1024.0)
        * math.sin(4.0 * lat_r)
        - (35.0 * e2 ** 3 / 3072.0) * math.sin(6.0 * lat_r))
    east = k0 * n1 * (
        a_term
        + (1.0 - t1 + c1) * a_term ** 3 / 6.0
        + (5.0 - 18.0 * t1 + t1 ** 2 + 72.0 * c1 - 58.0 * ep2)
        * a_term ** 5 / 120.0)
    north = k0 * (
        m + n1 * tan_phi * (
            a_term ** 2 / 2.0
            + (5.0 - t1 + 9.0 * c1 + 4.0 * c1 ** 2) * a_term ** 4 / 24.0
            + (61.0 - 58.0 * t1 + t1 ** 2 + 600.0 * c1 - 330.0 * ep2)
            * a_term ** 6 / 720.0))
    return zone * 1_000_000.0 + 500000.0 + east, north


def _coord_header_key(value):
    text = unicodedata.normalize("NFKC", _cell_text(value)).lower()
    return re.sub(r"[\s()（）\[\]【】:：/\\_\-]+", "", text)


def _coord_header_index(row):
    """识别一行是否为坐标表表头；返回列映射 dict 或 None。"""
    keys = [_coord_header_key(value) for value in (row or [])]
    mapping = {"name": -1, "x": -1, "y": -1, "lon": -1, "lat": -1,
               "height": -1}
    for index, key in enumerate(keys):
        if not key:
            continue
        if mapping["name"] < 0 and (
                key in ("名称", "名字", "编号", "塔号", "机位号", "机位编号",
                        "测风塔", "测风塔名称", "测风塔编号", "机位名称",
                        "机位点", "机位点名称", "name", "id", "label",
                        "tower", "turbine", "塔名")
                or "名称" in key or "编号" in key or key.endswith("name")):
            mapping["name"] = index
            continue
        if mapping["x"] < 0 and (
                key in ("x", "x坐标", "坐标x", "东坐标", "横坐标", "easting",
                        "utmx", "gaussx")
                or "东坐标" in key or "x坐标" in key):
            mapping["x"] = index
            continue
        if mapping["y"] < 0 and (
                key in ("y", "y坐标", "坐标y", "北坐标", "纵坐标", "northing",
                        "utmy", "gaussy")
                or "北坐标" in key or "y坐标" in key):
            mapping["y"] = index
            continue
        if mapping["lon"] < 0 and (
                key in ("经度", "lon", "lng", "longitude")
                or "经度" in key):
            mapping["lon"] = index
            continue
        if mapping["lat"] < 0 and (
                key in ("纬度", "lat", "latitude") or "纬度" in key):
            mapping["lat"] = index
            continue
        if mapping["height"] < 0 and not any(
                token in key for token in ("海拔", "高程", "elev", "altitude",
                                           "地面", "坐标")):
            if (key in ("高度", "轮毂高度", "轮毂高", "塔高", "hubheight",
                        "hub", "height", "高度m", "轮毂高度m")
                    or "轮毂高度" in key or "轮毂高" in key):
                mapping["height"] = index
                continue
    has_xy = mapping["x"] >= 0 and mapping["y"] >= 0
    has_lonlat = mapping["lon"] >= 0 and mapping["lat"] >= 0
    if not (has_xy or has_lonlat):
        return None
    if mapping["name"] < 0:
        used = {value for value in mapping.values() if value >= 0}
        for index in range(len(keys)):
            if index not in used:
                mapping["name"] = index
                break
    if mapping["name"] < 0:
        return None
    return mapping


def _read_coordinate_xlsx(path):
    """读取 xlsx 坐标表；返回 (CoordRow 列表, 表头文本)。"""
    try:
        import openpyxl
    except Exception as exc:  # noqa: BLE001
        raise ValueError("需要 openpyxl 解析坐标 xlsx：{}".format(exc))
    rows_out = []
    header_texts = []
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook.worksheets:
            rows = []
            for index, row in enumerate(sheet.iter_rows(values_only=True)):
                if index >= 3000:
                    break
                rows.append(list(row or []))
            header_index = -1
            mapping = None
            for index, row in enumerate(rows[:30]):
                candidate = _coord_header_index(row)
                if candidate:
                    header_index = index
                    mapping = candidate
                    header_texts.append(
                        " ".join(_cell_text(value) for value in row))
                    break
            if mapping is None:
                continue
            for row in rows[header_index + 1:]:
                if not row:
                    continue
                name_raw = row[mapping["name"]] if mapping["name"] < len(row) \
                    else None
                if isinstance(name_raw, float) and float(name_raw).is_integer():
                    name_raw = int(name_raw)
                name = _cell_text(name_raw)
                if not name or not _is_mast_token(name):
                    continue
                height = None
                if mapping["height"] >= 0 and mapping["height"] < len(row):
                    height = _to_float(row[mapping["height"]])
                    if height is not None and height <= 0:
                        height = None
                x = y = None
                if mapping["x"] >= 0 and mapping["y"] >= 0:
                    if mapping["x"] < len(row):
                        x = _to_float(row[mapping["x"]])
                    if mapping["y"] < len(row):
                        y = _to_float(row[mapping["y"]])
                lon = lat = None
                if mapping["lon"] >= 0 and mapping["lon"] < len(row):
                    lon = _to_float(row[mapping["lon"]])
                if mapping["lat"] >= 0 and mapping["lat"] < len(row):
                    lat = _to_float(row[mapping["lat"]])
                if (x is None or y is None) and lon is not None \
                        and lat is not None:
                    try:
                        x, y = _utm_from_lonlat(lon, lat)
                    except (TypeError, ValueError):
                        x = y = None
                if x is None or y is None:
                    continue
                # 经纬度 + X/Y 同时存在时，东坐标缺带号前缀则补带号。
                if x < 1_000_000.0 and x >= 100000.0 and lon is not None:
                    zone = int(round(float(lon) / 3.0))
                    if zone < 1:
                        zone += 60
                    elif zone > 60:
                        zone -= 60
                    x = zone * 1_000_000.0 + x
                if x < 100000.0 or y < 1000000.0:
                    continue
                rows_out.append(CoordRow(
                    name=name, x=float(x), y=float(y), height=height,
                    source=str(path)))
    finally:
        workbook.close()
    return rows_out, " ".join(header_texts)


def parse_coordinate_xlsx(path):
    """解析平台 xlsx 坐标表（机位点.xlsx / 测风塔坐标.xlsx）。"""
    rows, _headers = _read_coordinate_xlsx(path)
    return rows


def _coordinate_xlsx_kind(path, filename=""):
    """xlsx 是否坐标表：返回 'cft' / 'jwd' / None；读不出表头则不误判。"""
    try:
        rows, header_text = _read_coordinate_xlsx(path)
    except Exception:  # noqa: BLE001 —— 损坏/非 xlsx 一律忽略
        return None
    if not rows:
        return None
    low = str(filename or os.path.basename(str(path or ""))).lower()
    if _is_cft_info_name(low):
        return None
    if _is_jwd_name(low):
        return "jwd"
    if _is_cft_name(low):
        return "cft"
    if "机位" in header_text or "turbine" in header_text.lower():
        return "jwd"
    if "测风塔" in header_text or "mast" in header_text.lower():
        return "cft"
    return None


def zone_from_easting(x):
    """从含带号的 UTM 东坐标取 3 度带号：40392117.321 → 40。"""
    value = float(x)
    if value < 1000000.0:
        raise ValueError("UTM 东坐标缺少带号前缀：{}".format(x))
    zone = int(value // 1000000.0)
    if not 1 <= zone <= 60:
        raise ValueError("UTM 带号超出范围：{}（{}）".format(zone, x))
    return zone


def projection_label(zone):
    return "CGCS2000 {}".format(int(zone))


def _approx_lonlat_from_utm(x, y, zone):
    """CGCS2000 3 度带高斯投影 → 经纬度（仅用于一致性告警，不做坐标换算）。

    用 Snyder 反算公式（CGCS2000 椭球，3 度带比例因子 1.0）。精度米级，
    足够判断「tim 表头经纬度是不是本塔」；不引入 pyproj 依赖，也不把结果
    写进任何输出文件。
    """
    easting = float(x) - int(zone) * 1_000_000.0
    northing = float(y)
    a = 6378137.0
    f = 1.0 / 298.257222101
    e2 = 2.0 * f - f * f
    ep2 = e2 / (1.0 - e2)
    k0 = 1.0
    e1 = (1.0 - math.sqrt(1.0 - e2)) / (1.0 + math.sqrt(1.0 - e2))
    m = northing / k0
    mu = m / (a * (1.0 - e2 / 4.0 - 3.0 * e2 ** 2 / 64.0
                   - 5.0 * e2 ** 3 / 256.0))
    phi1 = (mu
            + (3.0 * e1 / 2.0 - 27.0 * e1 ** 3 / 32.0) * math.sin(2.0 * mu)
            + (21.0 * e1 ** 2 / 16.0 - 55.0 * e1 ** 4 / 32.0) * math.sin(4.0 * mu)
            + (151.0 * e1 ** 3 / 96.0) * math.sin(6.0 * mu)
            + (1097.0 * e1 ** 4 / 512.0) * math.sin(8.0 * mu))
    sin_phi = math.sin(phi1)
    cos_phi = math.cos(phi1)
    tan_phi = math.tan(phi1)
    n1 = a / math.sqrt(1.0 - e2 * sin_phi ** 2)
    t1 = tan_phi ** 2
    c1 = ep2 * cos_phi ** 2
    r1 = a * (1.0 - e2) / (1.0 - e2 * sin_phi ** 2) ** 1.5
    d = (easting - 500000.0) / (n1 * k0)
    lat = phi1 - (n1 * tan_phi / r1) * (
        d ** 2 / 2.0
        - (5.0 + 3.0 * t1 + 10.0 * c1 - 4.0 * c1 ** 2 - 9.0 * ep2) * d ** 4 / 24.0
        + (61.0 + 90.0 * t1 + 298.0 * c1 + 45.0 * t1 ** 2
           - 252.0 * ep2 - 3.0 * c1 ** 2) * d ** 6 / 720.0)
    lon = (int(zone) * 3.0 * math.pi / 180.0) + (
        d - (1.0 + 2.0 * t1 + c1) * d ** 3 / 6.0
        + (5.0 - 2.0 * c1 + 28.0 * t1 - 3.0 * c1 ** 2 + 8.0 * ep2
           + 24.0 * t1 ** 2) * d ** 5 / 120.0) / cos_phi
    return math.degrees(lon), math.degrees(lat)


# ---------------------------------------------------------------------------
# tim 解析与规范化
# ---------------------------------------------------------------------------
def _parse_dt(text):
    text = str(text or "").strip()
    for fmt in _DT_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _split_tim_line(line, separator=None):
    if separator == "\t" or (separator is None and "\t" in line):
        return [cell.strip() for cell in line.split("\t")]
    if separator == "," or (separator is None and "," in line):
        return [cell.strip() for cell in line.split(",")]
    if separator == ";" or (separator is None and ";" in line):
        return [cell.strip() for cell in line.split(";")]
    return [cell for cell in re.split(r"\s{2,}|\s+", line.strip()) if cell != ""]


def _find_header_index(lines):
    for index, line in enumerate(lines):
        low = line.lower()
        if "date/time" in low or ("date" in low and "time" in low):
            if "\t" in line or "," in line or ";" in line or len(line.split()) >= 3:
                return index
    return -1


def _detect_wind_columns(header_cells, data_lines):
    speed = direction = -1
    for index, cell in enumerate(header_cells):
        if index == 0 or _TIM_NON_WIND_RE.search(cell or ""):
            continue
        if speed < 0 and _TIM_SPEED_RE.search(cell or ""):
            speed = index
            continue
        if direction < 0 and _TIM_DIR_RE.search(cell or ""):
            direction = index
            continue
    if speed >= 0 and direction >= 0 and speed != direction:
        return speed, direction
    # 表头不可用：按列位置 + 数值特征判断（风向大量 > 50，风速很少 > 50）。
    if len(header_cells) < 3:
        raise ValueError("tim 表头不足三列，无法识别风速/风向")
    left, right = 1, 2
    left_high = right_high = 0
    sampled = 0
    for line in data_lines[:200]:
        cells = _split_tim_line(line)
        if len(cells) < 3:
            continue
        try:
            left_value = float(cells[left])
            right_value = float(cells[right])
        except (TypeError, ValueError):
            continue
        sampled += 1
        left_high += 1 if left_value > 50 else 0
        right_high += 1 if right_value > 50 else 0
    if sampled and left_high > sampled * 0.6 and right_high < sampled * 0.4:
        return right, left
    return left, right


def parse_tim_file(path):
    """读取一个 tim 文件，返回 TimData（不做任何写盘）。"""
    text, encoding = _read_text(path)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    header_index = _find_header_index(lines)
    if header_index < 0:
        raise ValueError("tim 找不到 Date/Time 表头：{}".format(path))
    header_line = lines[header_index]
    header_cells = _split_tim_line(header_line)
    data_lines = [line for line in lines[header_index + 1:] if line.strip()]
    speed_index, direction_index = _detect_wind_columns(header_cells, data_lines)

    metadata = {}
    for line in lines[:header_index]:
        stripped = line.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if low.startswith("created"):
            metadata["created"] = stripped
        elif _TIM_LAT_RE.match(stripped):
            match = _TIM_LAT_RE.match(stripped)
            metadata["latitude"] = float(match.group(2)) * (1 if match.group(1).upper() == "N" else -1)
            metadata["latitude_raw"] = stripped
        elif _TIM_LON_RE.match(stripped):
            match = _TIM_LON_RE.match(stripped)
            metadata["longitude"] = float(match.group(2)) * (1 if match.group(1).upper() == "E" else -1)
            metadata["longitude_raw"] = stripped
        elif _TIM_ELEV_RE.match(stripped):
            metadata["elevation"] = float(_TIM_ELEV_RE.match(stripped).group(1))
            metadata["elevation_raw"] = stripped
        elif low.startswith("calm threshold"):
            metadata["calm"] = stripped
        elif low.startswith("included flags"):
            metadata["included"] = stripped
        elif low.startswith("excluded flags"):
            metadata["excluded"] = stripped
        elif low.startswith("time stamps indicate"):
            metadata["note"] = stripped

    rows = []
    for line in data_lines:
        cells = _split_tim_line(line)
        if len(cells) <= max(speed_index, direction_index):
            continue
        stamp = _parse_dt(cells[0])
        if stamp is None:
            continue
        try:
            float(cells[speed_index])
            float(cells[direction_index])
        except (TypeError, ValueError):
            continue
        rows.append((stamp, cells[speed_index].strip(), cells[direction_index].strip()))
    if not rows:
        raise ValueError("tim 没有可用数据行：{}".format(path))

    height = None
    for cell in header_cells:
        match = _TIM_HEIGHT_RE.search(cell or "")
        if match and _TIM_SPEED_RE.search(cell or ""):
            height = float(match.group(1))
            break
    if height is None:
        match = _TIM_HEIGHT_RE.search(os.path.basename(path))
        if match:
            height = float(match.group(1))

    return TimData(
        path=path, encoding=encoding, metadata=metadata,
        header_cells=header_cells, speed_index=speed_index,
        direction_index=direction_index, rows=rows, height=height,
        first_dt=rows[0][0], last_dt=rows[-1][0])


def _rewrite_header_height(header, hub_height):
    """把 tim 列名里的高度记号改成 CFT 给的轮毂高度（保留原小数位风格）。

    现场导出常见「风速 140 m、风向 138 m」甚至与 CFT 轮毂高 180 m 不一致；
    用户口径：以 CFT 的轮毂高度为准修正，避免配置 XML 的列高与塔高打架。
    """
    text = str(header or "")
    hub = _majority_value([hub_height])
    if hub is None:
        return text

    def _replace(match):
        original = match.group(1)
        decimals = len(original.split(".")[1]) if "." in original else 0
        if decimals:
            new_text = ("{:.%df}" % decimals).format(hub)
        else:
            new_text = "{:g}".format(hub)
        return new_text + (match.group(2) or "") + "m"

    return _TIM_HEADER_HEIGHT_RE.sub(_replace, text, count=1)


def _header_height(header):
    match = _TIM_HEIGHT_RE.search(str(header or ""))
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def normalize_tim_text(tim_data, hub_height=None):
    """按标准 13 行表头 + 三列数据（时间/风速/风向）输出 tim 文本。

    ``hub_height`` 非空时，把风速/风向列名里的高度记号统一改成该轮毂高
    （用户口径：tim 表头风速/风向高度不一致时以 CFT 轮毂高为准）。
    """
    meta = tim_data.metadata
    lat = meta.get("latitude")
    lon = meta.get("longitude")
    elev = meta.get("elevation")
    created = meta.get("created") or "Created {} by WT input package builder".format(
        datetime.now().strftime("%Y/%m/%d %H:%M"))
    lat_line = "Latitude = {} {}".format(
        "N" if (lat is None or lat >= 0) else "S", _fmt_num(abs(lat) if lat is not None else 0.0, 6))
    lon_line = "Longitude = {} {}".format(
        "E" if (lon is None or lon >= 0) else "W", _fmt_num(abs(lon) if lon is not None else 0.0, 6))
    elev_line = "Elevation = {} m".format(_fmt_num(elev if elev is not None else 0.0))
    speed_header = tim_data.header_cells[tim_data.speed_index].strip() or "Speed [m/s]"
    direction_header = tim_data.header_cells[tim_data.direction_index].strip() or "Direction [°]"
    if hub_height is not None:
        speed_header = _rewrite_header_height(speed_header, hub_height)
        direction_header = _rewrite_header_height(direction_header, hub_height)
    excluded = meta.get("excluded")
    if excluded is None:
        excluded = "Excluded flags: "
    elif excluded.rstrip() == "Excluded flags:":
        excluded = "Excluded flags: "
    lines = [
        created,
        "",
        lat_line,
        lon_line,
        elev_line,
        meta.get("calm") or "Calm threshold = 0 m/s",
        "",
        meta.get("included") or "Included flags: <Unflagged data>",
        excluded,
        "",
        meta.get("note") or "Time stamps indicate the beginning of the time step.",
        "",
        "Date/Time\t{}\t{}\t".format(speed_header, direction_header),
    ]
    for stamp, speed, direction in tim_data.rows:
        lines.append("{}\t{}\t{}".format(
            stamp.strftime("%Y/%m/%d %H:%M"), speed, direction))
    return "\r\n".join(lines) + "\r\n"


def tim_output_names(tim_data, mast_name, hub_height=None):
    """按用户口径生成 ``<塔>-<起>-<止>-<高度>m`` 前缀。

    起止日期取 tim 数据首末时间戳（止 = 末条 + 1 天，与现场既有命名一致）；
    高度优先取 CFT 轮毂高，缺失才退回 tim 表头测量高度。
    """
    start = tim_data.first_dt.strftime("%Y%m%d")
    end = (tim_data.last_dt + timedelta(days=1)).strftime("%Y%m%d")
    height = hub_height if hub_height is not None else tim_data.height
    height_text = "{:g}m".format(float(height)) if height is not None else ""
    parts = [mast_name, start, end]
    if height_text:
        parts.append(height_text)
    return "-".join(parts)


# ---------------------------------------------------------------------------
# 功率曲线 xlsx
# ---------------------------------------------------------------------------
def _cell_text(value):
    if value is None:
        return ""
    return str(value).strip()


def _to_float(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _find_number_after(rows, label, max_rows=30, max_cols=20, exact=False):
    """在前若干行里找「标签单元格右侧，或同列下方」最近的一个数字。

    示例 xlsx 的版式是标签在上、数值在下（A1=功率 / A2=10000，
    E1=当前空气密度 / E2=1.215），所以必须同时看右侧和同列下方。
    ``exact=True`` 用于「功率」这种会与「功率曲线」混淆的短标签。
    """
    for row_index, row in enumerate(rows[:max_rows]):
        cells = [_cell_text(value) for value in (row or [])[:max_cols]]
        for col_index, cell in enumerate(cells):
            if exact:
                if cell.strip() != label:
                    continue
            elif label not in cell:
                continue
            for candidate in cells[col_index + 1:]:
                number = _to_float(candidate)
                if number is not None:
                    return number
            for below in range(row_index + 1, min(len(rows), max_rows)):
                below_row = rows[below] or []
                if col_index < len(below_row):
                    number = _to_float(_cell_text(below_row[col_index]))
                    if number is not None:
                        return number
    return None


def _find_table(rows):
    for index, row in enumerate(rows[:40]):
        cells = [_cell_text(value) for value in (row or [])]
        joined = " ".join(cells)
        if "风速" in joined and ("推力" in joined or "CP" in joined.upper()):
            return index, cells
    return -1, []


def _column_index(cells, *keywords):
    for index, cell in enumerate(cells):
        upper = cell.upper()
        if any(keyword in cell or keyword in upper for keyword in keywords):
            return index
    return -1


def _group_columns(header_cells):
    """从表头识别标准/实际密度两组列。"""
    wind = _column_index(header_cells, "风速")
    density_label = -1
    for index, cell in enumerate(header_cells):
        if "当前空气密度" in cell or "实际空气密度" in cell:
            density_label = index
            break
    if wind < 0:
        raise ValueError("功率曲线表头找不到「风速」列")
    if density_label > wind:
        standard_cells = header_cells[:density_label]
        actual_cells = header_cells[density_label:]
    else:
        # 没有分组标签：按示例版式（B..E 标准，G..I 实际）兜底。
        standard_cells = header_cells
        actual_cells = []
    standard = {
        "power": _column_index(standard_cells, "特性曲线", "功率"),
        "thrust": _column_index(standard_cells, "推力系数", "推力"),
        "cp": _column_index(standard_cells, "CP曲线", "CP"),
    }
    actual = {}
    if actual_cells:
        offset = len(header_cells) - len(actual_cells)
        actual = {
            "power": offset + _column_index(actual_cells, "特性曲线", "功率"),
            "thrust": offset + _column_index(actual_cells, "推力系数", "推力"),
            "cp": offset + _column_index(actual_cells, "CP曲线", "CP"),
        }
    else:
        # 兜底：示例 xlsx 的固定列位。
        actual = {"power": 6, "thrust": 7, "cp": 8}
    return wind, standard, actual


def parse_power_curve_xlsx(path):
    """解析功率曲线 xlsx，返回标准密度/实际密度两套曲线与元数据。"""
    try:
        import openpyxl
    except Exception as exc:  # noqa: BLE001
        raise ValueError("需要 openpyxl 解析功率曲线 xlsx：{}".format(exc))
    workbook = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        for sheet in workbook.worksheets:
            rows = [list(row) for row in sheet.iter_rows(values_only=True)]
            header_index, header_cells = _find_table(rows)
            if header_index < 0:
                continue
            wind_col, standard_cols, actual_cols = _group_columns(header_cells)
            rated_power = _find_number_after(
                rows, "功率", max_rows=header_index, exact=True)
            rotor_diameter = _find_number_after(rows, "风叶直径", max_rows=header_index)
            if rotor_diameter is None:
                rotor_diameter = _find_number_after(rows, "叶轮直径", max_rows=header_index)
            actual_density = _find_number_after(rows, "当前空气密度", max_rows=header_index)
            standard_density = _find_number_after(rows, "标准的", max_rows=header_index)
            if standard_density is None:
                standard_density = DEFAULT_STANDARD_DENSITY
            standard_points, actual_points = [], []
            standard_cps, actual_cps = [], []
            for row in rows[header_index + 1:]:
                cells = [_cell_text(value) for value in (row or [])]
                if len(cells) <= wind_col:
                    continue
                wind = _to_float(cells[wind_col])
                if wind is None:
                    continue
                standard_power = _to_float(cells[standard_cols["power"]]) if standard_cols["power"] >= 0 and standard_cols["power"] < len(cells) else None
                standard_thrust = _to_float(cells[standard_cols["thrust"]]) if standard_cols["thrust"] >= 0 and standard_cols["thrust"] < len(cells) else None
                standard_cp = _to_float(cells[standard_cols["cp"]]) if standard_cols["cp"] >= 0 and standard_cols["cp"] < len(cells) else None
                if standard_power is not None and standard_thrust is not None:
                    standard_points.append((wind, standard_power, standard_thrust))
                    if standard_cp is not None:
                        standard_cps.append(standard_cp)
                actual_power = _to_float(cells[actual_cols["power"]]) if actual_cols.get("power", -1) >= 0 and actual_cols["power"] < len(cells) else None
                actual_thrust = _to_float(cells[actual_cols["thrust"]]) if actual_cols.get("thrust", -1) >= 0 and actual_cols["thrust"] < len(cells) else None
                actual_cp = _to_float(cells[actual_cols["cp"]]) if actual_cols.get("cp", -1) >= 0 and actual_cols["cp"] < len(cells) else None
                if actual_power is not None and actual_thrust is not None:
                    actual_points.append((wind, actual_power, actual_thrust))
                    if actual_cp is not None:
                        actual_cps.append(actual_cp)
            if not standard_points:
                continue
            base = os.path.splitext(os.path.basename(path))[0]
            match = _MODEL_RE.search(base)
            model = re.sub(r"\s+", "", match.group(1)) if match else ""
            if not model and rated_power and rotor_diameter:
                model = "WT{}D{}".format(int(rated_power), int(rotor_diameter))
            if not model:
                raise ValueError("功率曲线解析不出机型名：{}".format(path))
            if rated_power is None:
                match = re.search(r"WT(\d+)", model, re.IGNORECASE)
                rated_power = float(match.group(1)) if match else None
            if rotor_diameter is None:
                match = re.search(r"D(\d+)", model, re.IGNORECASE)
                rotor_diameter = float(match.group(1)) if match else None
            return {
                "path": path,
                "model": model,
                "rated_power": float(rated_power or 0.0),
                "rotor_diameter": float(rotor_diameter or 0.0),
                "standard_density": float(standard_density),
                "actual_density": float(actual_density) if actual_density is not None else None,
                "standard": {
                    "density": float(standard_density),
                    "points": standard_points,
                    "cp_max": max(standard_cps) if standard_cps else None,
                },
                "actual": ({
                    "density": float(actual_density),
                    "points": actual_points,
                    "cp_max": max(actual_cps) if actual_cps else None,
                } if actual_density is not None and actual_points else None),
            }
        raise ValueError("功率曲线 xlsx 找不到有效表格：{}".format(path))
    finally:
        workbook.close()


def _filtered_curve(curve, cut_in):
    points = [(wind, power, thrust) for wind, power, thrust in curve["points"]
              if wind >= cut_in - 1e-9]
    if not points:
        raise ValueError("功率曲线在切入风速 {} m/s 以上没有数据点".format(cut_in))
    return points


def wtg_filename(model, variant, curve_tag, cp_max, density):
    """生成 ``<机型><测试><_><版本>-Cp<最大Cp>_<密度>.wtg``。

    标准密度与实际密度都带 ``_1.225`` / ``_1.215`` 后缀（用户口径 2026-12-09，
    便于人工核对）；解析器按 XML AirDensity 优先选 1.225 作为项目默认。
    """
    cp_text = "{:.3f}".format(float(cp_max)) if cp_max is not None else "NA"
    if density is None:
        return "{}{}_{}-Cp{}.wtg".format(model, variant, curve_tag, cp_text)
    return "{}{}_{}-Cp{}_{:.3f}.wtg".format(
        model, variant, curve_tag, cp_text, float(density))


# ---------------------------------------------------------------------------
# 生成主流程
# ---------------------------------------------------------------------------
def _mast_name_candidates(path):
    """从一个 tim/TI/TISD 路径推断可能的塔名（父目录优先）。"""
    candidates = []
    parent = os.path.basename(os.path.dirname(path))
    if parent and _is_mast_token(parent):
        candidates.append(parent)
    base = os.path.splitext(os.path.basename(path))[0]
    for token in re.split(r"[-_\s]+", base):
        if not token:
            continue
        low = token.lower()
        if low in ("tim", "ti", "tisd", "tis", "txt", "mast", "config"):
            continue
        if _is_mast_token(token):
            candidates.append(token)
            break
    grand = os.path.basename(os.path.dirname(os.path.dirname(path)))
    if grand and _is_mast_token(grand):
        candidates.append(grand)
    seen = set()
    unique = []
    for item in candidates:
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _match_mast(path, mast_name):
    target = str(mast_name or "").strip().lower()
    for candidate in _mast_name_candidates(path):
        if candidate.lower() == target:
            return True
    return False


def _pick_for_mast(paths, mast_name, height=None):
    matches = [path for path in paths if _match_mast(path, mast_name)]
    if not matches:
        return ""
    if len(matches) > 1 and height is not None:
        for path in matches:
            match = _TIM_HEIGHT_RE.search(os.path.basename(path))
            if match and abs(float(match.group(1)) - float(height)) < 1e-6:
                return path
    return matches[0]


def _build_coordinate_output(rows, target_path, zone):
    lines = []
    for row in rows:
        height = row.height
        if height is None:
            lines.append("{} {} {}".format(row.name, _fmt_num(row.x, 3), _fmt_num(row.y, 3)))
        else:
            lines.append("{} {} {} {}".format(
                row.name, _fmt_num(row.x, 3), _fmt_num(row.y, 3), _fmt_num(height)))
    _write_text(target_path, "\r\n".join(lines) + "\r\n", encoding="utf-8")
    return target_path


def _build_cft_info(masts, target_path, zone):
    lines = [
        "# mastName lon lat elev hubHeight utmX utmY",
        "# 单位: lon/lat 度, elev/hubHeight m, utmX/Y m (CGCS2000 3度带) utm可为空",
    ]
    for mast in masts:
        lines.append("{} {} {} {} {} {} {}".format(
            mast["name"],
            _fmt_num(mast.get("lon"), 6),
            _fmt_num(mast.get("lat"), 6),
            _fmt_num(mast.get("elev")),
            _fmt_num(mast.get("hub")),
            _fmt_num(mast.get("utm_x"), 3),
            _fmt_num(mast.get("utm_y"), 3)))
    _write_text(target_path, "\r\n".join(lines) + "\r\n\r\n", encoding="utf-8")
    return target_path


def _verify_wtg(path, expected_points):
    try:
        import mup_turbine_import
        result = mup_turbine_import.parse_wtg(Path(path))
    except Exception as exc:  # noqa: BLE001
        return "无法调用 MUP 解析器：{}".format(exc)
    if not getattr(result, "ok", False):
        return getattr(result, "message", "MUP 解析器拒绝该文件")
    actual = len((getattr(result, "data", {}) or {}).get("points") or [])
    if actual != int(expected_points):
        return "数据点数不一致（写入 {}，解析 {}）".format(expected_points, actual)
    return ""


# 生成器完全负责的目录：合并时整目录替换（旧内容进备份），不残留上一轮文件。
_GENERATED_INPUT_DIRS = (COORD_DIR_NAME, MASTDATA_DIR_NAME, CURVE_DIR_NAME)
# 用户可能预置资料的目录：只覆盖同名文件，其余保留（地形图/粗糙度）。
_PRESERVED_INPUT_DIRS = (TERRAIN_DIR_NAME, ROUGHNESS_DIR_NAME)


def _unique_path(base):
    candidate = base
    index = 1
    while os.path.exists(candidate):
        candidate = "{}_{}".format(base, index)
        index += 1
    return candidate


def _move_path(src, dst):
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    shutil.move(src, dst)


def _merge_generated_tree(temp_root, project_root, overwrite, stamp):
    """把临时包合并进现有项目根，保留地形图/粗糙度及用户其他文件。

    · 三个生成目录（坐标/测风数据/功率曲线）整目录替换，旧目录先移到
      ``<项目根>/_生成备份_<时间戳>/03-WT输入/``，避免上一轮 tim/wtg 残留；
    · 地形图/粗糙度只覆盖同名文件，其余用户文件不动；
    · ``04-WT输出`` 不动，只确保存在。
    返回备份目录（无覆盖时为空串）。
    """
    target_input = os.path.join(project_root, INPUT_ROOT_NAME)
    target_output = os.path.join(project_root, OUTPUT_ROOT_NAME)
    os.makedirs(target_input, exist_ok=True)
    os.makedirs(target_output, exist_ok=True)

    dir_conflicts = [name for name in _GENERATED_INPUT_DIRS
                     if os.path.exists(os.path.join(target_input, name))]
    file_conflicts = []
    for name in _PRESERVED_INPUT_DIRS:
        src_dir = os.path.join(temp_root, INPUT_ROOT_NAME, name)
        dst_dir = os.path.join(target_input, name)
        if not os.path.isdir(src_dir) or not os.path.isdir(dst_dir):
            continue
        for filename in os.listdir(src_dir):
            if os.path.exists(os.path.join(dst_dir, filename)):
                file_conflicts.append("{}/{}".format(name, filename))
    if (dir_conflicts or file_conflicts) and not overwrite:
        raise ValueError(
            "目标 03-WT输入 下已有生成文件（未允许覆盖）：{}".format(
                "、".join(dir_conflicts + file_conflicts)))

    backup = ""
    if dir_conflicts or file_conflicts:
        backup = _unique_path(os.path.join(
            project_root, "_生成备份_{}".format(stamp)))
    for name in dir_conflicts:
        _move_path(os.path.join(target_input, name),
                   os.path.join(backup, INPUT_ROOT_NAME, name))

    for name in _GENERATED_INPUT_DIRS:
        src = os.path.join(temp_root, INPUT_ROOT_NAME, name)
        if os.path.isdir(src):
            _move_path(src, os.path.join(target_input, name))

    for name in _PRESERVED_INPUT_DIRS:
        src_dir = os.path.join(temp_root, INPUT_ROOT_NAME, name)
        dst_dir = os.path.join(target_input, name)
        os.makedirs(dst_dir, exist_ok=True)
        for filename in sorted(os.listdir(src_dir)):
            src = os.path.join(src_dir, filename)
            dst = os.path.join(dst_dir, filename)
            if os.path.exists(dst):
                if not backup:
                    backup = _unique_path(os.path.join(
                        project_root, "_生成备份_{}".format(stamp)))
                _move_path(dst, os.path.join(
                    backup, INPUT_ROOT_NAME, name, filename))
            _move_path(src, dst)
    return backup


def build_package(input_root, output_root, overwrite=False,
                  density_mode="both", variant=DEFAULT_VARIANT,
                  curve_tag=DEFAULT_CURVE_TAG,
                  manufacturer=DEFAULT_MANUFACTURER,
                  cut_in=DEFAULT_CUT_IN, dry_run=False):
    """原始输入目录 → 标准工作包。返回报告 dict（ok/errors/warnings/files）。"""
    input_root = str(input_root or "").strip().strip('"')
    output_root = str(output_root or "").strip().strip('"')
    report = {
        "ok": False, "input_root": input_root, "output_root": output_root,
        "zone": None, "masts": [], "power_curves": [], "files": [],
        "warnings": [], "errors": [], "backup": "", "dry_run": bool(dry_run),
    }
    if not input_root or not os.path.isdir(input_root):
        report["errors"].append("原始输入目录不存在：{}".format(input_root))
        return report
    if not output_root:
        report["errors"].append("未指定输出目录")
        return report
    input_abs = os.path.abspath(input_root)
    output_abs = os.path.abspath(output_root)
    if input_abs == output_abs or output_abs.startswith(input_abs + os.sep):
        report["errors"].append("输出目录不能是原始输入目录或其子目录：{}".format(output_root))
        return report

    inventory = scan_raw_input(input_root)
    if not inventory.cft_files and not inventory.jwd_files:
        report["errors"].append("原始输入里没有识别到 CFT/JWD/测风塔/机位点坐标文件")
    if not inventory.tim_files:
        report["errors"].append("原始输入里没有识别到 tim 文件")
    if not inventory.power_curves:
        report["warnings"].append(
            "原始输入里没有功率曲线 xlsx：只生成测风塔部分；"
            "可在项目参数设置（⑤ 机型库选择 / 功率曲线）里补充选择")
    if report["errors"]:
        return report

    cft_rows = []
    for path in inventory.cft_files:
        cft_rows.extend(parse_coordinate_file(path))
    jwd_rows = []
    for path in inventory.jwd_files:
        jwd_rows.extend(parse_coordinate_file(path))
    if not cft_rows:
        report["errors"].append("CFT 坐标文件里没有可用坐标行")
        return report
    if not jwd_rows:
        report["warnings"].append("没有 JWD 机位点坐标行；轮毂高改用 CFT/ tim")
    zones = {zone_from_easting(row.x) for row in cft_rows + jwd_rows}
    if len(zones) != 1:
        report["errors"].append("坐标文件出现多个带号：{}".format(sorted(zones)))
        return report
    zone = zones.pop()
    report["zone"] = zone
    label = projection_label(zone)

    for path in inventory.tim_files:
        if not _mast_name_candidates(path):
            report["warnings"].append("tim 无法推断塔名，已跳过：{}".format(path))

    masts = []
    for row in cft_rows:
        tim_path = _pick_for_mast(inventory.tim_files, row.name, row.height)
        if not tim_path:
            report["errors"].append("测风塔 {} 找不到对应 tim（按父目录/文件名匹配）".format(row.name))
            continue
        try:
            tim_data = parse_tim_file(tim_path)
        except (OSError, ValueError) as exc:
            report["errors"].append("测风塔 {} 的 tim 解析失败：{}".format(row.name, exc))
            continue
        hub = row.height if row.height is not None else tim_data.height
        speed_header = tim_data.header_cells[tim_data.speed_index].strip()
        direction_header = tim_data.header_cells[tim_data.direction_index].strip()
        speed_height = _header_height(speed_header)
        direction_height = _header_height(direction_header)
        if hub is not None and (speed_height is not None
                                or direction_height is not None):
            mismatched = [
                value for value in (speed_height, direction_height)
                if value is not None and abs(value - float(hub)) > 1e-6
            ]
            if mismatched:
                report["warnings"].append(
                    "测风塔 {}：tim 表头高度（风速 {} / 风向 {}）与 CFT 轮毂高 "
                    "{} m 不一致，已按 CFT 修正列名".format(
                        row.name,
                        "{:g}".format(speed_height) if speed_height is not None else "?",
                        "{:g}".format(direction_height) if direction_height is not None else "?",
                        "{:g}".format(float(hub))))
        lon = tim_data.metadata.get("longitude")
        lat = tim_data.metadata.get("latitude")
        if lon is not None and lat is not None:
            approx_lon, approx_lat = _approx_lonlat_from_utm(row.x, row.y, zone)
            if abs(float(lon) - approx_lon) > 0.01 or abs(float(lat) - approx_lat) > 0.01:
                report["warnings"].append(
                    "测风塔 {}：tim 表头经纬度 ({:.6f}, {:.6f}) 与 CFT UTM 推算 "
                    "({:.6f}, {:.6f}) 不一致，请核对 tim 是否对应本塔".format(
                        row.name, float(lon), float(lat), approx_lon, approx_lat))
        masts.append({
            "name": row.name,
            "tim_path": tim_path,
            "tim": tim_data,
            "lon": lon,
            "lat": lat,
            "elev": tim_data.metadata.get("elevation"),
            "hub": hub,
            "utm_x": row.x,
            "utm_y": row.y,
            "height": tim_data.height,
        })
    if not masts:
        report["errors"].append("没有可生成的测风塔")
        return report
    # 用户口径：wtg 的 SuggestedHeights 从 JWD 机位点行取轮毂高；混排时取
    # 机位数量最多的高度（如 180 有 3 个、160 有 1 个 → 取 180）。JWD 缺失时
    # 退回 CFT 高度 / tim 测量高度。
    jwd_heights = [row.height for row in jwd_rows if row.height is not None]
    turbine_hub = _majority_value(jwd_heights)
    if turbine_hub is None:
        turbine_hub = masts[0]["hub"] or masts[0]["height"] or 0.0
    if len(set(round(float(h), 3) for h in jwd_heights)) > 1:
        counts = {}
        for value in jwd_heights:
            key = round(float(value), 3)
            counts[key] = counts.get(key, 0) + 1
        detail = "、".join("{}m×{}".format("{:g}".format(key), count)
                          for key, count in sorted(counts.items(),
                                                   key=lambda item: -item[1]))
        report["warnings"].append(
            "JWD 机位轮毂高度混排（{}），绘图/曲线轮毂高按机位数量取多数 "
            "{} m".format(detail, "{:g}".format(turbine_hub)))
    report["masts"] = [{
        "name": mast["name"], "tim": mast["tim_path"],
        "height": mast["height"], "hub": mast["hub"],
        "lon": mast["lon"], "lat": mast["lat"], "elev": mast["elev"],
        "utm_x": mast["utm_x"], "utm_y": mast["utm_y"],
        # 时序起止（取 tim 数据首末时间戳；文件名止期 = 末条 + 1 天）。
        "tim_start": mast["tim"].first_dt.strftime("%Y-%m-%d %H:%M"),
        "tim_end": mast["tim"].last_dt.strftime("%Y-%m-%d %H:%M"),
    } for mast in masts]

    power_curves = []
    for path in inventory.power_curves:
        try:
            power_curves.append(parse_power_curve_xlsx(path))
        except (OSError, ValueError) as exc:
            report["errors"].append("功率曲线解析失败 {}：{}".format(path, exc))
    if density_mode not in ("both", "standard", "actual"):
        report["errors"].append("density_mode 只能是 both/standard/actual：{}".format(density_mode))
        return report

    if dry_run:
        report["ok"] = not report["errors"]
        report["power_curves"] = [{
            "xlsx": item["path"], "model": item["model"],
            "rated_power": item["rated_power"],
            "rotor_diameter": item["rotor_diameter"],
            "standard_density": item["standard_density"],
            "actual_density": item["actual_density"],
        } for item in power_curves]
        return report

    parent = os.path.dirname(output_abs) or "."
    try:
        os.makedirs(parent, exist_ok=True)
        temp_root = tempfile.mkdtemp(prefix=".wt_pkg_", dir=parent)
    except OSError as exc:
        report["errors"].append("无法创建输出父目录：{}".format(exc))
        return report

    try:
        input_dir = os.path.join(temp_root, INPUT_ROOT_NAME)
        output_dir = os.path.join(temp_root, OUTPUT_ROOT_NAME)
        coord_dir = os.path.join(input_dir, COORD_DIR_NAME)
        mast_dir_root = os.path.join(input_dir, MASTDATA_DIR_NAME)
        curve_dir = os.path.join(input_dir, CURVE_DIR_NAME)
        terrain_dir = os.path.join(input_dir, TERRAIN_DIR_NAME)
        roughness_dir = os.path.join(input_dir, ROUGHNESS_DIR_NAME)
        for directory in (coord_dir, mast_dir_root, curve_dir, terrain_dir,
                          roughness_dir, output_dir):
            os.makedirs(directory, exist_ok=True)

        cft_target = _build_coordinate_output(
            cft_rows, os.path.join(coord_dir, "CFT_{}.txt".format(label)), zone)
        report["files"].append(cft_target)
        if jwd_rows:
            jwd_target = _build_coordinate_output(
                jwd_rows, os.path.join(coord_dir, "JWD_{}.txt".format(label)), zone)
            report["files"].append(jwd_target)
        cft_info = _build_cft_info(masts, os.path.join(coord_dir, CFT_INFO_NAME), zone)
        report["files"].append(cft_info)

        for mast in masts:
            mast_dir = os.path.join(mast_dir_root, _safe_name(mast["name"]))
            os.makedirs(mast_dir, exist_ok=True)
            hub = mast["hub"] if mast["hub"] is not None else mast["height"]
            prefix = tim_output_names(mast["tim"], mast["name"], hub_height=hub)
            tim_target = os.path.join(mast_dir, prefix + "-tim.txt")
            _write_text(tim_target, normalize_tim_text(mast["tim"], hub_height=hub),
                        encoding="gb18030", newline="")
            report["files"].append(tim_target)
            hub_text = "{:g}".format(float(hub)) if hub is not None else ""
            config_path = wt_mast_config_xml.save_mast_config_xml(
                tim_target, mast["name"], hub_text, output_dir=mast_dir,
                overwrite=True)
            if config_path:
                report["files"].append(config_path)
            else:
                report["warnings"].append(
                    "测风塔 {} 的配置 XML 未生成（tim 第 13 行列头不可用）".format(mast["name"]))
            for kind, paths, suffix in (
                    ("TI", inventory.ti_files, "-TI.txt"),
                    ("TISD", inventory.tisd_files, "-TISD.txt")):
                source = _pick_for_mast(paths, mast["name"], mast["height"])
                if not source:
                    report["warnings"].append(
                        "测风塔 {} 没有 {} 文件".format(mast["name"], kind))
                    continue
                target = os.path.join(mast_dir, prefix + suffix)
                shutil.copyfile(source, target)
                report["files"].append(target)

        for item in power_curves:
            model = item["model"]
            for mode in ("standard", "actual"):
                if density_mode not in ("both", mode):
                    continue
                curve = item.get(mode)
                if not curve:
                    if mode == "actual":
                        report["warnings"].append(
                            "{} 没有实际空气密度曲线，已跳过".format(item["path"]))
                    continue
                density = curve["density"]
                if mode == "actual" and abs(density - item["standard_density"]) < 1e-9:
                    report["warnings"].append(
                        "{} 实际空气密度与标准密度相同，跳过重复曲线".format(item["path"]))
                    continue
                points = _filtered_curve(curve, float(cut_in))
                cut_out = max(point[0] for point in points)
                cp_max = curve.get("cp_max")
                if cp_max is None:
                    report["errors"].append(
                        "{} 缺少 CP 列，无法生成 Cp 文件名".format(item["path"]))
                    continue
                filename = wtg_filename(
                    model, variant, curve_tag, cp_max, density)
                target = os.path.join(curve_dir, filename)
                xml_text = wt_txt2wtg_tool.generate_wtg_text(
                    points, item["rotor_diameter"], item["rated_power"],
                    float(cut_in), cut_out, air_density=density,
                    hub_height=turbine_hub, manufacturer=manufacturer)
                _write_text(target, xml_text, encoding="utf-8", newline="\n")
                verify_error = _verify_wtg(target, len(points))
                if verify_error:
                    report["errors"].append(
                        "wtg 写后自检失败 {}：{}".format(filename, verify_error))
                report["files"].append(target)
                report["power_curves"].append({
                    "xlsx": item["path"], "model": model, "wtg": target,
                    "density": density, "points": len(points),
                    "cut_in": float(cut_in), "cut_out": cut_out,
                    "cp_max": cp_max,
                })

        for source in inventory.terrain_files:
            target = os.path.join(terrain_dir, os.path.basename(source))
            shutil.copyfile(source, target)
            report["files"].append(target)
        for source in inventory.roughness_files:
            target = os.path.join(roughness_dir, os.path.basename(source))
            shutil.copyfile(source, target)
            report["files"].append(target)

        if report["errors"]:
            return report

        # 先把临时目录内的相对路径记下来；落盘后 temp_root 就不存在了。
        relative_files = [os.path.relpath(path, temp_root) for path in report["files"]]
        for item in report["power_curves"]:
            wtg = str(item.get("wtg") or "")
            if wtg.startswith(temp_root + os.sep):
                item["_wtg_rel"] = os.path.relpath(wtg, temp_root)

        target_exists = os.path.exists(output_abs)
        target_nonempty = target_exists and bool(os.listdir(output_abs))
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if target_nonempty:
            # 现有项目根（含 00-原始输入 的同级 03-WT输入）→ 合并写入，
            # 保留用户预置的地形图/粗糙度/04-WT输出。
            report["backup"] = _merge_generated_tree(
                temp_root, output_abs, overwrite, stamp)
            temp_root = ""
        else:
            if target_exists:
                # 空目录直接替换；非空才需要备份（上面已走合并）。
                try:
                    os.rmdir(output_abs)
                except OSError:
                    report["errors"].append(
                        "输出目录非空但无法合并：{}".format(output_abs))
                    return report
            try:
                os.replace(temp_root, output_abs)
            except OSError:
                raise
            temp_root = ""
        report["ok"] = True
        report["files"] = [os.path.join(output_abs, rel) for rel in relative_files]
        for item in report["power_curves"]:
            rel = item.pop("_wtg_rel", "")
            if rel:
                item["wtg"] = os.path.join(output_abs, rel)
        return report
    except (OSError, ValueError) as exc:
        report["errors"].append("生成失败：{}".format(exc))
        return report
    finally:
        if temp_root and os.path.isdir(temp_root):
            shutil.rmtree(temp_root, ignore_errors=True)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_report(report):
    print("输入：{}".format(report.get("input_root", "")))
    print("输出：{}".format(report.get("output_root", "")))
    if report.get("zone"):
        print("带号：CGCS2000 {} 带".format(report["zone"]))
    for mast in report.get("masts") or []:
        print("测风塔：{}  高度 {} m  轮毂 {} m  lon {} lat {}  时序 {} ~ {}".format(
            mast.get("name"), mast.get("height"), mast.get("hub"),
            mast.get("lon"), mast.get("lat"),
            mast.get("tim_start", ""), mast.get("tim_end", "")))
    for curve in report.get("power_curves") or []:
        print("功率曲线：{} → {}".format(curve.get("model"), curve.get("wtg")))
    for warning in report.get("warnings") or []:
        print("警告：{}".format(warning))
    for error in report.get("errors") or []:
        print("错误：{}".format(error))
    if report.get("backup"):
        print("原输出已备份：{}".format(report["backup"]))
    print("结果：{}（{} 个文件）".format(
        "成功" if report.get("ok") else "失败", len(report.get("files") or [])))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="原始输入 → 标准工作包（03-WT输入/04-WT输出）")
    parser.add_argument("--input", required=True, help="原始输入目录（如 00-原始输入）")
    parser.add_argument("--output", required=True,
                        help="项目根目录（含 03-WT输入/04-WT输出）或新工作包目录")
    parser.add_argument("--overwrite", action="store_true",
                        help="已存在生成目录/同名资料时先备份再更新（合并模式保留地形图等）")
    parser.add_argument("--density", choices=("both", "standard", "actual"),
                        default="both", help="功率曲线密度：both/standard/actual")
    parser.add_argument("--variant", default=DEFAULT_VARIANT,
                        help="机型后缀（默认 CS=测试）")
    parser.add_argument("--curve-tag", default=DEFAULT_CURVE_TAG,
                        help="曲线版本前缀（默认 AT=Automation）")
    parser.add_argument("--manufacturer", default=DEFAULT_MANUFACTURER,
                        help="风机制造商（默认 CRRC）")
    parser.add_argument("--cut-in", type=float, default=DEFAULT_CUT_IN,
                        help="切入风速（默认 3.0，2.5 m/s 行丢弃）")
    parser.add_argument("--dry-run", action="store_true", help="只扫描/解析，不写盘")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出报告")
    args = parser.parse_args(argv)
    report = build_package(
        args.input, args.output, overwrite=args.overwrite,
        density_mode=args.density, variant=args.variant,
        curve_tag=args.curve_tag, manufacturer=args.manufacturer,
        cut_in=args.cut_in, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        _print_report(report)
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
