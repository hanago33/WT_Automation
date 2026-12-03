# encoding: utf-8
"""mup_sql 模块单元测试（不连真实库、纯离线、内存与临时文件测试）。"""

from __future__ import annotations

import os
import subprocess as _subprocess
from pathlib import Path
from unittest import mock

import pytest

import mup_sql


class TestProdDbConfig:
    """生产库名单配置与门禁（对应清单 A 部分）。"""

    def test_default_prod_dbs_when_unset(self, monkeypatch):
        """1. MUP_PROD_DBS 未设置 → 默认 MUPLocalDb + MUPDB（内网主库）。"""
        monkeypatch.delenv("MUP_PROD_DBS", raising=False)
        assert mup_sql.prod_db_names() == {"MUPLocalDb", "MUPDB"}
        assert mup_sql.is_prod_db("MUPLocalDb")
        assert mup_sql.is_prod_db("muplocaldb")
        assert mup_sql.is_prod_db("  MUPLocalDb  ")
        assert mup_sql.is_prod_db("MUPDB")
        assert mup_sql.is_prod_db(" mupdb ")
        assert not mup_sql.is_prod_db("MUPLocalDb_verify")
        assert not mup_sql.is_prod_db("MUPDB_intranet_verify")
        assert not mup_sql.is_prod_db("OtherDb")
        assert not mup_sql.is_prod_db("")
        assert not mup_sql.is_prod_db(None)

    def test_semicolon_list_with_spaces_and_empty_items(self, monkeypatch):
        """2. 分号列表 "MUPLocalDb;MUPDB"；空白/空项；大小写归一。"""
        monkeypatch.setenv("MUP_PROD_DBS", "  ; MUPDB ; ; muplocaldb ;  ")
        names = mup_sql.prod_db_names()
        assert names == {"MUPLocalDb", "MUPDB", "muplocaldb"}
        # 大小写归一化判定
        assert mup_sql.is_prod_db("mupdb")
        assert mup_sql.is_prod_db("MUPDB")
        assert mup_sql.is_prod_db(" MupDb ")
        assert mup_sql.is_prod_db("MUPLocalDb")
        assert mup_sql.is_prod_db("MUPLOCALDB")
        assert not mup_sql.is_prod_db("MUPDB_verify")
        assert not mup_sql.is_prod_db("MUPDB_test")

    def test_prod_dbs_union_with_default(self, monkeypatch):
        """F-06: prod_db_names() 返回 set(DEFAULT_PROD_DBS) | env_names 并集。
        - MUP_PROD_DBS=MUPDB 时 MUPLocalDb 仍然算生产库；
        - 环境变量为空/未设置时只有默认值；
        - 补测试：并集、大小写、空白、重复。
        """
        # 1. 环境变量仅设 MUPDB，默认库 MUPLocalDb 依然在并集中
        monkeypatch.setenv("MUP_PROD_DBS", "MUPDB")
        assert mup_sql.prod_db_names() == {"MUPLocalDb", "MUPDB"}
        assert mup_sql.is_prod_db("MUPDB")
        assert mup_sql.is_prod_db("mupdb")
        assert mup_sql.is_prod_db("MUPLocalDb")
        assert mup_sql.is_prod_db("muplocaldb")
        assert mup_sql.is_prod_db("MUPLOCALDB")

        # 2. 空白、连续分号、重复项与大小写变体
        monkeypatch.setenv("MUP_PROD_DBS", " MUPDB ; ; muplocaldb ; MUPDB ;   ")
        assert mup_sql.prod_db_names() == {"MUPLocalDb", "MUPDB", "muplocaldb"}
        assert mup_sql.is_prod_db("MUPDB")
        assert mup_sql.is_prod_db("muplocaldb")
        assert mup_sql.is_prod_db("Muplocaldb")

        # 3. 环境变量为空或未设置时只有默认值
        monkeypatch.setenv("MUP_PROD_DBS", "")
        assert mup_sql.prod_db_names() == {"MUPLocalDb", "MUPDB"}
        monkeypatch.delenv("MUP_PROD_DBS", raising=False)
        assert mup_sql.prod_db_names() == {"MUPLocalDb", "MUPDB"}

    def test_whitespace_only_falls_back_to_default(self, monkeypatch):
        """MUP_PROD_DBS 为全空白或连续分号时回退默认。"""
        monkeypatch.setenv("MUP_PROD_DBS", "   ; ; ")
        assert mup_sql.prod_db_names() == {"MUPLocalDb", "MUPDB"}

    def test_call_time_resolution_after_import(self, monkeypatch):
        """3. 导入后再改环境变量也生效（证明调用期解析，不被导入期固化）。"""
        # 初始未设置该库
        monkeypatch.delenv("MUP_PROD_DBS", raising=False)
        assert not mup_sql.is_prod_db("DynamicProdDb")

        # 运行时改环境变量
        monkeypatch.setenv("MUP_PROD_DBS", "DynamicProdDb;MUPLocalDb")
        assert mup_sql.is_prod_db("dynamicproddb")
        assert mup_sql.is_prod_db("DynamicProdDb")

        # server 解析同为调用期
        monkeypatch.delenv("MUP_LOCALDB_SERVER", raising=False)
        assert mup_sql.sql_server() == mup_sql.DEFAULT_SERVER
        monkeypatch.setenv("MUP_LOCALDB_SERVER", r"192.168.1.50\MUP_INSTANCE")
        assert mup_sql.sql_server() == r"192.168.1.50\MUP_INSTANCE"

        # default_db_name 调用期解析
        monkeypatch.delenv("MUP_LOCALDB_NAME", raising=False)
        assert mup_sql.default_db_name() == "MUPLocalDb"
        monkeypatch.setenv("MUP_LOCALDB_NAME", "RemoteMUPDB")
        assert mup_sql.default_db_name() == "RemoteMUPDB"


class TestSqlcmdDiscovery:
    """sqlcmd 路径解析与配错 fail-closed（对应清单 C 部分）。"""

    def test_configured_path_must_exist(self, monkeypatch):
        """4. MUP_SQLCMD 指向不存在路径 → 报错且消息含该路径。"""
        fake_path = r"C:\path\to\nonexistent_sqlcmd.exe"
        monkeypatch.setenv("MUP_SQLCMD", fake_path)
        with pytest.raises(RuntimeError) as excinfo:
            mup_sql.sqlcmd_path()
        assert fake_path in str(excinfo.value)
        assert "not exist" in str(excinfo.value).lower() or "不存在" in str(excinfo.value)

    def test_configured_path_directory_fails_closed(self, monkeypatch, tmp_path):
        """MUP_SQLCMD 指向目录而非文件时报错。"""
        monkeypatch.setenv("MUP_SQLCMD", str(tmp_path))
        with pytest.raises(RuntimeError) as excinfo:
            mup_sql.sqlcmd_path()
        assert str(tmp_path) in str(excinfo.value)

    def test_configured_path_valid_file(self, monkeypatch, tmp_path):
        """MUP_SQLCMD 指向真实存在的文件时直接返回该路径。"""
        fake_bin = tmp_path / "sqlcmd.exe"
        fake_bin.write_text("fake binary")
        monkeypatch.setenv("MUP_SQLCMD", str(fake_bin))
        assert mup_sql.sqlcmd_path() == str(fake_bin)

    def test_configured_path_with_quotes_and_spaces(self, monkeypatch, tmp_path):
        """F-05: MUP_SQLCMD 双引号、单引号、前后空白、有效文件解析。"""
        fake_bin = tmp_path / "sqlcmd.exe"
        fake_bin.write_text("fake binary")

        # 双引号包裹
        monkeypatch.setenv("MUP_SQLCMD", f'"{fake_bin}"')
        assert mup_sql.sqlcmd_path() == str(fake_bin)

        # 单引号包裹
        monkeypatch.setenv("MUP_SQLCMD", f"'{fake_bin}'")
        assert mup_sql.sqlcmd_path() == str(fake_bin)

        # 前后空白 + 双引号
        monkeypatch.setenv("MUP_SQLCMD", f'   "{fake_bin}"   ')
        assert mup_sql.sqlcmd_path() == str(fake_bin)

        # 前后空白 + 单引号
        monkeypatch.setenv("MUP_SQLCMD", f"   '{fake_bin}'   ")
        assert mup_sql.sqlcmd_path() == str(fake_bin)

    def test_configured_path_quoted_nonexistent_fails_closed(self, monkeypatch):
        """F-05: 引号包裹但文件不存在时 fail-closed，错误信息保留原始值与清洗路径。"""
        nonexistent = r"C:\Program Files\Microsoft SQL Server\Client SDK\ODBC\110\Tools\Binn\NO_SUCH_SQLCMD.EXE"
        quoted = f'"{nonexistent}"'
        monkeypatch.setenv("MUP_SQLCMD", quoted)
        with pytest.raises(RuntimeError) as excinfo:
            mup_sql.sqlcmd_path()
        err_msg = str(excinfo.value)
        assert quoted in err_msg or nonexistent in err_msg
        assert "not exist" in err_msg.lower() or "不存在" in err_msg

    def test_fallback_when_unset(self, monkeypatch):
        """4. 未设置时 → 走 which / 默认路径。"""
        monkeypatch.delenv("MUP_SQLCMD", raising=False)
        # 1. which 命中
        monkeypatch.setattr(mup_sql.shutil, "which", lambda cmd: r"C:\MockBin\sqlcmd.exe")
        assert mup_sql.sqlcmd_path() == r"C:\MockBin\sqlcmd.exe"

        # 2. which 未命中，默认路径存在
        monkeypatch.setattr(mup_sql.shutil, "which", lambda cmd: None)
        with mock.patch("mup_sql.Path.is_file", return_value=True):
            assert mup_sql.sqlcmd_path() == mup_sql.DEFAULT_SQLCMD

        # 3. which 未命中，默认路径亦不存在 → 报错
        with mock.patch("mup_sql.Path.is_file", return_value=False):
            with pytest.raises(RuntimeError) as excinfo:
                mup_sql.sqlcmd_path()
            assert "sqlcmd not found" in str(excinfo.value)


class TestAuthAndCredentialChannel:
    """SQL 认证参数与凭据通道（对应清单 B 部分）。"""

    def test_integrated_auth_when_unset(self, monkeypatch):
        """未设置认证变量时：集成认证模式，argv 无 -U，subprocess_env 不注入 SQLCMDPASSWORD。"""
        monkeypatch.delenv("MUP_SQL_USER", raising=False)
        monkeypatch.delenv("MUP_SQL_PASSWORD_FILE", raising=False)
        assert mup_sql.auth_args() == []
        env = mup_sql.subprocess_env()
        assert "SQLCMDPASSWORD" not in env or env.get("SQLCMDPASSWORD") == os.environ.get("SQLCMDPASSWORD")

    def test_auth_env_overrides_is_empty_when_unset(self, monkeypatch):
        """最小环境子进程（PCM .NET 宿主）未配置认证时不应拿到任何认证增量。"""
        monkeypatch.delenv("MUP_SQL_USER", raising=False)
        monkeypatch.delenv("MUP_SQL_PASSWORD_FILE", raising=False)
        assert mup_sql.auth_env_overrides() == {}

    def test_auth_env_overrides_injects_password_only_via_env(self, monkeypatch, tmp_path):
        secret_pwd = "{{SECRET_2snj3u4h}}"
        pwd_file = tmp_path / "sql_pass.txt"
        pwd_file.write_text(secret_pwd + "\n", encoding="utf-8-sig")
        monkeypatch.setenv("MUP_SQL_USER", "sa")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(pwd_file))
        overrides = mup_sql.auth_env_overrides()
        assert overrides == {"MUP_SQL_USER": "sa", "SQLCMDPASSWORD": secret_pwd}

    def test_sql_auth_user_and_password_file(self, monkeypatch, tmp_path):
        """5. MUP_SQL_USER + 密码文件 → argv 只有 -U <user>，密码只在 env["SQLCMDPASSWORD"]。"""
        secret_pwd = "P@ssw0rd!_Test_456"
        pwd_file = tmp_path / "sql_pass.txt"
        pwd_file.write_text(f"{secret_pwd}\nsecond line is ignored\n", encoding="utf-8-sig")

        monkeypatch.setenv("MUP_SQL_USER", "sa")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(pwd_file))

        argv = mup_sql.auth_args()
        assert argv == ["-U", "sa"]
        assert secret_pwd not in argv

        env = mup_sql.subprocess_env()
        assert env["SQLCMDPASSWORD"] == secret_pwd

    def test_password_file_preserves_spaces_and_handles_bom(self, monkeypatch, tmp_path):
        """utf-8-sig 容忍 BOM；只去行尾换行，首尾空格保留。"""
        raw_pwd = "  padded password with spaces  "
        pwd_file = tmp_path / "bom_pass.txt"
        # 写入带有 UTF-8 BOM 和 \r\n 的密码
        pwd_file.write_bytes(b"\xef\xbb\xbf" + raw_pwd.encode("utf-8") + b"\r\n")

        monkeypatch.setenv("MUP_SQL_USER", "sa")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(pwd_file))

        env = mup_sql.subprocess_env()
        assert env["SQLCMDPASSWORD"] == raw_pwd

    def test_fail_closed_only_user_set(self, monkeypatch):
        """6. 只设 user → fail-closed，且错误信息不回显用户名。"""
        monkeypatch.setenv("MUP_SQL_USER", "sensitive_username")
        monkeypatch.delenv("MUP_SQL_PASSWORD_FILE", raising=False)

        with pytest.raises(RuntimeError) as exc1:
            mup_sql.auth_args()
        assert "MUP_SQL_PASSWORD_FILE" in str(exc1.value)
        assert "sensitive_username" not in str(exc1.value)

        with pytest.raises(RuntimeError) as exc2:
            mup_sql.subprocess_env()
        assert "MUP_SQL_PASSWORD_FILE" in str(exc2.value)
        assert "sensitive_username" not in str(exc2.value)

    def test_fail_closed_only_password_file_set(self, monkeypatch, tmp_path):
        """6. 只设密码文件 → fail-closed。"""
        pwd_file = tmp_path / "pass.txt"
        pwd_file.write_text("password123\n")
        monkeypatch.delenv("MUP_SQL_USER", raising=False)
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(pwd_file))

        with pytest.raises(RuntimeError) as exc1:
            mup_sql.auth_args()
        assert "MUP_SQL_USER" in str(exc1.value)

        with pytest.raises(RuntimeError) as exc2:
            mup_sql.subprocess_env()
        assert "MUP_SQL_USER" in str(exc2.value)

    def test_fail_closed_missing_password_file(self, monkeypatch):
        """6. 密码文件不存在 → fail-closed，错误信息含路径与原因。"""
        missing_path = r"C:\fake\no_such_password_file_abc.txt"
        monkeypatch.setenv("MUP_SQL_USER", "sa")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", missing_path)

        with pytest.raises(RuntimeError) as exc1:
            mup_sql.auth_args()
        assert missing_path in str(exc1.value)

        with pytest.raises(RuntimeError) as exc2:
            mup_sql.subprocess_env()
        assert missing_path in str(exc2.value)

    def test_fail_closed_empty_password_file(self, monkeypatch, tmp_path):
        """6. 密码文件为空文件或首行为换行 → fail-closed。"""
        empty_file = tmp_path / "empty.txt"
        empty_file.write_text("")
        monkeypatch.setenv("MUP_SQL_USER", "sa")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(empty_file))

        with pytest.raises(RuntimeError) as exc1:
            mup_sql.auth_args()
        assert "empty" in str(exc1.value).lower()
        assert str(empty_file) in str(exc1.value)

        with pytest.raises(RuntimeError) as exc2:
            mup_sql.subprocess_env()
        assert "empty" in str(exc2.value).lower()
        assert str(empty_file) in str(exc2.value)

        # 首行为空换行
        newline_file = tmp_path / "newline.txt"
        newline_file.write_text("\r\nsecond line\n")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(newline_file))
        with pytest.raises(RuntimeError) as exc3:
            mup_sql.auth_args()
        assert "empty" in str(exc3.value).lower()

    def test_no_password_in_errors_or_repr(self, monkeypatch, tmp_path):
        """7. 错误消息与 repr 中绝对不含真实密码。"""
        secret_password = "ULTRA_CONFIDENTIAL_SECRET_12345"
        pwd_file = tmp_path / "secret.txt"
        pwd_file.write_text(f"{secret_password}\n")

        monkeypatch.setenv("MUP_SQL_USER", "sa")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(pwd_file))

        # 认证参数断言
        args = mup_sql.auth_args()
        assert secret_password not in repr(args)
        assert secret_password not in str(args)

        # 模拟读异常时不漏密码
        with mock.patch("mup_sql.Path.read_text", side_effect=OSError("disk read error")):
            with pytest.raises(RuntimeError) as exc:
                mup_sql.auth_args()
            assert secret_password not in str(exc.value)
            assert secret_password not in repr(exc.value)

    def test_fail_closed_password_file_is_directory(self, monkeypatch, tmp_path):
        """P2-4: MUP_SQL_PASSWORD_FILE 指向目录而非文件时 fail-closed。"""
        monkeypatch.setenv("MUP_SQL_USER", "sa")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(tmp_path))

        with pytest.raises(RuntimeError) as exc1:
            mup_sql.auth_args()
        assert "is not a file" in str(exc1.value)
        assert str(tmp_path) in str(exc1.value)

        with pytest.raises(RuntimeError) as exc2:
            mup_sql.subprocess_env()
        assert "is not a file" in str(exc2.value)

    def test_fail_closed_non_utf8_password_file(self, monkeypatch, tmp_path):
        """P2-3: 非 UTF-8 编码密码文件（GB18030/ANSI）捕获并报错为明确的 not valid UTF-8。"""
        non_utf8_file = tmp_path / "gbk_pass.txt"
        # GB18030 写入含非 ASCII 字符的字节序列（在 UTF-8 下是非法字节）
        non_utf8_bytes = "密码123\r\n".encode("gb18030")
        non_utf8_file.write_bytes(non_utf8_bytes)

        monkeypatch.setenv("MUP_SQL_USER", "sa")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(non_utf8_file))

        with pytest.raises(RuntimeError) as exc1:
            mup_sql.auth_args()
        assert "not valid UTF-8" in str(exc1.value)
        assert str(non_utf8_file) in str(exc1.value)

        with pytest.raises(RuntimeError) as exc2:
            mup_sql.subprocess_env()
        assert "not valid UTF-8" in str(exc2.value)


class _FakeProc:
    returncode = 0
    stdout = b""
    stderr = b""


class TestSqlBackendSelection:
    """MUP_SQL_BACKEND 选择语义：未设置/sqlcmd/dotnet/非法值。"""

    def test_unset_and_whitespace_default_to_sqlcmd(self, monkeypatch):
        monkeypatch.delenv("MUP_SQL_BACKEND", raising=False)
        assert mup_sql.sql_backend() == "sqlcmd"
        monkeypatch.setenv("MUP_SQL_BACKEND", "   ")
        assert mup_sql.sql_backend() == "sqlcmd"

    def test_explicit_sqlcmd_and_dotnet(self, monkeypatch):
        monkeypatch.setenv("MUP_SQL_BACKEND", "sqlcmd")
        assert mup_sql.sql_backend() == "sqlcmd"
        monkeypatch.setenv("MUP_SQL_BACKEND", "dotnet")
        assert mup_sql.sql_backend() == "dotnet"

    def test_case_and_surrounding_whitespace_normalized(self, monkeypatch):
        monkeypatch.setenv("MUP_SQL_BACKEND", " DotNet ")
        assert mup_sql.sql_backend() == "dotnet"
        monkeypatch.setenv("MUP_SQL_BACKEND", " SQLCMD ")
        assert mup_sql.sql_backend() == "sqlcmd"

    def test_invalid_value_fails_closed_without_fallback(self, monkeypatch):
        monkeypatch.setenv("MUP_SQL_BACKEND", "odbc")
        with pytest.raises(RuntimeError) as excinfo:
            mup_sql.sql_backend()
        assert "odbc" in str(excinfo.value)
        assert "dotnet" in str(excinfo.value)


class TestRunSqlBackends:
    """run_sql 两个后端的 argv/stdin/env 构造（fake subprocess，不连库）。"""

    @staticmethod
    def _fake_run(seen):
        def fake_run(command, **kwargs):
            seen["command"] = list(command)
            seen["kwargs"] = kwargs
            return _FakeProc()
        return fake_run

    def test_sqlcmd_backend_argv_shape(self, monkeypatch):
        """未设置 backend ⇒ 与旧 weather/turbine argv 逐参数一致。"""
        monkeypatch.delenv("MUP_SQL_BACKEND", raising=False)
        monkeypatch.delenv("MUP_SQL_USER", raising=False)
        monkeypatch.delenv("MUP_SQL_PASSWORD_FILE", raising=False)
        seen = {}
        with mock.patch.object(mup_sql, "sqlcmd_path", return_value="sqlcmd.exe"), \
                mock.patch.object(_subprocess, "run",
                                  side_effect=self._fake_run(seen)):
            ok, out, err = mup_sql.run_sql("MUPLocalDb_verify", "SELECT 1")
        assert ok and out == "" and err == ""
        cmd = seen["command"]
        for flag in ("-S", "-d", "-b", "-r1", "-h", "-1", "-W", "-s", "-f"):
            assert flag in cmd
        idx = cmd.index("-s")
        assert cmd[idx + 1] == "|"
        assert "-y" not in cmd
        assert seen["kwargs"]["input"] == b"SET LOCK_TIMEOUT 30000;\nSELECT 1"
        assert seen["kwargs"]["env"].get("SQLCMDPASSWORD") in (None, os.environ.get("SQLCMDPASSWORD"))

    def test_sqlcmd_backend_var_width_swaps_w_for_y(self, monkeypatch):
        """-W 与 -y 互斥：var_width 通道只给 -y <width>。"""
        monkeypatch.delenv("MUP_SQL_BACKEND", raising=False)
        seen = {}
        with mock.patch.object(mup_sql, "sqlcmd_path", return_value="sqlcmd.exe"), \
                mock.patch.object(_subprocess, "run",
                                  side_effect=self._fake_run(seen)):
            mup_sql.run_sql("MUPLocalDb_verify", "SELECT 1", var_width=912)
        cmd = seen["command"]
        assert "-W" not in cmd
        idx = cmd.index("-y")
        assert cmd[idx + 1] == "912"

    def test_dotnet_backend_argv_stdin_env(self, monkeypatch, tmp_path):
        """dotnet 后端：argv 只有 -Server/-Database/-TimeoutSeconds 与脚本路径；
        密码不进 argv、只经子进程 env["SQLCMDPASSWORD"]；SQL 走 stdin（UTF-8）。"""
        pwd = "DotnetBackendPwd!7"
        pwd_file = tmp_path / "pw.txt"
        pwd_file.write_text(pwd + "\n", encoding="utf-8")
        monkeypatch.setenv("MUP_SQL_BACKEND", "dotnet")
        monkeypatch.setenv("MUP_SQL_USER", "sa")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(pwd_file))
        monkeypatch.setenv("MUP_LOCALDB_SERVER", "10.0.0.9\\MUP")
        seen = {}
        with mock.patch.object(_subprocess, "run",
                               side_effect=self._fake_run(seen)):
            ok, _out, _err = mup_sql.run_sql("MUPDB", "SELECT 1", timeout=45)
        assert ok
        cmd = seen["command"]
        assert Path(cmd[0]).name.lower().startswith("powershell")
        for flag in ("-NoProfile", "-ExecutionPolicy", "-File"):
            assert flag in cmd
        idx = cmd.index("-Server")
        assert cmd[idx + 1] == "10.0.0.9\\MUP"
        idx = cmd.index("-Database")
        assert cmd[idx + 1] == "MUPDB"
        idx = cmd.index("-TimeoutSeconds")
        assert cmd[idx + 1] == "45"
        script = cmd[cmd.index("-File") + 1]
        assert script.endswith("sqlclient_exec.ps1")
        assert pwd not in cmd
        assert seen["kwargs"]["env"]["SQLCMDPASSWORD"] == pwd
        assert seen["kwargs"]["input"] == b"SET LOCK_TIMEOUT 30000;\nSELECT 1"
        assert seen["kwargs"]["timeout"] == 45

    @pytest.mark.parametrize("backend", ["sqlcmd", "dotnet"])
    def test_lock_timeout_prefix_reaches_both_backends(self, monkeypatch, backend):
        """被锁住时 30 秒失败，而不是挂到子进程超时：两个后端都收到会话级前缀。"""
        monkeypatch.setenv("MUP_SQL_BACKEND", backend)
        seen = {}
        with mock.patch.object(mup_sql, "sqlcmd_path", return_value="sqlcmd.exe"), \
                mock.patch.object(_subprocess, "run",
                                  side_effect=self._fake_run(seen)):
            ok, _out, _err = mup_sql.run_sql("MUPLocalDb_verify", "SELECT 2", timeout=600)
        assert ok
        payload = seen["kwargs"]["input"].decode("utf-8")
        assert payload.startswith("SET LOCK_TIMEOUT 30000;\n")
        assert payload.endswith("SELECT 2")
        assert seen["kwargs"]["timeout"] == 600, "子进程超时保持调用方给的值"

    def test_dotnet_backend_ignores_var_width(self, monkeypatch):
        """dotnet 后端无显示宽裁剪：var_width 不产生任何 -y/-W 参数。"""
        monkeypatch.setenv("MUP_SQL_BACKEND", "dotnet")
        seen = {}
        with mock.patch.object(_subprocess, "run",
                               side_effect=self._fake_run(seen)):
            mup_sql.run_sql("MUPLocalDb_verify", "SELECT 1", var_width=912)
        cmd = seen["command"]
        assert "-y" not in cmd and "-W" not in cmd

    def test_invalid_backend_fails_before_subprocess(self, monkeypatch):
        monkeypatch.setenv("MUP_SQL_BACKEND", "odbc")
        with mock.patch.object(_subprocess, "run") as run_mock:
            with pytest.raises(RuntimeError):
                mup_sql.run_sql("MUPLocalDb_verify", "SELECT 1")
            run_mock.assert_not_called()

    def test_sqlcmd_missing_reports_dotnet_hint(self, monkeypatch):
        """选 sqlcmd 但找不到：报错并提示 MUP_SQL_BACKEND=dotnet，不自动切换。"""
        monkeypatch.delenv("MUP_SQL_BACKEND", raising=False)
        monkeypatch.setenv("MUP_SQLCMD", r"C:\no_such_dir\no_sqlcmd.exe")
        with pytest.raises(RuntimeError) as excinfo:
            mup_sql.run_sql("MUPLocalDb_verify", "SELECT 1")
        assert "MUP_SQLCMD" in str(excinfo.value)
        assert "MUP_SQL_BACKEND=dotnet" in str(excinfo.value)

    def test_sqlcmd_undiscovered_reports_dotnet_hint(self, monkeypatch):
        """MUP_SQLCMD 未设置且自动发现失败：同样报错并提示 dotnet 后端。"""
        monkeypatch.delenv("MUP_SQL_BACKEND", raising=False)
        monkeypatch.delenv("MUP_SQLCMD", raising=False)
        with mock.patch.object(mup_sql.shutil, "which", return_value=None), \
                mock.patch.object(mup_sql.Path, "is_file", return_value=False):
            with pytest.raises(RuntimeError) as excinfo:
                mup_sql.run_sql("MUPLocalDb_verify", "SELECT 1")
        assert "sqlcmd not found" in str(excinfo.value)
        assert "MUP_SQL_BACKEND=dotnet" in str(excinfo.value)

    def test_dotnet_backend_script_missing_fails_closed(self, monkeypatch):
        monkeypatch.setenv("MUP_SQL_BACKEND", "dotnet")
        with mock.patch.object(mup_sql, "sqlclient_exec_script",
                               side_effect=RuntimeError("dotnet backend script not found: x")):
            with pytest.raises(RuntimeError) as excinfo:
                mup_sql.run_sql("MUPLocalDb_verify", "SELECT 1")
        assert "script not found" in str(excinfo.value)


class TestRunSqlOutputContract:
    """run_sql 输出契约：原始透传（CRLF 保留、仅去首尾空白），行内解析归调用方。"""

    def test_dotnet_backend_script_renders_bit_like_sqlcmd(self):
        """bit 必须渲染成 sqlcmd 的 0/1，而不是 .NET Boolean.ToString() 的 True/False。

        2026-11-23 粗糙度全链失败的真因：dotnet 后端把 UseRasterization=0 读成
        "False"，写后校验按 "0" 比较 → 正确写入被误判 → 整步回滚。
        真实渲染由副本库链路验证（单测不连库）；这里锁住脚本里的转换分支。
        """
        script = Path(mup_sql.sqlclient_exec_script()).read_text(encoding="utf-8-sig")
        assert "$value -is [bool]" in script
        assert "{ '1' } else { '0' }" in script

    def test_stdout_passthrough_keeps_crlf_and_empty_fields(self, monkeypatch):
        proc = _FakeProc()
        proc.stdout = "a||b\r\n|x|\r\n".encode("utf-8")
        monkeypatch.delenv("MUP_SQL_BACKEND", raising=False)
        with mock.patch.object(mup_sql, "sqlcmd_path", return_value="sqlcmd.exe"), \
                mock.patch.object(_subprocess, "run", return_value=proc):
            ok, out, _err = mup_sql.run_sql("MUPLocalDb_verify", "SELECT 1")
        assert ok
        assert out == "a||b\r\n|x|"

    def test_failure_surfaces_stderr_without_password(self, monkeypatch, tmp_path):
        pwd = "ErrSurfacePwd!9"
        pwd_file = tmp_path / "pw.txt"
        pwd_file.write_text(pwd + "\n", encoding="utf-8")
        monkeypatch.setenv("MUP_SQL_USER", "sa")
        monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(pwd_file))
        proc = _FakeProc()
        proc.returncode = 1
        proc.stderr = "Msg 208 对象名无效".encode("utf-8")
        monkeypatch.delenv("MUP_SQL_BACKEND", raising=False)
        with mock.patch.object(mup_sql, "sqlcmd_path", return_value="sqlcmd.exe"), \
                mock.patch.object(_subprocess, "run", return_value=proc):
            ok, out, err = mup_sql.run_sql("MUPLocalDb_verify", "SELECT 1")
        assert not ok and out == ""
        assert "对象名无效" in err
        assert pwd not in err


def test_decode_console_handles_utf8_gbk_and_invalid_bytes():
    """控制台解码唯一 owner：UTF-8 优先、GB18030 回退，两者都非法时替换兜底不抛。"""
    text = "版本 (1)"
    assert mup_sql.decode_console(text.encode("utf-8")) == text
    assert mup_sql.decode_console(text.encode("gb18030")) == text
    assert "�" in mup_sql.decode_console(b"\xff\xff\xff")


def test_timeout_message_keeps_the_machine_marker_and_names_the_statement(monkeypatch):
    """超时文案的生产者契约（2026-11-26 内网第 10 步）。

    两件事必须同时成立：
      ① 首词是 `timed out:`——`WT_Launcher._simple_run_db_query` 按这个子串把失败
         归进 `timeout:` 原因词表；换文案不改这里，用户会看到误标的 exit_code。
      ② 文案里带「后端/库/语句头」——旧的 `Command [...] timed out after 120 seconds`
         看不出是读还是写、是哪条 SQL，内网只能靠猜。
    """
    import subprocess as _subprocess

    monkeypatch.delenv("MUP_SQL_BACKEND", raising=False)
    monkeypatch.delenv("MUP_SQL_USER", raising=False)

    def fake_timeout(command, **kwargs):
        raise _subprocess.TimeoutExpired(cmd=command, timeout=120)

    with mock.patch.object(mup_sql, "sqlcmd_path", return_value="sqlcmd.exe"), \
            mock.patch.object(_subprocess, "run", fake_timeout):
        ok, out, err = mup_sql.run_sql(
            "MUPDB", "SELECT\n  Id FROM dbo.CFD;", timeout=120)

    assert not ok and out == ""
    assert err.startswith("timed out:"), err
    assert "120" in err and "sqlcmd" in err and "MUPDB" in err
    assert "SELECT Id FROM dbo.CFD;" in err          # 语句头（已压成单行）
    assert str(mup_sql.LOCK_TIMEOUT_MS) in err       # 指向「锁不是这里的主因」


class TestTransientSqlRetry:
    """连接级瞬时失败的有界重试（2026-12-03 内网两次 `sqlcmd failed` 事故）。

    事故形状：只读探针的子进程 `returncode != 0` 且 stderr/stdout 全空，
    上层把它折成 `RuntimeError: sqlcmd failed`，整步/整链失败；手工原样重跑
    立即成功。这里锁住重试边界：只读可重试；写批次只在登录前失败重试。
    """

    @staticmethod
    def _sqlcmd(monkeypatch, attempts="3"):
        monkeypatch.delenv("MUP_SQL_BACKEND", raising=False)
        monkeypatch.delenv("MUP_SQL_USER", raising=False)
        monkeypatch.setenv("MUP_SQL_RETRY_ATTEMPTS", attempts)
        monkeypatch.setattr(mup_sql, "sqlcmd_path", lambda: "sqlcmd.exe")

    @staticmethod
    def _proc(returncode=0, stdout=b"", stderr=b""):
        proc = _FakeProc()
        proc.returncode = returncode
        proc.stdout = stdout
        proc.stderr = stderr
        return proc

    def _run_sequence(self, monkeypatch, procs, sql="SELECT 1;", read_only=True):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(kwargs["input"])
            return procs[min(len(calls) - 1, len(procs) - 1)]

        with mock.patch.object(_subprocess, "run", side_effect=fake_run):
            result = mup_sql.run_sql("MUPDB", sql, read_only=read_only)
        return result, calls

    def test_read_only_retries_silent_failure_then_succeeds(self, monkeypatch):
        """内网事故原形：只读语句静默失败一次，第二次成功——链不该失败。"""
        self._sqlcmd(monkeypatch)
        sleeps = []
        monkeypatch.setattr(mup_sql.time, "sleep", sleeps.append)
        (ok, out, err), calls = self._run_sequence(
            monkeypatch, [self._proc(returncode=1), self._proc(stdout=b"1\r\n")])
        assert ok and out == "1" and err == ""
        assert len(calls) == 2, "只读语句应自动重试一次"
        assert sleeps == [1.0]

    def test_read_only_gives_up_after_budget_and_reports_attempts(self, monkeypatch):
        """预算耗尽即停：不无限重试，原始错误保留在前并附尝试次数。"""
        self._sqlcmd(monkeypatch, attempts="3")
        sleeps = []
        monkeypatch.setattr(mup_sql.time, "sleep", sleeps.append)
        failure = self._proc(returncode=1, stderr=b"Communication link failure")
        (ok, out, err), calls = self._run_sequence(monkeypatch, [failure])
        assert not ok and out == ""
        assert len(calls) == 3
        assert sleeps == [1.0, 3.0]
        assert "Communication link failure" in err
        assert "已自动尝试 3 次" in err

    def test_read_only_does_not_retry_deterministic_sql_error(self, monkeypatch):
        """语句本身的错误（Msg 208）重试也没用：不消耗重试预算。"""
        self._sqlcmd(monkeypatch)
        sleeps = []
        monkeypatch.setattr(mup_sql.time, "sleep", sleeps.append)
        (ok, out, err), calls = self._run_sequence(
            monkeypatch, [self._proc(returncode=1, stderr=b"Msg 208, Invalid object name")])
        assert not ok and "Invalid object name" in err
        assert len(calls) == 1 and sleeps == []

    def test_read_only_does_not_retry_query_timeout(self, monkeypatch):
        """查询超时不是瞬断：重试只会把 120/600 秒再等一遍，不重试。"""
        self._sqlcmd(monkeypatch)
        (ok, _out, err), calls = self._run_sequence(
            monkeypatch,
            [self._proc(returncode=1,
                        stderr=b"Timeout expired. The timeout period elapsed")])
        assert not ok and "Timeout expired" in err
        assert len(calls) == 1

    def test_write_retries_pre_login_failure(self, monkeypatch):
        """登录/握手前失败语句尚未执行：写批次也可以安全重试。"""
        self._sqlcmd(monkeypatch)
        sleeps = []
        monkeypatch.setattr(mup_sql.time, "sleep", sleeps.append)
        (ok, out, err), calls = self._run_sequence(
            monkeypatch,
            [self._proc(returncode=1, stderr=b"Login timeout expired"),
             self._proc(stdout=b"done\r\n")],
            sql="SET XACT_ABORT ON; BEGIN TRANSACTION; UPDATE dbo.X SET a=1; COMMIT;",
            read_only=False)
        assert ok and out == "done"
        assert len(calls) == 2

    def test_write_does_not_retry_silent_failure(self, monkeypatch):
        """写批次静默失败分不清 COMMIT 是否已送达：不盲目重放。"""
        self._sqlcmd(monkeypatch)
        (ok, out, err), calls = self._run_sequence(
            monkeypatch, [self._proc(returncode=1)],
            sql="INSERT INTO dbo.X DEFAULT VALUES;", read_only=False)
        assert not ok and out == "" and err == ""
        assert len(calls) == 1

    def test_write_does_not_retry_post_connect_transport_failure(self, monkeypatch):
        """连接建立后的链路断开可能发生在部分语句之后：写批次不重试。"""
        self._sqlcmd(monkeypatch)
        (ok, _out, err), calls = self._run_sequence(
            monkeypatch,
            [self._proc(returncode=1, stderr=b"Communication link failure")],
            sql="INSERT INTO dbo.X DEFAULT VALUES;", read_only=False)
        assert not ok and "Communication link failure" in err
        assert len(calls) == 1

    def test_attempts_one_disables_retry(self, monkeypatch):
        self._sqlcmd(monkeypatch, attempts="1")
        (ok, _out, _err), calls = self._run_sequence(
            monkeypatch, [self._proc(returncode=1)])
        assert not ok and len(calls) == 1

    def test_attempts_env_parsing(self, monkeypatch):
        monkeypatch.delenv("MUP_SQL_RETRY_ATTEMPTS", raising=False)
        assert mup_sql.sql_retry_attempts() == mup_sql.DEFAULT_SQL_RETRY_ATTEMPTS
        monkeypatch.setenv("MUP_SQL_RETRY_ATTEMPTS", " 1 ")
        assert mup_sql.sql_retry_attempts() == 1
        monkeypatch.setenv("MUP_SQL_RETRY_ATTEMPTS", "10")
        assert mup_sql.sql_retry_attempts() == 10
        for bad in ("0", "11", "-1", "abc", "1.5"):
            monkeypatch.setenv("MUP_SQL_RETRY_ATTEMPTS", bad)
            with pytest.raises(RuntimeError):
                mup_sql.sql_retry_attempts()

    def test_run_sql_many_retries_silent_read_failure(self, monkeypatch):
        """批量只读探针同样享有重试（链内大量探针走这条通道）。"""
        self._sqlcmd(monkeypatch)
        calls = []

        def fake_run(command, **kwargs):
            calls.append(kwargs["input"].decode("utf-8"))
            if len(calls) == 1:
                return self._proc(returncode=1)
            token = calls[0].split("N'", 1)[1].split("-0'", 1)[0]
            stdout = "A\r\n%s-0\r\nB\r\n%s-1\r\n" % (token, token)
            return self._proc(stdout=stdout.encode("utf-8"))

        with mock.patch.object(_subprocess, "run", side_effect=fake_run):
            ok, outs, err = mup_sql.run_sql_many(
                "MUPDB", ["SELECT a;", "SELECT b;"])
        assert ok and err == ""
        assert outs == ["A", "B"]
        assert len(calls) == 2
