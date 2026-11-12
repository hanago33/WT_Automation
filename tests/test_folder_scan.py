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
    "terrain": {"mount-stream": "NASADEM30m"},
    "weather": [{
        "name": "M1", "height": 80, "lat": 39.9, "lon": 116.4, "elev": 50,
        "tim": "weather/M1/M1.tim",
    }],
    "turbines": [{
        "wtg": "turbines/WT6250.wtg", "name": "WT6250",
        "version-name": "Cp0.429",
    }],
    "mapping": {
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
