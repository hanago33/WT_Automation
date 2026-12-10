# -*- coding: utf-8 -*-
"""Verify the 3 standalone Qt tools inherit read-only canonical DB/Vault context (W63)."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import WT_Launcher
import wt_theme_qt as _qt_theme
from tests._tk_support import shared_tk_root

try:
    import wt_batch_import_qt as _bqt
    import wt_library_catalog_qt as _cqt
    import wt_project_tree_qt as _pqt
    _QT_OK = _bqt.is_qt_available() and _cqt.QT_AVAILABLE and _pqt.QT_AVAILABLE
except Exception:  # noqa: BLE001
    _QT_OK = False


@unittest.skipUnless(_QT_OK, "PySide6 不可用")
class TestToolsShareTargetContext(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tk, cls.root = shared_tk_root()
        cls.app_qt = _qt_theme.ensure_qapplication()

    def test_empty_canonical_db_shows_info_and_aborts_openers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "launcher_state.json"
            with mock.patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", str(state_file)):
                app = WT_Launcher.LauncherApp(self.root)
                app.target_db_var.set("")
                with mock.patch.object(app, "_datalayer_dlg") as m_dlg, \
                     mock.patch("wt_project_tree_qt.open_project_tree_qt") as m_tree, \
                     mock.patch("wt_library_catalog_qt.open_library_catalog_qt") as m_cat, \
                     mock.patch("wt_batch_import_qt.open_batch_tools_workbench_qt") as m_batch:
                    app.open_project_tree_inspector()
                    app.open_library_catalog()
                    app.open_batch_tools_workbench()

                self.assertEqual(m_dlg.call_count, 3)
                for call_args in m_dlg.call_args_list:
                    self.assertEqual(call_args.args[0], "showinfo")
                m_tree.assert_not_called()
                m_cat.assert_not_called()
                m_batch.assert_not_called()

    def test_openers_forward_canonical_db_and_vault_and_dialogs_are_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "launcher_state.json"
            with mock.patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", str(state_file)):
                app = WT_Launcher.LauncherApp(self.root)
                app.target_db_var.set("MUPLocalDb_Shared")
                app.target_vault_var.set(r"E:\Vault\SharedRoot")

                with mock.patch("wt_project_tree_qt.open_project_tree_qt") as m_tree:
                    app.open_project_tree_inspector()
                    self.assertEqual(m_tree.call_args.kwargs["default_db"], "MUPLocalDb_Shared")
                    self.assertEqual(m_tree.call_args.kwargs["default_vault"], r"E:\Vault\SharedRoot")
                    self.assertIs(m_tree.call_args.kwargs["show_notes"], False)

                with mock.patch("wt_library_catalog_qt.open_library_catalog_qt") as m_cat:
                    app.open_library_catalog()
                    self.assertEqual(m_cat.call_args.kwargs["default_db"], "MUPLocalDb_Shared")
                    self.assertEqual(m_cat.call_args.kwargs["default_vault"], r"E:\Vault\SharedRoot")
                    self.assertIs(m_cat.call_args.kwargs["show_notes"], False)

                with mock.patch("wt_batch_import_qt.open_batch_tools_workbench_qt") as m_batch:
                    app.open_batch_tools_workbench()
                    self.assertEqual(m_batch.call_args.kwargs["default_db"], "MUPLocalDb_Shared")
                    self.assertEqual(m_batch.call_args.kwargs["default_vault"], r"E:\Vault\SharedRoot")
                    self.assertIs(m_batch.call_args.kwargs["show_notes"], False)

        # Verify all 3 dialogs remove redundant selectors & display read-only context bar
        tree_dlg = _pqt.ProjectTreeDialogQt(
            None, default_db="MUPLocalDb_Shared", default_vault=r"E:\Vault\SharedRoot", auto_refresh=False
        )
        self.addCleanup(tree_dlg.close)
        self.assertFalse(hasattr(tree_dlg, "_db_combo"))
        self.assertFalse(hasattr(tree_dlg, "_vault_combo"))
        self.assertIn("MUPLocalDb_Shared", tree_dlg._context_lbl.text())
        self.assertIn(r"E:\Vault\SharedRoot", tree_dlg._context_lbl.text())

        cat_dlg = _cqt.LibraryCatalogDialogQt(
            None, default_db="MUPLocalDb_Shared", default_vault=r"E:\Vault\SharedRoot", auto_refresh=False
        )
        self.addCleanup(cat_dlg.close)
        self.assertFalse(hasattr(cat_dlg, "_db_combo"))
        self.assertFalse(hasattr(cat_dlg, "_vault_combo"))
        self.assertFalse(hasattr(cat_dlg, "_apply_cb"))
        self.assertIn("MUPLocalDb_Shared", cat_dlg._context_lbl.text())
        self.assertIn(r"E:\Vault\SharedRoot", cat_dlg._context_lbl.text())
        self.assertIs(cat_dlg._write_mode_combo.currentData(), False)
        self.assertFalse(cat_dlg._allow_prod_cb.isEnabled())
        self.assertEqual(cat_dlg._allow_prod_cb.styleSheet(), "")
        self.assertEqual(cat_dlg.catalog._btn_health_check.text(), "🩺 资料库体检")

        batch_dlg = _bqt.BatchToolsWorkbenchQt(
            None, default_db="MUPLocalDb_Shared", default_vault=r"E:\Vault\SharedRoot"
        )
        self.addCleanup(batch_dlg.close)
        self.assertFalse(hasattr(batch_dlg, "_db_combo"))
        self.assertFalse(hasattr(batch_dlg, "_vault_combo"))
        self.assertFalse(hasattr(batch_dlg, "_btn_chk"))
        self.assertFalse(hasattr(batch_dlg, "_apply_cb"))
        self.assertIn("MUPLocalDb_Shared", batch_dlg._context_lbl.text())
        self.assertIn(r"E:\Vault\SharedRoot", batch_dlg._context_lbl.text())
        self.assertIs(batch_dlg._write_mode_combo.currentData(), True)
        self.assertTrue(batch_dlg._allow_prod_cb.isEnabled())
        self.assertEqual(batch_dlg._allow_prod_cb.styleSheet(), "")

    def test_show_notes_toggle_hides_db_vault_context_and_hints(self) -> None:
        """「显示详细说明」总开关关闭时，三个工具的库/Vault 条与解释小字默认不显示。"""
        tree_on = _pqt.ProjectTreeDialogQt(
            None, default_db="MUPLocalDb_Shared", default_vault=r"E:\Vault\SharedRoot",
            auto_refresh=False,
        )
        self.addCleanup(tree_on.close)
        self.assertTrue(tree_on._context_lbl.isVisibleTo(tree_on))

        cat_on = _cqt.LibraryCatalogDialogQt(
            None, default_db="MUPLocalDb_Shared", default_vault=r"E:\Vault\SharedRoot",
            auto_refresh=False,
        )
        self.addCleanup(cat_on.close)
        self.assertTrue(cat_on._context_lbl.isVisibleTo(cat_on))

        batch_on = _bqt.BatchToolsWorkbenchQt(
            None, default_db="MUPLocalDb_Shared", default_vault=r"E:\Vault\SharedRoot",
        )
        self.addCleanup(batch_on.close)
        self.assertTrue(batch_on._context_lbl.isVisibleTo(batch_on))

        tree_off = _pqt.ProjectTreeDialogQt(
            None, default_db="MUPLocalDb_Shared", default_vault=r"E:\Vault\SharedRoot",
            auto_refresh=False, show_notes=False,
        )
        self.addCleanup(tree_off.close)
        # 工程体检：整张上下文卡隐藏，标签随之不可见。
        self.assertFalse(tree_off._context_lbl.isVisibleTo(tree_off))

        cat_off = _cqt.LibraryCatalogDialogQt(
            None, default_db="MUPLocalDb_Shared", default_vault=r"E:\Vault\SharedRoot",
            auto_refresh=False, show_notes=False,
        )
        self.addCleanup(cat_off.close)
        self.assertFalse(cat_off._context_lbl.isVisibleTo(cat_off))
        # 功能控件不受说明开关影响。
        self.assertTrue(cat_off._write_mode_combo.isVisibleTo(cat_off))

        batch_off = _bqt.BatchToolsWorkbenchQt(
            None, default_db="MUPLocalDb_Shared", default_vault=r"E:\Vault\SharedRoot",
            show_notes=False,
        )
        self.addCleanup(batch_off.close)
        self.assertFalse(batch_off._context_lbl.isVisibleTo(batch_off))
        self.assertTrue(batch_off._write_mode_combo.isVisibleTo(batch_off))


if __name__ == "__main__":
    unittest.main()
