# encoding: utf-8
"""统一消息对话框（PySide6）：可读字号 + 摘要/更多信息。

PySide6 工具（批量导入、资料库、全链构建弹窗、任务队列）原先直接调用
``QMessageBox.information/warning/critical/question``，长文本会撑成一个又小又挤的
原生消息框。本模块提供两种用法：

1. 新代码直接调用 :func:`show_message`，得到与 Tk 主控台一致的观感；
2. 存量代码无需改动——在应用启动时调用 :func:`install`，把 ``QMessageBox`` 的四个
   静态方法替换为包装器：短消息仍走原生框（但由全局样式表放大字号/间距），长消息
   自动改走「摘要 + 更多信息」对话框。返回值与 Qt 的 ``StandardButton`` 一致。

设置环境变量 ``WT_NATIVE_MSGBOX=1`` 可完全关闭包装（排查原生行为时使用）。
"""

from __future__ import annotations

import os
from typing import Any, Optional

import wt_msgbox
import wt_theme_qt as _qt_theme

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import (
        QApplication,
        QDialog,
        QHBoxLayout,
        QLabel,
        QMessageBox,
        QPushButton,
        QTextBrowser,
        QVBoxLayout,
    )
    _HAS_PYSIDE6 = True
except Exception:  # pragma: no cover - 无 PySide6 环境
    _HAS_PYSIDE6 = False
    QDialog = object  # type: ignore[assignment,misc]


_KIND_LABEL = {
    "info": "提示",
    "warning": "警告",
    "error": "错误",
    "question": "确认",
}

_KIND_BADGE = {
    "info": ("i", "#1565c0"),
    "warning": ("!", "#d48806"),
    "error": ("×", "#c62828"),
    "question": ("?", "#1565c0"),
}

# 追加到 QApplication 的样式：原生 QMessageBox 也获得可读字号与按钮尺寸。
_QMSGBOX_QSS = """
QMessageBox {
    background-color: #ffffff;
}
QMessageBox QLabel {
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
    color: #262626;
    min-width: 320px;
}
QMessageBox QPushButton {
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
    min-width: 88px;
    min-height: 32px;
    padding: 2px 14px;
}
"""

_ORIGINALS: dict[str, Any] = {}
_STYLE_APPLIED = False


def is_available() -> bool:
    return _HAS_PYSIDE6 and _qt_theme.is_qt_available()


def _ensure_style() -> None:
    """把放大字号的消息框样式并入应用样式表（只做一次）。"""
    global _STYLE_APPLIED
    if _STYLE_APPLIED:
        return
    app = QApplication.instance()
    if app is None:
        return
    app.setStyleSheet((app.styleSheet() or "") + "\n" + _QMSGBOX_QSS)
    _STYLE_APPLIED = True


class MessageDialogQt(QDialog):
    """摘要优先、可展开全文的模态消息框。"""

    def __init__(self, parent, kind: str, title: str, message: str,
                 buttons: list[tuple[str, Any]], default: Any,
                 theme: Optional[dict] = None) -> None:
        super().__init__(_qt_theme.qt_parent_or_none(parent))
        self.result_value = buttons[0][1] if buttons else True
        self._default = default
        # 关闭窗口 / Esc 等价于“取消”：取最后一个非默认按钮（是/否 → 否；确定/取消 → 取消）。
        values = [value for _label, value in buttons] or [True]
        self._cancel = next((v for v in reversed(values) if v != default), values[0])
        self._summary, self._detail = wt_msgbox.split_message(message)
        if not self._summary and self._detail:
            self._summary = self._detail.split("\n", 1)[0][:260]

        self.setWindowTitle(str(title or _KIND_LABEL.get(kind, "提示")))
        self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(theme))
        self.setModal(True)
        self.setMinimumWidth(460)

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 16)
        root.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(12)
        badge_text, badge_color = _KIND_BADGE.get(kind, _KIND_BADGE["info"])
        badge = QLabel(badge_text, self)
        badge.setAlignment(Qt.AlignCenter)
        badge.setFixedSize(34, 34)
        badge.setStyleSheet(
            "border-radius: 17px; background: %s; color: #ffffff;"
            " font-size: 18px; font-weight: 700;" % badge_color)
        head.addWidget(badge, 0, Qt.AlignTop)

        headline = QLabel(_KIND_LABEL.get(kind, "提示"), self)
        headline.setStyleSheet("font-size: 15px; font-weight: 700; color: #1f1f1f;")
        headline.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        head.addWidget(headline, 1)
        root.addLayout(head)

        summary = QLabel(self._summary, self)
        summary.setWordWrap(True)
        summary.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        summary.setStyleSheet("font-size: 13px; color: #333333;")
        root.addWidget(summary)

        self._browser = QTextBrowser(self)
        self._browser.setPlainText(self._detail)
        self._browser.setStyleSheet(
            "QTextBrowser { background: #f7f8fa; border: 0; padding: 8px;"
            " font-family: 'Microsoft YaHei UI', 'Segoe UI', sans-serif;"
            " font-size: 12px; color: #262626; }")
        self._browser.setMinimumHeight(180)
        self._browser.hide()
        root.addWidget(self._browser, 1)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        self._copy_btn = QPushButton("复制", self)
        self._copy_btn.clicked.connect(self._copy)
        footer.addWidget(self._copy_btn)
        footer.addStretch(1)

        self._more_btn = None
        if self._detail:
            self._more_btn = QPushButton("更多信息 ▾", self)
            self._more_btn.setCheckable(True)
            self._more_btn.toggled.connect(self._toggle_detail)
            footer.addWidget(self._more_btn)

        for label, value in buttons:
            btn = QPushButton(label, self)
            if value == default:
                btn.setDefault(True)
                btn.setFocus()
            btn.clicked.connect(lambda _checked=False, v=value: self._finish(v))
            footer.addWidget(btn)
        root.addLayout(footer)

        self.adjustSize()
        self.resize(max(self.width(), 520), self.sizeHint().height())

    def _toggle_detail(self, expanded: bool) -> None:
        self._browser.setVisible(bool(expanded))
        self._more_btn.setText("收起 ▴" if expanded else "更多信息 ▾")
        if expanded:
            self.resize(max(self.width(), 680), 560)
        else:
            self.resize(self.width(), self.sizeHint().height())

    def _copy(self) -> None:
        text = self._summary if not self._detail else (self._summary + "\n\n" + self._detail)
        QApplication.clipboard().setText(text)
        self._copy_btn.setText("已复制")
        self._copy_btn.setEnabled(False)
        from PySide6.QtCore import QTimer
        QTimer.singleShot(1200, self._restore_copy)

    def _restore_copy(self) -> None:
        self._copy_btn.setText("复制")
        self._copy_btn.setEnabled(True)

    def _finish(self, value: Any) -> None:
        self.result_value = value
        self.accept()

    def reject(self) -> None:
        self.result_value = self._cancel
        super().reject()

    def exec_value(self) -> Any:
        self.exec()
        return self.result_value


def show_message(parent, kind: str, title: str, message: str,
                 *, buttons=("确定",), theme: Optional[dict] = None) -> Any:
    """直接弹出消息框，返回所选按钮对应的值（默认返回 ``True``）。"""
    if not is_available():
        raise RuntimeError("PySide6 不可用")
    _ensure_style()
    pairs = [(str(label), True if idx == 0 else False) for idx, label in enumerate(buttons)]
    dlg = MessageDialogQt(parent, kind, title, message, pairs, True, theme)
    return dlg.exec_value()


# -- QMessageBox 包装 ---------------------------------------------------------


def _button_spec(buttons) -> tuple[list[tuple[str, Any]], Any]:
    """把 Qt 的按钮组合翻译成（中文标签, 返回值）列表。"""
    SB = QMessageBox.StandardButton
    if buttons is None:
        buttons = SB.Ok
    has_yes = bool(buttons & SB.Yes)
    has_no = bool(buttons & SB.No)
    has_cancel = bool(buttons & SB.Cancel)
    has_retry = bool(buttons & SB.Retry)
    has_discard = bool(buttons & SB.Discard)

    spec: list[tuple[str, Any]] = []
    if has_yes:
        spec.append(("是", SB.Yes))
        if has_no:
            spec.append(("否", SB.No))
        if has_cancel:
            spec.append(("取消", SB.Cancel))
        return spec, SB.Yes
    if has_retry:
        spec.append(("重试", SB.Retry))
        if has_cancel:
            spec.append(("取消", SB.Cancel))
        return spec, SB.Retry
    if has_discard:
        spec.append(("不保存", SB.Discard))
        if has_cancel:
            spec.append(("取消", SB.Cancel))
        return spec, SB.Discard
    spec.append(("确定", SB.Ok))
    if has_cancel:
        spec.append(("取消", SB.Cancel))
        return spec, SB.Ok
    return spec, SB.Ok


def _wrap(kind: str, original, default_button: Any):
    def _call_native(parent, title, text, buttons, default_button_value):
        # QMessageBox 的静态方法是重载签名：显式传 buttons=None / NoButton 会匹配
        # 不到任何重载（PySide6 报 "wrong (missing signature)"），异常还会让调用方
        # 在「弹错误框」这一步二次崩溃。只转发调用方真正给出的参数。
        args: list[Any] = [parent, title, text]
        if buttons is not None:
            args.append(buttons)
            if default_button_value not in (None, 0):
                args.append(default_button_value)
        return original(*args)

    def _dialog(parent, title, text, buttons=None, defaultButton=default_button):
        # 测试或排查时可用环境变量强制走原生实现。
        if os.environ.get("WT_NATIVE_MSGBOX") == "1":
            return _call_native(parent, title, text, buttons, defaultButton)
        if not is_available():
            return _call_native(parent, title, text, buttons, defaultButton)
        _summary, detail = wt_msgbox.split_message(str(text or ""))
        if not detail:
            # 短消息沿用原生消息框（已由样式表放大字号和按钮），语义与 Qt 完全一致。
            _ensure_style()
            return _call_native(parent, title, text, buttons, defaultButton)
        spec, fallback = _button_spec(buttons)
        values = [value for _label, value in spec]
        default = defaultButton if defaultButton in values else fallback
        dlg = MessageDialogQt(parent, kind, title, str(text or ""), spec, default)
        return dlg.exec_value()

    return _dialog


def install() -> None:
    """把 QMessageBox 的四个常用静态方法替换为可读性包装（幂等）。"""
    if not is_available() or _ORIGINALS:
        return
    SB = QMessageBox.StandardButton
    targets = {
        "information": ("info", SB.Ok),
        "warning": ("warning", SB.Ok),
        "critical": ("error", SB.Ok),
        "question": ("question", SB.Yes),
    }
    for name, (kind, default) in targets.items():
        original = getattr(QMessageBox, name)
        _ORIGINALS[name] = original
        # Shiboken 类只接受普通函数赋值；以类属性方式访问时不会绑定 self。
        setattr(QMessageBox, name, _wrap(kind, original, default))
    _ensure_style()


def uninstall() -> None:
    for name, original in list(_ORIGINALS.items()):
        setattr(QMessageBox, name, original)
    _ORIGINALS.clear()
