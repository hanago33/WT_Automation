# encoding: utf-8
"""wt_msgbox_qt：QMessageBox 包装的安装、长/短消息分流与返回值。"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import wt_theme_qt

if not wt_theme_qt.is_qt_available():  # pragma: no cover - 无 PySide6 环境
    pytest.skip("PySide6 不可用", allow_module_level=True)

from PySide6.QtWidgets import QApplication, QMessageBox

import wt_msgbox_qt


@pytest.fixture(scope="module")
def app():
    return wt_theme_qt.ensure_qapplication()


@pytest.fixture()
def fresh_install(app):
    wt_msgbox_qt.uninstall()
    wt_msgbox_qt.install()
    yield
    wt_msgbox_qt.uninstall()


LONG_TEXT = (
    "导出失败：目标文件被占用。\n\n"
    "输出目录：D:\\out\n"
    "错误码：E_SHARING\n"
    "文件名：清苑自动化测试_map_S4_surfer_Mapping(1)_H185.dat\n"
    "建议：关闭 Surfer 后重试。"
)


def test_install_is_idempotent_and_uninstall_restores(fresh_install):
    first = {name: getattr(QMessageBox, name) for name in wt_msgbox_qt._ORIGINALS}
    wt_msgbox_qt.install()
    for name, fn in first.items():
        assert getattr(QMessageBox, name) is fn
    wt_msgbox_qt.uninstall()
    assert not wt_msgbox_qt._ORIGINALS


def test_button_spec_translates_yes_no_and_ok_cancel():
    SB = QMessageBox.StandardButton
    spec, default = wt_msgbox_qt._button_spec(SB.Yes | SB.No)
    assert [s[0] for s in spec] == ["是", "否"]
    assert default == SB.Yes

    spec, default = wt_msgbox_qt._button_spec(SB.Ok | SB.Cancel)
    assert [s[0] for s in spec] == ["确定", "取消"]
    assert default == SB.Ok

    spec, _ = wt_msgbox_qt._button_spec(SB.Retry | SB.Cancel)
    assert [s[0] for s in spec] == ["重试", "取消"]


def test_long_message_routes_to_custom_dialog(fresh_install, monkeypatch):
    used = {}

    def fake_exec(self):
        used["summary"] = self._summary
        used["detail"] = self._detail
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(wt_msgbox_qt.MessageDialogQt, "exec_value", fake_exec)
    result = QMessageBox.critical(None, "导出失败", LONG_TEXT)
    assert result == QMessageBox.StandardButton.Ok
    assert used["summary"] == "导出失败：目标文件被占用。"
    assert used["detail"] == LONG_TEXT


def test_short_message_keeps_native_box(fresh_install, monkeypatch):
    seen = {}

    def fake_original(parent, title, text, buttons=None, defaultButton=None):
        seen["text"] = text
        return QMessageBox.StandardButton.Ok

    original = wt_msgbox_qt._ORIGINALS["information"]
    wrapped = wt_msgbox_qt._wrap("info", fake_original, QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", wrapped)
    assert QMessageBox.information(None, "完成", "已导出 3 个文件。") == QMessageBox.StandardButton.Ok
    assert seen["text"] == "已导出 3 个文件。"
    assert original is not None


def test_short_message_without_buttons_keeps_qt_signature(fresh_install, monkeypatch):
    """三参调用必须原样转发（不能补 buttons=None），否则 PySide6 找不到重载。"""
    seen = {}

    def fake_original(*args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        return QMessageBox.StandardButton.Ok

    wrapped = wt_msgbox_qt._wrap(
        "error", fake_original, QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", wrapped)
    result = QMessageBox.critical(None, "打开失败", "Surfer .dat 文件不存在")
    assert result == QMessageBox.StandardButton.Ok
    assert len(seen["args"]) == 3
    assert seen["kwargs"] == {}


def test_native_env_switch_bypasses_wrapper(monkeypatch):
    monkeypatch.setenv("WT_NATIVE_MSGBOX", "1")
    called = {}

    def fake_original(*args, **kwargs):
        called["hit"] = True
        return QMessageBox.StandardButton.Cancel

    wrapped = wt_msgbox_qt._wrap("warning", fake_original, QMessageBox.StandardButton.Ok)
    wrapped(None, "标题", LONG_TEXT)
    assert called["hit"] is True


def test_closing_dialog_returns_cancel_choice(app):
    SB = QMessageBox.StandardButton
    dlg = wt_msgbox_qt.MessageDialogQt(
        None, "question", "确认", LONG_TEXT,
        [("是", SB.Yes), ("否", SB.No)], SB.Yes)
    dlg.reject()
    assert dlg.result_value == SB.No


def test_split_message_reused_from_tk_module():
    summary, detail = wt_msgbox_qt.wt_msgbox.split_message(LONG_TEXT)
    assert detail == LONG_TEXT
    assert summary != detail
