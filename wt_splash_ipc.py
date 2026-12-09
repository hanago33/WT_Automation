# encoding: utf-8
"""开屏动画子进程 IPC 管理辅助（零 Qt 依赖）。

供父进程（WT_Launcher.main）在构建 Tk 界面前快速拉起开屏子进程，
仅依赖 Python 标准库，避免父进程加载 PySide6 带来约 400ms 启动开销。
"""
from __future__ import annotations

import os
import sys
import time


def _splash_flag_path(root_dir: str) -> str:
    return os.path.join(root_dir, "logs", ".wt_splash_ready")


def start_splash_process(root_dir: str, enabled: bool = True) -> tuple[object, str]:
    """启动开屏子进程，返回 (进程对象或 None, 标记文件路径或 None)。"""
    if not enabled:
        return None, None
    import importlib.util
    import subprocess

    try:  # PySide6 在 WT 项目里是可选依赖，缺失时静默跳过动画（find_spec 不加载 Qt）
        if importlib.util.find_spec("PySide6") is None:
            return None, None
    except Exception:  # noqa: BLE001
        return None, None

    flag = _splash_flag_path(root_dir)
    try:
        if os.path.exists(flag):
            os.remove(flag)
        os.makedirs(os.path.dirname(flag), exist_ok=True)
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--splash-ipc", flag]
        else:
            cmd = [sys.executable, os.path.join(root_dir, "WT_Launcher.py"),
                   "--splash-ipc", flag]
        proc = subprocess.Popen(
            cmd, cwd=root_dir,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return proc, flag
    except Exception:  # noqa: BLE001 - 开屏失败不应阻止主界面
        return None, None


def finish_splash_process(proc, flag_path) -> None:
    """通知开屏进程淡出，并做 8 秒兜底（避免动画进程异常拖住主界面）。"""
    if not flag_path:
        return
    from pathlib import Path

    try:
        Path(flag_path).touch()
    except Exception:  # noqa: BLE001 - 标记失败时靠下面的超时兜底
        pass
    if proc is None:
        return
    deadline = time.monotonic() + 8.0
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.015)
    if proc.poll() is None:
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        if os.path.exists(flag_path):
            os.remove(flag_path)
    except Exception:  # noqa: BLE001
        pass
