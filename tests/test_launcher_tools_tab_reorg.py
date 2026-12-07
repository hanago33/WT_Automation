# -*- coding: utf-8 -*-
"""Unit tests for WT_Launcher Tab 2 tools reorganization, LAN service control card,
step selection inversion, and failure selection habit improvements.
"""
import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch, MagicMock
import tkinter as tk

import WT_Launcher
import wt_theme
import wt_queue_selfcheck
import text_tools


class TestLauncherToolsTabReorg(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 进程内只允许一个 Tk 根窗口：第二个 Tk() 会让 tkinter 的默认根仍指向
        # 第一个解释器，而 open_txt2wtg_tool 内部用无 master 的 StringVar 绑定
        # 表单，结果变量落在另一个解释器里、Entry 写入读不到（整套跑时预览空）。
        try:
            from tests._tk_support import shared_tk_root
        except ImportError:
            from _tk_support import shared_tk_root
        try:
            _tk, cls.root = shared_tk_root()
        except unittest.SkipTest:
            cls.root = None

    def test_text_data_studio_exports(self):
        """Ensure text_tools exports both App and aliases TextDataStudioApp/TextToolsApp."""
        self.assertTrue(hasattr(text_tools, "TextDataStudioApp"))
        self.assertTrue(hasattr(text_tools, "TextToolsApp"))
        self.assertIs(text_tools.TextDataStudioApp, text_tools.App)

    def test_launcher_methods_exist(self):
        """Verify launcher has the new consolidated methods."""
        app_cls = WT_Launcher.LauncherApp
        self.assertTrue(callable(getattr(app_cls, "open_text_data_tools", None)))
        self.assertTrue(callable(getattr(app_cls, "open_txt2wtg_tool", None)))
        self.assertTrue(callable(getattr(app_cls, "_build_lan_service_control_card", None)))
        self.assertTrue(callable(getattr(app_cls, "_refresh_lan_service_status", None)))
        self.assertTrue(callable(getattr(app_cls, "_invert_step_checks", None)))
        self.assertTrue(callable(getattr(app_cls, "_select_failed_step_checks", None)))
        self.assertTrue(callable(getattr(app_cls, "_update_step_selection_count", None)))

    def test_step_selection_invert_and_count(self):
        """Test inverting step checkboxes and updating selection count."""
        if self.root is None:
            self.skipTest("No Tk display available")

        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.step_check_vars = {
            "step_01": tk.BooleanVar(value=True),
            "step_02": tk.BooleanVar(value=False),
            "step_03": tk.BooleanVar(value=False),
        }
        app.step_selection_count_var = tk.StringVar(value="")

        # Initial count
        app._update_step_selection_count()
        self.assertEqual(app.step_selection_count_var.get(), "已选 1/3 步")

        # Invert checks
        app._invert_step_checks()
        self.assertFalse(app.step_check_vars["step_01"].get())
        self.assertTrue(app.step_check_vars["step_02"].get())
        self.assertTrue(app.step_check_vars["step_03"].get())
        self.assertEqual(app.step_selection_count_var.get(), "已选 2/3 步")

    def test_step_selection_failed_only(self):
        """Test selecting only failed steps based on last run report."""
        if self.root is None:
            self.skipTest("No Tk display available")

        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.step_check_vars = {
            "step_01": tk.BooleanVar(value=True),
            "step_02": tk.BooleanVar(value=True),
            "step_03": tk.BooleanVar(value=True),
        }
        app.step_selection_count_var = tk.StringVar(value="")
        app._append_log = MagicMock()

        # Mock last run report with step_02 failed
        mock_report = {
            "stepResults": [
                {"stepId": "step_01", "status": "success"},
                {"stepId": "step_02", "status": "failed"},
                {"stepId": "step_03", "status": "passed"},
            ]
        }
        app._load_last_run_report = MagicMock(return_value=(mock_report, "mock_path.json"))

        app._select_failed_step_checks()
        self.assertFalse(app.step_check_vars["step_01"].get())
        self.assertTrue(app.step_check_vars["step_02"].get())
        self.assertFalse(app.step_check_vars["step_03"].get())
        self.assertEqual(app.step_selection_count_var.get(), "已选 1/3 步")

    def test_lan_service_control_card_ui(self):
        """Test building the LAN service control card and refreshing status."""
        if self.root is None:
            self.skipTest("No Tk display available")

        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.theme = wt_theme.get_palette()

        frame = tk.Frame(self.root)
        try:
            with patch.object(wt_queue_selfcheck, "port_open", return_value=True):
                card = app._build_lan_service_control_card(frame)
                self.assertIsNotNone(card)
                self.assertTrue(hasattr(app, "lan_status_badge_queue"))
                self.assertTrue(hasattr(app, "lan_status_badge_monitor"))

                # Test probing synchronously with ports open
                app._refresh_lan_service_status(async_probe=False)
                self.assertIn("运行中", app.lan_status_badge_queue.cget("text"))
                self.assertIn("运行中", app.lan_status_badge_monitor.cget("text"))

            # Test probing synchronously with ports closed
            with patch.object(wt_queue_selfcheck, "port_open", return_value=False):
                app._refresh_lan_service_status(async_probe=False)
                self.assertIn("未启动", app.lan_status_badge_queue.cget("text"))
                self.assertIn("未启动", app.lan_status_badge_monitor.cget("text"))
        finally:
            getattr(frame, "destroy")()

    def test_txt2wtg_dialog_builds(self):
        """常用工具箱的 TXT→WTG 对话框应能构建（防 Tk 参数/布局回归）。"""
        if self.root is None:
            self.skipTest("No Tk display available")
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.theme = wt_theme.get_palette()
        dialog = None
        try:
            app.open_txt2wtg_tool()
            dialog = app._txt2wtg_dialog
            self.assertIsNotNone(dialog)
            dialog.update_idletasks()
            self.assertTrue(dialog.winfo_exists())
        finally:
            if dialog is not None:
                try:
                    getattr(dialog, "destroy")()
                except Exception:
                    pass
                app._txt2wtg_dialog = None

    @staticmethod
    def _walk(widget):
        yield widget
        for child in widget.winfo_children():
            yield from TestLauncherToolsTabReorg._walk(child)

    def test_txt2wtg_preview_chart_and_success_prompt(self):
        """预览可切曲线图；生成成功必须弹一次明确提示。"""
        if self.root is None:
            self.skipTest("No Tk display available")
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.theme = wt_theme.get_palette()
        tmp = tempfile.mkdtemp(prefix="txt2wtg_ui_")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "10MW_D230.txt")
        with open(src, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("风速 功率 推力\n3.0 120.0 0.964\n"
                         "4.0 599.0 0.789\n5.0 1200.0 0.700\n")
        out = os.path.join(tmp, "10MW_D230.wtg")
        dialog = None
        try:
            app.open_txt2wtg_tool()
            dialog = app._txt2wtg_dialog
            dialog.update_idletasks()
            widgets = list(self._walk(dialog))
            entries = [w for w in widgets if isinstance(w, tk.Entry)]

            def _entry_for(label_text):
                for entry in entries:
                    try:
                        info = entry.grid_info()
                    except Exception:  # noqa: BLE001
                        continue
                    for child in entry.master.winfo_children():
                        if not isinstance(child, tk.Label):
                            continue
                        if str(child.cget("text")) != label_text:
                            continue
                        try:
                            label_info = child.grid_info()
                        except Exception:  # noqa: BLE001
                            continue
                        if (int(info.get("row", -1)) ==
                                int(label_info.get("row", -2)) and
                                int(info.get("column", -1)) >
                                int(label_info.get("column", -2))):
                            return entry
                self.fail("找不到参数输入框：{}".format(label_text))

            input_entry = _entry_for("功率曲线 TXT")
            output_entry = _entry_for("输出 .wtg")
            for entry, value in ((input_entry, src), (output_entry, out),
                                 (_entry_for("风轮直径"), "230"),
                                 (_entry_for("额定功率"), "10000")):
                entry.delete(0, tk.END)
                entry.insert(0, value)
            buttons = [w for w in widgets if isinstance(w, tk.Button)]
            preview = [b for b in buttons if "解析并预览" in str(b.cget("text"))]
            self.assertTrue(preview)
            preview[0].invoke()
            dialog.update()
            trees = [w for w in widgets if w.winfo_class() == "Treeview"]
            self.assertTrue(any(len(t.get_children()) for t in trees),
                            "预览应先显示数据表行")
            chart_btn = [b for b in buttons if "曲线图" in str(b.cget("text"))]
            self.assertTrue(chart_btn)
            chart_btn[0].invoke()
            # 切换视图会触发 Canvas <Configure>，重绘走 after_idle；共享 Tk root 下
            # 事件顺序与单跑不同，轮询到图元出现再断言（生产 mainloop 不受影响）。
            deadline = time.time() + 2.0
            canvases = []
            while time.time() < deadline:
                dialog.update()
                dialog.update_idletasks()
                canvases = [w for w in self._walk(dialog)
                            if isinstance(w, tk.Canvas)]
                if any(len(c.find_all()) > 5 for c in canvases):
                    break
                time.sleep(0.02)
            self.assertTrue(any(len(c.find_all()) > 5 for c in canvases),
                            "曲线图应画出坐标轴/曲线")
            generate = [b for b in buttons if "生成 .wtg" in str(b.cget("text"))]
            self.assertTrue(generate)
            with patch.object(WT_Launcher.messagebox, "showinfo") as info:
                generate[0].invoke()
                dialog.update()
            info.assert_called_once()
            self.assertTrue(os.path.isfile(out))
        finally:
            if dialog is not None:
                try:
                    getattr(dialog, "destroy")()
                except Exception:
                    pass
                app._txt2wtg_dialog = None

    def test_batch_mast_queue_entry_accessible(self):
        """Verify batch mast queue helper is accessible via method on LauncherApp."""
        app_cls = WT_Launcher.LauncherApp
        self.assertTrue(callable(getattr(app_cls, "open_batch_mast_queue", None)))


if __name__ == "__main__":
    unittest.main()
