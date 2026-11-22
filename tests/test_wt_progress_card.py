# encoding: utf-8
"""进度卡纯函数测试：不建 Tk 窗口、不读真实 gate_state。"""
import unittest

import wt_progress_card as card


class TestFormatElapsed(unittest.TestCase):
    def test_short_durations(self):
        self.assertEqual(card.format_elapsed(0), "00:00")
        self.assertEqual(card.format_elapsed(59), "00:59")
        self.assertEqual(card.format_elapsed(61), "01:01")
        self.assertEqual(card.format_elapsed("125"), "02:05")

    def test_long_durations(self):
        self.assertEqual(card.format_elapsed(3600), "1小时00分")
        self.assertEqual(card.format_elapsed(7325), "2小时02分")

    def test_invalid_is_empty(self):
        self.assertEqual(card.format_elapsed(None), "")
        self.assertEqual(card.format_elapsed("abc"), "")
        self.assertEqual(card.format_elapsed(-5), "00:00")


class TestFormatGateDetail(unittest.TestCase):
    def test_none_and_empty(self):
        self.assertEqual(card.format_gate_detail(None), "")
        self.assertEqual(card.format_gate_detail({}), "")

    def test_passed(self):
        self.assertEqual(card.format_gate_detail({"state": "passed"}),
                         "计算完成，已放行下一板块")

    def test_failed_with_reason(self):
        text = card.format_gate_detail({"state": "failed", "reason": "CFD 结果缺件"})
        self.assertIn("计算未通过", text)
        self.assertIn("CFD 结果缺件", text)

    def test_cancelled(self):
        self.assertIn("已取消", card.format_gate_detail({"state": "cancelled"}))

    def test_cfd_progress(self):
        gate = {
            "state": "waiting", "stage": "cfd",
            "progress": {"state": "computing", "percent": 42, "timePassed": "12mn"},
            "target": {"cfdId": 7},
        }
        text = card.format_gate_detail(gate)
        self.assertIn("CFD 计算中", text)
        self.assertIn("cfdId=7", text)
        self.assertIn("42%", text)
        self.assertIn("已跑 12mn", text)

    def test_cfd_completed_without_percent(self):
        gate = {"state": "waiting", "stage": "cfd",
                "progress": {"state": "completed"}, "target": {"cfdId": 9}}
        self.assertEqual(card.format_gate_detail(gate), "CFD 计算完成，cfdId=9")

    def test_comprehensive_counts(self):
        gate = {
            "state": "waiting", "stage": "comprehensive",
            "progress": {"states": {"2": "completed", "3": "computing", "4": "setting"}},
            "target": {"expectedNs": [2, 3, 4]},
        }
        text = card.format_gate_detail(gate)
        self.assertIn("计算完成 1", text)
        self.assertIn("计算中 1", text)
        self.assertIn("设置中 1", text)
        self.assertIn("综合号=2,3,4", text)

    def test_comprehensive_fallback_counts(self):
        gate = {"state": "waiting", "stage": "comprehensive",
                "progress": {"casesTotal": 5, "casesDone": 2}}
        self.assertIn("完成 2/5 号", card.format_gate_detail(gate))

    def test_cfd_db_face_states_are_aggregated(self):
        gate = {"state": "waiting", "stage": "cfd",
                "progress": {"states": {"1": "running", "2": "done"}},
                "target": {"cfdId": 7}}
        text = card.format_gate_detail(gate)
        self.assertIn("CFD 计算中", text)
        self.assertIn("cfdId=7", text)
        self.assertIn("完成 1/2", text)

    def test_unknown_db_face_state_is_not_reported_as_complete(self):
        gate = {"state": "waiting", "stage": "cfd",
                "progress": {"states": {"1": "mystery"}}, "target": {"cfdId": 3}}
        text = card.format_gate_detail(gate)
        self.assertIn("状态未知", text)
        self.assertNotIn("计算完成", text)

    def test_waiting_without_stage(self):
        self.assertEqual(card.format_gate_detail({"state": "waiting"}), "等待计算完成")


class TestBuildProgressView(unittest.TestCase):
    def test_running_section_percent(self):
        view = card.build_progress_view(
            section_total=8, section_index=3, section_title="新增及配置元素",
            running=True, elapsed_seconds=125,
            gate={"state": "waiting", "stage": "cfd",
                  "progress": {"state": "computing", "percent": 10}})
        self.assertEqual(view["headline"], "板块 3/8 · 新增及配置元素")
        self.assertEqual(view["percent"], 25)
        self.assertEqual(view["tone"], "running")
        self.assertIn("CFD 计算中", view["detail"])
        self.assertIn("已运行 02:05", view["detail"])

    def test_finished_all_sections(self):
        view = card.build_progress_view(
            section_total=8, section_index=8, running=False,
            gate={"state": "passed"})
        self.assertEqual(view["headline"], "全部板块完成")
        self.assertEqual(view["percent"], 100)
        self.assertEqual(view["tone"], "success")

    def test_no_total(self):
        view = card.build_progress_view(section_total=0, section_index=0, running=False)
        self.assertEqual(view["headline"], "运行进度")
        self.assertIsNone(view["percent"])
        self.assertEqual(view["detail"], "就绪")

    def test_failed_tone_wins(self):
        view = card.build_progress_view(
            section_total=8, section_index=3, running=True,
            gate={"state": "failed", "reason": "x"})
        self.assertEqual(view["tone"], "danger")


if __name__ == "__main__":
    unittest.main()
