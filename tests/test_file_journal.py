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
import subprocess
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
import mup_offline_export as moe
import mup_roughness_import as r
import mup_terrain_import as t
import mup_vault_export as ve
import mup_vault_write as mvw
import mup_weather_import as w
import export_s7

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
            self.assertEqual(journal.record_write(fresh, owner="x", root=root,
                                                  digest=_digest(b"NEW"))["action"],
                             "create")
            self.assertEqual(journal.record_write(old, owner="x", root=root,
                                                  digest=_digest(b"NEW"))["action"],
                             "replace")
            # 默认备份目录必须与目标同根，备份才能通过 journal 的 root 护栏。
            backups = Path(journal.entries[1]["backup"]).parent
            self.assertEqual(backups.name, ".mup_file_journal_backups")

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
            with self.assertRaises(fj.FileJournalError) as caught:
                journal.record_create(root / "b.bin", owner="x", root=root,
                                      digest=_digest(b"NEW"))
            self.assertIn("--file-journal", str(caught.exception),
                          "completed journal 复跑要把人指到新的 --file-journal 路径")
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
                journal.record_create(root / ("f%d.bin" % index), owner="x", root=root,
                                      digest=_digest(b"NEW"))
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
                journal.record_create(outside, owner="x", root=root,
                                      digest=_digest(b"PRECIOUS"))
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
                "action": "create", "digest": _digest(b"PRECIOUS"),
                "prior_digest": "", "backup": None, "backup_digest": "",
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
                                       owner="x", root=root, digest=_digest(b"NEW"))

    def test_replace_with_missing_backup_reports_failed_not_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = _write(root / "a.bin", b"OLD")
            journal = fj.FileJournal(root / "files_journal.json")
            entry = journal.record_replace(target, root / "backups", owner="x", root=root,
                                           digest=_digest(b"NEW"))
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
            journal.record_create(root / "a.bin", owner="x", root=root,
                                  digest=_digest(b""))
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
            # P2-12：journal 只覆盖 vault .tim；freq/pct 中间产物必须如实列为未记录。
            self.assertIn("unjournaled_writes", res.data)
            self.assertIn("freq", res.data["file_journal_scope"]["unjournaled_writes"][0])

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
            journal.record_create(vault / plan.vault_rel_path, owner="weather", root=vault,
                                  digest=_digest(b"TIM"))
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

    def test_skip_existing_uses_identical_file_without_upload(self):
        """on_existing=skip：内容一致时不上传、不写 journal，仍登记并校验。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            plan, tif = self._plan(Path(tmp))
            existing = _write(vault / plan.vault_rel_path, tif.read_bytes())
            before = existing.stat().st_mtime_ns
            ok = w.ImportResult(True, w.ImportCode.OK, "verify ok")
            with mock.patch.object(t.shutil, "copyfile",
                                   side_effect=AssertionError("skip 不得上传")), \
                    mock.patch.object(w, "_run_sql", return_value=(True, "", "")) as run_sql, \
                    mock.patch.object(t, "_verify", return_value=ok):
                res = t.apply_plan(FAKE_DB, plan, vault, on_existing="skip")
            self.assertTrue(res.ok, res.message)
            self.assertTrue(res.data.get("upload_skipped"))
            run_sql.assert_called_once()
            self.assertEqual(existing.read_bytes(), tif.read_bytes())
            self.assertEqual(existing.stat().st_mtime_ns, before)

    def test_skip_existing_rejects_size_mismatch_before_sql(self):
        """skip 不是无条件放行：既有文件与源大小不一致 → CONFLICT，不写库不删文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            plan, _tif = self._plan(Path(tmp))
            existing = _write(vault / plan.vault_rel_path, b"DIFFERENT-BYTES")
            with mock.patch.object(w, "_run_sql") as run_sql:
                res = t.apply_plan(FAKE_DB, plan, vault, on_existing="skip")
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.CONFLICT)
            self.assertIn("不能跳过上传", res.message)
            run_sql.assert_not_called()
            self.assertEqual(existing.read_bytes(), b"DIFFERENT-BYTES")

    def test_replace_existing_requires_journal(self):
        """replace 没有 journal 一律拒绝：否则旧字节无法还原。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            plan, _tif = self._plan(Path(tmp))
            existing = _write(vault / plan.vault_rel_path, b"KEEP")
            with mock.patch.object(w, "_run_sql") as run_sql:
                res = t.apply_plan(FAKE_DB, plan, vault, on_existing="replace")
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.DB_GUARD)
            self.assertIn("文件 journal", res.message)
            run_sql.assert_not_called()
            self.assertEqual(existing.read_bytes(), b"KEEP")

    def test_replace_existing_restores_prior_bytes_on_sql_failure(self):
        """replace + journal：写库失败 → journal 撤销把旧字节原样放回。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "files_journal.json"
            plan, tif = self._plan(Path(tmp))
            existing = _write(vault / plan.vault_rel_path, b"OLD-BYTES")
            with mock.patch.object(w, "_run_sql", return_value=(False, "", "boom")):
                res = t.apply_plan(FAKE_DB, plan, vault,
                                   file_journal=journal_path, on_existing="replace")
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.DB_WRITE)
            self.assertEqual(existing.read_bytes(), b"OLD-BYTES")
            cleanup = res.data["file_journal"]
            self.assertTrue(cleanup["ok"], cleanup)
            payload = _read_journal(journal_path)
            self.assertEqual(payload["entries"][0]["action"], "replace")
            self.assertEqual(payload["entries"][0]["digest"], _digest(tif.read_bytes()))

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


class TestRoughnessRegisterOnExisting(unittest.TestCase):
    """粗糙度登记（复制模式）：on_existing 与 terrain 同口径。"""

    @staticmethod
    def _plan(tmp: Path, payload=b"TIF8"):
        src = _write(tmp / "src" / "rough.tif", payload)
        return r.RegisterPlan(
            spec=r.RegisterSpec(file_path=src), file_id="f", geodata_id="g",
            display_name="rough.tif", title="粗糙度A",
            vault_rel_path="DATAFILES\\ROUGHNESS\\rough.tif", footprint="{}",
            epsg=4531, file_extension=3, owner_id="o",
            size_bytes=len(payload), md5=hashlib.md5(payload).digest(),
            source_path=src, sql="-- rough", rollback_sql="-- rb",
            copy_file=True), src

    def test_skip_existing_identical_file_no_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            plan, src = self._plan(Path(tmp))
            existing = _write(vault / plan.vault_rel_path, src.read_bytes())
            ok = w.ImportResult(True, w.ImportCode.OK, "verify ok")
            with mock.patch.object(r.shutil, "copyfile",
                                   side_effect=AssertionError("skip 不得上传")), \
                    mock.patch.object(w, "_run_sql", return_value=(True, "", "")) as run_sql, \
                    mock.patch.object(r, "_verify_register", return_value=ok):
                res = r.apply_register_plan(FAKE_DB, plan, vault, on_existing="skip")
            self.assertTrue(res.ok, res.message)
            self.assertTrue(res.data.get("upload_skipped"))
            run_sql.assert_called_once()
            self.assertEqual(existing.read_bytes(), src.read_bytes())

    def test_skip_existing_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            plan, _src = self._plan(Path(tmp))
            existing = _write(vault / plan.vault_rel_path, b"OTHER")
            with mock.patch.object(w, "_run_sql") as run_sql:
                res = r.apply_register_plan(FAKE_DB, plan, vault, on_existing="skip")
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.CONFLICT)
            run_sql.assert_not_called()
            self.assertEqual(existing.read_bytes(), b"OTHER")

    def test_replace_restores_prior_bytes_on_sql_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            journal_path = Path(tmp) / "files_journal.json"
            plan, _src = self._plan(Path(tmp))
            existing = _write(vault / plan.vault_rel_path, b"PRIOR")
            with mock.patch.object(w, "_run_sql", return_value=(False, "", "boom")):
                res = r.apply_register_plan(
                    FAKE_DB, plan, vault, file_journal=journal_path,
                    on_existing="replace")
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.DB_WRITE)
            self.assertEqual(existing.read_bytes(), b"PRIOR")


class TestVaultProbeFile(unittest.TestCase):
    """mvw.probe_file：预检唯一口径（只读、不读内容、大小可比）。"""

    def test_absent_and_present_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            root.mkdir()
            backend = mvw.LocalVault(root)
            src = _write(Path(tmp) / "src" / "dem.tif", b"ABCD")
            rel = "DATAFILES\\OROGRAPHY\\dem.tif"
            absent = mvw.probe_file(backend, rel, src)
            self.assertFalse(absent["exists"])
            self.assertEqual(absent["source_size"], 4)
            self.assertIsNone(absent["size_matches"])
            _write(root / rel, b"ABCD")
            same = mvw.probe_file(backend, rel, src)
            self.assertTrue(same["exists"])
            self.assertTrue(same["size_matches"])
            _write(root / rel, b"ABCDE")
            different = mvw.probe_file(backend, rel, src)
            self.assertTrue(different["exists"])
            self.assertFalse(different["size_matches"])

    def test_missing_source_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = mvw.LocalVault(Path(tmp))
            with self.assertRaises(mvw.VaultWriteError):
                mvw.probe_file(backend, "x.tif", Path(tmp) / "nope.tif")

    def test_backend_failure_is_reported_not_raised(self):
        """后端连接/认证失败 → note["error"]，预检与写者都能结构化收口。

        回归（2026-11-25 内网）：probe_file 里裸调 backend.exists()，FTP 故障直接
        抛给调用方；terrain/roughness 编排层没有 except，CLI 带 traceback 退出，
        编排器只拿到空 message。
        """
        class _Boom:
            kind = "ftp"

            def uri_for(self, rel):
                return "ftp://user@host/" + str(rel)

            def exists(self, rel):
                raise mvw.VaultWriteError("FTP 存在性检查失败：<连接被拒>")

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "dem.tif"
            src.write_bytes(b"ABCD")
            note = mvw.probe_file(_Boom(), "DATAFILES\\OROGRAPHY\\dem.tif", src)
        self.assertFalse(note["exists"])
        self.assertIn("连接被拒", note["error"])
        self.assertIsNone(note["size_matches"])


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

    def _plan(self, td: Path, *, prior, filename="f-1_largePark.json"):
        target = td / "vault" / "DATAFILES" / "LARGEPARK" / filename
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

    def test_target_that_is_a_historical_orphan_is_replaced_then_restored(self):
        """P1-10：本次目标恰好等于历史孤儿文件名 → 走 replace，只能还原旧字节，不许删。

        孤儿（DB 无引用而留在工作区的 448afedc..._largePark.json）不在本次 journal 里；
        但当本次 plan 指名同一个文件时，它就是「本次覆盖的既有文件」，撤销语义是
        replace + 备份还原，而不是把它当本次新建产物删掉。
        """
        name = "448afedc-1111-2222-3333-444455556666_largePark.json"
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=b"OLD ORPHAN BYTES", filename=name)
            journal_path = Path(td) / "files_journal.json"
            with mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                    mock.patch.object(lp, "_verify",
                                      return_value=w.ImportResult(
                                          False, w.ImportCode.VERIFY, "mismatch")):
                res = lp.apply_plan(FAKE_DB, plan, file_journal=journal_path)
            self.assertFalse(res.ok)
            self.assertTrue(target.is_file(), "历史孤儿被本次覆盖后只能还原，不能删除")
            self.assertEqual(target.read_bytes(), b"OLD ORPHAN BYTES")
            entry = _read_journal(journal_path)["entries"][0]
            self.assertEqual(entry["action"], "replace")
            self.assertEqual(entry["prior_digest"], _digest(b"OLD ORPHAN BYTES"))
            self.assertTrue(Path(entry["backup"]).is_file())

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
                                  root=tmp / "workspace", digest=_digest(b"PENDING"))

            report = eb._finalize_file_journals([done.path, tmp / "absent.json"], True)
            self.assertTrue(report[0]["ok"], report)
            self.assertTrue(report[0]["completed"])
            self.assertTrue(fj.FileJournal.load(done.path).completed)
            self.assertEqual(report[1]["skipped"], "journal 未生成（本次未写盘）")

            report = eb._finalize_file_journals([pending.path], False)
            self.assertFalse(report[0]["ok"],
                             "链失败时未撤销的 journal 不得用 ok=True 粉饰")
            self.assertIn("pending_rollback", report[0])
            self.assertFalse(fj.FileJournal.load(pending.path).completed,
                             "链失败时不许收口，否则级联回滚撤不掉文件")

            # P0-2：自动回滚覆盖该 journal 后，收口报告跟随真实撤销结果。
            target = tmp / "workspace" / "b.json"
            target.write_bytes(b"PENDING")
            cleanup = fj.rollback_journal(pending.path)
            self.assertTrue(cleanup["ok"], cleanup)
            report = eb._finalize_file_journals(
                [pending.path], False,
                {"segments": [{"file_journal": str(pending.path),
                               "file_journal_rollback": cleanup}]})
            self.assertTrue(report[0]["ok"], report)
            self.assertTrue(report[0]["rolled_back"])
            self.assertFalse(target.exists())


# --- P0-4：离线导出五件套接 journal -----------------------------------------

class _StubWrp:
    """export_case 渲染桩：不读真实 Vault，渲染面给固定小载荷。"""

    def wind_turbine_labels(self):
        return ["W1"]

    def render_gui_text(self, labels):
        return "FREQ,PAYLOAD\n"

    def render_turbulence_gui_text(self, labels):
        return "TURB,PAYLOAD\n"

    def render_production_gui_text(self, labels, kind="with_wake"):
        return "PROD,PAYLOAD\n"


class _StubGateReport:
    identity_ok = True
    format_ok = True
    freshness_checked = False
    freshness_ok = True
    reasons: list = []

    def to_dict(self):
        return {"stub": True}


def _write_fake_workbooks(wrp, ctx, out_dir, prefix, include_iec=True):
    """构表桩：按真实命名写两份 xlsx，返回 role→path（include_iec=False 只写总表）。"""
    paths = {}
    for suffix, role, payload in (("", "synthesis", b"XLSX-SYN"),
                                  ("_IEC", "iec", b"XLSX-IEC")):
        if role == "iec" and not include_iec:
            continue
        path = Path(out_dir) / (prefix + suffix + ".xlsx")
        path.write_bytes(payload)
        paths[role] = path
    return paths


def _offline_stubs():
    return (
        mock.patch.object(moe.expander, "open_wrp", return_value=_StubWrp()),
        mock.patch.object(moe.expander, "verify_artifact", return_value=_StubGateReport()),
        mock.patch.object(moe.excel, "export_case", side_effect=_write_fake_workbooks),
    )


class TestOfflineExportJournal(unittest.TestCase):
    """P0-4：export_case 每次写盘前记录五件套 + manifest，可整批撤销。"""

    def _run(self, tmp: Path, out: Path, journal_path, *, overwrite=False):
        wrp = tmp / "junk_synthesis_2.wrp"
        wrp.write_bytes(b"NOT-A-REAL-WRP")
        patches = _offline_stubs()
        with patches[0], patches[1], patches[2]:
            return moe.export_case(out, wrp_path=wrp, synthesis=2, name="X",
                                   overwrite=overwrite,
                                   file_journal=journal_path, journal_root=out)

    def test_every_five_piece_and_manifest_is_recorded_then_removed(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = tmp / "out"
            journal_path = tmp / "files_journal.json"
            result = self._run(tmp, out, journal_path)

            entries = fj.FileJournal.load(journal_path).entries
            self.assertEqual(len(entries), 6, "五件套 + manifest 每条都要有记录")
            self.assertEqual({entry["owner"] for entry in entries}, {"offline_export"})
            self.assertEqual({entry["action"] for entry in entries}, {"create"})
            recorded = {os.path.normcase(os.path.abspath(entry["path"]))
                        for entry in entries}
            expected = {os.path.normcase(os.path.abspath(str(path)))
                        for path in result.files.values()}
            self.assertEqual(recorded, expected)
            for entry in entries:
                self.assertEqual(entry["digest"],
                                 _digest(Path(entry["path"]).read_bytes()),
                                 "journal digest 必须等于真正落盘的字节")

            report = fj.rollback_journal(journal_path)
            self.assertTrue(report["ok"], report)
            self.assertEqual(len(report["removed"]), 6)
            for path in result.files.values():
                self.assertFalse(Path(path).exists())

    def test_overwrite_existing_outputs_is_restored_on_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = tmp / "out"
            out.mkdir()
            names = moe.build_output_names("X", 2)
            old_freq = _write(out / names["frequency"], b"OLD-FREQ")
            old_manifest = _write(out / names["manifest"], b"OLD-MANIFEST")
            journal_path = tmp / "files_journal.json"
            self._run(tmp, out, journal_path, overwrite=True)

            actions = {Path(entry["path"]).name: entry["action"]
                       for entry in fj.FileJournal.load(journal_path).entries}
            self.assertEqual(actions[names["frequency"]], "replace")
            self.assertEqual(actions[names["manifest"]], "replace")
            self.assertNotEqual(old_freq.read_bytes(), b"OLD-FREQ")

            report = fj.rollback_journal(journal_path)
            self.assertTrue(report["ok"], report)
            self.assertEqual(old_freq.read_bytes(), b"OLD-FREQ")
            self.assertEqual(old_manifest.read_bytes(), b"OLD-MANIFEST")

    def test_journal_write_failure_refuses_all_targets(self):
        """journal 落不了盘 → 第一份 .txt 都不写（fail-closed 拒绝写目标）。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = tmp / "out"
            out.mkdir()
            blocker = tmp / "blocker"
            blocker.write_bytes(b"NOT-A-DIRECTORY")
            journal_path = blocker / "files_journal.json"
            wrp = tmp / "junk_synthesis_2.wrp"
            wrp.write_bytes(b"NOT-A-REAL-WRP")
            patches = _offline_stubs()
            with patches[0], patches[1], patches[2]:
                with self.assertRaises(moe.OfflineExportError) as caught:
                    moe.export_case(out, wrp_path=wrp, synthesis=2, name="X",
                                    file_journal=journal_path, journal_root=out)
            self.assertIn("导出中断", str(caught.exception))
            self.assertEqual(list(out.iterdir()), [], "journal 失败时不得留下半套产物")

    def test_corrupt_journal_fails_closed_before_any_write(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = tmp / "out"
            out.mkdir()
            journal_path = tmp / "files_journal.json"
            journal_path.write_text("{not json", encoding="utf-8")
            wrp = tmp / "junk_synthesis_2.wrp"
            wrp.write_bytes(b"NOT-A-REAL-WRP")
            with self.assertRaises(fj.FileJournalError):
                moe.export_case(out, wrp_path=wrp, synthesis=2, name="X",
                                file_journal=journal_path, journal_root=out)
            self.assertEqual(list(out.iterdir()), [])


# --- P0-3：S7 导出失败撤销 ---------------------------------------------------

class TestS7FailureJournalRollback(unittest.TestCase):
    """S7：整批失败无交付 → 按 journal 撤销；部分 case 已交付 → 保留并 ok=false。"""

    @staticmethod
    def _vault(tmp: Path, cases: dict) -> Path:
        vault = tmp / "vault"
        syn = vault / "SYNTHESIS_FILES"
        syn.mkdir(parents=True)
        for n, suffixes in cases.items():
            for suffix in suffixes:
                (syn / ("JournalSite_synthesis_%d.%s" % (n, suffix))).write_text(
                    "payload-%s" % suffix, encoding="utf-8")
        return vault

    def test_partial_delivery_is_retained_and_reported_ok_false(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            vault = self._vault(tmp, {1: ("wri",), 2: ("wri", "wrp")})
            out = tmp / "04-WT输出"
            res = export_s7.run_export_s7(
                site="JournalSite",
                param_table=[{"stepMode": "create", "synthesisName": "综合1",
                              "wohler": "1"},
                             {"stepMode": "copy", "synthesisName": "综合2",
                              "wohler": "4"}],
                output_dir=str(out), vault_root=str(vault), copy=True)

            self.assertEqual(res["outcome"], "failed")
            rollback = res["file_journal_rollback"]
            self.assertIsNotNone(rollback, "S7 失败必须给出结构化撤销结果")
            self.assertFalse(rollback["ok"])
            self.assertIn("保留部分交付", rollback.get("skipped", ""))
            self.assertTrue(res["retained_files"])
            for path in res["retained_files"]:
                self.assertTrue(Path(path).is_file(), "已交付 case 的文件不得被撤掉")
            self.assertTrue((out / "m4" / "JournalSite_synthesis_2.wri").is_file())
            self.assertFalse(fj.FileJournal.load(res["file_journal"]).completed,
                             "失败时不得收口 journal")

    def test_pipeline_exception_rolls_back_all_copied_files(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            vault = self._vault(tmp, {1: ("wri", "wrp", "wrt")})
            out = tmp / "04-WT输出"
            with mock.patch.object(ve, "validate_manifest_safety",
                                   side_effect=RuntimeError("unsafe manifest")):
                res = export_s7.run_export_s7(
                    site="JournalSite",
                    param_table=[{"stepMode": "create", "synthesisName": "综合1",
                                  "wohler": "1"}],
                    output_dir=str(out), vault_root=str(vault), copy=True)

            self.assertEqual(res["outcome"], "failed")
            self.assertIn("unsafe manifest", res["failure_reason"])
            rollback = res["file_journal_rollback"]
            self.assertTrue(rollback["ok"], rollback)
            self.assertEqual(res["retained_files"], [])
            self.assertGreater(len(rollback["removed"]), 0,
                               "整批失败必须真的删掉本次复制的文件")
            for item in rollback["removed"]:
                self.assertFalse(Path(item["path"]).exists())


# --- P0-2：Excel 链失败自动回滚 ---------------------------------------------

_HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}
_SAMPLE_SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]
_SAMPLE_PROJECT = ["PROJ_P3", "private", 39.9042, 116.4074, False]
_SAMPLE_TERRAIN = ["样例站", "NASADEM30m", None, None, None, None, None, None, None,
                   None, None, None, None, None, None]
_SAMPLE_WEATHER = ["M1", None, "testMESO", None, None, None, 80.0, 39.9, 116.4, 50.0,
                   "private", None, None]


def _write_chain_book(sheets: dict) -> Path:
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, rows in sheets.items():
        ws = book.create_sheet(title=sheet)
        ws.append(_HEADERS[sheet])
        for row in rows:
            ws.append(row)
    path = Path(tempfile.mkdtemp()) / "chain.xlsx"
    book.save(path)
    return path


def _chain_rows(db, sql):
    return [["1"]]


def _chain_runner(calls, *, fail_sheet="", journal_sheet=""):
    """假接口：写 rollback.sql；journal_sheet 先落一份文件 journal（模拟写后失败）。"""

    def _runner(script, command, work_dir):
        calls.append((script, list(command), Path(work_dir)))
        sheet = next((name for name in eb.SHEET_ORDER if name in script), "")
        work_dir.mkdir(parents=True, exist_ok=True)
        if journal_sheet and sheet == journal_sheet and "--file-journal" in command:
            journal_path = command[command.index("--file-journal") + 1]
            journal = fj.FileJournal(journal_path)
            target = Path(journal_path).parent / "written.json"
            journal.record_create(target, owner="weather",
                                  root=Path(journal_path).parent,
                                  digest=_digest(b"NEW"))
            target.write_bytes(b"NEW")
        if fail_sheet and sheet == fail_sheet:
            return {"exit_code": 3, "ok": False, "message": "接口内部失败（桩）",
                    "code": "verify", "issues": [], "data": {}}
        (work_dir / "rollback.sql").write_text(
            "SET NOCOUNT ON;\n-- rollback of %s\nDELETE x;\n" % sheet,
            encoding="utf-8")
        return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                "code": "ok", "issues": [], "data": {}}

    return _runner


class TestExcelChainAutoRollback(unittest.TestCase):
    """P0-2：链失败自动按逆序回滚 DB（SQL）与文件（journal），结果结构化。"""

    def test_failed_chain_auto_rolls_back_applied_segments(self):
        calls = []
        seen = []
        book = _write_chain_book({"project": [_SAMPLE_PROJECT],
                                  "site": [_SAMPLE_SITE],
                                  "weather": [_SAMPLE_WEATHER]})
        report = eb.run_chain(
            book, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_chain_rows,
            runner=_chain_runner(calls, fail_sheet="weather"),
            sql_runner=lambda db, sql: (seen.append(sql),
                                        {"ok": True, "exit_code": 0, "message": ""})[1])
        self.assertFalse(report["ok"])
        summary = report["rollback_summary"]
        self.assertTrue(summary["ok"], summary)
        self.assertEqual([segment["sheet"] for segment in summary["segments"]],
                         ["site", "project"], "逆序执行：后建的先撤")
        self.assertEqual(len(seen), 2)
        self.assertIn("rollback of site", seen[0])
        self.assertIn("rollback of project", seen[1])
        self.assertTrue(all(segment["status"] == "ok"
                            for segment in summary["segments"]), summary["segments"])

    def test_auto_rollback_removes_journaled_file_of_failed_step(self):
        calls = []
        book = _write_chain_book({"site": [_SAMPLE_SITE],
                                  "weather": [_SAMPLE_WEATHER]})
        report = eb.run_chain(
            book, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_chain_rows,
            runner=_chain_runner(calls, fail_sheet="weather",
                                 journal_sheet="weather"),
            sql_runner=lambda db, sql: {"ok": True, "exit_code": 0, "message": ""})
        self.assertFalse(report["ok"])
        weather_journal = next(item for item in report["file_journals"]
                               if item["exists"] and "weather" in item["journal"])
        self.assertTrue(weather_journal["ok"], weather_journal)
        self.assertTrue(weather_journal["rolled_back"])
        written = Path(weather_journal["journal"]).parent / "written.json"
        self.assertFalse(written.exists(), "失败步骤本次写的文件必须按 journal 撤掉")

    def test_prod_db_refused_before_any_write_and_never_rolls_back(self):
        """主库缺省硬拒（含自动回滚）：接口不起、SQL 不发。显式授权路径见
        tests/test_excel_build_prod.py::test_prod_failure_auto_rolls_back_under_same_authorization。"""
        book = _write_chain_book({"site": [_SAMPLE_SITE],
                                  "weather": [_SAMPLE_WEATHER]})
        calls = []
        report = eb.run_chain(
            book, "MUPLocalDb", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_chain_rows,
            runner=_chain_runner(calls, fail_sheet="weather"),
            sql_runner=lambda db, sql: (_ for _ in ()).throw(
                AssertionError("生产库默认拒绝时不得发任何 SQL")))
        self.assertFalse(report["ok"])
        self.assertEqual(report["failure_stage"], "input")
        self.assertIn("--danger-write-prod", report["stopped"])
        self.assertEqual(calls, [], "默认拒绝却执行了接口")


# --- P1-6：空 rollback.sql / 纯文件段 ---------------------------------------

def _dump_report(tmp: Path, report: dict) -> Path:
    path = tmp / "excel_build_manifest.json"
    path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return path


class TestRollbackFileOnlySegments(unittest.TestCase):
    """空 SQL 只跳过库动作，不跳过文件撤销；纯文件段不触发 sql_runner。"""

    def _report(self, tmp: Path, item: dict) -> dict:
        return {"ok": False, "mode": "apply", "db": "MUPLocalDb_x_verify",
                "errors": [], "warnings": [], "steps": [], "stopped": "步骤失败",
                "rollback_plan": [item], "rollback_gaps": []}

    def test_empty_sql_file_still_rolls_back_journal(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = _write(tmp / "vault" / "a.tim", b"TIM")
            journal = fj.FileJournal(tmp / "files_journal.json")
            journal.record_create(target, owner="weather", root=tmp / "vault",
                                  digest=_digest(b"TIM"))
            sql_path = tmp / "rollback.sql"
            sql_path.write_text("   \n", encoding="utf-8")
            report = self._report(tmp, {
                "order": 1, "sheet": "weather", "section": "weather",
                "mode": "apply", "db": "MUPLocalDb_x_verify",
                "sql_path": str(sql_path), "exists": True, "interface_ok": True,
                "file_journal": str(journal.path)})
            result = eb.run_rollback(
                _dump_report(tmp, report),
                sql_runner=lambda db, sql: (_ for _ in ()).throw(
                    AssertionError("空 rollback.sql 不该调用 sql_runner")))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["segments"][0]["status"], "empty")
            self.assertFalse(target.exists(), "库面为空不代表文件面可跳过")

    def test_pure_file_segment_runs_without_sql(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = _write(tmp / "04-WT输出" / "m1" / "a.txt", b"EXPORT")
            journal = fj.FileJournal(tmp / "export-1" / "files_journal.json")
            journal.record_create(target, owner="offline_export",
                                  root=tmp / "04-WT输出", digest=_digest(b"EXPORT"))
            report = self._report(tmp, {
                "order": 1, "sheet": "export-result", "section": "export_result",
                "mode": "apply", "db": "MUPLocalDb_x_verify", "sql_path": None,
                "exists": False, "interface_ok": True, "no_db_writes": True,
                "file_journal": str(journal.path)})
            segments, gaps = eb.rollback_sequence(report)
            self.assertEqual(len(segments), 1)
            self.assertTrue(segments[0]["file_only"])
            self.assertEqual(gaps, [])
            result = eb.run_rollback(
                _dump_report(tmp, report),
                sql_runner=lambda db, sql: (_ for _ in ()).throw(
                    AssertionError("纯文件段不该调用 sql_runner")))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["segments"][0]["status"], "ok")
            self.assertFalse(target.exists())

    def test_declared_but_missing_journal_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = _write(tmp / "vault" / "a.tim", b"KEEP")
            report = self._report(tmp, {
                "order": 1, "sheet": "weather", "section": "weather",
                "mode": "apply", "db": "MUPLocalDb_x_verify", "sql_path": None,
                "exists": False, "interface_ok": False,
                "file_journal": str(tmp / "absent.json")})
            result = eb.run_rollback(_dump_report(tmp, report),
                                     sql_runner=lambda db, sql: {"ok": True})
            self.assertFalse(result["ok"], "已声明的撤销面缺失必须 fail-closed")
            self.assertTrue(any("不存在" in err for err in result["errors"]),
                            result["errors"])
            self.assertEqual(target.read_bytes(), b"KEEP")

    def test_corrupt_journal_fails_closed_without_deleting(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = _write(tmp / "vault" / "a.tim", b"KEEP")
            journal_path = tmp / "files_journal.json"
            journal_path.write_text("{broken", encoding="utf-8")
            report = self._report(tmp, {
                "order": 1, "sheet": "weather", "section": "weather",
                "mode": "apply", "db": "MUPLocalDb_x_verify", "sql_path": None,
                "exists": False, "interface_ok": False,
                "file_journal": str(journal_path)})
            result = eb.run_rollback(_dump_report(tmp, report),
                                     sql_runner=lambda db, sql: {"ok": True})
            self.assertFalse(result["ok"])
            self.assertTrue(result["segments"][0]["file_journal_rollback"]["error"])
            self.assertEqual(target.read_bytes(), b"KEEP")


# --- P1-5：vault 五件套每个 copy 都进 journal --------------------------------

class TestVaultExportFivePieceJournal(unittest.TestCase):
    def test_every_copied_product_is_recorded_and_rolled_back(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            vault = tmp / "vault"
            syn = vault / "SYNTHESIS_FILES"
            syn.mkdir(parents=True)
            for suffix in ("wri", "wrp", "wrt"):
                (syn / ("JournalSite_synthesis_1.%s" % suffix)).write_text(
                    "payload-%s" % suffix, encoding="utf-8")
            out = tmp / "04-WT输出"
            journal_path = tmp / "files_journal.json"
            manifest = ve.export_by_manifest(
                [{"stepMode": "create", "synthesisName": "综合1", "wohler": "1"}],
                site="JournalSite", output_dir=str(out), vault_root=str(vault),
                copy=True, file_journal=journal_path, journal_root=str(out))

            copied = [item for case in manifest["cases"]
                      for item in (case.get("copied_files") or [])]
            self.assertGreaterEqual(len(copied), 3)
            entries = fj.FileJournal.load(journal_path).entries
            self.assertEqual(len(entries), len(copied),
                             "每个 copy 都必须有一条 journal 记录")
            by_path = {os.path.normcase(os.path.abspath(entry["path"])): entry
                       for entry in entries}
            for item in copied:
                entry = by_path[os.path.normcase(os.path.abspath(item["target"]))]
                self.assertEqual(entry["owner"], "vault_export")
                self.assertEqual(entry["action"], "create")
                self.assertEqual(entry["digest"], item["hash"])

            report = fj.rollback_journal(journal_path)
            self.assertTrue(report["ok"], report)
            for item in copied:
                self.assertFalse(Path(item["target"]).exists())


# --- P0-1：export-result journal 跨 run 隔离 ---------------------------------

_EXPORT_GUID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"


def _export_row_values(**kw):
    values = [None] * len(_HEADERS["export-result"])
    for key, value in kw.items():
        values[_HEADERS["export-result"].index(key)] = value
    return values


def _journaled_deliverables(job: dict, tag: str) -> None:
    """按 build_output_names 的口径写六件交付物；有 journal 时逐条先 record 后写。"""
    import mup_offline_export as moe

    names = moe.build_output_names(job["name"], int(job["synthesis"]))
    out = Path(job["output_dir"])
    out.mkdir(parents=True, exist_ok=True)
    root = job.get("journal_root") or out
    journal = fj.FileJournal(job["file_journal"]) if job.get("file_journal") else None
    outputs = []
    for role in ("frequency", "turbulence", "production", "synthesis", "iec"):
        payload = ("%s %s" % (tag, role)).encode("utf-8")
        target = out / names[role]
        if journal is not None:
            journal.record_write(target, owner="offline_export", root=root,
                                 digest=_digest(payload))
        target.write_bytes(payload)
        outputs.append({"role": role, "path": str(target), "name": names[role],
                        "size": len(payload), "sha256": _digest(payload)})
    manifest = json.dumps({"generator": "test-fake", "name": job["name"],
                           "synthesis": int(job["synthesis"]),
                           "case": job.get("case") or "",
                           "outputs": outputs}, ensure_ascii=False).encode("utf-8")
    target = out / names["manifest"]
    if journal is not None:
        journal.record_write(target, owner="offline_export", root=root,
                             digest=_digest(manifest))
    target.write_bytes(manifest)


def _journaled_export_runner(calls, tag="v1", fail=False):
    def _runner(job):
        calls.append(dict(job))
        _journaled_deliverables(job, tag)
        if fail:
            return {"ok": False, "exit_code": 5, "code": "export",
                    "message": "导出失败（桩）"}
        return {"ok": True, "exit_code": 0, "code": "export", "message": "已生成（桩）"}
    return _runner


def _ok_sql(db, sql):
    return {"ok": True, "exit_code": 0, "message": ""}


class TestExportResultRunIsolation(unittest.TestCase):
    """P0-1：成功链 journal 收口；同 out-dir 第二次失败不得删上一轮交付物。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def _book(self):
        row = _export_row_values(case=_EXPORT_GUID, synthesis=2,
                                 **{"output-dir": str(self.tmp / "case1"),
                                    "name": "DEMO"})
        return _write_chain_book({"site": [_SAMPLE_SITE], "export-result": [row]})

    def _run(self, book, runner, out_dir=None):
        return eb.run_chain(
            book, "MUPLocalDb_x_verify", apply=True,
            out_dir=out_dir or (self.tmp / "work"), query_rows=_chain_rows,
            runner=_chain_runner([]), export_runner=runner,
            case_resolver=lambda token, vault: (_EXPORT_GUID, "stub"),
            sql_runner=_ok_sql)

    def _export_journals(self, report):
        return [item for item in report["file_journals"]
                if item["exists"] and "export-" in item["journal"]]

    def test_successful_run_completes_export_journal(self):
        book = self._book()
        report = self._run(book, _journaled_export_runner([]))
        self.assertTrue(report["ok"], report["stopped"])
        journals = self._export_journals(report)
        self.assertEqual(len(journals), 1, report["file_journals"])
        self.assertTrue(journals[0].get("completed"), journals[0])
        path = Path(journals[0]["journal"])
        self.assertEqual(path.name, "files_journal-%s.json" % report["run_id"])
        self.assertTrue(fj.FileJournal.load(path).completed,
                        "成功链必须 mark_completed，否则下一轮会按旧记录误删")
        self.assertTrue((self.tmp / "case1").is_dir())
        self.assertTrue(list((self.tmp / "case1").glob("*.txt")))

    def test_second_run_failure_keeps_first_run_deliverables(self):
        import mup_offline_export as moe
        book = self._book()
        first = self._run(book, _journaled_export_runner([]), out_dir=self.tmp / "work1")
        self.assertTrue(first["ok"], first["stopped"])
        first_journal = Path(self._export_journals(first)[0]["journal"])
        names = moe.build_output_names("DEMO", 2)
        delivered = [self.tmp / "case1" / names[role]
                     for role in ("frequency", "turbulence", "production",
                                  "synthesis", "iec", "manifest")]
        for path in delivered:
            self.assertTrue(path.is_file(), path)

        second = self._run(book, _journaled_export_runner([], tag="v2", fail=True),
                           out_dir=self.tmp / "work2")
        self.assertFalse(second["ok"])
        second_journals = self._export_journals(second)
        self.assertEqual(len(second_journals), 1, second["file_journals"])
        self.assertNotEqual(second_journals[0]["journal"], str(first_journal),
                            "同一 out-dir 的第二次运行必须用新的 journal 文件名")
        self.assertTrue(second_journals[0].get("rolled_back"),
                        second_journals[0])
        for path in delivered:
            self.assertTrue(path.is_file(), "上一轮已交付产物不得被本轮回滚删除: %s" % path)
        self.assertEqual((self.tmp / "case1" / names["frequency"]).read_bytes(),
                         b"v1 frequency", "本轮覆盖必须按 journal 还原上一轮字节")
        self.assertTrue(fj.FileJournal.load(first_journal).completed)

    def test_rollback_manifest_skips_completed_run_journal(self):
        book = self._book()
        report = self._run(book, _journaled_export_runner([]))
        self.assertTrue(report["ok"], report["stopped"])
        import mup_offline_export as moe
        names = moe.build_output_names("DEMO", 2)
        delivered = [self.tmp / "case1" / names[role]
                     for role in ("frequency", "turbulence", "production",
                                  "synthesis", "iec", "manifest")]
        result = eb.run_rollback(_dump_report(self.tmp, report), sql_runner=_ok_sql)
        self.assertTrue(result["ok"], result)
        export_seg = next(seg for seg in result["segments"]
                          if seg["sheet"] == "export-result")
        self.assertTrue(export_seg["file_journal_rollback"].get("completed"))
        self.assertIn("completed", export_seg["file_journal_rollback"].get("skipped", ""))
        for path in delivered:
            self.assertTrue(path.is_file(), "completed journal 必须被跳过: %s" % path)


# --- P0-2：中断路径收口 ------------------------------------------------------

class TestChainInterruptJournal(unittest.TestCase):
    """Ctrl-C 落在接口/导出通道里：journal 必须进报告并按它撤销已写文件。"""

    def test_interrupt_rolls_back_journaled_file_and_reports_it(self):
        book = _write_chain_book({"site": [_SAMPLE_SITE],
                                  "weather": [_SAMPLE_WEATHER]})

        def _runner(script, command, work_dir):
            work_dir.mkdir(parents=True, exist_ok=True)
            if "weather" in script:
                journal_path = command[command.index("--file-journal") + 1]
                journal = fj.FileJournal(journal_path)
                target = Path(journal_path).parent / "partial.tim"
                journal.record_create(target, owner="weather",
                                      root=Path(journal_path).parent,
                                      digest=_digest(b"PARTIAL"))
                target.write_bytes(b"PARTIAL")
                (work_dir / "rollback.sql").write_text(
                    "-- rollback weather\n", encoding="utf-8")
                raise KeyboardInterrupt()
            (work_dir / "rollback.sql").write_text("-- rollback site\n",
                                                   encoding="utf-8")
            return {"exit_code": 0, "ok": True, "message": "ok", "code": "ok",
                    "issues": [], "data": {}}

        report = eb.run_chain(book, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_chain_rows, runner=_runner,
                              sql_runner=_ok_sql)
        self.assertTrue(report["interrupted"])
        item = next(i for i in report["rollback_plan"] if i["sheet"] == "weather")
        self.assertTrue(item["interrupted"])
        self.assertTrue(item.get("file_journal"))
        target = Path(item["file_journal"]).parent / "partial.tim"
        self.assertFalse(target.exists(), "中断调用已记录的写盘必须按 journal 撤销")
        journal_item = next(i for i in report["file_journals"]
                            if i["journal"] == item["file_journal"])
        self.assertTrue(journal_item.get("rolled_back"), journal_item)
        self.assertTrue(report["rollback_summary"]["ok"], report["rollback_summary"])

    def test_interrupt_export_journal_rolls_back_written_files(self):
        out = Path(tempfile.mkdtemp())
        row = _export_row_values(case=_EXPORT_GUID, synthesis=2,
                                 **{"output-dir": str(out / "case1"),
                                    "name": "DEMO"})
        book = _write_chain_book({"site": [_SAMPLE_SITE], "export-result": [row]})

        def _runner(job):
            _journaled_deliverables(job, "v1")
            raise KeyboardInterrupt()

        report = eb.run_chain(
            book, "MUPLocalDb_x_verify", apply=True, out_dir=out,
            query_rows=_chain_rows, runner=_chain_runner([]),
            export_runner=_runner,
            case_resolver=lambda token, vault: (_EXPORT_GUID, "stub"),
            sql_runner=_ok_sql)
        self.assertTrue(report["interrupted"])
        self.assertTrue(report["rollback_plan"], "中断导出必须留下撤销段")
        item = next(i for i in report["rollback_plan"]
                    if i["sheet"] == "export-result")
        self.assertTrue(item.get("file_journal"), item)
        self.assertTrue(item.get("no_db_writes"))
        leftovers = [p for p in (out / "case1").rglob("*") if p.is_file()]
        self.assertEqual(leftovers, [], "中断导出已记录的文件必须全部撤掉")
        journal_item = next(i for i in report["file_journals"]
                            if i["journal"] == item["file_journal"])
        self.assertTrue(journal_item.get("rolled_back"), journal_item)

    def test_in_flight_kept_until_rollback_entry_registered(self):
        """P1-1 窄窗口：runner 返回后、登记完成前被打断时，in_flight 必须仍在。"""
        out = Path(tempfile.mkdtemp())
        row = {"_row": 1, "case": _EXPORT_GUID, "synthesis": 2,
               "output-dir": str(out / "case1"), "name": "DEMO"}
        step = {"section": "export-result", "calls": [], "status": "running",
                "reason": ""}
        box = {"current": None}

        class _InterruptSink(list):
            def append(self, item):
                raise KeyboardInterrupt()

        def _runner(job):
            return {"ok": True, "exit_code": 0, "message": "ok"}

        with self.assertRaises(KeyboardInterrupt):
            eb._run_export_result_step(
                step, [row], db="MUPLocalDb_x_verify", apply=True,
                default_site="DEMO", base_dirs=[], vault_root=None,
                reader=None, output_probe="", call_index=0,
                export_runner=_runner,
                case_resolver=lambda token, vault: (_EXPORT_GUID, "direct"),
                out_dir=out, run_id="r1", file_journals=[],
                rollback_plan_sink=_InterruptSink(), in_flight_box=box)
        self.assertIsNotNone(box["current"], "登记窗口内 in_flight 不得提前清空")
        self.assertEqual(box["current"]["order"], 1)
        self.assertEqual(box["current"]["sheet"], "export-result")


# --- P1-1：写者已执行 DB 回滚时不得二次执行 rollback.sql --------------------

def _sql_file(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


class TestWriterSelfRollbackNotRepeated(unittest.TestCase):
    def test_run_rollback_skips_sql_already_executed_by_writer(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = _write(tmp / "vault" / "a.tif", b"TIF")
            journal = fj.FileJournal(tmp / "files_journal.json")
            journal.record_create(target, owner="terrain", root=tmp / "vault",
                                  digest=_digest(b"TIF"))
            site_sql = _sql_file(tmp / "site_rollback.sql",
                                 "-- rollback of site\nDELETE FROM Site;")
            terrain_sql = _sql_file(
                tmp / "terrain_rollback.sql",
                "-- rollback of terrain\nSET XACT_ABORT ON;\nINSERT old rows;\n")
            report = {"ok": False, "mode": "apply", "db": "MUPLocalDb_x_verify",
                      "errors": [], "warnings": [], "steps": [],
                      "stopped": "步骤 terrain 失败",
                      "rollback_gaps": [],
                      "rollback_plan": [
                          {"order": 1, "sheet": "site", "section": "project",
                           "mode": "apply", "db": "MUPLocalDb_x_verify",
                           "sql_path": str(site_sql), "exists": True,
                           "interface_ok": True},
                          {"order": 2, "sheet": "terrain", "section": "terrain",
                           "mode": "apply", "db": "MUPLocalDb_x_verify",
                           "sql_path": str(terrain_sql), "exists": True,
                           "interface_ok": False,
                           "sql_already_rolled_back": True,
                           "db_rollback_ok": True,
                           "file_journal": str(journal.path)}]}
            seen = []
            result = eb.run_rollback(
                _dump_report(tmp, report),
                sql_runner=lambda db, sql: (seen.append(sql) or
                                            {"ok": True, "exit_code": 0,
                                             "message": ""}))
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(seen), 1, "只该执行未自行回滚段落的 SQL")
            self.assertIn("rollback of site", seen[0])
            self.assertFalse(any("rollback of terrain" in sql for sql in seen))
            terrain_seg = next(seg for seg in result["segments"]
                               if seg["sheet"] == "terrain")
            self.assertTrue(terrain_seg["sql_already_rolled_back"])
            self.assertIn("跳过", terrain_seg["sql_skipped"])
            self.assertFalse(target.exists(), "SQL 跳过不代表文件面可以跳过")

    def test_writer_rollback_failure_is_reported_without_stopping(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            site_sql = _sql_file(tmp / "site_rollback.sql",
                                 "-- rollback of site\nDELETE FROM Site;")
            terrain_sql = _sql_file(tmp / "terrain_rollback.sql",
                                    "-- rollback of terrain\nINSERT old rows;\n")
            report = {"ok": False, "mode": "apply", "db": "MUPLocalDb_x_verify",
                      "errors": [], "warnings": [], "steps": [],
                      "stopped": "步骤 terrain 失败", "rollback_gaps": [],
                      "rollback_plan": [
                          {"order": 1, "sheet": "site", "section": "project",
                           "mode": "apply", "db": "MUPLocalDb_x_verify",
                           "sql_path": str(site_sql), "exists": True,
                           "interface_ok": True},
                          {"order": 2, "sheet": "terrain", "section": "terrain",
                           "mode": "apply", "db": "MUPLocalDb_x_verify",
                           "sql_path": str(terrain_sql), "exists": True,
                           "interface_ok": False,
                           "sql_already_rolled_back": True,
                           "db_rollback_ok": False}]}
            seen = []
            result = eb.run_rollback(
                _dump_report(tmp, report),
                sql_runner=lambda db, sql: (seen.append(sql) or
                                            {"ok": True, "exit_code": 0,
                                             "message": ""}))
            self.assertFalse(result["ok"], "写者回滚失败不得报清理成功")
            terrain_seg = next(seg for seg in result["segments"]
                               if seg["sheet"] == "terrain")
            self.assertEqual(terrain_seg["status"], "writer-rollback-failed")
            self.assertTrue(any("写者" in err for err in result["errors"]))
            self.assertEqual(len(seen), 1, "跳过写者段 SQL，但后续段仍须执行")
            self.assertIn("rollback of site", seen[0])

    def test_chain_keeps_writer_db_rollback_payload_and_skips_repeat(self):
        seen = []

        def _runner(script, command, work_dir):
            work_dir.mkdir(parents=True, exist_ok=True)
            if "terrain" in script:
                journal_path = command[command.index("--file-journal") + 1]
                journal = fj.FileJournal(journal_path)
                target = Path(journal_path).parent / "selfrolled.tif"
                journal.record_create(target, owner="terrain",
                                      root=Path(journal_path).parent,
                                      digest=_digest(b"TIF"))
                target.write_bytes(b"TIF")
                (work_dir / "rollback.sql").write_text(
                    "-- rollback of terrain\nSET XACT_ABORT ON;\nINSERT old rows;\n",
                    encoding="utf-8")
                return {"exit_code": 5, "ok": False,
                        "message": "写后校验失败（桩）", "code": "verify",
                        "issues": [],
                        "data": {"db_rollback": {"executed": True, "ok": True,
                                                 "stdout": "", "stderr": "",
                                                 "skipped": ""},
                                 "file_journal": {"ok": True}}}
            (work_dir / "rollback.sql").write_text(
                "-- rollback of %s\n" % script, encoding="utf-8")
            return {"exit_code": 0, "ok": True, "message": "ok", "code": "ok",
                    "issues": [], "data": {}}

        book = _write_chain_book({"site": [_SAMPLE_SITE],
                                  "terrain": [_SAMPLE_TERRAIN]})
        report = eb.run_chain(
            book, "MUPLocalDb_x_verify", apply=True,
            out_dir=Path(tempfile.mkdtemp()), query_rows=_chain_rows,
            runner=_runner,
            sql_runner=lambda db, sql: (seen.append(sql) or
                                        {"ok": True, "exit_code": 0,
                                         "message": ""}))
        self.assertFalse(report["ok"])
        item = next(i for i in report["rollback_plan"] if i["sheet"] == "terrain")
        self.assertTrue(item["sql_already_rolled_back"])
        terrain_step = next(s for s in report["steps"] if s["sheet"] == "terrain")
        call = terrain_step["calls"][0]
        # P2-5/P2-1：写者的 db_rollback / auto_rollback 负载必须原样保留，不再只剩 message。
        self.assertEqual(call["db_rollback"]["executed"], True)
        self.assertEqual(call["auto_rollback"]["executed"], True)
        self.assertFalse(any("rollback of terrain" in sql for sql in seen),
                         "写者已执行 DB 回滚，链级不得二次执行")
        self.assertTrue(any("rollback of" in sql and "terrain" not in sql
                            for sql in seen), "后续段落仍须执行")
        summary = report["rollback_summary"]
        self.assertTrue(summary["ok"], summary)
        terrain_seg = next(seg for seg in summary["segments"]
                           if seg["sheet"] == "terrain")
        self.assertTrue(terrain_seg["sql_already_rolled_back"])
        self.assertFalse((Path(item["file_journal"]).parent
                          / "selfrolled.tif").exists())


# --- P1-2：S7 journal 跨 run 隔离 -------------------------------------------

class TestS7RunIsolation(unittest.TestCase):
    """S7 默认 journal 按 run 隔离；共享 journal 只撤本次调用新增的条目。"""

    @staticmethod
    def _vault(tmp: Path, cases: dict) -> Path:
        vault = tmp / "vault"
        syn = vault / "SYNTHESIS_FILES"
        syn.mkdir(parents=True)
        for n, suffixes in cases.items():
            for suffix in suffixes:
                (syn / ("JournalSite_synthesis_%d.%s" % (n, suffix))).write_text(
                    "payload-%s" % suffix, encoding="utf-8")
        return vault

    _TABLE = [{"stepMode": "create", "synthesisName": "综合1", "wohler": "1"},
              {"stepMode": "copy", "synthesisName": "综合2", "wohler": "4"}]

    def test_success_completes_run_isolated_journal(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            vault = self._vault(tmp, {1: ("wri", "wrp", "wrt")})
            out = tmp / "04-WT输出"
            res = export_s7.run_export_s7(
                site="JournalSite",
                param_table=[{"stepMode": "create", "synthesisName": "综合1",
                              "wohler": "1"}],
                output_dir=str(out), vault_root=str(vault), copy=True)
            self.assertTrue(res["ok"], res["failure_reason"])
            journal = Path(res["file_journal"])
            self.assertNotEqual(journal.name, fj.DEFAULT_JOURNAL_NAME,
                                "默认 journal 不得固定复用同一文件名")
            self.assertTrue(journal.name.startswith("files_journal-"))
            self.assertEqual(res["file_journal_start_index"], 0)
            self.assertTrue(fj.FileJournal.load(journal).completed,
                            "成功导出必须 mark_completed（否则下一轮会按旧记录误删）")

    def test_second_run_failure_keeps_first_run_delivered_files(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            vault = self._vault(tmp, {1: ("wri",), 2: ("wri", "wrp")})
            out = tmp / "04-WT输出"
            first = export_s7.run_export_s7(
                site="JournalSite", param_table=self._TABLE,
                output_dir=str(out), vault_root=str(vault), copy=True)
            self.assertEqual(first["outcome"], "failed")
            retained = list(first["retained_files"])
            self.assertTrue(retained)
            first_journal = first["file_journal"]

            with mock.patch.object(ve, "validate_manifest_safety",
                                   side_effect=RuntimeError("boom")):
                second = export_s7.run_export_s7(
                    site="JournalSite", param_table=self._TABLE,
                    output_dir=str(out), vault_root=str(vault), copy=True)
            self.assertEqual(second["outcome"], "failed")
            self.assertNotEqual(second["file_journal"], first_journal,
                                "同目录的第二次运行必须派生新的 journal 文件")
            self.assertEqual(second["file_journal_start_index"], 0)
            for path in retained:
                self.assertTrue(Path(path).is_file(),
                                "上一轮部分交付的文件不得被本轮整批撤销: %s" % path)
            self.assertTrue((out / "m4" / "JournalSite_synthesis_2.wri").is_file())
            self.assertTrue((out / "m4" / "JournalSite_synthesis_2.wrp").is_file())

    def test_shared_journal_only_rolls_back_this_run_entries(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            vault = self._vault(tmp, {1: ("wri",), 2: ("wri", "wrp")})
            out = tmp / "04-WT输出"
            shared = tmp / "shared_journal.json"
            first = export_s7.run_export_s7(
                site="JournalSite", param_table=self._TABLE,
                output_dir=str(out), vault_root=str(vault), copy=True,
                file_journal=shared)
            self.assertEqual(first["outcome"], "failed")
            before = fj.FileJournal.load(shared).entries
            self.assertTrue(first["retained_files"])

            with mock.patch.object(ve, "validate_manifest_safety",
                                   side_effect=RuntimeError("boom")):
                second = export_s7.run_export_s7(
                    site="JournalSite", param_table=self._TABLE,
                    output_dir=str(out), vault_root=str(vault), copy=True,
                    file_journal=shared)
            self.assertEqual(second["outcome"], "failed")
            self.assertEqual(second["file_journal_start_index"], len(before))
            after = fj.FileJournal.load(shared).entries
            self.assertEqual(after[:len(before)], before,
                             "共享 journal 里上一轮（别人）的条目必须原样保留")
            for path in first["retained_files"]:
                self.assertTrue(Path(path).is_file(),
                                "共享 journal 回滚不得撤掉本次调用之前的条目")


# --- P2-5：journal 硬化测试补强 ---------------------------------------------

class TestJournalHardening(unittest.TestCase):
    def test_tampered_backup_digest_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = _write(root / "a.bin", b"OLD")
            journal = fj.FileJournal(root / "files_journal.json")
            journal.record_replace(target, root / "backups", owner="x",
                                   root=root, digest=_digest(b"NEW"))
            backup = Path(journal.entries[0]["backup"])
            backup.write_bytes(b"TAMPERED")
            target.write_bytes(b"NEW")
            report = journal.rollback()
            self.assertFalse(report["ok"])
            self.assertEqual(len(report["failed"]), 1)
            self.assertIn("备份字节", report["failed"][0]["detail"])
            self.assertEqual(target.read_bytes(), b"NEW", "备份不可信时不得覆盖目标")

    def test_tampered_journal_backup_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "root"
            root.mkdir()
            target = _write(root / "a.bin", b"OLD")
            journal = fj.FileJournal(tmp / "j.json")
            entry = journal.record_replace(target, root / ".bk", owner="x",
                                           root=root, digest=_digest(b"NEW"))
            entry["backup"] = str(_write(tmp / "outside.bin", b"OLD"))
            bad = tmp / "bad.json"
            bad.write_text(json.dumps({"schema": fj.SCHEMA, "entries": [entry]}),
                           encoding="utf-8")
            with self.assertRaises(fj.FileJournalError) as caught:
                fj.FileJournal.load(bad)
            self.assertIn("backup", str(caught.exception))
            self.assertFalse(fj.rollback_journal(bad)["ok"])
            self.assertEqual(target.read_bytes(), b"OLD")

    def test_rollback_from_index_only_touches_new_entries(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first = _write(root / "first.bin", b"FIRST")
            journal = fj.FileJournal(root / "files_journal.json")
            journal.record_create(first, owner="run1", root=root,
                                  digest=_digest(b"FIRST"))
            start = len(journal.entries)
            second = _write(root / "second.bin", b"SECOND")
            journal.record_create(second, owner="run2", root=root,
                                  digest=_digest(b"SECOND"))
            report = journal.rollback(from_index=start)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["from_index"], start)
            self.assertFalse(second.exists(), "本次调用新增的条目要撤")
            self.assertTrue(first.is_file(), "共享 journal 里别人的条目不得被撤")
            self.assertEqual(len(fj.FileJournal.load(journal.path).entries), 2,
                             "from_index 回滚不删 journal 记录")

    def test_rollback_from_index_out_of_range_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            journal = fj.FileJournal(root / "files_journal.json")
            journal.record_create(_write(root / "a.bin", b"A"), owner="x",
                                  root=root, digest=_digest(b"A"))
            report = journal.rollback(from_index=3)
            self.assertFalse(report["ok"])
            self.assertIn("超出", report["error"])
            self.assertTrue((root / "a.bin").is_file())

    def test_junction_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "work"
            root.mkdir()
            outside = tmp / "outside"
            outside.mkdir()
            _write(outside / "evil.bin", b"PRECIOUS")
            link = root / "link"
            done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link),
                                   str(outside)], capture_output=True, check=False)
            if done.returncode != 0:
                self.skipTest("本机无法创建 junction: %s"
                              % done.stderr.decode("utf-8", "replace"))
            try:
                journal = fj.FileJournal(root / "files_journal.json")
                with self.assertRaises(fj.FileJournalError) as caught:
                    journal.record_create(link / "evil.bin", owner="x",
                                          root=root,
                                          digest=_digest(b"PRECIOUS"))
                self.assertIn("越界", str(caught.exception))
                self.assertTrue((outside / "evil.bin").is_file())
            finally:
                try:
                    os.rmdir(link)
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
