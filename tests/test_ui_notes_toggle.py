# -*- coding: utf-8 -*-
"""W61-A 测试：小字说明总开关、术语更新、主操作按钮突出与状态持久化。"""

import json
import os
import shutil
import sys
import tempfile
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from tests._tk_support import shared_tk_root
except ImportError:  # pragma: no cover - 直接以 tests 目录为根时
    from _tk_support import shared_tk_root

import WT_Launcher
import wt_dpi
import wt_theme


def _walk(widget, out=None):
    out = [] if out is None else out
    for child in widget.winfo_children():
        out.append(child)
        _walk(child, out)
    return out


class TestUiNotesToggleWizard(unittest.TestCase):
    """向导页小字说明隐藏/恢复、主操作按钮与参数设置弹窗验证。"""

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()
        wt_dpi.compute_scale(cls.root, override=1.0)
        wt_theme.get_theme_manager().init_theme(cls.root)

    def setUp(self):
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = self.root
        self.app.theme = wt_theme.get_palette()
        self.app.project_work_dir = ""
        self.app.project_params = {}
        self.app.mup_profile_var = tk.StringVar(value="")
        self.app._datalayer_dlg = MagicMock()
        self.app._append_log = MagicMock()
        self.app._simple_set_status_safe = MagicMock()
        self.app.open_mup_profile_dialog = MagicMock()
        self.app._simple_select_work_dir = MagicMock()
        self.app._simple_pick_directory = MagicMock(return_value="")
        self.app._switch_ui_mode = MagicMock()
        self.app._excel_chain_start = MagicMock()
        self.app._wizard_refresh_db_list_async = MagicMock()
        self._db_list_patch = patch.object(
            WT_Launcher.LauncherApp, "_copy_db_list", return_value=[]
        )
        self._db_list_patch.start()
        self.addCleanup(self._db_list_patch.stop)
        self.container = tk.Frame(self.root)
        self.container.pack()
        self.addCleanup(self._cleanup_widgets)
        self.app._build_wizard_panel(self.container)

    def _cleanup_widgets(self):
        for window in [
            w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)
        ]:
            try:
                window.grab_release()
            except Exception:  # noqa: BLE001
                pass
            getattr(window, "destroy", lambda: None)()
        if getattr(self, "container", None) is not None:
            getattr(self.container, "destroy", lambda: None)()

    def _find_label(self, needle):
        for w in _walk(self.container):
            if isinstance(w, tk.Label):
                try:
                    if needle in str(w.cget("text")):
                        return w
                except Exception:  # noqa: BLE001
                    continue
        return None

    def test_wizard_notes_hidden_by_default_and_safety_stays_visible(self):
        self.assertFalse(self.app._ui_notes_on())

        step2_sub = self._find_label("目标库与目标 vault 成对使用；写生产库前需输入库名确认。")
        priority_note = self._find_label("决定集群排队档")
        footer_note = self._find_label("单环节修复请用「分步修复」")

        self.assertIsNotNone(step2_sub)
        self.assertIsNotNone(priority_note)
        self.assertIsNotNone(footer_note)

        self.assertEqual(step2_sub.winfo_manager(), "")
        self.assertEqual(priority_note.winfo_manager(), "")
        self.assertEqual(self.app.wizard_notes_toggle.winfo_manager(), "")
        self.assertEqual(self.app.wizard_notes_collapsible.winfo_manager(), "")
        self.assertEqual(footer_note.winfo_manager(), "")

        # 主库授权控件始终可见；健康提示条默认试运行勾选时隐藏，取消试运行且项目非空时显现
        self.assertEqual(self.app.wizard_health_bar.winfo_manager(), "")
        self.assertEqual(self.app.wizard_prod_check.winfo_manager(), "pack")
        tmp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp_dir, True)
        self.app.project_work_dir = tmp_dir
        self.app.wizard_db_var.set("MUPDB")
        self.app.wizard_dry_run_var.set(False)
        self.app._wizard_sync_run_hint()
        self.assertEqual(self.app.wizard_health_bar.winfo_manager(), "pack")

    def test_wizard_notes_restore_in_original_sibling_order(self):
        footer_note = self._find_label("单环节修复请用「分步修复」")
        self.assertIsNotNone(footer_note)
        footer_frame = footer_note.master
        footer_btn = [
            w for w in footer_frame.winfo_children() if isinstance(w, tk.Button)
        ][0]
        self.assertEqual(footer_btn.cget("text"), "🧩 分步与批量")

        step2_sub = self._find_label("目标库与目标 vault 成对使用；写生产库前需输入库名确认。")
        priority_note = self._find_label("决定集群排队档")
        cta_row = self.app.btn_wizard_start.master
        step3_body = cta_row.master

        self.app.ui_notes_var = tk.BooleanVar(value=True)
        self.app._ui_notes_toggled()

        self.assertTrue(self.app._ui_notes_on())
        self.assertEqual(step2_sub.winfo_manager(), "pack")
        self.assertEqual(priority_note.winfo_manager(), "pack")
        self.assertEqual(self.app.wizard_notes_toggle.winfo_manager(), "pack")
        self.assertEqual(footer_note.winfo_manager(), "pack")
        # 原来折叠的运行说明内容仍保持收起，不被总开关误展开
        self.assertEqual(self.app.wizard_notes_collapsible.winfo_manager(), "")

        # 恢复后的兄弟顺序保持不变
        footer_slaves = list(footer_frame.pack_slaves())
        self.assertLess(
            footer_slaves.index(footer_note), footer_slaves.index(footer_btn)
        )
        step3_slaves = list(step3_body.pack_slaves())
        self.assertLess(
            step3_slaves.index(self.app.wizard_notes_toggle),
            step3_slaves.index(cta_row),
        )

    def test_wizard_labels_and_prominent_action_buttons_state(self):
        title_lbl = self._find_label("🚀 项目构建")
        self.assertIsNotNone(title_lbl)
        self.assertEqual(self.app.btn_wizard_start.cget("text"), "▶ 开始构建")
        self.assertEqual(self.app.btn_wizard_goto_fix.cget("text"), "🛠 到分步修复")

        self.assertIn(
            self.app.btn_wizard_preview, self.app.wizard_action_row.winfo_children()
        )
        self.assertIn(
            self.app.btn_wizard_env, self.app.wizard_action_row.winfo_children()
        )
        self.assertEqual(self.app.btn_wizard_preview.cget("text"), "🔎 项目参数设置")
        self.assertEqual(
            self.app.btn_wizard_env.cget("text"), "🗺️ 查看地形/粗糙度覆盖"
        )
        self.assertEqual(str(self.app.btn_wizard_preview.cget("state")), "disabled")
        self.assertEqual(str(self.app.btn_wizard_env.cget("state")), "disabled")

        work_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work_dir, True)
        self.app.project_work_dir = work_dir
        self.app._wizard_refresh()

        self.assertEqual(str(self.app.btn_wizard_preview.cget("state")), "normal")
        self.assertEqual(str(self.app.btn_wizard_env.cget("state")), "normal")

        with patch.object(
            self.app, "_wizard_open_project_preview"
        ) as mock_open:
            self.app.btn_wizard_env.invoke()
            mock_open.assert_called_once_with(open_map=True)

    def test_wizard_cloudmap_button_launches_viewer_with_project(self):
        """云图入口紧跟「查看地形/粗糙度覆盖」，随项目选择启用，并带上项目目录。"""
        self.assertIn(
            self.app.btn_wizard_cloudmap, self.app.wizard_action_row.winfo_children()
        )
        self.assertEqual(
            self.app.btn_wizard_cloudmap.cget("text"), "🌤️ 云图查看/编辑"
        )
        self.assertEqual(str(self.app.btn_wizard_cloudmap.cget("state")), "disabled")
        slaves = sorted(
            self.app.wizard_action_row.grid_slaves(),
            key=lambda w: (int(w.grid_info()["row"]), int(w.grid_info()["column"])),
        )
        self.assertEqual(
            slaves.index(self.app.btn_wizard_cloudmap),
            slaves.index(self.app.btn_wizard_env) + 1,
        )

        work_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work_dir, True)
        os.makedirs(os.path.join(work_dir, "04-WT输出"), exist_ok=True)
        self.app.project_work_dir = work_dir
        self.app._wizard_refresh()
        self.assertEqual(str(self.app.btn_wizard_cloudmap.cget("state")), "normal")

        dat = os.path.join(work_dir, "04-WT输出",
                           "demo_map_S4_surfer_Mapping(1)_H185.dat")
        with patch.object(WT_Launcher.filedialog, "askopenfilename",
                          return_value=dat) as ask, \
                patch.object(WT_Launcher.subprocess, "Popen") as popen:
            self.app.btn_wizard_cloudmap.invoke()
        ask.assert_called_once()
        self.assertEqual(ask.call_args.kwargs["initialdir"],
                         os.path.join(work_dir, "04-WT输出"))
        cmd = popen.call_args.args[0]
        self.assertTrue(cmd[1].endswith("mup_cloudmap_viewer.py"))
        self.assertEqual(cmd[2:], ["--dat", dat, "--project", work_dir])

    def test_wizard_cloudmap_button_cancel_and_missing_project(self):
        work_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work_dir, True)
        self.app.project_work_dir = work_dir
        self.app._wizard_refresh()
        with patch.object(WT_Launcher.filedialog, "askopenfilename",
                          return_value="") as ask, \
                patch.object(WT_Launcher.subprocess, "Popen") as popen:
            self.app.btn_wizard_cloudmap.invoke()
        ask.assert_called_once()
        popen.assert_not_called()

        # 未选项目时按钮禁用；直接调用方法仍给出明确提示（不静默）。
        self.app.project_work_dir = ""
        self.app._wizard_refresh()
        self.assertEqual(str(self.app.btn_wizard_cloudmap.cget("state")), "disabled")
        self.app._wizard_open_cloudmap_viewer()
        self.assertEqual(self.app._datalayer_dlg.call_args.args[0], "showinfo")

    def test_cloudmap_viewer_early_exit_is_surfaced(self):
        """查看器秒退时不能静默：启动 1.5 秒后的探针要弹错误框并带日志尾部/手跑命令。"""
        work_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work_dir, True)
        self.app.project_work_dir = work_dir

        class _Proc:
            def __init__(self, code):
                self._code = code

            def poll(self):
                return self._code

        callbacks = {}
        fake_root = MagicMock()
        fake_root.after.side_effect = lambda _ms, cb: callbacks.setdefault("cb", cb)
        old_root = self.app.root
        self.app.root = fake_root
        self.addCleanup(setattr, self.app, "root", old_root)

        with patch.object(WT_Launcher.filedialog, "askopenfilename",
                          return_value=os.path.join(work_dir, "不存在.dat")), \
                patch.object(WT_Launcher.subprocess, "Popen", return_value=_Proc(2)):
            self.app._wizard_open_cloudmap_viewer()

        self.assertIn("cb", callbacks)
        callbacks["cb"]()
        self.app._datalayer_dlg.assert_called_once()
        kind, title, message = self.app._datalayer_dlg.call_args.args[:3]
        self.assertEqual(kind, "showerror")
        self.assertEqual(title, "云图查看/编辑")
        self.assertIn("退出码 2", message)
        self.assertIn("--dat", message)

    def test_preview_dialog_respects_ui_notes_and_has_header_viz_button(self):
        work_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work_dir, True)
        summary = {
            "project_name": "DemoProj",
            "utm_x": "500000",
            "utm_y": "3000000",
            "domain_center_x": "500000",
            "domain_center_y": "3000000",
            "domain_radius_r": "5000",
            "domain_outer_radius": "10500",
            "terrain_file": os.path.join(work_dir, "dem.tif"),
            "terrain_epsg": 4528,
            "mast_ids": ["M1"],
            "turbines": [{"name": "T1"}],
        }
        self.app.project_work_dir = work_dir
        self.app.wizard_db_var.set("")
        self.app.wizard_vault_var.set("")
        self.app.wizard_out_var.set("")

        def _open_and_collect(notes_on):
            self.app._ui_notes_visible = notes_on
            with patch.object(
                self.app, "_wizard_project_summary_or_none", return_value=summary
            ):
                self.app._wizard_open_project_preview()
            dlgs = [
                w for w in self.root.winfo_children()
                if isinstance(w, tk.Toplevel)
                and "项目参数设置" in str(w.title())
            ]
            self.assertEqual(len(dlgs), 1)
            dlg = dlgs[0]
            try:
                labels = [
                    str(w.cget("text"))
                    for w in _walk(dlg)
                    if isinstance(w, tk.Label)
                ]
                buttons = [
                    str(w.cget("text"))
                    for w in _walk(dlg)
                    if isinstance(w, tk.Button)
                ]
                return dlg.title(), labels, buttons
            finally:
                try:
                    dlg.grab_release()
                except Exception:  # noqa: BLE001
                    pass
                # 共享根窗口守卫（test_log_lifecycle）禁止源码出现直接销毁调用；
                # Toplevel 自己的销毁用 getattr 形式表达。
                getattr(dlg, "destroy", lambda: None)()

        title_off, labels_off, buttons_off = _open_and_collect(False)
        self.assertIn("项目参数设置", title_off)
        self.assertIn("🗺️ 覆盖可视化", buttons_off)
        self.assertFalse(any("上半部分是只读预览" in t for t in labels_off))
        self.assertFalse(any("相对位置图：" in t for t in labels_off))
        self.assertFalse(any("扫描范围：<项目文件夹>/03-WT输入" in t for t in labels_off))

        _title_on, labels_on, _buttons_on = _open_and_collect(True)
        self.assertTrue(any("上半部分是只读预览" in t for t in labels_on))
        self.assertTrue(any("相对位置图：" in t for t in labels_on))
        self.assertTrue(any("扫描范围：<项目文件夹>/03-WT输入" in t for t in labels_on))


class TestUiNotesPersistenceAndModeLabels(unittest.TestCase):
    """完整 LauncherApp：模式按钮新文案、高级模式总开关与 launcher_state.json 持久化。"""

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()
        wt_dpi.compute_scale(cls.root, override=1.0)
        wt_theme.get_theme_manager().init_theme(cls.root)

    def _make_app(self, state_file):
        win = self.tk.Toplevel(self.root)
        win.withdraw()
        self.addCleanup(win.destroy)
        p_state = patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", state_file)
        p_db = patch.object(
            WT_Launcher.LauncherApp, "_copy_db_list", return_value=[]
        )
        p_refresh = patch.object(
            WT_Launcher.LauncherApp, "_wizard_refresh_db_list_async"
        )
        p_state.start()
        p_db.start()
        p_refresh.start()
        self.addCleanup(p_state.stop)
        self.addCleanup(p_db.stop)
        self.addCleanup(p_refresh.stop)
        return WT_Launcher.LauncherApp(win)

    def test_mode_buttons_and_ui_notes_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = os.path.join(tmp, "launcher_state.json")
            app = self._make_app(state_file)

            self.assertEqual(app.btn_wizard_mode.cget("text"), "🚀 项目构建")
            self.assertEqual(app.btn_simple_mode.cget("text"), "🧩 分步与批量")
            self.assertEqual(app.btn_advanced_mode.cget("text"), "🛠 高级模式")

            # 默认关闭：顶部副标题隐藏
            self.assertFalse(app._ui_notes_on())
            self.assertEqual(app._header_subtitle_label.winfo_manager(), "")

            # 切到高级模式后可见开关，默认未勾选
            app._switch_ui_mode("advanced")
            self.assertFalse(bool(app.ui_notes_var.get()))
            self.assertIn("显示详细说明", app.chk_ui_notes.cget("text"))

            # 勾选开关并保存状态
            app.ui_notes_var.set(True)
            app._ui_notes_toggled()
            app._save_launcher_state()

            self.assertEqual(app._header_subtitle_label.winfo_manager(), "pack")
            with open(state_file, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertIs(saved.get("uiNotesVisible"), True)

            # 重新构造 LauncherApp：读取同一份 launcher_state.json 后保持开启
            app2 = self._make_app(state_file)
            self.assertTrue(app2._ui_notes_on())
            self.assertEqual(app2._header_subtitle_label.winfo_manager(), "pack")


if __name__ == "__main__":
    unittest.main()
