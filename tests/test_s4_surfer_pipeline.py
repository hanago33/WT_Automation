# encoding: utf-8
"""综合4（Mapping）后台产物流水线与 Launcher 摘要/看守单测。"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import openpyxl
import pytest
from PySide6.QtGui import QImage

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_excel_build as eb  # noqa: E402
import mup_offline_export as offline  # noqa: E402
import mup_s4_surfer_pipeline as s4  # noqa: E402
import mup_surfer_export as surfer  # noqa: E402
import wt_theme  # noqa: E402
import WT_Launcher  # noqa: E402

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root


# --------------------------------------------------------------------------
# 最小合成 WRM v3 构造器（本文件独立持有，不跨测试模块 import 私有函数）
# --------------------------------------------------------------------------


def _make_synthetic_wrm_v3(path: Path, *, height: float = 185.0) -> Path:
    xs = [500000.0, 500100.0, 500000.0, 500100.0]
    ys = [4000000.0, 4000000.0, 4000100.0, 4000100.0]
    zs = [100.0, 102.0, 101.0, 105.0]
    vmoy = [6.1, 6.4, 6.2, 6.8]
    tmoy = [0.11, 0.12, 0.11, 0.13]
    npts = len(xs)
    blocks_spec = [
        (2, -1.0, -1, -1.0, 1, "<d", xs),
        (3, -1.0, -1, -1.0, 1, "<d", ys),
        (4, -1.0, -1, -1.0, 1, "<d", zs),
        (49, -1.0, -1, -1.0, 0, "<f", [height] * npts),
        (44, -1.0, -1, -1.0, 0, "<f", vmoy),
        (52, -1.0, -1, -1.0, 0, "<f", tmoy),
    ]
    nb_blk = len(blocks_spec)
    data_start = surfer.WRM_HEADER_BYTES + nb_blk * surfer.WRM_BLOCK_BYTES

    header = bytearray(surfer.WRM_HEADER_BYTES)
    struct.pack_into("<HHBB", header, 0, 1001, 3, 1, 1)
    struct.pack_into("<HHIH", header, 36, 16, 60, npts, nb_blk)

    blk_table = bytearray()
    payload = bytearray()
    for dm, bh, bdir, bws, dt, fmt, vals in blocks_spec:
        off = data_start + len(payload)
        blk = struct.pack("<HfhfdIqBBH", dm, bh, bdir, bws, 0.0, 0, off, dt, 0, 30)
        blk = blk.ljust(surfer.WRM_BLOCK_BYTES, b"\x00")
        blk_table += blk
        for v in vals:
            payload += struct.pack(fmt, v)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header) + bytes(blk_table) + bytes(payload))
    return path


# --------------------------------------------------------------------------
# 1. mup_s4_surfer_pipeline.run_pipeline 与 main
# --------------------------------------------------------------------------


def test_run_pipeline_with_synthetic_wrm_path_done(tmp_path: Path):
    wrm_file = _make_synthetic_wrm_v3(tmp_path / "case_synthesis_4.wrm")
    out_dir = tmp_path / "deliver"
    receipt_path = tmp_path / "meta" / "receipt.json"
    log_path = tmp_path / "meta" / "pipeline.log"

    receipt = s4.run_pipeline(
        wrm_path=str(wrm_file),
        output_dir=str(out_dir),
        project_dir=str(tmp_path),
        name="清苑测试",
        synthesis=4,
        synthesis_id="wra-s4-id",
        cloudmap_field="Vmoy",
        receipt=str(receipt_path),
        log=str(log_path),
    )

    assert receipt["schema"] == s4.RECEIPT_SCHEMA
    assert receipt["ok"] is True
    assert receipt["status"] == "done"
    assert receipt["stage"] == "done"
    assert receipt["synthesis"] == 4
    assert receipt["synthesisId"] == "wra-s4-id"
    assert receipt["name"] == "清苑测试"
    assert receipt["error"] == ""

    dat_p = Path(receipt["dat"])
    png_p = Path(receipt["png"])
    assert dat_p.is_file()
    assert png_p.is_file()
    assert dat_p.parent == out_dir
    assert png_p.parent == out_dir
    assert png_p.name == f"{dat_p.stem}_Vmoy.png"
    assert receipt["datBytes"] == dat_p.stat().st_size > 0
    assert receipt["pngBytes"] == png_p.stat().st_size > 0
    assert receipt["pngWidth"] == 2800
    assert receipt["pngHeight"] == 2160
    assert receipt["pngDpi"] == 300

    img = QImage(str(png_p))
    assert not img.isNull()
    assert img.width() == 2800 and img.height() == 2160

    disk_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert disk_receipt["status"] == "done"
    assert disk_receipt["pngWidth"] == 2800
    assert disk_receipt["pngHeight"] == 2160
    assert disk_receipt["pngDpi"] == 300

    log_text = log_path.read_text(encoding="utf-8")
    assert "exporting" in log_text
    assert "rendering" in log_text
    assert "2800x2160" in log_text
    assert "300 DPI" in log_text


def test_run_pipeline_missing_wrm_path_returns_failed_and_exit_1(tmp_path: Path):
    missing_wrm = tmp_path / "missing_4.wrm"
    out_dir = tmp_path / "deliver"
    receipt_path = tmp_path / "meta" / "receipt.json"
    log_path = tmp_path / "meta" / "pipeline.log"

    exit_code = s4.main([
        "--wrm-path", str(missing_wrm),
        "--output-dir", str(out_dir),
        "--name", "清苑测试",
        "--receipt", str(receipt_path),
        "--log", str(log_path),
    ])

    assert exit_code == 1
    disk_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert disk_receipt["ok"] is False
    assert disk_receipt["status"] == "failed"
    assert disk_receipt["error"]
    assert "missing_4.wrm" in disk_receipt["error"]


# --------------------------------------------------------------------------
# 2. mup_offline_export.discover_wrm_for_case 公开包装
# --------------------------------------------------------------------------


def test_discover_wrm_for_case_public_wrapper(tmp_path: Path):
    vault_root = tmp_path / "vault"
    case_guid = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
    wrm_target = vault_root / "SYNTHESIS_FILES" / f"{case_guid}_synthesis_4.wrm"
    _make_synthetic_wrm_v3(wrm_target)

    found = offline.discover_wrm_for_case(
        case=case_guid,
        synthesis=4,
        vault=vault_root,
    )
    assert found == wrm_target


# --------------------------------------------------------------------------
# 3. mup_s4_surfer_pipeline.spawn
# --------------------------------------------------------------------------


def test_spawn_builds_expected_argv_flags_and_record(tmp_path: Path, monkeypatch):
    captured = {}

    class _FakeProc:
        pid = 98765

    def _fake_popen(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = dict(kwargs)
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    receipt_path = tmp_path / "s4" / "receipt.json"
    log_path = tmp_path / "s4" / "s4.log"
    out_dir = tmp_path / "04-WT输出"

    rec = s4.spawn(
        db="MUPLocalDb_x_verify",
        case="ea368c7f-9810-487d-be4c-bbcc9339c83e",
        synthesis=4,
        synthesis_id="wra-id-4",
        name="样例站",
        output_dir=str(out_dir),
        project_dir=str(tmp_path),
        receipt=str(receipt_path),
        log=str(log_path),
    )

    argv = captured["cmd"]
    assert any("mup_s4_surfer_pipeline.py" in part for part in argv)
    assert "--db" in argv and "MUPLocalDb_x_verify" in argv
    assert "--receipt" in argv and str(receipt_path) in argv
    assert "--log" in argv and str(log_path) in argv
    assert "--output-dir" in argv and str(out_dir) in argv
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    if os.name == "nt":
        expected_flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
        assert (captured["kwargs"]["creationflags"] & expected_flags) == expected_flags

    assert rec["pid"] == 98765
    assert rec["log"] == str(log_path)
    assert rec["receipt"] == str(receipt_path)
    assert rec["outputDir"] == str(out_dir)
    assert rec["synthesis"] == 4
    assert rec["synthesisId"] == "wra-id-4"
    assert rec["name"] == "样例站"
    assert rec["startedAt"]


# --------------------------------------------------------------------------
# 4. mup_excel_build.run_chain 集成
# --------------------------------------------------------------------------


def _chain_headers():
    return {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}


def _write_chain_book(tmp_path: Path, sheets: dict) -> Path:
    headers = _chain_headers()
    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, rows in sheets.items():
        ws = book.create_sheet(title=sheet)
        ws.append(headers[sheet])
        for row in rows:
            ws.append(row)
    book_path = tmp_path / "chain.xlsx"
    book.save(book_path)
    return book_path


def _synthesis_row_values(**kw):
    headers = _chain_headers()["synthesis"]
    row = [None] * len(headers)
    values = {"case": "WT", "clone-from": "综合5"}
    values.update(kw)
    for key, val in values.items():
        row[headers.index(key.replace("_", "-"))] = val
    return row


def _fake_iface_runner(plans):
    plan_cursor = {}

    def _run(script, command, work_dir):
        sheet = next(
            (name for name, base in eb.INTERFACE_SCRIPTS.items()
             if base == os.path.basename(script)),
            "",
        )
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "rollback.sql").write_text(
            "SET NOCOUNT ON;\n", encoding="utf-8")
        data = {}
        plan = plans.get(sheet)
        if isinstance(plan, list):
            idx = plan_cursor.get(sheet, 0)
            plan = plan[idx] if idx < len(plan) else None
            plan_cursor[sheet] = idx + 1
        if plan is not None:
            data["plan"] = plan
        return {
            "exit_code": 0, "ok": True, "message": "ok",
            "code": "ok", "issues": [], "data": data,
        }

    return _run


def _fake_send_runner(sent_subjects):
    def _runner(**kwargs):
        return {
            "ok": True, "exitCode": 0, "reason": "success",
            "dispatched": bool(sent_subjects), "sent": list(sent_subjects),
            "skipped": [], "events": [],
        }

    return _runner


def _fake_wait_ok(**kwargs):
    return {
        "ok": True, "status": "completed", "reason": "全部完成",
        "counts": {"done": 1},
    }


def _three_plans(case_id: str):
    return {"synthesis": [
        {
            "case_id": case_id,
            "computation_object_id": "11111111-aaaa-bbbb-cccc-111111111111",
            "analysis_id": "analysis-1",
            "synthesis_number": 1,
            "name": "综合-m1",
        },
        {
            "case_id": case_id,
            "computation_object_id": "22222222-aaaa-bbbb-cccc-222222222222",
            "analysis_id": "analysis-2",
            "synthesis_number": 2,
            "name": "综合-m4",
        },
        {
            "case_id": case_id,
            "computation_object_id": "44444444-aaaa-bbbb-cccc-444444444444",
            "analysis_id": "analysis-4",
            "synthesis_number": 4,
            "name": "综合-Mapping",
        },
    ]}


def test_run_chain_dry_run_does_not_spawn_s4_pipeline(tmp_path: Path, monkeypatch):
    case_id = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
    book_path = _write_chain_book(tmp_path, {
        "site": [["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]],
        "synthesis": [
            _synthesis_row_values(name="综合-m1"),
            _synthesis_row_values(name="综合-m4"),
            _synthesis_row_values(name="综合-Mapping"),
        ],
    })
    spawned = []
    monkeypatch.setattr(s4, "spawn", lambda **kw: spawned.append(kw))

    report = eb.run_chain(
        book_path, "MUPLocalDb_x_verify", apply=False,
        out_dir=tmp_path / "chain_out",
        query_rows=lambda _db, _sql: [["1"]],
        runner=_fake_iface_runner(_three_plans(case_id)),
        sql_runner=lambda _db, _sql: {"ok": True, "exit_code": 0, "message": ""},
        send_synthesis=True, send_login="tester",
        send_runner=_fake_send_runner(["11111111-aaaa-bbbb-cccc-111111111111"]),
        wait_runner=_fake_wait_ok,
        s4_surfer=True,
        s4_output_dir=str(tmp_path / "04-WT输出"),
        s4_project_dir=str(tmp_path),
    )

    assert report["ok"] is True
    assert spawned == []
    assert report["compute"]["s4Surfer"] == {}


def test_run_chain_apply_ok_spawns_s4_pipeline_once(tmp_path: Path, monkeypatch):
    case_id = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
    book_path = _write_chain_book(tmp_path, {
        "site": [["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]],
        "synthesis": [
            _synthesis_row_values(name="综合-m1"),
            _synthesis_row_values(name="综合-m4"),
            _synthesis_row_values(name="综合-Mapping"),
        ],
    })
    spawned = []

    def _fake_spawn(**kw):
        spawned.append(kw)
        return {
            "pid": 5678,
            "log": kw["log"],
            "receipt": kw["receipt"],
            "outputDir": kw["output_dir"],
            "synthesis": kw["synthesis"],
            "synthesisId": kw["synthesis_id"],
            "name": kw["name"],
            "startedAt": "2026-12-11T00:00:00Z",
        }

    monkeypatch.setattr(s4, "spawn", _fake_spawn)
    deliver_dir = tmp_path / "04-WT输出"
    proj_dir = tmp_path / "proj"

    report = eb.run_chain(
        book_path, "MUPLocalDb_x_verify", apply=True,
        out_dir=tmp_path / "chain_out",
        query_rows=lambda _db, _sql: [["1"]],
        runner=_fake_iface_runner(_three_plans(case_id)),
        sql_runner=lambda _db, _sql: {"ok": True, "exit_code": 0, "message": ""},
        send_synthesis=True, send_login="tester",
        send_runner=_fake_send_runner([
            "11111111-aaaa-bbbb-cccc-111111111111",
            "22222222-aaaa-bbbb-cccc-222222222222",
            "44444444-aaaa-bbbb-cccc-444444444444",
        ]),
        wait_runner=_fake_wait_ok,
        s4_surfer=True,
        s4_output_dir=str(deliver_dir),
        s4_project_dir=str(proj_dir),
    )

    assert report["ok"] is True, report.get("stopped")
    assert len(spawned) == 1
    call = spawned[0]
    assert call["output_dir"] == str(deliver_dir)
    assert call["project_dir"] == str(proj_dir)
    assert call["name"] == "样例站"
    assert call["synthesis"] == 4
    assert call["synthesis_id"] == "analysis-4"

    s4_rec = report["compute"]["s4Surfer"]
    assert s4_rec["pid"] == 5678
    assert s4_rec["outputDir"] == str(deliver_dir)
    # 真实文件名带高度（读 .wrm 才知道），启动记录不猜名字。
    assert "datName" not in s4_rec
    assert "pngName" not in s4_rec


def test_run_chain_spawn_oserror_keeps_chain_ok_with_warning(tmp_path: Path, monkeypatch):
    case_id = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
    book_path = _write_chain_book(tmp_path, {
        "site": [["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]],
        "synthesis": [
            _synthesis_row_values(name="综合-m1"),
            _synthesis_row_values(name="综合-m4"),
            _synthesis_row_values(name="综合-Mapping"),
        ],
    })

    def _fail_spawn(**_kw):
        raise OSError("spawn blocked")

    monkeypatch.setattr(s4, "spawn", _fail_spawn)

    report = eb.run_chain(
        book_path, "MUPLocalDb_x_verify", apply=True,
        out_dir=tmp_path / "chain_out",
        query_rows=lambda _db, _sql: [["1"]],
        runner=_fake_iface_runner(_three_plans(case_id)),
        sql_runner=lambda _db, _sql: {"ok": True, "exit_code": 0, "message": ""},
        send_synthesis=True, send_login="tester",
        send_runner=_fake_send_runner([
            "11111111-aaaa-bbbb-cccc-111111111111",
            "22222222-aaaa-bbbb-cccc-222222222222",
            "44444444-aaaa-bbbb-cccc-444444444444",
        ]),
        wait_runner=_fake_wait_ok,
        s4_surfer=True,
        s4_output_dir=str(tmp_path / "04-WT输出"),
        s4_project_dir=str(tmp_path),
    )

    assert report["ok"] is True
    assert report["compute"]["s4Surfer"] == {}
    joined = "\n".join(report["warnings"])
    assert "不影响本链结果" in joined
    assert "未能启动" in joined


# --------------------------------------------------------------------------
# 5. WT_Launcher 摘要行与看守轮询
# --------------------------------------------------------------------------


def _make_launcher_harness():
    _tk, root = shared_tk_root()
    app = object.__new__(WT_Launcher.LauncherApp)
    app.root = root
    app.theme = wt_theme.get_palette()
    app.project_work_dir = r"D:\项目\DEMO"
    app.wizard_db_var = tk.StringVar(master=root, value="MUPLocalDb_demo_verify")
    app.wizard_site_var = tk.StringVar(master=root, value="DEMO")
    app.wizard_result_var = tk.StringVar(master=root, value="初始结果")
    app._append_log = MagicMock()
    app._wizard_set_status = MagicMock()
    app._datalayer_dlg = MagicMock()
    return app, root


def test_launcher_plain_summary_includes_s4_surfer_lines():
    app, _root = _make_launcher_harness()
    report = {
        "mode": "apply",
        "steps": [
            {"sheet": "site", "status": "ok", "rows": 1},
            {"sheet": "synthesis", "status": "ok", "rows": 4},
        ],
        "warnings": [],
        "compute": {
            "s4Surfer": {
                "pid": 4321,
                "outputDir": r"D:\项目\DEMO\04-WT输出",
                # 实际文件名要读 .wrm 才知道（含高度令牌），启动时不猜名字。
                "datName": "",
                "pngName": "",
                "receipt": r"D:\项目\DEMO\receipt.json",
            }
        },
    }
    text = app._wizard_plain_summary(0, report)
    assert "综合4 云图" in text
    assert "pid 4321" in text
    assert "🌤️ 云图查看/编辑" in text
    assert "Surfer .dat" in text
    assert "云图 .png" in text

    failed_report = {
        "mode": "apply",
        "steps": [
            {"sheet": "site", "status": "ok", "rows": 1},
            {"sheet": "synthesis", "status": "ok", "rows": 4},
        ],
        "warnings": ["[综合4 云图] 后台导出未能启动：boom（不影响本链结果）"],
        "compute": {"s4Surfer": {}},
    }
    failed_text = app._wizard_plain_summary(0, failed_report)
    assert "综合4 云图" in failed_text
    assert "未能启动" in failed_text
    assert "🌤️ 云图查看/编辑" in failed_text


def test_launcher_watcher_transitions_waiting_to_done(tmp_path: Path):
    app, root = _make_launcher_harness()
    receipt_file = tmp_path / "receipt.json"
    receipt_file.write_text(json.dumps({"status": "waiting"}), encoding="utf-8")
    out_dir = tmp_path / "04-WT输出"
    dat_file = out_dir / "DEMO_map_S4_surfer_Mapping(1)_H185.dat"
    png_file = out_dir / "DEMO_map_S4_surfer_Mapping(1)_H185_Vmoy.png"

    report = {
        "compute": {
            "s4Surfer": {
                "pid": 999999,
                "receipt": str(receipt_file),
                "log": str(tmp_path / "s4.log"),
                "outputDir": str(out_dir),
                "datName": "DEMO_map_S4_surfer_Mapping(1)_H0.dat",
                "pngName": "DEMO_map_S4_surfer_Mapping(1)_H0_Vmoy.png",
                "waitTimeoutMin": 240.0,
            }
        }
    }

    call_count = {"n": 0}

    def _immediate_after(_ms, cb):
        call_count["n"] += 1
        if call_count["n"] == 2:
            receipt_file.write_text(
                json.dumps({
                    "status": "done",
                    "dat": str(dat_file),
                    "png": str(png_file),
                }),
                encoding="utf-8",
            )
        cb()
        return f"after_{call_count['n']}"

    with patch.object(root, "after", side_effect=_immediate_after), \
         patch.object(root, "after_cancel"):
        app._wizard_watch_s4_pipeline(report)

    assert call_count["n"] == 2
    assert app._wizard_s4_watch_after_id is None
    app._append_log.assert_called_once()
    log_msg = app._append_log.call_args[0][0]
    assert "[OK] 综合4 云图已生成" in log_msg
    assert dat_file.name in log_msg
    assert png_file.name in log_msg
    app._wizard_set_status.assert_called_once_with("综合4 云图已生成（可打开查看器）", "success")
    assert "综合4 云图已生成" in app.wizard_result_var.get()
    app._datalayer_dlg.assert_not_called()


def test_launcher_watcher_transitions_waiting_to_failed_without_modal(tmp_path: Path):
    app, root = _make_launcher_harness()
    receipt_file = tmp_path / "receipt.json"
    receipt_file.write_text(json.dumps({"status": "waiting"}), encoding="utf-8")

    report = {
        "compute": {
            "s4Surfer": {
                "pid": 999999,
                "receipt": str(receipt_file),
                "log": str(tmp_path / "s4.log"),
                "outputDir": str(tmp_path / "04-WT输出"),
                "waitTimeoutMin": 240.0,
            }
        }
    }

    call_count = {"n": 0}

    def _immediate_after(_ms, cb):
        call_count["n"] += 1
        if call_count["n"] == 2:
            receipt_file.write_text(
                json.dumps({
                    "status": "failed",
                    "error": "综合4 计算失败: ErrorCode=500",
                }),
                encoding="utf-8",
            )
        cb()
        return f"after_{call_count['n']}"

    with patch.object(root, "after", side_effect=_immediate_after), \
         patch.object(root, "after_cancel"):
        app._wizard_watch_s4_pipeline(report)

    assert call_count["n"] == 2
    assert app._wizard_s4_watch_after_id is None
    app._append_log.assert_called_once()
    log_msg = app._append_log.call_args[0][0]
    assert "[WARN] 综合4 云图生成失败" in log_msg
    assert "ErrorCode=500" in log_msg
    app._wizard_set_status.assert_called_once()
    assert app._wizard_set_status.call_args[0][1] == "warning"
    app._datalayer_dlg.assert_not_called()


def test_run_pipeline_render_failure_keeps_dat_and_marks_rendering_stage(tmp_path: Path, monkeypatch):
    wrm_file = _make_synthetic_wrm_v3(tmp_path / "case_synthesis_4.wrm")
    out_dir = tmp_path / "deliver"
    receipt_path = tmp_path / "meta" / "receipt.json"
    log_path = tmp_path / "meta" / "pipeline.log"

    import mup_cloudmap_render as cloudmap
    monkeypatch.setattr(
        cloudmap, "render_cloudmap_png",
        MagicMock(side_effect=cloudmap.CloudmapRenderError("render boom")),
    )

    receipt = s4.run_pipeline(
        wrm_path=str(wrm_file),
        output_dir=str(out_dir),
        project_dir=str(tmp_path),
        name="清苑测试",
        synthesis=4,
        receipt=str(receipt_path),
        log=str(log_path),
    )

    assert receipt["ok"] is False
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "rendering"
    assert "render boom" in receipt["error"]
    assert Path(receipt["dat"]).is_file()
    assert receipt["datBytes"] > 0
    assert receipt["png"] == ""


def test_run_chain_prior_wra_dispatch_without_send_synthesis_spawns_s4(tmp_path: Path, monkeypatch):
    case_id = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
    out_dir = tmp_path / "chain_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    # 模拟上一轮 manifest 已派发过综合
    (out_dir / "excel_build_manifest.json").write_text(
        json.dumps({
            "db": "MUPLocalDb_x_verify",
            "compute": {"jobs": {"wra": {"id1": "901"}}},
        }),
        encoding="utf-8",
    )
    book_path = _write_chain_book(tmp_path, {
        "site": [["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]],
        "synthesis": [
            _synthesis_row_values(name="综合-m1"),
            _synthesis_row_values(name="综合-m4"),
            _synthesis_row_values(name="综合-Mapping"),
        ],
    })
    spawned = []
    monkeypatch.setattr(s4, "spawn", lambda **kw: (spawned.append(kw) or {
        "pid": 7777, "log": kw["log"], "receipt": kw["receipt"],
        "outputDir": kw["output_dir"], "synthesis": 4,
        "synthesisId": kw["synthesis_id"], "name": kw["name"],
        "startedAt": "2026-12-11T00:00:00Z",
    }))

    report = eb.run_chain(
        book_path, "MUPLocalDb_x_verify", apply=True,
        out_dir=out_dir,
        query_rows=lambda _db, _sql: [["1"]],
        runner=_fake_iface_runner(_three_plans(case_id)),
        sql_runner=lambda _db, _sql: {"ok": True, "exit_code": 0, "message": ""},
        send_synthesis=False,
        s4_surfer=True,
        s4_output_dir=str(tmp_path / "04-WT输出"),
        s4_project_dir=str(tmp_path),
    )

    assert report["ok"] is True
    assert len(spawned) == 1
    assert report["compute"]["s4Surfer"]["pid"] == 7777


def test_launcher_watcher_stops_when_process_vanishes_and_on_cancel(tmp_path: Path):
    app, root = _make_launcher_harness()
    receipt_file = tmp_path / "receipt.json"
    receipt_file.write_text(json.dumps({"status": "waiting"}), encoding="utf-8")

    report = {
        "compute": {
            "s4Surfer": {
                "pid": 999999,
                "receipt": str(receipt_file),
                "log": str(tmp_path / "s4.log"),
                "outputDir": str(tmp_path / "04-WT输出"),
                "waitTimeoutMin": 240.0,
            }
        }
    }

    with patch.object(app, "_s4_pid_alive", return_value=False), \
         patch.object(root, "after", side_effect=lambda _ms, cb: (cb(), "aid")[1]), \
         patch.object(root, "after_cancel") as mock_cancel:
        app._wizard_watch_s4_pipeline(report)
        assert app._wizard_s4_watch_after_id is None
        app._append_log.assert_called_once()
        assert "已结束但未写入终态回执" in app._append_log.call_args[0][0]

        # 取消轮询会调 after_cancel 并作废 token
        app._wizard_s4_watch_after_id = "pending_aid"
        old_token = app._wizard_s4_watch_token
        app._wizard_cancel_s4_watch()
        mock_cancel.assert_called_once_with("pending_aid")
        assert app._wizard_s4_watch_after_id is None
        assert app._wizard_s4_watch_token == old_token + 1


def test_run_pipeline_passes_high_res_zoned_clean_defaults_to_renderer(tmp_path: Path, monkeypatch):
    """综合4 流水线默认以 2800×2160@300、离散分级、无标题/统计调用云图渲染器。"""
    wrm_file = _make_synthetic_wrm_v3(tmp_path / "case_synthesis_4.wrm")
    out_dir = tmp_path / "deliver"
    receipt_path = tmp_path / "meta" / "receipt.json"
    log_path = tmp_path / "meta" / "pipeline.log"

    captured = {}

    def _fake_render(dat_p, out_png, **kwargs):
        captured["dat"] = dat_p
        captured["out"] = Path(out_png)
        captured["kwargs"] = dict(kwargs)
        Path(out_png).write_bytes(b"\x89PNG\r\n\x1a\nfake")
        return {"ok": True, "out_png": str(out_png)}

    import mup_cloudmap_render as cloudmap
    monkeypatch.setattr(cloudmap, "render_cloudmap_png", _fake_render)

    receipt = s4.run_pipeline(
        wrm_path=str(wrm_file),
        output_dir=str(out_dir),
        project_dir=str(tmp_path),
        name="清苑测试",
        synthesis=4,
        receipt=str(receipt_path),
        log=str(log_path),
    )

    assert receipt["ok"] is True
    assert receipt["pngWidth"] == 2800
    assert receipt["pngHeight"] == 2160
    assert receipt["pngDpi"] == 300
    kw = captured["kwargs"]
    assert kw["width"] == 2800
    assert kw["height"] == 2160
    assert kw["dpi"] == 300
    assert kw["zoned"] is True
    assert kw["show_header"] is False
    assert kw["show_stats"] is False


def test_s4_cli_and_spawn_accept_png_resolution_args(tmp_path: Path, monkeypatch):
    """CLI --png-width/--png-height/--png-dpi 与 spawn() 透传分辨率参数。"""
    captured_cmd = []

    class _FakeProc:
        pid = 12345

    def _fake_popen(cmd, **_kwargs):
        captured_cmd.extend(cmd)
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    s4.spawn(
        db="MUPLocalDb_x_verify",
        case="case1",
        output_dir=str(tmp_path / "out"),
        receipt=str(tmp_path / "r.json"),
        log=str(tmp_path / "s4.log"),
        png_width=2100,
        png_height=1620,
        png_dpi=225,
    )
    assert "--png-width" in captured_cmd and "2100" in captured_cmd
    assert "--png-height" in captured_cmd and "1620" in captured_cmd
    assert "--png-dpi" in captured_cmd and "225" in captured_cmd

    args = s4._build_parser().parse_args([
        "--wrm-path", "a.wrm",
        "--output-dir", "out",
        "--receipt", "r.json",
        "--log", "s4.log",
    ])
    assert args.png_width == 2800
    assert args.png_height == 2160
    assert args.png_dpi == 300

