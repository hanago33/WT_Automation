# encoding: utf-8
"""MUP 综合结果云图查看/编辑器（PySide6）。

与 ``mup_cloudmap_render.py`` 的关系：
  - 渲染内核仍是 ``render_cloudmap_png``，保证导出的 PNG 与批处理完全一致；
  - 本模块只加交互层：切换字段、调色标范围/分档、编辑机位与测风塔、
    缩放/平移、鼠标读数、导出 PNG。

用法::

    py -3.11 mup_cloudmap_viewer.py --dat "....dat" --project "项目目录"

默认打开平均风速（``Vmoy``）；字段下拉框按 MUP 中文名列出 .dat 中所有可用
数值列（平均风速、湍流强度、韦布尔参数 A/K、能量密度等），itemData 保留原始
列名。点位可在表格里增删改，也可以直接在图上双击添加
一个风机点。
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QRubberBand,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

import mup_cloudmap_render as cloudmap
import mup_surfer_export as surfer


class CloudmapView(QGraphicsView):
    """支持滚轮缩放、拖拽平移、鼠标读数、双击加点与矩形框选。"""

    cursorMoved = Signal(QPointF)
    pointDoubleClicked = Signal(QPointF)
    rectSelected = Signal(QRectF)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.setBackgroundBrush(QColor(238, 241, 245))
        self._pixmap_item: Optional[QGraphicsPixmapItem] = None
        self._fit_next = True
        self._selection_mode = False
        self._drag_origin_vp: Optional[QPoint] = None
        self._rubber_band = QRubberBand(QRubberBand.Rectangle, self.viewport())
        self._crop_rect_item: Optional[QGraphicsRectItem] = None
        self._crop_scene_rect: Optional[QRectF] = None

    def set_selection_mode(self, enabled: bool) -> None:
        self._selection_mode = bool(enabled)
        if self._selection_mode:
            self.setDragMode(QGraphicsView.NoDrag)
            self.setCursor(Qt.CrossCursor)
        else:
            self.hide_rubber_band()
            self.setDragMode(QGraphicsView.ScrollHandDrag)
            self.unsetCursor()

    def hide_rubber_band(self) -> None:
        self._drag_origin_vp = None
        if self._rubber_band is not None:
            self._rubber_band.hide()

    def set_crop_rect(self, scene_rect: Optional[QRectF]) -> None:
        self._crop_scene_rect = QRectF(scene_rect).normalized() if scene_rect is not None else None
        self._sync_crop_item()

    def _sync_crop_item(self) -> None:
        scene = self.scene()
        if scene is None:
            return
        if self._crop_rect_item is not None:
            try:
                scene.removeItem(self._crop_rect_item)
            except RuntimeError:
                pass
            self._crop_rect_item = None
        if self._crop_scene_rect is None or self._crop_scene_rect.isNull():
            return
        pen = QPen(QColor(37, 99, 235), 2.0, Qt.DashLine)
        pen.setCosmetic(True)
        item = scene.addRect(
            self._crop_scene_rect,
            pen,
            QBrush(QColor(37, 99, 235, 32)),
        )
        item.setZValue(10.0)
        self._crop_rect_item = item

    def set_pixmap(self, pixmap: QPixmap, *, keep_view: bool) -> None:
        scene = self.scene()
        self._crop_rect_item = None
        scene.clear()
        self._pixmap_item = scene.addPixmap(pixmap)
        scene.setSceneRect(QRectF(pixmap.rect()))
        self._sync_crop_item()
        if self._fit_next or not keep_view:
            self.fitInView(scene.sceneRect(), Qt.KeepAspectRatio)
            self._fit_next = False

    def fit(self) -> None:
        if self.scene() is not None:
            self.fitInView(self.scene().sceneRect(), Qt.KeepAspectRatio)

    def wheelEvent(self, event) -> None:  # noqa: ANN001
        factor = 1.18 if event.angleDelta().y() > 0 else 1.0 / 1.18
        current = self.transform().m11()
        if 0.15 <= current * factor <= 16.0:
            self.scale(factor, factor)
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: ANN001
        if self._selection_mode and event.button() == Qt.LeftButton:
            self._drag_origin_vp = event.position().toPoint()
            self._rubber_band.setGeometry(QRect(self._drag_origin_vp, QSize()))
            self._rubber_band.show()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: ANN001
        self.cursorMoved.emit(self.mapToScene(event.position().toPoint()))
        if self._selection_mode and self._drag_origin_vp is not None:
            rect_vp = QRect(self._drag_origin_vp, event.position().toPoint()).normalized()
            self._rubber_band.setGeometry(rect_vp)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: ANN001
        if (
            self._selection_mode
            and event.button() == Qt.LeftButton
            and self._drag_origin_vp is not None
        ):
            rect_vp = QRect(self._drag_origin_vp, event.position().toPoint()).normalized()
            self.hide_rubber_band()
            scene_rect = self.mapToScene(rect_vp).boundingRect()
            self.rectSelected.emit(scene_rect)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: ANN001
        if self._selection_mode:
            event.accept()
            return
        self.pointDoubleClicked.emit(self.mapToScene(event.position().toPoint()))
        super().mouseDoubleClickEvent(event)


class CloudmapWindow(QMainWindow):
    RESOLUTION_PRESETS = (
        ("标准 1400×1080", (1400, 1080, 150)),
        ("高清 2100×1620", (2100, 1620, 225)),
        ("超高清 2800×2160", (2800, 2160, 300)),
        ("自定义", None),
    )

    def __init__(self, dat_path: Optional[str] = None,
                 project_dir: Optional[str] = None,
                 field: Optional[str] = None):
        super().__init__()
        self.initial_field = field
        self.theme = self._resolve_theme()
        self.setWindowTitle("MUP 云图查看/编辑器")
        self.resize(1500, 980)

        self.dat_path: Optional[Path] = None
        self.project_dir: Optional[Path] = Path(project_dir) if project_dir else None
        self.table: Optional[surfer.SurferTable] = None
        self.grid: Optional[cloudmap.CloudmapGrid] = None
        self.points: List[cloudmap.MapPoint] = []
        self.point_warnings: List[str] = []
        self.last_result: Dict[str, Any] = {}
        self._updating_table = False
        self._crop_bounds: Optional[tuple[float, float, float, float]] = None
        self._preview_path = Path(tempfile.gettempdir()) / "mup_cloudmap_viewer_preview.png"

        self._build_ui()

        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(160)
        self._render_timer.timeout.connect(self._render)

        auto_note = ""
        if not dat_path and self.project_dir:
            # 主控台只传项目目录：界面自己找 04-WT输出/手动输出 里最新的 .dat，
            # 用户不再需要先过一道文件选择框。
            auto = resolve_initial_dat(self.project_dir)
            if auto is not None:
                dat_path = str(auto)
                auto_note = "已自动加载 {}".format(auto.name)
        if dat_path:
            self.load_dat(dat_path)
            if self.initial_field:
                code = cloudmap.FIELD_ALIASES.get(
                    self.initial_field, self.initial_field)
                index = self.cmb_field.findData(code)
                if index < 0 and code != self.initial_field:
                    index = self.cmb_field.findData(self.initial_field)
                if index < 0:
                    # 兼容直接传显示名/旧调用方文本。
                    index = self.cmb_field.findText(self.initial_field)
                if index >= 0:
                    self.cmb_field.setCurrentIndex(index)
            if self.project_dir:
                self.load_project_points(self.project_dir)
            if auto_note:
                self.statusBar().showMessage(auto_note, 10000)

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        # 首次 show 之前 view 还没有最终尺寸；等布局完成后再 fit，
        # 否则 1400×1080 的预览会被裁掉右侧图例。
        QTimer.singleShot(0, self.view.fit)

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        splitter = QSplitter(Qt.Horizontal, self)
        self.setCentralWidget(splitter)

        panel = QWidget()
        panel.setMaximumWidth(430)
        panel.setMinimumWidth(380)
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(10, 10, 10, 10)
        panel_layout.setSpacing(8)

        # 数据
        data_box = QGroupBox("数据")
        data_layout = QVBoxLayout(data_box)
        row = QHBoxLayout()
        self.btn_open = QPushButton("打开 .dat…")
        self.btn_open.clicked.connect(self._choose_dat)
        row.addWidget(self.btn_open)
        self.btn_open_dir = QPushButton("打开文件夹…")
        self.btn_open_dir.setToolTip("选一个文件夹，自动打开其中最新的 .dat（优先 04-WT输出/手动输出）")
        self.btn_open_dir.clicked.connect(self._choose_folder)
        row.addWidget(self.btn_open_dir)
        data_layout.addLayout(row)
        self.lbl_dat = QLabel("（未打开）")
        self.lbl_dat.setWordWrap(True)
        self.lbl_dat.setStyleSheet("color:#475569;")
        data_layout.addWidget(self.lbl_dat)
        form = QFormLayout()
        self.cmb_field = QComboBox()
        self.cmb_field.currentIndexChanged.connect(self._on_field_changed)
        form.addRow("字段：", self.cmb_field)
        data_layout.addLayout(form)
        panel_layout.addWidget(data_box)

        # 色标
        legend_box = QGroupBox("色标 / 图例")
        legend_layout = QVBoxLayout(legend_box)
        self.chk_auto_range = QCheckBox("自动范围（最小/最大值）")
        self.chk_auto_range.setChecked(True)
        self.chk_auto_range.toggled.connect(self._on_auto_range_toggled)
        legend_layout.addWidget(self.chk_auto_range)
        range_form = QFormLayout()
        self.spin_vmin = self._make_range_spin()
        self.spin_vmax = self._make_range_spin()
        self.spin_vmin.valueChanged.connect(self._schedule_render)
        self.spin_vmax.valueChanged.connect(self._schedule_render)
        self.spin_vmin.setEnabled(not self.chk_auto_range.isChecked())
        self.spin_vmax.setEnabled(not self.chk_auto_range.isChecked())
        range_form.addRow("最小值：", self.spin_vmin)
        range_form.addRow("最大值：", self.spin_vmax)
        legend_layout.addLayout(range_form)
        self.chk_zoned = QCheckBox("离散分级（MUP 17 色带）")
        self.chk_zoned.setChecked(True)
        self.chk_zoned.toggled.connect(self._schedule_render)
        legend_layout.addWidget(self.chk_zoned)
        self.chk_show_header = QCheckBox("显示标题与说明")
        self.chk_show_header.setChecked(False)
        self.chk_show_header.toggled.connect(self._schedule_render)
        legend_layout.addWidget(self.chk_show_header)
        self.chk_show_stats = QCheckBox("显示统计（最小/最大/平均）")
        self.chk_show_stats.setChecked(False)
        self.chk_show_stats.toggled.connect(self._schedule_render)
        legend_layout.addWidget(self.chk_show_stats)
        panel_layout.addWidget(legend_box)

        # 点位
        points_box = QGroupBox("机位点 / 测风塔")
        points_layout = QVBoxLayout(points_box)
        point_row = QHBoxLayout()
        self.btn_load_project = QPushButton("从项目目录加载…")
        self.btn_load_project.clicked.connect(self._choose_project)
        point_row.addWidget(self.btn_load_project)
        self.btn_load_json = QPushButton("加载点位 JSON…")
        self.btn_load_json.clicked.connect(self._choose_points_json)
        point_row.addWidget(self.btn_load_json)
        points_layout.addLayout(point_row)

        self.chk_show_turbines = QCheckBox("显示风机")
        self.chk_show_turbines.setChecked(True)
        self.chk_show_turbines.toggled.connect(self._schedule_render)
        self.chk_show_masts = QCheckBox("显示测风塔")
        self.chk_show_masts.setChecked(True)
        self.chk_show_masts.toggled.connect(self._schedule_render)
        toggle_row = QHBoxLayout()
        toggle_row.addWidget(self.chk_show_turbines)
        toggle_row.addWidget(self.chk_show_masts)
        points_layout.addLayout(toggle_row)

        self.table_points = QTableWidget(0, 4)
        self.table_points.setHorizontalHeaderLabels(["类型", "名称", "X (m)", "Y (m)"])
        header = self.table_points.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table_points.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table_points.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
        )
        self.table_points.itemChanged.connect(self._on_table_item_changed)
        points_layout.addWidget(self.table_points, 1)

        edit_row = QHBoxLayout()
        self.btn_add_point = QPushButton("添加点")
        self.btn_add_point.clicked.connect(self._add_point_row)
        edit_row.addWidget(self.btn_add_point)
        self.btn_del_point = QPushButton("删除选中")
        self.btn_del_point.clicked.connect(self._delete_selected_points)
        edit_row.addWidget(self.btn_del_point)
        points_layout.addLayout(edit_row)
        hint = QLabel("提示：在图上双击可直接添加一个风机点。")
        hint.setStyleSheet("color:#64748b;")
        hint.setWordWrap(True)
        points_layout.addWidget(hint)
        panel_layout.addWidget(points_box, 1)

        # 导出
        export_box = QGroupBox("导出")
        export_layout = QVBoxLayout(export_box)
        export_layout.setSpacing(6)

        res_form = QFormLayout()
        self.cmb_resolution = QComboBox()
        for label, _spec in self.RESOLUTION_PRESETS:
            self.cmb_resolution.addItem(label)
        self.cmb_resolution.setCurrentIndex(2)  # 默认「超高清 2800×2160」
        self.cmb_resolution.currentIndexChanged.connect(self._on_resolution_preset_changed)
        res_form.addRow("分辨率：", self.cmb_resolution)
        export_layout.addLayout(res_form)

        dim_row = QHBoxLayout()
        dim_row.setSpacing(4)
        self.spin_out_w = self._make_int_spin(400, 8000, 2800)
        self.spin_out_h = self._make_int_spin(400, 8000, 2160)
        self.spin_out_dpi = self._make_int_spin(72, 600, 300)
        dim_row.addWidget(QLabel("宽"))
        dim_row.addWidget(self.spin_out_w, 1)
        dim_row.addWidget(QLabel("× 高"))
        dim_row.addWidget(self.spin_out_h, 1)
        dim_row.addWidget(QLabel("DPI"))
        dim_row.addWidget(self.spin_out_dpi)
        export_layout.addLayout(dim_row)
        self._on_resolution_preset_changed()

        crop_row = QHBoxLayout()
        self.btn_crop_mode = QPushButton("框选导出范围")
        self.btn_crop_mode.setCheckable(True)
        self.btn_crop_mode.setStyleSheet(
            "QPushButton:checked {{ background-color: {}; color: #ffffff; border: 1px solid {}; font-weight: 600; }}".format(
                self.theme.get("primary", "#2563eb"),
                self.theme.get("primary", "#2563eb"),
            )
        )
        self.btn_crop_mode.toggled.connect(self._on_crop_mode_toggled)
        crop_row.addWidget(self.btn_crop_mode, 1)
        self.btn_clear_crop = QPushButton("清除框选")
        self.btn_clear_crop.clicked.connect(self._clear_crop)
        crop_row.addWidget(self.btn_clear_crop)
        export_layout.addLayout(crop_row)

        self.lbl_crop = QLabel("未框选（导出整幅）")
        self.lbl_crop.setWordWrap(True)
        self.lbl_crop.setStyleSheet("color:{};".format(self.theme.get("muted", "#64748b")))
        export_layout.addWidget(self.lbl_crop)

        self.btn_export = QPushButton("导出 PNG…")
        self.btn_export.setStyleSheet(
            "QPushButton {{ background-color: {}; color: #ffffff; border: 1px solid {}; padding: 6px 12px; font-weight: 600; }}"
            "QPushButton:hover {{ background-color: {}; }}".format(
                self.theme.get("primary", "#2563eb"),
                self.theme.get("primary", "#2563eb"),
                self.theme.get("primary_hover", "#1d4ed8"),
            )
        )
        self.btn_export.clicked.connect(self._export_png)
        export_layout.addWidget(self.btn_export)
        panel_layout.addWidget(export_box)

        splitter.addWidget(panel)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        toolbar = QHBoxLayout()
        self.btn_fit = QPushButton("适应窗口")
        self.btn_fit.clicked.connect(lambda: self.view.fit())
        toolbar.addWidget(self.btn_fit)
        toolbar.addStretch(1)
        self.lbl_hint = QLabel("滚轮缩放 · 拖拽平移 · 双击加点")
        self.lbl_hint.setStyleSheet("color:{};".format(self.theme.get("muted", "#64748b")))
        toolbar.addWidget(self.lbl_hint)
        right_layout.addLayout(toolbar)
        self.view = CloudmapView()
        self.view.cursorMoved.connect(self._on_cursor_moved)
        self.view.pointDoubleClicked.connect(self._on_map_double_click)
        self.view.rectSelected.connect(self._on_rect_selected)
        right_layout.addWidget(self.view, 1)
        splitter.addWidget(right)
        splitter.setStretchFactor(1, 1)

        self.statusBar().showMessage("就绪")

    @staticmethod
    def _resolve_theme() -> Dict[str, str]:
        try:
            import wt_theme_qt
            return dict(wt_theme_qt.resolve_palette())
        except Exception:  # noqa: BLE001
            return {}

    @staticmethod
    def _make_int_spin(minimum: int, maximum: int, value: int) -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(minimum, maximum)
        spin.setValue(value)
        spin.setKeyboardTracking(False)
        return spin

    def _on_resolution_preset_changed(self, *_args) -> None:
        idx = self.cmb_resolution.currentIndex()
        preset = self.RESOLUTION_PRESETS[idx][1] if 0 <= idx < len(self.RESOLUTION_PRESETS) else None
        if preset is None:
            self.spin_out_w.setEnabled(True)
            self.spin_out_h.setEnabled(True)
            self.spin_out_dpi.setEnabled(True)
            return
        w, h, dpi = preset
        self.spin_out_w.setValue(int(w))
        self.spin_out_h.setValue(int(h))
        self.spin_out_dpi.setValue(int(dpi))
        self.spin_out_w.setEnabled(False)
        self.spin_out_h.setEnabled(False)
        self.spin_out_dpi.setEnabled(False)

    @staticmethod
    def _make_range_spin() -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setDecimals(5)
        spin.setRange(-1e9, 1e9)
        spin.setSingleStep(0.01)
        spin.setKeyboardTracking(False)
        return spin

    # ------------------------------------------------------------------
    # 数据加载
    # ------------------------------------------------------------------
    def _choose_dat(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 Surfer .dat", self._picker_start(),
            "Surfer 数据 (*.dat);;所有文件 (*.*)",
        )
        if path:
            resolved, note = resolve_dat_path(path)
            if resolved is None:
                QMessageBox.warning(self, "未找到 .dat", note)
                return
            self.load_dat(str(resolved))
            if note:
                self.statusBar().showMessage(note, 10000)

    def _choose_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "选择含 .dat 的文件夹（如 04-WT输出）", self._picker_start(),
        )
        if not path:
            return
        resolved, note = resolve_dat_path(path)
        if resolved is None:
            QMessageBox.warning(self, "未找到 .dat", note)
            return
        self.load_dat(str(resolved))
        if note:
            self.statusBar().showMessage(note, 10000)

    def _picker_start(self) -> str:
        if self.dat_path is not None:
            return str(self.dat_path.parent)
        return str(self.project_dir or "")

    def load_dat(self, path: str | Path) -> None:
        try:
            table = surfer.parse_surfer_dat(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "打开失败", str(exc))
            return
        self.dat_path = Path(path)
        self.table = table
        self.lbl_dat.setText(str(self.dat_path))
        self._clear_crop()
        self.view.hide_rubber_band()
        self._populate_fields(table)
        self._update_auto_range()

    def _populate_fields(self, table: surfer.SurferTable) -> None:
        columns = [c for c in table.columns if c.upper() not in ("X", "Y", "Z")]
        preferred = [name for name in cloudmap.FIELD_METADATA if name in columns]
        extras = [name for name in columns if name not in preferred]
        ordered = preferred + extras
        self._updating_table = True
        self.cmb_field.blockSignals(True)
        try:
            self.cmb_field.clear()
            seen_labels: set[str] = set()
            for name in ordered:
                label = cloudmap.field_display_name(name)
                if label in seen_labels:
                    label = "{} ({})".format(label, name)
                seen_labels.add(label)
                # 显示 MUP 中文名，itemData 保留 .dat 原始列名（选取/回执用它）。
                self.cmb_field.addItem(label, name)
            default = "Vmoy" if "Vmoy" in ordered else (ordered[0] if ordered else "")
            if default:
                index = self.cmb_field.findData(default)
                if index >= 0:
                    self.cmb_field.setCurrentIndex(index)
        finally:
            self.cmb_field.blockSignals(False)
            self._updating_table = False
        self._on_field_changed()

    def _current_field(self) -> str:
        data = self.cmb_field.currentData()
        if data:
            return str(data)
        return str(self.cmb_field.currentText() or "Vmoy")

    def _on_field_changed(self) -> None:
        if self.table is None or not self._current_field():
            return
        try:
            self.grid = cloudmap.surfer_table_to_grid(self.table, self._current_field())
        except Exception as exc:  # noqa: BLE001
            self.statusBar().showMessage("字段解析失败：{}".format(exc))
            return
        self._update_auto_range()
        self._schedule_render()

    def _update_auto_range(self) -> None:
        if self.grid is None:
            return
        valid = self.grid.values[np.isfinite(self.grid.values)]
        if valid.size == 0:
            return
        self._updating_table = True
        try:
            self.spin_vmin.setValue(float(np.min(valid)))
            self.spin_vmax.setValue(float(np.max(valid)))
        finally:
            self._updating_table = False

    def _on_auto_range_toggled(self, checked: bool) -> None:
        self.spin_vmin.setEnabled(not checked)
        self.spin_vmax.setEnabled(not checked)
        if checked:
            self._update_auto_range()
        self._schedule_render()

    # ------------------------------------------------------------------
    # 点位
    # ------------------------------------------------------------------
    def _choose_project(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "选择项目目录（含 project.params.json / 03-WT输入）",
            str(self.project_dir or ""),
        )
        if path:
            self.load_project_points(path)

    def load_project_points(self, project_dir: str | Path) -> None:
        self.project_dir = Path(project_dir)
        try:
            points, warnings = cloudmap.load_project_points(project_dir=self.project_dir)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "点位加载失败", str(exc))
            return
        self.points = list(points)
        self.point_warnings = list(warnings)
        self._refresh_point_table()
        self._schedule_render()

    def _choose_points_json(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择点位 JSON", "", "JSON (*.json);;所有文件 (*.*)",
        )
        if not path:
            return
        try:
            points, warnings = cloudmap.load_project_points(points_json=path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "点位加载失败", str(exc))
            return
        self.points = list(points)
        self.point_warnings = list(warnings)
        self._refresh_point_table()
        self._schedule_render()

    def _refresh_point_table(self) -> None:
        self._updating_table = True
        try:
            self.table_points.setRowCount(0)
            for pt in self.points:
                self._append_point_row(pt)
        finally:
            self._updating_table = False

    def _append_point_row(self, pt: cloudmap.MapPoint) -> None:
        row = self.table_points.rowCount()
        self.table_points.insertRow(row)
        self.table_points.setItem(row, 0, QTableWidgetItem("风机" if pt.kind == "turbine" else "测风塔"))
        self.table_points.setItem(row, 1, QTableWidgetItem(str(pt.label)))
        self.table_points.setItem(row, 2, QTableWidgetItem("{:.1f}".format(pt.x)))
        self.table_points.setItem(row, 3, QTableWidgetItem("{:.1f}".format(pt.y)))

    def _add_point_row(self) -> None:
        if self.grid is None:
            return
        label = "自定义{}".format(len([p for p in self.points if p.kind == "turbine"]) + 1)
        point = cloudmap.MapPoint(
            kind="turbine", label=label,
            x=(self.grid.xmin + self.grid.xmax) / 2.0,
            y=(self.grid.ymin + self.grid.ymax) / 2.0,
            source="viewer",
        )
        self.points.append(point)
        self._refresh_point_table()
        self._schedule_render()

    def _delete_selected_points(self) -> None:
        rows = sorted({idx.row() for idx in self.table_points.selectedIndexes()}, reverse=True)
        for row in rows:
            if 0 <= row < len(self.points):
                del self.points[row]
        self._refresh_point_table()
        self._schedule_render()

    def _on_table_item_changed(self, _item: QTableWidgetItem) -> None:
        if self._updating_table:
            return
        points: List[cloudmap.MapPoint] = []
        for row in range(self.table_points.rowCount()):
            try:
                kind_text = self.table_points.item(row, 0).text().strip()
                label = self.table_points.item(row, 1).text().strip()
                x = float(self.table_points.item(row, 2).text())
                y = float(self.table_points.item(row, 3).text())
            except (AttributeError, ValueError):
                continue
            kind = "mast" if "塔" in kind_text else "turbine"
            points.append(cloudmap.MapPoint(kind=kind, label=label, x=x, y=y, source="viewer"))
        self.points = points
        self._schedule_render()

    def _visible_points(self) -> List[cloudmap.MapPoint]:
        out: List[cloudmap.MapPoint] = []
        for pt in self.points:
            if pt.kind == "turbine" and not self.chk_show_turbines.isChecked():
                continue
            if pt.kind == "mast" and not self.chk_show_masts.isChecked():
                continue
            out.append(pt)
        return out

    # ------------------------------------------------------------------
    # 渲染与导出
    # ------------------------------------------------------------------
    def _schedule_render(self, *_args) -> None:
        if self.dat_path is not None:
            self._render_timer.start()

    def _render(self) -> None:
        if self.dat_path is None:
            return
        vmin = None if self.chk_auto_range.isChecked() else float(self.spin_vmin.value())
        vmax = None if self.chk_auto_range.isChecked() else float(self.spin_vmax.value())
        if vmin is not None and vmax is not None and vmax <= vmin:
            self.statusBar().showMessage("色标最大值必须大于最小值")
            return
        try:
            result = cloudmap.render_cloudmap_png(
                self.dat_path, self._preview_path,
                points=self._visible_points(),
                field=self._current_field(),
                title=None,
                width=1400,
                height=1080,
                dpi=150,
                zoned=self.chk_zoned.isChecked(),
                show_header=self.chk_show_header.isChecked(),
                show_stats=self.chk_show_stats.isChecked(),
                vmin=vmin, vmax=vmax,
            )
        except Exception as exc:  # noqa: BLE001
            self.statusBar().showMessage("渲染失败：{}".format(exc))
            return
        self.last_result = result
        pixmap = QPixmap(str(self._preview_path))
        self.view.set_pixmap(pixmap, keep_view=True)
        stats = result.get("stats") or {}
        warnings = result.get("warnings") or []
        field_code = str(result.get("field", ""))
        msg = "字段 {}（{}） · 最小 {:.4g} · 最大 {:.4g} · 平均 {:.4g}".format(
            cloudmap.field_display_name(field_code), field_code,
            stats.get("min", float("nan")),
            stats.get("max", float("nan")), stats.get("mean", float("nan")),
        )
        if warnings:
            msg += " · " + "；".join(str(w) for w in warnings)
        self.statusBar().showMessage(msg)

    def _export_png(self) -> None:
        if self.dat_path is None:
            QMessageBox.information(self, "导出", "请先打开 .dat")
            return
        suffix = "_crop" if self._crop_bounds is not None else ""
        default = self.dat_path.with_name(
            "{}_{}{}.png".format(self.dat_path.stem, self._current_field(), suffix)
        )
        path, _ = QFileDialog.getSaveFileName(
            self, "导出云图 PNG", str(default), "PNG (*.png)",
        )
        if not path:
            return
        vmin = None if self.chk_auto_range.isChecked() else float(self.spin_vmin.value())
        vmax = None if self.chk_auto_range.isChecked() else float(self.spin_vmax.value())
        try:
            result = cloudmap.render_cloudmap_png(
                self.dat_path, path,
                points=self._visible_points(),
                field=self._current_field(),
                width=int(self.spin_out_w.value()),
                height=int(self.spin_out_h.value()),
                dpi=int(self.spin_out_dpi.value()),
                zoned=self.chk_zoned.isChecked(),
                show_header=self.chk_show_header.isChecked(),
                show_stats=self.chk_show_stats.isChecked(),
                crop=self._crop_bounds,
                vmin=vmin, vmax=vmax,
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "导出失败", str(exc))
            return
        QMessageBox.information(
            self, "导出完成",
            "已导出：\n{}\n\n{}×{} @ {} DPI".format(
                result.get("out_png"),
                result.get("width"),
                result.get("height"),
                result.get("dpi"),
            ),
        )

    # ------------------------------------------------------------------
    # 鼠标交互与框选
    # ------------------------------------------------------------------
    def _bounds_extent(self) -> Optional[tuple[float, float, float, float]]:
        if self.grid is not None:
            return (self.grid.xmin, self.grid.ymin, self.grid.xmax, self.grid.ymax)
        bounds = self.last_result.get("bounds_m") or {}
        try:
            return (
                float(bounds["xmin"]),
                float(bounds["ymin"]),
                float(bounds["xmax"]),
                float(bounds["ymax"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def _grid_steps(self) -> tuple[float, float]:
        if self.grid is not None:
            return (self.grid.step_x, self.grid.step_y)
        ext = self._bounds_extent()
        shape = self.last_result.get("grid_shape")
        if ext is not None and isinstance(shape, (list, tuple)) and len(shape) == 2:
            try:
                ny, nx = int(shape[0]), int(shape[1])
                sx = (ext[2] - ext[0]) / (nx - 1) if nx > 1 else 0.0
                sy = (ext[3] - ext[1]) / (ny - 1) if ny > 1 else 0.0
                return (sx, sy)
            except (TypeError, ValueError):
                pass
        return (0.0, 0.0)

    def _scene_to_data(self, scene_pos: QPointF) -> Optional[tuple[float, float]]:
        ext = self._bounds_extent()
        if ext is None:
            return None
        xmin, ymin, xmax, ymax = ext
        rect = self.last_result.get("map_rect_px") or {}
        try:
            left = float(rect["left"]); top = float(rect["top"])
            width = float(rect["width"]); height = float(rect["height"])
        except (KeyError, TypeError, ValueError):
            return None
        if width <= 0 or height <= 0:
            return None
        fx = (float(scene_pos.x()) - left) / width
        fy = (float(scene_pos.y()) - top) / height
        if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
            return None
        x = xmin + fx * (xmax - xmin)
        y = ymax - fy * (ymax - ymin)
        return x, y

    def _scene_rect_to_bounds(
        self,
        rect_or_p1: QRectF | QPointF,
        p2: Optional[QPointF] = None,
    ) -> Optional[tuple[float, float, float, float]]:
        if p2 is not None:
            rect = QRectF(rect_or_p1, p2).normalized()
        else:
            rect = QRectF(rect_or_p1).normalized()
        c1 = self._scene_to_data(rect.topLeft())
        c2 = self._scene_to_data(rect.bottomRight())
        if c1 is None or c2 is None:
            return None
        xmin = min(c1[0], c2[0])
        xmax = max(c1[0], c2[0])
        ymin = min(c1[1], c2[1])
        ymax = max(c1[1], c2[1])
        if xmax <= xmin or ymax <= ymin:
            return None
        step_x, step_y = self._grid_steps()
        if step_x > 0 and (xmax - xmin) < 3.0 * step_x:
            return None
        if step_y > 0 and (ymax - ymin) < 3.0 * step_y:
            return None
        return (xmin, ymin, xmax, ymax)

    def _on_crop_mode_toggled(self, checked: bool) -> None:
        self.view.set_selection_mode(checked)
        if checked:
            self.lbl_hint.setText("左键拖拽框选导出范围 · 滚轮缩放")
            self.statusBar().showMessage("框选模式：请在云图区域内拖拽矩形")
        else:
            self.lbl_hint.setText("滚轮缩放 · 拖拽平移 · 双击加点")

    def _on_rect_selected(self, scene_rect: QRectF) -> None:
        bounds = self._scene_rect_to_bounds(scene_rect)
        if bounds is None:
            self.statusBar().showMessage("框选无效：请完整框选在云图区域内，且范围不小于 3×3 个栅格步长", 6000)
            return
        self._crop_bounds = bounds
        xmin, ymin, xmax, ymax = bounds
        self.lbl_crop.setText(
            "导出范围：X {:.0f}–{:.0f} / Y {:.0f}–{:.0f}（约 {:.0f}×{:.0f} m）".format(
                xmin, xmax, ymin, ymax, xmax - xmin, ymax - ymin
            )
        )
        self.lbl_crop.setStyleSheet("color:{}; font-weight:600;".format(self.theme.get("primary_text", "#1e40af")))
        self.view.set_crop_rect(scene_rect.normalized())
        self.statusBar().showMessage("已设置导出框选范围（预览仍显示整幅，导出时裁剪）", 6000)

    def _clear_crop(self) -> None:
        self._crop_bounds = None
        self.lbl_crop.setText("未框选（导出整幅）")
        self.lbl_crop.setStyleSheet("color:{};".format(self.theme.get("muted", "#64748b")))
        self.view.set_crop_rect(None)

    def _on_cursor_moved(self, scene_pos: QPointF) -> None:
        coords = self._scene_to_data(scene_pos)
        if coords is None:
            return
        x, y = coords
        value_text = ""
        if self.grid is not None:
            ix = int(np.clip(np.searchsorted(self.grid.xs, x), 0, len(self.grid.xs) - 1))
            iy = int(np.clip(np.searchsorted(self.grid.ys, y), 0, len(self.grid.ys) - 1))
            val = float(self.grid.values[iy, ix])
            if np.isfinite(val):
                value_text = " · {}={:.5g}".format(
                    cloudmap.field_display_name(self.grid.field), val)
        self.statusBar().showMessage("X={:.1f}  Y={:.1f}{}".format(x, y, value_text))

    def _on_map_double_click(self, scene_pos: QPointF) -> None:
        coords = self._scene_to_data(scene_pos)
        if coords is None:
            return
        x, y = coords
        label = "自定义{}".format(len([p for p in self.points if p.kind == "turbine"]) + 1)
        self.points.append(cloudmap.MapPoint(
            kind="turbine", label=label, x=x, y=y, source="viewer",
        ))
        self._refresh_point_table()
        self._schedule_render()


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MUP 云图查看/编辑器（PySide6）")
    p.add_argument("--dat", default=None,
                   help="启动时打开的 Surfer .dat；也接受项目文件夹（自动取其中最新的 .dat）")
    p.add_argument("--project", default=None, help="项目目录（自动加载风机/测风塔点位）")
    p.add_argument("--field", default="Vmoy", help="启动字段（默认 Vmoy；也接受 A/k/TI 别名）")
    return p


# 项目里放综合结果的常见子目录：优先在这些目录里找 .dat，避免把
# `03-WT输入` 里的无关 .dat 也算进来。
DAT_SEARCH_SUBDIRS = ("04-WT输出", "手动输出")


def resolve_initial_dat(project_dir: Optional[str | Path]) -> Optional[Path]:
    """启动时按项目目录自动定位一个 .dat（只看结果子目录，不扫输入目录）。

    返回每个约定子目录里最新的一个 .dat；都没有则 None（界面留空，等用户
    在「打开 .dat… / 打开文件夹…」里选）。
    """
    if not project_dir:
        return None
    base = Path(project_dir)
    if not base.is_dir():
        return None
    for sub in DAT_SEARCH_SUBDIRS:
        folder = base / sub
        if not folder.is_dir():
            continue
        dats = [p for p in folder.rglob("*.dat") if p.is_file()]
        if dats:
            return max(dats, key=lambda p: p.stat().st_mtime)
    return None


def resolve_dat_path(raw: str | Path) -> tuple[Optional[Path], str]:
    """把 ``--dat`` 的输入解析成实际要打开的 .dat。

    文件路径原样返回；文件夹则按约定子目录（04-WT输出/手动输出，缺省全目录递归）
    取**最新修改**的一个 .dat，并把选择结果作为说明文字返回。找不到时返回
    ``(None, 原因)``，由调用方用可见的消息框说明，不静默退出。
    """
    path = Path(str(raw).strip()) if str(raw or "").strip() else None
    if path is None:
        return None, "没有提供 .dat 文件或项目文件夹。"
    if not path.is_dir():
        return path, ""
    candidates: List[Path] = []
    for sub in DAT_SEARCH_SUBDIRS:
        folder = path / sub
        if folder.is_dir():
            candidates.extend(p for p in folder.rglob("*.dat") if p.is_file())
    if not candidates:
        candidates = [p for p in path.rglob("*.dat") if p.is_file()]
    if not candidates:
        return None, (
            "这个文件夹里没有找到 Surfer .dat：\n{}\n"
            "请在「04-WT输出」或「手动输出」里选择 .dat 文件。".format(path))
    newest = max(candidates, key=lambda p: p.stat().st_mtime)
    note = ""
    if len(candidates) > 1:
        note = "该文件夹有 {} 个 .dat，已打开最新的一个：{}".format(
            len(candidates), newest.name)
    return newest, note


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    try:  # 与其它 Qt 工具共用可读消息框（失败时退回原生 QMessageBox）
        import wt_msgbox_qt
        wt_msgbox_qt.install()
    except Exception:  # noqa: BLE001
        pass
    dat_path: Optional[str] = None
    note = ""
    if args.dat:
        resolved, note = resolve_dat_path(args.dat)
        if resolved is None:
            print(note, file=sys.stderr)
            QMessageBox.critical(None, "打开失败", note)
            return 2
        dat_path = str(resolved)
        if note:
            print(note, file=sys.stderr)
    elif args.project and resolve_initial_dat(args.project) is None:
        # 只给了项目目录且结果还没出来：界面照常打开，改成在界面里手动选。
        note = ("项目里暂无可打开的 Surfer .dat（已找过 04-WT输出/手动输出）；"
                "可点「打开 .dat…」或「打开文件夹…」手动选择。")
        print(note, file=sys.stderr)
    window = CloudmapWindow(dat_path=dat_path, project_dir=args.project, field=args.field)
    window.show()
    # GUI 下 stdout 落到启动方给的日志：留一行“已开窗”，出问题时能区分
    # “进程活着但没窗口”和“根本没起来”。
    print("[viewer] 窗口已打开：{}".format(dat_path or "（未加载 .dat）"), flush=True)
    if note:
        window.statusBar().showMessage(note, 15000)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
