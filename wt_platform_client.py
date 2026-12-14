# encoding: utf-8
"""内网风资源平台开放接口客户端（《平台自动化执行实现》v2.0）。

只依赖标准库，覆盖目标侧需要的全部平台接口：

    · 4.2 文件清单        GET  /projects/{pid}/versions/{v}/files
    · 4.3 分类打包下载    GET  /projects/{pid}/versions/{v}/files/{filePathId}/download
    · 4.4 单文件下载      GET  /projects/{pid}/versions/{v}/files/{fileId}/download
    · 4.5 订正测风数据    POST/GET .../corrected-series/tasks[/{taskId}[/download]]
    · 4.6 湍流矩阵        POST/GET .../matrix/tasks[/{taskId}[/download]]
    · 4.7 上传文件        POST .../files/{filePathId}/upload（multipart/form-data）
    · 4.8 删除文件        DELETE .../files/{fileId}
    · 4.9 解析机型        POST .../wt/analyze
    · 4.10 保存机型       POST .../wt/wec-types

约定：
    · 接口前缀 ``{BASE_URL}/open/v1``，鉴权头 ``X-API-Key``；
    · 下载 302 手动跟随；跨域重定向时不再携带 ``X-API-Key``，避免把平台密钥
      泄露给对象存储/文件直链主机；
    · 异常消息与日志只出现脱敏 URL（scheme/host/path），不出现 query/密钥；
    · 所有接口响应统一是 ``{code, message, data}``，非 2xx 或 code != 200 抛
      ``PlatformApiError``（带 HTTP status/code/message 便于上层区分 404/409）。
"""

from __future__ import annotations

import io
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

DEFAULT_TIMEOUT = 60.0
DEFAULT_DOWNLOAD_TIMEOUT = 600.0
DEFAULT_POLL_INTERVAL = 2.0
_MAX_ERROR_BODY = 1024 * 1024
_MAX_REDIRECTS = 5
_CHUNK = 1024 * 1024
_DOWNLOAD_CATEGORIES = (50, 51, 18, 55)


class PlatformError(RuntimeError):
    """平台接口调用失败（消息可直接给操作员看）。"""


class PlatformApiError(PlatformError):
    """平台返回非 2xx 或业务 code != 200。"""

    def __init__(self, message: str, status: int = 0, code: Any = None,
                 payload: Any = None, url: str = ""):
        self.status = int(status or 0)
        self.code = code
        self.payload = payload if isinstance(payload, dict) else {}
        self.url = str(url or "")
        detail = str(message or "平台接口调用失败")
        if self.status:
            detail = "HTTP {}：{}".format(self.status, detail)
        super().__init__(detail)


class PlatformNotFound(PlatformApiError):
    """404：项目/版本不存在，或分类无文件。"""

    def __init__(self, message: str = "未找到", **kwargs: Any):
        kwargs.setdefault("status", 404)
        super().__init__(message, **kwargs)


class PlatformConflict(PlatformApiError):
    """409：任务未完成/结果未生成/打包超限。"""

    def __init__(self, message: str = "平台冲突", **kwargs: Any):
        kwargs.setdefault("status", 409)
        super().__init__(message, **kwargs)


class PlatformTaskFailed(PlatformError):
    """平台异步任务 status=failed。"""

    def __init__(self, message: str, payload: Optional[dict] = None):
        self.payload = payload if isinstance(payload, dict) else {}
        super().__init__(str(message or "平台任务失败"))


class PlatformTimeout(PlatformError):
    """等待平台异步任务超时。"""


class PlatformCanceled(PlatformError):
    """等待平台异步任务期间收到取消请求。"""


def redact_url(url: str) -> str:
    """URL → scheme://host[:port]/path；不输出 query、fragment 与 userinfo。"""
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
    except ValueError:
        return "(invalid-url)"
    host = parts.hostname or ""
    port = ":{}".format(parts.port) if parts.port else ""
    return "{}://{}{}{}".format(parts.scheme or "", host, port, parts.path or "")


def _header(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    try:
        value = headers.get(name)
    except Exception:  # noqa: BLE001
        value = None
    if value is not None:
        return str(value)
    # dict 大小写不敏感兜底
    try:
        lowered = name.lower()
        for key, item in headers.items():
            if str(key).lower() == lowered:
                return str(item)
    except Exception:  # noqa: BLE001
        pass
    return ""


def _safe_filename(name: str, fallback: str = "download.bin",
                   limit: int = 200) -> str:
    raw = str(name or "").strip().replace("\\", "/")
    raw = raw.rsplit("/", 1)[-1]
    raw = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw).strip(" .")
    if not raw or raw in (".", ".."):
        raw = fallback
    if len(raw) > limit:
        stem, dot, suffix = raw.rpartition(".")
        if dot and len(suffix) <= 16:
            raw = stem[: max(1, limit - len(suffix) - 1)] + "." + suffix
        else:
            raw = raw[:limit]
    return raw or fallback


def _unique_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    index = 1
    while True:
        other = directory / "{}_{}{}".format(stem, index, suffix)
        if not other.exists():
            return other
        index += 1


def _filename_from_headers(headers: Any) -> str:
    raw = _header(headers, "Content-Disposition")
    if not raw:
        return ""
    match = re.search(r"filename\*\s*=\s*([^;]+)", raw, re.IGNORECASE)
    if match:
        value = match.group(1).strip().strip('"')
        if "''" in value:
            charset, encoded = value.split("''", 1)
            try:
                return urllib.parse.unquote(encoded, encoding=charset or "utf-8")
            except LookupError:
                return urllib.parse.unquote(encoded)
        return urllib.parse.unquote(value)
    match = re.search(r'filename\s*=\s*"((?:[^"\\]|\\.)*)"', raw,
                      re.IGNORECASE)
    if match:
        return match.group(1).replace('\\"', '"')
    match = re.search(r"filename\s*=\s*([^;]+)", raw, re.IGNORECASE)
    if match:
        return match.group(1).strip().strip('"')
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁用 urllib 自动重定向，交由客户端手动跟随并处理鉴权头。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class _HttpResult:
    """统一响应包装：真实 HTTPResponse 与错误响应（BytesIO）都可按流读取。"""

    def __init__(self, status: int, headers: Any, source: Any):
        self.status = int(status)
        self.headers = headers
        self._source = source

    def read(self, size: int = -1) -> bytes:
        return self._source.read(size)

    def close(self) -> None:
        try:
            self._source.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "_HttpResult":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def _json_payload(raw: bytes, url: str) -> Any:
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


class PlatformClient:
    """内网风资源平台开放接口客户端。"""

    def __init__(self, base_url: str, api_key: str, *,
                 timeout: float = DEFAULT_TIMEOUT,
                 download_timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
                 poll_interval: float = DEFAULT_POLL_INTERVAL,
                 log: Optional[Callable[[str], None]] = None):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.api_key = str(api_key or "").strip()
        if not self.base_url:
            raise ValueError("platform base_url 不能为空")
        parsed = urllib.parse.urlsplit(self.base_url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise ValueError("platform base_url 必须是 http/https 地址")
        if not self.api_key:
            raise ValueError("platform api_key 不能为空")
        self.timeout = max(0.1, float(timeout))
        self.download_timeout = max(0.1, float(download_timeout or timeout))
        self.poll_interval = max(0.0, float(poll_interval))
        self._log = log or (lambda _message: None)
        self._origin = "{}://{}".format(
            parsed.scheme.lower(),
            parsed.netloc or parsed.hostname)
        base_path = (parsed.path or "").rstrip("/")
        if base_path.endswith("/open/v1"):
            self._api_root = "{}://{}{}".format(
                parsed.scheme.lower(), parsed.netloc, base_path)
        else:
            self._api_root = "{}://{}{}/open/v1".format(
                parsed.scheme.lower(), parsed.netloc, base_path)
        self._opener = urllib.request.build_opener(_NoRedirect())

    # -- HTTP 基础 -----------------------------------------------------------
    def _api_url(self, path: str) -> str:
        text = str(path or "")
        if text.startswith("http://") or text.startswith("https://"):
            return text
        if text.startswith("/open/v1/"):
            return self._origin + text
        return self._api_root + "/" + text.lstrip("/")

    @staticmethod
    def _quote(value: Any) -> str:
        return urllib.parse.quote(str(value), safe="")

    def _project_path(self, project_id: str, version: Any) -> str:
        return "projects/{}/versions/{}".format(
            self._quote(project_id), self._quote(version))

    def _open_raw(self, method: str, path_or_url: str, *,
                  query: Optional[dict] = None,
                  json_body: Any = None,
                  raw_body: Optional[bytes] = None,
                  extra_headers: Optional[dict] = None,
                  timeout: Optional[float] = None,
                  follow_redirects: bool = True) -> _HttpResult:
        url = self._api_url(path_or_url)
        if query:
            pairs = []
            for key, value in query.items():
                if value is None:
                    continue
                if isinstance(value, (list, tuple)):
                    value = ",".join(str(item) for item in value)
                pairs.append((str(key), str(value)))
            if pairs:
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode(
                    pairs, safe=",")
        method_upper = str(method or "GET").upper()
        headers = {
            "Accept": "application/json, */*",
            "User-Agent": "WT_Automation/1.0",
        }
        body: Optional[bytes] = None
        if raw_body is not None:
            body = raw_body
        elif json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        for key, value in (extra_headers or {}).items():
            headers[str(key)] = str(value)
        headers.setdefault("X-API-Key", self.api_key)

        redirects = 0
        current_url = url
        current_method = method_upper
        while True:
            request = urllib.request.Request(
                current_url, data=body, headers=dict(headers),
                method=current_method)
            request_timeout = timeout or self.timeout
            try:
                response = self._opener.open(request, timeout=request_timeout)
                return _HttpResult(
                    int(getattr(response, "status", 200) or 200),
                    response.headers, response)
            except urllib.error.HTTPError as exc:
                code = int(exc.code or 0)
                location = _header(exc.headers, "Location")
                if (follow_redirects and code in (301, 302, 303, 307, 308)
                        and location and redirects < _MAX_REDIRECTS):
                    try:
                        exc.close()
                    except Exception:  # noqa: BLE001
                        pass
                    next_url = urllib.parse.urljoin(current_url, location)
                    old = urllib.parse.urlsplit(current_url)
                    new = urllib.parse.urlsplit(next_url)
                    old_origin = "{}://{}".format(
                        old.scheme.lower(), old.netloc.lower())
                    new_origin = "{}://{}".format(
                        new.scheme.lower(), new.netloc.lower())
                    if new_origin != old_origin:
                        # 文件直链/对象存储不接收平台 API Key。
                        headers.pop("X-API-Key", None)
                    if code == 303 or (
                            code in (301, 302) and current_method == "POST"):
                        current_method = "GET"
                        body = None
                        headers.pop("Content-Type", None)
                        headers.pop("Content-Length", None)
                    current_url = next_url
                    redirects += 1
                    continue
                try:
                    raw = exc.read(_MAX_ERROR_BODY)
                except Exception:  # noqa: BLE001
                    raw = b""
                error_headers = exc.headers
                try:
                    exc.close()
                except Exception:  # noqa: BLE001
                    pass
                return _HttpResult(code, error_headers, io.BytesIO(raw))
            except urllib.error.URLError as exc:
                raise PlatformError(
                    "平台接口不可达：{}（{}）".format(
                        redact_url(current_url), exc.reason)) from exc
            except (TimeoutError, OSError) as exc:
                raise PlatformError(
                    "平台接口请求失败：{}（{}）".format(
                        redact_url(current_url), exc)) from exc

    def _api_error(self, result: _HttpResult, url_path: str) -> PlatformApiError:
        raw = result.read(_MAX_ERROR_BODY)
        payload = _json_payload(raw, url_path)
        if isinstance(payload, dict):
            message = str(payload.get("message") or "").strip()
            code = payload.get("code")
        else:
            message = raw.decode("utf-8", errors="replace").strip()[:300]
            code = None
        message = message or "平台接口返回错误"
        kwargs = {"status": result.status, "code": code, "payload": payload,
                  "url": url_path}
        if result.status == 404:
            return PlatformNotFound(message, **kwargs)
        if result.status == 409:
            return PlatformConflict(message, **kwargs)
        return PlatformApiError(message, **kwargs)

    def _request_json(self, method: str, path: str, *,
                      query: Optional[dict] = None,
                      json_body: Any = None,
                      raw_body: Optional[bytes] = None,
                      extra_headers: Optional[dict] = None,
                      expected: Iterable[int] = (200,)) -> Any:
        expected_set = {int(item) for item in expected}
        with self._open_raw(
                method, path, query=query, json_body=json_body,
                raw_body=raw_body, extra_headers=extra_headers) as result:
            if result.status not in expected_set:
                raise self._api_error(result, path)
            raw = result.read()
        payload = _json_payload(raw, path)
        if not isinstance(payload, dict):
            raise PlatformApiError(
                "平台响应不是合法 JSON 对象", status=result.status,
                url=path)
        code = payload.get("code")
        if code is not None:
            try:
                code_ok = int(code) == 200
            except (TypeError, ValueError):
                code_ok = False
            if not code_ok:
                message = str(payload.get("message") or "平台业务返回失败")
                raise PlatformApiError(
                    message, status=result.status, code=code,
                    payload=payload, url=path)
        return payload.get("data")

    # -- 4.2 文件清单 --------------------------------------------------------
    def list_files(self, project_id: str, version: Any,
                   file_path_ids: Optional[Iterable[int]] = None) -> dict:
        path = self._project_path(project_id, version) + "/files"
        query = {}
        if file_path_ids:
            query["filePathIds"] = ",".join(
                str(int(item)) for item in file_path_ids)
        data = self._request_json("GET", path, query=query)
        if data is None:
            return {"projectId": str(project_id),
                    "projectVersion": version, "categories": []}
        if not isinstance(data, dict):
            raise PlatformApiError(
                "文件清单响应 data 不是对象", status=200, payload=data,
                url=path)
        data.setdefault("categories", [])
        return data

    # -- 下载 ---------------------------------------------------------------
    def _download_response(self, path_or_url: str, dest_path: Path, *,
                           known_name: str = "") -> dict:
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with self._open_raw(
                "GET", path_or_url, timeout=self.download_timeout) as result:
            if result.status != 200:
                raise self._api_error(result, redact_url(path_or_url))
            filename = _safe_filename(
                _filename_from_headers(result.headers) or known_name
                or dest_path.name, dest_path.name)
            # 调用方已决定目标路径则原样写；文件名提取只用于下载元数据。
            tmp = dest_path.with_name(dest_path.name + ".part")
            size = 0
            try:
                with open(tmp, "wb") as handle:
                    while True:
                        block = result.read(_CHUNK)
                        if not block:
                            break
                        size += len(block)
                        handle.write(block)
                if size <= 0:
                    raise PlatformError("平台下载文件为空：{}".format(
                        redact_url(path_or_url)))
                tmp.replace(dest_path)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
        return {"path": str(dest_path), "name": filename, "size": size}

    def _download_to(self, path_or_url: str, dest_dir: Path,
                     known_name: str = "") -> dict:
        """下载到目录：文件名取 Content-Disposition/known_name，重名去重。"""
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        with self._open_raw(
                "GET", path_or_url, timeout=self.download_timeout) as result:
            if result.status != 200:
                raise self._api_error(result, redact_url(path_or_url))
            filename = _safe_filename(
                _filename_from_headers(result.headers) or known_name
                or "download.bin")
            target = _unique_path(dest_dir, filename)
            tmp = dest_dir / (".{}.part".format(secrets.token_hex(6)))
            size = 0
            try:
                with open(tmp, "wb") as handle:
                    while True:
                        block = result.read(_CHUNK)
                        if not block:
                            break
                        size += len(block)
                        handle.write(block)
                if size <= 0:
                    raise PlatformError("平台下载文件为空：{}".format(
                        redact_url(path_or_url)))
                tmp.replace(target)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
        return {"path": str(target), "name": target.name, "size": size}

    def download_single_file(self, project_id: str, version: Any, file_id: str,
                             dest_dir: str | Path,
                             file_name: str = "") -> dict:
        path = "{}/files/{}/download".format(
            self._project_path(project_id, version), self._quote(file_id))
        return self._download_to(path, Path(dest_dir), known_name=file_name)

    def download_category(self, project_id: str, version: Any,
                          file_path_id: int, dest_dir: str | Path,
                          known_files: Optional[list] = None) -> dict:
        """4.3 分类打包下载：处理 404 / 302 / 200 zip / 409 逐文件。"""
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        path = "{}/files/{}/download".format(
            self._project_path(project_id, version), int(file_path_id))
        known = [item for item in (known_files or []) if isinstance(item, dict)]
        with self._open_raw(
                "GET", path, timeout=self.download_timeout) as result:
            status = result.status
            if status == 404:
                return {"filePathId": int(file_path_id), "status": 404,
                        "skipped": True, "files": []}
            if status == 409:
                raw = result.read(_MAX_ERROR_BODY)
                payload = _json_payload(raw, path)
                if not isinstance(payload, dict):
                    payload = {}
                data = payload.get("data") if isinstance(
                    payload.get("data"), dict) else {}
                items = data.get("files") if isinstance(
                    data.get("files"), list) else []
                if not items:
                    raise PlatformConflict(
                        str(payload.get("message") or "分类打包失败"),
                        payload=payload, url=path)
                files = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    file_id = str(item.get("fileId") or "").strip()
                    file_name = str(item.get("fileName") or "").strip()
                    download_url = str(item.get("downloadUrl") or "").strip()
                    if download_url:
                        saved = self._download_to(
                            download_url, dest, known_name=file_name)
                    elif file_id:
                        saved = self.download_single_file(
                            project_id, version, file_id, dest,
                            file_name=file_name)
                    else:
                        continue
                    files.append({
                        "fileId": file_id,
                        "fileName": saved.get("name") or file_name,
                        "size": saved.get("size", 0),
                        "source": "409-files",
                    })
                return {"filePathId": int(file_path_id), "status": 409,
                        "files": files}
            if status != 200:
                raise self._api_error(result, path)
            content_type = _header(result.headers, "Content-Type").lower()
            filename = _safe_filename(
                _filename_from_headers(result.headers)
                or (str(known[0].get("fileName") or "") if len(known) == 1 else "")
                or "{}.bin".format(file_path_id))
            tmp = dest / (".{}.part".format(secrets.token_hex(6)))
            size = 0
            try:
                with open(tmp, "wb") as handle:
                    while True:
                        block = result.read(_CHUNK)
                        if not block:
                            break
                        size += len(block)
                        handle.write(block)
                if size <= 0:
                    raise PlatformError("平台下载分类 {} 为空".format(
                        file_path_id))
                # Content-Type 已明确 zip 或实际就是 zip（含单文件 zip）。
                is_zip = ("zip" in content_type) or _is_zip_file(tmp)
                if is_zip:
                    import wt_intranet_job as job
                    try:
                        with zipfile.ZipFile(tmp, "r") as archive:
                            names = [str(info.filename)
                                     for info in archive.infolist()
                                     if not info.is_dir()]
                        extraction = job.safe_extract_zip(tmp, dest)
                    except zipfile.BadZipFile as exc:
                        raise PlatformError(
                            "平台返回的分类 zip 损坏：filePathId={}".format(
                                file_path_id)) from exc
                    except Exception as exc:  # noqa: BLE001
                        raise PlatformError(
                            "平台分类 zip 解压失败（filePathId={}）：{}".format(
                                file_path_id, exc)) from exc
                    files = []
                    for name in names:
                        target = dest / Path(name.replace("\\", "/"))
                        files.append({
                            "fileId": "",
                            "fileName": name,
                            "size": target.stat().st_size
                            if target.is_file() else 0,
                            "source": "zip",
                        })
                    return {"filePathId": int(file_path_id), "status": 200,
                            "kind": "zip", "extracted": extraction.get("files"),
                            "files": files}
                target = _unique_path(dest, filename)
                tmp.replace(target)
                return {"filePathId": int(file_path_id), "status": 200,
                        "kind": "file",
                        "files": [{"fileId": "",
                                   "fileName": target.name,
                                   "size": size,
                                   "source": "direct"}]}
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass

    # -- 4.5 订正后测风塔数据 ------------------------------------------------
    def _task_base(self, project_id: str, version: Any, kind: str) -> str:
        return "{}/{}/tasks".format(
            self._project_path(project_id, version), kind)

    def submit_corrected_series(self, project_id: str, version: Any,
                                tower_nos: Optional[Iterable[str]] = None,
                                methods: Optional[Iterable[str]] = None) -> dict:
        data = self._request_json(
            "POST", self._task_base(project_id, version, "corrected-series"),
            json_body={"towerNos": list(tower_nos or []),
                       "methods": list(methods or [])})
        if not isinstance(data, dict) or not data.get("taskId"):
            raise PlatformApiError(
                "提交订正测风数据任务未返回 taskId", status=200, payload=data)
        return data

    def get_corrected_series_task(self, project_id: str, version: Any,
                                  task_id: str) -> dict:
        path = "{}/{}".format(
            self._task_base(project_id, version, "corrected-series"),
            self._quote(task_id))
        data = self._request_json("GET", path)
        if not isinstance(data, dict):
            raise PlatformApiError("订正任务状态响应 data 不是对象", payload=data)
        return data

    def download_corrected_series(self, project_id: str, version: Any,
                                  task_id: str, dest_path: str | Path) -> dict:
        path = "{}/{}/download".format(
            self._task_base(project_id, version, "corrected-series"),
            self._quote(task_id))
        return self._download_response(path, Path(dest_path))

    def submit_matrix_task(self, project_id: str, version: Any,
                           tower_no: str) -> dict:
        data = self._request_json(
            "POST", self._task_base(project_id, version, "matrix"),
            json_body={"towerNo": str(tower_no or "")})
        if not isinstance(data, dict) or not data.get("taskId"):
            raise PlatformApiError(
                "提交湍流矩阵任务未返回 taskId", status=200, payload=data)
        return data

    def get_matrix_task(self, project_id: str, version: Any,
                        task_id: str) -> dict:
        path = "{}/{}".format(
            self._task_base(project_id, version, "matrix"),
            self._quote(task_id))
        data = self._request_json("GET", path)
        if not isinstance(data, dict):
            raise PlatformApiError("矩阵任务状态响应 data 不是对象", payload=data)
        return data

    def download_matrix_task(self, project_id: str, version: Any,
                             task_id: str, dest_path: str | Path) -> dict:
        path = "{}/{}/download".format(
            self._task_base(project_id, version, "matrix"),
            self._quote(task_id))
        return self._download_response(path, Path(dest_path))

    # -- 异步任务轮询 --------------------------------------------------------
    def wait_task(self, poll: Callable[[], dict], *,
                  timeout_s: float = 1800.0,
                  poll_interval: Optional[float] = None,
                  on_progress: Optional[Callable[[dict], None]] = None,
                  cancel_check: Optional[Callable[[], bool]] = None,
                  monotonic: Callable[[], float] = time.monotonic,
                  sleep: Callable[[float], None] = time.sleep) -> dict:
        """轮询 pending/running → done；failed 抛 PlatformTaskFailed。"""
        if not callable(poll):
            raise ValueError("poll 必须可调用")
        interval = self.poll_interval if poll_interval is None \
            else max(0.0, float(poll_interval))
        deadline = monotonic() + max(0.1, float(timeout_s or 0.1))
        last_message = ""
        while True:
            if cancel_check is not None and cancel_check():
                raise PlatformCanceled("等待平台任务已取消")
            data = poll()
            if not isinstance(data, dict):
                raise PlatformError("平台任务状态响应格式错误")
            state = str(data.get("status") or "").strip().lower()
            if on_progress is not None:
                try:
                    on_progress(data)
                except Exception:  # noqa: BLE001 —— 进度回调异常不影响轮询
                    pass
            if state == "done":
                return data
            if state == "failed":
                error = data.get("error") or "平台任务执行失败"
                raise PlatformTaskFailed(str(error), payload=data)
            if state not in ("pending", "running", ""):
                raise PlatformError(
                    "平台任务返回未知状态：{!r}".format(data.get("status")))
            remaining = deadline - monotonic()
            if remaining <= 0:
                detail = "（最近状态：{}）".format(last_message) \
                    if last_message else ""
                raise PlatformTimeout(
                    "等待平台任务超时（{} 秒）{}".format(
                        "{:g}".format(float(timeout_s or 0)), detail))
            last_message = state
            sleep(min(interval, remaining))

    # -- 4.7 上传 / 4.8 删除 -------------------------------------------------
    def upload_file(self, project_id: str, version: Any, file_path_id: int,
                    file_path: str | Path, file_name: str = "") -> dict:
        source = Path(file_path)
        if not source.is_file():
            raise PlatformError("待上传文件不存在：{}".format(source.name))
        content = source.read_bytes()
        upload_name = _safe_filename(file_name or source.name, source.name)
        boundary = "----WTAuto{}".format(secrets.token_hex(12))
        header_name = upload_name.replace('"', "_").replace("\r", "_").replace(
            "\n", "_")
        fallback = re.sub(r"[^\x20-\x7e]", "_", header_name) or "upload.bin"
        disposition = (
            'Content-Disposition: form-data; name="file"; '
            'filename="{}"; filename*=UTF-8\'\'{}'.format(
                fallback, urllib.parse.quote(upload_name, safe="")))
        body = (
            ("--{}\r\n".format(boundary)).encode("utf-8")
            + disposition.encode("utf-8")
            + b"\r\nContent-Type: application/octet-stream\r\n\r\n"
            + content
            + ("\r\n--{}--\r\n".format(boundary)).encode("utf-8")
        )
        path = "{}/files/{}/upload".format(
            self._project_path(project_id, version), int(file_path_id))
        data = self._request_json(
            "POST", path, raw_body=body,
            extra_headers={
                "Content-Type": "multipart/form-data; boundary={}".format(
                    boundary),
                "Content-Length": str(len(body)),
            })
        if not isinstance(data, dict):
            raise PlatformApiError(
                "上传文件响应 data 不是对象", status=200, payload=data)
        return data

    def delete_file(self, project_id: str, version: Any,
                    file_id: str) -> None:
        path = "{}/files/{}".format(
            self._project_path(project_id, version), self._quote(file_id))
        try:
            self._request_json("DELETE", path)
        except PlatformNotFound:
            # 文件已被删除/不存在：对幂等重跑视为成功。
            return None
        return None

    # -- 4.9 解析机型 / 4.10 保存机型 ---------------------------------------
    def analyze_models(self, project_id: str, version: Any) -> list:
        path = self._project_path(project_id, version) + "/wt/analyze"
        data = self._request_json("POST", path, json_body={})
        if data is None:
            return []
        if not isinstance(data, list):
            raise PlatformApiError(
                "解析机型响应 data 不是列表", status=200, payload=data,
                url=path)
        return data

    def save_models(self, project_id: str, version: Any,
                    wec_types: Optional[Iterable[dict]] = None) -> Any:
        path = self._project_path(project_id, version) + "/wt/wec-types"
        payload = {"saveCountWec": [] if wec_types is None
                   else list(wec_types)}
        return self._request_json("POST", path, json_body=payload)


def _is_zip_file(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(4) in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
    except OSError:
        return False
