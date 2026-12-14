# encoding: utf-8
"""平台信号作业适配层测试：输入下载 / 任务/矩阵 / 上传解析保存 / run_job 串联。"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile

import openpyxl
import pytest

import wt_intranet_job as job
import wt_platform_client as pc
import wt_platform_job as pj
from tests._platform_mock import PlatformMockServer, PlatformMockState


def _platform_spec(task_id="PLAT-test", version=3):
    return job.normalize_job_payload({
        "taskId": task_id,
        "platform": {
            "projectId": "pid-1",
            "projectVersion": version,
            "projectName": "XX风电场",
        },
    })


def _platform_paths(tmp_path, spec):
    return job.job_paths(
        tmp_path / "jobs", spec, workspace_root=tmp_path / "workspace")


def _write_six_deliverables(paths, output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    entries = [
        ("synthesis_1_summary", "synthesis1_summary.xlsx", 1, "synthesis",
         b"SUMMARY"),
        ("synthesis_1_iec", "synthesis1_iec.xlsx", 1, "iec", b"IEC-M1"),
        ("synthesis_2_iec", "synthesis2_iec.xlsx", 2, "iec", b"IEC-M4"),
        ("synthesis_3_iec", "synthesis3_iec.xlsx", 3, "iec", b"IEC-M10"),
        ("synthesis_1_frequency", "synthesis1_frequency_matrix.txt", 1,
         "frequency", b"FREQ"),
        ("synthesis_1_turbulence", "synthesis1_turbulence_matrix.txt", 1,
         "turbulence", b"TURB"),
    ]
    by_synthesis = {}
    for role, canonical, synthesis, output_role, data in entries:
        path = output_dir / canonical
        path.write_bytes(data)
        by_synthesis.setdefault(synthesis, []).append((output_role, path))
    for synthesis, outputs in by_synthesis.items():
        payload = {
            "generator": "mup_offline_export",
            "synthesis": synthesis,
            "name": "综合{}-m".format(synthesis),
            "created_at": "2026-12-14T10:00:00+00:00",
            "outputs": [{
                "role": role,
                "path": str(path),
                "name": path.name,
                "size": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            } for role, path in outputs],
        }
        (output_dir / "综合{}_offline_manifest.json".format(synthesis)
         ).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_fetch_platform_inputs_downloads_categories_corrected_and_matrix(tmp_path):
    state = PlatformMockState()
    spec = _platform_spec()
    paths = _platform_paths(tmp_path, spec)
    with PlatformMockServer(state) as server:
        client = pc.PlatformClient(server.base_url, state.api_key,
                                   poll_interval=0)
        report = pj.fetch_platform_inputs(
            paths, spec, {"platform_task_timeout_min": 1,
                          "platform_task_poll_seconds": 0},
            client=client)

    raw = paths.package_dir / "00-原始输入"
    assert (raw / "平台文件" / "50_地形图文件" / "xx_dem.tif").read_bytes() \
        == b"TIFF-DEM-DATA"
    assert (raw / "平台文件" / "51_机位点文件" / "机位点.xlsx").read_bytes() \
        == b"XLSX-COORD"
    assert (raw / "平台文件" / "18_其他成果文件" / "curve1.xlsx").exists()
    assert (raw / "平台文件" / "18_其他成果文件" / "curve2.xlsx").exists()
    assert (raw / "平台文件" / "订正测风数据" / "methodA" / "T1.tim").exists()

    # T1/T2 两个湍流矩阵任务：原始任务文件原样保留，规范 TI/TISD 由
    # 平台气象解析层统一生成到 平台解析/气象数据/<塔>/
    assert state.matrix_submit_bodies == [{"towerNo": "T1"},
                                          {"towerNo": "T2"}]
    t1_dir = raw / "平台文件" / "湍流矩阵" / "T1"
    assert (t1_dir / "intensity_matrix.txt").read_bytes().startswith(b"25")
    assert (t1_dir / "relative_sd_matrix.txt").exists()
    t1_parsed = raw / "平台解析" / "气象数据" / "T1"
    assert (t1_parsed / "T1-TI.txt").read_bytes().startswith(b"25\r\n")
    assert (t1_parsed / "T1-TISD.txt").read_bytes().startswith(b"25\r\n")
    assert (raw / "平台解析" / "气象数据" / "T2" / "T2-TI.txt").exists()
    assert report["weather"]["matched"] is True
    assert report["weather"]["tiCount"] == 2
    assert (paths.logs / "platform_weather_report.json").is_file()

    assert report["tasks"]["correctedSeries"]["status"] == "done"
    assert report["tasks"]["correctedSeries"]["towerNos"] == ["T1", "T2"]
    assert [item["status"] for item in report["tasks"]["matrix"]] == [
        "done", "done"]
    skipped = {item["filePathId"]: item for item in report["categories"]
               if item.get("skipped")}
    assert 55 in skipped
    assert report["warnings"] == []
    assert (paths.logs / "platform_input_report.json").is_file()
    assert (paths.logs / "platform_file_list.json").is_file()
    text = (paths.logs / "platform_input_report.json").read_text("utf-8")
    assert "key-123" not in text


def test_fetch_platform_inputs_requires_platform_config(tmp_path):
    spec = _platform_spec()
    paths = _platform_paths(tmp_path, spec)
    with pytest.raises(job.JobFailure) as excinfo:
        pj.fetch_platform_inputs(paths, spec, {})
    assert "平台接口配置缺失" in str(excinfo.value)


def test_upload_platform_outputs_deletes_uploads_analyzes_and_saves(tmp_path):
    state = PlatformMockState()
    spec = _platform_spec()
    paths = _platform_paths(tmp_path, spec)
    output_dir = paths.project_root / "04-WT输出"
    _write_six_deliverables(paths, output_dir)
    deliverables = job.collect_deliverables(str(output_dir))
    # 确保交付目录里有 canonical 文件（模拟 package_deliverables 之后）
    for item in deliverables:
        target = paths.delivery_dir / item["canonical"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(open(item["source"], "rb").read())

    with PlatformMockServer(state) as server:
        client = pc.PlatformClient(server.base_url, state.api_key,
                                   poll_interval=0)
        report = pj.upload_platform_outputs(
            paths, spec, {}, deliverables, client=client)

    assert state.deleted == ["old101"]
    assert set(state.uploaded) == {101, 102, 103, 104, 105, 106}
    assert state.uploaded[101]["content"] == b"SUMMARY"
    assert state.uploaded[105]["fileName"] == "synthesis1_frequency_matrix.txt"
    assert state.analyze_requests == 1
    assert state.saved_wec_types == [{"saveCountWec": []}]
    assert report["analyze"]["count"] == 2
    assert report["save"]["mode"] == "all"
    assert [item["filePathId"] for item in report["files"]] == [
        101, 102, 103, 104, 105, 106]
    upload_report = (paths.logs / "platform_upload_report.json").read_text(
        "utf-8")
    assert "key-123" not in upload_report
    assert "ff90a9df27144a32a9e314e290821cd1" in upload_report


def test_upload_platform_outputs_missing_deliverable_fails_before_upload(tmp_path):
    state = PlatformMockState()
    spec = _platform_spec()
    paths = _platform_paths(tmp_path, spec)
    output_dir = paths.project_root / "04-WT输出"
    _write_six_deliverables(paths, output_dir)
    deliverables = [
        item for item in job.collect_deliverables(str(output_dir))
        if item["role"] != "synthesis_1_turbulence"
    ]
    with PlatformMockServer(state) as server:
        client = pc.PlatformClient(server.base_url, state.api_key,
                                   poll_interval=0)
        with pytest.raises(job.JobFailure) as excinfo:
            pj.upload_platform_outputs(
                paths, spec, {}, deliverables, client=client)
    assert "缺少平台上传产物" in str(excinfo.value)
    assert state.requests == []
    assert set(state.uploaded) == {101}


def test_run_job_platform_branch_fetches_chains_and_uploads(tmp_path):
    spec = _platform_spec("PLAT-run-job")
    paths = job.job_paths(
        tmp_path / "jobs", spec, workspace_root=tmp_path / "workspace")
    calls = {"fetch": 0, "upload": 0}
    uploaded_deliverables = []

    def fake_fetch(paths_, spec_, config_, status_cb=None,
                   cancel_check=None):
        calls["fetch"] += 1
        raw = paths_.package_dir / "00-原始输入"
        raw.mkdir(parents=True, exist_ok=True)
        (raw / "README.txt").write_text("platform raw", encoding="utf-8")
        return {"categories": [], "warnings": []}

    def fake_input_preparer(paths_, spec_):
        (paths_.project_root / "03-WT输入").mkdir(parents=True, exist_ok=True)
        (paths_.project_root / "04-WT输出").mkdir(parents=True, exist_ok=True)
        return {}

    def fake_workbook(paths_, spec_, config_):
        return paths_.chain_dir / "workbook.xlsx"

    def fake_chain(paths_, spec_, config_, status_cb, cancel_event):
        _write_six_deliverables(paths_, paths_.project_root / "04-WT输出")
        return {"ok": True, "runId": "run-platform"}

    def fake_upload(paths_, spec_, config_, deliverables, status_cb=None,
                    cancel_check=None):
        calls["upload"] += 1
        uploaded_deliverables.extend(deliverables)
        return {"analyze": {"count": 2, "models": [{"id": "a"}, {"id": "b"}]},
                "save": {"mode": "all"}}

    status = job.run_job(
        spec, paths, {"db": "MUPDB"},
        platform_fetcher=fake_fetch, platform_uploader=fake_upload,
        input_preparer=fake_input_preparer,
        workbook_maker=fake_workbook, chain_runner=fake_chain)
    assert status["status"] == job.STATUS_SUCCESS
    assert calls == {"fetch": 1, "upload": 1}
    assert len(uploaded_deliverables) == 6
    # 平台下载的原始输入在预检前已落项目工作区，便于 blocked 时人工续跑
    assert (paths.project_root / "00-原始输入" / "README.txt").read_text(
        "utf-8") == "platform raw"
    assert "2 个机型" in status["message"]
    assert status["resultReady"] is True
    download_log = json.loads(
        (paths.logs / "input_download.json").read_text("utf-8"))
    assert download_log["source"] == "platform"
    assert download_log["projectId"] == "pid-1"
    assert download_log["projectVersion"] == "3"


def test_normalize_platform_signal_and_platform_job_payload():
    identity = job.normalize_platform_signal({
        "projectId": "abc-123", "projectVersion": 3, "projectName": "XX风电场"})
    assert identity == {"projectId": "abc-123", "projectVersion": "3",
                        "projectName": "XX风电场"}
    assert job.platform_task_id("abc-123", "3").startswith("PLAT-")
    assert job.platform_task_id("abc-123", "3") == \
        job.platform_task_id("abc-123", 3)

    for bad in (
            {},
            {"projectId": "bad/id", "projectVersion": 1, "projectName": "x"},
            {"projectId": "p", "projectVersion": "", "projectName": "x"},
            {"projectId": "p", "projectVersion": 1, "projectName": ""},
            {"projectId": "p", "projectVersion": 1, "projectName": "a\nb"},
    ):
        with pytest.raises(job.IntranetJobError):
            job.normalize_platform_signal(bad)

    spec = job.normalize_job_payload({
        "taskId": "t-platform",
        "platform": {"projectId": "pid-1", "projectVersion": 3,
                     "projectName": "XX风电场"},
        "projectName": "XX风电场-v3",
    })
    assert spec.input_url == ""
    assert spec.platform["projectId"] == "pid-1"
    assert spec.platform["projectVersion"] == "3"
    roundtrip = job.normalize_job_payload(spec.to_dict())
    assert roundtrip.platform == spec.platform
    with pytest.raises(job.IntranetJobError):
        job.normalize_job_payload({
            "taskId": "t-bad",
            "platform": {"projectId": "pid-1", "projectVersion": 3,
                         "password": "secret"},
        })


def _xlsx_bytes(rows):
    book = openpyxl.Workbook()
    sheet = book.active
    for row_index, row in enumerate(rows, start=1):
        for col_index, value in enumerate(row, start=1):
            sheet.cell(row=row_index, column=col_index, value=value)
    buffer = io.BytesIO()
    book.save(buffer)
    book.close()
    return buffer.getvalue()


def _power_curve_xlsx_bytes():
    book = openpyxl.Workbook()
    sheet = book.active
    sheet["A1"] = "功率"
    sheet["B1"] = "风叶直径"
    sheet["C1"] = "功率曲线"
    sheet["E1"] = "当前空气密度"
    sheet["A2"] = 10000
    sheet["B2"] = 230
    sheet["C2"] = "原 429 版"
    sheet["E2"] = 1.215
    headers = ["标准的", "风速", "特性曲线", "推力系数", "CP曲线",
               "当前空气密度 ", "特性曲线", "推力系数", "CP曲线"]
    for index, value in enumerate(headers, start=1):
        sheet.cell(row=4, column=index, value=value)
    sheet["A5"] = 1.225
    sheet["F5"] = 1.215
    rows = [
        ("2.5", "5", "1.048", "0.013", "5", "1.048", "0.013"),
        ("3.0", "120", "0.964", "0.175", "118", "0.964", "0.173"),
        ("4.0", "599", "0.789", "0.368", "592", "0.789", "0.366"),
        ("25.0", "7500", "0.035", "0.429", "7500", "0.041", "0.429"),
    ]
    for offset, values in enumerate(rows, start=5):
        sheet.cell(row=offset, column=2, value=values[0])
        sheet.cell(row=offset, column=3, value=values[1])
        sheet.cell(row=offset, column=4, value=values[2])
        sheet.cell(row=offset, column=5, value=values[3])
        sheet.cell(row=offset, column=7, value=values[4])
        sheet.cell(row=offset, column=8, value=values[5])
        sheet.cell(row=offset, column=9, value=values[6])
    buffer = io.BytesIO()
    book.save(buffer)
    book.close()
    return buffer.getvalue()


def _tim_text(lat, lon):
    return ("\r\n".join([
        "Created 2024/01/01 00:00 by test",
        "",
        "Latitude = N {}".format(lat),
        "Longitude = E {}".format(lon),
        "Elevation = 1 m",
        "Calm threshold = 0 m/s",
        "",
        "Included flags: <Unflagged data>",
        "Excluded flags: ",
        "",
        "Time stamps indicate the beginning of the time step.",
        "",
        "Date/Time\tSpeed 180 m Synthesized Revised [m/s]\t"
        "Direction 180 m Synthesized Revised [°]\t",
        "2024/03/01 00:00\t10.180\t31.9",
        "2024/03/02 23:50\t10.590\t205.2",
    ]) + "\r\n").encode("gb18030")


def _zip_bytes(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


class _FakePlatformClient:
    """内存假客户端：直接产出平台文件字节，用于跑通真实输入标准化链。"""

    def __init__(self, files, corrected_zip, matrix_files,
                 tower_nos=("CS1801", "CS1802")):
        self.files = files
        self.corrected_zip = corrected_zip
        self.matrix_files = matrix_files
        self.tower_nos = list(tower_nos)
        self._matrix_tasks = {}
        self._matrix_seq = 0

    def list_files(self, project_id, version, file_path_ids=None):
        categories = []
        for fid in file_path_ids or ():
            entries = self.files.get(int(fid)) or {}
            files = [{
                "fileId": "f{}-{}".format(fid, index),
                "fileName": name,
                "fileType": name.rsplit(".", 1)[-1],
                "size": len(data),
                "uploadTime": "2026-11-02 09:00:00",
            } for index, (name, data) in enumerate(entries.items())]
            categories.append({
                "filePathId": int(fid),
                "filePathName": "分类{}".format(fid),
                "count": len(files),
                "totalSize": sum(len(data) for data in entries.values()),
                "files": files,
            })
        return {"projectId": project_id, "projectVersion": version,
                "categories": categories}

    def download_category(self, project_id, version, file_path_id, dest_dir,
                          known_files=None):
        dest = __import__("pathlib").Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        files = []
        for name, data in (self.files.get(int(file_path_id)) or {}).items():
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            files.append({"fileName": name, "size": len(data),
                          "source": "fake"})
        return {"filePathId": int(file_path_id), "status": 200,
                "kind": "files", "files": files}

    def submit_corrected_series(self, project_id, version, tower_nos=None,
                                methods=None):
        return {"taskId": "corr-1", "status": "pending"}

    def get_corrected_series_task(self, project_id, version, task_id):
        return {"taskId": task_id, "status": "done", "progress": 100,
                "towerNos": list(self.tower_nos)}

    def wait_task(self, poll, **kwargs):
        data = poll()
        callback = kwargs.get("on_progress")
        if callback is not None:
            callback(data)
        return data

    def download_corrected_series(self, project_id, version, task_id,
                                  dest_path):
        target = __import__("pathlib").Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.corrected_zip)
        return {"path": str(target), "name": "corrected.zip",
                "size": len(self.corrected_zip)}

    def submit_matrix_task(self, project_id, version, tower_no):
        self._matrix_seq += 1
        task_id = "mat-{}".format(self._matrix_seq)
        self._matrix_tasks[task_id] = str(tower_no)
        return {"taskId": task_id, "status": "pending"}

    def get_matrix_task(self, project_id, version, task_id):
        return {"taskId": task_id, "status": "done", "progress": 100,
                "towerNo": self._matrix_tasks.get(task_id, "")}

    def download_matrix_task(self, project_id, version, task_id, dest_path):
        target = __import__("pathlib").Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_zip_bytes(self.matrix_files))
        return {"path": str(target), "name": "matrix.zip",
                "size": len(_zip_bytes(self.matrix_files))}


def test_platform_fetch_builds_real_03_wt_input_from_platform_files(tmp_path):
    cft_xlsx = _xlsx_bytes([
        ["测风塔编号", "经度", "纬度", "轮毂高度"],
        ["CS1801", 118.751564, 39.174788, 180],
        ["CS1802", 118.727875, 39.212039, 180],
    ])
    jwd_xlsx = _xlsx_bytes([
        ["名称", "X", "Y", "高度"],
        ["180CS_F1", 40388442.539, 4339637.935, 180],
        ["180CS_F2", 40389232.010, 4339726.640, 180],
    ])
    tim1801 = _tim_text("39.174788", "118.751564")
    tim1802 = _tim_text("39.212039", "118.727875")
    corrected_zip = _zip_bytes({
        "methodA/CS1801/CS1801-tim.txt": tim1801,
        "methodA/CS1802/CS1802-tim.txt": tim1802,
        "methodB/CS1801/CS1801-tim.txt": tim1801,
        "methodB/CS1802/CS1802-tim.txt": tim1802,
    })
    matrix_files = {
        "intensity_matrix.txt": b"25\r\n1 0.1 0.2\r\n",
        "relative_sd_matrix.txt": b"25\r\n1 0.3 0.4\r\n",
    }
    fake = _FakePlatformClient(
        files={
            50: {"xx_dem.tif": b"TIFF-DEM"},
            51: {"机位点.xlsx": jwd_xlsx},
            18: {"机型功率曲线.xlsx": _power_curve_xlsx_bytes()},
            55: {"测风塔坐标.xlsx": cft_xlsx},
        },
        corrected_zip=corrected_zip,
        matrix_files=matrix_files,
    )
    spec = _platform_spec("PLAT-integration")
    paths = _platform_paths(tmp_path, spec)
    report = pj.fetch_platform_inputs(
        paths, spec,
        {"platform_task_timeout_min": 1,
         "platform_task_poll_seconds": 0}, client=fake)
    assert report["warnings"] == []

    # 平台下载内容通过既有自动模式输入合同预检，再走真实 builder 生成标准包
    job.auto_preflight_input(paths, {"auto_mode": True,
                                     "strict_input_root": True})
    summary = job.prepare_project_input(paths, spec)
    assert {mast["mastName"] for mast in summary["masts"]} == {
        "CS1801", "CS1802"}

    project = paths.project_root
    coord_dir = project / "03-WT输入" / "测风塔及机位点坐标"
    assert (coord_dir / "CFT_CGCS2000 40.txt").is_file()
    assert (coord_dir / "JWD_CGCS2000 40.txt").is_file()
    assert (coord_dir / "CFT信息.txt").is_file()
    for station in ("CS1801", "CS1802"):
        mast_dir = project / "03-WT输入" / "测风数据" / station
        names = [path.name for path in mast_dir.iterdir()]
        assert any(name.endswith("-tim.txt") for name in names), names
        assert any(name.endswith("-TI.txt") for name in names), names
        assert any(name.endswith("-TISD.txt") for name in names), names
        assert "{}配置信息.xml".format(station) in names
    curves = list((project / "03-WT输入" / "功率曲线").glob("*.wtg"))
    assert curves
    assert (project / "03-WT输入" / "地形图" / "xx_dem.tif").read_bytes() \
        == b"TIFF-DEM"
    raw_files = list((project / "00-原始输入").rglob("机位点.xlsx"))
    assert raw_files, "项目 00-原始输入 应保留平台下载的机位点.xlsx"



def test_platform_fetch_parses_corrected_zip_and_builds_numeric_masts(tmp_path):
    """平台真实气象结构：相关性法 4 列订正 tim + 长前缀矩阵 → 03-WT输入。"""
    cft_xlsx = _xlsx_bytes([
        ["测风塔编号", "经度", "纬度", "轮毂高度"],
        ["010410", 118.751564, 39.174788, 160],
        ["LD32459", 118.727875, 39.212039, 160],
    ])
    jwd_xlsx = _xlsx_bytes([
        ["名称", "X", "Y", "高度"],
        ["F1", 40392117.321, 4338650.957, 160],
    ])
    header = "time\tspeed_160m\tdirection_160m\tspeed_160m_corrected"
    corrected_zip = _zip_bytes({
        "相关性法/010410-20251201-20261201-完整年_订正后数据-相关性法-平风年.txt":
            ("﻿" + header + "\r\n"
             "2025/12/01 00:00:00\t8.100\t236.4\t8.027\r\n"
             "2025/12/01 00:10:00\t9.000\t240.0\t9.111\r\n"
             "2025/12/01 00:20:00\t\t176.1\t\r\n").encode("utf-8"),
        "相关性法/LD32459-20251201-20261201-完整年_订正后数据-相关性法-平风年.txt":
            ("﻿" + header + "\r\n"
             "2025/12/01 00:00:00\t6.000\t100.0\t6.500\r\n").encode("utf-8"),
        "比例法/010410-20251201-20261201-完整年_订正后数据-比例法-平风年.txt":
            ("﻿" + header + "\r\n"
             "2025/12/01 00:00:00\t1.000\t1.0\t999.999\r\n").encode("utf-8"),
    })
    fake = _FakePlatformClient(
        files={
            50: {"xx_dem.tif": b"TIFF-DEM"},
            51: {"机位点.xlsx": jwd_xlsx},
            18: {"机型功率曲线.xlsx": _power_curve_xlsx_bytes()},
            55: {"测风塔坐标.xlsx": cft_xlsx},
        },
        corrected_zip=corrected_zip,
        matrix_files={
            "intensity_matrix.txt": b"25\r\n1 0.1 0.2\r\n",
            "relative_sd_matrix.txt": b"25\r\n1 0.3 0.4\r\n",
        },
        tower_nos=["010410", "LD32459"],
    )
    spec = _platform_spec("PLAT-weather")
    paths = _platform_paths(tmp_path, spec)
    report = pj.fetch_platform_inputs(
        paths, spec,
        {"platform_task_timeout_min": 1,
         "platform_task_poll_seconds": 0}, client=fake)
    assert report["warnings"] == []
    assert report["weather"]["matched"] is True
    assert report["weather"]["towers"] == ["010410", "LD32459"]
    assert report["weather"]["timCount"] == 2
    assert report["weather"]["tiCount"] == 2
    assert report["weather"]["tisdCount"] == 2
    assert report["weather"]["errors"] == []

    job.auto_preflight_input(paths, {"auto_mode": True,
                                     "strict_input_root": True})
    summary = job.prepare_project_input(paths, spec)
    assert {mast["mastName"] for mast in summary["masts"]} == {
        "010410", "LD32459"}

    project = paths.project_root
    mast_dir = project / "03-WT输入" / "测风数据" / "010410"
    tim = mast_dir / "010410-20251201-20251202-160m-tim.txt"
    assert tim.is_file()
    assert "Speed 160 m [m/s]" in tim.read_text("gb18030")
    assert (mast_dir / "010410-20251201-20251202-160m-TI.txt").is_file()
    assert (mast_dir / "010410-20251201-20251202-160m-TISD.txt").is_file()
    assert (mast_dir / "010410配置信息.xml").is_file()
