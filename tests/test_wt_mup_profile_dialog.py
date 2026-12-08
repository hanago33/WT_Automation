# encoding: utf-8
"""连接配置对话框的纯函数测试：不建 Tk 窗口、不连库、不读真实 MUP。

守的是「界面收集什么、写回什么」这条边界：
  · 表单不做口令回显，只留口令文件路径；
  · 生产库名单为空必须 fail-closed；
  · 改库名/认证方式不会留下旧口令或旧登录名。
"""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

import wt_mup_profile_dialog as dlg


def _profile(**overrides):
    base = {
        "name": "Sandbox SQL Server",
        "source": "mup",
        "db": {
            "accessType": "SqlServer",
            "server": r"WIN-D1CV4QF2COF\MUP",
            "database": "MUPDB_sandbox",
            "connectionMode": "UserPassword",
            "login": "sa",
            "prodDbNames": ["MUPLocalDb", "MUPDB"],
            "sqlPasswordFile": r"C:\secrets\sql.txt",
            "backend": "dotnet",
            "sqlcmd": "",
            "connectionStringFile": "",
            "supported": True,
        },
        "vault": {"kind": "ftp", "root": "", "uri": "ftp://u@10.0.0.59:21",
                  "passwordFile": r"C:\secrets\ftp.txt"},
        "hpc": {"url": "https://10.0.0.64", "login": "Administrator",
                "passwordFile": r"C:\secrets\hpc.txt", "template": "MTDJobs",
                "version": "HPC_2019", "apiMode": "MICROSOFT", "insecureTls": False,
                "isLocal": False},
        "mup": {"installDir": r"H:\Program Files\Meteodyn", "settings": "",
                "login": "admin"},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = dict(base[key], **value)
        else:
            base[key] = value
    return base


class TestFormValues(unittest.TestCase):
    def test_roundtrip_has_no_password_values(self):
        values = dlg.form_values(_profile())
        text = json.dumps(values, ensure_ascii=False)
        self.assertNotIn("SHOULD", text)
        self.assertEqual(values["db_server"], r"WIN-D1CV4QF2COF\MUP")
        self.assertEqual(values["db_prod_dbs"], "MUPLocalDb;MUPDB")
        self.assertEqual(values["vault_kind"], "ftp")
        self.assertTrue(all(not key.endswith("password") for key in values))

    def test_missing_sections_are_empty(self):
        values = dlg.form_values({"name": "x"})
        self.assertEqual(values["db_database"], "")
        self.assertEqual(values["db_backend"], "dotnet")
        self.assertFalse(values["hpc_insecure_tls"])

    def test_build_patch_roundtrip(self):
        values = dlg.form_values(_profile())
        patch = dlg.build_patch(values, _profile())
        self.assertEqual(patch["db"]["database"], "MUPDB_sandbox")
        self.assertEqual(patch["db"]["login"], "sa")
        self.assertEqual(patch["db"]["prodDbNames"], ["MUPLocalDb", "MUPDB"])
        self.assertEqual(patch["vault"]["uri"], "ftp://u@10.0.0.59:21")
        self.assertEqual(values["vault_password_file"], r"C:\secrets\ftp.txt")
        self.assertEqual(patch["vault"]["passwordFile"], r"C:\secrets\ftp.txt")
        self.assertEqual(patch["hpc"]["template"], "MTDJobs")
        text = json.dumps(patch, ensure_ascii=False)
        self.assertNotIn("SHOULD-NEVER-BE-READ", text)
        self.assertNotIn('"password"', text.lower())


class TestBuildPatchValidation(unittest.TestCase):
    def _values(self, **overrides):
        values = dlg.form_values(_profile())
        values.update(overrides)
        return values

    def test_empty_database_refused(self):
        with self.assertRaises(ValueError):
            dlg.build_patch(self._values(db_database=" "), _profile())

    def test_empty_server_refused(self):
        with self.assertRaises(ValueError):
            dlg.build_patch(self._values(db_server=""), _profile())

    def test_empty_prod_list_refused(self):
        with self.assertRaises(ValueError) as ctx:
            dlg.build_patch(self._values(db_prod_dbs="  ; ，"), _profile())
        self.assertIn("生产库", str(ctx.exception))

    def test_user_password_requires_login_and_file(self):
        with self.assertRaises(ValueError):
            dlg.build_patch(self._values(db_login=""), _profile())
        with self.assertRaises(ValueError):
            dlg.build_patch(self._values(db_password_file=""), _profile())

    def test_windows_auth_drops_login_and_password_path(self):
        patch = dlg.build_patch(
            self._values(db_connection_mode="Windows", db_login="sa",
                         db_password_file=r"C:\secrets\sql.txt"),
            _profile())
        self.assertEqual(patch["db"]["connectionMode"], "Windows")
        self.assertEqual(patch["db"]["login"], "")
        self.assertEqual(patch["db"]["sqlPasswordFile"], "")

    def test_ftp_requires_uri(self):
        with self.assertRaises(ValueError):
            dlg.build_patch(self._values(vault_kind="ftp", vault_uri=""), _profile())

    def test_ftp_with_login_requires_password_file(self):
        """带登录名的 FTP 必须配口令文件（否则写通道拿空口令去连）。

        回归（2026-11-25 内网）：对话框只收 DB/HPC 口令，FTP 口令无处可填，
        地形上传时认证失败、写者裸崩。
        """
        with self.assertRaises(ValueError) as ctx:
            dlg.build_patch(self._values(vault_password_file=""), _profile())
        self.assertIn("口令文件", str(ctx.exception))
        self.assertIn("FTP", str(ctx.exception))

    def test_anonymous_ftp_does_not_require_password_file(self):
        patch = dlg.build_patch(
            self._values(vault_uri="ftp://10.0.0.59:21", vault_password_file=""),
            _profile())
        self.assertEqual(patch["vault"]["passwordFile"], "")

    def test_shared_requires_root(self):
        with self.assertRaises(ValueError):
            dlg.build_patch(self._values(vault_kind="shared", vault_root=""), _profile())

    def test_unknown_backend_refused(self):
        with self.assertRaises(ValueError):
            dlg.build_patch(self._values(db_backend="odbc"), _profile())

    def test_hpc_auth_pair_must_be_complete(self):
        with self.assertRaises(ValueError):
            dlg.build_patch(self._values(hpc_login="Administrator",
                                         hpc_password_file=""), _profile())

    def test_prod_list_accepts_mixed_separators(self):
        patch = dlg.build_patch(self._values(db_prod_dbs="A，B, A; C"), _profile())
        self.assertEqual(patch["db"]["prodDbNames"], ["A", "B", "C"])

    def test_tls_flag_is_normalized_to_bool(self):
        patch = dlg.build_patch(self._values(hpc_insecure_tls="true"), _profile())
        self.assertIs(patch["hpc"]["insecureTls"], True)


class TestSummaries(unittest.TestCase):
    def test_profile_summary_includes_targets_without_secrets(self):
        text = dlg.profile_summary(_profile())
        self.assertIn("WIN-D1CV4QF2COF", text)
        self.assertIn("MUPDB_sandbox", text)
        self.assertIn("ftp://u@10.0.0.59:21", text)
        self.assertIn("https://10.0.0.64", text)
        self.assertNotIn("SHOULD", text)

    def test_local_hpc_summary(self):
        profile = _profile(hpc={"isLocal": True, "url": ""})
        self.assertIn("HPC：本机", dlg.profile_summary(profile))

    def test_profile_summary_none(self):
        self.assertEqual(dlg.profile_summary(None), "")

    def test_format_test_result(self):
        result = {
            "ok": False,
            "checks": [
                {"name": "db", "ok": True, "detail": "DB_NAME()=MUPDB_sandbox"},
                {"name": "vault", "ok": False, "detail": "FTP 3 秒内不可达"},
            ],
            "warning": "该库不在生产名单",
        }
        text = dlg.format_test_result(result)
        self.assertIn("连接测试未通过", text)
        self.assertIn("✓ 数据库", text)
        self.assertIn("✗ Vault", text)
        self.assertIn("FTP 3 秒内不可达", text)
        self.assertIn("⚠ 该库不在生产名单", text)

    def test_format_test_result_empty(self):
        self.assertIn("没有返回结果", dlg.format_test_result(None))


class TestSelectionAndMerge(unittest.TestCase):
    def test_pick_initial_prefers_active(self):
        profiles = [{"name": "A", "db": {"supported": True}},
                    {"name": "B", "db": {"supported": True}}]
        self.assertEqual(dlg.pick_initial_name(profiles, "B"), "B")

    def test_pick_initial_falls_back_to_supported(self):
        profiles = [{"name": "MySQL", "db": {"supported": False}},
                    {"name": "SQL", "db": {"supported": True}}]
        self.assertEqual(dlg.pick_initial_name(profiles, "不存在"), "SQL")

    def test_pick_initial_empty(self):
        self.assertEqual(dlg.pick_initial_name([], "x"), "")

    def test_merge_profile_patch_is_section_shallow(self):
        merged = dlg.merge_profile_patch(
            _profile(), {"db": {"database": "X_sandbox"}, "vault": {"kind": "local"}})
        self.assertEqual(merged["db"]["database"], "X_sandbox")
        self.assertEqual(merged["db"]["server"], r"WIN-D1CV4QF2COF\MUP")
        self.assertEqual(merged["vault"]["kind"], "local")
        self.assertEqual(merged["hpc"]["url"], "https://10.0.0.64")
        # 原对象不被修改
        self.assertEqual(_profile()["db"]["database"], "MUPDB_sandbox")


class TestSecretPath(unittest.TestCase):
    def test_under_localappdata_and_sanitized(self):
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"C:\Users\x\AppData\Local"}):
            path = dlg.default_secret_path("sql", "沙箱 库/副本:1")
        self.assertEqual(Path(path).parent,
                         Path(r"C:\Users\x\AppData\Local") / "WT_Automation" / "secrets")
        self.assertTrue(Path(path).name.startswith("sql_"))
        self.assertNotIn("/", Path(path).name)
        self.assertNotIn(":", Path(path).name)

    def test_empty_name_still_usable(self):
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"C:\x"}):
            path = dlg.default_secret_path("hpc", "  ")
        self.assertTrue(Path(path).name.startswith("hpc_"))

    def test_secret_kind_maps_fields_to_documented_prefixes(self):
        """使用说明 §1.4 的口令文件名是 {sql|hpc|ftp}_<配置名>.txt。"""
        self.assertEqual(dlg.secret_kind_for("db_password_file"), "sql")
        self.assertEqual(dlg.secret_kind_for("hpc_password_file"), "hpc")
        self.assertEqual(dlg.secret_kind_for("vault_password_file"), "ftp")
        self.assertEqual(dlg.secret_kind_for("other_secret"), "other")


class TestMupLoginMemoryCombo(unittest.TestCase):
    """登录名格子必须是可编辑下拉：列出记录过的账号，也允许直接输新账号。"""

    @classmethod
    def setUpClass(cls):
        import sys
        import tkinter as tk
        from tkinter import ttk
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from _tk_support import shared_tk_root
        cls.tk = tk
        cls.ttk = ttk
        cls.tk_root, cls.root = shared_tk_root()

    def test_mup_login_field_is_editable_combo_with_memory_values(self):
        dialog = object.__new__(dlg.MupProfileDialog)
        dialog.vars = {}
        dialog.mup_login_combo = None
        frame = self.tk.Frame(self.root)
        self.addCleanup(frame.destroy)
        with mock.patch.object(dlg.mp, "known_mup_logins",
                               return_value=["20251080", "ZhangSan"]):
            entry = dialog._entry(frame, "登录名", "mup_login", row=0, col=2)
        self.assertIs(dialog.mup_login_combo, entry)
        self.assertEqual(list(entry.cget("values")), ["20251080", "ZhangSan"])
        # 不是 readonly：操作员可以直接敲一个库里已有的新账号（写者会失败即闭）
        self.assertEqual(str(entry.cget("state")), "normal")
        self.assertEqual(dialog.vars["mup_login"].get(), "")

    def test_other_fields_stay_plain_entries(self):
        dialog = object.__new__(dlg.MupProfileDialog)
        dialog.vars = {}
        dialog.mup_login_combo = None
        frame = self.tk.Frame(self.root)
        self.addCleanup(frame.destroy)
        entry = dialog._entry(frame, "数据库", "db_database", row=0, col=0)
        self.assertNotIsInstance(entry, self.ttk.Combobox)
        self.assertIsNone(dialog.mup_login_combo)


if __name__ == "__main__":
    unittest.main()
