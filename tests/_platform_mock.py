# encoding: utf-8
"""本地假平台 HTTP 服务：覆盖平台自动化执行实现 v2.0 的接口契约。

只用于测试（wt_platform_client / wt_platform_job 等），不联网。
"""

from __future__ import annotations

import json
import re
import threading
import urllib.parse
import zipfile
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


class PlatformMockState:
    def __init__(self, api_key: str = "key-123", project_id: str = "pid-1",
                 version: str = "3"):
        self.api_key = api_key
        self.project_id = project_id
        self.version = str(version)
        self.requests: list[tuple[str, str]] = []
        self.upload_bodies: list[bytes] = []
        self.deleted: list[str] = []
        self.uploaded: dict[int, dict] = {}
        self.upload_seq = 0
        self.corrected_submit_bodies: list[dict] = []
        self.matrix_submit_bodies: list[dict] = []
        self.corrected_polls = 0
        self.corrected_done_after = 2
        self.matrix_polls = 0
        self.matrix_done_after = 1
        self.analyze_requests = 0
        self.saved_wec_types: list[dict] = []
        self.direct: dict[str, bytes] = {
            "xx_dem.tif": b"TIFF-DEM-DATA",
            "curve1.xlsx": b"POWER-CURVE-1",
            "curve2.xlsx": b"POWER-CURVE-2",
            "corrected.zip": _zip_bytes({
                "methodA/T1.tim": b"methodA-T1-tim",
                "methodA/T2.tim": b"methodA-T2-tim",
                "methodB/T1.tim": b"methodB-T1-tim",
            }),
        }
        self.files_by_category = {
            50: [{"fileId": "f50", "fileName": "xx_dem.tif",
                  "fileType": "tif", "size": len(b"TIFF-DEM-DATA"),
                  "uploadTime": "2026-11-02 09:31:20"}],
            51: [{"fileId": "f51", "fileName": "机位点.xlsx",
                  "fileType": "xlsx", "size": 13,
                  "uploadTime": "2026-11-02 09:33:05"}],
            18: [{"fileId": "f18a", "fileName": "curve1.xlsx",
                  "fileType": "xlsx", "size": 13,
                  "uploadTime": "2026-11-02 09:35:12"},
                 {"fileId": "f18b", "fileName": "curve2.xlsx",
                  "fileType": "xlsx", "size": 13,
                  "uploadTime": "2026-11-02 09:35:12"}],
            55: [],
        }
        self.category_names = {
            50: "地形图文件", 51: "机位点文件", 18: "其他成果文件",
            55: "测风数据文件",
        }
        self.uploaded[101] = {"fileId": "old101", "fileName": "old.xlsx",
                              "content": b"old"}
        self.matrix_downloads = {
            "T1": {
                "intensity_matrix.txt": b"25\r\n1 0.1 0.2\r\n",
                "relative_sd_matrix.txt": b"25\r\n1 0.11 0.22\r\n",
                "manifest.json": json.dumps({
                    "projectId": project_id,
                    "projectVersion": int(version),
                    "towerNo": "T1",
                    "files": [
                        {"name": "intensity_matrix.txt",
                         "originalName": "T1湍流矩阵-湍流强度矩阵.txt"},
                        {"name": "relative_sd_matrix.txt",
                         "originalName": "T1湍流矩阵-湍流相对标准差矩阵.txt"},
                    ],
                }, ensure_ascii=False).encode("utf-8"),
            },
        }
        self.matrix_tasks: dict[str, str] = {}
        self.matrix_seq = 0


def _make_handler(state: PlatformMockState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002
            pass

        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, status: int, data: bytes,
                        content_type: str = "application/octet-stream",
                        extra: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def _send_redirect(self, location: str) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _read_body(self) -> bytes:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            return self.rfile.read(length) if length > 0 else b""

        def _authorized(self) -> bool:
            if not state.api_key:
                return True
            return self.headers.get("X-API-Key") == state.api_key

        def _prefix(self) -> str:
            return "/open/v1/projects/{}/versions/{}".format(
                state.project_id, state.version)

        def _unauthorized(self) -> None:
            self._send_json(401, {"code": 401,
                                  "message": "invalid api key", "data": None})

        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            state.requests.append(("GET", path))
            if path.startswith("/files/direct/"):
                name = path[len("/files/direct/"):]
                data = state.direct.get(name)
                if data is None:
                    self._send_json(404, {"code": 404, "message": "no file",
                                          "data": None})
                    return
                self._send_bytes(200, data)
                return
            if not self._authorized():
                self._unauthorized()
                return
            prefix = self._prefix()
            if path == prefix + "/files":
                ids = []
                query = urllib.parse.parse_qs(parsed.query).get("filePathIds", [""])[0]
                for token in query.split(","):
                    token = token.strip()
                    if token.isdigit():
                        ids.append(int(token))
                categories = []
                for fid in ids:
                    if fid in state.uploaded:
                        info = state.uploaded[fid]
                        files = [{
                            "fileId": info.get("fileId") or "",
                            "fileName": info.get("fileName") or "",
                            "fileType": "",
                            "size": len(info.get("content") or b""),
                            "uploadTime": "2026-11-02 10:00:00",
                        }]
                    else:
                        files = list(state.files_by_category.get(fid, []))
                    categories.append({
                        "filePathId": fid,
                        "filePathName": state.category_names.get(
                            str(fid), state.category_names.get(fid, "")),
                        "count": len(files),
                        "totalSize": sum(int(item.get("size") or 0)
                                         for item in files),
                        "files": files,
                    })
                self._send_json(200, {
                    "code": 200, "message": "success",
                    "data": {"projectId": state.project_id,
                             "projectVersion": int(state.version),
                             "categories": categories}})
                return
            match = re.match(
                r"^{}/files/([^/]+)/download$".format(re.escape(prefix)),
                path)
            if match:
                token = match.group(1)
                if token == "50":
                    self._send_redirect("/files/direct/xx_dem.tif")
                elif token == "51":
                    self._send_bytes(
                        200,
                        _zip_bytes({"机位点.xlsx": b"XLSX-COORD"}),
                        "application/zip")
                elif token == "18":
                    self._send_json(409, {
                        "code": 409,
                        "message": "文件总大小超出打包限制，请逐文件下载",
                        "data": {"files": [
                            {"fileId": "f18a", "fileName": "curve1.xlsx",
                             "size": 13,
                             "downloadUrl":
                                 prefix + "/files/f18a/download"},
                            {"fileId": "f18b", "fileName": "curve2.xlsx",
                             "size": 13,
                             "downloadUrl":
                                 prefix + "/files/f18b/download"},
                        ]}})
                elif token in ("f18a", "f18b"):
                    name = "curve1.xlsx" if token == "f18a" else "curve2.xlsx"
                    self._send_redirect("/files/direct/" + name)
                elif token == "55":
                    self._send_json(404, {
                        "code": 404, "message": "该分类无文件", "data": None})
                else:
                    self._send_json(404, {
                        "code": 404, "message": "文件不存在", "data": None})
                return
            match = re.match(
                r"^{}/corrected-series/tasks/([^/]+)/download$".format(
                    re.escape(prefix)), path)
            if match:
                self._send_redirect("/files/direct/corrected.zip")
                return
            match = re.match(
                r"^{}/corrected-series/tasks/([^/]+)$".format(
                    re.escape(prefix)), path)
            if match:
                task_id = match.group(1)
                state.corrected_polls += 1
                done = state.corrected_polls >= state.corrected_done_after
                self._send_json(200, {
                    "code": 200, "message": "success",
                    "data": {
                        "taskId": task_id,
                        "status": "done" if done else "running",
                        "progress": 100 if done else 50,
                        "towerNos": ["T1", "T2"],
                        "fileName": "corrected.zip",
                        "size": len(state.direct["corrected.zip"]),
                        "error": None,
                    }})
                return
            match = re.match(
                r"^{}/matrix/tasks/([^/]+)/download$".format(
                    re.escape(prefix)), path)
            if match:
                task_id = match.group(1)
                tower = state.matrix_tasks.get(task_id, "T1")
                files = state.matrix_downloads.get(
                    tower, state.matrix_downloads["T1"])
                self._send_bytes(200, _zip_bytes(files), "application/zip")
                return
            match = re.match(
                r"^{}/matrix/tasks/([^/]+)$".format(re.escape(prefix)), path)
            if match:
                task_id = match.group(1)
                state.matrix_polls += 1
                tower = state.matrix_tasks.get(task_id, "T1")
                done = state.matrix_polls >= state.matrix_done_after
                self._send_json(200, {
                    "code": 200, "message": "success",
                    "data": {
                        "taskId": task_id,
                        "status": "done" if done else "running",
                        "progress": 100 if done else 20,
                        "fileName": "{}_matrix.zip".format(tower),
                        "size": 1024,
                        "error": None,
                    }})
                return
            self._send_json(404, {"code": 404, "message": "not found",
                                  "data": None})

        def do_POST(self):  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            state.requests.append(("POST", path))
            if not self._authorized():
                self._unauthorized()
                return
            prefix = self._prefix()
            body = self._read_body()
            if path == prefix + "/corrected-series/tasks":
                payload = json.loads(body.decode("utf-8")) if body else {}
                state.corrected_submit_bodies.append(payload)
                self._send_json(200, {
                    "code": 200, "message": "success",
                    "data": {"taskId": "corr1", "status": "pending"}})
                return
            if path == prefix + "/matrix/tasks":
                payload = json.loads(body.decode("utf-8")) if body else {}
                state.matrix_submit_bodies.append(payload)
                state.matrix_seq += 1
                task_id = "mat{}".format(state.matrix_seq)
                state.matrix_tasks[task_id] = str(payload.get("towerNo") or "")
                self._send_json(200, {
                    "code": 200, "message": "success",
                    "data": {"taskId": task_id, "status": "pending"}})
                return
            match = re.match(
                r"^{}/files/(\d+)/upload$".format(re.escape(prefix)), path)
            if match:
                fid = int(match.group(1))
                state.upload_bodies.append(body)
                content_type = self.headers.get("Content-Type") or ""
                boundary_match = re.search(
                    r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
                boundary = (boundary_match.group(1) or boundary_match.group(2)
                            if boundary_match else "").strip()
                star_match = re.search(
                    rb"filename\*=UTF-8''([^;\r\n]+)", body)
                filename = ""
                if star_match:
                    filename = urllib.parse.unquote(
                        star_match.group(1).decode("ascii", errors="replace"))
                if not filename:
                    filename_match = re.search(
                        rb'filename="([^"]+)"', body)
                    filename = filename_match.group(1).decode(
                        "utf-8", errors="replace") if filename_match else "upload.bin"
                content = b""
                if boundary:
                    marker = ("--{}\r\n".format(boundary)).encode("utf-8")
                    start = body.find(b"\r\n\r\n")
                    end = body.rfind(
                        ("\r\n--{}--".format(boundary)).encode("utf-8"))
                    if start >= 0 and end >= start:
                        content = body[start + 4:end]
                state.upload_seq += 1
                file_id = "up-{}-{}".format(fid, state.upload_seq)
                state.uploaded[fid] = {
                    "fileId": file_id, "fileName": filename,
                    "content": content}
                self._send_json(200, {
                    "code": 200, "message": "success",
                    "data": {"fileId": file_id, "fileName": filename,
                             "size": len(content)}})
                return
            if path == prefix + "/wt/analyze":
                required = {101, 102, 105, 106}
                if not required.issubset(set(state.uploaded)):
                    self._send_json(409, {
                        "code": 409,
                        "message": "前置条件不足：需要先上传 101/102/105/106",
                        "data": None})
                    return
                state.analyze_requests += 1
                self._send_json(200, {
                    "code": 200, "message": "success",
                    "data": [
                        {"id": "ff90a9df27144a32a9e314e290821cd1",
                         "type": "测风塔", "label": "T1",
                         "singleCapacity": 7.16,
                         "wakeEffectProduction": 11223113.1,
                         "originalIndex": 3},
                        {"id": "model-2", "type": "测风塔", "label": "T2",
                         "singleCapacity": 6.25,
                         "wakeEffectProduction": 9223113.0,
                         "originalIndex": 1},
                    ]})
                return
            if path == prefix + "/wt/wec-types":
                payload = json.loads(body.decode("utf-8")) if body else {}
                state.saved_wec_types.append(payload)
                self._send_json(200, {
                    "code": 200, "message": "success", "data": None})
                return
            self._send_json(404, {"code": 404, "message": "not found",
                                  "data": None})

        def do_DELETE(self):  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            state.requests.append(("DELETE", path))
            if not self._authorized():
                self._unauthorized()
                return
            prefix = self._prefix()
            match = re.match(
                r"^{}/files/([^/]+)$".format(re.escape(prefix)), path)
            if not match:
                self._send_json(404, {"code": 404, "message": "not found",
                                      "data": None})
                return
            file_id = urllib.parse.unquote(match.group(1))
            state.deleted.append(file_id)
            found = False
            for fid, info in list(state.uploaded.items()):
                if info.get("fileId") == file_id:
                    del state.uploaded[fid]
                    found = True
            if not found:
                self._send_json(404, {"code": 404, "message": "文件不存在",
                                      "data": None})
                return
            self._send_json(200, {"code": 200, "message": "success",
                                  "data": None})

    return Handler


class PlatformMockServer:
    def __init__(self, state: PlatformMockState | None = None):
        self.state = state or PlatformMockState()
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), _make_handler(self.state))
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.base_url = "http://127.0.0.1:{}".format(
            self.httpd.server_address[1])

    def start(self) -> "PlatformMockServer":
        self.thread.start()
        return self

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()
            self.thread.join(timeout=3)

    def __enter__(self) -> "PlatformMockServer":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()
