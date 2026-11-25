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

    def _run_worker(self, fake_run_chain, report_steps=None):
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


if __name__ == "__main__":
    unittest.main()
