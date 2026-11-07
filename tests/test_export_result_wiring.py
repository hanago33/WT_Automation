# encoding: utf-8
"""export_result 板块接入离线导出（数据层，2026-11-08）契约测试。

全程 mock：Case 解析走注入的 case_resolver，导出执行走注入的 export_runner，
探针读通道走注入的 query_rows——**不连库、不读真实 Vault、不起子进程、不触 GUI/HASP**。
文件面探针（export_result_outputs）是唯一吃真实磁盘的部分：交付件由测试按
mup_offline_export.build_output_names 的同一命名口径写到 tmp_path。

覆盖（任务 F 验收面）：
  · 有 .wrp（runner 落盘五件套+manifest）→ 步 ok、写后探针 ready、报告 ok；
  · 无 .wrp（runner 回失败）→ 步 failed 停链，**不得 ok**，且不产生 rollback gap；
  · Case 解析不到 → fail-closed，导出通道一次都不被调；
  · runner 谎报成功但没落盘 → 写后探针 missing 硬拦（不静默成功）；
  · dry-run 只判可导出性不落盘；无 .wrp 的 dry-run 是真实失败（数据层永不实跑综合）；
  · schema/校验边界：synthesis/output-dir 必填、context 文件存在性、output-dir 被文件占用、
    Case 身份无从解析；
  · 回滚面：export 零库写 ⇒ rollback_plan 记 no_db_writes 段，rollback_sequence 跳过、
    不算 gap。
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402
import mup_offline_export as moe  # noqa: E402
import mup_section_readiness as sr  # noqa: E402

HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}
SAMPLE_SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]
GUID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"


def _write_book(sheets: dict) -> Path:
    """sheets: {sheet: [row, ...]}；与 test_excel_build_gaps 同款（本文件独立不 import）。

    sheet 键按 parse_workbook 的 _norm_header 同款归一（下划线→连字符）：
    Excel 里写 export_result / export-result 都解析到同一张表。
    """
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, rows in sheets.items():
        key = sheet.strip().lower().replace("_", "-")
        ws = book.create_sheet(title=key)
        ws.append(HEADERS[key])
        for row in rows:
            ws.append(row)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    return Path(handle.name)


def _export_row(**kw):
    # sheet 键带连字符（parse_workbook 的 _norm_header 归一下划线→连字符）
    values = [None] * len(HEADERS["export-result"])
    for key, value in kw.items():
        values[HEADERS["export-result"].index(key)] = value
    return values


def _fake_rows(count=1):
    def _query_rows(db, sql):
        return [[str(count)]]
    return _query_rows


def _interface_runner(calls, written_sheets=("site",)):
    """假接口：成功并按真接口习惯把 rollback.sql 落进 work_dir（只给 sheet 面）。"""
    def _runner(script, command, work_dir):
        calls.append((script, list(command), Path(work_dir)))
        sheet = next((name for name in eb.SHEET_ORDER if name in script), "")
        work_dir.mkdir(parents=True, exist_ok=True)
        if not written_sheets or sheet in written_sheets:
            (work_dir / "rollback.sql").write_text(
                "SET NOCOUNT ON;\n-- rollback of %s\nCOMMIT;\n" % sheet, encoding="utf-8")
        return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                "code": "ok", "issues": [], "data": {}}
    return _runner


def _fixed_resolver(guid=GUID, note="resolved（桩）"):
    def _resolve(token, vault_root):
        return guid, note
    return _resolve


def _write_deliverables(out_dir: Path, name: str, synthesis: int,
                        corrupt_role: str = "", bad_manifest: str = "",
                        case: str = "") -> Path:
    """按 mup_offline_export.build_output_names 的同一命名口径写六件交付物（自洽 manifest）。

    corrupt_role：给指定产物追加 tampered 字节（sha256 漂移场景）；
    bad_manifest：非空时 manifest 落成坏 JSON（不可读场景）。
    """
    names = moe.build_output_names(name, synthesis)
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    for role in ("frequency", "turbulence", "production", "synthesis", "iec"):
        payload = ("{} bytes for {} #{}".format(role, name, synthesis)).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        if role == corrupt_role:
            payload += b" tampered"  # 磁盘字节变了，manifest 记的还是干净 sha → 不自洽
        path = out_dir / names[role]
        path.write_bytes(payload)
        outputs.append({"role": role, "path": str(path), "name": names[role],
                        "size": len(payload), "sha256": digest})
    manifest_path = out_dir / names["manifest"]
    if bad_manifest:
        manifest_path.write_text(bad_manifest, encoding="utf-8")
    else:
        payload = {"generator": "test-fake", "name": name, "synthesis": synthesis,
                   "outputs": outputs}
        if case:
            payload["case"] = case
        manifest_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return manifest_path


def _deliverable_runner(calls, mode="write"):
    """假导出通道：write=真落盘交付物（探针吃真文件）；claim_only=只回成功不落盘。"""
    def _runner(job):
        calls.append(dict(job))
        if mode == "claim_only":
            return {"ok": True, "exit_code": 0, "code": "export",
                    "message": "（谎报）五件套已生成", "files": {}}
        if job.get("dry_run"):
            return {"ok": True, "exit_code": 0, "code": "export",
                    "message": "dry-run：可导出性已核（桩），未落盘"}
        _write_deliverables(Path(job["output_dir"]), job["name"],
                            int(job["synthesis"]), case=str(job.get("case") or ""))
        return {"ok": True, "exit_code": 0, "code": "export",
                "message": "五件套+manifest 已生成（6 个文件）", "files": {}}
    return _runner


def _failing_runner(calls, message):
    def _runner(job):
        calls.append(dict(job))
        return {"ok": False, "exit_code": 2, "code": "export", "message": message}
    return _runner


def _run(workbook: Path, *, apply=True, export_runner=None, case_resolver=None,
         query_rows=None):
    calls: list = []
    report = eb.run_chain(workbook, "MUPLocalDb_x_verify", apply=apply,
                          out_dir=Path(tempfile.mkdtemp()),
                          query_rows=query_rows or _fake_rows(1),
                          runner=_interface_runner(calls),
                          export_runner=export_runner,
                          case_resolver=case_resolver or _fixed_resolver())
    return report, calls


class TestFileProbeRegistry(unittest.TestCase):
    """export_result_outputs：注册表形状与文件面三值语义。"""

    def test_probe_registered_as_file_kind(self):
        spec = sr.PROBES["export_result_outputs"]
        self.assertEqual(spec["kind"], "files")
        self.assertEqual(spec["owner"], "export_result")
        self.assertIsNone(spec["sql"], "文件探针不该有 SQL（DB 计数探不到文件面）")
        self.assertFalse(spec["gui_only"], "数据层写者已落地（mup_offline_export）")

    def test_without_params_is_unknown_never_missing(self):
        """预检等无行级上下文的调用：unknown（不拦），绝不把「判不了」报成「缺对象」。"""
        for params in (None, {}, {"output_dir": "", "name": "X", "synthesis": 2}):
            results = sr.run_probe(None, None, "export_result_outputs", None,
                                   params=params)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["status"], sr.STATUS_UNKNOWN, params)

    def test_ready_on_consistent_deliverables(self):
        out = Path(tempfile.mkdtemp())
        _write_deliverables(out, "DEMO (1)", 2)
        results = sr.run_probe(None, None, "export_result_outputs", None,
                               params={"output_dir": str(out), "name": "DEMO (1)",
                                       "synthesis": 2})
        self.assertEqual(results[0]["status"], sr.STATUS_READY, results[0]["boundary"])
        self.assertEqual(results[0]["count"], 6)

    def test_missing_when_a_file_is_absent(self):
        out = Path(tempfile.mkdtemp())
        _write_deliverables(out, "DEMO (1)", 2)
        (out / moe.build_output_names("DEMO (1)", 2)["iec"]).unlink()
        results = sr.run_probe(None, None, "export_result_outputs", None,
                               params={"output_dir": str(out), "name": "DEMO (1)",
                                       "synthesis": 2})
        self.assertEqual(results[0]["status"], sr.STATUS_MISSING)
        self.assertEqual(results[0]["count"], 5)
        self.assertIn(moe.build_output_names("DEMO (1)", 2)["iec"],
                      results[0]["boundary"])

    def test_sha256_drift_is_missing_not_unknown(self):
        """产物被改过 = 与 manifest 承诺矛盾的**可断言缺陷**：missing（硬拦），不是 unknown。"""
        out = Path(tempfile.mkdtemp())
        _write_deliverables(out, "DEMO (1)", 2, corrupt_role="production")
        results = sr.run_probe(None, None, "export_result_outputs", None,
                               params={"output_dir": str(out), "name": "DEMO (1)",
                                       "synthesis": 2})
        self.assertEqual(results[0]["status"], sr.STATUS_MISSING)
        self.assertIn("sha256 不自洽", results[0]["boundary"])

    def test_unreadable_manifest_is_missing(self):
        out = Path(tempfile.mkdtemp())
        _write_deliverables(out, "DEMO (1)", 2, bad_manifest="{not json")
        results = sr.run_probe(None, None, "export_result_outputs", None,
                               params={"output_dir": str(out), "name": "DEMO (1)",
                                       "synthesis": 2})
        self.assertEqual(results[0]["status"], sr.STATUS_MISSING)
        self.assertIn("manifest 不可读", results[0]["boundary"])

    def test_manifest_identity_mismatch_is_missing(self):
        out = Path(tempfile.mkdtemp())
        _write_deliverables(out, "DEMO (1)", 2)
        # 篡改 manifest 的身份字段：文件都在场，但 manifest 承诺的不是这一批
        manifest_path = out / moe.build_output_names("DEMO (1)", 2)["manifest"]
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload["name"] = "别的项目"
        manifest_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        results = sr.run_probe(None, None, "export_result_outputs", None,
                               params={"output_dir": str(out), "name": "DEMO (1)",
                                       "synthesis": 2})
        self.assertEqual(results[0]["status"], sr.STATUS_MISSING)
        self.assertIn("manifest.name", results[0]["boundary"])

    def test_manifest_case_mismatch_is_missing_when_case_given(self):
        """params 带 case 时的第二道身份锁：manifest.case 不符 → missing（P3-5）。"""
        out = Path(tempfile.mkdtemp())
        _write_deliverables(out, "DEMO (1)", 2, case=GUID)
        params = {"output_dir": str(out), "name": "DEMO (1)", "synthesis": 2,
                  "case": "00000000-0000-0000-0000-000000000000"}
        results = sr.run_probe(None, None, "export_result_outputs", None, params=params)
        self.assertEqual(results[0]["status"], sr.STATUS_MISSING)
        self.assertIn("manifest.case", results[0]["boundary"])
        params["case"] = GUID
        results = sr.run_probe(None, None, "export_result_outputs", None, params=params)
        self.assertEqual(results[0]["status"], sr.STATUS_READY, results[0]["boundary"])


class TestChainWiring(unittest.TestCase):
    """CHAIN/manifest/旧路径不回归。"""

    def test_chain_has_export_result_tail(self):
        self.assertEqual(eb.CHAIN[-1],
                         ("export-result", "export_result", "export_result_outputs"))
        self.assertTrue(all(item[1] for item in eb.CHAIN), "所有 sheet 都有板块归属")
        self.assertEqual(eb.SHEET_ORDER[-1], "export-result")

    def test_manifest_declares_export_result_contract(self):
        manifest = eb._load_manifest()
        spec = manifest["sections"]["export_result"]
        self.assertEqual(spec["readyProbe"], "none")
        self.assertEqual(spec["outputProbe"], "export_result_outputs")
        self.assertEqual(spec["dependsOn"], ["comprehensive"])
        self.assertIn("export_result_outputs", sr.PROBES)
        self.assertTrue(spec.get("note"), "readyProbe=none 的理由必须写在 manifest 里")

    def test_gui_binding_contract_not_polluted(self):
        """sections 键集合与流程绑定不变：GUI 白名单契约不因数据层接入而报致命。"""
        import mup_input_contract as nic

        raw = json.loads(eb.MANIFEST_PATH.read_text(encoding="utf-8"))
        gui_keys = ["terrain", "project", "weather", "turbine", "element", "cfd",
                    "comprehensive", "export_result"]
        self.assertEqual(sorted(raw["sections"]), sorted(gui_keys))
        self.assertEqual(nic.validate_chain_manifest(raw, str(eb.BASE_DIR),
                                                     section_keys=gui_keys), [])

    def test_workbook_without_export_sheet_still_runs_nine_steps(self):
        """旧路径不回归：没有 export_result sheet 的工作簿 → 该步 skipped，九步照跑。"""
        path = _write_book({"site": [SAMPLE_SITE]})
        report, calls = _run(path)
        self.assertTrue(report["ok"], report["stopped"])
        status = {s["sheet"]: s["status"] for s in report["steps"]}
        self.assertEqual(status["export-result"], "skipped")
        self.assertEqual([s for s in report["steps"] if s["status"] != "skipped"],
                         [s for s in report["steps"] if s["sheet"] == "site"])
        self.assertTrue(calls and "mup_site_import.py" in calls[0][0])


class TestExportResultStep(unittest.TestCase):
    """export_result 步的三态语义：ok / failed（不静默）/ skipped。"""

    def _book(self, **row_kw):
        # output-dir 每簿一个全新目录：默认按 Excel 目录还原会落到共享的系统临时根，
        # 上一次测试运行的交付物会污染「输出已存在/dry-run 未落盘」这类断言。
        kw = {"case": GUID, "synthesis": 2,
              "output-dir": str(Path(tempfile.mkdtemp()) / "04-WT输出")}
        kw.update(row_kw)
        row = _export_row(**kw)
        return _write_book({"site": [SAMPLE_SITE], "export_result": [row]})

    def test_with_deliverables_step_ok_and_probe_ready(self):
        calls: list = []
        path = self._book()
        out_root = Path(tempfile.mkdtemp())
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=out_root, query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls),
                              case_resolver=_fixed_resolver())
        self.assertTrue(report["ok"], report["stopped"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "ok", step.get("reason"))
        outputs = step["probes"]["output"]
        self.assertTrue(outputs)
        self.assertEqual({o["probe"] for o in outputs}, {"export_result_outputs"})
        self.assertTrue(all(o["status"] == "ready" and o["count"] == 6
                            for o in outputs), outputs)
        # 解析通道拿到的是行给的 case 列（GUID 直通），导出走 output-dir 列
        self.assertEqual(calls[0]["case"], GUID)
        self.assertTrue(calls[0]["output_dir"].endswith("04-WT输出"))
        self.assertFalse(calls[0]["dry_run"])
        # 交付物真的在磁盘上（相对路径按 Excel 目录还原）
        self.assertTrue((Path(calls[0]["output_dir"]) /
                         moe.build_output_names(GUID, 2)["manifest"]).is_file())

    def test_without_wrp_fails_closed_not_ok(self):
        """无 .wrp（runner 回失败）→ 步 failed 停链，报告不 ok，且不产生回滚缺口。"""
        calls: list = []
        path = self._book()
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_failing_runner(
                                  calls, "SYNTHESIS_FILES: no .wrp found for case=…"),
                              case_resolver=_fixed_resolver())
        self.assertFalse(report["ok"])
        self.assertIn("停链", report["stopped"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("导出失败", step["reason"])
        self.assertIn("no .wrp", step["reason"])
        self.assertEqual(report["rollback_gaps"], [],
                         "失败的导出没写库，不算回滚缺口")
        segments, _gaps = eb.rollback_sequence(report)
        self.assertNotIn("export-result", [s["sheet"] for s in segments])

    def test_unresolved_case_fails_before_export(self):
        calls: list = []
        path = self._book()
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls),
                              case_resolver=lambda token, vault:
                                  ("", "no LocalDB case matched 'X'"))
        self.assertFalse(report["ok"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("Case 身份解析失败", step["reason"])
        self.assertIn("case 列直接给 CaseGUID", step["reason"])
        self.assertEqual(calls, [], "解析不到 Case 就不该碰导出通道")

    def test_static_error_short_circuits_before_resolver(self):
        """P3-2：步内静态错误早退分支——不留 ok、不触解析/导出通道（直接调用锁住）。"""
        step = {"sheet": "export-result", "section": "export_result", "rows": 1,
                "status": "pending", "calls": [], "probes": {}}
        row = {"case": GUID, "site": None, "synthesis": 2, "output-dir": None,
               "name": None, "context": None, "overwrite": None, "_row": 2}
        hits: list = []

        def _resolver(*args, **kwargs):
            hits.append(("resolver", args, kwargs))
            return GUID, "stub"

        def _runner(*args, **kwargs):
            hits.append(("runner", args, kwargs))
            return {"ok": True}

        entries = eb._run_export_result_step(
            step, [row], db="MUPLocalDb_x_verify", apply=False, default_site=None,
            base_dirs=[Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())],
            vault_root=None, reader=_fake_rows(1),
            output_probe="export_result_outputs", call_index=0,
            export_runner=_runner, case_resolver=_resolver)
        self.assertEqual(step["status"], "failed")
        self.assertIn("output-dir 缺失", step["reason"])
        self.assertEqual(entries, [])
        self.assertEqual(hits, [], "静态错误不得触解析/导出通道")

    def test_multi_row_first_ok_second_fails_stops_with_two_segments(self):
        """P3-6：两行导出——第 1 行 ok、第 2 行失败 → 步 failed；两段 no_db_writes 都在。"""
        calls: list = []
        rows = [_export_row(case=GUID, synthesis=2,
                            **{"output-dir": str(Path(tempfile.mkdtemp()) / "a")}),
                _export_row(case=GUID, synthesis=2,
                            **{"output-dir": str(Path(tempfile.mkdtemp()) / "b")})]
        path = _write_book({"site": [SAMPLE_SITE], "export_result": rows})
        state = {"n": 0}

        def _runner(job):
            calls.append(dict(job))
            state["n"] += 1
            if state["n"] == 2:
                return {"ok": False, "exit_code": 2, "code": "export",
                        "message": "第二行失败（桩）"}
            _write_deliverables(Path(job["output_dir"]), job["name"],
                                int(job["synthesis"]), case=str(job.get("case") or ""))
            return {"ok": True, "exit_code": 0, "code": "export", "message": "ok"}

        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]), export_runner=_runner,
                              case_resolver=_fixed_resolver())
        self.assertFalse(report["ok"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertEqual(len(step["calls"]), 2)
        self.assertEqual([c["ok"] for c in step["calls"]], [True, False])
        segments = [item for item in report["rollback_plan"]
                    if item["sheet"] == "export-result"]
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[1]["order"], segments[0]["order"] + 1,
                         "两行导出按执行顺序连续编号")
        self.assertTrue(all(item["no_db_writes"] for item in segments))

    def test_runner_claiming_success_without_files_is_caught(self):
        """runner 谎报成功但没落盘 → 写后探针 missing 硬拦（不得 ok，不静默成功）。"""
        calls: list = []
        path = self._book()
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls, mode="claim_only"),
                              case_resolver=_fixed_resolver())
        self.assertFalse(report["ok"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("写后探针 missing", step["reason"])
        self.assertIn("缺导出产物", step["reason"])

    def test_sha256_drift_after_export_blocks_the_step(self):
        """产物与 manifest 不自洽（sha256 漂移）→ 同样硬拦。"""
        calls: list = []

        def _drifty_runner(job):
            calls.append(dict(job))
            _write_deliverables(Path(job["output_dir"]), job["name"],
                                int(job["synthesis"]), corrupt_role="frequency")
            return {"ok": True, "exit_code": 0, "code": "export", "message": "已生成"}

        path = self._book()
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_drifty_runner,
                              case_resolver=_fixed_resolver())
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("sha256 不自洽", step["reason"])

    def test_dry_run_checks_without_writing(self):
        calls: list = []
        path = self._book()
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls),
                              case_resolver=_fixed_resolver())
        self.assertTrue(report["ok"], report["stopped"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "ok")
        self.assertTrue(calls and calls[0]["dry_run"], "dry-run 必须带 dry_run 标记")
        self.assertNotIn("output", step["probes"], "dry-run 不跑写后探针")
        self.assertFalse((Path(calls[0]["output_dir"]) /
                          moe.build_output_names(GUID, 2)["manifest"]).exists(),
                         "dry-run 不落盘")

    def test_dry_run_without_wrp_is_a_genuine_failure(self):
        """dry-run 也必须如实报：数据层永不实跑综合，.wrp 缺位是真实失败，不是 expected-dry-run。"""
        path = self._book()
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_failing_runner([], "no .wrp found"),
                              case_resolver=_fixed_resolver())
        self.assertFalse(report["ok"])
        self.assertIn("dry-run 有 1 个真实失败步骤", report["stopped"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed", "不许降级成 expected-dry-run")

    def test_overwrite_conflict_predicts_apply_refusal_in_dry_run(self):
        """真实 dry-run 通道（export_runner=None）：输出已有同名件且未给 overwrite → 拦。"""
        vault = self._fake_vault(Path(tempfile.mkdtemp()))
        out_dir = Path(tempfile.mkdtemp()) / "04-WT输出"
        _write_deliverables(out_dir, GUID, 2)  # 模拟上次导出残留
        row = _export_row(case=GUID, synthesis=2, **{"output-dir": str(out_dir)})
        path = _write_book({"site": [SAMPLE_SITE], "export_result": [row]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              vault_root=str(vault), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=None, case_resolver=_fixed_resolver())
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("apply 将被拒绝", step["reason"])
        self.assertIn("overwrite", step["reason"])

    def _fake_vault(self, root: Path) -> Path:
        """假 vault：SYNTHESIS_FILES 里放一个只有文件名形状的 .wrp（discover_wrp 只 glob 不解析）。"""
        synth = root / "SYNTHESIS_FILES"
        synth.mkdir(parents=True, exist_ok=True)
        (synth / "{}_synthesis_2.wrp".format(GUID)).write_bytes(b"FAKE-WRP-NAME-ONLY")
        return root

    def test_real_dry_run_channel_reports_check_and_writes_nothing(self):
        """export_runner=None 走生产 dry-run 通道：假 vault 的 .wrp 名 + 命名/覆盖无冲突 → ok，不落盘。"""
        vault = self._fake_vault(Path(tempfile.mkdtemp()))
        out_dir = Path(tempfile.mkdtemp()) / "04-WT输出"
        row = _export_row(case=GUID, synthesis=2, **{"output-dir": str(out_dir)})
        path = _write_book({"site": [SAMPLE_SITE], "export_result": [row]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              vault_root=str(vault), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=None, case_resolver=_fixed_resolver())
        self.assertTrue(report["ok"], report["stopped"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "ok")
        self.assertIn("可导出性已核", step["calls"][0]["message"])
        self.assertIn("{}_synthesis_2.wrp".format(GUID), step["calls"][0]["message"])
        self.assertFalse((out_dir /
                          moe.build_output_names(GUID, 2)["manifest"]).exists(),
                         "dry-run 不落盘")

    def test_export_job_carries_vault_root_to_runner(self):
        """协调者复核回归：--vault-root 必须随 job 进执行通道（export_case/discover_wrp
        的 vault= 形参）；否则解析用副本 vault、取 .wrp 回落默认（生产）vault。"""
        vault = str(Path(tempfile.mkdtemp()))
        calls: list = []
        row = _export_row(case=GUID, synthesis=2,
                          **{"output-dir": str(Path(tempfile.mkdtemp()) / "out")})
        path = _write_book({"site": [SAMPLE_SITE], "export_result": [row]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()), vault_root=vault,
                              query_rows=_fake_rows(1), runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls),
                              case_resolver=_fixed_resolver())
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "ok", step.get("reason"))
        self.assertEqual(calls[0]["vault_root"], vault)
        self.assertEqual(step["calls"][0]["job"]["vault_root"], vault)

    def test_real_dry_run_honors_vault_root(self):
        """真实 dry-run 通道必须用给的副本 vault（空 vault → no .wrp 真实失败）。
        若通道忽略 vault_root 回落默认（生产）vault，本用例会误判 ok——回归锁。"""
        empty_vault = Path(tempfile.mkdtemp())
        (empty_vault / "SYNTHESIS_FILES").mkdir()  # 结构合法但没有任何 .wrp
        out_dir = Path(tempfile.mkdtemp()) / "04-WT输出"
        row = _export_row(case=GUID, synthesis=2, **{"output-dir": str(out_dir)})
        path = _write_book({"site": [SAMPLE_SITE], "export_result": [row]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              vault_root=str(empty_vault), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=None, case_resolver=_fixed_resolver())
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("no .wrp found", step["reason"])

    def test_overwrite_conflict_cleared_by_overwrite_flag(self):
        vault = self._fake_vault(Path(tempfile.mkdtemp()))
        out_dir = Path(tempfile.mkdtemp()) / "04-WT输出"
        _write_deliverables(out_dir, GUID, 2)
        row = _export_row(case=GUID, synthesis=2, overwrite=True,
                          **{"output-dir": str(out_dir)})
        path = _write_book({"site": [SAMPLE_SITE], "export_result": [row]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              vault_root=str(vault), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=None, case_resolver=_fixed_resolver())
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "ok", step.get("reason"))


class TestExportSchemaAndValidation(unittest.TestCase):
    """schema/静态校验边界：缺列、占用、context 文件、身份无从解析。"""

    def _validate(self, sheets):
        path = _write_book(sheets)
        tables, _, base_dirs = eb.parse_workbook(path)
        return eb.validate_tables(tables, base_dirs, query_rows=_fake_rows(1),
                                  db="MUPLocalDb_x_verify")

    def test_missing_synthesis_or_output_dir_is_static_error(self):
        for row in (_export_row(case=GUID),
                    _export_row(case=GUID, synthesis=2)):
            errors, _ = self._validate({"export_result": [row]})
            self.assertTrue(errors, "缺 synthesis/output-dir 必须静态拦：{}".format(row))

    def test_output_dir_occupied_by_a_file_is_error(self):
        occupied = Path(tempfile.mkdtemp()) / "occupied.txt"
        occupied.write_text("x", encoding="utf-8")
        row = _export_row(case=GUID, synthesis=2, **{"output-dir": str(occupied)})
        errors, _ = self._validate({"export_result": [row]})
        self.assertTrue([e for e in errors if "不是目录" in e], errors)

    def test_context_file_must_exist(self):
        row = _export_row(case=GUID, synthesis=2, **{"output-dir": "out"},
                          context="no_such_context.json")
        errors, _ = self._validate({"export_result": [row]})
        self.assertTrue([e for e in errors if "context" in e and "不存在" in e], errors)

    def test_identity_unresolvable_without_case_site_or_default(self):
        """case/site 都空 + site sheet 非单站点 → 静态拦（身份链无从解析）。"""
        two_sites = [list(SAMPLE_SITE), list(SAMPLE_SITE)]
        two_sites[0][0], two_sites[1][0] = "站A", "站B"
        row = _export_row(synthesis=2, **{"output-dir": "out"})
        errors, _ = self._validate({"site": two_sites, "export_result": [row]})
        self.assertTrue([e for e in errors if "Case 身份无法解析" in e], errors)

    def test_synthesis_must_be_positive(self):
        row = _export_row(case=GUID, synthesis=0, **{"output-dir": "out"})
        errors, _ = self._validate({"export_result": [row]})
        self.assertTrue([e for e in errors if "≥1" in e], errors)

    def test_site_column_does_not_probe_the_chain_db(self):
        """site 列是 Vault 身份令牌：不在 site sheet 也**不**按 --db 副本库的 Sites 拦。"""
        row = _export_row(site="VaultSideSite", synthesis=2, **{"output-dir": "out"})

        def _strict_rows(db, sql):
            raise AssertionError("export_result 的 site 列不该触发链上库探针：{}".format(sql))
        errors, _ = self._validate_with_rows({"export_result": [row]}, _strict_rows)
        self.assertEqual(errors, [], errors)

    def test_relative_output_dir_resolves_against_excel_dir_deterministically(self):
        """P2-1 回归锁：相对 output-dir 固定按 Excel 目录，不随目录是否存在漂移。"""
        excel_dir = Path(tempfile.mkdtemp())
        base_dirs = [excel_dir, Path(tempfile.mkdtemp())]  # 第二个基准模拟仓库根
        row = {"case": GUID, "site": None, "synthesis": 2, "_row": 2,
               "output-dir": "rel_out", "name": None, "context": None,
               "overwrite": None}
        job, err = eb._export_job_from_row(row, None, base_dirs)
        self.assertIsNone(err)
        expected = (excel_dir / "rel_out").resolve()
        self.assertEqual(Path(job["output_dir"]), expected)
        self.assertFalse(expected.exists(), "解析不得依赖目录是否存在")
        expected.mkdir()
        job2, _ = eb._export_job_from_row(row, None, base_dirs)
        self.assertEqual(Path(job2["output_dir"]), expected,
                         "目录建与不建必须落同一位置（漂移回归锁）")

    def test_name_with_path_separator_is_static_error(self):
        """P3-3：name 只能是文件名前缀，不允许写出 output-dir。"""
        for bad in ("..\\..\\escape", "a/b", "C:evil"):
            row = _export_row(case=GUID, synthesis=2, name=bad,
                              **{"output-dir": str(Path(tempfile.mkdtemp()) / "out")})
            errors, _ = self._validate({"export_result": [row]})
            self.assertTrue([e for e in errors if "name" in e and "文件名前缀" in e],
                            (bad, errors))

    def _validate_with_rows(self, sheets, query_rows):
        path = _write_book(sheets)
        tables, _, base_dirs = eb.parse_workbook(path)
        return eb.validate_tables(tables, base_dirs, query_rows=query_rows,
                                  db="MUPLocalDb_x_verify")


class TestExportRollbackFace(unittest.TestCase):
    """export 零库写：rollback_plan 记 no_db_writes 段，序列与 gap 语义都不被污染。"""

    def test_no_db_writes_segments_are_skipped_without_gaps(self):
        report = {"rollback_plan": [
            {"order": 1, "sheet": "site", "section": "project", "mode": "apply",
             "db": "x_verify", "sql_path": "site_rollback.sql",
             "exists": True, "interface_ok": True},
            {"order": 2, "sheet": "export_result", "section": "export_result",
             "mode": "apply", "db": "x_verify", "sql_path": None, "exists": False,
             "interface_ok": True, "no_db_writes": True,
             "undo_hint": "文件面产物：清理=删输出文件"},
        ], "rollback_gaps": []}
        segments, gaps = eb.rollback_sequence(report)
        self.assertEqual([s["sheet"] for s in segments], ["site"])
        self.assertEqual(gaps, [], "零库写不算「写了库却没有 rollback.sql」")

    def test_export_step_records_rollback_entry_even_when_ok(self):
        calls: list = []
        row = _export_row(case=GUID, synthesis=2,
                          **{"output-dir": str(Path(tempfile.mkdtemp()) / "04-WT输出")})
        path = _write_book({"site": [SAMPLE_SITE], "export_result": [row]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls),
                              case_resolver=_fixed_resolver())
        self.assertTrue(report["ok"], report["stopped"])
        export_segments = [item for item in report["rollback_plan"]
                           if item["sheet"] == "export-result"]
        self.assertEqual(len(export_segments), 1)
        self.assertTrue(export_segments[0]["no_db_writes"])
        self.assertIsNone(export_segments[0]["sql_path"])
        self.assertTrue(export_segments[0]["undo_hint"])
        self.assertEqual(report["rollback_gaps"], [])


if __name__ == "__main__":
    unittest.main()
