# encoding: utf-8
"""MUP 安装目录解析：mup_assets 盘符候选 + 气象 C# 宿主 + 链 argv 转发。

内网 2026-11-26 实测：气象步 TI/TISD 的 C# 宿主从 MUP 安装目录加载
MTD.Climatology.Services 程序集；写者曾硬编码 H: 盘（生产机路径），内网装在
C: → 程序集加载失败。口径：安装目录只能在单机探测（mup_assets 唯一 owner），
链/写者拿到后显式转发，不再各自硬编码盘符。
"""
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_assets as ma
import mup_excel_build as eb
import mup_weather_import as w


def _make_install_dir(root):
    """建一个形似 MUP 安装目录的临时目录（MUPSmartClient.exe 是识别锚点）。"""
    d = Path(root) / "MeteodynUniverse"
    d.mkdir(parents=True, exist_ok=True)
    (d / "MUPSmartClient.exe").write_bytes(b"")
    return d


class TestCandidateInstallDirs(unittest.TestCase):
    def test_drive_substitution_keeps_relative_path(self):
        default = r"C:\Program Files\Meteodyn\MeteodynUniverse"
        with unittest.mock.patch.object(ma, "MUP_DEFAULT_DIR", default):
            dirs = ma._candidate_install_dirs()
        self.assertEqual(dirs[0], default)
        self.assertEqual(dirs, [
            r"C:\Program Files\Meteodyn\MeteodynUniverse",
            r"H:\Program Files\Meteodyn\MeteodynUniverse",
            r"D:\Program Files\Meteodyn\MeteodynUniverse",
            r"E:\Program Files\Meteodyn\MeteodynUniverse",
        ])

    def test_path_without_drive_is_returned_as_is(self):
        with unittest.mock.patch.object(ma, "MUP_DEFAULT_DIR", "/opt/mup"):
            self.assertEqual(ma._candidate_install_dirs(), ["/opt/mup"])


class TestDetectInstallDir(unittest.TestCase):
    def _detect(self, candidates, default=r"C:\absent-xyz"):
        with unittest.mock.patch.object(ma, "_exe_hint", None), \
                unittest.mock.patch.object(ma, "_install_dir_from_registry",
                                           return_value=None), \
                unittest.mock.patch.object(ma, "_candidate_install_dirs",
                                           return_value=list(candidates)), \
                unittest.mock.patch.object(ma, "MUP_DEFAULT_DIR", default):
            return ma.detect_install_dir()

    def test_candidate_drive_used_when_default_drive_missing(self):
        # 内网场景：默认 C: 候选不存在，H: 候选（生产的盘符）也不存在时，
        # 只要某个候选真实存在就必须认出来——来源标 candidate。
        with tempfile.TemporaryDirectory() as tmp:
            inst = _make_install_dir(tmp)
            absent = str(Path(tmp) / "absent")
            d, source = self._detect([absent, str(inst)],
                                     default=absent)
        self.assertEqual(d, str(inst))
        self.assertEqual(source, "candidate")

    def test_default_source_when_first_candidate_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = _make_install_dir(tmp)
            d, source = self._detect([str(inst)], default=str(inst))
        self.assertEqual(d, str(inst))
        self.assertEqual(source, "default")

    def test_not_found_returns_empty_not_a_guess(self):
        d, source = self._detect([], default=r"C:\absent-xyz")
        self.assertEqual((d, source), ("", ""))


class TestResolveMupDir(unittest.TestCase):
    def test_explicit_value_is_authoritative_and_stripped(self):
        d, source = w.resolve_mup_dir(r" D:\MUP ")
        self.assertEqual(d, r"D:\MUP")
        self.assertEqual(source, "explicit")

    def test_empty_value_delegates_to_assets_detection(self):
        with unittest.mock.patch.object(ma, "detect_install_dir",
                                        return_value=(r"H:\MUP", "registry")):
            self.assertEqual(w.resolve_mup_dir(None), (r"H:\MUP", "registry"))
        with unittest.mock.patch.object(ma, "detect_install_dir",
                                        return_value=("", "")):
            self.assertEqual(w.resolve_mup_dir(""), ("", ""))


class TestWeatherHostUsesResolvedDir(unittest.TestCase):
    def _spec(self):
        return w.MastSpec(name="M", latitude=45.0, longitude=120.0,
                          elevation=50.0, height=50.0)

    def _fake_host(self, seen):
        def fake_run(command, capture_output=None, timeout=None, env=None,
                     creationflags=0):
            seen.append(dict(env))
            Path(env["OUT_DIR"], "result.txt").write_text(
                "STATUS=OK\n", encoding="utf-8")
            return unittest.mock.Mock(returncode=0, stdout=b"")
        return fake_run

    def _ti_file(self, root):
        p = Path(root) / "TI.txt"
        p.write_text("1\n", encoding="utf-8")
        return p

    def test_missing_explicit_dir_fails_closed_before_starting_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            ti = self._ti_file(tmp)
            missing = Path(tmp) / "no-such-mup"
            with unittest.mock.patch(
                    "subprocess.run",
                    side_effect=AssertionError("目录无效时不应启动 C# 宿主")):
                res = w.compute_matrices(self._spec(), w.SourceFiles(ti=ti),
                                         Path(tmp) / "work", mup_dir=str(missing))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.COMPUTE)
        self.assertIn("MUP 安装目录", res.message)
        self.assertIn(str(missing), res.message)
        self.assertIn("--mup-dir", res.message)
        self.assertEqual(res.data.get("mup_dir_source"), "explicit")

    def test_missing_dir_fails_closed_in_multi_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            ti = self._ti_file(tmp)
            missing = Path(tmp) / "no-such-mup"
            with unittest.mock.patch(
                    "subprocess.run",
                    side_effect=AssertionError("目录无效时不应启动 C# 宿主")):
                res = w.compute_matrices_multi(
                    self._spec(), {50.0: w.SourceFiles(ti=ti)},
                    Path(tmp) / "work", mup_dir=str(missing))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.COMPUTE)
        self.assertIn("MUP 安装目录", res.message)

    def test_auto_detected_dir_is_used_when_not_given(self):
        # 内网 C: 安装、未给 --mup-dir：写者按 mup_assets 探测结果直接可用。
        with tempfile.TemporaryDirectory() as tmp:
            ti = self._ti_file(tmp)
            inst = _make_install_dir(tmp)
            seen = []
            with unittest.mock.patch.object(
                    ma, "detect_install_dir", return_value=(str(inst), "candidate")), \
                    unittest.mock.patch("subprocess.run",
                                        side_effect=self._fake_host(seen)):
                res = w.compute_matrices(self._spec(), w.SourceFiles(ti=ti),
                                         Path(tmp) / "work")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(seen[0]["MUP_DIR"], str(inst))
        self.assertEqual(res.data.get("mup_dir"), str(inst))
        self.assertEqual(res.data.get("mup_dir_source"), "candidate")

    def test_explicit_dir_wins_over_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            ti = self._ti_file(tmp)
            inst = _make_install_dir(tmp)
            seen = []
            with unittest.mock.patch.object(
                    ma, "detect_install_dir",
                    side_effect=AssertionError("显式目录不应再触发探测")), \
                    unittest.mock.patch("subprocess.run",
                                        side_effect=self._fake_host(seen)):
                res = w.compute_matrices(self._spec(), w.SourceFiles(ti=ti),
                                         Path(tmp) / "work", mup_dir=str(inst))
        self.assertTrue(res.ok, res.message)
        self.assertEqual(seen[0]["MUP_DIR"], str(inst))
        self.assertEqual(res.data.get("mup_dir_source"), "explicit")


class TestChainForwardsMupDir(unittest.TestCase):
    def test_weather_argv_carries_mup_dir_only_when_given(self):
        row = {"name": "M", "height": 50.0, "lat": 45.0, "lon": 120.0,
               "tim-from": "C1831"}
        with_dir = eb.build_argv("weather", [row], "db", False, None, [],
                                  None, r"D:\MUP")[0]
        self.assertIn("--mup-dir", with_dir)
        self.assertEqual(with_dir[with_dir.index("--mup-dir") + 1], r"D:\MUP")
        without = eb.build_argv("weather", [row], "db", False, None, [],
                                 None, None)[0]
        self.assertNotIn("--mup-dir", without)


if __name__ == "__main__":
    unittest.main()