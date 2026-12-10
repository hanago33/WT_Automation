# encoding: utf-8
"""WT Automation 统一 PySide6 主题与 Tk 宿主桥接工具。

设计目标
--------
1. 与 `wt_theme.PALETTE` 保持 1:1 视觉对齐（Slate 浅色现代底色 `#f8fafc`、
   纯白卡片 `#ffffff`、科技蓝主色 `#2563eb`、柔和边框 `#e2e8f0`、
   `Microsoft YaHei UI` 字体），确保迁到 PySide6 的弹窗与主控台风格统一、
   不突兀。
2. 提供安全的 PySide6 可用性探测与 `QApplication` 懒初始化；缺失 PySide6 时
   导入不报错，由调用方平滑回退到现有 Tk 实现。
3. 提供 Tk 宿主下的事件泵与模态辅助，保证从 Tkinter 主循环拉起的 Qt 弹窗
   不卡死、可正常响应重绘与输入。
"""
from __future__ import annotations

import sys
from typing import Any, Callable, Optional

import wt_theme

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDialog, QWidget
    _HAS_PYSIDE6 = True
    _PYSIDE6_IMPORT_ERROR = ""
except Exception as exc:  # pragma: no cover - 无 PySide6 环境
    _HAS_PYSIDE6 = False
    _PYSIDE6_IMPORT_ERROR = str(exc)
    Qt = None  # type: ignore[assignment]
    QApplication = None  # type: ignore[assignment]
    QDialog = object  # type: ignore[assignment,misc]
    QWidget = object  # type: ignore[assignment,misc]


def is_qt_available() -> bool:
    """返回 PySide6 是否可用。"""
    return _HAS_PYSIDE6


def qt_import_error() -> str:
    """返回 PySide6 导入失败原因（可用时为空字符串）。"""
    return _PYSIDE6_IMPORT_ERROR


def ensure_qapplication() -> "QApplication":
    """获取或创建全局唯一 QApplication 实例。"""
    if not _HAS_PYSIDE6:
        raise RuntimeError(f"PySide6 不可用：{_PYSIDE6_IMPORT_ERROR}")
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1] or ["wt_automation"])
    _install_msgbox_wrapper()
    return app


_MSGBOX_WRAPPER_READY = False


def _install_msgbox_wrapper() -> None:
    """为 QMessageBox 装上可读性包装（只做一次，失败不影响业务）。"""
    global _MSGBOX_WRAPPER_READY
    if _MSGBOX_WRAPPER_READY:
        return
    _MSGBOX_WRAPPER_READY = True
    try:
        import wt_msgbox_qt
        wt_msgbox_qt.install()
    except Exception:  # noqa: BLE001 —— 包装失败时继续用原生消息框
        pass


def resolve_palette(theme: Optional[dict] = None) -> dict:
    """合并传入主题与 `wt_theme.PALETTE`，确保所有设计令牌齐全。"""
    base = dict(wt_theme.PALETTE)
    if isinstance(theme, dict):
        for k, v in theme.items():
            if v is not None and str(v).strip():
                base[k] = str(v).strip()
    return base


def build_light_dialog_stylesheet(theme: Optional[dict] = None) -> str:
    """生成与主控台完全一致的 Slate 浅色现代 QSS 样式表。"""
    p = resolve_palette(theme)
    return f"""
        QDialog {{
            background-color: {p["bg"]};
            color: {p["text"]};
            font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
            font-size: 12px;
        }}
        QLabel {{
            color: {p["text"]};
            background: transparent;
        }}
        QLabel[role="title"] {{
            font-size: 15px;
            font-weight: 700;
            color: {p["text"]};
        }}
        QLabel[role="muted"] {{
            color: {p["muted"]};
            font-size: 11px;
        }}
        QLabel[role="fieldLabel"] {{
            color: {p["text"]};
            font-weight: 600;
            font-size: 12px;
        }}
        QFrame[role="card"] {{
            background-color: {p["card"]};
            border: 1px solid {p["border"]};
            border-radius: 6px;
        }}
        QLineEdit, QPlainTextEdit, QTextEdit, QComboBox {{
            background-color: {p["surface"]};
            color: {p["text"]};
            border: 1px solid {p["border_dark"]};
            border-radius: 4px;
            padding: 5px 8px;
            selection-background-color: {p["primary_soft"]};
            selection-color: {p["text"]};
        }}
        QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QComboBox:focus {{
            border: 1px solid {p["border_focus"]};
        }}
        QLineEdit:disabled {{
            background-color: {p["toolbar"]};
            color: {p["text_disabled"]};
        }}
        QCheckBox, QRadioButton {{
            color: {p["text"]};
            spacing: 6px;
            padding: 2px 0px;
        }}
        QPushButton {{
            background-color: {p["secondary"]};
            color: {p["text"]};
            border: 1px solid {p["border_dark"]};
            border-radius: 4px;
            padding: 6px 14px;
            font-weight: 500;
        }}
        QPushButton:hover {{
            background-color: {p["secondary_hover"]};
        }}
        QPushButton:pressed {{
            background-color: {p["secondary_active"]};
        }}
        QPushButton[role="primary"] {{
            background-color: {p["primary"]};
            color: #ffffff;
            border: 1px solid {p["primary"]};
            font-weight: 600;
        }}
        QPushButton[role="primary"]:hover {{
            background-color: {p["primary_hover"]};
        }}
        QPushButton[role="primary"]:pressed {{
            background-color: {p["primary_active"]};
        }}
        QPushButton[role="danger"] {{
            background-color: {p["danger"]};
            color: #ffffff;
            border: 1px solid {p["danger"]};
            font-weight: 600;
        }}
        QPushButton[role="danger"]:hover {{
            background-color: {p["danger_hover"]};
        }}
        QPushButton[role="danger"]:disabled {{
            background-color: {p["toolbar"]};
            color: {p["text_disabled"]};
            border: 1px solid {p["border"]};
            font-weight: 500;
        }}
        QPushButton:disabled {{
            background-color: {p["toolbar"]};
            color: {p["text_disabled"]};
            border: 1px solid {p["border"]};
        }}
        QTabWidget::pane {{
            background-color: {p["card"]};
            border: 1px solid {p["border"]};
            border-radius: 6px;
            top: -1px;
        }}
        QTabBar::tab {{
            background-color: {p["toolbar"]};
            color: {p["text_secondary"]};
            border: 1px solid {p["border"]};
            border-bottom: none;
            border-top-left-radius: 6px;
            border-top-right-radius: 6px;
            padding: 8px 16px;
            margin-right: 4px;
            font-weight: 600;
        }}
        QTabBar::tab:selected {{
            background-color: {p["card"]};
            color: {p["primary"]};
            border-bottom: 2px solid {p["primary"]};
        }}
        QTabBar::tab:hover:!selected {{
            background-color: {p["secondary_hover"]};
        }}
        QTableWidget {{
            background-color: {p["surface"]};
            alternate-background-color: {p["panel_soft"]};
            color: {p["text"]};
            gridline-color: {p["border"]};
            border: 1px solid {p["border"]};
            border-radius: 4px;
            selection-background-color: {p["primary_soft"]};
            selection-color: {p["text"]};
        }}
        QHeaderView::section {{
            background-color: {p["toolbar"]};
            color: {p["text_secondary"]};
            border: none;
            border-right: 1px solid {p["border"]};
            border-bottom: 1px solid {p["border_dark"]};
            padding: 6px 8px;
            font-weight: 700;
        }}
        QProgressBar {{
            background-color: {p["toolbar"]};
            border: 1px solid {p["border"]};
            border-radius: 4px;
            text-align: center;
            color: {p["text"]};
            font-weight: 600;
            min-height: 18px;
        }}
        QProgressBar::chunk {{
            background-color: {p["primary"]};
            border-radius: 3px;
        }}
        QGroupBox {{
            background-color: {p["card"]};
            border: 1px solid {p["border"]};
            border-radius: 6px;
            margin-top: 10px;
            padding-top: 10px;
            font-weight: 700;
            color: {p["text"]};
        }}
        QGroupBox::title {{
            subcontrol-origin: margin;
            left: 12px;
            padding: 0 6px;
            color: {p["primary_text"]};
        }}
    """


def qt_parent_or_none(parent: Any) -> Optional["QWidget"]:
    """若 parent 是 QWidget 则返回它，否则（如 Tk 控件）返回 None。"""
    if _HAS_PYSIDE6 and isinstance(parent, QWidget):
        return parent
    return None


def start_tk_event_pump(tk_parent: Any, app: "QApplication",
                        is_alive: Callable[[], bool],
                        on_parent_gone: Optional[Callable[[], None]] = None):
    """在 Tk 主循环下为非模态 Qt 窗口提供轻量事件泵。"""
    if tk_parent is None or isinstance(tk_parent, QWidget):
        return None
    if not hasattr(tk_parent, "after"):
        return None
    state = {"id": None}

    def _pump():
        if not is_alive():
            state["id"] = None
            return
        try:
            if hasattr(tk_parent, "winfo_exists") and not tk_parent.winfo_exists():
                if on_parent_gone is not None:
                    on_parent_gone()
                state["id"] = None
                return
            app.processEvents()
            state["id"] = tk_parent.after(30, _pump)
        except Exception:  # noqa: BLE001
            state["id"] = None

    try:
        state["id"] = tk_parent.after(30, _pump)
    except Exception:  # noqa: BLE001
        return None
    return state
