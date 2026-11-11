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


if __name__ == "__main__":
    unittest.main()
