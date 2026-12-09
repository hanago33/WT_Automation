# encoding: utf-8
"""P1-4 混排机型/版本页签：控件层回归（Headless Tk）。

验收口径（docs/04-调研与对标/UI交互与流畅度优化提案_20261130.md P1-4）：
- 可批量设置筛选/勾选元素；
- 冲突/未覆盖在表格里可见、计数正确；
- 统一机型保存值 = None（调用方删键），混排保存值含 elementTypes/elementVersions；
- 筛选输入 150ms 去抖（多次按键只重排一次）。
"""
import unittest
from unittest.mock import MagicMock

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import wt_wizard_defaults as wwd
import wt_mixed_type_ui as wtm

ELEMENTS = ["JWD1", "JWD2", "JWD3"]
PROJECT = {"T1": {"v1", "v2"}, "T2": {"v2a", "v2b"}}
PARAMS = {
    "elementTypeMode": "mixed",
    "elementTypes": {"JWD1": "T1", "JWD2": "T2"},
    "elementVersions": {"JWD2": "v2b"},
    "turbineType": "T1",
    "synthesisWtTypeVersion": "v1",
}


class TestLibraryIndex(unittest.TestCase):
    def test_versions_split_by_has_curves(self):
        class Version:
            def __init__(self, name, has_curves):
                self.name = name
                self.has_curves = has_curves

        class Entry:
            def __init__(self):
                self.name = "T1"
                self.versions = [Version("v1", True), Version("v2", False)]

        index = wtm.library_index([Entry()])
        self.assertEqual(index["T1"]["versions"], {"v1", "v2"})
        self.assertEqual(index["T1"]["usable"], {"v1"})

    def test_blank_names_skipped(self):
        self.assertEqual(wtm.library_index([None, object()]), {})


class TestMixedTypeSelector(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def _make(self, params=None, **kwargs):
        options = {
            "elements": ELEMENTS,
            "params": dict(params or PARAMS),
            "project_index": dict(PROJECT),
            "global_type_getter": lambda: "T1",
            "global_version_getter": lambda: "v1",
            "library_mode_getter": lambda: False,
            "library_index_getter": lambda: None,
        }
        options.update(kwargs)
        selector = wtm.MixedTypeSelector(self.root, **options)
        self.addCleanup(
            lambda: selector.winfo_exists() and getattr(selector, "destroy")())
        return selector

    def test_rows_and_summary(self):
        selector = self._make()
        self.assertEqual(selector.summary_var.get().split(" | ")[0],
                         "机型数: 2")
        self.assertIn("已覆盖: 3/3", selector.summary_var.get())
        self.assertIn("未覆盖/冲突: 0", selector.summary_var.get())
        values = selector.tree.item("JWD1", "values")
        self.assertEqual(values[0], "☐")
        self.assertEqual(values[1], "JWD1")
        # 2026-11-30 item4：新增「类别」列（风机 / 绘图），机型起从 [3] 开始
        self.assertEqual(values[2], "风机")
        self.assertEqual(values[3], "T1")
        self.assertEqual(values[4], "v1（继承）")
        self.assertEqual(values[6], wwd.MIXED_STATUS_READY)

    def test_conflict_row_is_marked(self):
        params = dict(PARAMS)
        params["elementVersions"] = {"JWD2": "v2b", "JWD1": "v9"}
        selector = self._make(params=params)
        values = selector.tree.item("JWD1", "values")
        self.assertEqual(values[6], wwd.MIXED_STATUS_VERSION_NOT_IN_PROJECT)
        self.assertIn("conflict", selector.tree.item("JWD1", "tags"))
        self.assertIn("未覆盖/冲突: 1", selector.summary_var.get())

    def test_batch_apply_to_checked(self):
        selector = self._make()
        selector.toggle_checked("JWD1")
        selector.toggle_checked("JWD1")   # 再点一次取消
        selector.toggle_checked("JWD2")
        applied = selector.apply_batch("T2", "v2a")
        self.assertEqual(applied, 1)
        self.assertEqual(selector.element_types, {"JWD1": "T1", "JWD2": "T2"})
        self.assertEqual(selector.element_versions,
                         {"JWD2": "v2a"})
        result = selector.result()
        self.assertEqual(result["elementTypes"],
                         {"JWD1": "T1", "JWD2": "T2"})
        self.assertEqual(result["elementVersions"], {"JWD2": "v2a"})

    def test_select_visible_respects_name_filter(self):
        selector = self._make()
        selector.filter_var.set("JWD2")
        selector._flush_scheduled()  # 跳过去抖，直接按当前筛选重排
        selector.select_visible()
        self.assertEqual(selector.checked, {"JWD2"})
        selector.clear_checked()
        self.assertEqual(selector.checked, set())

    def test_global_mode_result_none_keeps_draft(self):
        selector = self._make()
        self.assertIsNotNone(selector.result())
        selector.set_mode(wwd.MIXED_TYPE_MODE_GLOBAL)
        self.assertIsNone(selector.result())
        # 保存前切回混排仍能恢复
        self.assertEqual(selector.element_types["JWD1"], "T1")
        self.assertIn("全场统一机型", selector.summary_var.get())

    def test_stale_keys_can_be_dropped(self):
        params = dict(PARAMS)
        params["elementTypes"] = {"JWD1": "T1", "OLD9": "T1"}
        selector = self._make(params=params)
        self.assertIn("OLD9", selector.stale_var.get())
        selector.drop_stale()
        self.assertEqual(selector.element_types, {"JWD1": "T1"})
        self.assertEqual(selector.plan()["stale"], [])

    def test_unscanned_library_is_unverified_without_conflict(self):
        selector = self._make(library_mode_getter=lambda: True)
        values = selector.tree.item("JWD1", "values")
        self.assertEqual(values[6], wwd.MIXED_STATUS_VERSION_UNVERIFIED)
        self.assertNotIn("conflict", selector.tree.item("JWD1", "tags"))

    def test_drawing_element_row_and_save_value(self):
        """item4：绘图元素单列一行，保存落 mappingTypes/mappingVersions。"""
        params = dict(PARAMS)
        params["mappingTypes"] = {"Mapping(1)": "T2"}
        params["mappingVersions"] = {"Mapping(1)": "v2a"}
        selector = self._make(params=params,
                              drawing_elements=["Mapping(1)"],
                              drawing_default_type_getter=lambda: "T1")
        values = selector.tree.item("Mapping(1)", "values")
        self.assertEqual(values[2], "绘图（应用于绘图）")
        self.assertEqual(values[3], "T2")
        result = selector.result()
        self.assertEqual(result["mappingTypes"], {"Mapping(1)": "T2"})
        self.assertEqual(result["mappingVersions"], {"Mapping(1)": "v2a"})

    def test_drawing_batch_apply_writes_mapping_not_element(self):
        params = dict(PARAMS)
        params["mappingTypes"] = {"Mapping(1)": "T2"}
        selector = self._make(params=params,
                              drawing_elements=["Mapping(1)"])
        selector.toggle_checked("Mapping(1)")
        self.assertEqual(selector.apply_batch("T2", "v2b"), 1)
        self.assertEqual(selector.mapping_types, {"Mapping(1)": "T2"})
        self.assertEqual(selector.mapping_versions, {"Mapping(1)": "v2b"})
        self.assertNotIn("Mapping(1)", selector.element_types)

    def test_filter_debounce_coalesces_to_one_refresh(self):
        selector = self._make()
        selector.refresh = MagicMock()
        selector.after = MagicMock(return_value="after#1")
        selector.after_cancel = MagicMock()
        for _ in range(5):
            selector.schedule_refresh()
        self.assertEqual(selector.after.call_count, 5)
        self.assertEqual(selector.after_cancel.call_count, 4)
        callback = selector.after.call_args[0][1]
        callback()
        selector.refresh.assert_called_once_with()
        self.assertIsNone(selector._render_after_id)

    def test_show_notes_toggle_controls_contract_label(self):
        def _contract_labels(widget):
            found = []
            for child in widget.winfo_children():
                if child.winfo_class() == "Label" and "写者契约" in str(child.cget("text")):
                    found.append(child)
                found.extend(_contract_labels(child))
            return found

        shown = self._make()
        self.assertEqual(len(_contract_labels(shown)), 1)

        hidden = self._make(show_notes=False)
        self.assertEqual(_contract_labels(hidden), [])


if __name__ == "__main__":
    unittest.main()