# encoding: utf-8
"""WT Automation 开屏动画（从 MicroSitingDecisionAnalyst 迁移并本地化）。

架构沿用原版：无边框半透明卡片 + QVariantAnimation 时间轴 + 独立子进程播放，
主程序构建 Tk 界面期间动画独立渲染；ready 标记文件 + 15 秒兜底，避免异常时
残留一个永远置顶的窗口。

本地化改造：
  · 品牌改为 WT Automation / 风电场自动化总控台，内置矢量 WT 徽章，无外部 Logo 依赖；
  · 配色取自 wt_theme：科技蓝 #2563eb → 信息青 #0284c7 → 成功绿 #059669；
  · 叙事改为“三路任务流汇聚轮毂 → 风机成型旋转”，四阶段对应总控台启动链路；
  · 去掉中车动车车窗、红金涂装、前照灯等品牌专属绘制细节。

Windows 透明窗注意：不使用 QGraphicsDropShadowEffect（会触发
UpdateLayeredWindowIndirect failed 参数错误），阴影由 SHADOW_MARGIN 内边距
配合 QPainter 多层半透明圆角矩形叠加实现。
"""
from __future__ import annotations

import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

from PySide6.QtCore import (
    QEasingCurve,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QApplication, QLabel, QMainWindow, QWidget

try:  # 必须在 QApplication 创建前锁定高 DPI 取整策略
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
except Exception:  # noqa: BLE001 - 旧版 PySide6 无此接口时忽略
    pass


def clamp(val: float, min_val: float = 0.0, max_val: float = 1.0) -> float:
    return max(min_val, min(max_val, val))


def smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = clamp((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


class WTSplashScreen(QWidget):
    """三路任务流汇聚成风机的 WT Automation 开屏动画组件。"""

    finished = Signal()
    animation_finished = finished  # 兼容原版工程别名

    SHADOW_MARGIN = 28
    CARD_RADIUS = 18
    CARD_W = 760
    CARD_H = 460

    # wt_theme.py 同色板
    COLOR_PRIMARY = QColor("#2563eb")   # 科技蓝
    COLOR_INFO = QColor("#0284c7")      # 信息青
    COLOR_SUCCESS = QColor("#059669")   # 成功绿
    COLOR_TIP = QColor("#dc2626")       # 叶尖警示红
    COLOR_TEXT_DARK = QColor("#0f172a")
    COLOR_TEXT_MUTED = QColor("#475569")
    COLOR_TEXT_LIGHT = QColor("#94a3b8")
    COLOR_BORDER = QColor("#e2e8f0")

    # 汇聚轨道与叶片几何常数
    R_ORBIT = 82.0
    R_ROOT = 10.0
    R_TIP = 126.0
    STREAM_ARC_DEG = 46.0

    def __init__(self, duration_ms: int = 2800):
        super().__init__()
        self.duration_ms = duration_ms
        self._progress = 0.0
        self._rotor_angle = 0.0
        self._is_closing = False
        self._target_window: Optional[QWidget] = None
        self._wait_for_flag = False
        self._cruise_timer: Optional[QTimer] = None
        self._cached_shadow_pixmap = None

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.SplashScreen
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(
            self.CARD_W + self.SHADOW_MARGIN * 2,
            self.CARD_H + self.SHADOW_MARGIN * 2,
        )
        self._center_on_screen()

        self.timeline = QVariantAnimation(self)
        self.timeline.setStartValue(0.0)
        self.timeline.setEndValue(1.0)
        self.timeline.setDuration(self.duration_ms)
        self.timeline.valueChanged.connect(self._on_timeline_update)
        self.timeline.finished.connect(self._on_timeline_finished)

        self.fade_out_anim = QVariantAnimation(self)
        self.fade_out_anim.setStartValue(1.0)
        self.fade_out_anim.setEndValue(0.0)
        self.fade_out_anim.setDuration(300)
        self.fade_out_anim.setEasingCurve(QEasingCurve.Type.InOutQuad)
        self.fade_out_anim.valueChanged.connect(self.setWindowOpacity)
        self.fade_out_anim.finished.connect(self._emit_and_close)

    def _center_on_screen(self):
        screen = QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            self.move(
                geo.x() + (geo.width() - self.width()) // 2,
                geo.y() + (geo.height() - self.height()) // 2,
            )

    def start(self):
        """启动开屏动画。"""
        self._is_closing = False
        self.setWindowOpacity(1.0)
        self._progress = 0.0
        self._rotor_angle = 0.0
        self.show()
        self.timeline.start()

    def finish(self, target_window: QWidget):
        """注册目标主窗口，动画结束时平滑唤出。"""
        self._target_window = target_window
        if self._progress >= 0.98 or self._is_closing:
            self.skip_and_close()

    def restart_animation(self):
        """重新播放（空格触发）。"""
        if self._is_closing:
            return
        self.timeline.stop()
        self._progress = 0.0
        self._rotor_angle = 0.0
        self.timeline.start()

    def skip_and_close(self):
        """平滑跳过并进入主程序。"""
        if self._is_closing:
            return
        self._is_closing = True
        if self._cruise_timer is not None:
            self._cruise_timer.stop()
        self.timeline.stop()
        self.fade_out_anim.start()

    def _emit_and_close(self):
        self._transition_to_target()
        self.finished.emit()
        self.close()

    def _transition_to_target(self):
        if self._target_window is not None:
            self._target_window.show()
            self._target_window.raise_()
            self._target_window.activateWindow()

    def _on_timeline_update(self, val: float):
        p = float(val)
        self._progress = p
        # 汇聚加速 → 形变减速 → 匀速巡航
        if p < 0.32:
            speed = lerp(3.0, 6.4, smoothstep(0.0, 1.0, p / 0.32))
        elif p < 0.64:
            speed = lerp(6.4, 4.2, smoothstep(0.0, 1.0, (p - 0.32) / 0.32))
        else:
            speed = 3.6
        self._rotor_angle = (self._rotor_angle + speed) % 360.0
        self.update()

    def _on_timeline_finished(self):
        if self._wait_for_flag:
            self._start_cruise_loop()
            return
        QTimer.singleShot(220, self.skip_and_close)

    def _start_cruise_loop(self):
        if self._cruise_timer is None:
            self._cruise_timer = QTimer(self)

            def cruise_step():
                if self._is_closing:
                    self._cruise_timer.stop()
                    return
                self._rotor_angle = (self._rotor_angle + 3.6) % 360.0
                self.update()

            self._cruise_timer.timeout.connect(cruise_step)
            self._cruise_timer.start(16)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key.Key_Escape:
            self.skip_and_close()
        elif event.key() == Qt.Key.Key_Space:
            if self._progress > 0.88 or self._target_window is not None:
                self.skip_and_close()
            else:
                self.restart_animation()
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self.skip_and_close()
        super().mousePressEvent(event)

    # ------------------------------------------------------------------
    # 绘制管线
    # ------------------------------------------------------------------
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.TextAntialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
        )

        card_rect = QRectF(
            self.SHADOW_MARGIN,
            self.SHADOW_MARGIN,
            self.width() - self.SHADOW_MARGIN * 2,
            self.height() - self.SHADOW_MARGIN * 2,
        )
        self._draw_safe_drop_shadow(painter, card_rect)

        clip_path = QPainterPath()
        clip_path.addRoundedRect(card_rect, self.CARD_RADIUS, self.CARD_RADIUS)
        painter.save()
        painter.setClipPath(clip_path)

        self._draw_card_background(painter, card_rect)
        stage_center = QPointF(card_rect.center().x(), card_rect.top() + 194)
        self._draw_core_stage(painter, stage_center, self._progress)
        self._draw_brand_header(painter, card_rect, self._progress)
        self._draw_footer_and_titles(painter, card_rect, self._progress)
        painter.restore()

        painter.setPen(QPen(self.COLOR_BORDER, 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(card_rect, self.CARD_RADIUS, self.CARD_RADIUS)

    def _draw_safe_drop_shadow(self, painter: QPainter, card_rect: QRectF):
        if self._cached_shadow_pixmap is None:
            pm = QPixmap(self.size())
            pm.fill(Qt.GlobalColor.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            layers = 16
            for i in range(layers):
                ratio = (i + 1) / layers
                spread = (1.0 - ratio) * (self.SHADOW_MARGIN - 4)
                y_offset = (1.0 - ratio) * 6.0 + 2.0
                alpha = int(12 * (ratio ** 2.2))
                p.setBrush(QColor(15, 23, 42, alpha))
                r = card_rect.adjusted(-spread, -spread + y_offset, spread, spread + y_offset)
                radius = self.CARD_RADIUS + spread * 0.65
                p.drawRoundedRect(r, radius, radius)
            p.end()
            self._cached_shadow_pixmap = pm
        painter.drawPixmap(0, 0, self._cached_shadow_pixmap)

    def _draw_card_background(self, painter: QPainter, card_rect: QRectF):
        bg_grad = QLinearGradient(card_rect.topLeft(), card_rect.bottomRight())
        bg_grad.setColorAt(0.0, QColor("#ffffff"))
        bg_grad.setColorAt(0.65, QColor("#f8fafc"))
        bg_grad.setColorAt(1.0, QColor("#f1f5f9"))
        painter.fillRect(card_rect, bg_grad)

        painter.save()
        painter.setPen(QPen(QColor(226, 232, 240, 110), 1.0, Qt.PenStyle.DashLine))
        cx, cy = card_rect.center().x(), card_rect.top() + 194
        for r in (self.R_ORBIT * 0.65, self.R_ORBIT * 1.45):
            painter.drawEllipse(QPointF(cx, cy), r, r)
        painter.restore()

    def _draw_core_stage(self, painter: QPainter, center: QPointF, p: float):
        cx, cy = center.x(), center.y()
        morph_mu = smoothstep(0.30, 0.62, p)
        tower_t = smoothstep(0.56, 0.78, p)
        track_alpha = int(255 * (1.0 - smoothstep(0.28, 0.58, p)))

        if tower_t > 0.01:
            self._draw_wind_tower(painter, cx, cy, tower_t)
        if track_alpha > 2:
            self._draw_orbit_track(painter, cx, cy, track_alpha, p)

        for k in range(3):
            base_angle = self._rotor_angle + k * 120.0
            self._draw_stream_to_blade(painter, cx, cy, base_angle, morph_mu, p)

        if morph_mu > 0.05:
            self._draw_hub(painter, cx, cy, morph_mu)

    def _draw_orbit_track(self, painter: QPainter, cx: float, cy: float,
                          alpha: int, p: float):
        """流程轨道与四个阶段锚点（随进度点亮的时间轴）。"""
        painter.save()
        r_inner = self.R_ORBIT - 6.5
        r_outer = self.R_ORBIT + 6.5
        painter.setPen(QPen(QColor(241, 245, 249, int(alpha * 0.95)), 15.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(cx, cy), self.R_ORBIT, self.R_ORBIT)

        painter.setPen(QPen(QColor(186, 200, 218, int(alpha * 0.95)), 1.6))
        painter.drawEllipse(QPointF(cx, cy), r_inner, r_inner)
        painter.drawEllipse(QPointF(cx, cy), r_outer, r_outer)

        painter.setPen(QPen(QColor(203, 213, 225, int(alpha * 0.85)), 1.4))
        for deg in range(0, 360, 10):
            rad = math.radians(deg)
            cos_a, sin_a = math.cos(rad), math.sin(rad)
            painter.drawLine(
                QPointF(cx + (r_inner - 2.0) * cos_a, cy + (r_inner - 2.0) * sin_a),
                QPointF(cx + (r_outer + 2.0) * cos_a, cy + (r_outer + 2.0) * sin_a),
            )

        # 四个阶段锚点：流程时间轴节点，走到对应阶段即点亮
        for stage_idx in range(4):
            rad = math.radians(-90.0 + stage_idx * 90.0)
            x = cx + self.R_ORBIT * math.cos(rad)
            y = cy + self.R_ORBIT * math.sin(rad)
            reached = p >= stage_idx / 4.0
            painter.setPen(QPen(QColor(148, 163, 184, int(alpha * 0.75)), 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(x, y), 3.6, 3.6)
            if reached:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(self.COLOR_SUCCESS if stage_idx == 3 else self.COLOR_PRIMARY))
                painter.drawEllipse(QPointF(x, y), 2.1, 2.1)
        painter.restore()

    def _draw_stream_to_blade(
        self, painter: QPainter, cx: float, cy: float, base_angle_deg: float,
        mu: float, p: float,
    ):
        """任务流（弯曲细带）平滑插值成气动叶片（含叶尖警示色）。"""
        painter.save()
        n = 26
        pts_left, pts_right, pts_spine = [], [], []

        def get_pos(s_val: float) -> Tuple[float, float]:
            # s=0 流首汇入轮毂，s=1 流尾延伸为叶尖
            r = lerp(self.R_ORBIT, lerp(self.R_ROOT, self.R_TIP, s_val), mu)
            deg = base_angle_deg + lerp(-self.STREAM_ARC_DEG * s_val, 0.0, mu)
            rad = math.radians(deg)
            return cx + r * math.cos(rad), cy + r * math.sin(rad)

        for j in range(n + 1):
            s = j / float(n)
            px, py = get_pos(s)
            pts_spine.append((px, py))
            eps = 0.012
            prev, nxt = get_pos(max(0.0, s - eps)), get_pos(min(1.0, s + eps))
            tx, ty = nxt[0] - prev[0], nxt[1] - prev[1]
            dist = math.hypot(tx, ty)
            if dist > 1e-6:
                tx, ty = tx / dist, ty / dist
            else:
                tx, ty = 1.0, 0.0
            nx, ny = -ty, tx

            # 任务流：流首尖细、向后舒展的发光带
            stream_w = lerp(1.8, 4.6, s ** 0.65)
            # 叶片：非对称气动翼型，叶根圆柱、约 1/4 弦长最大、叶尖收束
            chord_shape = math.sin(s * math.pi * 0.88)
            taper = 1.0 - s * 0.84
            blade_l = (2.8 + 3.8 * chord_shape) * taper
            blade_r = (2.8 + 9.8 * chord_shape) * taper
            wl, wr = lerp(stream_w, blade_l, mu), lerp(stream_w, blade_r, mu)
            pts_left.append(QPointF(px - nx * wl, py - ny * wl))
            pts_right.append(QPointF(px + nx * wr, py + ny * wr))

        # 汇聚尾迹
        trail_strength = (1.0 - mu) * smoothstep(0.04, 0.22, p)
        if trail_strength > 0.02:
            tail_x, tail_y = pts_spine[-1]
            trail_path = QPainterPath()
            trail_path.moveTo(tail_x, tail_y)
            for deg_back in range(3, int(30 * trail_strength) + 1, 3):
                rad = math.radians(base_angle_deg - self.STREAM_ARC_DEG - deg_back)
                trail_path.lineTo(
                    cx + self.R_ORBIT * math.cos(rad),
                    cy + self.R_ORBIT * math.sin(rad),
                )
            trail_color = QColor(self.COLOR_PRIMARY)
            trail_color.setAlpha(int(170 * trail_strength))
            painter.setPen(QPen(trail_color, 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(trail_path)

        body_path = QPainterPath()
        body_path.moveTo(pts_left[0])
        for pt in pts_left[1:]:
            body_path.lineTo(pt)
        for pt in reversed(pts_right):
            body_path.lineTo(pt)
        body_path.closeSubpath()

        mid = n // 2
        body_grad = QLinearGradient(pts_left[mid], pts_right[mid])
        body_grad.setColorAt(0.0, QColor("#eff6ff"))
        body_grad.setColorAt(0.35, QColor("#ffffff"))
        body_grad.setColorAt(0.70, QColor("#f8fafc"))
        body_grad.setColorAt(1.0, QColor("#cbd5e1"))
        painter.setPen(QPen(QColor("#94a3b8"), 1.0))
        painter.setBrush(body_grad)
        painter.drawPath(body_path)

        painter.save()
        painter.setClipPath(body_path)

        # 自动化语义：环行阶段是「录制步骤卡片」沿轨道流转（已完成打绿勾），
        # 蜕变后步骤卡片压合成叶片上的分段刻度：步骤 → 可执行叶片。
        stream_alpha = int(255 * (1.0 - smoothstep(0.10, 0.58, mu)))
        step_positions = (0.14, 0.34, 0.54, 0.74, 0.92)
        if stream_alpha > 8:
            spine_path = QPainterPath()
            spine_path.moveTo(QPointF(*pts_spine[1]))
            for pt in pts_spine[2:]:
                spine_path.lineTo(QPointF(*pt))
            painter.setPen(QPen(QColor(37, 99, 235, int(stream_alpha * 0.75)), 1.1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(spine_path)

            for step_idx, s_pos in enumerate(step_positions):
                idx = int(n * s_pos)
                px, py = pts_spine[idx]
                alpha = int(stream_alpha * (0.65 + 0.35 * s_pos))
                done = (step_idx / float(len(step_positions))) < min(1.0, p / 0.30)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(5, 150, 105, alpha) if done
                                 else QColor(37, 99, 235, alpha))
                painter.drawRoundedRect(QRectF(px - 3.0, py - 3.0, 6.0, 6.0), 1.4, 1.4)
                if done:
                    painter.setPen(QPen(QColor(255, 255, 255, alpha), 1.0))
                    painter.drawLine(QPointF(px - 1.4, py + 0.1), QPointF(px - 0.2, py + 1.3))
                    painter.drawLine(QPointF(px - 0.2, py + 1.3), QPointF(px + 1.7, py - 1.4))

        tick_alpha = int(150 * smoothstep(0.35, 0.80, mu))
        if tick_alpha > 8:
            painter.setPen(QPen(QColor(148, 163, 184, tick_alpha), 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for s_pos in step_positions[1:-1]:
                idx = int(n * s_pos)
                painter.drawLine(pts_left[idx], pts_right[idx])

        # 叶片阶段：叶尖警示涂装
        if mu > 0.30:
            tip_start = int(n * lerp(0.92, 0.80, smoothstep(0.30, 1.0, mu)))
            tip_path = QPainterPath()
            tip_path.moveTo(pts_left[tip_start])
            for pt in pts_left[tip_start + 1:]:
                tip_path.lineTo(pt)
            for pt in reversed(pts_right[tip_start:]):
                tip_path.lineTo(pt)
            tip_path.closeSubpath()
            tip_color = QColor(self.COLOR_TIP)
            tip_color.setAlpha(int(215 * smoothstep(0.30, 0.70, mu)))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(tip_color)
            painter.drawPath(tip_path)

        painter.restore()

        if mu > 0.35:
            ridge_alpha = int(130 * smoothstep(0.35, 0.85, mu))
            ridge_path = QPainterPath()
            ridge_path.moveTo(QPointF(*pts_spine[1]))
            for pt in pts_spine[2:int(n * 0.88)]:
                ridge_path.lineTo(QPointF(*pt))
            painter.setPen(QPen(QColor(248, 250, 252, ridge_alpha), 1.2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(ridge_path)

        painter.restore()

    def _draw_wind_tower(self, painter: QPainter, cx: float, cy: float, tower_t: float):
        """锥形塔筒与地面基线。"""
        painter.save()
        y_bottom = cy + 140.0
        y_top = lerp(y_bottom, cy, tower_t)
        top_half_w, bottom_half_w = 5.2, 11.2
        tower_path = QPainterPath()
        tower_path.moveTo(cx - top_half_w, y_top)
        tower_path.lineTo(cx + top_half_w, y_top)
        tower_path.lineTo(cx + bottom_half_w, y_bottom)
        tower_path.lineTo(cx - bottom_half_w, y_bottom)
        tower_path.closeSubpath()

        alpha = int(255 * tower_t)
        grad = QLinearGradient(cx - bottom_half_w, 0, cx + bottom_half_w, 0)
        grad.setColorAt(0.0, QColor(203, 213, 225, alpha))
        grad.setColorAt(0.35, QColor(255, 255, 255, alpha))
        grad.setColorAt(0.75, QColor(226, 232, 240, alpha))
        grad.setColorAt(1.0, QColor(148, 163, 184, alpha))
        painter.setPen(QPen(QColor(203, 213, 225, alpha), 1.0))
        painter.setBrush(grad)
        painter.drawPath(tower_path)

        # 塔筒上的三格任务队列卡槽：表达自动化任务排队与顺序执行
        slot_alpha = int(190 * tower_t)
        for i in range(3):
            y = lerp(y_top + 12, y_bottom - 16, i / 2.0)
            ratio = (y - y_top) / max(1.0, y_bottom - y_top)
            w = lerp(7.0, 11.0, ratio)
            slot = QRectF(cx - w * 0.55, y - 2.6, w * 1.1, 5.2)
            painter.setPen(QPen(QColor(148, 163, 184, slot_alpha), 0.8))
            painter.setBrush(QColor(239, 246, 255, slot_alpha))
            painter.drawRoundedRect(slot, 1.4, 1.4)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self.COLOR_SUCCESS if i < 2 else self.COLOR_PRIMARY)
            painter.drawEllipse(QPointF(slot.left() + 3.0, y), 1.3, 1.3)

        base_w = 44.0 * tower_t
        painter.setPen(QPen(QColor(148, 163, 184, int(150 * tower_t)), 1.8,
                            Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(cx - base_w, y_bottom), QPointF(cx + base_w, y_bottom))
        painter.restore()

    def _draw_hub(self, painter: QPainter, cx: float, cy: float, morph_mu: float):
        """三路任务流汇聚锁定的中央轮毂。"""
        painter.save()
        hub_r = 13.0 * morph_mu
        hub_center = QPointF(cx, cy)

        # 控件定位准星：蜕变阶段短暂出现，对应图像模板/控件索引命中
        reticle_alpha = int(
            170 * smoothstep(0.10, 0.35, morph_mu)
            * (1.0 - smoothstep(0.72, 0.95, morph_mu))
        )
        if reticle_alpha > 8:
            rr = 26.0
            painter.setPen(QPen(QColor(37, 99, 235, reticle_alpha), 1.2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for sx, sy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
                x, y = cx + sx * rr, cy + sy * rr
                painter.drawLine(QPointF(x - sx * 9, y), QPointF(x, y))
                painter.drawLine(QPointF(x, y - sy * 9), QPointF(x, y))

        hub_grad = QRadialGradient(hub_center - QPointF(3, 3), hub_r * 1.4)
        hub_grad.setColorAt(0.0, QColor("#ffffff"))
        hub_grad.setColorAt(0.65, QColor("#f1f5f9"))
        hub_grad.setColorAt(1.0, QColor("#94a3b8"))
        painter.setPen(QPen(QColor("#cbd5e1"), 1.2))
        painter.setBrush(hub_grad)
        painter.drawEllipse(hub_center, hub_r, hub_r)

        ring_r = hub_r * 0.54
        painter.setPen(QPen(self.COLOR_PRIMARY, 2.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(hub_center, ring_r, ring_r)

        # 执行环与 ▶：中心即“自动化执行引擎”
        exec_r = hub_r * 1.55
        painter.setPen(QPen(QColor(37, 99, 235, int(150 * morph_mu)), 1.0,
                            Qt.PenStyle.DashLine))
        painter.drawEllipse(hub_center, exec_r, exec_r)
        play_path = QPainterPath()
        play_path.moveTo(cx - hub_r * 0.20, cy - hub_r * 0.28)
        play_path.lineTo(cx + hub_r * 0.34, cy)
        play_path.lineTo(cx - hub_r * 0.20, cy + hub_r * 0.28)
        play_path.closeSubpath()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(37, 99, 235, int(210 * morph_mu)))
        painter.drawPath(play_path)
        painter.restore()

    def _draw_brand_header(self, painter: QPainter, card_rect: QRectF, p: float):
        painter.save()
        painter.setOpacity(lerp(0.40, 1.0, smoothstep(0.42, 0.72, p)))
        top_y = card_rect.top() + 26
        left_x = card_rect.left() + 34

        badge_size = 38
        badge_rect = QRectF(left_x, top_y, badge_size, badge_size)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.COLOR_PRIMARY)
        painter.drawRoundedRect(badge_rect, 8, 8)
        font_badge = QFont("Segoe UI", 12, QFont.Weight.Bold)
        painter.setFont(font_badge)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, "WT")

        text_x = left_x + badge_size + 12
        painter.setFont(QFont("Microsoft YaHei UI", 12, QFont.Weight.Bold))
        painter.setPen(self.COLOR_TEXT_DARK)
        painter.drawText(QPointF(text_x, top_y + 17), "WT 自动化 · 总控台")

        painter.setFont(QFont("Microsoft YaHei UI", 8))
        painter.setPen(self.COLOR_TEXT_MUTED)
        painter.drawText(QPointF(text_x, top_y + 33), "风电场自动化工作流平台")

        badge_w, badge_h = 196, 28
        slogan_rect = QRectF(card_rect.right() - 34 - badge_w, top_y + 5, badge_w, badge_h)
        slogan_bg = QLinearGradient(slogan_rect.topLeft(), slogan_rect.topRight())
        slogan_bg.setColorAt(0.0, QColor(37, 99, 235, 16))
        slogan_bg.setColorAt(1.0, QColor(5, 150, 105, 18))
        painter.setPen(QPen(QColor(203, 213, 225, 180), 1.0))
        painter.setBrush(slogan_bg)
        painter.drawRoundedRect(slogan_rect, 14, 14)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.COLOR_PRIMARY)
        painter.drawEllipse(QPointF(slogan_rect.left() + 14, slogan_rect.center().y()), 3.2, 3.2)
        painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Weight.DemiBold))
        painter.setPen(QColor("#334155"))
        painter.drawText(slogan_rect.adjusted(22, 0, -8, 0),
                         Qt.AlignmentFlag.AlignCenter, "录制 · 定位 · 批量执行")
        painter.restore()

    def _draw_footer_and_titles(self, painter: QPainter, card_rect: QRectF, p: float):
        painter.save()
        reveal = smoothstep(0.50, 0.78, p)
        y_slide = (1.0 - reveal) * 8.0
        painter.setOpacity(lerp(0.55, 1.0, reveal))
        cx = card_rect.center().x()
        title_y = card_rect.bottom() - 122 + y_slide

        font_en = QFont("Segoe UI", 22, QFont.Weight.Bold)
        font_en.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.4)
        painter.setFont(font_en)
        painter.setPen(self.COLOR_TEXT_DARK)
        painter.drawText(QRectF(card_rect.left(), title_y, card_rect.width(), 36),
                         Qt.AlignmentFlag.AlignCenter, "WT Automation")

        font_zh = QFont("Microsoft YaHei UI", 11, QFont.Weight.DemiBold)
        font_zh.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3.2)
        painter.setFont(font_zh)
        painter.setPen(self.COLOR_TEXT_MUTED)
        painter.drawText(QRectF(card_rect.left(), title_y + 36, card_rect.width(), 24),
                         Qt.AlignmentFlag.AlignCenter, "风电场自动化总控台")

        painter.setOpacity(1.0)
        bar_w = card_rect.width() - 120
        bar_h = 4.5
        bar_x = cx - bar_w / 2.0
        bar_y = card_rect.bottom() - 44
        track_rect = QRectF(bar_x, bar_y, bar_w, bar_h)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#e2e8f0"))
        painter.drawRoundedRect(track_rect, bar_h / 2, bar_h / 2)

        fill_rect = QRectF(bar_x, bar_y, max(bar_h, bar_w * p), bar_h)
        bar_grad = QLinearGradient(track_rect.topLeft(), track_rect.topRight())
        bar_grad.setColorAt(0.0, self.COLOR_PRIMARY)
        bar_grad.setColorAt(0.52, self.COLOR_INFO)
        bar_grad.setColorAt(1.0, self.COLOR_SUCCESS)
        painter.setBrush(bar_grad)
        painter.drawRoundedRect(fill_rect, bar_h / 2, bar_h / 2)

        # 进度条上的阶段锚点：与外圈四阶段呼应
        for stage_idx in (1, 2, 3):
            nx = bar_x + bar_w * stage_idx / 4.0
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#ffffff") if p >= stage_idx / 4.0
                             else QColor("#94a3b8"))
            painter.drawEllipse(QPointF(nx, bar_y + bar_h / 2.0), 2.6, 2.6)

        painter.setFont(QFont("Microsoft YaHei UI", 8))
        painter.setPen(self.COLOR_TEXT_LIGHT)
        painter.drawText(QRectF(bar_x, bar_y + 9, bar_w * 0.75, 20),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         self._get_stage_status_text(p))
        painter.drawText(QRectF(bar_x + bar_w * 0.38, bar_y + 9, bar_w * 0.62, 20),
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                         f"{int(p * 100):3d}%  |  点击 / Esc 跳过")
        painter.restore()

    @staticmethod
    def _get_stage_status_text(p: float) -> str:
        if p < 0.30:
            return "阶段 01 · 装载录制步骤与流程定义 · 校验执行蓝图..."
        if p < 0.62:
            return "阶段 02 · 控件索引与图像模板匹配 · 锁定操作目标..."
        if p < 0.82:
            return "阶段 03 · 任务入队与计算门联动 · 串联执行链路..."
        return "阶段 04 · 自动化执行引擎就绪 · 正在进入总控台..."


# ----------------------------------------------------------------------
# 独立开屏进程与启动辅助
# ----------------------------------------------------------------------
def _splash_flag_path(root_dir: str) -> str:
    return os.path.join(root_dir, "logs", ".wt_splash_ready")


def run_splash_ipc(flag_path: str, duration_ms: int = 2800):
    """独立开屏动画进程：只播放动画，不做数据加载。

    主进程装配完成后创建 ``flag_path``；进度 ≥98% 且 flag 存在时淡出退出。
    15 秒兜底确保主进程异常时也不会残留置顶窗口。
    """
    try:
        app = QApplication(sys.argv)
        flag_p = Path(flag_path)
        splash = WTSplashScreen(duration_ms=duration_ms)
        splash._wait_for_flag = True

        t0 = time.monotonic()
        timer = QTimer()

        def check_ready():
            ready = splash._progress >= 0.98 and flag_p.exists()
            timeout = (time.monotonic() - t0) > 15.0
            if ready or timeout:
                timer.stop()
                splash.skip_and_close()

        timer.timeout.connect(check_ready)
        timer.start(30)
        splash.finished.connect(app.quit)
        splash.start()
        sys.exit(app.exec())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 - 动画失败绝不能阻塞主程序启动
        import traceback
        traceback.print_exc()
        sys.exit(0)


def start_splash_process(root_dir: str, enabled: bool = True) -> Tuple[object, str]:
    """启动开屏子进程，返回 (进程对象或 None, 标记文件路径或 None)。"""
    if not enabled:
        return None, None
    try:  # PySide6 在 WT 项目里是可选依赖，缺失时静默跳过动画
        import PySide6  # noqa: F401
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


# ----------------------------------------------------------------------
# 独立预览入口
# ----------------------------------------------------------------------
class DemoMainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("WT Automation 总控台（开屏动画预览）")
        self.resize(900, 560)
        label = QLabel(
            "<h2>WT Automation 主界面已就绪</h2>"
            "<p style='color:#64748B;'>开屏动画已平滑卸载，主窗口成功接管。</p>",
            self,
        )
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setCentralWidget(label)


if __name__ == "__main__":
    if "--ipc-mode" in sys.argv:
        idx = sys.argv.index("--ipc-mode")
        flag = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else "logs/.wt_splash_ready"
        run_splash_ipc(flag)
    else:
        app = QApplication(sys.argv)
        main_win = DemoMainWindow()
        splash = WTSplashScreen()
        splash.finish(main_win)
        splash.start()
        sys.exit(app.exec())
