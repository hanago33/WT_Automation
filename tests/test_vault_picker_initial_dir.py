# -*- coding: utf-8 -*-
"""WT_Launcher.LauncherApp._vault_picker_initial_dir 目录回退策略单测。"""

from __future__ import annotations

import sys

import WT_Launcher
import mup_paths


def test_vault_picker_initial_dir_prefers_existing_current(tmp_path, monkeypatch):
    fallback = tmp_path / "fallback"
    fallback.mkdir()
    monkeypatch.setattr(mup_paths, "data_root", lambda: str(fallback))

    current = tmp_path / "current_vault"
    current.mkdir()
    assert WT_Launcher.LauncherApp._vault_picker_initial_dir(str(current)) == str(current)


def test_vault_picker_initial_dir_falls_back_to_mup_data_root(tmp_path, monkeypatch):
    root = tmp_path / "mup_root"
    root.mkdir()
    monkeypatch.setattr(mup_paths, "data_root", lambda: str(root))

    missing = tmp_path / "not_exists"
    assert WT_Launcher.LauncherApp._vault_picker_initial_dir(str(missing)) == str(root)


def test_vault_picker_initial_dir_returns_empty_when_data_root_missing(tmp_path, monkeypatch):
    missing_root = tmp_path / "missing_mup_root"
    monkeypatch.setattr(mup_paths, "data_root", lambda: str(missing_root))

    assert WT_Launcher.LauncherApp._vault_picker_initial_dir("") == ""


def test_vault_picker_initial_dir_returns_empty_when_mup_paths_import_fails(monkeypatch):
    monkeypatch.setitem(sys.modules, "mup_paths", None)
    assert WT_Launcher.LauncherApp._vault_picker_initial_dir("") == ""
