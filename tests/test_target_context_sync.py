# -*- coding: utf-8 -*-
"""Global canonical target_db_var / target_vault_var sync & persistence tests (W63)."""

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

    def test_persistence_save_and_restore_target_db_and_vault(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "launcher_state.json"
            with mock.patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", str(state_file)):
                app1 = WT_Launcher.LauncherApp(self.root)
                app1.target_db_var.set("MUPLocalDb_Persisted")
                app1.target_vault_var.set(r"E:\SharedVault\Persisted")
                app1._save_launcher_state()

                saved = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["targetDb"], "MUPLocalDb_Persisted")
                self.assertEqual(saved["targetVault"], r"E:\SharedVault\Persisted")

                app2 = WT_Launcher.LauncherApp(self.root)
                app2._ensure_ui_mode_built("simple")
                app2._ensure_ui_mode_built("wizard")
                self.assertEqual(app2.target_db_var.get(), "MUPLocalDb_Persisted")
                self.assertEqual(app2.target_vault_var.get(), r"E:\SharedVault\Persisted")
                self.assertEqual(app2.simple_db_var.get(), "MUPLocalDb_Persisted")
                self.assertEqual(app2.wizard_db_var.get(), "MUPLocalDb_Persisted")

    def test_db_change_resets_prod_grant_and_never_runs_sync_sql(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
