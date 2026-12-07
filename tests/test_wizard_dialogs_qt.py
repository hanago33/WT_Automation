# encoding: utf-8
"""wt_theme_qt & wt_wizard_dialogs_qt 测试：Slate 浅色主题统一、全链构建相关 PySide6 弹窗与回退。"""
import os
import sys
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import wt_theme  # noqa: E402
import wt_theme_qt  # noqa: E402
import wt_wizard_dialogs_qt as wdqt  # noqa: E402

_HAS_QT = wdqt.is_qt_available()


class ThemeQtTests(unittest.TestCase):

    def test_light_stylesheet_uses_main_palette_tokens(self):
        qss = wt_theme_qt.build_light_dialog_stylesheet()
        self.assertIn(wt_theme.PALETTE["bg"], qss)
        self.assertIn(wt_theme.PALETTE["card"], qss)
        self.assertIn(wt_theme.PALETTE["primary"], qss)
        self.assertIn(wt_theme.PALETTE["danger"], qss)
        self.assertIn("Microsoft YaHei UI", qss)


@unittest.skipUnless(_HAS_QT, "PySide6 不可用，跳过 Qt 弹窗测试")
class WizardDialogsQtTests(unittest.TestCase):

    def test_text_report_dialog_renders_and_copies(self):
        dlg = wdqt.TextReportDialogQt(
            None, "回灌审计报告", "共 2 项变更", "line1\nline2")
        try:
            self.assertEqual(dlg.windowTitle(), "回灌审计报告")
            self.assertEqual(dlg._editor.toPlainText(), "line1\nline2")
            dlg._copy_all()
            self.assertIn("已复制", dlg._copy_hint.text())
        finally:
            dlg.close()

    def test_danger_confirm_qt_enforces_exact_db_name_gate(self):
        dlg = wdqt.DangerConfirmDialogQt(
            None, "MUPLocalDb", detail="写入生产库", note="请谨慎")
        try:
            self.assertFalse(dlg._btn_confirm.isEnabled())
            dlg._entry.setText("WrongDb")
            self.assertFalse(dlg._btn_confirm.isEnabled())
            dlg._on_enter()
            self.assertFalse(dlg.result)

            # 忽略首尾空白与大小写
            dlg._entry.setText("  muplocaldb  ")
            self.assertTrue(dlg._btn_confirm.isEnabled())
            dlg._on_enter()
            self.assertTrue(dlg.result)
        finally:
            dlg.close()

    def test_excel_chain_ask_qt_mode_toggle_and_validation(self):
        defaults = {
            "work_dir": "C:/proj",
            "mode": "build",
            "template": "C:/tpl.xlsx",
            "xlsx": "C:/out.xlsx",
            "db": "MUPLocalDb_verify",
            "out_dir": "C:/out",
            "vault_root": "C:/out/vault",
            "apply": True,
            "allow_prod": False,
            "resume": False,
        }
        seen_errors = []

        def _validator(raw):
            if not raw["site_name"]:
                return "站点名不能为空"
            return None

        dlg = wdqt.ExcelChainAskDialogQt(None, defaults, validator=_validator)
        try:
            self.assertTrue(dlg._template_edit.isEnabled())
            dlg._radio_run.setChecked(True)
            self.assertFalse(dlg._template_edit.isEnabled())
            dlg._radio_build.setChecked(True)
            self.assertTrue(dlg._template_edit.isEnabled())

            # 校验失败时不关闭对话框
            with mock.patch.object(
                wdqt.QMessageBox, "critical",
                side_effect=lambda *_a: seen_errors.append(_a[-1]),
            ):
                dlg._on_confirm()
            self.assertEqual(seen_errors, ["站点名不能为空"])
            self.assertIsNone(dlg.result_values)

            # 补齐后校验通过并收集结果
            dlg._site_edit.setText("SiteA")
            dlg._resume_cb.setChecked(True)
            dlg._on_confirm()
            self.assertIsNotNone(dlg.result_values)
            self.assertEqual(dlg.result_values["site_name"], "SiteA")
            self.assertTrue(dlg.result_values["resume"])
            self.assertEqual(dlg.result_values["mode"], "build")
        finally:
            dlg.close()

    def test_step_range_selector_qt_defaults_and_confirm(self):
        options = ["1. s1 | 登录", "2. s2 | 导入", "3. s3 | 计算"]
        dlg = wdqt.StepRangeSelectorDialogQt(None, options)
        try:
            self.assertEqual(dlg._start_combo.currentIndex(), 0)
            self.assertEqual(dlg._end_combo.currentIndex(), 2)
            dlg._start_combo.setCurrentIndex(1)
            dlg._radio_append.setChecked(True)
            dlg._on_confirm()
            self.assertEqual(dlg.result_selection, (1, 2, "append"))
        finally:
            dlg.close()


if __name__ == "__main__":
    unittest.main()
