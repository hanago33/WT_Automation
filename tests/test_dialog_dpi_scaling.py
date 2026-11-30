# -*- coding: utf-8 -*-
"""P1-3：危险确认对话框 DPI 缩放与禁用态样式回归测试。

验收口径（docs/04-调研与对标/UI交互与流畅度优化提案_20261130.md P1-3）：
- mock scale=2.0 下长文本不遮挡按钮（窗口按内容需求增高）；
- dialog.minsize 已按 DPI 缩放；
- P2-1：禁用态「确认写入」不再显示危险红，避免误认为可点。
"""
import re
import tkinter as tk
import unittest
from unittest.mock import patch

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import wt_dpi
import wt_theme
import wt_wizard_dialogs
from wt_wizard_dialogs import DangerConfirmDialog


LONG_TEXT = "这是一段用于验证高分屏折行的长说明文字，必须换行显示。" * 30


def _descendants(widget):
    out = []
    for child in widget.winfo_children():
        out.append(child)
        out.extend(_descendants(child))
    return out


class TestDangerConfirmDialogDpi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def test_long_text_at_2x_scales_minsize_and_keeps_buttons_visible(self):
        dlg = DangerConfirmDialog(
            self.root, "MUPLocalDb",
            detail=LONG_TEXT, note="附加说明：" + LONG_TEXT,
        )
        state = {"sizes": []}

        def _find_top():
            return next(
                (c for c in self.root.winfo_children()
                 if isinstance(c, tk.Toplevel) and c.title() == "确认写入主库"),
                None,
            )

        def _simulate():
            top = _find_top()
            if top is None:
                return
            try:
                top.update_idletasks()
                state["minsize"] = top.minsize()
                state["reqheight"] = top.winfo_reqheight()
                state["wraplengths"] = [
                    int(str(w.cget("wraplength")))
                    for w in _descendants(top)
                    if isinstance(w, tk.Label)
                ]
                for widget in _descendants(top):
                    if not isinstance(widget, tk.Button):
                        continue
                    text = widget.cget("text")
                    if "确认写入" in text:
                        state["confirm_state"] = widget.cget("state")
                        state["confirm_bg"] = widget.cget("bg")
            finally:
                # 无论如何都要关闭对话框，避免测试挂死
                top = _find_top()
                if top is not None:
                    getattr(top, "destroy")()

        def _watchdog():
            top = _find_top()
            if top is not None:
                getattr(top, "destroy")()

        orig_raw_geometry = wt_dpi.raw_geometry

        def _capture_raw_geometry(window, geometry_string):
            state["sizes"].append(geometry_string)
            return orig_raw_geometry(window, geometry_string)

        with patch.object(wt_dpi, "_DPI_SCALE", 2.0), \
                patch.object(wt_wizard_dialogs.wt_dpi, "raw_geometry",
                             side_effect=_capture_raw_geometry):
            self.root.after(60, _simulate)
            self.root.after(5000, _watchdog)
            self.assertFalse(dlg.show())

        # minsize 已按 2.0 缩放（420*2, 320*2）
        self.assertEqual(state["minsize"], (840, 640))
        # 长文本折行宽度同步缩放
        self.assertIn(880, state["wraplengths"])
        # 窗口尺寸请求 ≥ 内容需求（基础 360*2=720），按钮不会被截断
        heights = []
        for size in state["sizes"]:
            match = re.match(r"^(\d+)x(\d+)$", size or "")
            if match:
                heights.append(int(match.group(2)))
        self.assertTrue(heights, state["sizes"])
        self.assertGreaterEqual(max(heights), max(720, state["reqheight"]))
        # 禁用态：不是危险红，且为禁用状态
        self.assertEqual(state["confirm_state"], tk.DISABLED)
        palette = wt_theme.get_palette()
        self.assertEqual(state["confirm_bg"], palette.get("secondary", "#f1f5f9"))
        self.assertNotEqual(state["confirm_bg"], palette["danger"])

    def test_launcher_wraplength_all_scale_aware(self):
        """P1-3 收尾：WT_Launcher 里不再有裸数字 wraplength（全部走 wt_dpi.scale）。"""
        import WT_Launcher
        source = open(WT_Launcher.__file__, encoding="utf-8").read()
        raw = re.findall(r"wraplength\s*=\s*\d+", source)
        self.assertEqual(raw, [], "仍有裸数字 wraplength：%s" % raw[:5])


if __name__ == "__main__":
    unittest.main()