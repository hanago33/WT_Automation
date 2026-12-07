# encoding: utf-8
"""WT Automation 全链构建相关弹窗（PySide6 版）。

与 `wt_theme_qt.py` 协同，严格沿用主控台 `wt_theme.PALETTE` 的 Slate 浅色现代风格，
确保界面美观统一且不突兀；所有弹窗均通过纯数据/回调与主控台解耦，保持业务
校验与返回契约 100% 一致。
"""
from __future__ import annotations

import os
from typing import Any, Callable, Optional

import wt_theme_qt as _qt_theme

try:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QFont, QKeySequence, QShortcut
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QDialog,
        QFileDialog,
        QFrame,
        QGridLayout,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QMessageBox,
        QPlainTextEdit,
        QPushButton,
        QRadioButton,
        QVBoxLayout,
        QWidget,
    )
    _HAS_PYSIDE6 = True
except Exception:  # pragma: no cover - 无 PySide6 环境
    _HAS_PYSIDE6 = False
    QDialog = object  # type: ignore[assignment,misc]


def is_qt_available() -> bool:
    return _HAS_PYSIDE6 and _qt_theme.is_qt_available()


# ── 1. 只读文本报告弹窗 ───────────────────────────────────────────────────────
class TextReportDialogQt(QDialog):
    """全链构建/参数校验等只读文本报告弹窗（PySide6）。"""

    def __init__(self, parent, title: str, summary_text: str, detail_text: str,
                 theme: Optional[dict] = None) -> None:
        _qt_theme.ensure_qapplication()
        super().__init__(_qt_theme.qt_parent_or_none(parent))
        self.setWindowTitle(str(title or "报告"))
        self.resize(860, 640)
        self.setMinimumSize(720, 520)
        self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(theme))
        self._detail_text = str(detail_text or "")

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        lbl_title = QLabel(str(title or "报告"), self)
        lbl_title.setProperty("role", "title")
        lbl_title.setWordWrap(True)
        root.addWidget(lbl_title)

        if str(summary_text or "").strip():
            lbl_sum = QLabel(str(summary_text), self)
            lbl_sum.setProperty("role", "muted")
            lbl_sum.setWordWrap(True)
            root.addWidget(lbl_sum)

        card = QFrame(self)
        card.setProperty("role", "card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(8, 8, 8, 8)

        self._editor = QPlainTextEdit(card)
        self._editor.setReadOnly(True)
        self._editor.setFont(QFont("Consolas", 10))
        self._editor.setPlainText(self._detail_text)
        card_layout.addWidget(self._editor, 1)
        root.addWidget(card, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._copy_hint = QLabel("", self)
        self._copy_hint.setProperty("role", "muted")
        btn_row.addWidget(self._copy_hint)
        btn_row.addStretch(1)

        btn_copy = QPushButton("复制全文", self)
        btn_copy.clicked.connect(self._copy_all)
        btn_row.addWidget(btn_copy)

        btn_close = QPushButton("关闭", self)
        btn_close.setProperty("role", "primary")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        root.addLayout(btn_row)

        # 两步式连接：旧版 PySide6 不支持构造参数 activated=，
        # 两步写法在所有 6.x 上都可用。
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.activated.connect(self.reject)

    def _copy_all(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._detail_text)
        self._copy_hint.setText("已复制到剪贴板")


def open_text_report_qt(parent, title: str, summary_text: str,
                        detail_text: str, theme: Optional[dict] = None) -> int:
    dlg = TextReportDialogQt(parent, title, summary_text, detail_text, theme=theme)
    return dlg.exec()


# ── 2. 主库写入危险操作确认弹窗 ───────────────────────────────────────────────
class DangerConfirmDialogQt(QDialog):
    """生产主库写入危险操作确认模态对话框（PySide6）。"""

    def __init__(self, parent, db_name: str, detail: Optional[str] = None,
                 note: str = "", title: str = "确认写入主库",
                 theme: Optional[dict] = None) -> None:
        _qt_theme.ensure_qapplication()
        super().__init__(_qt_theme.qt_parent_or_none(parent))
        self.db_name = str(db_name or "").strip()
        self.detail = str(detail or "").strip()
        self.note = str(note or "").strip()
        self.result = False

        palette = _qt_theme.resolve_palette(theme)
        self.setWindowTitle(str(title or "确认写入主库"))
        self.setMinimumWidth(460)
        self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(palette))

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 头部危险警示条（沿用 Tk 版语义，与主控台红色一致）
        header = QWidget(self)
        header.setStyleSheet(f"background-color: {palette['danger']};")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(18, 12, 18, 12)
        hdr_lbl = QLabel("⚠ 高危操作：确认写入生产主库", header)
        hdr_lbl.setStyleSheet("color: #ffffff; font-size: 14px; font-weight: 700;")
        header_layout.addWidget(hdr_lbl)
        root.addWidget(header)

        body = QWidget(self)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(20, 16, 20, 16)
        body_layout.setSpacing(10)

        db_box = QFrame(body)
        db_box.setStyleSheet(
            f"background-color: {palette.get('card_hover', '#f1f5f9')};"
            f"border: 1px solid {palette['border']}; border-radius: 5px;"
        )
        db_box_layout = QHBoxLayout(db_box)
        db_box_layout.setContentsMargins(12, 8, 12, 8)
        db_lbl = QLabel(f"目标数据库: {self.db_name} (MUP 生产主库)", db_box)
        db_lbl.setStyleSheet(f"color: {palette['danger']}; font-weight: 700;")
        db_box_layout.addWidget(db_lbl)
        body_layout.addWidget(db_box)

        if self.detail:
            det_lbl = QLabel(self.detail, body)
            det_lbl.setWordWrap(True)
            body_layout.addWidget(det_lbl)

        if self.note:
            note_lbl = QLabel(self.note, body)
            note_lbl.setProperty("role", "muted")
            note_lbl.setWordWrap(True)
            body_layout.addWidget(note_lbl)

        prompt_lbl = QLabel(f"确认请在下方输入库名「{self.db_name}」：", body)
        prompt_lbl.setProperty("role", "fieldLabel")
        body_layout.addWidget(prompt_lbl)

        self._entry = QLineEdit(body)
        self._entry.setFont(QFont("Consolas", 10))
        self._entry.setPlaceholderText(self.db_name)
        self._entry.textChanged.connect(self._on_text_changed)
        self._entry.returnPressed.connect(self._on_enter)
        body_layout.addWidget(self._entry)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self._btn_cancel = QPushButton("取消 (Esc)", body)
        self._btn_cancel.clicked.connect(self._do_cancel)
        btn_row.addWidget(self._btn_cancel)

        self._btn_confirm = QPushButton("确认写入", body)
        self._btn_confirm.setProperty("role", "danger")
        self._btn_confirm.setEnabled(False)
        self._btn_confirm.clicked.connect(self._do_confirm)
        btn_row.addWidget(self._btn_confirm)
        body_layout.addLayout(btn_row)

        root.addWidget(body)

        self._btn_cancel.setFocus()
        # 两步式连接：旧版 PySide6 不支持构造参数 activated=，
        # 两步写法在所有 6.x 上都可用。
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.activated.connect(self._do_cancel)

    def _on_text_changed(self, text: str) -> None:
        matched = bool(text.strip()) and text.strip().lower() == self.db_name.lower()
        self._btn_confirm.setEnabled(matched)

    def _on_enter(self) -> None:
        if self._btn_confirm.isEnabled():
            self._do_confirm()

    def _do_confirm(self) -> None:
        if not self._btn_confirm.isEnabled():
            return
        self.result = True
        self.accept()

    def _do_cancel(self) -> None:
        self.result = False
        self.reject()

    def show_modal(self) -> bool:
        self.exec()
        return bool(self.result)


def open_danger_confirm_qt(parent, db_name: str, detail: Optional[str] = None,
                           note: str = "", title: str = "确认写入主库",
                           theme: Optional[dict] = None) -> bool:
    dlg = DangerConfirmDialogQt(
        parent, db_name, detail=detail, note=note, title=title, theme=theme)
    return dlg.show_modal()


# ── 3. ⚡ 全链构建（高级参数）弹窗 ─────────────────────────────────────────────
class ExcelChainAskDialogQt(QDialog):
    """全链构建（高级参数：项目文件夹 → 工作簿 → 全链）对话框（PySide6）。"""

    def __init__(self, parent, defaults: dict,
                 validator: Optional[Callable[[dict], Optional[str]]] = None,
                 theme: Optional[dict] = None) -> None:
        _qt_theme.ensure_qapplication()
        super().__init__(_qt_theme.qt_parent_or_none(parent))
        self._defaults = dict(defaults or {})
        self._validator = validator
        self.result_values: Optional[dict] = None

        self.setWindowTitle("⚡ 全链构建（高级参数：项目文件夹 → 工作簿 → 全链）")
        self.resize(820, 520)
        self.setMinimumSize(700, 460)
        self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(theme))

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        card = QFrame(self)
        card.setProperty("role", "card")
        grid = QGridLayout(card)
        grid.setContentsMargins(14, 14, 14, 14)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)

        self._row = 0

        def _add_field(label_text: str, initial: str = "",
                       browse_cb: Optional[Callable[[], None]] = None) -> QLineEdit:
            lbl = QLabel(label_text, card)
            lbl.setProperty("role", "fieldLabel")
            grid.addWidget(lbl, self._row, 0)
            edit = QLineEdit(str(initial or ""), card)
            grid.addWidget(edit, self._row, 1)
            if browse_cb is not None:
                btn = QPushButton("浏览…", card)
                btn.clicked.connect(browse_cb)
                grid.addWidget(btn, self._row, 2)
            self._row += 1
            return edit

        self._work_edit = _add_field(
            "项目文件夹", self._defaults.get("work_dir", ""),
            lambda: self._pick_dir(self._work_edit))

        lbl_mode = QLabel("模式", card)
        lbl_mode.setProperty("role", "fieldLabel")
        grid.addWidget(lbl_mode, self._row, 0)
        mode_box = QWidget(card)
        mode_layout = QHBoxLayout(mode_box)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        mode_layout.setSpacing(16)
        self._radio_build = QRadioButton("按项目生成（默认）", mode_box)
        self._radio_run = QRadioButton("直接运行已有 xlsx", mode_box)
        init_mode = str(self._defaults.get("mode") or "build")
        self._radio_build.setChecked(init_mode != "run")
        self._radio_run.setChecked(init_mode == "run")
        self._radio_build.toggled.connect(self._sync_mode)
        self._radio_run.toggled.connect(self._sync_mode)
        mode_layout.addWidget(self._radio_build)
        mode_layout.addWidget(self._radio_run)
        mode_layout.addStretch(1)
        grid.addWidget(mode_box, self._row, 1, 1, 2)
        self._row += 1

        self._template_edit = _add_field(
            "模板 xlsx（模式 1）", self._defaults.get("template", ""),
            self._pick_template)
        self._xlsx_edit = _add_field(
            "工作簿路径（模式 1 生成 / 模式 2 已有）", self._defaults.get("xlsx", ""),
            self._pick_xlsx)
        self._db_edit = _add_field(
            "目标库（主库需勾选下方授权）", self._defaults.get("db", ""))
        self._out_edit = _add_field(
            "产物目录", self._defaults.get("out_dir", ""),
            lambda: self._pick_dir(self._out_edit))
        self._vault_edit = _add_field(
            "vault（apply 必填；主库填生产 vault）", self._defaults.get("vault_root", ""),
            lambda: self._pick_dir(self._vault_edit))
        self._site_edit = _add_field(
            "站点名覆盖（可空）", self._defaults.get("site_name", ""))
        self._synth_edit = _add_field(
            "综合名覆盖（可空）", self._defaults.get("synthesis_name", ""))

        self._apply_cb = QCheckBox(
            "apply（勾选 = 真正写库｜取消勾选 = 试运行，只出 plan/rollback 不写库）", card)
        self._apply_cb.setChecked(bool(self._defaults.get("apply", True)))
        grid.addWidget(self._apply_cb, self._row, 1, 1, 2)
        self._row += 1

        self._allow_prod_cb = QCheckBox(
            "允许写入主库（与「全链构建」同一门禁：开始前逐字输入库名确认；副本库不需要勾选）",
            card)
        self._allow_prod_cb.setChecked(bool(self._defaults.get("allow_prod", False)))
        grid.addWidget(self._allow_prod_cb, self._row, 1, 1, 2)
        self._row += 1

        self._resume_cb = QCheckBox(
            "续跑模式（已有同名对象/文件按 skip 沿用，不重复导入/建对象）", card)
        self._resume_cb.setChecked(bool(self._defaults.get("resume", False)))
        grid.addWidget(self._resume_cb, self._row, 1, 1, 2)
        self._row += 1

        root.addWidget(card)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_cancel = QPushButton("取消", self)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)

        btn_ok = QPushButton("开始全链构建", self)
        btn_ok.setProperty("role", "primary")
        btn_ok.clicked.connect(self._on_confirm)
        btn_row.addWidget(btn_ok)
        root.addLayout(btn_row)

        self._sync_mode()
        self._work_edit.setFocus()
        # 两步式连接：旧版 PySide6 不支持构造参数 activated=，
        # 两步写法在所有 6.x 上都可用。
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.activated.connect(self.reject)

    def _mode(self) -> str:
        return "build" if self._radio_build.isChecked() else "run"

    def _sync_mode(self) -> None:
        self._template_edit.setEnabled(self._mode() == "build")

    def _pick_dir(self, edit: QLineEdit) -> None:
        start_dir = edit.text().strip() or self._defaults.get("work_dir", "")
        chosen = QFileDialog.getExistingDirectory(self, "选择目录", start_dir)
        if chosen:
            edit.setText(chosen)

    def _pick_template(self) -> None:
        start_dir = os.path.dirname(self._template_edit.text().strip()) or self._defaults.get("work_dir", "")
        chosen, _ = QFileDialog.getOpenFileName(
            self, "选择模板工作簿", start_dir, "Excel 工作簿 (*.xlsx)")
        if chosen:
            self._template_edit.setText(chosen)

    def _pick_xlsx(self) -> None:
        start_path = self._xlsx_edit.text().strip() or self._defaults.get("work_dir", "")
        chosen, _ = QFileDialog.getSaveFileName(
            self, "选择工作簿路径", start_path, "Excel 工作簿 (*.xlsx)")
        if chosen:
            self._xlsx_edit.setText(chosen)

    def collect_raw_values(self) -> dict:
        mode = self._mode()
        return {
            "work_dir": self._work_edit.text().strip(),
            "mode": mode,
            "template": self._template_edit.text().strip() if mode == "build" else "",
            "xlsx": self._xlsx_edit.text().strip(),
            "db": self._db_edit.text().strip(),
            "out_dir": self._out_edit.text().strip(),
            "vault_root": self._vault_edit.text().strip(),
            "site_name": self._site_edit.text().strip(),
            "synthesis_name": self._synth_edit.text().strip(),
            "apply": bool(self._apply_cb.isChecked()),
            "allow_prod": bool(self._allow_prod_cb.isChecked()),
            "resume": bool(self._resume_cb.isChecked()),
        }

    def _on_confirm(self) -> None:
        raw = self.collect_raw_values()
        if self._validator is not None:
            err = self._validator(raw)
            if err:
                QMessageBox.critical(self, "全链构建（高级参数）", str(err))
                return
        self.result_values = raw
        self.accept()


def open_excel_chain_ask_qt(parent, defaults: dict,
                            validator: Optional[Callable[[dict], Optional[str]]] = None,
                            theme: Optional[dict] = None) -> Optional[dict]:
    dlg = ExcelChainAskDialogQt(parent, defaults, validator=validator, theme=theme)
    if dlg.exec() == QDialog.DialogCode.Accepted:
        return dlg.result_values
    return None


# ── 4. 步骤范围选择器弹窗 ─────────────────────────────────────────────────────
class StepRangeSelectorDialogQt(QDialog):
    """步骤范围选择器对话框（PySide6）。"""

    def __init__(self, parent, step_options: list[str],
                 theme: Optional[dict] = None) -> None:
        _qt_theme.ensure_qapplication()
        super().__init__(_qt_theme.qt_parent_or_none(parent))
        self.result_selection: Optional[tuple[int, int, str]] = None
        self.setWindowTitle("步骤范围选择器")
        self.setMinimumWidth(480)
        self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(theme))

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        lbl_head = QLabel("选择起始与结束步骤（闭区间），将批量设置勾选状态：", self)
        lbl_head.setProperty("role", "fieldLabel")
        root.addWidget(lbl_head)

        card = QFrame(self)
        card.setProperty("role", "card")
        grid = QGridLayout(card)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(1, 1)

        grid.addWidget(QLabel("起始步骤:", card), 0, 0)
        self._start_combo = QComboBox(card)
        self._start_combo.addItems(list(step_options))
        if step_options:
            self._start_combo.setCurrentIndex(0)
        grid.addWidget(self._start_combo, 0, 1)

        grid.addWidget(QLabel("结束步骤:", card), 1, 0)
        self._end_combo = QComboBox(card)
        self._end_combo.addItems(list(step_options))
        if step_options:
            self._end_combo.setCurrentIndex(len(step_options) - 1)
        grid.addWidget(self._end_combo, 1, 1)

        grid.addWidget(QLabel("勾选模式:", card), 2, 0)
        mode_box = QWidget(card)
        mode_layout = QHBoxLayout(mode_box)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        mode_layout.setSpacing(14)
        self._radio_replace = QRadioButton("替换当前勾选", mode_box)
        self._radio_append = QRadioButton("追加到当前勾选", mode_box)
        self._radio_replace.setChecked(True)
        mode_layout.addWidget(self._radio_replace)
        mode_layout.addWidget(self._radio_append)
        mode_layout.addStretch(1)
        grid.addWidget(mode_box, 2, 1)

        root.addWidget(card)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_cancel = QPushButton("取消", self)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)

        btn_ok = QPushButton("✔ 确定勾选", self)
        btn_ok.setProperty("role", "primary")
        btn_ok.clicked.connect(self._on_confirm)
        btn_row.addWidget(btn_ok)
        root.addLayout(btn_row)

        # 两步式连接：旧版 PySide6 不支持构造参数 activated=，
        # 两步写法在所有 6.x 上都可用。
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.activated.connect(self.reject)

    def _on_confirm(self) -> None:
        s_idx = self._start_combo.currentIndex()
        e_idx = self._end_combo.currentIndex()
        if s_idx < 0 or e_idx < 0:
            QMessageBox.warning(self, "提示", "请选择有效的起始与结束步骤。")
            return
        mode = "replace" if self._radio_replace.isChecked() else "append"
        self.result_selection = (s_idx, e_idx, mode)
        self.accept()


def open_step_range_selector_qt(parent, step_options: list[str],
                                theme: Optional[dict] = None) -> Optional[tuple[int, int, str]]:
    dlg = StepRangeSelectorDialogQt(parent, step_options, theme=theme)
    if dlg.exec() == QDialog.DialogCode.Accepted:
        return dlg.result_selection
    return None
