# encoding: utf-8
"""运行前预检的「计算现状」项点（CFD/综合 建立与完成）契约测试。

用户 2026-11-30 内网反馈：CFD 已全部算完，预检却只报同名冲突，看不到计算状态。
本文件锁三件事：
  · 分组建模：按（站点, 工况）聚合本工作簿将建的 CFD 个数（directions 计数、
    自动风向单列）与综合个数；
  · 状态解释不复制第二套：一律走 mup_compute_wait.case_status_snapshot（注入替身
    断言调用次数与参数），读不到只作提示、不阻断；
  · 接线：全链预检失败报告必须带 compute_status（对话框第四节的数据源），
    告警里出现「计算现状」行，且不改变 skip/replace 决策（仍因同名冲突停链）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import openpyxl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402


SNAPSHOT_OK = {
    "ok": True, "reason": "", "caseId": "case-1", "caseName": "WT",
    "cfd": {"objects": 16, "counts": {"done": 16, "total": 16}, "status": "completed"},
    "synthesis": {"objects": 0, "counts": {"total": 0}, "status": "none"},
}


class TestPreflightComputeTargets(unittest.TestCase):
    def _tables(self):
        return {
            "cfd": [
                {"site": "样例站", "case": "WT", "directions": "0,90,180,270"},
                {"site": "样例站", "case": "WT", "directions": "0 22,45", "_row": 3},
            ],
            "synthesis": [
                {"site": "样例站", "case": "WT", "name": "综合1"},
                {"site": "", "case": "", "name": "综合2"},
            ],
        }

    def test_groups_by_site_and_case_and_counts_planned_objects(self):
        calls = []

        def fake_snapshot(db, site, case=None, query=None):
            calls.append((db, site, case))
            return dict(SNAPSHOT_OK)

        with mock.patch("mup_compute_wait.case_status_snapshot", fake_snapshot):
            report = eb._preflight_compute_targets(self._tables(), "DB", "样例站")
        self.assertTrue(report["checked"])
        # 显式工况与「站点+自动工况」是两个不同的解析请求，分组不合并：
        # 混在一起会把多工况站点的状态张冠李戴。
        self.assertEqual(len(report["groups"]), 2)
        by_case = {g["case"]: g for g in report["groups"]}
        explicit = by_case["WT"]
        self.assertEqual(explicit["site"], "样例站")
        self.assertEqual(explicit["cfdExpected"], 7)  # 4 + 3，中英文逗号/空格都算分隔
        self.assertEqual(explicit["synthesisExpected"], 1)
        self.assertFalse(explicit["cfdAuto"])
        auto = by_case[""]
        # 站点列为空的综合行回退到 default_site，工况留空交给写者同款解析。
        self.assertEqual(auto["site"], "样例站")
        self.assertEqual(auto["synthesisExpected"], 1)
        self.assertEqual(calls, [("DB", "样例站", "WT"), ("DB", "样例站", None)])

    def test_blank_directions_marks_auto_wind_not_zero(self):
        tables = {"cfd": [{"site": "样例站", "case": "WT", "directions": ""}],
                  "synthesis": []}
        with mock.patch("mup_compute_wait.case_status_snapshot",
                        lambda *a, **k: dict(SNAPSHOT_OK)):
            report = eb._preflight_compute_targets(tables, "DB", None)
        self.assertTrue(report["groups"][0]["cfdAuto"])
        self.assertEqual(report["groups"][0]["cfdExpected"], 0)

    def test_snapshot_failure_is_advisory(self):
        with mock.patch("mup_compute_wait.case_status_snapshot",
                        side_effect=RuntimeError("network down")):
            report = eb._preflight_compute_targets(self._tables(), "DB", "样例站")
        self.assertFalse(report["checked"])
        status = report["groups"][0]["status"]
        self.assertFalse(status["ok"])
        self.assertIn("network down", status["reason"])
        lines = eb.format_compute_status_lines(report)
        self.assertTrue(lines)
        for line in lines:
            self.assertIn("读取失败", line)
            self.assertIn("只做提示", line)

    def test_no_sheet_rows_yields_empty_groups(self):
        with mock.patch("mup_compute_wait.case_status_snapshot",
                        side_effect=AssertionError("不该被调用")):
            report = eb._preflight_compute_targets({}, "DB", "样例站")
        self.assertEqual(report["groups"], [])
        self.assertTrue(report["checked"])


class TestFormatComputeStatusLines(unittest.TestCase):
    def test_completed_cfd_and_missing_synthesis_are_stated_plainly(self):
        report = {"checked": True, "groups": [{
            "site": "样例站", "case": "WT",
            "cfdExpected": 16, "cfdAuto": False, "synthesisExpected": 4,
            "status": SNAPSHOT_OK,
        }]}
        text = "\n".join(eb.format_compute_status_lines(report))
        self.assertIn("CFD 库内已建 16 个（已算完 16）", text)
        self.assertIn("综合 库内尚未建立", text)
        self.assertIn("本工作簿计划建 CFD 16 个、综合 4 个", text)
        self.assertNotIn("发送综合前必须全部算完", text)

    def test_partially_done_cfd_warns_before_sending_synthesis(self):
        report = {"checked": True, "groups": [{
            "site": "样例站", "case": "WT",
            "cfdExpected": 4, "cfdAuto": False, "synthesisExpected": 0,
            "status": {"ok": True, "caseId": "c", "caseName": "WT",
                       "cfd": {"objects": 4, "status": "waiting",
                               "counts": {"done": 2, "running": 1, "pending": 1,
                                          "total": 4}},
                       "synthesis": {"objects": 0, "counts": {"total": 0},
                                     "status": "none"}},
        }]}
        text = "\n".join(eb.format_compute_status_lines(report))
        self.assertIn("已算完 2", text)
        self.assertIn("运行中 1", text)
        self.assertIn("还有 2 个未算完（发送综合前必须全部算完）", text)

    def test_none_report_renders_nothing(self):
        self.assertEqual(eb.format_compute_status_lines(None), [])

    def test_blank_case_row_shows_resolved_case_name(self):
        """工况列留空 = 交给写者同款解析；对话框要把解析到的工况标出来。"""
        report = {"checked": True, "groups": [{
            "site": "样例站", "case": "", "cfdExpected": 2, "cfdAuto": False,
            "synthesisExpected": 0, "status": SNAPSHOT_OK,
        }]}
        text = "\n".join(eb.format_compute_status_lines(report))
        self.assertIn("「样例站 / 工况 WT（按站点自动解析）」", text)


HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}


def _write_book(sheets):
    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, rows in sheets.items():
        ws = book.create_sheet(title=sheet)
        ws.append(HEADERS[sheet])
        for row in rows:
            ws.append(row)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    book.close()
    return Path(handle.name)


def _row(sheet, **values):
    row = [None] * len(HEADERS[sheet])
    for key, value in values.items():
        row[HEADERS[sheet].index(key.replace("_", "-"))] = value
    return row


def test_preflight_failure_report_carries_compute_status():
    """接线面：预检失败报告必须带 compute_status，且告警里有人读的现状行。

    「同名容器对象重复」属于 skip/replace 都解决不了的阻断（policy 不影响结论），
    用它制造预检失败，只验证计算现状这个附加提示面被算出来并挂进报告。
    """
    path = _write_book({
        "site": [["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]],
        "cfd": [_row("cfd", site="样例站", case="WT", directions="0,90")],
        "synthesis": [_row("synthesis", site="样例站", case="WT",
                           clone_from="综合5")],
    })
    blocking = {"targets": [{
        "kind": "site", "name": "样例站", "checked": True, "exists": True,
        "duplicate": True, "reason": "同名行不唯一"}]}
    try:
        with mock.patch.object(eb, "_preflight_object_targets",
                               return_value=blocking), \
                mock.patch("mup_compute_wait.case_status_snapshot",
                           lambda *a, **k: dict(SNAPSHOT_OK)):
            report = eb.run_chain(
                path, "MUPLocalDb_x_verify", apply=True,
                out_dir=Path(tempfile.mkdtemp()),
                vault_preflight=True, vault_on_existing="skip",
                query_rows=lambda _db, _sql: [["1"]],
                runner=lambda _s, _c, d: {"exit_code": 0, "ok": True,
                                          "message": "ok", "code": "ok",
                                          "issues": [], "data": {}},
                sql_runner=lambda _db, _sql: {"ok": True, "exit_code": 0,
                                              "message": ""})
    finally:
        path.unlink(missing_ok=True)
    assert report["failure_stage"] == "preflight", report.get("stopped")
    status = report["compute_status"]
    assert status and status["checked"], status
    groups = status["groups"]
    assert len(groups) == 1, groups
    assert groups[0]["cfdExpected"] == 2
    assert groups[0]["synthesisExpected"] == 1
    assert groups[0]["status"]["cfd"]["objects"] == 16
    assert any("[预检] 计算现状" in w for w in report["warnings"]), report["warnings"]