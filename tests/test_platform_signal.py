# encoding: utf-8
"""平台流程完成信号接收、幂等去重与自动模式平台配置测试。"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

import wt_auto_mode as auto
import wt_intranet_job as job
import wt_intranet_server as server_mod


def _instant_runner(spec, paths, config, status_cb, cancel_event):
    job.update_status(
        paths, status=job.STATUS_SUCCESS, stage=job.STAGE_COMPLETED,
        message="ok", resultReady=True, error="")


def _post(url, payload, token=""):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Notify-Token"] = token
    request = urllib.request.Request(
        url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


@pytest.fixture()
def signal_service(tmp_path):
    manager = auto.AutoJobManager(
        tmp_path / "_任务",
        {"db": "MUPDB", "workspace_root": str(tmp_path / "workspace")},
        runner=_instant_runner,
        log_path=str(tmp_path / "server.log"),
        project_probe=lambda db, name: "")
    httpd = server_mod.IntranetServer(
        ("127.0.0.1", 0), manager, "tok", "sec",
        public_base_url="", log_path=str(tmp_path / "server.log"),
        simple_key="simple", notify_token="notify-secret")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:{}".format(httpd.server_address[1])
    try:
        yield base + "/platform/signal", manager, tmp_path
    finally:
        httpd.shutdown()
        httpd.server_close()
        manager.close()
        thread.join(timeout=3)


def test_platform_signal_accepts_dedupes_and_creates_new_version(signal_service):
    url, manager, tmp_path = signal_service
    signal = {"projectId": "pid-1", "projectVersion": 3,
              "projectName": "XX风电场"}

    # X-Notify-Token 错误/缺少 → 401
    status, body = _post(url, signal, token="wrong")
    assert status == 401
    status, body = _post(url, signal, token="")
    assert status == 401

    # 缺字段 → 400
    status, body = _post(url, {"projectId": "pid-1"}, token="notify-secret")
    assert status == 400

    # 首次信号 → 202 受理
    status, body = _post(url, signal, token="notify-secret")
    assert status == 202
    assert body["accepted"] is True
    assert body["duplicate"] is False
    task_id = body["taskId"]
    assert task_id.startswith("PLAT-")

    # 等作业落盘/终态后重复推送：2xx + duplicate，不再创建新任务
    deadline = time.time() + 5
    while time.time() < deadline:
        current = manager.get_status(task_id) or {}
        if current.get("status") == job.STATUS_SUCCESS:
            break
        time.sleep(0.02)
    status, body = _post(url, signal, token="notify-secret")
    assert status == 200
    assert body["duplicate"] is True
    assert body["accepted"] is True
    assert body["taskId"] == task_id
    job_dirs = sorted(path.name for path in (tmp_path / "_任务").iterdir()
                      if path.is_dir() and path.name.startswith("PLAT-"))
    assert job_dirs == [task_id]

    # 新 projectVersion 新建 Case / 新任务
    signal_v4 = dict(signal, projectVersion=4)
    status, body = _post(url, signal_v4, token="notify-secret")
    assert status == 202
    assert body["duplicate"] is False
    assert body["taskId"] != task_id
    deadline = time.time() + 5
    while time.time() < deadline:
        current = manager.get_status(body["taskId"]) or {}
        if current.get("status") == job.STATUS_SUCCESS:
            break
        time.sleep(0.02)

    # 版本化命名：XX风电场-v3 / XX风电场-v4
    for expected in (task_id, body["taskId"]):
        job_json = tmp_path / "_任务" / expected / "job.json"
        payload = json.loads(job_json.read_text("utf-8"))
        assert payload["projectName"].startswith("XX风电场-v")
        assert payload["platform"]["projectId"] == "pid-1"
        assert payload["platform"]["projectName"] == "XX风电场"

    # 服务重启后同一信号仍判重（从任务目录恢复）
    manager2 = auto.AutoJobManager(
        tmp_path / "_任务",
        {"db": "MUPDB", "workspace_root": str(tmp_path / "workspace")},
        runner=_instant_runner,
        log_path=str(tmp_path / "server2.log"),
        project_probe=lambda db, name: "")
    try:
        replay = manager2.submit_platform_signal(signal)
        assert replay["platformDuplicate"] is True
        assert replay["taskId"] == task_id
    finally:
        manager2.close()


def test_platform_signal_without_notify_token_accepts_missing_header(tmp_path):
    manager = auto.AutoJobManager(
        tmp_path / "_任务",
        {"db": "MUPDB", "workspace_root": str(tmp_path / "workspace")},
        runner=_instant_runner, log_path=str(tmp_path / "server.log"),
        project_probe=lambda db, name: "")
    httpd = server_mod.IntranetServer(
        ("127.0.0.1", 0), manager, "tok", "sec",
        log_path=str(tmp_path / "server.log"), notify_token="")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        url = "http://127.0.0.1:{}/platform/signal".format(
            httpd.server_address[1])
        status, body = _post(url, {
            "projectId": "pid-2", "projectVersion": 1,
            "projectName": "项目B"})
        assert status == 202
        assert body["accepted"] is True
    finally:
        httpd.shutdown()
        httpd.server_close()
        manager.close()
        thread.join(timeout=3)


def test_auto_config_platform_fields_snapshot_masking_and_validation(tmp_path):
    config = auto.AutoModeConfig(
        workspace_root=str(tmp_path / "workspace"),
        target_db="MUPDB",
        target_vault="D:/vault",
        host="127.0.0.1",
        port=0,
        token="token",
        signing_secret="secret",
        simple_key="simple",
        platform_base_url="http://platform.example:8080",
        platform_api_key="api-secret-key",
        notify_token="notify-secret-key",
    )
    assert config.validate() == []
    controller = auto.AutoModeController(config_path=tmp_path / "auto.json")
    try:
        snap = controller.start(config)
        assert snap["platformSignalUrl"].endswith("/platform/signal")
        assert snap["config"]["platform_api_key"] == "***"
        assert snap["config"]["notify_token"] == "***"
        assert snap["config"]["platform_base_url"] == \
            "http://platform.example:8080"
        assert snap["config"]["platform_fetch_corrected"] is True
        assert snap["config"]["platform_fetch_matrix"] is True
    finally:
        controller.stop()

    bad = auto.AutoModeConfig(
        workspace_root=str(tmp_path / "w"), target_db="DB", target_vault="v",
        platform_base_url="http://platform.example", platform_api_key="")
    problems = bad.validate()
    assert any("X-API-Key" in item for item in problems)
    bad2 = auto.AutoModeConfig(
        workspace_root=str(tmp_path / "w"), target_db="DB", target_vault="v",
        platform_base_url="ftp://platform.example", platform_api_key="k")
    assert any("http/https" in item for item in bad2.validate())
