# encoding: utf-8
"""mup_paths.copy_vault_verdict 三态判定（「副本库不得配对生产 vault」的唯一 owner）。

为什么要单独钉：三个调用方（weather 写者 / terrain 写者 / export 只读通道）此前各自
写了一遍 `if prod_root and <相等>`，把「认不出生产 vault」当成「没有生产 vault」，
于是客户端正指着生产 vault 时守卫静默放行。三态判定的语义（尤其 UNKNOWN 与 OK 的
分界）是行为契约，不是实现细节，必须有独立覆盖。

沙盒场景的 OK 分支尤其要钉住：沙盒 vault 自己在用、生产 vault 另有产物时**必须放行**，
否则每次合法写入都被判成「写了生产 vault」——这是把 fail-open 改成 fail-closed 时
最容易过冲的地方。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_paths


def _content_vault(root: Path) -> Path:
    """造一个有「项目产物」的 vault（判据见 PROJECT_CONTENT_DIRS，刻意不含 DATA/）。"""
    root.mkdir(parents=True, exist_ok=True)
    (root / "SYNTHESIS_FILES" / "proj").mkdir(parents=True, exist_ok=True)
    (root / "SYNTHESIS_FILES" / "proj" / "out.wrp").write_bytes(b"x")
    return root


class _NoEnvProdVault(unittest.TestCase):
    """每个用例清掉 MUP_PROD_VAULT_ROOT：本机 shell 里设了它会改变判定起点。"""

    def setUp(self):
        self._env = mock.patch.dict(os.environ)
        self._env.start()
        os.environ.pop(mup_paths.PROD_VAULT_ENV, None)
        self.addCleanup(self._env.stop)


class TestCopyVaultVerdict(_NoEnvProdVault):
    def test_explicit_prod_root_equal_is_prod(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "v"
            vault.mkdir()
            verdict, detail = mup_paths.copy_vault_verdict(vault, vault)
        self.assertEqual(verdict, mup_paths.VERDICT_IS_PROD)
        self.assertEqual(Path(detail), vault)

    def test_explicit_prod_root_different_is_ok(self):
        """显式参照是唯一确定性依据：不同即放行，不再看内容启发式。"""
        with tempfile.TemporaryDirectory() as tmp:
            verdict, _ = mup_paths.copy_vault_verdict(Path(tmp) / "sandbox",
                                                      Path(tmp) / "prod")
        self.assertEqual(verdict, mup_paths.VERDICT_OK)

    def test_env_prod_root_used_when_arg_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            sandbox, prod = Path(tmp) / "sandbox", Path(tmp) / "prod"
            os.environ[mup_paths.PROD_VAULT_ENV] = str(prod)
            self.assertEqual(mup_paths.copy_vault_verdict(sandbox)[0],
                             mup_paths.VERDICT_OK)
            self.assertEqual(mup_paths.copy_vault_verdict(prod)[0],
                             mup_paths.VERDICT_IS_PROD)

    def test_missing_write_root_is_unknown(self):
        self.assertEqual(mup_paths.copy_vault_verdict(None)[0],
                         mup_paths.VERDICT_UNKNOWN)
        self.assertEqual(mup_paths.copy_vault_verdict("")[0],
                         mup_paths.VERDICT_UNKNOWN)

    def test_outside_physical_base_is_ok(self):
        """临时目录/UNC 不可能被客户端当数据根用 ⇒ 无需参照也能证明不是生产 vault。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            base.mkdir()
            outside = Path(tmp) / "elsewhere"
            outside.mkdir()
            with mock.patch.object(mup_paths, "_physical_base", return_value=str(base)):
                verdict, _ = mup_paths.copy_vault_verdict(outside)
        self.assertEqual(verdict, mup_paths.VERDICT_OK)

    def test_unresolvable_physical_base_is_ok(self):
        """解析不出数据根 ⇒ 无从判断「在根内」；--vault-root 显式控制仍然有效。"""
        with mock.patch.object(mup_paths, "_physical_base", return_value=""):
            verdict, _ = mup_paths.copy_vault_verdict(r"C:\anywhere\vault")
        self.assertEqual(verdict, mup_paths.VERDICT_OK)

    def test_inside_base_without_any_other_content_vault_is_unknown(self):
        """根内、没有别的有产物 vault ⇒ 证明不了。这就是修复前的漏洞现场。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            active = _content_vault(base / "local_u_GUID")
            with mock.patch.object(mup_paths, "_physical_base", return_value=str(base)), \
                    mock.patch.object(mup_paths, "production_vault_root", return_value=""):
                verdict, detail = mup_paths.copy_vault_verdict(active)
        self.assertEqual(verdict, mup_paths.VERDICT_UNKNOWN)
        self.assertEqual(Path(detail), base)

    def test_heuristic_hit_on_write_root_is_prod(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            vault = _content_vault(base / "local_u_GUID")
            with mock.patch.object(mup_paths, "_physical_base", return_value=str(base)), \
                    mock.patch.object(mup_paths, "production_vault_root",
                                      return_value=str(vault)):
                verdict, detail = mup_paths.copy_vault_verdict(vault)
        self.assertEqual(verdict, mup_paths.VERDICT_IS_PROD)
        self.assertEqual(Path(detail), vault)

    def test_other_content_vault_makes_sandbox_ok(self):
        """沙盒场景：沙盒 vault 在用且自己有产物，生产 vault 另有产物 ⇒ 必须放行。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            sandbox = _content_vault(base / "local_u_sandbox")
            prod = _content_vault(base / "local_u_prod")
            with mock.patch.object(mup_paths, "_physical_base", return_value=str(base)), \
                    mock.patch.object(mup_paths, "production_vault_root",
                                      return_value=str(prod)):
                verdict, _ = mup_paths.copy_vault_verdict(sandbox)
        self.assertEqual(verdict, mup_paths.VERDICT_OK)

    def test_never_uses_mtime_to_pick_prod(self):
        """换库首次登录会新建空 local_*（比生产 vault 还新）；判定不得按 mtime 取最新。

        这里让「最新」的那个是空的：production_vault_root 仍应返回有产物的那个，
        于是写向有产物的 vault 判 IS_PROD，写向空 vault 判 OK。
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            prod = _content_vault(base / "local_u_prod")
            empty = base / "local_u_new"
            empty.mkdir(parents=True)
            os.utime(prod, (1_600_000_000, 1_600_000_000))
            with mock.patch.object(mup_paths, "_physical_base", return_value=str(base)), \
                    mock.patch.object(mup_paths, "vault_root", return_value=str(empty)):
                self.assertEqual(Path(mup_paths.production_vault_root()), prod)
                self.assertEqual(mup_paths.copy_vault_verdict(prod)[0],
                                 mup_paths.VERDICT_IS_PROD)
                self.assertEqual(mup_paths.copy_vault_verdict(empty)[0],
                                 mup_paths.VERDICT_OK)


class _NoRealpathForUnc(unittest.TestCase):
    """UNC 用例把 realpath 换成恒等函数。

    这些主机在测试机上不存在，而 Windows 的 realpath 对**不可达 UNC** 会做 DNS/
    连接超时（本机实测单次 2–42 秒）。realpath 的链接解析语义与 is_under 的
    「组件归属」判定无关，这里只需要路径形状不被改变。
    """

    def setUp(self):
        self._realpath = mock.patch.object(
            mup_paths.os.path, "realpath", side_effect=lambda p: str(p))
        self._realpath.start()
        self.addCleanup(self._realpath.stop)


class TestIsUnder(unittest.TestCase):
    def test_prefix_does_not_count_as_under(self):
        """`...\\MUP_evil` 不是 `...\\MUP` 的子目录（纯字符串前缀比较会误判）。"""
        self.assertFalse(mup_paths.is_under(r"H:\Data\MUP_evil", r"H:\Data\MUP"))
        self.assertTrue(mup_paths.is_under(r"H:\Data\MUP\local_x", r"H:\Data\MUP"))

    def test_cross_drive_is_not_under(self):
        self.assertFalse(mup_paths.is_under(r"C:\Data\MUP\local_x", r"H:\Data\MUP"))


class TestIsUnderUnc(_NoRealpathForUnc):
    def test_unc_share_root_contains_its_subpaths(self):
        """UNC 共享根必须是有效 base。

        回归：`\\\\host\\share` 在 ntpath.splitdrive 里尾巴是空串，旧实现用
        os.path.commonpath 会抛 `ValueError: Can't mix absolute and relative paths`，
        异常被当成「不在其内」。内网沙盒 vault 就是这个形态
        （`\\\\<host>\\MUPSQLFTP_sandbox`），写盘 journal 与三态守卫会因此把每一次
        合法写入都判成越界 / 认不出。
        """
        share = r"\\host\MUPSQLFTP_sandbox"
        self.assertTrue(mup_paths.is_under(share + r"\DATAFILES\TIMESERIES\x.tim", share))
        self.assertTrue(mup_paths.is_under(share + r"\local_admin_GUID\SYNTHESIS_FILES",
                                           share))
        self.assertTrue(mup_paths.is_under(share, share))
        self.assertTrue(mup_paths.is_under(share + "\\", share))

    def test_unc_prefix_and_sibling_shares_are_not_under(self):
        share = r"\\host\MUPSQLFTP_sandbox"
        self.assertFalse(mup_paths.is_under(r"\\host\MUPSQLFTP", share))
        self.assertFalse(mup_paths.is_under(share + "_evil", share))
        self.assertFalse(mup_paths.is_under(share + "_evil\\x.tim", share))

    def test_unc_subdirectory_base(self):
        """共享根下的子目录作 base 同样成立（不是只有共享根这一种形态）。"""
        base = r"\\host\MUPSQLFTP_sandbox\local_admin_GUID"
        self.assertTrue(mup_paths.is_under(base + r"\DATAFILES\x.tim", base))
        self.assertFalse(mup_paths.is_under(r"\\host\MUPSQLFTP_sandbox\DATAFILES\x.tim",
                                            base))

    def test_drive_and_unc_are_different_anchors(self):
        """同一台服务器的盘符路径与管理共享路径不是同一个字符串空间 ⇒ 不判「在内」。

        这正是内网要把 `MUP_PROD_VAULT_ROOT` 与 `--vault-root` 写成**同一种形态**
        的原因；跨形态的等价性不做推断（做不到可靠，且会掩盖拼写错误）。
        """
        self.assertFalse(mup_paths.is_under(r"\\host\MUPSQLFTP", r"D:\MUPSQLFTP"))
        self.assertFalse(mup_paths.is_under(r"D:\MUPSQLFTP", r"\\host\D$\MUPSQLFTP"))

    def test_unc_comparison_is_case_insensitive(self):
        self.assertTrue(mup_paths.is_under(r"\\HOST\Share\x.tim", r"\\host\share"))


if __name__ == "__main__":
    unittest.main()
