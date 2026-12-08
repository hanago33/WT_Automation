# -*- coding: utf-8 -*-
"""wt_independent_tools 测试：只打纯函数与可注入的数据模型层。

约束（与任务口径一致）：不创建真实 Tk 窗口、不连库、不启动子进程。
GUI 编排本身不在本文件覆盖范围（已知未验证项：GUI 真机点击、真实库导出）。
"""

from __future__ import annotations

import json
import sys
import types as pytypes
from pathlib import Path

import pytest

import mup_matrix_expander
import mup_offline_export
import wt_independent_tools as it


# --------------------------------------------------------------------------
# 站点检索 SQL 生成
# --------------------------------------------------------------------------


def test_site_search_sql_shape():
    sql = it.build_site_search_sql("复现站")
    assert sql.startswith("SELECT Id, Name FROM dbo.Sites")
    assert "WHERE Name LIKE " in sql
    assert "ORDER BY ModificationDate DESC;" in sql
    assert "ESCAPE '\\'" in sql


def test_site_search_sql_chinese_is_hex_safe():
    """中文字面量必须走 CONVERT(hex) 通道：整条 SQL 落在 ASCII，避开 sqlcmd 代码页改写。"""
    sql = it.build_site_search_sql("复现站甲")
    expected_hex = "%复现站甲%".encode("utf-16-le").hex().upper()
    assert "CONVERT(nvarchar(max), 0x%s)" % expected_hex in sql
    assert sql.isascii(), "含中文片段时整条 SQL 不得再含非 ASCII 字节"


def test_site_search_sql_quote_injection_safe():
    """单引号必须被翻倍成 ''，无法逃出 N'...' 字面量。"""
    fragment = "O'Brien') OR 1=1--"
    sql = it.build_site_search_sql(fragment)
    assert "LIKE N'%O''Brien'') OR 1=1--%' ESCAPE '\\'" in sql


def test_site_search_sql_like_wildcards_are_literal():
    """% / _ / [ 在检索框里按字面量对待，经 ESCAPE 转义后不再当通配符。"""
    sql = it.build_site_search_sql("a_b%c[d")
    assert "LIKE N'%a\\_b\\%c\\[d%' ESCAPE '\\'" in sql


def test_site_search_sql_empty_fragment_rejected():
    with pytest.raises(ValueError):
        it.build_site_search_sql("   ")


# --------------------------------------------------------------------------
# 综合卡 SQL 与行格式化
# --------------------------------------------------------------------------


def test_case_list_sql_shape_and_guid_literal():
    guid = "EA368C7F-9810-487D-BE4C-BBCC9339C83E"
    sql = it.build_case_list_sql(guid)
    assert "WHERE c.Parent_Id = N'%s'" % guid in sql
    assert "JOIN dbo.ComputationObject co ON co.Parent_Id = c.Id " \
           "AND co.Discriminator = 'MTDWRAAnalysisObject'" in sql
    assert "JOIN dbo.WRAAnalysis w ON w.ComputationObject_Id = co.Id" in sql
    assert "LEFT JOIN dbo.WROutputs o ON o.WRAnalysis_Id = w.Id" in sql
    assert "ORDER BY w.SynthesisNumber;" in sql


def test_case_list_sql_chinese_guid_still_safe():
    """异常输入（非 GUID 中文串）也不破字面量：走 hex 通道。"""
    sql = it.build_case_list_sql("站点甲")
    assert "WHERE c.Parent_Id = CONVERT(nvarchar(max), 0x" in sql


def test_case_list_sql_empty_guid_rejected():
    with pytest.raises(ValueError):
        it.build_case_list_sql("")


def test_case_status_word_mapping():
    assert it.case_status_word("2", "") == "完成"
    assert it.case_status_word("2", "NULL") == "完成"          # sqlcmd 的 NULL 字面量按空算
    assert it.case_status_word(" 2 ", None) == "完成"
    assert it.case_status_word("2", "Cancelled by user") == "已取消"
    assert it.case_status_word("3", "") == "3"                  # 其他按原值显示
    assert it.case_status_word("2", "1005") == "2"              # 错误码非取消 → 原值
    assert it.case_status_word("", "") == "未知"
    assert it.case_status_word("NULL", "NULL") == "未知"


def test_clean_sql_cell():
    assert it.clean_sql_cell("NULL") == ""
    assert it.clean_sql_cell(" null ") == ""
    assert it.clean_sql_cell(None) == ""
    assert it.clean_sql_cell(" 站点甲 ") == "站点甲"
    assert it.clean_sql_cell("") == ""


def test_format_site_rows():
    rows = [
        ["id-1", "站点甲", "2026-11-20 08:00:00"],
        ["id-2", "站点乙"],
        ["id-3", "站点丙", "NULL"],
    ]
    out = it.format_site_rows(rows)
    assert [r["guid"] for r in out] == ["id-1", "id-2", "id-3"]
    assert [r["name"] for r in out] == ["站点甲", "站点乙", "站点丙"]
    assert out[0]["modified"] == "2026-11-20 08:00:00"
    assert out[1]["modified"] == ""      # 缺列容错为空
    assert out[2]["modified"] == ""      # NULL 容错为空


def test_format_case_rows():
    rows = [
        ["c1", "Case甲", "w1", "2", "2", ""],
        ["c2", "Case乙", "w2", "5", "1", "Cancelled"],
        ["c3", "Case丙", "w3", "7", "NULL", "NULL"],
    ]
    out = it.format_case_rows(rows)
    assert [(r["case_id"], r["case_name"], r["wra_id"], r["synthesis"]) for r in out] == [
        ("c1", "Case甲", "w1", "2"),
        ("c2", "Case乙", "w2", "5"),
        ("c3", "Case丙", "w3", "7"),
    ]
    assert [r["status"] for r in out] == ["完成", "已取消", "未知"]
    assert out[1]["error_code"] == "Cancelled"
    assert out[0]["status_raw"] == "2"


# --------------------------------------------------------------------------
# 可注入查询（fake query，不连库）
# --------------------------------------------------------------------------


def test_query_sites_with_fake_query():
    calls = []

    def fake_query_rows(db, sql, timeout=120, var_width=None):
        calls.append((db, sql))
        return [["id-1", "站点甲"], ["id-2", "复现站乙"]]

    rows = it.query_sites("MUPLocalDb_test", "复现", query_rows=fake_query_rows)
    assert rows == [["id-1", "站点甲"], ["id-2", "复现站乙"]]
    assert calls[0][0] == "MUPLocalDb_test"
    assert "FROM dbo.Sites" in calls[0][1]
    formatted = it.format_site_rows(rows)
    assert formatted[1] == {"guid": "id-2", "name": "复现站乙", "modified": ""}


def test_query_cases_with_fake_query():
    calls = []

    def fake_query_rows(db, sql, timeout=120, var_width=None):
        calls.append((db, sql))
        return [["c-1", "Case甲", "w-1", "2", "2", ""]]

    rows = it.query_cases("MUPLocalDb_test", "GUID-1", query_rows=fake_query_rows)
    assert rows == [["c-1", "Case甲", "w-1", "2", "2", ""]]
    assert "Parent_Id = N'GUID-1'" in calls[0][1]
    assert it.format_case_rows(rows)[0]["status"] == "完成"


# --------------------------------------------------------------------------
# 导出：默认目录 / 默认命名 / 失败文案
# --------------------------------------------------------------------------


def test_default_export_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert it.default_export_dir() == tmp_path / "04-WT输出"
    assert it.default_export_dir("D:/项目根") == Path("D:/项目根") / "04-WT输出"


def test_export_name_preview_matches_offline_export():
    preview = it.export_name_preview("DEMO (1)", 2)
    assert preview["frequency"] == "DEMO (1)_WRA2_Frequency_Matrix.txt"
    assert preview["turbulence"] == "DEMO (1)_WRA2_TurbulenceIntensityTotal_Matrix.txt"
    assert preview["production"] == "DEMO (1)_WRA2_Production_Matrix.txt"
    assert preview["synthesis"] == "DEMO (1)_S2.xlsx"
    assert preview["iec"] == "DEMO (1)_S2_IEC.xlsx"
    assert preview["manifest"] == "DEMO (1)" + mup_offline_export.MANIFEST_SUFFIX


def test_export_error_message_vault_unreachable():
    prefix = "Vault 不可达或该综合没有产物，请检查连接配置 / 挂载"
    exc = mup_matrix_expander.MatrixExpandError("X: no SYNTHESIS_FILES directory found")
    assert it.export_error_message(exc).startswith(prefix)
    assert it.export_error_message(FileNotFoundError("no .wrp")).startswith(prefix)
    # 其余异常原样透出，不冒充 vault 问题
    assert it.export_error_message(ValueError("boom")) == "导出失败：boom"


# --------------------------------------------------------------------------
# 连接配置兜底（profile 可选模块 + 环境变量）
# --------------------------------------------------------------------------


def test_profile_fallback_to_env_when_module_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "mup_profiles", None)  # import 即 ImportError
    env = {"MUP_LOCALDB_NAME": "MUPLocalDb_test", "MUP_VAULT_ROOT": "X:/vault"}
    info = it.load_connection_info(env=env)
    assert info == {
        "name": "(未配置)",
        "db": "MUPLocalDb_test",
        "vault_root": "X:/vault",
        "vault_uri": "",
        "login": "",
    }


def test_profile_module_used_when_available(monkeypatch):
    fake_prof = {
        "name": "内网-测试",
        "db": "MUPLocalDb_verify",
        "vault_root": "H:/ProgramData/Meteodyn/MUP",
        "login": "liaot",
        "password": "SECRET-PW",
        "conn_str": "Server=secret-host;Database=secret-db",
    }
    module = pytypes.ModuleType("mup_profiles")
    module.active_profile = lambda: fake_prof
    monkeypatch.setitem(sys.modules, "mup_profiles", module)
    info = it.load_connection_info(env={})
    assert info["name"] == "内网-测试"
    assert info["db"] == "MUPLocalDb_verify"
    assert info["vault_root"] == "H:/ProgramData/Meteodyn/MUP"
    assert info["login"] == "liaot"
    # 绝不显示口令/连接串
    assert "SECRET-PW" not in json.dumps(info)
    assert "secret-host" not in json.dumps(info)


def test_profile_to_info_reads_mup_profiles_nested_shape():
    prof = {
        "name": "Sandbox SQL Server",
        "db": {"database": "MUPDB_sandbox", "server": "srv", "login": "sa"},
        "vault": {"kind": "ftp", "root": "", "uri": "ftp://u@host:21"},
        "hpc": {"url": "https://hpc"},
        "mup": {"login": "admin"},
    }
    info = it.profile_to_info(prof)
    assert info["name"] == "Sandbox SQL Server"
    assert info["db"] == "MUPDB_sandbox"
    assert info["vault_root"] == ""
    assert info["vault_uri"] == "ftp://u@host:21"
    assert info["login"] == "admin"
    assert not any(str(value).startswith("{") for value in info.values())


def test_profile_to_info_supports_object_profile():
    prof = pytypes.SimpleNamespace(
        name="对象配置", db="MUPLocalDb_sandbox", vault_root="V:/v",
        login="op", password="pw")
    info = it.profile_to_info(prof)
    assert info["name"] == "对象配置"
    assert info["db"] == "MUPLocalDb_sandbox"
    assert "pw" not in json.dumps(info)


def test_profile_broken_module_still_falls_back(monkeypatch):
    def _boom():
        raise RuntimeError("配置模块坏了")

    module = pytypes.ModuleType("mup_profiles")
    module.active_profile = _boom
    monkeypatch.setitem(sys.modules, "mup_profiles", module)
    info = it.load_connection_info(env={"MUP_LOCALDB_NAME": "d1", "MUP_VAULT_ROOT": "v1"})
    assert info["name"] == "(未配置)"
    assert info["db"] == "d1"


# --------------------------------------------------------------------------
# vault 解析优先级
# --------------------------------------------------------------------------


def test_resolve_export_vault_normalizes_base_root(tmp_path):
    base = tmp_path / "mupdata"
    vault = base / "local_user_x"
    (vault / "SYNTHESIS_FILES").mkdir(parents=True)
    (vault / "SYNTHESIS_FILES" / "a_synthesis_1.wrp").write_bytes(b"x")
    assert it.resolve_export_vault(str(base)) == str(vault)


def test_resolve_export_vault_prefers_configured(monkeypatch):
    def _must_not_call():
        raise AssertionError("配置给了本地根时不得再问 mup_vault_export")

    module = pytypes.ModuleType("mup_vault_export")
    module.resolve_vault_root = _must_not_call
    monkeypatch.setitem(sys.modules, "mup_vault_export", module)
    assert it.resolve_export_vault("H:/local_vault") == "H:/local_vault"


def test_resolve_export_vault_falls_back_to_module(monkeypatch):
    module = pytypes.ModuleType("mup_vault_export")
    module.resolve_vault_root = lambda: "V:/resolved"
    monkeypatch.setitem(sys.modules, "mup_vault_export", module)
    assert it.resolve_export_vault("") == "V:/resolved"


def test_resolve_export_vault_unavailable_returns_empty(monkeypatch):
    monkeypatch.setitem(sys.modules, "mup_vault_export", None)
    assert it.resolve_export_vault("") == ""


# --------------------------------------------------------------------------
# 气象录入输入辅助
# --------------------------------------------------------------------------


def test_weather_tim_from_internal_file(tmp_path):
    internal = tmp_path / "mast_internal.tim"
    internal.write_bytes(b"VERSION2.0\r\n1 2 3\r\n")
    assert it.is_tim_internal(internal) is True
    assert it.weather_tim_from("塔甲", internal) is None


def test_weather_tim_from_external_or_missing(tmp_path):
    external = tmp_path / "mast_external.tim"
    external.write_bytes(b"plain text, not internal\n")
    assert it.is_tim_internal(external) is False
    # 非内部 .tim 与无 tim 一样：按塔名从来源库反查
    assert it.weather_tim_from("塔甲", external) == "塔甲"
    assert it.weather_tim_from("塔甲", None) == "塔甲"
    assert it.weather_tim_from("", None) is None


def test_parse_float_text():
    assert it.parse_float_text(" 125.5 ") == 125.5
    assert it.parse_float_text("-3") == -3.0
    assert it.parse_float_text("") is None
    assert it.parse_float_text("abc") is None
    assert it.parse_float_text(None) is None


def test_apply_parsed_mast_reads_runtime_config(tmp_path):
    try:
        from tests._tk_support import shared_tk_root
    except ImportError:
        from _tk_support import shared_tk_root

    tk, root = shared_tk_root()
    tim_path = str(tmp_path / "M1-tim.txt")
    ti_path = str(tmp_path / "M1-TI.txt")
    tis_path = str(tmp_path / "M1-TISD.txt")

    app = object.__new__(it.IndependentToolsApp)
    app.var_mast_name = tk.StringVar(master=root)
    app.var_mast_lat = tk.StringVar(master=root)
    app.var_mast_lon = tk.StringVar(master=root)
    app.var_mast_elev = tk.StringVar(master=root)
    app.var_mast_height = tk.StringVar(master=root)
    app.var_mast_tim = tk.StringVar(master=root)
    app.var_mast_ti = tk.StringVar(master=root)
    app.var_mast_tisd = tk.StringVar(master=root)
    app._parsed_masts = [{
        "runtime_config": {
            "mastName": "M1",
            "latitude": "31.2",
            "longitude": "121.4",
            "elevation": "50",
            "hubHeight": "125",
            "mastImportFilePath": tim_path,
            "tiFilePath": ti_path,
            "tisFilePath": tis_path,
        },
        "text_overrides": {},
        "path_prefix_overrides": {},
    }]
    app._apply_parsed_mast(0)

    assert app.var_mast_name.get() == "M1"
    assert app.var_mast_lat.get() == "31.2"
    assert app.var_mast_lon.get() == "121.4"
    assert app.var_mast_elev.get() == "50"
    assert app.var_mast_height.get() == "125"
    assert app.var_mast_tim.get() == tim_path
    assert app.var_mast_ti.get() == ti_path
    assert app.var_mast_tisd.get() == tis_path
