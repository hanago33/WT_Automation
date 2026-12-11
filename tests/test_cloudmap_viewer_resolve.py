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
