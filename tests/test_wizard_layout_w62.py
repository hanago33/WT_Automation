# -*- coding: utf-8 -*-
"""W62 验收测试：项目构建界面减法、默认值、试运行记录持久化与 CTA 合并。

遵循共享根守卫规范：所有容器/弹窗回收统一使用 getattr 形式。
"""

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
except ImportError:  # pragma: no cover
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


class TestWizardLayoutW62(unittest.TestCase):
    """覆盖 W62 施工单 1~8 项验收断言。"""

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()
        wt_dpi.compute_scale(cls.root, override=1.0)
        wt_theme.get_theme_manager().init_theme(cls.root)

    def _build_bare_app(self, profile=None):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.theme = wt_theme.get_palette()
        app.project_work_dir = ""
        app.project_params = {}
        app.mup_profile_var = tk.StringVar(value="")
        app._dry_run_passed = {}
        app._datalayer_dlg = MagicMock(return_value=True)
        app._append_log = MagicMock()
        app._simple_set_status_safe = MagicMock()
        app.open_mup_profile_dialog = MagicMock()
        app._simple_select_work_dir = MagicMock()
        app._simple_pick_directory = MagicMock(return_value="")
        app._switch_ui_mode = MagicMock()
        app._excel_chain_start = MagicMock(return_value=True)
        app._wizard_refresh_db_list_async = MagicMock()
        container = tk.Frame(self.root)
        container.pack()
        self.addCleanup(lambda c=container: getattr(c, "destroy", lambda: None)())
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_list", return_value=[]), \
                patch.object(WT_Launcher.LauncherApp, "_wizard_active_profile", return_value=profile):
            app._build_wizard_panel(container)
        return app, container

    def _sample_summary(self, work_dir):
        return {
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
            "masts": [{"mastName": "M1"}],
            "turbines": [{"name": "T1"}],
        }

    def _open_preview_dialog(self, app, work_dir):
        summary = self._sample_summary(work_dir)
        app.project_work_dir = work_dir
        with patch.object(app, "_wizard_project_summary_or_none", return_value=summary):
            app._wizard_open_project_preview()
        dlgs = [
            w for w in self.root.winfo_children()
            if isinstance(w, tk.Toplevel) and "项目参数设置" in str(w.title())
        ]
        self.assertEqual(len(dlgs), 1)
        dlg = dlgs[0]
        self.addCleanup(lambda d=dlg: (
            getattr(d, "grab_release", lambda: None)(),
            getattr(d, "destroy", lambda: None)(),
        ))
        return dlg, summary

    # ── 1. 三卡底色 ──────────────────────────────────────────────
    def test_three_step_cards_tinted_without_overwriting_semantic_widgets(self):
        app, _ = self._build_bare_app()
        theme = app.theme
        pairs = (
            (app._wizard_step1_card, theme["card_step1"], (app.wizard_mat_card, app.wizard_project_summary_label)),
            (app._wizard_step2_card, theme["card_step2"], (app.wizard_prod_warning_box, app.wizard_prod_grant_bar)),
            (app._wizard_step3_card, theme["card_step3"], (app.wizard_timeline_frame, app.wizard_health_bar)),
        )
        for card, expected_bg, excluded_frames in pairs:
            self.assertEqual(str(card.cget("bg")).lower(), expected_bg.lower())
            excluded_set = set(excluded_frames)
            for w in _walk(card):
                if not isinstance(w, tk.Label):
                    continue
                # 数字徽标（primary_soft）及 panel_soft/warning_soft 例外区除外
                cur = w
                skip = False
                while cur is not None and cur is not card:
                    if cur in excluded_set:
                        skip = True
                        break
                    cur = cur.master
                if skip:
                    continue
                if str(w.cget("bg")).lower() == str(theme["primary_soft"]).lower():
                    continue
                self.assertEqual(str(w.cget("bg")).lower(), expected_bg.lower())

        # 有项目+库时主 CTA 仍为 success 色
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        app.project_work_dir = tmp
        app.wizard_db_var.set("MUPDB")
        app._wizard_update_cta_state()
        self.assertEqual(str(app.btn_wizard_start.cget("bg")).lower(), theme["success"].lower())
        self.assertEqual(str(app.btn_wizard_workdir.cget("bg")).lower(), theme["primary"].lower())

    # ── 2. 详细设置页签迁移 ──────────────────────────────────────
    def test_detailed_settings_moved_to_second_notebook_tab(self):
        app, _ = self._build_bare_app()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        dlg, summary = self._open_preview_dialog(app, tmp)

        notebooks = [w for w in _walk(dlg) if "Notebook" in w.winfo_class()]
        # 外层：项目参数设置页签；内层：直接嵌入的 CFD/综合/极风 设置页签。
        self.assertEqual(len(notebooks), 2)
        nb = notebooks[0]
        tabs = [nb.tab(i, "text") for i in range(nb.index("end"))]
        self.assertEqual(tabs, ["参数与材料", "🛠 详细设置", "混排机型/版本"])

        # 参数与材料页不存在旧的「详细设置：CFD / 综合 / 极风…」入口
        tab_params_id = nb.tabs()[0]
        tab_params_widget = dlg.nametowidget(tab_params_id)
        old_btns = [
            w for w in _walk(tab_params_widget)
            if isinstance(w, tk.Button) and "详细设置：CFD" in str(w.cget("text"))
        ]
        self.assertEqual(old_btns, [])

        # 第 2 个页签直接嵌入三页设置，不再出现「打开详细设置…」二次弹窗按钮
        tab_detailed_widget = dlg.nametowidget(nb.tabs()[1])
        nested = [
            w for w in _walk(tab_detailed_widget)
            if "Notebook" in w.winfo_class()
        ]
        self.assertEqual(len(nested), 1)
        nested_tabs = [nested[0].tab(i, "text") for i in range(nested[0].index("end"))]
        self.assertEqual(nested_tabs, ["CFD 设置", "综合设置", "极风设置"])
        open_btns = [
            w for w in _walk(tab_detailed_widget)
            if isinstance(w, tk.Button) and "打开详细设置" in str(w.cget("text"))
        ]
        self.assertEqual(open_btns, [])

        # 切到「🛠 详细设置」页签不会另开 Toplevel 弹窗
        def _adv_dialogs():
            return [
                w for w in self.root.winfo_children()
                if isinstance(w, tk.Toplevel) and w is not dlg
            ]
        nb.select(1)
        self.root.update()
        self.assertEqual(_adv_dialogs(), [])

    # ── 3. 更多菜单与工作目录路径位置 ────────────────────────────
    def test_more_menu_commands_states_and_workdir_below_buttons(self):
        app, _ = self._build_bare_app()
        row1 = app.btn_wizard_workdir.master
        self.assertIs(app.btn_wizard_more.master, row1)
        self.assertEqual(app.btn_wizard_more.cget("text"), "⋯ 更多")
        self.assertIs(app.wizard_workdir_label.master, row1.master)
        slaves = list(row1.master.pack_slaves())
        self.assertLess(slaves.index(row1), slaves.index(app.wizard_workdir_label))

        # 无项目时前两项 disabled
        self.assertEqual(str(app.wizard_more_menu.entrycget(0, "state")), "disabled")
        self.assertEqual(str(app.wizard_more_menu.entrycget(1, "state")), "disabled")

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        app.project_work_dir = tmp
        app._wizard_refresh()
        self.assertEqual(str(app.wizard_more_menu.entrycget(0, "state")), "normal")
        self.assertEqual(str(app.wizard_more_menu.entrycget(1, "state")), "normal")

        # 运行期 btn_wizard_more 禁用
        app._wizard_set_run_lock(True)
        self.assertEqual(str(app.btn_wizard_more.cget("state")), "disabled")
        app._wizard_set_run_lock(False)
        self.assertEqual(str(app.btn_wizard_more.cget("state")), "normal")

        # 3 个命令可 invoke
        self.assertEqual(
            app.wizard_more_menu.index(tk.END),
            WT_Launcher.LauncherApp._WIZARD_MORE_ADV_ENTRY,
        )
        with patch.object(app, "_wizard_reparse_project") as m_rep, \
                patch.object(app, "_wizard_clear_project_selection") as m_clr, \
                patch.object(app, "_wizard_toggle_advanced") as m_adv:
            app.wizard_more_menu.invoke(0)
            app.wizard_more_menu.invoke(1)
            app.wizard_more_menu.invoke(WT_Launcher.LauncherApp._WIZARD_MORE_ADV_ENTRY)
        m_rep.assert_called_once()
        m_clr.assert_called_once()
        m_adv.assert_called_once()

    # ── 4. 参数设置弹窗：横条配色、小字开关、Vault 默认折叠 ─────
    def test_preview_section_accents_notes_toggle_and_vault_collapsed(self):
        app, _ = self._build_bare_app()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)

        # 默认 _ui_notes_on()=False
        app._ui_notes_visible = False
        dlg, _ = self._open_preview_dialog(app, tmp)

        # 5 个 section 顶部 4px 彩色横条颜色按序
        sections = [w for w in _walk(dlg) if isinstance(w, tk.LabelFrame)]
        self.assertEqual(len(sections), 5)
        bar_colors = []
        for sec in sections:
            first = sec.pack_slaves()[0]
            bar_colors.append(str(first.cget("bg")).lower())
        self.assertEqual(
            bar_colors,
            ["#3b82f6", "#10b981", "#0ea5e9", "#f59e0b", "#8b5cf6"],
        )

        # 解释小字未创建，数据键值行仍在
        labels_off = [str(w.cget("text")) for w in _walk(dlg) if isinstance(w, tk.Label)]
        self.assertFalse(any("上半部分是只读预览" in t for t in labels_off))
        self.assertFalse(any("项目构建与分步执行共用同一份" in t for t in labels_off))
        self.assertTrue(any("工程名" == t for t in labels_off))
        self.assertTrue(any("DemoProj" == t for t in labels_off))

        # Vault 区默认未 pack，点 toggle 后 pack
        self.assertEqual(app._vault_holder.winfo_manager(), "")
        self.assertEqual(app._vault_register_ctrl.winfo_manager(), "")
        self.assertIn("▸", app.vault_toggle.cget("text"))
        app.vault_toggle.invoke()
        self.assertEqual(app._vault_holder.winfo_manager(), "pack")
        self.assertEqual(app._vault_register_ctrl.winfo_manager(), "pack")
        self.assertIn("▾", app.vault_toggle.cget("text"))
        getattr(dlg, "grab_release", lambda: None)()
        getattr(dlg, "destroy", lambda: None)()

        # _ui_notes_on()=True 时详细设置页签说明创建并显示
        app._ui_notes_visible = True
        dlg2, _ = self._open_preview_dialog(app, tmp)
        labels_on = [str(w.cget("text")) for w in _walk(dlg2) if isinstance(w, tk.Label)]
        self.assertTrue(any("项目构建与分步执行共用同一份" in t for t in labels_on))

    # ── 5. 确认目标库卡默认值与降级提示 ──────────────────────────
    def test_step2_defaults_warning_box_and_hint_notes_visibility(self):
        app, _ = self._build_bare_app(profile=None)
        theme = app.theme
        self.assertIs(app.wizard_prod_var.get(), True)
        self.assertEqual(app.wizard_db_var.get(), "MUPDB")
        self.assertNotEqual(
            str(app.wizard_prod_check.cget("fg")).lower(),
            str(theme["danger"]).lower(),
        )

        # 警告盒为 warning_soft / warning，非 bold
        self.assertEqual(
            str(app.wizard_prod_warning_box.cget("bg")).lower(),
            str(theme["warning_soft"]).lower(),
        )
        self.assertEqual(
            str(app.wizard_prod_warning_box.cget("highlightbackground")).lower(),
            str(theme["warning"]).lower(),
        )
        warn_lbl = [w for w in app.wizard_prod_warning_box.winfo_children() if isinstance(w, tk.Label)][0]
        self.assertNotIn("bold", str(warn_lbl.cget("font")).lower())

        # 授权条「✕ 撤销授权」按钮保持 warning_soft，不被 step2 tint 染色
        self.assertEqual(
            str(app.btn_wizard_revoke_grant.cget("bg")).lower(),
            str(theme["warning_soft"]).lower(),
        )
        self.assertNotEqual(
            str(app.btn_wizard_revoke_grant.cget("bg")).lower(),
            str(theme["card_step2"]).lower(),
        )

        # allow_prod=False 健康提示不含「默认只读」旧口径
        health_blocked = app._wizard_db_health("MUPDB", allow_prod=False)
        self.assertNotIn("默认只读", health_blocked["message"])
        self.assertIn("允许写入主库", health_blocked["message"])

        # db/vault hint 默认隐藏，打开总开关后 pack
        self.assertEqual(app.wizard_db_hint_label.winfo_manager(), "")
        self.assertEqual(app.wizard_vault_hint_label.winfo_manager(), "")
        app.ui_notes_var = tk.BooleanVar(value=True)
        app._ui_notes_toggled()
        self.assertEqual(app.wizard_db_hint_label.winfo_manager(), "pack")
        self.assertEqual(app.wizard_vault_hint_label.winfo_manager(), "pack")

    # ── 6. 运行选项默认值与条件提示条 ────────────────────────────
    def test_run_options_defaults_and_conditional_hint_bar(self):
        app, _ = self._build_bare_app()
        self.assertIs(app.wizard_dry_run_var.get(), True)
        self.assertIs(app.wizard_skip_mapping_wait_var.get(), True)
        self.assertEqual(app.wizard_health_bar.winfo_manager(), "")

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        app.project_work_dir = tmp
        app.wizard_db_var.set("MUPLocalDb_demo_verify")
        app.wizard_dry_run_var.set(False)
        app._wizard_sync_run_hint()
        self.assertEqual(app.wizard_health_bar.winfo_manager(), "pack")

        app._wizard_record_dry_run_pass(tmp, "MUPLocalDb_demo_verify", "")
        self.assertEqual(app.wizard_health_bar.winfo_manager(), "")

    # ── 7. 试运行记录持久化与首次直写弹窗 ────────────────────────
    def test_dry_run_pass_persistence_and_first_direct_write_prompt(self):
        with tempfile.TemporaryDirectory() as tmp_state, \
                tempfile.TemporaryDirectory() as work_dir:
            state_file = os.path.join(tmp_state, "launcher_state.json")
            win = self.tk.Toplevel(self.root)
            win.withdraw()
            self.addCleanup(lambda w=win: getattr(w, "destroy", lambda: None)())

            with patch.object(WT_Launcher, "LAUNCHER_STATE_FILE", state_file), \
                    patch.object(WT_Launcher.LauncherApp, "_copy_db_list", return_value=[]), \
                    patch.object(WT_Launcher.LauncherApp, "_wizard_refresh_db_list_async"):
                app = WT_Launcher.LauncherApp(win)
                app._switch_ui_mode("wizard")
                app._wizard_record_dry_run_pass(work_dir, "MUPLocalDb_demo_verify", r"D:\vaultA")

                with open(state_file, "r", encoding="utf-8") as fh:
                    saved = json.load(fh)
                self.assertIn("dryRunPassed", saved)
                norm_dir = os.path.normcase(os.path.abspath(work_dir))
                self.assertIn(norm_dir, saved["dryRunPassed"])

                # 重建 app 后仍能识别通过记录，且 db/vault 不匹配时为假
                win2 = self.tk.Toplevel(self.root)
                win2.withdraw()
                self.addCleanup(lambda w=win2: getattr(w, "destroy", lambda: None)())
                app2 = WT_Launcher.LauncherApp(win2)
                self.assertTrue(app2._wizard_dry_run_pass_exists(work_dir, "MUPLocalDb_demo_verify", r"D:\vaultA"))
                self.assertFalse(app2._wizard_dry_run_pass_exists(work_dir, "OTHER_DB_verify", r"D:\vaultA"))
                self.assertFalse(app2._wizard_dry_run_pass_exists(work_dir, "MUPLocalDb_demo_verify", r"D:\vaultB"))

                # 无记录 + 非试运行：首次弹 askyesno（返回 False 不建库不起链），再次调用不重复弹
                app2._switch_ui_mode("wizard")
                app2.project_work_dir = work_dir
                app2.wizard_db_var.set("OTHER_DB_verify")
                app2.wizard_vault_var.set("")
                app2.wizard_dry_run_var.set(False)
                app2._wizard_launch_chain = MagicMock()
                app2._wizard_db_health = MagicMock()
                app2._datalayer_dlg = MagicMock(return_value=False)

                app2._wizard_start()
                self.assertEqual(app2._datalayer_dlg.call_count, 1)
                self.assertEqual(app2._datalayer_dlg.call_args.args[0], "askyesno")
                app2._wizard_launch_chain.assert_not_called()

                # 同一签名第二次调用不重复弹 askyesno（直接往后走）
                with patch.object(WT_Launcher.threading, "Thread"):
                    app2._wizard_start()
                self.assertEqual(app2._datalayer_dlg.call_count, 1)
                app2._wizard_set_busy(False)

                # 已有通过记录的签名完全不弹 askyesno
                app2.wizard_db_var.set("MUPLocalDb_demo_verify")
                app2.wizard_vault_var.set(r"D:\vaultA")
                app2._datalayer_dlg.reset_mock()
                with patch.object(WT_Launcher.threading, "Thread"):
                    app2._wizard_start()
                self.assertFalse(
                    any(c.args[0] == "askyesno" for c in app2._datalayer_dlg.call_args_list)
                )
                app2._wizard_set_busy(False)

                # _wizard_on_finish: 仅 code==0 且 dry_run=True 且未取消才记录
                app2.project_work_dir = work_dir
                app2._wizard_last_work_dir = work_dir
                app2._wizard_last_db = "FINISH_DRY_verify"
                app2._wizard_last_vault = ""
                app2._wizard_last_apply = False
                app2._excel_chain_last_report = None
                app2._wizard_on_finish("项目构建", 1, {"mode": "dry-run", "steps": []})
                self.assertFalse(app2._wizard_dry_run_pass_exists(work_dir, "FINISH_DRY_verify", ""))
                app2._wizard_on_finish("项目构建", 0, {"mode": "dry-run", "cancelled": True, "steps": []})
                self.assertFalse(app2._wizard_dry_run_pass_exists(work_dir, "FINISH_DRY_verify", ""))
                app2._wizard_on_finish("项目构建", 0, {"mode": "dry-run", "steps": []})
                self.assertTrue(app2._wizard_dry_run_pass_exists(work_dir, "FINISH_DRY_verify", ""))

    # ── 8. CTA 合并：单按钮切换开始/停止 ─────────────────────────
    def test_cta_single_button_toggles_start_and_stop(self):
        app, _ = self._build_bare_app()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        app.project_work_dir = tmp
        app.wizard_db_var.set("MUPDB")
        app._wizard_update_cta_state()

        self.assertIs(app.btn_wizard_stop, app.btn_wizard_start)
        cta_row = app.btn_wizard_start.master
        cta_buttons = [w for w in cta_row.winfo_children() if isinstance(w, tk.Button)]
        # 只有一个构建主 CTA + 打开输出目录 + 查看日志
        build_btns = [
            b for b in cta_buttons
            if "构建" in str(b.cget("text"))
        ]
        self.assertEqual(len(build_btns), 1)

        app._wizard_set_busy(True)
        self.assertEqual(app.btn_wizard_start.cget("text"), "⏹ 停止构建")
        self.assertEqual(str(app.btn_wizard_start.cget("bg")).lower(), app.theme["danger"].lower())
        self.assertEqual(str(app.btn_wizard_start.cget("state")), "normal")

        with patch.object(app, "_wizard_stop_clicked") as m_stop:
            app.btn_wizard_start.invoke()
        m_stop.assert_called_once()

        app._wizard_set_busy(False)
        self.assertEqual(app.btn_wizard_start.cget("text"), "▶ 开始构建")
        self.assertEqual(str(app.btn_wizard_start.cget("bg")).lower(), app.theme["success"].lower())
        self.assertEqual(str(app.btn_wizard_start.cget("state")), "normal")


if __name__ == "__main__":
    unittest.main()
