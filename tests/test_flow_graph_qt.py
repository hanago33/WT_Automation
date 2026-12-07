# encoding: utf-8
"""wt_flow_graph_qt 测试：流程链路 PySide6 可视化、节点点击、详情弹窗与 Tk 回退。"""
import os
import sys
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import wt_flow_graph as wfg  # noqa: E402
import wt_flow_graph_qt as wfg_qt  # noqa: E402

_HAS_QT = wfg_qt.is_qt_available()
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(_HAS_QT, "PySide6 不可用，跳过 Qt 流程图测试")
class FlowGraphQtTests(unittest.TestCase):

    def test_flow_graph_qt_renders_flow_data_and_node_click(self):
        clicked = []
        flow_data = {
            "name": "测试流程",
            "steps": [
                {"id": "step_1", "name": "打开窗口", "action": "wait", "control": "MainWin"},
                {"id": "step_2", "name": "点击确定", "action": "click", "control": "BtnOK"},
            ],
        }
        win = wfg_qt.FlowGraphWindowQt(
            None, BASE_DIR, flow_data=flow_data,
            on_node_click=lambda sid: clicked.append(sid),
        )
        try:
            win.show()
            win._app.processEvents()
            self.assertEqual(len(win.nodes), 2)
            self.assertEqual(win._count_badge.text(), "2 步")

            # 节点点击触发 on_node_click 并打开详情弹窗（mock exec 避免阻塞）
            with mock.patch.object(wfg_qt.FlowNodeDetailDialogQt, "exec", return_value=1):
                win._handle_node_click(win.nodes[1])
            self.assertEqual(clicked, ["step_2"])
        finally:
            getattr(win, "destroy")()
            getattr(win, "destroy")()

    def test_open_flow_graph_prefers_qt_and_falls_back_to_tk(self):
        flow_data = {"name": "测试流程", "steps": [{"id": "s1", "name": "步1", "action": "click"}]}
        win = wfg.open_flow_graph(None, BASE_DIR, flow_data=flow_data)
        try:
            self.assertIsInstance(win, wfg_qt.FlowGraphWindowQt)
        finally:
            getattr(win, "destroy")()

        from _tk_support import shared_tk_root
        _tk, root = shared_tk_root()
        with mock.patch.object(wfg_qt, "is_qt_available", return_value=False):
            tk_win = wfg.open_flow_graph(root, BASE_DIR, flow_data=flow_data)
            try:
                self.assertIsInstance(tk_win, wfg.FlowGraphWindow)
            finally:
                getattr(tk_win, "destroy")()


if __name__ == "__main__":
    unittest.main()
