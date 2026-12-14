# encoding: utf-8
import hashlib
import json
import zipfile

import pytest

import mup_environment_library as mel
import mup_environment_plan as mep
import wt_auto_mode as auto
import wt_intranet_job as job


def _make_zip(path, files):
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)


def _write_manifest(output_dir, synthesis, name, outputs):
    payload = {
        "generator": "mup_offline_export",
        "synthesis": synthesis,
        "name": name,
        "created_at": "2026-12-14T10:00:00+00:00",
        "outputs": [
            {"role": role, "path": str(path), "name": path.name,
             "size": path.stat().st_size,
             "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for role, path in outputs
        ],
    }
    (output_dir / "{}_offline_manifest.json".format(name)).write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _six_deliverables(output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "synthesis1_summary.xlsx": (1, "synthesis", b"summary-1"),
        "synthesis1_iec.xlsx": (1, "iec", b"iec-1"),
        "synthesis2_iec.xlsx": (2, "iec", b"iec-2"),
        "synthesis3_iec.xlsx": (3, "iec", b"iec-3"),
        "synthesis1_frequency_matrix.txt": (1, "frequency", b"freq-1"),
        "synthesis1_turbulence_matrix.txt": (1, "turbulence", b"turb-1"),
    }
    by_synthesis = {}
    names = {1: "综合1-m1", 2: "综合2-m4", 3: "综合3-m10"}
    for filename, (synthesis, role, data) in files.items():
        path = output_dir / filename
        path.write_bytes(data)
        by_synthesis.setdefault(synthesis, []).append((role, path))
    for synthesis, outputs in by_synthesis.items():
        _write_manifest(output_dir, synthesis, names[synthesis], outputs)


def _paths(tmp_path, task_id, project_name):
    spec = job.normalize_job_payload({
        "taskId": task_id,
        "inputUrl": "https://platform.example/{}.zip".format(project_name),
        "projectName": project_name,
    })
    return job.job_paths(
        tmp_path / "_任务", spec,
        workspace_root=tmp_path / "workspace")


def test_project_name_from_zip_url():
    assert auto.project_name_from_input_url(
        "https://platform.example/My%20Park.zip?sig=x") == "My Park"
    assert auto.project_name_from_input_url(
        "https://platform.example/download?filename=风电场A.zip&sig=x") == "风电场A"
    with pytest.raises(job.JobRejected):
        auto.project_name_from_input_url("https://platform.example/download")


def test_workspace_layout_keeps_project_and_task_dirs_separate(tmp_path):
    paths = _paths(tmp_path, "task-1", "项目A")
    assert paths.project_root == tmp_path / "workspace" / "项目A"
    assert paths.root == tmp_path / "_任务" / "task-1"
    assert paths.project_root not in paths.root.parents
    assert paths.root not in paths.project_root.parents


def test_auto_manager_fills_names_and_rejects_duplicates(tmp_path):
    config = {
        "db": "MUPDB",
        "workspace_root": str(tmp_path / "workspace"),
    }
    manager = auto.AutoJobManager(
        tmp_path / "_任务", config, runner=lambda *args: {},
        project_probe=lambda db, name: "")
    try:
        status = manager.submit({
            "taskId": "task-auto-1",
            "inputUrl": "https://platform.example/风电场A.zip?sig=x",
        })
        assert status["taskId"] == "task-auto-1"
        paths = manager._paths(manager._jobs["task-auto-1"]["spec"])
        payload = json.loads(paths.job_json.read_text("utf-8"))
        assert payload["projectName"] == "风电场A"
        assert payload["siteName"] == "风电场A"
        assert payload["synthesisName"] == "风电场A"

        with pytest.raises(job.JobRejected):
            manager.submit({
                "taskId": "task-auto-1",
                "inputUrl": "https://platform.example/风电场A.zip?sig=x",
            })

        manager.project_probe = lambda db, name: "目标库已有同名工程"
        with pytest.raises(job.JobRejected):
            manager.submit({
                "taskId": "task-auto-2",
                "inputUrl": "https://platform.example/风电场B.zip",
            })

        occupied = tmp_path / "workspace" / "风电场C" / "03-WT输入"
        occupied.mkdir(parents=True)
        with pytest.raises(job.JobRejected):
            manager.submit({
                "taskId": "task-auto-3",
                "inputUrl": "https://platform.example/风电场C.zip",
            })
    finally:
        manager.close()


def test_controller_starts_and_stops_http_service(tmp_path):
    config = auto.AutoModeConfig(
        workspace_root=str(tmp_path / "workspace"),
        target_db="MUPDB",
        target_vault="D:/vault",
        host="127.0.0.1",
        port=0,
        token="token",
        signing_secret="secret",
        simple_key="simple",
    )
    controller = auto.AutoModeController(
        config_path=tmp_path / "auto.json")
    try:
        snap = controller.start(config)
        assert snap["running"] is True
        assert "/simple/result.zip?key=simple" in snap["fixedResultUrl"]
        assert snap["config"]["token"] == "***"
        assert snap["config"]["signing_secret"] == "***"
    finally:
        controller.stop()
    assert controller.running is False


def test_two_phase_runs_dry_then_apply(tmp_path):
    source_zip = tmp_path / "input.zip"
    _make_zip(source_zip, {"00-原始输入/README.txt": b"raw"})
    spec = job.normalize_job_payload({
        "taskId": "task-two-phase",
        "inputUrl": source_zip.as_uri(),
    })
    paths = job.job_paths(tmp_path / "jobs", spec)
    calls = []

    def fake_input_preparer(paths_, spec_):
        (paths_.project_root / "03-WT输入").mkdir(parents=True, exist_ok=True)
        (paths_.project_root / "04-WT输出").mkdir(parents=True, exist_ok=True)
        return {}

    def fake_workbook_maker(paths_, spec_, config):
        return paths_.chain_dir / "workbook.xlsx"

    def fake_chain_runner(paths_, spec_, config, status_cb, cancel_event):
        calls.append(dict(config))
        _six_deliverables(paths_.project_root / "04-WT输出")
        return {"ok": True, "runId": "run-{}".format(len(calls))}

    status = job.run_job(
        spec, paths,
        {"db": "MUPDB", "apply": True, "send_cfd": True,
         "send_synthesis": True, "two_phase_dry_run": True},
        input_preparer=fake_input_preparer,
        workbook_maker=fake_workbook_maker,
        chain_runner=fake_chain_runner)
    assert status["status"] == job.STATUS_SUCCESS
    assert len(calls) == 2
    assert calls[0]["apply"] is False
    assert calls[0]["send_cfd"] is False
    assert calls[0]["send_synthesis"] is False
    assert calls[1]["apply"] is True
    assert calls[1]["send_cfd"] is True
    assert calls[1]["send_synthesis"] is True


def test_auto_preflight_requires_flat_raw_root_and_materials(tmp_path):
    wrapped = tmp_path / "package"
    (wrapped / "park" / "00-原始输入").mkdir(parents=True)
    paths = _paths(tmp_path, "task-flat", "项目A")
    paths.package_dir.mkdir(parents=True, exist_ok=True)
    # _paths 的 package_dir 在任务目录下，与测试构造的 package 不同，直接复制树
    import shutil
    shutil.copytree(wrapped, paths.package_dir, dirs_exist_ok=True)
    with pytest.raises(job.JobBlocked) as excinfo:
        job.auto_preflight_input(paths, {"auto_mode": True,
                                         "strict_input_root": True})
    assert excinfo.value.code == "INPUT_LAYOUT"

    flat = tmp_path / "flat"
    (flat / "00-原始输入").mkdir(parents=True)
    paths2 = _paths(tmp_path, "task-incomplete", "项目B")
    paths2.package_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(flat, paths2.package_dir, dirs_exist_ok=True)
    with pytest.raises(job.JobBlocked) as excinfo:
        job.auto_preflight_input(paths2, {"auto_mode": True,
                                          "strict_input_root": True})
    assert excinfo.value.code == "INPUT_INCOMPLETE"
    assert "测风塔时序" in excinfo.value.detail
    assert "功率曲线" in excinfo.value.detail


def test_auto_preflight_project_blocks_missing_turbines_and_terrain(tmp_path):
    paths = _paths(tmp_path, "task-project", "项目C")
    with pytest.raises(job.JobBlocked) as excinfo:
        job.auto_preflight_project(
            paths,
            {"masts": [{"mastName": "M1"}], "turbines": [],
             "terrain_file": "", "terrain_candidates": [],
             "roughness_raster_files": [], "turbine_curve": ""},
            {"auto_mode": True})
    assert "机位点坐标" in excinfo.value.detail
    assert "地形" in excinfo.value.detail
    assert "功率曲线" in excinfo.value.detail


def test_best_extreme_row_picks_max_value_and_mast():
    result = {"rows": [
        {"mast": "M1", "five_times_v50": 35.0},
        {"mast": "M2", "five_times_v50": 42.5},
        {"mast": "M3", "five_times_v50": 42.5},
    ]}
    best = job._best_extreme_row(result, "five_times", False)
    assert best["mast"] == "M3"
    assert best["five_times_v50"] == 42.5


def test_scan_raw_input_accepts_tim_ti_tis_extensions(tmp_path):
    import wt_input_package_builder as builder
    root = tmp_path / "00-原始输入"
    (root / "M1").mkdir(parents=True)
    (root / "M1" / "M1.tim").write_text(
        "Time Stamp\tSpeed 180 m\n2024/03/01 00:00\t5.0\n", encoding="utf-8")
    (root / "M1" / "M1.ti").write_text("ti", encoding="utf-8")
    (root / "M1" / "M1.tis").write_text("tis", encoding="utf-8")
    inventory = builder.scan_raw_input(str(root))
    assert len(inventory.tim_files) == 1
    assert len(inventory.ti_files) == 1
    assert len(inventory.tisd_files) == 1


def test_case_name_includes_project_version(tmp_path):
    manager = auto.AutoJobManager(
        tmp_path / "_任务",
        {"db": "MUPDB", "workspace_root": str(tmp_path / "workspace")},
        runner=lambda *args: {},
        project_probe=lambda db, name: "")
    try:
        manager.submit({
            "taskId": "task-versioned",
            "inputUrl": "https://platform.example/风电场A.zip",
            "projectVersion": "V2",
        })
        paths = manager._paths(manager._jobs["task-versioned"]["spec"])
        payload = json.loads(paths.job_json.read_text("utf-8"))
        assert payload["projectName"] == "风电场A-vV2"
        assert payload["siteName"] == "风电场A-vV2"
        assert payload["synthesisName"] == "风电场A-vV2"
    finally:
        manager.close()


def test_roughness_tile_bounds_from_esa_filename():
    bounds = job._roughness_tile_bounds(
        "ESA_WorldCover_10m_2020_v100_N45E135_Map.tif")
    assert bounds == {"west": 135.0, "south": 45.0,
                      "east": 138.0, "north": 48.0}
    assert job._roughness_tile_bounds("other.tif") is None


def test_auto_preflight_requires_terrain_cover_domain(tmp_path, monkeypatch):
    paths = _paths(tmp_path, "task-cover", "项目D")
    terrain = paths.project_root / "地形图" / "dem.tif"
    terrain.parent.mkdir(parents=True)
    terrain.write_bytes(b"fake")
    summary = {"terrain_file": str(terrain), "terrain_epsg": "4531"}
    target = {"west": 135.0, "south": 45.0, "east": 138.0, "north": 48.0}
    monkeypatch.setattr(job, "_domain_bbox_for_auto", lambda *_: target)
    monkeypatch.setattr(
        mep, "local_raster_bounds",
        lambda *args, **kwargs: {"west": 134.0, "south": 44.0,
                                 "east": 139.0, "north": 49.0})
    job._check_local_terrain_coverage(paths, summary, {})

    monkeypatch.setattr(
        mep, "local_raster_bounds",
        lambda *args, **kwargs: {"west": 135.0, "south": 45.0,
                                 "east": 136.0, "north": 46.0})
    with pytest.raises(job.JobBlocked) as excinfo:
        job._check_local_terrain_coverage(paths, summary, {})
    assert excinfo.value.code == "TERRAIN_COVERAGE"


class _LibraryTile:
    def __init__(self, ident, name, kind="file"):
        self.id = ident
        self.title = name
        self.file_name = name
        self.kind = kind
        self.bounds_wgs84 = None


def test_auto_roughness_selects_3_degree_tile_and_sets_esa2020(tmp_path, monkeypatch):
    paths = _paths(tmp_path, "task-rough", "项目E")
    paths.project_root.mkdir(parents=True)
    target = {"west": 135.5, "south": 45.5, "east": 137.5, "north": 47.5}
    monkeypatch.setattr(job, "_domain_bbox_for_auto", lambda *_: target)
    entries = [
        _LibraryTile("g1", "ESA_WorldCover_10m_2020_v100_N45E135_Map.tif"),
        _LibraryTile("g2", "ESA_WorldCover_10m_2020_v100_N48E138_Map.tif"),
    ]
    monkeypatch.setattr(mel, "scan", lambda *args, **kwargs: entries)
    layers = job._auto_select_roughness_layers(
        paths, {"terrain_epsg": "4531"},
        {"db": "MUPDB", "auto_roughness_index": "ESA2020.txt"})
    assert [layer["selector"] for layer in layers] == ["g1"]
    params = json.loads(
        (paths.project_root / "project.params.json").read_text("utf-8"))
    assert params["roughnessIndexFile"] == "ESA2020.txt"
    assert params["roughnessLayers"][0]["selector"] == "g1"


def test_auto_roughness_selects_multiple_tiles_until_covered(tmp_path, monkeypatch):
    paths = _paths(tmp_path, "task-rough-2", "项目E2")
    paths.project_root.mkdir(parents=True)
    target = {"west": 136.5, "south": 45.5, "east": 139.5, "north": 47.5}
    monkeypatch.setattr(job, "_domain_bbox_for_auto", lambda *_: target)
    entries = [
        _LibraryTile("g1", "ESA_WorldCover_10m_2020_v100_N45E135_Map.tif"),
        _LibraryTile("g2", "ESA_WorldCover_10m_2020_v100_N45E138_Map.tif"),
    ]
    monkeypatch.setattr(mel, "scan", lambda *args, **kwargs: entries)
    layers = job._auto_select_roughness_layers(
        paths, {"terrain_epsg": "4531"},
        {"db": "MUPDB", "auto_roughness_index": "ESA2020.txt"})
    assert {layer["selector"] for layer in layers} == {"g1", "g2"}


def test_auto_roughness_blocks_unregistered_vault_tiles(tmp_path, monkeypatch):
    paths = _paths(tmp_path, "task-vault", "项目F")
    paths.project_root.mkdir(parents=True)
    monkeypatch.setattr(job, "_domain_bbox_for_auto", lambda *_:
                        {"west": 135.0, "south": 45.0,
                         "east": 138.0, "north": 48.0})
    entries = [_LibraryTile(
        "v1", "ESA_WorldCover_10m_2020_v100_N45E135_Map.tif", kind="vault")]
    monkeypatch.setattr(mel, "scan", lambda *args, **kwargs: entries)
    with pytest.raises(job.JobBlocked) as excinfo:
        job._auto_select_roughness_layers(
            paths, {"terrain_epsg": "4531"},
            {"db": "MUPDB"})
    assert excinfo.value.code == "ROUGHNESS_UNREGISTERED"


def test_resume_run_uses_project_raw_and_skips_download(tmp_path, monkeypatch):
    project_name = "项目G"
    spec = job.normalize_job_payload({
        "taskId": "task-resume-raw",
        "inputUrl": "https://platform.example/a.zip",
        "projectName": project_name,
    })
    paths = job.job_paths(
        tmp_path / "_任务", spec,
        workspace_root=tmp_path / "workspace")
    raw = paths.project_root / "00-原始输入"
    raw.mkdir(parents=True)
    (raw / "README.txt").write_text("fixed", encoding="utf-8")

    built_from = []

    def _fake_build(input_root, output_root, overwrite=False):
        built_from.append(input_root)
        (paths.project_root / "03-WT输入").mkdir(
            parents=True, exist_ok=True)
        return {"ok": True, "errors": [], "warnings": []}

    monkeypatch.setattr(
        "wt_input_package_builder.build_package", _fake_build)
    monkeypatch.setattr(
        "wt_project_workdir_parser.summarize_project_work_dir",
        lambda *_args, **_kwargs: {"masts": [{"mastName": "M1"}],
                                   "turbines": [{"name": "T1"}]})

    def _no_download(*_args, **_kwargs):
        raise AssertionError("resume 不应重新下载")

    def _no_extract(*_args, **_kwargs):
        raise AssertionError("resume 不应重新解压")

    def _fake_workbook(paths_, spec_, config):
        return paths_.chain_dir / "workbook.xlsx"

    def _fake_chain(paths_, spec_, config, status_cb, cancel_event):
        _six_deliverables(paths_.project_root / "04-WT输出")
        return {"ok": True, "runId": "resume-run"}

    status = job.run_job(
        spec, paths, {"resume_from_project": True},
        downloader=_no_download, extractor=_no_extract,
        workbook_maker=_fake_workbook, chain_runner=_fake_chain)
    assert status["status"] == job.STATUS_SUCCESS
    assert built_from and built_from[0] == str(raw)
    assert (raw / "README.txt").read_text("utf-8") == "fixed"
    assert (paths.project_root / "03-WT输入").is_dir()
    assert (paths.project_root / "04-WT输出").is_dir()