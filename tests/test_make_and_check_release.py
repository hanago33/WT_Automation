# encoding: utf-8
"""Tests for make_release.py and check_release.py."""

import os
import subprocess
import tempfile
import unittest
import zipfile

import check_release
import make_release
import wt_build_info


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestCheckReleaseUnit(unittest.TestCase):
    def test_extract_top_level_and_lazy_mup_references(self):
        launcher_src = (
            "import mup_top as mt\n"
            "from mup_from import Foo\n"
            "def f():\n"
            "    import mup_lazy as ml\n"
            "    return ml.bar(mt.baz(), Foo)\n"
        )
        top = check_release.extract_launcher_top_level_mup_modules(launcher_src)
        self.assertEqual(top, {"mup_top", "mup_from"})

        refs = check_release.extract_launcher_mup_references(launcher_src)
        self.assertEqual(refs["mup_top"], {"baz"})
        self.assertEqual(refs["mup_from"], {"Foo"})
        self.assertEqual(refs["mup_lazy"], {"bar"})

    def test_detects_missing_module_and_missing_symbol(self):
        files = {
            "WT_Launcher.py": (
                "def _work():\n"
                "    import mup_roughness_import as mri\n"
                "    return mri.list_index_files('db')\n"
            ),
            "mup_roughness_import.py": "def other():\n    pass\n",
        }
        ok, errors, _ = check_release.check_caller_callee_bundle(
            lambda rel: files[rel],
            set(files.keys()),
        )
        self.assertFalse(ok)
        self.assertTrue(any("list_index_files" in e for e in errors))

        # Missing module entirely
        ok2, errors2, _ = check_release.check_caller_callee_bundle(
            lambda rel: files[rel],
            {"WT_Launcher.py"},
        )
        self.assertFalse(ok2)
        self.assertTrue(any("mup_roughness_import.py" in e for e in errors2))

    def test_detects_missing_transitive_dependency(self):
        files = {
            "WT_Launcher.py": (
                "def _work():\n"
                "    import mup_roughness_import as mri\n"
                "    return mri.list_index_files('db')\n"
            ),
            "mup_roughness_import.py": (
                "import mup_environment_library as mel\n"
                "def list_index_files(db):\n"
                "    return []\n"
            ),
        }
        ok, errors, _ = check_release.check_caller_callee_bundle(
            lambda rel: files[rel],
            set(files.keys()),
        )
        self.assertFalse(ok)
        self.assertTrue(any("mup_environment_library.py" in e for e in errors))

    def test_repo_passes_caller_callee_check(self):
        ok, errors, summary = check_release.check_directory(REPO_ROOT, repo_root=REPO_ROOT)
        self.assertTrue(ok, msg=f"Unexpected check errors: {errors}")
        self.assertTrue(summary["launcher_in_bundle"])
        self.assertGreaterEqual(summary["modules_checked"], 30)
        self.assertGreaterEqual(summary["symbols_checked"], 100)


class TestMakeReleaseRulesAndGate(unittest.TestCase):
    def test_core_runtime_files_includes_mup_roughness_import(self):
        self.assertIn("mup_roughness_import.py", make_release.CORE_RUNTIME_FILES)

    def test_core_runtime_files_includes_send_host(self):
        """mup_result_fetch 改、mup_send_host 未改时，被调方也必须强制入包。"""
        self.assertIn("mup_send_host.py", make_release.CORE_RUNTIME_FILES)

    def test_core_runtime_files_includes_build_info(self):
        self.assertIn("wt_build_info.py", make_release.CORE_RUNTIME_FILES)

    def test_release_filter_excludes_local_report_artifacts(self):
        """论文/汇报 PPTX/DOCX 是本地产物，不随发布包外发（常为未跟踪文件）。"""
        kept = {
            "WT_Launcher.py",
            "docs/README.md",
            "data/china_admin/index.json",
            "docs/09-规范与手册/内网同步说明.md",
        }
        dropped = {
            "docs/06-论文与汇报/汇报/WT_Automation_项目进展汇报_20261211.pptx",
            "docs/06-论文与汇报/汇报/AI+创新应用大赛项目申报书_final.docx",
            "docs/06-论文与汇报/论文/论文初稿.docx",
        }
        self.assertEqual(make_release.filter_paths(kept | dropped), kept)

    def test_build_info_template_is_self_contained(self):
        """发布包会整文件覆盖 wt_build_info.py：生成内容必须自带 describe()。"""
        src = wt_build_info.render_source(
            "abc1234", "2026-12-09 10:00", 7, "base1")
        ns = {}
        exec(compile(src, "<build_info>", "exec"), ns)
        self.assertEqual(
            ns["describe"](),
            "构建 abc1234 · 2026-12-09 10:00 · 7 个文件 · 基准 base1")

    def test_incremental_collect_forces_runtime_and_mup_modules_even_with_empty_diff(self):
        changed, deleted = make_release.collect_release_files(
            REPO_ROOT, full=False, sync_ref="HEAD"
        )
        self.assertEqual(deleted, set())
        self.assertIn("mup_roughness_import.py", changed)
        # Top-level mup_* imports in WT_Launcher.py
        for mod in (
            "mup_environment_plan.py",
            "mup_input_contract.py",
            "mup_terrain_import.py",
            "mup_section_readiness.py",
            "mup_sql.py",
        ):
            self.assertIn(mod, changed)
        # Transitive top-level deps of mup_roughness_import.py
        for dep in (
            "mup_environment_library.py",
            "mup_file_journal.py",
            "mup_text_decode.py",
            "mup_vault_write.py",
            "mup_weather_import.py",
        ):
            self.assertIn(dep, changed)

    def test_build_release_aborts_on_check_failure_and_writes_report_on_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            out_dir = os.path.join(tmp, "out")
            os.makedirs(repo)
            subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)

            # Case 1: WT_Launcher calls missing symbol on mup_demo -> build_release must abort
            with open(os.path.join(repo, "WT_Launcher.py"), "w", encoding="utf-8") as fh:
                fh.write("import mup_demo\nmup_demo.missing_fn()\n")
            with open(os.path.join(repo, "mup_demo.py"), "w", encoding="utf-8") as fh:
                fh.write("def present_fn():\n    pass\n")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL)

            with self.assertRaises(RuntimeError):
                make_release.build_release(
                    repo, full=False, sync_ref="HEAD", out_dir=out_dir, no_tag=True
                )
            self.assertFalse(os.path.exists(out_dir))

            # Case 2: Add missing_fn -> build_release succeeds and embeds check report in 清单.txt
            with open(os.path.join(repo, "mup_demo.py"), "w", encoding="utf-8") as fh:
                fh.write("def missing_fn():\n    return 1\n")
            zip_path = make_release.build_release(
                repo, full=False, sync_ref="HEAD", out_dir=out_dir, no_tag=True
            )
            self.assertIsNotNone(zip_path)
            self.assertTrue(os.path.isfile(zip_path))
            with zipfile.ZipFile(zip_path, "r") as zf:
                manifest = zf.read("清单.txt").decode("utf-8")
                self.assertIn("「调用方-被调方同包」检查结果：PASS", manifest)
                self.assertIn("mup_demo.py", zf.namelist())


if __name__ == "__main__":
    unittest.main()
