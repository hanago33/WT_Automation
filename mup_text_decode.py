# encoding: utf-8
"""项目输入文本解码的唯一 owner。

中文 Windows 上，用户/工具导出的项目文本（Windographer ``*-tim.txt``、CFT 信息、
TI/TISD 表、粗糙度索引等）可能是 UTF-8（常带 BOM），也可能是 GBK/GB18030。
此前各读取点各写一套：严格 ``utf-8`` 的遇到 ANSI（GBK）文本直接抛
``'utf-8' codec can't decode byte 0xb0``；``errors="ignore"``/``"replace"`` 的
则静默吞字或改字（中文列名变 U+FFFD、名称被截断），错误更隐蔽。

本模块提供唯一识别口径：

1. UTF-8 BOM → 按 ``utf-8`` 解码（BOM 已剥离，不污染首列）；
   UTF-16/UTF-32 BOM → 按声明解码；
2. 显式指定编码时**只按显式解码，不回退**（调用方已经做了决定；失败即报错）；
3. 未显式指定时：严格 UTF-8 → （近 ASCII 且非 ASCII 字节只有 Latin-1 单位
   符号时按 cp1252/latin-1）→ 严格 GB18030；命中 GB18030 时返回提示串，
   调用方应把它放进回执/日志，让「按 GBK 读了」可见而不是静默；
4. 全部失败 → ``TextDecodeError``，消息列出尝试过的编码，绝不 ``errors="replace"``。

写入侧口径不变：本工具自产文本一律 UTF-8（JSON/XML/TSV 等）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

__all__ = [
    "AUTO_ENCODINGS",
    "TextDecodeError",
    "decode_bytes_auto",
    "read_text_auto",
]

# 自动识别顺序：先 UTF-8（无 BOM 的现代导出），再 GB18030（GBK 超集）。
# 两者之间先认「近 ASCII + Latin-1 单位符号」文本（见 _looks_like_latin1_symbols）：
# Windographer 表头的 ``[°]`` 是单字节 0xB0，GB18030 却会把 ``0xB0 0x5D`` 组成
# 「癞」——解码"成功"但字符已被改坏，列名对映必然失败（内网 2026-11-26 实测）。
AUTO_ENCODINGS = ("utf-8", "gb18030")

# 单位/符号括号里常见的 Latin-1 字节：° ± ² ³ µ · ¼ ½ ¾。
# 只认这一小组，是为了不把真正的中文 GBK 文本误判成 Latin-1：GBK/GB18030 的
# 汉字字节对会带出集合之外的字节（第一个汉字就有），预检直接否决。
_LATIN1_SYMBOL_BYTES = frozenset({0xB0, 0xB1, 0xB2, 0xB3, 0xB5, 0xB7,
                                  0xBC, 0xBD, 0xBE})
# 符号字节数量上限：表头里的单位符号只有个位数～几十个；超过即视为正常中文文本。
_LATIN1_SYMBOL_MAX = 64
_ASCII_BYTES = bytes(range(0x80))

_WARNING_GB18030 = (
    "文件不是 UTF-8，已按 gb18030 解码（中文 Windows 下常见的 GBK 文本）；"
    "如需固定口径请显式指定编码"
)

_WARNING_LATIN1_SYMBOLS = (
    "文件是近 ASCII 文本，非 ASCII 字节只有 Latin-1 单位符号（如 °）；已按 %s 解码"
    "（优先于 GB18030：0xB0 在 GB18030 里会与后一个字节组成汉字，"
    "如 0xB0 0x5D → 「癞」，解码不报错但字符已被改坏）；如需固定口径请显式指定编码"
)


def _looks_like_latin1_symbols(raw: bytes) -> bool:
    """近 ASCII 文本、非 ASCII 字节只有 Latin-1 单位符号（如 ``0xB0`` = °）。

    只作**自动识别**的判据（显式编码仍权威）：真正的 GBK/GB18030 中文文本会带出
    符号集之外的字节，因此不会被误判；而 `[°]` 这类表头在 GB18030 里可能恰好是
    合法双字节（``B0 5D`` → 「癞」），必须先按 Latin-1 认。

    用 ``bytes.translate`` 在 C 层筛非 ASCII 字节：tim 源文本可达上百 MB，
    不能用 Python 逐字节循环。
    """
    non_ascii = raw.translate(None, _ASCII_BYTES)
    if not non_ascii or len(non_ascii) > _LATIN1_SYMBOL_MAX:
        return False
    return set(non_ascii) <= _LATIN1_SYMBOL_BYTES


class TextDecodeError(Exception):
    """无法按显式/自动识别口径解码文本。``tried`` 记录实际尝试过的编码。"""

    def __init__(self, message: str, *, path: Optional[str] = None,
                 tried: tuple = (), explicit: Optional[str] = None):
        super().__init__(message)
        self.message = message
        self.path = path
        self.tried = tuple(tried)
        self.explicit = explicit


def _bom_encoding(raw: bytes) -> Optional[str]:
    """按 BOM 返回声明编码（None = 无 BOM）。UTF-8 BOM 用 utf-8 解（BOM 先剥离）。"""
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8"
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return "utf-32"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    return None


def _decode_strict(raw: bytes, encoding: str, *, truncated: bool):
    """严格解码；``truncated`` 时容忍末尾被截断的单个多字节字符（前缀读取用）。"""
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError as exc:
        # 前缀读取可能在多字节字符中间截断：只裁掉错误起点（≤4 字节）后重试一次。
        if truncated and exc.start >= len(raw) - 4:
            try:
                return raw[:exc.start].decode(encoding)
            except UnicodeDecodeError:
                pass
        raise


def decode_bytes_auto(raw: bytes, explicit: Optional[str] = None, *,
                      path: Optional[str] = None,
                      truncated: bool = False) -> tuple[str, str, Optional[str]]:
    """解码文本字节，返回 ``(text, encoding, warning)``。

    ``encoding`` 是实际使用的编码名；``warning`` 只在自动回退到 GB18030 时非空
    （调用方应写入回执/日志）。显式编码失败或自动识别均失败时抛
    ``TextDecodeError``。``truncated=True`` 表示 ``raw`` 只是文件前缀，允许末尾
    多字节字符被截断。
    """
    raw = bytes(raw)
    bom = _bom_encoding(raw)

    if explicit:
        payload = raw[3:] if bom == "utf-8" else raw
        if bom == "utf-8" and explicit.lower().replace("-", "") in ("ascii", "usascii"):
            # 旧口径兼容：有 UTF-8 BOM 时 ascii 显式值实际按 UTF-8 读
            explicit = "utf-8"
        try:
            return _decode_strict(payload, explicit, truncated=truncated), explicit, None
        except (UnicodeDecodeError, LookupError) as exc:
            raise TextDecodeError(
                "文件无法按指定编码 %s 解码: %s" % (explicit, exc),
                path=path, tried=(explicit,), explicit=explicit) from exc

    if bom:
        payload = raw[3:] if bom == "utf-8" else raw
        try:
            return _decode_strict(payload, bom, truncated=truncated), bom, None
        except UnicodeDecodeError as exc:
            raise TextDecodeError(
                "文件带 %s BOM，但无法按该编码解码: %s" % (bom, exc),
                path=path, tried=(bom,), explicit=None) from exc

    first_error: Optional[UnicodeDecodeError] = None
    try:
        text = _decode_strict(raw, "utf-8", truncated=truncated)
    except UnicodeDecodeError as exc:
        first_error = exc
    else:
        return text, "utf-8", None

    # 近 ASCII + Latin-1 单位符号（Windographer 表头 [°] 存成单字节 0xB0）：
    # 必须先按 cp1252/latin-1 认。GB18030 对 ``0xB0 0x5D`` 也会「成功」解成
    # 「癞」，所以「能解码」不能证明码页正确（2026-11-26 内网气象步实测）。
    if _looks_like_latin1_symbols(raw):
        for encoding in ("cp1252", "latin-1"):
            try:
                text = _decode_strict(raw, encoding, truncated=truncated)
            except UnicodeDecodeError:
                continue
            return text, encoding, _WARNING_LATIN1_SYMBOLS % encoding

    for encoding in AUTO_ENCODINGS[1:]:
        try:
            text = _decode_strict(raw, encoding, truncated=truncated)
        except UnicodeDecodeError as exc:
            if first_error is None:
                first_error = exc
            continue
        return text, encoding, _WARNING_GB18030

    raise TextDecodeError(
        "无法识别文本编码：已尝试 %s 均失败（首个错误: %s）"
        % (" / ".join(AUTO_ENCODINGS), first_error),
        path=path, tried=AUTO_ENCODINGS, explicit=None)


def read_text_auto(path, explicit: Optional[str] = None, *,
                   max_bytes: Optional[int] = None) -> tuple[str, str, Optional[str]]:
    """读取文本文件，返回 ``(text, encoding, warning)``（口径见模块说明）。

    ``max_bytes`` 只读文件前缀（表头/元信息探测用）；末尾被截断的多字节字符会被
    容忍，不影响已读到的内容。
    """
    file_path = Path(path)
    if max_bytes is None:
        raw = file_path.read_bytes()
        truncated = False
    else:
        # 只读前缀：tim 文本可达上百 MB，表头探测不能把整个文件读进内存。
        limit = max(int(max_bytes), 0)
        with open(file_path, "rb") as fh:
            raw = fh.read(limit + 4)
        truncated = len(raw) > limit
        if truncated:
            raw = raw[:limit]
    return decode_bytes_auto(raw, explicit, path=str(file_path), truncated=truncated)
