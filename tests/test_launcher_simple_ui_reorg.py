# -*- coding: utf-8 -*-
"""分步执行页按钮归纳与新增数据层入口（2026-11-28 实施轮 P1-6/P1-8/P1-9）。

覆盖：
  1. 工具栏「⚙ 更多 ▾」菜单：菜单项逐一映射到原 handler；常驻控件清单
     （本机/远程、连接标签、更多按钮），被收走的旧按钮属性不再存在；
  2. 每卡「流程 ▾」菜单覆盖全部 8 卡且映射齐全（工具栏级，卡片级断言在
     test_launcher_datalayer_ui.LauncherDataLayerUIHarness）；
  3. 元素配置数据层入口（链上 config 步）：GUI 调用与 mup_excel_build
     config sheet 的 argv 形状逐旗对应；取消/空清单不调写者；不传 allow_prod；
  4. CFD 稳定度下拉：标签↔数值映射、数值兼容、留空=表单默认、取消中断。
"""
import shutil
import tempfile
from pathlib import Path
import unittest
from unittest.mock import MagicMock, ANY, patch

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import tkinter as tk

import wt_theme
import WT_Launcher


class TestSimplePanelMenuConsolidation(unittest.TestCase):
    """工具栏/卡片按钮归纳：安全/状态相关常驻，低频/管理面收进「更多」。"""

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        tk = self.tk
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = self.root
        self.app.theme = wt_theme.get_palette()
        self.app.simple_mode_enabled = {}
        self.app.simple_mode_flows = {}
        self.app.chain_manifest = {}
        self.app.simple_remote_var = tk.BooleanVar(value=False)
        self.app.simple_workdir_label = None
        self.app.project_params = {}
        self.app.project_work_dir = ""
        self.app._append_log = MagicMock()
        self.app._simple_set_status = MagicMock()
        self.app._simple_save_state = MagicMock()
        self.app._simple_update_work_dir_label = MagicMock()
        self.app._on_simple_remote_mode_changed = MagicMock()
        self.app._run_simple_mode = MagicMock()
        self.app._simple_stop_queue = MagicMock()
        self.app._chain_default_flow = lambda k: ""
        self.app._simple_toggle_all = MagicMock()
        self.app._simple_excel_chain = MagicMock()
        self.app._submit_chain_to_remote_queue = MagicMock()
        self.app.open_task_queue = MagicMock()
        self.app.open_independent_tools = MagicMock()
        self.app.open_mup_profile_dialog = MagicMock()
        self.app._simple_test_connection = MagicMock()
        self.app._open_flow_graph = MagicMock()
        self.app._simple_select_work_dir = MagicMock()
        self.app._simple_edit_project_params = MagicMock()
        self.app._simple_clear_work_dir = MagicMock()
        self.app._simple_import_flow = MagicMock()
        self.app._simple_import_excel = MagicMock()
        self.app._simple_export_flow = MagicMock()
        self.app._simple_edit_flow = MagicMock()
        self.app._simple_clear_flow = MagicMock()
        self.app._simple_run_one = MagicMock()
        self.app._simple_on_toggle = MagicMock()
        self.app._simple_offline_export = MagicMock()
        for name in ("weather", "turbine", "terrain", "site", "element",
                     "mapping", "config", "cfd", "comprehensive"):
            setattr(self.app, "_simple_{}_data_layer".format(name), MagicMock())
        self.app._datalayer_dlg = MagicMock()
        self.app._toggle_datalayer_section = MagicMock()
        self.app._wrap_datalayer_button = MagicMock()
        self.app._build_datalayer_extra_controls = lambda key, card, actions: None
        self.app._simple_update_path_label = MagicMock()
        self.app._simple_refresh_summary = MagicMock()
        self.app._simple_update_badge = MagicMock()
        self.app._simple_update_profile_label = MagicMock()
        self.app._poll_compute_progress = MagicMock()
        self.container = tk.Frame(self.root)
        self.container.pack()
        self.app._build_simple_panel(self.container)

    def tearDown(self):
        try:
            # 只销毁本用例的 Frame（不是共享根窗口）；见 test_log_lifecycle 的守卫。
            closer = getattr(self.container, "destroy", None)
            if callable(closer):
                closer()
        except Exception:
            pass

    def test_more_menu_maps_to_original_handlers(self):
        specs = self.app._simple_more_menu_specs
        handlers = [item[1] for item in specs if item is not None]
        self.assertEqual(
            handlers,
            [self.app._simple_excel_chain,
             self.app._submit_chain_to_remote_queue,
             self.app.open_task_queue,
             self.app.open_independent_tools,
             self.app.open_mup_profile_dialog,
             self.app._simple_test_connection,
             self.app._open_flow_graph],
            msg="更多菜单项必须逐一映射到原 handler")
        # 三个分隔线把菜单分成 链路 / 队列与工具 / 连接与流程图 三组
        self.assertEqual(sum(1 for item in specs if item is None), 3,
                         msg="分隔线数量不符")
        menu = self.app._simple_more_menu
        self.assertEqual(menu.index("end") + 1, len(specs),
                         msg="菜单控件条目数应与 specs 一致（分隔线也算）")

    def test_toolbar_resident_controls_survive_consolidation(self):
        # 常驻：模式按钮、连接标签、更多菜单按钮；被收走的旧按钮属性不再存在
        for name in ("btn_simple_remote", "mup_profile_label", "btn_simple_more"):
            self.assertTrue(hasattr(self.app, name), msg=name)
        for gone in ("btn_simple_flow_graph", "btn_simple_submit_chain",
                     "btn_simple_test_conn", "btn_task_monitor",
                     "btn_independent_tools", "btn_mup_profile",
                     "btn_simple_excel_chain",
                     "btn_simple_submit_remote"):
            self.assertFalse(hasattr(self.app, gone), msg=gone)

    def test_flow_menu_specs_cover_all_cards(self):
        keys = {sec["key"] for sec in WT_Launcher.LauncherApp.SIMPLE_SECTIONS}
        self.assertEqual(set(self.app._simple_flow_menu_specs), keys)
        for key, specs in self.app._simple_flow_menu_specs.items():
            texts = [item[0] for item in specs if item is not None]
            self.assertEqual(
                texts, ["✎ 编辑流程", "导入流程", "导入Excel", "导出", "清空"], msg=key)


class TestConfigDataLayerEntry(unittest.TestCase):
    """元素配置数据层入口（链上 config 步）的编排语义与 argv 金样。

    GUI 只做选择器；写者 fail-closed（create_config 内 is_prod_db/apply_ok）不动，
    GUI 不传 allow_prod。argv 对应（mup_excel_build config sheet 分支）：
      --site / --case / --config-name / --element×N / --replace（或默认 fail）。
    """

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.work_dir = tempfile.mkdtemp(prefix="wt_config_entry_")
        self.create_config = MagicMock(
            return_value=MagicMock(ok=True, message="OK", issues=[], data={}))
        pc = patch("mup_element_import.create_config", self.create_config)
        pc.start()
        self.addCleanup(pc.stop)
        self.points = []
        pp = patch("wt_spatial_domain_calc.parse_points_from_input_dir",
                   return_value=self.points)
        pp.start()
        self.addCleanup(pp.stop)

    def tearDown(self):
        shutil.rmtree(self.work_dir, ignore_errors=True)

    def _app(self, ask_routes, dlg_answer=True):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = MagicMock()
        app.root.after = lambda delay, fn, *a: fn(*a)
        app._append_log = MagicMock()
        app._datalayer_dlg = MagicMock(return_value=dlg_answer)
        app._datalayer_busy = MagicMock(return_value=False)
        app._datalayer_work_dir = MagicMock(return_value=self.work_dir)
        app._datalayer_ask_copy_db = MagicMock(return_value="MUPLocalDb_cfg_verify")
        app._datalayer_ask_site = MagicMock(return_value="DEMO")
        app._datalayer_stamp = MagicMock(return_value="20261128_000000")
        app._datalayer_start = MagicMock()
        app.project_work_dir = self.work_dir
        app.project_params = {}
        routes = list(ask_routes)

        def _askstring(_title, prompt, **_kw):
            for needle, value in routes:
                if needle in str(prompt):
                    return value
            return ""

        patcher = patch.object(WT_Launcher.simpledialog, "askstring",
                               side_effect=_askstring)
        patcher.start()
        self.addCleanup(patcher.stop)
        return app

    def test_call_matches_config_sheet_argv_shape(self):
        self.points.append(MagicMock(name="CFT_A"))
        self.points.append(MagicMock(name="JWD_B"))
        app = self._app([("计算案例名", "CASE_A"), ("新建配置名", "cfg_new"),
                         ("元素清单", "CFT_A,JWD_B,JWD_X")])
        app._simple_config_data_layer()
        # _datalayer_start 已被 mock：取出它捕获的 call(out_dir) 直接执行，
        # 才能断言真正传给写者 create_config 的形状。
        self.assertEqual(app._datalayer_start.call_count, 1)
        _lock, _label, _work, subdir, call = app._datalayer_start.call_args.args
        self.assertIn("config_import", str(subdir))
        self.assertTrue(callable(call))
        call(Path(self.work_dir) / "out")
        self.create_config.assert_called_once()
        pos, kwargs = self.create_config.call_args
        # create_config(db, config_name, element_keys, ...) 前三个是位置参数
        self.assertEqual(pos[0], "MUPLocalDb_cfg_verify")
        self.assertEqual(pos[1], "cfg_new")
        self.assertEqual(pos[2], ["CFT_A", "JWD_B", "JWD_X"])
        self.assertEqual(kwargs["site"], "DEMO")
        self.assertEqual(kwargs["case"], "CASE_A")
        self.assertTrue(kwargs["replace"], msg="确认框默认同意=覆盖重建")
        self.assertTrue(kwargs["apply"])
        # 2026-11-30：单步入口可写主库，但 allow_prod 只跟随目标库（副本库=False），
        # 不是用户可在 argv 层另开的逃生开关。
        self.assertFalse(kwargs["allow_prod"])

    def test_cancel_at_db_prompt_is_silent(self):
        app = self._app([])
        app._datalayer_ask_copy_db = MagicMock(return_value="")
        app._simple_config_data_layer()
        self.create_config.assert_not_called()

    def test_empty_element_list_refuses_to_call_writer(self):
        app = self._app([("计算案例名", "CASE_A"), ("新建配置名", "cfg_new"),
                         ("元素清单", "")])
        app._simple_config_data_layer()
        self.create_config.assert_not_called()

    def test_element_keys_fallback_routes(self):
        app = self._app([])
        # 解析到的元素作 initialvalue；取消 → (True, [])
        self.points.append(MagicMock(name="CFT_A"))
        self.points[0].name = "CFT_A"
        with patch.object(WT_Launcher.simpledialog, "askstring",
                          return_value=None):
            aborted, keys = app._datalayer_ask_element_keys("元素配置", ["CFT_A"])
        self.assertTrue(aborted)
        self.assertEqual(keys, [])
        # 手输解析 + 追加 → 去重合并
        with patch.object(WT_Launcher.simpledialog, "askstring",
                          return_value="CFT_A, JWD_B；E3"):
            aborted, keys = app._datalayer_ask_element_keys("元素配置", ["CFT_A"])
        self.assertFalse(aborted)
        self.assertEqual(keys, ["CFT_A", "JWD_B", "E3"])

    def test_config_lock_wired_into_badge_and_finish(self):
        # 新锁必须进三处：点击后徽标不误判「未运行」、收尾更新元素卡状态、成功摘要说人话。
        import inspect
        for fn in (WT_Launcher.LauncherApp._wrap_datalayer_button,
                   WT_Launcher.LauncherApp._datalayer_finish,
                   WT_Launcher.LauncherApp._datalayer_plain_summary):
            self.assertIn("_config_import_running", inspect.getsource(fn), fn.__name__)


class TestStabilityChoice(unittest.TestCase):
    """CFD 稳定度下拉：标签↔数值映射、数值兼容、留空=表单默认、取消中断。"""

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = MagicMock()
        self.app._datalayer_dlg = MagicMock()

    def test_label_maps_back_to_value(self):
        f = WT_Launcher.LauncherApp._cfd_stability_value
        self.assertEqual(f("中性（2）"), 2)
        self.assertEqual(f("全部层（-1）"), -1)
        self.assertEqual(f("强稳定第 3 层（9）"), 9)
        self.assertEqual(f("稳定（6）"), 6)

    def test_numeric_passthrough_and_empty_default(self):
        f = WT_Launcher.LauncherApp._cfd_stability_value
        self.assertEqual(f("2"), 2)
        self.assertEqual(f(" -1 "), -1)
        self.assertIsNone(f(""))
        self.assertIsNone(f(None))
        self.assertIsNone(f("（留空 = 表单默认）"))

    def test_invalid_raises_valueerror(self):
        f = WT_Launcher.LauncherApp._cfd_stability_value
        with self.assertRaises(ValueError):
            f("abc")

    def test_ask_stability_fallback_routes(self):
        app = self.app
        with patch.object(WT_Launcher.simpledialog, "askstring", return_value=None):
            aborted, value = app._datalayer_ask_stability("CFD 数据层录入")
        self.assertTrue(aborted)
        self.assertIsNone(value)

        with patch.object(WT_Launcher.simpledialog, "askstring",
                          return_value="中性（2）"):
            aborted, value = app._datalayer_ask_stability("CFD 数据层录入")
        self.assertFalse(aborted)
        self.assertEqual(value, 2)

        with patch.object(WT_Launcher.simpledialog, "askstring", return_value="abc"):
            aborted, value = app._datalayer_ask_stability("CFD 数据层录入")
        self.assertTrue(aborted)  # 非法输入弹错后中断（与旧 askstring 语义一致）
        app._datalayer_dlg.assert_called_with("showerror", "CFD 数据层录入", ANY)

    def test_choices_table_has_eight_entries(self):
        # 与专家模式高级参数表单的 cfdStability 标签表同源（-1..9 共 8 项）
        self.assertEqual(len(WT_Launcher.LauncherApp.CFD_STABILITY_CHOICES), 8)


if __name__ == "__main__":
    unittest.main()
