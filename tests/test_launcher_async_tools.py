# -*- coding: utf-8 -*-
"""P0-1 剩余项：open_wt_agent 与 stop_task_monitor_service 异步化单测（headless Tk + mock）。"""
import os
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import WT_Launcher


class _FakeVar:
    def __init__(self, value=""):
        self._value = value

    def set(self, value):
        self._value = value

    def get(self):
        return self._value


class LauncherAsyncToolsTests(unittest.TestCase):
    """验证 open_wt_agent 与 stop_task_monitor_service 不阻塞 Tk 主线程且防重入。"""

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def _make_app(self):
        app = WT_Launcher.LauncherApp.__new__(WT_Launcher.LauncherApp)
        app.root = self.root
        app.status_var = _FakeVar()
        app.current_step_var = _FakeVar()
        app._agent_launching = False
        app._service_stopping = {}
        app._task_server_process = None
        app._monitor_server_process = None
        app._logs = []
        app._append_log = lambda msg, tag="info": app._logs.append((tag, msg))
        return app

    def _pump(self, predicate, timeout=3.0, on_loop_start=None):
        result = [False]
        deadline = time.time() + timeout
        after_ids = []

        def _poll():
            if predicate():
                result[0] = True
                self.root.quit()
                return
            if time.time() >= deadline:
                self.root.quit()
                return
            after_ids.append(self.root.after(15, _poll))

        if on_loop_start is not None:
            after_ids.append(self.root.after(10, on_loop_start))
        after_ids.append(self.root.after(15, _poll))
        self.root.mainloop()
        for aid in after_ids:
            try:
                self.root.after_cancel(aid)
            except Exception:  # noqa: BLE001
                pass
        return result[0]

    def test_open_wt_agent_nonblocking_reentrant_and_completes(self):
        app = self._make_app()
        gate = threading.Event()
        dep_calls = []

        def fake_ensure_deps():
            dep_calls.append(1)
            gate.wait(timeout=3.0)
            return True, "依赖就绪"

        info_calls = []
        popen_calls = []

        with patch.object(os.path, "exists", return_value=True), \
             patch.object(app, "_ensure_agent_dependencies", side_effect=fake_ensure_deps), \
             patch.object(WT_Launcher.messagebox, "showinfo", side_effect=lambda *a, **kw: info_calls.append(a)), \
             patch.object(WT_Launcher.subprocess, "Popen", side_effect=lambda *a, **kw: popen_calls.append((a, kw))):
            t0 = time.perf_counter()
            app.open_wt_agent()
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.5)
            self.assertTrue(app._agent_launching)
            self.assertEqual(popen_calls, [])

            # 加载中不可重入
            app.open_wt_agent()
            self.assertEqual(len(dep_calls), 1)
            self.assertEqual(len(info_calls), 1)
            self.assertEqual(info_calls[0][0], "请稍候")

            # 释放依赖检查并 pump 到完成
            done = self._pump(
                lambda: not app._agent_launching and len(popen_calls) == 1,
                on_loop_start=gate.set,
            )
            self.assertTrue(done)
            self.assertFalse(app._agent_launching)
            self.assertEqual(len(popen_calls), 1)
            self.assertTrue(
                any("已启动 WT AI Agent" in msg for _tag, msg in app._logs),
                f"未记录启动成功日志: {app._logs}",
            )

    def test_stop_task_monitor_service_pid_nonblocking_and_exact_taskkill(self):
        app = self._make_app()
        events = []

        class _FakeProc:
            pid = 43210

            def __init__(self):
                self.killed = False

            def poll(self):
                return 0 if self.killed else None

            def kill(self):
                self.killed = True
                events.append("proc.kill")

        fake_proc = _FakeProc()
        app._task_server_process = fake_proc
        run_calls = []

        def fake_run(cmd, **kwargs):
            run_calls.append((cmd, kwargs))
            time.sleep(0.6)
            fake_proc.killed = True
            events.append("subprocess.run.done")
            return subprocess.CompletedProcess(cmd, 0)

        with patch.object(WT_Launcher.subprocess, "run", side_effect=fake_run), \
             patch.object(
                 WT_Launcher.messagebox,
                 "showinfo",
                 side_effect=lambda *a, **kw: events.append(("showinfo", a)),
             ):
            t0 = time.perf_counter()
            app.stop_task_monitor_service("task")
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.3)
            self.assertTrue(app._service_stopping.get("task"))
            # 此时还没完成，showinfo 不得提前触发
            self.assertFalse(any(isinstance(e, tuple) and e[0] == "showinfo" for e in events))

            # 重入守卫：停止中再次点击弹「正在停止…」而不重复起 taskkill
            app.stop_task_monitor_service("task")
            self.assertEqual(len(run_calls), 1)

            done = self._pump(lambda: not app._service_stopping.get("task", False))
            self.assertTrue(done)
            self.assertIsNone(app._task_server_process)
            self.assertEqual(
                run_calls[0][0],
                ["taskkill", "/F", "/T", "/PID", "43210"],
            )
            # showinfo 必须在 subprocess.run 完成之后才出现
            run_idx = events.index("subprocess.run.done")
            info_indices = [
                i for i, e in enumerate(events)
                if isinstance(e, tuple) and e[0] == "showinfo" and e[1][0] != "正在停止…"
            ]
            self.assertEqual(len(info_indices), 1)
            self.assertGreater(info_indices[0], run_idx)

    def test_stop_task_monitor_service_port_branch(self):
        app = self._make_app()
        info_calls = []
        gate = threading.Event()

        def fake_kill_by_port(_port):
            gate.wait(timeout=3.0)
            return 2

        with patch.object(WT_Launcher.wt_queue_selfcheck, "_kill_by_port", side_effect=fake_kill_by_port) as mock_kill, \
             patch.object(
                 WT_Launcher.messagebox,
                 "showinfo",
                 side_effect=lambda *a, **kw: info_calls.append(a),
             ):
            app.stop_task_monitor_service("monitor")
            done = self._pump(
                lambda: not app._service_stopping.get("monitor", False),
                on_loop_start=gate.set,
            )
            self.assertTrue(done)
            mock_kill.assert_called_once_with(WT_Launcher.SERVER_MONITOR_PORT)
            self.assertTrue(
                any("按端口" in msg and "清理了 2 个" in msg for _tag, msg in app._logs),
                f"未记录按端口清理日志: {app._logs}",
            )
            self.assertEqual(len(info_calls), 1)
            self.assertIn("已释放端口", info_calls[0][1])


if __name__ == "__main__":
    unittest.main()
