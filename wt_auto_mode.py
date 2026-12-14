# encoding: utf-8
"""总控台「自动模式」：平台 POST 一个输入 zip URL，自动跑全链并发布结果。

设计边界
--------
    · 复用 ``wt_intranet_server`` 的 HTTP/鉴权/签名下载与单 worker 串行队列；
    · 复用 ``wt_intranet_job`` 的下载、解压、原始输入标准化、全链、交付打包；
    · 本模块只补自动模式策略：项目名/站点名、重复任务/同名工程拒绝、两阶段
      执行（先 dry-run 后正式写库）、24h 计算等待、项目工作区布局。

安全
----
    · token / signing-secret / simple-key 只存在执行机本地配置文件
      ``logs/wt_auto_mode.json``（gitignore 的 logs/ 下），不进仓库；
    · 平台作业体仍受 ``normalize_job_payload`` 的凭据字段拒绝约束。
"""

from __future__ import annotations

import os
import secrets
import socket
import threading
import urllib.parse
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Optional

import wt_intranet_job as job
import wt_intranet_server as intranet_server

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "logs" / "wt_auto_mode.json"
DEFAULT_WORKSPACE = BASE_DIR / "logs" / "auto_workspace"
DEFAULT_PRIORITY = "MEDIUM"
DEFAULT_TIMEOUT_MIN = 24 * 60.0


class AutoModeError(RuntimeError):
    """自动模式启动/配置错误（消息可直接给操作员看）。"""


@dataclass
class AutoModeConfig:
    # 项目工作区：<root>/<projectName>/{00-原始输入,03-WT输入,04-WT输出}
    workspace_root: str = str(DEFAULT_WORKSPACE)
    target_db: str = ""
    target_vault: str = ""
    mup_dir: str = ""
    host: str = "0.0.0.0"
    port: int = intranet_server.DEFAULT_PORT
    public_base_url: str = ""
    token: str = ""
    signing_secret: str = ""
    simple_key: str = ""
    allow_production_write: bool = True
    dry_run_first: bool = True
    skip_mapping_wait: bool = True
    send_timeout_min: float = DEFAULT_TIMEOUT_MIN
    send_poll_seconds: float = 20.0
    send_priority: str = DEFAULT_PRIORITY
    s4_surfer: bool = False
    # 工程名口径：<projectName>-v<projectversion>；没有版本时退回 projectName。
    # 平台若在信号里显式给 mupProjectName/caseName，则以显式值为准。
    case_name_template: str = "{project}-v{version}"
    # 自动模式粗糙度：索引固定 ESA2020.txt，只选 3° 的 ESA WorldCover 分幅。
    roughness_index: str = "ESA2020.txt"
    roughness_tile_span_degrees: float = 3.0
    # 内网风资源平台开放接口（平台自动化执行实现 v2.0）：
    #   {platform_base_url}/open/v1 + X-API-Key；notify_token 校验 X-Notify-Token。
    platform_base_url: str = ""
    platform_api_key: str = ""
    notify_token: str = ""
    platform_fetch_corrected: bool = True
    platform_fetch_matrix: bool = True
    platform_task_timeout_min: float = 30.0
    platform_task_poll_seconds: float = 2.0

    @classmethod
    def load(cls, path: str | os.PathLike = DEFAULT_CONFIG_PATH) -> "AutoModeConfig":
        payload = job.read_json(path, None)
        if not isinstance(payload, dict):
            return cls()
        known = {item.name for item in fields(cls)}
        return cls(**{key: payload[key] for key in payload if key in known})

    def to_dict(self) -> dict:
        return asdict(self)

    def save(self, path: str | os.PathLike = DEFAULT_CONFIG_PATH) -> Path:
        target = Path(path)
        job.write_json_atomic(target, self.to_dict())
        return target

    def ensure_secrets(self) -> "AutoModeConfig":
        if not str(self.token or "").strip():
            self.token = secrets.token_urlsafe(24)
        if not str(self.signing_secret or "").strip():
            self.signing_secret = secrets.token_urlsafe(32)
        if not str(self.simple_key or "").strip():
            self.simple_key = secrets.token_urlsafe(24)
        return self

    def validate(self) -> list[str]:
        problems = []
        if not str(self.workspace_root or "").strip():
            problems.append("必须填写 WT Automation 工作目录")
        if not str(self.target_db or "").strip():
            problems.append("必须填写目标 MUP 库")
        if not str(self.target_vault or "").strip():
            problems.append("必须填写目标 vault（内网 ftp:// 或本地路径）")
        if not str(self.host or "").strip():
            problems.append("监听地址不能为空")
        try:
            port = int(self.port)
        except (TypeError, ValueError):
            port = -1
        if port < 0 or port > 65535:
            problems.append("监听端口必须是 0–65535")
        if not str(self.send_priority or "").strip():
            problems.append("计算作业优先级不能为空")
        try:
            timeout = float(self.send_timeout_min or 0)
        except (TypeError, ValueError):
            timeout = 0.0
        if timeout <= 0:
            problems.append("计算等待上限必须大于 0 分钟")
        platform_base = str(self.platform_base_url or "").strip()
        platform_key = str(self.platform_api_key or "").strip()
        if platform_base and not platform_key:
            problems.append("已填写平台 API 基址但缺少平台 X-API-Key")
        if platform_key and not platform_base:
            problems.append("已填写平台 X-API-Key 但缺少平台 API 基址")
        if platform_base:
            parsed = urllib.parse.urlsplit(platform_base)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
                problems.append("平台 API 基址必须是 http/https 地址")
        try:
            task_timeout = float(self.platform_task_timeout_min or 0)
        except (TypeError, ValueError):
            task_timeout = 0.0
        if task_timeout <= 0:
            problems.append("平台任务等待上限必须大于 0 分钟")
        try:
            poll_seconds = float(self.platform_task_poll_seconds or 0)
        except (TypeError, ValueError):
            poll_seconds = -1.0
        if poll_seconds < 0:
            problems.append("平台任务轮询间隔不能为负数")
        return problems


def project_name_from_input_url(input_url: Any) -> str:
    """从平台输入 zip URL 推导工程名（去扩展名，兼容 query 里的 filename）。"""
    parts = urllib.parse.urlsplit(str(input_url or ""))
    name = urllib.parse.unquote(Path(parts.path or "").name)
    # 平台常用 /download?filename=<项目名>.zip 的签名 URL；路径本身不带文件名。
    if not name.lower().endswith(".zip"):
        query = urllib.parse.parse_qs(parts.query)
        for key in ("filename", "fileName", "name"):
            if query.get(key):
                candidate = str(query[key][0] or "").strip()
                if candidate:
                    name = candidate
                    break
    if not name.lower().endswith(".zip"):
        raise job.JobRejected(
            "无法从输入 zip 文件名解析工程名；请让平台 URL 路径带 <项目名>.zip")
    name = job._safe_name(name[:-4], "", 80)
    if not name:
        raise job.JobRejected(
            "无法从输入 zip 文件名解析工程名；请让平台 URL 路径带 <项目名>.zip")
    return name


def project_version_from_payload(payload: dict) -> str:
    """平台开始信号里的版本号；兼容 projectVersion/projectversion/version。"""
    source = payload if isinstance(payload, dict) else {}
    for key in ("projectVersion", "projectversion", "version"):
        value = str(source.get(key) or "").strip()
        if value:
            return value
    return ""


def case_name_for(project: str, version: str, template: str = "") -> str:
    """MUP 工程/站点/综合名：默认 <projectName>-v<projectversion>。

    新 projectversion 必须能建出第二个 Case，因此不能与旧版本同名；
    版本为空时保持 projectName，兼容旧的“zip 文件名即工程名”作业。
    """
    base = str(project or "").strip()
    ver = str(version or "").strip()
    if not ver:
        return job._safe_name(base, "", 80)
    pattern = str(template or "{project}-v{version}")
    try:
        text = pattern.format(project=base, version=ver)
    except (KeyError, ValueError):
        text = "{}-v{}".format(base, ver)
    return job._safe_name(text, "", 80)


# 自动模式运行进度：界面（总控台遮罩）与状态行共用的 7 个可视步骤。
# 不改变作业后端 stage 语义，只把细粒度 stage 映射成用户能看懂的阶段。
AUTO_PROGRESS_STEPS = (
    ("fetch", "获取输入"),
    ("prepare", "整理校验"),
    ("workbook", "生成工作簿"),
    ("chain", "全链计算"),
    ("package", "打包成果"),
    ("upload", "回传平台"),
    ("done", "完成"),
)

_AUTO_STAGE_STEP = {
    job.STAGE_ACCEPTED: 0,
    job.STAGE_FETCHING_INPUT: 0,
    job.STAGE_EXTRACTING: 0,
    job.STAGE_BUILDING_INPUT: 1,
    job.STAGE_VALIDATING: 1,
    job.STAGE_BUILDING_WORKBOOK: 2,
    job.STAGE_RUNNING_CHAIN: 3,
    job.STAGE_PACKAGING: 4,
    job.STAGE_UPLOADING: 5,
    job.STAGE_COMPLETED: 6,
}

# 没有细粒度百分比时，按阶段给出的基线百分比；全链阶段再用 current/total 在
# 43%–86% 之间线性插值。失败/阻塞/取消永不显示 100%。
_AUTO_STAGE_PERCENT = {
    job.STAGE_ACCEPTED: 3,
    job.STAGE_FETCHING_INPUT: 10,
    job.STAGE_EXTRACTING: 18,
    job.STAGE_BUILDING_INPUT: 22,
    job.STAGE_VALIDATING: 27,
    job.STAGE_BUILDING_WORKBOOK: 34,
    job.STAGE_RUNNING_CHAIN: 46,
    job.STAGE_PACKAGING: 88,
    job.STAGE_UPLOADING: 94,
    job.STAGE_COMPLETED: 100,
}

_AUTO_STAGE_VERB = {
    job.STAGE_ACCEPTED: "准备执行",
    job.STAGE_FETCHING_INPUT: "正在获取输入",
    job.STAGE_EXTRACTING: "正在解压输入",
    job.STAGE_BUILDING_INPUT: "正在整理校验",
    job.STAGE_VALIDATING: "正在整理校验",
    job.STAGE_BUILDING_WORKBOOK: "正在生成工作簿",
    job.STAGE_RUNNING_CHAIN: "正在全链计算",
    job.STAGE_PACKAGING: "正在打包成果",
    job.STAGE_UPLOADING: "正在回传平台",
    job.STAGE_COMPLETED: "正在完成",
}


def _progress_chain_ratio(latest: dict) -> Optional[float]:
    progress = latest.get("progress")
    if not isinstance(progress, dict):
        return None
    try:
        current = float(progress.get("current") or 0)
        total = float(progress.get("total") or 0)
    except (TypeError, ValueError):
        return None
    if total <= 0 or current <= 0:
        return None
    return max(0.0, min(1.0, current / total))


def _progress_stage(latest: dict, status: str) -> str:
    stage = str(latest.get("stage") or "").strip().lower()
    if stage in _AUTO_STAGE_STEP:
        return stage
    # 失败/阻塞/取消的 stage 可能只写终态名；若已有全链 current/total，
    # 可回溯到全链阶段，让用户看到停在哪一步。
    if stage in (job.STAGE_FAILED, job.STAGE_CANCELED, job.STAGE_BLOCKED):
        if _progress_chain_ratio(latest) is not None:
            return job.STAGE_RUNNING_CHAIN
        return ""
    return stage


def _progress_percent(stage: str, latest: dict, status: str) -> int:
    if status == job.STATUS_SUCCESS:
        return 100
    if stage == job.STAGE_RUNNING_CHAIN:
        ratio = _progress_chain_ratio(latest)
        if ratio is not None:
            value = 43.0 + ratio * 43.0
            return min(99, max(43, int(round(value))))
        return int(_AUTO_STAGE_PERCENT[job.STAGE_RUNNING_CHAIN])
    value = int(_AUTO_STAGE_PERCENT.get(stage, 0))
    if status != job.STATUS_SUCCESS and value >= 100:
        value = 99
    return max(0, min(100, value))


def _progress_steps(active_index: int, active_state: str,
                    success: bool = False) -> list[dict]:
    items: list[dict] = []
    for idx, (key, label) in enumerate(AUTO_PROGRESS_STEPS):
        if success:
            state = "done"
        elif active_index >= 0 and idx < active_index:
            state = "done"
        elif active_index >= 0 and idx == active_index:
            state = active_state
        else:
            state = "pending"
        items.append({"key": key, "label": label, "state": state})
    return items


def _short_iso_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    text = text.replace("T", " ")
    return text[:19] if len(text) > 19 else text


def _progress_meta(latest: dict, snapshot: dict) -> str:
    if not latest:
        endpoint = str(snapshot.get("platformSignalUrl")
                       or snapshot.get("submitUrl") or "").strip()
        if endpoint:
            return "平台开始信号 POST：{}".format(endpoint)
        return "平台开始信号 POST 后自动进入全链构建"
    parts = []
    task_id = str(latest.get("taskId") or "").strip()
    project = str(latest.get("projectName") or "").strip()
    stamp = _short_iso_time(
        latest.get("updatedAt") or latest.get("startedAt")
        or latest.get("createdAt") or "")
    if task_id:
        parts.append("任务 {}".format(task_id))
    if project:
        parts.append("工程 {}".format(project))
    if stamp:
        parts.append("更新 {}".format(stamp))
    return " · ".join(parts)


def format_auto_mode_progress(snapshot: Any = None) -> dict:
    """把 ``AutoModeController.snapshot()`` 转成遮罩进度面板可直接绘制的视图。

    纯函数、无 Tk 依赖；所有状态（空闲/排队/运行/阻塞/成功/失败/取消/服务异常）
    都返回同一套字段，界面刷新时整块重绘即可，不需要自己判断 stage。
    """
    snap = snapshot if isinstance(snapshot, dict) else {}
    latest = snap.get("latest") if isinstance(snap.get("latest"), dict) else {}
    steps = _progress_steps(-1, "pending")
    view = {
        "mode": "idle",
        "status": "idle",
        "stage": "",
        "stepIndex": -1,
        "stepKey": "",
        "percent": 0,
        "progressText": "等待平台任务",
        "title": "等待平台下发任务",
        "badgeText": "等待任务",
        "badgeTone": "info",
        "progressTone": "info",
        "message": "平台开始信号 POST 后自动进入全链构建。",
        "meta": _progress_meta({}, snap),
        "taskId": "",
        "projectName": "",
        "alert": "",
        "showResume": False,
        "steps": steps,
    }

    if not snap.get("running"):
        if not snap:
            # 尚未拿到快照（如面板刚构建）：先显示空闲等待态，避免误报服务异常。
            return view
        last_error = str(snap.get("lastError") or "").strip()
        if last_error:
            view.update({
                "mode": "service_error",
                "status": "service_error",
                "title": "自动模式服务异常",
                "badgeText": "服务异常",
                "badgeTone": "danger",
                "progressTone": "danger",
                "progressText": "服务异常",
                "message": "自动模式服务未运行；请检查端口占用或连接配置后重启服务。",
                "alert": ("服务错误：{}".format(last_error)
                          if last_error else "自动模式服务不可用。"),
            })
        else:
            view.update({
                "mode": "service_stopped",
                "status": "service_stopped",
                "title": "自动模式服务未启动",
                "badgeText": "未启动",
                "badgeTone": "warning",
                "progressTone": "warning",
                "progressText": "服务未启动",
                "message": "打开「连接配置 → 自动模式」保存后将自动启动服务。",
            })
        return view

    if not latest:
        return view

    status = str(latest.get("status") or "").strip().lower() or job.STATUS_PENDING
    raw_stage = str(latest.get("stage") or "").strip().lower()
    stage = _progress_stage(latest, status)
    step_index = _AUTO_STAGE_STEP.get(stage, -1)
    task_id = str(latest.get("taskId") or "").strip()
    project = str(latest.get("projectName") or "").strip()
    message = str(latest.get("message") or "").strip()
    meta = _progress_meta(latest, snap)
    view.update({
        "status": status,
        "stage": raw_stage or stage,
        "taskId": task_id,
        "projectName": project,
        "meta": meta,
    })

    if status == job.STATUS_SUCCESS:
        percent = 100
        view.update({
            "mode": "success",
            "stage": raw_stage or job.STAGE_COMPLETED,
            "stepIndex": len(AUTO_PROGRESS_STEPS) - 1,
            "stepKey": AUTO_PROGRESS_STEPS[-1][0],
            "percent": percent,
            "progressText": "全部 7 个步骤已完成 · 100%",
            "title": "任务已完成",
            "badgeText": "已完成",
            "badgeTone": "success",
            "progressTone": "success",
            "message": message or "结果已上传平台并完成机型解析/保存。",
            "alert": "",
            "showResume": False,
            "steps": _progress_steps(-1, "done", success=True),
        })
        return view

    if status == job.STATUS_PENDING:
        percent = 4
        active = step_index if step_index >= 0 else 0
        step_key = AUTO_PROGRESS_STEPS[active][0]
        view.update({
            "mode": "pending",
            "stepIndex": active,
            "stepKey": step_key,
            "percent": percent,
            "progressText": "已排队 · 等待执行 · {}%".format(percent),
            "title": "任务已排队：等待执行",
            "badgeText": "排队中",
            "badgeTone": "info",
            "progressTone": "info",
            "message": message or "任务已受理，等待自动模式执行。",
            "steps": _progress_steps(active, "active"),
        })
        return view

    if status == job.STATUS_BLOCKED:
        percent = _progress_percent(stage, latest, status)
        active = step_index
        step_key = AUTO_PROGRESS_STEPS[active][0] if active >= 0 else ""
        detail = str(latest.get("detail") or "").strip()
        error = str(latest.get("error") or "").strip()
        code = str(latest.get("errorCode") or "").strip()
        reason = detail or error
        if code and reason:
            alert = "待人工原因（{}）：{}".format(code, reason)
        elif reason:
            alert = "待人工原因：{}".format(reason)
        else:
            alert = "任务已暂停，请补齐材料后点击「继续此任务」。"
        if active >= 0:
            label = AUTO_PROGRESS_STEPS[active][1]
            progress_text = "第 {}/7 步 · {}（已暂停 · {}%）".format(
                active + 1, label, percent)
        else:
            progress_text = "已暂停 · {}%".format(percent)
        view.update({
            "mode": "blocked",
            "stepIndex": active,
            "stepKey": step_key,
            "percent": percent,
            "progressText": progress_text,
            "title": "任务已暂停：等待人工补充材料",
            "badgeText": "待人工",
            "badgeTone": "warning",
            "progressTone": "warning",
            "message": message or "请补齐项目 00-原始输入 后点击「继续此任务」。",
            "alert": alert,
            "showResume": True,
            "steps": _progress_steps(active, "blocked"),
        })
        return view

    if status == job.STATUS_CANCELED:
        percent = _progress_percent(stage, latest, status)
        active = step_index
        step_key = AUTO_PROGRESS_STEPS[active][0] if active >= 0 else ""
        if active >= 0:
            label = AUTO_PROGRESS_STEPS[active][1]
            progress_text = "第 {}/7 步 · {}（已取消 · {}%）".format(
                active + 1, label, percent)
        else:
            progress_text = "已取消 · {}%".format(percent)
        view.update({
            "mode": "canceled",
            "stepIndex": active,
            "stepKey": step_key,
            "percent": percent,
            "progressText": progress_text,
            "title": "任务已取消",
            "badgeText": "已取消",
            "badgeTone": "muted",
            "progressTone": "warning",
            "message": message or "任务已被取消。",
            "alert": "",
            "showResume": False,
            "steps": _progress_steps(active, "canceled"),
        })
        return view

    if status == job.STATUS_RUNNING:
        percent = _progress_percent(stage, latest, status)
        active = step_index
        step_key = AUTO_PROGRESS_STEPS[active][0] if active >= 0 else ""
        if active >= 0:
            label = AUTO_PROGRESS_STEPS[active][1]
            progress_text = "第 {}/7 步 · {} · {}%".format(
                active + 1, label, percent)
            title = _AUTO_STAGE_VERB.get(stage) or "正在{}".format(label)
        else:
            progress_text = "运行中 · {}%".format(percent)
            title = "自动任务运行中"
        view.update({
            "mode": "running",
            "stepIndex": active,
            "stepKey": step_key,
            "percent": percent,
            "progressText": progress_text,
            "title": title,
            "badgeText": "运行中",
            "badgeTone": "primary",
            "progressTone": "progress",
            "message": message or "{}…".format(title),
            "alert": "",
            "showResume": False,
            "steps": _progress_steps(active, "active"),
        })
        return view

    # failed 或未知状态：按失败展示，保留原阶段的不完整进度，绝不显示 100%。
    percent = _progress_percent(stage, latest, status)
    active = step_index
    step_key = AUTO_PROGRESS_STEPS[active][0] if active >= 0 else ""
    detail = str(latest.get("detail") or "").strip()
    error = str(latest.get("error") or "").strip()
    reason = detail or error
    alert = ("失败详情：{}".format(reason) if reason
             else "任务执行失败，请查看运行日志或任务状态详情。")
    if active >= 0:
        label = AUTO_PROGRESS_STEPS[active][1]
        progress_text = "第 {}/7 步 · {}（失败 · {}%）".format(
            active + 1, label, percent)
    else:
        progress_text = "执行失败 · {}%".format(percent)
    view.update({
        "mode": "failed",
        "stepIndex": active,
        "stepKey": step_key,
        "percent": percent,
        "progressText": progress_text,
        "title": "任务执行失败",
        "badgeText": "执行失败",
        "badgeTone": "danger",
        "progressTone": "danger",
        "message": message or "任务执行失败。",
        "alert": alert,
        "showResume": False,
        "steps": _progress_steps(active, "failed"),
    })
    return view


def _local_ip() -> str:
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))
            return str(probe.getsockname()[0] or "127.0.0.1")
        finally:
            probe.close()
    except OSError:
        try:
            return str(socket.gethostbyname(socket.gethostname()) or "127.0.0.1")
        except OSError:
            return "127.0.0.1"


def _default_project_probe(db: str, name: str) -> str:
    """只读检查目标库同名工程/站点；返回非空字符串表示拒绝原因。"""
    import mup_project_import as project_io
    import mup_site_import as site_io

    for label, module in (("工程", project_io), ("站点", site_io)):
        info = module.probe_existing_target(db, name) or {}
        if info.get("exists"):
            return "目标库已有同名{} {!r}（Id={}）；自动模式拒绝重名 Case".format(
                label, name, info.get("id") or "?")
    return ""


class AutoJobManager(intranet_server.JobManager):
    """在基础作业管理器上加自动模式命名与重复拒绝。"""

    def __init__(self, work_root, config, runner=None, log_path=None,
                 project_probe=None):
        super().__init__(
            work_root, config, runner=runner,
            log_path=log_path or intranet_server.DEFAULT_LOG)
        self.project_probe = project_probe or _default_project_probe

    def _duplicate_project(self, db: str, name: str) -> str:
        if not db or not name:
            return ""
        try:
            return self.project_probe(db, name)
        except Exception as exc:  # noqa: BLE001 —— 查库失败不阻断提交，写者仍会 fail-closed
            self._log("自动模式同名预检失败（{}）：{}".format(name, exc))
            return ""

    def submit(self, payload: dict) -> dict:
        raw = dict(payload or {})
        input_url = str(raw.get("inputUrl") or raw.get("input_url")
                        or raw.get("fileUrl") or "").strip()
        explicit = str(raw.get("projectName") or "").strip()
        project = job._safe_name(explicit, "", 80) if explicit \
            else project_name_from_input_url(input_url)
        if not project:
            raise job.JobRejected("工程名不能为空")
        version = project_version_from_payload(raw)
        explicit_case = job._safe_name(
            str(raw.get("mupProjectName") or raw.get("caseName") or ""), "", 80)
        case_name = explicit_case or case_name_for(
            project, version, str(self.config.get("case_name_template") or ""))
        if not case_name:
            raise job.JobRejected("工程名不能为空")
        raw["projectName"] = case_name
        if not str(raw.get("siteName") or "").strip():
            raw["siteName"] = case_name
        if not str(raw.get("synthesisName") or "").strip():
            raw["synthesisName"] = case_name

        spec = job.normalize_job_payload(raw)
        with self._lock:
            paths = self._paths(spec)
            if spec.task_id in self._jobs or paths.job_json.exists():
                raise job.JobRejected(
                    "taskId 已存在，拒绝重复推送：{}".format(spec.task_id))
            if spec.idempotency_key and spec.idempotency_key in self._idempotency:
                raise job.JobRejected(
                    "idempotencyKey 已存在，拒绝重复推送：{}".format(
                        spec.idempotency_key))
            if paths.project_root.exists():
                try:
                    occupied = any(paths.project_root.iterdir())
                except OSError:
                    occupied = True
                if occupied:
                    raise job.JobRejected(
                        "项目工作目录已存在，自动模式不覆盖已有任务：{}；"
                        "请人工清理或改用新的项目名".format(paths.project_root))
            duplicate = self._duplicate_project(
                str(self.config.get("db") or "").strip(), project)
            if duplicate:
                raise job.JobRejected(duplicate)
            return super().submit(raw)

    def _platform_existing(self, task_id: str) -> Optional[dict]:
        status = self.get_status(task_id)
        if status is not None:
            return status
        try:
            incomplete = (self.work_root / task_id / "job.json").is_file()
        except OSError:
            incomplete = False
        if incomplete:
            return {"taskId": task_id, "status": job.STATUS_PENDING,
                    "statusMissing": True}
        return None

    def submit_platform_signal(self, payload: dict) -> dict:
        """接收平台 4.1 流程完成信号：按 projectId+projectVersion 幂等。

        首次：生成确定性 taskId 并提交平台作业；重复：直接返回已有作业状态，
        不重复下载、不重复执行（平台失败最多重试 4 次，均返回 2xx）。
        """
        identity = job.normalize_platform_signal(payload)
        task_id = job.platform_task_id(
            identity["projectId"], identity["projectVersion"])
        with self._lock:
            existing = self._platform_existing(task_id)
            if existing is not None:
                existing["platformDuplicate"] = True
                self._log(
                    "平台信号重复，直接返回已有作业：projectId={} "
                    "projectVersion={} taskId={}".format(
                        identity["projectId"],
                        identity["projectVersion"], task_id))
                return existing
            job_payload = {
                "taskId": task_id,
                "platform": identity,
                "projectName": identity["projectName"],
                "projectVersion": identity["projectVersion"],
                "idempotencyKey": "platform:{}:{}".format(
                    identity["projectId"], identity["projectVersion"]),
            }
            status = self.submit(job_payload)
            status["platformDuplicate"] = False
            self._log("受理平台流程完成信号：projectId={} projectVersion={} "
                      "projectName={} taskId={}".format(
                          identity["projectId"], identity["projectVersion"],
                          identity["projectName"], task_id))
            return status


class AutoModeController:
    """自动模式生命周期：启动/停止 HTTP 服务，给总控台提供状态快照。"""

    def __init__(self, config_path: str | os.PathLike = DEFAULT_CONFIG_PATH,
                 manager_factory=AutoJobManager,
                 server_factory=intranet_server.IntranetServer):
        self.config_path = Path(config_path)
        self.manager_factory = manager_factory
        self.server_factory = server_factory
        self.config = AutoModeConfig.load(self.config_path)
        self._lock = threading.RLock()
        self._manager = None
        self._server = None
        self._thread = None
        self._started_at = ""
        self.last_error = ""

    @property
    def running(self) -> bool:
        return bool(self._server is not None and self._thread is not None
                    and self._thread.is_alive())

    def start(self, config: Optional[AutoModeConfig] = None) -> dict:
        with self._lock:
            if self.running:
                return self.snapshot()
            cfg = config or self.config
            cfg.ensure_secrets()
            problems = cfg.validate()
            if problems:
                raise AutoModeError("；".join(problems))
            workspace = Path(cfg.workspace_root).resolve()
            workspace.mkdir(parents=True, exist_ok=True)
            state_root = workspace / "_任务"
            state_root.mkdir(parents=True, exist_ok=True)
            log_path = state_root / "auto_server.log"
            server_config = {
                "db": cfg.target_db,
                "vault_root": cfg.target_vault,
                "mup_dir": cfg.mup_dir,
                "apply": True,
                "allow_prod": bool(cfg.allow_production_write),
                "vault_preflight": True,
                "vault_on_existing": "fail",
                "turbine_on_existing": "fail",
                "send_cfd": True,
                "send_synthesis": True,
                "skip_mapping_wait": bool(cfg.skip_mapping_wait),
                "send_login": "",
                "owner_login": "",
                "send_priority": cfg.send_priority,
                "send_timeout_min": float(cfg.send_timeout_min),
                "send_poll_seconds": float(cfg.send_poll_seconds),
                "send_retry_max": 0,
                "send_retry_backoff_seconds": 300.0,
                "s4_surfer": bool(cfg.s4_surfer),
                "auto_mode": True,
                "strict_input_root": True,
                "two_phase_dry_run": bool(cfg.dry_run_first),
                "workspace_root": str(workspace),
                "case_name_template": cfg.case_name_template,
                "auto_roughness_index": cfg.roughness_index,
                "auto_roughness_tile_span": float(cfg.roughness_tile_span_degrees),
                "platform_base_url": cfg.platform_base_url,
                "platform_api_key": cfg.platform_api_key,
                "platform_fetch_corrected": bool(cfg.platform_fetch_corrected),
                "platform_fetch_matrix": bool(cfg.platform_fetch_matrix),
                "platform_task_timeout_min": float(cfg.platform_task_timeout_min),
                "platform_task_poll_seconds": float(cfg.platform_task_poll_seconds),
            }
            manager = None
            try:
                manager = self.manager_factory(
                    state_root, server_config, log_path=str(log_path))
                server = self.server_factory(
                    (cfg.host, int(cfg.port)), manager,
                    cfg.token, cfg.signing_secret,
                    public_base_url=cfg.public_base_url,
                    log_path=str(log_path),
                    simple_key=cfg.simple_key,
                    notify_token=cfg.notify_token)
            except Exception as exc:  # noqa: BLE001 —— 端口占用/配置错误统一收敛
                if manager is not None:
                    try:
                        manager.close()
                    except Exception:  # noqa: BLE001
                        pass
                self.last_error = "自动模式启动失败：{}".format(exc)
                raise AutoModeError(self.last_error) from exc
            thread = threading.Thread(
                target=server.serve_forever, name="wt-auto-http", daemon=True)
            thread.start()
            self._manager = manager
            self._server = server
            self._thread = thread
            self._started_at = job.now_iso()
            self.config = cfg
            cfg.save(self.config_path)
            self.last_error = ""
            return self.snapshot()

    def stop(self, wait_seconds: float = 10.0) -> None:
        with self._lock:
            server = self._server
            manager = self._manager
            thread = self._thread
            self._server = None
            self._manager = None
            self._thread = None
            if server is not None:
                try:
                    server.shutdown()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    server.server_close()
                except Exception:  # noqa: BLE001
                    pass
            if thread is not None:
                try:
                    thread.join(timeout=max(0.1, float(wait_seconds)))
                except Exception:  # noqa: BLE001
                    pass
            if manager is not None:
                try:
                    manager.close()
                except Exception:  # noqa: BLE001
                    pass
            self._started_at = ""

    def resume(self, task_id: str) -> dict:
        """人工补齐 00-原始输入 后，从 blocked 原任务继续。"""
        with self._lock:
            if not self.running or self._manager is None:
                raise AutoModeError("自动模式未启动，无法继续任务")
            return self._manager.resume(task_id)

    def _base_url(self) -> str:
        cfg = self.config
        if str(cfg.public_base_url or "").strip():
            return str(cfg.public_base_url).rstrip("/")
        port = int(cfg.port or intranet_server.DEFAULT_PORT)
        if self._server is not None:
            try:
                port = int(self._server.server_address[1])
            except (IndexError, TypeError, ValueError):
                pass
        return "http://{}:{}".format(_local_ip(), port)

    def snapshot(self, limit: int = 20) -> dict:
        with self._lock:
            base = self._base_url()
            key = urllib.parse.quote(str(self.config.simple_key or ""), safe="")
            public_config = self.config.to_dict()
            public_config["token"] = "***" if public_config.get("token") else ""
            public_config["signing_secret"] = (
                "***" if public_config.get("signing_secret") else "")
            public_config["platform_api_key"] = (
                "***" if public_config.get("platform_api_key") else "")
            public_config["notify_token"] = (
                "***" if public_config.get("notify_token") else "")
            out = {
                "running": self.running,
                "startedAt": self._started_at,
                "lastError": self.last_error,
                "config": public_config,
                "baseUrl": base,
                "fixedResultUrl": "{}/simple/result.zip?key={}".format(base, key),
                "submitUrl": "{}/simple/jobs?key={}".format(base, key),
                "apiSubmitUrl": "{}/api/jobs".format(base),
                "platformSignalUrl": "{}/platform/signal".format(base),
            }
            if not self.running or self._manager is None:
                out.update({"latest": None, "recent": [], "counts": {}})
                return out
            try:
                statuses = self._manager.list_statuses(limit)
            except Exception as exc:  # noqa: BLE001
                statuses = []
                out["lastError"] = "读取作业状态失败：{}".format(exc)
            counts: dict[str, int] = {}
            for status in statuses:
                state = str(status.get("status") or "")
                counts[state] = counts.get(state, 0) + 1
            out["recent"] = statuses
            out["latest"] = statuses[0] if statuses else None
            out["counts"] = counts
            return out


_CONTROLLER: Optional[AutoModeController] = None


def get_controller() -> AutoModeController:
    """进程内单例；总控台开关只操作这一份服务。"""
    global _CONTROLLER
    if _CONTROLLER is None:
        _CONTROLLER = AutoModeController()
    return _CONTROLLER