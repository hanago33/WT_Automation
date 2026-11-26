# encoding: utf-8
"""PersistentComputationModel (PCM): .NET DataSet-backed element computation points.

PCM is the authoritative source of ComputationId and point geometry. Python only
builds and validates point records; all DataSet/BinaryFormatter serialization and
deserialization is delegated to :mod:`tools/mup_pcm.ps1` on Windows. The script is
read-only with respect to SQL Server and never starts Meteodyn Universe.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence
from urllib.parse import unquote

import mup_sql
import mup_weather_import as mw

__all__ = [
    "PcmPoint", "ElementPcm", "PcmError", "build_element_points", "assign_ids",
    "next_computation_id", "read_key_map", "read_max_computation_id", "read_pcm",
    "read_rows_by_element", "read_rows_from_bytes", "serialize",
    "import_result_from_error",
]

DEFAULT_SERVER = r"(localdb)\Meteodyn"
PCM_SCRIPT = Path(__file__).resolve().parent / "tools" / "mup_pcm.ps1"
COLUMN_NAMES = ("key", "subKey", "elementId", "idPoint", "labelPoint",
                "XPoint", "YPoint", "ZPoint", "HPoint", "posres", "HZCoordType")
MAX_POINTS_PER_ELEMENT = 1000
_DB_NAME = re.compile(r"^[A-Za-z0-9_]{1,64}$")


class PcmError(RuntimeError):
    """A PCM operation failed; callers must fail closed (no silent fallback)."""

    def __init__(self, message: str, code: str = mw.ImportCode.PRECONDITION) -> None:
        super().__init__(message)
        self.code = code


def import_result_from_error(exc: PcmError) -> mw.ImportResult:
    """Bridge PCM errors into the import interfaces' tagged-result algebra."""
    return mw.ImportResult(False, exc.code, str(exc))


@dataclass
class PcmPoint:
    key: str
    sub_key: str
    element_id: str
    id_point: Optional[int] = None
    label: str = ""
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    h: float = 0.0
    posres: str = "-1"
    hz_coord_type: str = "1"

    def to_dict(self) -> dict[str, Any]:
        """JSON shape consumed by tools/mup_pcm.ps1; .NET formats numeric cells."""
        return {
            "key": self.key, "subKey": self.sub_key, "elementId": self.element_id,
            "idPoint": "" if self.id_point is None else str(self.id_point),
            "labelPoint": self.label, "XPoint": self.x, "YPoint": self.y,
            "ZPoint": self.z, "HPoint": self.h, "posres": self.posres,
            "HZCoordType": self.hz_coord_type,
        }

@dataclass
class ElementPcm:
    element_id: str
    label: str
    kind: str
    points: list[PcmPoint] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"elementId": self.element_id, "label": self.label,
                "kind": self.kind, "points": [p.to_dict() for p in self.points]}


def _finite(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise PcmError(f"{name} 不是有限数值: {value!r}", mw.ImportCode.INPUT) from exc
    if not math.isfinite(number):
        raise PcmError(f"{name} 不是有限数值: {value!r}", mw.ImportCode.INPUT)
    return number


def _format_cells(points: Sequence[dict[str, Any]]) -> list[dict[str, str]]:
    """Ask the .NET host to render numeric cells in production's [string] format."""
    with tempfile.TemporaryDirectory(prefix="mup_pcm_format_") as tmp:
        work = Path(tmp)
        input_json = work / "cells.json"
        out_path = work / "cells.txt"
        input_json.write_text(json.dumps({"points": list(points)}, ensure_ascii=False),
                              encoding="utf-8")
        _run_powershell(["format", "-InputJson", str(input_json), "-OutPath", str(out_path)])
        text = out_path.read_text(encoding="utf-8-sig").replace("\ufeff", "", 1)
        return [dict(zip(COLUMN_NAMES, _decode_line(line, COLUMN_NAMES)))
                for line in text.splitlines() if line]


def build_element_points(element_id: str, label: str, kind: str, x: float, y: float,
                         height: float, ground_z: float, vp_hmin: float = 20.0,
                         vp_hmax: float = 200.0, vp_step: float = 20.0,
                         hz_coord_type: int = 1) -> list[PcmPoint]:
    """Build rows in MUP's order; numeric fields are raw JSON numbers for .NET [string]."""
    if kind not in ("mast", "turbine"):
        raise PcmError(f"PCM 只支持 mast/turbine，拒绝 {kind!r}", mw.ImportCode.INPUT)
    # GUIDs may be allocated by callers after points are built, so empty IDs are
    # allowed here; serialize() rejects any point that still lacks an ID or GUID.
    label = str(label or "")
    if not label.strip():
        raise PcmError("PCM 元素 Label 不能为空", mw.ImportCode.INPUT)
    x, y = _finite(x, "x"), _finite(y, "y")
    height, ground_z = _finite(height, "height"), _finite(ground_z, "ground_z")
    if height <= 0:
        raise PcmError(f"height 必须 > 0: {height!r}", mw.ImportCode.INPUT)
    step = _finite(vp_step, "vp_step")
    hmin, hmax = _finite(vp_hmin, "vp_hmin"), _finite(vp_hmax, "vp_hmax")
    if step <= 0 or hmax < hmin:
        raise PcmError(f"风廓线参数不合法: HMin={hmin} HMax={hmax} Step={step}",
                       mw.ImportCode.INPUT)
    hz = str(int(_finite(hz_coord_type, "hz_coord_type")))

    rows: list[tuple[float, str, str]] = [(height, "MainPoint", label)]
    # MainPoint labelPoint is the element name verbatim; no production evidence
    # supports a 30-character limit (only VirtualProfile labels are truncated).
    if kind == "turbine":
        # Inclusive end with a small floating tolerance, matching MUP's loop shape.
        h = hmin
        count = 0
        while h <= hmax + 1e-9 * max(1.0, abs(hmax)):
            # CIL renders the profile suffix from the integer height value.
            suffix = "#" + str(int(h))
            profile_label = label[:max(0, 30 - len(suffix))] + suffix
            rows.append((h, "VirtualProfile", profile_label))
            count += 1
            if count > MAX_POINTS_PER_ELEMENT:
                raise PcmError(f"元素 {label} PCM 点数超过 {MAX_POINTS_PER_ELEMENT}",
                               mw.ImportCode.INPUT)
            h += step
    if len(rows) > MAX_POINTS_PER_ELEMENT:
        raise PcmError(f"元素 {label} PCM 点数超过 {MAX_POINTS_PER_ELEMENT}",
                       mw.ImportCode.INPUT)
    return [
        PcmPoint(key=key, sub_key="", element_id=str(element_id), label=point_label,
                 x=x, y=y, z=ground_z + h, h=h,
                 posres="-1", hz_coord_type=hz)
        for h, key, point_label in rows
    ]


def assign_ids(elements: Sequence[ElementPcm], start: int) -> list[ElementPcm]:
    """Assign a single continuous ID sequence in element and point order."""
    try:
        current = int(start)
    except (TypeError, ValueError) as exc:
        raise PcmError(f"ComputationId 起始值不合法: {start!r}", mw.ImportCode.INPUT) from exc
    if current < 1:
        raise PcmError(f"ComputationId 起始值必须 >= 1: {current}", mw.ImportCode.INPUT)
    out: list[ElementPcm] = []
    for elem in elements:
        points = [replace(p, id_point=current + i) for i, p in enumerate(elem.points)]
        current += len(points)
        out.append(replace(elem, points=points))
    return out


def _server() -> str:
    return os.environ.get("MUP_LOCALDB_SERVER") or DEFAULT_SERVER


def _minimal_env() -> dict[str, str]:
    """Avoid inheriting credentials/config; Windows PowerShell needs these basics."""
    keys = ("SystemRoot", "SystemDrive", "PATH", "TEMP", "TMP",
            "USERPROFILE", "LOCALAPPDATA", "APPDATA", "COMPUTERNAME", "PATHEXT")
    return {k: os.environ[k] for k in keys if k in os.environ}


def _pcm_env() -> dict[str, str]:
    """最小环境 + SQL 认证增量（口令只经子进程环境，不进 argv/日志）。

    内网是远端 SQL Server + SQL 账号：.NET 宿主的 Integrated Security 走不通，
    必须与 mup_sql 用同一份 MUP_SQL_USER/MUP_SQL_PASSWORD_FILE 口径。
    """
    env = _minimal_env()
    try:
        env.update(mup_sql.auth_env_overrides())
    except RuntimeError as exc:
        raise PcmError("SQL 认证配置不合法: {}".format(exc), mw.ImportCode.DB_GUARD) from exc
    return env


def _powershell() -> str:
    executable = shutil.which("powershell")
    if not executable:
        raise PcmError("找不到 powershell.exe：PCM 必须经 Windows .NET DataSet 宿主生成/读取",
                       mw.ImportCode.UNSUPPORTED)
    return executable


def _decode_cell(value: str) -> str:
    """Inverse of the PowerShell host's delimiter/newline escaping (UTF-8 safe)."""
    return unquote(value)


def _decode_line(line: str, fields: Sequence[str]) -> list[str]:
    parts = line.split("|")
    if len(parts) != len(fields):
        raise PcmError(f"PCM 输出列数异常（{len(parts)}/{len(fields)}）: {line[:160]!r}",
                       mw.ImportCode.VERIFY)
    return [_decode_cell(part) for part in parts]


def _run_powershell(args: list[str], timeout: int = 600) -> str:
    if not PCM_SCRIPT.is_file():
        raise PcmError(f"PCM PowerShell 宿主缺失: {PCM_SCRIPT}", mw.ImportCode.UNSUPPORTED)
    cmd = [_powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", str(PCM_SCRIPT)] + args
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, env=_pcm_env(),
                              cwd=str(PCM_SCRIPT.parent),
                              # GUI（pythonw）下不弹控制台窗口
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        tail = ""
        if exc.stderr:
            lines = exc.stderr.decode("utf-8", errors="replace").strip().splitlines()
            if lines:
                tail = "；宿主最后输出：" + " | ".join(lines[-3:])
        raise PcmError(
            "PCM PowerShell 宿主超过 %d 秒未返回（数据库读取被阻塞或数据量过大）%s。"
            "常见原因：同一库上开着的 MUPSmartClient 或其他会话持有锁；"
            "可在 SQL 服务器用 sp_who2（或 sys.dm_exec_requests 的 blocking_session_id）"
            "确认后关闭占用方再重试。" % (timeout, tail),
            mw.ImportCode.UNSUPPORTED) from exc
    except OSError as exc:
        raise PcmError(f"PCM PowerShell 宿主执行失败: {exc}", mw.ImportCode.UNSUPPORTED) from exc
    try:
        stdout = proc.stdout.decode("utf-8") if proc.stdout else ""
    except UnicodeDecodeError as exc:
        raise PcmError(f"PCM PowerShell 宿主 stdout 不是 UTF-8: {exc}",
                       mw.ImportCode.UNSUPPORTED) from exc
    stderr = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
    if proc.returncode != 0:
        hint = ""
        lock_text = (stderr or stdout)
        if "Lock request time out" in lock_text or "锁请求" in lock_text:
            hint = ("；数据库读被其他会话锁住：常见原因是同一库上开着的 "
                    "MUPSmartClient，可用 sp_who2（或 sys.dm_exec_requests 的 "
                    "blocking_session_id）确认后关闭占用方再重试")
        raise PcmError(f"PCM PowerShell 宿主返回 {proc.returncode}: {stderr.strip() or stdout.strip()}{hint}",
                       mw.ImportCode.UNSUPPORTED)
    return stdout.replace("\ufeff", "", 1)


def _validate_db(db: str) -> str:
    name = str(db or "").strip()
    if not _DB_NAME.fullmatch(name):
        raise PcmError(f"库名不是裸标识符，拒绝拼入 .NET 连接串: {name!r}",
                       mw.ImportCode.DB_GUARD)
    return name


def read_pcm(db: str, element_ids: Optional[Iterable[str]] = None) -> list[dict[str, str]]:
    """Read all PCM rows from the database (or a GUID subset), decoded explicitly as UTF-8."""
    name = _validate_db(db)
    ids = None if element_ids is None else [str(v) for v in element_ids]
    args = ["read", "-Server", _server(), "-Database", name,
            "-LockTimeoutMs", str(mup_sql.LOCK_TIMEOUT_MS)]
    if ids:
        args += ["-ElementIds", ",".join(ids)]
    stdout = _run_powershell(args)
    fields = ("elementId", "idPoint", "labelPoint", "XPoint", "YPoint",
              "ZPoint", "HPoint", "key")
    rows: list[dict[str, str]] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        rows.append(dict(zip(fields, _decode_line(line, fields))))
    return rows


def read_key_map(db: str, element_ids: Optional[Iterable[str]] = None
                 ) -> dict[str, list[int]]:
    """Return {element GUID: ascending ComputationId list}; malformed IDs fail closed."""
    rows = read_pcm(db, element_ids)
    out: dict[str, list[int]] = {}
    for row in rows:
        try:
            cid = int(str(row["idPoint"]).strip())
        except ValueError as exc:
            raise PcmError(f"PCM idPoint 非整数: 元素 {row['elementId']} / {row['idPoint']!r}",
                           mw.ImportCode.VERIFY) from exc
        out.setdefault(row["elementId"], []).append(cid)
    return {key: sorted(values) for key, values in out.items()}


def read_rows_by_element(db: str, element_ids: Optional[Iterable[str]] = None
                         ) -> dict[str, list[dict[str, str]]]:
    """Full row-level PCM readback for serialization round-trip and field verification."""
    out: dict[str, list[dict[str, str]]] = {}
    for row in read_pcm(db, element_ids):
        out.setdefault(row["elementId"], []).append(row)
    return out


def read_rows_from_bytes(blobs: dict[str, bytes]) -> dict[str, list[dict[str, str]]]:
    """Deserialize generated byte streams without a database; used by serialize()."""
    if not blobs:
        return {}
    with tempfile.TemporaryDirectory(prefix="mup_pcm_verify_") as tmp:
        work = Path(tmp)
        for element_id, blob in blobs.items():
            path = work / (element_id + ".bin")
            path.write_bytes(blob)
        # -Full returns all 11 cells; -InputDir deserializes local .bin files only,
        # with no database connection and no writes to SQL Server.
        stdout = _run_powershell(["read", "-InputDir", str(work), "-Full"])
        out: dict[str, list[dict[str, str]]] = {}
        for line in stdout.splitlines():
            if not line.strip():
                continue
            row = dict(zip(COLUMN_NAMES, _decode_line(line, COLUMN_NAMES)))
            out.setdefault(row["elementId"], []).append(row)
        return out


def read_max_computation_id(db: str) -> int:
    """全库 PCM 最大 idPoint，只走 maxid 一行输出。

    元素写者分配下一个 ComputationId 时要扫全库 ``dbo.Elements`` 的 PCM blob；
    以前借用 ``read_key_map(db)`` 把每个点都回吐成行，白付序列化/转义/解析成本。
    宿主对这条扫描用 ``WITH (NOLOCK)``：分配只需要不撞已有编号，脏读最多让我们
    多跳过几个号（对方回滚），不会撞号；在未启用 RCSI 的库上也不会为取共享锁
    与并发 DML 互等。校验/回读路径仍走严格读的 :func:`read_pcm`，但同样受
    会话级锁等待上限（:data:`mup_sql.LOCK_TIMEOUT_MS`）约束，30 秒内失败而不是
    挂满子进程超时。``WITH (NOLOCK)`` 挡不住 schema 变更锁（Sch-M），那条路同样
    靠这个上限兜底。
    """
    name = _validate_db(db)
    stdout = _run_powershell(["maxid", "-Server", _server(), "-Database", name,
                              "-LockTimeoutMs", str(mup_sql.LOCK_TIMEOUT_MS)])
    for line in stdout.splitlines():
        text = line.strip()
        if text.startswith("MAX|"):
            try:
                return int(text[4:])
            except ValueError as exc:
                raise PcmError(f"PCM maxid 输出最大值不是整数: {text!r}",
                               mw.ImportCode.VERIFY) from exc
    raise PcmError(f"PCM maxid 输出缺少 MAX 行: {stdout.strip()[:200]!r}",
                   mw.ImportCode.VERIFY)


def next_computation_id(db: str) -> int:
    """max(全库 PCM idPoint, 全库 CPM ComputationId) + 1；任一读取失败即中止。"""
    pcm_max = read_max_computation_id(db)
    try:
        rows = mw._query_rows(_validate_db(db), "SELECT ISNULL(MAX(ComputationId),0) "
                              "FROM dbo.WRAAnalysisComputationPointConfidenceMethod;")
        cpm_max = int(rows[0][0]) if rows else 0
    except Exception as exc:
        raise PcmError(f"读取 CPM 最大 ComputationId 失败（fail-closed）: {exc}",
                       mw.ImportCode.DB_GUARD) from exc
    return max([0, cpm_max, pcm_max]) + 1


def serialize(elements: Sequence[ElementPcm]) -> dict[str, bytes]:
    """One batch .NET serialization; verify every field by deserializing the bytes."""
    if not elements:
        return {}
    seen: set[str] = set()
    for elem in elements:
        if elem.element_id in seen:
            raise PcmError(f"PCM 序列化元素 Id 重复: {elem.element_id}", mw.ImportCode.INPUT)
        if not elem.element_id:
            raise PcmError(f"元素 {elem.label} 尚未分配 GUID", mw.ImportCode.INPUT)
        seen.add(elem.element_id)
        if not elem.points or any(p.id_point is None for p in elem.points):
            raise PcmError(f"元素 {elem.label} 存在未分配 ID 的 PCM 点", mw.ImportCode.INPUT)
    payload = {"elements": [{"elementId": e.element_id,
                             "points": [p.to_dict() for p in e.points]}
                            for e in elements]}
    with tempfile.TemporaryDirectory(prefix="mup_pcm_write_") as tmp:
        work = Path(tmp)
        input_json = work / "pcm_input.json"
        out_dir = work / "out"
        out_dir.mkdir()
        input_json.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        stdout = _run_powershell(["write", "-InputJson", str(input_json),
                                  "-OutDir", str(out_dir)])
        counts: dict[str, tuple[int, int]] = {}
        for line in stdout.splitlines():
            m = re.fullmatch(r"([A-Za-z0-9_.-]+)\|(\d+)\|(\d+)", line.strip())
            if m:
                counts[m.group(1)] = (int(m.group(2)), int(m.group(3)))
        blobs: dict[str, bytes] = {}
        for elem in elements:
            path = out_dir / (elem.element_id + ".bin")
            if not path.is_file():
                raise PcmError(f"PCM 序列化缺少元素输出: {elem.element_id}",
                               mw.ImportCode.VERIFY)
            blobs[elem.element_id] = path.read_bytes()
            size, count = counts.get(elem.element_id, (-1, -1))
            if size != len(blobs[elem.element_id]) or count != len(elem.points):
                raise PcmError(f"PCM 序列化输出元数据不符: {elem.element_id} "
                               f"bytes={size}/{len(blobs[elem.element_id])} "
                               f"rows={count}/{len(elem.points)}", mw.ImportCode.VERIFY)
        readback = read_rows_from_bytes(blobs)
        expected_rows = iter(_format_cells(
            [p.to_dict() for elem in elements for p in elem.points]))
        for elem in elements:
            rows = readback.get(elem.element_id, [])
            if len(rows) != len(elem.points):
                raise PcmError(f"PCM 字节反解行数不符: {elem.element_id} "
                               f"{len(rows)}/{len(elem.points)}", mw.ImportCode.VERIFY)
            for got, _point in zip(rows, elem.points):
                expected = next(expected_rows)
                for field_name in COLUMN_NAMES:
                    a, b = str(got[field_name]), str(expected[field_name])
                    # All 11 DataSet cells are strings; compare exact .NET text.
                    if a != b:
                        raise PcmError(f"PCM 字节反解字段不一致: {elem.element_id} "
                                       f"{field_name} {a!r} != {b!r}",
                                       mw.ImportCode.VERIFY)
        return blobs
