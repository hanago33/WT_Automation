# encoding: utf-8
"""任务 E：内网残留硬编码收口 —— CFD PS 连接串认证、WT_Launcher source_db、verify_freq_offline。

核心红线（负向断言）：SQL 登录密码绝不进 Python 字符串、argv、脚本或日志，
只经 mup_sql.subprocess_env() 注入的 SQLCMDPASSWORD 子进程环境变量。
"""
from __future__ import annotations

import inspect
import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

import mup_cfd_import as cf
import mup_sql
import WT_Launcher
from tools.verify_freq_offline import _read_blobs_from_db

DUMMY_PW = "DUMMY_PW"


@pytest.fixture
def integrated_auth_env(monkeypatch):
    monkeypatch.delenv("MUP_SQL_USER", raising=False)
    monkeypatch.delenv("MUP_SQL_PASSWORD_FILE", raising=False)


@pytest.fixture
def sql_auth_env(monkeypatch, tmp_path):
    pwd_file = tmp_path / "sql_pass.txt"
    pwd_file.write_text(DUMMY_PW + "\n", encoding="utf-8")
    monkeypatch.setenv("MUP_SQL_USER", "intranet_user")
    monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(pwd_file))


def _capture_ps_run(captured: dict, stdout: bytes = b"", stderr: bytes = b""):
    """包一层 subprocess.run：截获 PS 脚本内容、argv 与 env kwargs（脚本在运行期读，落盘前即删）。"""

    def fake_run(cmd, **kwargs):
        ps1 = Path(cmd[cmd.index("-File") + 1]) if "-File" in cmd else None
        if ps1 is not None:
            captured["script"] = ps1.read_text(encoding="utf-8-sig")
        else:
            captured["script"] = cmd[-1]
        captured["cmd"] = list(cmd)
        captured["kwargs"] = dict(kwargs)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr=stderr)

    return fake_run


def _assert_password_only_in_sqlcmdpassword(captured: dict):
    """负向红线：密码不出现在脚本/argv/其他环境变量里，只出现在 SQLCMDPASSWORD。"""
    script = captured["script"]
    cmd = captured["cmd"]
    env = captured["kwargs"]["env"]
    assert DUMMY_PW not in script
    assert all(DUMMY_PW not in str(arg) for arg in cmd)
    assert env.get("SQLCMDPASSWORD") == DUMMY_PW
    hotspots = [k for k, v in env.items() if DUMMY_PW in str(v)]
    assert hotspots == ["SQLCMDPASSWORD"]


class TestCfdPsConnectionAuth:
    """三处 CFD PS 连接串：认证片段统一由 mup_sql 产出，密码只走子进程环境。"""

    def test_integrated_security_when_auth_unset(self, integrated_auth_env):
        scripts = [
            cf.PS_READBACK_SCRIPT,
            cf._ps_connect_lines("MUPLocalDb_verify"),
        ]
        for script in scripts:
            assert "Integrated Security=True" in script
            assert "$env:SQLCMDPASSWORD" in script
        env = mup_sql.subprocess_env()
        assert env.get("SQLCMDPASSWORD") in (None, os.environ.get("SQLCMDPASSWORD"))

    def test_scalar_reader_sql_auth_password_not_in_script_or_argv(
            self, sql_auth_env, tmp_path):
        captured: dict = {}
        with mock.patch("subprocess.run", side_effect=_capture_ps_run(captured)):
            cf._dotnet_scalar_to_file("MUPLocalDb_verify", "SELECT 1", tmp_path / "out.txt")
        assert "$env:SQLCMDPASSWORD" in captured["script"]
        assert "Integrated Security=True" in captured["script"]
        _assert_password_only_in_sqlcmdpassword(captured)

    def test_blob_downloader_sql_auth_password_not_in_script_or_argv(
            self, sql_auth_env, tmp_path):
        captured: dict = {}
        with mock.patch("subprocess.run", side_effect=_capture_ps_run(captured)):
            cf._download_blob("MUPLocalDb_verify", "abc", tmp_path / "out.bin")
        assert "$env:SQLCMDPASSWORD" in captured["script"]
        _assert_password_only_in_sqlcmdpassword(captured)

    def test_scalar_reader_integrated_auth_when_unset(self, integrated_auth_env, tmp_path):
        captured: dict = {}
        with mock.patch("subprocess.run", side_effect=_capture_ps_run(captured)):
            cf._dotnet_scalar_to_file("MUPLocalDb_verify", "SELECT 1", tmp_path / "out.txt")
        assert "Integrated Security=True" in captured["script"]
        assert captured["kwargs"]["env"].get("SQLCMDPASSWORD") in (None, os.environ.get("SQLCMDPASSWORD"))

    def test_readback_script_sql_auth_password_not_in_script(self, sql_auth_env):
        assert "$env:SQLCMDPASSWORD" in cf.PS_READBACK_SCRIPT
        assert DUMMY_PW not in cf.PS_READBACK_SCRIPT
        assert "Integrated Security=True" in cf.PS_READBACK_SCRIPT


class TestLauncherWeatherSourceDb:
    """WT_Launcher 数据层录入 source_db：MUP_SOURCE_DB 显式指定，缺省回落默认库。"""

    def test_default_falls_back_to_default_db_name(self, monkeypatch):
        monkeypatch.delenv("MUP_SOURCE_DB", raising=False)
        monkeypatch.delenv("MUP_LOCALDB_NAME", raising=False)
        assert WT_Launcher._weather_source_db() == mup_sql.DEFAULT_DB_NAME

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("MUP_SOURCE_DB", "MUPDB")
        assert WT_Launcher._weather_source_db() == "MUPDB"

    def test_blank_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("MUP_SOURCE_DB", "   ")
        monkeypatch.delenv("MUP_LOCALDB_NAME", raising=False)
        assert WT_Launcher._weather_source_db() == mup_sql.default_db_name()

    def test_call_site_uses_resolver(self):
        source = inspect.getsource(WT_Launcher.LauncherApp._simple_weather_data_layer)
        assert "source_db=_weather_source_db()" in source
        assert 'source_db="MUPLocalDb"' not in source


class TestVerifyFreqOfflineAuth:
    """tools/verify_freq_offline：连接串认证片段走环境变量，密码只走 SQLCMDPASSWORD。"""

    def test_integrated_security_when_auth_unset(self, integrated_auth_env):
        captured: dict = {}
        stdout = "AAAA\nBBBB\n"

        def fake_run(cmd, **kwargs):
            captured["script"] = cmd[-1]
            captured["cmd"] = list(cmd)
            captured["kwargs"] = dict(kwargs)
            return subprocess.CompletedProcess(args=cmd, returncode=0,
                                               stdout=stdout, stderr="")

        with mock.patch("shutil.which", return_value="powershell.exe"), \
             mock.patch("subprocess.run", side_effect=fake_run):
            _read_blobs_from_db("(localdb)\\Meteodyn", "MUPLocalDb", "C1831", 125.0)
        assert "Integrated Security=True" in captured["script"]
        assert "Server=(localdb)\\Meteodyn;Database=MUPLocalDb;" in captured["script"]
        assert captured["kwargs"]["env"].get("SQLCMDPASSWORD") in (None, os.environ.get("SQLCMDPASSWORD"))

    def test_sql_auth_password_not_in_script_or_argv(self, sql_auth_env):
        captured: dict = {}
        stdout = "AAAA\nBBBB\n"

        def fake_run(cmd, **kwargs):
            captured["script"] = cmd[-1]
            captured["cmd"] = list(cmd)
            captured["kwargs"] = dict(kwargs)
            return subprocess.CompletedProcess(args=cmd, returncode=0,
                                               stdout=stdout, stderr="")

        with mock.patch("shutil.which", return_value="powershell.exe"), \
             mock.patch("subprocess.run", side_effect=fake_run):
            _read_blobs_from_db("(localdb)\\Meteodyn", "MUPLocalDb", "C1831", 125.0)
        assert "$env:SQLCMDPASSWORD" in captured["script"]
        assert DUMMY_PW not in captured["script"]
        assert all(DUMMY_PW not in str(arg) for arg in captured["cmd"])
        hotspots = [k for k, v in captured["kwargs"]["env"].items() if DUMMY_PW in str(v)]
        assert hotspots == ["SQLCMDPASSWORD"]
