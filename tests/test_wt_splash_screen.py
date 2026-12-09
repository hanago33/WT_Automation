# encoding: utf-8
"""WT Automation 开屏动画回归守卫。

迁移自 MicroSitingDecisionAnalyst/tests/test_splash_screen.py，按 WT 的入口
形态（根目录脚本 + --splash-ipc 子进程）与本地化文案调整。
"""
import ast
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import wt_splash_ipc as IPC

try:
    from PySide6.QtCore import Qt, QPointF
    from PySide6.QtGui import QKeyEvent, QMouseEvent, QPixmap, QPainter
    from PySide6.QtWidgets import QApplication, QWidget
    import wt_splash_screen as SP
    from wt_splash_screen import WTSplashScreen
    _QT_OK = True
except Exception:  # noqa: BLE001
    _QT_OK = False
    SP = None
    WTSplashScreen = None

pytestmark = pytest.mark.skipif(not _QT_OK, reason="PySide6 不可用")


@pytest.fixture
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_wt_splash_init_and_properties(qapp):
    splash = WTSplashScreen()
    assert splash.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert splash.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    assert splash.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert splash.timeline is not None
    assert splash.fade_out_anim is not None
    assert splash.width() == WTSplashScreen.CARD_W + WTSplashScreen.SHADOW_MARGIN * 2


def test_wt_splash_render_cycle(qapp):
    """五个进度点完整走一遍绘制管线，几何/文案插值不得抛异常。"""
    splash = WTSplashScreen()
    pix = QPixmap(splash.size())
    pix.fill()
    painter = QPainter(pix)
    card = splash.rect().adjusted(
        splash.SHADOW_MARGIN, splash.SHADOW_MARGIN,
        -splash.SHADOW_MARGIN, -splash.SHADOW_MARGIN,
    )
    stage_center = QPointF(card.center().x(), card.top() + 194)

    for progress in (0.0, 0.25, 0.5, 0.75, 1.0):
        splash._progress = progress
        splash._rotor_angle = progress * 300.0
        splash._draw_safe_drop_shadow(painter, card)
        splash._draw_card_background(painter, card)
        splash._draw_core_stage(painter, stage_center, progress)
        splash._draw_brand_header(painter, card, progress)
        splash._draw_footer_and_titles(painter, card, progress)

    painter.end()


def test_wt_splash_stage_text_localized():
    texts = [WTSplashScreen._get_stage_status_text(p) for p in (0.1, 0.4, 0.7, 0.9)]
    assert "录制步骤" in texts[0] and "流程定义" in texts[0]
    assert "控件索引" in texts[1] and "图像模板" in texts[1]
    assert "任务入队" in texts[2] and "计算门" in texts[2]
    assert "自动化执行引擎" in texts[3]
    assert all("中车" not in t and "复兴号" not in t for t in texts)


def test_wt_splash_finish_transition(qapp):
    splash = WTSplashScreen()
    target = QWidget()
    done = []
    splash.animation_finished.connect(lambda: done.append(True))

    splash.finish(target)
    splash._emit_and_close()

    assert target.isVisible() or done == [True]
    assert done == [True]


def test_wt_splash_skip_events(qapp):
    splash = WTSplashScreen()
    splash.finish(QWidget())
    splash.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape,
                                   Qt.KeyboardModifier.NoModifier))
    assert splash._is_closing is True

    splash2 = WTSplashScreen()
    splash2.mousePressEvent(QMouseEvent(
        QMouseEvent.Type.MouseButtonPress, QPointF(50.0, 50.0), QPointF(50.0, 50.0),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    ))
    assert splash2._is_closing is True


def test_wt_splash_wait_mode_blocks_skip_until_flag_exists(qapp, tmp_path):
    """等待模式下未就绪前 Esc/鼠标不得跳过，创建 ready 标记后立即可跳过。"""
    flag = tmp_path / ".wt_splash_ready"
    splash = WTSplashScreen()
    splash._wait_for_flag = True
    splash._ready_flag_path = str(flag)
    splash._progress = 0.95

    esc = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape,
                    Qt.KeyboardModifier.NoModifier)
    click = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress, QPointF(50.0, 50.0), QPointF(50.0, 50.0),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    space = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Space,
                      Qt.KeyboardModifier.NoModifier)

    splash.keyPressEvent(esc)
    assert splash._is_closing is False
    splash.mousePressEvent(click)
    assert splash._is_closing is False
    assert splash._wait_hint_until > time.monotonic()

    splash.keyPressEvent(space)
    assert splash._is_closing is False
    assert splash._progress == 0.0

    flag.touch()
    splash.keyPressEvent(esc)
    assert splash._is_closing is True

    splash2 = WTSplashScreen()
    splash2._wait_for_flag = True
    splash2._ready_flag_path = str(flag)
    splash2.mousePressEvent(click)
    assert splash2._is_closing is True

    splash3 = WTSplashScreen()
    splash3._wait_for_flag = True
    splash3._ready_flag_path = str(flag)
    splash3.keyPressEvent(space)
    assert splash3._is_closing is True


def test_splash_module_imports_time_for_ipc():
    """run_splash_ipc 依赖 time.monotonic()；缺失 import 会让子进程秒退。"""
    assert hasattr(SP, "time")
    assert callable(SP.run_splash_ipc)
    assert not hasattr(SP, "start_splash_process")
    assert not hasattr(SP, "finish_splash_process")
    assert not hasattr(SP, "_splash_flag_path")


def test_splash_ipc_does_not_import_pyside6():
    """父进程导入 wt_splash_ipc 零 Qt 开销，且源码不含 PySide6 导入。"""
    source = (ROOT / "wt_splash_ipc.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("PySide6")
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("PySide6")

    proc = subprocess.run(
        [sys.executable, "-c", "import wt_splash_ipc, sys; print('PySide6' in sys.modules)"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert proc.stdout.strip() == "False"


def test_start_splash_process_can_be_disabled(tmp_path):
    proc, flag = IPC.start_splash_process(str(tmp_path), enabled=False)
    assert proc is None
    assert flag is None
    IPC.finish_splash_process(proc, flag)


def test_ipc_splash_process_does_not_die_immediately(tmp_path):
    """以 --splash-ipc 子进程方式启动动画，必须存活并在置位后退出。"""
    flag = tmp_path / ".wt_splash_ready"
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"

    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "WT_Launcher.py"), "--splash-ipc", str(flag)],
        cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    try:
        time.sleep(1.5)
        assert proc.poll() is None, (
            "动画子进程 1.5s 内即退出（code={}）：{}".format(
                proc.returncode,
                (proc.stderr.read() or b"").decode("utf-8", "replace")[:400],
            )
        )
        flag.touch()
        proc.wait(timeout=12)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


def test_launcher_entry_supports_frozen_splash_ipc():
    """打包模式的 exe 也必须通过 WT_Launcher.py 的 --splash-ipc 入口起动画。"""
    source = (ROOT / "WT_Launcher.py").read_text(encoding="utf-8")
    assert '"--splash-ipc" in sys.argv' in source.replace("'", '"')
    assert "run_splash_ipc" in source
    assert "start_splash_process" in source
    assert "from wt_splash_ipc import start_splash_process, finish_splash_process" in source
    assert "from wt_splash_screen import start_splash_process" not in source
    assert "--no-splash" in source

    import make_release
    assert "wt_splash_ipc.py" in make_release.CORE_RUNTIME_FILES
