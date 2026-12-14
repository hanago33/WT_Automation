# encoding: utf-8
"""内网作业服务 HTTP 契约测试：鉴权、提交、轮询、结果就绪、签名下载。"""

from __future__ import annotations

import hashlib
import io
import json
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

import wt_intranet_job as job
import wt_intranet_server as server_mod
import wt_intranet_simple as simple_mod


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("00-原始输入/README.txt", b"raw")
    return path


def _write_six(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    entries = {
        "synthesis1_summary.xlsx": (1, "synthesis"),
        "synthesis1_iec.xlsx": (1, "iec"),
        "synthesis2_iec.xlsx": (2, "iec"),
        "synthesis3_iec.xlsx": (3, "iec"),
        "synthesis1_frequency_matrix.txt": (1, "frequency"),
        "synthesis1_turbulence_matrix.txt": (1, "turbulence"),
    }
    by_synthesis: dict[int, list[tuple[str, Path]]] = {}
    for name, (synthesis, role) in entries.items():
        path = output_dir / name
        path.write_bytes(name.encode("utf-8"))
        by_synthesis.setdefault(synthesis, []).append((role, path))
    for synthesis, outputs in by_synthesis.items():
        path_payload = {
            "synthesis": synthesis,
            "name": "综合{}".format(synthesis),
            "created_at": "2026-12-14T10:00:00+00:00",
            "outputs": [
                {
                    "role": role,
                    "path": str(path),
                    "name": path.name,
                    "size": path.stat().st_size,
                    "sha256": _sha(path.read_bytes()),
                }
                for role, path in outputs
            ],
        }
        (output_dir / "综合{}_offline_manifest.json".format(synthesis)).write_text(
            json.dumps(path_payload, ensure_ascii=False), encoding="utf-8")


def _fake_runner(spec, paths, config, status_cb, cancel_event):
    (paths.project_root / "04-WT输出").mkdir(parents=True, exist_ok=True)
    (paths.project_root / "03-WT输入").mkdir(parents=True, exist_ok=True)
    status_cb(job.STAGE_RUNNING_CHAIN, "fake chain", 1, 1)
    _write_six(paths.project_root / "04-WT输出")
    deliverables = job.collect_deliverables(
        str(paths.project_root / "04-WT输出"))
    result = job.package_deliverables(paths, deliverables, "run-fake")
    job.update_status(
        paths,
        status=job.STATUS_SUCCESS,
        stage=job.STAGE_COMPLETED,
        message="交付包已生成，平台可以下载",
        resultReady=True,
        runId="run-fake",
        artifacts=result["files"],
        zip=result["zip"],
    )


def _request(url: str, payload: dict | None = None, token: str = "tok"):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer {}".format(token)
    request = urllib.request.Request(
        url, data=data, headers=headers,
        method="POST" if data is not None else "GET")
    return urllib.request.urlopen(request, timeout=10)


@pytest.fixture()
def service(tmp_path):
    work_root = tmp_path / "jobs"
    manager = server_mod.JobManager(
        work_root, {"db": "MUPDB"}, runner=_fake_runner,
        log_path=str(tmp_path / "server.log"))
    httpd = server_mod.IntranetServer(
        ("127.0.0.1", 0), manager, "tok", "sign-secret",
        public_base_url="", log_path=str(tmp_path / "server.log"),
        simple_key="simple-key")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:{}".format(httpd.server_address[1])
    try:
        yield base, manager
    finally:
        httpd.shutdown()
        httpd.server_close()
        manager.close()
        thread.join(timeout=3)


def test_resume_blocked_job_uses_project_raw_flag(tmp_path):
    seen = []

    def _runner(spec, paths, config, status_cb, cancel_event):
        seen.append(dict(config))
        if not config.get("resume_from_project"):
            job.update_status(
                paths, status=job.STATUS_BLOCKED,
                stage=job.STAGE_VALIDATING,
                message="待补材料", resultReady=False,
                error="待补材料", detail="缺少 tim",
                errorCode="INPUT_INCOMPLETE")
            return
        job.update_status(
            paths, status=job.STATUS_SUCCESS,
            stage=job.STAGE_COMPLETED, message="继续完成",
            resultReady=True, error="")

    manager = server_mod.JobManager(
        tmp_path / "jobs", {"db": "MUPDB"}, runner=_runner,
        log_path=str(tmp_path / "server.log"))
    try:
        manager.submit({
            "taskId": "task-resume",
            "inputUrl": "https://platform.example/a.zip",
            "projectName": "项目R",
        })
        deadline = time.time() + 5
        while time.time() < deadline:
            status = manager.get_status("task-resume") or {}
            if status.get("status") == job.STATUS_BLOCKED:
                break
            time.sleep(0.02)
        assert (manager.get_status("task-resume") or {}).get("status") \
            == job.STATUS_BLOCKED

        manager.resume("task-resume")
        deadline = time.time() + 5
        while time.time() < deadline:
            status = manager.get_status("task-resume") or {}
            if status.get("status") == job.STATUS_SUCCESS:
                break
            time.sleep(0.02)
        assert (manager.get_status("task-resume") or {}).get("status") \
            == job.STATUS_SUCCESS
        assert seen[0].get("resume_from_project") is None
        assert seen[1].get("resume_from_project") is True
    finally:
        manager.close()


def test_health_without_auth(service):
    base, _ = service
    with urllib.request.urlopen(base + "/api/health", timeout=10) as response:
        payload = json.load(response)
    assert payload["ok"] is True
    assert payload["service"] == "wt-intranet"


def test_requires_auth(service):
    base, _ = service
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(base + "/api/jobs", timeout=10)
    assert excinfo.value.code == 401


def test_submit_poll_result_and_download(service, tmp_path):
    base, _ = service
    input_zip = _make_zip(tmp_path / "input.zip")
    payload = {
        "taskId": "task-http-1",
        "inputUrl": input_zip.as_uri(),
        "inputSha256": _sha(input_zip.read_bytes()),
        "projectName": "项目HTTP",
        "idempotencyKey": "idem-http-1",
    }
    with _request(base + "/api/jobs", payload) as response:
        assert response.status == 202
        submitted = json.load(response)
    assert submitted["taskId"] == "task-http-1"

    deadline = time.time() + 10
    status = {}
    while time.time() < deadline:
        with _request(base + "/api/jobs/task-http-1") as response:
            status = json.load(response)["task"]
        if status.get("status") in job.TERMINAL_STATUSES:
            break
        time.sleep(0.05)
    assert status["status"] == job.STATUS_SUCCESS
    assert status["resultReady"] is True

    with _request(base + "/api/jobs/task-http-1/result") as response:
        result = json.load(response)
    assert result["ready"] is True
    assert len(result["files"]) == 6
    assert result["zip"]["url"].startswith(base + "/api/jobs/task-http-1/artifacts/")

    with urllib.request.urlopen(result["zip"]["url"], timeout=10) as response:
        data = response.read()
    assert len(data) > 0
    download_path = tmp_path / "downloaded.zip"
    download_path.write_bytes(data)
    with zipfile.ZipFile(download_path) as archive:
        assert "delivery_manifest.json" in archive.namelist()

    file_entry = result["files"][0]
    with urllib.request.urlopen(file_entry["url"], timeout=10) as response:
        assert response.read() == file_entry["name"].encode("utf-8")

    bad_url = result["zip"]["url"].replace("sig=", "sig=bad")
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(bad_url, timeout=10)
    assert excinfo.value.code == 403


def test_idempotency_replay(service, tmp_path):
    base, _ = service
    input_zip = _make_zip(tmp_path / "input.zip")
    payload = {
        "taskId": "task-http-2",
        "inputUrl": input_zip.as_uri(),
        "idempotencyKey": "idem-http-2",
    }
    with _request(base + "/api/jobs", payload) as response:
        json.load(response)
    with _request(base + "/api/jobs", payload) as response:
        replay = json.load(response)
    assert replay["idempotentReplay"] is True
    assert replay["taskId"] == "task-http-2"


def test_result_not_ready_before_success(service, tmp_path):
    base, manager = service
    input_zip = _make_zip(tmp_path / "input.zip")

    def slow_runner(spec, paths, config, status_cb, cancel_event):
        time.sleep(1.0)

    manager.runner = slow_runner
    payload = {
        "taskId": "task-http-3",
        "inputUrl": input_zip.as_uri(),
    }
    with _request(base + "/api/jobs", payload) as response:
        json.load(response)
    with _request(base + "/api/jobs/task-http-3/result") as response:
        result = json.load(response)
    assert result["ready"] is False
    assert result["status"] != job.STATUS_SUCCESS

def _simple_get(url: str):
    return urllib.request.urlopen(url, timeout=10)


def _simple_post(url: str, payload: dict):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"},
        method="POST")
    return urllib.request.urlopen(request, timeout=10)


def _simple_status(base: str, task_id: str) -> dict:
    with _simple_get(
            base + "/simple/{}/status?key=simple-key".format(task_id)) as response:
        return json.load(response)


def _wait_simple(base: str, task_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = _simple_status(base, task_id)
        task = data.get("task") or {}
        if task.get("status") in job.TERMINAL_STATUSES:
            return data
        time.sleep(0.02)
    raise AssertionError("简单联调作业未在 {} 秒内结束".format(timeout))


def test_simple_fixed_link_404_until_success(service, tmp_path):
    base, _ = service
    fixed = base + "/simple/result.zip?key=simple-key"
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _simple_get(fixed)
    assert excinfo.value.code == 404

    input_zip = _make_zip(tmp_path / "input.zip")
    payload = {
        "inputUrl": input_zip.as_uri(),
        "inputSha256": _sha(input_zip.read_bytes()),
        "projectName": "简单联调",
    }
    with _simple_post(base + "/simple/jobs?key=simple-key", payload) as response:
        assert response.status == 202
        submitted = json.load(response)
    task_id = submitted["taskId"]
    assert task_id.startswith("SIMPLE-")
    assert submitted["fixedResultUrl"] == fixed
    assert task_id in submitted["taskResultUrl"]

    data = _wait_simple(base, task_id)
    assert data["ready"] is True
    assert data["task"]["resultReady"] is True

    with _simple_get(fixed) as response:
        assert response.status == 200
        assert response.headers["X-WT-Task-Id"] == task_id
        assert response.headers["X-WT-Status"] == "success"
        body = response.read()
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = set(archive.namelist())
        assert "delivery_manifest.json" in names
        assert "synthesis1_summary.xlsx" in names
        assert len([name for name in names if name.endswith(".xlsx")]) == 4
        assert len([name for name in names if name.endswith(".txt")]) == 2

    head = urllib.request.Request(fixed, method="HEAD")
    with _simple_get(head) as response:
        assert response.status == 200
        assert int(response.headers["Content-Length"]) == len(body)


def test_simple_requires_key(service):
    base, _ = service
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _simple_get(base + "/simple/result.zip?key=wrong")
    assert excinfo.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _simple_post(base + "/simple/jobs?key=wrong", {"inputUrl": "https://x/y.zip"})
    assert excinfo.value.code == 403


def test_simple_disabled_without_key(tmp_path):
    manager = server_mod.JobManager(
        tmp_path / "jobs", {"db": "MUPDB"}, runner=_fake_runner,
        log_path=str(tmp_path / "server.log"))
    httpd = server_mod.IntranetServer(
        ("127.0.0.1", 0), manager, "tok", "sign-secret",
        public_base_url="", log_path=str(tmp_path / "server.log"))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:{}".format(httpd.server_address[1])
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _simple_get(base + "/simple/result.zip?key=anything")
        assert excinfo.value.code == 404
        payload = json.loads(excinfo.value.read().decode("utf-8"))
        assert payload["code"] == "simple_disabled"
    finally:
        httpd.shutdown()
        httpd.server_close()
        manager.close()
        thread.join(timeout=3)


def test_simple_fixed_link_gates_on_newer_job(service, tmp_path):
    base, manager = service
    input_zip = _make_zip(tmp_path / "input.zip")
    payload = {"inputUrl": input_zip.as_uri(), "projectName": "简单联调门"}
    with _simple_post(base + "/simple/jobs?key=simple-key", payload) as response:
        first = json.load(response)
    _wait_simple(base, first["taskId"])

    gate = threading.Event()

    def gated_runner(spec, paths, config, status_cb, cancel_event):
        gate.wait(5)
        _fake_runner(spec, paths, config, status_cb, cancel_event)

    manager.runner = gated_runner
    fixed = base + "/simple/result.zip?key=simple-key"
    try:
        with _simple_post(base + "/simple/jobs?key=simple-key", payload) as response:
            second = json.load(response)
        assert second["taskId"] != first["taskId"]

        deadline = time.time() + 10
        state = ""
        while time.time() < deadline:
            state = (_simple_status(base, second["taskId"]).get("task") or {}).get(
                "status") or ""
            if state == job.STATUS_RUNNING:
                break
            time.sleep(0.02)
        assert state == job.STATUS_RUNNING

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _simple_get(fixed)
        assert excinfo.value.code == 404
        assert excinfo.value.headers.get("X-WT-Status") in (
            job.STATUS_PENDING, job.STATUS_RUNNING)

        # 新作业未完成时，上一作业的专项链接仍可取（追溯用）。
        with _simple_get(
                base + "/simple/{}/deliverables.zip?key=simple-key".format(
                    first["taskId"])) as response:
            assert response.status == 200
    finally:
        gate.set()

    _wait_simple(base, second["taskId"])
    with _simple_get(fixed) as response:
        assert response.status == 200
        assert response.headers["X-WT-Task-Id"] == second["taskId"]


def test_simple_cli_client_uses_fixed_link(service, tmp_path, capsys):
    base, _ = service
    input_zip = _make_zip(tmp_path / "input.zip")
    submitted = simple_mod.submit(
        base, "simple-key",
        {"inputUrl": input_zip.as_uri(), "projectName": "CLI联调"})
    assert submitted["fixedResultUrl"].endswith("/simple/result.zip?key=simple-key")
    final = simple_mod.wait_for(
        base, "simple-key", submitted["taskId"], interval=0.02,
        timeout_min=1.0)
    assert final["ready"] is True
    assert final["task"]["status"] == job.STATUS_SUCCESS
    assert final["fixedResultUrl"] == submitted["fixedResultUrl"]
