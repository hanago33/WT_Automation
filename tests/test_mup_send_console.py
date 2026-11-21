# encoding: utf-8
"""mup_send_console（MUP 发送控制台）纯逻辑测试。

全程不创建 Tk 窗口、不连库、不调真实宿主：GUI 之外的参数校验、报告渲染、
执行包装、apply 二次确认与 receipt 落盘都在这里覆盖。GUI 只手工冒烟。
"""
import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_send_console as console  # noqa: E402
import mup_send_host as msh  # noqa: E402

REPO = Path(__file__).resolve().parents[1]


def _receipt(ok=True, exit_code=0, reason="success", checks=None, host=None,
             warnings=None):
    return {
        "schema": msh.RECEIPT_SCHEMA,
        "kind": msh.KIND_CFD,
        "ok": ok,
        "exitCode": exit_code,
        "reason": reason,
        "db": "MUPLocalDb_verify",
        "case": {"id": "case-1", "name": "测试站点"},
        "subject": {"compId": "comp-1", "name": "45度"},
        "preflight": {
            "ok": ok,
            "checks": checks if checks is not None else [
                {"name": "case_resolve", "ok": True, "value": "case-1", "detail": ""},
            ],
        },
        "host": host if host is not None else {
            "exe": "MupSendHost.exe", "logPath": "C:/tmp/host.log",
            "eventsPath": "C:/tmp/host.jsonl", "startedAt": "t0",
            "endedAt": "t1", "elapsedSec": 3.5,
        },
        "jobs": {"elevation": None, "target": None},
        "events": [],
        "warnings": warnings if warnings is not None else [],
        "redacted": True,
    }


class BuildRequestTests(unittest.TestCase):
    def test_defaults_and_normalization(self):
        request = console.build_request(
            "CFD", " db1 ", " case-1 ", " comp-1 ", " operator ", "DRY-RUN")
        self.assertEqual(request["kind"], "cfd")
        self.assertEqual(request["mode"], "dry-run")
        self.assertEqual(request["db"], "db1")
        self.assertEqual(request["case"], "case-1")
        self.assertEqual(request["subject"], "comp-1")
        self.assertEqual(request["login"], "operator")
        self.assertEqual(request["timeout_min"], 240.0)
        self.assertEqual(request["poll_seconds"], 20.0)
        self.assertFalse(request["insecure_tls"])
        self.assertTrue(request["receipt_path"].endswith(".json"))
        self.assertIn("mup_send_receipt_", os.path.basename(request["receipt_path"]))
        self.assertIn("mup_send_host_", os.path.basename(request["log_path"]))
        self.assertTrue(os.path.isabs(request["receipt_path"]))
        self.assertTrue(os.path.isabs(request["log_path"]))

    def test_explicit_values_kept(self):
        request = console.build_request(
            "wra", "db1", "case-1", "综合1", "operator", "apply",
            timeout_min="5", poll_seconds=2.5, receipt_path="r/receipt.json",
            log_path="r/host.log", insecure_tls=True)
        self.assertEqual(request["kind"], "wra")
        self.assertEqual(request["mode"], "apply")
        self.assertEqual(request["timeout_min"], 5.0)
        self.assertEqual(request["poll_seconds"], 2.5)
        self.assertEqual(request["receipt_path"], "r/receipt.json")
        self.assertEqual(request["log_path"], "r/host.log")
        self.assertTrue(request["insecure_tls"])

    def test_invalid_kind(self):
        for kind in ("", "cfdx", None):
            with self.assertRaises(ValueError):
                console.build_request(kind, "db", "c", "s", "u", "dry-run")

    def test_invalid_mode(self):
        for mode in ("", "submit", "APPLY!", None):
            with self.assertRaises(ValueError):
                console.build_request("cfd", "db", "c", "s", "u", mode)

    def test_required_fields(self):
        base = {"kind": "cfd", "db": "db", "case": "c", "subject": "s",
                "login": "u", "mode": "dry-run"}
        for field in ("db", "case", "subject", "login"):
            args = dict(base)
            args[field] = "   "
            with self.assertRaises(ValueError, msg="空 {} 必须被拒绝".format(field)):
                console.build_request(**args)

    def test_bad_numbers(self):
        for key, value in (("timeout_min", "abc"), ("timeout_min", 0),
                           ("poll_seconds", -1), ("poll_seconds", "x")):
            with self.assertRaises(ValueError):
                console.build_request("cfd", "db", "c", "s", "u", "dry-run",
                                      **{key: value})

    def test_run_kwargs_are_run_send_compatible(self):
        request = console.build_request(
            "cfd", "db", "c", "s", "u", "dry-run", receipt_path="r.json")
        kwargs = console.run_kwargs(request)
        self.assertNotIn("receipt_path", kwargs)
        accepted = set(inspect.signature(msh.run_send).parameters)
        self.assertTrue(set(kwargs).issubset(accepted),
                        "run_kwargs 含 run_send 不认识的键: {}".format(
                            set(kwargs) - accepted))
        self.assertEqual(request["receipt_path"], "r.json")


class FormatReportTests(unittest.TestCase):
    def test_success_receipt(self):
        text = console.format_report(_receipt())
        self.assertIn("CFD 重算", text)
        self.assertIn("[OK] case_resolve", text)
        self.assertIn("ok=True exitCode=0 reason=success", text)
        self.assertIn("C:/tmp/host.log", text)
        self.assertIn("C:/tmp/host.jsonl", text)
        self.assertIn("已脱敏", text)

    def test_preflight_failure(self):
        checks = [
            {"name": "case_resolve", "ok": True, "value": "case-1", "detail": ""},
            {"name": "subject_resolve", "ok": False, "value": "",
             "detail": "找不到 ComputationObject"},
        ]
        text = console.format_report(_receipt(
            ok=False, exit_code=2, reason="preflight_failed", checks=checks,
            host={"exe": None, "logPath": None, "eventsPath": None,
                  "elapsedSec": None}))
        self.assertIn("预检：未通过", text)
        self.assertIn("[NG] subject_resolve", text)
        self.assertIn("找不到 ComputationObject", text)
        self.assertIn("exitCode=2", text)
        self.assertIn("reason=preflight_failed", text)

    def test_failure_with_warnings(self):
        text = console.format_report(_receipt(
            ok=False, exit_code=8, reason="terminal_failure",
            warnings=["高程作业失败", "result 事件 exitCode=0 与进程退出码 8 不一致"]))
        self.assertIn("exitCode=8", text)
        self.assertIn("[WARN] 高程作业失败", text)
        self.assertIn("不一致", text)

    def test_dry_run_does_not_print_empty_host_block(self):
        # dry-run 只带默认 exe、没有 startedAt/log/events，不能显示「宿主…用时=-s」。
        text = console.format_report(_receipt(
            host={"exe": "MupSendHost.exe", "logPath": None, "eventsPath": None,
                  "startedAt": None, "elapsedSec": None}))
        self.assertNotIn("宿主：", text)

    def test_tolerant_of_missing_keys(self):
        self.assertIsInstance(console.format_report(None), str)
        text = console.format_report({"kind": "wra"})
        self.assertIn("综合计算", text)
        self.assertIn("exitCode=None", text)


class ResultStatusTests(unittest.TestCase):
    def test_mode_aware_success_text(self):
        receipt = {"ok": True, "exitCode": 0}
        self.assertEqual(console.result_status_text(receipt, "dry-run"),
                         "预检通过（未发送）")
        self.assertEqual(console.result_status_text(receipt, "nosubmit"),
                         "装配完成（未提交）")
        self.assertEqual(console.result_status_text(receipt, "apply"),
                         "发送完成")

    def test_failure_and_garbage(self):
        self.assertEqual(console.result_status_text({"ok": False}, "apply"),
                         "未通过 / 失败")
        self.assertEqual(console.result_status_text(None, "dry-run"),
                         "未通过 / 失败")


class ExecuteTests(unittest.TestCase):
    def _request(self):
        return console.build_request(
            "cfd", "db", "c", "s", "u", "dry-run",
            receipt_path="r.json", log_path="h.log")

    def test_success(self):
        receipt = _receipt()
        calls = []
        result = console._execute(
            self._request(), lambda **kw: receipt,
            lambda done, error: calls.append((done, error)))
        self.assertIs(result, receipt)
        self.assertEqual(calls, [(receipt, None)])

    def test_exception_is_reported_not_raised(self):
        calls = []
        err = RuntimeError("boom")

        def runner(**kwargs):
            raise err

        result = console._execute(
            self._request(), runner,
            lambda done, error: calls.append((done, error)))
        self.assertIsNone(result)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(calls[0][0])
        self.assertIs(calls[0][1], err)

    def test_runner_receives_no_receipt_path(self):
        seen = {}

        def runner(**kwargs):
            seen.update(kwargs)
            return _receipt()

        console._execute(self._request(), runner, lambda done, error: None)
        self.assertNotIn("receipt_path", seen)
        self.assertEqual(seen["log_path"], "h.log")
        self.assertEqual(seen["mode"], "dry-run")

    def test_patched_run_send_is_used(self):
        receipt = _receipt()
        with mock.patch.object(console.msh, "run_send", return_value=receipt) as fake:
            calls = []
            console._execute(self._request(), console.msh.run_send,
                             lambda done, error: calls.append((done, error)))
        fake.assert_called_once()
        self.assertEqual(calls[0][0], receipt)


class ConfirmApplyTests(unittest.TestCase):
    def _request(self, mode, db="MUPLocalDb_verify"):
        return console.build_request("cfd", db, "c", "s", "u", mode)

    def test_non_apply_needs_no_confirmation(self):
        asked = []
        ok = console._confirm_apply(
            self._request("dry-run"), lambda *a: asked.append(a) or True)
        self.assertTrue(ok)
        self.assertEqual(asked, [])

    def test_apply_rejected_does_not_run(self):
        self.assertFalse(console._confirm_apply(
            self._request("apply"), lambda *a: False))
        # nosubmit 只装配不提交：与 dry-run 一样不需要确认弹窗。
        self.assertTrue(console._confirm_apply(
            self._request("nosubmit"), lambda *a: False))

    def test_apply_first_confirmation_message_mentions_db_kind_subject(self):
        messages = []

        def ask(title, message):
            messages.append((title, message))
            return True

        ok = console._confirm_apply(self._request("apply"), ask, is_prod=lambda db: False)
        self.assertTrue(ok)
        self.assertEqual(len(messages), 1)
        self.assertIn("MUPLocalDb_verify", messages[0][1])
        self.assertIn("CFD 重算", messages[0][1])
        self.assertIn("Subject：s", messages[0][1])

    def test_prod_db_requires_second_confirmation(self):
        answers = [True, False]
        asked = []

        def ask(title, message):
            asked.append(title)
            return answers.pop(0)

        ok = console._confirm_apply(self._request("apply"), ask, is_prod=lambda db: True)
        self.assertFalse(ok)
        self.assertEqual(len(asked), 2)
        self.assertEqual(answers, [])

    def test_prod_db_both_confirmed(self):
        ok = console._confirm_apply(
            self._request("apply"), lambda *a: True, is_prod=lambda db: True)
        self.assertTrue(ok)

    def test_uses_mup_sql_by_default(self):
        with mock.patch.object(console.mup_sql, "is_prod_db", return_value=True) as fake:
            answers = [True, False]
            console._confirm_apply(self._request("apply"),
                                   lambda *a: answers.pop(0))
        fake.assert_called_once_with("MUPLocalDb_verify")


class WriteReceiptTests(unittest.TestCase):
    def test_writes_json_and_creates_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nested", "receipt.json")
            written = console.write_receipt(_receipt(), path)
            self.assertEqual(written, path)
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], msh.RECEIPT_SCHEMA)
            self.assertTrue(data["redacted"])


class ImportSafetyTests(unittest.TestCase):
    def test_import_does_not_create_tk_window(self):
        """子进程里把 Tk() 换成炸弹再 import；模块导入不得建窗。"""
        code = (
            "import tkinter\n"
            "def boom(*args, **kwargs):\n"
            "    raise AssertionError('import 时创建了 Tk 窗口')\n"
            "tkinter.Tk = boom\n"
            "import mup_send_console\n"
            "assert 'mup_send_console' in __import__('sys').modules\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], cwd=str(REPO),
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0,
                         "import mup_send_console 失败：\n" + proc.stderr)

    def test_main_is_callable_without_side_effect_at_import(self):
        self.assertTrue(callable(console.main))
        self.assertTrue(hasattr(console, "MupSendConsole"))


if __name__ == "__main__":
    unittest.main()
