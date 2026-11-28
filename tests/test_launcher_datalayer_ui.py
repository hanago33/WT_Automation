# -*- coding: utf-8 -*-
"""WT_Launcher 8 个板块「数据层接口」统一呈现与状态反馈单测。

覆盖需求：
  1. 8 个板块各恰有 1 个「数据层接口」容器（元素 2 个按钮、导出 1 个离线导出，其余各 1 个，共 9 个按钮）；
  2. 按钮文案与 tone 符合规范（主入口 primary，次要入口 secondary），且不再出现在 btn_row2 的旧位置；
  3. 状态徽标初始为「未运行」（muted 风格）；
  4. 触发动作（用 stub command 替换真实 handler）后状态徽标在执行过程中置为「执行中」，
     执行结束后依据结果正确置为「完成」或「失败」；
  5. 异步收尾逻辑（_datalayer_finish, _finish, _offline_export_finished）能够驱动徽标状态更新。
"""
import unittest
from unittest.mock import MagicMock, ANY

import tkinter as tk

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import wt_theme
import WT_Launcher


class _DummyImportResult:
    def __init__(self, ok=True, message="OK"):
        self.ok = ok
        self.message = message
        self.issues = []
        self.data = {}

    def exit_code(self):
        return 0 if self.ok else 1


class LauncherDataLayerUIHarness(unittest.TestCase):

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
        self.app._simple_select_work_dir = MagicMock()
        self.app._simple_edit_project_params = MagicMock()
        self.app._simple_clear_work_dir = MagicMock()
        self.app._simple_update_work_dir_label = MagicMock()
        self.app._open_flow_graph = MagicMock()
        self.app._submit_chain_to_remote_queue = MagicMock()
        self.app._simple_test_connection = MagicMock()
        self.app.open_task_queue = MagicMock()
        self.app._on_simple_remote_mode_changed = MagicMock()
        self.app._run_simple_mode = MagicMock()
        self.app._simple_stop_queue = MagicMock()
        self.app._submit_simple_to_remote_queue = MagicMock()
        self.app._chain_default_flow = lambda k: ""
        self.app._simple_import_flow = MagicMock()
        self.app._simple_import_excel = MagicMock()
        self.app._simple_export_flow = MagicMock()
        self.app._simple_edit_flow = MagicMock()
        self.app._simple_clear_flow = MagicMock()
        self.app._simple_run_one = MagicMock()
        self.app._simple_on_toggle = MagicMock()
        self.app._simple_offline_export = MagicMock()
        self.app._simple_weather_data_layer = MagicMock()
        self.app._simple_turbine_data_layer = MagicMock()
        self.app._simple_terrain_data_layer = MagicMock()
        self.app._simple_site_data_layer = MagicMock()
        self.app._simple_element_data_layer = MagicMock()
        self.app._simple_mapping_data_layer = MagicMock()
        self.app._simple_cfd_data_layer = MagicMock()
        self.app._simple_comprehensive_data_layer = MagicMock()
        self.app._datalayer_dlg = MagicMock()

        self.container = tk.Frame(self.root)
        self.container.pack()
        self.app._build_simple_panel(self.container)

    def tearDown(self):
        if hasattr(self, "container"):
            try:
                getattr(self.container, "destroy")()
            except Exception:
                pass

    def test_all_eight_sections_have_datalayer_container(self):
        """1. 8 个板块各恰有 1 个独立「数据层接口」容器，内含强调标签与作用域说明。"""
        self.assertEqual(len(self.app._simple_section_widgets), 8)
        for sec in WT_Launcher.LauncherApp.SIMPLE_SECTIONS:
            key = sec["key"]
            w = self.app._simple_section_widgets.get(key)
            self.assertIsNotNone(w, "板块 {} 缺少控件字典".format(key))

            dl_frame = w.get("datalayer_frame")
            self.assertIsInstance(dl_frame, self.tk.Frame, "板块 {} 缺少 datalayer_frame".format(key))

            # 校验包含「数据层接口」标题标签
            labels = [c for c in dl_frame.winfo_children() if isinstance(c, self.tk.Frame)]
            header_frame = labels[0] if labels else dl_frame
            header_texts = [
                child.cget("text")
                for child in header_frame.winfo_children()
                if isinstance(child, self.tk.Label)
            ]
            self.assertTrue(
                any("数据层写入" in t for t in header_texts),
                "板块 {} 的数据层区未找到「数据层写入」标签，实际内容: {}".format(key, header_texts),
            )
            # 校验包含作用域说明（例如包含 副本库 或 拒绝生产）
            self.assertTrue(
                any(("拒绝生产" in t or "副本库" in t) for t in header_texts),
                "板块 {} 的数据层区缺少作用域说明，实际内容: {}".format(key, header_texts),
            )

    def test_button_counts_and_texts_and_tones(self):
        """2. 按钮文案与 tone 符合规范（元素 2 个、导出 1 个离线导出，通用 1 个，共 9 个）。"""
        expected_spec = {
            "terrain": [("⚡ 数据层写入", "primary")],
            "project": [("⚡ 数据层写入", "primary")],
            "weather": [("⚡ 数据层写入", "primary")],
            "turbine": [("⚡ 数据层写入", "primary")],
            "element": [
                ("⚡ 元素数据层写入", "primary"),
                ("⚡ 绘图数据层写入", "secondary"),
            ],
            "cfd": [("⚡ 数据层写入", "primary")],
            "comprehensive": [("⚡ 数据层写入", "primary")],
            "export_result": [("⚡ 离线导出", "primary")],
        }

        pal = wt_theme.get_palette()
        total_buttons = 0
        for key, expected_buttons in expected_spec.items():
            w = self.app._simple_section_widgets[key]
            buttons = w.get("datalayer_buttons", [])
            self.assertEqual(
                len(buttons),
                len(expected_buttons),
                "板块 {} 按钮数量不符：期望 {}，实际 {}".format(
                    key, len(expected_buttons), len(buttons)
                ),
            )
            total_buttons += len(buttons)

            for idx, (exp_text, exp_tone) in enumerate(expected_buttons):
                btn = buttons[idx]
                btn_text = btn.cget("text")
                self.assertEqual(
                    btn_text,
                    exp_text,
                    "板块 {} 按钮 #{} 文案不符".format(key, idx),
                )
                # 不得出现旧式括号后缀
                self.assertNotIn("(元素)", btn_text)
                self.assertNotIn("(绘图)", btn_text)

                # 校验颜色属于该 tone 对应的调色板颜色
                exp_bg = pal[exp_tone]
                actual_bg = btn.cget("bg")
                self.assertEqual(
                    actual_bg.lower(),
                    exp_bg.lower(),
                    "板块 {} 按钮 #{} 期望 tone={}, 背景应为 {}, 实际为 {}".format(
                        key, idx, exp_tone, exp_bg, actual_bg
                    ),
                )

        self.assertEqual(total_buttons, 9, "8 个板块的数据层按钮总数应为 9 个")

    def test_datalayer_buttons_not_in_btn_row2(self):
        """3. 数据层按钮已从辅助按钮行（btn_row2）完全移出，btn_row2 仅保留流程/Excel/导出。"""
        for sec in WT_Launcher.LauncherApp.SIMPLE_SECTIONS:
            key = sec["key"]
            card = self.app._simple_section_widgets[key]["frame"]

            # card 的子控件中，找含有「导入流程」的那个 Frame，即 btn_row2
            btn_row2_frame = None
            for child in card.winfo_children():
                if isinstance(child, self.tk.Frame):
                    child_texts = [
                        c.cget("text") for c in child.winfo_children() if isinstance(c, (self.tk.Button, self.tk.Label))
                    ]
                    if "导入流程" in child_texts:
                        btn_row2_frame = child
                        break

            self.assertIsNotNone(btn_row2_frame, "未找到板块 {} 的辅助配置行 (btn_row2)".format(key))
            texts = [
                c.cget("text")
                for c in btn_row2_frame.winfo_children()
                if isinstance(c, (self.tk.Button, self.tk.Label))
            ]
            self.assertEqual(
                texts,
                ["导入流程", "导入Excel", "导出"],
                "板块 {} 的 btn_row2 包含多余按钮: {}".format(key, texts),
            )
            # 确认不含任何数据层按钮文案
            for forbidden in ("数据层录入", "数据层", "离线导出"):
                self.assertFalse(
                    any(forbidden in t for t in texts),
                    "板块 {} 的 btn_row2 中依然残留了「{}」".format(key, forbidden),
                )

    def test_datalayer_badge_initial_state(self):
        """4. 状态徽标初始为「未运行」，样式为 muted。"""
        pal = wt_theme.get_palette()
        for sec in WT_Launcher.LauncherApp.SIMPLE_SECTIONS:
            key = sec["key"]
            badge = self.app._simple_section_widgets[key].get("datalayer_badge")
            self.assertIsNotNone(badge, "板块 {} 缺少 datalayer_badge".format(key))
            self.assertEqual(badge.cget("text"), "未运行")
            # 初始 tone 应为 muted (对应 pal["toolbar"])
            self.assertEqual(badge.cget("bg").lower(), pal["toolbar"].lower())

    def test_state_transition_with_stub_handler_success(self):
        """5. 用 stub handler 触发一次，状态徽标在执行中置为「执行中」，成功后变为「完成」。"""
        record = []

        def stub_success():
            badge = self.app._simple_section_widgets["weather"]["datalayer_badge"]
            record.append(badge.cget("text"))
            return _DummyImportResult(ok=True)

        self.app._simple_weather_data_layer = stub_success
        btn = self.app._simple_section_widgets["weather"]["datalayer_buttons"][0]
        badge = self.app._simple_section_widgets["weather"]["datalayer_badge"]

        self.assertEqual(badge.cget("text"), "未运行")
        btn.invoke()

        self.assertEqual(record, ["执行中"], "执行阶段未捕获到「执行中」状态")
        self.assertEqual(badge.cget("text"), "完成", "成功结束后状态应为「完成」")

    def test_state_transition_with_stub_handler_failure(self):
        """6. 用 stub handler 触发一次，返回失败结果后状态变为「失败」。"""
        def stub_fail():
            return _DummyImportResult(ok=False)

        self.app._simple_turbine_data_layer = stub_fail
        btn = self.app._simple_section_widgets["turbine"]["datalayer_buttons"][0]
        badge = self.app._simple_section_widgets["turbine"]["datalayer_badge"]

        btn.invoke()
        self.assertEqual(badge.cget("text"), "失败", "失败结束后状态应为「失败」")

    def test_state_transition_with_exception_raised(self):
        """7. 用抛出异常的 stub handler 触发，捕获异常后徽标置为「失败」。"""
        def stub_crash():
            raise RuntimeError("simulation crash")

        self.app._simple_cfd_data_layer = stub_crash
        btn = self.app._simple_section_widgets["cfd"]["datalayer_buttons"][0]
        badge = self.app._simple_section_widgets["cfd"]["datalayer_badge"]

        btn.invoke()
        self.assertEqual(badge.cget("text"), "失败")

    def test_element_two_buttons_both_update_badge(self):
        """8. element 板块有两个按钮（元素与绘图），均能独立触发并更新徽标。"""
        # 测试按钮 1：元素数据层
        self.app._simple_element_data_layer = lambda: _DummyImportResult(ok=True)
        btn1 = self.app._simple_section_widgets["element"]["datalayer_buttons"][0]
        badge = self.app._simple_section_widgets["element"]["datalayer_badge"]

        btn1.invoke()
        self.assertEqual(badge.cget("text"), "完成")

        # 重置回未运行后测试按钮 2：绘图数据层
        badge.set_badge("未运行", "muted")
        self.assertEqual(badge.cget("text"), "未运行")

        self.app._simple_mapping_data_layer = lambda: _DummyImportResult(ok=False)
        btn2 = self.app._simple_section_widgets["element"]["datalayer_buttons"][1]
        btn2.invoke()
        self.assertEqual(badge.cget("text"), "失败")

    def test_datalayer_finish_drives_badge_status(self):
        """9. 异步收尾方法 _datalayer_finish 能根据结果将对应板块置为「完成」或「失败」。"""
        # 针对 project 板块 (_site_import_running)
        ok_res = _DummyImportResult(ok=True)
        self.app._datalayer_finish("_site_import_running", "站点数据层录入", ok_res, "")
        proj_badge = self.app._simple_section_widgets["project"]["datalayer_badge"]
        self.assertEqual(proj_badge.cget("text"), "完成")

        fail_res = _DummyImportResult(ok=False)
        self.app._datalayer_finish("_cfd_import_running", "CFD 数据层录入", fail_res, "")
        cfd_badge = self.app._simple_section_widgets["cfd"]["datalayer_badge"]
        self.assertEqual(cfd_badge.cget("text"), "失败")


class TestCopyDbDefaultAndProbe(unittest.TestCase):
    """副本库默认名与存在性探测（2026-11-15 用户实测暴露的产品缺陷）。

    背景：数据层入口原来各自写死默认名（MUPLocalDb_cfd_verify / _site_verify / ...），
    这些库**在本机一个都不存在**，用户点「开始」只拿到 `Cannot open database`，
    界面却从不说明「这个库要先建」。对从零建站的业务流程来说，
    让用户面对一个凭空出现的库名是错的：默认名必须可从生产库名推导，
    且不存在时要给出建库入口。
    """

    def test_default_name_derives_from_prod_db(self):
        app = WT_Launcher.LauncherApp
        prod = app._prod_db_name()
        self.assertTrue(prod, "生产库名不能为空")
        self.assertEqual(app._copy_db_default_name(), prod + "_verify")
        self.assertEqual(app._copy_db_default_name("cfd"), prod + "_cfd_verify")

    def test_default_name_passes_whitelist(self):
        """派生出的名字必须天然过白名单，否则用户默认值直接被自己的守卫拒绝。"""
        app = WT_Launcher.LauncherApp
        for purpose in ("", "cfd", "weather", "site", "element", "mapping",
                        "synth", "roughness", "project", "curtailment", "largepark"):
            name = app._copy_db_default_name(purpose)
            self.assertTrue(
                name.lower().endswith(app.COPY_DB_SUFFIXES),
                "{} 未通过白名单".format(name))

    def test_no_hardcoded_copy_db_defaults_remain(self):
        """源码里不应再有写死的 `MUPLocalDb_xxx_verify` 默认值。"""
        import pathlib
        import re
        source = pathlib.Path(WT_Launcher.__file__).read_text(encoding="utf-8")
        hits = re.findall(r'"MUPLocalDb_[a-zA-Z]+_verify"', source)
        self.assertEqual(
            hits, [],
            "仍有写死的副本库默认名，应改用 _copy_db_default_name()：{}".format(hits))

    def test_probe_returns_none_when_sql_unavailable(self):
        """连不上库时必须返回 None（未知），不能谎报 False（不存在）。"""
        from unittest.mock import patch
        app = WT_Launcher.LauncherApp
        with patch("mup_sql.run_sql", side_effect=RuntimeError("boom")):
            self.assertIsNone(app._copy_db_exists("MUPLocalDb_verify"))
        with patch("mup_sql.run_sql", return_value=(False, "", "login failed")):
            self.assertIsNone(app._copy_db_exists("MUPLocalDb_verify"))

    def test_probe_reads_truth_value(self):
        from unittest.mock import patch
        app = WT_Launcher.LauncherApp
        with patch("mup_sql.run_sql", return_value=(True, "1", "")):
            self.assertIs(app._copy_db_exists("x_verify"), True)
        with patch("mup_sql.run_sql", return_value=(True, "0", "")):
            self.assertIs(app._copy_db_exists("x_verify"), False)

    def test_prepare_skips_when_db_exists(self):
        """库已存在且含 MUP 身份行时不弹建库询问，直接放行。"""
        from unittest.mock import patch
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = None
        asked = []
        app._datalayer_dlg = lambda kind, *a, **k: asked.append(kind) or True
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=True), \
                patch.object(WT_Launcher.LauncherApp, "_copy_db_identity_count", return_value=1):
            self.assertTrue(app._copy_db_prepare("t", "x_verify"))
        self.assertEqual(asked, [], "库可用时不该弹任何对话框")

    def test_prepare_rejects_existing_empty_identity_db(self):
        """库存在但 MUPUserObject 为 0：空壳库跑不了全链，必须拒绝并说清换名。"""
        from unittest.mock import patch
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = None
        seen = []
        app._datalayer_dlg = lambda kind, label, message, **k: seen.append((kind, message)) or True
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=True), \
                patch.object(WT_Launcher.LauncherApp, "_copy_db_identity_count", return_value=0):
            self.assertFalse(app._copy_db_prepare("t", "MUPLocalDb_empty_verify"))
        self.assertEqual(seen[0][0], "showerror")
        self.assertIn("空结构副本库", seen[0][1])
        self.assertIn("MUPUserObject", seen[0][1])
        self.assertIn("换一个副本库名", seen[0][1])

    def test_prepare_rejects_unreadable_identity(self):
        """读不到身份行（不是 0）不能猜成可用，也不能猜成空库。"""
        from unittest.mock import patch
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = None
        seen = []
        app._datalayer_dlg = lambda kind, label, message, **k: seen.append((kind, message)) or True
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=True), \
                patch.object(WT_Launcher.LauncherApp, "_copy_db_identity_count", return_value=None):
            self.assertFalse(app._copy_db_prepare("t", "x_verify"))
        self.assertEqual(seen[0][0], "showerror")
        self.assertIn("读不到 MUP 身份行", seen[0][1])

    def test_prepare_declines_when_user_cancels(self):
        """取消建库（askyesnocancel 返回 None）→ 不建库、返回 False。

        注意「否」不再是取消：三段式对话框里「否」= 建空库（见
        TestCopyDbModeChoice）。取消是 Cancel。
        """
        from unittest.mock import patch
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = None
        app._datalayer_dlg = lambda kind, *a, **k: None   # 用户按 Cancel
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=False):
            self.assertFalse(app._copy_db_prepare("t", "x_verify"))

    def test_prepare_errors_when_probe_unknown(self):
        from unittest.mock import patch
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = None
        kinds = []
        app._datalayer_dlg = lambda kind, *a, **k: kinds.append(kind) or True
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=None):
            self.assertFalse(app._copy_db_prepare("t", "x_verify"))
        self.assertEqual(kinds, ["showerror"], "探测不了要说清是连不上库，不能猜")


class TestCopyDbModeChoice(unittest.TestCase):
    """建库方式选择（2026-11-23 改版）。

    实测事实：空库（100 表 0 行）跑全链时每一步都报
    「无法确定 OwnerId: no MUPUserObject in Identities」。
    改版后 GUI 只提供「带现有数据（推荐）」；「只要空结构」只告警并留在对话框，
    不再创建任何东西。
    """

    def test_headless_default_is_data(self):
        """无 Tk 环境（测试/纯逻辑）默认走含数据，绝不默认空库。"""
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = None
        app._datalayer_dlg = lambda *a, **k: True
        self.assertEqual(app._copy_db_ask_mode("t", "x_verify"), "data")

    def test_mode_text_names_both_dbs_and_both_choices(self):
        text = WT_Launcher.LauncherApp._copy_db_mode_text("x_verify")
        self.assertIn("x_verify", text)
        self.assertIn(WT_Launcher.LauncherApp._prod_db_name(), text)
        self.assertIn("带现有数据", text)
        self.assertIn("只要空结构", text)
        self.assertIn("跑不了全链", text)
        self.assertIn("严格只读", text)

    def test_schema_warning_explains_real_root_cause(self):
        text = WT_Launcher.LauncherApp._copy_db_schema_warning_text("x_verify")
        self.assertIn("MUPUserObject", text, "必须写明缺身份行这个真实根因")
        self.assertIn("无法确定 OwnerId", text)
        self.assertIn("不会创建", text, "必须明确本次不会创建空库")

    def test_schema_choice_warns_and_does_not_create(self):
        """即使调用方传回 schema，prepare 也只告警，不调用建库。"""
        from unittest.mock import patch
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = None
        app._copy_db_ask_mode = lambda label, db: "schema"
        app._copy_db_create = MagicMock(return_value=True)
        app._datalayer_dlg = MagicMock()
        with patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=False), \
                patch.object(WT_Launcher.messagebox, "showwarning") as warning:
            self.assertFalse(app._copy_db_prepare("t", "x_verify"))
        warning.assert_called_once()
        app._copy_db_create.assert_not_called()


class TestCopyDbCreateDispatch(unittest.TestCase):
    """_copy_db_create 按 mode 分派，且默认 mode 必须是 data。"""

    def test_default_mode_is_data(self):
        import inspect
        sig = inspect.signature(WT_Launcher.LauncherApp._copy_db_create)
        self.assertEqual(sig.parameters["mode"].default, "data")

    def test_schema_mode_dispatches_to_schema_only(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        called = []
        app._copy_db_create_schema_only = lambda label, db: called.append(db) or True
        self.assertTrue(app._copy_db_create("t", "x_verify", "schema"))
        self.assertEqual(called, ["x_verify"])

    def test_data_mode_does_not_touch_schema_only(self):
        from unittest.mock import patch
        app = object.__new__(WT_Launcher.LauncherApp)
        called = []
        app._copy_db_create_schema_only = lambda label, db: called.append(db) or True
        app._datalayer_dlg = lambda *a, **k: None
        with patch("tools.verify_form_fill_datalayer.build_copy_db",
                   return_value=(True, "ok")) as bc:
            self.assertTrue(app._copy_db_create("t", "x_verify", "data"))
        self.assertEqual(called, [], "data 模式不该走清空逻辑")
        self.assertTrue(bc.called)


if __name__ == "__main__":
    unittest.main()


class TestCopyDbPickerModal(unittest.TestCase):
    """副本库选择模态（2026-11-28 替换 simpledialog.askstring）的分支语义。

    四个分支（语义与旧版逐条对齐，见 _datalayer_ask_copy_db docstring）：
      · SQL 枚举失败/空候选 → 手输降级（不 fail-closed）；
      · 取消 → ""（且不碰 _copy_db_prepare）；
      · 白名单拒绝 → ""（弹错，且不碰 _copy_db_prepare）；
      · 建库失败（prepare=False）→ ""；成功 → 库名。
    候选过滤只收 *_verify/_test/_sandbox；主库与其它用户库不进值集。
    """
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = self.root
        self.app.theme = wt_theme.get_palette()
        self.app._datalayer_dlg = MagicMock()

    def tearDown(self):
        self.app = None

    # ---- 纯过滤 ----
    def test_candidates_filter_only_copy_suffixes(self):
        rows = [
            {"name": "MUPLocalDb", "kind": "prod"},
            {"name": "MUPLocalDb_demo_verify", "kind": "copy"},
            {"name": "DemoUserDb", "kind": "user"},
            {"name": "MUPLocalDb_x_test", "kind": "copy"},
            {"name": "MUPLocalDb_y_sandbox", "kind": "copy"},
        ]
        picked = WT_Launcher.LauncherApp._datalayer_copy_db_candidates(rows)
        self.assertEqual(
            picked,
            ["MUPLocalDb_demo_verify", "MUPLocalDb_x_test", "MUPLocalDb_y_sandbox"])
        self.assertNotIn("MUPLocalDb", picked)

    def test_candidates_empty_rows(self):
        self.assertEqual(
            WT_Launcher.LauncherApp._datalayer_copy_db_candidates(None), [])
        self.assertEqual(
            WT_Launcher.LauncherApp._datalayer_copy_db_candidates([]), [])

    # ---- wrapper 语义 ----
    def test_ask_copy_db_cancel_returns_empty_without_prepare(self):
        app = self.app
        app._datalayer_copy_db_dialog = MagicMock(return_value="")
        app._copy_db_prepare = MagicMock()
        self.assertEqual(app._datalayer_ask_copy_db("数据层录入", "MUPLocalDb_x_verify"), "")
        app._copy_db_prepare.assert_not_called()

    def test_ask_copy_db_rejects_prod_name_without_prepare(self):
        app = self.app
        app._datalayer_copy_db_dialog = MagicMock(return_value="MUPLocalDb")
        app._copy_db_prepare = MagicMock()
        self.assertEqual(app._datalayer_ask_copy_db("数据层录入", ""), "")
        app._datalayer_dlg.assert_any_call(
            "showerror", "数据层录入",
            ANY)
        app._copy_db_prepare.assert_not_called()

    def test_ask_copy_db_success_passes_prepare_and_returns_name(self):
        app = self.app
        app._datalayer_copy_db_dialog = MagicMock(return_value=" MUPLocalDb_demo_verify ")
        app._copy_db_prepare = MagicMock(return_value=True)
        self.assertEqual(
            app._datalayer_ask_copy_db("数据层录入", "MUPLocalDb_demo_verify"),
            "MUPLocalDb_demo_verify")
        app._copy_db_prepare.assert_called_once_with("数据层录入", "MUPLocalDb_demo_verify")

    def test_ask_copy_db_prepare_failure_returns_empty(self):
        app = self.app
        app._datalayer_copy_db_dialog = MagicMock(return_value="MUPLocalDb_demo_verify")
        app._copy_db_prepare = MagicMock(return_value=False)
        self.assertEqual(app._datalayer_ask_copy_db("数据层录入", ""), "")

    # ---- 模态行为（直接驱动 _apply/_finish，不走 wait_window） ----
    def _build(self, provider=None, initial=""):
        dialog, state = self.app._datalayer_build_copy_db_dialog(
            "数据层录入", initial, rows_provider=provider)
        self.addCleanup(self._safe_destroy, dialog, state)
        return dialog, state

    @staticmethod
    def _safe_destroy(dialog, state):
        state["alive"] = False
        try:
            dialog.destroy()
        except Exception:
            pass

    def test_apply_candidates_selects_initial_and_disables_entry(self):
        dialog, state = self._build(initial="MUPLocalDb_x_test")
        rows = [
            {"name": "MUPLocalDb"},
            {"name": "MUPLocalDb_demo_verify"},
            {"name": "MUPLocalDb_x_test"},
        ]
        self.app._apply_copy_db_candidates(state, state["generation"], rows)
        values = list(state["combo"]["values"])
        self.assertEqual(
            values, ["MUPLocalDb_demo_verify", "MUPLocalDb_x_test"])
        self.assertNotIn("MUPLocalDb", values)
        self.assertEqual(state["combo"].get(), "MUPLocalDb_x_test")
        self.assertEqual(str(state["entry"].cget("state")), "disabled")

    def test_apply_empty_candidates_falls_back_to_manual_entry(self):
        dialog, state = self._build(initial="MUPLocalDb_new_verify")
        self.app._apply_copy_db_candidates(state, state["generation"], [])
        self.assertEqual(list(state["combo"]["values"]), [])
        self.assertEqual(state["combo"].get(), "")
        self.assertEqual(str(state["entry"].cget("state")), "normal")
        self.assertEqual(state["entry"].get(), "MUPLocalDb_new_verify")
        self.assertIn("手输", str(state["hint"].cget("text")))

    def test_apply_stale_generation_is_dropped(self):
        dialog, state = self._build()
        combo_values_before = list(state["combo"]["values"])
        self.app._apply_copy_db_candidates(state, state["generation"] + 5,
                                           [{"name": "MUPLocalDb_demo_verify"}])
        self.assertEqual(list(state["combo"]["values"]), combo_values_before)
        self.assertEqual(state["candidates"], [])

    def test_finish_prefers_enabled_entry_then_combo(self):
        dialog, state = self._build()
        state["combo"].set("MUPLocalDb_demo_verify")
        state["entry"].config(state=tk.DISABLED)
        self.assertTrue(self.app._finish_copy_db_dialog(state, "数据层录入"))
        self.assertEqual(state["result"], "MUPLocalDb_demo_verify")

        state2_combo, state2 = self._build()
        state2["entry"].config(state=tk.NORMAL)
        state2["entry"].delete(0, tk.END)
        state2["entry"].insert(0, "MUPLocalDb_manual_sandbox")
        self.assertTrue(self.app._finish_copy_db_dialog(state2, "数据层录入"))
        self.assertEqual(state2["result"], "MUPLocalDb_manual_sandbox")

    def test_finish_empty_value_prompts_and_keeps_dialog(self):
        dialog, state = self._build()
        state["combo"].set("")
        state["entry"].delete(0, tk.END)
        self.assertFalse(self.app._finish_copy_db_dialog(state, "数据层录入"))
        self.assertEqual(state["result"], "")
        self.app._datalayer_dlg.assert_any_call(
            "showinfo", "数据层录入", ANY)


if __name__ == "__main__":
    unittest.main()
