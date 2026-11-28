# encoding: utf-8
"""Project-folder scanner contract tests: temporary folders, no DB/MUP/files."""

import json
import os
import sys
from copy import deepcopy
from pathlib import Path

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import mup_excel_build as eb  # noqa: E402
import mup_folder_scan as scan  # noqa: E402


BASE_PROJECT = {
    "project": {
        "name": "PROJ_X", "access-level": "private",
        "latitude": 39.9, "longitude": 116.4,
    },
    "site": {
        "name": "SITE_X", "description": "folder fixture",
        "case-name": "WT", "center-x": 38561500, "center-y": 3165100,
        "radius": 3000,
    },
    "terrain": {"mount-stream": "NASADEM30m", "site": "SITE_X"},
    "weather": [{
        "name": "M1", "height": 80, "lat": 39.9, "lon": 116.4, "elev": 50,
        "tim": "weather/M1/M1.tim",
    }],
    "turbines": [{
        "wtg": "turbines/WT6250.wtg", "name": "WT6250",
        "version-name": "Cp0.429",
    }],
    "mapping": {
        # 绘图高度必填（美迪问答第12期：=希望出图谱的高度，通常轮毂高）；
        # project.json 是显式元数据，扫描器不再替用户猜金样 125。
        "height": 80,
        "nw-x": 38561000, "nw-y": 3165600,
        "se-x": 38562000, "se-y": 3164600,
    },
    "overrides": {
        "synthesis": [{"site": "SITE_X", "name": "综合1", "seed": True,
                       "reference-climatology": "M1"}],
        "cfd": [{"site": "SITE_X", "directions": "0,90,180,270",
                 "climatology": "M1"}],
        "element": [{"kind": "mast", "label": "M1", "x": 38561500,
                     "y": 3165100, "z": 80}],
        "curtailment": [],
    },
}


def _write_project(root: Path, data=None):
    root.mkdir(parents=True, exist_ok=True)
    (root / "project.json").write_text(
        json.dumps(deepcopy(BASE_PROJECT if data is None else data),
                   ensure_ascii=False, indent=2), encoding="utf-8")
    for folder in ("turbines", "weather/M1", "terrain", "mapping"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    (root / "turbines/WT6250.wtg").write_bytes(b"fixture wtg")
    (root / "weather/M1/M1.tim").write_bytes(b"fixture tim")
    (root / "terrain/terrain.tif").write_bytes(b"fixture tif")
    (root / "mapping/area.wkt").write_text("POLYGON EMPTY", encoding="utf-8")
    return root / "project.json"


def _run(root: Path, *args):
    return scan.main(["--root", str(root), *args])


def _errors(manifest):
    return {item["code"] for item in manifest["errors"]}


def test_minimal_project_rows_sources_and_posix_paths(tmp_path, capsys):
    project_file = _write_project(tmp_path / "project")
    root = project_file.parent
    assert _run(root, "--json") == 0
    manifest = json.loads(capsys.readouterr().out)

    assert manifest["errors"] == []
    assert manifest["unknowns"] == [
        {"path": "mapping/area.wkt",
         "reason": "candidate is not referenced by explicit mapping metadata"},
        {"path": "terrain/terrain.tif",
         "reason": "candidate is not referenced by explicit terrain metadata"},
    ]
    assert {key: len(value) for key, value in manifest["sheets"].items()} == {
        "project": 1, "site": 1, "weather": 1, "turbine": 1, "terrain": 1,
        "mapping": 1, "large-park": 0, "element": 1, "synthesis": 1,
        "cfd": 1, "curtailment": 0,
    }
    assert manifest["sheets"]["weather"][0]["tim"] == "weather/M1/M1.tim"
    assert manifest["sheets"]["turbine"][0]["wtg"] == "turbines/WT6250.wtg"
    for sheet, rows in manifest["sheets"].items():
        for row in rows:
            assert set(row) <= set(eb.SHEET_COLUMNS[sheet])

    sources = {(item["sheet"], item["row"], item["field"]): item
               for item in manifest["sources"]}
    expected = {
        sheet: len(manifest["sheets"][sheet])
        for sheet in manifest["sheets"]
    }
    assert len(sources) == sum(expected.values()) + 2  # .tim and .wtg file hashes
    assert sources[("weather", 0, "tim")]["path"] == "weather/M1/M1.tim"
    assert sources[("turbine", 0, "wtg")]["path"] == "turbines/WT6250.wtg"
    assert manifest["root"] == root.resolve().as_posix()
    for item in manifest["sources"]:
        assert item["path"] == Path(item["path"]).as_posix()
        assert Path(item["path"]).is_absolute() is False
        assert Path(item["absolute-path"]).is_absolute()
        assert len(item["sha256"]) == 64
    assert sources[("weather", 0, "tim")]["sha256"] != \
        sources[("turbine", 0, "wtg")]["sha256"]


def test_missing_project_json_exits_2_without_manifest(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    assert _run(root, "--json") == 2
    partial = scan.scan_folder(root)
    assert "MISSING_METADATA" in _errors(partial)
    assert next(item for item in partial["errors"]
                if item["code"] == "MISSING_METADATA")["path"] == "project.json"


def test_missing_weather_height_is_not_inferred(tmp_path):
    data = deepcopy(BASE_PROJECT)
    del data["weather"][0]["height"]
    project_file = _write_project(tmp_path / "project", data)
    assert _run(project_file.parent, "--json") == 2
    manifest = scan.scan_folder(project_file.parent)
    assert "MISSING_METADATA" in _errors(manifest)
    assert not any(item["field"] == "height"
                   for item in manifest["sources"])


def test_unreferenced_wtg_is_unknown_not_silently_dropped(tmp_path):
    project_file = _write_project(tmp_path / "project")
    root = project_file.parent
    (root / "turbines/WT7000.wtg").write_bytes(b"second fixture wtg")
    manifest = scan.scan_folder(root)
    assert manifest["errors"] == []
    assert any(item["path"] == "turbines/WT7000.wtg"
               for item in manifest["unknowns"])
    assert len(manifest["sheets"]["turbine"]) == 1


@pytest.mark.parametrize("location", ["root", "row"])
def test_unknown_project_json_key_errors(tmp_path, location):
    data = deepcopy(BASE_PROJECT)
    if location == "root":
        data["unexpected"] = True
    else:
        data["project"]["unexpected"] = True
    project_file = _write_project(tmp_path / "project", data)
    assert _run(project_file.parent, "--json") == 2
    assert "UNKNOWN_KEY" in _errors(scan.scan_folder(project_file.parent))


def test_allow_partial_outputs_manifest_and_exits_zero(tmp_path, capsys):
    data = deepcopy(BASE_PROJECT)
    del data["weather"][0]["height"]
    project_file = _write_project(tmp_path / "project", data)
    root = project_file.parent
    out = tmp_path / "manifest.json"
    assert _run(root, "--json", "--allow-partial",
                "--out-manifest", str(out)) == 0
    stdout = json.loads(capsys.readouterr().out)
    on_disk = json.loads(out.read_text(encoding="utf-8"))
    assert stdout == on_disk
    assert "MISSING_METADATA" in _errors(on_disk)
    assert on_disk["sheets"]["weather"][0]["name"] == "M1"


def test_strict_does_not_write_a_half_manifest(tmp_path):
    data = deepcopy(BASE_PROJECT)
    del data["weather"][0]["height"]
    project_file = _write_project(tmp_path / "project", data)
    out = tmp_path / "manifest.json"
    assert _run(project_file.parent, "--out-manifest", str(out)) == 2
    assert not out.exists()


def test_elements_csv_and_park_are_explicit_sources(tmp_path, capsys):
    data = deepcopy(BASE_PROJECT)
    del data["overrides"]["element"]
    data["elements"] = "elements.csv"
    data["parks"] = [{
        "analysis": "综合1", "park-name": "PARK1",
        "polygon-geojson": "parks/park.geojson",
    }]
    project_file = _write_project(tmp_path / "project", data)
    root = project_file.parent
    (root / "parks").mkdir()
    (root / "parks/park.geojson").write_text("{}", encoding="utf-8")
    (root / "elements.csv").write_text(
        "kind,label,x,y,z,site\n"
        "mast,M1,38561500,3165100,80,SITE_X\n"
        "result,R1,38561510,3165110,10,SITE_X\n",
        encoding="utf-8")
    data["overrides"]["element"] = []  # unknown result needs an override flag
    (root / "project.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    (root / "elements.csv").write_text(
        "kind,label,x,y,z,site,allow-unverified-result-point\n"
        "mast,M1,38561500,3165100,80,SITE_X,\n"
        "result,R1,38561510,3165110,10,SITE_X,true\n",
        encoding="utf-8")

    assert _run(root, "--json") == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["errors"] == []
    assert len(manifest["sheets"]["element"]) == 2
    assert len(manifest["sheets"]["large-park"]) == 1
    assert any(item["field"] == "polygon-geojson"
               for item in manifest["sources"])
    assert any(item["path"] == "elements.csv" for item in manifest["sources"])


def test_inferred_directory_without_metadata_is_ambiguous(tmp_path):
    data = deepcopy(BASE_PROJECT)
    del data["turbines"]
    project_file = _write_project(tmp_path / "project", data)
    manifest = scan.scan_folder(project_file.parent)
    assert "AMBIGUOUS_METADATA" in _errors(manifest)
    assert manifest["sheets"]["turbine"] == []
    assert any(item["path"] == "turbines/WT6250.wtg"
               for item in manifest["unknowns"])


def test_angle_and_access_level_use_sheet_choices(tmp_path):
    data = deepcopy(BASE_PROJECT)
    data["project"]["access-level"] = "administrator"
    data["overrides"]["synthesis"][0]["matrix-dir-step"] = 361
    project_file = _write_project(tmp_path / "project", data)
    manifest = scan.scan_folder(project_file.parent)
    assert "INVALID_VALUE" in _errors(manifest)
    messages = " ".join(item["message"] for item in manifest["errors"])
    assert "public/group/private" in messages
    assert "(0, 360]" in messages


def test_non_portable_path_and_wrong_extension_are_rejected(tmp_path):
    data = deepcopy(BASE_PROJECT)
    data["weather"][0]["tim"] = "../outside.tim"
    data["turbines"][0]["wtg"] = "turbines/WT6250.txt"
    data["weather"][0]["ti"] = "weather/M1/missing_TI.txt"
    project_file = _write_project(tmp_path / "project", data)
    root = project_file.parent
    (root / "turbines/WT6250.txt").write_bytes(b"wrong extension")
    manifest = scan.scan_folder(root)
    assert {"INVALID_PATH", "MISSING_PATH", "INVALID_EXTENSION"} <= _errors(manifest)


def test_output_manifest_cannot_overwrite_project_json(tmp_path):
    project_file = _write_project(tmp_path / "project")
    assert _run(project_file.parent, "--out-manifest", str(project_file)) == 2
    assert json.loads(project_file.read_text(encoding="utf-8")) == BASE_PROJECT


def test_empty_override_array_does_not_declare_authority(tmp_path):
    data = deepcopy(BASE_PROJECT)
    data.pop("weather")
    data["overrides"]["weather"] = []
    project_file = _write_project(tmp_path / "project", data)
    assert _run(project_file.parent, "--json") == 2
    manifest = scan.scan_folder(project_file.parent)
    assert "AMBIGUOUS_METADATA" in _errors(manifest)
    assert manifest["sheets"]["weather"] == []


def test_empty_terrain_tifs_does_not_declare_authority(tmp_path):
    data = deepcopy(BASE_PROJECT)
    data["terrain"] = {"tifs": []}
    project_file = _write_project(tmp_path / "project", data)
    assert _run(project_file.parent, "--json") == 2
    manifest = scan.scan_folder(project_file.parent)
    assert "AMBIGUOUS_METADATA" in _errors(manifest)


def test_out_manifest_refuses_existing_file_inside_root(tmp_path):
    project_file = _write_project(tmp_path / "project")
    readme = project_file.parent / "README.md"
    readme.write_text("keep me\n", encoding="utf-8")
    assert _run(project_file.parent, "--out-manifest", str(readme)) == 2
    assert readme.read_text(encoding="utf-8") == "keep me\n"


def test_out_manifest_force_overwrites_existing_file_inside_root(tmp_path):
    project_file = _write_project(tmp_path / "project")
    readme = project_file.parent / "README.md"
    readme.write_text("replace me\n", encoding="utf-8")
    assert _run(project_file.parent, "--out-manifest", str(readme), "--force") == 0
    assert "sheets" in json.loads(readme.read_text(encoding="utf-8"))


def test_empty_csv_header_is_rejected(tmp_path):
    project_file = _write_project(tmp_path / "project")
    (project_file.parent / "elements.csv").write_text(
        "kind,label,,x,y,z\nmast,M1,IGNORED,1,2,3\n", encoding="utf-8")
    manifest = scan.scan_folder(project_file.parent)
    assert "INVALID_METADATA" in _errors(manifest)


def test_cli_writes_manifest_outside_project_root(tmp_path):
    project_file = _write_project(tmp_path / "project")
    out = tmp_path / "nested/manifest.json"
    assert _run(project_file.parent, "--out-manifest", str(out)) == 0
    assert set(json.loads(out.read_text(encoding="utf-8"))) == {
        "root", "sheets", "sources", "errors", "unknowns"}


def test_explicit_tif_is_hashed_and_optional_wkt_is_a_source(tmp_path):
    data = deepcopy(BASE_PROJECT)
    data["terrain"] = {"site": "SITE_X", "tif": "terrain/terrain.tif"}
    data["site"]["wkt-file"] = "mapping/area.wkt"
    project_file = _write_project(tmp_path / "project", data)
    manifest = scan.scan_folder(project_file.parent)
    assert manifest["errors"] == []
    fields = {(item["sheet"], item["field"]): item
              for item in manifest["sources"]}
    assert ("terrain", "tif") in fields
    assert ("site", "wkt-file") in fields
    assert manifest["unknowns"] == []


def test_duplicate_json_key_is_not_silently_overwritten(tmp_path):
    project_file = _write_project(tmp_path / "project")
    text = project_file.read_text(encoding="utf-8")
    project_file.write_text(text.rstrip()[:-1] + ', "project": {}}\n',
                            encoding="utf-8")
    manifest = scan.scan_folder(project_file.parent)
    assert "INVALID_JSON" in _errors(manifest)
    assert manifest["sheets"]["project"] == []


def test_golden_power_and_thrust_accept_any_extension(tmp_path):
    """写者按字节比对金样（Compare-Golden/ReadAllBytes），不限扩展名。

    扫描器只校验文件存在，不把 .bin/.dat 当硬约束——否则会拒掉写者本可读的金样。
    """
    data = deepcopy(BASE_PROJECT)
    data["turbines"][0]["golden-power"] = "turbines/sample_power.bin"
    data["turbines"][0]["golden-thrust"] = "turbines/sample_thrust.dat"
    project_file = _write_project(tmp_path / "project", data)
    root = project_file.parent
    (root / "turbines/sample_power.bin").write_bytes(b"blob power data")
    (root / "turbines/sample_thrust.dat").write_bytes(b"blob thrust data")
    manifest = scan.scan_folder(root)
    assert manifest["errors"] == []
    assert manifest["sheets"]["turbine"][0]["golden-power"] == "turbines/sample_power.bin"
    assert manifest["sheets"]["turbine"][0]["golden-thrust"] == "turbines/sample_thrust.dat"

    # 任意扩展名（.golden / .txt）也不报 INVALID_EXTENSION：写者逐字节比对。
    data["turbines"][0]["golden-power"] = "turbines/sample_power.golden"
    data["turbines"][0]["golden-thrust"] = "turbines/sample_thrust.txt"
    project_file_any = _write_project(tmp_path / "project_any", data)
    root_any = project_file_any.parent
    (root_any / "turbines/sample_power.golden").write_bytes(b"blob power data")
    (root_any / "turbines/sample_thrust.txt").write_bytes(b"blob thrust data")
    manifest_any = scan.scan_folder(root_any)
    assert manifest_any["errors"] == []
    assert manifest_any["sheets"]["turbine"][0]["golden-power"] == \
        "turbines/sample_power.golden"


def test_json_key_normalization_and_collision(tmp_path):
    # Normalized JSON key (access_level -> access-level, mount_stream -> mount-stream)
    data = deepcopy(BASE_PROJECT)
    del data["project"]["access-level"]
    data["project"]["access_level"] = "private"
    del data["terrain"]["mount-stream"]
    data["terrain"]["mount_stream"] = "NASADEM30m"
    project_file = _write_project(tmp_path / "project", data)
    manifest = scan.scan_folder(project_file.parent)
    assert manifest["errors"] == []
    assert manifest["sheets"]["project"][0]["access-level"] == "private"
    assert manifest["sheets"]["terrain"][0]["mount-stream"] == "NASADEM30m"

    # Collision: access_level and access-level simultaneously -> AMBIGUOUS_METADATA
    data["project"]["access-level"] = "public"
    project_file_collision = _write_project(tmp_path / "project_collision", data)
    manifest_collision = scan.scan_folder(project_file_collision.parent)
    assert "AMBIGUOUS_METADATA" in _errors(manifest_collision)
    assert any("duplicate keys after normalization" in err["message"]
               for err in manifest_collision["errors"])


def test_duplicate_row_names_or_labels_rejected(tmp_path):
    # Duplicate turbine.name
    data = deepcopy(BASE_PROJECT)
    data["turbines"].append({
        "wtg": "turbines/WT6250_v2.wtg",
        "name": "WT6250",  # same name as turbines[0]
        "version-name": "Cp0.430",
    })
    project_file = _write_project(tmp_path / "project_dup_turbine", data)
    root = project_file.parent
    (root / "turbines/WT6250_v2.wtg").write_bytes(b"another wtg")
    manifest = scan.scan_folder(root)
    assert "AMBIGUOUS_METADATA" in _errors(manifest)
    assert any("duplicate turbine name 'WT6250'" in err["message"]
               for err in manifest["errors"])

    # Duplicate element.label in elements.csv
    project_file = _write_project(tmp_path / "project_dup_element")
    root_elem = project_file.parent
    (root_elem / "elements.csv").write_text(
        "kind,label,x,y,z\n"
        "mast,M1,38561500,3165100,80\n"
        "mast,M1,38561600,3165200,80\n",
        encoding="utf-8"
    )
    manifest_elem = scan.scan_folder(root_elem)
    assert "AMBIGUOUS_METADATA" in _errors(manifest_elem)
    assert any("duplicate element label 'M1'" in err["message"]
               for err in manifest_elem["errors"])


def test_schema_note_constraints_mount_stream_and_synthesis(tmp_path):
    # 单站点项目：terrain.mount-stream 可省略 site（写者 default_site 兜底）
    data = deepcopy(BASE_PROJECT)
    del data["terrain"]["site"]
    project_file = _write_project(tmp_path / "project_default_site", data)
    manifest = scan.scan_folder(project_file.parent)
    assert manifest["errors"] == []

    # 没有声明任何站点时，mount-stream 缺 site 仍然 fail-closed
    data_no_site = deepcopy(BASE_PROJECT)
    del data_no_site["terrain"]["site"]
    del data_no_site["site"]
    project_file_no_site = _write_project(tmp_path / "project_no_site", data_no_site)
    manifest_no_site = scan.scan_folder(project_file_no_site.parent)
    assert "MISSING_METADATA" in _errors(manifest_no_site)
    assert any("mount-stream requires site" in err["message"]
               for err in manifest_no_site["errors"])

    # synthesis with seed=false and no clone-from
    data_synth = deepcopy(BASE_PROJECT)
    data_synth["overrides"]["synthesis"] = [{
        "site": "SITE_X", "name": "综合_clone", "seed": False,
        # missing clone-from
    }]
    project_file_synth = _write_project(tmp_path / "project_no_clone", data_synth)
    manifest_synth = scan.scan_folder(project_file_synth.parent)
    assert "MISSING_METADATA" in _errors(manifest_synth)
    assert any("requires clone-from" in err["message"]
               for err in manifest_synth["errors"])

    # synthesis with seed=false and clone-from provided succeeds
    data_synth["overrides"]["synthesis"][0]["clone-from"] = "综合1"
    project_file_ok = _write_project(tmp_path / "project_synth_ok", data_synth)
    manifest_ok = scan.scan_folder(project_file_ok.parent)
    assert manifest_ok["errors"] == []
    assert manifest_ok["sheets"]["synthesis"][0]["clone-from"] == "综合1"


def test_unrecognized_directory_file_extension_enters_unknowns_without_error(tmp_path):
    project_file = _write_project(tmp_path / "project")
    root = project_file.parent
    (root / "turbines/readme.md").write_text("# Turbines README\n", encoding="utf-8")
    (root / "weather/notes.dat").write_bytes(b"some notes")
    manifest = scan.scan_folder(root)
    assert manifest["errors"] == []
    unknown_paths = {item["path"]: item["reason"] for item in manifest["unknowns"]}
    assert "turbines/readme.md" in unknown_paths
    assert "weather/notes.dat" in unknown_paths
    assert unknown_paths["turbines/readme.md"] == "目录文件扩展名不在已知类型内"
    assert unknown_paths["weather/notes.dat"] == "目录文件扩展名不在已知类型内"
    assert _run(root, "--json") == 0


def test_default_elements_csv_outside_root_rejected(tmp_path, monkeypatch):
    project_file = _write_project(tmp_path / "project")
    root = project_file.parent
    outside_file = tmp_path / "outside_elements.csv"
    outside_file.write_text("kind,label,x,y,z\nmast,M1,1,2,3\n", encoding="utf-8")

    default_elem = root / "elements.csv"
    default_elem.write_text("dummy\n", encoding="utf-8")

    orig_resolve = Path.resolve
    def fake_resolve(self, *args, **kwargs):
        if self == default_elem:
            return outside_file.resolve()
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    manifest = scan.scan_folder(root)
    assert "INVALID_PATH" in _errors(manifest)
    assert any("resolves outside project root" in err["message"]
               for err in manifest["errors"])


def test_boolean_and_enum_coercion_align_with_excel(tmp_path):
    data = deepcopy(BASE_PROJECT)
    # Boolean accepting Chinese '是' from mup_excel_build.BOOL_TRUE
    data["weather"][0]["require-freq"] = "是"
    # Enum accepting JSON boolean true -> 'true'
    data["overrides"]["cfd"][0]["auto-cvg"] = True
    project_file = _write_project(tmp_path / "project", data)
    manifest = scan.scan_folder(project_file.parent)
    assert manifest["errors"] == []
    assert manifest["sheets"]["weather"][0]["require-freq"] is True
    assert manifest["sheets"]["cfd"][0]["auto-cvg"] == "true"

    # Negative: invalid enum value
    data["overrides"]["cfd"][0]["auto-cvg"] = "invalid_enum_val"
    project_file_bad = _write_project(tmp_path / "project_bad_enum", data)
    manifest_bad = scan.scan_folder(project_file_bad.parent)
    assert "INVALID_VALUE" in _errors(manifest_bad)


def test_pcm_requires_ground_elevation_like_excel_path(tmp_path):
    """pcm=true 的 ground-elevation 判据与 Excel 路径共用 element_pcm_gap。

    以前这里是 `"ground-elevation" not in row`（键缺席），而 Excel 路径是
    `row.get(...) is None`（值缺席）；同一规则两种写法，空值行在两条路径上
    判得不一样。现在两处都问 mup_excel_build.element_pcm_gap。
    """
    data = deepcopy(BASE_PROJECT)
    data["overrides"]["element"] = [
        {"kind": "mast", "label": "M1", "x": 38561500, "y": 3165100, "z": 80,
         "pcm": True, "ground-elevation": 101},
    ]
    project_file = _write_project(tmp_path / "project_ok", data)
    assert scan.scan_folder(project_file.parent)["errors"] == []

    data["overrides"]["element"][0]["ground-elevation"] = None
    project_file_bad = _write_project(tmp_path / "project_missing", data)
    manifest_bad = scan.scan_folder(project_file_bad.parent)
    assert "MISSING_METADATA" in _errors(manifest_bad)
    assert any("pcm=true requires ground-elevation" in item["message"]
               for item in manifest_bad["errors"])


def test_element_pcm_gap_is_the_single_rule():
    """三条分支：未声明 pcm / result / mast-turbine 缺地面高程。"""
    assert eb.element_pcm_gap({"kind": "mast"}) is None
    assert eb.element_pcm_gap({"kind": "result", "pcm": True}) == "result"
    assert eb.element_pcm_gap({"kind": "mast", "pcm": True}) == "missing-ground-elevation"
    assert eb.element_pcm_gap({"kind": "mast", "pcm": True, "ground-elevation": None}) \
        == "missing-ground-elevation"
    assert eb.element_pcm_gap({"kind": "mast", "pcm": True, "ground-elevation": 101.0}) is None
    assert eb.element_pcm_gap({"kind": "turbine", "pcm": True, "ground-elevation": 0.0}) is None


def test_output_and_override_sheets_relative_order_matches_schema():
    """OUTPUT_SHEETS 与 OVERRIDE_SHEETS 每个成员都在 SHEET_COLUMNS 中，且相对顺序一致。"""
    schema_keys = list(eb.SHEET_COLUMNS.keys())
    for sheet_tuple, name in [
        (scan.OUTPUT_SHEETS, "OUTPUT_SHEETS"),
        (scan.OVERRIDE_SHEETS, "OVERRIDE_SHEETS"),
    ]:
        # 每个成员都在 SHEET_COLUMNS 中
        for sheet in sheet_tuple:
            assert sheet in eb.SHEET_COLUMNS, f"{sheet} in {name} is not in SHEET_COLUMNS"
        # 相对顺序与 SHEET_COLUMNS 一致
        indices = [schema_keys.index(s) for s in sheet_tuple]
        assert indices == sorted(indices), (
            f"{name} relative order does not match SHEET_COLUMNS: "
            f"{sheet_tuple} vs {[schema_keys[i] for i in sorted(indices)]}"
        )
