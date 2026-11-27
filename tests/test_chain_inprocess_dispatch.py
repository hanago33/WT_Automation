# encoding: utf-8
"""W1-3：全链接口进程内调度（_run_interface dispatch=inprocess）契约测试。

覆盖四件事，全部不连库、不起真实接口写库：
  · 进程内调用 module.main(argv) 的 stdout/stderr 捕获、SystemExit/异常折算；
  · extra_env / sys.argv 的保存与还原（含原本不存在的键）；
  · 线程分流的输出捕获（其它线程 print 不得混进接口 JSON 出口）；
  · run_chain 的调度方式判定、报告字段与调用点接线；子进程通道仍是缺省兜底。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402

HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}
SAMPLE_SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]
SAMPLE_PROJECT = ["PROJ_INPROC", "private", 39.9042, 116.4074, False]


def _write_book(sheets: dict) -> Path:
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, rows in sheets.items():
        ws = book.create_sheet(title=sheet)
        ws.append(HEADERS[sheet])
        for row in rows:
            ws.append(row)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    return Path(handle.name)


class _FakeModule:
    def __init__(self, func):
        self.main = func


class TestChainDispatchMode(unittest.TestCase):
    def test_default_is_inprocess(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(eb.CHAIN_DISPATCH_ENV, None)
            self.assertEqual(eb._chain_dispatch_mode(),
                             eb.CHAIN_DISPATCH_INPROCESS)

    def test_blank_is_default_and_case_insensitive(self):
        with mock.patch.dict(os.environ, {eb.CHAIN_DISPATCH_ENV: "   "}):
            self.assertEqual(eb._chain_dispatch_mode(),
                             eb.CHAIN_DISPATCH_INPROCESS)
        with mock.patch.dict(os.environ, {eb.CHAIN_DISPATCH_ENV: " SubProcess "}):
            self.assertEqual(eb._chain_dispatch_mode(),
                             eb.CHAIN_DISPATCH_SUBPROCESS)

    def test_invalid_value_fails_closed(self):
        with mock.patch.dict(os.environ, {eb.CHAIN_DISPATCH_ENV: "threads"}):
            with self.assertRaises(ValueError) as ctx:
                eb._chain_dispatch_mode()
        self.assertIn("MUP_CHAIN_DISPATCH", str(ctx.exception))


class TestInvokeInterfaceMain(unittest.TestCase):
    def test_json_output_is_captured_and_parsed(self):
        def main(argv):
            print(json.dumps({"ok": True, "message": "写入并校验通过",
                              "data": {"rows": 3}}, ensure_ascii=False))
            return 0

        code, out, err = eb._invoke_interface_main(
            _FakeModule(main), ["--json"], prog="mup_site_import.py")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = eb._interface_payload(code, out, err)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"], {"rows": 3})

    def test_warn_line_before_json_is_tolerated(self):
        def main(argv):
            print("[WARN] 先打一行告警")
            print(json.dumps({"ok": True, "message": "ok"}, ensure_ascii=False))
            return 0

        code, out, _ = eb._invoke_interface_main(_FakeModule(main), ["--json"])
        self.assertEqual(code, 0)
        self.assertTrue(eb._interface_payload(code, out, "")["ok"])

    def test_system_exit_int_keeps_usage_in_stderr(self):
        def main(argv):
            print("usage text", file=sys.stderr)
            raise SystemExit(2)

        code, out, err = eb._invoke_interface_main(_FakeModule(main), [])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("usage text", err)

    def test_system_exit_string_becomes_exit_one_with_message(self):
        def main(argv):
            raise SystemExit("未知单位：furlong")

        code, _, err = eb._invoke_interface_main(_FakeModule(main), [])
        self.assertEqual(code, 1)
        self.assertIn("未知单位：furlong", err)
        payload = eb._interface_payload(code, "", err)
        self.assertFalse(payload["ok"])
        self.assertIn("未知单位", payload["message"])

    def test_exception_becomes_traceback_and_exit_one(self):
        def main(argv):
            raise RuntimeError("boom-in-interface")

        code, out, err = eb._invoke_interface_main(_FakeModule(main), [])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("RuntimeError: boom-in-interface", err)
        payload = eb._interface_payload(code, out, err)
        self.assertIn("RuntimeError: boom-in-interface", payload["message"])

    def test_env_is_isolated_and_restored(self):
        seen = {}

        def main(argv):
            seen["login"] = os.environ.get(eb.mw.OWNER_LOGIN_ENV)
            seen["new"] = os.environ.get("MUP_TEST_NEW_KEY")
            return 0

        with mock.patch.dict(os.environ, {eb.mw.OWNER_LOGIN_ENV: "old-user"}, clear=False):
            code, _, _ = eb._invoke_interface_main(
                _FakeModule(main), [],
                extra_env={eb.mw.OWNER_LOGIN_ENV: "alice", "MUP_TEST_NEW_KEY": "x"})
            self.assertEqual(code, 0)
            self.assertEqual(seen, {"login": "alice", "new": "x"})
            self.assertEqual(os.environ.get(eb.mw.OWNER_LOGIN_ENV), "old-user")
            self.assertNotIn("MUP_TEST_NEW_KEY", os.environ)

    def test_argv_head_is_script_and_restored(self):
        before = list(sys.argv)

        def main(argv):
            self.assertEqual(sys.argv[0], "mup_site_import.py")
            self.assertEqual(sys.argv[1:], ["--json"])
            return 0

        code, _, _ = eb._invoke_interface_main(
            _FakeModule(main), ["--json"], prog="mup_site_import.py")
        self.assertEqual(code, 0)
        self.assertEqual(sys.argv, before)

    def test_other_thread_output_does_not_pollute_capture(self):
        def main(argv):
            def noisy():
                print("NOISE-FROM-OTHER-THREAD")
            thread = threading.Thread(target=noisy)
            thread.start()
            thread.join()
            print(json.dumps({"ok": True, "message": "ok"}))
            return 0

        code, out, _ = eb._invoke_interface_main(_FakeModule(main), [])
        self.assertEqual(code, 0)
        self.assertNotIn("NOISE-FROM-OTHER-THREAD", out)
        self.assertTrue(eb._interface_payload(code, out, "")["ok"])

    def test_keyboard_interrupt_propagates_and_env_restored(self):
        def main(argv):
            raise KeyboardInterrupt

        with mock.patch.dict(os.environ, {"MUP_TEST_NEW_KEY": "before"}, clear=False):
            with self.assertRaises(KeyboardInterrupt):
                eb._invoke_interface_main(
                    _FakeModule(main), [], extra_env={"MUP_TEST_NEW_KEY": "during"})
            self.assertEqual(os.environ.get("MUP_TEST_NEW_KEY"), "before")


class TestRunInterfaceInprocess(unittest.TestCase):
    def test_unknown_module_is_rejected_before_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = eb._run_interface_inprocess(
                "not_an_interface.py", ["--json"], Path(tmp))
        self.assertEqual(out["exit_code"], 1)
        self.assertFalse(out["ok"])
        self.assertIn("白名单", out["message"])

    def test_real_module_matches_subprocess_exit_and_message(self):
        """"mup_mapping_import.py --json" 缺必填参数：两条通道都应 exit 2 且同文。"""
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp)
            inproc = eb._run_interface("mup_mapping_import.py", ["--json"],
                                       wd / "in", dispatch=eb.CHAIN_DISPATCH_INPROCESS)
            child = eb._run_interface("mup_mapping_import.py", ["--json"],
                                      wd / "sub", dispatch=eb.CHAIN_DISPATCH_SUBPROCESS)
        self.assertEqual(inproc["exit_code"], child["exit_code"])
        self.assertEqual(inproc["message"], child["message"])
        self.assertIn("mup_mapping_import.py", inproc["message"])


class TestRunChainDispatchWiring(unittest.TestCase):
    @staticmethod
    def _stub_interface(seen):
        def stub(script, argv, work_dir, runner=None, extra_env=None, dispatch=None):
            seen.append(dispatch)
            return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                    "code": "ok", "issues": [], "data": {}}
        return stub

    def test_report_and_call_site_use_inprocess_by_default(self):
        book = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        self.addCleanup(lambda: os.unlink(book))
        out_dir = Path(tempfile.mkdtemp())
        seen: list[str] = []
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(eb.CHAIN_DISPATCH_ENV, None)
            with mock.patch.object(eb, "_run_interface",
                                   side_effect=self._stub_interface(seen)):
                report = eb.run_chain(
                    book, "MUPLocalDb_inproc_verify", apply=False, out_dir=out_dir,
                    query_rows=lambda db, sql: [["1"]])
        self.assertEqual(report["dispatch"], eb.CHAIN_DISPATCH_INPROCESS)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {eb.CHAIN_DISPATCH_INPROCESS})

    def test_env_switch_selects_subprocess_and_invalid_fails_before_calls(self):
        book = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        self.addCleanup(lambda: os.unlink(book))
        out_dir = Path(tempfile.mkdtemp())
        seen: list[str] = []
        with mock.patch.dict(os.environ, {eb.CHAIN_DISPATCH_ENV: "subprocess"}):
            with mock.patch.object(eb, "_run_interface",
                                   side_effect=self._stub_interface(seen)):
                report = eb.run_chain(
                    book, "MUPLocalDb_inproc_verify", apply=False, out_dir=out_dir,
                    query_rows=lambda db, sql: [["1"]])
        self.assertEqual(report["dispatch"], eb.CHAIN_DISPATCH_SUBPROCESS)
        self.assertEqual(set(seen), {eb.CHAIN_DISPATCH_SUBPROCESS})

        with mock.patch.dict(os.environ, {eb.CHAIN_DISPATCH_ENV: "threads"}):
            report = eb.run_chain(
                book, "MUPLocalDb_inproc_verify", apply=False, out_dir=out_dir,
                query_rows=lambda db, sql: [["1"]])
        self.assertFalse(report["ok"])
        self.assertIn("MUP_CHAIN_DISPATCH", report["stopped"])


if __name__ == "__main__":
    unittest.main()