# encoding: utf-8
"""export-result 的服务器结果下载通道（server-result 列）契约测试。

分工：
  · 编排步（_run_export_result_step）先跑 fetch 通道，失败在导出通道之前停；
  · 默认导出通道（_default_export_runner）只消费 job["fetch"]，用下载到的
    .wrp 走 export_case(wrp_path=...)；
  · 默认 fetch 通道（_default_fetch_runner）：dry-run 只查
    WRAnalysisResultFiles 元数据；apply 调 mup_result_fetch.fetch_results。

全程零真实库、零真实宿主：读通道按 SQL 形状路由，host 调用被 mock。
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402
import mup_offline_export as moe  # noqa: E402

GUID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
WRA = "e40711f2-dec9-4171-a7da-91aade3bd364"
WRP_NAME = GUID + "_synthesis_2.wrp"
FILE_ID = "aebd5726-c8dd-41e6-b561-29768e9a94e5"


def _row(**kw):
    out = str(Path(tempfile.mkdtemp()) / "out")
    row = {"case": GUID, "site": None, "synthesis": 2, "output-dir": out,
           "name": "DEMO", "context": None, "overwrite": True, "_row": 2,
           "server-result": True}
    row.update(kw)
    return row


def _step():
    return {"sheet": "export-result", "section": "export_result", "rows": 1,
            "status": "pending", "calls": [], "probes": {}}


def _run_step(row, *, apply, fetch_runner=None, export_runner=None, out_dir=None):
    step = _step()
    entries = eb._run_export_result_step(
        step, [row], db="MUPDB_verify", apply=apply, default_site=None,
        base_dirs=[Path(tempfile.mkdtemp())], vault_root=None,
        reader=lambda db, sql: [], output_probe="export_result_outputs",
        call_index=0, export_runner=export_runner,
        case_resolver=lambda token, vault: (GUID, "stub"),
        fetch_runner=fetch_runner, out_dir=out_dir)
    return step, entries


def _write_deliverables(out_dir: Path, name: str, synthesis: int,
                        case: str = "") -> None:
    """按 build_output_names 的同一命名口径写六件交付物（写后探针吃真文件）。"""
    names = moe.build_output_names(name, synthesis)
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    for role in ("frequency", "turbulence", "production", "synthesis", "iec"):
        payload = ("{} bytes for {} #{}".format(role, name, synthesis)).encode("utf-8")
        path = out_dir / names[role]
        path.write_bytes(payload)
        outputs.append({"role": role, "path": str(path), "name": names[role],
                        "size": len(payload),
                        "sha256": hashlib.sha256(payload).hexdigest()})
    manifest = {"generator": "test-fake", "name": name, "synthesis": synthesis,
                "outputs": outputs}
    if case:
        manifest["case"] = case
    (out_dir / names["manifest"]).write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8")


def _receipt(dry_run=False):
    into = {"fileId": FILE_ID, "displayName": WRP_NAME,
            "remotePath": "SYNTHESIS_FILES\\" + WRP_NAME,
            "expectedSize": 887278, "remoteStatus": 0, "hash": "0" * 32,
            "sizeStatus": "match", "hashStatus": "match", "status": "ok",
            "error": ""}
    if not dry_run:
        into["localPath"] = str(Path(tempfile.mkdtemp()) / WRP_NAME)
    return {"ok": True, "exitCode": 0, "reason": "ready" if dry_run else "success",
            "wra": WRA, "files": [into], "warnings": [],
            "dryRun": dry_run}


class TestServerResultColumn(unittest.TestCase):
    def test_column_is_registered_as_bool(self):
        self.assertIn("server-result", eb.EXPORT_COLUMNS)
        col = eb.EXPORT_COLUMNS["server-result"]
        self.assertEqual(col["type"], "bool")
        self.assertFalse(col["required"])

    def test_job_carries_server_result_flag(self):
        job, error = eb._export_job_from_row(_row(), None, [Path(tempfile.mkdtemp())])
        self.assertIsNone(error)
        self.assertTrue(job["server_result"])
        job, error = eb._export_job_from_row(
            _row(**{"server-result": False}), None, [Path(tempfile.mkdtemp())])
        self.assertIsNone(error)
        self.assertFalse(job["server_result"])


class TestStepFetchWiring(unittest.TestCase):
    def test_fetch_failure_stops_before_export_runner(self):
        hits = []

        def _fetch(job, fetch_dir):
            hits.append(("fetch", job.get("dry_run"),
                         Path(fetch_dir).parent.name,
                         Path(fetch_dir).name))
            return {"ok": False, "exitCode": 2, "reason": "config_error",
                    "warnings": ["综合还没算完"], "files": []}

        def _runner(job):
            hits.append(("runner",))
            return {"ok": True}

        step, entries = _run_step(_row(), apply=True, fetch_runner=_fetch,
                                  export_runner=_runner)
        self.assertEqual(step["status"], "failed")
        self.assertIn("综合还没算完", step["reason"])
        self.assertEqual(hits[0][:3], ("fetch", False, "_server_fetch"),
                         "fetch 失败不得触导出通道")
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0][3].startswith("run-"),
                        "每行独立 fetch 目录，避免三条导出行共用回执")
        self.assertEqual(entries, [])

    def test_fetch_dir_lives_under_chain_out_dir(self):
        """2026-12-08 文件隔离：fetch 是导出中间件，落链路中间件目录（--out-dir），
        不落交付目录根，避免与 m1/m4/m10 综合结果混放。"""
        chain_out = Path(tempfile.mkdtemp()) / "04-WT输出" / "_链路中间"
        seen = []

        def _fetch(job, fetch_dir):
            seen.append(Path(fetch_dir))
            return {"ok": False, "exitCode": 2, "reason": "config_error",
                    "files": []}

        _run_step(_row(), apply=True, fetch_runner=_fetch, out_dir=chain_out)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].parent.parent, chain_out)
        self.assertEqual(seen[0].parent.name, "_server_fetch")

    def test_fetch_success_passes_receipt_to_runner_and_manifest_entry(self):
        seen = {}

        def _fetch(job, fetch_dir):
            return _receipt()

        def _runner(job):
            seen["fetch"] = job["fetch"]
            seen["server_result"] = job["server_result"]
            _write_deliverables(Path(job["output_dir"]), job["name"],
                                int(job["synthesis"]), case=str(job["case"]))
            return {"ok": True, "exit_code": 0, "code": "export",
                    "message": "导出成功"}

        step, entries = _run_step(_row(), apply=True, fetch_runner=_fetch,
                                  export_runner=_runner)
        self.assertEqual(step["status"], "ok")
        self.assertTrue(seen["server_result"])
        self.assertEqual(seen["fetch"]["wra"], WRA)
        self.assertEqual(len(entries), 1)
        self.assertEqual(step["calls"][0]["fetch"]["wra"], WRA)
        self.assertEqual(step["calls"][0]["fetch"]["files"][0]["displayName"],
                         WRP_NAME)
        self.assertTrue(step["calls"][0]["job"]["server_result"])

    def test_dry_run_fetch_receipt_drives_server_dry_run_message(self):
        calls = []

        def _fetch(job, fetch_dir):
            calls.append(job.get("dry_run"))
            return _receipt(dry_run=True)

        step, _ = _run_step(_row(), apply=False, fetch_runner=_fetch)
        self.assertEqual(calls, [True])
        self.assertEqual(step["status"], "ok", step.get("reason"))
        self.assertIn("服务器结果元数据可下载", step["calls"][0]["message"])
        self.assertIn("未真正验证 FTP 通道", step["calls"][0]["message"])
        self.assertIn(WRP_NAME, step["calls"][0]["message"])
        self.assertEqual(step["calls"][0]["fetch"]["dryRun"], True)


class TestDefaultFetchRunner(unittest.TestCase):
    @staticmethod
    def _query(rows):
        def _run(db, sql):
            if "WRAnalysisResultFiles" in sql:
                return [list(row) for row in rows]
            if "FROM dbo.WRAAnalysis w" in sql:
                return [[WRA]]
            raise AssertionError("未预期 SQL：{}".format(sql[:120]))
        return _run

    @staticmethod
    def _result_row():
        return [FILE_ID, WRP_NAME, "SYNTHESIS_FILES\\" + WRP_NAME,
                "887278", "0", "0" * 32]

    def test_dry_run_reads_metadata_only(self):
        job = {"case": GUID, "synthesis": 2, "dry_run": True,
               "db": "MUPDB", "reader": self._query([self._result_row()])}
        with mock.patch("mup_result_fetch.fetch_results") as fetch:
            receipt = eb._default_fetch_runner(job, Path(tempfile.mkdtemp()))
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["wra"], WRA)
        self.assertEqual(len(receipt["files"]), 1)
        self.assertFalse(fetch.called, "dry-run 不得拉起宿主")

    def test_dry_run_without_wrp_fails_closed(self):
        row = [FILE_ID, GUID + "_synthesis_2.wri",
               "SYNTHESIS_FILES\\x.wri", "100", "0", ""]
        job = {"case": GUID, "synthesis": 2, "dry_run": True,
               "db": "MUPDB", "reader": self._query([row])}
        receipt = eb._default_fetch_runner(job, Path(tempfile.mkdtemp()))
        self.assertFalse(receipt["ok"])
        self.assertTrue(any(".wrp" in warning for warning in receipt["warnings"]))

    def test_apply_calls_fetch_and_writes_receipt(self):
        fetch_dir = Path(tempfile.mkdtemp()) / "_server_fetch"
        canned = _receipt()
        job = {"case": GUID, "synthesis": 2, "dry_run": False,
               "db": "MUPDB", "reader": self._query([self._result_row()])}
        with mock.patch("mup_result_fetch.fetch_results",
                        return_value=canned) as fetch:
            receipt = eb._default_fetch_runner(job, fetch_dir)
        kwargs = fetch.call_args.kwargs
        self.assertEqual(kwargs["db"], "MUPDB")
        self.assertTrue(kwargs["wrp_only"])
        self.assertTrue(kwargs["overwrite"], "下载目录是缓存，覆盖由通道负责")
        self.assertEqual(kwargs["query"], job["reader"])
        self.assertEqual(receipt["receiptPath"],
                         str(fetch_dir / "fetch_receipt.json"))
        payload = json.loads((fetch_dir / "fetch_receipt.json").read_text(
            encoding="utf-8"))
        self.assertEqual(payload["wra"], WRA)

    def test_missing_wra_is_reported(self):
        job = {"case": GUID, "synthesis": 2, "dry_run": True,
               "db": "MUPDB", "reader": lambda db, sql: []}
        receipt = eb._default_fetch_runner(job, Path(tempfile.mkdtemp()))
        self.assertFalse(receipt["ok"])
        self.assertIn("找不到 WRAAnalysis", receipt["warnings"][0])


class _StubWrp:
    def wind_turbine_labels(self):
        return ["W1"]

    def render_gui_text(self, labels):
        return "FREQ\n"

    def render_turbulence_gui_text(self, labels):
        return "TURB\n"

    def render_production_gui_text(self, labels, kind="with_wake"):
        return "PROD\n"


class _StubGateReport:
    identity_ok = True
    format_ok = True
    freshness_checked = False
    freshness_ok = True
    reasons = []

    def to_dict(self):
        return {"stub": True}


class TestDefaultExportRunnerUsesFetchedWrp(unittest.TestCase):
    def test_export_case_receives_downloaded_wrp_path(self):
        fetch_dir = Path(tempfile.mkdtemp())
        wrp = fetch_dir / WRP_NAME
        wrp.write_bytes(b"NOT-A-REAL-WRP")
        out_dir = Path(tempfile.mkdtemp()) / "out"
        receipt = _receipt()
        receipt["files"][0]["localPath"] = str(wrp)
        job = {
            "case": GUID, "synthesis": 2, "name": "DEMO",
            "output_dir": str(out_dir), "context_path": None,
            "production_kind": "with_wake", "overwrite": True,
            "dry_run": False, "server_result": True, "fetch": receipt,
        }

        def _excel_stub(wrp_obj, ctx, out, prefix, include_iec=True):
            out = Path(out)
            synthesis = out / (prefix + "_synthesis.xlsx")
            iec = out / (prefix + "_iec.xlsx")
            synthesis.write_bytes(b"S")
            iec.write_bytes(b"I")
            return {"synthesis": synthesis, "iec": iec}

        with mock.patch.object(moe.expander, "open_wrp",
                               return_value=_StubWrp()) as open_wrp, \
             mock.patch.object(moe.expander, "verify_artifact",
                               return_value=_StubGateReport()), \
             mock.patch.object(moe.excel, "export_case",
                               side_effect=_excel_stub), \
             mock.patch("mup_context_db.build_context",
                        side_effect=RuntimeError("no db in this test")):
            result = eb._default_export_runner(job)

        self.assertTrue(result["ok"], result.get("message"))
        open_wrp.assert_called_once_with(wrp)
        self.assertEqual(result["fetch"]["wra"], WRA)
        self.assertEqual(result["fetch"]["files"][0]["localPath"], str(wrp))
        self.assertIn("服务器结果", result["message"])

    def test_server_row_without_fetch_result_refuses(self):
        job = {"case": GUID, "synthesis": 2, "name": "DEMO",
               "output_dir": str(Path(tempfile.mkdtemp()) / "out"),
               "context_path": None, "production_kind": "with_wake",
               "overwrite": True, "dry_run": False, "server_result": True}
        result = eb._default_export_runner(job)
        self.assertFalse(result["ok"])
        self.assertIn("缺少 fetch 结果", result["message"])

    def test_pick_fetched_wrp_uses_synthesis_suffix(self):
        receipt = {"files": [
            {"status": "ok", "localPath": "C:/x/a_synthesis_3.wrp"},
            {"status": "ok", "localPath": "C:/x/a_synthesis_2.wrp"},
            {"status": "failed", "localPath": "C:/x/a_synthesis_2.wrp"},
        ]}
        self.assertEqual(eb._pick_fetched_wrp(receipt, 2).name,
                         "a_synthesis_2.wrp")
        receipt = {"files": [
            {"status": "ok", "localPath": "C:/x/a_synthesis_2.wrp"},
            {"status": "ok", "localPath": "C:/x/b_synthesis_2.wrp"},
        ]}
        with self.assertRaises(ValueError):
            eb._pick_fetched_wrp(receipt, 2)


class TestStaleUnselectedArtifacts(unittest.TestCase):
    """产物选择收窄后，旧选择留下的文件必须在报告里点名，不能冒充本次结果。"""

    def test_unselected_existing_product_is_reported(self):
        from types import SimpleNamespace

        out = Path(tempfile.mkdtemp()) / "out"
        out.mkdir()
        names = moe.build_output_names("DEMO", 2)
        (out / names["frequency"]).write_bytes(b"old-frequency")
        (out / names["production"]).write_bytes(b"old-production")
        job = {"case": GUID, "synthesis": 2, "name": "DEMO",
               "output_dir": str(out), "context_path": None,
               "production_kind": "with_wake", "overwrite": True,
               "dry_run": False, "server_result": False,
               "products": ["excel", "iec"]}
        fake = SimpleNamespace(
            warnings=[],
            files={"synthesis": out / names["synthesis"],
                   "iec": out / names["iec"],
                   "manifest": out / names["manifest"]})
        with mock.patch.object(moe, "export_case", return_value=fake), \
             mock.patch("mup_context_db.build_context",
                        side_effect=RuntimeError("no db in this test")):
            receipt = eb._default_export_runner(job)
        self.assertTrue(receipt["ok"], receipt.get("message"))
        text = "；".join(receipt["warnings"])
        self.assertIn("未选择的旧产物", text)
        self.assertIn(names["frequency"], text)
        self.assertIn(names["production"], text)
        self.assertNotIn(names["synthesis"], text)

    def test_step_warnings_are_forwarded_to_report(self):
        sink = []

        def _runner(job):
            return {"ok": True, "exit_code": 0, "code": "export",
                    "message": "导出成功", "warnings": ["旧产物还在"]}

        step = _step()
        eb._run_export_result_step(
            step, [_row(**{"server-result": False})], db="MUPDB_verify",
            apply=False, default_site=None,
            base_dirs=[Path(tempfile.mkdtemp())], vault_root=None,
            reader=lambda db, sql: [], output_probe="export_result_outputs",
            call_index=0, export_runner=_runner,
            case_resolver=lambda token, vault: (GUID, "stub"),
            warnings_sink=sink)
        self.assertEqual(step["status"], "ok")
        self.assertTrue(any("旧产物还在" in line for line in sink), sink)


class TestExportPrecheckFileIsolation(unittest.TestCase):
    """2026-12-08 用户口径：链路中间件与 m1/m4/m10 不得混放；预检要说清楚。"""

    @staticmethod
    def _precheck(rows, out_dir):
        return eb._export_step_precheck(
            rows, db="MUPDB_verify", vault_root=None, out_dir=Path(out_dir),
            apply=False, default_site=None,
            base_dirs=[Path(tempfile.mkdtemp())],
            allow_production_vault_readonly=False, page_empty=False)

    def test_warns_when_export_dir_equals_chain_out_dir(self):
        out = tempfile.mkdtemp()
        report = self._precheck([_row(**{"output-dir": out})], out)
        checks = [c for c in report["checks"] if c.get("name") == "file-isolation"]
        self.assertEqual(len(checks), 1)
        self.assertIsNone(checks[0]["ok"], "混放是提示，不是链失败")
        self.assertIn("混放", checks[0]["detail"])
        self.assertTrue(any("混放" in note for note in report["notes"]))

    def test_no_warning_when_export_dir_separated(self):
        out = tempfile.mkdtemp()
        deliver = tempfile.mkdtemp()
        report = self._precheck([_row(**{"output-dir": deliver})], out)
        checks = [c for c in report["checks"] if c.get("name") == "file-isolation"]
        self.assertEqual(checks, [])


class TestPickFetchedWrm(unittest.TestCase):
    """复核 P1-2：.wrm 选择必须校验综合号，多份/错综合都不得静默使用。"""

    @staticmethod
    def _receipt(*names):
        return {"ok": True, "files": [
            {"status": "ok", "localPath": str(Path(tempfile.mkdtemp()) / name)}
            for name in names
        ]}

    def test_single_matching_synthesis_is_selected(self):
        path, note = eb._pick_fetched_wrm(self._receipt("case_map_4.wrm"), 4)
        self.assertIsNotNone(path)
        self.assertEqual(note, "")

    def test_wrong_synthesis_is_rejected(self):
        path, note = eb._pick_fetched_wrm(self._receipt("case_map_3.wrm"), 4)
        self.assertIsNone(path)
        self.assertIn("不一致", note)

    def test_multiple_matching_synthesis_is_rejected(self):
        path, note = eb._pick_fetched_wrm(
            self._receipt("a_map_4.wrm", "b_map_4.wrm"), 4)
        self.assertIsNone(path)
        self.assertIn("多份", note)

    def test_missing_wrm_degrades_with_note(self):
        path, note = eb._pick_fetched_wrm({"ok": True, "files": []}, 4)
        self.assertIsNone(path)
        self.assertIn(".wrm", note)


if __name__ == "__main__":
    unittest.main()
