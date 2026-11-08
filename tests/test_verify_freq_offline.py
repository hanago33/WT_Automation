# encoding: utf-8
"""verify_freq_offline 工具的单元测试（mock subprocess，不触生产库）。"""
from __future__ import annotations

import base64
import subprocess
from unittest import mock

import pytest

from tools.verify_freq_offline import _read_blobs_from_db


def test_powershell_not_found():
    """测试系统未找到 powershell 可执行程序时抛出明确异常。"""
    with mock.patch("shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="未在系统 PATH 中找到 powershell"):
            _read_blobs_from_db("myserver", "mydb", "C1831", 125.0)


def test_sql_parameterization_and_command_construction():
    """测试 _read_blobs_from_db 使用 SqlParameter 参数化及正确构造命令。"""
    fake_freq = b"\x01\x02\x03\x04"
    fake_pct = b"0|100;"
    stdout_text = f"{base64.b64encode(fake_freq).decode('ascii')}\n{base64.b64encode(fake_pct).decode('ascii')}\n"

    captured_cmds: list[list[str]] = []

    def fake_subprocess_run(cmd, **kwargs):
        captured_cmds.append(cmd)
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=stdout_text,
            stderr="",
        )

    with mock.patch("shutil.which", return_value=r"C:\Custom\powershell.exe"), \
         mock.patch("subprocess.run", side_effect=fake_subprocess_run):

        # 包含单引号和 SQL 注入片段的 clim_name
        malicious_clim = "C1831' OR '1'='1"
        test_height = 125.5

        freq_b, pct_b = _read_blobs_from_db(
            server=r"(localdb)\Meteodyn",
            db="MUPLocalDb",
            clim_name=malicious_clim,
            height=test_height,
        )

        assert freq_b == fake_freq
        assert pct_b == fake_pct

    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]

    # 1. powershell 可执行路径不是硬编码的，而是 shutil.which 的结果
    assert cmd[0] == r"C:\Custom\powershell.exe"
    assert cmd[1] == "-NoProfile"
    assert cmd[2] == "-Command"

    ps_script = cmd[3]

    # 2. 断言 SQL 语句使用 @clim_name 与 @height 参数，绝非 f-string 拼接
    assert "WHERE c.Name = @clim_name AND ABS(h.Meter - @height) < 0.1;" in ps_script
    assert "WHERE c.Name = '" not in ps_script
    assert f"'{malicious_clim}'" not in ps_script

    # 3. 断言创建并添加 SqlParameter
    assert "New-Object System.Data.SqlClient.SqlParameter('@clim_name'" in ps_script
    assert "New-Object System.Data.SqlClient.SqlParameter('@height'" in ps_script
    assert "[void]$cmd.Parameters.Add($pName)" in ps_script
    assert "[void]$cmd.Parameters.Add($pHeight)" in ps_script

    # 4. 断言 height 以数值参数形式传入 ([double]125.5)
    assert "[double]125.5" in ps_script

    # 5. 断言单引号在 PowerShell 中安全转义 ('' 代替 ')
    assert "C1831'' OR ''1''=''1" in ps_script


def test_db_read_failure_error_handling():
    """测试 subprocess 退出码非零或输出不完整时抛出明确 RuntimeError。"""
    # 退出码非零
    with mock.patch("shutil.which", return_value=r"powershell.exe"), \
         mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="Connection failed")):
        with pytest.raises(RuntimeError, match="读取数据库失败: Connection failed"):
            _read_blobs_from_db("s", "d", "c", 100.0)

    # 数据库未返回两个完整 blob
    with mock.patch("shutil.which", return_value=r"powershell.exe"), \
         mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="only_one_line\n", stderr="")):
        with pytest.raises(RuntimeError, match="数据库未返回完整 blob 数据"):
            _read_blobs_from_db("s", "d", "c", 100.0)
