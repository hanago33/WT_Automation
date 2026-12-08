# -*- coding: utf-8 -*-
"""`_excel_chain_worker` 的逐事件进度日志接线（W18-2）。

run_chain 自己的逐事件行为由 `tests/test_excel_build_progress.py` 覆盖；这里只
验证 worker 层：
  1. on_step_start / on_step 被转成向导认识的 `[STEP-START]` / `[STEP]` 行，
     且在链返回**之前**就发出（此前是一次性补打，向导整段停在 0/14）；
  2. 链结束后不再补打 `[STEP]`，否则向导会把步数数两遍；
  3. 发出的行能被 LauncherApp 的两个正则原样匹配。
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mup_excel_build
import WT_Launcher


class ExcelChainWorkerProgressTest(unittest.TestCase):

    def _run_worker(self, fake_run_chain, report_steps=None, params_extra=None):
        """不建窗口跑一次 worker；返回 (退出码, 日志行列表, app)。"""
        app = object.__new__(WT_Launcher.LauncherApp)
        app._excel_chain_last_report = {}
        logs = []

        def log(message, tag="info"):
            logs.append(str(message))

        with tempfile.TemporaryDirectory() as tmp:
            xlsx = Path(tmp) / "book.xlsx"
            xlsx.write_bytes(b"")
            params = {
                "xlsx": str(xlsx),
                "db": "MUPLocalDb_demo_verify",
                "apply": False,
                "out_dir": str(Path(tmp) / "out"),
                "vault_root": "",
                "allow_prod": False,
                "vault_preflight": False,
                "vault_on_existing": "fail",
            }
            params.update(params_extra or {})
            with patch.object(mup_excel_build, "run_chain", fake_run_chain):
                code, _manifest = app._excel_chain_worker(params, log)
        return code, logs, app

    @staticmethod
    def _ok_report():
        return {
            "ok": True,
            "steps": [
                {"sheet": "project", "status": "ok", "rows": 1,
                 "calls": [{"ok": True, "message": "写入 1 行"}]},
                {"sheet": "site", "status": "skipped", "rows": 0, "calls": []},
            ],
            "warnings": [],
            "rollback_summary": None,
        }

    def test_step_events_are_forwarded_while_chain_runs(self):
        seen = []

        def fake(xlsx, db, apply, out_dir, **kwargs):
            # 回调必须在 run_chain 内部就被调用：这里在返回前手动触发，
            # 并记录调用时刻日志里已经有的内容。
            kwargs["on_step_start"]("project", 1, 14)
            seen.append("start")
            kwargs["on_step"]({"sheet": "project", "rows": 1, "status": "ok"})
            seen.append("step")
            return self._ok_report()

        code, logs, _app = self._run_worker(fake)
        self.assertEqual(code, 0)
        self.assertEqual(seen, ["start", "step"])
        self.assertIn("[STEP-START] project order=1 total=14", logs)
        self.assertIn("[STEP] project    rows=1   ok", logs)
        # 开始行必须排在终态行之前，否则进度条会先跳数再回到"正在执行"。
        self.assertLess(logs.index("[STEP-START] project order=1 total=14"),
                        logs.index("[STEP] project    rows=1   ok"))

    def test_send_priority_is_forwarded_to_chain(self):
        """向导下拉选的优先级必须原样进 run_chain（缺省 MEDIUM）。"""
        seen = {}

        def fake(xlsx, db, apply, out_dir, **kwargs):
            seen.update(kwargs)
            return self._ok_report()

        self._run_worker(fake, params_extra={"send_priority": "HIGH"})
        self.assertEqual(seen.get("send_priority"), "HIGH")

    def test_chain_result_is_not_replayed_as_step_lines(self):
        def fake(xlsx, db, apply, out_dir, **kwargs):
            kwargs["on_step_start"]("project", 1, 14)
            kwargs["on_step"]({"sheet": "project", "rows": 1, "status": "ok"})
            kwargs["on_step"]({"sheet": "site", "rows": 0, "status": "skipped"})
            return self._ok_report()

        _code, logs, _app = self._run_worker(fake)
        step_lines = [line for line in logs if line.startswith("[STEP] ")]
        # 只有回调发出的两行；report 里的两个 steps 不再补打。
        self.assertEqual(len(step_lines), 2)
        self.assertIn("[STEP] site       rows=0   skipped", step_lines)
        # 明细行仍保留（不带 [STEP] 前缀，不影响向导计数）。
        self.assertIn("        [OK] 写入 1 行", logs)

    def test_emitted_lines_match_wizard_patterns(self):
        def fake(xlsx, db, apply, out_dir, **kwargs):
            kwargs["on_step_start"]("mapping", 9, 14)
            kwargs["on_step"]({"sheet": "mapping", "rows": 3, "status": "ok"})
            return self._ok_report()

        _code, logs, _app = self._run_worker(fake)
        start_line = next(line for line in logs if line.startswith("[STEP-START]"))
        step_line = next(line for line in logs if line.startswith("[STEP] "))
        match = WT_Launcher.LauncherApp._WIZARD_STEP_START_RE.match(start_line)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "mapping")
        self.assertEqual(int(match.group(2)), 9)
        self.assertEqual(int(match.group(3)), 14)
        match = WT_Launcher.LauncherApp._WIZARD_STEP_RE.match(step_line)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "mapping")
        self.assertEqual(int(match.group(2)), 3)
        self.assertEqual(match.group(3).strip(), "ok")

    def test_failed_chain_still_reports_first_failure(self):
        def fake(xlsx, db, apply, out_dir, **kwargs):
            kwargs["on_step_start"]("terrain", 3, 14)
            kwargs["on_step"]({"sheet": "terrain", "rows": 0, "status": "failed",
                               "reason": "资料库不可达"})
            return {
                "ok": False,
                "steps": [{"sheet": "terrain", "status": "failed", "rows": 0,
                           "reason": "资料库不可达", "calls": []}],
                "warnings": [],
                "rollback_summary": None,
            }

        code, logs, app = self._run_worker(fake)
        self.assertEqual(code, 3)
        self.assertIn("[STEP] terrain    rows=0   failed", logs)
        self.assertIn("terrain", app._excel_chain_first_failure)
        self.assertIn("资料库不可达", app._excel_chain_first_failure)


class ExcelChainWorkerOverrideForwardingTest(unittest.TestCase):
    """build 模式必须把预览② 的有序挂载计划原样交给工作簿生成器。

    回归（2026-11-25 内网）：`_excel_chain_worker` 只转发
    terrain_selections/roughness_selections/terrain_files，漏了
    terrain_layers/roughness_layers；于是 launcher_state 里明明有本地粗糙度 tif，
    生成的工作簿却退化到内置源 ESA10m_2020，第 4 步在空目录上 precondition 失败。
    """

    def _run_build(self, params_extra):
        import mup_project_excel_fill

        app = object.__new__(WT_Launcher.LauncherApp)
        app._excel_chain_last_report = {}
        captured = {}

        class _Result:
            ok = True
            warnings = []
            missing = []
            errors = []
            rows = []
            workbook_path = "book.xlsx"

        def fake_build(work_dir, xlsx, template=None, overrides=None):
            captured["overrides"] = dict(overrides or {})
            # worker 会按选项删页（导出页/综合页），路径必须是真工作簿。
            import openpyxl
            workbook = openpyxl.Workbook()
            workbook.active.title = "project"
            workbook.create_sheet("synthesis")
            workbook.create_sheet("export-result")
            workbook.save(str(xlsx))
            return _Result()

        with tempfile.TemporaryDirectory() as tmp:
            params = {
                "mode": "build",
                "work_dir": tmp,
                "template": "",
                "xlsx": str(Path(tmp) / "book.xlsx"),
                "db": "MUPLocalDb_demo_verify",
                "apply": False,
                "out_dir": str(Path(tmp) / "out"),
                "vault_root": "",
                "allow_prod": False,
                "vault_preflight": False,
                "vault_on_existing": "fail",
                "turbine_on_existing": "fail",
            }
            params.update(params_extra)
            with patch.object(mup_project_excel_fill, "build_workbook", fake_build), \
                 patch.object(mup_excel_build, "run_chain",
                              lambda *a, **k: {"ok": True, "steps": [],
                                               "warnings": []}):
                code, _manifest = app._excel_chain_worker(
                    params, lambda *a, **k: None)
        return code, captured

    def test_build_mode_forwards_saved_layer_plans(self):
        layers = [
            {"kind": "local", "path": r"D:\p\03-WT输入\粗糙度\lc.tif",
             "title": "lc"},
            {"kind": "library", "selector": "g-rough-1", "title": "TILE"},
        ]
        terrain_layers = [{"kind": "local", "path": r"D:\p\t.tif", "title": "t"}]
        code, captured = self._run_build({
            "terrain_layers": terrain_layers,
            "roughness_layers": layers,
        })
        self.assertEqual(code, 0)
        self.assertEqual(captured["overrides"]["roughness_layers"], layers)
        self.assertEqual(captured["overrides"]["terrain_layers"], terrain_layers)

    def test_build_mode_still_forwards_legacy_selections(self):
        code, captured = self._run_build({
            "roughness_selections": ["ROUGH_TILE_1"],
            "terrain_selections": ["g-tile-a"],
        })
        self.assertEqual(code, 0)
        self.assertEqual(captured["overrides"]["roughness_selections"],
                         ["ROUGH_TILE_1"])
        self.assertEqual(captured["overrides"]["terrain_selections"],
                         ["g-tile-a"])

    def test_build_mode_skips_empty_plans_without_overwriting_defaults(self):
        code, captured = self._run_build({
            "roughness_layers": [],
            "roughness_selections": [],
        })
        self.assertEqual(code, 0)
        self.assertNotIn("roughness_layers", captured["overrides"])
        self.assertNotIn("roughness_selections", captured["overrides"])


class ExcelChainWorkerMupDirForwardingTest(unittest.TestCase):
    """MUP 安装目录必须由 worker 解析后转发给链（内网 2026-11-26）。

    气象 TI/TISD 的 C# 宿主从 MUP 安装目录加载程序集；内网装在 C:、生产机装 H:。
    worker 的职责：按项目设置 GM_EXE + mup_assets 唯一探测口径解析，日志留痕，
    再显式传给 run_chain（写者层不再硬编码盘符）。
    """

    def test_resolved_mup_dir_is_forwarded_and_logged(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app._excel_chain_last_report = {}
        logs = []
        captured = {}

        def fake(xlsx, db, apply, out_dir, **kwargs):
            captured.update(kwargs)
            return {"ok": True, "steps": [], "warnings": [], "rollback_summary": None}

        with tempfile.TemporaryDirectory() as tmp:
            xlsx = Path(tmp) / "book.xlsx"
            xlsx.write_bytes(b"")
            params = {
                "xlsx": str(xlsx),
                "db": "MUPLocalDb_demo_verify",
                "apply": False,
                "out_dir": str(Path(tmp) / "out"),
                "vault_root": "",
                "allow_prod": False,
                "vault_preflight": False,
                "vault_on_existing": "fail",
                "turbine_on_existing": "fail",
            }
            with patch.object(mup_excel_build, "run_chain", fake), \
                 patch("mup_assets.configure_mup_install_dir") as configure, \
                 patch("mup_assets.detect_install_dir",
                       return_value=(r"C:\Program Files\MUP", "candidate")):
                code, _manifest = app._excel_chain_worker(
                    params, lambda message, tag="info": logs.append(str(message)))
        self.assertEqual(code, 0)
        self.assertTrue(configure.called)
        self.assertEqual(captured.get("mup_dir"), r"C:\Program Files\MUP")
        self.assertTrue(any("MUP 安装目录" in line and r"C:\Program Files\MUP" in line
                            for line in logs), logs)


class ExcelChainWorkerExportDropTest(unittest.TestCase):
    """未勾选「发送综合计算」时，自动导出行不得把整链拖进「写完再回滚」。

    回归（2026-12-02 审计）：标准版式自动生成综合 1–3 的导出行，但本链不发送综合
    时这些综合没有 .wrp；导出步必然失败，而本轮没有派发作业会触发整链自动回滚，
    把刚建好的库对象一并删掉。保留导出行只在「上一轮已派发过综合作业」时成立。
    """

    def _run(self, *, prior_wra):
        import json
        from types import SimpleNamespace

        import openpyxl

        import mup_project_excel_fill

        app = object.__new__(WT_Launcher.LauncherApp)
        app._excel_chain_last_report = {}
        logs = []
        seen = {}

        with tempfile.TemporaryDirectory() as tmp:
            xlsx = Path(tmp) / "book.xlsx"
            wb = openpyxl.Workbook()
            wb.active.title = "project"
            wb.create_sheet("synthesis")
            wb.create_sheet("export-result")
            wb.save(str(xlsx))
            out_dir = Path(tmp) / "out"
            if prior_wra:
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "excel_build_manifest.json").write_text(
                    json.dumps({"compute": {"jobs": {"wra": {"sid-1": 101}}}}),
                    encoding="utf-8")
            result = SimpleNamespace(ok=True, warnings=[], missing=[], errors=[],
                                     rows={}, workbook_path=str(xlsx))

            def fake_build(work_dir, xlsx_path, template=None, overrides=None):
                return result

            def fake_chain(xlsx_path, db, apply, out_dir_arg, **kwargs):
                seen["sheets"] = list(openpyxl.load_workbook(str(xlsx_path)).sheetnames)
                return {"ok": True, "steps": [], "warnings": [],
                        "rollback_summary": None}

            params = {
                "mode": "build",
                "work_dir": tmp,
                "template": "",
                "xlsx": str(xlsx),
                "db": "MUPLocalDb_demo_verify",
                "apply": False,
                "out_dir": str(out_dir),
                "vault_root": "",
                "allow_prod": False,
                "vault_preflight": False,
                "vault_on_existing": "fail",
                "turbine_on_existing": "fail",
                "send_synthesis": False,
            }
            with patch.object(mup_project_excel_fill, "build_workbook", fake_build), \
                 patch.object(mup_excel_build, "run_chain", fake_chain):
                code, _manifest = app._excel_chain_worker(
                    params, lambda message, tag="info": logs.append(str(message)))
        return code, seen.get("sheets") or [], logs

    def test_auto_export_rows_are_dropped_when_no_synthesis_dispatch(self):
        code, sheets, logs = self._run(prior_wra=False)
        self.assertEqual(code, 0)
        self.assertIn("synthesis", sheets, "只删导出行，不删综合分析页")
        self.assertNotIn("export-result", sheets)
        self.assertTrue(any("已删除自动生成的结果导出行" in line for line in logs),
                        logs)

    def test_auto_export_rows_survive_after_prior_dispatch(self):
        code, sheets, logs = self._run(prior_wra=True)
        self.assertEqual(code, 0)
        self.assertIn("synthesis", sheets)
        self.assertIn("export-result", sheets)
        self.assertTrue(any("保留自动导出行" in line for line in logs), logs)


if __name__ == "__main__":
    unittest.main()
