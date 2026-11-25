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
3. 未显式指定时：严格 UTF-8 → 严格 GB18030；命中 GB18030 时返回提示串，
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
AUTO_ENCODINGS = ("utf-8", "gb18030")

_WARNING_GB18030 = (
    "文件不是 UTF-8，已按 gb18030 解码（中文 Windows 下常见的 GBK 文本）；"
    "如需固定口径请显式指定编码"
)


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
    for encoding in AUTO_ENCODINGS:
        try:
            text = _decode_strict(raw, encoding, truncated=truncated)
        except UnicodeDecodeError as exc:
            if first_error is None:
                first_error = exc
            continue
        warning = _WARNING_GB18030 if encoding != "utf-8" else None
        return text, encoding, warning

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
