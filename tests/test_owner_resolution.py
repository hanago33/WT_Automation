# encoding: utf-8
"""Owner 归属解析（多账号库）+ 链内写者环境注入（MUP_OWNER_LOGIN）。

背景（内网 2026-11-27 实测）：`_pick_owner` 旧实现取 `TOP 1 MUPUserObject ORDER BY Id`，
多账号生产库里写成最早那个账号，操作员用自己的账号登录 MUP 后看不到新建的工程。
现在：显式 Id > 登录名（参数/环境）> 库里恰好一个账号；多个账号且没给登录名时
fail-closed 并列出账号。
"""
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb
import mup_turbine_import as tu
import mup_weather_import as mw

DB = "MUPLocalDb_owner_verify"


class TestPickOwner(unittest.TestCase):
    def test_explicit_id_wins_without_query(self):
        with unittest.mock.patch.object(mw, "_query_rows") as q:
            owner, err = mw._pick_owner(DB, "explicit-id")
        self.assertEqual(owner, "explicit-id")
        self.assertEqual(err, "")
        q.assert_not_called()

    def test_login_parameter_resolves_exact_account(self):
        with unittest.mock.patch.object(mw, "_query_rows",
                                        return_value=[["uid-20251080"]]) as q:
            owner, err = mw._pick_owner(DB, None, "20251080")
        self.assertEqual(owner, "uid-20251080")
        self.assertEqual(err, "")
        sql = q.call_args[0][1]
        self.assertIn("Login=", sql)
        self.assertIn("20251080", sql)

    def test_unknown_login_fails_closed(self):
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[]):
            owner, err = mw._pick_owner(DB, None, "nobody")
        self.assertIsNone(owner)
        self.assertIn("nobody", err)

    def test_env_login_is_used_when_parameter_missing(self):
        with unittest.mock.patch.object(mw, "_query_rows",
                                        return_value=[["uid-env"]]), \
                unittest.mock.patch.dict(os.environ,
                                         {mw.OWNER_LOGIN_ENV: "20251080"}):
            owner, err = mw._pick_owner(DB, None)
        self.assertEqual(owner, "uid-env")
        self.assertEqual(err, "")

    def test_single_account_still_defaults(self):
        with unittest.mock.patch.object(mw, "_query_rows",
                                        return_value=[["only-id", "admin"]]) as q, \
                unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(mw.OWNER_LOGIN_ENV, None)
            owner, err = mw._pick_owner(DB, None)
        self.assertEqual(owner, "only-id")
        self.assertEqual(err, "")

    def test_multiple_accounts_without_login_fail_closed(self):
        rows = [["id-a", "20251080"], ["id-b", "admin"]]
        with unittest.mock.patch.object(mw, "_query_rows", return_value=rows), \
                unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(mw.OWNER_LOGIN_ENV, None)
            owner, err = mw._pick_owner(DB, None)
        self.assertIsNone(owner, "多账号不能猜（旧 TOP 1 就是这次 bug 的来源）")
        self.assertIn("2 个", err)
        self.assertIn("20251080", err)
        self.assertIn(mw.OWNER_LOGIN_ENV, err)

    def test_no_users_is_reported(self):
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[]), \
                unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(mw.OWNER_LOGIN_ENV, None)
            owner, err = mw._pick_owner(DB, None)
        self.assertIsNone(owner)
        self.assertIn("MUPUserObject", err)

    def test_db_error_is_reported_not_swallowed(self):
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=RuntimeError("boom")):
            owner, err = mw._pick_owner(DB, None, "20251080")
        self.assertIsNone(owner)
        self.assertIn("boom", err)

    def test_turbine_delegates_to_shared_resolver(self):
        with unittest.mock.patch.object(mw, "_pick_owner",
                                        return_value=("shared", "")) as pick:
            owner, err = tu._pick_owner(DB, None)
        self.assertEqual(owner, "shared")
        pick.assert_called_once_with(DB, None, None)

        with unittest.mock.patch.object(mw, "_pick_owner",
                                        return_value=("shared", "")) as pick:
            owner, err = tu._pick_owner(DB, None, "20251080")
        self.assertEqual(owner, "shared")
        pick.assert_called_once_with(DB, None, "20251080")


class TestInterfaceEnv(unittest.TestCase):
    def test_child_env_carries_owner_login(self):
        class Done(object):
            returncode = 0
            stdout = b'{"ok": true, "message": "fine"}'
            stderr = b""

        with unittest.mock.patch.object(eb.subprocess, "run",
                                        return_value=Done()) as run, \
                tempfile.TemporaryDirectory() as tmp:
            eb._run_interface("mup_project_import.py", ["--json"], Path(tmp),
                              extra_env={"MUP_OWNER_LOGIN": "20251080"})
        env = run.call_args.kwargs["env"]
        self.assertEqual(env.get("MUP_OWNER_LOGIN"), "20251080")
        self.assertEqual(env.get("PYTHONIOENCODING"), "utf-8")

    def test_no_extra_env_leaves_inherited_value(self):
        class Done(object):
            returncode = 0
            stdout = b'{"ok": true}'
            stderr = b""

        with unittest.mock.patch.object(eb.subprocess, "run",
                                        return_value=Done()) as run, \
                tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.dict(os.environ,
                                         {"MUP_OWNER_LOGIN": "inherited"}):
            eb._run_interface("mup_project_import.py", ["--json"], Path(tmp))
        self.assertEqual(run.call_args.kwargs["env"].get("MUP_OWNER_LOGIN"),
                         "inherited")


class TestChainOwnerLogin(unittest.TestCase):
    """链把解析出的登录名交给每个写者子进程（不是只给 project 一步）。"""

    def test_every_writer_call_gets_owner_login(self):
        import test_chain_send_steps as helper

        captured = []
        real = eb._run_interface

        def spy(script, argv, work_dir, runner=None, extra_env=None, dispatch=None):
            captured.append(dict(extra_env or {}))
            return real(script, argv, work_dir, runner=runner, dispatch=dispatch)

        out_dir = Path(tempfile.mkdtemp())
        path = helper._write_book({"site": [helper.SAMPLE_SITE]})
        with unittest.mock.patch.object(eb, "_run_interface", side_effect=spy):
            report = eb.run_chain(
                path, "MUPLocalDb_owner_verify", apply=True, out_dir=out_dir,
                query_rows=helper._fake_rows(1),
                runner=helper._iface_runner([]),
                sql_runner=helper._ok_sql,
                owner_login="20251080")
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertTrue(captured)
        for env in captured:
            self.assertEqual(env.get("MUP_OWNER_LOGIN"), "20251080")
        self.assertEqual(report.get("ownerLogin"), "20251080")
        import json
        manifest = json.loads(
            (out_dir / "excel_build_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("owner_login"), "20251080")

    def test_env_login_is_reflected_in_report_and_manifest(self):
        """没给 --owner-login 时，MUP_OWNER_LOGIN 也必须进报告/清单——
        否则报告说「没用登录名」，写者却按环境变量写成了某个账号。"""
        import test_chain_send_steps as helper

        out_dir = Path(tempfile.mkdtemp())
        path = helper._write_book({"site": [helper.SAMPLE_SITE]})
        with unittest.mock.patch.dict(os.environ,
                                      {mw.OWNER_LOGIN_ENV: "20251080"}):
            report = eb.run_chain(
                path, "MUPLocalDb_owner_verify", apply=True, out_dir=out_dir,
                query_rows=helper._fake_rows(1),
                runner=helper._iface_runner([]),
                sql_runner=helper._ok_sql)
        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(report.get("ownerLogin"), "20251080")
        import json
        manifest = json.loads(
            (out_dir / "excel_build_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("owner_login"), "20251080")


if __name__ == "__main__":
    unittest.main()