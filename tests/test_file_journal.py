# encoding: utf-8
"""P0-3 写盘文件 journal：模块契约 + 四个写者接入回归。

硬约束：
  1. 不接生产库、不启动 MUP、不跑计算；库调用全部 mock。
  2. 文件操作严格限制在 tempfile.TemporaryDirectory 内。
  3. 只增不删：weather / terrain / export 既有测试原样保留，本文件是新增覆盖。

覆盖的规格条目：
  · 新建文件 → rollback 删除；已存在文件 → record_replace → 覆盖 → rollback 还原原字节；
  · 文件被外部修改后 rollback → CONFLICT 且文件保留；
  · journal 损坏 / 路径越界 / 缺字段 → fail-closed（不猜、不降级）；
  · 写后校验失败 → DB 回滚 + 文件回滚都执行，payload 里两者结果都在；
  · 二次 rollback 幂等；
  · 编排器：rollback_sequence 带上 journal、run_rollback 先库后文件、成功才 mark_completed。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_file_journal as fj
import mup_excel_build as eb
import mup_largepark_import as lp
import mup_terrain_import as t
import mup_vault_export as ve
import mup_weather_import as w

FAKE_DB = "MUPLocalDb_zc_test"


# --- 辅助 -------------------------------------------------------------------

def _write(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _read_journal(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


class TestJournalCore(unittest.TestCase):
    """mup_file_journal 自身契约。"""

    def test_record_create_then_rollback_deletes_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = _write(root / "DATAFILES" / "a.tim", b"TIM")
            journal = fj.FileJournal(root / "files_journal.json")
            journal.record_create(target, owner="weather", root=root,
                                  digest=_digest(b"TIM"))
            report = journal.rollback()
            self.assertTrue(report["ok"], report)
            self.assertFalse(target.exists())
            self.assertEqual([item["path"] for item in report["removed"]],
                             [str(target)])
            self.assertEqual(report["removed"][0]["owner"], "weather")

    def test_record_replace_restores_original_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = _write(root / "DATAFILES" / "a.tim", b"OLD")
            journal = fj.FileJournal(root / "files_journal.json")
            entry = journal.record_replace(target, root / "backups", owner="weather",
                                           root=root, digest=_digest(b"NEW"))
            self.assertEqual(entry["action"], "replace")
            self.assertTrue(Path(entry["backup"]).is_file(), "原字节必须先备份")
            target.write_bytes(b"NEW")
            report = journal.rollback()
            self.assertTrue(report["ok"], report)
            self.assertEqual(target.read_bytes(), b"OLD")
            self.assertEqual(len(report["restored"]), 1)
            self.assertEqual(report["restored"][0]["prior_digest"], _digest(b"OLD"))

    def test_record_write_picks_action_by_existence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fresh = root / "new.bin"
            old = _write(root / "old.bin", b"OLD")
            journal = fj.FileJournal(root / "files_journal.json")
            self.assertEqual(journal.record_write(fresh, owner="x", root=root)["action"],
                             "create")
            self.assertEqual(journal.record_write(old, owner="x", root=root)["action"],
                             "replace")
            # 未显式给 backup_dir 时退到 journal 同目录 backups/
            backups = Path(journal.entries[1]["backup"]).parent
            self.assertEqual(backups.name, "backups")

    def test_external_modification_is_conflict_and_file_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = _write(root / "a.tim", b"MINE")
            journal = fj.FileJournal(root / "files_journal.json")
            journal.record_create(target, owner="weather", root=root,
                                  digest=_digest(b"MINE"))
            target.write_bytes(b"SOMEONE ELSE")
            report = journal.rollback()
            self.assertFalse(report["ok"], "冲突不得报成功")
            self.assertEqual(len(report["conflicts"]), 1)
            self.assertIn("外部修改", report["conflicts"][0]["detail"])
            self.assertTrue(target.is_file(), "被外部改过的文件绝不静默删除")
            self.assertEqual(target.read_bytes(), b"SOMEONE ELSE")

    def test_replace_conflict_keeps_externally_modified_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = _write(root / "a.json", b"OLD")
            journal = fj.FileJournal(root / "files_journal.json")
            journal.record_replace(target, root / "backups", owner="largepark",
                                   root=root, digest=_digest(b"NEW"))
            target.write_bytes(b"NEW")
            target.write_bytes(b"EDITED BY HAND")
            report = journal.rollback()
            self.assertFalse(report["ok"])
            self.assertEqual(len(report["conflicts"]), 1)
            self.assertEqual(target.read_bytes(), b"EDITED BY HAND")

    def test_second_rollback_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            created = _write(root / "new.bin", b"NEW")
            replaced = _write(root / "old.bin", b"OLD")
            journal = fj.FileJournal(root / "files_journal.json")
            journal.record_create(created, owner="x", root=root, digest=_digest(b"NEW"))
            journal.record_replace(replaced, root / "backups", owner="x", root=root,
                                   digest=_digest(b"NEW"))
            replaced.write_bytes(b"NEW")
            first = journal.rollback()
            self.assertTrue(first["ok"], first)
            self.assertFalse(created.exists())
            self.assertEqual(replaced.read_bytes(), b"OLD")
            second = journal.rollback()
            self.assertTrue(second["ok"], second)
            self.assertEqual(second["removed"], [])
            self.assertEqual(second["restored"], [])
            self.assertEqual([item["path"] for item in second["already_absent"]],
                             [str(created)])
            self.assertEqual([item["path"] for item in second["already_restored"]],
                             [str(replaced)])

    def test_completed_journal_refuses_new_records_and_skips_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = _write(root / "a.bin", b"NEW")
            journal = fj.FileJournal(root / "files_journal.json")
            journal.record_create(target, owner="x", root=root, digest=_digest(b"NEW"))
            journal.mark_completed()
            with self.assertRaises(fj.FileJournalError):
                journal.record_create(root / "b.bin", owner="x", root=root)
            report = journal.rollback()
            self.assertTrue(report["ok"])
            self.assertIn("completed", report["skipped"])
            self.assertTrue(target.is_file(), "成功完成的产物不该被一次误调清掉")

    def test_each_record_is_flushed_immediately(self):
        """Ctrl-C 打断时 journal 必须已经包含此前每条记录（截断的 journal 比没有更危险）。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = fj.FileJournal(root / "files_journal.json")
            for index in range(3):
                journal.record_create(root / ("f%d.bin" % index), owner="x", root=root)
                payload = _read_journal(journal.path)
                self.assertEqual(len(payload["entries"]), index + 1)
                self.assertEqual(payload["schema"], fj.SCHEMA)

    def test_corrupt_journal_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "files_journal.json"
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(fj.FileJournalError):
                fj.FileJournal(path)
            report = fj.rollback_journal(path)
            self.assertFalse(report["ok"])
            self.assertIn("JSON", report["error"])

            path.write_text(json.dumps({"schema": "other/v9", "entries": []}),
                            encoding="utf-8")
            with self.assertRaises(fj.FileJournalError):
                fj.FileJournal.load(path)

            path.write_text(json.dumps({"schema": fj.SCHEMA}), encoding="utf-8")
            with self.assertRaises(fj.FileJournalError):
                fj.FileJournal.load(path)

    def test_entry_missing_field_fails_closed(self):
        """缺 digest 之类字段不猜默认值：直接拒绝整份 journal。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = _write(root / "a.bin", b"X")
            path = root / "files_journal.json"
            entry = {"path": str(target), "root": str(root), "owner": "x",
                     "action": "create", "prior_digest": "", "backup": None}
            path.write_text(json.dumps({"schema": fj.SCHEMA, "entries": [entry]}),
                            encoding="utf-8")
            with self.assertRaises(fj.FileJournalError) as caught:
                fj.FileJournal.load(path)
            self.assertIn("digest", str(caught.exception))
            self.assertFalse(fj.rollback_journal(path)["ok"])
            self.assertTrue(target.is_file())

    def test_path_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            root.mkdir()
            outside = _write(Path(tmp) / "outside.bin", b"PRECIOUS")
            journal = fj.FileJournal(root / "files_journal.json")
            with self.assertRaises(fj.FileJournalError) as caught:
                journal.record_create(outside, owner="x", root=root)
            self.assertIn("越界", str(caught.exception))

            # 被改过的 journal（root 指到 work、path 指到外面）→ 载入即拒，文件不动
            path = root / "files_journal.json"
            path.write_text(json.dumps({
                "schema": fj.SCHEMA,
                "entries": [{"path": str(outside), "root": str(root), "owner": "x",
                             "action": "create", "digest": "", "prior_digest": "",
                             "backup": None}],
            }), encoding="utf-8")
            with self.assertRaises(fj.FileJournalError):
                fj.FileJournal.load(path)
            self.assertFalse(fj.rollback_journal(path)["ok"])
            self.assertEqual(outside.read_bytes(), b"PRECIOUS")

    def test_rollback_rechecks_escape_on_tampered_instance(self):
        """内存里被塞进越界条目时，回滚这一层还要再验一次（不只靠载入校验）。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            root.mkdir()
            outside = _write(Path(tmp) / "outside.bin", b"PRECIOUS")
            journal = fj.FileJournal(root / "files_journal.json")
            journal._entries.append({
                "path": str(outside), "root": str(root), "owner": "x",
                "action": "create", "digest": "", "prior_digest": "", "backup": None,
            })
            report = journal.rollback()
            self.assertFalse(report["ok"])
            self.assertEqual(len(report["failed"]), 1)
            self.assertIn("越界", report["failed"][0]["detail"])
            self.assertTrue(outside.is_file())

    def test_record_replace_requires_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = fj.FileJournal(root / "files_journal.json")
            with self.assertRaises(fj.FileJournalError):
                journal.record_replace(root / "nope.bin", root / "backups",
                                       owner="x", root=root)

    def test_replace_with_missing_backup_reports_failed_not_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = _write(root / "a.bin", b"OLD")
            journal = fj.FileJournal(root / "files_journal.json")
            entry = journal.record_replace(target, root / "backups", owner="x", root=root)
            Path(entry["backup"]).unlink()
            report = journal.rollback()
            self.assertFalse(report["ok"])
            self.assertEqual(len(report["failed"]), 1)
            self.assertIn("备份缺失", report["failed"][0]["detail"])
            self.assertTrue(target.is_file())

    def test_rollback_journal_missing_file_is_skipped_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = fj.rollback_journal(Path(tmp) / "absent.json")
            self.assertTrue(report["ok"])
            self.assertEqual(report["skipped"], "journal 不存在")

    def test_mark_journal_completed_reports_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = fj.FileJournal(root / "files_journal.json")
            journal.record_create(root / "a.bin", owner="x", root=root)
            report = fj.mark_journal_completed(journal.path)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["entries"], 1)
            self.assertTrue(fj.FileJournal.load(journal.path).completed)
            self.assertFalse(fj.mark_journal_completed(root / "absent.json")["ok"])


class TestWeatherWriterJournal(unittest.TestCase):
    """weather .tim：写盘前记录、失败按 journal 撤销、成功不越权收口。"""

    @staticmethod
    def _plan(tim_bytes=b"TIM", rel="DATAFILES\\CLIMATOLOGIES\\a.tim"):
        spec = w.MastSpec(name="塔A", latitude=46.3, longitude=129.7, elevation=101,
                          height=50.0)
        return w.WritePlan(
            spec, "c", "h", "s", "f", "t", "tsd", "ts", "fi",
            w.MatrixBlobs(), None, tim_bytes, "owner",
            datetime(2023, 1, 1), datetime(2023, 1, 2), "", "", rel)

    def test_verify_failure_rolls_back_db_and_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "out" / fj.DEFAULT_JOURNAL_NAME
            plan = self._plan()
            target = vault / plan.vault_rel_path
            failed = w.ImportResult(False, w.ImportCode.VERIFY, "mismatch")
            with mock.patch.object(w, "_prod_vault_root", return_value=None), \
                    mock.patch.object(w, "_run_sql", return_value=(True, "", "")) as run_sql, \
                    mock.patch.object(w, "_verify", return_value=failed):
                res = w.apply_plan(FAKE_DB, plan, vault, file_journal=journal_path)

            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.VERIFY)
            self.assertFalse(target.exists(), "校验失败后 .tim 不能留成孤儿")
            cleanup = res.data["file_journal"]
            self.assertTrue(cleanup["ok"], cleanup)
            self.assertEqual([item["path"] for item in cleanup["removed"]], [str(target)])
            self.assertEqual(cleanup["journal"], str(journal_path.resolve()))
            run_sql.assert_called_once()
            # 记录在写盘之前：journal 里有这条 create
            payload = _read_journal(journal_path)
            self.assertEqual(payload["entries"][0]["action"], "create")
            self.assertEqual(payload["entries"][0]["owner"], "weather")
            self.assertEqual(payload["entries"][0]["digest"], _digest(b"TIM"))

    def test_sql_failure_rolls_back_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "files_journal.json"
            plan = self._plan()
            target = vault / plan.vault_rel_path
            with mock.patch.object(w, "_prod_vault_root", return_value=None), \
                    mock.patch.object(w, "_run_sql", return_value=(False, "", "boom")), \
                    mock.patch.object(w, "_verify") as verify:
                res = w.apply_plan(FAKE_DB, plan, vault, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.DB_WRITE)
            verify.assert_not_called()
            self.assertFalse(target.exists())
            self.assertTrue(res.data["file_journal"]["ok"])

    def test_existing_tim_is_restored_to_original_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "files_journal.json"
            plan = self._plan()
            target = _write(vault / plan.vault_rel_path, b"OLD")
            failed = w.ImportResult(False, w.ImportCode.VERIFY, "mismatch")
            with mock.patch.object(w, "_prod_vault_root", return_value=None), \
                    mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                    mock.patch.object(w, "_verify", return_value=failed):
                res = w.apply_plan(FAKE_DB, plan, vault, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertEqual(target.read_bytes(), b"OLD", "被覆盖的旧 .tim 必须还原")
            payload = _read_journal(journal_path)
            self.assertEqual(payload["entries"][0]["action"], "replace")
            self.assertEqual(payload["entries"][0]["prior_digest"], _digest(b"OLD"))

    def test_success_leaves_journal_open_for_the_orchestrator(self):
        """写者不越权收口：编排器后续步骤失败时还要靠这份 journal 撤文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "files_journal.json"
            plan = self._plan()
            target = vault / plan.vault_rel_path
            ok = w.ImportResult(True, w.ImportCode.OK, "ok")
            with mock.patch.object(w, "_prod_vault_root", return_value=None), \
                    mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                    mock.patch.object(w, "_verify", return_value=ok):
                res = w.apply_plan(FAKE_DB, plan, vault, file_journal=journal_path)
            self.assertTrue(res.ok, res.message)
            self.assertTrue(target.is_file())
            self.assertFalse(fj.FileJournal.load(journal_path).completed,
                             "库函数不得自行 mark_completed")
            # 编排器回滚时仍能撤掉这份产物
            report = fj.rollback_journal(journal_path)
            self.assertTrue(report["ok"], report)
            self.assertFalse(target.exists())

    def test_derived_journal_is_finalized_by_the_cli_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "files_journal.json"
            plan = self._plan()
            journal = fj.FileJournal(journal_path)
            journal.record_create(vault / plan.vault_rel_path, owner="weather", root=vault)
            finalized = w._finalize_journal(journal_path)
            self.assertTrue(finalized["ok"], finalized)
            self.assertTrue(fj.FileJournal.load(journal_path).completed)
            self.assertIsNone(w._finalize_journal(None))


class TestTerrainWriterJournal(unittest.TestCase):
    """terrain .tif：copyfile 前记录；失败按 journal 撤销（此前无 apply_plan 覆盖）。"""

    @staticmethod
    def _plan(tmp: Path, tif_bytes=b"TIFF"):
        tif = _write(tmp / "src" / "dem.tif", tif_bytes)
        meta = t.GeoTiffMeta(
            path=tif, size_bytes=len(tif_bytes),
            md5=hashlib.md5(tif_bytes).digest(), width=4, height=4,
            bits_per_sample=32, sample_format=1, compression=1, is_tiled=False,
            epsg=32767,
        )
        spec = t.TerrainSpec(terrain_name="地形A")
        return t.WritePlan(
            spec=spec, meta=meta, file_id="fid", geodata_id="gid",
            display_name="fid.tif", vault_rel_path="DATAFILES\\TERRAIN\\fid.tif",
            footprint='{"type":"Polygon","coordinates":[]}', epsg=4531,
            owner_id="owner", sql="-- terrain", rollback_sql="-- rb",
        ), tif

    def test_verify_failure_deletes_copied_tif(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "out" / fj.DEFAULT_JOURNAL_NAME
            plan, tif = self._plan(Path(tmp))
            target = vault / plan.vault_rel_path
            failed = w.ImportResult(False, w.ImportCode.VERIFY, "mismatch")
            with mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                    mock.patch.object(t, "_verify", return_value=failed):
                res = t.apply_plan(FAKE_DB, plan, vault, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.VERIFY)
            self.assertFalse(target.exists())
            cleanup = res.data["file_journal"]
            self.assertTrue(cleanup["ok"], cleanup)
            self.assertEqual([item["path"] for item in cleanup["removed"]], [str(target)])
            payload = _read_journal(journal_path)
            self.assertEqual(payload["entries"][0]["owner"], "terrain")
            self.assertEqual(payload["entries"][0]["digest"], _digest(tif.read_bytes()))

    def test_sql_failure_deletes_copied_tif(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "files_journal.json"
            plan, _tif = self._plan(Path(tmp))
            target = vault / plan.vault_rel_path
            with mock.patch.object(w, "_run_sql", return_value=(False, "", "boom")), \
                    mock.patch.object(t, "_verify") as verify:
                res = t.apply_plan(FAKE_DB, plan, vault, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.DB_WRITE)
            verify.assert_not_called()
            self.assertFalse(target.exists())

    def test_copy_failure_reports_journal_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "files_journal.json"
            plan, _tif = self._plan(Path(tmp))
            with mock.patch.object(t.shutil, "copyfile", side_effect=OSError("disk full")), \
                    mock.patch.object(w, "_run_sql") as run_sql:
                res = t.apply_plan(FAKE_DB, plan, vault, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.DB_WRITE)
            run_sql.assert_not_called()
            self.assertTrue(res.data["file_journal"]["ok"])
            self.assertEqual(len(res.data["file_journal"]["already_absent"]), 1)

    def test_existing_target_conflicts_before_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "files_journal.json"
            plan, _tif = self._plan(Path(tmp))
            existing = _write(vault / plan.vault_rel_path, b"KEEP")
            with mock.patch.object(w, "_run_sql") as run_sql:
                res = t.apply_plan(FAKE_DB, plan, vault, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.CONFLICT)
            run_sql.assert_not_called()
            self.assertEqual(existing.read_bytes(), b"KEEP")
            self.assertFalse(journal_path.exists(), "没写盘就不该落 journal")

    def test_externally_modified_tif_is_kept_on_rollback(self):
        """校验函数把文件改掉再报失败：回滚必须报冲突、保留文件，不静默删。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "files_journal.json"
            plan, _tif = self._plan(Path(tmp))
            target = vault / plan.vault_rel_path

            def _mutate_then_fail(db, plan_, vault_root):
                target.write_bytes(b"EDITED")
                return w.ImportResult(False, w.ImportCode.VERIFY, "mismatch")

            with mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                    mock.patch.object(t, "_verify", side_effect=_mutate_then_fail):
                res = t.apply_plan(FAKE_DB, plan, vault, file_journal=journal_path)
            self.assertFalse(res.ok)
            cleanup = res.data["file_journal"]
            self.assertFalse(cleanup["ok"])
            self.assertEqual(len(cleanup["conflicts"]), 1)
            self.assertEqual(target.read_bytes(), b"EDITED")


class TestVaultExportJournal(unittest.TestCase):
    """export 五件套：copy2 前记录（新建 → 删除；覆盖 → 还原）。"""

    def test_copy_file_records_create_and_rollback_removes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "04-WT输出"
            src = _write(Path(tmp) / "src" / "x.wri", b"WRI")
            journal = fj.FileJournal(Path(tmp) / "files_journal.json")
            dst = ve._copy_file(str(src), str(root / "m1"), "x.wri",
                                file_journal=journal, root=root,
                                digest=_digest(b"WRI"))
            self.assertTrue(Path(dst).is_file())
            entry = journal.entries[0]
            self.assertEqual((entry["action"], entry["owner"]), ("create", "vault_export"))
            report = journal.rollback()
            self.assertTrue(report["ok"], report)
            self.assertFalse(Path(dst).exists())

    def test_copy_file_overwrite_restores_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "04-WT输出"
            src = _write(Path(tmp) / "src" / "x.wrp", b"NEW")
            old = _write(root / "m1" / "x.wrp", b"OLD")
            journal = fj.FileJournal(Path(tmp) / "files_journal.json")
            ve._copy_file(str(src), str(root / "m1"), "x.wrp",
                          file_journal=journal, root=root, digest=_digest(b"NEW"))
            self.assertEqual(old.read_bytes(), b"NEW")
            report = journal.rollback()
            self.assertTrue(report["ok"], report)
            self.assertEqual(old.read_bytes(), b"OLD")

    def test_journal_root_prefers_explicit_output_dir(self):
        self.assertEqual(ve._journal_root("/a/out", "/b/fallback"),
                         os.path.abspath("/a/out"))
        self.assertEqual(ve._journal_root(None, "/b/fallback"),
                         os.path.abspath("/b/fallback"))


class TestLargeParkWriterJournal(unittest.TestCase):
    """large-park 工作区 GeoJSON：本次新建才撤；覆盖要还原；既有孤儿不误删。"""

    def _plan(self, td: Path, *, prior):
        target = td / "vault" / "DATAFILES" / "LARGEPARK" / "f-1_largePark.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        if prior is not None:
            target.write_bytes(prior)
        source = _write(td / "poly.json", b"NEW")
        file_plan = lp.LargeParkFilePlan(
            file_id="f-1", source_path=source,
            rel_path=r"DATAFILES\LARGEPARK\f-1_largePark.json",
            target_path=target, size_bytes=3,
            sha256=hashlib.sha256(b"NEW").hexdigest(),
            md5_hex=hashlib.md5(b"NEW").hexdigest(),
        )
        plan = lp.LargeParkPlan(
            spec=lp.LargeParkSpec(db=FAKE_DB, analysis="1"),
            wra_id="a1", wra_name="综合1", synthesis_number=1, case_id="c1",
            action="UPDATE", lp_id="lp1", thrust_curve_id=None,
            thrust_curve_info=None, file_plan=file_plan,
            sql="-- test", rollback_sql="-- test",
        )
        return plan, target

    def test_verify_failure_rolls_back_sql_and_journal_file(self):
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=None)
            journal_path = Path(td) / "files_journal.json"
            with mock.patch.object(w, "_run_sql", return_value=(True, "", "")) as run_sql, \
                    mock.patch.object(lp, "_verify",
                                      return_value=w.ImportResult(
                                          False, w.ImportCode.VERIFY, "mismatch")):
                res = lp.apply_plan(FAKE_DB, plan, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertIn("已自动执行 SQL 回滚", res.message)
            self.assertEqual(
                run_sql.call_args_list,
                [mock.call(FAKE_DB, plan.sql, timeout=120),
                 mock.call(FAKE_DB, plan.rollback_sql)],
                "DB 回滚必须真的执行，而不是只在报文里说一句",
            )
            self.assertFalse(target.exists(), "本次新建的 GeoJSON 必须按 journal 删掉")
            payload = _read_journal(journal_path)
            self.assertEqual(payload["entries"][0]["owner"], "largepark")
            self.assertEqual(payload["entries"][0]["action"], "create")

    def test_replace_branch_restores_prior_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=b"OLD")
            journal_path = Path(td) / "files_journal.json"
            with mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                    mock.patch.object(lp, "_verify",
                                      return_value=w.ImportResult(
                                          False, w.ImportCode.VERIFY, "mismatch")):
                res = lp.apply_plan(FAKE_DB, plan, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertEqual(target.read_bytes(), b"OLD", "覆盖分支要还原旧字节")
            self.assertEqual(_read_journal(journal_path)["entries"][0]["action"], "replace")

    def test_success_records_journal_without_finalizing(self):
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=None)
            journal_path = Path(td) / "files_journal.json"
            with mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                    mock.patch.object(lp, "_verify",
                                      return_value=w.ImportResult(True, w.ImportCode.OK, "ok")):
                res = lp.apply_plan(FAKE_DB, plan, file_journal=journal_path)
            self.assertTrue(res.ok, res.message)
            self.assertEqual(res.data["file_journal"], str(journal_path))
            self.assertTrue(target.is_file())
            self.assertFalse(fj.FileJournal.load(journal_path).completed,
                             "写者不越权收口（编排器统一 mark_completed）")

    def test_unrecorded_orphan_in_workspace_is_not_deleted(self):
        """既有孤儿文件不在本次 journal 里：回滚不许碰它（清理单独授权）。"""
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=None)
            orphan = _write(Path(td) / "vault" / "DATAFILES" / "LARGEPARK"
                            / "448afedc_largePark.json", b"OLD ORPHAN")
            journal_path = Path(td) / "files_journal.json"
            with mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                    mock.patch.object(lp, "_verify",
                                      return_value=w.ImportResult(
                                          False, w.ImportCode.VERIFY, "mismatch")):
                res = lp.apply_plan(FAKE_DB, plan, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertFalse(target.exists())
            self.assertEqual(orphan.read_bytes(), b"OLD ORPHAN")

    def test_externally_modified_geojson_is_kept(self):
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=None)
            journal_path = Path(td) / "files_journal.json"

            def _mutate_then_fail(db, plan_):
                target.write_bytes(b"EDITED")
                return w.ImportResult(False, w.ImportCode.VERIFY, "mismatch")

            with mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                    mock.patch.object(lp, "_verify", side_effect=_mutate_then_fail):
                res = lp.apply_plan(FAKE_DB, plan, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertIn("文件 journal 撤销未完成", res.message)
            self.assertEqual(target.read_bytes(), b"EDITED")


class TestExcelOrchestratorJournal(unittest.TestCase):
    """编排器：manifest 带 journal、run_rollback 先库后文件、成功才收口。"""

    @staticmethod
    def _manifest(tmp: Path, *, sql_ok=True, journal_path=None, sheet="large-park"):
        sql_path = tmp / "rollback.sql"
        sql_path.write_text("DELETE FROM dbo.X;", encoding="utf-8")
        item = {"order": 1, "sheet": sheet, "section": sheet, "mode": "apply",
                "db": "MUPLocalDb_x_verify", "sql_path": str(sql_path),
                "exists": True, "interface_ok": True, "auto_rollback": None}
        if journal_path is not None:
            item["file_journal"] = str(journal_path)
        report = {"ok": False, "mode": "apply", "db": "MUPLocalDb_x_verify",
                  "excel": "x.xlsx", "errors": [], "warnings": [], "steps": [],
                  "stopped": "步骤失败", "rollback_plan": [item], "rollback_gaps": []}
        path = tmp / "excel_build_manifest.json"
        path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        return path, report

    def test_rollback_sequence_carries_file_journal(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            journal_path = tmp / "files_journal.json"
            _path, report = self._manifest(tmp, journal_path=journal_path)
            segments, gaps = eb.rollback_sequence(report)
            self.assertEqual(gaps, [])
            self.assertEqual(segments[0]["file_journal"], str(journal_path))

    def test_run_rollback_undoes_files_after_sql(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = _write(tmp / "workspace" / "f-1_largePark.json", b"NEW")
            journal = fj.FileJournal(tmp / "files_journal.json")
            journal.record_create(target, owner="largepark", root=tmp / "workspace",
                                  digest=_digest(b"NEW"))
            manifest, _report = self._manifest(tmp, journal_path=journal.path)

            seen = []

            def _sql_runner(db, sql):
                seen.append(sql)
                # 库还没回滚时文件必须还在（先库后文件）
                self.assertTrue(target.is_file(), "文件不能在 SQL 回滚前就被删掉")
                return {"ok": True, "exit_code": 0, "message": ""}

            result = eb.run_rollback(manifest, sql_runner=_sql_runner)
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(seen), 1)
            segment = result["segments"][0]
            self.assertEqual(segment["file_journal"], str(journal.path))
            self.assertTrue(segment["file_journal_rollback"]["ok"])
            self.assertEqual(
                [item["path"] for item in segment["file_journal_rollback"]["removed"]],
                [str(target)])
            self.assertFalse(target.exists())

    def test_run_rollback_keeps_files_when_sql_fails(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = _write(tmp / "workspace" / "f-1_largePark.json", b"NEW")
            journal = fj.FileJournal(tmp / "files_journal.json")
            journal.record_create(target, owner="largepark", root=tmp / "workspace",
                                  digest=_digest(b"NEW"))
            manifest, _report = self._manifest(tmp, journal_path=journal.path)
            result = eb.run_rollback(manifest, sql_runner=lambda db, sql: {
                "ok": False, "exit_code": 1, "message": "boom"})
            self.assertFalse(result["ok"])
            self.assertTrue(target.is_file(), "SQL 回滚失败时文件原地保留，人工还能对得上库")
            self.assertNotIn("file_journal_rollback", result["segments"][0])

    def test_run_rollback_reports_conflict_without_claiming_success(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = _write(tmp / "workspace" / "f-1_largePark.json", b"NEW")
            journal = fj.FileJournal(tmp / "files_journal.json")
            journal.record_create(target, owner="largepark", root=tmp / "workspace",
                                  digest=_digest(b"NEW"))
            target.write_bytes(b"EDITED")
            manifest, _report = self._manifest(tmp, journal_path=journal.path)
            result = eb.run_rollback(
                manifest, sql_runner=lambda db, sql: {"ok": True, "exit_code": 0,
                                                      "message": ""})
            self.assertFalse(result["ok"], "冲突必须让整体 ok=false")
            segment = result["segments"][0]
            self.assertEqual(segment["status"], "failed")
            self.assertEqual(len(segment["file_journal_rollback"]["conflicts"]), 1)
            self.assertTrue(any("文件 journal 撤销未完成" in err for err in result["errors"]),
                            result["errors"])
            self.assertEqual(target.read_bytes(), b"EDITED")

    def test_finalize_marks_completed_only_on_success(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = _write(tmp / "workspace" / "a.json", b"NEW")
            done = fj.FileJournal(tmp / "done.json")
            done.record_create(target, owner="largepark", root=tmp / "workspace",
                               digest=_digest(b"NEW"))
            pending = fj.FileJournal(tmp / "pending.json")
            pending.record_create(tmp / "workspace" / "b.json", owner="largepark",
                                  root=tmp / "workspace")

            report = eb._finalize_file_journals([done.path, tmp / "absent.json"], True)
            self.assertTrue(report[0]["ok"], report)
            self.assertTrue(report[0]["completed"])
            self.assertTrue(fj.FileJournal.load(done.path).completed)
            self.assertEqual(report[1]["skipped"], "journal 未生成（本次未写盘）")

            report = eb._finalize_file_journals([pending.path], False)
            self.assertTrue(report[0]["ok"])
            self.assertIn("rollback-manifest", report[0]["skipped"])
            self.assertFalse(fj.FileJournal.load(pending.path).completed,
                             "链失败时不许收口，否则级联回滚撤不掉文件")


if __name__ == "__main__":
    unittest.main()
