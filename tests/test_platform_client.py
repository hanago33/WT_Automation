# encoding: utf-8
"""内网平台开放接口客户端契约测试（本地假 HTTP 服务，不联网）。"""

from __future__ import annotations

import zipfile

import pytest

import wt_platform_client as pc
from tests._platform_mock import PlatformMockServer, PlatformMockState


def test_list_files_and_category_downloads(tmp_path):
    state = PlatformMockState()
    with PlatformMockServer(state) as server:
        client = pc.PlatformClient(server.base_url, state.api_key,
                                   poll_interval=0)
        listing = client.list_files("pid-1", 3, (50, 51, 18, 55))
        assert listing["projectId"] == "pid-1"
        categories = {int(item["filePathId"]): item
                      for item in listing["categories"]}
        assert categories[50]["files"][0]["fileName"] == "xx_dem.tif"
        assert categories[18]["count"] == 2
        assert ("GET", "/open/v1/projects/pid-1/versions/3/files") in state.requests

        # 单文件 302 重定向 → 用清单里的 fileName 落盘
        single_dir = tmp_path / "50"
        result = client.download_category(
            "pid-1", 3, 50, single_dir, known_files=categories[50]["files"])
        assert result["status"] == 200
        assert [item["fileName"] for item in result["files"]] == ["xx_dem.tif"]
        assert (single_dir / "xx_dem.tif").read_bytes() == b"TIFF-DEM-DATA"

        # 多文件 200 application/zip → 解压
        zip_dir = tmp_path / "51"
        result = client.download_category(
            "pid-1", 3, 51, zip_dir, known_files=categories[51]["files"])
        assert result["status"] == 200
        assert result["kind"] == "zip"
        assert (zip_dir / "机位点.xlsx").read_bytes() == b"XLSX-COORD"

        # 409 逐文件下载
        multi_dir = tmp_path / "18"
        result = client.download_category(
            "pid-1", 3, 18, multi_dir, known_files=categories[18]["files"])
        assert result["status"] == 409
        assert {item["fileName"] for item in result["files"]} == {
            "curve1.xlsx", "curve2.xlsx"}
        assert (multi_dir / "curve1.xlsx").read_bytes() == b"POWER-CURVE-1"
        assert (multi_dir / "curve2.xlsx").read_bytes() == b"POWER-CURVE-2"

        # 404 分类无文件 → 明确返回 skipped，不抛异常
        not_found = client.download_category("pid-1", 3, 55, tmp_path / "55")
        assert not_found["skipped"] is True
        assert not_found["files"] == []


def test_wrong_api_key_raises_platform_api_error_without_leaking_key():
    state = PlatformMockState(api_key="key-123")
    with PlatformMockServer(state) as server:
        client = pc.PlatformClient(server.base_url, "wrong-secret-key",
                                   poll_interval=0)
        with pytest.raises(pc.PlatformApiError) as excinfo:
            client.list_files("pid-1", 3, (50,))
        assert excinfo.value.status == 401
        assert "wrong-secret-key" not in str(excinfo.value)


def test_corrected_series_task_wait_and_download(tmp_path):
    state = PlatformMockState()
    with PlatformMockServer(state) as server:
        client = pc.PlatformClient(server.base_url, state.api_key,
                                   poll_interval=0)
        submitted = client.submit_corrected_series("pid-1", 3)
        assert submitted["taskId"] == "corr1"
        assert state.corrected_submit_bodies == [{"towerNos": [],
                                                  "methods": []}]
        progress = []
        final = client.wait_task(
            lambda: client.get_corrected_series_task("pid-1", 3, "corr1"),
            timeout_s=5, poll_interval=0, sleep=lambda _seconds: None,
            on_progress=lambda data: progress.append(data["status"]))
        assert final["status"] == "done"
        assert final["towerNos"] == ["T1", "T2"]
        assert progress == ["running", "done"]

        zip_path = tmp_path / "corrected.zip"
        info = client.download_corrected_series("pid-1", 3, "corr1", zip_path)
        assert info["size"] > 0
        with zipfile.ZipFile(zip_path) as archive:
            assert set(archive.namelist()) == {
                "methodA/T1.tim", "methodA/T2.tim", "methodB/T1.tim"}


def test_matrix_task_flow(tmp_path):
    state = PlatformMockState()
    with PlatformMockServer(state) as server:
        client = pc.PlatformClient(server.base_url, state.api_key,
                                   poll_interval=0)
        submitted = client.submit_matrix_task("pid-1", 3, "T1")
        task_id = submitted["taskId"]
        assert state.matrix_submit_bodies == [{"towerNo": "T1"}]
        final = client.wait_task(
            lambda: client.get_matrix_task("pid-1", 3, task_id),
            timeout_s=5, poll_interval=0, sleep=lambda _seconds: None)
        assert final["status"] == "done"
        zip_path = tmp_path / "T1_matrix.zip"
        client.download_matrix_task("pid-1", 3, task_id, zip_path)
        with zipfile.ZipFile(zip_path) as archive:
            names = set(archive.namelist())
        assert names == {"intensity_matrix.txt", "relative_sd_matrix.txt",
                         "manifest.json"}


def test_wait_task_failed_timeout_and_cancel():
    client = pc.PlatformClient("http://127.0.0.1:9", "key", poll_interval=0)

    with pytest.raises(pc.PlatformTaskFailed) as excinfo:
        client.wait_task(lambda: {"status": "failed", "error": "平台计算失败"},
                         timeout_s=5, sleep=lambda _seconds: None)
    assert "平台计算失败" in str(excinfo.value)

    with pytest.raises(pc.PlatformCanceled):
        client.wait_task(lambda: {"status": "running"}, timeout_s=5,
                         cancel_check=lambda: True,
                         sleep=lambda _seconds: None)

    ticks = iter([0.0, 0.1, 0.2, 0.3, 0.4])
    with pytest.raises(pc.PlatformTimeout):
        client.wait_task(lambda: {"status": "running"}, timeout_s=0.25,
                         sleep=lambda _seconds: None,
                         monotonic=lambda: next(ticks))


def test_upload_delete_analyze_and_save_models(tmp_path):
    state = PlatformMockState()
    with PlatformMockServer(state) as server:
        client = pc.PlatformClient(server.base_url, state.api_key,
                                   poll_interval=0)

        # 上传前未满足 101/102/105/106 → 平台 409
        with pytest.raises(pc.PlatformConflict):
            client.analyze_models("pid-1", 3)

        # 删除旧文件
        client.delete_file("pid-1", 3, "old101")
        assert "old101" in state.deleted
        assert 101 not in state.uploaded

        files = {
            101: ("WT计算数据表.xlsx", b"SUMMARY"),
            102: ("IEC-m1.xlsx", b"IEC1"),
            105: ("风频矩阵.txt", b"FREQ"),
            106: ("湍流矩阵.txt", b"TURB"),
        }
        for fid, (name, content) in files.items():
            path = tmp_path / name
            path.write_bytes(content)
            data = client.upload_file("pid-1", 3, fid, path, file_name=name)
            assert data["fileName"] == name
            assert data["size"] == len(content)
        assert state.uploaded[101]["content"] == b"SUMMARY"
        assert state.uploaded[106]["fileName"] == "湍流矩阵.txt"

        models = client.analyze_models("pid-1", 3)
        assert [item["label"] for item in models] == ["T1", "T2"]
        assert state.analyze_requests == 1

        client.save_models("pid-1", 3)
        assert state.saved_wec_types == [{"saveCountWec": []}]
        client.save_models("pid-1", 3, [{"id": models[0]["id"]}])
        assert state.saved_wec_types[-1] == {
            "saveCountWec": [{"id": models[0]["id"]}]}


def test_client_requires_base_url_and_api_key():
    with pytest.raises(ValueError):
        pc.PlatformClient("", "key")
    with pytest.raises(ValueError):
        pc.PlatformClient("ftp://host", "key")
    with pytest.raises(ValueError):
        pc.PlatformClient("http://host", "")
