# encoding: utf-8
"""云图查看器 ``--dat`` 参数解析：文件原样、文件夹取最新、找不到时给原因。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("numpy")

import mup_cloudmap_viewer as viewer


def _touch(path, mtime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("X Y Z Vmoy\n0 0 0 1\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def test_dat_file_is_returned_unchanged(tmp_path):
    dat = _touch(tmp_path / "custom.dat", 1_000)
    resolved, note = viewer.resolve_dat_path(dat)
    assert resolved == dat
    assert note == ""


def test_folder_prefers_result_subdir_and_newest(tmp_path):
    # 根目录里的 .dat 比子目录里的旧，且不在约定子目录：不应被选中
    _touch(tmp_path / "old_root.dat", 10)
    older = _touch(tmp_path / "04-WT输出" / "older.dat", 100)
    newer = _touch(tmp_path / "手动输出" / "newer.dat", 200)

    resolved, note = viewer.resolve_dat_path(tmp_path)
    assert resolved == newer
    assert "最新的一个" in note
    assert older != resolved


def test_folder_without_dat_returns_reason(tmp_path):
    (tmp_path / "03-WT输入").mkdir()
    resolved, note = viewer.resolve_dat_path(tmp_path)
    assert resolved is None
    assert "没有找到 Surfer .dat" in note
    assert str(tmp_path) in note


def test_missing_path_is_returned_for_caller_to_report(tmp_path):
    missing = tmp_path / "not_here.dat"
    resolved, note = viewer.resolve_dat_path(missing)
    assert resolved == missing  # 由 load_dat 的错误框说明，不在解析层吞掉
    assert note == ""


def test_resolve_initial_dat_prefers_result_subdirs(tmp_path):
    _touch(tmp_path / "03-WT输入" / "input.dat", 999)  # 输入目录不算
    older = _touch(tmp_path / "04-WT输出" / "older.dat", 100)
    newer = _touch(tmp_path / "04-WT输出" / "newer.dat", 200)

    assert viewer.resolve_initial_dat(tmp_path) == newer
    assert older != newer
    assert viewer.resolve_initial_dat(None) is None


def test_resolve_initial_dat_returns_none_when_absent(tmp_path):
    (tmp_path / "04-WT输出").mkdir()
    assert viewer.resolve_initial_dat(tmp_path) is None
    assert viewer.resolve_initial_dat(tmp_path / "no_such_dir") is None


@pytest.fixture(scope="module")
def qapp():
    import wt_theme_qt

    return wt_theme_qt.ensure_qapplication()


def test_window_auto_loads_newest_dat_on_open(tmp_path, qapp):
    """只给项目目录时，窗口打开即自动加载 04-WT输出 里最新的 .dat。"""
    _touch(tmp_path / "04-WT输出" / "older.dat", 100)
    newest = _touch(tmp_path / "04-WT输出" / "newer.dat", 200)

    win = viewer.CloudmapWindow(project_dir=str(tmp_path))
    try:
        assert win.dat_path == newest
        assert "已自动加载" in win.statusBar().currentMessage()
        assert win.table is not None
        assert win.btn_open_dir.text() == "打开文件夹…"
    finally:
        win.close()
        win.deleteLater()


def test_window_without_dat_opens_empty_for_manual_pick(tmp_path, qapp):
    """项目里还没有 .dat 时窗口照常打开，由用户在界面里手动选择。"""
    win = viewer.CloudmapWindow(project_dir=str(tmp_path))
    try:
        assert win.dat_path is None
        assert win.table is None
        assert win.lbl_dat.text() == "（未打开）"
        assert win.btn_open.text() == "打开 .dat…"
    finally:
        win.close()
        win.deleteLater()


def _make_grid_dat(path, nx: int = 11, ny: int = 11, step: float = 100.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["X Y Z Vmoy"]
    for iy in range(ny):
        for ix in range(nx):
            x = 3861000.0 + ix * step
            y = 4269000.0 + iy * step
            lines.append(f"{x:.1f} {y:.1f} 200.0 {5.0 + 0.1 * ix:.2f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_viewer_default_checkboxes_and_resolution_presets(tmp_path, qapp):
    """默认勾选离散分级、隐藏标题/统计，分辨率预设超高清 2800×2160@300 并随预设联动。"""
    win = viewer.CloudmapWindow()
    try:
        assert win.chk_zoned.isChecked() is True
        assert win.chk_show_header.isChecked() is False
        assert win.chk_show_stats.isChecked() is False

        assert "超高清" in win.cmb_resolution.currentText()
        assert win.spin_out_w.value() == 2800
        assert win.spin_out_h.value() == 2160
        assert win.spin_out_dpi.value() == 300
        assert not win.spin_out_w.isEnabled()
        assert not win.spin_out_h.isEnabled()
        assert not win.spin_out_dpi.isEnabled()

        # 切换到标准 preset
        idx_std = win.cmb_resolution.findText("标准 1400×1080")
        assert idx_std >= 0
        win.cmb_resolution.setCurrentIndex(idx_std)
        assert win.spin_out_w.value() == 1400
        assert win.spin_out_h.value() == 1080
        assert win.spin_out_dpi.value() == 150
        assert not win.spin_out_w.isEnabled()

        # 切换到高清 preset
        idx_hd = win.cmb_resolution.findText("高清 2100×1620")
        assert idx_hd >= 0
        win.cmb_resolution.setCurrentIndex(idx_hd)
        assert win.spin_out_w.value() == 2100
        assert win.spin_out_h.value() == 1620
        assert win.spin_out_dpi.value() == 225
        assert not win.spin_out_dpi.isEnabled()

        # 切换到自定义
        idx_custom = win.cmb_resolution.findText("自定义")
        assert idx_custom >= 0
        win.cmb_resolution.setCurrentIndex(idx_custom)
        assert win.spin_out_w.isEnabled()
        assert win.spin_out_h.isEnabled()
        assert win.spin_out_dpi.isEnabled()
    finally:
        win.close()
        win.deleteLater()


def test_viewer_export_captures_resolution_flags_and_crop(tmp_path, qapp, monkeypatch):
    """预览始终整幅 1400×1080@150；导出透传分辨率、开关与框选 crop，并给默认文件名加 _crop。"""
    dat = _make_grid_dat(tmp_path / "site.dat")
    calls = []

    def _fake_render(dat_p, out_p, **kwargs):
        calls.append({"dat": dat_p, "out": str(out_p), "kwargs": dict(kwargs)})
        return {
            "ok": True,
            "out_png": str(out_p),
            "field": kwargs.get("field", "Vmoy"),
            "width": kwargs.get("width", 1400),
            "height": kwargs.get("height", 1080),
            "dpi": kwargs.get("dpi", 150),
            "bounds_m": {"xmin": 3861000.0, "xmax": 3862000.0, "ymin": 4269000.0, "ymax": 4270000.0},
            "map_rect_px": {"left": 100.0, "top": 20.0, "width": 800.0, "height": 800.0},
            "stats": {"min": 5.0, "max": 6.0, "mean": 5.5},
            "warnings": [],
        }

    monkeypatch.setattr(viewer.cloudmap, "render_cloudmap_png", _fake_render)

    win = viewer.CloudmapWindow(dat_path=str(dat))
    try:
        # 手动触发预览渲染
        win._render()
        assert len(calls) == 1
        preview_kw = calls[-1]["kwargs"]
        assert preview_kw["width"] == 1400
        assert preview_kw["height"] == 1080
        assert preview_kw["dpi"] == 150
        assert preview_kw["zoned"] is True
        assert preview_kw["show_header"] is False
        assert preview_kw["show_stats"] is False
        assert "crop" not in preview_kw or preview_kw["crop"] is None

        # 勾选标题、设置框选并导出
        win.chk_show_header.setChecked(True)
        win.chk_show_stats.setChecked(True)
        crop_bounds = (3861200.0, 4269200.0, 3861800.0, 4269800.0)
        win._crop_bounds = crop_bounds

        saved_defaults = []
        out_file = str(tmp_path / "exported.png")
        monkeypatch.setattr(
            viewer.QFileDialog,
            "getSaveFileName",
            lambda _parent, _title, default_path, _flt: (saved_defaults.append(default_path) or (out_file, "PNG (*.png)")),
        )
        info_msgs = []
        monkeypatch.setattr(
            viewer.QMessageBox,
            "information",
            lambda _parent, _title, text: info_msgs.append(text),
        )

        win._export_png()
        assert len(saved_defaults) == 1
        assert saved_defaults[0].endswith("site_Vmoy_crop.png")
        assert len(calls) == 2
        exp_kw = calls[-1]["kwargs"]
        assert exp_kw["width"] == 2800
        assert exp_kw["height"] == 2160
        assert exp_kw["dpi"] == 300
        assert exp_kw["show_header"] is True
        assert exp_kw["show_stats"] is True
        assert exp_kw["zoned"] is True
        assert exp_kw["crop"] == crop_bounds
        assert "2800×2160" in info_msgs[0] and "300 DPI" in info_msgs[0]

        # 加载新 .dat 时自动清除框选
        dat2 = _make_grid_dat(tmp_path / "site2.dat")
        win.load_dat(dat2)
        assert win._crop_bounds is None
        assert win.lbl_crop.text() == "未框选（导出整幅）"
    finally:
        win.close()
        win.deleteLater()


def test_viewer_scene_rect_to_bounds_conversion_and_validation(qapp):
    """固定 map_rect_px 与 bounds_m：验证场景矩形转数据矩形、出界/过小返回 None。"""
    from PySide6.QtCore import QPointF, QRectF

    win = viewer.CloudmapWindow()
    try:
        win.last_result = {
            "map_rect_px": {"left": 100.0, "top": 20.0, "width": 500.0, "height": 500.0},
            "bounds_m": {"xmin": 3861000.0, "xmax": 3862000.0, "ymin": 4269000.0, "ymax": 4270000.0},
            "grid_shape": [11, 11],  # step_x = 100m, step_y = 100m -> 最小 300x300m
        }

        # (200, 120) -> fx=0.2, fy=0.2 -> x=3861200, y=4269800
        # (500, 420) -> fx=0.8, fy=0.8 -> x=3861800, y=4269200
        bounds = win._scene_rect_to_bounds(QPointF(200.0, 120.0), QPointF(500.0, 420.0))
        assert bounds is not None
        assert bounds == pytest.approx((3861200.0, 4269200.0, 3861800.0, 4269800.0))

        # 一角出界（left=50 < 100）-> None
        assert win._scene_rect_to_bounds(QRectF(50.0, 120.0, 300.0, 300.0)) is None

        # 过小（宽 100px = 200m < 3*100m）-> None
        assert win._scene_rect_to_bounds(QPointF(200.0, 120.0), QPointF(300.0, 320.0)) is None

        # 通过 _on_rect_selected 更新 UI 状态并用 _clear_crop 清除
        win._on_rect_selected(QRectF(200.0, 120.0, 300.0, 300.0))
        assert win._crop_bounds == pytest.approx((3861200.0, 4269200.0, 3861800.0, 4269800.0))
        assert "3861200" in win.lbl_crop.text() and "600×600 m" in win.lbl_crop.text()
        win._clear_crop()
        assert win._crop_bounds is None
        assert win.lbl_crop.text() == "未框选（导出整幅）"
    finally:
        win.close()
        win.deleteLater()


def test_viewer_field_combo_shows_mup_names_but_keeps_codes(tmp_path, qapp):
    """字段下拉显示 MUP 中文名；itemData 与导出/渲染仍用 .dat 原始列名。"""
    dat = tmp_path / "multi_field.dat"
    lines = ["X Y Z Vmoy Tmoy"]
    for iy in range(5):
        for ix in range(5):
            x = 3861000.0 + ix * 100.0
            y = 4269000.0 + iy * 100.0
            lines.append(
                "{:.1f} {:.1f} 200.0 {:.3f} {:.4f}".format(
                    x, y, 5.0 + ix * 0.1, 0.04 + ix * 0.001))
    dat.write_text("\n".join(lines) + "\n", encoding="utf-8")

    win = viewer.CloudmapWindow(dat_path=str(dat))
    try:
        texts = [win.cmb_field.itemText(i) for i in range(win.cmb_field.count())]
        data = [win.cmb_field.itemData(i) for i in range(win.cmb_field.count())]
        assert "平均风速" in texts
        assert "湍流强度" in texts
        assert "Vmoy" not in texts and "Tmoy" not in texts  # 展示层不暴露字段码
        assert data[texts.index("平均风速")] == "Vmoy"
        assert data[texts.index("湍流强度")] == "Tmoy"

        # 默认仍选平均风速；切换后身份仍是原始列名。
        assert win._current_field() == "Vmoy"
        win.cmb_field.setCurrentIndex(win.cmb_field.findData("Tmoy"))
        assert win.cmb_field.currentText() == "湍流强度"
        assert win._current_field() == "Tmoy"
    finally:
        win.close()
        win.deleteLater()
