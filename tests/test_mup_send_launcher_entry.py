# encoding: utf-8
"""总控台「发送 CFD/综合计算（数据层宿主）」入口的接线测试（无 GUI）。

只验证三件事，防止后续改布局/改名时把入口弄丢：
1. 「流程编排与数据处理」分组里注册了按钮；
2. `open_mup_send_console` 用当前解释器、仓库根目录启动 `mup_send_console.py`；
3. 脚本缺失时弹错误框且不启动进程。

不创建 Tk 窗口、不启动真实控制台。
"""
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(TESTS_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import WT_Launcher as L


class FakeVar(object):
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def _bare_app():
    app = object.__new__(L.LauncherApp)
    app._append_log = MagicMock()
    app.status_var = FakeVar()
    app.current_step_var = FakeVar()
    return app


class TestLauncherSendEntry(unittest.TestCase):
    def test_button_registered_in_tool_group(self):
        with open(os.path.join(PROJECT_DIR, "WT_Launcher.py"),
                  encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn(
            '("发送 CFD/综合计算（数据层宿主）", self.open_mup_send_console, True)',
            source)

    def test_open_console_spawns_fresh_process(self):
        app = _bare_app()
        script = os.path.join(L.BASE_DIR, "mup_send_console.py")
        self.assertTrue(os.path.isfile(script), "发送控制台脚本必须存在")
        with patch.object(L.os.path, "exists", return_value=True), \
                patch.object(L.subprocess, "Popen") as popen, \
                patch.object(L.sys, "executable", r"C:\py\python.exe"):
            L.LauncherApp.open_mup_send_console(app)
        popen.assert_called_once()
        args, kwargs = popen.call_args
        self.assertEqual(args[0], [r"C:\py\python.exe", script])
        self.assertEqual(kwargs["cwd"], L.BASE_DIR)
        app._append_log.assert_called_once()
        self.assertIn("MUP 发送控制台", app.status_var.get())

    def test_missing_script_shows_error_without_spawn(self):
        app = _bare_app()
        with patch.object(L.os.path, "exists", return_value=False), \
                patch.object(L.subprocess, "Popen") as popen, \
                patch.object(L.messagebox, "showerror") as showerror:
            L.LauncherApp.open_mup_send_console(app)
        showerror.assert_called_once()
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
