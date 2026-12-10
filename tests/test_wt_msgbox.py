# encoding: utf-8
"""wt_msgbox：摘要拆分、展开行为与按钮返回值契约。"""

from __future__ import annotations

import tkinter as tk

import pytest

import wt_msgbox


def _make_root():
    try:
        root = tk.Tk()
    except tk.TclError:  # pragma: no cover - 无显示环境
        pytest.skip("当前环境没有可用的 Tk 显示")
    root.withdraw()
    return root


@pytest.fixture(scope="module")
def root():
    r = _make_root()
    yield r
    try:
        r.update_idletasks()
        r.destroy()
    except tk.TclError:
        pass


# --------------------------------------------------------------------------
# 摘要拆分
# --------------------------------------------------------------------------


def test_short_message_has_no_detail():
    summary, detail = wt_msgbox.split_message("请先填写目标库。")
    assert summary == "请先填写目标库。"
    assert detail == ""


def test_blank_line_splits_headline_from_details():
    text = (
        "导出失败：目标文件被占用。\n\n"
        "输出目录：D:\\out\n"
        "错误码：E_SHARING\n"
        "文件名：清苑自动化测试_map_S4_surfer_Mapping(1)_H185.dat\n"
        "建议：关闭 Surfer 后重试。"
    )
    summary, detail = wt_msgbox.split_message(text)
    assert summary == "导出失败：目标文件被占用。"
    assert detail == text


def test_long_single_block_is_truncated_in_summary():
    text = "\n".join("第 %d 行校验未通过" % i for i in range(9))
    summary, detail = wt_msgbox.split_message(text)
    assert detail == text
    assert len(summary.split("\n")) <= wt_msgbox._SUMMARY_MAX_LINES
    # 摘要必然短于全文，才能体现“更多信息”的价值
    assert len(summary) < len(detail)


def test_empty_message_is_safe():
    assert wt_msgbox.split_message("") == ("", "")
    assert wt_msgbox.split_message("\n\n") == ("", "")


# --------------------------------------------------------------------------
# 对话框行为
# --------------------------------------------------------------------------


def test_dialog_hides_detail_until_expanded(root):
    text = (
        "结论：失败。\n\n"
        "明细一：目标文件被占用\n"
        "明细二：错误码 E_SHARING\n"
        "明细三：请关闭 Surfer 后重试\n"
        "明细四：仍失败请联系维护方"
    )
    dlg = wt_msgbox._MessageDialog(
        title="导出失败", message=text, kind=wt_msgbox.ERROR,
        buttons=[("确定", "ok")], default="ok", parent=root,
    )
    try:
        assert dlg._detail
        assert dlg._detail_open is False
        assert not dlg._detail_box.grid_info()
        dlg._toggle_detail()
        root.update_idletasks()
        assert dlg._detail_open is True
        assert dlg._detail_box.grid_info()
        assert dlg._more_btn.cget("text").startswith("收起")
        dlg._toggle_detail()
        root.update_idletasks()
        assert dlg._detail_open is False
        assert not dlg._detail_box.grid_info()
    finally:
        dlg.window.destroy()


def test_dialog_without_detail_has_no_more_button(root):
    dlg = wt_msgbox._MessageDialog(
        title="完成", message="已导出 3 个文件。", kind=wt_msgbox.INFO,
        buttons=[("确定", "ok")], default="ok", parent=root,
    )
    try:
        assert dlg._more_btn is None
    finally:
        dlg.window.destroy()


def test_askyesno_escape_maps_to_no(root):
    dlg = wt_msgbox._MessageDialog(
        title="确认", message="继续？", kind=wt_msgbox.QUESTION,
        buttons=[("是", True), ("否", False)], default=True, parent=root,
    )
    try:
        assert dlg._cancel_value() is False
        # 默认按钮仍是“是”
        assert dlg._default is True
    finally:
        dlg.window.destroy()


def test_askyesnocancel_cancel_value_is_none(root):
    dlg = wt_msgbox._MessageDialog(
        title="确认", message="保存？", kind=wt_msgbox.QUESTION,
        buttons=[("是", True), ("否", False), ("取消", None)], default=True, parent=root,
    )
    try:
        assert dlg._cancel_value() is None
    finally:
        dlg.window.destroy()


def test_show_falls_back_to_native_when_toplevel_fails(monkeypatch):
    calls = []

    def boom(*_a, **_k):
        raise tk.TclError("no display")

    monkeypatch.setattr(wt_msgbox.tk, "Toplevel", boom)
    monkeypatch.setattr(wt_msgbox._native, "showinfo", lambda *a, **k: calls.append(a) or "ok")

    assert wt_msgbox.showinfo("标题", "内容") == "ok"
    assert calls and calls[0][0] == "标题"
