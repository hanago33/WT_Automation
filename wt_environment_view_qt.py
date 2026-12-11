# encoding: utf-8
"""地形/粗糙度分幅覆盖可视化（PySide6 版，只读）。

与 `wt_environment_view.py` 的分工
---------------------------------
- `wt_environment_view.build_environment_view` 是唯一的纯数据模型构建器，
  本模块不重算覆盖比例、不改写坐标换算语义，仅负责用 PySide6/QPainter 渲染；
- 提供与 Tk 版 `EnvironmentMapDialog` 兼容的生命周期方法：
  `show()`、`update_model(model)`、`destroy()`；
- 新增「元素选择器」与「当前元素适应当前窗口」功能，默认聚焦当前选中元素或
  计算域，不再默认把所有大范围候选分幅一起塞进视口导致核心区域缩成一团。
"""
from __future__ import annotations

import math
import sys
from typing import Any, Optional

try:
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import (
        QBrush,
        QColor,
        QFont,
        QFontMetrics,
        QKeySequence,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPixmap,
        QPolygonF,
        QShortcut,
    )
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QDialog,
        QFrame,
        QHBoxLayout,
        QLabel,
        QPlainTextEdit,
        QPushButton,
        QSizePolicy,
        QVBoxLayout,
        QWidget,
    )
    _HAS_PYSIDE6 = True
    _PYSIDE6_IMPORT_ERROR = ""
except Exception as exc:  # pragma: no cover - 无 PySide6 环境
    _HAS_PYSIDE6 = False
    _PYSIDE6_IMPORT_ERROR = str(exc)
    QApplication = None  # type: ignore[assignment]
    QDialog = object  # type: ignore[assignment,misc]
    QWidget = object  # type: ignore[assignment,misc]

import wt_environment_view as _wev

# 中国位置示意图固定经纬度范围（与主图缩放/平移无关）
_ADMIN_LON_MIN, _ADMIN_LON_MAX = 73.0, 135.5
_ADMIN_LAT_MIN, _ADMIN_LAT_MAX = 17.5, 54.5


def _admin_projector(map_w: int, map_h: int):
    """固定中国经纬度范围的等距圆柱投影，按中纬度余弦保持比例。"""
    lon_mid = (_ADMIN_LON_MIN + _ADMIN_LON_MAX) / 2.0
    lat_mid = (_ADMIN_LAT_MIN + _ADMIN_LAT_MAX) / 2.0
    cos_mid = math.cos(math.radians(lat_mid))
    span_x = (_ADMIN_LON_MAX - _ADMIN_LON_MIN) * cos_mid
    span_y = _ADMIN_LAT_MAX - _ADMIN_LAT_MIN
    scale = min(map_w / span_x, map_h / span_y)
    cx, cy = map_w / 2.0, map_h / 2.0

    def project(lon: float, lat: float) -> tuple:
        return (cx + (lon - lon_mid) * cos_mid * scale,
                cy - (lat - lat_mid) * scale)

    return project


def _format_distance_km(distance: float) -> str:
    km = distance / 1000.0
    if km >= 100.0:
        return "{} km".format(int(round(km)))
    return "{:.1f} km".format(km)


def _theme_surface(color_hex: str, lighten: int, darken: int = 0) -> str:
    """按底色明暗派生表面色，保证深色/浅色主题都有对比。"""
    color = QColor(color_hex)
    if not color.isValid():
        return color_hex
    if color.lightness() < 128:
        return color.lighter(lighten).name()
    return color.darker(darken or lighten).name()


def _admin_feature_path(feature: dict, project) -> Optional[QPainterPath]:
    geometry = feature.get("geometry") if isinstance(feature, dict) else None
    if not isinstance(geometry, dict):
        return None
    kind = str(geometry.get("type") or "")
    coordinates = geometry.get("coordinates")
    if kind == "Polygon":
        polygons = [coordinates]
    elif kind == "MultiPolygon" and isinstance(coordinates, list):
        polygons = coordinates
    else:
        return None

    path = QPainterPath()
    path.setFillRule(Qt.FillRule.OddEvenFill)
    added = False
    for polygon in polygons:
        if not isinstance(polygon, list):
            continue
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < 3:
                continue
            points = []
            for pair in ring:
                if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                    continue
                try:
                    lon, lat = float(pair[0]), float(pair[1])
                except (TypeError, ValueError):
                    continue
                if math.isfinite(lon) and math.isfinite(lat):
                    points.append(project(lon, lat))
            if len(points) < 3:
                continue
            path.moveTo(points[0][0], points[0][1])
            for x, y in points[1:]:
                path.lineTo(x, y)
            path.closeSubpath()
            added = True
    return path if added else None


def is_qt_available() -> bool:
    """返回 PySide6 是否可用。"""
    return _HAS_PYSIDE6


def qt_import_error() -> str:
    """返回 PySide6 导入失败原因（可用时为空字符串）。"""
    return _PYSIDE6_IMPORT_ERROR


def _text(value: Any) -> str:
    return _wev._text(value)


def _num(value: Any) -> Optional[float]:
    return _wev._num(value)


def _star_qpoints(cx: float, cy: float, radius: float) -> list:
    coords = _wev._star_points(cx, cy, radius)
    return [QPointF(coords[i], coords[i + 1]) for i in range(0, len(coords), 2)]


# ── 元素索引与包围盒计算（纯数据，便于单测） ──────────────────────────────────
def _domain_bounds(model: dict) -> Optional[tuple]:
    domain = model.get("domain") or {}
    xs: list = []
    ys: list = []

    def add(x: Any, y: Any) -> None:
        xv, yv = _num(x), _num(y)
        if xv is not None and yv is not None:
            xs.append(xv)
            ys.append(yv)

    for corner in domain.get("square") or []:
        if isinstance(corner, (list, tuple)) and len(corner) >= 2:
            add(corner[0], corner[1])
    for key in ("inner_circle", "outer_circle"):
        radius = _num((domain.get(key) or {}).get("r_m"))
        if radius and radius > 0:
            add(-radius, -radius)
            add(radius, radius)
    if not xs or not ys:
        return None
    add(0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))


def _rect_bounds(item: dict) -> Optional[tuple]:
    x0, y0 = _num(item.get("x0_m")), _num(item.get("y0_m"))
    x1, y1 = _num(item.get("x1_m")), _num(item.get("y1_m"))
    if None in (x0, y0, x1, y1):
        return None
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _point_bounds(item: dict) -> Optional[tuple]:
    xm, ym = _num(item.get("x_m")), _num(item.get("y_m"))
    if xm is None or ym is None:
        return None
    return (xm, ym, xm, ym)


def list_selectable_elements(model: dict) -> list[dict]:
    """列出视图模型中所有可选择/定位的元素条目。

    每条包含：id, label, kind, index, bounds, has_geometry, match_keys。
    """
    model = _wev._coerce_model(model)
    elements: list[dict] = []

    dom_bounds = _domain_bounds(model)
    elements.append({
        "id": "domain",
        "label": "计算域（整体）" if dom_bounds else "计算域（无几何）",
        "kind": "domain",
        "index": None,
        "bounds": dom_bounds,
        "has_geometry": dom_bounds is not None,
        "match_keys": ("domain", "计算域"),
    })

    for idx, layer in enumerate(model.get("layers") or []):
        nature = _text(layer.get("nature")).lower() or "terrain"
        nature_label = _wev.NATURE_LABELS.get(nature, nature)
        title = _text(layer.get("title")) or _text(layer.get("selector")) or "(未命名分幅)"
        source = "库内" if _text(layer.get("kind")).lower() == "library" else "本地"
        bounds = _rect_bounds(layer)
        suffix = "" if bounds is not None else " [无几何]"
        elements.append({
            "id": f"layer:{nature}:{idx}",
            "label": f"{nature_label}分幅：{title}（{source}）{suffix}",
            "kind": f"layer:{nature}",
            "index": idx,
            "bounds": bounds,
            "has_geometry": bounds is not None,
            "match_keys": tuple(
                k for k in (
                    f"layer:{nature}:{idx}",
                    _text(layer.get("selector")),
                    _text(layer.get("title")),
                    _text(layer.get("path")),
                ) if k
            ),
        })

    for idx, cand in enumerate(model.get("candidates") or []):
        nature = _text(cand.get("nature")).lower() or "terrain"
        nature_label = _wev.NATURE_LABELS.get(nature, nature)
        title = _text(cand.get("title")) or _text(cand.get("selector")) or "(候选分幅)"
        bounds = _rect_bounds(cand)
        suffix = "" if bounds is not None else " [无几何]"
        elements.append({
            "id": f"candidate:{idx}",
            "label": f"候选分幅[{nature_label}]：{title}{suffix}",
            "kind": "candidate",
            "index": idx,
            "bounds": bounds,
            "has_geometry": bounds is not None,
            "match_keys": tuple(
                k for k in (
                    f"candidate:{idx}",
                    _text(cand.get("selector")),
                    _text(cand.get("title")),
                ) if k
            ),
        })

    for idx, point in enumerate(model.get("points") or []):
        category = _text(point.get("category")).upper()
        is_mast = category == "CFT"
        kind = "mast" if is_mast else "point"
        kind_label = "测风塔" if is_mast else "机位点"
        name = _text(point.get("name")) or "(未命名)"
        source = _text(point.get("source")) or ""
        src_part = f"（{source}）" if source else ""
        bounds = _point_bounds(point)
        suffix = "" if bounds is not None else " [无几何]"
        elements.append({
            "id": f"{kind}:{idx}",
            "label": f"{kind_label}：{name}{src_part}{suffix}",
            "kind": kind,
            "index": idx,
            "bounds": bounds,
            "has_geometry": bounds is not None,
            "match_keys": tuple(
                k for k in (f"{kind}:{idx}", name) if k
            ),
        })

    all_bounds = _wev._visible_bounds(model)
    elements.append({
        "id": "all",
        "label": "全部元素（全图）" if all_bounds else "全部元素（无几何）",
        "kind": "all",
        "index": None,
        "bounds": all_bounds,
        "has_geometry": all_bounds is not None,
        "match_keys": ("all", "全部元素", "全图"),
    })
    return elements


def resolve_focus_element_id(elements: list[dict], focus: Any) -> Optional[str]:
    """根据外部传入的 focus 标识/名称，匹配首个有几何的元素 id。"""
    if focus is None:
        return None
    if isinstance(focus, dict):
        candidates = [
            _text(focus.get("id")),
            _text(focus.get("selector")),
            _text(focus.get("title")),
            _text(focus.get("name")),
        ]
        targets = [c for c in candidates if c]
    else:
        text = _text(focus)
        targets = [text] if text else []
    if not targets:
        return None

    for target in targets:
        for elem in elements:
            if elem["id"] == target and elem["has_geometry"]:
                return elem["id"]
        for elem in elements:
            if target in elem.get("match_keys", ()) and elem["has_geometry"]:
                return elem["id"]
    return None


def resolve_default_element_id(model: dict, elements: list[dict],
                               focus: Any = None) -> str:
    """决定默认视角对应的元素 id：
    1) 显式 focus 且有几何；
    2) 计算域（若有几何）；
    3) 第一个有几何的已选分幅或点位（不默认 fit 全部候选）；
    4) 兜底第一个有几何的候选或 'domain'。
    """
    focused = resolve_focus_element_id(elements, focus)
    if focused is not None:
        return focused

    by_id = {e["id"]: e for e in elements}
    if by_id.get("domain", {}).get("has_geometry"):
        return "domain"

    for elem in elements:
        if elem["kind"] in ("layer:terrain", "layer:roughness", "point", "mast"):
            if elem["has_geometry"]:
                return elem["id"]

    for elem in elements:
        if elem["kind"] == "candidate" and elem["has_geometry"]:
            return elem["id"]

    return "domain"


def element_bounds(model: dict, element_id: Optional[str]) -> Optional[tuple]:
    """返回指定元素 id 的本地米包围盒 (x0, y0, x1, y1)。"""
    elements = list_selectable_elements(model)
    for elem in elements:
        if elem["id"] == element_id:
            return elem["bounds"]
    return None


def _ensure_qapplication() -> "QApplication":
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1] or ["wt_environment_view"])
    try:  # 与其它 Qt 工具共用可读消息框（失败时退回原生 QMessageBox）
        import wt_msgbox_qt
        wt_msgbox_qt.install()
    except Exception:  # noqa: BLE001
        pass
    return app


# ── Qt 画布控件 ───────────────────────────────────────────────────────────────
class _EnvironmentCanvasWidget(QWidget):
    """使用 QPainter 绘制覆盖图并支持滚轮缩放、拖拽平移、双击复位与元素高亮。"""

    def __init__(self, dialog: "EnvironmentMapDialogQt") -> None:
        super().__init__(dialog)
        self._dialog = dialog
        self.setMinimumSize(480, 320)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        try:
            self._dialog._paint_canvas(painter, self.width(), self.height())
        finally:
            painter.end()

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt API
        delta = event.angleDelta().y()
        if delta == 0:
            delta = event.pixelDelta().y()
        pos = event.position()
        self._dialog._on_wheel_at(pos.x(), pos.y(), delta)
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            pos = event.position()
            self._dialog._drag = (pos.x(), pos.y())
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        pos = event.position()
        if self._dialog._drag is not None:
            dx = pos.x() - self._dialog._drag[0]
            dy = pos.y() - self._dialog._drag[1]
            self._dialog._drag = (pos.x(), pos.y())
            self._dialog._pan_by(dx, dy)
            event.accept()
        self._dialog._update_cursor_readout(pos.x(), pos.y())

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().leaveEvent(event)
        self._dialog._clear_cursor_readout()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._dialog._drag is not None:
            self._dialog._drag = None
            self.unsetCursor()
            event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            self._dialog._reset_to_default_view()
            event.accept()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._dialog._on_canvas_resized()


# ── Qt 主对话框 ───────────────────────────────────────────────────────────────
class EnvironmentMapDialogQt(QDialog):
    """地形/粗糙度分幅覆盖可视化对话框（PySide6，只读）。"""

    def __init__(self, parent, model, theme=None,
                 title: str = "地形/粗糙度覆盖可视化",
                 focus: Any = None) -> None:
        if not _HAS_PYSIDE6:
            raise RuntimeError(f"PySide6 不可用：{_PYSIDE6_IMPORT_ERROR}")
        self._app = _ensure_qapplication()
        # parent 可能是 Tk 控件或 None，Qt 只接受 QWidget/None
        qt_parent = parent if isinstance(parent, QWidget) else None
        super().__init__(qt_parent)

        self._tk_parent = parent if (parent is not None and not isinstance(parent, QWidget)) else None
        self._tk_pump_id = None
        self.theme = dict(theme or {})
        self.title = title
        self.model = _wev._coerce_model(model)
        self._focus = focus

        self._scale = 1.0
        self._ox = 0.0
        self._oy = 0.0
        self._user_view = False
        self._drag: Optional[tuple] = None
        self._destroyed = False

        self._elements: list[dict] = []
        self._selected_element_id: str = "domain"
        self._checkboxes: dict[str, QCheckBox] = {}
        self._element_combo: Optional[QComboBox] = None
        self._status_label: Optional[QLabel] = None
        self._location_label: Optional[QLabel] = None
        self._cursor_label: Optional[QLabel] = None
        self._unknown_text: Optional[QPlainTextEdit] = None
        self.canvas: Optional[_EnvironmentCanvasWidget] = None
        self._admin_pixmap_cache: dict = {}
        self._admin_boundary_path_cache: dict = {}

        self.setWindowTitle(title)
        self.resize(1100, 680)
        self.setMinimumSize(720, 460)
        self._apply_theme_stylesheet()
        self._build_ui()
        self._refresh_elements(reset_selection=True)
        self._sync_unknowns()
        self._fit_default_view()

    # ── 主题映射 ────────────────────────────────────────────────────────
    def _panel_bg(self) -> str:
        return _text(self.theme.get("terminal_bg")) or _wev.COLOR_PANEL

    def _panel_fg(self) -> str:
        return _text(self.theme.get("terminal_fg")) or _wev.COLOR_TEXT

    def _border_color(self) -> str:
        return _text(self.theme.get("border_dark")) or _wev.COLOR_BORDER

    def _accent_color(self) -> str:
        return _text(self.theme.get("primary")) or "#0284c7"

    def _apply_theme_stylesheet(self) -> None:
        bg = self._panel_bg()
        fg = self._panel_fg()
        border = self._border_color()
        accent = self._accent_color()
        card_bg = _theme_surface(bg, 118, 105)
        chip_bg = _theme_surface(bg, 132, 108)
        chip_hover = _theme_surface(bg, 145, 112)
        badge_bg = _theme_surface(bg, 138, 106)
        pressed_bg = _theme_surface(bg, 92, 112)
        self.setStyleSheet(f"""
            QDialog {{
                background-color: {bg};
                color: {fg};
                font-family: "{_wev.FONT_FAMILY}", "Segoe UI", sans-serif;
                font-size: 12px;
            }}
            QFrame#layerBar {{
                background-color: {card_bg};
                border: 1px solid {border};
                border-radius: 8px;
            }}
            QLabel#layerTitle {{
                color: {_wev.COLOR_MUTED};
                font-size: 11px;
                font-weight: 600;
            }}
            QCheckBox#layerChip {{
                color: {fg};
                spacing: 6px;
                padding: 3px 9px;
                border: 1px solid transparent;
                border-radius: 10px;
                background-color: {chip_bg};
                min-height: 18px;
            }}
            QCheckBox#layerChip:hover {{
                border-color: {accent};
                background-color: {chip_hover};
            }}
            QCheckBox#layerChip:pressed {{
                background-color: {pressed_bg};
            }}
            QCheckBox#layerChip:checked {{
                background-color: {accent};
                color: #ffffff;
                border-color: {accent};
            }}
            QCheckBox#layerChip:disabled {{
                color: {_wev.COLOR_MUTED};
                background-color: {card_bg};
                border-color: transparent;
            }}
            QPushButton {{
                background-color: transparent;
                color: {fg};
                border: 1px solid {border};
                border-radius: 6px;
                padding: 4px 12px;
                min-height: 20px;
            }}
            QPushButton:hover {{
                background-color: {chip_bg};
                border-color: {accent};
            }}
            QPushButton:pressed {{
                background-color: {pressed_bg};
            }}
            QPushButton#fitSelectedBtn {{
                background-color: #0c4a6e;
                color: #e0f2fe;
                border: 1px solid {accent};
                font-weight: 600;
            }}
            QPushButton#fitSelectedBtn:hover {{
                background-color: #155e75;
                border-color: {accent};
            }}
            QPushButton#fitSelectedBtn:pressed {{
                background-color: #082f49;
            }}
            QComboBox {{
                background-color: {chip_bg};
                color: {fg};
                border: 1px solid {border};
                border-radius: 6px;
                padding: 4px 8px;
                min-width: 240px;
            }}
            QComboBox QAbstractItemView {{
                background-color: {chip_bg};
                color: {fg};
                selection-background-color: {accent};
            }}
            QPlainTextEdit {{
                background-color: {card_bg};
                color: {_wev.COLOR_WARN};
                border: 1px solid {border};
                border-radius: 6px;
                padding: 6px;
            }}
            QLabel#statusHint, QLabel#cursorHint {{
                color: {_wev.COLOR_MUTED};
                font-size: 11px;
            }}
            QLabel#locationBadge {{
                background-color: {badge_bg};
                color: {fg};
                border: 1px solid {border};
                border-radius: 10px;
                padding: 6px 10px;
                font-size: 11px;
            }}
        """)

    # ── UI 构建 ─────────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # 顶部第 1 行：图层卡片 + 全图 / 关闭
        bar_widget = QWidget(self)
        bar_layout = QHBoxLayout(bar_widget)
        bar_layout.setContentsMargins(12, 8, 12, 4)
        bar_layout.setSpacing(8)

        layer_bar = QFrame(bar_widget)
        layer_bar.setObjectName("layerBar")
        layer_layout = QHBoxLayout(layer_bar)
        layer_layout.setContentsMargins(10, 6, 10, 6)
        layer_layout.setSpacing(10)
        layer_title = QLabel("图层", layer_bar)
        layer_title.setObjectName("layerTitle")
        layer_layout.addWidget(layer_title)
        for key, label, default in _wev._CHECKBOXES:
            cb = QCheckBox(label, layer_bar)
            cb.setObjectName("layerChip")
            cb.setChecked(default)
            cb.stateChanged.connect(self._redraw)
            self._checkboxes[key] = cb
            layer_layout.addWidget(cb)
        admin_cb = QCheckBox("行政区位置图", layer_bar)
        admin_cb.setObjectName("layerChip")
        admin_cb.setChecked(True)
        admin_cb.stateChanged.connect(self._redraw)
        self._checkboxes["admin"] = admin_cb
        layer_layout.addWidget(admin_cb)

        boundary_cb = QCheckBox("行政区边界", layer_bar)
        boundary_cb.setObjectName("layerChip")
        boundary_cb.setChecked(False)
        boundary_cb.stateChanged.connect(self._redraw)
        self._checkboxes["boundary"] = boundary_cb
        layer_layout.addWidget(boundary_cb)
        layer_layout.addStretch(1)
        bar_layout.addWidget(layer_bar, 1)

        self._cursor_label = QLabel("鼠标位置：—", bar_widget)
        self._cursor_label.setObjectName("cursorHint")
        bar_layout.addWidget(self._cursor_label)

        btn_fit_all = QPushButton("全图", bar_widget)
        btn_fit_all.setObjectName("ghostBtn")
        btn_fit_all.setFixedHeight(28)
        btn_fit_all.setToolTip("缩放至全部元素（含候选分幅）")
        btn_fit_all.clicked.connect(self._fit_all_pushed)
        bar_layout.addWidget(btn_fit_all)

        btn_close = QPushButton("关闭", bar_widget)
        btn_close.setObjectName("ghostBtn")
        btn_close.setFixedHeight(28)
        btn_close.clicked.connect(self.destroy)
        bar_layout.addWidget(btn_close)
        root_layout.addWidget(bar_widget)

        # 顶部第 2 行：位置徽标 + 元素选择器 + 「当前元素适应当前窗口」
        focus_widget = QWidget(self)
        focus_layout = QHBoxLayout(focus_widget)
        focus_layout.setContentsMargins(12, 4, 12, 8)
        focus_layout.setSpacing(8)

        self._location_label = QLabel("", focus_widget)
        self._location_label.setObjectName("locationBadge")
        self._location_label.setMinimumWidth(0)
        self._location_label.setMaximumWidth(560)
        self._location_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        focus_layout.addWidget(self._location_label)

        focus_label = QLabel("当前元素：", focus_widget)
        focus_layout.addWidget(focus_label)

        self._element_combo = QComboBox(focus_widget)
        self._element_combo.setMinimumWidth(280)
        self._element_combo.setFixedHeight(28)
        self._element_combo.currentIndexChanged.connect(self._on_element_selected)
        focus_layout.addWidget(self._element_combo, 1)

        btn_fit_selected = QPushButton("当前元素适应当前窗口", focus_widget)
        btn_fit_selected.setObjectName("fitSelectedBtn")
        btn_fit_selected.setFixedHeight(28)
        btn_fit_selected.clicked.connect(self.fit_selected_element)
        focus_layout.addWidget(btn_fit_selected)

        self._status_label = QLabel("", focus_widget)
        self._status_label.setObjectName("statusHint")
        focus_layout.addWidget(self._status_label, 1)
        root_layout.addWidget(focus_widget)
        self._sync_admin_controls()
        self._update_location_label()

        # 中央画布
        self.canvas = _EnvironmentCanvasWidget(self)
        root_layout.addWidget(self.canvas, 1)

        # 底部：未知项面板
        bottom_widget = QWidget(self)
        bottom_layout = QHBoxLayout(bottom_widget)
        bottom_layout.setContentsMargins(10, 6, 10, 6)
        bottom_layout.setSpacing(8)

        unk_label = QLabel("未知项", bottom_widget)
        unk_label.setStyleSheet(f"color: {_wev.COLOR_MUTED};")
        unk_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        bottom_layout.addWidget(unk_label)

        self._unknown_text = QPlainTextEdit(bottom_widget)
        self._unknown_text.setReadOnly(True)
        self._unknown_text.setFixedHeight(78)
        bottom_layout.addWidget(self._unknown_text, 1)
        root_layout.addWidget(bottom_widget)

        # 两步式连接：PySide6 6.4 之前不接受构造参数里直接给 activated=，
        # 内网 Qt 版本未知；两步写法在所有 6.x 上都可用。
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.activated.connect(self.destroy)

    # ── 公开 API（与 Tk 版保持一致） ───────────────────────────────────
    def show(self):
        if self._destroyed:
            return self
        super().show()
        self._update_location_label()
        self.raise_()
        self.activateWindow()
        self._start_tk_event_pump()
        if not self._user_view:
            self._fit_default_view()
        return self

    def update_model(self, model, focus: Any = None) -> None:
        self.model = _wev._coerce_model(model)
        if focus is not None:
            self._focus = focus
        self._user_view = False
        self._clear_cursor_readout()
        self._refresh_elements(reset_selection=True)
        self._sync_unknowns()
        self._sync_admin_controls()
        self._update_location_label()
        self._fit_default_view()

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self._stop_tk_event_pump()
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
        self._stop_tk_event_pump()
        super().closeEvent(event)

    # ── Tk 宿主事件泵（在 Tkinter 主循环下保持 Qt 窗口响应） ────────────
    def _start_tk_event_pump(self) -> None:
        if self._tk_parent is None or self._tk_pump_id is not None:
            return
        if not hasattr(self._tk_parent, "after"):
            return

        def _pump():
            if self._destroyed:
                self._tk_pump_id = None
                return
            try:
                if hasattr(self._tk_parent, "winfo_exists") and not self._tk_parent.winfo_exists():
                    self.destroy()
                    return
                self._app.processEvents()
                self._tk_pump_id = self._tk_parent.after(30, _pump)
            except Exception:  # noqa: BLE001
                self._tk_pump_id = None

        try:
            self._tk_pump_id = self._tk_parent.after(30, _pump)
        except Exception:  # noqa: BLE001
            self._tk_pump_id = None

    def _stop_tk_event_pump(self) -> None:
        if self._tk_parent is not None and self._tk_pump_id is not None:
            try:
                self._tk_parent.after_cancel(self._tk_pump_id)
            except Exception:  # noqa: BLE001
                pass
        self._tk_pump_id = None

    # ── 元素选择与视角适配 ──────────────────────────────────────────────
    def _refresh_elements(self, reset_selection: bool = False) -> None:
        self._elements = list_selectable_elements(self.model)
        if reset_selection:
            self._selected_element_id = resolve_default_element_id(
                self.model, self._elements, focus=self._focus)
        combo = self._element_combo
        if combo is None:
            return
        combo.blockSignals(True)
        try:
            combo.clear()
            selected_idx = 0
            for idx, elem in enumerate(self._elements):
                combo.addItem(elem["label"], elem["id"])
                if elem["id"] == self._selected_element_id:
                    selected_idx = idx
            combo.setCurrentIndex(selected_idx)
        finally:
            combo.blockSignals(False)

    def selected_element_id(self) -> str:
        return self._selected_element_id

    def select_element(self, element_id: str) -> bool:
        """程序化切换选中元素（仅高亮，不强制跳视角）。"""
        for idx, elem in enumerate(self._elements):
            if elem["id"] == element_id:
                self._selected_element_id = element_id
                if self._element_combo is not None:
                    self._element_combo.blockSignals(True)
                    self._element_combo.setCurrentIndex(idx)
                    self._element_combo.blockSignals(False)
                self._set_status(f"已选中：{elem['label']}（点击「当前元素适应当前窗口」缩放）")
                self._redraw()
                return True
        return False

    def _on_element_selected(self, index: int) -> None:
        if 0 <= index < len(self._elements):
            elem = self._elements[index]
            self._selected_element_id = elem["id"]
            if elem["has_geometry"]:
                self._set_status(f"已选中：{elem['label']}（未自动缩放）")
            else:
                self._set_status(f"已选中：{elem['label']}（该元素无几何范围）")
            self._redraw()

    def _set_status(self, text: str) -> None:
        if self._status_label is not None:
            self._status_label.setText(text)

    def _clear_cursor_readout(self) -> None:
        if self._cursor_label is not None:
            self._cursor_label.setText("鼠标位置：—")

    def _update_cursor_readout(self, screen_x: float, screen_y: float) -> None:
        if self._cursor_label is None:
            return
        mx, my = self._to_model(screen_x, screen_y)
        lonlat = _wev.model_to_lonlat(self.model, mx, my)
        text = _wev.format_lonlat(lonlat)
        self._cursor_label.setText(text if lonlat is None else f"鼠标位置：{text}")

    def _find_element(self, element_id: str) -> Optional[dict]:
        for elem in self._elements:
            if elem["id"] == element_id:
                return elem
        return None

    def fit_selected_element(self) -> bool:
        """只将当前选中元素的 bounds 适配到当前画布。"""
        elem = self._find_element(self._selected_element_id)
        if elem is None or elem["bounds"] is None:
            label = elem["label"] if elem is not None else self._selected_element_id
            self._set_status(f"「{label}」无可用几何范围（未知），未调整视角")
            return False
        self._user_view = False
        self._fit_bounds(elem["bounds"], is_point=(elem["kind"] in ("point", "mast")))
        self._set_status(f"已适应：{elem['label']}")
        return True

    def _fit_default_view(self) -> None:
        target_id = resolve_default_element_id(
            self.model, self._elements, focus=self._focus)
        elem = self._find_element(target_id)
        if elem is not None and elem["bounds"] is not None:
            self._fit_bounds(elem["bounds"], is_point=(elem["kind"] in ("point", "mast")))
            self._set_status(f"默认视角：{elem['label']}")
        else:
            self._fit_bounds(None)
            self._set_status("没有可绘制的几何；见下方未知项")

    def _reset_to_default_view(self) -> None:
        self._user_view = False
        self._fit_default_view()

    def _fit_all_pushed(self) -> None:
        self._user_view = False
        bounds = _wev._visible_bounds(self.model)
        if bounds is None:
            self._set_status("没有可绘制的几何；见下方未知项")
            self._fit_bounds(None)
            return
        self._fit_bounds(bounds)
        self._set_status("已显示：全部元素（全图）")

    # ── 视图变换 ────────────────────────────────────────────────────────
    def _canvas_size(self) -> tuple[int, int]:
        if self.canvas is None:
            return (1000, 560)
        w = int(self.canvas.width())
        h = int(self.canvas.height())
        if w <= 2 or h <= 2:
            return (1000, 560)
        return (w, h)

    def _to_screen(self, x_m: float, y_m: float) -> tuple[float, float]:
        return (x_m * self._scale + self._ox, -y_m * self._scale + self._oy)

    def _to_model(self, screen_x: float, screen_y: float) -> tuple[float, float]:
        if self._scale == 0:
            return (0.0, 0.0)
        return ((screen_x - self._ox) / self._scale,
                -(screen_y - self._oy) / self._scale)

    def _fit_bounds(self, bounds: Optional[tuple], is_point: bool = False) -> None:
        width, height = self._canvas_size()
        if bounds is None:
            self._scale = 1.0
            self._ox = width / 2.0
            self._oy = height / 2.0
            self._redraw()
            return
        x0, y0, x1, y1 = bounds
        min_span = 500.0 if is_point else 1.0
        span_x = max(x1 - x0, min_span)
        span_y = max(y1 - y0, min_span)
        pad = 56.0
        avail_w = max(width - 2.0 * pad, 40.0)
        avail_h = max(height - 2.0 * pad, 40.0)
        scale = min(avail_w / span_x, avail_h / span_y)
        if not math.isfinite(scale) or scale <= 0:
            scale = 1.0
        cx = (x0 + x1) / 2.0
        cy = (y0 + y1) / 2.0
        self._scale = scale
        self._ox = width / 2.0 - cx * scale
        self._oy = height / 2.0 + cy * scale
        self._redraw()

    def _on_wheel_at(self, sx: float, sy: float, delta: float) -> None:
        if delta == 0:
            return
        factor = 1.25 if delta > 0 else 0.8
        mx, my = self._to_model(sx, sy)
        self._scale = max(self._scale * factor, 1e-9)
        self._ox = sx - mx * self._scale
        self._oy = sy + my * self._scale
        self._user_view = True
        self._redraw()

    def _pan_by(self, dx: float, dy: float) -> None:
        self._ox += dx
        self._oy += dy
        self._user_view = True
        self._redraw()

    def _on_canvas_resized(self) -> None:
        if not self._user_view:
            self._fit_default_view()
        else:
            self._redraw()

    # ── 未知项与复选状态 ────────────────────────────────────────────────
    def _sync_unknowns(self) -> None:
        if self._unknown_text is None:
            return
        lines = [str(item) for item in (self.model.get("unknowns") or [])]
        if not lines:
            self._unknown_text.setPlainText("无（所有几何均已定位）")
        else:
            self._unknown_text.setPlainText(
                f"共 {len(lines)} 条：\n" + "\n".join("· " + line for line in lines))

    def _update_location_label(self) -> None:
        label = self._location_label
        if label is None:
            return
        admin = self.model.get("admin") if isinstance(self.model, dict) else None
        display = _wev.format_admin_location(admin)
        text = "位置：{}".format(display or "未识别")
        width = label.width()
        if width < 180:
            width = 420
        width = min(width, 560)
        metrics = QFontMetrics(label.font())
        label.setText(metrics.elidedText(
            text, Qt.TextElideMode.ElideRight, max(width, 120)))

    def _admin_boundary(self) -> Optional[dict]:
        admin = self.model.get("admin") if isinstance(self.model, dict) else None
        if not isinstance(admin, dict):
            return None
        boundary = admin.get("boundary")
        if not isinstance(boundary, dict):
            return None
        rings = boundary.get("rings")
        if isinstance(rings, list) and rings:
            return boundary
        return None

    def _sync_admin_controls(self) -> None:
        try:
            import china_admin
            data_available = bool(china_admin.available())
        except Exception:  # noqa: BLE001
            data_available = False

        admin_cb = self._checkboxes.get("admin")
        if admin_cb is not None:
            admin_cb.setEnabled(data_available)
            admin_cb.setToolTip(
                "行政区位置图" if data_available else "行政区数据不可用")

        boundary_cb = self._checkboxes.get("boundary")
        if boundary_cb is not None:
            boundary_available = data_available and self._admin_boundary() is not None
            boundary_cb.setEnabled(boundary_available)
            boundary_cb.setToolTip(
                "行政区边界" if boundary_available else "行政区边界数据不可用")
            if not boundary_available:
                boundary_cb.setChecked(False)

    def _boundary_color(self, boundary: dict) -> str:
        if _text(boundary.get("label")) == "省界":
            return "#94A3B8"
        return _text(self.theme.get("primary")) or "#D97706"

    def _on(self, key: str) -> bool:
        cb = self._checkboxes.get(key)
        return bool(cb.isChecked()) if cb is not None else True

    def _redraw(self) -> None:
        if self.canvas is not None:
            self.canvas.update()

    # ── QPainter 绘制 ───────────────────────────────────────────────────
    def _paint_canvas(self, p: QPainter, width: int, height: int) -> None:
        gradient = QLinearGradient(0, 0, 0, height)
        gradient.setColorAt(0.0, QColor(_wev.COLOR_BG))
        gradient.setColorAt(1.0, QColor(_wev.COLOR_PANEL))
        p.fillRect(0, 0, width, height, QBrush(gradient))

        if not _wev._model_has_geometry(self.model):
            self._draw_legend(p, width, height)
            self._draw_coverage_panel(p, width, height)
            self._draw_admin_inset(p, width, height)
            p.setPen(QColor(_wev.COLOR_MUTED))
            p.setFont(QFont(_wev.FONT_FAMILY, 10))
            p.drawText(QRectF(0, 0, width, height),
                       Qt.AlignmentFlag.AlignCenter,
                       "没有可绘制的几何；见下方未知项")
            self._draw_canvas_border(p, width, height)
            return

        if self._on("candidates"):
            self._draw_layers(p, self.model.get("candidates") or [],
                              _wev.COLOR_CANDIDATE, fill_alpha=0,
                              dashed=True, kind_prefix="candidate")
        if self._on("terrain"):
            self._draw_indexed_layers(p, "terrain", _wev.COLOR_TERRAIN)
        if self._on("roughness"):
            self._draw_indexed_layers(p, "roughness", _wev.COLOR_ROUGHNESS)
        if self._on("domain"):
            self._draw_domain(p)
        if self._on("points") or self._on("masts"):
            self._draw_points(p)
        if self._on("boundary"):
            self._draw_admin_boundary(p, width, height)

        self._draw_selected_highlight(p)
        self._draw_legend(p, width, height)
        self._draw_coverage_panel(p, width, height)
        self._draw_admin_inset(p, width, height)
        self._draw_canvas_border(p, width, height)

    def _draw_canvas_border(self, p: QPainter, width: int, height: int) -> None:
        p.save()
        try:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(0, 0, 0, 70), 1.0))
            p.drawLine(QPointF(1, 1), QPointF(max(width - 1, 1), 1))
            p.drawLine(QPointF(1, 1), QPointF(1, max(height - 1, 1)))
            p.setPen(QPen(QColor(self._border_color()), 1.0))
            p.drawRect(QRectF(0.5, 0.5, max(width - 1, 0),
                              max(height - 1, 0)))
        finally:
            p.restore()

    def _draw_indexed_layers(self, p: QPainter, nature: str, color_hex: str) -> None:
        layers = self.model.get("layers") or []
        for idx, layer in enumerate(layers):
            if _text(layer.get("nature")).lower() != nature:
                continue
            self._draw_single_rect(
                p, layer, color_hex, fill_alpha=45, dashed=False)

    def _draw_layers(self, p: QPainter, layers: list, color_hex: str,
                     fill_alpha: int = 0, dashed: bool = False,
                     kind_prefix: str = "") -> None:
        for layer in layers or []:
            self._draw_single_rect(p, layer, color_hex,
                                   fill_alpha=fill_alpha, dashed=dashed)

    def _draw_single_rect(self, p: QPainter, layer: dict, color_hex: str,
                          fill_alpha: int = 0, dashed: bool = False,
                          pen_width: float = 2.0) -> None:
        bounds = _rect_bounds(layer)
        if bounds is None:
            return
        x0, y0, x1, y1 = bounds
        sx0, sy0 = self._to_screen(x0, y1)
        sx1, sy1 = self._to_screen(x1, y0)
        rect = QRectF(min(sx0, sx1), min(sy0, sy1),
                      abs(sx1 - sx0), abs(sy1 - sy0))
        color = QColor(color_hex)
        pen = QPen(color, pen_width)
        if dashed:
            pen.setStyle(Qt.PenStyle.DashLine)
        p.setPen(pen)
        if fill_alpha > 0:
            fill = QColor(color)
            fill.setAlpha(fill_alpha)
            p.setBrush(QBrush(fill))
        else:
            p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(rect)

    def _draw_domain(self, p: QPainter, highlight: bool = False) -> None:
        domain = self.model.get("domain") or {}
        square = domain.get("square") or []
        if len(square) >= 3:
            pts = []
            for pt in square:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    sx, sy = self._to_screen(float(pt[0]), float(pt[1]))
                    pts.append(QPointF(sx, sy))
            if len(pts) >= 3:
                pen = QPen(QColor("#ffffff" if highlight else _wev.COLOR_DOMAIN_SQUARE),
                           3.5 if highlight else 2.0)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPolygon(QPolygonF(pts))

        ox, oy = self._to_screen(0.0, 0.0)
        inner = _num((domain.get("inner_circle") or {}).get("r_m"))
        outer = _num((domain.get("outer_circle") or {}).get("r_m"))
        p.setBrush(Qt.BrushStyle.NoBrush)
        if outer and outer > 0:
            r = outer * self._scale
            pen = QPen(QColor("#ffffff" if highlight else _wev.COLOR_DOMAIN_OUTER),
                       3.0 if highlight else 2.0)
            pen.setStyle(Qt.PenStyle.DashLine)
            p.setPen(pen)
            p.drawEllipse(QPointF(ox, oy), r, r)
        if inner and inner > 0:
            r = inner * self._scale
            p.setPen(QPen(QColor(_wev.COLOR_DOMAIN_INNER), 2.0))
            p.drawEllipse(QPointF(ox, oy), r, r)

        p.setPen(QPen(QColor(_wev.COLOR_MUTED), 1.0))
        p.drawLine(QPointF(ox - 8, oy), QPointF(ox + 8, oy))
        p.drawLine(QPointF(ox, oy - 8), QPointF(ox, oy + 8))

    def _draw_points(self, p: QPainter) -> None:
        show_labels = self._on("labels")
        p.setFont(QFont(_wev.FONT_FAMILY, 8))
        for point in self.model.get("points") or []:
            xm, ym = _num(point.get("x_m")), _num(point.get("y_m"))
            if xm is None or ym is None:
                continue
            category = _text(point.get("category")).upper()
            if category == "CFT":
                if not self._on("masts"):
                    continue
            elif not self._on("points"):
                continue
            sx, sy = self._to_screen(xm, ym)
            if category == "CFT":
                p.setPen(QPen(QColor("#7f1d1d"), 1.0))
                p.setBrush(QBrush(QColor(_wev.COLOR_MAST)))
                p.drawPolygon(QPolygonF(_star_qpoints(sx, sy, 9.0)))
            else:
                p.setPen(QPen(QColor(_wev.COLOR_POINT), 2.0))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPointF(sx, sy), 7.0, 7.0)
                p.setBrush(QBrush(QColor(_wev.COLOR_POINT)))
                p.drawEllipse(QPointF(sx, sy), 2.2, 2.2)

            name = _text(point.get("name"))
            if show_labels and name:
                p.setPen(QColor("#cbd5e1"))
                p.drawText(QPointF(sx + 11, sy + 4), name)

    def _draw_selected_highlight(self, p: QPainter) -> None:
        sel = self._selected_element_id
        if not sel or sel == "all":
            return
        if sel == "domain":
            if self._on("domain"):
                self._draw_domain(p, highlight=True)
            return
        elem = self._find_element(sel)
        if elem is None or not elem["has_geometry"]:
            return
        kind = elem["kind"]
        idx = elem["index"]
        if kind.startswith("layer:") and idx is not None:
            layers = self.model.get("layers") or []
            if 0 <= idx < len(layers):
                self._draw_single_rect(
                    p, layers[idx], "#fde047", fill_alpha=0, dashed=False, pen_width=3.5)
        elif kind == "candidate" and idx is not None:
            cands = self.model.get("candidates") or []
            if 0 <= idx < len(cands):
                self._draw_single_rect(
                    p, cands[idx], "#fde047", fill_alpha=18, dashed=True, pen_width=3.5)
        elif kind in ("point", "mast") and idx is not None:
            pts = self.model.get("points") or []
            if 0 <= idx < len(pts):
                xm, ym = _num(pts[idx].get("x_m")), _num(pts[idx].get("y_m"))
                if xm is not None and ym is not None:
                    sx, sy = self._to_screen(xm, ym)
                    p.setPen(QPen(QColor("#fde047"), 2.5))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawEllipse(QPointF(sx, sy), 13.0, 13.0)

    def _draw_legend(self, p: QPainter, width: int, height: int) -> None:
        rows = [
            ("计算域", _wev.COLOR_DOMAIN_SQUARE, "square"),
            ("地形分幅", _wev.COLOR_TERRAIN, "fill"),
            ("粗糙度分幅", _wev.COLOR_ROUGHNESS, "fill"),
            ("机位点", _wev.COLOR_POINT, "ring"),
            ("测风塔", _wev.COLOR_MAST, "star"),
            ("候选分幅", _wev.COLOR_CANDIDATE, "dash"),
        ]
        boundary = self._admin_boundary()
        if self._on("boundary") and boundary is not None:
            rows.append((_text(boundary.get("label")) or "边界",
                         self._boundary_color(boundary), "boundary"))
        top, left = 12, 12
        row_h = 22
        box_w = 160
        header_h = 28
        box_h = header_h + row_h * len(rows) + 8
        if height < box_h + 20:
            return
        p.setPen(QPen(QColor(_wev.COLOR_BORDER), 1.0))
        p.setBrush(QBrush(QColor(_wev.COLOR_PANEL)))
        p.drawRoundedRect(QRectF(left, top, box_w, box_h), 6.0, 6.0)

        p.setFont(QFont(_wev.FONT_FAMILY, 9))
        p.setPen(QColor(_wev.COLOR_TEXT))
        p.drawText(QPointF(left + 12, top + 18), "图例")
        p.setPen(QPen(QColor(_wev.COLOR_BORDER), 1.0))
        p.drawLine(QPointF(left + 10, top + header_h - 6),
                   QPointF(left + box_w - 10, top + header_h - 6))
        p.setFont(QFont(_wev.FONT_FAMILY, 8))
        for index, (label, color_hex, style) in enumerate(rows):
            cy = top + header_h + row_h * index + row_h / 2.0
            cx = left + 22
            color = QColor(color_hex)
            if style == "square":
                p.setPen(QPen(color, 2.0))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(QRectF(cx - 7, cy - 7, 14, 14))
            elif style == "fill":
                p.setPen(QPen(color, 1.0))
                p.setBrush(QBrush(color))
                p.drawRect(QRectF(cx - 7, cy - 7, 14, 14))
            elif style == "ring":
                p.setPen(QPen(color, 2.0))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPointF(cx, cy), 7.0, 7.0)
            elif style == "star":
                p.setPen(QPen(color, 1.0))
                p.setBrush(QBrush(color))
                p.drawPolygon(QPolygonF(_star_qpoints(cx, cy, 8.0)))
            elif style == "boundary":
                pen = QPen(color, 1.4)
                pen.setStyle(Qt.PenStyle.DashLine)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawLine(QPointF(cx - 7, cy), QPointF(cx + 7, cy))
            else:
                pen = QPen(color, 1.5)
                pen.setStyle(Qt.PenStyle.DashLine)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(QRectF(cx - 7, cy - 7, 14, 14))

            p.setPen(QColor(_wev.COLOR_TEXT))
            p.drawText(QPointF(cx + 16, cy + 4), label)

    def _draw_coverage_panel(self, p: QPainter, width: int, height: int) -> None:
        coverage = self.model.get("coverage") or {}
        font = QFont(_wev.FONT_FAMILY, 9)
        p.setFont(font)
        fm = p.fontMetrics()
        entries = []
        for nature in _wev.NATURES:
            item = coverage.get(nature) or {}
            text = _text(item.get("text")) or "{}覆盖：未知".format(
                _wev.NATURE_LABELS[nature])
            entries.append((text, item.get("state")))

        panel_w = max(fm.horizontalAdvance(text) for text, _ in entries) + 32
        panel_w = min(max(panel_w, 230), max(width - 200, 230))
        panel_h = 24 * len(entries) + 30
        left = max(width - 12 - panel_w, 172)
        top = 12
        if width < 400 or height < panel_h + 40:
            return

        p.setPen(QPen(QColor(_wev.COLOR_BORDER), 1.0))
        p.setBrush(QBrush(QColor(_wev.COLOR_PANEL)))
        p.drawRoundedRect(QRectF(left, top, panel_w, panel_h), 6.0, 6.0)

        p.setFont(QFont(_wev.FONT_FAMILY, 8))
        p.setPen(QColor(_wev.COLOR_MUTED))
        p.drawText(QPointF(left + 12, top + 16), "覆盖结论")
        p.setPen(QPen(QColor(_wev.COLOR_BORDER), 1.0))
        p.drawLine(QPointF(left + 10, top + 22),
                   QPointF(left + panel_w - 10, top + 22))

        p.setFont(font)
        for index, (text, state) in enumerate(entries):
            color = _wev.COLOR_WARN if state == "unknown" else _wev.COLOR_WHITE
            p.setPen(QColor(color))
            p.drawText(QPointF(left + 12, top + 40 + 24 * index), text)

    def _draw_admin_boundary(self, p: QPainter, width: int,
                             height: int) -> None:
        boundary = self._admin_boundary()
        if boundary is None:
            return
        rings = boundary.get("rings") or []
        adcode = _text(boundary.get("adcode"))
        key = (adcode, id(rings))
        path = self._admin_boundary_path_cache.get(key)
        if path is None:
            path = QPainterPath()
            path.setFillRule(Qt.FillRule.OddEvenFill)
            added = False
            for ring in rings:
                if not isinstance(ring, (list, tuple)) or len(ring) < 2:
                    continue
                first = True
                for pair in ring:
                    if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                        continue
                    x, y = _num(pair[0]), _num(pair[1])
                    if x is None or y is None:
                        continue
                    if first:
                        path.moveTo(x, y)
                        first = False
                    else:
                        path.lineTo(x, y)
                if not first:
                    path.closeSubpath()
                    added = True
            if not added:
                return
            self._admin_boundary_path_cache[key] = path

        color_hex = self._boundary_color(boundary)
        color = QColor(color_hex)
        pen = QPen(color, 1.1 if _text(boundary.get("label")) == "省界" else 1.4)
        pen.setCosmetic(True)
        pen.setStyle(Qt.PenStyle.DashLine)
        fill = QColor(color)
        fill.setAlpha(12)
        p.save()
        try:
            p.setClipRect(0, 0, width, height)
            p.translate(self._ox, self._oy)
            p.scale(self._scale, -self._scale)
            p.setPen(pen)
            p.setBrush(QBrush(fill))
            p.drawPath(path)
        finally:
            p.restore()

    # ── 中国行政区位置示意（左下角 inset） ─────────────────────────────
    def _draw_admin_inset(self, p: QPainter, width: int, height: int) -> None:
        if not self._on("admin"):
            return
        admin = self.model.get("admin") if isinstance(self.model, dict) else None
        if not isinstance(admin, dict) or not admin:
            return
        try:
            self._draw_admin_inset_impl(p, width, height, admin)
        except Exception:  # noqa: BLE001 —— inset 失败不能拖垮主图绘制
            pass

    def _draw_admin_inset_impl(self, p: QPainter, width: int, height: int,
                               admin: dict) -> None:
        margin = 12.0
        panel_w, panel_h = 220.0, 170.0
        if width < panel_w + 2 * margin or height < panel_h + 2 * margin:
            panel_w, panel_h = 180.0, 140.0
        if width < 560 or height < 380:
            return

        x0 = margin
        y1 = height - margin
        y0 = y1 - panel_h
        x1 = x0 + panel_w
        panel_bg = QColor(self._panel_bg())
        panel_border = QColor(self._border_color())
        panel_fg = QColor(self._panel_fg())
        accent = self._accent_color()

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 60))
        p.drawRoundedRect(
            QRectF(x0 + 1.5, y0 + 2.0, panel_w, panel_h), 8.0, 8.0)
        p.setPen(QPen(panel_border, 1.0))
        p.setBrush(QBrush(panel_bg))
        p.drawRoundedRect(QRectF(x0, y0, panel_w, panel_h), 8.0, 8.0)

        p.setFont(QFont(_wev.FONT_FAMILY, 8))
        p.setPen(QColor(_wev.COLOR_MUTED))
        p.drawText(QPointF(x0 + 10, y0 + 16), "位置示意")

        map_left = x0 + 10
        map_top = y0 + 22
        map_w = max(int(round(panel_w - 20)), 1)
        map_h = max(int(round(panel_h - 54)), 1)
        province_adcode = _text(admin.get("province_adcode"))
        key = (map_w, map_h, province_adcode, accent)
        pixmap = self._admin_pixmap_cache.get(key)
        if pixmap is None:
            pixmap = self._build_admin_pixmap(
                map_w, map_h, province_adcode, accent)
            if pixmap is not None:
                self._admin_pixmap_cache[key] = pixmap
        if pixmap is not None:
            p.drawPixmap(int(round(map_left)), int(round(map_top)), pixmap)

        project = _admin_projector(map_w, map_h)
        center = (self.model.get("frame") or {}).get("center") or {}
        lon = _num(center.get("lon"))
        lat = _num(center.get("lat"))
        if lon is not None and lat is not None:
            px, py = project(lon, lat)
            if 0.0 <= px <= map_w and 0.0 <= py <= map_h:
                p.setPen(QPen(QColor("#7f1d1d"), 1.0))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(
                    QPointF(map_left + px, map_top + py), 5.0, 5.0)
                p.setPen(QPen(QColor("#ffffff"), 1.2))
                p.setBrush(QBrush(QColor("#DC2626")))
                p.drawEllipse(
                    QPointF(map_left + px, map_top + py), 3.8, 3.8)

        display = _text(admin.get("display")) or "位置未知"
        display_font = QFont(_wev.FONT_FAMILY, 9)
        display_font.setBold(True)
        p.setFont(display_font)
        p.setPen(panel_fg)
        fm = p.fontMetrics()
        text = fm.elidedText(
            display, Qt.TextElideMode.ElideRight, max(int(panel_w - 20), 40))
        p.drawText(QPointF(x0 + 10, y1 - 22), text)

        boundary = admin.get("boundary")
        if isinstance(boundary, dict):
            distance = _num(boundary.get("distance_m"))
            label = _text(boundary.get("label"))
            if distance is not None and label:
                p.setFont(QFont(_wev.FONT_FAMILY, 8))
                p.setPen(QColor(_wev.COLOR_MUTED))
                p.drawText(
                    QPointF(x0 + 10, y1 - 7),
                    "距{} {}".format(label, _format_distance_km(distance)))

    def _build_admin_pixmap(self, map_w: int, map_h: int,
                            province_adcode: str,
                            accent: str) -> Optional[QPixmap]:
        try:
            import china_admin
            features = china_admin.country_features()
        except Exception:  # noqa: BLE001
            return None
        if not features:
            return None

        pixmap = QPixmap(map_w, map_h)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        try:
            project = _admin_projector(map_w, map_h)
            fill = QColor("#E2E8F0")
            edge = QColor("#94A3B8")
            highlight_fill = QColor("#38BDF8")
            highlight_fill.setAlpha(150)
            highlight_edge = QColor(accent or "#0284C7")
            for feature in features:
                properties = feature.get("properties") or {}
                adcode = _text(properties.get("adcode"))
                if not adcode.isdigit():
                    continue
                path = _admin_feature_path(feature, project)
                if path is None:
                    continue
                painter.setPen(QPen(edge, 0.8))
                painter.setBrush(QBrush(fill))
                painter.drawPath(path)

            for feature in features:
                properties = feature.get("properties") or {}
                if _text(properties.get("adcode")) != province_adcode:
                    continue
                path = _admin_feature_path(feature, project)
                if path is None:
                    continue
                painter.setPen(QPen(highlight_edge, 1.4))
                painter.setBrush(QBrush(highlight_fill))
                painter.drawPath(path)
                break
        finally:
            painter.end()
        return pixmap


def open_environment_view_qt(parent, model, theme=None,
                             focus: Any = None) -> EnvironmentMapDialogQt:
    """用 PySide6 打开覆盖可视化窗口并 show()。"""
    dialog = EnvironmentMapDialogQt(parent, model, theme=theme, focus=focus)
    dialog.show()
    return dialog
