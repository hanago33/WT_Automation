# encoding: utf-8
"""平台自动模式 00-原始输入 气象数据解析与规范化。

平台气象数据与既有手工输入有两处差异：

1. 订正后测风塔时序在订正 ZIP 的 ``相关性法/`` 目录下，文本只有列头行
   （如 ``time\\tspeed_160m\\tdirection_160m\\tspeed_160m_corrected``），
   没有 Windographer 的 13 行表头。这里只取 ``time``、``speed_*_corrected``、
   ``direction_*`` 三列，输出规范的 tim 文本。
2. 湍流强度矩阵与湍流相对标准差矩阵内容格式一致，但文件名前缀来自原始
   测风数据文件名（不固定），只能按文件名关键字识别；输出为 builder 可识别
   的 ``<塔>-...-TI.txt`` / ``<塔>-...-TISD.txt``（内容原样保留）。

输出目录（位于 ``00-原始输入`` 内，供 ``wt_input_package_builder`` 扫描）::

    <raw_root>/平台解析/气象数据/<塔>/
        <塔>-<起>-<止>-<高>m-tim.txt
        <塔>-<起>-<止>-<高>m-TI.txt
        <塔>-<起>-<止>-<高>m-TISD.txt

支持两类来源：已解压目录（平台作业 ``平台文件/订正测风数据/相关性法/``）
与 ZIP 压缩包（如手工放入的订正 ZIP）。重复执行时先清空本模块输出目录，
不改动原始文件。经纬度/海拔暂缺时 tim 表头写 0 占位并在报告中记录。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

PARSED_ROOT_NAME = "平台解析"
PARSED_WEATHER_DIR_NAME = "气象数据"
PREFERRED_CORRECTION_METHOD = "相关性法"

_PLATFORM_MAST_TOKEN_RE = re.compile(r"^[A-Za-z0-9#][A-Za-z0-9#_-]{0,31}$")
_DATE_RANGE_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{6})[-_]((?:19|20)\d{6})(?!\d)")
_HEIGHT_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)m(?![A-Za-z/])", re.IGNORECASE)
_DT_FORMATS = (
    "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M",
    "%Y.%m.%d %H:%M:%S", "%Y.%m.%d %H:%M",
)
_CORRECTED_MARKERS = (
    ".txt湍流矩阵", "_订正后数据", "湍流矩阵",
    "湍流强度矩阵", "湍流相对标准差矩阵",
)
_TISD_NAME_MARKERS = ("湍流相对标准差矩阵", "相对标准差矩阵", "relative_sd_matrix")
_TI_NAME_MARKERS = ("湍流强度矩阵", "intensity_matrix")
_GENERIC_PARENT_NAMES = {
    "平台文件", "湍流矩阵", "订正测风数据", "相关性法", "比例法",
    "平台解析", "气象数据", PARSED_ROOT_NAME,
}


@dataclass
class _ByteSource:
    """待解析的文本来源（磁盘文件或 ZIP 内成员）。"""

    name: str
    rel: str
    read: Callable[[], bytes]
    is_zip_member: bool = False
    zip_path: str = ""
    member: str = ""
    disk_path: str = ""

    def sort_key(self) -> tuple:
        return (self.rel.lower(), self.zip_path.lower(), self.member.lower())


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin-1"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return data.decode("utf-8", errors="replace")


def _parse_dt(text: str) -> Optional[datetime]:
    value = str(text or "").strip()
    for fmt in _DT_FORMATS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _split_line(line: str) -> list[str]:
    if "\t" in line:
        return [cell.strip() for cell in line.split("\t")]
    if "," in line:
        return [cell.strip() for cell in line.split(",")]
    if ";" in line:
        return [cell.strip() for cell in line.split(";")]
    return [cell for cell in re.split(r"\s+", line.strip()) if cell]


def _height_from_text(text: str) -> Optional[float]:
    for match in _HEIGHT_RE.finditer(str(text or "")):
        try:
            value = float(match.group(1))
        except ValueError:
            continue
        if value > 0:
            return value
    return None


def _fmt_number(value: float) -> str:
    return "{:g}".format(float(value))


def _date_range_from_name(name: str) -> tuple[str, str]:
    match = _DATE_RANGE_RE.search(os.path.basename(str(name or "")))
    if not match:
        return "", ""
    return match.group(1), match.group(2)


def tower_from_source_name(name: str) -> str:
    """从平台原始文件名前缀解析测风塔标识（前缀不固定，不能写死）。

    例：
      010410-20251201-20261201-完整年_订正后数据-相关性法-平风年.txt -> 010410
      010410-20251201-20261201-完整年.txt湍流矩阵-...-湍流强度矩阵.txt -> 010410
      1#湍流矩阵-湍流强度矩阵.txt -> 1#
      LD32459-20251201-20261201-完整年.txt... -> LD32459
    """
    base = os.path.basename(str(name or "").replace("\\", "/"))
    stem = base[:-4] if base.lower().endswith(".txt") else base
    low = stem.lower()
    if low in ("intensity_matrix", "relative_sd_matrix"):
        return ""
    for marker in _CORRECTED_MARKERS:
        index = stem.find(marker)
        if index > 0:
            stem = stem[:index]
            break
    if stem.lower().endswith(".txt"):
        stem = stem[:-4]
    match = _DATE_RANGE_RE.search(stem)
    if match:
        prefix = stem[:match.start()]
    else:
        prefix = re.split(r"[-_\s]+", stem)[0] if stem else ""
    prefix = prefix.strip(" ._-")
    if not prefix or not _PLATFORM_MAST_TOKEN_RE.match(prefix):
        return ""
    return prefix


def _safe_token(token: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(token or ""))
    cleaned = cleaned.strip(" .")
    return cleaned or "tower"


def _fmt_header_height(height: Optional[float]) -> str:
    return "{} m".format(_fmt_number(height)) if height is not None else ""


def _output_stem(tower: str, start: str, end: str,
                 height: Optional[float]) -> str:
    parts = [_safe_token(tower)]
    if start and end:
        parts.extend([start, end])
    if height is not None:
        parts.append("{}m".format(_fmt_number(height)))
    return "-".join(parts)


def _relative(path: Path | str, root: Path | str) -> str:
    try:
        return os.path.relpath(str(path), str(root)).replace("\\", "/")
    except ValueError:
        return os.path.basename(str(path))


# ---------------------------------------------------------------------------
# 文件/ZIP 来源枚举
# ---------------------------------------------------------------------------
def _is_parsed_output(path: Path, raw_root: Path) -> bool:
    try:
        rel = path.resolve().relative_to(raw_root.resolve())
    except (OSError, ValueError):
        return False
    return bool(rel.parts) and rel.parts[0] == PARSED_ROOT_NAME


def _iter_disk_files(raw_root: Path, suffixes: tuple = (".txt",)):
    for dirpath, dirnames, filenames in os.walk(str(raw_root)):
        dirnames[:] = sorted(
            name for name in dirnames if not name.startswith("."))
        current = Path(dirpath)
        if _is_parsed_output(current, raw_root):
            dirnames[:] = []
            continue
        for filename in sorted(filenames):
            if filename.startswith("~$"):
                continue
            if not filename.lower().endswith(suffixes):
                continue
            path = current / filename
            yield path


def _iter_raw_files(raw_root: Path, suffixes: tuple = (".txt",)):
    """递归产出 (磁盘路径, 相对路径); 跳过本模块输出目录。"""
    for path in _iter_disk_files(raw_root, suffixes):
        yield path, _relative(path, raw_root)


def _iter_zips(raw_root: Path):
    for path in _iter_disk_files(raw_root, (".zip",)):
        try:
            with zipfile.ZipFile(path) as archive:
                members = [info.filename for info in archive.infolist()
                           if not info.is_dir()]
        except (OSError, zipfile.BadZipFile):
            continue
        yield path, members


def _read_zip_member(zip_path: str, member: str) -> bytes:
    with zipfile.ZipFile(zip_path) as archive:
        return archive.read(member)


def _source_under_method(rel_or_member: str, method: str) -> bool:
    parts = [part for part in str(rel_or_member).replace("\\", "/").split("/")
             if part]
    return any(part == method for part in parts[:-1]) or (
        method in parts[-1] if parts else False)


def _collect_corrected_sources(raw_root: Path) -> list[_ByteSource]:
    method = PREFERRED_CORRECTION_METHOD
    sources: list[_ByteSource] = []
    for path, rel in _iter_raw_files(raw_root, (".txt",)):
        if not _source_under_method(rel, method):
            continue
        sources.append(_ByteSource(
            name=path.name, rel=rel,
            read=lambda p=str(path): Path(p).read_bytes(),
            disk_path=str(path)))
    for zip_path, members in _iter_zips(raw_root):
        for member in members:
            if not member.lower().endswith(".txt"):
                continue
            if not _source_under_method(member, method):
                continue
            sources.append(_ByteSource(
                name=os.path.basename(member),
                rel="{}!{}".format(_relative(zip_path, raw_root), member),
                read=lambda p=str(zip_path), m=member: _read_zip_member(p, m),
                is_zip_member=True, zip_path=str(zip_path), member=member))
    sources.sort(key=lambda item: item.sort_key())
    return sources


def _classify_turbulence_name(name: str) -> str:
    """返回 'tisd' / 'ti' / ''（只看文件名，不依赖固定前缀）。"""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    stem = base[:-4] if base.lower().endswith(".txt") else base
    low = stem.lower()
    for marker in _TISD_NAME_MARKERS:
        if marker in low:
            return "tisd"
    if re.search(r"(?:^|[._\s-])tisd(?:$|[._\s-])", low):
        return "tisd"
    for marker in _TI_NAME_MARKERS:
        if marker in low:
            return "ti"
    if re.search(r"(?:^|[._\s-])ti(?:$|[._\s-])", low):
        return "ti"
    return ""


def _is_generic_matrix_name(name: str) -> bool:
    low = os.path.basename(str(name or "").replace("\\", "/")).lower()
    return low in ("intensity_matrix.txt", "relative_sd_matrix.txt")


def _collect_matrix_sources(raw_root: Path) -> list[_ByteSource]:
    sources: list[_ByteSource] = []
    for path, rel in _iter_raw_files(raw_root, (".txt",)):
        kind = _classify_turbulence_name(path.name)
        if not kind:
            continue
        # 仅接受 TI/TISD 标记；避免把平台订正 tim 误判。
        if _is_corrected_raw_name(path.name):
            continue
        sources.append(_ByteSource(
            name=path.name, rel=rel,
            read=lambda p=str(path): Path(p).read_bytes(),
            disk_path=str(path)))
    for zip_path, members in _iter_zips(raw_root):
        for member in members:
            if not member.lower().endswith(".txt"):
                continue
            base = os.path.basename(member)
            if _is_corrected_raw_name(base):
                continue
            if not _classify_turbulence_name(base):
                continue
            sources.append(_ByteSource(
                name=base,
                rel="{}!{}".format(_relative(zip_path, raw_root), member),
                read=lambda p=str(zip_path), m=member: _read_zip_member(p, m),
                is_zip_member=True, zip_path=str(zip_path), member=member))
    sources.sort(key=lambda item: item.sort_key())
    return sources


def _is_corrected_raw_name(name: str) -> bool:
    low = os.path.basename(str(name or "")).lower()
    if "_订正后数据" in low or "订正后数据" in low:
        return True
    return False


# ---------------------------------------------------------------------------
# TIM 解析（平台订正数据：只有列头行）
# ---------------------------------------------------------------------------
def _find_tim_columns(cells: list[str]) -> dict:
    lower = [str(cell or "").strip().lower() for cell in cells]
    result = {"time": -1, "speed_corrected": -1, "speed": -1, "direction": -1}

    for index, name in enumerate(lower):
        if result["time"] < 0 and (
                name in ("time", "date/time", "datetime", "timestamp",
                         "时间", "日期时间")
                or "date/time" in name or "时间" in name):
            result["time"] = index
            break
    # 优先 "corrected" 的订正风速列
    for index, name in enumerate(lower):
        if index == result["time"] or "direction" in name or "风向" in name:
            continue
        if "correct" in name or "订正" in name:
            if (result["speed_corrected"] < 0
                    or "speed" in name or "ws" in name or "风速" in name
                    or "anem" in name):
                if result["speed_corrected"] < 0 or any(
                        token in name for token in ("speed", "ws", "风速", "anem")):
                    result["speed_corrected"] = index
    for index, name in enumerate(lower):
        if index == result["time"]:
            continue
        if result["direction"] < 0 and (
                "direction" in name or "风向" in name
                or re.search(r"(?:^|[_\s-])wd(?:$|[_\s-])", name)
                or re.search(r"(?:^|[_\s-])dir(?:$|[_\s-])", name)):
            result["direction"] = index
    for index, name in enumerate(lower):
        if index in (result["time"], result["direction"],
                     result["speed_corrected"]):
            continue
        if result["speed"] < 0 and (
                "speed" in name or "风速" in name or "anem" in name
                or re.search(r"(?:^|[_\s-])ws(?:$|[_\s-])", name)
                or "m/s" in name):
            result["speed"] = index
    return result


def _looks_like_standard_tim(text: str) -> bool:
    head = "\n".join(text.splitlines()[:25]).lower()
    return "date/time" in head and ("latitude" in head or "longitude" in head)


def parse_corrected_tim_bytes(data: bytes, source_name: str = "") -> Optional[dict]:
    """解析平台订正时序；已是标准 tim 时返回 None（由 builder 直接消费）。"""
    text = _decode_text(data)
    if _looks_like_standard_tim(text):
        return None
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    nonempty = [(index, line) for index, line in enumerate(lines)
                if line.strip()]
    if not nonempty:
        raise ValueError("文件为空")
    first_line = nonempty[0][1]
    first_cells = _split_line(first_line)
    header_present = _parse_dt(first_cells[0] if first_cells else "") is None
    warnings: list[str] = []
    if header_present:
        cells = first_cells
        columns = _find_tim_columns(cells)
        time_index = columns["time"]
        speed_corrected = columns["speed_corrected"]
        speed_index = columns["speed"]
        direction_index = columns["direction"]
        if time_index < 0:
            raise ValueError("行列头缺少 time 列：{}".format(first_line[:120]))
        if direction_index < 0:
            raise ValueError("行列头缺少 direction 列：{}".format(first_line[:120]))
        used_corrected = speed_corrected >= 0
        speed_used = speed_corrected if used_corrected else speed_index
        if speed_used < 0:
            raise ValueError("行列头缺少速度/订正速度列：{}".format(
                first_line[:120]))
        if not used_corrected:
            warnings.append("缺少 corrected 风速列，退回原始速度列")
        data_lines = [line for _, line in nonempty[1:]]
        header_cells = cells
    else:
        # 没有列头行时按平台常见列序兜底：time, speed, direction[, speed_corrected]
        cells = first_cells
        time_index = 0
        if len(cells) >= 4:
            speed_used = 3
            direction_index = 2
            used_corrected = True
        elif len(cells) >= 3:
            speed_used = 1
            direction_index = 2
            used_corrected = False
        else:
            raise ValueError("列数不足，无法识别 time/speed/direction")
        warnings.append("未找到列头行，按列顺序 time/speed/direction[/corrected] 解析")
        data_lines = [line for _, line in nonempty]
        header_cells = []

    max_index = max(time_index, speed_used, direction_index)
    rows = []
    skipped = 0
    for line in data_lines:
        parts = _split_line(line)
        if len(parts) <= max_index:
            skipped += 1
            continue
        stamp = _parse_dt(parts[time_index])
        if stamp is None:
            skipped += 1
            continue
        try:
            speed_value = float(parts[speed_used])
            direction_value = float(parts[direction_index])
        except (TypeError, ValueError):
            skipped += 1
            continue
        if not (math.isfinite(speed_value) and math.isfinite(direction_value)):
            skipped += 1
            continue
        rows.append((stamp, parts[speed_used].strip(),
                     parts[direction_index].strip()))
    if not rows:
        raise ValueError("没有可用数据行")

    height = None
    if header_present:
        if speed_used < len(header_cells):
            height = _height_from_text(header_cells[speed_used])
        if height is None and direction_index < len(header_cells):
            height = _height_from_text(header_cells[direction_index])
        if height is None:
            height = _height_from_text(first_line)
    metadata = _parse_tim_metadata(lines[:nonempty[0][0]] if header_present else [])
    return {
        "rows": rows,
        "height": height,
        "skipped": skipped,
        "metadata": metadata,
        "header_cells": header_cells,
        "used_corrected": used_corrected,
        "time_index": time_index,
        "speed_index": speed_used,
        "direction_index": direction_index,
        "warnings": warnings,
    }


def _parse_tim_metadata(lines: list[str]) -> dict:
    metadata: dict[str, Any] = {}
    for line in lines:
        stripped = str(line or "").strip()
        if not stripped:
            continue
        low = stripped.lower()
        if low.startswith("created"):
            metadata["created"] = stripped
            continue
        match = re.match(r"^Latitude\s*=\s*([NS])\s*([+-]?\d+(?:\.\d+)?)",
                         stripped, re.IGNORECASE)
        if match:
            metadata["latitude"] = float(match.group(2)) * (
                1 if match.group(1).upper() == "N" else -1)
            continue
        match = re.match(r"^Longitude\s*=\s*([EW])\s*([+-]?\d+(?:\.\d+)?)",
                         stripped, re.IGNORECASE)
        if match:
            metadata["longitude"] = float(match.group(2)) * (
                1 if match.group(1).upper() == "E" else -1)
            continue
        match = re.match(r"^Elevation\s*=\s*([+-]?\d+(?:\.\d+)?)",
                         stripped, re.IGNORECASE)
        if match:
            metadata["elevation"] = float(match.group(1))
    return metadata


def _build_standard_tim_text(parsed: dict, source_name: str) -> str:
    import wt_input_package_builder as builder

    height = parsed.get("height")
    speed_header = "Speed [m/s]"
    direction_header = "Direction [°]"
    if height is not None:
        height_text = _fmt_header_height(height)
        speed_header = "Speed {} [m/s]".format(height_text)
        direction_header = "Direction {} [°]".format(height_text)
    rows = parsed["rows"]
    tim_data = builder.TimData(
        path=source_name, encoding="utf-8",
        metadata=dict(parsed.get("metadata") or {}),
        header_cells=["Date/Time", speed_header, direction_header],
        speed_index=1, direction_index=2,
        rows=rows, height=height,
        first_dt=rows[0][0], last_dt=rows[-1][0])
    return builder.normalize_tim_text(tim_data, hub_height=None)


# ---------------------------------------------------------------------------
# 矩阵解析辅助
# ---------------------------------------------------------------------------
def _validate_matrix_bytes(data: bytes) -> int:
    text = _decode_text(data)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError("矩阵文件缺少数据行")
    try:
        rows_declared = int(lines[0].split()[0])
    except (ValueError, IndexError) as exc:
        raise ValueError("矩阵首行不是行数") from exc
    if rows_declared <= 0:
        raise ValueError("矩阵首行行数非正：{}".format(rows_declared))
    try:
        int(lines[1].split()[0])
    except (ValueError, IndexError) as exc:
        raise ValueError("矩阵数据行缺少扇区序号") from exc
    return rows_declared


def _find_matrix_tower(source: _ByteSource) -> str:
    # 1) 平台原始长文件名前缀（最可靠：原始文件名决定前缀）
    tower = tower_from_source_name(source.name)
    if tower:
        return tower
    # 2) 同目录父目录名（如 平台文件/湍流矩阵/T1/intensity_matrix.txt）
    if source.is_zip_member:
        parent = os.path.basename(os.path.dirname(source.member))
    else:
        parent = os.path.basename(os.path.dirname(source.disk_path)) \
            if source.disk_path else ""
    if parent and parent not in _GENERIC_PARENT_NAMES \
            and _PLATFORM_MAST_TOKEN_RE.match(parent):
        return parent
    # 3) 同目录 manifest.json 的 towerNo / files[].originalName
    try:
        if source.is_zip_member:
            prefix = os.path.dirname(source.member).replace("\\", "/")
            manifest_member = (prefix + "/" if prefix else "") + "manifest.json"
            data = _read_zip_member(source.zip_path, manifest_member)
        else:
            manifest_path = Path(source.disk_path).with_name("manifest.json")
            if not manifest_path.is_file():
                return ""
            data = manifest_path.read_bytes()
        payload = json.loads(_decode_text(data))
    except Exception:  # noqa: BLE001 —— 无 manifest 或损坏不影响按目录匹配
        return ""
    tower = str(payload.get("towerNo") or "").strip()
    if tower and _PLATFORM_MAST_TOKEN_RE.match(tower):
        return tower
    for item in payload.get("files") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("name") or "").strip().lower() == source.name.lower():
            tower = tower_from_source_name(str(item.get("originalName") or ""))
            if tower:
                return tower
    return ""


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def _prepare_tim_sources(raw_root: Path, output_dir: Path,
                         report: dict) -> dict[str, dict]:
    sources = _collect_corrected_sources(raw_root)
    tim_by_tower: dict[str, dict] = {}
    output_dir.mkdir(parents=True, exist_ok=True)
    for source in sources:
        try:
            parsed = parse_corrected_tim_bytes(source.read(), source.name)
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(
                "订正时序解析失败 {}：{}".format(source.rel, exc))
            continue
        if parsed is None:
            report["skipped"].append(
                {"kind": "tim", "source": source.rel,
                 "reason": "已是标准 tim，交给构建器直接处理"})
            continue
        tower = tower_from_source_name(source.name)
        if not tower:
            report["errors"].append(
                "无法从订正时序文件名解析测风塔前缀：{}".format(source.rel))
            continue
        rows = parsed["rows"]
        height = parsed.get("height")
        start = rows[0][0].strftime("%Y%m%d")
        end = (rows[-1][0] + timedelta(days=1)).strftime("%Y%m%d")
        stem = _output_stem(tower, start, end, height)
        target_dir = output_dir / _safe_token(tower)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / (stem + "-tim.txt")
        try:
            import wt_input_package_builder as builder
            text = _build_standard_tim_text(parsed, source.name)
            builder._write_text(str(target), text,
                                encoding="utf-8", newline="")
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(
                "规范 tim 生成失败 {}：{}".format(source.rel, exc))
            continue
        metadata = parsed.get("metadata") or {}
        metadata_missing = not (
            metadata.get("latitude") is not None
            and metadata.get("longitude") is not None)
        entry = {
            "tower": tower,
            "source": source.rel,
            "output": _relative(target, raw_root),
            "rows": len(rows),
            "skipped": int(parsed.get("skipped") or 0),
            "start": start,
            "end": end,
            "height": height,
            "usedCorrected": bool(parsed.get("used_corrected")),
            "metadataMissing": bool(metadata_missing),
            "warnings": list(parsed.get("warnings") or []),
        }
        if metadata_missing:
            entry["warnings"].append("原始订正数据缺经纬度，tim 表头暂写 0 占位")
        report["timFiles"].append(entry)
        report["warnings"].extend(
            "{}：{}".format(tower, item) for item in entry["warnings"])
        if parsed.get("skipped"):
            report["warnings"].append(
                "{}：跳过 {} 行无效时序数据".format(tower, parsed["skipped"]))
        if tower not in tim_by_tower:
            tim_by_tower[tower] = {
                "start": start, "end": end, "height": height,
                "stem": stem, "output": _relative(target, raw_root),
            }
        elif (tim_by_tower[tower]["start"] != start
              or tim_by_tower[tower]["end"] != end
              or tim_by_tower[tower]["height"] != height):
            report["warnings"].append(
                "测风塔 {} 存在多个订正时序文件，构建器可能按首件匹配".format(
                    tower))
    return tim_by_tower


def _prepare_matrix_sources(raw_root: Path, output_dir: Path,
                            tim_by_tower: dict[str, dict],
                            report: dict) -> None:
    sources = _collect_matrix_sources(raw_root)
    chosen: dict[tuple, dict] = {}
    for source in sources:
        kind = _classify_turbulence_name(source.name)
        if kind not in ("ti", "tisd"):
            continue
        tower = _find_matrix_tower(source)
        if not tower:
            report["errors"].append(
                "无法确定湍流矩阵所属测风塔：{}".format(source.rel))
            continue
        height = _height_from_text(source.name)
        start, end = _date_range_from_name(source.name)
        tim_info = tim_by_tower.get(tower) or {}
        if not (start and end):
            start = str(tim_info.get("start") or "")
            end = str(tim_info.get("end") or "")
        if height is None:
            height = tim_info.get("height")
        # 同塔同类型同高度只保留优先级最高的一份（平台原始长文件名优先于
        # 旧式 <塔>-TI.txt 副本）。
        priority = 0 if any(
            marker in source.name for marker in _TI_NAME_MARKERS[:1]
            + _TISD_NAME_MARKERS[:1]) else 1
        key = (tower.lower(), kind, height)
        existing = chosen.get(key)
        if existing is not None and existing["priority"] <= priority:
            report["warnings"].append(
                "忽略重复的{}矩阵：{}".format(
                    "TI" if kind == "ti" else "TISD", source.rel))
            continue
        try:
            data = source.read()
            _validate_matrix_bytes(data)
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(
                "{}矩阵解析失败 {}：{}".format(
                    "TI" if kind == "ti" else "TISD", source.rel, exc))
            continue
        stem = _output_stem(tower, start, end, height)
        chosen[key] = {
            "kind": kind, "tower": tower, "height": height,
            "start": start, "end": end, "stem": stem,
            "source": source.rel, "data": data, "priority": priority,
        }

    report["tiFiles"] = []
    report["tisdFiles"] = []
    for item in sorted(chosen.values(),
                       key=lambda entry: (entry["tower"].lower(),
                                          entry["kind"], entry["stem"])):
        tower = item["tower"]
        target_dir = output_dir / _safe_token(tower)
        target_dir.mkdir(parents=True, exist_ok=True)
        suffix = "-TI.txt" if item["kind"] == "ti" else "-TISD.txt"
        target = target_dir / (item["stem"] + suffix)
        try:
            target.write_bytes(item["data"])
        except OSError as exc:
            report["errors"].append(
                "写入{}矩阵失败 {}：{}".format(
                    "TI" if item["kind"] == "ti" else "TISD",
                    target, exc))
            continue
        entry = {
            "tower": tower,
            "source": item["source"],
            "output": _relative(target, raw_root),
            "start": item["start"],
            "end": item["end"],
            "height": item["height"],
            "bytes": len(item["data"]),
        }
        if item["kind"] == "ti":
            report["tiFiles"].append(entry)
        else:
            report["tisdFiles"].append(entry)


def prepare_platform_weather(raw_root: str | os.PathLike,
                             output_root: str | os.PathLike | None = None
                             ) -> dict:
    """解析 raw_root 下平台气象原始数据并生成规范 tim/TI/TISD。

    返回结构（全部使用相对于 raw_root 的相对路径）::

        {
          "matched": bool, "rawRoot": "<raw 目录名>", "method": "相关性法",
          "outputDir": "平台解析/气象数据",
          "timFiles": [...], "tiFiles": [...], "tisdFiles": [...],
          "skipped": [...], "warnings": [...], "errors": [...]
        }
    """
    raw = Path(raw_root)
    report: dict[str, Any] = {
        "matched": False,
        "rawRoot": raw.name or ".",
        "method": PREFERRED_CORRECTION_METHOD,
        "outputDir": _relative(
            Path(output_root) if output_root is not None else
            raw / PARSED_ROOT_NAME / PARSED_WEATHER_DIR_NAME, raw),
        "timFiles": [],
        "tiFiles": [],
        "tisdFiles": [],
        "skipped": [],
        "warnings": [],
        "errors": [],
    }
    if not raw.is_dir():
        report["errors"].append("原始输入目录不存在：{}".format(raw_root))
        return report

    corrected_sources = _collect_corrected_sources(raw)
    matrix_sources = _collect_matrix_sources(raw)
    if not corrected_sources and not matrix_sources:
        return report

    if output_root is not None:
        output_dir = Path(output_root)
    else:
        output_dir = raw / PARSED_ROOT_NAME / PARSED_WEATHER_DIR_NAME
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    report["matched"] = True
    tim_by_tower = _prepare_tim_sources(raw, output_dir, report)
    _prepare_matrix_sources(raw, output_dir, tim_by_tower, report)
    report["towers"] = sorted(
        {item["tower"] for item in report["timFiles"]}
        | {item["tower"] for item in report["tiFiles"]}
        | {item["tower"] for item in report["tisdFiles"]})
    return report


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="解析平台自动模式 00-原始输入 气象数据")
    parser.add_argument("raw_root", help="00-原始输入 目录")
    parser.add_argument("--output-root", default="",
                        help="自定义输出目录（默认 <raw_root>/平台解析/气象数据）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = parser.parse_args(argv)
    output_root = args.output_root or None
    report = prepare_platform_weather(args.raw_root, output_root=output_root)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("matched={} tim={} ti={} tisd={} warnings={} errors={}".format(
            report.get("matched"), len(report.get("timFiles") or []),
            len(report.get("tiFiles") or []),
            len(report.get("tisdFiles") or []),
            len(report.get("warnings") or []),
            len(report.get("errors") or [])))
        for error in report.get("errors") or []:
            print("ERROR:", error)
    return 0 if not report.get("errors") else 1


if __name__ == "__main__":
    sys.exit(main())
