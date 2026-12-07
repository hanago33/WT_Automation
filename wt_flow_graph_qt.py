# encoding: utf-8
"""流程链路可视化（PySide6 版，只读）。

与 `wt_flow_graph.py` 的分工
----------------------------
- 复用 `wt_flow_graph.parse_flow_data_to_nodes`、`load_flow_definition`、
  `SECTION_FLOW_MAP`、`_ACTION_COLORS` 与 `_LEGEND`，不复制解析语义；
- 沿用 `wt_theme_qt` Slate 浅色现代主题，使用 `QPainter` 抗锯齿绘制节点卡片、
  连接箭头、悬停高亮与步骤详情弹窗；
- 提供与 Tk 版兼容的 `show()`、`reload()`、`lift()`、`focus_force()`、`destroy()`。
"""
from __future__ import annotations

import json
from typing import Any, Callable, Optional

import wt_flow_graph as _wfg
import wt_theme_qt as _qt_theme

try:
    from PySide6.QtCore import QPointF, QRectF, QSize, Qt
    from PySide6.QtGui import (
        QBrush,
        QColor,
        QFont,
        QKeySequence,
        QPainter,
        QPen,
        QPolygonF,
        QShortcut,
    )
    from PySide6.QtWidgets import (
        QComboBox,
        QDialog,
        QFrame,
        QHBoxLayout,
        QLabel,
        QPlainTextEdit,
        QPushButton,
        QScrollArea,
        QVBoxLayout,
        QWidget,
    )
    _HAS_PYSIDE6 = True
except Exception:  # pragma: no cover - 无 PySide6 环境
    _HAS_PYSIDE6 = False
    QDialog = object  # type: ignore[assignment,misc]
    QWidget = object  # type: ignore[assignment,misc]


def is_qt_available() -> bool:
    return _HAS_PYSIDE6 and _qt_theme.is_qt_available()


class FlowNodeDetailDialogQt(QDialog):
    """单个流程步骤节点的只读详情弹窗（PySide6）。"""

    def __init__(self, parent, node: dict,
                 on_node_click: Optional[Callable[[Any], None]] = None,
                 theme: Optional[dict] = None) -> None:
        _qt_theme.ensure_qapplication()
        super().__init__(_qt_theme.qt_parent_or_none(parent))
        self.node = dict(node or {})
        self.on_node_click = on_node_click
        palette = _qt_theme.resolve_palette(theme)
        action = str(self.node.get("action") or "default")
        color = _wfg._ACTION_COLORS.get(action, _wfg._ACTION_COLORS["default"])

        idx = self.node.get("index", 0)
        name = str(self.node.get("name") or "")
        self.setWindowTitle(f"步骤 #{idx} 详情")
        self.resize(620, 640)
        self.setMinimumSize(480, 420)
        self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(palette))

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QWidget(self)
        header.setStyleSheet(f"background-color: {color};")
        hdr_layout = QHBoxLayout(header)
        hdr_layout.setContentsMargins(16, 12, 16, 12)
        lbl_title = QLabel(f"{idx}. {name}", header)
        lbl_title.setStyleSheet("color: #ffffff; font-size: 14px; font-weight: 700;")
        lbl_title.setWordWrap(True)
        hdr_layout.addWidget(lbl_title, 1)

        if callable(self.on_node_click):
            btn_locate = QPushButton("🎯 在编辑器中定位此步", header)
            btn_locate.setStyleSheet(
                f"background-color: #ffffff; color: {color}; border: none;"
                "border-radius: 4px; padding: 5px 12px; font-weight: 700;"
            )
            btn_locate.clicked.connect(lambda: self.on_node_click(self.node.get("id")))
            hdr_layout.addWidget(btn_locate)
        root.addWidget(header)

        body = QWidget(self)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(16, 14, 16, 14)
        body_layout.setSpacing(10)

        fields = [
            ("步骤 ID", self.node.get("id")),
            ("动作类型", (action or "—").upper()),
            ("目标控件", self.node.get("control")),
            ("说明", self.node.get("description")),
            ("等待条件", self.node.get("continueWhen")),
            ("备注", self.node.get("notes")),
            ("原始步骤", self.node.get("raw")),
        ]
        lines = []
        for label, val in fields:
            if val in (None, "", [], {}):
                continue
            if isinstance(val, (dict, list)):
                formatted = json.dumps(val, ensure_ascii=False, indent=2)
                lines.append(f"【{label}】\n{formatted}")
            else:
                lines.append(f"【{label}】{val}")

        editor = QPlainTextEdit(body)
        editor.setReadOnly(True)
        editor.setFont(QFont("Consolas", 10))
        editor.setPlainText("\n\n".join(lines) if lines else "（无更多字段）")
        body_layout.addWidget(editor, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_close = QPushButton("关闭", body)
        btn_close.setProperty("role", "primary")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        body_layout.addLayout(btn_row)

        root.addWidget(body, 1)
        # 两步式连接：旧版 PySide6 不支持构造参数 activated=，
        # 两步写法在所有 6.x 上都可用。
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.activated.connect(self.reject)


class _FlowGraphCanvasWidget(QWidget):
    """抗锯齿绘制流程卡片链路，支持悬停高亮与点击打开详情。"""

    def __init__(self, window: "FlowGraphWindowQt") -> None:
        super().__init__(window)
        self._window = window
        self._nodes: list[dict] = []
        self._card_rects: list[tuple[QRectF, dict]] = []
        self._hover_index: int = -1
        self.setMouseTracking(True)

    def set_nodes(self, nodes: list[dict]) -> None:
        self._nodes = list(nodes or [])
        self._hover_index = -1
        self._recompute_size()
        self.update()

    def _layout_metrics(self) -> tuple[int, int, int, int]:
        avail = max(self.width(), 720)
        node_w = min(740, max(460, avail - 64))
        node_h = 108
        gap = 26
        x = max(20, (avail - node_w) // 2)
        return x, node_w, node_h, gap

    def _recompute_size(self) -> None:
        if not self._nodes:
            self.setMinimumSize(520, 220)
            self.resize(max(self.width(), 520), 220)
            return
        _x, node_w, node_h, gap = self._layout_metrics()
        total_h = 20 + len(self._nodes) * node_h + max(0, len(self._nodes) - 1) * gap + 24
        self.setMinimumSize(node_w + 40, total_h)
        self.resize(max(self.width(), node_w + 40), total_h)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return self.minimumSize()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        pos = event.position()
        hit = -1
        for idx, (rect, _node) in enumerate(self._card_rects):
            if rect.contains(pos):
                hit = idx
                break
        if hit != self._hover_index:
            self._hover_index = hit
            if hit >= 0:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            else:
                self.unsetCursor()
            self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._hover_index != -1:
            self._hover_index = -1
            self.unsetCursor()
            self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            for rect, node in self._card_rects:
                if rect.contains(pos):
                    self._window._handle_node_click(node)
                    event.accept()
                    return

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        try:
            palette = self._window.palette_dict
            p.fillRect(self.rect(), QColor(palette["bg"]))
            self._card_rects = []

            if not self._nodes:
                p.setPen(QColor(palette["muted"]))
                p.setFont(QFont("Microsoft YaHei UI", 11))
                p.drawText(QPointF(24, 42), "（无流程数据）")
                return

            x, node_w, node_h, gap = self._layout_metrics()
            y = 20
            prev_bottom: Optional[float] = None
            for idx, node in enumerate(self._nodes):
                if prev_bottom is not None:
                    cx_line = x + node_w / 2.0
                    p.setPen(QPen(QColor("#94a3b8"), 2.0))
                    p.drawLine(QPointF(cx_line, prev_bottom), QPointF(cx_line, y - 4))
                    arrow = QPolygonF([
                        QPointF(cx_line, float(y)),
                        QPointF(cx_line - 5, float(y - 8)),
                        QPointF(cx_line + 5, float(y - 8)),
                    ])
                    p.setBrush(QBrush(QColor("#94a3b8")))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.drawPolygon(arrow)

                color_hex = _wfg._ACTION_COLORS.get(
                    node.get("action"), _wfg._ACTION_COLORS["default"])
                accent = QColor(color_hex)

                # 阴影
                shadow_rect = QRectF(x + 2, y + 3, node_w, node_h)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(QColor(palette.get("shadow", "#e2e8f0"))))
                p.drawRoundedRect(shadow_rect, 10, 10)

                # 卡片主体
                card_rect = QRectF(x, y, node_w, node_h)
                hovered = idx == self._hover_index
                border_col = accent if hovered else QColor(palette.get("border_dark", "#cbd5e1"))
                p.setPen(QPen(border_col, 2.0 if hovered else 1.2))
                p.setBrush(QBrush(QColor(palette.get("card", "#ffffff"))))
                p.drawRoundedRect(card_rect, 10, 10)
                self._card_rects.append((card_rect, node))

                # 左侧圆形序号徽标
                cx, cy = x + 34.0, y + node_h / 2.0
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(accent))
                p.drawEllipse(QPointF(cx, cy), 16.0, 16.0)
                p.setPen(QColor("#ffffff"))
                p.setFont(QFont("Microsoft YaHei UI", 10, QFont.Weight.Bold))
                p.drawText(QRectF(cx - 16, cy - 16, 32, 32),
                           Qt.AlignmentFlag.AlignCenter, str(node.get("index", "")))

                content_x = x + 62.0
                avail_w = node_w - 76.0

                # Row 1: 动作胶囊 + 步骤名
                act_text = (str(node.get("action") or "—")).upper()
                pill_font = QFont("Microsoft YaHei UI", 8, QFont.Weight.Bold)
                p.setFont(pill_font)
                pill_w = max(56.0, p.fontMetrics().horizontalAdvance(act_text) + 18.0)
                pill_rect = QRectF(content_x, y + 13, pill_w, 22)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(accent))
                p.drawRoundedRect(pill_rect, 9, 9)
                p.setPen(QColor("#ffffff"))
                p.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, act_text)

                name_text = str(node.get("name") or "")
                if len(name_text) > 52:
                    name_text = name_text[:50] + "…"
                p.setPen(QColor(palette.get("text", "#0f172a")))
                p.setFont(QFont("Microsoft YaHei UI", 10, QFont.Weight.Bold))
                p.drawText(
                    QRectF(content_x + pill_w + 10, y + 12,
                           max(80.0, avail_w - pill_w - 10), 24),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    name_text,
                )

                # Row 2: 控件或描述
                ctrl = str(node.get("control") or "")
                if ctrl:
                    if len(ctrl) > 65:
                        ctrl = ctrl[:63] + "…"
                    p.setPen(QColor(palette.get("text_secondary", "#334155")))
                    p.setFont(QFont("Microsoft YaHei UI", 9))
                    p.drawText(QPointF(content_x, y + 58), f"🎯 控件：{ctrl}")
                else:
                    desc = str(node.get("description") or "")
                    if desc:
                        if len(desc) > 65:
                            desc = desc[:63] + "…"
                        p.setPen(QColor(palette.get("muted", "#64748b")))
                        p.setFont(QFont("Microsoft YaHei UI", 9))
                        p.drawText(QPointF(content_x, y + 58), f"ℹ️ {desc}")

                # Row 3: 等待条件 / 备注
                sub_info = ""
                cw = node.get("continueWhen")
                notes = node.get("notes")
                if cw:
                    cw_str = json.dumps(cw, ensure_ascii=False) if isinstance(cw, (dict, list)) else str(cw)
                    sub_info = f"⏱ 等待：{cw_str}"
                elif notes:
                    sub_info = f"📝 备注：{notes}"
                elif node.get("description") and ctrl:
                    sub_info = f"ℹ️ {node.get('description')}"
                if sub_info:
                    if len(sub_info) > 70:
                        sub_info = sub_info[:68] + "…"
                    p.setPen(QColor(palette.get("muted", "#64748b")))
                    p.setFont(QFont("Microsoft YaHei UI", 8))
                    p.drawText(QPointF(content_x, y + 88), sub_info)

                prev_bottom = y + node_h
                y += node_h + gap
        finally:
            p.end()


class FlowGraphWindowQt(QDialog):
    """流程链路可视化窗口（PySide6，只读）。"""

    def __init__(self, parent, base_dir, default_section: str = "comprehensive",
                 theme: Optional[dict] = None, flow_data: Any = None,
                 on_node_click: Optional[Callable[[Any], None]] = None) -> None:
        self._app = _qt_theme.ensure_qapplication()
        super().__init__(_qt_theme.qt_parent_or_none(parent))
        self._tk_parent = parent if (parent is not None and not _qt_theme.qt_parent_or_none(parent)) else None
        self._pump_state = None
        self._destroyed = False

        self.base_dir = base_dir
        self.flow_data = flow_data
        self.on_node_click = on_node_click
        self.palette_dict = _qt_theme.resolve_palette(theme)
        self.reverse_map = {v: k for k, v in _wfg.SECTION_FLOW_MAP.items()}
        self._current_section = default_section
        self.nodes: list[dict] = []

        self.setWindowTitle("流程链路可视化（只读）")
        self.resize(800, 840)
        self.setMinimumSize(580, 500)
        self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(self.palette_dict))

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 顶部工具栏
        toolbar = QWidget(self)
        toolbar.setStyleSheet(
            f"background-color: {self.palette_dict['toolbar']};"
            f"border-bottom: 1px solid {self.palette_dict['border']};"
        )
        top = QHBoxLayout(toolbar)
        top.setContentsMargins(14, 10, 14, 10)
        top.setSpacing(8)

        lbl_sec = QLabel("板块链路：", toolbar)
        lbl_sec.setProperty("role", "fieldLabel")
        top.addWidget(lbl_sec)

        self._section_combo: Optional[QComboBox] = None
        if self.flow_data:
            badge = QLabel("当前编辑链路 (实时联动)", toolbar)
            badge.setStyleSheet(
                f"background-color: {self.palette_dict['primary_soft']};"
                f"color: {self.palette_dict['primary_text']};"
                "border-radius: 4px; padding: 3px 8px; font-weight: 700;"
            )
            top.addWidget(badge)
        else:
            self._section_combo = QComboBox(toolbar)
            for label in _wfg.SECTION_FLOW_MAP.values():
                self._section_combo.addItem(label)
            default_label = _wfg.SECTION_FLOW_MAP.get(default_section, "")
            idx = self._section_combo.findText(default_label)
            if idx >= 0:
                self._section_combo.setCurrentIndex(idx)
            self._section_combo.currentIndexChanged.connect(lambda _i: self.reload())
            top.addWidget(self._section_combo)

        self._title_label = QLabel("", toolbar)
        self._title_label.setStyleSheet(
            f"color: {self.palette_dict['primary']}; font-size: 13px; font-weight: 700;")
        top.addWidget(self._title_label)

        self._count_badge = QLabel("0 步", toolbar)
        self._count_badge.setStyleSheet(
            f"background-color: {self.palette_dict['primary_soft']};"
            f"color: {self.palette_dict['primary_text']};"
            "border-radius: 4px; padding: 3px 8px; font-weight: 700;"
        )
        top.addWidget(self._count_badge)
        top.addStretch(1)

        hint = QLabel("点击节点查看详情 · 滚轮滚动视口", toolbar)
        hint.setProperty("role", "muted")
        top.addWidget(hint)
        root.addWidget(toolbar)

        # 图例栏
        legend = QWidget(self)
        leg_layout = QHBoxLayout(legend)
        leg_layout.setContentsMargins(16, 8, 16, 6)
        leg_layout.setSpacing(10)
        leg_lbl = QLabel("动作图例", legend)
        leg_lbl.setProperty("role", "muted")
        leg_layout.addWidget(leg_lbl)
        for act_label, col in _wfg._LEGEND:
            dot = QLabel("●", legend)
            dot.setStyleSheet(f"color: {col}; font-size: 12px;")
            txt = QLabel(act_label, legend)
            txt.setProperty("role", "muted")
            leg_layout.addWidget(dot)
            leg_layout.addWidget(txt)
        leg_layout.addStretch(1)
        root.addWidget(legend)

        # 滚动区 + 画布
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._canvas = _FlowGraphCanvasWidget(self)
        scroll.setWidget(self._canvas)
        root.addWidget(scroll, 1)

        # 两步式连接：旧版 PySide6 不支持构造参数 activated=，
        # 两步写法在所有 6.x 上都可用。
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.activated.connect(self.destroy)
        self.reload()

    def reload(self) -> None:
        if self.flow_data:
            parsed = _wfg.parse_flow_data_to_nodes(
                self.flow_data, default_title="当前编辑链路")
        else:
            sec_label = self._section_combo.currentText() if self._section_combo else ""
            sec_key = self.reverse_map.get(sec_label, self._current_section)
            parsed = _wfg.load_flow_definition(self.base_dir, sec_key)
        if not parsed:
            self._title_label.setText("未找到流程定义文件")
            self._count_badge.setText("0 步")
            self.nodes = []
        else:
            self._title_label.setText(str(parsed.get("title") or ""))
            self.nodes = list(parsed.get("nodes") or [])
            self._count_badge.setText(f"{len(self.nodes)} 步")
        self._canvas.set_nodes(self.nodes)

    def _handle_node_click(self, node: dict) -> None:
        if callable(self.on_node_click):
            try:
                self.on_node_click(node.get("id"))
            except Exception:  # noqa: BLE001
                pass
        dlg = FlowNodeDetailDialogQt(
            self, node, on_node_click=self.on_node_click, theme=self.palette_dict)
        dlg.exec()

    # ── 兼容 Tk Toplevel 方法（供 WT_Flow_Editor / WT_Launcher 调用） ──
    def show(self):
        if self._destroyed:
            return self
        super().show()
        self.raise_()
        self.activateWindow()
        if self._pump_state is None and self._tk_parent is not None:
            self._pump_state = _qt_theme.start_tk_event_pump(
                self._tk_parent,
                self._app,
                is_alive=lambda: not self._destroyed,
                on_parent_gone=self.destroy,
            )
        return self

    def lift(self) -> None:
        self.raise_()

    def focus_force(self) -> None:
        self.activateWindow()

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        if self._tk_parent is not None and self._pump_state and self._pump_state.get("id"):
            try:
                self._tk_parent.after_cancel(self._pump_state["id"])
            except Exception:  # noqa: BLE001
                pass
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.deleteLater()
        except Exception:  # noqa: BLE001
            pass

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._destroyed = True
        super().closeEvent(event)


def open_flow_graph_qt(parent, base_dir, default_section: str = "comprehensive",
                       theme: Optional[dict] = None, flow_data: Any = None,
                       on_node_click: Optional[Callable[[Any], None]] = None) -> FlowGraphWindowQt:
    win = FlowGraphWindowQt(
        parent, base_dir, default_section=default_section,
        theme=theme, flow_data=flow_data, on_node_click=on_node_click)
    win.show()
    return win
