# encoding: utf-8
"""Ctrl-C 演练驱动的安全边界：拒绝生产库/非副本库，不连库。"""
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tools.ctrlc_drill as drill  # noqa: E402


class TestDrillGuards(unittest.TestCase):
    def test_rejects_production_database(self):
        with redirect_stdout(io.StringIO()) as out:
            rc = drill.main(["--db", "MUPLocalDb"])
        self.assertEqual(rc, 2)
        self.assertIn("副本库", out.getvalue())

    def test_rejects_non_copy_suffix(self):
        with redirect_stdout(io.StringIO()):
            rc = drill.main(["--db", "MUPLocalDb_emp_zhangsan"])
        self.assertEqual(rc, 2)

    def test_rejects_missing_workbook(self):
        with tempfile.TemporaryDirectory() as td:
            with redirect_stdout(io.StringIO()) as out:
                rc = drill.main(["--db", "MUPLocalDb_drill_verify",
                                 "--excel", str(Path(td) / "nope.xlsx")])
        self.assertEqual(rc, 2)
        self.assertIn("样例工作簿不存在", out.getvalue())


def _result(**over):
    """最小 attempt 结果：默认是一次干净、覆盖 in-flight 的演练。"""
    base = {
        "watchdog_fired": True,
        "interrupted": True,
        "covers_file_journal_live": True,
        "interrupt_rollback": {"ok": True},
        "leftover_files": [],
        "file_still_exists": False,
        "fingerprint_diff": [],
        "db_state": {"projects": 0, "sites": 0, "parks": 0, "files": 0},
    }
    base.update(over)
    return base


class TestDrillWindowClassification(unittest.TestCase):
    def test_in_flight_window(self):
        self.assertEqual(
            drill.classify_window(True, [{"sheet": "large-park", "order": 12}]),
            drill.WINDOW_IN_FLIGHT)

    def test_post_registration_window(self):
        # large-park 调用已返回、撤销面已登记，链未收口时被打断。
        self.assertEqual(drill.classify_window(True, []),
                         drill.WINDOW_POST_REGISTRATION)

    def test_no_interruption(self):
        self.assertEqual(drill.classify_window(False, []), drill.WINDOW_NONE)

    def test_post_registration_is_not_reported_as_residue(self):
        # 零残留但未覆盖 in-flight：只有窗口相关的一条断言未过。
        failed = drill.failed_assertions(_result(covers_file_journal_live=False))
        self.assertEqual(len(failed), 1)
        self.assertIn("large-park in-flight", failed[0])

    def test_clean_result_has_no_failed_assertions(self):
        self.assertEqual(drill.failed_assertions(_result()), [])

    def test_residue_assertions_are_listed(self):
        failed = drill.failed_assertions(
            _result(leftover_files=["x"], file_still_exists=True,
                    fingerprint_diff=[{"table": "t"}],
                    db_state={"projects": 1, "sites": 0, "parks": 0, "files": 0}))
        self.assertEqual(failed, ["leftover_files", "file_still_exists",
                                  "fingerprint_diff", "db_state"])


if __name__ == "__main__":
    unittest.main()
