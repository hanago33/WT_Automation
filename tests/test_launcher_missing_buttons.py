# -*- coding: utf-8 -*-
"""WT_Launcher 总控台补齐的四个数据层按钮（粗糙度/工程容器/限功率/大风场）+ 折叠交互单测。

覆盖总控台侧的编排责任，不重复写者自身的计划/校验单测：
  · 四个 *_data_layer 方法传给写者的 spec/payload 字段与默认值（builtin 索引文件、
    整数默认 10000/2/3、工程容器缺省经纬度与访问级别、大风场缺省几何参数）；
  · 副本库守卫：_datalayer_ask_copy_db 返回空（生产库被拒或取消）时直接 return、不调接口；
  · 限功率两段式：先 apply=False dry-run（只读建计划），摘要经用户确认后才 apply=True；
    dry-run 后取消只调一次、不写库；dry-run 失败不进 apply 段；
  · 限功率 JSON 文件读入先 json.loads 校验，解析失败在进接口前就弹回；
  · 大风场 spec.validate() 失败不调用 run；
  · 「更多」折叠：状态机纯逻辑（show/hide 注入）+ 真实 Tk 控件上的默认收起/展开/再收起
    （shared_tk_root，不起 mainloop；用 winfo_manager 断言「在不在布局里」）；
  · 主入口按钮金样不因折叠按钮与低频按钮而变化（EXTRA 入口不进 datalayer_buttons）。
"""
import contextlib
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import wt_theme
import WT_Launcher
import mup_largepark_import
import mup_project_import
import mup_roughness_import
import mup_turbine_import
import mup_weather_import as mw

# 四个新入口：方法名 ↔ 防重入锁。锁的口径与既有按钮一致（各方法独立持锁）。
NEW_METHODS = (
    ("_simple_roughness_data_layer", "_roughness_import_running"),
    ("_simple_project_container_data_layer", "_project_import_running"),
    ("_simple_curtailment_data_layer", "_curtailment_import_running"),
    ("_simple_largepark_data_layer", "_largepark_import_running"),
)


class _SyncThread:
    """替身线程：立刻同步执行，让两段式与收尾路径在单测里一次跑完。"""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target:
            self._target(*self._args, **self._kwargs)

    def join(self, timeout=None):
        pass


def _ok_result(message="写入并校验通过", data=None):
    return mw.ImportResult(True, mw.ImportCode.OK, message,
                           data=data if data is not None else {"out_dir": "T:/out"})


def _fail_result(message="计划失败", data=None):
    return mw.ImportResult(False, mw.ImportCode.PRECONDITION, message, data=data or {})


CURTAILMENT_PLAN_DATA = {
    "plan": {
        "rule_count": 2, "element_count": 3, "join_count": 6,
        "rules": [
            {"name": "ruleA", "bind_elements": "all"},
            {"name": "ruleB", "bind_elements": "WT6250"},
        ],
    },
}


class MissingButtonsHarness(unittest.TestCase):
    """对话框/文件选择/线程全替身化的方法级 harness（不起 Tk 主循环）。"""

    def setUp(self):
        self.work_dir = tempfile.mkdtemp(prefix="wt_missing_buttons_")
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = MagicMock()
        # root.after 同步执行回调：dry-run 收口与 _datalayer_finish 都被即时覆盖
        self.app.root.after = lambda delay, fn, *args: fn(*args)
        self.app._append_log = MagicMock()
        self.app.project_work_dir = self.work_dir
        self.app.project_params = {}
        self.recorder = {"showerror": [], "showinfo": [], "askyesno": []}
        # askstring 路由表：提示语子串 → 返回值；未命中返回 ""（= 用默认值/留空）
        self.ask_routes = [("目标数据库", "MUPLocalDb_missing_verify")]
        # askyesno 队列：空则默认 True；元素可以是按文案回答的可调用
        self.askyesno_results = []
        # askopenfilename 依次返回的路径；空队列返回 ""（= 用户取消）
        self.open_files = []
        self.pick_dir = ""
        self.patchers = [
            patch.object(WT_Launcher.simpledialog, "askstring", side_effect=self._askstring),
            patch.object(WT_Launcher.messagebox, "showerror", side_effect=self._showerror),
            patch.object(WT_Launcher.messagebox, "showinfo", side_effect=self._showinfo),
            patch.object(WT_Launcher.messagebox, "askyesno", side_effect=self._askyesno),
            patch.object(WT_Launcher.filedialog, "askopenfilename",
                         side_effect=lambda **kwargs: self._askopen()),
            # 2026-12-09：Vault 浏览改走自绘选择器（原生 askdirectory 在
            # DPI 兼容下会挂起），打桩入口随之改为 _simple_pick_directory。
            patch.object(WT_Launcher.LauncherApp, "_simple_pick_directory",
                         side_effect=lambda *args, **kwargs: self.pick_dir),
            patch.object(threading, "Thread", _SyncThread),
            # 副本库存在性探测会真连 LocalDB（子进程），本文件只测表单/守卫，
            # 直接声明「库已存在」放行；建库流程见 test_launcher_datalayer_ui.py。
            patch.object(WT_Launcher.LauncherApp, "_copy_db_exists", return_value=True),
            # 2026-11-23：prepare 现在还会查 MUPUserObject 身份行；本文件只测
            # 表单/守卫，声明身份行存在放行（空壳判定见 test_launcher_datalayer_ui）。
            patch.object(WT_Launcher.LauncherApp, "_copy_db_identity_count", return_value=1),
        ]
        for patcher in self.patchers:
            patcher.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(self.patchers)])

    def tearDown(self):
        shutil.rmtree(self.work_dir, ignore_errors=True)

    # ── 对话框替身 ────────────────────────────────────────────────────────
    def _askstring(self, title, prompt, initialvalue=None, parent=None, **kwargs):
        for needle, value in self.ask_routes:
            if needle in prompt:
                return value
        return ""

    def _askyesno(self, title, message, parent=None, **kwargs):
        self.recorder["askyesno"].append((title, message))
        if self.askyesno_results:
            answer = self.askyesno_results.pop(0)
        else:
            answer = True
        return answer(message) if callable(answer) else answer

    def _showerror(self, title, message, parent=None, **kwargs):
        self.recorder["showerror"].append((title, message))

    def _showinfo(self, title, message, parent=None, **kwargs):
        self.recorder["showinfo"].append((title, message))

    def _askopen(self):
        return self.open_files.pop(0) if self.open_files else ""

    # ── 断言辅助 ─────────────────────────────────────────────────────────
    def assert_error_mentions(self, needle):
        self.assertTrue(self.recorder["showerror"], "应有 showerror 弹窗")
        self.assertIn(needle, self.recorder["showerror"][0][1])

    def assert_not_run(self, mocks):
        self.assertFalse(any(m.called for m in mocks.values()),
                         "守卫拦截后不得调用任何写者接口")

    @contextlib.contextmanager
    def _patched_writers(self, side_effects=None):
        """替换四个写者入口；side_effects 按接口名注入（None = 用默认 MagicMock）。"""
        writers = {
            "roughness": (mup_roughness_import, "run"),
            "project": (mup_project_import, "run"),
            "curtailment": (mup_turbine_import, "run_curtailment"),
            "largepark": (mup_largepark_import, "run"),
        }
        side_effects = side_effects or {}
        with contextlib.ExitStack() as stack:
            mocks = {}
            for name, (module, attr) in writers.items():
                mock = stack.enter_context(patch.object(module, attr))
                if name in side_effects:
                    mock.side_effect = side_effects[name]
                mocks[name] = mock
            yield mocks

    def _write_json(self, obj_or_text):
        path = os.path.join(self.work_dir, "rules.json")
        text = obj_or_text if isinstance(obj_or_text, str) else json.dumps(obj_or_text)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path


# ── 共用红线：库守卫 / 工作目录 / 防重入（四方法逐一） ─────────────────────
class TestSharedGuards(MissingButtonsHarness):

    def test_production_db_requires_typed_confirmation(self):
        """主库名不再在选库阶段一票否决（2026-11-30 用户定调：分步执行要在主库
        就地修），但没通过逐字库名确认就不许进写者。只挑选完库即到确认门的两个
        入口（限功率/大风场要先给规则/多边形文件，本用例不铺这些输入）。"""
        prod = str(WT_Launcher.LauncherApp._prod_db_name() or "").strip() or "MUPLocalDb"
        routes = {
            "_simple_roughness_data_layer": [
                ("目标数据库", prod), ("索引文件来源", "builtin"),
                ("粗糙度源", "rough:WC10_2020"), ("索引文件名", "ESA2020.txt")],
            "_simple_project_container_data_layer": [("目标数据库", prod)],
        }
        for method, lock in (("_simple_roughness_data_layer", "_roughness_import_running"),
                             ("_simple_project_container_data_layer",
                              "_project_import_running")):
            with self.subTest(method=method):
                self.ask_routes = routes[method]
                with patch.object(WT_Launcher.LauncherApp, "_datalayer_prod_prepare",
                                  return_value=False) as gate, \
                        self._patched_writers() as mocks:
                    getattr(self.app, method)()
                self.assert_not_run(mocks)
                self.assertTrue(gate.called, "主库必须先过逐字确认门")
                self.assertFalse(getattr(self.app, lock, False), "拒绝后不应留锁")

    def test_cancel_at_db_prompt_is_silent(self):
        for method, lock in NEW_METHODS:
            with self.subTest(method=method):
                self.ask_routes = [("目标数据库", "")]
                with self._patched_writers() as mocks:
                    getattr(self.app, method)()
                self.assert_not_run(mocks)
                self.assertFalse(self.recorder["showerror"])
                self.assertFalse(getattr(self.app, lock, False))

    def test_missing_work_dir_prompts(self):
        for method, lock in NEW_METHODS:
            with self.subTest(method=method):
                self.app.project_work_dir = ""
                with self._patched_writers() as mocks:
                    getattr(self.app, method)()
                self.assert_not_run(mocks)
                self.assertTrue(self.recorder["showinfo"])
                self.assertIn("请先选择项目工作目录", self.recorder["showinfo"][0][1])
                self.assertFalse(getattr(self.app, lock, False))

    def test_reentrancy_lock_is_per_method(self):
        for method, lock in NEW_METHODS:
            with self.subTest(method=method):
                setattr(self.app, lock, True)
                with self._patched_writers() as mocks:
                    getattr(self.app, method)()
                self.assert_not_run(mocks)
                self.assertTrue(self.recorder["showinfo"])
                self.assertIn("上一次录入仍在进行", self.recorder["showinfo"][0][1])
                self.assertTrue(getattr(self.app, lock), "忙时不得改锁")


# ── 粗糙度数据层 ──────────────────────────────────────────────────────────
class TestRoughnessDataLayer(MissingButtonsHarness):

    def _builtin_routes(self, db="MUPLocalDb_missing_verify"):
        return [
            ("目标数据库", db),
            ("站点名", ""),            # 默认 = 工程目录基名
            ("工况名", ""),            # 默认单工况自动取
            ("索引文件来源", "builtin"),
            ("粗糙度源", "rough:WC10_2020"),
            ("索引文件名", ""),        # 默认 ESA2020.txt
            ("单位", ""),              # 默认 10000
            ("森林密度", ""),          # 默认 2
            ("数值信息", ""),          # 默认 3
        ]

    def test_builtin_defaults_reach_writer_with_copy_db(self):
        self.ask_routes = self._builtin_routes()
        # 第一问 = allow_info_mismatch（不勾），第二问 = 确认框（继续）
        self.askyesno_results = [False, True]
        with self._patched_writers() as mocks:
            self.app._simple_roughness_data_layer()
        self.assertFalse(self.recorder["showerror"])
        self.assertTrue(mocks["roughness"].called)
        args, kwargs = mocks["roughness"].call_args
        spec = args[0]
        self.assertIsInstance(spec, mup_roughness_import.RoughnessSpec)
        self.assertEqual(spec.site, os.path.basename(self.work_dir))
        self.assertEqual(spec.source, "rough:WC10_2020")
        self.assertIsNone(spec.case)
        self.assertEqual(spec.index_file, "ESA2020.txt")
        self.assertEqual(spec.unit, 10000)
        self.assertEqual(spec.density, 2)
        self.assertEqual(spec.info_type, 3)
        self.assertEqual(spec.file_order_index, 0)
        self.assertEqual(spec.use_rasterization, 0)
        self.assertFalse(spec.allow_info_mismatch)
        self.assertFalse(spec.replace)
        self.assertEqual(args[1], "MUPLocalDb_missing_verify")
        self.assertTrue(kwargs["apply"])
        self.assertIsNotNone(kwargs["out_dir"])

    def test_file_mode_uses_picked_basename(self):
        routes = self._builtin_routes()
        routes[routes.index(("索引文件来源", "builtin"))] = ("索引文件来源", "file")
        routes[routes.index(("粗糙度源", "rough:WC10_2020"))] = ("粗糙度源", "ESA10m_2020")
        self.ask_routes = routes
        self.open_files = [os.path.join("T:", "idx", "ESA2021.txt")]
        self.askyesno_results = [False, True]
        with self._patched_writers() as mocks:
            self.app._simple_roughness_data_layer()
        spec = mocks["roughness"].call_args[0][0]
        self.assertEqual(spec.index_file, "ESA2021.txt")
        self.assertEqual(spec.source, "ESA10m_2020")

    def test_unknown_source_mode_rejected(self):
        routes = self._builtin_routes()
        routes[routes.index(("索引文件来源", "builtin"))] = ("索引文件来源", "both")
        self.ask_routes = routes
        with self._patched_writers() as mocks:
            self.app._simple_roughness_data_layer()
        self.assert_not_run(mocks)
        self.assert_error_mentions("builtin")

    def test_bad_unit_aborts_before_validate(self):
        routes = self._builtin_routes()
        routes[routes.index(("单位", ""))] = ("单位", "10000.5")
        self.ask_routes = routes
        with self._patched_writers() as mocks:
            self.app._simple_roughness_data_layer()
        self.assert_not_run(mocks)
        self.assert_error_mentions("需要整数")

    def test_confirm_declined_writes_nothing(self):
        self.ask_routes = self._builtin_routes()
        self.askyesno_results = [False, False]   # 放行不勾 + 确认框拒绝
        with self._patched_writers() as mocks:
            self.app._simple_roughness_data_layer()
        self.assertFalse(mocks["roughness"].called)
        self.assertFalse(getattr(self.app, "_roughness_import_running", False))


# ── 工程容器数据层 ────────────────────────────────────────────────────────
class TestProjectContainerDataLayer(MissingButtonsHarness):

    def test_defaults_use_workdir_basename_and_zero_coords(self):
        with self._patched_writers() as mocks:
            self.app._simple_project_container_data_layer()
        self.assertFalse(self.recorder["showerror"])
        self.assertTrue(mocks["project"].called)
        args, kwargs = mocks["project"].call_args
        spec = args[0]
        self.assertIsInstance(spec, mup_project_import.ProjectSpec)
        self.assertEqual(spec.name, os.path.basename(self.work_dir))
        self.assertEqual(spec.access_level, 0)
        self.assertEqual(spec.latitude, 0.0)
        self.assertEqual(spec.longitude, 0.0)
        self.assertEqual(args[1], "MUPLocalDb_missing_verify")
        self.assertTrue(kwargs["apply"])

    def test_explicit_values_pass_through(self):
        self.ask_routes = [
            ("目标数据库", "MUPLocalDb_missing_verify"),
            ("工程名称", "工程A"),
            ("纬度", "45.5"),
            ("经度", "-120.25"),
            ("访问级别", "2"),
        ]
        with self._patched_writers() as mocks:
            self.app._simple_project_container_data_layer()
        spec = mocks["project"].call_args[0][0]
        self.assertEqual(spec.name, "工程A")
        self.assertEqual(spec.access_level, 2)
        self.assertEqual(spec.latitude, 45.5)
        self.assertEqual(spec.longitude, -120.25)

    def test_out_of_range_latitude_rejected_by_spec_validate(self):
        self.ask_routes = [
            ("目标数据库", "MUPLocalDb_missing_verify"),
            ("工程名称", "工程A"),
            ("纬度", "95"),
            ("经度", "0"),
            ("访问级别", "0"),
        ]
        with self._patched_writers() as mocks:
            self.app._simple_project_container_data_layer()
        self.assert_not_run(mocks)
        self.assert_error_mentions("输入不合法")


# ── 限功率数据层（两段式 dry-run → apply） ────────────────────────────────
class TestCurtailmentDataLayer(MissingButtonsHarness):

    PAYLOAD = {
        "analysis": "综合1",
        "bind_elements": "all",
        "rules": [
            {"name": "ruleA", "mode": "shutdown", "type": "wind",
             "condition": {"datasense": "wind_speed", "operator": "greater_than",
                           "value_min": 10.0}},
        ],
    }

    def _run_curtailment(self, side_effects):
        self.open_files = [self._write_json(self.PAYLOAD)]
        with self._patched_writers({"curtailment": side_effects}) as mocks:
            self.app._simple_curtailment_data_layer()
        return mocks

    def test_two_phase_dry_run_then_apply(self):
        mocks = self._run_curtailment([
            _ok_result("dry-run 完成（未写库）", data=dict(CURTAILMENT_PLAN_DATA)),
            _ok_result("写入并校验通过", data=dict(CURTAILMENT_PLAN_DATA)),
        ])
        calls = mocks["curtailment"].call_args_list
        self.assertEqual(len(calls), 2, "必须先 dry-run 再 apply 各一次")
        first_args, first_kwargs = calls[0]
        second_args, second_kwargs = calls[1]
        self.assertIs(first_kwargs["apply"], False)
        self.assertIs(second_kwargs["apply"], True)
        self.assertEqual(first_args[0], self.PAYLOAD)
        self.assertEqual(second_args[0], first_args[0], "apply 段必须用同一份 payload")
        self.assertEqual(first_args[1], "MUPLocalDb_missing_verify")
        self.assertEqual(second_args[1], first_args[1])
        self.assertFalse(getattr(self.app, "_curtailment_import_running", False))
        self.assertFalse(self.recorder["showerror"])

    def test_cancel_after_dry_run_keeps_db_clean(self):
        self.askyesno_results = [False]          # 摘要确认框选「否」
        mocks = self._run_curtailment([
            _ok_result("dry-run 完成（未写库）", data=dict(CURTAILMENT_PLAN_DATA)),
        ])
        self.assertEqual(mocks["curtailment"].call_count, 1)
        self.assertIs(mocks["curtailment"].call_args[1]["apply"], False)
        self.assertFalse(getattr(self.app, "_curtailment_import_running", False))
        logs = " ".join(str(call.args[0]) for call in self.app._append_log.call_args_list)
        self.assertIn("未写库", logs)

    def test_invalid_json_rejected_before_interface(self):
        self.open_files = [self._write_json("{not json")]
        with self._patched_writers() as mocks:
            self.app._simple_curtailment_data_layer()
        self.assert_not_run(mocks)
        self.assert_error_mentions("解析失败")

    def test_non_object_payload_rejected(self):
        self.open_files = [self._write_json("[1, 2, 3]")]
        with self._patched_writers() as mocks:
            self.app._simple_curtailment_data_layer()
        self.assert_not_run(mocks)
        self.assert_error_mentions("顶层必须是对象")

    def test_dry_run_failure_skips_apply(self):
        mocks = self._run_curtailment([_fail_result("综合不存在")])
        self.assertEqual(mocks["curtailment"].call_count, 1)
        self.assertFalse(self.recorder["askyesno"], "dry-run 失败不得再问是否写库")
        self.assertFalse(getattr(self.app, "_curtailment_import_running", False))
        self.assert_error_mentions("综合不存在")


# ── 大风场数据层 ──────────────────────────────────────────────────────────
class TestLargeParkDataLayer(MissingButtonsHarness):

    def _routes(self, **overrides):
        routes = [
            ("目标数据库", "MUPLocalDb_missing_verify"),
            ("目标综合", "综合1"),
            ("场区名称", ""),
            ("平均轮毂高度", ""),
            ("平均风轮直径", ""),
            ("中尺度粗糙度", ""),
            ("内边界层起始高度", ""),
            ("内边界层增长率 1", ""),
            ("内边界层增长率 2", ""),
        ]
        for i, (needle, _value) in enumerate(routes):
            if needle in overrides:
                routes[i] = (needle, overrides[needle])
        return routes

    def _polygon_file(self):
        # 坐标量级必须在 1e5..1e8（投影米制）；单要素单外环闭合多边形。
        payload = {
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "properties": {"Name": "场区 1", "DMean": 100.0, "HMean": 100.0},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[43555600, 51453100], [43556600, 51453100],
                                     [43556600, 51454100], [43555600, 51454100],
                                     [43555600, 51453100]]],
                },
            }],
        }
        path = os.path.join(self.work_dir, "park.geojson")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        return path

    def test_validate_failure_blocks_run(self):
        self.ask_routes = self._routes(**{"平均轮毂高度": "0"})
        self.open_files = [self._polygon_file()]
        with self._patched_writers() as mocks:
            self.app._simple_largepark_data_layer()
        self.assertFalse(mocks["largepark"].called)
        self.assert_error_mentions("输入不合法")

    def test_success_passes_spec_fields_and_journals(self):
        self.ask_routes = self._routes()
        polygon = self._polygon_file()
        self.open_files = [polygon]
        self.pick_dir = ""                       # vault-root 留空 → 接口自行裁决
        with self._patched_writers() as mocks:
            self.app._simple_largepark_data_layer()
        self.assertFalse(self.recorder["showerror"])
        self.assertTrue(mocks["largepark"].called)
        args, kwargs = mocks["largepark"].call_args
        spec = args[0]
        self.assertIsInstance(spec, mup_largepark_import.LargeParkSpec)
        self.assertEqual(spec.db, "MUPLocalDb_missing_verify")
        self.assertEqual(spec.analysis, "综合1")
        self.assertEqual(spec.park_name, "场区 1")
        self.assertEqual(spec.h_mean, 100.0)
        self.assertEqual(spec.d_mean, 100.0)
        self.assertEqual(spec.z0, 0.05)
        self.assertEqual(spec.h_start, 0.0)
        self.assertEqual(spec.ibl1, 0.05)
        self.assertEqual(spec.ibl2, 0.3)
        self.assertEqual(spec.polygon_geojson, Path(polygon))
        self.assertIsNone(spec.vault_root)
        self.assertIs(kwargs["dry_run"], False)
        self.assertIsNotNone(kwargs["journal_path"])
        self.assertIsNotNone(kwargs["file_journal"])

    def test_polygon_required(self):
        self.ask_routes = self._routes()
        self.open_files = []                     # 文件选择取消
        with self._patched_writers() as mocks:
            self.app._simple_largepark_data_layer()
        self.assertFalse(mocks["largepark"].called)
        self.assertTrue(self.recorder["showinfo"])
        self.assertIn("必填", self.recorder["showinfo"][0][1])

    def test_empty_analysis_rejected(self):
        self.ask_routes = self._routes(**{"目标综合": ""})
        self.open_files = [self._polygon_file()]
        with self._patched_writers() as mocks:
            self.app._simple_largepark_data_layer()
        self.assertFalse(mocks["largepark"].called)
        self.assert_error_mentions("目标综合")


# ── 折叠交互 ──────────────────────────────────────────────────────────────
class TestToggleStateMachine(unittest.TestCase):
    """纯状态机：show/hide 注入，不需要 Tk。"""

    def test_expand_then_collapse_roundtrip(self):
        calls = []
        state = WT_Launcher.LauncherApp._datalayer_toggle_extra(
            False, lambda: calls.append("show"), lambda: calls.append("hide"))
        self.assertTrue(state)
        self.assertEqual(calls, ["show"])
        state = WT_Launcher.LauncherApp._datalayer_toggle_extra(
            state, lambda: calls.append("show"), lambda: calls.append("hide"))
        self.assertFalse(state)
        self.assertEqual(calls, ["show", "hide"])

    def test_extra_keys_and_methods_are_real(self):
        extra = WT_Launcher.LauncherApp.EXTRA_DATALAYER_BUTTONS
        self.assertEqual(set(extra), {"terrain", "project", "comprehensive"})
        section_keys = {sec["key"] for sec in WT_Launcher.LauncherApp.SIMPLE_SECTIONS}
        for key, entries in extra.items():
            self.assertIn(key, section_keys, "{} 不在 SIMPLE_SECTIONS 里".format(key))
            for method_name, text in entries:
                self.assertTrue(callable(getattr(WT_Launcher.LauncherApp, method_name, None)),
                                "{} 接到不存在的方法".format(method_name))
                self.assertTrue(text.startswith("⚡ "), "按钮文案应沿用现有 ⚡ 风格: " + text)

    def test_new_locks_wired_into_badge_paths(self):
        # _wrap_datalayer_button 的 running_flags 与 _datalayer_finish 的 lock_to_sec
        # 都要认得四个新锁，否则按钮点击后徽标会退回「未运行」/收尾不更新板块状态。
        src_flags = __import__("inspect").getsource(
            WT_Launcher.LauncherApp._wrap_datalayer_button)
        src_finish = __import__("inspect").getsource(
            WT_Launcher.LauncherApp._datalayer_finish)
        for _method, lock in NEW_METHODS:
            self.assertIn('"{}"'.format(lock), src_flags)
            self.assertIn('"{}":'.format(lock), src_finish)


class TestToggleOnRealWidgets(unittest.TestCase):
    """真实 Tk 控件上的折叠行为（shared_tk_root 复用根窗口，不起 mainloop）。

    「在不在布局里」用 winfo_manager 断言：收起 = pack_forget 后 winfo_manager 返回
    空串（不是 disabled 假折叠），展开 = 'pack'。比 winfo_ismapped 更稳：
    根窗口 withdraw 时子控件永远 reported unmapped。
    """

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def _manager(self, widget):
        """几何管理器名；收起（pack_forget 后）的窗口 winfo_manager 直接抛 TclError。"""
        try:
            return widget.winfo_manager()
        except self.tk.TclError:
            return ""

    def _make_app(self):
        app = object.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.theme = wt_theme.get_palette()
        app._append_log = MagicMock()
        app._simple_section_widgets = {}
        return app

    def _build(self, key):
        # 临时 Frame 挂在共享根窗口下不 pack、也不销毁（共享根禁止 destroy，
        # 由进程退出统一回收）；winfo_manager 只看 pack 状态，不需要真实映射。
        app = self._make_app()
        card = self.tk.Frame(self.root)
        actions = self.tk.Frame(card)
        extra = app._build_datalayer_extra_controls(key, card, actions)
        return extra

    def test_no_extra_for_plain_sections(self):
        self.assertIsNone(self._build("weather"))
        self.assertIsNone(self._build("export_result"))

    def test_terrain_extra_default_collapsed_and_roundtrip(self):
        frame, more_btn = self._build("terrain")
        self.assertEqual(self._manager(frame), "",
                         "默认收起：额外按钮框不得在布局里")
        texts = [child.cget("text") for child in frame.winfo_children()]
        self.assertEqual(texts, ["⚡ 粗糙度数据层"])

        more_btn.invoke()
        self.assertEqual(self._manager(frame), "pack")
        self.assertEqual(more_btn.cget("text"), "收起 ▴")

        more_btn.invoke()
        self.assertEqual(self._manager(frame), "")
        self.assertEqual(more_btn.cget("text"), "更多 ▾")

    def test_comprehensive_extra_has_two_buttons(self):
        frame, _more_btn = self._build("comprehensive")
        texts = [child.cget("text") for child in frame.winfo_children()]
        self.assertEqual(texts, ["⚡ 限功率数据层", "⚡ 大风场数据层"])

    def test_project_extra_toggle_roundtrip(self):
        frame, more_btn = self._build("project")
        self.assertEqual(self._manager(frame), "")
        more_btn.invoke()
        self.assertEqual(self._manager(frame), "pack")
        more_btn.invoke()
        self.assertEqual(self._manager(frame), "")

    def test_extra_buttons_not_in_main_button_row(self):
        # 低频按钮在自己的隐藏框里，「更多」按钮在主按钮行；两者都不进 datalayer_buttons
        # 金样（test_launcher_datalayer_ui 的 9 按钮计数断言依赖这一点）。
        frame, more_btn = self._build("terrain")
        self.assertEqual(self._manager(more_btn), "pack")
        actions = more_btn.master
        self.assertIn(more_btn, actions.winfo_children())
        self.assertNotIn(frame, actions.winfo_children())


if __name__ == "__main__":
    unittest.main()
