# -*- coding: utf-8 -*-
"""W18-1：MUPDB 主库授权（生产库名单单一 owner + 启动前拒绝静默降级）。

背景：内网目标库 ``MUPDB`` 在总控台勾选「允许写入主库」后，全链构建仍被写者报
「目标库不在允许列表」。两处根因叠加：

  1. ``mup_sql.DEFAULT_PROD_DBS`` 漏了 ``MUPDB``（``mup_profiles`` 那份是对的）；
  2. ``_wizard_launch_chain`` 在 ``_wizard_db_is_prod`` 为 False 时把用户勾选的
     ``allow_prod`` 静默降成 False，最后由写者报一个误导性的门禁错误。

本文件钉死修复口径：名单只由 ``mup_sql`` 定义一份；``MUPDB`` 默认就是生产库；
生产库默认拒绝（含 dry-run），只有显式授权放行；Launcher 对「勾选授权但目标既
不是主库、也不是副本库后缀」直接拒绝并给出正确出口，不再静默降级。

全程离线：不连库、不起子进程、不实例化整窗。
"""
from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import mup_excel_build
import mup_profiles
import mup_sql
import mup_weather_import
import WT_Launcher


def _clear_prod_env(monkeypatch):
    """隔离 ambient MUP_PROD_DBS：默认名单必须是模块常量本身在生效。"""
    monkeypatch.delenv("MUP_PROD_DBS", raising=False)


# ---------------------------------------------------------------------------
# 1. 生产库名单：单一 owner + MUPDB 在默认名单里
# ---------------------------------------------------------------------------
def test_default_prod_dbs_single_owner(monkeypatch):
    _clear_prod_env(monkeypatch)
    # mup_profiles re-export 的就是 mup_sql 的同一常量（不是各写一份）
    assert mup_profiles.DEFAULT_PROD_DBS is mup_sql.DEFAULT_PROD_DBS
    assert set(mup_profiles.DEFAULT_PROD_DBS) == set(mup_sql.DEFAULT_PROD_DBS)
    assert {"MUPLocalDb", "MUPDB"} <= set(mup_sql.DEFAULT_PROD_DBS)


def test_is_prod_db_recognizes_mupdb(monkeypatch):
    _clear_prod_env(monkeypatch)
    assert mup_sql.is_prod_db("MUPDB") is True
    assert mup_sql.is_prod_db(" mupdb ") is True
    assert mup_weather_import.is_prod_db(" mupdb ") is True
    # 副本后缀永远不是生产库（避免把副本库按主库授权）
    assert mup_sql.is_prod_db("MUPDB_intranet_verify") is False


# ---------------------------------------------------------------------------
# 2. 编排器守卫：生产库默认拒绝（含 dry-run），显式授权才放行
# ---------------------------------------------------------------------------
def test_db_guard_rejects_mupdb_without_grant(monkeypatch):
    _clear_prod_env(monkeypatch)
    for apply in (True, False):
        error = mup_excel_build._db_guard_error("MUPDB", apply=apply, allow_prod=False)
        assert error, "apply={} 应拒绝 MUPDB".format(apply)
        assert "生产库" in error
        assert "MUPDB" in error
        assert "danger-write-prod" in error


def test_db_guard_allows_mupdb_with_explicit_grant(monkeypatch):
    _clear_prod_env(monkeypatch)
    for apply in (True, False):
        assert mup_excel_build._db_guard_error(
            "MUPDB", apply=apply, allow_prod=True) is None


# ---------------------------------------------------------------------------
# 3. 资料库登记闸：与写者同一口径
# ---------------------------------------------------------------------------
def test_register_db_allowed_mupdb(monkeypatch):
    _clear_prod_env(monkeypatch)
    assert WT_Launcher._register_db_allowed("MUPDB", allow_prod=True) is True
    assert WT_Launcher._register_db_allowed("MUPDB", allow_prod=False) is False
    # 副本后缀照旧放行，未知库仍拒绝
    assert WT_Launcher._register_db_allowed("MUPDB_verify", allow_prod=False) is True
    assert WT_Launcher._register_db_allowed("some_random_db", allow_prod=True) is False


# ---------------------------------------------------------------------------
# 4. Launcher 主库身份：不依赖活动 profile
# ---------------------------------------------------------------------------
def test_wizard_db_identity_mupdb_without_profile(monkeypatch):
    _clear_prod_env(monkeypatch)
    with patch.object(WT_Launcher.LauncherApp, "_wizard_active_profile",
                      return_value=None):
        prod, basis = WT_Launcher.LauncherApp._wizard_db_identity("MUPDB")
    assert prod is True
    assert basis == "default"


# ---------------------------------------------------------------------------
# 5. 主库执行作用域：MUP_PROD_DBS 期间含 MUPDB，退出恢复原值
# ---------------------------------------------------------------------------
def test_prod_db_env_scope_includes_mupdb_and_restores(monkeypatch):
    monkeypatch.setenv("MUP_PROD_DBS", "MUPLocalDb")
    with WT_Launcher.LauncherApp._prod_db_env_scope("MUPDB", True) as changed:
        assert changed is True
        assert "MUPDB" in os.environ["MUP_PROD_DBS"].split(";")
        # 作用域内写者门禁必须认得它是生产库（而不是备份库白名单）
        assert mup_sql.is_prod_db("MUPDB") is True
    assert os.environ["MUP_PROD_DBS"] == "MUPLocalDb"


def test_prod_db_env_scope_restores_unset(monkeypatch):
    monkeypatch.delenv("MUP_PROD_DBS", raising=False)
    with WT_Launcher.LauncherApp._prod_db_env_scope("MUPDB", True) as changed:
        assert changed is True
        assert "MUPDB" in os.environ["MUP_PROD_DBS"].split(";")
    assert "MUP_PROD_DBS" not in os.environ


# ---------------------------------------------------------------------------
# 6. 勾选 allow_prod + 非主库且非副本后缀：拒绝启动并给正确文案
# ---------------------------------------------------------------------------
def test_prod_grant_refusal_for_unrecognized_db(monkeypatch):
    _clear_prod_env(monkeypatch)
    message = WT_Launcher.LauncherApp._wizard_prod_grant_refusal(
        "SOME_UNKNOWN_DB", True)
    assert message
    assert "SOME_UNKNOWN_DB" in message
    for token in ("未被识别为主库", "prodDbNames", "_verify", "_test", "_sandbox"):
        assert token in message, token
    assert "没有写任何东西" in message


def test_prod_grant_refusal_passes_prod_and_copy(monkeypatch):
    _clear_prod_env(monkeypatch)
    with patch.object(WT_Launcher.LauncherApp, "_wizard_active_profile",
                      return_value=None):
        # 已识别的主库：保持 allow_prod=True（由调用方继续走库名确认/vault 检查）
        assert WT_Launcher.LauncherApp._wizard_prod_grant_refusal("MUPDB", True) is None
    # 副本库后缀：即使勾选也按副本库处理（不拒绝、也不放宽成主库）
    assert WT_Launcher.LauncherApp._wizard_prod_grant_refusal("DEMO_verify", True) is None
    assert WT_Launcher.LauncherApp._wizard_db_is_prod("DEMO_verify") is False
    # 没勾选授权：不存在冲突
    assert WT_Launcher.LauncherApp._wizard_prod_grant_refusal("SOME_UNKNOWN_DB", False) is None


def test_launch_chain_refuses_unrecognized_prod_grant(monkeypatch):
    """勾选授权但目标不是主库 → 在启动任何链之前弹框拒绝（不静默降级）。"""
    _clear_prod_env(monkeypatch)
    app = object.__new__(WT_Launcher.LauncherApp)
    app._datalayer_dlg = MagicMock()
    app._wizard_set_busy = MagicMock()
    app._excel_chain_start = MagicMock()
    with patch.object(WT_Launcher.LauncherApp, "_wizard_db_is_prod",
                      return_value=False):
        app._wizard_launch_chain("SOME_UNKNOWN_DB", allow_prod=True)
    app._wizard_set_busy.assert_called_once_with(False)
    app._datalayer_dlg.assert_called_once()
    kind, title, message = app._datalayer_dlg.call_args.args[:3]
    assert (kind, title) == ("showerror", "全链构建")
    assert "SOME_UNKNOWN_DB" in message
    assert "未被识别为主库" in message
    assert "prodDbNames" in message
    # 早退：链没有启动
    app._excel_chain_start.assert_not_called()