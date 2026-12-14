# -*- coding: utf-8 -*-
"""总控台自动模式 UI：滑动开关、遮罩锁定、blocked 续跑按钮与连接配置页签。"""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import tkinter as tk

import WT_Launcher
import wt_auto_mode
import wt_mup_profile_dialog as profile_dialog
import wt_theme
import wt_wizard_panel


class AutoModeUiHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = self.root
        self.app.theme = wt_theme.get_palette()
        self.app.project_work_dir = ""
        self.app.project_params = {}
        self.app.auto_mode_enabled = False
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
        self.container = tk.Frame(self.root)
        self.container.pack()
        self._db_list_patch = patch.object(
            WT_Launcher.LauncherApp, "_copy_db_list", return_value=[])
        self._db_list_patch.start()
        self.addCleanup(self._db_list_patch.stop)
        self.app._build_wizard_panel(self.container)
        self.addCleanup(self._destroy_container)

    def _destroy_container(self):
        container = getattr(self, "container", None)
        if container is not None:
            try:
                getattr(container, "destroy")()
            except Exception:  # noqa: BLE001
                pass


class AutoModeWizardTests(AutoModeUiHarness):
    def test_sliding_switch_and_mask_follow_auto_mode(self):
        app = self.app
        app._auto_mode_update_status = MagicMock()
        self.assertIsInstance(app.auto_mode_switch, wt_wizard_panel.AutoModeSwitch)
        self.assertFalse(app.auto_mode_switch.enabled())
        self.assertEqual(str(app._wizard_auto_mask.winfo_manager()), "")
        manual_btn = app.btn_wizard_workdir
        original_takefocus = str(manual_btn.cget("takefocus"))

        app.auto_mode_enabled = True
        app._auto_mode_paint_toggle()
        self.assertTrue(app.auto_mode_switch.enabled())
        self.assertTrue(bool(app.auto_mode_var.get()))
        self.assertEqual(str(app._wizard_auto_mask.winfo_manager()), "place")
        self.assertEqual(str(manual_btn.cget("takefocus")), "0")

        app.auto_mode_enabled = False
        app._auto_mode_paint_toggle()
        self.assertFalse(app.auto_mode_switch.enabled())
        self.assertFalse(bool(app.auto_mode_var.get()))
        self.assertEqual(str(app._wizard_auto_mask.winfo_manager()), "")
        self.assertEqual(str(manual_btn.cget("takefocus")), original_takefocus)

    def test_switch_click_toggles_mode(self):
        app = self.app
        app._auto_mode_switch = MagicMock()
        app.auto_mode_enabled = False
        app.auto_mode_switch._on_toggle()
        app._auto_mode_switch.assert_called_once_with(True)
        app.auto_mode_enabled = True
        app.auto_mode_switch._on_toggle()
        app._auto_mode_switch.assert_called_with(False)

    def test_resume_button_only_visible_when_blocked(self):
        app = self.app
        app.auto_mode_enabled = True
        app._auto_mode_controller = MagicMock()
        app._auto_mode_schedule_refresh = MagicMock()
        self.assertEqual(str(app.btn_auto_resume.winfo_manager()), "")

        app._auto_mode_update_status({
            "running": True,
            "latest": {"taskId": "t1", "status": "blocked",
                       "message": "待补充材料"},
            "submitUrl": "http://127.0.0.1:8770",
        })
        self.assertEqual(str(app.btn_auto_resume.winfo_manager()), "pack")
        self.assertIn("待人工", str(app.auto_mode_status_var.get()))

        app._auto_mode_update_status({
            "running": True,
            "latest": {"taskId": "t1", "status": "success", "message": "完成"},
            "submitUrl": "http://127.0.0.1:8770",
        })
        self.assertEqual(str(app.btn_auto_resume.winfo_manager()), "")
        self.assertIn("已完成", str(app.auto_mode_status_var.get()))

    def test_mask_progress_tracks_running_blocked_and_success(self):
        app = self.app
        app.auto_mode_enabled = True
        app._auto_mode_controller = MagicMock()
        app._auto_mode_schedule_refresh = MagicMock()

        app._auto_mode_update_status({
            "running": True,
            "platformSignalUrl": "http://127.0.0.1:8770/platform/signal",
            "submitUrl": "http://127.0.0.1:8770/simple/jobs?key=do-not-show",
            "latest": {
                "taskId": "T-1", "projectName": "某风电场",
                "status": "running", "stage": "running_chain",
                "message": "全链第 7/14 步：地形",
                "progress": {"current": 7, "total": 14},
                "updatedAt": "2026-12-14T10:00:00+00:00",
            },
        })
        self.assertIn("全链计算", str(app._auto_mask_title_var.get()))
        self.assertEqual(str(app._auto_mask_badge.cget("text")), "运行中")
        self.assertIn("任务 T-1", str(app._auto_mask_meta_var.get()))
        self.assertIn("某风电场", str(app._auto_mask_meta_var.get()))
        self.assertNotIn("do-not-show", str(app._auto_mask_meta_var.get()))
        step_texts = [str(w.cget("text")) for w in app._auto_mask_steps]
        self.assertEqual(len(step_texts), 7)
        self.assertTrue(step_texts[0].startswith("✓"))
        self.assertIn("获取输入", step_texts[0])
        self.assertTrue(step_texts[3].startswith("●"))
        self.assertIn("全链计算", step_texts[3])
        self.assertEqual(str(app._auto_mask_resume_btn.winfo_manager()), "")
        self.assertEqual(str(app._auto_mask_alert_frame.winfo_manager()), "")
        self.assertEqual(app._auto_mode_progress_view["badgeTone"], "primary")
        self.assertEqual(str(app._auto_mask_progress._tone), "progress")
        self.assertIn("第 4/7 步", str(app._auto_mask_progress.display_text()))
        self.assertGreater(float(app._auto_mask_progress.cget("value")), 43.0)
        self.assertLess(float(app._auto_mask_progress.cget("value")), 86.0)

        app._auto_mode_update_status({
            "running": True,
            "submitUrl": "http://127.0.0.1:8770",
            "latest": {
                "taskId": "T-1", "status": "blocked",
                "stage": "validating", "message": "缺少材料",
                "detail": "缺少地形 tif", "errorCode": "missing_input",
            },
        })
        self.assertEqual(str(app._auto_mask_badge.cget("text")), "待人工")
        self.assertIn("等待人工", str(app._auto_mask_title_var.get()))
        self.assertEqual(str(app._auto_mask_resume_btn.winfo_manager()), "pack")
        self.assertEqual(str(app._auto_mask_alert_frame.winfo_manager()), "pack")
        self.assertIn("缺少地形 tif", str(app._auto_mask_alert_var.get()))
        blocked_texts = [str(w.cget("text")) for w in app._auto_mask_steps]
        self.assertTrue(blocked_texts[0].startswith("✓"))
        self.assertTrue(blocked_texts[1].startswith("!"))
        self.assertIn("整理校验", blocked_texts[1])
        self.assertLess(float(app._auto_mask_progress.cget("value")), 100.0)

        # 遮罩内的续跑按钮不能被按键焦点屏蔽逻辑误设为 takefocus=0
        self.assertEqual(str(app._auto_mask_resume_btn.cget("takefocus")), "1")
        manual_btn = app.btn_wizard_workdir
        original_takefocus = str(manual_btn.cget("takefocus"))
        app._wizard_set_mask_takefocus(True)
        self.assertEqual(str(manual_btn.cget("takefocus")), "0")
        self.assertEqual(str(app._auto_mask_resume_btn.cget("takefocus")), "1")
        app._wizard_set_mask_takefocus(False)
        self.assertEqual(str(manual_btn.cget("takefocus")), original_takefocus)

        app._auto_mode_update_status({
            "running": True,
            "submitUrl": "http://127.0.0.1:8770",
            "latest": {"taskId": "T-1", "status": "success",
                       "stage": "completed", "message": "完成"},
        })
        self.assertEqual(str(app._auto_mask_badge.cget("text")), "已完成")
        self.assertIn("任务已完成", str(app._auto_mask_title_var.get()))
        self.assertEqual(str(app._auto_mask_resume_btn.winfo_manager()), "")
        self.assertEqual(str(app._auto_mask_alert_frame.winfo_manager()), "")
        self.assertEqual(float(app._auto_mask_progress.cget("value")), 100.0)
        self.assertEqual(str(app._auto_mask_progress._tone), "success")
        success_texts = [str(w.cget("text")) for w in app._auto_mask_steps]
        self.assertTrue(all(text.startswith("✓") for text in success_texts))

    def test_mask_progress_shows_service_error_and_canceled(self):
        app = self.app
        app.auto_mode_enabled = True
        app._auto_mode_controller = MagicMock()
        app._auto_mode_schedule_refresh = MagicMock()
        app._auto_mode_update_status({
            "running": False,
            "lastError": "端口 8770 被占用",
        })
        self.assertEqual(str(app._auto_mask_badge.cget("text")), "服务异常")
        self.assertIn("服务异常", str(app._auto_mask_title_var.get()))
        self.assertEqual(str(app._auto_mask_alert_frame.winfo_manager()), "pack")
        self.assertIn("端口 8770 被占用", str(app._auto_mask_alert_var.get()))

        app._auto_mode_update_status({
            "running": True,
            "latest": {"taskId": "T-2", "status": "canceled",
                       "stage": "canceled"},
        })
        self.assertEqual(str(app._auto_mask_badge.cget("text")), "已取消")
        self.assertEqual(str(app._auto_mask_resume_btn.winfo_manager()), "")
        self.assertLessEqual(float(app._auto_mask_progress.cget("value")), 100.0)

    def test_open_settings_targets_connection_dialog_auto_tab(self):
        app = self.app
        app.open_mup_profile_dialog = MagicMock()
        app._auto_mode_open_settings(error="启动失败：缺配置")
        app.open_mup_profile_dialog.assert_called_once_with(
            tab="auto", auto_error="启动失败：缺配置")


class AutoModeProgressViewTests(unittest.TestCase):
    def test_idle_and_service_states(self):
        idle = wt_auto_mode.format_auto_mode_progress({
            "running": True, "latest": None,
            "platformSignalUrl": "http://127.0.0.1:8770/platform/signal",
        })
        self.assertEqual(idle["mode"], "idle")
        self.assertEqual(idle["percent"], 0)
        self.assertEqual([s["state"] for s in idle["steps"]],
                         ["pending"] * 7)
        self.assertIn("platform/signal", idle["meta"])
        self.assertIn("等待", idle["title"])
        self.assertEqual(wt_auto_mode.format_auto_mode_progress(None)["mode"],
                         "idle")
        self.assertEqual(wt_auto_mode.format_auto_mode_progress({})["mode"],
                         "idle")
        stopped = wt_auto_mode.format_auto_mode_progress({"running": False})
        self.assertEqual(stopped["mode"], "service_stopped")
        self.assertEqual(stopped["alert"], "")
        errored = wt_auto_mode.format_auto_mode_progress({
            "running": False, "lastError": "端口占用"})
        self.assertEqual(errored["mode"], "service_error")
        self.assertEqual(errored["badgeTone"], "danger")
        self.assertIn("端口占用", errored["alert"])

    def test_running_maps_to_seven_steps_and_chain_percent(self):
        fetch = wt_auto_mode.format_auto_mode_progress({
            "running": True,
            "latest": {"taskId": "T-1", "status": "running",
                       "stage": "fetching_input", "message": "下载平台文件"},
        })
        self.assertEqual(fetch["mode"], "running")
        self.assertEqual(fetch["stepIndex"], 0)
        self.assertEqual(fetch["steps"][0]["state"], "active")
        self.assertEqual(fetch["percent"], 10)
        self.assertIn("获取输入", fetch["progressText"])
        chain = wt_auto_mode.format_auto_mode_progress({
            "running": True,
            "latest": {
                "taskId": "T-1", "status": "running",
                "stage": "running_chain", "message": "全链第 7/14 步",
                "progress": {"current": 7, "total": 14},
            },
        })
        self.assertEqual(chain["stepIndex"], 3)
        self.assertEqual(chain["steps"][3]["state"], "active")
        self.assertEqual([s["state"] for s in chain["steps"][:3]],
                         ["done"] * 3)
        self.assertGreater(chain["percent"], 43)
        self.assertLess(chain["percent"], 86)
        self.assertIn("第 4/7 步", chain["progressText"])
        self.assertEqual(chain["progressTone"], "progress")

    def test_terminal_states_and_resume_flag(self):
        success = wt_auto_mode.format_auto_mode_progress({
            "running": True,
            "latest": {"taskId": "T-1", "status": "success",
                       "stage": "completed", "message": "完成"},
        })
        self.assertEqual(success["mode"], "success")
        self.assertEqual(success["percent"], 100)
        self.assertEqual([s["state"] for s in success["steps"]],
                         ["done"] * 7)
        self.assertFalse(success["showResume"])

        blocked = wt_auto_mode.format_auto_mode_progress({
            "running": True,
            "latest": {"taskId": "T-1", "status": "blocked",
                       "stage": "validating", "message": "缺材料",
                       "detail": "缺少地形", "errorCode": "missing_input"},
        })
        self.assertEqual(blocked["mode"], "blocked")
        self.assertTrue(blocked["showResume"])
        self.assertEqual(blocked["stepIndex"], 1)
        self.assertEqual(blocked["steps"][1]["state"], "blocked")
        self.assertLess(blocked["percent"], 100)
        self.assertIn("缺少地形", blocked["alert"])

        failed = wt_auto_mode.format_auto_mode_progress({
            "running": True,
            "latest": {"taskId": "T-1", "status": "failed",
                       "stage": "packaging", "message": "打包失败",
                       "detail": "缺文件"},
        })
        self.assertEqual(failed["mode"], "failed")
        self.assertEqual(failed["stepIndex"], 4)
        self.assertEqual(failed["steps"][4]["state"], "failed")
        self.assertLess(failed["percent"], 100)
        self.assertIn("缺文件", failed["alert"])
        self.assertFalse(failed["showResume"])

        canceled = wt_auto_mode.format_auto_mode_progress({
            "running": True,
            "latest": {"taskId": "T-1", "status": "canceled",
                       "stage": "canceled",
                       "progress": {"current": 3, "total": 10}},
        })
        self.assertEqual(canceled["mode"], "canceled")
        self.assertEqual(canceled["stepIndex"], 3)
        self.assertEqual(canceled["steps"][3]["state"], "canceled")
        self.assertLess(canceled["percent"], 100)

        pending = wt_auto_mode.format_auto_mode_progress({
            "running": True,
            "latest": {"taskId": "T-1", "status": "pending",
                       "stage": "accepted"},
        })
        self.assertEqual(pending["mode"], "pending")
        self.assertLessEqual(pending["percent"], 5)


class AutoModeProfileDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def test_profile_dialog_has_auto_mode_tab_and_builds_panel(self):
        fake_app = object.__new__(WT_Launcher.LauncherApp)
        fake_app.root = self.root
        fake_app.theme = wt_theme.get_palette()
        fake_app.auto_mode_enabled = False
        fake_app._save_launcher_state = MagicMock()
        fake_app._auto_mode_paint_toggle = MagicMock()
        fake_app._append_log = MagicMock()
        fake_app._simple_pick_directory = MagicMock(return_value="")
        ctrl = SimpleNamespace(
            config=wt_auto_mode.AutoModeConfig(), running=False)
        fake_app._auto_mode_controller = lambda: ctrl

        def _build_auto(page):
            from wt_auto_mode_panel import build_auto_mode_tab
            build_auto_mode_tab(fake_app, page, error="演示错误")

        with patch.object(profile_dialog.mp, "effective_profiles", return_value=[]), \
                patch.object(profile_dialog.mp, "active_profile", return_value={}), \
                patch.object(profile_dialog.mp, "known_mup_logins", return_value=[]):
            dialog = profile_dialog.open_dialog(
                self.root, theme=fake_app.theme,
                extra_tabs=[("🤖 自动模式", _build_auto)], initial_tab=1)
        self.assertIsNotNone(dialog)

        def _cleanup():
            try:
                dialog.grab_release()
            except Exception:  # noqa: BLE001
                pass
            try:
                getattr(dialog, "destroy")()
            except Exception:  # noqa: BLE001
                pass

        self.addCleanup(_cleanup)
        self.assertEqual(int(dialog.notebook.index("end")), 2)
        self.assertEqual(int(dialog.notebook.index(dialog.notebook.select())), 1)
        vars_ = getattr(fake_app, "_auto_mode_settings_vars", {})
        self.assertIn("workspace", vars_)
        self.assertIn("db", vars_)
        self.assertIn("vault", vars_)
        self.assertIn("host", vars_)
        self.assertIn("port", vars_)
        self.assertIn("simple_key", vars_)
        self.assertIn("platform_base_url", vars_)
        self.assertIn("platform_api_key", vars_)
        self.assertIn("notify_token", vars_)
        self.assertEqual(vars_["host"].get(), "0.0.0.0")


    def _open_dialog_with_ctrl(self, ctrl):
        fake_app = object.__new__(WT_Launcher.LauncherApp)
        fake_app.root = self.root
        fake_app.theme = wt_theme.get_palette()
        fake_app.auto_mode_enabled = False
        fake_app._save_launcher_state = MagicMock()
        fake_app._auto_mode_paint_toggle = MagicMock()
        fake_app._append_log = MagicMock()
        fake_app._simple_pick_directory = MagicMock(return_value="")
        fake_app._auto_mode_controller = lambda: ctrl

        def _build_auto(page):
            from wt_auto_mode_panel import build_auto_mode_tab
            build_auto_mode_tab(fake_app, page, error="演示错误")

        with patch.object(profile_dialog.mp, "effective_profiles", return_value=[]), \
                patch.object(profile_dialog.mp, "active_profile", return_value={}), \
                patch.object(profile_dialog.mp, "known_mup_logins", return_value=[]):
            dialog = profile_dialog.open_dialog(
                self.root, theme=fake_app.theme,
                extra_tabs=[("🤖 自动模式", _build_auto)], initial_tab=1)
        self.assertIsNotNone(dialog)

        def _cleanup():
            try:
                dialog.grab_release()
            except Exception:  # noqa: BLE001
                pass
            try:
                getattr(dialog, "destroy")()
            except Exception:  # noqa: BLE001
                pass

        self.addCleanup(_cleanup)
        return fake_app, dialog

    def test_cards_submodes_and_platform_prefetch_copy(self):
        ctrl = SimpleNamespace(
            config=wt_auto_mode.AutoModeConfig(), running=False)
        fake_app, _dialog = self._open_dialog_with_ctrl(ctrl)
        palette = fake_app.theme
        cards = fake_app._auto_mode_settings_cards
        self.assertEqual(cards["storage"].cget("bg").lower(),
                         palette["card_step1"].lower())
        self.assertEqual(cards["service"].cget("bg").lower(),
                         palette["card_step2"].lower())
        self.assertEqual(cards["policy"].cget("bg").lower(),
                         palette["card_step3"].lower())

        subcards = fake_app._auto_mode_settings_subcards
        self.assertEqual(set(subcards), {"http_url", "platform_openapi"})
        for subcard in subcards.values():
            self.assertEqual(subcard.cget("bg").lower(),
                             palette["card"].lower())

        def _has_ancestor(widget, ancestor):
            cur = widget
            while cur is not None:
                if cur is ancestor:
                    return True
                cur = getattr(cur, "master", None)
            return False

        rows = fake_app._auto_mode_settings_rows
        self.assertTrue(_has_ancestor(rows["simple_key"],
                                      subcards["http_url"]))
        self.assertFalse(_has_ancestor(rows["simple_key"],
                                       subcards["platform_openapi"]))
        for key in ("platform_base_url", "platform_api_key", "notify_token"):
            self.assertTrue(_has_ancestor(rows[key],
                                          subcards["platform_openapi"]))
        for key in ("host", "port", "public_base_url"):
            self.assertTrue(_has_ancestor(rows[key], cards["service"]))
            self.assertFalse(_has_ancestor(rows[key], subcards["http_url"]))
            self.assertFalse(_has_ancestor(rows[key],
                                           subcards["platform_openapi"]))

        cbs = fake_app._auto_mode_settings_checkbuttons
        corrected = cbs["platform_fetch_corrected"]
        matrix = cbs["platform_fetch_matrix"]
        corrected_text = str(corrected.cget("text"))
        matrix_text = str(matrix.cget("text"))
        self.assertTrue(corrected_text.startswith("前置获取"))
        self.assertIn("4.5", corrected_text)
        self.assertIn("订正", corrected_text)
        self.assertIn(".tim", corrected_text)
        self.assertTrue(matrix_text.startswith("前置获取"))
        self.assertIn("4.6", matrix_text)
        self.assertIn("湍流", matrix_text)
        self.assertIn("TI", matrix_text)
        self.assertTrue(_has_ancestor(corrected,
                                      subcards["platform_openapi"]))
        self.assertTrue(_has_ancestor(matrix, subcards["platform_openapi"]))
        self.assertFalse(_has_ancestor(corrected, cards["policy"]))

        policy_cbs = [cb for cb in cbs.values()
                      if _has_ancestor(cb, cards["policy"])]
        self.assertEqual(
            [str(cb.cget("text")) for cb in policy_cbs],
            ["允许写入主库", "先 dry-run 再正式写库",
             "跳过等待综合4 Mapping"])

        texts = []

        def _walk(widget):
            if isinstance(widget, (tk.Label, tk.Checkbutton)):
                try:
                    texts.append(str(widget.cget("text")))
                except Exception:  # noqa: BLE001
                    pass
            for child in widget.winfo_children():
                _walk(child)

        _walk(subcards["platform_openapi"])
        joined = "\n".join(texts)
        self.assertIn("获取输入", joined)
        self.assertIn("不是结果上传步骤", joined)
        self.assertIn("6 件交付物", joined)
        self.assertIn("101–106", joined)
        self.assertIn("综合1总表", joined)
        self.assertIn("综合1湍流强度矩阵", joined)

    def test_save_preserves_platform_prefetch_and_policy_flags(self):
        class _FakeCtrl:
            def __init__(self):
                self.config = wt_auto_mode.AutoModeConfig()
                self.running = False
                self.started = None

            def start(self, new_cfg):
                self.started = new_cfg
                self.running = True
                return {"submitUrl": "http://127.0.0.1:8770/simple/jobs?key=x"}

            def stop(self):
                self.running = False

        ctrl = _FakeCtrl()
        fake_app, dialog = self._open_dialog_with_ctrl(ctrl)
        vars_ = fake_app._auto_mode_settings_vars
        vars_["workspace"].set("auto_workspace")
        vars_["db"].set("MUPDB")
        vars_["vault"].set("vault_root")
        bool_vars = fake_app._auto_mode_settings_bool_vars
        bool_vars["platform_fetch_corrected"].set(False)
        bool_vars["platform_fetch_matrix"].set(True)
        bool_vars["dry_run_first"].set(False)

        def _find_save(widget):
            if isinstance(widget, tk.Button) and \
                    str(widget.cget("text")) == "保存并启动":
                return widget
            for child in widget.winfo_children():
                found = _find_save(child)
                if found is not None:
                    return found
            return None

        save_btn = _find_save(dialog)
        self.assertIsNotNone(save_btn)
        save_btn.invoke()
        self.assertIsNotNone(ctrl.started)
        self.assertFalse(ctrl.started.platform_fetch_corrected)
        self.assertTrue(ctrl.started.platform_fetch_matrix)
        self.assertFalse(ctrl.started.dry_run_first)
        self.assertEqual(ctrl.started.target_db, "MUPDB")
        self.assertTrue(str(ctrl.started.simple_key))


if __name__ == "__main__":
    unittest.main()
