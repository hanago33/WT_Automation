# encoding: utf-8
"""build_copy_db 建库阶段可取消（P0-3「停止全链构建」）契约测试。

DB 的 BACKUP / RESTORE 都是单条同步 SQL，不能中途打断：
  · 取消只能在 BACKUP 成功之后、RESTORE 发出之前生效；
  · 命中取消 → 删除本次 .bak、返回 ``(False, 含「已取消」)``，不创建副本库；
  · RESTORE 一旦发出就无法取消，按真实成功/失败结果返回；
  · 不传 cancel_check 时行为完全不变。

全程 mock：master_sql 与 mw._query_rows 都是替身，不连 SQL Server。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools import verify_form_fill_datalayer as v  # noqa: E402


def _query_rows(db, sql):
    if "DB_ID" in sql:
        return [[0]]          # 副本库不存在
    if "sys.database_files" in sql:
        return [["MUPLocalDb", "ROWS"], ["MUPLocalDb_log", "LOG"]]
    raise AssertionError("未预期的只读查询：{}".format(sql))


class TestBuildCopyDbCancel(unittest.TestCase):
    def setUp(self):
        self.bak_dir = Path(tempfile.mkdtemp())
        self.bak = self.bak_dir / "mup_formfill_src.bak"
        self.sql_calls = []

    def _master_sql(self, ok=True, err="", create_bak=True):
        def _run(sql):
            self.sql_calls.append(sql)
            if sql.startswith("BACKUP") and create_bak:
                self.bak.write_bytes(b"BAK")
            return ok, "", err
        return _run

    def test_cancel_after_backup_skips_restore(self):
        with mock.patch.object(v.mw, "_query_rows", side_effect=_query_rows), \
                mock.patch.object(v, "master_sql", side_effect=self._master_sql()):
            ok, message = v.build_copy_db(
                "MUPLocalDb_x_verify", self.bak_dir,
                cancel_check=lambda: True)
        self.assertFalse(ok)
        self.assertIn("已取消", message)
        self.assertEqual(len(self.sql_calls), 1, self.sql_calls)
        self.assertTrue(self.sql_calls[0].startswith("BACKUP"))
        self.assertFalse(any(sql.startswith("RESTORE") for sql in self.sql_calls),
                         "取消后不得发出 RESTORE")
        self.assertFalse(self.bak.exists(), "本次 .bak 必须删除")

    def test_no_cancel_keeps_existing_behavior(self):
        with mock.patch.object(v.mw, "_query_rows", side_effect=_query_rows), \
                mock.patch.object(v, "master_sql", side_effect=self._master_sql()):
            ok, message = v.build_copy_db("MUPLocalDb_x_verify", self.bak_dir)
        self.assertTrue(ok, message)
        self.assertIn("已从生产 COPY_ONLY 备份还原", message)
        self.assertTrue(any(sql.startswith("RESTORE") for sql in self.sql_calls))
        self.assertFalse(self.bak.exists(), ".bak 用完即删")

    def test_cancel_probe_not_called_before_backup(self):
        """BACKUP 失败时不会查取消：没有可取消的阶段。"""
        probe = mock.Mock(return_value=True)
        with mock.patch.object(v.mw, "_query_rows", side_effect=_query_rows), \
                mock.patch.object(v, "master_sql",
                                  side_effect=self._master_sql(ok=False, err="boom")):
            ok, message = v.build_copy_db(
                "MUPLocalDb_x_verify", self.bak_dir, cancel_check=probe)
        self.assertFalse(ok)
        self.assertIn("COPY_ONLY 备份失败", message)
        probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
