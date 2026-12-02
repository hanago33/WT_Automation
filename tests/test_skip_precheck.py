# encoding: utf-8
"""dry-run / 运行前预检：四项「跳过」的原因与只读前置预检（2026-11-26）。

背景（用户实测）：全链构建向导勾「试运行 + 运行前全面预检」后，进度列表出现四项
「跳过」——元素配置（config）、限功率（curtailment）、大风场（large-park）、导出结果
（export-result），而报告只有一句「工作簿里没有该页或页为空」。用户裁决：
  · 限功率/大风场本阶段不做可以接受，但要说明「需在 MUP GUI 或数据层单独录入」；
  · config 与 export-result 必须做**真预检**，不能静默跳过。

本文件钉住：
  1) config 页为空 + mapping 引用 config-name     → 运行前预检阻塞并点名 mapping 行；
  2) config 页为空 + 无引用                       → skipped，但 reason 说明「未声明，无需执行」；
  3) config 行 elements 引用不存在的 label        → 预检阻塞（点名缺的元素）；
  4) export-result 0 行 + vault 不可达            → 可行原因，不崩不静默；
  5) export-result 0 行 + 输出目录不可用          → 同上；
  6) export-result 0 行 + 前置齐备                → skipped 但「预检通过 + 本次不导出」；
  7) curtailment/large-park 的 skip_kind 与业务文案；
  8) 进度回调仍每步恰好一次（skipped 也是终态，且带回 skip_kind/reason）；
  +) config 行的元素由 element 页声明（dry-run 库态不变）→ pending 不误拦；
  +) 库内同名配置已存在且未给 replace → 预检阻塞并说明处置语义；
  +) 页存在但只有表头 → skip_kind=empty_page；
  +) 生成器的不产页清单与 fill 的 DROPPED_SHEETS 保持一致（镜像不漂移）。

全程 mock：接口调用走注入 runner，探针/编排器读通道走注入 query_rows，
不连库、不起子进程、不触 GUI/HASP、不实跑计算。
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_element_import as element_io  # noqa: E402
import mup_excel_build as eb  # noqa: E402
import mup_project_excel_fill as fill  # noqa: E402

HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}
SITE_NAME = "SITE1"
CASE_NAME = "WT"


def _write_book(sheets: dict, *, header_only=()) -> Path:
    """sheets: {sheet: [dict, ...]}；header_only 里的页只写表头（→ empty_page）。"""
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    names = list(dict.fromkeys(list(sheets) + list(header_only)))
    for sheet in names:
        ws = book.create_sheet(title=sheet)
        columns = HEADERS[sheet]
        ws.append(columns)
        for row in sheets.get(sheet) or []:
            ws.append([row.get(column) for column in columns])
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    return Path(handle.name)


def _literal_name(sql: str) -> str:
    """从探针 SQL 里取回文本字面量（ASCII 走 N'…'，非 ASCII 走 UTF-16LE hex）。"""
    match = re.search(r"0x([0-9A-Fa-f]+)", sql)
    if match:
        try:
            return bytes.fromhex(match.group(1)).decode("utf-16-le")
        except ValueError:
            return ""
    match = re.search(r"name=n'((?:[^']|'')*)'", sql, re.IGNORECASE)
    if match:
        return match.group(1).replace("''", "'")
    match = re.search(r"=N'((?:[^']|'')*)'", sql)
    if match:
        return match.group(1).replace("''", "'")
    return ""


class FakeDb:
    """只读通道替身：模拟 element/config/site/case 四类查询，其余计数恒 1。"""

    def __init__(self, *, site_exists=True, elements=("M1",),
                 configs=None, config_links=None, site=SITE_NAME, case=CASE_NAME):
        self.site_exists = bool(site_exists)
        self.elements = list(elements)
        self.configs = dict(configs or {})       # name -> [config ids]
        self.config_links = dict(config_links or {})  # config id -> [element ids]
        self.site = site
        self.case = case

    def __call__(self, db, sql):
        low = sql.lower()
        if "from dbo.elements where parent_id" in low and "convert(varbinary(max)" in low:
            rows = []
            for index, label in enumerate(self.elements, 1):
                lu = label.upper()
                if lu.startswith("MAP"):
                    disc = "MTDElementMapping"
                elif lu.startswith("M"):
                    disc = "MTDElementMast"
                else:
                    disc = "MTDElementWindTurbine"
                rows.append([
                    str(index),
                    label.encode("utf-16-le").hex().upper(),
                    disc,
                ])
            return rows
        if "from dbo.configurations where id=" in low:
            match = re.search(r"where\s+id\s*=\s*N?'([^']*)'", sql, re.IGNORECASE)
            config_id = match.group(1) if match else _literal_name(sql)
            if config_id not in self.config_links:
                return []
            name = next((n for n, cids in self.configs.items() if config_id in cids), config_id)
            return [[len(name) * 2, name.encode("utf-16-le").hex().upper()]]
        if "from dbo.configuration_element where configurationid=" in low:
            match = re.search(r"where\s+configurationid\s*=\s*N?'([^']*)'", sql, re.IGNORECASE)
            config_id = match.group(1) if match else _literal_name(sql)
            links = self.config_links.get(config_id, [])
            return [[eid] for eid in links]
        if "select id from dbo.configurations where case_id" in low:
            name = _literal_name(sql)
            return [[config_id] for config_id in self.configs.get(name, [])]
        if "select name from dbo.configurations where case_id" in low:
            return [[name] for name in self.configs]
        if "from dbo.sites where name" in low:
            return [["1", self.site]] if self.site_exists else []
        if "select id from dbo.cases where parent_id" in low:
            return [["1"]]
        if "from dbo.cases c join dbo.sites s" in low:
            return [["1", "1", self.site]] if self.site_exists else []
        return [["1"]]


def _runner(calls=None):
    def _run(script, command, work_dir):
        if calls is not None:
            calls.append((script, list(command), Path(work_dir)))
        return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                "code": "ok", "issues": [], "data": {}}
    return _run


def _site_row(**over):
    row = {"name": SITE_NAME, "case-name": CASE_NAME}
    row.update(over)
    return row


def _element_row(label, kind="mast", **over):
    row = {"kind": kind, "label": label, "x": 1.0, "y": 2.0, "z": 80.0,
           "site": SITE_NAME}
    row.update(over)
    return row


def _mapping_row(**over):
    row = {"site": SITE_NAME, "nw-x": 0.0, "nw-y": 1000.0,
           "se-x": 1000.0, "se-y": 0.0, "height": 100.0, "step": 10.0}
    row.update(over)
    return row


def _config_row(name="Nomapping", elements="M1", **over):
    row = {"site": SITE_NAME, "name": name, "elements": elements}
    row.update(over)
    return row


def _run(path, *, query=FakeDb(), apply=False, vault_root=None, out_dir=None,
         on_step=None, on_step_start=None, vault_preflight=False,
         vault_on_existing="fail"):
    return eb.run_chain(
        path, "MUPLocalDb_x_verify", apply=apply,
        out_dir=Path(out_dir or tempfile.mkdtemp(prefix="skip_step_out_")),
        vault_root=vault_root, query_rows=query, runner=_runner(),
        export_runner=lambda job: {"ok": True, "message": "导出桩"},
        case_resolver=lambda token, vault: (token, ""),
        on_step=on_step, on_step_start=on_step_start,
        vault_preflight=vault_preflight, vault_on_existing=vault_on_existing)


def _step(report, sheet):
    return next(step for step in report["steps"] if step.get("sheet") == sheet)


class TestConfigEmptyWithMappingReference(unittest.TestCase):
    """1) config 页为空 + mapping 引用 config-name ⇒ 运行前预检阻塞。"""

    def test_dry_run_blocks_and_names_mapping_row(self):
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "mapping": [_mapping_row(**{"config-name": "Mapping"})],
        })
        report = _run(path)
        self.assertFalse(report["ok"])
        self.assertEqual(report.get("failure_stage"), "chain")
        joined = "\n".join(report.get("errors") or [])
        self.assertIn("mapping 第 2 行", joined)
        self.assertIn("Mapping", joined)
        self.assertIn("config 页", joined)
        self.assertIn("fail-closed", joined)
        self.assertEqual(report["prechecks"]["mapping"]["status"], "blocked")
        # 预检在写任何库行之前：没有任何步被执行
        self.assertEqual(report["steps"], [])

    def test_reference_created_by_config_sheet_is_blocked_with_migration_hint(self):
        """2026-11-26 顺序翻转后的契约：config 排在 mapping 之后。

        旧工作簿（mapping.config-name 指名本工作簿 config 页要建的配置）在绘图步会
        被写者拒（那时配置还不存在），所以预检提前阻塞，并把迁移办法写清楚：把绘图
        label 写进该配置的 elements，删掉 config-name。
        """
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Mapping", elements="M1")],
            "mapping": [_mapping_row(label="Mapping(1)",
                                     **{"config-name": "Mapping"})],
        })
        report = _run(path, query=FakeDb())
        self.assertFalse(report["ok"])
        joined = "\n".join(report.get("errors") or [])
        self.assertIn("mapping 第 2 行", joined)
        self.assertIn("config 步", joined)
        self.assertIn("config 页", joined)
        self.assertIn("mapping(1)", joined.lower())      # 点名了可用的迁移 label
        self.assertEqual(report["prechecks"]["mapping"]["status"], "blocked")
        self.assertEqual(report["steps"], [])

    def test_drawing_label_in_config_elements_is_the_new_form(self):
        """新写法：Mapping 布局的 elements 直接带绘图 label（config 步跑时绘图已在库）。"""
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Mapping", elements="M1,Mapping(1)")],
            "mapping": [_mapping_row(label="Mapping(1)")],
        })
        report = _run(path, query=FakeDb())
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(report["prechecks"]["mapping"]["status"], "ready")
        self.assertEqual(report["prechecks"]["config"]["status"], "pending")
        # 绘图 label 由 mapping 页声明 ⇒ dry-run 里算 pending，不算缺元素
        item = report["prechecks"]["config"]["items"][0]
        self.assertIn("Mapping(1)", item.get("pending_elements") or [])
        self.assertEqual(item.get("missing_elements") or [], [])

    def test_reference_to_existing_db_config_is_allowed(self):
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "mapping": [_mapping_row(**{"config-name": "OLD_CFG"})],
        })
        report = _run(path, query=FakeDb(configs={"OLD_CFG": ["cfg-1"]}))
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertIn("沿用库内既有配置",
                      "\n".join(report["prechecks"]["mapping"]["warnings"]))

    def test_no_link_row_does_not_require_config(self):
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "mapping": [_mapping_row(**{"config-name": "Missing", "no-link": True})],
        })
        report = _run(path)
        self.assertTrue(report["ok"], report.get("stopped"))
        decisions = [item["decision"] for item in report["prechecks"]["mapping"]["items"]]
        self.assertIn("no-link", decisions)


class TestConfigEmptyWithoutReference(unittest.TestCase):
    """2) config 页为空 + 无引用 ⇒ skipped，但 reason 说明「未声明，无需执行」。"""

    def test_skip_reason_explains_not_a_failure(self):
        path = _write_book({"site": [_site_row()], "element": [_element_row("M1")]})
        report = _run(path)
        self.assertTrue(report["ok"], report.get("stopped"))
        step = _step(report, "config")
        self.assertEqual(step["status"], "skipped")
        self.assertEqual(step["skip_kind"], eb.SKIP_KIND_NOT_DECLARED)
        self.assertIn("未声明自定义元素配置", step["reason"])
        self.assertIn("不是预检失败", step["reason"])
        self.assertIn("CaseElementConfiguration", step["reason"])
        self.assertEqual(step["precheck"]["status"], "no_rows")

    def test_header_only_page_reports_empty_page(self):
        path = _write_book({"site": [_site_row()], "element": [_element_row("M1")]},
                           header_only=("config",))
        report = _run(path)
        step = _step(report, "config")
        self.assertEqual(step["status"], "skipped")
        self.assertEqual(step["skip_kind"], eb.SKIP_KIND_EMPTY_PAGE)
        self.assertIn("只有表头", step["reason"])


class TestConfigPreflightKeepsFullChecks(unittest.TestCase):
    """2026-12-02 内网：配置冲突走处置对话框时，其余检查项不能丢。

    旧顺序在 config/mapping 预检 blocking 处直接返回，vault/对象/机型/计算现状
    预检根本没跑——对话框只剩「同名配置 2 个」，站点、地形/粗糙度、CFD 现状全缺。
    """

    def test_config_collision_report_keeps_object_and_compute_status(self):
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Nomapping", elements="M1")],
        })
        site_facts = {"kind": "site", "name": SITE_NAME, "checked": True,
                      "exists": True, "duplicate": False, "id": "site-1",
                      "owner_id": "owner-1", "owner_login": "operator",
                      "skip_ok": True, "replace_ok": False, "reason": ""}
        compute_report = {
            "checked": True, "reason": "",
            "groups": [{"site": SITE_NAME, "case": CASE_NAME,
                        "cfdExpected": 2, "cfdAuto": False,
                        "synthesisExpected": 1,
                        "status": {"ok": True, "caseId": "case-1",
                                   "caseName": CASE_NAME,
                                   "cfd": {"objects": 2,
                                           "counts": {"done": 2}, "status": "done"},
                                   "synthesis": {"objects": 0,
                                                 "counts": {}, "status": "none"}}}],
        }
        with mock.patch.object(eb.site_io, "probe_existing_target",
                               return_value=dict(site_facts)), \
                mock.patch.object(eb, "_preflight_compute_targets",
                                  return_value=compute_report):
            report = _run(
                path,
                query=FakeDb(configs={"Nomapping": ["cfg-1"]},
                             config_links={"cfg-1": ["1"]}),
                vault_preflight=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["failure_stage"], "preflight")
        # 配置冲突仍在（对话框要能选跳过）
        self.assertEqual(len(report["config_collisions"]["targets"]), 1)
        # 站点同名检查也在同一份报告里，不再被 config 早退吞掉
        site_target = report["object_collisions"]["targets"][0]
        self.assertEqual(site_target["kind"], "site")
        self.assertTrue(site_target["exists"])
        # 计算现状（CFD/综合）也在：对话框第四节有内容可列
        self.assertTrue(report["compute_status"]["groups"])
        self.assertTrue(report["compute_status"]["groups"][0]["status"]["ok"])
        self.assertTrue(any("计算现状" in w for w in report["warnings"]))
        # errors 同时说明两类冲突
        joined = "\n".join(report["errors"])
        self.assertIn("配置已存在", joined)
        self.assertIn("站点", joined)
        # 预检仍在写任何东西之前
        self.assertEqual(report["steps"], [])


class TestConfigRowPrecheck(unittest.TestCase):
    """3) config 行 elements 引用不存在的 label ⇒ 预检阻塞。"""

    def test_missing_label_blocks_before_any_interface_call(self):
        calls = []
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Nomapping", elements="M1,NOPE")],
        })
        report = eb.run_chain(
            path, "MUPLocalDb_x_verify", apply=False,
            out_dir=Path(tempfile.mkdtemp(prefix="skip_step_out_")),
            query_rows=FakeDb(), runner=_runner(calls))
        self.assertFalse(report["ok"])
        joined = "\n".join(report.get("errors") or [])
        self.assertIn("config 第 2 行", joined)
        self.assertIn("NOPE", joined)
        self.assertIn("element 页也没有声明", joined)
        self.assertEqual(calls, [], "预检阻塞却已经调了接口")
        self.assertEqual(report["prechecks"]["config"]["status"], "blocked")

    def test_elements_declared_by_element_sheet_are_pending_not_blocking(self):
        """dry-run 不写库：element 页声明的元素当刻不在库里，是 pending 不是缺口。"""
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1"), _element_row("W1", kind="turbine")],
            "config": [_config_row(name="Nomapping", elements="M1,W1")],
        })
        report = _run(path, query=FakeDb(elements=()))
        self.assertTrue(report["ok"], report.get("stopped"))
        config_precheck = report["prechecks"]["config"]
        self.assertEqual(config_precheck["status"], "pending")
        self.assertEqual(config_precheck["items"][0]["pending_elements"], ["M1", "W1"])
        self.assertFalse(config_precheck["blocking"])

    def test_existing_same_name_config_without_replace_blocks(self):
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Nomapping", elements="M1")],
        })
        report = _run(path, query=FakeDb(configs={"Nomapping": ["cfg-1"]}))
        self.assertFalse(report["ok"])
        joined = "\n".join(report.get("errors") or [])
        self.assertIn("配置已存在", joined)
        self.assertIn("replace=true", joined)
        item = report["prechecks"]["config"]["items"][0]
        self.assertEqual(item["existing_behavior"], "conflict")
        # 同案例已有同名配置 = 选跳过/覆盖就能继续的预检决断：总控台要先问处置，
        # 而不是把操作员逼去删 config 行。
        self.assertEqual(report["failure_stage"], "preflight")
        targets = report["config_collisions"]["targets"]
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["config_name"], "Nomapping")
        self.assertEqual(targets[0]["existing_ids"], ["cfg-1"])
        self.assertTrue(targets[0]["replace_ok"])
        self.assertFalse(targets[0]["skip_ok"])

    def test_existing_identical_config_reports_skip_viable(self):
        """组成一致时，fail 口径的预检也要给出「选跳过可沿用」的判据。"""
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Nomapping", elements="M1")],
        })
        report = _run(path, query=FakeDb(configs={"Nomapping": ["cfg-1"]},
                                         config_links={"cfg-1": ["1"]}))
        self.assertFalse(report["ok"])
        target = report["config_collisions"]["targets"][0]
        self.assertTrue(target["skip_ok"])
        self.assertTrue(target["replace_ok"])
        self.assertIn("跳过", "\n".join(report.get("errors") or []))
        self.assertEqual(report["failure_stage"], "preflight")

    def test_existing_same_name_config_with_replace_is_ready(self):
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Nomapping", elements="M1", **{"replace": True})],
        })
        report = _run(path, query=FakeDb(configs={"Nomapping": ["cfg-1"]}))
        self.assertTrue(report["ok"], report.get("stopped"))
        item = report["prechecks"]["config"]["items"][0]
        self.assertEqual(item["existing_behavior"], "replace")
        self.assertIn("先删后建", "\n".join(item["notes"]))

    def test_skip_policy_reuses_identical_existing_config(self):
        """链级沿用：同名配置组成一致时预检判可沿用，不能按 fail 口径误拦。"""
        tables = {"element": [_element_row("M1")],
                  "config": [_config_row(name="Nomapping", elements="M1")]}
        report = eb._config_step_precheck(
            tables, "MUPLocalDb_x_verify", SITE_NAME,
            FakeDb(configs={"Nomapping": ["cfg-1"]},
                   config_links={"cfg-1": ["1"]}),
            on_existing="skip")
        self.assertTrue(report["ok"], report.get("blocking"))
        item = report["items"][0]
        self.assertEqual(item["existing_behavior"], "skip")
        self.assertFalse(item["blocking"])
        self.assertTrue(any("沿用" in note for note in item["notes"]))

    def test_skip_policy_blocks_existing_config_with_different_composition(self):
        """组成不同仍 fail-closed：写者 --on-existing skip 本来就不篡改旧布局。"""
        tables = {"element": [_element_row("M1")],
                  "config": [_config_row(name="Nomapping", elements="M1")]}
        report = eb._config_step_precheck(
            tables, "MUPLocalDb_x_verify", SITE_NAME,
            FakeDb(configs={"Nomapping": ["cfg-1"]},
                   config_links={"cfg-1": ["9"]}),
            on_existing="skip")
        self.assertFalse(report["ok"])
        joined = "\n".join(report["blocking"])
        self.assertIn("组成与本次不同", joined)
        self.assertIn("覆盖（重建）", joined)

    def test_replace_policy_counts_as_replace_for_existing_config(self):
        """链级「覆盖」：config 行没写 replace=true 也要按重建预检（argv 会带 --replace）。"""
        tables = {"element": [_element_row("M1")],
                  "config": [_config_row(name="Nomapping", elements="M1")]}
        report = eb._config_step_precheck(
            tables, "MUPLocalDb_x_verify", SITE_NAME,
            FakeDb(configs={"Nomapping": ["cfg-1"]},
                   config_links={"cfg-1": ["1"]}),
            on_existing="replace")
        self.assertTrue(report["ok"], report.get("blocking"))
        self.assertEqual(report["items"][0]["existing_behavior"], "replace")

    def test_db_read_error_is_unknown_not_blocking(self):
        """读通道故障 = 判不了：预检不阻断，写者执行到本步仍会按 DB_GUARD 判。"""
        class Broken(FakeDb):
            def __call__(self, db, sql):
                if "from dbo.sites where name" in sql.lower():
                    raise RuntimeError("db down")
                return super().__call__(db, sql)

        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Nomapping", elements="M1")],
        })
        report = _run(path, query=Broken())
        self.assertTrue(report["ok"], report.get("stopped"))
        config_precheck = report["prechecks"]["config"]
        self.assertEqual(config_precheck["status"], "unknown")
        self.assertFalse(config_precheck["blocking"])

    def test_duplicate_config_rows_are_static_errors(self):
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Nomapping", elements="M1"),
                       _config_row(name="Nomapping", elements="M1")],
        })
        report = _run(path)
        self.assertFalse(report["ok"])
        joined = "\n".join(report.get("errors") or [])
        self.assertIn("同名配置", joined)
        self.assertIn("config 第 3 行", joined)


class TestExportPrecheck(unittest.TestCase):
    """4/5/6) export-result 0 行的只读前置预检。"""

    def _book(self):
        return _write_book({"site": [_site_row()], "element": [_element_row("M1")]})

    def test_vault_unreachable_is_actionable_and_not_silent(self):
        vault = Path(tempfile.mkdtemp(prefix="skip_vault_")) / "missing_vault"
        report = _run(self._book(), vault_root=str(vault))
        self.assertTrue(report["ok"], "0 行不导出，缺 vault 不该停链")
        step = _step(report, "export-result")
        self.assertEqual(step["status"], "skipped")
        self.assertEqual(step["skip_kind"], eb.SKIP_KIND_PRECHECK_BLOCKED)
        self.assertIn("vault 不可达", step["reason"])
        self.assertIn("本次不导出", step["reason"])
        self.assertFalse(step["precheck"]["ok"])
        self.assertEqual(step["precheck"]["status"], "precheck_blocked")
        self.assertTrue([w for w in report["warnings"] if "vault 不可达" in w])

    def test_output_dir_unusable_is_actionable(self):
        blocked_path = Path(tempfile.mkdtemp(prefix="skip_out_")) / "blocked_file"
        blocked_path.write_text("x", encoding="utf-8")
        vault = Path(tempfile.mkdtemp(prefix="skip_vault_"))
        report = _run(self._book(), vault_root=str(vault), out_dir=blocked_path)
        step = _step(report, "export-result")
        self.assertEqual(step["skip_kind"], eb.SKIP_KIND_PRECHECK_BLOCKED)
        self.assertIn("输出目录", step["reason"])
        self.assertIn("不是目录", step["reason"])
        dir_checks = [check for check in step["precheck"]["checks"]
                      if check["name"] == "output-dir"]
        self.assertTrue(dir_checks)
        self.assertFalse(dir_checks[0]["ok"])

    def test_ready_prerequisites_keep_skipped_with_pass_note(self):
        vault = Path(tempfile.mkdtemp(prefix="skip_vault_"))
        out_dir = Path(tempfile.mkdtemp(prefix="skip_out_"))
        report = _run(self._book(), vault_root=str(vault), out_dir=out_dir)
        self.assertTrue(report["ok"], report.get("stopped"))
        step = _step(report, "export-result")
        self.assertEqual(step["status"], "skipped")
        self.assertEqual(step["skip_kind"], eb.SKIP_KIND_NOT_DECLARED)
        self.assertIn("导出前置预检通过", step["reason"])
        self.assertIn("本次不导出", step["reason"])
        self.assertIn("export-result 行", step["reason"])
        self.assertTrue(step["precheck"]["ok"])
        self.assertEqual(step["precheck"]["status"], "ready")

    def test_production_vault_guard_still_reported(self):
        """生产 vault 只读守卫口径不变：未授权时预检如实报，不当成「已通过」。"""
        prod_vault = Path(tempfile.mkdtemp(prefix="skip_vault_"))
        with mock.patch.object(eb, "_production_vault_root",
                                        return_value=prod_vault):
            report = _run(self._book(), vault_root=str(prod_vault))
        step = _step(report, "export-result")
        self.assertEqual(step["skip_kind"], eb.SKIP_KIND_PRECHECK_BLOCKED)
        self.assertIn("生产 vault", step["reason"])


class TestCurtailmentAndLargeParkSkipKind(unittest.TestCase):
    """7) 限功率/大风场：保持不执行，但文案/枚举说清「本阶段需单独录入」。"""

    def test_business_reason_and_skip_kind(self):
        path = _write_book({"site": [_site_row()]})
        report = _run(path)
        for sheet, what in (("curtailment", "限功率"), ("large-park", "大风场")):
            step = _step(report, sheet)
            self.assertEqual(step["status"], "skipped")
            self.assertEqual(step["skip_kind"], eb.SKIP_KIND_NOT_GENERATED)
            self.assertIn(what, step["reason"])
            self.assertIn("MUP GUI 或数据层单独录入", step["reason"])
            self.assertIn("全链构建不自动生成", step["reason"])

    def test_fill_dropped_sheets_mirror_is_in_sync(self):
        self.assertEqual(tuple(fill.DROPPED_SHEETS), eb.FILL_DROPPED_SHEETS)

    def test_skip_kind_enum_is_closed(self):
        self.assertEqual(set(eb.SKIP_KINDS),
                         {eb.SKIP_KIND_NOT_GENERATED, eb.SKIP_KIND_NOT_DECLARED,
                          eb.SKIP_KIND_EMPTY_PAGE, eb.SKIP_KIND_PRECHECK_BLOCKED})


class TestProgressCallbackContract(unittest.TestCase):
    """8) 进度回调契约不变：每步恰好一次终态，skipped 也回调并带回原因。"""

    def test_every_step_terminal_once_with_skip_details(self):
        starts = []
        terminals = []
        path = _write_book({"site": [_site_row()], "element": [_element_row("M1")]})
        report = _run(path, on_step_start=lambda sheet, order, total:
                      starts.append((sheet, order, total)),
                      on_step=terminals.append)
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(len(terminals), len(eb.CHAIN))
        self.assertEqual([step["sheet"] for step in terminals],
                         [step["sheet"] for step in report["steps"]])
        self.assertEqual(len({step["sheet"] for step in terminals}), len(eb.CHAIN))
        chain = [sheet for sheet, _section, _probe in eb.CHAIN]
        self.assertEqual([item[1] for item in starts],
                         [chain.index("site") + 1, chain.index("element") + 1])
        self.assertEqual({item[2] for item in starts}, {len(eb.CHAIN)})
        skipped = [step for step in terminals if step["status"] == "skipped"]
        self.assertTrue(skipped)
        for step in skipped:
            self.assertTrue(step.get("skip_kind"), step)
            self.assertTrue(str(step.get("reason") or "").strip(), step)


class TestOwnerSingleSource(unittest.TestCase):
    """预检与写者共用解析判据：同一批元素在预检与 build_config_plan 里结论一致。"""

    def test_precheck_uses_owner_resolver(self):
        with unittest.mock.patch.object(
                element_io.mw, "_query_rows", side_effect=FakeDb(elements=("M1",))), \
                unittest.mock.patch.object(
                    element_io.mw, "_query_rows", side_effect=FakeDb(elements=("M1",))):
            report = element_io.precheck_config(
                "MUPLocalDb_x_verify", "Nomapping", ["M1", "NOPE"],
                site=SITE_NAME, case=CASE_NAME)
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing_elements"], ["NOPE"])
        self.assertEqual(report["status"], "blocked")

    def test_precheck_mapping_config_reads_owner_sql(self):
        with mock.patch.object(element_io.mw, "_query_rows",
                               side_effect=FakeDb()):
            report = element_io.precheck_mapping_config(
                "MUPLocalDb_x_verify", "Mapping", site=SITE_NAME, case=CASE_NAME)
        self.assertTrue(report["checked"])
        self.assertFalse(report["exists"])


class TestConfigPreviewFacts(unittest.TestCase):
    """配置预检可读预览（结构化事实 + 预览摘要 + 差异报告）。"""

    def test_counts_and_drawing_flag(self):
        path = _write_book({
            "site": [_site_row()],
            "element": [
                _element_row("M1", kind="mast"),
                _element_row("W1", kind="turbine"),
                _element_row("MAP1", kind="mast"),
            ],
            "config": [_config_row(name="Nomapping", elements="M1,W1,MAP1")],
        })
        report = _run(path, query=FakeDb(elements=("M1", "W1", "MAP1")))
        self.assertTrue(report["ok"], report.get("stopped"))
        item = report["prechecks"]["config"]["items"][0]
        self.assertEqual(item["element_counts"], {
            "MTDElementMast": 1,
            "MTDElementWindTurbine": 1,
            "MTDElementMapping": 1,
        })
        self.assertTrue(item["contains_mapping"])
        self.assertIn("绘图 1", item["element_type_summary"])
        self.assertIn("3 个元素已解析", item["message"])

    def test_replace_diff_reports_added_and_removed(self):
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1"), _element_row("W1", kind="turbine")],
            "config": [_config_row(name="Nomapping", elements="M1,W1", replace=True)],
        })
        report = _run(path, query=FakeDb(
            elements=("M1", "W1"),
            configs={"Nomapping": ["cfg-1"]},
            config_links={"cfg-1": ["1", "999"]},
        ))
        self.assertTrue(report["ok"], report.get("stopped"))
        item = report["prechecks"]["config"]["items"][0]
        diff = item["existing_diff"]
        self.assertIsNotNone(diff)
        self.assertEqual(diff["old_count"], 2)
        self.assertEqual(diff["new_count"], 2)
        self.assertEqual(diff["same_count"], 1)
        self.assertEqual(diff["added"], [{"id": "2", "label": "W1"}])
        self.assertEqual(diff["removed"], [{"id": "999", "label": ""}])
        preview = report["prechecks"]["config"]["preview"][0]
        self.assertEqual(preview["existing_diff"], diff)
        warnings = report["prechecks"]["config"]["warnings"]
        self.assertTrue(any("新增 1、移除 1、保持 1" in w for w in warnings))

    def test_snapshot_read_error_is_note_not_blocking(self):
        class BrokenSnapshotDb(FakeDb):
            def __call__(self, db, sql):
                if "from dbo.configurations where id=" in sql.lower():
                    raise RuntimeError("snapshot read error")
                return super().__call__(db, sql)

        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Nomapping", elements="M1", replace=True)],
        })
        report = _run(path, query=BrokenSnapshotDb(
            elements=("M1",),
            configs={"Nomapping": ["cfg-1"]},
        ))
        self.assertTrue(report["ok"], report.get("stopped"))
        item = report["prechecks"]["config"]["items"][0]
        self.assertEqual(item["existing_behavior"], "replace")
        self.assertIsNone(item["existing_diff"])
        self.assertTrue(any("同名配置元素差异未完成" in n for n in item["notes"]))

    def test_unknown_precheck_preview_is_null_not_zero(self):
        path = _write_book({
            "site": [_site_row()],
            "element": [_element_row("M1")],
            "config": [_config_row(name="Nomapping", elements="M1")],
        })
        with mock.patch.object(element_io, "precheck_config",
                               side_effect=RuntimeError("boom")):
            report = _run(path, query=FakeDb(elements=("M1",)))
        preview = report["prechecks"]["config"]["preview"][0]
        self.assertIsNone(preview["element_count"])
        self.assertIsNone(preview["element_counts"])
        self.assertIsNone(preview["contains_mapping"])

    def test_mapping_discriminator_label_matches_owner(self):
        from mup_mapping_import import DISC_MAPPING
        self.assertIn(DISC_MAPPING, element_io._CONFIG_DISC_LABEL)
        self.assertEqual(element_io._CONFIG_DISC_LABEL[DISC_MAPPING], "绘图")


class OverlapDb(FakeDb):
    """补充「站内全部绘图行」与站点几何两问；其余沿用 FakeDb。"""

    def __init__(self, quads, **kwargs):
        super().__init__(**kwargs)
        self.quads = list(quads)

    def __call__(self, db, sql):
        low = sql.lower()
        if "isnull(radius,0)" in low and "from dbo.sites where" in low:
            return [["site-1", self.site, "500.0", "500.0", "5000.0", "0"]]
        if "from dbo.elements where parent_id" in low and "quad_origin_x" in low:
            return self.quads
        return super().__call__(db, sql)


def _overlap_quad(element_id, label, *, ox=0.0, oy=0.0, oz=100.0,
                  nb="100", step="10.0"):
    """站内绘图行：与 _mapping_row() 的框（0..1000 / 0..1000，步长 10）同图。"""
    token = "NULL" if label is None else label.encode("utf-16-le").hex().upper()
    return [element_id, "0", "1", str(ox), str(oy), str(oz),
            "1", "0", "0", nb, step, "0", "1", "0", nb, step, token]


def _mapping_book(label="Mapping(1)"):
    return _write_book({
        "site": [_site_row()],
        "element": [_element_row("M1")],
        "mapping": [_mapping_row(label=label)],
    })


class TestMappingSameLocationPrecheck(unittest.TestCase):
    """2026-12-02 内网重叠网格：GUI/早期命名的 Mapping1 与工作簿 Mapping(1) 是同一张图。

    旧查重只比 Label ⇒ 重跑又建一张同坐标同高度的网格 ⇒ MUP 判重叠、综合按元素 Id
    找 CFD 结果只命中一张（另一张 Surf 不存在 → source=null）。预检必须在写任何
    库行之前把这件事报出来，并与写者的 --on-existing 策略同口径。
    """

    def test_conflict_blocks_before_any_step_under_fail(self):
        report = _run(_mapping_book(),
                      query=OverlapDb([_overlap_quad("MAP-OLD", "Mapping1")]))
        self.assertFalse(report["ok"])
        self.assertEqual(report["failure_stage"], "chain")
        joined = "\n".join(report.get("errors") or [])
        self.assertIn("mapping 第 2 行", joined)
        self.assertIn("Mapping1", joined)
        self.assertIn("MAP-OLD", joined)
        self.assertIn("重叠", joined)
        self.assertEqual(report["prechecks"]["mapping"]["status"], "blocked")
        self.assertEqual(report["steps"], [])

    def test_skip_policy_warns_about_adoption_instead_of_blocking(self):
        report = _run(_mapping_book(),
                      query=OverlapDb([_overlap_quad("MAP-OLD", "Mapping1")]),
                      vault_on_existing="skip")
        self.assertTrue(report["ok"], report.get("stopped"))
        mapping = report["prechecks"]["mapping"]
        decisions = [item.get("decision") for item in mapping["items"]]
        self.assertIn("will-adopt", decisions)
        self.assertTrue(any("沿用" in w and "Mapping1" in w for w in mapping["warnings"]),
                        mapping["warnings"])

    def test_multiple_identical_grids_block_even_under_skip(self):
        report = _run(
            _mapping_book(),
            query=OverlapDb([_overlap_quad("MAP-A", "Mapping1"),
                             _overlap_quad("MAP-B", "Mapping(1)")]),
            vault_on_existing="skip")
        self.assertFalse(report["ok"])
        joined = "\n".join(report.get("errors") or [])
        self.assertIn("MAP-A", joined)
        self.assertIn("MAP-B", joined)
        self.assertIn("surf_element_ids", joined)
        self.assertEqual(report["steps"], [])

    def test_same_label_geometry_is_not_reported_as_conflict(self):
        report = _run(
            _mapping_book(label="Mapping1"),
            query=OverlapDb([_overlap_quad("MAP-1", "Mapping1")]),
            vault_on_existing="skip")
        self.assertTrue(report["ok"], report.get("stopped"))
        decisions = [item.get("decision")
                     for item in report["prechecks"]["mapping"]["items"]]
        self.assertIn("same-label", decisions)
        self.assertNotIn("will-adopt", decisions)

    def test_station_read_failure_is_unknown_not_conflict(self):
        class Broken(OverlapDb):
            def __call__(self, db, sql):
                if "isnull(radius,0)" in sql.lower():
                    raise RuntimeError("db down")
                return super().__call__(db, sql)

        report = _run(_mapping_book(), query=Broken([]))
        self.assertTrue(report["ok"], report.get("stopped"))
        mapping = report["prechecks"]["mapping"]
        self.assertFalse(mapping["blocking"])
        self.assertTrue(any("预检未完成" in w for w in mapping["warnings"]),
                        mapping["warnings"])

    def test_no_existing_grid_keeps_ready(self):
        report = _run(_mapping_book(), query=OverlapDb([]))
        self.assertTrue(report["ok"], report.get("stopped"))
        mapping = report["prechecks"]["mapping"]
        self.assertFalse(mapping["blocking"])
        self.assertIn("ok", [item.get("decision") for item in mapping["items"]])


if __name__ == "__main__":
    unittest.main()