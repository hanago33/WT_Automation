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
    assert build.data["met_mast_height"] == "90 m"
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
        overrides={"case_name": "DEMO (1)", "met_mast_height": "80 m"},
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
    assert synthesis["totals"] == {
        "cells": 6868,
        "matched": 6868,
        "boundary": 0,
        "mismatched": 0,
        "missing": 0,
    }
    assert iec["totals"] == {
        "cells": 1632,
        "matched": 1632,
        "boundary": 0,
        "mismatched": 0,
        "missing": 0,
    }


class _FakeCompleted:
    def __init__(self, stdout: bytes, stderr: bytes = b"", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _no_sqlcmd(monkeypatch, completed: _FakeCompleted) -> None:
    monkeypatch.setattr(context_db, "_sqlcmd", lambda: "sqlcmd")
    monkeypatch.setattr(
        context_db.subprocess, "run", lambda *args, **kwargs: completed
    )


def test_query_decodes_utf8_console_output(monkeypatch):
    """有写者以 `-f 65001` 调过 sqlcmd 后共享控制台 CP 变为 65001，sqlcmd 输出
    UTF-8 字节；读通道必须与写者同一解码口径，否则「版本 (1)」被解成「鐗堟湰 (1)」
    （2026-11-06 实测：先跑 turbine 写者测试、再跑 context 测试必挂）。"""
    _no_sqlcmd(monkeypatch, _FakeCompleted("版本 (1)".encode("utf-8") + b"\r\n"))
    assert context_db._query("SELECT 1") == [["版本 (1)"]]


def test_query_decodes_gbk_console_output(monkeypatch):
    """控制台 CP 仍是 936 时 sqlcmd 输出 GBK 字节，同一读通道要能回退解码。"""
    _no_sqlcmd(monkeypatch, _FakeCompleted("版本 (1)".encode("gb18030") + b"\r\n"))
    assert context_db._query("SELECT 1") == [["版本 (1)"]]


def test_query_decodes_utf8_stderr(monkeypatch):
    _no_sqlcmd(
        monkeypatch,
        _FakeCompleted(b"", "对象名无效".encode("utf-8"), returncode=1),
    )
    with pytest.raises(context_db.ContextDBError) as excinfo:
        context_db._query("SELECT 1")
    assert "对象名无效" in str(excinfo.value)


def test_query_uses_env_server_and_db_at_call_time(monkeypatch, tmp_path):
    """改 env 后 _query 使用新 server/db（证明调用期解析，支持内网模式 B 与远端实例）。"""
    monkeypatch.setenv("MUP_LOCALDB_SERVER", r"10.0.0.99\INTRANET_MUP")
    monkeypatch.setenv("MUP_LOCALDB_NAME", "MUPDB")
    monkeypatch.setattr(context_db, "_sqlcmd", lambda: "sqlcmd")

    # 动态属性访问也反映新配置
    assert context_db.DEFAULT_DATABASE == r"10.0.0.99\INTRANET_MUP"
    assert context_db.DEFAULT_DB_NAME == "MUPDB"

    captured_commands = []
    captured_envs = []

    def fake_run(command, *args, **kwargs):
        captured_commands.append(command)
        captured_envs.append(kwargs.get("env"))
        return _FakeCompleted(b"1\r\n")

    monkeypatch.setattr(context_db.subprocess, "run", fake_run)

    # 1. 默认库名：应使用调用期从 MUP_LOCALDB_NAME 读取的 MUPDB，server 应使用 10.0.0.99\INTRANET_MUP
    res = context_db._query("SELECT 1")
    assert res == [["1"]]
    cmd = captured_commands[0]
    assert "-S" in cmd
    idx_s = cmd.index("-S")
    assert cmd[idx_s + 1] == r"10.0.0.99\INTRANET_MUP"
    assert "-d" in cmd
    idx_d = cmd.index("-d")
    assert cmd[idx_d + 1] == "MUPDB"

    # 2. 显式指定库名：应优先使用传入库名
    context_db._query("SELECT 2", database="CustomOverrideDB")
    cmd2 = captured_commands[1]
    idx_d2 = cmd2.index("-d")
    assert cmd2[idx_d2 + 1] == "CustomOverrideDB"

    # 3. 注入认证信息：argv 出现 -U，密码只在 env 中
    pwd_file = tmp_path / "sql_pwd.txt"
    pwd_file.write_text("secret_password_test\n", encoding="utf-8-sig")
    monkeypatch.setenv("MUP_SQL_USER", "sa")
    monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(pwd_file))

    context_db._query("SELECT 3")
    cmd3 = captured_commands[2]
    assert "-U" in cmd3
    idx_u = cmd3.index("-U")
    assert cmd3[idx_u + 1] == "sa"
    assert "secret_password_test" not in cmd3
    env3 = captured_envs[2]
    assert env3 is not None
    assert env3.get("SQLCMDPASSWORD") == "secret_password_test"


def test_query_auth_config_error_wrapped_in_context_db_error(monkeypatch):
    """P1-1 & P1-2: 认证配置缺失或非法时不抛裸 RuntimeError，统一转为 ContextDBError。"""
    monkeypatch.setattr(context_db, "_sqlcmd", lambda: "sqlcmd")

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
