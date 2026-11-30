# -*- coding: utf-8 -*-
"""P0-5：_WizardProgressBar 零 delete("all") 就地更新单测（headless Tk）。"""
import time
import unittest

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import wt_theme
import WT_Launcher


class WizardProgressItemReuseTests(unittest.TestCase):
    """验证 _WizardProgressBar 连续动画/模式切换时不重建 Canvas item，单帧 <4ms。"""

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.top = self.tk.Toplevel(self.root)
        self.top.geometry("420x60+4000+4000")
        self.bar = WT_Launcher._WizardProgressBar(
            self.top, theme=wt_theme.get_palette(), maximum=14, value=0)
        self.bar.pack(fill=self.tk.X, padx=10, pady=10)
        self.top.update()

    def tearDown(self):
        try:
            getattr(self.top, "destroy")()
        except Exception:  # noqa: BLE001
            pass

    def test_indeterminate_100_ticks_reuse_same_items_and_under_4ms(self):
        before = set(self.bar.find_all())
        self.assertGreaterEqual(len(before), 5)

        self.bar.start()
        t0 = time.perf_counter()
        for _ in range(100):
            self.bar._tick()
        elapsed = time.perf_counter() - t0
        self.bar.stop()

        after = set(self.bar.find_all())
        self.assertEqual(before, after)
        per_frame = elapsed / 100.0
        self.assertLess(
            per_frame,
            0.004,
            f"单帧平均耗时 {per_frame * 1000:.3f}ms 超过 4ms 阈值",
        )

    def test_mode_switch_determinate_indeterminate_determinate_reuses_items(self):
        before = set(self.bar.find_all())
        self.assertGreaterEqual(len(before), 5)

        # determinate: value=5
        self.bar.config(value=5)
        for _ in range(20):
            self.bar._tick()
        self.assertEqual(before, set(self.bar.find_all()))

        # indeterminate
        self.bar.start()
        for _ in range(20):
            self.bar._tick()
        self.assertEqual(before, set(self.bar.find_all()))

        # determinate: stop + value=9
        self.bar.stop()
        self.bar.config(value=9)
        for _ in range(20):
            self.bar._tick()
        self.assertEqual(before, set(self.bar.find_all()))

    def test_set_tone_does_not_recreate_items(self):
        before = set(self.bar.find_all())
        for tone in ("danger", "success", "warning", "info", "progress"):
            self.bar.set_tone(tone)
        self.assertEqual(before, set(self.bar.find_all()))


if __name__ == "__main__":
    unittest.main()
