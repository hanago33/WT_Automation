# encoding: utf-8
"""Windographer ``*-tim.txt`` → MUP 内部 ``.tim``（VERSION2.0）转换器（纯 stdlib）。

解决 G1：``mup_weather_import.run()`` 的格式闸要求 MUP 内部 .tim（首行 VERSION2.0），
市场项目标准输入是 Windographer 文本时序，本模块把后者转成前者，之后照常走
8 表落库路径。不新增表、不碰生产模型、只读输入、只写 --output。

格式取证（2026-11-08，生产 Vault 金样只读对照，见
99_synthesis/2026-11-08-tim-convert-multiheight-zcode.md §1）
----------------------------------------------------------------
生产金样：C1831 ``2082c7d4-….tim``（60335 行，44+92 两通道）、
testMESO ``74bedf60-….tim``（51961 行，44+92+104 三通道）。

· 文件体 = .NET BinaryWriter 字符串流：
  首串 ``"VERSION2.0\\n"``（0x0B 前缀 = 7-bit 长度 11），随后每行
  ``"<ticks>;<sens>$<value>;…\\r\\n"`` 各按 7-bit 长度前缀 + 字符串写入
  （长度含行尾 CRLF 两个字符）。此前报告里被记作「行首 flag」的 & % $ ' 字符
  只是长度前缀字节（32..39），**不存在有效性/质量语义** ——
  60335/60335 与 51961/51961 行逐一验证零例外。[实测]
· ticks = .NET DateTime ticks（自 0001-01-01 起 100ns 数）= 文本行内的墙钟时间，
  无时区换算（60335/60335 行与源 txt 逐行零差异）。[实测]
· 值 = 对文本值 round 到 2 位小数后去尾零（"3.991"→"3.99"、"4.34"→"4.34"、
  "4.0"→"4"）。与金样逐值一致 120344/120670 = 99.73%；326 个不一致全部是
  3 位小数文本的精确中点（…005），其舍入方向由导出管线外的上游精度决定、
  3 位小数输入不可恢复 → 取 half-up（金样 5804 个 3 位小数中点上 5478 上入 /
  326 下舍——下舍数恰为本实现的 326 处残余，half-up 是实测最优近似）。
  [推断，残余未知见报告 §6]
· 缺测编码：两份金样均无缺测行（无空字段、无 NaN），MUP 对部分缺测行的内部
  表示无法取证 → 默认 fail-closed，显式 --missing skip-record 才整行丢弃。[未知]
· DataSens 编码与按塔配置 XML 同一套：107=日期时间、44=平均风速、92=风向、
  0=忽略（样本 C1832配置信息.xml 实测）；104 等其他码原样透传（testMESO 实测）。[实测]
· 多高度：Height 不写入 .tim 行，按高度分组各出一个 .tim（一高度一时序文件）。[实测]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Optional

import mup_text_decode as mtd

__all__ = [
    "ConvertError",
    "DATASENS_WIND_SPEED",
    "DATASENS_WIND_DIRECTION",
    "PROVENANCE",
    "bw_string",
    "render_tim",
    "parse_tim",
    "parse_config_xml",
    "convert",
    "main",
]

# --- 气象通道常量 -------------------------------------------------------------
DATASENS_WIND_SPEED = 44         # 平均风速 (m/s)
DATASENS_WIND_DIRECTION = 92     # 风向 (Deg)

# --- 错误 -------------------------------------------------------------------
class ConvertError(Exception):
    """转换失败（fail-closed）。message 面向人，detail 供 --json。"""

    def __init__(self, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail

    def to_dict(self) -> dict:
        return {"code": "convert_failed", "message": self.message, "detail": self.detail}


# --- 证据分级（写进每份转换报告，禁止凭空断言）-------------------------------
PROVENANCE = {
    "container": "MEASURED: BinaryWriter 字符串流，首串 VERSION2.0\\n + 每行 7-bit 长度前缀"
                 "（含 CRLF）；112296 行双金样零例外",
    "flag_semantics": "MEASURED: 行首字节是 7-bit 长度前缀，无有效性/质量语义",
    "ticks": "MEASURED: .NET ticks = 源文本墙钟时间，无时区换算（60335 行零差异）",
    "value_rounding": "INFERRED: round 2 位小数 half-up + 去尾零；与金样一致率 99.73%，"
                      "326/120670 为 3 位小数中点、方向不可恢复",
    "missing_value_encoding": "UNKNOWN: 金样无缺测行；默认 fail-closed，skip-record 整行丢弃",
    "separator_code": "MEASURED: XML Separator=4 ↔ Tab（仅此一码实测，其余 fail-closed）",
    "timezone": "MEASURED: 本数据集墙钟直写；--timezone 非 None 一律拒绝（无换算证据，禁止猜）",
    "binary_writer_7bit_multibyte": "SPEC: 长度 ≥128 的 7-bit 编码按 .NET BinaryWriter 规范"
                                    "（低 7 位组 | 0x80 续位）；金样无长行，未实测",
}


# --- .NET BinaryWriter 形状的字节原语 ----------------------------------------
def _bw_len(n: int) -> bytes:
    """.NET BinaryWriter 的 7-bit 编码长度前缀（LEB128：低 7 位组，续位 | 0x80）。"""
    if n < 0:
        raise ConvertError("长度前缀为负", length=n)
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def bw_string(s: str) -> bytes:
    """BinaryWriter.Write(string)：7-bit 长度前缀 + 内容（本格式内容恒为 ASCII）。"""
    data = s.encode("ascii")
    return _bw_len(len(s)) + data


_VERSION_HEADER = bw_string("VERSION2.0\n")
_TICKS_RE = re.compile(r"^(\d+);")
_TWO_DP = Decimal("0.01")
_EPOCH = datetime(1, 1, 1)


def render_tim(records: list[tuple[int, list[tuple[int, str]]]]) -> bytes:
    """records = [(ticks, [(DataSens, 值文本), …]), …] → 内部 .tim 字节。"""
    out = bytearray(_VERSION_HEADER)
    for ticks, pairs in records:
        line = "%d;" % ticks + "".join("%d$%s;" % (sens, val) for sens, val in pairs) + "\r\n"
        out += bw_string(line)
    return bytes(out)


def parse_tim(data: bytes) -> list[tuple[int, list[tuple[int, str]]]]:
    """内部 .tim 字节 → [(ticks, [(sens, 值文本), …]), …]（测试/校验用逆变换）。"""
    if not data.startswith(_VERSION_HEADER):
        raise ConvertError("不是 MUP 内部 .tim（缺 0x0B 前缀的 VERSION2.0 头）",
                           head=data[:16].decode("latin1", "replace"))
    pos = len(_VERSION_HEADER)
    records = []
    while pos < len(data):
        n = 0
        shift = 0
        while True:
            if pos >= len(data):
                raise ConvertError("长度前缀越过文件尾", offset=pos)
            byte = data[pos]
            pos += 1
            n |= (byte & 0x7F) << shift
            if not byte & 0x80:
                break
            shift += 7
        chunk = data[pos:pos + n]
        if len(chunk) != n:
            raise ConvertError("记录体越界", want=n, got=len(chunk))
        pos += n
        if not chunk.endswith(b"\r\n"):
            raise ConvertError("记录不以 CRLF 结尾", chunk=chunk.decode("latin1", "replace"))
        line = chunk[:-2].decode("ascii")
        m = _TICKS_RE.match(line)
        if not m:
            raise ConvertError("记录行形状非法", line=line[:120])
        pairs = []
        for token in line[m.end(1) + 1:].split(";"):
            if not token:
                continue
            sens, sep, val = token.partition("$")
            if not sep or not sens.isdigit():
                raise ConvertError("DataSens$值 形状非法", token=token[:80])
            pairs.append((int(sens), val))
        records.append((int(m.group(1)), pairs))
    return records


# --- 按塔配置 XML -------------------------------------------------------------
@dataclass
class XmlSettings:
    separator: Optional[str]
    header_line1: Optional[int]          # 1-based
    first_data_line1: Optional[int]      # 1-based
    encoding: Optional[str]
    date_time_shared: Optional[bool]
    default_height: Optional[float]
    date_time_format: Optional[str]
    columns: list[tuple[str, int, Optional[float]]] = field(default_factory=list)
    # columns: (header 原文, DataSens 码, Height 米)；Height 空 → default_height


def parse_config_xml(path: Path) -> XmlSettings:
    """解析按塔配置 XML（schema 见 C1832配置信息.xml，2026-11-05 报告 §3 Q4）。

    先按 XML 声明解析（声明是 XML 的权威口径）；声明缺失或与实际字节不符
    （中文 Windows 下的 GBK 配置）时，按项目文本编码识别口径解码后去掉声明
    再解析——否则同一个项目里「tim 是 GBK、XML 也是 GBK」会在 XML 这一步失败。
    """
    try:
        root = ET.fromstring(path.read_bytes())
    except ET.ParseError as exc:
        try:
            text = mtd.read_text_auto(path)[0]
        except mtd.TextDecodeError as decode_exc:
            raise ConvertError("配置 XML 解析失败: %s；%s" % (exc, decode_exc.message),
                               path=str(path)) from decode_exc
        # ElementTree 不接受带 encoding 声明的 str；声明已由上面的解码替换
        text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text, count=1, flags=re.IGNORECASE)
        try:
            root = ET.fromstring(text)
        except ET.ParseError as retry_exc:
            raise ConvertError("配置 XML 解析失败: %s" % retry_exc,
                               path=str(path)) from retry_exc

    def _text(tag: str) -> Optional[str]:
        node = root.find(tag)
        if node is None or node.text is None:
            return None
        return node.text.strip()

    sep_code = _text("Separator")
    if sep_code is not None and sep_code != "4":
        # 只实测过 4=Tab（样本 XML 与文件字节一致）；其余代码无证据，禁止猜。
        raise ConvertError("配置 XML Separator=%r 未实测过（只验证过 4=Tab）；"
                           "请人工确认分隔符后改用无 XML 模式" % sep_code)
    header_line = _text("HeaderLineNumber")
    first_data = _text("FirstDataLineNumber")
    shared = _text("DoesDateAndTimeShareColumn")
    if shared is not None and shared.lower() != "true":
        # Date 与 Time 分列时，时间列的 DataSens 编码没有金样证据（UNKNOWN）。
        raise ConvertError("DoesDateAndTimeShareColumn=false（日期/时间分列）无金样证据，"
                           "fail-closed；本模块只支持共享列")
    default_height = _text("DefaultHeight")
    columns: list[tuple[str, int, Optional[float]]] = []
    for cs in root.findall("./Columns/ColumnsSettings"):
        header = (cs.findtext("Header") or "").strip()
        sens_text = (cs.findtext("DataSens") or "").strip()
        height_text = (cs.findtext("Height") or "").strip()
        if not header:
            continue
        try:
            sens = int(sens_text)
        except ValueError as exc:
            raise ConvertError("配置 XML 列 %r 的 DataSens 不是整数: %r"
                               % (header, sens_text)) from exc
        height = float(height_text) if height_text else None
        columns.append((header, sens, height))
    if not columns:
        raise ConvertError("配置 XML 没有 Columns/ColumnsSettings")
    return XmlSettings(
        separator="\t" if sep_code == "4" else None,
        header_line1=int(header_line) if header_line else None,
        first_data_line1=int(first_data) if first_data else None,
        encoding=_text("SelectedEncoding"),
        date_time_shared=True if shared is not None else None,
        default_height=float(default_height) if default_height else None,
        date_time_format=_text("DateTimeFormat"),
        columns=columns,
    )


# --- 输入文件结构 ------------------------------------------------------------
@dataclass
class SourceLayout:
    encoding: str
    text: str                        # 已解码正文（只读一次，convert 复用，避免二次解码漂移）
    separator: str
    header_idx: int                  # 0-based
    first_data_idx: int              # 0-based
    headers: list[str]
    date_col: int
    columns: list[tuple[int, int, float]]   # (列号, DataSens, 高度米) —— DataSens ∉ {0,107}
    date_time_format: str
    warnings: list[str] = field(default_factory=list)
    # 无 XML 自动路径识别为非风通道、按忽略(0)跳过的列：(列号, 表头, 族名)
    ignored_columns: list[tuple[int, str, str]] = field(default_factory=list)


_DATE_FORMAT_CANDIDATES = [
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%d.%m.%Y %H:%M",
]
_SPEED_RE = re.compile(r"(?i)(m/s|anem|speed|风速|\bws(?![a-z]))")
# 风向只认明确记号（复审 P1-1）：裸 \bdeg / dir 会把 Temp_50m_Avg [Deg C]（温度，
# 单位写作 "Deg C"）当风向 92 静默写错数据，故去掉；\bwdir 不带尾 \b 是为了匹配
# "WDir_50m_Avg" 这类下划线后缀（\bwdir\b 会因 _ 是 word 字符而失配）。
# 2026-11-26 内网补充：C2536 的实测列名是 ``WS_140m_Avg_Revised [m/s]`` /
# ``WD_138m_Avg_Revised [°]``（见该塔配置 XML 的 Header），旧口径认不出 ``WD_``，
# 无 XML 直接 fail-closed。``\bwd(?![a-z])`` 只认独立 WD 记号，不认 WDT/WDx；
# 温度/气压/湿度列仍由 _NON_WIND_RE 先挡住，不会走到这里。
_DIR_RE = re.compile(
    r"(?i)(vane|wind.?dir|direction|\bwdir|\bwd(?![a-z])|风向)")
# 显式排除非气象风速/风向记号（temp/pres/hum/rh、Deg C/°C），双重保险：
# 命中排除的一律不归类，交给下面的 fail-closed 报错。
_NON_WIND_RE = re.compile(r"(?i)(temp|pres|hum|deg\s*c|°c|rh)")
_HEIGHT_TOKEN_RE = re.compile(r"(?i)(?<![\d.])(\d+(?:\.\d+)?)\s*m(?![a-z])")
# Windographer 无分隔导出的通道名：``Ch2_Anem_180.00m_SE_Avg_m/s``。
# 另一类导出（内网 CS1802/2026-12-07）把表头写成可读列名
# ``Speed 180 m Synthesized Revised [m/s]`` / ``Direction 180 m ... [°]``，
# 只有本 token 正则认这种「数字+空格+m」。两种写法都由 parse_measure_height
# 统一处理，项目表生成器不再自备一套更严的正则。
_HEIGHT_CHANNEL_RE = re.compile(r"_(\d+(?:\.\d+)?)m_")
_SPEED_MARKERS = ("anem", "wspeed", "wind speed", "speed", "m/s", "风速")
# 无 XML 自动路径**可明确识别**的非风通道族（名称或单位明确 → 映射为忽略 0）。
# 只在这列**既不命中风速也不命中风向**时才生效（见 _auto_columns 顺序）：风速/风向
# 判定始终优先，`Deg C`/`rh` 这类记号绝不参与方向分类。族名写进逐列 warning。
# 为什么只能忽略、不能给真实 DataSens：MUP 内部 .tim 里除 107/44/92/0 之外没有任何
# 通道码的金样证据（104 只在 testMESO 里原样透传），凭空写码等于编造物理含义。
_IGNORE_FAMILIES: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("温度", re.compile(r"(?i)(?<![a-z])(?:temp|temperature)(?![a-z])"
                        r"|deg\s*[cf]\b|°\s*[cf]\b|℃|温度")),
    ("气压", re.compile(r"(?i)(?<![a-z])(?:press|pressure|baro|barometric)(?![a-z])"
                        r"|气压")),
    ("湿度", re.compile(r"(?i)(?<![a-z])(?:hum|humid|humidity|rh)(?![a-z])|湿度")),
    ("降水", re.compile(r"(?i)(?<![a-z])(?:precip|precipitation|rain|rainfall)(?![a-z])"
                        r"|降水|雨量")),
    ("电池/电压", re.compile(r"(?i)(?<![a-z])(?:batt|battery|volt|voltage)(?![a-z])"
                             r"|电池|电压")),
    ("湍流强度", re.compile(r"(?i)(?<![a-z])(?:turbulence|turb|\bti)(?![a-z])|湍流")),
    ("太阳辐射", re.compile(r"(?i)(?<![a-z])(?:solar|radiation|pyrano\w*|radiometer)"
                            r"(?![a-z])|辐射")),
)
# 值形状白名单（复审 P3-2）：金样值域只有普通十进制文本，科学计数法（1E5/1e-2）
# 等形状没有金样口径证据 → 显式拒绝，让报告「NaN/Inf/科学计数法拒绝」名实相符。
_PLAIN_DECIMAL_RE = re.compile(r"^-?\d+(\.\d+)?$")


def _ignore_family(header: str) -> Optional[str]:
    """表头 → 可明确识别的非风通道族名；识别不了返回 None（调用方保持 fail-closed）。"""
    for family, pattern in _IGNORE_FAMILIES:
        if pattern.search(header):
            return family
    return None


def _decode_input(path: Path, encoding: Optional[str]) -> tuple[str, str, Optional[str]]:
    """读取输入文本，返回 (text, 实际编码, 提示)；识别口径统一归 mup_text_decode。

    显式 encoding 仍是权威口径（失败即报错，不回退）；未指定时 BOM → 严格
    UTF-8 →（近 ASCII 且只有 Latin-1 单位符号时按 cp1252/latin-1）→ 严格
    GB18030，按 GB18030 解码会返回提示，调用方写入报告 warnings。
    """
    try:
        return mtd.read_text_auto(path, encoding)
    except mtd.TextDecodeError as exc:
        raise ConvertError(
            "%s；可用 --encoding 显式指定（如 utf-8 / gb18030 / cp1252 / latin-1）"
            % exc.message,
            path=str(path)) from exc


def _detect_separator(header_line: str) -> str:
    for sep in ("\t", ";", ","):
        if sep in header_line:
            return sep
    raise ConvertError("表头行里找不到分隔符（Tab/分号/逗号），无法自动识别",
                       header=header_line[:160])


_DATE_FIELD_RE = re.compile(r"(?i)^date[/ ]?time$")
_DATE_ONLY_RE = re.compile(r"(?i)^date$")
_TIME_ONLY_RE = re.compile(r"(?i)^time$")


def _find_header(lines: list[str]) -> tuple[int, str]:
    for idx, line in enumerate(lines):
        if "=" in line:                       # 元信息行（Latitude = …）
            continue
        fields = [f.strip() for f in re.split(r"[\t;,]", line)]
        if any(_DATE_FIELD_RE.match(f) for f in fields):
            return idx, line
        if sum(1 for f in fields if _DATE_ONLY_RE.match(f)) == 1 and \
                sum(1 for f in fields if _TIME_ONLY_RE.match(f)) == 1:
            raise ConvertError("日期与时间分列（Date/Time 两列）无金样证据，fail-closed；"
                               "请在 Windographer 里用共享列导出", line_no=idx + 1)
    raise ConvertError("找不到表头行（没有任何一列形如 Date/Time）")


def split_tim_row(line: str, separator: Optional[str]) -> list[str]:
    """按表头分隔符拆一行；无显式分隔符时按 2+ 空白拆（对齐列导出）。

    项目表生成器（mup_project_excel_fill）的扇区统计与高度解析共用本函数，
    不再各自写 ``split("\\t")``：内网第二套项目里有 Tab/分号/逗号以及空格对齐
    三种 tim 导出，固定 Tab 会静默取不到列。
    """
    if separator:
        return [cell.strip() for cell in line.split(separator)]
    return [cell.strip() for cell in re.split(r"\s{2,}|\t", line.strip())]


def tim_header_layout(lines: list[str]) -> Optional[tuple[int, Optional[str], list[str]]]:
    """tim 文本行 → ``(表头行下标0, 分隔符或None, 表头列名)``；找不到表头返回 None。

    表头识别（Date/Time 列）归 ``_find_header``；分隔符按 Tab/分号/逗号顺序探测，
    都没有时返回 None 交 caller 走空白对齐口径。
    """
    try:
        index, line = _find_header(lines)
    except ConvertError:
        return None
    separator = next((sep for sep in ("\t", ";", ",") if sep in line), None)
    return index, separator, split_tim_row(line, separator)


def parse_measure_height(text: str) -> Optional[float]:
    """从 tim 文本头解析**测风塔测量高度**（m）；解析不到返回 None。

    两种真实导出都要认（2026-12-07 内网 CS1802）：
    1. 无分隔通道名：``Ch2_Anem_180.00m_SE_Avg_m/s``（下划线 + 数值 + m + 下划线）；
    2. 可读表头：``Speed 180 m Synthesized Revised [m/s]``（数值与 m 之间有空格）。

    只看被归类为风速的列/通道（Anem / WSpeed / Speed / m/s / 风速），避免把
    温度列（``Temp 2 m``）的安装高度当测风高度。优先返回第一个风速通道的高度；
    没有任何高度记号时返回 None（调用方 fail-closed，不拿轮毂高顶替）。
    """
    if not text:
        return None
    # ① 无分隔通道名
    fallback: Optional[float] = None
    for chunk in re.split(r"(?=Ch\d+[_-])", text):
        match = _HEIGHT_CHANNEL_RE.search(chunk)
        if not match:
            continue
        probe = chunk[:120].lower()
        if any(marker in probe for marker in _SPEED_MARKERS):
            return float(match.group(1))
        if fallback is None:
            fallback = float(match.group(1))
    # ② 可读表头：先找 Date/Time 表头行，再在速度列上取高度记号
    lines = text.splitlines()
    layout = tim_header_layout(lines)
    if layout is not None:
        _, separator, fields = layout
        for field in fields:
            if not _SPEED_RE.search(field):
                continue
            match = _HEIGHT_TOKEN_RE.search(field)
            if match:
                return float(match.group(1))
    else:
        # 表头不是 Date/Time 起头（少见导出）时，退化为扫描前 60 行里的速度列。
        for line in lines[:60]:
            if not _SPEED_RE.search(line):
                continue
            for field in split_tim_row(line, None):
                if not _SPEED_RE.search(field):
                    continue
                match = _HEIGHT_TOKEN_RE.search(field)
                if match:
                    return float(match.group(1))
    return fallback


def speed_header_indices(headers: list[str]) -> list[int]:
    """表头里属于风速通道的列下标（无 XML 自动识别口径）。

    识别规则与 ``_auto_columns`` 同一 owner：先排除温度/气压/湿度等非风记号，
    再匹配 m/s / Anem / Speed / 风速。供极风评估等只读消费方复用，避免
    在别处再维护一套「什么算风速列」的口径。
    """
    return [index for index, header in enumerate(headers)
            if header
            and not _NON_WIND_RE.search(header)
            and _SPEED_RE.search(header)]


def header_height(header: str) -> Optional[float]:
    """表头里的测量高度记号（``Speed 180 m ...`` → 180.0）；没有返回 None。"""
    match = _HEIGHT_TOKEN_RE.search(header or "")
    return float(match.group(1)) if match else None


def _auto_columns(headers: list[str], header_idx: int
                  ) -> tuple[int, list[tuple[int, int, float]], list[str],
                             list[tuple[int, str, str]]]:
    """无 XML：识别 Date/Time、风速（44）、风向（92）列；高度从表头 ``…180.00m…`` 推断。

    复审 P1-1 fail-closed：任何非空、非日期时间、非空名尾列，若不能明确归类，一律
    报错拒绝转换（列出列名与解决方式），不允许静默跳过——否则 Temp_50m_Avg [Deg C]
    这类列会被错写成 92 产生物理错误的时序。

    可明确识别的非风通道（温度/气压/湿度/降水/电池电压/湍流强度/太阳辐射，见
    ``_IGNORE_FAMILIES``）映射为**忽略 0**并逐列告警：MUP 内部 .tim 里只有
    107/44/92/0 四码有金样证据，擅自给温度/气压写码是编造物理含义。忽略列不参与
    高度分组（不会造出 ``Temp_2m`` 这类假层位），也不做取值校验。识别不出的列仍是
    fail-closed（保持「不能静默写错物理含义」这条线）。

    高度记号只从已归类为风速/风向的列上提取，绝不在任意列上提取。
    单风速单风向时两者必属同一层位（一个层位只能有一组 44+92）：风向列没有高度记号
    就随风速层（现状）；有记号但与风速层不同（内网 C2536：表头 WD_138m 在 XML 里
    Height=140）也按风速层归组，并逐列告警——表头高度是传感器物理高度，不等于
    MUP 层位高度。
    多通道文件按表头高度记号分组；任一多通道列缺高度记号则无歧义分组失败 →
    fail-closed（请提供按塔配置 XML）。分组后若某层只有风向没有风速 → fail-closed：
    无风速的层无法计算风频，属真歧义（多通道下风向该挂哪层只有 XML 的 Height 能定）。
    """
    date_col = None
    speeds: list[int] = []
    dirs: list[int] = []
    ignored: list[tuple[int, str, str]] = []      # (列号, 表头, 族名)
    unclassified: list[str] = []
    for i, header in enumerate(headers):
        if _DATE_FIELD_RE.match(header.strip()):
            date_col = i
            continue
        if not header:
            # 空名尾列（行尾多余分隔符）：与 XML 路径同口径，跳过并告警
            continue
        blocked = bool(_NON_WIND_RE.search(header))
        if not blocked and _SPEED_RE.search(header):
            speeds.append(i)
            continue
        if not blocked and _DIR_RE.search(header):
            dirs.append(i)
            continue
        # 风速/风向记号命中过（哪怕被 _NON_WIND_RE 挡住）就不进忽略分支：
        # 「Temp_50m [m/s]」这类自相矛盾的表头宁可 fail-closed，也不静默丢数据。
        if not (_SPEED_RE.search(header) or _DIR_RE.search(header)):
            family = _ignore_family(header)
            if family is not None:
                ignored.append((i, header, family))
                continue
        unclassified.append(header)
    if date_col is None:
        raise ConvertError("表头里识别不到 Date/Time 列", headers=headers[:12])
    if unclassified:
        raise ConvertError(
            "无 XML 自动识别：以下表头列无法明确归类为风速(44)/风向(92)，"
            "拒绝静默跳过或写错物理含义（fail-closed）: %s。解决：提供按塔配置 XML"
            "（--config-xml，逐列人工指定 DataSens/Height 列映射），或修正源文件列名"
            % unclassified, headers=headers[:12])
    if not speeds:
        raise ConvertError("表头里识别不到风速列（m/s / Anem / Speed）", headers=headers[:12])

    warnings: list[str] = []
    for i, header in enumerate(headers):
        if header == "":
            warnings.append("文件表头第 %d 列是空名（行尾多余分隔符），已跳过" % (i + 1))
    for i, header, family in ignored:
        warnings.append(
            "文件表头第 %d 列 %r 识别为「%s」类非风速/风向通道：无 XML 自动路径没有该类"
            "通道 DataSens 编码的金样证据，已按忽略(0)处理、不进时序。若该通道需要入库，"
            "请提供按塔配置 XML（--config-xml）显式指定 DataSens/Height"
            % (i + 1, header, family))
    columns: list[tuple[int, int, float]] = []

    def _token(header: str) -> Optional[float]:
        m = _HEIGHT_TOKEN_RE.search(header)
        return float(m.group(1)) if m else None

    multi = len(speeds) > 1 or len(dirs) > 1
    for col in speeds:
        h = _token(headers[col])
        if h is None:
            if len(speeds) > 1:
                raise ConvertError(
                    "多个风速列中有列没有高度记号，无法无歧义分组（请提供按塔配置 XML）: %r"
                    % headers[col], headers=headers[:12])
            h = 0.0
            warnings.append("表头 %r 里没有高度记号（如 180.00m），按 0 处理；"
                            "实际高度由写入侧 --height 决定" % headers[col])
        columns.append((col, DATASENS_WIND_SPEED, h))
    speed_height = columns[0][2] if len(speeds) == 1 else None
    for col in dirs:
        h = _token(headers[col])
        if h is None:
            if multi:
                raise ConvertError(
                    "存在多通道但风向列没有高度记号，无法无歧义分组（请提供按塔配置 XML）: %r"
                    % headers[col], headers=headers[:12])
            h = columns[0][2]     # 单风速单风向：风向层位随风速层位
        elif not multi and speed_height is not None:
            if speed_height == 0.0:
                # 风速列没有高度记号（层位约定由 --height 定）；风向记号不能把
                # 这一对拆成两个层，否则会造出一个没有风速的层。
                warnings.append(
                    "风向列 %r 有高度记号 %g m、风速列没有：单风速单风向按同一层处理，"
                    "层位高度由写入侧 --height 决定（表头高度是传感器物理高度，"
                    "不等于 MUP 层位高度）" % (headers[col], h))
                h = speed_height
            elif h != speed_height:
                # 单风速单风向、但风向列的表头高度记号与风速不同：两者必属同一 MUP
                # 层位（一个层位只能有一组 44+92；这里只有一个风速通道，没有第二个
                # 层可挂）。内网 C2536 的配置 XML 实测正是这种形状——表头 138m 的风向
                # 列 Height=140：Windographer 表头高度是**传感器物理高度**，MUP 层位
                # 高度是测量层高度。
                warnings.append(
                    "风向列 %r 的表头高度记号 %g m 与风速层 %g m 不一致：单风速单风向时两者"
                    "必属同一 MUP 层位，已按风速层 %g m 归组（内网 C2536 配置 XML 实测：表头"
                    " 138m 的风向列 Height=140。表头高度是传感器物理高度，不等于层位高度）；"
                    "多高度塔请提供按塔配置 XML（--config-xml）定层位"
                    % (headers[col], h, speed_height, speed_height))
                h = speed_height
        columns.append((col, DATASENS_WIND_DIRECTION, h))
    # 只有风向没有风速的层：表头高度是传感器物理高度、不等于 MUP 层位高度，无风速
    # 的层也无法计算风频。这是真歧义（只有 XML 的 Height 能定夺），禁止猜。
    layers: dict[float, set[int]] = {}
    for _col, sens, h in columns:
        layers.setdefault(h, set()).add(sens)
    speed_heights = sorted({h for _col, sens, h in columns if sens == DATASENS_WIND_SPEED})
    for h in sorted(layers):
        if DATASENS_WIND_SPEED in layers[h]:
            continue
        dir_headers = [headers[c] for c, sens, hh in columns
                       if hh == h and sens == DATASENS_WIND_DIRECTION]
        raise ConvertError(
            "高度 %g 组只有风向列（%s）没有风速列：无 XML 自动路径按表头高度记号分组，"
            "会把它单独放成没有风速的层，该层无法计算风频。Windographer 表头高度是"
            "传感器物理高度、不等于 MUP 层位高度（内网 C2536 实测：表头 138m 的风向列在"
            "配置 XML 里 Height=140）；本文件风速层现有 %s。解决：提供该塔"
            "「<塔>配置信息.xml」（--config-xml）用 Height 指定权威层位"
            % (h, "、".join(repr(x) for x in dir_headers),
               "、".join("%g" % x for x in speed_heights) or "（无）"),
            headers=headers[:12])
    if multi:
        warnings.append("多通道文件按表头高度记号分组（INFERRED）；按塔配置 XML 的 Height 才是权威口径")
    else:
        warnings.append("高度取自表头记号（INFERRED）；按塔配置 XML 的 Height 才是权威口径")
    return date_col, columns, warnings, ignored


def _header_key(text: str) -> str:
    """表头归一化键：全角/大小写/空白/度符号/括号样式统一后再比较。

    2026-11-25 内网回归：配置 XML 由 Windographer 插件按**单位**写出风向列的
    ``[°]``（U+00B0），而同一塔的 tim.txt 文本表头写的是 ``[]``（或 ``[º]``、
    ``[deg]``）；两者在 Windographer 里是同一列，严格原文对映却 fail-closed。
    归一化只抹平「看起来同一个符号」的差异，不做任何语义猜测。
    """
    s = unicodedata.normalize("NFKC", text or "")
    for ch in ("º", "˚", "∘"):      # º ˚ ∘ → °
        s = s.replace(ch, "°")
    for open_ch, close_ch in (("（", "）"), ("【", "】"), ("〔", "〕"),
                              ("〈", "〉"), ("《", "》")):
        s = s.replace(open_ch, "[").replace(close_ch, "]")
    s = s.casefold()
    s = re.sub(r"\s+", "", s)
    return s


def _header_base_key(text: str) -> str:
    """去掉末尾单位括号组后的基名键（``XX []`` 与 ``XX [°]`` 视为同一列）。"""
    key = _header_key(text)
    while True:
        stripped = re.sub(r"\[[^\[\]]*\]$", "", key)
        if stripped == key or not stripped:
            return key
        key = stripped


def _xml_columns(settings: XmlSettings, headers: list[str]) -> tuple[int, list[tuple[int, int, float]], list[str]]:
    """有 XML：按表头对映；0=忽略、107=日期时间、其余透传并归到列高度。

    对映规则（按 C1832 市场样本实测校准）：
    1. **原文同名**优先（唯一才绑定）；
    2. 原文不中时按归一化键（全角/大小写/空白/度符号/括号样式）对映；
    3. 仍不中时按「去单位基名」对映（``X [°]`` ↔ ``X []``，唯一才绑定）。
    第 2/3 级都会写 warning 并点名两侧原文，绝不静默。激活列（DataSens≠0）
    三级都找不到 = 配置错位，fail-closed；DataSens=0 的忽略项允许在文件里没有
    对应列（样本 XML 用 ``_`` 占位，文件实际是空表头尾列）；文件里**空名**的
    表头列（如行尾多余 Tab 产生的 ``''``）直接跳过并告警——金样 .tim 只含 44+92，
    证明该列确实不进时序；文件里**非空**且 XML 没写的列 fail-closed。
    """
    entries = list(settings.columns)
    exact_index: dict[str, list[int]] = {}
    key_index: dict[str, list[int]] = {}
    base_index: dict[str, list[int]] = {}
    for i, header in enumerate(headers):
        if header == "":
            continue
        exact_index.setdefault(header, []).append(i)
        key_index.setdefault(_header_key(header), []).append(i)
        base_index.setdefault(_header_base_key(header), []).append(i)

    seen_keys: dict[str, str] = {}
    for header, sens, _height in entries:
        if sens == 0:
            continue
        key = _header_key(header)
        if key in seen_keys:
            raise ConvertError("配置 XML 里表头重复（含大小写/空白/单位符号归一）: %r 与 %r"
                               % (seen_keys[key], header))
        seen_keys[key] = header

    used: set[int] = set()
    bound: list[tuple[int, int, Optional[float], str]] = []
    warnings: list[str] = []
    unresolved: Optional[str] = None
    for header, sens, height in entries:
        if sens == 0:
            continue
        idx: Optional[int] = None
        direct = exact_index.get(header, [])
        if len(direct) == 1 and direct[0] not in used:
            idx = direct[0]
        if idx is None:
            cands = [i for i in key_index.get(_header_key(header), []) if i not in used]
            if len(cands) > 1:
                raise ConvertError(
                    "配置 XML 列 %r 在文件表头里有多列归一化同名（第 %s 列），无法无歧义对映（fail-closed）"
                    % (header, "、".join(str(i + 1) for i in cands)), headers=headers[:12])
            if len(cands) == 1:
                idx = cands[0]
                warnings.append(
                    "配置 XML 列 %r 与文件表头 %r 仅大小写/空白/全半角/度符号/括号样式不同，"
                    "已按归一化名称对映" % (header, headers[idx]))
        if idx is None:
            cands = [i for i in base_index.get(_header_base_key(header), []) if i not in used]
            if len(cands) > 1:
                raise ConvertError(
                    "配置 XML 列 %r 在文件表头里有多列去单位后同名（第 %s 列），无法无歧义对映（fail-closed）"
                    % (header, "、".join(str(i + 1) for i in cands)), headers=headers[:12])
            if len(cands) == 1:
                idx = cands[0]
                warnings.append(
                    "配置 XML 列 %r 与文件表头 %r 仅单位括号不同，已按去单位基名对映"
                    % (header, headers[idx]))
        if idx is None:
            if unresolved is None:
                unresolved = header
            continue
        used.add(idx)
        bound.append((idx, sens, height, header))
    if unresolved is not None:
        raise ConvertError(
            "配置 XML 激活列 %r 在文件表头里找不到（配置错位，fail-closed）；"
            "文件表头（前 12 列）: %s"
            % (unresolved, ", ".join(repr(h) for h in headers[:12])),
            headers=headers[:12])

    date_col = None
    columns = []
    for idx, sens, height, header in bound:
        if sens == 107:
            if date_col is not None:
                raise ConvertError("配置 XML 里有多个 107（日期时间）列")
            date_col = idx
            continue
        if height is None:
            height = settings.default_height
        if height is None:
            raise ConvertError("配置 XML 列 %r 没写 Height 且没有 DefaultHeight" % header)
        columns.append((idx, sens, float(height)))
    if date_col is None:
        raise ConvertError("配置 XML 里没有 107（日期时间）列")
    # 复审 P3-3：DataSens=0（忽略）列若真实存在于文件表头 → 允许但跳过（0 的语义就是
    # 不进时序），不再报「没有对映」fail-closed。
    ignore_exact = {header for header, sens, _height in entries if sens == 0}
    ignore_keys = {_header_key(header) for header in ignore_exact}
    for i, header in enumerate(headers):
        if header == "":
            warnings.append("文件表头第 %d 列是空名（行尾多余分隔符），已跳过（金样证明该列不进时序）"
                            % (i + 1))
            continue
        if i in used:
            continue
        if header in ignore_exact or _header_key(header) in ignore_keys:
            warnings.append("文件表头列 %r 在配置 XML 里 DataSens=0（忽略），跳过不进时序" % header)
            continue
        raise ConvertError("文件表头列 %r 在配置 XML 里没有对映（fail-closed）"
                           % header, headers=headers[:12])
    return date_col, columns, warnings


def _choose_date_format(rows: list[list[str]], date_col: int,
                        explicit: Optional[str]) -> str:
    if explicit:
        # 显式格式不做整列预检：记录循环会按文件行号逐行校验并精确报错
        return explicit
    survivors = []
    for cand in _DATE_FORMAT_CANDIDATES:
        try:
            parsed = [datetime.strptime(row[date_col], cand) for row in rows]
        except ValueError:
            continue
        survivors.append((cand, parsed))
    if not survivors:
        raise ConvertError("日期列无法用任何内建格式解析（样例 %r）；请用 --date-format 显式指定"
                           % (rows[0][date_col] if rows else ""))
    if len(survivors) > 1:
        first = survivors[0][1]
        for cand, parsed in survivors[1:]:
            if parsed != first:
                raise ConvertError(
                    "日期格式有歧义（%r 与 %r 都能整列解析但结果不同）；请用 --date-format 显式指定"
                    % (survivors[0][0], cand))
    return survivors[0][0]


def _ticks(dt: datetime) -> int:
    delta = dt - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 10_000_000 + delta.microseconds * 10


def _fmt_value(text: str, line_no: int, header: str) -> str:
    """金样口径：纯十进制文本 → round 2 位小数（half-up 最优近似）→ 去尾零。[推断]

    只接受 ``^-?\\d+(\\.\\d+)?$`` 形状：科学计数法（1E5/1e-2）与 NaN/Inf 在入口即拒绝
    （复审 P3-2：金样值域只有普通十进制，「NaN/Inf/科学计数法拒绝」由此名实相符）。
    为什么不用 float round：Python ``round(float(t), 2)`` 在二进制 double 低于中点时
    下舍（2.885→2.88），与金样在 2537/120670 处相悖；对文本十进制做 half-up 只在
    326/120670 个中点处与金样相悖（金样 5804 个 3 位小数中点上 5478 上入 / 326 下舍，
    下舍方向信息在 3 位小数导出时已丢失，见模块头 UNKNOWN）。
    """
    stripped = text.strip()
    if not _PLAIN_DECIMAL_RE.match(stripped):
        raise ConvertError("第 %d 行列 %r 值 %r 不是纯十进制数值文本"
                           "（科学计数法/NaN/Inf 等形状按金样口径拒绝）"
                           % (line_no, header, stripped))
    try:
        dec = Decimal(stripped)
    except (InvalidOperation, ValueError) as exc:
        raise ConvertError("第 %d 行列 %r 值 %r 不是可解析数值"
                           % (line_no, header, stripped)) from exc
    if not dec.is_finite():
        raise ConvertError("第 %d 行列 %r 值 %r 是 NaN/Inf，.tim 无法表示"
                           % (line_no, header, stripped))
    try:
        quantized = dec.quantize(_TWO_DP, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ConvertError("第 %d 行列 %r 值 %r 超出可量化范围"
                           % (line_no, header, stripped)) from exc
    rendered = format(quantized, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    if rendered in ("", "-", "-0"):
        rendered = "0"
    return rendered


_DOTNET_TOKEN_MAP = {"y": {2: "%y", 4: "%Y"}, "M": {1: "%m", 2: "%m"}, "d": {1: "%d", 2: "%d"},
                     "h": {1: "%I", 2: "%I"}, "H": {1: "%H", 2: "%H"}, "m": {1: "%M", 2: "%M"},
                     "s": {1: "%S", 2: "%S"}, "t": {1: "%p", 2: "%p"}}


def _dotnet_dateformat_to_strptime(fmt: str) -> str:
    """.NET 自定义日期格式 → strptime（样本 XML 'yyyy/MM/dd HH:mm' ↔ 行 '2023/04/02 00:00'
    实测同义；其余记号按 .NET 标准语义推断，未知记号 fail-closed）。[推断]"""
    out: list[str] = []
    i = 0
    while i < len(fmt):
        ch = fmt[i]
        if ch in _DOTNET_TOKEN_MAP:
            run = 0
            while i < len(fmt) and fmt[i] == ch:
                run += 1
                i += 1
            if ch == "y":
                token = _DOTNET_TOKEN_MAP["y"].get(4 if run >= 4 else (2 if run == 2 else None))
            else:
                # "f"（秒的小数位）不翻译：strptime %f 是变宽语义，与 .NET 定宽 f 记号
                # 有歧义，走下面 isalpha 分支 fail-closed（复审 P3-6：删掉不可达死分支）
                token = _DOTNET_TOKEN_MAP[ch].get(min(run, 2))
            if token is None:
                raise ConvertError("XML DateTimeFormat 记号 %r 无法翻译成解析格式"
                                   % (ch * run), format=fmt)
            out.append(token)
        elif ch.isalpha():
            raise ConvertError("XML DateTimeFormat 含无法识别的记号 %r（fail-closed）"
                               % ch, format=fmt)
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _layout(path: Path, config_xml: Optional[Path], encoding: Optional[str],
            date_format: Optional[str]) -> SourceLayout:
    warnings: list[str] = []
    settings = parse_config_xml(config_xml) if config_xml is not None else None
    xml_encoding = settings.encoding if settings is not None else None

    if encoding:
        # 显式 --encoding 权威：失败即报错，不回退。
        text, decoded_encoding, _ = _decode_input(path, encoding)
    elif xml_encoding:
        try:
            text, decoded_encoding, _ = _decode_input(path, xml_encoding)
        except ConvertError:
            # 生成的按塔 XML 把 SelectedEncoding 固定成模板值（US-ASCII），中文
            # Windows 导出的 GBK 文本会被它拒绝。此时按文件实际字节识别（BOM →
            # UTF-8 → GB18030），并把「XML 声明与文件不符」写进 warnings，不静默。
            text, decoded_encoding, auto_warning = _decode_input(path, None)
            warnings.append(
                "源文件无法按 XML SelectedEncoding=%s 解码，已按实际编码 %s 读取；"
                "请核对该塔配置 XML 是否与 tim 导出口径一致"
                % (xml_encoding, decoded_encoding))
            if auto_warning:
                warnings.append(auto_warning)
    else:
        text, decoded_encoding, auto_warning = _decode_input(path, None)
        if auto_warning:
            warnings.append(auto_warning)
    lines = text.splitlines()

    if config_xml is not None:
        # 编码口径已在上面的解码阶段定稿（显式 > XML 声明 > 自动识别）；
        # layout.encoding 只记录**实际**使用的编码，供第二遍解码复用。
        enc = encoding or decoded_encoding
        if enc.lower().replace("-", "") == "usascii":
            enc = "ascii"
        if encoding and settings.encoding and \
                encoding.lower().replace("-", "") != settings.encoding.lower().replace("-", ""):
            warnings.append("--encoding %r 覆盖了 XML SelectedEncoding=%r" % (encoding, settings.encoding))
        sep = settings.separator
        if sep is None:
            raise ConvertError("配置 XML Separator 代码未实测（只支持 4=Tab）")
        if settings.header_line1 is None or settings.first_data_line1 is None:
            raise ConvertError("配置 XML 缺 HeaderLineNumber/FirstDataLineNumber")
        header_idx = settings.header_line1 - 1
        first_data_idx = settings.first_data_line1 - 1
        if header_idx < 0 or header_idx >= len(lines):
            raise ConvertError("XML HeaderLineNumber=%d 越界（文件 %d 行）"
                               % (settings.header_line1, len(lines)))
        headers = [f.strip() for f in lines[header_idx].split(sep)]
        date_col, columns, xml_warnings = _xml_columns(settings, headers)
        warnings.extend(xml_warnings)
        fmt = date_format or (
            _dotnet_dateformat_to_strptime(settings.date_time_format)
            if settings.date_time_format else "")
        layout = SourceLayout(enc, text, sep, header_idx, first_data_idx, headers,
                              date_col, columns, fmt or "", warnings)
        if not fmt:
            # XML 没给格式时退回内建候选识别（与无 XML 同口径）
            data_rows = [[f.strip() for f in ln.split(sep)] for ln in lines[first_data_idx:] if ln.strip()]
            layout.date_time_format = _choose_date_format(data_rows, date_col, None)
            warnings.append("XML 未提供 DateTimeFormat，日期格式按表头数据识别")
        return layout

    # 无 XML：自动识别
    enc = encoding or decoded_encoding
    header_idx, header_line = _find_header(lines)
    sep = _detect_separator(header_line)
    headers = [f.strip() for f in header_line.split(sep)]
    date_col, columns, auto_warnings, ignored = _auto_columns(headers, header_idx)
    warnings.extend(auto_warnings)
    data_rows = [[f.strip() for f in ln.split(sep)] for ln in lines[header_idx + 1:] if ln.strip()]
    fmt = _choose_date_format(data_rows, date_col, date_format)
    return SourceLayout(enc, text, sep, header_idx, header_idx + 1, headers,
                        date_col, columns, fmt, warnings, ignored)


def is_internal_tim(path) -> bool:
    """MUP 内部 .tim：首 64 字节含 b"VERSION2.0"。读不到按非内部处理（fail-closed 到文本路径）。"""
    if not path:
        return False
    try:
        with open(path, "rb") as fh:
            return b"VERSION2.0" in fh.read(64)
    except OSError:
        return False


def convert(input_path, output_path, config_xml=None, encoding=None,
            date_format=None, timezone=None, *, height=None, out_dir=None,
            missing="fail", dry_run=False) -> dict:
    """Windographer tim.txt → 内部 .tim。

    单高度组 + ``output_path`` → 写该文件；多高度组 → 必须给 ``out_dir``
    （每组一个 ``<stem>_h<height>.tim``）或用 ``height=`` 选一组写 ``output_path``。
    返回报告 dict（含 PROVENANCE 证据分级、逐组行数与 sha256）。
    只读输入；``dry_run=True`` 时不写任何文件。
    """
    if timezone is not None:
        raise ConvertError(
            "时区换算在 MUP 金样中零观测（ticks=墙钟直写，60335 行零差异），"
            "按别的口径转换没有证据，禁止猜（UNKNOWN）；如确需换算请先人工取证")
    if missing not in ("fail", "skip-record"):
        raise ConvertError("missing 只支持 fail / skip-record", got=missing)

    input_path = Path(input_path)
    if not input_path.is_file():
        raise ConvertError("输入文件不存在: %s" % input_path)
    layout = _layout(input_path, Path(config_xml) if config_xml else None,
                     encoding, date_format)

    text_lines = layout.text.splitlines()
    sep = layout.separator
    groups: dict[float, list[tuple[int, list[tuple[int, str]]]]] = {}
    group_sens: dict[float, list[tuple[int, str]]] = {}
    for col, sens, h in layout.columns:
        group_sens.setdefault(h, []).append((col, sens, layout.headers[col]))
    # 复审 P3-4：同一高度组内重复 DataSens（如 Anem_50m + Gust_50m 都是 44）→ fail-closed：
    # MUP 一个 ticks 只能存一个值，取哪条无金样证据，禁止静默二选一。
    for h, cols in sorted(group_sens.items()):
        dupes = sorted({sens for _c, sens, _hd in cols
                        if [s for _c2, s, _h2 in cols].count(sens) > 1})
        if dupes:
            detail = "; ".join(
                "%d ← %s" % (sens, ", ".join(repr(hd) for _c, s2, hd in cols if s2 == sens))
                for sens in dupes)
            raise ConvertError(
                "高度 %g 组内 DataSens 重复（%s）：一个 ticks 只能存一个值，"
                "无法无歧义写入（fail-closed）；请用按塔配置 XML 精确指定唯一通道"
                % (h, detail))
    seen_ticks: dict[float, set[int]] = {h: set() for h in group_sens}
    last_tick: dict[float, Optional[int]] = {h: None for h in group_sens}
    skipped_records = 0
    blank_lines = 0
    records_total = 0

    for line_no in range(layout.first_data_idx, len(text_lines)):
        line = text_lines[line_no]
        if not line.strip():
            blank_lines += 1
            continue
        fields = [f.strip() for f in line.split(sep)]
        if len(fields) > len(layout.headers):
            raise ConvertError(
                "第 %d 行有 %d 个字段，超过表头 %d 个（错位？）"
                % (line_no + 1, len(fields), len(layout.headers)))
        try:
            dt = datetime.strptime(fields[layout.date_col], layout.date_time_format)
        except (ValueError, IndexError) as exc:
            raise ConvertError("第 %d 行日期 %r 无法按 %s 解析: %s"
                               % (line_no + 1,
                                  fields[layout.date_col] if layout.date_col < len(fields) else "(缺)",
                                  layout.date_time_format, exc)) from exc
        ticks = _ticks(dt)
        for h, cols in group_sens.items():
            pairs = []
            drop = False
            for col, sens, header in cols:
                raw = fields[col] if col < len(fields) else ""
                if raw == "":
                    if missing == "fail":
                        raise ConvertError(
                            "第 %d 行列 %r 是空值（缺测）。金样中缺测行的内部编码无法取证"
                            "（UNKNOWN），默认 fail-closed；确认可丢弃请加 --missing skip-record"
                            % (line_no + 1, header),
                            line_no=line_no + 1, header=header)
                    drop = True
                    break
                pairs.append((sens, _fmt_value(raw, line_no + 1, header)))
            if drop:
                skipped_records += 1
                continue
            if ticks in seen_ticks[h]:
                raise ConvertError(
                    "第 %d 行时间戳 %s 在高度 %g 组内重复（MUP 时序一个 ticks 只能存一个值）"
                    % (line_no + 1, fields[layout.date_col], h))
            prev = last_tick[h]
            if prev is not None and ticks < prev:
                # 复审 P3-5：金样时序 ticks 严格递增，乱序输入没有金样口径 → fail-closed
                raise ConvertError(
                    "第 %d 行时间戳 %s 早于高度 %g 组内前一记录（乱序，非严格递增）；"
                    "请先按时间排序源文件（fail-closed）"
                    % (line_no + 1, fields[layout.date_col], h))
            seen_ticks[h].add(ticks)
            last_tick[h] = ticks
            groups.setdefault(h, []).append((ticks, pairs))
            records_total += 1

    if not groups:
        raise ConvertError("没有解析出任何数据行（首数据行=%d）" % (layout.first_data_idx + 1))

    # --- 输出落点 -------------------------------------------------------------
    if height is not None:
        height = float(height)
        if height not in groups:
            raise ConvertError("输入里没有高度 %g 的数据组（现有: %s）"
                               % (height, ", ".join("%g" % h for h in sorted(groups))))
        groups = {height: groups[height]}
    outputs: list[dict] = []
    if dry_run:
        targets: list[tuple[Optional[Path], float]] = [(None, h) for h in groups]
    elif out_dir:
        out_dir = Path(out_dir)
        stem = input_path.stem
        targets = [(out_dir / ("%s_h%g.tim" % (stem, h)), h) for h in groups]
    elif output_path and len(groups) == 1:
        targets = [(Path(output_path), next(iter(groups)))]
    elif output_path:
        raise ConvertError(
            "输入含 %d 个高度组（%s），单个 --output 无法表示；请用 --out-dir 或 --height 选一组"
            % (len(groups), ", ".join("%g" % h for h in sorted(groups))))
    else:
        raise ConvertError("需要 --output（单高度组）或 --out-dir（多高度组）")

    for target, h in targets:
        payload = render_tim(groups[h])
        entry = {
            "height": h,
            "records": len(groups[h]),
            "sha256": hashlib.sha256(payload).hexdigest().upper(),
            "first_ticks": groups[h][0][0],
            "last_ticks": groups[h][-1][0],
            "bytes": len(payload),
        }
        if target is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            entry["path"] = str(target)
        outputs.append(entry)

    return {
        "ok": True,
        "input": str(input_path),
        "input_sha256": hashlib.sha256(input_path.read_bytes()).hexdigest().upper(),
        "provenance": dict(PROVENANCE),
        "encoding": layout.encoding,
        "separator": "TAB" if sep == "\t" else repr(sep),
        "date_format": layout.date_time_format,
        "columns": [
            {"header": layout.headers[col], "data_sens": sens, "height": h}
            for col, sens, h in layout.columns
        ],
        # 无 XML 时被识别为非风通道而忽略的列（审计用：报告里能看出丢了哪些列）
        "ignored_columns": [
            {"position": i + 1, "header": header, "family": family}
            for i, header, family in layout.ignored_columns
        ],
        "heights": sorted(groups),
        "records_total": records_total,
        "blank_lines": blank_lines,
        "missing": {"policy": missing, "skipped_records": skipped_records},
        "outputs": outputs,
        "warnings": layout.warnings,
    }


# --- CLI ---------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Windographer *-tim.txt → MUP 内部 .tim（VERSION2.0）转换器")
    p.add_argument("--input", required=True, help="Windographer tim.txt")
    p.add_argument("--config-xml", help="按塔配置 XML（列映射/高度/日期格式/编码）")
    p.add_argument("--output", help="输出 .tim（单高度组）")
    p.add_argument("--out-dir", help="输出目录（多高度组时每组一个 <stem>_h<height>.tim）")
    p.add_argument("--height", type=float, help="只转换指定高度的组（写 --output）")
    p.add_argument("--encoding",
                   help="输入编码（缺省按 BOM / UTF-8 / GB18030 自动识别；"
                        "显式值优先于 XML SelectedEncoding，失败不回退）")
    p.add_argument("--date-format", help="日期格式（strptime 句法；默认自动识别）")
    p.add_argument("--missing", default="fail", choices=["fail", "skip-record"],
                   help="缺测策略：fail（默认，报错） / skip-record（整行丢弃并计数）")
    p.add_argument("--timezone", help="时区换算：无金样证据，任何值都会被拒绝（fail-closed）")
    p.add_argument("--dry-run", action="store_true", help="只解析与报告，不写文件")
    p.add_argument("--json", action="store_true", help="输出 JSON 报告")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        report = convert(
            args.input, args.output, config_xml=args.config_xml,
            encoding=args.encoding, date_format=args.date_format,
            timezone=args.timezone, height=args.height, out_dir=args.out_dir,
            missing=args.missing, dry_run=args.dry_run)
    except ConvertError as exc:
        if args.json:
            print(json.dumps({"ok": False, **exc.to_dict()}, ensure_ascii=False, indent=2))
        else:
            print("[FAIL] " + exc.message)
            for key, value in exc.detail.items():
                print("  %s: %s" % (key, value))
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("[OK] %s → %d 个高度组 / %d 行" % (
            report["input"], len(report["heights"]), report["records_total"]))
        for out in report["outputs"]:
            print("  h=%g records=%d sha256=%s%s" % (
                out["height"], out["records"], out["sha256"][:16],
                (" → " + out["path"]) if out.get("path") else " (dry-run)"))
        for w in report["warnings"]:
            print("  warn: " + w)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
