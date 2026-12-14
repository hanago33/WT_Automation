# encoding: utf-8
"""内网平台作业适配层测试：输入下载/解压、交付收集/打包、状态与单作业串联。

全部使用临时目录与本地 file:// / 127.0.0.1，不依赖 MUP、数据库、FTP 或 GUI。
"""

from __future__ import annotations

import hashlib
import http.server
import json
import threading
import urllib.request
import zipfile
from pathlib import Path

import pytest

import wt_intranet_job as job


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def _write_manifest(output_dir: Path, synthesis: int, name: str,
                    outputs: list[tuple[str, Path]]) -> None:
    payload = {
        "generator": "mup_offline_export",
        "synthesis": synthesis,
        "name": name,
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
    (output_dir / "{}_offline_manifest.json".format(name)).write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _six_deliverables(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "synthesis1_summary.xlsx": (1, "synthesis", b"summary-1"),
        "synthesis1_iec.xlsx": (1, "iec", b"iec-1"),
        "synthesis2_iec.xlsx": (2, "iec", b"iec-2"),
        "synthesis3_iec.xlsx": (3, "iec", b"iec-3"),
        "synthesis1_frequency_matrix.txt": (1, "frequency", b"freq-1"),
        "synthesis1_turbulence_matrix.txt": (1, "turbulence", b"turb-1"),
    }
    by_synthesis: dict[int, list[tuple[str, Path]]] = {}
    names = {1: "综合1-m1", 2: "综合2-m4", 3: "综合3-m10"}
    for filename, (synthesis, role, data) in files.items():
        path = output_dir / filename
        path.write_bytes(data)
        by_synthesis.setdefault(synthesis, []).append((role, path))
    for synthesis, outputs in by_synthesis.items():
        _write_manifest(output_dir, synthesis, names[synthesis], outputs)


def test_normalize_job_payload_ok():
    spec = job.normalize_job_payload({
        "taskId": "WR-20261214-0001",
        "inputUrl": "https://files.example/input.zip?signature=secret",
        "inputSha256": "0" * 64,
        "projectName": "演示项目",
        "siteName": "演示站",
        "projectParams": {"radius": "5000"},
        "runtimeConfig": {"sendCfd": True},
        "idempotencyKey": "idem-1",
    })
    assert spec.task_id == "WR-20261214-0001"
    assert spec.project_name == "演示项目"
    assert spec.runtime["sendCfd"] is True


@pytest.mark.parametrize("payload", [
    {},
    {"taskId": "../evil", "inputUrl": "https://x/y.zip"},
    {"taskId": "t1", "inputUrl": "ftp://x/y.zip"},
    {"taskId": "t1", "inputUrl": "https://user:pw@x/y.zip"},
    {"taskId": "t1", "inputUrl": "https://x/y.zip", "inputSha256": "abc"},
    {"taskId": "t1", "inputUrl": "https://x/y.zip",
     "projectParams": {"sqlPassword": "x"}},
    {"taskId": "t1", "inputUrl": "https://x/y.zip",
     "runtimeConfig": {"db": "MUPDB"}},
])
def test_normalize_job_payload_rejections(payload):
    with pytest.raises(job.IntranetJobError):
        job.normalize_job_payload(payload)


def test_download_file_url_and_sha256(tmp_path):
    source = tmp_path / "input.zip"
    data = b"input-bytes"
    source.write_bytes(data)
    target = tmp_path / "download.zip"
    result = job.download_input(source.as_uri(), target, _sha(data))
    assert target.read_bytes() == data
    assert result["sha256"] == _sha(data)

    with pytest.raises(job.IntranetJobError):
        job.download_input(source.as_uri(), target, "f" * 64)


def test_download_http_signed_url(tmp_path):
    data = b"http-input"

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = "http://127.0.0.1:{}/input.zip?sig=abc".format(
            server.server_address[1])
        target = tmp_path / "download.zip"
        result = job.download_input(url, target, _sha(data))
        assert target.read_bytes() == data
        assert "?" not in result["source"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_safe_extract_rejects_zip_slip(tmp_path):
    archive = tmp_path / "bad.zip"
    _make_zip(archive, {"../evil.txt": b"x"})
    with pytest.raises(job.IntranetJobError):
        job.safe_extract_zip(archive, tmp_path / "out")


def test_safe_extract_rejects_absolute_path(tmp_path):
    archive = tmp_path / "bad.zip"
    _make_zip(archive, {"/etc/passwd": b"x"})
    with pytest.raises(job.IntranetJobError):
        job.safe_extract_zip(archive, tmp_path / "out")


def test_collect_deliverables_and_package(tmp_path):
    output_dir = tmp_path / "04-WT输出"
    _six_deliverables(output_dir)
    deliverables = job.collect_deliverables(output_dir)
    assert [item["role"] for item in deliverables] == [
        "synthesis_1_summary",
        "synthesis_1_iec",
        "synthesis_2_iec",
        "synthesis_3_iec",
        "synthesis_1_frequency",
        "synthesis_1_turbulence",
    ]

    spec = job.normalize_job_payload({
        "taskId": "task-package-1",
        "inputUrl": "file:///tmp/input.zip",
        "projectName": "项目A",
    })
    paths = job.job_paths(tmp_path / "jobs", spec)
    result = job.package_deliverables(paths, deliverables, "run-1")
    zip_path = paths.outbox / result["zip"]["name"]
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as archive:
        names = set(archive.namelist())
    assert "delivery_manifest.json" in names
    assert "synthesis1_summary.xlsx" in names
    assert "synthesis3_iec.xlsx" in names
    manifest = json.loads(
        (paths.delivery_dir / "delivery_manifest.json").read_text("utf-8"))
    assert manifest["taskId"] == "task-package-1"
    assert len(manifest["files"]) == 6
    assert all(not str(item.get("source", "")).startswith(str(tmp_path))
               for item in manifest["files"])
    assert all("path" not in item for item in manifest["files"])


def test_collect_deliverables_missing_role(tmp_path):
    output_dir = tmp_path / "04-WT输出"
    output_dir.mkdir()
    path = output_dir / "only.xlsx"
    path.write_bytes(b"x")
    _write_manifest(output_dir, 1, "综合1-m1", [("synthesis", path)])
    with pytest.raises(job.JobFailure) as excinfo:
        job.collect_deliverables(output_dir)
    assert "缺少平台所需产物" in str(excinfo.value)


def test_run_job_with_fakes(tmp_path):
    source_zip = tmp_path / "input.zip"
    _make_zip(source_zip, {"00-原始输入/README.txt": b"raw"})
    spec = job.normalize_job_payload({
        "taskId": "task-run-1",
        "inputUrl": source_zip.as_uri(),
        "inputSha256": _sha(source_zip.read_bytes()),
        "projectName": "项目A",
        "siteName": "站点A",
    })
    paths = job.job_paths(tmp_path / "jobs", spec)

    def fake_input_preparer(paths_, spec_):
        (paths_.project_root / "03-WT输入").mkdir(parents=True, exist_ok=True)
        (paths_.project_root / "04-WT输出").mkdir(parents=True, exist_ok=True)
        return {"project_name": spec_.project_name}

    def fake_workbook_maker(paths_, spec_, config):
        workbook = paths_.chain_dir / "workbook.xlsx"
        workbook.parent.mkdir(parents=True, exist_ok=True)
        workbook.write_bytes(b"xlsx")
        return workbook

    def fake_chain_runner(paths_, spec_, config, status_cb, cancel_event):
        _six_deliverables(paths_.project_root / "04-WT输出")
        status_cb(job.STAGE_RUNNING_CHAIN, "fake chain done", 1, 1)
        return {"ok": True, "runId": "run-fake-1"}

    status = job.run_job(
        spec, paths, {"db": "MUPDB"},
        input_preparer=fake_input_preparer,
        workbook_maker=fake_workbook_maker,
        chain_runner=fake_chain_runner)
    assert status["status"] == job.STATUS_SUCCESS
    assert status["resultReady"] is True
    assert status["runId"] == "run-fake-1"
    assert len(status["artifacts"]) == 6
    zip_path = paths.outbox / status["zip"]["name"]
    assert zip_path.is_file()
    assert json.loads(paths.status.read_text("utf-8"))["resultReady"] is True


def test_run_job_canceled(tmp_path):
    source_zip = tmp_path / "input.zip"
    _make_zip(source_zip, {"00-原始输入/README.txt": b"raw"})
    spec = job.normalize_job_payload({
        "taskId": "task-cancel-1",
        "inputUrl": source_zip.as_uri(),
    })
    paths = job.job_paths(tmp_path / "jobs", spec)

    def fake_input_preparer(paths_, spec_):
        (paths_.project_root / "03-WT输入").mkdir(parents=True, exist_ok=True)
        (paths_.project_root / "04-WT输出").mkdir(parents=True, exist_ok=True)
        return {}

    def fake_workbook_maker(paths_, spec_, config):
        return paths_.chain_dir / "workbook.xlsx"

    def fake_chain_runner(paths_, spec_, config, status_cb, cancel_event):
        raise job.JobCanceled("canceled by test")

    with pytest.raises(job.JobCanceled):
        job.run_job(
            spec, paths, {"db": "MUPDB"},
            input_preparer=fake_input_preparer,
            workbook_maker=fake_workbook_maker,
            chain_runner=fake_chain_runner)
    status = json.loads(paths.status.read_text("utf-8"))
    assert status["status"] == job.STATUS_CANCELED
    assert status["resultReady"] is False

def test_find_input_root_accepts_wrapper_folder(tmp_path):
    standard = tmp_path / "windpark" / "03-WT输入"
    standard.mkdir(parents=True)
    (standard / "测风塔.txt").write_text("tower", encoding="utf-8")
    assert job.find_input_root(tmp_path) == (standard, "standard")

    raw_root = tmp_path / "rawcase"
    (raw_root / "00-原始输入").mkdir(parents=True)
    (raw_root / "00-原始输入" / "tower-tim.txt").write_text(
        "time,speed", encoding="utf-8")
    assert job.find_input_root(tmp_path / "rawcase") == (
        raw_root / "00-原始输入", "raw")


def test_project_params_to_overrides_orders_and_dedupes_layers():
    overrides = job.project_params_to_overrides({
        "terrainLayers": [
            {"kind": "library", "selector": "G-2", "title": "分幅2"},
            {"kind": "local", "path": "terrain/本地.tif", "title": "本地"},
            {"kind": "library", "selector": "G-2", "title": "分幅2重复"},
        ],
        "roughnessSelections": ["R-1"],
    })
    layers = overrides["terrain_layers"]
    assert [layer.get("selector") or layer.get("path") for layer in layers] == [
        "G-2", "terrain/本地.tif"]
    assert [layer["file-order-index"] for layer in layers] == [0, 1]
    assert [layer["stack"] for layer in layers] == [False, True]
    # 没有粗糙度新计划时，旧选择键仍按兼容路径转发。
    assert overrides["roughness_selections"] == ["R-1"]


def test_runtime_config_overrides_execution_defaults():
    merged = job.apply_runtime_config(
        {"db": "MUPDB", "apply": True, "send_cfd": True,
         "send_priority": "MEDIUM"},
        {"apply": False, "sendCfd": False, "sendPriority": "LOW",
         "s4Surfer": True})
    assert merged["db"] == "MUPDB"
    assert merged["apply"] is False
    assert merged["send_cfd"] is False
    assert merged["send_priority"] == "LOW"
    assert merged["s4_surfer"] is True
    # 未给出的键保持执行机默认值，凭据不会从作业体进入 config。
    assert "vault_root" not in merged


def test_normalize_rejects_non_bool_runtime_switch():
    with pytest.raises(job.IntranetJobError) as excinfo:
        job.normalize_job_payload({
            "taskId": "task-runtime-1",
            "inputUrl": "https://files.example/input.zip",
            "runtimeConfig": {"apply": "no"},
        })
    assert "runtimeConfig.apply" in str(excinfo.value)


def test_resolve_layer_paths_relative_to_project(tmp_path):
    terrain = tmp_path / "03-WT输入" / "02-地形图" / "park.tif"
    terrain.parent.mkdir(parents=True)
    terrain.write_bytes(b"tif")
    layers = job.resolve_layer_paths([
        {"kind": "local", "path": "02-地形图/park.tif", "title": "park"},
        {"kind": "library", "selector": "G-1", "title": "分幅1"},
        {"kind": "local", "path": "missing.tif", "title": "missing"},
    ], tmp_path)
    assert layers[0]["path"] == str(terrain.resolve())
    assert layers[1] == {"kind": "library", "selector": "G-1", "title": "分幅1"}
    assert layers[2]["path"] == "missing.tif"
