# encoding: utf-8
"""全链两个「界面看得见但代码里没测」的缺陷回归（2026-11-15 用户实测）。

用户报告：点「Excel 全链 → 开始」后一直闪命令行窗口，最后报
「接口退出码 2: ???：Night」。三个真缺陷，根因只有两个：

1. **子进程编码不一致**（乱码）
   接口 CLI 的 --json 出口含中文（失败原因、站点名）。父进程 `_run_interface`
   硬按 UTF-8 解码，但子进程在 GUI 环境（从资源管理器启动 pythonw，没有
   PYTHONUTF8）会用 Windows 控制台默认码页 GBK 输出 → 中文变 `???`。

2. **乱码连累 dry-run 降级判定**（把演练误判成真失败）
   `_looks_dependency_shaped` 靠报文里有没有「不存在」来判断「前置对象还没建」。
   乱码后匹配不到，本该降级成 expected-dry-run 的步骤被算成 failed，于是
   全链 exit=3。编码修好后这条自然恢复，但必须单独锁住——
   这是「修 A 顺手救了 B」的耦合，B 自己也需要证据。

3. **GUI 子进程弹控制台窗口**（一直闪黑框）
   pythonw 下每个接口调用 + 每次 sqlcmd/PowerShell 都会闪一个控制台窗口。

第 4 个不是缺陷但是产品语义错误：`apply` 默认不勾 → 用户点「开始」跑的是演练，
什么都没建，却以为在自动建站。已改为默认勾选。
"""
from __future__ import annotations

import inspect
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mup_excel_build as eb

ROOT = Path(__file__).resolve().parents[1]


class TestChildProcessEncoding(unittest.TestCase):
    """父进程必须强制子进程按 UTF-8 输出，不能依赖调用方 shell 的环境。"""

    def _capture_run(self):
        """截获 subprocess.run，返回 (mock, 调用时的 kwargs)。"""
        fake = mock.Mock(return_value=mock.Mock(stdout=b"{}", stderr=b"", returncode=0))
        return fake

    def test_interface_child_gets_utf8_env(self):
        fake = self._capture_run()
        with mock.patch.object(eb.subprocess, "run", fake):
            eb._run_interface("mup_site_import.py", ["--db", "x_verify"],
                              ROOT / "_tmp_encoding_test")
        self.assertTrue(fake.called, "没有调用子进程")
        env = fake.call_args.kwargs.get("env")
        self.assertIsNotNone(env, "必须显式传 env，否则继承 GUI 环境的 GBK 码页")
        self.assertEqual(env.get("PYTHONIOENCODING"), "utf-8")
        self.assertEqual(env.get("PYTHONUTF8"), "1")

    def test_utf8_env_overrides_inherited_gbk(self):
        """即使父进程环境没有 PYTHONUTF8，也必须被子进程环境补上。"""
        fake = self._capture_run()
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        with mock.patch.dict(os.environ, clean, clear=True), \
             mock.patch.object(eb.subprocess, "run", fake):
            eb._run_interface("mup_site_import.py", [], ROOT / "_tmp_encoding_test")
        env = fake.call_args.kwargs["env"]
        self.assertEqual(env.get("PYTHONUTF8"), "1")

    def test_gbk_bytes_are_not_silently_decoded_as_utf8(self):
        """回归本体：GBK 的「站点不存在」按 UTF-8 解会变乱码。

        这个用例固化的是「为什么必须强制子进程用 UTF-8」——不是断言现状正确，
        而是记录两侧口径不一致时会坏成什么样，防止有人把 env 去掉。
        """
        gbk = "站点不存在: Night".encode("gbk")
        mojibake = gbk.decode("utf-8", errors="replace")
        self.assertNotEqual(mojibake, "站点不存在: Night")
        self.assertNotIn("不存在", mojibake)


class TestBareCrashDiagnostics(unittest.TestCase):
    """接口裸崩（没有 JSON 出口）时，manifest 的 message 不能是空的。

    回归（2026-11-25 内网）：terrain 进程因未捕获的 VaultError 带 traceback 退出，
    stdout 为空、stderr 有 traceback；`_run_interface` 只从 stdout 取 message，
    manifest 里只剩「接口退出码 1：」，用户无法自诊断。
    """

    @staticmethod
    def _completed(returncode, stdout=b"", stderr=b""):
        return mock.Mock(stdout=stdout, stderr=stderr, returncode=returncode)

    def test_stderr_last_line_becomes_message_when_stdout_empty(self):
        traceback = (
            b"Traceback (most recent call last):\n"
            b'  File "mup_terrain_import.py", line 1, in <module>\n'
            b"mup_vault_write.VaultWriteError: FTP exists check failed: refused\n")
        fake = mock.Mock(return_value=self._completed(1, b"", traceback))
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(eb.subprocess, "run", fake):
            out = eb._run_interface("mup_terrain_import.py", [], Path(tmp))
        self.assertFalse(out["ok"])
        self.assertEqual(out["exit_code"], 1)
        self.assertEqual(out["message"],
                         "mup_vault_write.VaultWriteError: FTP exists check failed: refused")
        self.assertIn("VaultWriteError", out["stderr"])

    def test_json_message_wins_over_stderr_noise(self):
        stdout = '{"ok": false, "message": "写库失败: X"}'.encode("utf-8")
        fake = mock.Mock(return_value=self._completed(2, stdout, b"warning: noise\n"))
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(eb.subprocess, "run", fake):
            out = eb._run_interface("mup_site_import.py", [], Path(tmp))
        self.assertEqual(out["message"], "写库失败: X")

    def test_success_path_never_uses_stderr_as_message(self):
        """returncode=0 时 stderr 只是告警噪声，不得冒充失败原因。"""
        stdout = '{"ok": true, "message": "写入并校验通过"}'.encode("utf-8")
        fake = mock.Mock(return_value=self._completed(0, stdout, b"warning: noise\n"))
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(eb.subprocess, "run", fake):
            out = eb._run_interface("mup_site_import.py", [], Path(tmp))
        self.assertTrue(out["ok"])
        self.assertEqual(out["message"], "写入并校验通过")


class TestDependencyShapedSurvivesEncoding(unittest.TestCase):
    """降级判定靠中文关键词，编码错了就失效——这条链必须锁住。"""

    def test_readable_chinese_message_is_dependency_shaped(self):
        self.assertTrue(eb._looks_dependency_shaped(
            {"exit_code": 2, "message": "站点不存在: Night"}))
        self.assertTrue(eb._looks_dependency_shaped(
            {"exit_code": 2, "message": "找不到测风塔 C1831"}))

    def test_precondition_exit_code_alone_is_enough(self):
        """exit_code=7（PRECONDITION）不依赖文案，编码坏了也能降级。"""
        self.assertTrue(eb._looks_dependency_shaped(
            {"exit_code": 7, "message": "\xbe\xc0\xd5\xbe\xb2\xbb\xb4\xe6\xd4\xda"}))

    def test_mojibake_message_loses_the_classification(self):
        """证明耦合：乱码后同一条报文不再被判为「前置对象缺失」。

        这不是期望行为，而是「为什么编码缺陷会连累 dry-run 判失败」的证据。
        若将来改成按 exit_code 判、不再依赖文案，这个用例应随之调整。
        """
        garbled = {"exit_code": 2, "message": "վ�㲻����: Night"}
        self.assertFalse(eb._looks_dependency_shaped(garbled))


class TestNoConsoleWindow(unittest.TestCase):
    """GUI 下所有子进程都不许弹控制台窗口。"""

    def test_helper_returns_flag(self):
        flag = eb._no_window_flag()
        self.assertEqual(flag, getattr(eb.subprocess, "CREATE_NO_WINDOW", 0))

    def test_interface_run_passes_flag(self):
        fake = mock.Mock(return_value=mock.Mock(stdout=b"{}", stderr=b"", returncode=0))
        with mock.patch.object(eb.subprocess, "run", fake):
            eb._run_interface("mup_site_import.py", [], ROOT / "_tmp_nowindow_test")
        self.assertEqual(fake.call_args.kwargs.get("creationflags"),
                         getattr(eb.subprocess, "CREATE_NO_WINDOW", 0))

    def test_all_chain_modules_pass_the_flag(self):
        """全链会调到的模块里，每个 subprocess.run 都必须带 creationflags。

        用源码扫描而不是逐个跑：这些调用点分散在 8 个模块，漏一个就会在
        GUI 里闪一次黑框，只有真跑才看得见。
        """
        modules = ["mup_sql.py", "mup_weather_import.py", "mup_turbine_import.py",
                   "mup_cfd_import.py", "mup_pcm.py", "mup_freq_offline.py",
                   "mup_completion.py", "mup_vault_export.py"]
        offenders = []
        for name in modules:
            path = ROOT / name
            if not path.is_file():
                continue
            source = path.read_text(encoding="utf-8")
            for idx, line in enumerate(source.splitlines(), 1):
                if "subprocess.run(" not in line and "subprocess.Popen(" not in line:
                    continue
                # 看该调用往后 10 行内有没有 creationflags（多行参数列表要用）
                window = "\n".join(source.splitlines()[idx - 1:idx + 9])
                if "creationflags" not in window:
                    offenders.append("{}:{}".format(name, idx))
        self.assertEqual(offenders, [],
                         "这些 subprocess 调用没带 creationflags，GUI 下会闪黑框：{}"
                         .format(offenders))


class TestApplyDefaultsToRealRun(unittest.TestCase):
    """「点运行就建站」是用户的默认预期，apply 必须默认勾选。"""

    def test_apply_checkbox_defaults_true(self):
        source = (ROOT / "WT_Launcher.py").read_text(encoding="utf-8")
        self.assertIn("apply_var = tk.BooleanVar(value=True)", source,
                      "apply 默认 False 会让用户点「开始」只跑演练，什么都不建")

    def test_no_stale_dry_run_default_left(self):
        source = (ROOT / "WT_Launcher.py").read_text(encoding="utf-8")
        self.assertNotIn("apply_var = tk.BooleanVar(value=False)", source)


if __name__ == "__main__":
    unittest.main()
