# encoding: utf-8
"""mup_vault_write：vault 写后端选择 + journal 协作（P0-2 / P0-4）。

全程零网络：FTP 用 ``tests/test_mup_ftp_vault.py`` 的进程内假对象注入，
口令全是本地假字面量。只断言「字节往哪写、撤销面怎么记」。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mup_file_journal  # noqa: E402
import mup_vault_write as vw  # noqa: E402
from test_mup_ftp_vault import FakeFtpFactory  # noqa: E402

URI = "ftp://vaultuser@ftp.example:21"
REL = r"DATAFILES\ROUGHNESS\rough1.tif"
FLAT = "DATAFILES_ROUGHNESS_rough1.tif"


class BuildTest(unittest.TestCase):
    def test_ftp_uri_builds_ftp_backend(self):
        backend = vw.build(URI, env={})
        self.assertEqual(backend.kind, vw.KIND_FTP)
        self.assertEqual(backend.uri_for(REL),
                         "ftp://ftp.example:21/" + FLAT)
        self.assertEqual(backend.journal_descriptor(),
                         {"host": "ftp.example", "port": 21,
                          "username": "vaultuser"})

    def test_require_local_rejects_ftp(self):
        with self.assertRaises(vw.VaultConfigError) as ctx:
            vw.build(URI, env={}, require_local=True)
        self.assertIn("本地 vault", str(ctx.exception))

    def test_profile_declared_ftp_rejects_local_shell(self):
        """P0-4：连接配置声明 FTP 时，内网 local_* 空壳不能当写目标。"""
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(vw.VaultConfigError) as ctx:
                vw.build(tmp, env={vw.KIND_ENV: "ftp"}, require_dir=True)
            message = str(ctx.exception)
            self.assertIn("ftp://", message)
            self.assertIn(vw.KIND_ENV, message)

    def test_empty_and_missing_dir_rejected(self):
        with self.assertRaises(vw.VaultConfigError):
            vw.build("", env={})
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing")
            with self.assertRaises(vw.VaultConfigError):
                vw.build(missing, env={}, require_dir=True)

    def test_local_backend_keeps_original_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = vw.build(tmp, env={})
            self.assertEqual(backend.kind, vw.KIND_LOCAL)
            self.assertEqual(backend.local_path(REL), Path(tmp) / REL)
            self.assertEqual(vw.build(backend, env={}), backend)

    def test_missing_ftp_password_file_is_vault_config_error(self):
        """口令文件配置了却不存在 → VaultConfigError（结构化失败），不是裸 ValueError。

        回归（2026-11-25 内网）：`resolve_password` 抛的是 FtpVaultConfigError
        （ValueError 子类），写者只捕 mvw.VaultConfigError → CLI 裸崩空 stdout。
        """
        with tempfile.TemporaryDirectory() as tmp:
            env = {"MUP_FTP_PW_FILE": os.path.join(tmp, "nope.txt")}
            with self.assertRaises(vw.VaultConfigError) as ctx:
                vw.build(URI, env=env)
            self.assertIn("MUP_FTP_PW_FILE", str(ctx.exception))

    def test_empty_ftp_password_file_is_vault_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.txt"
            empty.write_text("\n", encoding="utf-8")
            with self.assertRaises(vw.VaultConfigError) as ctx:
                vw.build(URI, env={"MUP_FTP_PW_FILE": str(empty)})
            self.assertIn("首行为空", str(ctx.exception))


class FtpJournaledWriteTest(unittest.TestCase):
    def _setup(self, factory):
        backend = vw.FtpVaultBackend(URI, "", ftp_factory=factory)
        return backend

    def test_ftp_create_records_object_entry(self):
        factory = FakeFtpFactory()
        backend = self._setup(factory)
        with tempfile.TemporaryDirectory() as tmp:
            journal = mup_file_journal.as_journal(Path(tmp) / "files.json")
            note = vw.journaled_write(backend, REL, b"DATA", journal=journal,
                                      owner="weather")
            payload = json.loads(
                (Path(tmp) / "files.json").read_text(encoding="utf-8"))
        entry = payload["entries"][0]
        self.assertEqual(payload["schema"], "mup_file_journal/v3")
        self.assertEqual(entry["scheme"], "ftp")
        self.assertEqual(entry["action"], "create")
        self.assertEqual(entry["path"], "ftp://ftp.example:21/" + FLAT)
        self.assertEqual(entry["ftp"]["rel"], REL)
        self.assertEqual(entry["ftp"]["flat"], FLAT)
        self.assertEqual(entry["size"], 4)
        self.assertNotIn("password", json.dumps(entry).lower())
        self.assertEqual(factory.files[FLAT], 4)
        self.assertEqual(note["backend"], vw.KIND_FTP)

    def test_ftp_replace_backs_up_prior_bytes_by_default(self):
        factory = FakeFtpFactory(files={FLAT: 3}, payloads={FLAT: b"OLD"})
        backend = self._setup(factory)
        with tempfile.TemporaryDirectory() as tmp:
            journal_path = Path(tmp) / "files.json"
            journal = mup_file_journal.as_journal(journal_path)
            vw.journaled_write(backend, REL, b"NEW!", journal=journal,
                               owner="weather")
            payload = json.loads(journal_path.read_text(encoding="utf-8"))
            entry = payload["entries"][0]
            self.assertEqual(entry["action"], "replace")
            self.assertTrue(entry["backup"])
            self.assertTrue(os.path.isfile(entry["backup"]))
            self.assertEqual(Path(entry["backup"]).read_bytes(), b"OLD")
            # 默认备份目录 = journal 同目录（不落到远端 URI 上）
            self.assertEqual(os.path.dirname(entry["backup"]), str(journal_path.parent))
        self.assertEqual(factory.payloads[FLAT], b"NEW!")

    def test_ftp_journaled_write_file_streams(self):
        factory = FakeFtpFactory()
        backend = self._setup(factory)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "src.tif"
            source.write_bytes(b"0123456789")
            journal = mup_file_journal.as_journal(Path(tmp) / "files.json")
            note = vw.journaled_write_file(backend, REL, source,
                                           journal=journal,
                                           owner="roughness-register")
        self.assertEqual(note["size"], 10)
        self.assertEqual(factory.payloads[FLAT], b"0123456789")

    def test_ftp_create_rollback_deletes_remote(self):
        factory = FakeFtpFactory()
        backend = self._setup(factory)
        with tempfile.TemporaryDirectory() as tmp:
            journal = mup_file_journal.as_journal(Path(tmp) / "files.json")
            vw.journaled_write(backend, REL, b"DATA", journal=journal,
                               owner="weather")
            with mock.patch.object(vw, "ftp_backend", return_value=backend):
                report = journal.rollback()
        self.assertTrue(report["ok"], report)
        self.assertEqual(len(report["removed"]), 1)
        self.assertNotIn(FLAT, factory.files)

    def test_ftp_replace_rollback_restores_prior_bytes(self):
        factory = FakeFtpFactory(files={FLAT: 3}, payloads={FLAT: b"OLD"})
        backend = self._setup(factory)
        with tempfile.TemporaryDirectory() as tmp:
            journal = mup_file_journal.as_journal(Path(tmp) / "files.json")
            vw.journaled_write(backend, REL, b"NEW!", journal=journal,
                               owner="weather")
            with mock.patch.object(vw, "ftp_backend", return_value=backend):
                report = journal.rollback()
        self.assertTrue(report["ok"], report)
        self.assertEqual(len(report["restored"]), 1)
        self.assertEqual(factory.payloads[FLAT], b"OLD")

    def test_ftp_rollback_keeps_externally_changed_object(self):
        factory = FakeFtpFactory()
        backend = self._setup(factory)
        with tempfile.TemporaryDirectory() as tmp:
            journal = mup_file_journal.as_journal(Path(tmp) / "files.json")
            vw.journaled_write(backend, REL, b"DATA", journal=journal,
                               owner="weather")
            factory.payloads[FLAT] = b"CHANGED"
            factory.files[FLAT] = 7
            with mock.patch.object(vw, "ftp_backend", return_value=backend):
                report = journal.rollback()
        self.assertFalse(report["ok"])
        self.assertEqual(len(report["conflicts"]), 1)
        self.assertEqual(factory.payloads[FLAT], b"CHANGED")


class LocalJournaledWriteTest(unittest.TestCase):
    def test_local_write_journals_file_entry_inside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            (vault / "DATAFILES").mkdir()
            (vault / "DATAFILES" / "ROUGHNESS").mkdir()
            target = vault / REL
            target.write_bytes(b"OLD")
            backend = vw.LocalVault(vault)
            journal = mup_file_journal.as_journal(Path(tmp) / "files.json")
            vw.journaled_write(backend, REL, b"NEW!", journal=journal,
                               owner="weather")
            payload = json.loads(
                (Path(tmp) / "files.json").read_text(encoding="utf-8"))
            entry = payload["entries"][0]
            self.assertEqual(entry["scheme"], "file")
            self.assertEqual(entry["action"], "replace")
            self.assertTrue(entry["backup"].startswith(str(vault)))
            self.assertEqual(target.read_bytes(), b"NEW!")
            report = journal.rollback()
            self.assertTrue(report["ok"], report)
            self.assertEqual(target.read_bytes(), b"OLD")


if __name__ == "__main__":
    unittest.main()
