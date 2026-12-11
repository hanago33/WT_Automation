# -*- coding: utf-8 -*-
"""PySide6 商业级 MUP 三大资料库（气象 / 地理信息 / 风机机型）管理与统计视图。

可作为独立标签页嵌入 `BatchToolsWorkbenchQt`，也可通过 `open_library_catalog_qt`
独立打开。设计特点：
- 顶部 4 枚 KPI 统计卡片（支持点击切换大类）；
- 左侧可排序/搜索/筛选（仅看未引用 / 隐藏内置样本）的主台账表；
- 右侧主从联动详情区：属性概览 + 引用链列表 + 领域可视化面板
  （气象分高度完备度矩阵 / 地理 WGS84 范围对比图 / 风机功率与 Ct 交互曲线图）；
- 编辑与删除严格走安全护栏：默认拒绝主库、强制 `check_references`、内置只读
  （`AccessLevel==0`）拦截、`apply=False` 生成 `plan.json` + `rollback.sql`。
"""

from __future__ import annotations

import inspect
import logging
import math
import os
import queue
import threading
from typing import Any, Callable, Optional

import mup_library_catalog as mlc
import wt_library_cache as wlc
import wt_theme_qt as _qt_theme

logger = logging.getLogger(__name__)

SEARCH_DEBOUNCE_MS = 250

try:
    from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPointF, QRectF, QTimer, Qt
    from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
    from PySide6.QtWidgets import (
        QAbstractItemView,
        QCheckBox,
        QComboBox,
        QDialog,
        QDialogButtonBox,
        QDoubleSpinBox,
        QFileDialog,
        QFormLayout,
        QFrame,
        QHBoxLayout,
        QHeaderView,
        QLabel,
        QLineEdit,
        QListWidget,
        QListWidgetItem,
        QMessageBox,
        QPlainTextEdit,
        QProgressBar,
        QPushButton,
        QSplitter,
        QStackedWidget,
        QTableView,
        QTableWidget,
        QTableWidgetItem,
        QVBoxLayout,
        QWidget,
    )
    QT_AVAILABLE = True
except Exception:  # noqa: BLE001
    QT_AVAILABLE = False


DOMAIN_WEATHER = "weather"
DOMAIN_GEODATA = "geodata"
DOMAIN_TURBINE = "turbine"

_WEATHER_HEADERS = ["名称", "高度(m)", "完整度", "观测区间", "引用(硬/软)", "归属", "级别"]
_GEODATA_HEADERS = ["标题", "类别", "来源", "EPSG", "体积(KB)", "覆盖", "引用", "归属"]
_TURBINE_HEADERS = ["机型名称", "型号", "直径 / 额定", "轮毂(m)", "可用版本", "引用", "归属"]


def _supports_kwarg(fn: Any, kw: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
        return kw in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        return False


def _domain_headers(domain: str) -> list[str]:
    if domain == DOMAIN_WEATHER:
        return list(_WEATHER_HEADERS)
    if domain == DOMAIN_GEODATA:
        return list(_GEODATA_HEADERS)
    return list(_TURBINE_HEADERS)


def _format_ledger_cell(domain: str, item_obj: Any, col: int) -> str:
    """三域主台账单元格纯函数格式化（供虚拟模型 DisplayRole 复用，避免多套口径）。"""
    if domain == DOMAIN_WEATHER:
        w = item_obj
        if col == 0:
            return w.name
        if col == 1:
            return ",".join(f"{h:g}" for h in w.heights) or "—"
        if col == 2:
            return "✓ 完整" if w.is_complete else "⚠ 缺项"
        if col == 3:
            return f"{w.start_date[:10]}~{w.end_date[:10]}" if w.start_date else "—"
        if col == 4:
            return f"{w.ref_count} / {w.soft_ref_count}"
        if col == 5:
            return w.owner_login or "—"
        if col == 6:
            return "内置" if w.is_builtin else "自定义"
        return ""
    if domain == DOMAIN_GEODATA:
        g = item_obj
        if col == 0:
            return g.title
        if col == 1:
            return g.nature_label
        if col == 2:
            return g.kind.upper()
        if col == 3:
            return str(g.epsg or "—")
        if col == 4:
            return f"{g.size / 1024.0:.1f}" if g.size else "0"
        if col == 5:
            return "有范围" if g.bounds_wgs84 else "无"
        if col == 6:
            return str(g.ref_count)
        if col == 7:
            return g.owner_login or "—"
        return ""
    t = item_obj
    if col == 0:
        return t.name
    if col == 1:
        return t.turbine_model or "—"
    if col == 2:
        d_txt = f"D{t.rotor_diameter:g}m" if t.rotor_diameter else "—"
        p_txt = f"{t.rated_power_mw:g}MW" if t.rated_power_mw else "—"
        return f"{d_txt} / {p_txt}"
    if col == 3:
        return ",".join(f"{h:g}" for h in t.hub_heights) or "—"
    if col == 4:
        return f"{t.usable_version_count}/{len(t.versions)}"
    if col == 5:
        return str(t.ref_count)
    if col == 6:
        return t.owner_login or "—"
    return ""


def _ledger_sort_key(domain: str, item_obj: Any, col: int) -> Any:
    """按显示语义生成排序键：数值列按数值、文本列按 casefold。"""
    if domain == DOMAIN_WEATHER:
        if col == 1:
            return (1, tuple(item_obj.heights)) if item_obj.heights else (0, ())
        if col == 4:
            return (int(item_obj.ref_count or 0), int(item_obj.soft_ref_count or 0))
        return _format_ledger_cell(domain, item_obj, col).casefold()
    if domain == DOMAIN_GEODATA:
        if col == 3:
            return int(item_obj.epsg or 0)
        if col == 4:
            return float(item_obj.size or 0)
        if col == 6:
            return int(item_obj.ref_count or 0)
        return _format_ledger_cell(domain, item_obj, col).casefold()
    if col == 2:
        return (float(item_obj.rotor_diameter or 0.0), float(item_obj.rated_power_mw or 0.0))
    if col == 3:
        return (1, tuple(item_obj.hub_heights)) if item_obj.hub_heights else (0, ())
    if col == 4:
        return (int(item_obj.usable_version_count), len(item_obj.versions))
    if col == 5:
        return int(item_obj.ref_count or 0)
    return _format_ledger_cell(domain, item_obj, col).casefold()


def _make_item(text: str, user_id: str = "", align: Optional[int] = None) -> "QTableWidgetItem":
    align = Qt.AlignmentFlag.AlignLeft if align is None else align
    item = QTableWidgetItem(str(text))
    item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
    item.setTextAlignment(int(align) | Qt.AlignmentFlag.AlignVCenter)
    if user_id:
        item.setData(Qt.ItemDataRole.UserRole, str(user_id))
    return item


def _setup_table(table: "QTableWidget", headers: list[str], stretch_col: int = 0) -> None:
    table.setColumnCount(len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setAlternatingRowColors(True)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.verticalHeader().setVisible(False)
    table.setSortingEnabled(True)
    hh = table.horizontalHeader()
    hh.setStretchLastSection(False)
    for i in range(len(headers)):
        mode = QHeaderView.ResizeMode.Stretch if i == stretch_col else QHeaderView.ResizeMode.ResizeToContents
        hh.setSectionResizeMode(i, mode)


# ── 可视化子控件 1：风机功率 (kW) & 推力系数 (Ct) 交互曲线图 ────────────────


if QT_AVAILABLE:

    def _ledger_cell_alignment(domain: str, col: int) -> int:
        align = Qt.AlignmentFlag.AlignLeft
        if domain == DOMAIN_WEATHER and col in (4, 6):
            align = Qt.AlignmentFlag.AlignCenter
        elif domain == DOMAIN_GEODATA:
            if col == 4:
                align = Qt.AlignmentFlag.AlignRight
            elif col == 6:
                align = Qt.AlignmentFlag.AlignCenter
        elif domain == DOMAIN_TURBINE and col in (4, 5):
            align = Qt.AlignmentFlag.AlignCenter
        return int(align) | int(Qt.AlignmentFlag.AlignVCenter)

    class _LedgerTableModel(QAbstractTableModel):
        """三大资料库主台账虚拟化表格模型（按可见行按需渲染，支持 10k~50k 行流畅筛选与排序）。"""

        def __init__(self, parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self._domain = DOMAIN_WEATHER
            self._headers = _domain_headers(DOMAIN_WEATHER)
            self._rows: list[Any] = []

        def set_rows(self, domain: str, rows: list[Any]) -> None:
            self.beginResetModel()
            self._domain = domain
            self._headers = _domain_headers(domain)
            self._rows = list(rows or [])
            self.endResetModel()

        def domain(self) -> str:
            return self._domain

        def entry_at(self, row: int) -> Optional[Any]:
            if 0 <= row < len(self._rows):
                return self._rows[row]
            return None

        def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
            if parent.isValid():
                return 0
            return len(self._rows)

        def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
            if parent.isValid():
                return 0
            return len(self._headers)

        def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
            if not index.isValid():
                return None
            row = index.row()
            col = index.column()
            if not (0 <= row < len(self._rows)) or not (0 <= col < len(self._headers)):
                return None
            item_obj = self._rows[row]
            if role == Qt.ItemDataRole.DisplayRole:
                return _format_ledger_cell(self._domain, item_obj, col)
            if role == Qt.ItemDataRole.TextAlignmentRole:
                return _ledger_cell_alignment(self._domain, col)
            if role == Qt.ItemDataRole.UserRole:
                return str(getattr(item_obj, "id", "") or "")
            return None

        def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # noqa: N802
            if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
                if 0 <= section < len(self._headers):
                    return self._headers[section]
            return None

        def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:
            if not (0 <= column < len(self._headers)):
                return
            self.layoutAboutToBeChanged.emit()
            try:
                # 重排前记住持久索引对应的条目对象，重排后按对象身份映射到新行号。
                # 当前 UI 在 layoutChanged 里会清空选中；这里仍成对重映射，避免以后
                # 改成“排序保选中”时选中错行（codebuddy 复审 P2-3）。
                old_indexes = self.persistentIndexList()
                old_objects = [
                    self._rows[idx.row()]
                    if 0 <= idx.row() < len(self._rows) else None
                    for idx in old_indexes
                ]
                reverse = order == Qt.SortOrder.DescendingOrder
                self._rows.sort(
                    key=lambda obj: _ledger_sort_key(self._domain, obj, column),
                    reverse=reverse,
                )
                row_by_object = {id(obj): row for row, obj in enumerate(self._rows)}
                new_indexes = []
                for old, obj in zip(old_indexes, old_objects):
                    row = row_by_object.get(id(obj)) if obj is not None else None
                    new_indexes.append(
                        self.index(row, old.column())
                        if row is not None else QModelIndex())
                self.changePersistentIndexList(old_indexes, new_indexes)
            finally:
                self.layoutChanged.emit()

    class TurbineCurveChartWidget(QWidget):
        """使用 QPainter 绘制风机功率曲线（实线/左轴 kW）与推力系数 Ct 曲线（虚线/右轴）。"""

        def __init__(self, theme: Optional[dict] = None, parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self._p = _qt_theme.resolve_palette(theme)
            self._series: list[dict[str, Any]] = []
            self._hover_ws: Optional[float] = None
            self.setMinimumHeight(230)
            self.setMouseTracking(True)

        def set_series(self, series: list[dict[str, Any]]) -> None:
            self._series = list(series or [])
            self._hover_ws = None
            self.update()

        def series_count(self) -> int:
            return len(self._series)

        def _bounds(self) -> tuple[float, float, float, float]:
            all_ws = [pt[0] for s in self._series for pt in (s.get("points") or [])]
            p_vals = [pt[1] for s in self._series if s.get("mode") == "power" for pt in (s.get("points") or [])]
            c_vals = [pt[1] for s in self._series if s.get("mode") == "thrust" for pt in (s.get("points") or [])]
            min_x = 0.0
            max_x = max(25.0, max(all_ws) * 1.05) if all_ws else 25.0
            max_p = max(1000.0, max(p_vals) * 1.12) if p_vals else 5000.0
            max_c = max(1.0, max(c_vals) * 1.15) if c_vals else 1.2
            return min_x, max_x, max_p, max_c

        def mouseMoveEvent(self, event) -> None:  # noqa: N802
            if not self._series:
                return
            plot = self._plot_rect()
            x = event.position().x()
            if plot.left() <= x <= plot.right():
                min_x, max_x, _, _ = self._bounds()
                ratio = (x - plot.left()) / max(1.0, plot.width())
                self._hover_ws = min_x + ratio * (max_x - min_x)
                self.update()

        def leaveEvent(self, event) -> None:  # noqa: N802
            if self._hover_ws is not None:
                self._hover_ws = None
                self.update()

        def _plot_rect(self) -> QRectF:
            return QRectF(56, 26, max(40, self.width() - 108), max(40, self.height() - 56))

        @staticmethod
        def _interp(points: list[tuple[float, float]], ws: float) -> Optional[float]:
            if not points:
                return None
            if ws <= points[0][0]:
                return points[0][1]
            if ws >= points[-1][0]:
                return points[-1][1]
            for i in range(1, len(points)):
                x0, y0 = points[i - 1]
                x1, y1 = points[i]
                if x0 <= ws <= x1 and x1 > x0:
                    t = (ws - x0) / (x1 - x0)
                    return y0 + t * (y1 - y0)
            return None

        def paintEvent(self, event) -> None:  # noqa: N802
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            bg = QColor(self._p.get("card", "#ffffff"))
            border = QColor(self._p.get("border", "#e2e8f0"))
            text_c = QColor(self._p.get("text", "#0f172a"))
            muted_c = QColor(self._p.get("muted", "#64748b"))

            painter.fillRect(self.rect(), bg)
            painter.setPen(QPen(border, 1))
            painter.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 6, 6)

            plot = self._plot_rect()
            if not self._series:
                painter.setPen(muted_c)
                painter.setFont(QFont("Microsoft YaHei UI", 9))
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "暂无可解码的功率 / Ct 曲线")
                return

            min_x, max_x, max_p, max_c = self._bounds()

            # 网格线与刻度
            grid_pen = QPen(QColor("#e2e8f0"), 1, Qt.PenStyle.DotLine)
            painter.setFont(QFont("Microsoft YaHei UI", 8))
            for i in range(5):
                frac = i / 4.0
                gy = plot.bottom() - frac * plot.height()
                painter.setPen(grid_pen)
                painter.drawLine(QPointF(plot.left(), gy), QPointF(plot.right(), gy))
                painter.setPen(muted_c)
                painter.drawText(
                    QRectF(4, gy - 8, 48, 16),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    f"{frac * max_p:.0f}",
                )
                painter.drawText(
                    QRectF(plot.right() + 4, gy - 8, 44, 16),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    f"{frac * max_c:.2f}",
                )

            for i in range(6):
                frac = i / 5.0
                gx = plot.left() + frac * plot.width()
                painter.setPen(grid_pen)
                painter.drawLine(QPointF(gx, plot.top()), QPointF(gx, plot.bottom()))
                painter.setPen(muted_c)
                ws_val = min_x + frac * (max_x - min_x)
                painter.drawText(
                    QRectF(gx - 22, plot.bottom() + 4, 44, 16),
                    Qt.AlignmentFlag.AlignCenter,
                    f"{ws_val:.0f}",
                )

            # 坐标轴标签
            painter.setPen(text_c)
            painter.drawText(QRectF(8, 4, 140, 18), Qt.AlignmentFlag.AlignLeft, "功率 P (kW)")
            painter.drawText(QRectF(self.width() - 120, 4, 110, 18), Qt.AlignmentFlag.AlignRight, "推力系数 Ct")
            painter.drawText(
                QRectF(plot.left(), plot.bottom() + 14, plot.width(), 16),
                Qt.AlignmentFlag.AlignCenter,
                "风速 V (m/s)",
            )

            power_series = [s for s in self._series if s.get("mode") == "power"]
            thrust_series = [s for s in self._series if s.get("mode") == "thrust"]

            def _to_xy(ws: float, val: float, max_y: float) -> QPointF:
                px = plot.left() + ((ws - min_x) / max(1e-6, max_x - min_x)) * plot.width()
                py = plot.bottom() - (max(0.0, val) / max(1e-6, max_y)) * plot.height()
                return QPointF(px, py)

            # 先画主功率曲线浅面积底色
            for idx, s in enumerate(power_series):
                pts = s.get("points") or []
                if len(pts) < 2:
                    continue
                path = QPainterPath()
                first = _to_xy(pts[0][0], pts[0][1], max_p)
                path.moveTo(first)
                for ws, val in pts[1:]:
                    path.lineTo(_to_xy(ws, val, max_p))
                if idx == 0:
                    fill_path = QPainterPath(path)
                    fill_path.lineTo(QPointF(_to_xy(pts[-1][0], 0.0, max_p).x(), plot.bottom()))
                    fill_path.lineTo(QPointF(first.x(), plot.bottom()))
                    fill_path.closeSubpath()
                    painter.fillPath(fill_path, QColor(37, 99, 235, 24))
                color = QColor("#2563eb") if idx == 0 else QColor("#60a5fa")
                painter.setPen(QPen(color, 2.2 if idx == 0 else 1.5))
                painter.drawPath(path)

            # 再画推力 Ct 虚线
            for idx, s in enumerate(thrust_series):
                pts = s.get("points") or []
                if len(pts) < 2:
                    continue
                path = QPainterPath()
                path.moveTo(_to_xy(pts[0][0], pts[0][1], max_c))
                for ws, val in pts[1:]:
                    path.lineTo(_to_xy(ws, val, max_c))
                color = QColor("#0d9488") if idx == 0 else QColor("#5eead4")
                pen = QPen(color, 2.0 if idx == 0 else 1.3, Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.drawPath(path)

            # 鼠标悬停十字线与数值提示
            if self._hover_ws is not None:
                hx = plot.left() + ((self._hover_ws - min_x) / max(1e-6, max_x - min_x)) * plot.width()
                painter.setPen(QPen(QColor("#94a3b8"), 1, Qt.PenStyle.DashLine))
                painter.drawLine(QPointF(hx, plot.top()), QPointF(hx, plot.bottom()))
                parts = [f"V={self._hover_ws:.1f}m/s"]
                if power_series:
                    pv = self._interp(power_series[0].get("points") or [], self._hover_ws)
                    if pv is not None:
                        parts.append(f"P={pv:.0f}kW")
                if thrust_series:
                    cv = self._interp(thrust_series[0].get("points") or [], self._hover_ws)
                    if cv is not None:
                        parts.append(f"Ct={cv:.3f}")
                tip = "  ".join(parts)
                painter.setFont(QFont("Microsoft YaHei UI", 8, QFont.Weight.Bold))
                painter.fillRect(QRectF(plot.left() + 6, plot.top() + 4, 215, 20), QColor(15, 23, 42, 210))
                painter.setPen(QColor("#ffffff"))
                painter.drawText(QRectF(plot.left() + 12, plot.top() + 4, 205, 20), Qt.AlignmentFlag.AlignVCenter, tip)

    # ── 可视化子控件 2：地理数据 WGS84 Footprint 与项目范围示意对比 ────────────

    class GeoFootprintPreviewWidget(QWidget):
        """轻量 WGS84 包络框对比图：无需瓦片联网即可核查资料是否覆盖当前工程圆域。"""

        def __init__(self, theme: Optional[dict] = None, parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self._p = _qt_theme.resolve_palette(theme)
            self._geo_bounds: Optional[tuple[float, float, float, float]] = None
            self._geo_title: str = ""
            self._project_bounds: Optional[tuple[float, float, float, float]] = None
            self._status_text: str = "选择一条地理信息查看范围对比"
            self.setMinimumHeight(190)

        def set_data(
            self,
            geo_entry: Optional[mlc.GeoCatalogEntry],
            project_params: Optional[dict[str, Any]] = None,
        ) -> None:
            if geo_entry is None:
                self._geo_bounds = None
                self._geo_title = ""
                self._status_text = "未选择地理信息条目"
            else:
                self._geo_bounds = geo_entry.bounds_wgs84
                self._geo_title = geo_entry.title
                self._project_bounds = self._calc_project_bounds(project_params or {})
                if self._geo_bounds is None:
                    self._status_text = "该条目未记录 WGS84 Footprint 范围"
                elif self._project_bounds is not None:
                    gx0, gy0, gx1, gy1 = self._geo_bounds
                    px0, py0, px1, py1 = self._project_bounds
                    if gx0 <= px0 and gy0 <= py0 and gx1 >= px1 and gy1 >= py1:
                        self._status_text = "✓ 完全覆盖当前工程模拟域"
                    elif gx1 < px0 or px1 < gx0 or gy1 < py0 or py1 < gy0:
                        self._status_text = "✕ 与当前工程模拟域完全不相交"
                    else:
                        self._status_text = "⚠ 与当前工程仅部分重叠"
                else:
                    gx0, gy0, gx1, gy1 = self._geo_bounds
                    self._status_text = f"经度 {gx0:.4f}~{gx1:.4f} · 纬度 {gy0:.4f}~{gy1:.4f}"
            self.update()

        @staticmethod
        def _calc_project_bounds(params: dict[str, Any]) -> Optional[tuple[float, float, float, float]]:
            try:
                lon = float(params.get("center_lon"))
                lat = float(params.get("center_lat"))
                rad_km = float(params.get("radius_km") or 20.0)
            except (TypeError, ValueError):
                return None
            if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0) or rad_km <= 0:
                return None
            dlat = rad_km / 111.32
            cos_lat = max(0.15, abs(math.cos(math.radians(lat))))
            dlon = rad_km / (111.32 * cos_lat)
            return (lon - dlon, lat - dlat, lon + dlon, lat + dlat)

        def paintEvent(self, event) -> None:  # noqa: N802
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            bg = QColor(self._p.get("card", "#ffffff"))
            border = QColor(self._p.get("border", "#e2e8f0"))
            muted = QColor(self._p.get("muted", "#64748b"))
            text_c = QColor(self._p.get("text", "#0f172a"))

            painter.fillRect(self.rect(), bg)
            painter.setPen(QPen(border, 1))
            painter.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 6, 6)

            painter.setPen(text_c)
            painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Weight.Bold))
            painter.drawText(QRectF(12, 8, self.width() - 24, 20), Qt.AlignmentFlag.AlignLeft, self._status_text)

            if self._geo_bounds is None and self._project_bounds is None:
                painter.setPen(muted)
                painter.setFont(QFont("Microsoft YaHei UI", 9))
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "无可用坐标包络数据")
                return

            boxes = [b for b in (self._geo_bounds, self._project_bounds) if b is not None]
            min_x = min(b[0] for b in boxes)
            min_y = min(b[1] for b in boxes)
            max_x = max(b[2] for b in boxes)
            max_y = max(b[3] for b in boxes)
            span_x = max(0.01, max_x - min_x)
            span_y = max(0.01, max_y - min_y)
            pad_x, pad_y = span_x * 0.15, span_y * 0.15
            min_x -= pad_x
            max_x += pad_x
            min_y -= pad_y
            max_y += pad_y

            plot = QRectF(18, 34, max(40, self.width() - 36), max(40, self.height() - 48))

            def _map_rect(b: tuple[float, float, float, float]) -> QRectF:
                x0 = plot.left() + (b[0] - min_x) / (max_x - min_x) * plot.width()
                x1 = plot.left() + (b[2] - min_x) / (max_x - min_x) * plot.width()
                y0 = plot.bottom() - (b[3] - min_y) / (max_y - min_y) * plot.height()
                y1 = plot.bottom() - (b[1] - min_y) / (max_y - min_y) * plot.height()
                return QRectF(x0, y0, max(6.0, x1 - x0), max(6.0, y1 - y0))

            if self._geo_bounds is not None:
                gr = _map_rect(self._geo_bounds)
                painter.fillRect(gr, QColor(37, 99, 235, 36))
                painter.setPen(QPen(QColor("#2563eb"), 2))
                painter.drawRect(gr)
                painter.setFont(QFont("Microsoft YaHei UI", 8))
                painter.drawText(gr.adjusted(4, 2, -4, -2), Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft, "资料覆盖")

            if self._project_bounds is not None:
                pr = _map_rect(self._project_bounds)
                painter.setPen(QPen(QColor("#d97706"), 2, Qt.PenStyle.DashLine))
                painter.drawEllipse(pr)
                painter.setFont(QFont("Microsoft YaHei UI", 8, QFont.Weight.Bold))
                painter.drawText(pr, Qt.AlignmentFlag.AlignCenter, "工程域")

    # ── 元信息编辑弹窗 ─────────────────────────────────────────────────────────

    class CatalogMetadataDialogQt(QDialog):
        """安全元信息编辑对话框（随大类展示合法可编辑字段）。"""

        def __init__(
            self,
            kind: str,
            entry: Any,
            *,
            apply_mode: bool,
            theme: Optional[dict] = None,
            parent: Optional[QWidget] = None,
        ) -> None:
            super().__init__(parent)
            self.kind = kind
            self.setWindowTitle("✏ 编辑资料元信息")
            self.resize(480, 320)
            self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(theme))

            lay = QVBoxLayout(self)
            lay.setContentsMargins(16, 14, 16, 14)
            lay.setSpacing(10)

            mode_lbl = QLabel(
                "当前模式：真正写库 (Apply；自动生成 rollback.sql)"
                if apply_mode
                else "当前模式：试运行 (Dry-Run；仅生成 plan.json 与 apply/rollback SQL)",
                self,
            )
            mode_lbl.setProperty("role", "muted")
            lay.addWidget(mode_lbl)

            form = QFormLayout()
            form.setSpacing(8)
            self._widgets: dict[str, QWidget] = {}

            if kind == DOMAIN_WEATHER:
                w_name = QLineEdit(entry.name, self)
                self._widgets["name"] = w_name
                form.addRow("气象名称 *：", w_name)

                w_elev = QLineEdit("" if entry.ground_elevation is None else str(entry.ground_elevation), self)
                w_elev.setPlaceholderText("海拔高度 (m)，留空保持 NULL")
                self._widgets["ground_elevation"] = w_elev
                form.addRow("海拔 (m)：", w_elev)

                w_desc = QPlainTextEdit(entry.description or "", self)
                w_desc.setFixedHeight(90)
                self._widgets["description"] = w_desc
                form.addRow("备注说明：", w_desc)
            elif kind == DOMAIN_GEODATA:
                w_title = QLineEdit(entry.title, self)
                self._widgets["title"] = w_title
                form.addRow("资料标题 *：", w_title)

                w_desc = QPlainTextEdit(entry.description or "", self)
                w_desc.setFixedHeight(100)
                self._widgets["description"] = w_desc
                form.addRow("备注说明：", w_desc)
            else:
                w_name = QLineEdit(entry.name, self)
                self._widgets["name"] = w_name
                form.addRow("机型名称 *：", w_name)

                w_model = QLineEdit(entry.turbine_model or "", self)
                self._widgets["turbine_model"] = w_model
                form.addRow("机型型号：", w_model)

                w_country = QLineEdit(entry.country or "", self)
                self._widgets["country"] = w_country
                form.addRow("国家/地区：", w_country)

                w_desc = QPlainTextEdit(entry.description or "", self)
                w_desc.setFixedHeight(80)
                self._widgets["description"] = w_desc
                form.addRow("备注说明：", w_desc)

            lay.addLayout(form)
            btns = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
                self,
            )
            btns.button(QDialogButtonBox.StandardButton.Ok).setText("保存修改")
            btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
            btns.accepted.connect(self.accept)
            btns.rejected.connect(self.reject)
            lay.addWidget(btns)

        def collect_updates(self) -> dict[str, Any]:
            out: dict[str, Any] = {}
            for key, w in self._widgets.items():
                if isinstance(w, QLineEdit):
                    out[key] = w.text().strip()
                elif isinstance(w, QPlainTextEdit):
                    out[key] = w.toPlainText().strip()
            return out

    # ── 主控台面板（可嵌入 BatchToolsWorkbenchQt Tab 5） ──────────────────────

    class LibraryCatalogWidget(QWidget):
        """三大资料库统计、检视、引用追踪与安全维护商业级工作区。"""

        def __init__(
            self,
            parent: Optional[QWidget] = None,
            *,
            db_getter: Optional[Callable[[], str]] = None,
            allow_prod_getter: Optional[Callable[[], bool]] = None,
            apply_getter: Optional[Callable[[], bool]] = None,
            out_dir_getter: Optional[Callable[[], str]] = None,
            prod_checker: Optional[Callable[[str], bool]] = None,
            prod_confirmer: Optional[Callable[[str], bool]] = None,
            project_params: Optional[dict[str, Any]] = None,
            theme: Optional[dict] = None,
            catalog_backend: Any = mlc,
        ) -> None:
            super().__init__(parent)
            self.theme = dict(theme or {})
            self._p = _qt_theme.resolve_palette(self.theme)
            self._backend = catalog_backend
            self._db_getter = db_getter or (lambda: "MUPLocalDb")
            self._allow_prod_getter = allow_prod_getter or (lambda: False)
            self._apply_getter = apply_getter or (lambda: False)
            self._out_dir_getter = out_dir_getter or (lambda: os.path.abspath("batch_tools_out"))
            self._prod_checker = prod_checker or mlc.mw.is_prod_db
            self._prod_confirmer = prod_confirmer
            self._project_params = dict(project_params or {})

            self._active_domain = DOMAIN_WEATHER
            self._weather: list[mlc.WeatherCatalogEntry] = []
            self._geodata: list[mlc.GeoCatalogEntry] = []
            self._turbines: list[mlc.TurbineCatalogEntry] = []
            self._stats: Optional[mlc.CatalogStatistics] = None
            self._curve_cache: dict[str, list[dict[str, Any]]] = {}
            self._weather_detail_cache: dict[str, dict[str, Any]] = {}
            self._geo_ref_cache: dict[str, list[mlc.ReferenceItem]] = {}
            self._turbine_ref_cache: dict[str, list[mlc.ReferenceItem]] = {}
            self._loading = False
            self._orphan_loading = False
            self._validating = False
            self._closing = False
            self._detail_seq = 0
            self._pending_detail_tokens: set[int] = set()
            self._action_seq = 0
            self._action_busy = False
            self._action_is_write = False
            self._pending_action_tokens: set[int] = set()
            self._stale_refreshed_dbs: set[str] = set()
            self._q: queue.Queue = queue.Queue()
            self._timer = QTimer(self)
            self._timer.timeout.connect(self._drain_queue)
            self._search_timer = QTimer(self)
            self._search_timer.setSingleShot(True)
            self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
            self._search_timer.timeout.connect(self._rebuild_table)

            self._build_ui()

        def _build_ui(self) -> None:
            root = QVBoxLayout(self)
            root.setContentsMargins(10, 10, 10, 10)
            root.setSpacing(10)

            # 1) 顶部 4 枚 KPI 统计与领域切换卡片（前 3 张可点击切换）
            kpi_row = QHBoxLayout()
            kpi_row.setSpacing(10)
            self._kpi_weather = self._make_kpi_card("🌤️ 气象数据（点击切换）", "0 站", "未加载", "#2563eb", DOMAIN_WEATHER)
            self._kpi_geo = self._make_kpi_card("🗺️ 地理信息（点击切换）", "0 条", "未加载", "#0d9488", DOMAIN_GEODATA)
            self._kpi_turbine = self._make_kpi_card("🌬️ 风机机型（点击切换）", "0 型", "未加载", "#7c3aed", DOMAIN_TURBINE)
            self._kpi_health = self._make_kpi_card("💾 库容量与健康度", "—", "未加载", "#d97706", "")
            self._kpi_domain_cards = {
                DOMAIN_WEATHER: self._kpi_weather,
                DOMAIN_GEODATA: self._kpi_geo,
                DOMAIN_TURBINE: self._kpi_turbine,
            }
            for c in (self._kpi_weather["frame"], self._kpi_geo["frame"], self._kpi_turbine["frame"], self._kpi_health["frame"]):
                kpi_row.addWidget(c, 1)
            root.addLayout(kpi_row)

            # 2) 单行清爽筛选与资料库级操作工具栏（切换由顶部 KPI 卡片承担，无重复分段按钮）
            bar = QHBoxLayout()
            bar.setSpacing(8)
            self._btn_refresh = QPushButton("🔄 刷新库目录", self)
            self._btn_refresh.setProperty("role", "primary")
            self._btn_refresh.clicked.connect(lambda _=False: self.refresh_catalog())
            bar.addWidget(self._btn_refresh)

            self._btn_health_check = QPushButton("🩺 资料库体检", self)
            self._btn_health_check.setToolTip(
                "强制绕过本地缓存全量扫描三大资料库并精确统计未引用 Files 数（与「工程体检」的站点工况体检不同）"
            )
            self._btn_health_check.clicked.connect(
                lambda _=False: self.refresh_catalog(force_refresh=True, include_orphan_files=True)
            )
            bar.addWidget(self._btn_health_check)

            self._search_edit = QLineEdit(self)
            self._search_edit.setPlaceholderText("🔍 按名称、型号、归属、路径过滤…")
            self._search_edit.textChanged.connect(self._on_search_text_changed)
            bar.addWidget(self._search_edit, 1)

            self._only_unref_cb = QCheckBox("仅看未引用", self)
            self._only_unref_cb.stateChanged.connect(self._rebuild_table)
            bar.addWidget(self._only_unref_cb)

            self._hide_builtin_cb = QCheckBox("隐藏内置", self)
            self._hide_builtin_cb.stateChanged.connect(self._rebuild_table)
            bar.addWidget(self._hide_builtin_cb)

            self._btn_export = QPushButton("📊 导出CSV", self)
            self._btn_export.clicked.connect(self._on_export_csv)
            bar.addWidget(self._btn_export)
            root.addLayout(bar)

            # 3) 左右主从 Split 面板（60% 台账表 / 40% 详情+条目操作+图表）
            splitter = QSplitter(Qt.Orientation.Horizontal, self)

            self._table_model = _LedgerTableModel(self)
            self._table = QTableView(splitter)
            self._table.setModel(self._table_model)
            self._table.setAlternatingRowColors(True)
            self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            self._table.verticalHeader().setVisible(False)
            self._table.setSortingEnabled(True)
            self._table_model.layoutChanged.connect(self._on_table_sorted)
            self._apply_ledger_header_resize_modes(DOMAIN_WEATHER)
            if self._table.selectionModel() is not None:
                self._table.selectionModel().selectionChanged.connect(lambda _sel, _desel: self._on_selection_changed())
            splitter.addWidget(self._table)

            detail_card = QFrame(splitter)
            detail_card.setProperty("role", "card")
            dlay = QVBoxLayout(detail_card)
            dlay.setContentsMargins(12, 10, 12, 10)
            dlay.setSpacing(8)

            head_row = QHBoxLayout()
            self._detail_title = QLabel("请点击「刷新库目录」加载数据", detail_card)
            self._detail_title.setFont(QFont("Microsoft YaHei UI", 10, QFont.Weight.Bold))
            head_row.addWidget(self._detail_title, 1)
            self._detail_badge = QLabel("", detail_card)
            self._detail_badge.setProperty("role", "muted")
            head_row.addWidget(self._detail_badge)
            dlay.addLayout(head_row)

            # 选中条目级操作条（与工具栏全局刷新分离，无选中时自动禁用）
            item_act_row = QHBoxLayout()
            item_act_row.setSpacing(6)
            self._btn_check_ref = QPushButton("🔍 查引用", detail_card)
            self._btn_check_ref.clicked.connect(self._on_check_ref_clicked)
            item_act_row.addWidget(self._btn_check_ref)

            self._btn_edit = QPushButton("✏ 编辑", detail_card)
            self._btn_edit.clicked.connect(self._on_edit_clicked)
            item_act_row.addWidget(self._btn_edit)

            self._btn_delete = QPushButton("🗑 安全删除", detail_card)
            self._btn_delete.setStyleSheet("color: #dc2626; font-weight: 600;")
            self._btn_delete.clicked.connect(self._on_delete_clicked)
            item_act_row.addWidget(self._btn_delete)
            item_act_row.addStretch(1)
            dlay.addLayout(item_act_row)

            self._detail_meta = QLabel("选中左侧任意一条资料，查看属性、引用关系与曲线/覆盖预览。", detail_card)
            self._detail_meta.setWordWrap(True)
            self._detail_meta.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            dlay.addWidget(self._detail_meta)

            ref_lbl = QLabel("📌 库内引用追踪（Hard 引用存在时禁止删除）：", detail_card)
            ref_lbl.setProperty("role", "fieldLabel")
            dlay.addWidget(ref_lbl)
            self._ref_list = QListWidget(detail_card)
            self._ref_list.setMaximumHeight(92)
            dlay.addWidget(self._ref_list)

            self._viz_stack = QStackedWidget(detail_card)

            # Page 0: 气象逐高度完备度矩阵
            w_page = QWidget(self._viz_stack)
            w_lay = QVBoxLayout(w_page)
            w_lay.setContentsMargins(0, 0, 0, 0)
            w_lay.setSpacing(4)
            w_lbl = QLabel("📏 高度层数据完备性矩阵：", w_page)
            w_lbl.setProperty("role", "fieldLabel")
            w_lay.addWidget(w_lbl)
            self._weather_height_table = QTableWidget(w_page)
            _setup_table(self._weather_height_table, ["高度(m)", "稳定度", "频谱", "TI", "TISD", "时序", "修正"], 0)
            w_lay.addWidget(self._weather_height_table, 1)
            self._viz_stack.addWidget(w_page)

            # Page 1: 地理信息 Footprint 对比示意 + 交互地图跳转
            g_page = QWidget(self._viz_stack)
            g_lay = QVBoxLayout(g_page)
            g_lay.setContentsMargins(0, 0, 0, 0)
            g_lay.setSpacing(6)
            g_bar = QHBoxLayout()
            g_lbl = QLabel("🗺️ 范围核查与二维覆盖对比：", g_page)
            g_lbl.setProperty("role", "fieldLabel")
            g_bar.addWidget(g_lbl, 1)
            self._btn_geo_2d = QPushButton("🌐 在二维交互地图中预览…", g_page)
            self._btn_geo_2d.setEnabled(False)
            self._btn_geo_2d.clicked.connect(self._on_open_geo_2d_view)
            g_bar.addWidget(self._btn_geo_2d)
            g_lay.addLayout(g_bar)
            self._geo_preview = GeoFootprintPreviewWidget(self.theme, g_page)
            g_lay.addWidget(self._geo_preview, 1)
            self._viz_stack.addWidget(g_page)

            # Page 2: 风机功率 & Ct 曲线图 + 版本筛选
            t_page = QWidget(self._viz_stack)
            t_lay = QVBoxLayout(t_page)
            t_lay.setContentsMargins(0, 0, 0, 0)
            t_lay.setSpacing(4)
            ver_row = QHBoxLayout()
            ver_row.addWidget(QLabel("曲线版本：", t_page))
            self._turbine_ver_combo = QComboBox(t_page)
            self._turbine_ver_combo.currentTextChanged.connect(self._on_turbine_version_changed)
            ver_row.addWidget(self._turbine_ver_combo, 1)
            t_lay.addLayout(ver_row)
            self._curve_chart = TurbineCurveChartWidget(self.theme, t_page)
            t_lay.addWidget(self._curve_chart, 1)
            self._viz_stack.addWidget(t_page)

            dlay.addWidget(self._viz_stack, 1)
            splitter.addWidget(detail_card)
            splitter.setStretchFactor(0, 3)
            splitter.setStretchFactor(1, 2)
            root.addWidget(splitter, 1)

            # 读取数据库时的不确定进度条：总耗时取决于库规模/网络，无法给出
            # 精确百分比；用忙碌条 + 底部阶段文案让用户明确「正在读文件」。
            self._progress = QProgressBar(self)
            self._progress.setRange(0, 0)
            self._progress.setTextVisible(False)
            self._progress.setFixedHeight(6)
            self._progress.setVisible(False)
            root.addWidget(self._progress)

            self._status_lbl = QLabel("就绪：等待读取数据库。", self)
            self._status_lbl.setProperty("role", "muted")
            root.addWidget(self._status_lbl)

            self._sync_kpi_styles()
            self._sync_selection_buttons(False)

        def _make_kpi_card(self, title: str, value: str, sub: str, accent: str, domain: str) -> dict[str, Any]:
            card = QFrame(self)
            card.setProperty("role", "card")
            card.setStyleSheet(
                f"QFrame[role='card'] {{ border: 1px solid #e2e8f0; border-left: 4px solid {accent}; background: #ffffff; }}"
            )
            lay = QVBoxLayout(card)
            lay.setContentsMargins(12, 8, 12, 8)
            lay.setSpacing(2)
            t_lbl = QLabel(title, card)
            t_lbl.setProperty("role", "muted")
            v_lbl = QLabel(value, card)
            v_lbl.setFont(QFont("Microsoft YaHei UI", 13, QFont.Weight.Bold))
            s_lbl = QLabel(sub, card)
            s_lbl.setProperty("role", "muted")
            lay.addWidget(t_lbl)
            lay.addWidget(v_lbl)
            lay.addWidget(s_lbl)
            if domain:
                card.setCursor(Qt.CursorShape.PointingHandCursor)
                card.setToolTip("点击切换到该资料库类别")
                card.mousePressEvent = lambda _ev, d=domain: self.set_domain(d)
            return {"frame": card, "value": v_lbl, "sub": s_lbl, "accent": accent, "selected": False}

        def _sync_kpi_styles(self) -> None:
            for dom, meta in self._kpi_domain_cards.items():
                selected = dom == self._active_domain
                meta["selected"] = selected
                card = meta["frame"]
                accent = meta["accent"]
                card.setProperty("selectedDomain", selected)
                if selected:
                    card.setStyleSheet(
                        f"QFrame[role='card'] {{ border: 2px solid {accent}; border-left: 6px solid {accent}; background: #f0f9ff; border-radius: 6px; }}"
                    )
                else:
                    card.setStyleSheet(
                        f"QFrame[role='card'] {{ border: 1px solid #e2e8f0; border-left: 4px solid {accent}; background: #ffffff; border-radius: 6px; }}"
                    )

        def _sync_selection_buttons(self, has_selection: bool) -> None:
            enabled = bool(has_selection) and not self._action_busy
            for btn in (self._btn_check_ref, self._btn_edit, self._btn_delete):
                btn.setEnabled(enabled)

        def _sync_progress_visible(self) -> None:
            """按后台读取状态显示/隐藏忙碌进度条。"""
            busy = bool(self._loading or self._validating or self._orphan_loading)
            try:
                self._progress.setVisible(busy and not self._closing)
            except Exception:  # noqa: BLE001 —— 展示面异常不影响读取
                pass

        def _stop_timer_if_idle(self) -> None:
            if (
                not self._loading
                and not self._orphan_loading
                and not self._validating
                and not self._pending_detail_tokens
                and not self._pending_action_tokens
                and self._q.empty()
                and self._timer.isActive()
            ):
                self._timer.stop()
            self._sync_progress_visible()

        def _stop_background_tasks(self) -> None:
            self._closing = True
            self._loading = False
            self._orphan_loading = False
            self._validating = False
            self._action_busy = False
            self._action_is_write = False
            self._detail_seq += 1
            self._action_seq += 1
            self._pending_detail_tokens.clear()
            self._pending_action_tokens.clear()
            for t in (self._timer, self._search_timer):
                try:
                    if t.isActive():
                        t.stop()
                except Exception:  # noqa: BLE001
                    pass
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
            self._sync_progress_visible()

        def closeEvent(self, event) -> None:
            self._stop_background_tasks()
            super().closeEvent(event)

        def _on_search_text_changed(self, _text: str = "") -> None:
            try:
                if self._closing:
                    return
                self._search_timer.start(SEARCH_DEBOUNCE_MS)
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._on_search_text_changed failed")
                self._status_lbl.setText(f"搜索防抖异常: {exc}")

        def set_domain(self, domain: str) -> None:
            try:
                if domain not in (DOMAIN_WEATHER, DOMAIN_GEODATA, DOMAIN_TURBINE):
                    return
                self._active_domain = domain
                self._sync_kpi_styles()
                stack_idx = {DOMAIN_WEATHER: 0, DOMAIN_GEODATA: 1, DOMAIN_TURBINE: 2}[domain]
                self._viz_stack.setCurrentIndex(stack_idx)
                self._rebuild_table()
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget.set_domain failed")
                self._status_lbl.setText(f"切换视图失败: {exc}")

        def apply_loaded_snapshot(
            self,
            *,
            weather: list[mlc.WeatherCatalogEntry],
            geodata: list[mlc.GeoCatalogEntry],
            turbines: list[mlc.TurbineCatalogEntry],
            stats: mlc.CatalogStatistics,
            from_cache: bool = False,
            status_suffix: str = "",
        ) -> None:
            """直接注入已查询的目录与统计快照（供异步加载完成回调或无头测试调用）。"""
            self._weather = list(weather or [])
            self._geodata = list(geodata or [])
            self._turbines = list(turbines or [])
            self._stats = stats
            self._curve_cache.clear()
            self._weather_detail_cache.clear()
            self._geo_ref_cache.clear()
            self._turbine_ref_cache.clear()

            self._kpi_weather["value"].setText(f"{stats.weather_count} 站")
            self._kpi_weather["sub"].setText(
                f"完整 {stats.weather_complete_count} · 未引用 {stats.weather_unreferenced_count}"
            )
            self._kpi_geo["value"].setText(f"{stats.terrain_count + stats.roughness_count} 条")
            self._kpi_geo["sub"].setText(
                f"地形 {stats.terrain_count} · 粗糙度 {stats.roughness_count} · Footprint {stats.geo_with_footprint_count}"
            )
            self._kpi_turbine["value"].setText(f"{stats.turbine_count} 型")
            self._kpi_turbine["sub"].setText(
                f"可用版本 {stats.turbine_with_curves_count}/{stats.turbine_version_count} · 未引用 {stats.turbine_unreferenced_count}"
            )
            mb = stats.geo_total_bytes / (1024.0 * 1024.0)
            if stats.orphan_file_count is not None:
                orph = str(stats.orphan_file_count)
            elif self._orphan_loading:
                orph = "统计中…"
            else:
                orph = "未知"
            unref_total = stats.weather_unreferenced_count + stats.geo_unreferenced_count + stats.turbine_unreferenced_count
            self._kpi_health["value"].setText(f"{mb:.1f} MB")
            self._kpi_health["sub"].setText(f"可清理未引用 {unref_total} · 孤立Files {orph}")

            cache_note = status_suffix or ("（本地缓存命中）" if from_cache else "")
            self._status_lbl.setText(
                f"已加载库 {stats.db}：气象 {stats.weather_count} · 地理 {len(self._geodata)} · 机型 {stats.turbine_count}{cache_note}"
            )
            self._rebuild_table()

        def refresh_catalog(
            self,
            *,
            force_refresh: bool = False,
            include_orphan_files: bool = False,
        ) -> None:
            if self._closing:
                return
            db = str(self._db_getter() or "").strip()
            if not db:
                self._status_lbl.setText("请先在顶部输入或选择目标库。")
                return
            if self._loading:
                return

            if not force_refresh and not include_orphan_files and self._backend is mlc:
                any_cached = None
                try:
                    any_cached = wlc.load_catalog_cache_any(db)
                except Exception:  # noqa: BLE001
                    any_cached = None
                if any_cached is not None:
                    self.apply_loaded_snapshot(
                        weather=any_cached["weather"],
                        geodata=any_cached["geodata"],
                        turbines=any_cached["turbines"],
                        stats=any_cached["statistics"],
                        from_cache=True,
                        status_suffix="（本地缓存，正在后台校验最新…）",
                    )
                    if not self._validating:
                        self._validating = True
                        self._sync_progress_visible()

                        def _revalidate_worker() -> None:
                            try:
                                fp = wlc.probe_catalog_fingerprint(db)
                                if fp is not None and fp == any_cached.get("tables"):
                                    ok_msg = (
                                        "TTL 内复用指纹·本地缓存"
                                        if wlc.last_fingerprint_was_ttl()
                                        else "已校验最新·本地缓存"
                                    )
                                    self._q.put(("validated", (db, True, ok_msg, any_cached["statistics"].orphan_file_count is None)))
                                    return
                                if fp is None:
                                    self._q.put(("validated", (db, False, "校验超时或不可达，当前展示本地缓存（点刷新重试）", False)))
                                    return
                                if db not in self._stale_refreshed_dbs:
                                    self._stale_refreshed_dbs.add(db)
                                    snap = self._backend.load_catalog_snapshot(
                                        db,
                                        use_cache=True,
                                        include_orphan_files=False,
                                        force_refresh=True,
                                    )
                                    self._q.put((
                                        "loaded",
                                        (snap.weather, snap.geodata, snap.turbines, snap.statistics, bool(snap.from_cache), False, db),
                                    ))
                                else:
                                    self._q.put(("validated", (db, False, "本地缓存已过期，请点击刷新更新", False)))
                            except Exception as exc:  # noqa: BLE001
                                self._q.put(("validated", (db, False, f"后台校验异常（{exc}）", False)))

                        threading.Thread(target=_revalidate_worker, daemon=True).start()
                        if not self._timer.isActive():
                            self._timer.start(50)
                    return

            self._loading = True
            self._orphan_loading = False
            self._sync_progress_visible()
            self._btn_refresh.setEnabled(False)
            self._btn_health_check.setEnabled(False)
            action_note = "正在全量体检" if (force_refresh or include_orphan_files) else "正在读取"
            self._status_lbl.setText(f"{action_note} {db} 三大资料库目录与引用统计…")

            def _worker() -> None:
                try:
                    def _on_progress(msg: str) -> None:
                        if not self._closing:
                            self._q.put(("progress", str(msg)))

                    if hasattr(self._backend, "load_catalog_snapshot"):
                        load_kwargs: dict[str, Any] = {
                            "use_cache": not force_refresh,
                            "include_orphan_files": include_orphan_files,
                            "force_refresh": force_refresh,
                        }
                        if _supports_kwarg(self._backend.load_catalog_snapshot, "progress"):
                            load_kwargs["progress"] = _on_progress
                        snap = self._backend.load_catalog_snapshot(db, **load_kwargs)
                        w, g, t, s = snap.weather, snap.geodata, snap.turbines, snap.statistics
                        from_cache = bool(snap.from_cache)
                    else:
                        w = self._backend.list_weather_catalog(db)
                        g = self._backend.list_geodata_catalog(db)
                        t = self._backend.list_turbine_catalog(db)
                        try:
                            s = self._backend.compute_catalog_statistics(
                                db, weather=w, geodata=g, turbines=t,
                                include_orphan_files=include_orphan_files,
                            )
                        except TypeError:
                            s = self._backend.compute_catalog_statistics(
                                db, weather=w, geodata=g, turbines=t,
                            )
                        from_cache = False
                    self._q.put(("loaded", (w, g, t, s, from_cache, include_orphan_files, db)))
                except Exception as exc:  # noqa: BLE001
                    self._q.put(("error", str(exc)))

            threading.Thread(target=_worker, daemon=True).start()
            if not self._timer.isActive():
                self._timer.start(50)

        def _start_async_orphan_count(self, db: str) -> None:
            if self._closing or not db or not hasattr(self._backend, "count_orphan_files"):
                return
            self._orphan_loading = True
            self._sync_progress_visible()

            def _orphan_worker() -> None:
                try:
                    cnt = self._backend.count_orphan_files(db)
                except Exception:  # noqa: BLE001
                    cnt = None
                self._q.put(("orphan_count", (db, cnt)))

            threading.Thread(target=_orphan_worker, daemon=True).start()
            if not self._timer.isActive():
                self._timer.start(50)

        def _drain_queue(self) -> None:
            try:
                if self._closing:
                    while True:
                        try:
                            self._q.get_nowait()
                        except queue.Empty:
                            break
                    self._stop_timer_if_idle()
                    return
                while True:
                    try:
                        kind, payload = self._q.get_nowait()
                    except queue.Empty:
                        break
                    if kind == "progress":
                        self._status_lbl.setText(str(payload or ""))
                    elif kind == "loaded":
                        self._loading = False
                        self._validating = False
                        self._btn_refresh.setEnabled(True)
                        self._btn_health_check.setEnabled(True)
                        w, g, t, s, from_cache, include_orphan_files, db_loaded = payload
                        need_async_orphan = (
                            s.orphan_file_count is None
                            and not include_orphan_files
                            and hasattr(self._backend, "count_orphan_files")
                        )
                        if need_async_orphan:
                            self._orphan_loading = True
                        self.apply_loaded_snapshot(
                            weather=w, geodata=g, turbines=t, stats=s, from_cache=from_cache,
                        )
                        if need_async_orphan:
                            self._start_async_orphan_count(db_loaded)
                    elif kind == "validated":
                        self._validating = False
                        db_v, ok_v, note_v, need_orphan = payload
                        cur_db = str(self._db_getter() or "").strip()
                        if self._stats is not None and (not cur_db or cur_db == db_v):
                            self._status_lbl.setText(
                                f"已加载库 {self._stats.db}：气象 {self._stats.weather_count} · 地理 {len(self._geodata)} · 机型 {self._stats.turbine_count}（{note_v}）"
                            )
                            if ok_v and need_orphan and hasattr(self._backend, "count_orphan_files"):
                                self._start_async_orphan_count(db_v)
                    elif kind == "orphan_count":
                        self._orphan_loading = False
                        db_ret, cnt = payload
                        if self._stats is not None and self._stats.db == db_ret:
                            self._stats.orphan_file_count = cnt
                            unref_total = (
                                self._stats.weather_unreferenced_count
                                + self._stats.geo_unreferenced_count
                                + self._stats.turbine_unreferenced_count
                            )
                            orph = "未知" if cnt is None else str(cnt)
                            self._kpi_health["sub"].setText(f"可清理未引用 {unref_total} · 孤立Files {orph}")
                    elif kind == "weather_detail":
                        token, eid, detail = payload
                        self._pending_detail_tokens.discard(token)
                        self._weather_detail_cache[eid] = detail
                        cur = self._selected_entry()
                        if token == self._detail_seq and cur is not None and cur.id == eid and self._active_domain == DOMAIN_WEATHER:
                            self._apply_weather_detail(detail)
                    elif kind == "geo_refs":
                        token, eid, refs = payload
                        self._pending_detail_tokens.discard(token)
                        self._geo_ref_cache[eid] = list(refs or [])
                        cur = self._selected_entry()
                        if token == self._detail_seq and cur is not None and cur.id == eid and self._active_domain == DOMAIN_GEODATA:
                            self._populate_refs(refs)
                    elif kind == "turbine_detail":
                        token, eid, curve_key, series, refs = payload
                        self._pending_detail_tokens.discard(token)
                        if series is not None:
                            self._curve_cache[curve_key] = list(series)
                        if refs is not None:
                            self._turbine_ref_cache[eid] = list(refs)
                        cur = self._selected_entry()
                        if cur is not None and cur.id == eid and self._active_domain == DOMAIN_TURBINE:
                            if token == self._detail_seq:
                                if series is not None:
                                    self._curve_chart.set_series(series)
                                if refs is not None:
                                    self._populate_refs(refs)
                                elif eid in self._turbine_ref_cache and self._ref_list_has_loading_placeholder():
                                    self._populate_refs(self._turbine_ref_cache[eid])
                            elif refs is not None and self._ref_list_has_loading_placeholder():
                                # 先前全查请求返回时若版本号切换过，仍即时消除“正在异步…”占位
                                self._populate_refs(refs)
                    elif kind == "detail_err":
                        token, err = payload
                        self._pending_detail_tokens.discard(token)
                        if token == self._detail_seq:
                            self._ref_list.clear()
                            self._ref_list.addItem(f"异步加载详情失败: {err}")
                    elif kind == "action_check_refs":
                        token, domain, eid, name, refs = payload
                        self._pending_action_tokens.discard(token)
                        if token != self._action_seq:
                            continue
                        self._action_busy = False
                        self._action_is_write = False
                        cur = self._selected_entry()
                        self._sync_selection_buttons(cur is not None)
                        if cur is None or cur.id != eid or self._active_domain != domain:
                            continue
                        self._populate_refs(refs)
                        hard = [r for r in refs if r.hard]
                        soft = [r for r in refs if not r.hard]
                        self._status_lbl.setText(f"对象「{name}」共发现 {len(hard)} 条硬引用、{len(soft)} 条软匹配。")
                    elif kind == "delete_refs_ready":
                        token, domain, eid, name, db_d, refs = payload
                        self._pending_action_tokens.discard(token)
                        if token != self._action_seq:
                            continue
                        self._action_busy = False
                        self._action_is_write = False
                        cur = self._selected_entry()
                        self._sync_selection_buttons(cur is not None)
                        if cur is None or cur.id != eid or self._active_domain != domain:
                            continue
                        self._finish_delete_after_refs(domain, eid, name, db_d, refs)
                    elif kind == "delete_write_done":
                        token, name, apply_mode, res = payload
                        self._pending_action_tokens.discard(token)
                        if token != self._action_seq:
                            continue
                        self._action_busy = False
                        self._action_is_write = False
                        self._sync_selection_buttons(self._selected_entry() is not None)
                        if res.ok:
                            self._status_lbl.setText(f"安全删除完成：{res.message}")
                            QMessageBox.information(self, "删除处理完成", f"{res.message}\n审计目录：{res.plan_dir}")
                            if apply_mode:
                                self.refresh_catalog(force_refresh=True)
                        else:
                            self._status_lbl.setText(f"安全删除未执行：{res.message}")
                            QMessageBox.warning(self, "删除被拦截", res.message)
                    elif kind == "edit_write_done":
                        token, name, apply_mode, res = payload
                        self._pending_action_tokens.discard(token)
                        if token != self._action_seq:
                            continue
                        self._action_busy = False
                        self._action_is_write = False
                        self._sync_selection_buttons(self._selected_entry() is not None)
                        if res.ok:
                            self._status_lbl.setText(f"编辑完成：{res.message}")
                            QMessageBox.information(self, "编辑完成", f"{res.message}\n审计目录：{res.plan_dir}")
                            if apply_mode:
                                self.refresh_catalog(force_refresh=True)
                        else:
                            self._status_lbl.setText(f"编辑未执行：{res.message}")
                            QMessageBox.warning(self, "编辑未执行", res.message)
                    elif kind == "action_error":
                        token, action_label, err = payload
                        self._pending_action_tokens.discard(token)
                        if token != self._action_seq:
                            continue
                        self._action_busy = False
                        self._action_is_write = False
                        self._sync_selection_buttons(self._selected_entry() is not None)
                        self._status_lbl.setText(f"{action_label}失败: {err}")
                    elif kind == "error":
                        self._loading = False
                        self._validating = False
                        self._orphan_loading = False
                        self._btn_refresh.setEnabled(True)
                        self._btn_health_check.setEnabled(True)
                        self._status_lbl.setText(f"读取失败: {payload}")
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._drain_queue failed")
                self._loading = False
                self._validating = False
                self._orphan_loading = False
                self._action_busy = False
                self._action_is_write = False
                self._pending_action_tokens.clear()
                self._btn_refresh.setEnabled(True)
                self._btn_health_check.setEnabled(True)
                self._sync_selection_buttons(self._selected_entry() is not None)
                self._status_lbl.setText(f"处理后台结果失败: {exc}")
            finally:
                self._stop_timer_if_idle()

        def _filtered_rows(self) -> list[Any]:
            needle = self._search_edit.text().strip().casefold()
            only_unref = self._only_unref_cb.isChecked()
            hide_builtin = self._hide_builtin_cb.isChecked()

            if self._active_domain == DOMAIN_WEATHER:
                source = self._weather
                def _match(x: mlc.WeatherCatalogEntry) -> bool:
                    if only_unref and x.ref_count > 0:
                        return False
                    if hide_builtin and x.is_builtin:
                        return False
                    if needle:
                        hay = f"{x.name} {x.id} {x.owner_login} {x.description}".casefold()
                        return needle in hay
                    return True
                return [x for x in source if _match(x)]

            if self._active_domain == DOMAIN_GEODATA:
                source_g = self._geodata
                def _match_g(x: mlc.GeoCatalogEntry) -> bool:
                    if only_unref and x.ref_count > 0:
                        return False
                    if hide_builtin and x.is_builtin:
                        return False
                    if needle:
                        hay = f"{x.title} {x.id} {x.nature_label} {x.file_path} {x.idogc} {x.owner_login}".casefold()
                        return needle in hay
                    return True
                return [x for x in source_g if _match_g(x)]

            source_t = self._turbines
            def _match_t(x: mlc.TurbineCatalogEntry) -> bool:
                if only_unref and x.ref_count > 0:
                    return False
                if hide_builtin and x.is_builtin:
                    return False
                if needle:
                    hay = f"{x.name} {x.id} {x.turbine_model} {x.country} {x.owner_login}".casefold()
                    return needle in hay
                return True
            return [x for x in source_t if _match_t(x)]

        def _apply_ledger_header_resize_modes(self, domain: str) -> None:
            hh = self._table.horizontalHeader()
            hh.setStretchLastSection(False)
            hh.setResizeContentsPrecision(50)
            col_count = len(_domain_headers(domain))
            for i in range(col_count):
                mode = QHeaderView.ResizeMode.Stretch if i == 0 else QHeaderView.ResizeMode.ResizeToContents
                hh.setSectionResizeMode(i, mode)

        def _on_table_sorted(self) -> None:
            try:
                if self._closing:
                    return
                self._detail_seq += 1
                if self._table.selectionModel() is not None:
                    self._table.selectionModel().clearSelection()
                self._sync_selection_buttons(False)
                self._clear_detail()
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._on_table_sorted failed")
                self._status_lbl.setText(f"排序后刷新状态失败: {exc}")

        def _rebuild_table(self) -> None:
            try:
                if self._closing:
                    return
                domain = self._active_domain
                rows = self._filtered_rows()
                self._table.setUpdatesEnabled(False)
                try:
                    self._detail_seq += 1
                    if self._table.selectionModel() is not None:
                        self._table.selectionModel().clearSelection()
                    self._table_model.set_rows(domain, rows)
                    hh = self._table.horizontalHeader()
                    hh.blockSignals(True)
                    try:
                        hh.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
                    finally:
                        hh.blockSignals(False)
                    self._apply_ledger_header_resize_modes(domain)
                    self._sync_selection_buttons(False)
                    self._clear_detail()
                finally:
                    self._table.setUpdatesEnabled(True)
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._rebuild_table failed")
                self._status_lbl.setText(f"刷新台账列表失败: {exc}")

        def _selected_entry(self) -> Optional[Any]:
            sm = self._table.selectionModel()
            if sm is None:
                return None
            rows = sm.selectedRows()
            if not rows:
                return None
            if self._table_model.domain() != self._active_domain:
                return None
            return self._table_model.entry_at(rows[0].row())

        def _clear_detail(self) -> None:
            self._detail_title.setText("未选择条目")
            self._detail_badge.setText("")
            self._detail_meta.setText("左侧暂无匹配条目。")
            self._ref_list.clear()
            self._weather_height_table.setRowCount(0)
            self._geo_preview.set_data(None, self._project_params)
            if hasattr(self, "_btn_geo_2d"):
                self._btn_geo_2d.setEnabled(False)
            self._curve_chart.set_series([])

        def _ref_list_has_loading_placeholder(self) -> bool:
            return self._ref_list.count() == 1 and "正在" in self._ref_list.item(0).text()

        def _populate_refs(self, refs: list[mlc.ReferenceItem]) -> None:
            self._ref_list.clear()
            if not refs:
                li = QListWidgetItem("✓ 库内无任何引用（自定义条目可安全删除）")
                li.setForeground(QColor("#15803d"))
                self._ref_list.addItem(li)
                return
            for r in refs:
                tag = "🔒 [硬引用]" if r.hard else "ℹ [软匹配]"
                site = f" (站点:{r.site_name})" if r.site_name else ""
                li = QListWidgetItem(f"{tag} {r.table}: {r.label}{site} — {r.note}")
                li.setForeground(QColor("#b91c1c" if r.hard else "#b45309"))
                self._ref_list.addItem(li)

        def _apply_weather_detail(self, detail: dict[str, Any]) -> None:
            hs = detail.get("heights") or []
            self._weather_height_table.setSortingEnabled(False)
            self._weather_height_table.setRowCount(len(hs))
            for i, h in enumerate(hs):
                self._weather_height_table.setItem(i, 0, _make_item(f"{h['meter']:g}" if h["meter"] is not None else "—"))
                self._weather_height_table.setItem(i, 1, _make_item(str(h["stability_count"]), align=Qt.AlignmentFlag.AlignCenter))
                self._weather_height_table.setItem(i, 2, _make_item("✓" if h["freq_count"] else "—", align=Qt.AlignmentFlag.AlignCenter))
                self._weather_height_table.setItem(i, 3, _make_item("✓" if h["ti_count"] else "—", align=Qt.AlignmentFlag.AlignCenter))
                self._weather_height_table.setItem(i, 4, _make_item("✓" if h["tisd_count"] else "—", align=Qt.AlignmentFlag.AlignCenter))
                self._weather_height_table.setItem(i, 5, _make_item("✓" if h["ts_count"] else "—", align=Qt.AlignmentFlag.AlignCenter))
                self._weather_height_table.setItem(i, 6, _make_item("✓" if h["corrected_ts_count"] else "—", align=Qt.AlignmentFlag.AlignCenter))
            self._populate_refs(detail.get("references") or [])

        def _on_selection_changed(self) -> None:
            try:
                if self._closing:
                    return
                entry = self._selected_entry()
                if entry is None:
                    self._detail_seq += 1
                    if not self._action_is_write:
                        was_busy = self._action_busy
                        self._action_busy = False
                        self._action_seq += 1
                        if was_busy:
                            self._status_lbl.setText("已取消上一次查询")
                    self._sync_selection_buttons(False)
                    self._clear_detail()
                    return
                if not self._action_is_write and self._action_busy:
                    self._action_busy = False
                    self._action_seq += 1
                    self._status_lbl.setText("已取消上一次查询")
                self._sync_selection_buttons(True)
                db = str(self._db_getter() or "").strip()
                self._ref_list.clear()

                if self._active_domain == DOMAIN_WEATHER:
                    self._viz_stack.setCurrentIndex(0)
                    self._detail_title.setText(f"🌤️ {entry.name}")
                    self._detail_badge.setText("内置样本" if entry.is_builtin else f"引用 {entry.ref_count}")
                    self._detail_meta.setText(
                        f"<b>ID:</b> {entry.id}<br>"
                        f"<b>经纬度/海拔:</b> {entry.latitude or '—'}, {entry.longitude or '—'} / {entry.ground_elevation or '—'} m<br>"
                        f"<b>归属:</b> {entry.owner_login or '—'} &nbsp;|&nbsp; <b>创建:</b> {entry.creation_date or '—'}<br>"
                        f"<b>说明:</b> {entry.description or '（无）'}"
                    )
                    self._detail_seq += 1
                    token = self._detail_seq
                    detail = self._weather_detail_cache.get(entry.id)
                    if detail is not None:
                        self._apply_weather_detail(detail)
                    elif db:
                        self._weather_height_table.setRowCount(0)
                        self._ref_list.addItem("正在异步读取高度矩阵与引用…")
                        self._pending_detail_tokens.add(token)
                        eid = entry.id

                        def _w_worker() -> None:
                            try:
                                d_res = self._backend.get_weather_detail(db, eid)
                                self._q.put(("weather_detail", (token, eid, d_res)))
                            except Exception as exc:  # noqa: BLE001
                                self._q.put(("detail_err", (token, str(exc))))

                        threading.Thread(target=_w_worker, daemon=True).start()
                        if not self._timer.isActive():
                            self._timer.start(50)

                elif self._active_domain == DOMAIN_GEODATA:
                    self._viz_stack.setCurrentIndex(1)
                    self._detail_title.setText(f"🗺️ {entry.title}")
                    self._detail_badge.setText(f"{entry.nature_label} · {entry.kind.upper()}")
                    self._detail_meta.setText(
                        f"<b>ID:</b> {entry.id}<br>"
                        f"<b>坐标系 EPSG:</b> {entry.epsg or '—'} &nbsp;|&nbsp; <b>体积:</b> {entry.size / 1024.0:.1f} KB<br>"
                        f"<b>文件路径/Stream:</b> {entry.file_path or entry.idogc or '—'}<br>"
                        f"<b>归属:</b> {entry.owner_login or '—'} &nbsp;|&nbsp; <b>备注:</b> {entry.description or '（无）'}"
                    )
                    self._geo_preview.set_data(entry, self._project_params)
                    self._btn_geo_2d.setEnabled(entry.bounds_wgs84 is not None)
                    self._detail_seq += 1
                    token = self._detail_seq
                    cached_refs = self._geo_ref_cache.get(entry.id)
                    if cached_refs is not None:
                        self._populate_refs(cached_refs)
                    elif db:
                        self._ref_list.addItem("正在异步查询引用…")
                        self._pending_detail_tokens.add(token)
                        eid = entry.id

                        def _g_worker() -> None:
                            try:
                                refs = self._backend.check_geodata_references(db, eid)
                                self._q.put(("geo_refs", (token, eid, refs)))
                            except Exception as exc:  # noqa: BLE001
                                self._q.put(("detail_err", (token, str(exc))))

                        threading.Thread(target=_g_worker, daemon=True).start()
                        if not self._timer.isActive():
                            self._timer.start(50)

                else:
                    self._viz_stack.setCurrentIndex(2)
                    self._detail_title.setText(f"🌬️ {entry.name}")
                    self._detail_badge.setText(f"版本 {entry.usable_version_count}/{len(entry.versions)}")
                    self._detail_meta.setText(
                        f"<b>ID:</b> {entry.id} &nbsp;|&nbsp; <b>型号:</b> {entry.turbine_model or '—'}<br>"
                        f"<b>直径/功率:</b> {entry.rotor_diameter or '—'} m / {entry.rated_power_mw or '—'} MW &nbsp;|&nbsp; "
                        f"<b>切入/额定/切出:</b> {entry.cut_in_speed or '—'}/{entry.rated_wind_speed or '—'}/{entry.cut_out_speed or '—'} m/s<br>"
                        f"<b>轮毂高度:</b> {', '.join(f'{h:g}m' for h in entry.hub_heights) or '—'} &nbsp;|&nbsp; <b>归属:</b> {entry.owner_login or '—'}"
                    )
                    self._turbine_ver_combo.blockSignals(True)
                    self._turbine_ver_combo.clear()
                    self._turbine_ver_combo.addItem("全部性能版本", "")
                    for v in entry.versions:
                        if not v.is_noise:
                            self._turbine_ver_combo.addItem(v.name or "(默认)", v.name)
                    self._turbine_ver_combo.blockSignals(False)
                    self._request_turbine_detail(entry.id, "", include_refs=True)
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._on_selection_changed failed")
                self._status_lbl.setText(f"读取详情异常: {exc}")

        def _request_turbine_detail(self, wt_id: str, version: str, *, include_refs: bool) -> None:
            db = str(self._db_getter() or "").strip()
            curve_key = f"{wt_id}::{version}"
            cached_series = self._curve_cache.get(curve_key)
            need_fill_placeholder = self._ref_list_has_loading_placeholder()
            want_refs = include_refs or need_fill_placeholder
            cached_refs = self._turbine_ref_cache.get(wt_id) if want_refs else None
            if cached_series is not None:
                self._curve_chart.set_series(cached_series)
            else:
                self._curve_chart.set_series([])
            if want_refs and cached_refs is not None:
                self._populate_refs(cached_refs)
            elif include_refs:
                self._ref_list.clear()
                self._ref_list.addItem("正在异步解码曲线与查询引用…")

            need_series = cached_series is None and bool(db)
            need_refs = want_refs and (cached_refs is None) and bool(db)
            if not (need_series or need_refs):
                self._detail_seq += 1
                return

            self._detail_seq += 1
            token = self._detail_seq
            self._pending_detail_tokens.add(token)

            def _t_worker() -> None:
                try:
                    series_res = (
                        self._backend.get_turbine_curve_series(db, wt_id, version_name=version)
                        if need_series else None
                    )
                    refs_res = (
                        self._backend.check_turbine_references(db, wt_id)
                        if need_refs else None
                    )
                    self._q.put(("turbine_detail", (token, wt_id, curve_key, series_res, refs_res)))
                except Exception as exc:  # noqa: BLE001
                    self._q.put(("detail_err", (token, str(exc))))

            threading.Thread(target=_t_worker, daemon=True).start()
            if not self._timer.isActive():
                self._timer.start(50)

        def _load_turbine_curves(self, wt_id: str, version: str) -> None:
            self._request_turbine_detail(wt_id, version, include_refs=False)

        def _on_turbine_version_changed(self, _text: str) -> None:
            try:
                entry = self._selected_entry()
                if entry is None or self._active_domain != DOMAIN_TURBINE:
                    return
                ver = str(self._turbine_ver_combo.currentData() or "")
                self._load_turbine_curves(entry.id, ver)
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._on_turbine_version_changed failed")
                self._status_lbl.setText(f"切换风机曲线版本异常: {exc}")

        def _confirm_write_gate(self, db: str) -> bool:
            if not self._apply_getter():
                return True
            allow_prod = bool(self._allow_prod_getter())
            if self._prod_checker(db):
                if not allow_prod:
                    QMessageBox.warning(self, "主库保护", f"主库 {db!r} 默认只读；如需操作请先勾选允许写入主库。")
                    return False
                if self._prod_confirmer is not None and not self._prod_confirmer(db):
                    return False
            return True

        def _on_open_geo_2d_view(self) -> None:
            try:
                entry = self._selected_entry()
                if entry is None or self._active_domain != DOMAIN_GEODATA:
                    return
                try:
                    import wt_environment_view as _wev
                    import wt_environment_view_qt as _wev_qt
                except Exception as exc:  # noqa: BLE001
                    QMessageBox.warning(self, "无法打开地图视图", f"二维覆盖视图不可用：{exc}")
                    return
                nature_key = "terrain" if entry.nature == 1 else "roughness"
                layer = {
                    "id": entry.id,
                    "title": entry.title,
                    "kind": entry.kind,
                    "epsg": entry.epsg,
                    "bounds_wgs84": entry.bounds_wgs84,
                    "footprint_wgs84": entry.footprint_wgs84,
                    "registered": True,
                    "source": "db",
                }
                summary = dict(self._project_params or {})
                if "domain" not in summary and entry.bounds_wgs84 and not summary.get("center_lon"):
                    b = entry.bounds_wgs84
                    summary["center_lon"] = (b[0] + b[2]) / 2.0
                    summary["center_lat"] = (b[1] + b[3]) / 2.0
                    summary["radius_km"] = summary.get("radius_km") or 10.0
                epsg = int(summary.get("epsg") or entry.epsg or 4326)
                model = _wev.build_environment_view(summary, {nature_key: [layer]}, epsg=epsg)
                _wev_qt.open_environment_view_qt(self, model, theme=self.theme, focus=entry.title)
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._on_open_geo_2d_view failed")
                self._status_lbl.setText(f"打开二维视图异常: {exc}")

        def _on_check_ref_clicked(self) -> None:
            try:
                if self._closing:
                    return
                entry = self._selected_entry()
                if entry is None:
                    QMessageBox.information(self, "提示", "请先在左侧选择一条记录。")
                    return
                db = str(self._db_getter() or "").strip()
                domain = self._active_domain
                eid = entry.id
                name = getattr(entry, "name", None) or getattr(entry, "title", "")
                self._action_seq += 1
                token = self._action_seq
                self._action_busy = True
                self._action_is_write = False
                self._sync_selection_buttons(True)
                self._status_lbl.setText(f"正在查询「{name}」引用关系…")
                self._pending_action_tokens.add(token)

                def _ref_worker() -> None:
                    try:
                        refs = self._backend.check_references(db, domain, eid, item_name=name)
                        self._q.put(("action_check_refs", (token, domain, eid, name, refs)))
                    except Exception as exc:  # noqa: BLE001
                        self._q.put(("action_error", (token, "查引用", str(exc))))

                threading.Thread(target=_ref_worker, daemon=True).start()
                if not self._timer.isActive():
                    self._timer.start(50)
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._on_check_ref_clicked failed")
                self._action_busy = False
                self._sync_selection_buttons(self._selected_entry() is not None)
                self._status_lbl.setText(f"查引用异常: {exc}")

        def _on_edit_clicked(self) -> None:
            try:
                if self._closing:
                    return
                entry = self._selected_entry()
                if entry is None:
                    QMessageBox.information(self, "提示", "请先在左侧选择一条要编辑的记录。")
                    return
                if entry.is_builtin:
                    QMessageBox.warning(self, "内置只读", "系统内置样本（AccessLevel=0）禁止修改。")
                    return
                db = str(self._db_getter() or "").strip()
                domain = self._active_domain
                eid = entry.id
                name = getattr(entry, "name", None) or getattr(entry, "title", eid)
                apply_mode = bool(self._apply_getter())
                dlg = CatalogMetadataDialogQt(
                    domain, entry, apply_mode=apply_mode, theme=self.theme, parent=self,
                )
                if dlg.exec() != QDialog.DialogCode.Accepted:
                    return
                if not self._confirm_write_gate(db):
                    return
                updates = dlg.collect_updates()
                allow_prod = bool(self._allow_prod_getter())
                out_dir = self._out_dir_getter()

                self._action_seq += 1
                token = self._action_seq
                self._action_busy = True
                self._action_is_write = True
                self._sync_selection_buttons(True)
                self._status_lbl.setText(f"正在提交「{name}」元数据编辑…")
                self._pending_action_tokens.add(token)

                def _edit_worker() -> None:
                    try:
                        res = self._backend.rename_or_update_metadata(
                            db, domain, eid, updates,
                            apply=apply_mode,
                            allow_prod=allow_prod,
                            out_dir=out_dir,
                        )
                        self._q.put(("edit_write_done", (token, name, apply_mode, res)))
                    except Exception as exc:  # noqa: BLE001
                        self._q.put(("action_error", (token, "编辑元数据", str(exc))))

                threading.Thread(target=_edit_worker, daemon=True).start()
                if not self._timer.isActive():
                    self._timer.start(50)
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._on_edit_clicked failed")
                self._action_busy = False
                self._action_is_write = False
                self._sync_selection_buttons(self._selected_entry() is not None)
                self._status_lbl.setText(f"编辑元数据异常: {exc}")

        def _finish_delete_after_refs(
            self,
            domain: str,
            eid: str,
            name: str,
            db: str,
            refs: list[mlc.ReferenceItem],
        ) -> None:
            self._populate_refs(refs)
            hard = [r for r in refs if r.hard]
            if hard:
                lines = "\n".join(f"- {r.table}: {r.label}" for r in hard[:8])
                self._status_lbl.setText(f"对象「{name}」存在 {len(hard)} 处硬引用，已拦截删除。")
                QMessageBox.warning(
                    self, "存在引用 · 拒绝删除",
                    f"「{name}」仍被以下 {len(hard)} 处计算/站点硬引用，为防止破坏工程已强制拦截：\n\n{lines}",
                )
                return

            apply_mode = bool(self._apply_getter())
            mode_note = "真正执行数据库 DELETE（保留 Vault 磁盘文件）" if apply_mode else "试运行 Dry-Run（仅生成删除计划与 SQL）"
            ans = QMessageBox.question(
                self, "确认安全删除",
                f"确认对「{name}」执行 {mode_note}？\n提示：软引用/同名塔将一并列出，磁盘 Vault 文件不会被删除。",
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
            if not self._confirm_write_gate(db):
                return

            allow_prod = bool(self._allow_prod_getter())
            out_dir = self._out_dir_getter()
            self._action_seq += 1
            wtoken = self._action_seq
            self._action_busy = True
            self._action_is_write = True
            self._sync_selection_buttons(True)
            self._status_lbl.setText(f"正在执行安全删除「{name}」…")
            self._pending_action_tokens.add(wtoken)

            def _del_write_worker() -> None:
                try:
                    res = self._backend.safe_delete_item(
                        db, domain, eid,
                        apply=apply_mode,
                        allow_prod=allow_prod,
                        out_dir=out_dir,
                    )
                    self._q.put(("delete_write_done", (wtoken, name, apply_mode, res)))
                except Exception as exc:  # noqa: BLE001
                    self._q.put(("action_error", (wtoken, "安全删除", str(exc))))

            threading.Thread(target=_del_write_worker, daemon=True).start()
            if not self._timer.isActive():
                self._timer.start(50)

        def _on_delete_clicked(self) -> None:
            try:
                if self._closing:
                    return
                entry = self._selected_entry()
                if entry is None:
                    QMessageBox.information(self, "提示", "请先选择要删除的记录。")
                    return
                name = getattr(entry, "name", None) or getattr(entry, "title", entry.id)
                if entry.is_builtin:
                    QMessageBox.warning(self, "禁止删除", f"「{name}」是系统内置公共样本（AccessLevel=0），禁止删除。")
                    return
                db = str(self._db_getter() or "").strip()
                domain = self._active_domain
                eid = entry.id

                self._action_seq += 1
                token = self._action_seq
                self._action_busy = True
                self._action_is_write = False
                self._sync_selection_buttons(True)
                self._status_lbl.setText(f"正在查询「{name}」引用关系以确认安全删除…")
                self._pending_action_tokens.add(token)

                def _del_ref_worker() -> None:
                    try:
                        refs = self._backend.check_references(db, domain, eid, item_name=name)
                        self._q.put(("delete_refs_ready", (token, domain, eid, name, db, refs)))
                    except Exception as exc:  # noqa: BLE001
                        self._q.put(("action_error", (token, "安全删除", str(exc))))

                threading.Thread(target=_del_ref_worker, daemon=True).start()
                if not self._timer.isActive():
                    self._timer.start(50)
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._on_delete_clicked failed")
                self._action_busy = False
                self._action_is_write = False
                self._sync_selection_buttons(self._selected_entry() is not None)
                self._status_lbl.setText(f"安全删除异常: {exc}")

        def _on_export_csv(self) -> None:
            try:
                if self._stats is None:
                    QMessageBox.information(self, "提示", "请先点击「刷新库目录」获取统计后再导出。")
                    return
                default_path = os.path.join(str(self._out_dir_getter() or "."), f"mup_catalog_{self._stats.db}.csv")
                chosen, _ = QFileDialog.getSaveFileName(self, "导出资料库统计与台账 CSV", default_path, "CSV 文件 (*.csv)")
                if not chosen:
                    return
                saved = self._backend.export_catalog_csv(
                    chosen,
                    statistics=self._stats,
                    weather=self._weather,
                    geodata=self._geodata,
                    turbines=self._turbines,
                )
                self._status_lbl.setText(f"统计报表已导出至：{saved}")
                QMessageBox.information(self, "导出成功", f"统计报表已保存至：\n{saved}")
            except Exception as exc:  # noqa: BLE001
                logger.exception("LibraryCatalogWidget._on_export_csv failed")
                self._status_lbl.setText(f"导出 CSV 异常: {exc}")

    class LibraryCatalogDialogQt(QDialog):
        """独立的 MUP 三大资料库管理与统计专用窗口。"""

        def __init__(
            self,
            parent: Any = None,
            *,
            default_db: str = "",
            default_vault: str = "",
            db_candidates: Optional[list[str]] = None,
            work_dir: str = "",
            project_params: Optional[dict[str, Any]] = None,
            prod_checker: Optional[Callable[[str], bool]] = None,
            prod_confirmer: Optional[Callable[[str], bool]] = None,
            auto_refresh: bool = False,
            show_notes: bool = True,
            theme: Optional[dict] = None,
        ) -> None:
            _qt_theme.ensure_qapplication()
            super().__init__(_qt_theme.qt_parent_or_none(parent))
            self._target_db = str(default_db or "").strip()
            self._default_vault = str(default_vault or "").strip()
            # 全局「显示详细说明」开关：关闭时隐藏顶部库/Vault 上下文与解释小字。
            self._show_notes = bool(show_notes)
            self.setWindowTitle("📚 MUP 三大资料库管理与统计")
            self.resize(1160, 760)
            self.setMinimumSize(940, 600)
            self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(theme))

            root = QVBoxLayout(self)
            root.setContentsMargins(16, 14, 16, 14)
            root.setSpacing(10)

            card = QFrame(self)
            card.setProperty("role", "card")
            clay_outer = QVBoxLayout(card)
            clay_outer.setContentsMargins(14, 10, 14, 10)
            clay_outer.setSpacing(8)

            row1 = QHBoxLayout()
            row1.setSpacing(10)
            vault_disp = self._default_vault or "（未设置）"
            self._context_lbl = QLabel(
                f"目标库：{self._target_db or '（未设置）'}　Vault：{vault_disp}",
                card,
            )
            self._context_lbl.setProperty("role", "fieldLabel")
            self._context_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self._context_lbl.setVisible(self._show_notes)
            row1.addWidget(self._context_lbl)

            ctx_hint = QLabel("（沿用「分步与批量」顶部设置）", card)
            ctx_hint.setProperty("role", "muted")
            ctx_hint.setVisible(self._show_notes)
            row1.addWidget(ctx_hint)
            row1.addStretch(1)

            lbl_mode = QLabel("写操作模式：", card)
            lbl_mode.setProperty("role", "fieldLabel")
            row1.addWidget(lbl_mode)
            self._write_mode_combo = QComboBox(card)
            self._write_mode_combo.addItem("仅试运行（生成计划与 rollback.sql，不写库）", False)
            self._write_mode_combo.addItem("真正写库（Apply）", True)
            self._write_mode_combo.setCurrentIndex(0)
            self._write_mode_combo.currentIndexChanged.connect(self._sync_write_mode_controls)
            row1.addWidget(self._write_mode_combo)

            self._allow_prod_cb = QCheckBox("允许写入主库", card)
            self._allow_prod_cb.setToolTip("生产主库的额外安全门；勾选后仍需逐字输入库名确认")
            self._allow_prod_cb.setEnabled(False)
            row1.addWidget(self._allow_prod_cb)
            clay_outer.addLayout(row1)

            row2 = QHBoxLayout()
            row2.setSpacing(10)
            lbl_out = QLabel("审计/导出目录：", card)
            lbl_out.setProperty("role", "fieldLabel")
            row2.addWidget(lbl_out)
            default_out = os.path.join(str(work_dir).strip(), "04-WT输出", "catalog_audit") if str(work_dir).strip() else os.path.abspath("catalog_audit")
            self._out_edit = QLineEdit(default_out, card)
            row2.addWidget(self._out_edit, 1)
            btn_out = QPushButton("浏览…", card)
            btn_out.clicked.connect(self._pick_out_dir)
            row2.addWidget(btn_out)
            clay_outer.addLayout(row2)
            root.addWidget(card)

            self.catalog = LibraryCatalogWidget(
                self,
                db_getter=lambda: self._target_db,
                allow_prod_getter=self._allow_prod_cb.isChecked,
                apply_getter=lambda: bool(self._write_mode_combo.currentData()),
                out_dir_getter=lambda: self._out_edit.text().strip(),
                prod_checker=prod_checker,
                prod_confirmer=prod_confirmer,
                project_params=project_params,
                theme=theme,
            )
            root.addWidget(self.catalog, 1)

            foot = QHBoxLayout()
            foot.addStretch(1)
            btn_close = QPushButton("关闭", self)
            btn_close.clicked.connect(self.accept)
            foot.addWidget(btn_close)
            root.addLayout(foot)

            self._sync_write_mode_controls()
            if auto_refresh and self._target_db:
                self.catalog.refresh_catalog()

        def _sync_write_mode_controls(self) -> None:
            is_apply = bool(self._write_mode_combo.currentData())
            self._allow_prod_cb.setEnabled(is_apply)

        def done(self, result: int) -> None:
            try:
                self.catalog._stop_background_tasks()
            except Exception:  # noqa: BLE001
                pass
            super().done(result)

        def closeEvent(self, event) -> None:
            try:
                self.catalog._stop_background_tasks()
            except Exception:  # noqa: BLE001
                pass
            super().closeEvent(event)

        def _pick_out_dir(self) -> None:
            chosen = QFileDialog.getExistingDirectory(
                self,
                "选择审计与导出目录",
                self._out_edit.text().strip(),
                QFileDialog.Option.DontUseNativeDialog,
            )
            if chosen:
                self._out_edit.setText(chosen)


def open_library_catalog_qt(parent: Any = None, **kwargs: Any) -> Optional[bool]:
    """独立打开资料库管理统计窗口（模态）。"""
    if not QT_AVAILABLE:
        raise RuntimeError("PySide6 不可用")
    kwargs.setdefault("auto_refresh", True)
    dlg = LibraryCatalogDialogQt(parent, **kwargs)
    return dlg.exec() == QDialog.DialogCode.Accepted
