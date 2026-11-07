# encoding: utf-8
"""验收工具的静态口径与死代码回归测试（不连库、不写库）。"""
import inspect
import unittest

from tools import verify_form_fill_datalayer as tool


class TestVerifyFormFillStaticContract(unittest.TestCase):
    def test_wroutputs_is_object_state_not_computation_result(self):
        """WROutputs 是对象附属表，不能再被「结果表零增量」误判为回归。"""
        self.assertNotIn("WROutputs", tool.RESULT_TABLES)
        attached = dict(tool.ATTACHED_COUNTS)
        self.assertIn("WROutputs", attached)
        self.assertIn("WRAnalysis_Id={id}", attached["WROutputs"])
        self.assertIn("WRAWTType", attached)
        self.assertIn("WRAAnalysis_Id={id}", attached["WRAWTType"])

    def test_report_has_no_dead_observation_channel(self):
        """恒空 observations 与 observe() 都不再留在报告/源码里。"""
        source = inspect.getsource(tool.main)
        self.assertNotIn("observations", source)
        self.assertNotIn("def observe(", source)


if __name__ == "__main__":
    unittest.main()
