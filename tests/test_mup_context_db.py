"""Tests for the LocalDB → ExportContext adapter."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_context_db as context_db  # noqa: E402
import mup_excel_export_p1 as p1  # noqa: E402
import mup_matrix_expander as expander  # noqa: E402
import mup_sql  # noqa: E402

VAULT = Path(
    r"H:\ProgramData\Meteodyn\MUP\local_liao_be917e43-a15c-4db7-8573-822cecb16f78"
    r"\SYNTHESIS_FILES"
)
WRP_PATH = VAULT / "ea368c7f-9810-487d-be4c-bbcc9339c83e_synthesis_2.wrp"
S2_PATH = Path(r"E:\My_RF_Project\RepresentYearAnalyst\data\demo_wt\DEMO (1)_S2.xlsx")
IEC_PATH = Path(r"E:\My_RF_Project\RepresentYearAnalyst\data\demo_wt\DEMO (1)_S2_IEC.xlsx")
GUID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"

requires_db = pytest.mark.skipif(
    shutil.which("sqlcmd") is None
    and not Path(context_db.DEFAULT_SQLCMD).is_file(),
    reason="sqlcmd / LocalDB is not available",
)


def test_inverse_transverse_mercator_matches_mup_coordinate():
    longitude, latitude = context_db.inverse_transverse_mercator(
        38556424.0,
        3163553.0,
        central_meridian=114.0,
        false_easting=38500000.0,
        semi_major=6378140.0,
        inverse_flattening=298.257,
    )
    assert round(longitude, 6) == 114.576783
    assert round(latitude, 6) == 28.586279


@requires_db
def test_build_context_from_localdb():
    build = context_db.build_context(GUID, 2)
    assert build.missing == []
    assert build.data["case_name"] == "DEMO"
    assert build.data["projection"] == "Xian 1980 / 3-degree Gauss-Kruger zone 38"
    assert build.data["met_mast_label"] == "M1"
    # 复核 P1-3：高度取气象配置 SelectedHeight（80 m），不是元素 Point_HZ（90 m）。
    assert build.data["met_mast_height"] == "80 m"
    # 本地 DEMO 库的 Climatologies.Name 是 testMESO，而人工金样「气象对象」是 M1；
    # 两者口径尚未取证（清苑金样是 CS207056_185_Auto）。此处只锁定当前来源，
    # 不把 override 当成生产路径的证明。
    assert build.data["met_mast_object"] == "testMESO"
    assert build.data["iec"]["iec_class"] == "IA"
    assert build.data["iec"]["iref"] == pytest.approx(0.16)
    assert build.data["iec"]["wohler"] == pytest.approx(10)
    assert build.data["iec"]["edition"] == "4.0"

    w1 = build.data["turbines"]["W1"]
    assert w1["model"] == "testWTT"
    assert w1["version"] == "版本 (1)"
    assert w1["turbulence_class"] == "未指定"
    assert w1["longitude"] == pytest.approx(114.576783)
    assert w1["latitude"] == pytest.approx(28.586279)
    assert build.data["turbines"]["M1"]["longitude"] == pytest.approx(114.62412)


@requires_db
@pytest.mark.skipif(
    not (WRP_PATH.exists() and S2_PATH.exists() and IEC_PATH.exists()),
    reason="full P1 fixtures are not available",
)
def test_db_context_reaches_full_gold(tmp_path: Path):
    build = context_db.build_context(
        GUID,
        2,
        overrides={
            # 仅覆盖人工命名差异；高度已由 SelectedHeight 得出（不再 override，
            # 否则又用补丁遮住生产路径）。
            "case_name": "DEMO (1)",
            # 「气象对象」口径待取证（本地库 testMESO vs 金样 M1）；此处按金样
            # 归一，生产来源仍由 test_build_context_from_localdb 锁定。
            "met_mast_object": "M1",
        },
    )
    context = p1.ExportContext.from_dict(build.data)
    outputs = p1.export_case(
        expander.open_wrp(WRP_PATH),
        context,
        tmp_path,
        "DEMO (1)_S2",
    )

    synthesis = p1.reconcile_workbooks(S2_PATH, outputs["synthesis"])
    iec = p1.reconcile_workbooks(IEC_PATH, outputs["iec"])
    # 2026-12-10: real MUP COM adds an empty styled trailing border column (col 47 / col 34),
    # increasing reconciled grid cells from 6868 to 7058 while keeping 0 mismatches.
    assert synthesis["totals"]["mismatched"] == 0
    assert synthesis["totals"]["missing"] == 0
    assert synthesis["totals"]["matched"] == synthesis["totals"]["cells"]
    assert iec["totals"] == {
        "cells": 1632,
        "matched": 1632,
        "boundary": 0,
        "mismatched": 0,
        "missing": 0,
    }


def _fake_run_sql(monkeypatch, ok=True, out="", err=""):
    """P1-8：执行与解码已上收 mup_sql.run_sql；本层只验证包装契约与库名解析。"""
    calls = []

    def fake(db, sql, timeout=120, var_width=None, read_only=False):
        calls.append({"db": db, "sql": sql, "timeout": timeout,
                      "read_only": read_only})
        return ok, out, err

    monkeypatch.setattr(mup_sql, "run_sql", fake)
    return calls


def test_query_parses_rows_from_run_sql(monkeypatch):
    """run_sql 已解码的文本按行/| 切分（解码本身的覆盖在 tests/test_mup_sql.py）。"""
    calls = _fake_run_sql(monkeypatch, out="版本 (1)\r\n")
    assert context_db._query("SELECT 1") == [["版本 (1)"]]
    # 只读探针标记：连接级瞬时失败可安全重试（2026-12-03 内网事故）。
    assert calls[0]["read_only"] is True


def test_query_wraps_run_sql_failure(monkeypatch):
    _fake_run_sql(monkeypatch, ok=False, err="对象名无效")
    with pytest.raises(context_db.ContextDBError) as excinfo:
        context_db._query("SELECT 1")
    assert "对象名无效" in str(excinfo.value)


def _fake_run_sql_many(monkeypatch, result=None, error=None):
    calls = []

    def fake(db, statements, timeout=120, var_width=None):
        calls.append({"db": db, "statements": list(statements), "timeout": timeout})
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(mup_sql, "run_sql_many", fake)
    return calls


def test_query_many_parses_each_statement_and_keeps_order(monkeypatch):
    """批量读与 _query 同一行切分契约：逐条返回，顺序与入参一致。"""
    calls = _fake_run_sql_many(
        monkeypatch, result=(True, ["5\r\n", "0\r\n7\r\n"], ""))
    rows = context_db._query_many(["SELECT A;", "SELECT B;"], database="X_verify")
    assert rows == [[["5"]], [["0"], ["7"]]]
    assert calls[0]["db"] == "X_verify"
    assert calls[0]["statements"] == [
        "SET NOCOUNT ON; SELECT A;", "SET NOCOUNT ON; SELECT B;"]
    assert calls[0]["timeout"] == 20


def test_query_many_empty_needs_no_sql(monkeypatch):
    calls = _fake_run_sql_many(monkeypatch, result=(True, [], ""))
    assert context_db._query_many([]) == []
    assert calls == []


def test_query_many_failure_wrapped(monkeypatch):
    """批量失败必须抛错让调用方回退逐条：返回空表会被探针当成「对象不存在」。"""
    _fake_run_sql_many(monkeypatch, result=(False, ["5", ""], "Msg 208"))
    with pytest.raises(context_db.ContextDBError) as excinfo:
        context_db._query_many(["SELECT 1;", "SELECT 2;"])
    assert "Msg 208" in str(excinfo.value)

    _fake_run_sql_many(monkeypatch, error=RuntimeError("backend 配置非法"))
    with pytest.raises(context_db.ContextDBError) as excinfo2:
        context_db._query_many(["SELECT 1;"])
    assert "SQL 配置/凭据" in str(excinfo2.value)


def test_query_uses_env_server_and_db_at_call_time(monkeypatch):
    """改 env 后 _query 在调用期解析库名（server 解析由 mup_sql 自身覆盖）。"""
    monkeypatch.setenv("MUP_LOCALDB_SERVER", r"10.0.0.99\INTRANET_MUP")
    monkeypatch.setenv("MUP_LOCALDB_NAME", "MUPDB")

    # 动态属性访问也反映新配置
    assert context_db.DEFAULT_DATABASE == r"10.0.0.99\INTRANET_MUP"
    assert context_db.DEFAULT_DB_NAME == "MUPDB"

    calls = _fake_run_sql(monkeypatch, out="1\r\n")

    # 1. 默认库名：应使用调用期从 MUP_LOCALDB_NAME 读取的 MUPDB
    assert context_db._query("SELECT 1") == [["1"]]
    assert calls[0]["db"] == "MUPDB"

    # 2. 显式指定库名：应优先使用传入库名
    context_db._query("SELECT 2", database="CustomOverrideDB")
    assert calls[1]["db"] == "CustomOverrideDB"

    # 3. argv/认证/密码环境归属已上收 mup_sql，由 tests/test_mup_sql.py 的同名用例覆盖。


def test_query_auth_config_error_wrapped_in_context_db_error(monkeypatch):
    """P1-1 & P1-2: 认证配置缺失或非法时不抛裸 RuntimeError，统一转为 ContextDBError。"""
    # 1. 有 user 但无密码文件
    monkeypatch.setenv("MUP_SQL_USER", "sa")
    monkeypatch.delenv("MUP_SQL_PASSWORD_FILE", raising=False)
    with pytest.raises(context_db.ContextDBError) as excinfo:
        context_db._query("SELECT 1")
    assert "SQL 配置/凭据" in str(excinfo.value)
    assert type(excinfo.value) is context_db.ContextDBError
    assert type(excinfo.value) is not RuntimeError

    # 2. 密码文件指向不存在的路径
    fake_pwd = r"C:\fake\no_such_pwd_file.txt"
    monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", fake_pwd)
    with pytest.raises(context_db.ContextDBError) as excinfo2:
        context_db._query("SELECT 1")
    assert fake_pwd in str(excinfo2.value)
    assert "SQL 配置/凭据" in str(excinfo2.value)
    assert type(excinfo2.value) is context_db.ContextDBError


def test_build_context_resolves_database_at_call_time(monkeypatch):
    """F-02: build_context 默认 database=None 并在调用期解析 MUP_LOCALDB_NAME。"""
    captured_dbs = []

    def fake_query(sql, database=None):
        captured_dbs.append(database)
        if "FROM dbo.WRAAnalysis" in sql:
            return [["site_1", "DEMO", "desc", "PROJCS[]", "wra_1"]]
        if "FROM dbo.WRAAnalysisElements" in sql and "Discriminator" in sql:
            return [["elem_1", "W1", "WindTurbine", "0", "0", "0"]]
        if "FROM dbo.WRAAnalysisElements" in sql and "TurbulenceIntensity" in sql:
            return [["W1", "ModelX", "v1", "0.1", ""]]
        return []

    monkeypatch.setattr(context_db, "_query", fake_query)
    monkeypatch.setattr(context_db, "_projection_parameters", lambda wkt: None)

    # 1. 默认环境下（未设置 MUP_LOCALDB_NAME）
    monkeypatch.delenv("MUP_LOCALDB_NAME", raising=False)
    res1 = context_db.build_context("DEMO", 1)
    assert captured_dbs[0] == "MUPLocalDb"
    assert res1.data["case_name"] == "DEMO"

    # 2. 动态修改 MUP_LOCALDB_NAME 后调用生效
    captured_dbs.clear()
    monkeypatch.setenv("MUP_LOCALDB_NAME", "DynamicMUPDB")
    res2 = context_db.build_context("DEMO", 1)
    assert captured_dbs[0] == "DynamicMUPDB"
    assert res2.data["case_name"] == "DEMO"

    # 3. 显式传入 database 参数覆盖
    captured_dbs.clear()
    res3 = context_db.build_context("DEMO", 1, database="ExplicitDB")
    assert captured_dbs[0] == "ExplicitDB"
    assert res3.data["case_name"] == "DEMO"


def test_constants_backward_compatibility(monkeypatch):
    """F-03: DEFAULT_DB_NAME / DEFAULT_DATABASE / DEFAULT_SQLCMD 保留可读且不抛 AttributeError。"""
    # 静态常量
    assert context_db.DEFAULT_SQLCMD == mup_sql.DEFAULT_SQLCMD

    # 默认值
    monkeypatch.delenv("MUP_LOCALDB_NAME", raising=False)
    monkeypatch.delenv("MUP_LOCALDB_SERVER", raising=False)
    assert context_db.DEFAULT_DB_NAME == "MUPLocalDb"
    assert context_db.DEFAULT_DATABASE == mup_sql.DEFAULT_SERVER

    # 动态变更
    monkeypatch.setenv("MUP_LOCALDB_NAME", "RemoteMUPDB")
    monkeypatch.setenv("MUP_LOCALDB_SERVER", r"10.0.0.88\MUP_INSTANCE")
    assert context_db.DEFAULT_DB_NAME == "RemoteMUPDB"
    assert context_db.DEFAULT_DATABASE == r"10.0.0.88\MUP_INSTANCE"

    # 不存在的属性抛出 AttributeError
    with pytest.raises(AttributeError):
        _ = context_db.NON_EXISTENT_ATTRIBUTE
