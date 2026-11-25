# encoding: utf-8
"""`wt_progress_card.build_compute_view` 纯函数测试：不建 Tk 窗口、不读真实 gate_state。

分工：`build_progress_view` 描述「板块队列跑到第几块」；`build_compute_view`
描述「计算（CFD / 综合分析）算到哪一步」。后者是向导里那张「计算状态」卡的唯一
数据源，所以这里钉住四件事：

  · 有 gate 且 stage=cfd 时给出 CFD 标题 + 真实百分比；
  · 综合段没有百分比（号级进度），percent 必须是 None（绝不编数字）；
  · 没有 gate 时不编进度：运行中说「等待计算任务…」，否则「就绪」；
  · failed/cancelled/passed 的色调与文案，以及任何输入都不抛异常。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wt_progress_card as card  # noqa: E402


class TestComputeViewWithGate(unittest.TestCase):
    def test_cfd_with_percent(self):
        gate = {
            "available": True, "state": "waiting", "stage": "cfd",
            "target": {"cfdId": 7},
            "progress": {"state": "computing", "percent": 42,
                         "timePassed": "12mn 03sec"},
            "elapsedSeconds": 742.0,
        }
        view = card.build_compute_view(gate, running=True)
        self.assertEqual(view["headline"], "计算状态 · CFD")
        self.assertEqual(view["percent"], 42)
        self.assertIn("CFD 计算中", view["detail"])
        self.assertIn("cfdId=7", view["detail"])
        self.assertIn("已等待 12:22", view["detail"])
        self.assertEqual(view["tone"], "running")

    def test_comprehensive_has_no_percent(self):
        gate = {
            "available": True, "state": "waiting", "stage": "comprehensive",
            "target": {"expectedNs": [2, 3]},
            "progress": {"casesDone": 1, "casesTotal": 2,
                         "states": {"2": "done", "3": "computing"}},
            "elapsedSeconds": 65.0,
        }
        view = card.build_compute_view(gate, running=True)
        self.assertEqual(view["headline"], "计算状态 · 综合分析")
        self.assertIsNone(view["percent"], "综合段没有百分比，绝不能编一个")
        self.assertIn("综合", view["detail"])
        self.assertIn("综合号=2,3", view["detail"])
        self.assertIn("已等待 01:05", view["detail"])

    def test_not_running_has_no_elapsed_suffix(self):
        gate = {"available": True, "state": "waiting", "stage": "cfd",
                "progress": {"state": "computing", "percent": 10},
                "elapsedSeconds": 100.0}
        view = card.build_compute_view(gate, running=False)
        self.assertNotIn("已等待", view["detail"])
        self.assertEqual(view["percent"], 10)


class TestComputeViewTones(unittest.TestCase):
    def test_failed_is_danger(self):
        view = card.build_compute_view(
            {"available": True, "state": "failed", "stage": "cfd",
             "reason": "CFD 结果缺件"}, running=True)
        self.assertEqual(view["tone"], "danger")
        self.assertIn("计算未通过", view["detail"])
        self.assertIn("CFD 结果缺件", view["detail"])

    def test_cancelled_is_warning(self):
        view = card.build_compute_view(
            {"available": True, "state": "cancelled", "stage": "comprehensive"},
            running=True)
        self.assertEqual(view["tone"], "warning")
        self.assertIn("已取消", view["detail"])

    def test_passed_is_success(self):
        view = card.build_compute_view(
            {"available": True, "state": "passed", "stage": "cfd"}, running=True)
        self.assertEqual(view["tone"], "success")
        self.assertIn("计算完成", view["detail"])


class TestComputeViewWithoutGate(unittest.TestCase):
    def test_running_without_gate(self):
        view = card.build_compute_view(None, running=True)
        self.assertEqual(view["headline"], "计算状态")
        self.assertEqual(view["detail"], "等待计算任务…")
        self.assertIsNone(view["percent"])
        self.assertEqual(view["tone"], "idle")

    def test_idle_without_gate(self):
        view = card.build_compute_view(None, running=False)
        self.assertEqual(view["detail"], "就绪")
        self.assertIsNone(view["percent"])

    def test_unavailable_gate_is_treated_as_missing(self):
        view = card.build_compute_view(
            {"available": False, "state": "idle", "stage": ""}, running=True)
        self.assertEqual(view["detail"], "等待计算任务…")
        self.assertIsNone(view["percent"])

    def test_fallback_title_only_when_no_stage(self):
        view = card.build_compute_view(None, running=True, fallback_title="全链构建")
        self.assertEqual(view["headline"], "计算状态 · 全链构建")
        gate = {"available": True, "state": "waiting", "stage": "cfd"}
        view2 = card.build_compute_view(gate, running=True, fallback_title="全链构建")
        self.assertEqual(view2["headline"], "计算状态 · CFD")


class TestComputeViewNeverRaises(unittest.TestCase):
    def test_garbage_inputs(self):
        for gate in (None, {}, [], "x", 3, {"state": None, "stage": None},
                     {"progress": "not-a-dict"}, {"progress": {"percent": "42%"}},
                     {"progress": {"percent": True}},
                     {"elapsedSeconds": "abc"}, {"stage": "unknown-stage"}):
            view = card.build_compute_view(gate, running=True)
            self.assertIn("headline", view)
            self.assertIn("detail", view)
            self.assertIn("tone", view)
            self.assertIsInstance(view["headline"], str)

    def test_percent_out_of_range_is_clamped(self):
        view = card.build_compute_view(
            {"available": True, "state": "waiting", "stage": "cfd",
             "progress": {"percent": 150}}, running=True)
        self.assertEqual(view["percent"], 100)
        view = card.build_compute_view(
            {"available": True, "state": "waiting", "stage": "cfd",
             "progress": {"percent": -3}}, running=True)
        self.assertEqual(view["percent"], 0)

    def test_bool_percent_is_not_a_number(self):
        view = card.build_compute_view(
            {"available": True, "state": "waiting", "stage": "cfd",
             "progress": {"percent": True}}, running=True)
        self.assertIsNone(view["percent"], "True 不是百分比，不能显示成 1%")


if __name__ == "__main__":
    unittest.main()
