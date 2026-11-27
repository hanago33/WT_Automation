# encoding: utf-8
"""预检读通道合批：preflight_sections 与注入读通道的接线契约。

核心契约由 tests/test_probe_batching.py 的等价性/回退用例覆盖；本文件补三处
生产调用点的判据，防止后续接线时让批量通道绕过测试/自定义读通道。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import openpyxl

import mup_excel_build as eb
import mup_section_readiness as sr


def _write_book(sheets: dict) -> Path:
    headers = {sheet: list(columns) for sheet, columns in eb.SHEET_COLUMNS.items()}
    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, rows in sheets.items():
        ws = book.create_sheet(title=sheet)
        ws.append(headers[sheet])
        for row in rows:
            ws.append(row)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    book.close()
    return Path(handle.name)


def test_run_chain_reask_and_step_preflight_keep_injected_reader(monkeypatch):
    """全链/按真实站点重问/步子预检三处都不得绕过注入 query_rows。"""
    monkeypatch.setattr(sr, "default_query_many", lambda *_args: (
        (_ for _ in ()).throw(AssertionError("注入读通道时不得启用生产批量通道"))))
    calls = []
    original = sr.preflight_sections

    def recording_preflight(*args, **kwargs):
        calls.append(kwargs.get("query_many"))
        return original(*args, **kwargs)

    monkeypatch.setattr(sr, "preflight_sections", recording_preflight)
    path = _write_book({
        "project": [["PROJ_BATCH", "private", 39.9042, 116.4074, False]],
        "site": [["批次测试站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]],
    })

    def runner(script, _command, work_dir):
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "rollback.sql").write_text(
            "SET NOCOUNT ON;\n-- rollback of {}\nDELETE x;\n".format(script),
            encoding="utf-8")
        return {"exit_code": 0, "ok": True, "message": "ok", "code": "ok",
                "issues": [], "data": {}}

    try:
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()),
            query_rows=lambda _db, _sql: [["1"]], runner=runner,
            sql_runner=lambda _db, _sql: {"ok": True, "exit_code": 0, "message": ""})
        assert report["ok"], report.get("stopped")
    finally:
        path.unlink(missing_ok=True)
    assert calls, "run_chain 应至少跑一次全链预检"
    assert calls == [None] * len(calls), "注入 query_rows 时 query_many 必须为 None"


def test_run_chain_default_reader_enables_batch_for_all_three_call_sites(monkeypatch):
    """默认读通道下，全链/步子预检都应带上生产批量通道（不连库，换掉探针体）。"""
    calls = []
    batch = object()

    def recording_preflight(*args, **kwargs):
        calls.append(kwargs.get("query_many"))
        return [], []

    def fake_run_probes_batched(_query_rows, query_many, _db, targets):
        assert query_many is batch
        return [[] for _target in targets]

    monkeypatch.setattr(sr, "default_query_many", batch)
    monkeypatch.setattr(sr, "preflight_sections", recording_preflight)
    monkeypatch.setattr(sr, "run_probes_batched", fake_run_probes_batched)
    path = _write_book({
        "project": [["PROJ_BATCH", "private", 39.9042, 116.4074, False]],
        "site": [["批次测试站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]],
    })

    def runner(_script, _command, work_dir):
        work_dir.mkdir(parents=True, exist_ok=True)
        return {"exit_code": 0, "ok": True, "message": "ok", "code": "ok",
                "issues": [], "data": {}}

    try:
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), runner=runner,
            sql_runner=lambda _db, _sql: {"ok": True, "exit_code": 0, "message": ""})
        assert report["ok"], report.get("stopped")
    finally:
        path.unlink(missing_ok=True)
    assert calls
    assert all(call is batch for call in calls)
