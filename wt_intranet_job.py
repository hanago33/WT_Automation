# encoding: utf-8
"""内网风资源平台作业适配层（文件输入 / 文件输出 / 状态回执）。

定位
----
平台只走「全链构建」自动化路线：不点 GUI、不嵌入总控台。本模块把一次平台作业
串成一条可复现的服务流程：

    HTTP 签名 URL（原始输入 zip）
        → 安全下载 / 校验 sha256 / 安全解压
        → 原始输入 → 标准工作包（03-WT输入 / 04-WT输出）
        → 项目文件夹 → 全链工作簿
        → mup_excel_build.run_chain（无 GUI 全链）
        → 收集平台需要的 6 件产物（4 Excel + 2 txt）
        → 生成交付 zip / delivery_manifest.json / 状态 JSON

平台需要的产物（用户 2026-12-14 口径）：
    · 综合1 总表：<name>_S1.xlsx
    · 综合1/2/3 IEC 总结：<name>_S{1,2,3}_IEC.xlsx
    · 综合1 风频矩阵：<name>_WRA1_Frequency_Matrix.txt
    · 综合1 湍流矩阵：<name>_WRA1_TurbulenceIntensityTotal_Matrix.txt

边界
----
    · 本模块不实现 HTTP 服务、不启动 MUP GUI；服务层见 ``wt_intranet_server``。
    · 目标库 / vault / MUP 安装目录由执行机本地配置提供，平台作业体不携带口令。
    · 输入 URL 可能含签名参数：日志只记 scheme/host/path，不记 query。
    · 交付清单不写本机绝对路径、口令、连接串。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

BASE_DIR = Path(__file__).resolve().parent

JOB_SCHEMA = "wt_intranet_job/v1"
STATUS_SCHEMA = "wt_intranet_job_status/v1"
DELIVERY_SCHEMA = "wt_intranet_delivery/v1"

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
STATUS_CANCELED = "canceled"
# 自动模式专用：输入/参数无法自动决定，停在总控台等人工补充。对平台按失败处理，
# 但状态里保留 blocked + errorCode，便于总控台区分「失败」与「待人工」。
STATUS_BLOCKED = "blocked"
TERMINAL_STATUSES = {STATUS_SUCCESS, STATUS_FAILED, STATUS_CANCELED, STATUS_BLOCKED}

STAGE_ACCEPTED = "accepted"
STAGE_FETCHING_INPUT = "fetching_input"
STAGE_EXTRACTING = "extracting"
STAGE_BUILDING_INPUT = "building_input"
STAGE_VALIDATING = "validating"
STAGE_BUILDING_WORKBOOK = "building_workbook"
STAGE_RUNNING_CHAIN = "running_chain"
STAGE_PACKAGING = "packaging"
STAGE_UPLOADING = "uploading"
STAGE_COMPLETED = "completed"
STAGE_FAILED = "failed"
STAGE_CANCELED = "canceled"
STAGE_BLOCKED = "blocked"

# 平台交付白名单。canonical 是 zip 内稳定文件名（ASCII，便于下游脚本解析）；
# display_name 是给人看的中文名，同时写进 delivery_manifest.json。
@dataclass(frozen=True)
class RequiredDeliverable:
    role: str
    synthesis: int
    output_role: str
    canonical: str
    display_name: str


REQUIRED_DELIVERABLES = (
    RequiredDeliverable(
        "synthesis_1_summary", 1, "synthesis",
        "synthesis1_summary.xlsx", "综合1总表"),
    RequiredDeliverable(
        "synthesis_1_iec", 1, "iec",
        "synthesis1_iec.xlsx", "综合1 IEC 总结"),
    RequiredDeliverable(
        "synthesis_2_iec", 2, "iec",
        "synthesis2_iec.xlsx", "综合2 IEC 总结"),
    RequiredDeliverable(
        "synthesis_3_iec", 3, "iec",
        "synthesis3_iec.xlsx", "综合3 IEC 总结"),
    RequiredDeliverable(
        "synthesis_1_frequency", 1, "frequency",
        "synthesis1_frequency_matrix.txt", "综合1风频矩阵"),
    RequiredDeliverable(
        "synthesis_1_turbulence", 1, "turbulence",
        "synthesis1_turbulence_matrix.txt", "综合1湍流强度矩阵"),
)

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SECRET_KEY_HINTS = ("password", "passwd", "secret", "token", "credential",
                     "connectionstring")
_MAX_INPUT_BYTES = 2 * 1024 * 1024 * 1024       # 2 GiB
_MAX_EXTRACT_FILES = 20000
_MAX_EXTRACT_BYTES = 4 * 1024 * 1024 * 1024     # 4 GiB
_CHUNK = 1024 * 1024


class IntranetJobError(RuntimeError):
    """作业输入/输出契约错误（消息可直接给平台/操作员看）。"""


class JobCanceled(IntranetJobError):
    """作业被取消。"""


class JobFailure(IntranetJobError):
    """作业在某个阶段失败。"""

    def __init__(self, stage: str, message: str, detail: str = ""):
        self.stage = str(stage or "")
        self.message = str(message or "")
        self.detail = str(detail or "")
        text = self.message
        if self.detail:
            text = "{}：{}".format(text, self.detail)
        super().__init__(text)


class JobRejected(IntranetJobError):
    """提交阶段被拒（重复任务/同名工程/工作目录已存在）；HTTP 409。"""

    http_status = 409
    code = "conflict"


class JobBlocked(IntranetJobError):
    """自动模式无法继续：停在总控台等人工补充材料或参数，不猜默认值。"""

    def __init__(self, message: str, detail: str = "",
                 code: str = "needs_attention",
                 stage: str = STAGE_VALIDATING):
        self.stage = str(stage or STAGE_VALIDATING)
        self.message = str(message or "待人工处理")
        self.detail = str(detail or "")
        self.code = str(code or "needs_attention")
        text = self.message
        if self.detail:
            text = "{}：{}".format(text, self.detail)
        super().__init__(text)


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def sha256_file(path: str | os.PathLike, chunk_size: int = _CHUNK) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file_obj:
        while True:
            block = file_obj.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def write_json_atomic(path: str | os.PathLike, payload: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".{}.tmp_".format(target.name), dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file_obj:
            json.dump(payload, file_obj, ensure_ascii=False, indent=2)
            file_obj.write("\n")
        # Windows：目标文件正被 HTTP 读线程打开时 os.replace 会报 WinError 5。
        # 读线程只做短读，短暂退避重试即可；最终失败才把异常抛给调用方。
        last_error: Optional[Exception] = None
        for _attempt in range(20):
            try:
                os.replace(tmp_path, target)
                return target
            except PermissionError as exc:
                last_error = exc
                time.sleep(0.05)
        if last_error is not None:
            raise last_error
        raise OSError("atomic replace failed: {}".format(target))
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def read_json(path: str | os.PathLike, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as file_obj:
            return json.load(file_obj)
    except (OSError, ValueError):
        return default


def redact_url(url: str) -> str:
    """URL → scheme://host[:port]/path；不输出 query（签名参数）与 userinfo。"""
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
    except ValueError:
        return "(invalid-url)"
    host = parts.hostname or ""
    port = ":{}".format(parts.port) if parts.port else ""
    path = parts.path or ""
    return "{}://{}{}{}".format(parts.scheme or "", host, port, path)


def _safe_name(text: str, fallback: str = "job", limit: int = 60) -> str:
    raw = unicodedata.normalize("NFKC", str(text or "")).strip()
    raw = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw)
    raw = raw.strip(" .")
    raw = re.sub(r"_{2,}", "_", raw)
    if not raw:
        raw = fallback
    if raw.upper() in {
        "CON", "PRN", "AUX", "NUL",
        "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
        "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
    }:
        raw = "_{}".format(raw)
    return raw[:limit].rstrip(" .") or fallback


def _reject_secret_keys(payload: Any, where: str = "payload") -> None:
    """作业体不允许携带口令/令牌/连接串；执行机本地配置才是凭据唯一来源。"""
    if isinstance(payload, dict):
        for key, value in payload.items():
            key_text = str(key or "").strip()
            lowered = key_text.lower().replace("-", "").replace("_", "")
            if any(hint in lowered for hint in _SECRET_KEY_HINTS):
                raise IntranetJobError(
                    "{} 不允许包含凭据类字段 {!r}；请放在执行机本地配置".format(
                        where, key_text))
            _reject_secret_keys(value, "{}.{}".format(where, key_text))
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            _reject_secret_keys(value, "{}[{}]".format(where, index))


# ---------------------------------------------------------------------------
# 作业体与路径
# ---------------------------------------------------------------------------


@dataclass
class JobSpec:
    task_id: str
    input_url: str
    input_sha256: str = ""
    project_name: str = ""
    site_name: str = ""
    synthesis_name: str = ""
    project_params: dict = field(default_factory=dict)
    runtime: dict = field(default_factory=dict)
    idempotency_key: str = ""
    platform: dict = field(default_factory=dict)
    schema: str = JOB_SCHEMA

    def to_dict(self, include_input_url: bool = True) -> dict:
        payload = {
            "schema": self.schema,
            "taskId": self.task_id,
            "inputSha256": self.input_sha256,
            "projectName": self.project_name,
            "siteName": self.site_name,
            "synthesisName": self.synthesis_name,
            "projectParams": dict(self.project_params or {}),
            "runtimeConfig": dict(self.runtime or {}),
            "idempotencyKey": self.idempotency_key,
        }
        if self.platform:
            payload["platform"] = dict(self.platform)
        if include_input_url:
            payload["inputUrl"] = self.input_url
        return payload


_ALLOWED_RUNTIME_KEYS = {
    "apply",
    "sendCfd",
    "sendSynthesis",
    "skipMappingWait",
    "sendPriority",
    "s4Surfer",
}
_ALLOWED_PROJECT_KEYS = {"name", "site", "case", "description"}
_ALLOWED_PLATFORM_KEYS = {"projectId", "projectVersion", "projectName"}
_PLATFORM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PLATFORM_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def normalize_platform_signal(payload: dict) -> dict:
    """平台 4.1 流程完成信号 → 规范化的平台身份三元组。

    兼容 projectId/projectVersion/projectName 的标准写法；projectVersion
    允许数字或字符串，统一转成字符串供后续路径与版本化 Case 命名使用。
    """
    if not isinstance(payload, dict):
        raise IntranetJobError("平台流程完成信号必须是 JSON 对象")
    raw_pid = payload.get("projectId")
    if raw_pid is None:
        raw_pid = payload.get("projectid")
    if raw_pid is None:
        raw_pid = payload.get("project_id")
    project_id = str(raw_pid if raw_pid is not None else "").strip()
    if not project_id:
        raise IntranetJobError("平台信号缺少 projectId")
    if not _PLATFORM_ID_RE.match(project_id):
        raise IntranetJobError(
            "projectId 只允许字母/数字/点/下划线/连字符，长度 1–128：{!r}".format(
                project_id))
    raw_version = payload.get("projectVersion")
    if raw_version is None:
        raw_version = payload.get("projectversion")
    if raw_version is None:
        raw_version = payload.get("version")
    version = str(raw_version if raw_version is not None else "").strip()
    if not version:
        raise IntranetJobError("平台信号缺少 projectVersion")
    if not _PLATFORM_VERSION_RE.match(version):
        raise IntranetJobError(
            "projectVersion 只允许字母/数字/点/下划线/连字符，长度 1–40：{!r}".format(
                version))
    raw_name = payload.get("projectName")
    if raw_name is None:
        raw_name = payload.get("projectname")
    if raw_name is None:
        raw_name = payload.get("project_name")
    project_name = str(raw_name if raw_name is not None else "").strip()
    if not project_name:
        raise IntranetJobError("平台信号缺少 projectName")
    if len(project_name) > 120 or "\r" in project_name or "\n" in project_name:
        raise IntranetJobError("projectName 不合法（最长 120 字符且不能含换行）")
    return {
        "projectId": project_id,
        "projectVersion": version,
        "projectName": project_name,
    }


def platform_task_id(project_id: str, project_version: Any) -> str:
    """projectId + projectVersion → 确定性 taskId，重复信号天然落到同一作业。"""
    digest = hashlib.sha256(
        "{}\n{}".format(str(project_id or "").strip(),
                        str(project_version or "").strip()).encode("utf-8")
    ).hexdigest()[:16]
    return "PLAT-{}".format(digest)


def normalize_job_payload(payload: dict) -> JobSpec:
    """平台 JSON → JobSpec；不合法直接抛 IntranetJobError。

    支持两类作业：
        · inputUrl 输入 zip 作业（兼容简单联调/旧路线）；
        · platform 平台作业（projectId/projectVersion 驱动平台 API 下载）。
    """
    if not isinstance(payload, dict):
        raise IntranetJobError("作业体必须是 JSON 对象")

    raw = dict(payload)
    task_id = str(raw.get("taskId") or raw.get("task_id") or raw.get("id") or "").strip()
    if not task_id:
        raise IntranetJobError("缺少 taskId")
    if not _TASK_ID_RE.match(task_id):
        raise IntranetJobError(
            "taskId 只允许字母/数字/点/下划线/连字符，长度 1–80：{!r}".format(task_id))

    raw_platform = raw.get("platform")
    if raw_platform is None:
        raw_platform = {}
    if not isinstance(raw_platform, dict):
        raise IntranetJobError("platform 必须是 JSON 对象")
    _reject_secret_keys(raw_platform, "platform")
    unknown_platform = sorted(set(raw_platform) - _ALLOWED_PLATFORM_KEYS)
    if unknown_platform:
        raise IntranetJobError(
            "platform 含未知字段：{}".format("、".join(unknown_platform)))
    platform: dict = {}
    if raw_platform:
        identity = normalize_platform_signal({
            "projectId": raw_platform.get("projectId"),
            "projectVersion": raw_platform.get("projectVersion"),
            "projectName": raw_platform.get("projectName") or "platform",
        })
        platform = {
            "projectId": identity["projectId"],
            "projectVersion": identity["projectVersion"],
        }
        if raw_platform.get("projectName") not in (None, ""):
            platform["projectName"] = identity["projectName"]

    input_url = str(
        raw.get("inputUrl") or raw.get("input_url") or raw.get("fileUrl") or ""
    ).strip()
    if not input_url and not platform:
        raise IntranetJobError(
            "缺少 inputUrl（HTTP 签名 URL）或 platform 平台作业标识")
    if input_url:
        parts = urllib.parse.urlsplit(input_url)
        if parts.scheme.lower() not in ("http", "https", "file"):
            raise IntranetJobError(
                "inputUrl 只接受 http/https/file：{!r}".format(parts.scheme))
        if parts.username or parts.password:
            raise IntranetJobError("inputUrl 不允许内嵌用户名/口令")
        if parts.scheme.lower() in ("http", "https") and not parts.hostname:
            raise IntranetJobError("inputUrl 缺少主机名")

    input_sha = str(
        raw.get("inputSha256") or raw.get("input_sha256") or raw.get("sha256") or ""
    ).strip().lower()
    if input_sha and not _SHA256_RE.match(input_sha):
        raise IntranetJobError("inputSha256 必须是 64 位十六进制")

    project = raw.get("project") if isinstance(raw.get("project"), dict) else {}
    unknown_project = sorted(set(project) - _ALLOWED_PROJECT_KEYS)
    if unknown_project:
        raise IntranetJobError(
            "project 含未知字段：{}".format("、".join(unknown_project)))

    project_name = str(
        raw.get("projectName") or project.get("name") or ""
    ).strip()
    site_name = str(
        raw.get("siteName") or project.get("site") or ""
    ).strip()
    synthesis_name = str(raw.get("synthesisName") or "").strip()

    project_params = raw.get("projectParams")
    if project_params is None:
        project_params = {}
    if not isinstance(project_params, dict):
        raise IntranetJobError("projectParams 必须是 JSON 对象")
    _reject_secret_keys(project_params, "projectParams")

    runtime = raw.get("runtimeConfig") or raw.get("runtime_config") or {}
    if not isinstance(runtime, dict):
        raise IntranetJobError("runtimeConfig 必须是 JSON 对象")
    unknown_runtime = sorted(set(runtime) - _ALLOWED_RUNTIME_KEYS)
    if unknown_runtime:
        raise IntranetJobError(
            "runtimeConfig 含未知字段：{}；允许 {}".format(
                "、".join(unknown_runtime), "、".join(sorted(_ALLOWED_RUNTIME_KEYS))))
    for key in ("apply", "sendCfd", "sendSynthesis", "skipMappingWait", "s4Surfer"):
        if key in runtime and not isinstance(runtime[key], bool):
            raise IntranetJobError(
                "runtimeConfig.{} 必须是 true/false".format(key))
    if "sendPriority" in runtime and not isinstance(runtime["sendPriority"], str):
        raise IntranetJobError("runtimeConfig.sendPriority 必须是字符串")

    idempotency_key = str(
        raw.get("idempotencyKey") or raw.get("idempotency_key") or ""
    ).strip()

    return JobSpec(
        task_id=task_id,
        input_url=input_url,
        input_sha256=input_sha,
        project_name=project_name,
        site_name=site_name,
        synthesis_name=synthesis_name,
        project_params=dict(project_params),
        runtime=dict(runtime),
        idempotency_key=idempotency_key,
        platform=platform,
    )


_RUNTIME_CONFIG_MAP = {
    "apply": "apply",
    "sendCfd": "send_cfd",
    "sendSynthesis": "send_synthesis",
    "skipMappingWait": "skip_mapping_wait",
    "sendPriority": "send_priority",
    "s4Surfer": "s4_surfer",
}


def apply_runtime_config(config: dict, runtime: dict) -> dict:
    """作业级运行开关覆盖执行机默认配置；凭据类配置永远只来自执行机。"""
    merged = dict(config or {})
    for source_key, config_key in _RUNTIME_CONFIG_MAP.items():
        if source_key in (runtime or {}):
            merged[config_key] = runtime[source_key]
    return merged


@dataclass(frozen=True)
class JobPaths:
    task_id: str
    root: Path
    inbox: Path
    work: Path
    outbox: Path
    logs: Path
    status: Path
    job_json: Path
    input_zip: Path
    package_dir: Path
    project_root: Path
    chain_dir: Path
    delivery_dir: Path
    result_json: Path

    def ensure(self) -> "JobPaths":
        for path in (self.root, self.inbox, self.work, self.outbox, self.logs):
            path.mkdir(parents=True, exist_ok=True)
        return self


def job_paths(work_root: str | os.PathLike, spec: JobSpec,
              workspace_root: str | os.PathLike | None = None) -> JobPaths:
    root = (Path(work_root).resolve() / _safe_name(spec.task_id, "job", 80))
    raw_name = _safe_name(
        spec.project_name or spec.site_name or "", "project", 56)
    if workspace_root:
        # 自动模式：项目目录是长期工作区（00/03/04 按项目存放），任务状态
        # 独立放在 work_root/<taskId>，两者互不覆盖；同名工程由提交预检拒绝。
        project_name = _safe_name(raw_name, "project", 80)
        project_root = Path(workspace_root).resolve() / project_name
    else:
        task_token = _safe_name(spec.task_id, "job", 24)
        if raw_name == task_token:
            project_name = raw_name
        else:
            project_name = "{}_{}".format(raw_name, task_token)
        project_root = root / "work" / project_name
    outbox = root / "outbox"
    return JobPaths(
        task_id=spec.task_id,
        root=root,
        inbox=root / "inbox",
        work=root / "work",
        outbox=outbox,
        logs=root / "logs",
        status=root / "status.json",
        job_json=root / "job.json",
        input_zip=root / "inbox" / "input.zip",
        package_dir=root / "inbox" / "package",
        project_root=project_root,
        chain_dir=root / "work" / "_链路中间",
        delivery_dir=outbox / "deliverables",
        result_json=outbox / "result.json",
    ).ensure()


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------


def initial_status(task_id: str) -> dict:
    now = now_iso()
    return {
        "schema": STATUS_SCHEMA,
        "taskId": task_id,
        "status": STATUS_PENDING,
        "stage": STAGE_ACCEPTED,
        "message": "已受理，等待执行",
        "progress": {"current": 0, "total": 0, "percent": 0.0},
        "resultReady": False,
        "createdAt": now,
        "startedAt": "",
        "endedAt": "",
        "updatedAt": now,
        "error": "",
        "runId": "",
        "artifacts": [],
        "zip": {},
        "cancelRequested": False,
    }


def read_status(paths: JobPaths) -> dict:
    payload = read_json(paths.status, None)
    return payload if isinstance(payload, dict) else initial_status(paths.task_id)


def update_status(paths: JobPaths, **changes: Any) -> dict:
    payload = read_status(paths)
    payload.update(changes)
    now = now_iso()
    payload["updatedAt"] = now
    status = str(payload.get("status") or "")
    if status == STATUS_RUNNING and not payload.get("startedAt"):
        payload["startedAt"] = now
    if status in TERMINAL_STATUSES and not payload.get("endedAt"):
        payload["endedAt"] = now
    progress = payload.get("progress")
    if not isinstance(progress, dict):
        progress = {"current": 0, "total": 0, "percent": 0.0}
    current = int(progress.get("current") or 0)
    total = int(progress.get("total") or 0)
    progress["percent"] = round((100.0 * current / total), 1) if total > 0 else 0.0
    payload["progress"] = progress
    write_json_atomic(paths.status, payload)
    return payload


def set_stage(paths: JobPaths, stage: str, message: str = "",
              current: Optional[int] = None, total: Optional[int] = None,
              **extra: Any) -> dict:
    current_status = read_status(paths)
    status_value = current_status.get("status")
    if status_value not in TERMINAL_STATUSES:
        status_value = STATUS_RUNNING
    progress = dict(current_status.get("progress") or {})
    if current is not None:
        progress["current"] = int(current)
    if total is not None:
        progress["total"] = int(total)
    changes = {
        "status": status_value,
        "stage": str(stage or ""),
        "message": str(message or ""),
        "progress": progress,
    }
    if extra:
        changes.update(extra)
    return update_status(paths, **changes)


# ---------------------------------------------------------------------------
# 输入：下载 / 安全解压 / 工作包
# ---------------------------------------------------------------------------


def _file_url_path(parts: urllib.parse.SplitResult) -> Path:
    path = urllib.request.url2pathname(urllib.parse.unquote(parts.path))
    if parts.netloc and parts.netloc not in ("", "localhost"):
        # Windows UNC：file://server/share/...
        path = "//{}{}".format(parts.netloc, path)
    if re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return Path(path)


def download_input(url: str, dest: str | os.PathLike,
                   expected_sha256: str = "", timeout: float = 300.0,
                   max_bytes: int = _MAX_INPUT_BYTES) -> dict:
    """下载输入包到 dest（原子替换），可选 sha256 校验。"""
    target = Path(dest)
    target.parent.mkdir(parents=True, exist_ok=True)
    parts = urllib.parse.urlsplit(str(url or ""))
    scheme = parts.scheme.lower()
    source = redact_url(url)
    tmp_path = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    size = 0
    try:
        if scheme == "file":
            source_path = _file_url_path(parts)
            if not source_path.is_file():
                raise IntranetJobError("输入文件不存在：{}".format(source_path))
            with open(source_path, "rb") as src, open(tmp_path, "wb") as dst:
                while True:
                    block = src.read(_CHUNK)
                    if not block:
                        break
                    size += len(block)
                    if size > max_bytes:
                        raise IntranetJobError(
                            "输入包超过上限 {} 字节".format(max_bytes))
                    digest.update(block)
                    dst.write(block)
        else:
            request = urllib.request.Request(
                str(url), headers={"User-Agent": "WT_Intranet/1.0"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status_code = getattr(response, "status", 200)
                # 不发送 Range：206 说明对方返回的是片段，签收完整包前必须拒绝。
                if status_code != 200:
                    raise IntranetJobError(
                        "输入 URL 返回 HTTP {}".format(status_code))
                length = response.headers.get("Content-Length")
                if length and str(length).isdigit() and int(length) > max_bytes:
                    raise IntranetJobError(
                        "输入包 Content-Length {} 超过上限 {}".format(
                            length, max_bytes))
                with open(tmp_path, "wb") as dst:
                    while True:
                        block = response.read(_CHUNK)
                        if not block:
                            break
                        size += len(block)
                        if size > max_bytes:
                            raise IntranetJobError(
                                "输入包超过上限 {} 字节".format(max_bytes))
                        digest.update(block)
                        dst.write(block)
        actual_sha = digest.hexdigest()
        expected = str(expected_sha256 or "").strip().lower()
        if expected and actual_sha != expected:
            raise IntranetJobError(
                "输入包 sha256 不匹配：期望 {}，实际 {}".format(
                    expected, actual_sha))
        if size <= 0:
            raise IntranetJobError("输入包为空")
        os.replace(tmp_path, target)
        return {
            "path": str(target),
            "size": size,
            "sha256": actual_sha,
            "source": source,
        }
    except urllib.error.HTTPError as exc:
        raise IntranetJobError(
            "输入 URL 下载失败：HTTP {}（{}）".format(
                exc.code, redact_url(url))) from exc
    except urllib.error.URLError as exc:
        raise IntranetJobError(
            "输入 URL 不可达：{}（{}）".format(redact_url(url), exc.reason)) from exc
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def _zip_member_parts(name: str) -> list[str]:
    raw = str(name or "")
    if not raw or "\x00" in raw or "\\" in raw:
        raise IntranetJobError("zip 内含非法路径：{!r}".format(raw))
    if raw.startswith("/") or raw.startswith("//") or re.match(r"^[A-Za-z]:", raw):
        raise IntranetJobError("zip 内不允许绝对路径：{!r}".format(raw))
    parts = [part for part in raw.split("/") if part]
    if not parts:
        raise IntranetJobError("zip 内含空路径")
    if any(part in (".", "..") for part in parts):
        raise IntranetJobError("zip 内不允许 . / .. 路径：{!r}".format(raw))
    return parts


def safe_extract_zip(zip_path: str | os.PathLike, dest: str | os.PathLike,
                     max_files: int = _MAX_EXTRACT_FILES,
                     max_bytes: int = _MAX_EXTRACT_BYTES) -> dict:
    """安全解压：拒绝 zip-slip、盘符、UNC、符号链接、超量文件/超量解压。"""
    source = Path(zip_path)
    target_root = Path(dest)
    if not source.is_file():
        raise IntranetJobError("输入包不存在：{}".format(source))
    if not zipfile.is_zipfile(source):
        raise IntranetJobError("输入包不是合法 zip：{}".format(source.name))
    target_root.mkdir(parents=True, exist_ok=True)
    seen = set()
    file_count = 0
    total_bytes = 0
    try:
        with zipfile.ZipFile(source, "r") as archive:
            infos = archive.infolist()
            if len(infos) > max_files:
                raise IntranetJobError(
                    "zip 文件数 {} 超过上限 {}".format(len(infos), max_files))
            for info in infos:
                parts = _zip_member_parts(info.filename)
                rel = "/".join(parts)
                if rel in seen:
                    raise IntranetJobError("zip 内含重复路径：{!r}".format(rel))
                seen.add(rel)
                target = target_root.joinpath(*parts).resolve()
                try:
                    common = os.path.commonpath(
                        [str(target_root.resolve()), str(target)])
                except ValueError as exc:
                    raise IntranetJobError(
                        "zip 路径越界：{!r}".format(info.filename)) from exc
                if common != str(target_root.resolve()):
                    raise IntranetJobError(
                        "zip 路径越界：{!r}".format(info.filename))
                # 符号链接：external_attr 高 16 位的文件类型为 0o120000。
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise IntranetJobError(
                        "zip 内不允许符号链接：{!r}".format(info.filename))
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if info.file_size > max_bytes:
                    raise IntranetJobError(
                        "zip 单文件过大：{}（{} 字节）".format(
                            info.filename, info.file_size))
                total_bytes += int(info.file_size or 0)
                if total_bytes > max_bytes:
                    raise IntranetJobError(
                        "zip 解压总量超过上限 {} 字节".format(max_bytes))
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(info, "r") as src, open(target, "wb") as dst:
                    while True:
                        block = src.read(_CHUNK)
                        if not block:
                            break
                        written += len(block)
                        if written > info.file_size:
                            raise IntranetJobError(
                                "zip 条目解压字节异常：{!r}".format(
                                    info.filename))
                        dst.write(block)
                if written != info.file_size:
                    raise IntranetJobError(
                        "zip 条目解压不完整：{!r}".format(info.filename))
                file_count += 1
        return {
            "path": str(target_root),
            "files": file_count,
            "bytes": total_bytes,
        }
    except zipfile.BadZipFile as exc:
        raise IntranetJobError("输入包 zip 损坏：{}".format(source.name)) from exc


def _looks_like_raw_input(root: Path) -> bool:
    try:
        import wt_input_package_builder as builder
        return bool(builder.looks_like_raw_input(str(root)))
    except Exception:
        # 依赖不可用时的保守回退：有 CFT/JWD/tim 就按原始输入处理。
        try:
            names = [path.name.lower() for path in root.rglob("*") if path.is_file()]
        except OSError:
            return False
        return any("cft" in name or "jwd" in name or "tim" in name for name in names)


def _first_existing(candidates: Iterable[Path]) -> Optional[Path]:
    for candidate in candidates:
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return None


def _child_dirs(root: Path) -> list[Path]:
    try:
        return sorted(path for path in root.iterdir() if path.is_dir())
    except OSError:
        return []


def find_input_root(package_dir: str | os.PathLike) -> tuple[Path, str]:
    """解压目录 → (输入根, kind=standard|raw)。

    平台打 zip 时常带一层顶层文件夹（如 `windpark/03-WT输入/...`），因此除根目录外
    还向下看一层；更深的嵌套不猜，交给打包方按约定整理。
    """
    root = Path(package_dir)
    children = _child_dirs(root)
    standard = _first_existing(
        [root / "03-WT输入"] + [path / "03-WT输入" for path in children])
    if standard is not None:
        return standard, "standard"
    candidates = [root / "00-原始输入"]
    candidates.extend(path / "00-原始输入" for path in children)
    candidates.extend(
        sorted(path for path in children if "原始输入" in path.name))
    candidates.extend(
        sorted(path / child.name
               for path in children
               for child in _child_dirs(path)
               if "原始输入" in child.name))
    for candidate in candidates:
        if candidate.is_dir() and _looks_like_raw_input(candidate):
            return candidate, "raw"
    if _looks_like_raw_input(root):
        return root, "raw"
    names = [path.name for path in children] or ["(无子目录)"]
    raise IntranetJobError(
        "输入包内未识别到 03-WT输入 或 00-原始输入：{}".format("、".join(names)))


def _find_project_params(package_root: Path, input_root: Path,
                         project_root: Optional[Path] = None) -> dict:
    candidates = [
        package_root / "project.params.json",
        input_root / "project.params.json",
        package_root / "00-原始输入" / "project.params.json",
    ]
    if project_root is not None:
        candidates.insert(0, project_root / "project.params.json")
        candidates.insert(1, project_root / "00-原始输入" / "project.params.json")
    # 兼容平台带一层顶层文件夹的 zip：params 与 03-WT输入 同级。
    candidates.extend(
        path / "project.params.json" for path in _child_dirs(package_root))
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
        except OSError:
            continue
        payload = read_json(candidate, None)
        if isinstance(payload, dict):
            return payload
    return {}


def prepare_project_input(paths: JobPaths, spec: JobSpec,
                          use_project_raw: bool = False) -> dict:
    """标准包直接落地；原始包走 wt_input_package_builder。返回解析摘要。

    ``use_project_raw`` = blocked 人工续跑：不重新解压 inbox，直接以项目工作区
    已补齐的 ``00-原始输入`` 为源，重建 03-WT输入；04-WT输出与链路中间目录由
    调用方在续跑前清理，避免旧交付物混入。
    """
    package_root = paths.package_dir
    project_root = paths.project_root
    if use_project_raw:
        input_root = project_root / "00-原始输入"
        if not input_root.is_dir():
            raise JobBlocked(
                "待补充材料：项目工作区的 00-原始输入 不存在",
                "{}".format(input_root), code="INPUT_LAYOUT")
        kind = "raw"
        for name in ("03-WT输入", "04-WT输出"):
            target = project_root / name
            if target.exists():
                shutil.rmtree(target)
        project_root.mkdir(parents=True, exist_ok=True)
    else:
        input_root, kind = find_input_root(package_root)
        if project_root.exists():
            shutil.rmtree(project_root)
        project_root.mkdir(parents=True, exist_ok=True)

    if kind == "standard":
        shutil.copytree(input_root, project_root / "03-WT输入", dirs_exist_ok=True)
    else:
        # 原始输入留存在项目工作区，平台下载/解压的内容可按项目追溯；
        # 标准包由 build_package 生成到同级 03-WT输入，04-WT输出随后创建。
        if use_project_raw:
            raw_copy = input_root
        else:
            raw_copy = project_root / "00-原始输入"
            shutil.copytree(input_root, raw_copy, dirs_exist_ok=True)
        import wt_input_package_builder as builder
        report = builder.build_package(
            str(raw_copy), str(project_root), overwrite=True)
        write_json_atomic(paths.logs / "input_build_report.json", report)
        if not report.get("ok"):
            errors = [str(item) for item in (report.get("errors") or [])]
            raise JobFailure(
                STAGE_BUILDING_INPUT, "原始输入标准化失败",
                "；".join(errors[:8]) or "未知原因")

    params = _find_project_params(package_root, input_root, project_root)
    params.update(dict(spec.project_params or {}))
    if params:
        try:
            import wt_project_workdir_parser as parser
            ok, message = parser.save_project_params_to_work_dir(
                str(project_root), params)
            if not ok:
                raise JobFailure(
                    STAGE_BUILDING_INPUT,
                    "project.params.json 写入失败", str(message))
        except IntranetJobError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise JobFailure(
                STAGE_BUILDING_INPUT,
                "project.params.json 写入失败", str(exc)) from exc

    (project_root / "04-WT输出").mkdir(parents=True, exist_ok=True)
    try:
        import wt_project_workdir_parser as parser
        summary = parser.summarize_project_work_dir(str(project_root))
    except Exception as exc:  # noqa: BLE001
        summary = None
        detail = str(exc)
    else:
        detail = ""
    if not summary:
        hints = detail
        try:
            import wt_project_workdir_parser as parser
            diag = parser.diagnose_project_work_dir(str(project_root)) or {}
            hints = "；".join(diag.get("hints") or []) or detail
        except Exception:
            pass
        raise JobFailure(
            STAGE_VALIDATING, "项目文件夹无法解析", hints or "缺少 03-WT输入 或文件命名不符合规则")
    write_json_atomic(paths.logs / "project_summary.json", summary)
    return summary


# ---------------------------------------------------------------------------
# 自动模式预检：输入合同 / 待人工项 / 极风默认值
# ---------------------------------------------------------------------------


def auto_preflight_input(paths: JobPaths, config: dict,
                         use_project_raw: bool = False) -> None:
    """自动模式输入合同：zip 根目录直接是 00-原始输入，且必填材料齐全。

    任何缺项都抛 ``JobBlocked``（不是 failed）：作业停在总控台等人工补材料，
    不会拿默认值继续跑。``use_project_raw`` 用于 blocked 续跑：此时材料已由
    人工补到项目工作区的 00-原始输入，不再回看任务 inbox 里的原始解压包。
    """
    if not config.get("auto_mode") or not config.get("strict_input_root", True):
        return
    package_root = paths.package_dir
    raw_root = ((paths.project_root if use_project_raw else package_root)
                / "00-原始输入")
    if not raw_root.is_dir():
        try:
            children = [path.name for path in package_root.iterdir()
                        if path.is_dir()]
        except OSError:
            children = []
        if use_project_raw:
            raise JobBlocked(
                "待补充材料：项目工作区的 00-原始输入 不存在",
                "{}；请补齐材料后点总控台「继续此任务」".format(
                    paths.project_root / "00-原始输入"),
                code="INPUT_LAYOUT")
        raise JobBlocked(
            "待补充材料：输入 zip 的根目录必须直接包含 00-原始输入",
            "当前顶层目录：{}；不要多包一层项目文件夹".format(
                "、".join(children) or "（空）"),
            code="INPUT_LAYOUT")
    import wt_input_package_builder as builder
    inventory = builder.scan_raw_input(str(raw_root))
    missing = []
    if not inventory.tim_files:
        missing.append("测风塔时序文件（*.tim）")
    if not (inventory.cft_files or inventory.jwd_files):
        missing.append("测风塔及机位点坐标")
    if not inventory.power_curves:
        missing.append("功率曲线 Excel")
    try:
        import mup_tim_convert as tim_convert
        internal_tims = [
            os.path.basename(str(path)) for path in inventory.tim_files
            if str(path).lower().endswith(".tim")
            and tim_convert.is_internal_tim(path)]
    except Exception:  # noqa: BLE001 —— 检测不可用时不额外拦截
        internal_tims = []
    if internal_tims:
        missing.append("内部二进制 .tim（请提供 Windographer 文本 tim：{}）".format(
            "、".join(internal_tims[:3])))
    if missing:
        raise JobBlocked(
            "待补充材料：输入 zip 缺少必填材料",
            "；".join(missing),
            code="INPUT_INCOMPLETE")


_ESA_ROUGHNESS_TILE_RE = re.compile(
    r"(?i)ESA_WorldCover_10m_2020_v100_([NS])(\d{1,2})([EW])(\d{1,3})_Map")
_DEFAULT_ROUGHNESS_INDEX = "ESA2020.txt"
_DEFAULT_ROUGHNESS_TILE_SPAN = 3.0


def _coerce_epsg(value: Any) -> int:
    try:
        epsg = int(float(str(value or "0").strip()))
    except (TypeError, ValueError):
        return 0
    # 32767 = user-defined，不能拿来做覆盖换算。
    return epsg if 0 < epsg < 32767 else 0


def _summary_epsg(summary: dict, paths: Optional[JobPaths] = None) -> int:
    """计算域覆盖换算用的 EPSG：解析值优先，其次人工 targetEpsg。"""
    epsg = _coerce_epsg((summary or {}).get("terrain_epsg"))
    if epsg:
        return epsg
    if paths is not None:
        try:
            import wt_project_workdir_parser as parser
            params = parser.load_project_params_from_work_dir(
                str(paths.project_root)) or {}
        except Exception:  # noqa: BLE001
            params = {}
        epsg = _coerce_epsg(params.get("targetEpsg"))
    return epsg


def _roughness_tile_bounds(name: str,
                           span: float = _DEFAULT_ROUGHNESS_TILE_SPAN
                           ) -> Optional[dict]:
    """从 ESA WorldCover 3° 分幅文件名解析 WGS84 外包框。

    形如 ``ESA_WorldCover_10m_2020_v100_N45E135_Map.tif``：
    N45/E135 是分幅左下角，右上角为 N48/E138。
    """
    match = _ESA_ROUGHNESS_TILE_RE.search(str(name or ""))
    if not match:
        return None
    ns, lat_text, ew, lon_text = match.groups()
    try:
        lat = float(lat_text)
        lon = float(lon_text)
    except (TypeError, ValueError):
        return None
    if ns.upper() == "S":
        lat = -lat
    if ew.upper() == "W":
        lon = -lon
    width = max(0.1, float(span))
    bounds = {"west": lon, "south": lat,
              "east": lon + width, "north": lat + width}
    if not (-90.0 <= bounds["south"] < bounds["north"] <= 90.0):
        return None
    if not (-180.0 <= bounds["west"] < bounds["east"] <= 180.0):
        return None
    return bounds


def _domain_bbox_for_auto(paths: JobPaths, summary: dict) -> dict:
    """自动模式的计算域 WGS84 外包框；未知时 blocked（不能猜覆盖）。"""
    import mup_environment_plan as mep
    epsg = _summary_epsg(summary, paths)
    if not epsg:
        raise JobBlocked(
            "无法判断地形/粗糙度覆盖：缺少可用 EPSG",
            "请在地形 tif 写入投影、坐标文件带号或项目参数 targetEpsg 中给出",
            code="COVERAGE_UNKNOWN")
    domain = mep.domain_bbox(summary or {}, epsg)
    target = domain.get("bbox_wgs84")
    if not target:
        raise JobBlocked(
            "无法判断地形/粗糙度覆盖：计算域坐标不完整",
            str(domain.get("note") or "缺少计算域中心/半径/外圆角点"),
            code="COVERAGE_UNKNOWN")
    return target


def _check_local_terrain_coverage(paths: JobPaths, summary: dict,
                                  config: dict) -> None:
    """自动模式只接受项目本地 tif，且必须覆盖计算域外包框。"""
    terrain = str((summary or {}).get("terrain_file") or "").strip()
    if not terrain:
        raise JobBlocked(
            "缺少项目本地地形 tif",
            "自动模式不接受资料库地形；请平台下载处理好的地形 tif 到 00-原始输入",
            code="TERRAIN_MISSING")
    target = _domain_bbox_for_auto(paths, summary)
    import mup_environment_plan as mep
    bounds = mep.local_raster_bounds(terrain, epsg_default=_summary_epsg(summary, paths))
    if not bounds:
        raise JobBlocked(
            "地形 tif 无法解析覆盖范围",
            "{}；请确认是带投影的 GeoTIFF".format(os.path.basename(terrain)),
            code="TERRAIN_COVERAGE")
    state = mep.coverage_state(target, [bounds])
    if state.get("state") != "covers":
        ratio = state.get("ratio")
        detail = ("覆盖率 {:.1f}%".format(float(ratio or 0) * 100.0)
                  if ratio is not None else "覆盖未知")
        raise JobBlocked(
            "地形 tif 未覆盖完整计算域",
            "{}；{}；请补给覆盖计算域的外包框".format(
                os.path.basename(terrain), detail),
            code="TERRAIN_COVERAGE")


def _coverage_grid_points(target: dict, grid: int = 32) -> list[tuple]:
    west, east = float(target["west"]), float(target["east"])
    south, north = float(target["south"]), float(target["north"])
    count = max(2, int(grid))
    return [(
        west + (east - west) * ix / (count - 1),
        south + (north - south) * iy / (count - 1),
    ) for ix in range(count) for iy in range(count)]


def _select_tiles_until_covered(candidates: list[dict],
                                target: dict) -> list[dict]:
    """粗糙度分幅贪心选择：没有 MIN_GAIN 门槛，直到覆盖全部采样点。

    3° 分幅在边界上可能只贡献很小的一块；``mup_environment_plan.recommend_layers``
    为避免塞满列表会忽略 <0.5% 的新增覆盖，这里不能用那个门槛。
    """
    import mup_environment_plan as mep
    points = _coverage_grid_points(target)
    pool = [item for item in candidates if item.get("bounds_wgs84")]
    chosen = []
    covered: set[int] = set()
    while pool and len(covered) < len(points):
        best_index = -1
        best_new: set[int] = set()
        best_title = ""
        for index, item in enumerate(pool):
            hits = {
                point_index for point_index, (lon, lat) in enumerate(points)
                if mep.point_in_bounds(lon, lat, item["bounds_wgs84"])
            }
            new = hits - covered
            title = str(item.get("title") or "").lower()
            if (len(new) > len(best_new)
                    or (len(new) == len(best_new) and new
                        and (best_index < 0 or title < best_title))):
                best_index, best_new, best_title = index, new, title
        if best_index < 0 or not best_new:
            break
        chosen.append(pool.pop(best_index))
        covered |= best_new
    return chosen


def _auto_select_roughness_layers(paths: JobPaths, summary: dict,
                                  config: dict) -> list[dict]:
    """自动模式粗糙度：固定索引 ESA2020.txt，扫描资料库选 3° 分幅直到全覆盖。

    优先尊重 project.params.json 里显式给出的 roughnessLayers；否则扫
    ``dbo.GeoData`` 的粗糙度条目，只收 ESA WorldCover 3° 分幅，按计算域外包框
    贪心选最少的新增覆盖分幅。未登记（vault-only）分幅不能直接挂载，会被
    明确列在 blocked 原因里，要求先登记进资料库。
    """
    import wt_project_workdir_parser as parser
    params = parser.load_project_params_from_work_dir(
        str(paths.project_root)) or {}
    explicit = params.get("roughnessLayers")
    if isinstance(explicit, list) and explicit:
        params.setdefault(
            "roughnessIndexFile",
            str(config.get("auto_roughness_index") or _DEFAULT_ROUGHNESS_INDEX))
        ok, message = parser.save_project_params_to_work_dir(
            str(paths.project_root), params)
        if not ok:
            raise JobBlocked("粗糙度参数写入失败", str(message),
                             code="PARAMS_WRITE_FAILED")
        return explicit

    db = str(config.get("db") or "").strip()
    if not db:
        raise JobBlocked(
            "无法自动选择粗糙度分幅：未配置目标 MUP 库",
            "自动模式设置里填写目标库后才能扫描资料库",
            code="ROUGHNESS_LIBRARY")
    target = _domain_bbox_for_auto(paths, summary)
    span = float(config.get("auto_roughness_tile_span")
                 or _DEFAULT_ROUGHNESS_TILE_SPAN)
    try:
        import mup_environment_library as mel
        entries = mel.scan(
            db, mel.NATURE_ROUGHNESS,
            vault_root=str(config.get("vault_root") or "").strip() or None)
    except Exception as exc:  # noqa: BLE001 —— 扫描失败按待人工处理
        raise JobBlocked(
            "无法扫描粗糙度资料库",
            "{}；请检查目标库/vault 连接".format(exc),
            code="ROUGHNESS_LIBRARY") from exc

    import mup_environment_plan as mep
    candidates = []
    vault_only = []
    for entry in entries or []:
        bounds = _roughness_tile_bounds(
            getattr(entry, "file_name", "") or getattr(entry, "title", ""),
            span)
        if not bounds:
            continue
        kind = str(getattr(entry, "kind", "") or "").lower()
        if kind not in ("file", "ogc"):
            if kind == "vault":
                vault_only.append(entry)
            continue
        if getattr(entry, "bounds_wgs84", None):
            bounds = dict(entry.bounds_wgs84)
        candidates.append({
            "selector": str(getattr(entry, "id", "") or ""),
            "title": str(getattr(entry, "title", "") or ""),
            "bounds_wgs84": bounds,
            "entry": entry,
        })
    picked = _select_tiles_until_covered(candidates, target)
    if not picked:
        if vault_only:
            names = "、".join(
                str(getattr(entry, "title", "") or getattr(entry, "file_name", ""))
                for entry in vault_only[:6])
            raise JobBlocked(
                "粗糙度分幅尚未登记进资料库",
                "vault 中发现 {} 个 3° 分幅但不可直接挂载：{}；"
                "请先登记为 GeoData 后再继续".format(len(vault_only), names),
                code="ROUGHNESS_UNREGISTERED")
        raise JobBlocked(
            "没有覆盖计算域的 3° 粗糙度分幅",
            "资料库中未找到与计算域相交的 ESA WorldCover 3° 分幅",
            code="ROUGHNESS_COVERAGE")

    selected_bounds = [item.get("bounds_wgs84") for item in picked]
    state = mep.coverage_state(target, selected_bounds)
    if state.get("state") != "covers":
        ratio = state.get("ratio")
        detail = ("覆盖率 {:.1f}%".format(float(ratio or 0) * 100.0)
                  if ratio is not None else "覆盖未知")
        raise JobBlocked(
            "粗糙度分幅未覆盖完整计算域",
            "已选 {} 个分幅，{}；请补充相邻 3° 分幅".format(len(picked), detail),
            code="ROUGHNESS_COVERAGE")

    layers = []
    for item in picked:
        entry = item["entry"]
        layer = {
            "kind": "library",
            "selector": item["selector"],
            "title": item["title"] or item["selector"],
            "origin": "library",
            "bounds_wgs84": item.get("bounds_wgs84"),
        }
        kind = str(getattr(entry, "kind", "") or "").lower()
        if kind in ("file", "ogc"):
            layer["file_kind"] = kind
        layers.append(layer)
    params["roughnessLayers"] = layers
    params.setdefault(
        "roughnessIndexFile",
        str(config.get("auto_roughness_index") or _DEFAULT_ROUGHNESS_INDEX))
    ok, message = parser.save_project_params_to_work_dir(
        str(paths.project_root), params)
    if not ok:
        raise JobBlocked("粗糙度参数写入失败", str(message),
                         code="PARAMS_WRITE_FAILED")
    write_json_atomic(paths.logs / "roughness_selection.json", {
        "index": params.get("roughnessIndexFile"),
        "targetBboxWgs84": target,
        "candidates": len(candidates),
        "selected": [
            {"selector": layer["selector"], "title": layer["title"],
             "bounds_wgs84": layer.get("bounds_wgs84")}
            for layer in layers],
        "coverage": state,
    })
    return layers


def _best_extreme_row(result: dict, method: str, gust: bool) -> Optional[dict]:
    key = "{}_ve50".format(method) if gust else "{}_v50".format(method)
    rows = [row for row in (result or {}).get("rows") or []
            if isinstance(row, dict) and row.get(key) is not None]
    if not rows:
        return None
    return max(rows, key=lambda row: (float(row.get(key) or 0.0),
                                      str(row.get("mast") or "")))


def auto_preflight_project(paths: JobPaths, summary: dict, config: dict) -> dict:
    """自动模式项目预检：材料/计算域/极风。

    地形与粗糙度的库内挂载规则仍待单独优化；当前只接受项目本地文件，
    没有本地层就 blocked，不自动猜库内分幅。
    """
    if not config.get("auto_mode"):
        return summary
    summary = dict(summary or {})
    problems = []
    if not (summary.get("masts") or []):
        problems.append("没有测风塔条目")
    if not (summary.get("turbines") or []):
        problems.append("没有机位点坐标，无法建立计算域")
    terrain_candidates = list(summary.get("terrain_candidates") or [])
    if summary.get("terrain_ambiguous") or len(terrain_candidates) > 1:
        problems.append("地形候选不唯一（{} 个），需人工选择".format(
            len(terrain_candidates)))
    elif not str(summary.get("terrain_file") or "").strip():
        problems.append("缺少项目本地地形 tif")
    if not str(summary.get("turbine_curve") or "").strip():
        problems.append("缺少功率曲线 Excel")
    if problems:
        raise JobBlocked(
            "待人工确认：自动模式无法决定以下项目材料",
            "；".join(problems), code="NEEDS_REVIEW")

    # 用户 2026-12-14 口径：地形只收本地 tif 且必须覆盖计算域；
    # 粗糙度索引固定 ESA2020.txt，分幅自动从资料库选 3° 瓦片直到全覆盖。
    _check_local_terrain_coverage(paths, summary, config)
    _auto_select_roughness_layers(paths, summary, config)

    _fill_extreme_wind_defaults(paths, summary)
    return summary


def _fill_extreme_wind_defaults(paths: JobPaths, summary: dict) -> None:
    """按五倍风速法（或项目已选方法）预填极风参照塔与 50 年回归风速。"""
    import wt_project_workdir_parser as parser
    params = parser.load_project_params_from_work_dir(str(paths.project_root)) or {}
    method = str(params.get("synthesisExtremeWindMethod") or "five_times").strip()
    if method not in ("five_times", "one_year"):
        method = "five_times"
    # 用户 2026-12-14 口径：自动模式默认 V50 平均风，不要求 100 年风速。
    # 若项目落盘的是阵风类型，清掉旧值并按 V50 重算，避免类型与数值不一致。
    if str(params.get("synthesisExtremeWindType") or "0").strip() == "1":
        params.pop("synthesisExtremeWindSpeed", None)
    gust = False
    try:
        import wt_extreme_wind as extreme
        result = extreme.evaluate_project(summary.get("mast_data") or [])
    except Exception as exc:  # noqa: BLE001 —— 无评估结果时按「没有默认值」处理
        result = {"rows": [], "errors": ["极风评估异常：{}".format(exc)]}
    best = _best_extreme_row(result, method, gust)
    speed = str(params.get("synthesisExtremeWindSpeed") or "").strip()
    if best is not None:
        key = "{}_v50".format(method)
        value = float(best.get(key))
        params["synthesisExtremeWindReference"] = str(best.get("mast") or "")
        params.setdefault("synthesisExtremeWindMethod", method)
        if not speed:
            params["synthesisExtremeWindSpeed"] = "{:.1f}".format(value)
            speed = params["synthesisExtremeWindSpeed"]
    if not speed:
        errors = "；".join(str(item) for item in
                           (result.get("errors") or [])[:3])
        raise JobBlocked(
            "极风 50 年回归风速无法自动评估",
            errors or "没有可用的测风塔 tim 时序数据，请人工补充",
            code="EXTREME_WIND_MISSING")
    params["synthesisComputeExtremeWind"] = "1"
    params["synthesisExtremeWindMethod"] = method
    params["synthesisExtremeWindType"] = "0"
    ok, message = parser.save_project_params_to_work_dir(
        str(paths.project_root), params)
    if not ok:
        raise JobBlocked(
            "极风默认值写入 project.params.json 失败", str(message),
            code="PARAMS_WRITE_FAILED")


# ---------------------------------------------------------------------------
# 工作簿：project.params.json → build_workbook overrides
# ---------------------------------------------------------------------------

_PARAM_OVERRIDE_MAP = (
    ("cfdThreads", "cfd_threads"),
    ("synthesisParallelCore", "synthesis_parallel_core"),
    ("roughnessSource", "roughness_source"),
    ("roughnessIndexFile", "roughness_index"),
    ("mappingStep", "mapping_step"),
    ("mappingHeight", "mapping_height"),
    ("terrainName", "terrain_name"),
    ("targetEpsg", "target_epsg"),
    ("turbineType", "turbine_type"),
    ("cpVersion", "cp_version"),
    ("turbineSource", "turbine_source"),
    ("turbineTypeId", "turbine_type_id"),
    ("turbineVersionId", "turbine_version_id"),
    ("turbineSourceDb", "turbine_source_db"),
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
    ("synthesisExtremeWindReference", "synthesis_extreme_wind_reference"),
    ("synthesisExtremeWindType", "synthesis_extreme_wind_type"),
    ("synthesisExtremeWindSpeed", "synthesis_extreme_wind_speed"),
    ("synthesisExtremeWindSpeed100", "synthesis_extreme_wind_speed_100"),
    ("synthesisWakeMappingComputation", "synthesis_wake_mapping_computation"),
    ("synthesisWakeLargePark", "synthesis_wake_large_park_computation"),
    ("synthesisStrongWindThreshold", "synthesis_strong_wind_threshold"),
    ("synthesisRewsRotorSegments", "synthesis_rews_rotor_segments"),
    ("synthesisLargeParkZ0", "synthesis_large_park_z0"),
    ("synthesisIecTurbulenceCurtailmentCoeff",
     "synthesis_iec_turbulence_curtailment_coeff"),
)


def _scalar_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).strip()


def project_params_to_overrides(params: dict) -> dict:
    """project.params.json → build_workbook overrides（与总控台同一白名单）。"""
    source = params if isinstance(params, dict) else {}
    overrides: dict[str, Any] = {}
    for source_key, override_key in _PARAM_OVERRIDE_MAP:
        value = _scalar_text(source.get(source_key))
        if value:
            overrides[override_key] = value

    # 有序挂载计划（新键）走 mup_environment_plan 的唯一规范化/排序 owner，
    # 与控制台（WT_Launcher）保持同一套层字典；旧键只在新键缺省时兼容转发。
    import mup_environment_plan as mep
    for source_key, override_key in (
            ("terrainLayers", "terrain_layers"),
            ("roughnessLayers", "roughness_layers")):
        value = source.get(source_key)
        if isinstance(value, list):
            cleaned = mep.ordered_layers(value)
            if cleaned:
                overrides[override_key] = cleaned

    if "terrain_layers" not in overrides:
        value = source.get("terrainSelections")
        if isinstance(value, list):
            cleaned = [item for item in value if item]
            if cleaned:
                overrides["terrain_selections"] = cleaned
        value = source.get("terrainFiles")
        if isinstance(value, list):
            cleaned = [str(item).strip() for item in value
                       if str(item or "").strip()]
            if cleaned:
                overrides["terrain_files"] = cleaned
    if "roughness_layers" not in overrides:
        value = source.get("roughnessSelections")
        if isinstance(value, list):
            cleaned = [item for item in value if item]
            if cleaned:
                overrides["roughness_selections"] = cleaned

    for source_key, override_key in (
            ("synthesisNomappingElements", "synthesis_nomapping_elements"),
            ("synthesisMappingElements", "synthesis_mapping_elements")):
        value = source.get(source_key)
        if isinstance(value, list):
            cleaned = [str(item).strip() for item in value
                       if str(item or "").strip()]
            if cleaned:
                overrides[override_key] = cleaned

    for source_key, override_key in (
            ("elementTypes", "element_types"),
            ("elementVersions", "element_versions"),
            ("mappingTypes", "mapping_types"),
            ("mappingVersions", "mapping_versions")):
        value = source.get(source_key)
        if isinstance(value, dict) and value:
            overrides[override_key] = dict(value)
    return overrides


def resolve_layer_paths(layers: Iterable[dict], project_root: str | os.PathLike
                        ) -> list[dict]:
    """本地挂载层的相对路径 → 项目内实际文件（运行时绝对路径）。

    平台侧参数可能只写相对路径（如 `02-地形图/park.tif`）。按项目根、标准输入根、
    地形/粗糙度目录依次找，命中后转绝对路径；找不到保持原样，让写者 fail-closed。
    """
    root = Path(project_root)
    out: list[dict] = []
    for layer in layers or []:
        if not isinstance(layer, dict):
            continue
        item = dict(layer)
        if str(item.get("kind") or "").lower() == "local":
            raw = str(item.get("path") or "").strip()
            if raw and not os.path.isabs(raw):
                relative = Path(raw)
                candidates = [
                    root / relative,
                    root / "03-WT输入" / relative,
                    root / "03-WT输入" / "02-地形图" / relative.name,
                    root / "03-WT输入" / relative / relative.name,
                    root / "00-原始输入" / relative,
                ]
                for candidate in candidates:
                    try:
                        if candidate.is_file():
                            item["path"] = str(candidate.resolve())
                            break
                    except OSError:
                        continue
        out.append(item)
    return out


def _is_ftp_vault(value: str) -> bool:
    return str(value or "").strip().lower().startswith("ftp://")


def build_workbook_for_job(paths: JobPaths, spec: JobSpec, config: dict) -> Path:
    import mup_project_excel_fill as fill
    import wt_project_workdir_parser as parser

    params = parser.load_project_params_from_work_dir(str(paths.project_root))
    overrides = project_params_to_overrides(params)
    for key in ("terrain_layers", "roughness_layers"):
        if overrides.get(key):
            overrides[key] = resolve_layer_paths(overrides[key], paths.project_root)
    if spec.site_name:
        overrides["site_name"] = spec.site_name
    if spec.synthesis_name:
        overrides["synthesis_name"] = spec.synthesis_name
    overrides["export_output_dir"] = str(paths.project_root / "04-WT输出")
    if _is_ftp_vault(config.get("vault_root") or ""):
        overrides["export_server_result"] = True

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    xlsx = paths.chain_dir / "{}_全链_{}.xlsx".format(
        _safe_name(paths.project_root.name, "project", 60), stamp)
    paths.chain_dir.mkdir(parents=True, exist_ok=True)
    result = fill.build_workbook(
        str(paths.project_root), xlsx, overrides=overrides)
    payload = {
        "ok": bool(result.ok),
        "errors": list(result.errors or []),
        "warnings": list(result.warnings or []),
        "missing": list(result.missing or []),
        "workbook": str(xlsx),
        "rows": {key: len(value or []) for key, value in (result.rows or {}).items()},
    }
    write_json_atomic(paths.logs / "workbook_report.json", payload)
    if not result.ok:
        raise JobFailure(
            STAGE_BUILDING_WORKBOOK, "全链工作簿生成失败",
            "；".join(str(item) for item in (result.errors or [])[:8]))
    return xlsx


# ---------------------------------------------------------------------------
# 全链
# ---------------------------------------------------------------------------


def _first_failed_step(report: dict) -> str:
    for step in (report or {}).get("steps") or []:
        if str(step.get("status") or "") == "failed":
            return "{}：{}".format(
                step.get("sheet") or "?",
                str(step.get("reason") or "").strip() or "接口未给原因")
    return str((report or {}).get("stopped") or "")


def run_chain_for_job(paths: JobPaths, spec: JobSpec, config: dict,
                      status_cb: Callable[..., None],
                      cancel_event: Any = None) -> dict:
    import mup_excel_build

    xlsx = paths.chain_dir / "workbook.xlsx"
    try:
        candidates = sorted(paths.chain_dir.glob("*_全链_*.xlsx"),
                            key=lambda item: item.stat().st_mtime)
        if candidates:
            xlsx = candidates[-1]
    except OSError:
        pass

    def _on_step_start(sheet, order, total):
        status_cb(
            STAGE_RUNNING_CHAIN,
            "全链第 {}/{} 步：{}".format(order, total, sheet),
            int(order), int(total))

    def _on_step(step):
        status_cb(
            STAGE_RUNNING_CHAIN,
            "步骤 {}：{}".format(step.get("sheet") or "?", step.get("status") or ""),
            None, None,
            lastStep={
                "sheet": str(step.get("sheet") or ""),
                "status": str(step.get("status") or ""),
                "rows": int(step.get("rows") or 0),
            })

    def _on_compute(stage, payload):
        if not isinstance(payload, dict):
            return
        states = dict(payload.get("states") or {})
        done = sum(1 for value in states.values()
                   if str(value) in ("done", "completed"))
        total = max(len(states), 0)
        label = "CFD 计算" if str(stage) == "cfd" else "综合计算"
        percent = payload.get("percent")
        message = "{}：完成 {}/{}".format(label, done, total)
        if percent is not None:
            message += "，进度 {}%".format(percent)
        status_cb(STAGE_RUNNING_CHAIN, message, None, None,
                  lastCompute={
                      "stage": str(stage),
                      "states": states,
                      "percent": percent,
                  })

    def _cancel_check():
        return bool(cancel_event is not None and cancel_event.is_set())

    try:
        report = mup_excel_build.run_chain(
            xlsx,
            str(config.get("db") or ""),
            bool(config.get("apply", True)),
            paths.chain_dir,
            vault_root=config.get("vault_root") or None,
            mup_dir=config.get("mup_dir") or None,
            allow_prod=bool(config.get("allow_prod")),
            vault_preflight=bool(config.get("vault_preflight", True)),
            vault_on_existing=str(config.get("vault_on_existing") or "fail"),
            turbine_on_existing=str(config.get("turbine_on_existing") or "fail"),
            send_cfd=bool(config.get("send_cfd", True)),
            send_synthesis=bool(config.get("send_synthesis", True)),
            skip_mapping_wait=bool(config.get("skip_mapping_wait", True)),
            send_login=config.get("send_login") or None,
            owner_login=config.get("owner_login") or None,
            send_timeout_min=float(config.get("send_timeout_min", 240.0)),
            send_poll_seconds=float(config.get("send_poll_seconds", 20.0)),
            send_priority=config.get("send_priority") or None,
            send_retry_max=int(config.get("send_retry_max", 1)),
            send_retry_backoff_seconds=float(
                config.get("send_retry_backoff_seconds", 300.0)),
            on_step_start=_on_step_start,
            on_step=_on_step,
            on_compute=_on_compute,
            cancel_check=_cancel_check,
            s4_surfer=bool(config.get("s4_surfer", False)),
            s4_output_dir=str(paths.project_root / "04-WT输出"),
            s4_project_dir=str(paths.project_root),
        )
    except Exception as exc:  # noqa: BLE001
        raise JobFailure(STAGE_RUNNING_CHAIN, "全链执行异常", str(exc)) from exc

    write_json_atomic(paths.logs / "chain_report.json", report)
    if (report or {}).get("cancelled"):
        raise JobCanceled("用户/平台取消作业")
    if not (report or {}).get("ok"):
        raise JobFailure(
            STAGE_RUNNING_CHAIN, "全链未通过", _first_failed_step(report))
    return report


# ---------------------------------------------------------------------------
# 输出：收集 / 打包
# ---------------------------------------------------------------------------


def _manifest_candidates(output_dir: Path) -> list[Path]:
    try:
        return sorted(output_dir.rglob("*_offline_manifest.json"))
    except OSError:
        return []


def _resolve_manifest_output(output_dir: Path, item: dict) -> Optional[Path]:
    root = output_dir.resolve()
    raw = str(item.get("path") or "").strip()
    if raw:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = output_dir / candidate
        try:
            if candidate.is_file():
                resolved = candidate.resolve()
                if os.path.commonpath([str(root), str(resolved)]) == str(root):
                    return resolved
        except (OSError, ValueError):
            pass
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    direct = output_dir / name
    if direct.is_file():
        return direct
    try:
        for candidate in output_dir.rglob(name):
            if candidate.is_file():
                return candidate
    except OSError:
        pass
    return None


def _fallback_output(output_dir: Path, deliverable: RequiredDeliverable) -> Optional[Path]:
    patterns = {
        "synthesis": "*_S{s}.xlsx",
        "iec": "*_S{s}_IEC.xlsx",
        "frequency": "*_WRA{s}_Frequency_Matrix.txt",
        "turbulence": "*_WRA{s}_TurbulenceIntensityTotal_Matrix.txt",
    }
    pattern = patterns.get(deliverable.output_role)
    if not pattern:
        return None
    matches = sorted(output_dir.rglob(pattern.format(s=deliverable.synthesis)))
    matches = [path for path in matches if path.is_file()]
    return matches[-1] if matches else None


def collect_deliverables(output_dir: str | os.PathLike,
                          required: Iterable[RequiredDeliverable] = REQUIRED_DELIVERABLES
                          ) -> list[dict]:
    """从 04-WT输出 的离线 manifest 收集平台需要的 6 件产物。"""
    root = Path(output_dir)
    if not root.is_dir():
        raise JobFailure(STAGE_PACKAGING, "输出目录不存在", str(root))
    required_list = list(required)
    wanted = {(item.synthesis, item.output_role) for item in required_list}

    found: dict[tuple[int, str], tuple[str, Path, dict]] = {}
    for manifest_path in _manifest_candidates(root):
        payload = read_json(manifest_path, None)
        if not isinstance(payload, dict):
            continue
        try:
            synthesis = int(payload.get("synthesis") or 0)
        except (TypeError, ValueError):
            synthesis = 0
        created = str(payload.get("created_at") or "")
        for item in payload.get("outputs") or []:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "").strip()
            if (synthesis, role) not in wanted:
                continue
            path = _resolve_manifest_output(root, item)
            if path is None:
                continue
            key = (synthesis, role)
            score = (created, str(manifest_path.stat().st_mtime))
            previous = found.get(key)
            if previous is None or score > previous[0]:
                found[key] = (score, path, item)

    deliverables = []
    missing = []
    for item in required_list:
        key = (item.synthesis, item.output_role)
        entry = found.get(key)
        path = entry[1] if entry else None
        meta = entry[2] if entry else {}
        if path is None:
            path = _fallback_output(root, item)
            meta = {}
        if path is None or not path.is_file():
            missing.append("{}（综合{} {}）".format(
                item.display_name, item.synthesis, item.output_role))
            continue
        if path.stat().st_size <= 0:
            missing.append("{}（文件为空）".format(item.display_name))
            continue
        actual_sha = sha256_file(path)
        expected_sha = str(meta.get("sha256") or "").strip().lower()
        if expected_sha and actual_sha != expected_sha:
            raise JobFailure(
                STAGE_PACKAGING,
                "产物 sha256 与离线 manifest 不一致",
                "{}（{}）".format(path.name, item.display_name))
        deliverables.append({
            "role": item.role,
            "synthesis": item.synthesis,
            "outputRole": item.output_role,
            "canonical": item.canonical,
            "displayName": item.display_name,
            "source": path,
            "sourceName": path.name,
            "size": path.stat().st_size,
            "sha256": actual_sha,
        })
    if missing:
        raise JobFailure(
            STAGE_PACKAGING,
            "缺少平台所需产物（共 {} 项）".format(len(missing)),
            "；".join(missing))
    return deliverables


def package_deliverables(paths: JobPaths, deliverables: list[dict],
                         run_id: str = "") -> dict:
    """复制为稳定文件名 → delivery_manifest.json → zip → result.json。"""
    if paths.delivery_dir.exists():
        shutil.rmtree(paths.delivery_dir)
    paths.delivery_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for item in deliverables:
        target = paths.delivery_dir / item["canonical"]
        shutil.copy2(str(item["source"]), target)
        files.append({
            "role": item["role"],
            "synthesis": item["synthesis"],
            "name": item["canonical"],
            "displayName": item["displayName"],
            "sourceName": item["sourceName"],
            "size": target.stat().st_size,
            "sha256": sha256_file(target),
        })

    manifest = {
        "schema": DELIVERY_SCHEMA,
        "taskId": paths.task_id,
        "runId": str(run_id or ""),
        "createdAt": now_iso(),
        "files": files,
    }
    manifest_path = paths.delivery_dir / "delivery_manifest.json"
    write_json_atomic(manifest_path, manifest)

    zip_name = "{}_deliverables.zip".format(_safe_name(paths.task_id, "job", 80))
    zip_path = paths.outbox / zip_name
    tmp_zip = zip_path.with_name(zip_path.name + ".part")
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6) as archive:
            for path in sorted(paths.delivery_dir.iterdir()):
                if path.is_file():
                    archive.write(path, arcname=path.name)
        os.replace(tmp_zip, zip_path)
    finally:
        try:
            if tmp_zip.exists():
                tmp_zip.unlink()
        except OSError:
            pass

    result = {
        "schema": DELIVERY_SCHEMA,
        "taskId": paths.task_id,
        "runId": str(run_id or ""),
        "createdAt": manifest["createdAt"],
        "files": files,
        "zip": {
            "name": zip_name,
            "size": zip_path.stat().st_size,
            "sha256": sha256_file(zip_path),
        },
    }
    write_json_atomic(paths.result_json, result)
    return result


# ---------------------------------------------------------------------------
# 作业执行
# ---------------------------------------------------------------------------


def _noop_status(*_args: Any, **_kwargs: Any) -> None:
    return None


def run_job(spec: JobSpec, paths: JobPaths, config: dict,
            status_cb: Callable[..., None] = _noop_status,
            cancel_event: Any = None,
            downloader: Callable[..., dict] = download_input,
            extractor: Callable[..., dict] = safe_extract_zip,
            input_preparer: Callable[[JobPaths, JobSpec], dict] = prepare_project_input,
            workbook_maker: Callable[[JobPaths, JobSpec, dict], Path] = build_workbook_for_job,
            chain_runner: Callable[..., dict] = run_chain_for_job,
            deliverable_collector: Callable[[str], list[dict]] = collect_deliverables,
            packager: Callable[..., dict] = package_deliverables,
            platform_fetcher: Optional[Callable[..., dict]] = None,
            platform_uploader: Optional[Callable[..., dict]] = None) -> dict:
    """执行一次平台作业。任何失败都写 status，随后抛出异常。"""
    config = apply_runtime_config(config, spec.runtime)
    paths.ensure()
    write_json_atomic(paths.job_json, spec.to_dict())
    status = read_status(paths)
    if status.get("status") in TERMINAL_STATUSES:
        return status
    update_status(
        paths, status=STATUS_RUNNING, stage=STAGE_ACCEPTED,
        message="作业开始执行", error="")

    def add_stage(stage, message, current=None, total=None, **extra):
        status_cb(stage, message, current, total, **extra)

    def check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise JobCanceled("作业已被取消")

    def cancel_requested():
        return bool(cancel_event is not None and cancel_event.is_set())

    resume_from_project = bool(config.get("resume_from_project"))
    is_platform = bool(spec.platform)
    try:
        check_cancel()
        if resume_from_project:
            add_stage(STAGE_FETCHING_INPUT,
                      "人工继续：使用项目 00-原始输入（不重新下载）")
            for stale in (paths.chain_dir, paths.outbox):
                if stale.exists():
                    shutil.rmtree(stale)
        elif is_platform:
            add_stage(STAGE_FETCHING_INPUT, "从内网平台下载项目输入文件")
            fetch = platform_fetcher
            if fetch is None:
                import wt_platform_job as platform_job
                fetch = platform_job.fetch_platform_inputs
            input_report = fetch(
                paths, spec, config, status_cb=add_stage,
                cancel_check=cancel_requested)
            # 先把平台原始输入落到项目工作区：若下一步缺材料 blocked，人工能直接
            # 在 <项目>/00-原始输入 补齐后点「继续此任务」。
            project_raw = paths.project_root / "00-原始输入"
            if project_raw.exists():
                shutil.rmtree(project_raw)
            package_raw = paths.package_dir / "00-原始输入"
            if package_raw.is_dir():
                shutil.copytree(package_raw, project_raw)
            write_json_atomic(paths.logs / "input_download.json", {
                "source": "platform",
                "projectId": str((spec.platform or {}).get("projectId") or ""),
                "projectVersion": str(
                    (spec.platform or {}).get("projectVersion") or ""),
                "categories": (input_report or {}).get("categories") or [],
                "warnings": (input_report or {}).get("warnings") or [],
            })
        else:
            add_stage(STAGE_FETCHING_INPUT, "下载输入包")
            download = downloader(
                spec.input_url, paths.input_zip, spec.input_sha256)
            write_json_atomic(paths.logs / "input_download.json", download)

            check_cancel()
            add_stage(STAGE_EXTRACTING, "解压输入包")
            if paths.package_dir.exists():
                shutil.rmtree(paths.package_dir)
            extraction = extractor(paths.input_zip, paths.package_dir)
            write_json_atomic(paths.logs / "input_extract.json", extraction)

        check_cancel()
        if resume_from_project and is_platform:
            project_raw = paths.project_root / "00-原始输入"
            if project_raw.is_dir():
                try:
                    import wt_platform_weather as platform_weather
                    weather_report = platform_weather.prepare_platform_weather(
                        project_raw)
                except Exception as exc:  # noqa: BLE001
                    raise JobFailure(
                        STAGE_FETCHING_INPUT, "解析平台气象数据失败",
                        str(exc)) from exc
                if isinstance(weather_report, dict) and weather_report.get("matched"):
                    write_json_atomic(
                        paths.logs / "platform_weather_report.json",
                        weather_report)
                    if weather_report.get("errors"):
                        raise JobFailure(
                            STAGE_FETCHING_INPUT, "平台气象数据解析失败",
                            "；".join(str(item) for item in
                                     weather_report["errors"][:8]))
        auto_preflight_input(paths, config,
                             use_project_raw=resume_from_project)

        check_cancel()
        add_stage(STAGE_BUILDING_INPUT, "原始输入 → 03-WT输入")
        if resume_from_project:
            summary = prepare_project_input(
                paths, spec, use_project_raw=True)
        else:
            summary = input_preparer(paths, spec)
        auto_preflight_project(paths, summary, config)

        check_cancel()
        add_stage(STAGE_BUILDING_WORKBOOK, "项目文件夹 → 全链工作簿")
        workbook_maker(paths, spec, config)

        check_cancel()
        if config.get("two_phase_dry_run"):
            # 自动模式：先 dry-run 校验，再正式写库/派发计算。dry-run 不写库、
            # 不向集群派发；正式阶段才使用平台要求的长等待与派发开关。
            dry_config = dict(config)
            dry_config.update(apply=False, send_cfd=False, send_synthesis=False,
                              send_retry_max=0)
            add_stage(STAGE_RUNNING_CHAIN, "先试运行（dry-run，不写库）")
            chain_runner(paths, spec, dry_config, add_stage, cancel_event)
            if cancel_event is not None and cancel_event.is_set():
                raise JobCanceled("作业已被取消")
            check_cancel()
            add_stage(STAGE_RUNNING_CHAIN, "试运行通过，开始正式写库并计算")
        else:
            add_stage(STAGE_RUNNING_CHAIN, "开始全链构建")
        report = chain_runner(paths, spec, config, add_stage, cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise JobCanceled("作业已被取消")

        check_cancel()
        add_stage(STAGE_PACKAGING, "收集并打包平台交付物")
        output_dir = paths.project_root / "04-WT输出"
        deliverables = deliverable_collector(str(output_dir))
        run_id = str((report or {}).get("runId") or "")
        result = packager(paths, deliverables, run_id)

        upload_report = None
        if is_platform:
            check_cancel()
            add_stage(STAGE_UPLOADING,
                      "上传平台 WT 文件（101-106）并解析/保存机型")
            upload = platform_uploader
            if upload is None:
                import wt_platform_job as platform_job
                upload = platform_job.upload_platform_outputs
            upload_report = upload(
                paths, spec, config, deliverables, status_cb=add_stage,
                cancel_check=cancel_requested)

        success_message = "交付包已生成，平台可以下载"
        if is_platform:
            models = ((upload_report or {}).get("analyze") or {}).get("models")
            count = len(models) if isinstance(models, list) else \
                int(((upload_report or {}).get("analyze") or {}).get("count")
                    or 0)
            success_message = "结果已上传平台并完成机型解析/保存（{} 个机型）".format(
                count)
        update_status(
            paths,
            status=STATUS_SUCCESS,
            stage=STAGE_COMPLETED,
            message=success_message,
            resultReady=True,
            runId=run_id,
            artifacts=result.get("files") or [],
            zip=result.get("zip") or {},
            error="",
        )
        return read_status(paths)
    except JobCanceled:
        update_status(
            paths, status=STATUS_CANCELED, stage=STAGE_CANCELED,
            message="作业已被取消", resultReady=False, error="cancelled")
        raise
    except JobBlocked as exc:
        update_status(
            paths, status=STATUS_BLOCKED, stage=exc.stage,
            message=exc.message, resultReady=False,
            error=str(exc), detail=exc.detail, errorCode=exc.code)
        raise
    except JobFailure as exc:
        update_status(
            paths, status=STATUS_FAILED, stage=exc.stage,
            message=exc.message, resultReady=False,
            error=str(exc), detail=exc.detail)
        raise
    except IntranetJobError as exc:
        current = read_status(paths)
        stage = str(current.get("stage") or STAGE_FAILED)
        update_status(
            paths, status=STATUS_FAILED, stage=stage,
            message="作业失败", resultReady=False, error=str(exc))
        raise JobFailure(stage, "作业失败", str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        current = read_status(paths)
        stage = str(current.get("stage") or STAGE_FAILED)
        update_status(
            paths, status=STATUS_FAILED, stage=stage,
            message="作业异常终止", resultReady=False,
            error=str(exc))
        raise JobFailure(stage, "作业异常终止", str(exc)) from exc


# ---------------------------------------------------------------------------
# CLI：单作业联调（P0）
# ---------------------------------------------------------------------------


def _config_from_args(args) -> dict:
    return {
        "db": str(args.db or "").strip(),
        "vault_root": str(args.vault_root or "").strip(),
        "mup_dir": str(args.mup_dir or "").strip(),
        "apply": not bool(args.dry_run),
        "allow_prod": bool(args.danger_write_prod),
        "vault_preflight": not bool(args.no_vault_preflight),
        "vault_on_existing": str(args.vault_on_existing or "fail"),
        "turbine_on_existing": str(args.turbine_on_existing or "fail"),
        "send_cfd": not bool(args.no_send_cfd),
        "send_synthesis": not bool(args.no_send_synthesis),
        "skip_mapping_wait": not bool(args.no_skip_mapping_wait),
        "send_login": str(getattr(args, "send_login", "") or "").strip(),
        "owner_login": str(getattr(args, "owner_login", "") or "").strip(),
        "send_priority": args.send_priority or "MEDIUM",
        "send_timeout_min": float(args.send_timeout_min),
        "send_poll_seconds": float(args.send_poll_seconds),
        "send_retry_max": int(args.send_retry_max),
        "send_retry_backoff_seconds": float(args.send_retry_backoff_seconds),
        "s4_surfer": bool(args.s4_surfer),
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="内网平台单作业联调：输入包 → 全链 → 交付包")
    parser.add_argument("--job", required=True, help="作业 JSON 文件")
    parser.add_argument("--work-root", default=str(BASE_DIR / "logs" / "intranet_jobs"),
                        help="作业根目录（默认 logs/intranet_jobs）")
    parser.add_argument("--db", required=True, help="目标 MUP 库")
    parser.add_argument("--vault-root", default="", help="MUP vault（本地目录或 ftp://）")
    parser.add_argument("--mup-dir", default="", help="MUP 安装目录")
    parser.add_argument("--dry-run", action="store_true", help="只做解析/生成，不写库")
    parser.add_argument("--danger-write-prod", action="store_true",
                        help="允许写生产库（透传 run_chain）")
    parser.add_argument("--no-vault-preflight", action="store_true")
    parser.add_argument("--vault-on-existing", default="fail",
                        choices=("fail", "skip", "replace"))
    parser.add_argument("--turbine-on-existing", default="fail",
                        choices=("fail", "skip", "replace"))
    parser.add_argument("--no-send-cfd", action="store_true")
    parser.add_argument("--no-send-synthesis", action="store_true")
    parser.add_argument("--no-skip-mapping-wait", action="store_true")
    parser.add_argument("--send-login", default="",
                        help="MUP 发送账号（可选；密码由执行机本地配置提供）")
    parser.add_argument("--owner-login", default="",
                        help="核验目标资源归属的登录名（可选）")
    parser.add_argument("--send-priority", default="MEDIUM")
    parser.add_argument("--send-timeout-min", type=float, default=240.0)
    parser.add_argument("--send-poll-seconds", type=float, default=20.0)
    parser.add_argument("--send-retry-max", type=int, default=1)
    parser.add_argument("--send-retry-backoff-seconds", type=float, default=300.0)
    parser.add_argument("--s4-surfer", action="store_true",
                        help="额外导出 Surfer .dat / 云图 PNG（平台交付白名单不需要）")
    parser.add_argument("--json", action="store_true", help="输出作业状态 JSON")
    args = parser.parse_args(argv)

    payload = read_json(args.job, None)
    if not isinstance(payload, dict):
        print("[FAIL] 作业 JSON 无法读取：{}".format(args.job))
        return 2
    try:
        spec = normalize_job_payload(payload)
        paths = job_paths(args.work_root, spec)
        config = _config_from_args(args)
        status = run_job(spec, paths, config)
    except IntranetJobError as exc:
        print("[FAIL] {}".format(exc))
        return 2
    except Exception as exc:  # noqa: BLE001
        print("[FAIL] {}".format(exc))
        return 2
    if args.json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        print("[OK] status={} stage={} resultReady={}".format(
            status.get("status"), status.get("stage"),
            status.get("resultReady")))
        zip_info = status.get("zip") or {}
        if zip_info:
            print("交付包：{}（{} 字节）".format(
                zip_info.get("name"), zip_info.get("size")))
    return 0 if status.get("status") == STATUS_SUCCESS else 1


if __name__ == "__main__":
    sys.exit(main())