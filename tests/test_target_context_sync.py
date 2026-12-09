# -*- coding: utf-8 -*-
"""Global canonical target_db_var / target_vault_var sync, vault auto-pairing & persistence tests (W63)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import WT_Launcher
from tests._tk_support import shared_tk_root


class TestTargetContextSync(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tk, cls.root = shared_tk_root()

    def _new_app(self, state_file: Path):
        with mock.patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", str(state_file)):
            return WT_Launcher.LauncherApp(self.root)

    def test_wizard_and_simple_share_canonical_db_and_vault_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "launcher_state.json"
            state_file.write_text(
                json.dumps({"targetDb": "MUPLocalDb_A", "targetVault": r"D:\Vault_A"}, ensure_ascii=False),
                encoding="utf-8",
            )
            app = self._new_app(state_file)
            app._ensure_ui_mode_built("wizard")
            app._ensure_ui_mode_built("simple")

            self.assertIs(app.target_db_var, app.wizard_db_var)
            self.assertIs(app.target_db_var, app.simple_db_var)
            self.assertIs(app.target_vault_var, app.wizard_vault_var)
            self.assertIs(app.target_vault_var, app.simple_vault_var)

            self.assertEqual(app.target_db_var.get(), "MUPLocalDb_A")
            self.assertEqual(app.target_vault_var.get(), r"D:\Vault_A")

            # Change from wizard var -> simple var reflects immediately
            app.wizard_db_var.set("MUPLocalDb_B")
            self.assertEqual(app.simple_db_var.get(), "MUPLocalDb_B")

            app.simple_vault_var.set(r"D:\Vault_B")
            self.assertEqual(app.wizard_vault_var.get(), r"D:\Vault_B")

            # Change back from simple var -> wizard var reflects immediately
            app.simple_db_var.set("MUPLocalDb_C")
            self.assertEqual(app.wizard_db_var.get(), "MUPLocalDb_C")

    def test_t1_first_boot_initial_vault_uses_profile_declared_vault_not_prod_root(self) -> None:
        """T1: 临时 state 目录首启时，target_vault_var 取 profile 声明路径而非生产 Vault 根。"""
        with tempfile.TemporaryDirectory() as tmp:
            prod_root = str(Path(tmp) / "MUP")
            profile_vault = str(Path(tmp) / "MUP" / "local_liao_guid")
            profiles = [
                {
                    "name": "MUP Local",
                    "db": {"database": "MUPLocalDb", "prodDbNames": ["MUPLocalDb"]},
                    "vault": {"kind": "local", "root": profile_vault},
                },
            ]
            state_file = Path(tmp) / "launcher_state.json"
            with mock.patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", str(state_file)), \
                 mock.patch("mup_profiles.effective_profiles", return_value=profiles), \
                 mock.patch("mup_profiles.active_profile", return_value=profiles[0]), \
                 mock.patch("mup_paths.production_vault_root", return_value=prod_root):
                app = WT_Launcher.LauncherApp(self.root)
                self.assertEqual(app.target_db_var.get(), "MUPLocalDb")
                self.assertEqual(app.target_vault_var.get(), profile_vault)
                self.assertNotEqual(app.target_vault_var.get(), prod_root)

                app._save_launcher_state()
                saved = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["targetVault"], profile_vault)

                app2 = WT_Launcher.LauncherApp(self.root)
                self.assertEqual(app2.target_db_var.get(), "MUPLocalDb")
                self.assertEqual(app2.target_vault_var.get(), profile_vault)

    def test_t2_saved_auto_vault_re_pairs_on_db_switch_while_manual_vault_preserved(self) -> None:
        """T2: 已保存 vault == 建议值时换库自动重配对；手选 vault != 建议值时换库不覆盖。"""
        with tempfile.TemporaryDirectory() as tmp:
            prod_root = str(Path(tmp) / "MUP")
            profile_vault = str(Path(tmp) / "MUP" / "local_liao_guid")
            profiles = [
                {
                    "name": "MUP Local",
                    "db": {"database": "MUPLocalDb", "prodDbNames": ["MUPLocalDb", "MUP_MAIN"]},
                    "vault": {"kind": "local", "root": profile_vault},
                },
                {
                    "name": "MUP Main FTP",
                    "db": {"database": "MUP_MAIN", "prodDbNames": ["MUPLocalDb", "MUP_MAIN"]},
                    "vault": {"kind": "ftp", "uri": "ftp://svc@10.102.96.50:21"},
                },
            ]
            state_file = Path(tmp) / "launcher_state.json"
            state_file.write_text(
                json.dumps({
                    "uiMode": "simple",
                    "uiModeV2": True,
                    "targetDb": "MUPLocalDb",
                    "targetVault": profile_vault,
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            with mock.patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", str(state_file)), \
                 mock.patch("mup_profiles.effective_profiles", return_value=profiles), \
                 mock.patch("mup_profiles.active_profile", return_value=profiles[0]), \
                 mock.patch("mup_paths.production_vault_root", return_value=prod_root):
                app = WT_Launcher.LauncherApp(self.root)
                self.assertEqual(app.ui_mode_var.get(), "simple")
                self.assertTrue(app._simple_vault_auto_active)
                with mock.patch.object(app, "_simple_vault_rows", return_value=[]):
                    app.simple_db_var.set("MUP_MAIN")
                self.assertEqual(app.target_vault_var.get(), "ftp://svc@10.102.96.50:21")

                # 重启恢复用户手选自定义路径（与建议值不等） -> 换库不被覆盖
                state_file.write_text(
                    json.dumps({
                        "uiMode": "simple",
                        "uiModeV2": True,
                        "targetDb": "MUPLocalDb",
                        "targetVault": r"D:\ManualUserVault",
                    }, ensure_ascii=False),
                    encoding="utf-8",
                )
                app_manual = WT_Launcher.LauncherApp(self.root)
                self.assertEqual(app_manual.ui_mode_var.get(), "simple")
                self.assertFalse(getattr(app_manual, "_simple_vault_auto_active", False))
                with mock.patch.object(app_manual, "_simple_vault_rows", return_value=[]):
                    app_manual.simple_db_var.set("MUP_MAIN")
                self.assertEqual(app_manual.target_vault_var.get(), r"D:\ManualUserVault")

    def test_t3_clear_target_db_clears_last_db_and_datalayer_note_does_not_overwrite_canonical(self) -> None:
        """T3 & P2-1/P2-9: 清空 target_db_var 后 _datalayer_last_db 归零且不回落旧库；单步记库不静默回填 canonical。"""
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "launcher_state.json"
            with mock.patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", str(state_file)):
                app = WT_Launcher.LauncherApp(self.root)
                app._ensure_ui_mode_built("simple")
                app.target_db_var.set("MUPLocalDb_CustomOld")
                self.assertEqual(app._datalayer_last_db, "MUPLocalDb_CustomOld")

                app.target_db_var.set("")
                self.assertEqual(app._datalayer_last_db, "")
                fallback_db = app._datalayer_default_db("weather")
                self.assertNotEqual(fallback_db, "MUPLocalDb_CustomOld")

                # _datalayer_note_target_db 仅更新 _datalayer_last_db，不改动 canonical target_db_var
                app._datalayer_note_target_db("MUPLocalDb_step_only")
                self.assertEqual(app._datalayer_last_db, "MUPLocalDb_step_only")
                self.assertEqual(app.target_db_var.get(), "")

    def test_reentrancy_guard_and_prod_grant_reset_without_sync_sql(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "launcher_state.json"
            with mock.patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", str(state_file)):
                app = WT_Launcher.LauncherApp(self.root)
                app._ensure_ui_mode_built("wizard")
                app._ensure_ui_mode_built("simple")
                app._wizard_prod_confirmed_for = "MUPOnline"
                app._wizard_prod_session_grant = ("MUPOnline", object())

                with mock.patch("mup_weather_import._query_rows", side_effect=AssertionError("sync SQL forbidden")):
                    app.simple_db_var.set("MUPLocalDb_New")

                self.assertEqual(app._wizard_prod_confirmed_for, "")
                self.assertIsNone(app._wizard_prod_session_grant)

                # _target_vault_syncing 重入保护：处于同步态时再次调用 _wizard_set_vault / _simple_set_vault 直接忽略
                app._simple_set_vault(r"D:\OuterAuto", auto=True)
                app._target_vault_syncing = True
                try:
                    app._wizard_set_vault(r"D:\NestedShouldSkip", auto=False)
                    app._simple_set_vault(r"D:\NestedShouldSkip2", auto=False)
                    app._simple_vault_text_changed()
                    app._wizard_vault_text_changed()
                finally:
                    app._target_vault_syncing = False
                self.assertEqual(app.target_vault_var.get(), r"D:\OuterAuto")
                self.assertTrue(app._simple_vault_auto_active)
                self.assertTrue(app._wizard_vault_auto_active)


if __name__ == "__main__":
    unittest.main()
