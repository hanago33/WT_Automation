# encoding: utf-8
"""export_result 板块接入离线导出（数据层，2026-11-08）契约测试。

全程 mock：Case 解析走注入的 case_resolver，导出执行走注入的 export_runner，
探针读通道走注入的 query_rows——**不连库、不读真实 Vault、不起子进程、不触 GUI/HASP**。
文件面探针（export_result_outputs）是唯一吃真实磁盘的部分：交付件由测试按
mup_offline_export.build_output_names 的同一命名口径写到 tmp_path。

覆盖（任务 F 验收面 + 2026-11-08 P3 收尾）：
  · 有 .wrp（runner 落盘五件套+manifest）→ 步 ok、写后探针 ready、报告 ok；
  · 无 .wrp（runner 回失败）→ 步 failed 停链，**不得 ok**，且不产生 rollback gap；
  · Case 解析不到 → fail-closed，导出通道一次都不被调；
  · runner 谎报成功但没落盘 → 写后探针 missing 硬拦（不静默成功）；
  · dry-run 只判可导出性不落盘；无 .wrp 的 dry-run 是真实失败（数据层永不实跑综合）；
  · schema/校验边界：synthesis/output-dir 必填、context 文件存在性、output-dir 被文件占用、
    Case 身份无从解析；
  · 回滚面：export 零库写 ⇒ rollback_plan 记 no_db_writes 段，rollback_sequence 跳过、
    不算 gap；
  · P3-R1 写后探针 unknown 的 step.reason 留痕；P3-R2 name 净化在 _export_job_from_row
    直调面同样生效；P3-4 探针走公开 sha256_file、角色集合漂移显式 missing；
    P3-7 export_case 中途失败回删本次新建产物；P3-8 覆盖冲突集含 manifest；
    P3-9 --vault-root 指向生产 vault 时 export 步 fail-closed。
"""
import contextlib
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


def _ok_sql(db, sql):
    """回滚执行桩：自动回滚路径不得连真实库。"""
    return {"ok": True, "exit_code": 0, "message": ""}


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
                        case: str = "", skip_roles: tuple = ()) -> Path:
    """按 mup_offline_export.build_output_names 的同一命名口径写六件交付物（自洽 manifest）。

    corrupt_role：给指定产物追加 tampered 字节（sha256 漂移场景）；
    bad_manifest：非空时 manifest 落成坏 JSON（不可读场景）；
    skip_roles：不写这些角色（模拟导出通道按数据面事实跳过某件产物）。
    """
    names = moe.build_output_names(name, synthesis)
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    for role in ("frequency", "turbulence", "production", "synthesis", "iec"):
        if role in skip_roles:
            continue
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


def _skip_iec_runner(calls):
    """假导出通道：综合没算 IEC，实际只交付 excel（回执按实际产物报）。"""
    def _runner(job):
        calls.append(dict(job))
        out = Path(job["output_dir"])
        _write_deliverables(out, job["name"], int(job["synthesis"]),
                            case=str(job.get("case") or ""),
                            skip_roles=("iec", "frequency", "turbulence", "production"))
        return {"ok": True, "exit_code": 0, "code": "export",
                "message": "导出总表成功；IEC 未计算，已跳过（桩）", "files": {},
                "products": ["excel"], "skipped_products": ["iec"]}
    return _runner


def _failing_runner(calls, message):
    def _runner(job):
        calls.append(dict(job))
        return {"ok": False, "exit_code": 2, "code": "export", "message": message}
    return _runner


class _StubWrp:
    """export_case 门禁桩（P3-7 用）：不读真实 Vault，渲染面给固定小载荷。"""

    def wind_turbine_labels(self):
        return ["W1"]

    def render_gui_text(self, labels):
        return "FREQ,PAYLOAD\n"

    def render_turbulence_gui_text(self, labels):
        return "TURB,PAYLOAD\n"

    def render_production_gui_text(self, labels, kind="with_wake"):
        return "PROD,PAYLOAD\n"


class _StubGateReport:
    """三道门全过的假 verify_artifact 报告（identity/format ok，freshness 不评）。"""

    identity_ok = True
    format_ok = True
    freshness_checked = False
    freshness_ok = True
    reasons: list = []

    def to_dict(self):
        return {"stub": True}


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

    def test_role_set_drift_is_missing_not_silent_unknown(self):
        """P3-4：build_output_names 角色集合漂移 → 显式 missing（fail-closed），
        不再被 run_probe 兜成 unknown 放行，也不得误报 ready。"""
        out = Path(tempfile.mkdtemp())
        _write_deliverables(out, "DEMO (1)", 2)
        real_build = moe.build_output_names

        def _drifted(name, synthesis):
            names = dict(real_build(name, synthesis))
            names.pop("synthesis")  # 模拟命名规则丢掉一个角色
            return names

        with mock.patch.object(moe, "build_output_names", _drifted):
            results = sr.run_probe(None, None, "export_result_outputs", None,
                                   params={"output_dir": str(out), "name": "DEMO (1)",
                                           "synthesis": 2})
        self.assertEqual(results[0]["status"], sr.STATUS_MISSING, results[0]["boundary"])
        self.assertIn("role=synthesis", results[0]["boundary"])
        self.assertIn("漂移", results[0]["boundary"])

    def test_probe_verifies_digests_through_public_face(self):
        """P3-4：sha256 对账走公开 sha256_file——若探针仍依赖私有 _sha256，把它换成
        假摘要桩后对账必然漂移（missing），本用例即红。"""
        out = Path(tempfile.mkdtemp())
        _write_deliverables(out, "DEMO (1)", 2)
        with mock.patch.object(moe, "_sha256", lambda *a, **k: "deadbeef" * 8):
            results = sr.run_probe(None, None, "export_result_outputs", None,
                                   params={"output_dir": str(out), "name": "DEMO (1)",
                                           "synthesis": 2})
        self.assertEqual(results[0]["status"], sr.STATUS_READY, results[0]["boundary"])


class TestChainWiring(unittest.TestCase):
    """CHAIN/manifest/旧路径不回归。"""

    def test_chain_has_export_result_tail(self):
        self.assertEqual(eb.CHAIN[-1],
                         ("export-result", "export_result", "export_result_outputs"))
        # 2026-11-10：curtailment / large-park 是数据层独有的两步，section=None 是显式
        # 契约（manifest 是数据文件、本轮不改，GUI 也没有它们的板块键）；2026-11-24
        # 的 config 步同理（只建用户自定义元素配置）。其余都必须有板块归属——
        # export_result 仍在链尾，导出步的语义没被新步挤掉。
        self.assertTrue(all(item[1] for item in eb.CHAIN
                            if item[0] not in {"config", "curtailment", "large-park"}),
                        "所有 sheet 都有板块归属")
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

    def test_iec_skip_is_graded_by_actual_products_not_requested(self):
        """请求 excel,iec 但综合没算 IEC：回执/探针按实际产物（excel）核，不误报缺 IEC。"""
        calls: list = []
        path = self._book(products="excel,iec")
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_skip_iec_runner(calls),
                              case_resolver=_fixed_resolver())
        self.assertTrue(report["ok"], report["stopped"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "ok", step.get("reason"))
        entry = step["calls"][0]
        self.assertEqual(entry["job"]["products"], ["excel", "iec"])  # 请求清单不变
        self.assertEqual(entry["products_produced"], ["excel"])       # 实际交付
        self.assertEqual(entry["products_skipped"], ["iec"])
        outputs = step["probes"]["output"]
        self.assertTrue(all(o["status"] == "ready" and o["count"] == 2
                            for o in outputs), outputs)  # excel 总表 + manifest

    def test_without_wrp_fails_closed_not_ok(self):
        """无 .wrp（runner 回失败）→ 步 failed 停链，报告不 ok，且不产生回滚缺口。"""
        calls: list = []
        path = self._book()
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_failing_runner(
                                  calls, "SYNTHESIS_FILES: no .wrp found for case=…"),
                              case_resolver=_fixed_resolver(), sql_runner=_ok_sql)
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
                                  ("", "no LocalDB case matched 'X'"),
                              sql_runner=_ok_sql)
        self.assertFalse(report["ok"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("Case 身份解析失败", step["reason"])
        self.assertIn("case 列直接给 CaseGUID", step["reason"])
        self.assertEqual(calls, [], "解析不到 Case 就不该碰导出通道")

    def test_unresolved_declared_site_is_expected_dry_run(self):
        """dry-run 不写库：新建站的 Case 尚不存在，但 site 页会在 apply 时创建它。

        令牌命中工作簿 site 页声明的站点名 ⇒ expected-dry-run（不是真实失败）；
        导出通道一次都不被调，避免把链判死。
        """
        calls: list = []
        path = self._book(case="样例站")
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls),
                              case_resolver=lambda token, vault:
                                  ("", "no case matched '样例站'"),
                              sql_runner=_ok_sql)
        self.assertTrue(report["ok"], report["stopped"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "expected-dry-run", step.get("reason"))
        self.assertIn("site 页", step["reason"])
        self.assertIn("apply", step["reason"])
        self.assertEqual(calls, [], "dry-run 解析不到 Case 就不该碰导出通道")

    def test_unresolved_declared_site_still_fails_on_apply(self):
        """apply 不得降级：site 步没建成/名字拼错时，导出仍 fail-closed。"""
        calls: list = []
        path = self._book(case="样例站")
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls),
                              case_resolver=lambda token, vault:
                                  ("", "no case matched '样例站'"),
                              sql_runner=_ok_sql)
        self.assertFalse(report["ok"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("Case 身份解析失败", step["reason"])
        self.assertEqual(calls, [], "apply 解析不到 Case 也必须停链")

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
                              case_resolver=_fixed_resolver(), sql_runner=_ok_sql)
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
                              case_resolver=_fixed_resolver(), sql_runner=_ok_sql)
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
                                int(job["synthesis"]), corrupt_role="frequency",
                                case=str(job.get("case") or ""))
            return {"ok": True, "exit_code": 0, "code": "export", "message": "已生成"}

        path = self._book()
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                              runner=_interface_runner([]),
                              export_runner=_drifty_runner,
                              case_resolver=_fixed_resolver(), sql_runner=_ok_sql)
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

    def test_probe_unknown_keeps_step_ok_and_persists_reason(self):
        """P3-R1（M10 回归锁）：写后探针 unknown → 步仍 ok，但 step.reason 必须留痕
        （此前只记在 calls[].probe_unknown，报告顶层看不见）。"""
        calls: list = []
        path = self._book()
        real_run_probe = sr.run_probe

        def _force_unknown(query_rows, db, name, site_name=None, params=None,
                           skip_soft=False):
            # 2026-12-01：步前 ready 预检传 skip_soft=True，桩要原样转发。
            hits = real_run_probe(query_rows, db, name, site_name, params,
                                  skip_soft=skip_soft)
            for hit in hits:
                if hit["probe"] == "export_result_outputs":
                    hit["status"] = sr.STATUS_UNKNOWN
                    hit["boundary"] = "（桩）文件探针判不了"
            return hits

        with mock.patch.object(sr, "run_probe", _force_unknown):
            report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                                  out_dir=Path(tempfile.mkdtemp()), query_rows=_fake_rows(1),
                                  runner=_interface_runner([]),
                                  export_runner=_deliverable_runner(calls),
                                  case_resolver=_fixed_resolver())
        self.assertTrue(report["ok"], report["stopped"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "ok")
        self.assertIn("写后探针 unknown", step.get("reason", ""), "unknown 不拦但必须留痕")
        self.assertIn("（桩）文件探针判不了", step.get("reason", ""))

    def test_direct_step_rejects_path_like_name_before_resolver(self):
        """P3-R2：直调 _run_export_result_step 时坏 name 也在解析/导出通道前 fail-closed
        （validate_tables 的净化拦不到直调面，_export_job_from_row 必须再判一次）。"""
        step = {"sheet": "export-result", "section": "export_result", "rows": 1,
                "status": "pending", "calls": [], "probes": {}}
        row = {"case": GUID, "site": None, "synthesis": 2, "_row": 2,
               "output-dir": str(Path(tempfile.mkdtemp()) / "out"),
               "name": "..\\..\\escape", "context": None, "overwrite": None}
        hits: list = []
        entries = eb._run_export_result_step(
            step, [row], db="MUPLocalDb_x_verify", apply=True, default_site=None,
            base_dirs=[Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())],
            vault_root=None, reader=_fake_rows(1),
            output_probe="export_result_outputs", call_index=0,
            export_runner=lambda job: (hits.append(("runner", job)) or {"ok": True}),
            case_resolver=lambda token, vault:
                (hits.append(("resolver", token)) or (GUID, "stub")))
        self.assertEqual(step["status"], "failed")
        self.assertIn("文件名前缀", step["reason"])
        self.assertEqual(entries, [])
        self.assertEqual(hits, [], "name 静态错误不得触解析/导出通道")

    def test_vault_root_at_production_vault_is_refused(self):
        """P3-9：--vault-root 指向生产 vault → export 步 fail-closed（apply/dry-run 同拒），
        解析/导出通道零调用。"""
        prod = Path(tempfile.mkdtemp()) / "prod_vault"
        (prod / "SYNTHESIS_FILES").mkdir(parents=True)
        for apply in (True, False):
            with self.subTest(apply=apply):
                calls: list = []
                row = _export_row(case=GUID, synthesis=2,
                                  **{"output-dir": str(Path(tempfile.mkdtemp()) / "out")})
                path = _write_book({"site": [SAMPLE_SITE], "export_result": [row]})
                with mock.patch.object(eb, "_production_vault_root", return_value=prod):
                    report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=apply,
                                          out_dir=Path(tempfile.mkdtemp()),
                                          vault_root=str(prod), query_rows=_fake_rows(1),
                                          runner=_interface_runner([]),
                                          export_runner=_deliverable_runner(calls),
                                          case_resolver=_fixed_resolver(),
                                          sql_runner=_ok_sql)
                self.assertFalse(report["ok"])
                step = next(s for s in report["steps"] if s["sheet"] == "export-result")
                self.assertEqual(step["status"], "failed")
                self.assertIn("生产 vault", step["reason"])
                self.assertIn("--allow-production-vault-readonly", step["reason"])
                self.assertEqual(calls, [], "守卫命中时解析/导出通道都不该被调")

    def test_allow_production_vault_readonly_flag_restores_export(self):
        """P3-9 对照：显式 allow_production_vault_readonly=True → 只读导出照常放行。"""
        calls: list = []
        prod = Path(tempfile.mkdtemp()) / "prod_vault"
        (prod / "SYNTHESIS_FILES").mkdir(parents=True)
        row = _export_row(case=GUID, synthesis=2,
                          **{"output-dir": str(Path(tempfile.mkdtemp()) / "out")})
        path = _write_book({"site": [SAMPLE_SITE], "export_result": [row]})
        with mock.patch.object(eb, "_production_vault_root", return_value=prod):
            report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                                  out_dir=Path(tempfile.mkdtemp()), vault_root=str(prod),
                                  query_rows=_fake_rows(1), runner=_interface_runner([]),
                                  export_runner=_deliverable_runner(calls),
                                  case_resolver=_fixed_resolver(),
                                  allow_production_vault_readonly=True)
        self.assertTrue(report["ok"], report["stopped"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "ok", step.get("reason"))
        self.assertEqual(len(calls), 1)

    def test_dry_run_flags_manifest_only_leftover(self):
        """P3-8：输出目录只剩旧 manifest 时，dry-run 预检也要报「apply 将被拒绝」
        （apply 侧同款判据见 TestExportCaseFailClosed）。"""
        vault = self._fake_vault(Path(tempfile.mkdtemp()))
        out_dir = Path(tempfile.mkdtemp()) / "04-WT输出"
        out_dir.mkdir(parents=True)
        (out_dir / moe.build_output_names(GUID, 2)["manifest"]).write_text(
            '{"stale": true}', encoding="utf-8")
        row = _export_row(case=GUID, synthesis=2, **{"output-dir": str(out_dir)})
        path = _write_book({"site": [SAMPLE_SITE], "export_result": [row]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()), vault_root=str(vault),
                              query_rows=_fake_rows(1), runner=_interface_runner([]),
                              export_runner=None, case_resolver=_fixed_resolver())
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("apply 将被拒绝", step["reason"])
        self.assertIn("offline_manifest", step["reason"])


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

    def test_windows_illegal_name_chars_are_static_errors(self):
        """`* ? " < > |` 旧判据放行，写盘时才炸（写完全部库对象后回滚）。"""
        bad_names = ('a*b', 'a?b', 'a"b', "a<b", "a>b", "a|b")
        for bad in bad_names:
            row = _export_row(case=GUID, synthesis=2, name=bad,
                              **{"output-dir": str(Path(tempfile.mkdtemp()) / "out")})
            errors, _ = self._validate({"export_result": [row]})
            self.assertTrue(
                [e for e in errors if "name" in e and "非法字符" in e],
                (bad, errors))
            direct = {"case": GUID, "site": None, "synthesis": 2, "_row": 2,
                      "output-dir": str(Path(tempfile.mkdtemp()) / "out"),
                      "name": bad, "context": None, "overwrite": None}
            job, err = eb._export_job_from_row(
                direct, None, [Path(tempfile.mkdtemp())])
            self.assertEqual(job, {}, bad)
            self.assertIn("文件名前缀", err or "", bad)
        # name 列留空时生效名=case/site 令牌：坏令牌同样要在写库前拦住。
        token_row = _export_row(site="bad|site", synthesis=2,
                                **{"output-dir": str(Path(tempfile.mkdtemp()) / "out")})
        errors, _ = self._validate({"export_result": [token_row]})
        self.assertTrue(
            [e for e in errors if "文件名前缀" in e and "case/site" in e], errors)
        job, err = eb._export_job_from_row(
            {"case": "bad|site", "site": None, "synthesis": 2, "_row": 2,
             "output-dir": str(Path(tempfile.mkdtemp()) / "out"),
             "name": None, "context": None, "overwrite": None},
            None, [Path(tempfile.mkdtemp())])
        self.assertEqual(job, {})
        self.assertIn("文件名前缀", err or "")

    def test_direct_job_build_rejects_path_like_name(self):
        """P3-R2：name 净化下沉到 _export_job_from_row——直调（不经 validate_tables）
        也 fail-closed，判据同款；正常名与缺省名（=解析令牌）不受影响。"""
        base_dirs = [Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())]
        # 判据与 validate_tables 同款：命名 owner output_prefix_error（路径分隔符/冒号/
        # Windows 非法字符/控制字符/首尾空白）。
        # 裸 "." / ".." 是合法文件名前缀（产物如 .._WRA2_….txt，不出目录），不拦。
        for bad in ("..\\..\\escape", "a/b", "C:evil"):
            row = {"case": GUID, "site": None, "synthesis": 2, "_row": 2,
                   "output-dir": str(Path(tempfile.mkdtemp()) / "out"),
                   "name": bad, "context": None, "overwrite": None}
            job, err = eb._export_job_from_row(row, None, base_dirs)
            self.assertEqual(job, {}, bad)
            self.assertIn("文件名前缀", err or "", bad)
        row = {"case": GUID, "site": None, "synthesis": 2, "_row": 2,
               "output-dir": str(Path(tempfile.mkdtemp()) / "out"),
               "name": None, "context": None, "overwrite": None}
        job, err = eb._export_job_from_row(row, None, base_dirs)
        self.assertIsNone(err)
        self.assertEqual(job["name"], GUID)

    def _validate_with_rows(self, sheets, query_rows):
        path = _write_book(sheets)
        tables, _, base_dirs = eb.parse_workbook(path)
        return eb.validate_tables(tables, base_dirs, query_rows=query_rows,
                                  db="MUPLocalDb_x_verify")


class TestExportCaseFailClosed(unittest.TestCase):
    """P3-7/P3-8：mup_offline_export.export_case 本体的覆盖冲突集与失败回删语义。

    .wrp 解析与门禁全部打桩（expander.open_wrp / verify_artifact → 桩），不读真实
    Vault；构表阶段（excel.export_case）行为按用例注入。覆盖冲突用例无需打桩：
    冲突检查先于 .wrp 解析，junk .wrp 就够用。
    """

    def _junk_wrp(self, root: Path) -> Path:
        wrp = root / "junk_synthesis_2.wrp"
        wrp.write_bytes(b"NOT-A-REAL-WRP")
        return wrp

    def _stub_core(self, excel_side_effect=None):
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(moe.expander, "open_wrp",
                                              return_value=_StubWrp()))
        stack.enter_context(mock.patch.object(moe.expander, "verify_artifact",
                                              return_value=_StubGateReport()))
        stack.enter_context(mock.patch.object(moe.excel, "export_case",
                                              side_effect=excel_side_effect))
        return stack

    def test_manifest_only_leftover_blocks_without_overwrite(self):
        """P3-8：冲突集含 manifest 本身——只有旧 manifest 的目录不得被静默覆盖。"""
        out = Path(tempfile.mkdtemp())
        old_manifest = out / moe.build_output_names("X", 2)["manifest"]
        old_manifest.write_text('{"old": true}', encoding="utf-8")
        with self.assertRaises(moe.OfflineExportError) as cm:
            moe.export_case(out, wrp_path=self._junk_wrp(Path(tempfile.mkdtemp())),
                            synthesis=2, name="X")
        self.assertIn("refusing to overwrite", str(cm.exception))
        self.assertIn(old_manifest.name, str(cm.exception))
        self.assertEqual(old_manifest.read_text(encoding="utf-8"), '{"old": true}')

    def test_overwrite_flag_gets_past_conflicts_to_wrp_gate(self):
        """P3-8 对照：overwrite=true 不再被冲突集拦（走到 .wrp 解析才失败）。"""
        out = Path(tempfile.mkdtemp())
        (out / moe.build_output_names("X", 2)["manifest"]).write_text('{"old": true}',
                                                                     encoding="utf-8")
        with self.assertRaises(Exception) as cm:
            moe.export_case(out, wrp_path=self._junk_wrp(Path(tempfile.mkdtemp())),
                            synthesis=2, name="X", overwrite=True)
        self.assertNotIn("refusing to overwrite", str(cm.exception))

    def test_excel_phase_failure_sweeps_this_run_files(self):
        """P3-7：构表阶段抛错（synthesis 已写、IEC 没写）→ 本次新建产物全部回删，
        输出目录不残留半套；错误消息如实带上原始异常与回删清单。"""
        out = Path(tempfile.mkdtemp()) / "out"

        def _boom(wrp, ctx, out_dir, prefix, **kwargs):
            (Path(out_dir) / (prefix + ".xlsx")).write_bytes(b"PARTIAL")
            raise RuntimeError("构表阶段爆炸（注入）")

        with self._stub_core(excel_side_effect=_boom):
            with self.assertRaises(moe.OfflineExportError) as cm:
                moe.export_case(out, wrp_path=self._junk_wrp(Path(tempfile.mkdtemp())),
                                synthesis=2, name="X")
        message = str(cm.exception)
        self.assertIn("构表阶段爆炸", message)
        self.assertIn("已回删本次新建产物", message)
        self.assertEqual(sorted(p.name for p in out.iterdir()), [],
                         "输出目录不得残留半套产物")

    def test_sweep_never_touches_preexisting_files(self):
        """P3-7：回删只针对本次新建——既有文件（含 overwrite=True 被覆盖的目标）不碰。"""
        out = Path(tempfile.mkdtemp()) / "out"
        out.mkdir(parents=True)
        names = moe.build_output_names("X", 2)
        old_note = out / "旧资料说明.txt"
        old_note.write_text("keep me", encoding="utf-8")
        old_freq = out / names["frequency"]
        old_freq.write_text("OLD FREQ", encoding="utf-8")

        def _boom(wrp, ctx, out_dir, prefix, **kwargs):
            raise RuntimeError("构表阶段爆炸（注入）")

        with self._stub_core(excel_side_effect=_boom):
            with self.assertRaises(moe.OfflineExportError):
                moe.export_case(out, wrp_path=self._junk_wrp(Path(tempfile.mkdtemp())),
                                synthesis=2, name="X", overwrite=True)
        self.assertEqual(old_note.read_text(encoding="utf-8"), "keep me")
        self.assertTrue(old_freq.exists(), "被本次覆盖的既有目标不得回删")
        self.assertFalse((out / names["turbulence"]).exists())
        self.assertFalse((out / names["production"]).exists())
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         sorted(["旧资料说明.txt", names["frequency"]]))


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


class TestExportResultProducts(unittest.TestCase):
    """products 列（2026-12-01）：综合1 = Excel/IEC/湍流/风频；综合2/3 = Excel/IEC。"""

    def test_column_registered_optional(self):
        self.assertIn("products", eb.EXPORT_COLUMNS)
        self.assertFalse(eb.EXPORT_COLUMNS["products"]["required"])

    def test_blank_keeps_legacy_all_products(self):
        base_dirs = [Path(tempfile.mkdtemp())]
        base = {"case": GUID, "synthesis": 2,
                "output-dir": str(Path(tempfile.mkdtemp()) / "out"), "_row": 2}
        job, err = eb._export_job_from_row(base, None, base_dirs)
        self.assertIsNone(err)
        self.assertEqual(job["products"],
                         ["excel", "iec", "frequency", "turbulence", "production"],
                         "旧工作簿没有 products 列时不得静默少产物")

    def test_explicit_products_parse_and_validate(self):
        base_dirs = [Path(tempfile.mkdtemp())]
        base = {"case": GUID, "synthesis": 1,
                "output-dir": str(Path(tempfile.mkdtemp()) / "out"), "_row": 2}
        job, err = eb._export_job_from_row(
            dict(base, products="excel, iec"), None, base_dirs)
        self.assertIsNone(err)
        self.assertEqual(job["products"], ["excel", "iec"])
        _job, err = eb._export_job_from_row(
            dict(base, products="excel,bogus"), None, base_dirs)
        self.assertIn("products 非法", err)
        _job, err = eb._export_job_from_row(
            dict(base, products="iec"), None, base_dirs)
        self.assertIn("IEC 总结依赖 Excel", err)

    def test_validate_tables_rejects_bad_products_before_chain(self):
        """拼错的 products 必须在写库前的静态校验就报，而不是导出步才失败。"""
        root = Path(tempfile.mkdtemp())
        row = {"case": GUID, "synthesis": 1, "name": "X",
               "output-dir": str(root / "out"), "_row": 2,
               "products": "excel,bogus"}
        errors, _ = eb.validate_tables({"export-result": [row]}, [root],
                                       query_rows=None, db=None)
        self.assertTrue(any("products 非法" in item for item in errors), errors)

    def test_validate_tables_rejects_iec_without_excel(self):
        root = Path(tempfile.mkdtemp())
        row = {"case": GUID, "synthesis": 1, "name": "X",
               "output-dir": str(root / "out"), "_row": 2,
               "products": "iec,frequency"}
        errors, _ = eb.validate_tables({"export-result": [row]}, [root],
                                       query_rows=None, db=None)
        self.assertTrue(any("IEC 总结依赖 Excel" in item for item in errors), errors)

    def test_validate_tables_warns_legacy_blank_products(self):
        root = Path(tempfile.mkdtemp())
        row = {"case": GUID, "synthesis": 1, "name": "X",
               "output-dir": str(root / "out"), "_row": 2}
        errors, warnings = eb.validate_tables({"export-result": [row]}, [root],
                                              query_rows=None, db=None)
        self.assertFalse(errors, errors)
        self.assertTrue(any("五件套" in item for item in warnings), warnings)

    def test_export_step_binds_synthesis_number_by_name(self):
        """Case 已有综合时（写者从 max+1 编号），导出行必须绑本链实际综合号。"""
        step = {"sheet": "export-result", "section": "export_result", "rows": 1,
                "status": "pending", "calls": [], "probes": {}}
        row = {"case": GUID, "site": None, "synthesis": 1, "name": "X-m1",
               "output-dir": str(Path(tempfile.mkdtemp()) / "out"),
               "context": None, "overwrite": True, "_row": 2}
        seen: list = []

        def _runner(job):
            seen.append(dict(job))
            return {"ok": True}

        eb._run_export_result_step(
            step, [row], db="MUPLocalDb_x_verify", apply=False, default_site=None,
            base_dirs=[Path(tempfile.mkdtemp())], vault_root=None,
            reader=_fake_rows(1), output_probe="export_result_outputs",
            call_index=0, export_runner=_runner,
            case_resolver=_fixed_resolver(),
            synth_numbers={"X-m1": 5})
        self.assertEqual(step["status"], "ok")
        self.assertEqual(seen[0]["synthesis"], 5, "工作簿的 1 必须按名称绑到本链 #5")
        self.assertEqual(step["calls"][0]["job"]["synthesis"], 5)
        self.assertTrue(any("对齐为 #5" in note for note in step.get("notes", [])),
                        step.get("notes"))

    def test_export_step_keeps_row_number_when_name_unknown(self):
        """名称不在本链结果里：保持导出行原号（导出既有综合的合法用法）。"""
        step = {"sheet": "export-result", "section": "export_result", "rows": 1,
                "status": "pending", "calls": [], "probes": {}}
        row = {"case": GUID, "site": None, "synthesis": 2, "name": "旧综合",
               "output-dir": str(Path(tempfile.mkdtemp()) / "out"),
               "context": None, "overwrite": True, "_row": 2}
        seen: list = []

        def _runner(job):
            seen.append(dict(job))
            return {"ok": True}

        eb._run_export_result_step(
            step, [row], db="MUPLocalDb_x_verify", apply=False, default_site=None,
            base_dirs=[Path(tempfile.mkdtemp())], vault_root=None,
            reader=_fake_rows(1), output_probe="export_result_outputs",
            call_index=0, export_runner=_runner,
            case_resolver=_fixed_resolver(),
            synth_numbers={"X-m1": 5})
        self.assertEqual(seen[0]["synthesis"], 2)
        self.assertNotIn("notes", step)


class TestExportResultSentAt(unittest.TestCase):
    """2026-11-14：Excel 面 sent-at 列透传到 freshness 门。

    此前写者 export_case 支持 sent_at，但 Excel 无此列 ⇒ 从 Excel 走的导出永远只拿到
    「freshness gate not evaluated」告警，新鲜度从未被评估（静默缺门）。
    """

    def test_column_registered_optional(self):
        self.assertIn("sent-at", eb.EXPORT_COLUMNS)
        col = eb.EXPORT_COLUMNS["sent-at"]
        self.assertEqual(col["type"], "str")
        self.assertFalse(col["required"], "老工作簿没有这列时必须照常解析")

    def test_job_maps_value_and_blank(self):
        base_dirs = [Path(tempfile.mkdtemp())]
        base = {"case": GUID, "synthesis": 2,
                "output-dir": str(Path(tempfile.mkdtemp()) / "out"), "_row": 2}
        job, err = eb._export_job_from_row(
            dict(base, **{"sent-at": "2026-11-14T08:00:00Z"}), None, base_dirs)
        self.assertIsNone(err)
        self.assertEqual(job["sent_at"], "2026-11-14T08:00:00Z")
        for blank in (None, "", "   "):
            row = dict(base)
            if blank is not None:
                row["sent-at"] = blank
            job, err = eb._export_job_from_row(row, None, base_dirs)
            self.assertIsNone(err)
            self.assertIsNone(job["sent_at"], "空白 sent-at 必须等价于不评估，不得传空串")

    def test_step_passes_sent_at_to_runner(self):
        step = {"sheet": "export-result", "section": "export_result", "rows": 1,
                "status": "pending", "calls": [], "probes": {}}
        row = {"case": GUID, "synthesis": 2,
               "output-dir": str(Path(tempfile.mkdtemp()) / "out"), "name": "DEMO",
               "sent-at": "2026-11-14T08:00:00Z", "_row": 2}
        called: list[dict] = []

        def _fake_runner(job):
            called.append(dict(job))
            return {"ok": True, "exit_code": 0, "message": "done"}

        eb._run_export_result_step(
            step, [row], db="MUPLocalDb_x_verify", apply=False, default_site=None,
            base_dirs=[Path(tempfile.mkdtemp())], vault_root=None,
            reader=lambda db, sql: [], output_probe="export_result_outputs",
            call_index=0, export_runner=_fake_runner,
            case_resolver=lambda token, vault_root: (token, "resolved"))
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["sent_at"], "2026-11-14T08:00:00Z")
        self.assertEqual(step["calls"][0]["job"]["sent_at"], "2026-11-14T08:00:00Z")

    def test_default_runner_forwards_sent_at_to_export_case(self):
        fake_result = mock.Mock(files={"manifest": "demo_manifest.json"}, warnings=[])
        job = {"case": GUID, "synthesis": 2, "name": "DEMO",
               "output_dir": str(Path(tempfile.mkdtemp()) / "out"),
               "production_kind": "with_wake", "overwrite": False,
               "sent_at": "2026-11-14T08:00:00Z"}
        with mock.patch("mup_offline_export.export_case",
                        return_value=fake_result) as mock_export:
            res = eb._default_export_runner(job)
        self.assertTrue(res["ok"], res)
        self.assertEqual(mock_export.call_args.kwargs.get("sent_at"),
                         "2026-11-14T08:00:00Z")

    def test_default_runner_sends_none_when_absent(self):
        fake_result = mock.Mock(files={"manifest": "demo_manifest.json"}, warnings=[])
        job = {"case": GUID, "synthesis": 2, "name": "DEMO",
               "output_dir": str(Path(tempfile.mkdtemp()) / "out"),
               "production_kind": "with_wake", "overwrite": False}
        with mock.patch("mup_offline_export.export_case",
                        return_value=fake_result) as mock_export:
            eb._default_export_runner(job)
        self.assertIsNone(mock_export.call_args.kwargs.get("sent_at"))


class TestExportSynthesisWaitGate(unittest.TestCase):
    """2026-11-19（计算完成等待，DB 状态面）：导出前的综合完成等待。

    等待是只读 SELECT，判据 owner = mup_compute_wait（WROutputs.ExecutionStatus=2
    且 ErrorCode 空）。本类锁四件事：
      · apply 时等待发生在导出通道之前，并把 frame 逐对象证据记进 step.waits；
      · 等待未通过/通道异常 → 步 failed 停链，导出通道一次都不被调；
      · dry-run 只记 skipped，不空等（保持「快速判可执行性」语义）；
      · 不填等待列 = 旧路径零变化（不出 waits 键、不调等待通道）。
    """

    def _book(self, **kw):
        values = {"case": GUID, "synthesis": 2,
                  "output-dir": str(Path(tempfile.mkdtemp()) / "04-WT输出")}
        values.update(kw)
        return _write_book({"site": [SAMPLE_SITE],
                            "export_result": [_export_row(**values)]})

    def _export_runner(self, events):
        def _runner(job):
            events.append(("export", dict(job)))
            _write_deliverables(Path(job["output_dir"]), job["name"],
                                int(job["synthesis"]),
                                case=str(job.get("case") or ""))
            return {"ok": True, "exit_code": 0, "code": "export",
                    "message": "五件套+manifest 已生成（桩）", "files": {}}
        return _runner

    def _run(self, path, events, wait_runner, apply=True):
        return eb.run_chain(path, "MUPLocalDb_x_verify", apply=apply,
                            out_dir=Path(tempfile.mkdtemp()),
                            query_rows=_fake_rows(1),
                            runner=_interface_runner([]),
                            export_runner=self._export_runner(events),
                            case_resolver=_fixed_resolver(),
                            sql_runner=_ok_sql, wait_runner=wait_runner)

    def test_wait_precedes_export_and_records_evidence(self):
        events = []

        def wait_runner(**kwargs):
            events.append(("wait", kwargs))
            return {"ok": True, "kind": kwargs["kind"], "status": "completed",
                    "reason": "综合：全部完成 1/1（0s）",
                    "counts": {"total": 1, "done": 1}, "targets": [],
                    "problems": []}

        path = self._book(**{"wait-synthesis-timeout-min": 15,
                             "wait-synthesis-poll-seconds": 7})
        report = self._run(path, events, wait_runner)
        self.assertTrue(report["ok"], report["stopped"])
        waits = [kw for kind, kw in events if kind == "wait"]
        self.assertEqual(len(waits), 1)
        self.assertEqual(waits[0]["db"], "MUPLocalDb_x_verify")
        self.assertEqual(waits[0]["kind"], "synthesis")
        self.assertEqual(waits[0]["case_token"], GUID)
        self.assertEqual(waits[0]["synthesis"], 2)
        self.assertEqual(waits[0]["timeout_seconds"], 15 * 60.0)
        self.assertEqual(waits[0]["poll_seconds"], 7.0)
        first_wait = next(i for i, item in enumerate(events) if item[0] == "wait")
        first_export = next(i for i, item in enumerate(events) if item[0] == "export")
        self.assertLess(first_wait, first_export, "先等综合算完，再导出")
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "ok", step.get("reason"))
        self.assertEqual(len(step["waits"]), 1)
        self.assertEqual(step["waits"][0]["status"], "completed")
        self.assertEqual(step["waits"][0]["caseToken"], GUID)

    def test_wait_failure_blocks_export(self):
        events = []

        def wait_runner(**kwargs):
            return {"ok": False, "kind": kwargs["kind"], "status": "cancelled",
                    "reason": "综合：被取消——综合1", "counts": {"total": 1},
                    "targets": [], "problems": []}

        path = self._book(**{"wait-synthesis-timeout-min": 15})
        report = self._run(path, events, wait_runner)
        self.assertFalse(report["ok"])
        self.assertIn("停链", report["stopped"])
        self.assertEqual([item for item in events if item[0] == "export"], [],
                         "等待未通过不得碰导出通道")
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("等待综合计算完成未通过", step["reason"])
        self.assertIn("被取消", step["reason"])
        self.assertEqual(step["waits"][0]["status"], "cancelled")

    def test_wait_channel_exception_blocks_export(self):
        events = []

        def wait_runner(**kwargs):
            raise RuntimeError("读库超时")

        path = self._book(**{"wait-synthesis-timeout-min": 15})
        report = self._run(path, events, wait_runner)
        self.assertFalse(report["ok"])
        self.assertEqual([item for item in events if item[0] == "export"], [])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("等待综合计算完成失败", step["reason"])
        self.assertIn("读库超时", step["reason"])

    def test_dry_run_skips_wait_but_records_it(self):
        events = []

        def wait_runner(**kwargs):
            events.append(("wait", kwargs))
            return {"ok": True, "status": "completed"}

        path = self._book(**{"wait-synthesis-timeout-min": 15})
        report = self._run(path, events, wait_runner, apply=False)
        self.assertTrue(report["ok"], report["stopped"])
        self.assertEqual([item for item in events if item[0] == "wait"], [],
                         "dry-run 不空等")
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["waits"][0]["skipped"], "dry-run（等待只在 apply 生效）")
        self.assertEqual(step["status"], "ok")

    def test_blank_columns_leave_legacy_path_untouched(self):
        events = []
        path = self._book()

        def wait_runner(**kwargs):
            events.append(("wait", kwargs))
            return {"ok": True, "status": "completed"}

        report = self._run(path, events, wait_runner)
        self.assertTrue(report["ok"], report["stopped"])
        self.assertEqual([item for item in events if item[0] == "wait"], [],
                         "没填等待列就不该调用等待通道")
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertNotIn("waits", step)

    def test_job_maps_wait_columns_and_blank_means_none(self):
        base_dirs = [Path(tempfile.mkdtemp())]
        base = {"case": GUID, "synthesis": 2,
                "output-dir": str(Path(tempfile.mkdtemp()) / "out"), "_row": 2}
        job, err = eb._export_job_from_row(
            dict(base, **{"wait-synthesis-timeout-min": 12.5,
                          "wait-synthesis-poll-seconds": 4}), None, base_dirs)
        self.assertIsNone(err)
        self.assertEqual(job["wait_synthesis_timeout_min"], 12.5)
        self.assertEqual(job["wait_synthesis_poll_seconds"], 4)
        job, err = eb._export_job_from_row(dict(base), None, base_dirs)
        self.assertIsNone(err)
        self.assertIsNone(job["wait_synthesis_timeout_min"])
        self.assertIsNone(job["wait_synthesis_poll_seconds"])
        for minutes in (None, 0, -3, "abc"):
            self.assertIsNone(eb._wait_timeout_seconds(minutes), minutes)
        self.assertEqual(eb._wait_timeout_seconds(1.5), 90.0)


class TestExportIdentityUsesChainDatabase(unittest.TestCase):
    """内网 2026-12-02 回归：导出身份解析必须与建站同库（--db），不能只问 LocalDB。

    现场：全链把站点/Case 写进生产 MUPDB，导出步的默认解析却按 mup_sql 的
    LocalDB 环境变量查询，于是「库里明明有」仍报 nore LocalDB case matched，
    重跑卡在结果导出。这里锁住两条：① 站点名经本链 reader 解析成 CaseGUID；
    ② 查不到时的 note 如实指向目标库（不再误说是 LocalDB），且区分查询失败。
    """

    def _book(self, site_name):
        row = _export_row(**{
            "case": site_name, "synthesis": 2,
            # name 留空 ⇒ 生效名=解析令牌；导出产物文件名用站点名，探针按同口径核
            "name": site_name,
            "output-dir": str(Path(tempfile.mkdtemp()) / "04-WT输出"),
        })
        return _write_book({"site": [SAMPLE_SITE], "export_result": [row]})

    def _rows(self, case_rows):
        seen = []

        def _query_rows(db, sql):
            seen.append((db, sql))
            if "FROM dbo.Cases" in sql and "JOIN dbo.Sites" in sql:
                return [list(r) for r in case_rows]
            return [["1"]]

        return _query_rows, seen

    def test_site_name_is_resolved_through_chain_db(self):
        calls: list = []
        query_rows, seen = self._rows([(GUID, "内网样例站")])
        db_name = "MUPDB_verify"
        report = eb.run_chain(self._book("内网样例站"), db_name, apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              vault_root=str(Path(tempfile.mkdtemp())),
                              query_rows=query_rows,
                              runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls),
                              sql_runner=_ok_sql)
        self.assertTrue(report["ok"], report["stopped"])
        self.assertEqual(calls[0]["case"], GUID,
                         "身份必须由本链目标库中的站点名解析成 CaseGUID")
        identity = [(db, sql) for db, sql in seen
                    if "FROM dbo.Cases" in sql and "JOIN dbo.Sites" in sql]
        self.assertTrue(identity, "导出步没有向本链的库发起身份查询")
        self.assertEqual(identity[0][0], db_name,
                         "身份查询必须走 run_chain 的 db，而不是环境变量里的 LocalDB")
        # 中文站点名走 hex 字面量（sqlcmd stdin 代码页无关），不能直写 N'中文'
        self.assertIn("CONVERT(nvarchar(max), 0x", identity[0][1])

    def test_missing_case_note_names_target_db_not_localdb(self):
        calls: list = []
        query_rows, _seen = self._rows([])
        report = eb.run_chain(self._book("库里没有的站"), "MUPDB_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              vault_root=str(Path(tempfile.mkdtemp())),
                              query_rows=query_rows,
                              runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls),
                              sql_runner=_ok_sql)
        self.assertFalse(report["ok"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertEqual(step["status"], "failed")
        self.assertIn("Case 身份解析失败", step["reason"])
        self.assertIn("target database", step["reason"])
        self.assertNotIn("no LocalDB case matched", step["reason"])
        self.assertEqual(calls, [], "解析不到 Case 就不该碰导出通道")

    def test_db_query_failure_is_reported_in_note(self):
        calls: list = []

        def _query_rows(db, sql):
            if "FROM dbo.Cases" in sql and "JOIN dbo.Sites" in sql:
                raise RuntimeError("network unreachable")
            return [["1"]]

        report = eb.run_chain(self._book("任意站"), "MUPDB_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              vault_root=str(Path(tempfile.mkdtemp())),
                              query_rows=_query_rows,
                              runner=_interface_runner([]),
                              export_runner=_deliverable_runner(calls),
                              sql_runner=_ok_sql)
        self.assertFalse(report["ok"])
        step = next(s for s in report["steps"] if s["sheet"] == "export-result")
        self.assertIn("查询失败", step["reason"])
        self.assertIn("network unreachable", step["reason"])


if __name__ == "__main__":
    unittest.main()
