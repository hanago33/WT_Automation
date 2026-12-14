# encoding: utf-8
"""内网风资源平台作业服务（HTTP）。

职责
----
    · 平台提交作业：``POST /api/jobs``（Bearer token）
    · 平台轮询状态：``GET /api/jobs/{taskId}``
    · 平台取结果清单：``GET /api/jobs/{taskId}/result``（仅 success 且 resultReady）
    · 平台下载产物：``GET /api/jobs/{taskId}/artifacts/{name}``（签名 URL）
    · 平台取消作业：``POST /api/jobs/{taskId}/cancel``

文件输入/输出与全链编排在 ``wt_intranet_job``；本模块只负责 HTTP、鉴权、签名下载、
单作业串行调度与状态暴露。设计上是执行机上的独立进程（默认端口 8770），不改动
现有总控台与 ``wt_task_server`` 的行为。

安全
----
    · 控制面：Bearer token（``Authorization`` 或 ``?token=``）。
    · 下载面：HMAC-SHA256 短期签名 URL（``expires`` + ``sig``）；也接受 Bearer。
    · 状态/结果/清单不写口令、连接串、本机绝对路径。
    · 输入 URL 的 query（签名参数）不写日志。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

import wt_intranet_job as job

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_PORT = 8770
DEFAULT_WORK_ROOT = str(BASE_DIR / "logs" / "intranet_jobs")
DEFAULT_LOG = str(BASE_DIR / "logs" / "intranet_server.log")
MAX_BODY_BYTES = 512 * 1024
DEFAULT_ARTIFACT_TTL = 24 * 3600


def _now() -> str:
    return job.now_iso()


def _redact(text: Any) -> str:
    value = str(text or "")
    # 常见口令/令牌/连接串片段不做展示；状态里只保留可读原因。
    value = re.sub(r"(?i)(password|passwd|pwd|token|secret)\s*[=:]\s*\S+",
                   r"\1=***", value)
    return value


class JobManager:
    """单 worker 串行队列；一个执行机同一时间只跑一个 MUP 全链。"""

    def __init__(self, work_root: str | os.PathLike, config: dict,
                 runner: Optional[Callable[..., dict]] = None,
                 log_path: str | os.PathLike = DEFAULT_LOG):
        self.work_root = Path(work_root).resolve()
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.config = dict(config or {})
        self.runner = runner or job.run_job
        self.log_path = str(log_path)
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._jobs: dict[str, dict] = {}
        self._idempotency: dict[str, str] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._worker = threading.Thread(
            target=self._worker_loop, name="wt-intranet-worker", daemon=True)
        self._recover_jobs()
        self._worker.start()

    # -- 日志 ---------------------------------------------------------------
    def _log(self, message: str) -> None:
        line = "[{}] {}\n".format(_now(), _redact(message))
        try:
            directory = os.path.dirname(os.path.abspath(self.log_path))
            os.makedirs(directory, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as file_obj:
                file_obj.write(line)
        except OSError:
            pass

    # -- 恢复 ---------------------------------------------------------------
    def _recover_jobs(self) -> None:
        try:
            roots = [path for path in self.work_root.iterdir() if path.is_dir()]
        except OSError:
            roots = []
        for root in roots:
            job_file = root / "job.json"
            if not job_file.is_file():
                continue
            payload = job.read_json(job_file, None)
            if not isinstance(payload, dict):
                continue
            try:
                spec = job.normalize_job_payload(payload)
                paths = job.job_paths(self.work_root, spec)
            except job.IntranetJobError as exc:
                self._log("恢复作业失败 {}：{}".format(root.name, exc))
                continue
            status = job.read_status(paths)
            self._jobs[spec.task_id] = {
                "spec": spec,
                "paths": paths,
                "cancel": threading.Event(),
            }
            if spec.idempotency_key:
                self._idempotency[spec.idempotency_key] = spec.task_id
            state = str(status.get("status") or job.STATUS_PENDING)
            if state == job.STATUS_RUNNING:
                job.update_status(
                    paths,
                    status=job.STATUS_FAILED,
                    stage=job.STAGE_FAILED,
                    message="执行机重启，未完成作业已终止",
                    resultReady=False,
                    error="执行机重启：请重新提交作业")
                self._log("作业 {} 从 running 恢复为 failed（执行机重启）".format(
                    spec.task_id))
            elif state == job.STATUS_PENDING:
                self._queue.put(spec.task_id)
                self._log("作业 {} 重新入队（pending）".format(spec.task_id))

    # -- 提交/查询/取消 ------------------------------------------------------
    def submit(self, payload: dict) -> dict:
        spec = job.normalize_job_payload(payload)
        with self._lock:
            if spec.idempotency_key:
                existing_id = self._idempotency.get(spec.idempotency_key)
                if existing_id:
                    existing = self.get_status(existing_id)
                    if existing:
                        existing["idempotentReplay"] = True
                        return existing
            existing_job = self._jobs.get(spec.task_id)
            if existing_job is not None:
                existing = self.get_status(spec.task_id)
                if existing:
                    existing["idempotentReplay"] = True
                    return existing

            paths = job.job_paths(self.work_root, spec)
            if paths.job_json.exists():
                raise job.IntranetJobError(
                    "taskId 已存在且作业记录不完整：{}".format(spec.task_id))
            paths.ensure()
            job.write_json_atomic(paths.job_json, spec.to_dict())
            job.update_status(paths, **job.initial_status(spec.task_id))
            self._jobs[spec.task_id] = {
                "spec": spec,
                "paths": paths,
                "cancel": threading.Event(),
            }
            if spec.idempotency_key:
                self._idempotency[spec.idempotency_key] = spec.task_id
            self._queue.put(spec.task_id)
            self._log("受理作业 {}（input={}）".format(
                spec.task_id, job.redact_url(spec.input_url)))
            return self.get_status(spec.task_id) or job.initial_status(spec.task_id)

    def _job_entry(self, task_id: str) -> Optional[dict]:
        with self._lock:
            entry = self._jobs.get(task_id)
            if entry is not None:
                return entry
        # 服务重启后，作业目录还在但内存表未加载：按目录恢复一次。
        root = self.work_root / job._safe_name(task_id, "job", 80)
        job_file = root / "job.json"
        if not job_file.is_file():
            return None
        payload = job.read_json(job_file, None)
        if not isinstance(payload, dict):
            return None
        try:
            spec = job.normalize_job_payload(payload)
            paths = job.job_paths(self.work_root, spec)
        except job.IntranetJobError:
            return None
        entry = {"spec": spec, "paths": paths, "cancel": threading.Event()}
        with self._lock:
            self._jobs[spec.task_id] = entry
        return entry

    def get_status(self, task_id: str) -> Optional[dict]:
        entry = self._job_entry(task_id)
        if entry is None:
            return None
        status = job.read_status(entry["paths"])
        status["taskId"] = task_id
        return status

    def list_statuses(self, limit: int = 50) -> list[dict]:
        with self._lock:
            task_ids = list(self._jobs)
        statuses = []
        for task_id in task_ids:
            status = self.get_status(task_id)
            if status:
                statuses.append(status)
        statuses.sort(key=lambda item: str(item.get("updatedAt") or ""), reverse=True)
        return statuses[:max(1, min(int(limit or 50), 200))]

    def cancel(self, task_id: str) -> Optional[dict]:
        entry = self._job_entry(task_id)
        if entry is None:
            return None
        entry["cancel"].set()
        status = job.read_status(entry["paths"])
        if status.get("status") == job.STATUS_PENDING:
            job.update_status(
                entry["paths"],
                status=job.STATUS_CANCELED,
                stage=job.STAGE_CANCELED,
                message="作业在排队阶段被取消",
                resultReady=False,
                cancelRequested=True,
                error="cancelled")
        else:
            job.update_status(
                entry["paths"], cancelRequested=True,
                message=str(status.get("message") or "") or "已请求取消")
        self._log("作业 {} 请求取消".format(task_id))
        return self.get_status(task_id)

    def artifact_path(self, task_id: str, name: str) -> Optional[Path]:
        entry = self._job_entry(task_id)
        if entry is None:
            return None
        safe = str(name or "").strip()
        if not safe or safe != Path(safe).name or "/" in safe or "\\" in safe:
            return None
        outbox = entry["paths"].outbox
        for candidate in (outbox / "deliverables" / safe, outbox / safe):
            if candidate.is_file():
                try:
                    resolved = candidate.resolve()
                    if os.path.commonpath(
                            [str(outbox.resolve()), str(resolved)]) == str(outbox.resolve()):
                        return resolved
                except (OSError, ValueError):
                    continue
        return None

    def result_files(self, task_id: str) -> Optional[dict]:
        entry = self._job_entry(task_id)
        if entry is None:
            return None
        payload = job.read_json(entry["paths"].result_json, None)
        return payload if isinstance(payload, dict) else None

    def status_url(self, task_id: str, base: str) -> str:
        return "{}/api/jobs/{}".format(base.rstrip("/"),
                                       urllib.parse.quote(task_id, safe=""))

    def result_url(self, task_id: str, base: str) -> str:
        return "{}/api/jobs/{}/result".format(
            base.rstrip("/"), urllib.parse.quote(task_id, safe=""))

    # -- worker -------------------------------------------------------------
    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                task_id = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if self._stop.is_set():
                # 停服时已出队但未启动的作业保持 pending，重启后按目录恢复重排；
                # 不要把它记成 canceled（否则重启后永远不会再跑）。
                try:
                    self._queue.task_done()
                except ValueError:
                    pass
                break
            try:
                self._run_one(task_id)
            except Exception as exc:  # noqa: BLE001 —— worker 不能因单任务异常退出
                self._log("worker 未捕获异常 {}：{}".format(task_id, exc))
            finally:
                try:
                    self._queue.task_done()
                except ValueError:
                    pass

    def _run_one(self, task_id: str) -> None:
        entry = self._job_entry(task_id)
        if entry is None:
            return
        spec = entry["spec"]
        paths = entry["paths"]
        cancel_event = entry["cancel"]
        if cancel_event.is_set():
            job.update_status(
                paths, status=job.STATUS_CANCELED,
                stage=job.STAGE_CANCELED,
                message="作业在启动前被取消", resultReady=False,
                cancelRequested=True, error="cancelled")
            return
        job.update_status(
            paths, status=job.STATUS_RUNNING, stage=job.STAGE_ACCEPTED,
            message="作业开始执行", resultReady=False, error="")
        self._log("开始作业 {}".format(task_id))

        def status_cb(stage, message, current=None, total=None, **extra):
            job.set_stage(paths, stage, message, current, total, **extra)

        try:
            self.runner(spec, paths, self.config, status_cb, cancel_event)
        except job.JobCanceled as exc:
            job.update_status(
                paths, status=job.STATUS_CANCELED,
                stage=job.STAGE_CANCELED,
                message=str(exc) or "作业已取消", resultReady=False,
                cancelRequested=True, error="cancelled")
            self._log("作业 {} 已取消".format(task_id))
        except job.JobFailure as exc:
            job.update_status(
                paths, status=job.STATUS_FAILED, stage=exc.stage,
                message=exc.message, resultReady=False,
                error=str(exc), detail=exc.detail)
            self._log("作业 {} 失败（{}）：{}".format(
                task_id, exc.stage, exc.message))
        except Exception as exc:  # noqa: BLE001
            status = job.read_status(paths)
            stage = str(status.get("stage") or job.STAGE_FAILED)
            job.update_status(
                paths, status=job.STATUS_FAILED, stage=stage,
                message="作业异常终止", resultReady=False, error=str(exc))
            self._log("作业 {} 异常：{}".format(task_id, exc))
        else:
            status = job.read_status(paths)
            if status.get("status") not in job.TERMINAL_STATUSES:
                job.update_status(
                    paths, status=job.STATUS_FAILED,
                    stage=job.STAGE_FAILED,
                    message="执行器返回但未写终态", resultReady=False,
                    error="runner returned without terminal status")
                self._log("作业 {} 未写终态，已标记 failed".format(task_id))
            else:
                self._log("作业 {} 终态 {}".format(task_id, status.get("status")))

    def close(self) -> None:
        # 先让在跑的作业看到取消信号（run_job 在各阶段边界检查），再停 worker；
        # 队列里未启动的作业不会被执行，重启后按 pending 重新入队。
        with self._lock:
            for entry in self._jobs.values():
                entry["cancel"].set()
        self._stop.set()
        self._worker.join(timeout=10.0)


def _sign(secret: str, task_id: str, name: str, expires: int) -> str:
    message = "{}\n{}\n{}".format(task_id, name, int(expires)).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _signed_url(base: str, secret: str, task_id: str, name: str,
                ttl: int = DEFAULT_ARTIFACT_TTL) -> str:
    expires = int(time.time()) + max(60, int(ttl or DEFAULT_ARTIFACT_TTL))
    sig = _sign(secret, task_id, name, expires)
    return "{}/api/jobs/{}/artifacts/{}?expires={}&sig={}".format(
        base.rstrip("/"),
        urllib.parse.quote(task_id, safe=""),
        urllib.parse.quote(name, safe=""),
        expires,
        sig,
    )


class IntranetServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, manager: JobManager, auth_token: str,
                 signing_secret: str, public_base_url: str = "",
                 log_path: str = DEFAULT_LOG, artifact_ttl: int = DEFAULT_ARTIFACT_TTL):
        super().__init__(address, IntranetHandler)
        self.manager = manager
        self.auth_token = str(auth_token or "")
        self.signing_secret = str(signing_secret or "")
        self.public_base_url = str(public_base_url or "").rstrip("/")
        self.log_path = str(log_path)
        self.artifact_ttl = max(60, int(artifact_ttl or DEFAULT_ARTIFACT_TTL))

    def log_message(self, format, *args):  # noqa: A002 - 基类签名
        pass

    def _log(self, message: str) -> None:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.log_path)), exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as file_obj:
                file_obj.write("[{}] {}\n".format(_now(), _redact(message)))
        except OSError:
            pass


class IntranetHandler(BaseHTTPRequestHandler):
    server_version = "WTIntranet/1.0"
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, format, *args):  # noqa: A002 - 基类签名
        pass

    # -- 基础响应 -----------------------------------------------------------
    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_error(self, status: int, message: str, code: str = "") -> None:
        payload = {"ok": False, "error": _redact(message)}
        if code:
            payload["code"] = code
        self._send_json(payload, status=status)

    def _read_json_body(self) -> tuple[Optional[dict], Optional[str]]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return None, "Content-Length 无效"
        if length <= 0:
            return None, "请求体为空"
        if length > MAX_BODY_BYTES:
            return None, "请求体超过上限 {} 字节".format(MAX_BODY_BYTES)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None, "请求体不是合法 UTF-8 JSON"
        if not isinstance(payload, dict):
            return None, "请求体必须是 JSON 对象"
        return payload, None

    # -- 鉴权 ---------------------------------------------------------------
    def _supplied_token(self) -> str:
        auth = str(self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        for key in ("token", "authToken"):
            values = query.get(key)
            if values:
                return str(values[0] or "").strip()
        return ""

    def _auth_ok(self) -> bool:
        expected = str(getattr(self.server, "auth_token", "") or "")
        supplied = self._supplied_token()
        if not expected:
            return False
        return bool(supplied) and secrets.compare_digest(supplied, expected)

    def _require_auth(self) -> bool:
        if self._auth_ok():
            return True
        self._send_error(401, "未授权：缺少或错误的 Bearer token", "unauthorized")
        return False

    # -- 路由 ---------------------------------------------------------------
    def _parts(self) -> list[str]:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        return [urllib.parse.unquote(part) for part in path.split("/") if part]

    def do_GET(self) -> None:  # noqa: N802 - 基类约定
        parts = self._parts()
        if parts == ["api", "health"]:
            manager = self.server.manager
            self._send_json({
                "ok": True,
                "service": "wt-intranet",
                "time": _now(),
                "queueDepth": manager._queue.qsize() if hasattr(manager, "_queue") else 0,
            })
            return
        # 下载面先走签名校验：平台拿到的签名 URL 不带 Bearer token。
        if len(parts) == 5 and parts[:2] == ["api", "jobs"] and parts[3] == "artifacts":
            self._send_artifact(parts[2], parts[4])
            return
        if not self._require_auth():
            return
        if parts[:2] != ["api", "jobs"]:
            self._send_error(404, "接口不存在", "not_found")
            return
        if len(parts) == 2:
            limit = 50
            parsed = urllib.parse.urlsplit(self.path)
            values = urllib.parse.parse_qs(parsed.query).get("limit")
            if values:
                try:
                    limit = int(values[0])
                except (TypeError, ValueError):
                    limit = 50
            self._send_json({
                "ok": True,
                "jobs": self.server.manager.list_statuses(limit=limit),
            })
            return
        task_id = parts[2]
        if len(parts) == 3:
            self._send_task(task_id)
            return
        if len(parts) == 4 and parts[3] == "result":
            self._send_result(task_id)
            return
        if len(parts) == 5 and parts[3] == "artifacts":
            self._send_artifact(task_id, parts[4])
            return
        self._send_error(404, "接口不存在", "not_found")

    def do_HEAD(self) -> None:  # noqa: N802
        parts = self._parts()
        if len(parts) == 5 and parts[:2] == ["api", "jobs"] and parts[3] == "artifacts":
            self._send_artifact(parts[2], parts[4], head_only=True)
            return
        self._send_error(405, "不支持 HEAD", "method_not_allowed")

    def do_POST(self) -> None:  # noqa: N802
        parts = self._parts()
        if not self._require_auth():
            return
        if parts == ["api", "jobs"]:
            self._submit()
            return
        if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "cancel":
            self._cancel(parts[2])
            return
        self._send_error(404, "接口不存在", "not_found")

    # -- 业务 ---------------------------------------------------------------
    def _base_url(self) -> str:
        configured = str(getattr(self.server, "public_base_url", "") or "").rstrip("/")
        if configured:
            return configured
        host = str(self.headers.get("Host") or "").strip()
        if host:
            return "http://{}".format(host)
        address = self.server.server_address
        return "http://{}:{}".format(address[0], address[1])

    def _submit(self) -> None:
        payload, error = self._read_json_body()
        if error:
            self._send_error(400, error, "invalid_request")
            return
        try:
            status = self.server.manager.submit(payload)
        except job.IntranetJobError as exc:
            self._send_error(400, str(exc), "invalid_job")
            return
        except Exception as exc:  # noqa: BLE001
            self.server._log("提交作业异常：{}".format(exc))
            self._send_error(500, "提交作业失败", "internal_error")
            return
        task_id = str(status.get("taskId") or "")
        base = self._base_url()
        payload = {
            "ok": True,
            "taskId": task_id,
            "status": status.get("status"),
            "stage": status.get("stage"),
            "statusUrl": self.server.manager.status_url(task_id, base),
            "resultUrl": self.server.manager.result_url(task_id, base),
        }
        if status.get("idempotentReplay"):
            payload["idempotentReplay"] = True
        self._send_json(payload, status=202)

    def _send_task(self, task_id: str) -> None:
        status = self.server.manager.get_status(task_id)
        if status is None:
            self._send_error(404, "作业不存在", "not_found")
            return
        base = self._base_url()
        status["statusUrl"] = self.server.manager.status_url(task_id, base)
        status["resultUrl"] = self.server.manager.result_url(task_id, base)
        self._send_json({"ok": True, "task": status})

    def _send_result(self, task_id: str) -> None:
        status = self.server.manager.get_status(task_id)
        if status is None:
            self._send_error(404, "作业不存在", "not_found")
            return
        base = self._base_url()
        state = str(status.get("status") or "")
        if state != job.STATUS_SUCCESS or not status.get("resultReady"):
            self._send_json({
                "ok": True,
                "ready": False,
                "taskId": task_id,
                "status": state,
                "stage": status.get("stage"),
                "message": status.get("message") or "结果尚未就绪",
                "progress": status.get("progress") or {},
                "updatedAt": status.get("updatedAt") or "",
                "error": status.get("error") or "",
            })
            return
        result = self.server.manager.result_files(task_id)
        if not result:
            self._send_json({
                "ok": True,
                "ready": False,
                "taskId": task_id,
                "status": state,
                "stage": status.get("stage"),
                "message": "结果已标记完成但交付清单缺失",
                "updatedAt": status.get("updatedAt") or "",
                "error": "delivery result missing",
            })
            return
        secret = str(getattr(self.server, "signing_secret", "") or "")
        files = []
        for item in result.get("files") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if not name:
                continue
            entry = dict(item)
            entry["url"] = _signed_url(
                base, secret, task_id, name,
                ttl=int(getattr(self.server, "artifact_ttl", DEFAULT_ARTIFACT_TTL)))
            files.append(entry)
        zip_info = dict(result.get("zip") or {})
        if zip_info.get("name"):
            zip_info["url"] = _signed_url(
                base, secret, task_id, str(zip_info.get("name")),
                ttl=int(getattr(self.server, "artifact_ttl", DEFAULT_ARTIFACT_TTL)))
        self._send_json({
            "ok": True,
            "ready": True,
            "taskId": task_id,
            "status": state,
            "stage": status.get("stage"),
            "runId": result.get("runId") or status.get("runId") or "",
            "createdAt": result.get("createdAt") or "",
            "files": files,
            "zip": zip_info,
            "updatedAt": status.get("updatedAt") or "",
        })

    def _cancel(self, task_id: str) -> None:
        status = self.server.manager.cancel(task_id)
        if status is None:
            self._send_error(404, "作业不存在", "not_found")
            return
        self._send_json({"ok": True, "task": status}, status=202)

    def _check_artifact_signature(self, task_id: str, name: str) -> bool:
        secret = str(getattr(self.server, "signing_secret", "") or "")
        if not secret:
            return False
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        try:
            expires = int((query.get("expires") or ["0"])[0])
        except (TypeError, ValueError):
            return False
        sig = str((query.get("sig") or [""])[0])
        if not sig or expires < int(time.time()):
            return False
        expected = _sign(secret, task_id, name, expires)
        return secrets.compare_digest(sig, expected)

    def _send_artifact(self, task_id: str, name: str,
                       head_only: bool = False) -> None:
        if not self._auth_ok() and not self._check_artifact_signature(task_id, name):
            self._send_error(403, "下载链接无效或已过期", "forbidden")
            return
        path = self.server.manager.artifact_path(task_id, name)
        if path is None:
            self._send_error(404, "产物不存在", "not_found")
            return
        try:
            size = path.stat().st_size
        except OSError:
            self._send_error(404, "产物不可读", "not_found")
            return
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        start, end = 0, size - 1
        range_header = str(self.headers.get("Range") or "").strip()
        partial = False
        if range_header.startswith("bytes="):
            raw = range_header[6:].split(",", 1)[0]
            left, _, right = raw.partition("-")
            try:
                if left.strip():
                    start = int(left)
                if right.strip():
                    end = int(right)
            except ValueError:
                self._send_error(416, "Range 无效", "range_not_satisfiable")
                return
            if start < 0 or end < start or start >= size:
                self._send_error(416, "Range 越界", "range_not_satisfiable")
                return
            end = min(end, size - 1)
            partial = True

        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header(
            "Content-Disposition",
            'attachment; filename="{}"'.format(path.name.replace('"', "")))
        self.send_header("Cache-Control", "no-store")
        if partial:
            self.send_header(
                "Content-Range", "bytes {}-{}/{}".format(start, end, size))
        self.end_headers()
        if head_only:
            return
        try:
            with open(path, "rb") as file_obj:
                file_obj.seek(start)
                remaining = length
                while remaining > 0:
                    block = file_obj.read(min(1024 * 1024, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
        except (BrokenPipeError, ConnectionResetError):
            pass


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
        description="WT Automation 内网平台作业服务（文件输入/输出/状态）")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--work-root", default=DEFAULT_WORK_ROOT,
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
                        help="额外导出 Surfer .dat / 云图 PNG（平台白名单不需要）")
    parser.add_argument("--token", default=os.environ.get("WT_INTRANET_TOKEN", ""),
                        help="控制面 Bearer token（默认取 WT_INTRANET_TOKEN）")
    parser.add_argument("--signing-secret",
                        default=os.environ.get("WT_INTRANET_SIGNING_SECRET", ""),
                        help="下载签名密钥（默认取 WT_INTRANET_SIGNING_SECRET）")
    parser.add_argument("--public-base-url", default="",
                        help="平台可达的服务基址，如 http://10.102.96.20:8770；"
                             "留空则按请求 Host 推导")
    parser.add_argument("--artifact-ttl", type=int, default=DEFAULT_ARTIFACT_TTL,
                        help="下载签名有效期（秒，默认 24h）")
    parser.add_argument("--log", default=DEFAULT_LOG)
    args = parser.parse_args(argv)

    token = str(args.token or "").strip()
    secret = str(args.signing_secret or "").strip()
    if not token:
        parser.error("必须提供 --token 或 WT_INTRANET_TOKEN")
    if not secret:
        parser.error("必须提供 --signing-secret 或 WT_INTRANET_SIGNING_SECRET")
    if not str(args.db or "").strip():
        parser.error("必须提供 --db")

    config = _config_from_args(args)
    manager = JobManager(args.work_root, config, log_path=args.log)
    server = IntranetServer(
        (args.host, args.port), manager, token, secret,
        public_base_url=args.public_base_url, log_path=args.log,
        artifact_ttl=args.artifact_ttl)
    host, port = server.server_address[:2]
    print("[OK] WT 内网作业服务已启动：http://{}:{}".format(host, port))
    print("     作业根目录：{}".format(manager.work_root))
    print("     目标库：{}  apply={} send_cfd={} send_synthesis={}".format(
        config.get("db"), config.get("apply"),
        config.get("send_cfd"), config.get("send_synthesis")))
    print("     控制面：Authorization: Bearer <token>")
    print("     下载面：签名 URL（artifact ttl {}s）".format(args.artifact_ttl))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[STOP] 收到 Ctrl-C，正在退出")
    finally:
        server.server_close()
        manager.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())