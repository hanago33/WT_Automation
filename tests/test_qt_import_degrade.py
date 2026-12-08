# -*- coding: utf-8 -*-
"""无 PySide6 环境下 Qt UI 模块可安全导入并降级。"""

from __future__ import annotations

import builtins
import importlib
import sys

_QT_MODULES = (
    "wt_library_catalog_qt",
    "wt_theme_qt",
    "wt_batch_import_qt",
    "wt_project_tree_qt",
)


def test_catalog_qt_imports_without_pyside6(monkeypatch):
    real_import = builtins.__import__

    def fake(name, *args, **kwargs):
        if name == "PySide6" or name.startswith("PySide6."):
            raise ImportError("simulated: no PySide6")
        return real_import(name, *args, **kwargs)

    for mod in _QT_MODULES:
        sys.modules.pop(mod, None)
    monkeypatch.setattr(builtins, "__import__", fake)
    try:
        for mod in ("wt_library_catalog_qt", "wt_batch_import_qt", "wt_project_tree_qt"):
            importlib.import_module(mod)  # 不得抛 NameError / ImportError
        assert sys.modules["wt_library_catalog_qt"].QT_AVAILABLE is False
        assert callable(sys.modules["wt_library_catalog_qt"]._make_item)
        assert sys.modules["wt_batch_import_qt"].is_qt_available() is False
    finally:
        monkeypatch.undo()
        for mod in _QT_MODULES:
            sys.modules.pop(mod, None)
