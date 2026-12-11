# -*- coding: utf-8 -*-
"""Fingerprint metadata SQL, TTL cache, TTL expiration, stale-while-revalidate & Qt lifecycle tests (W63)."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import mup_weather_import as mw
import wt_library_cache as wlc
import wt_theme_qt as _qt_theme

try:
    import wt_library_catalog_qt as _cqt
    import wt_project_tree_qt as _pqt
    _QT_OK = _cqt.QT_AVAILABLE and _pqt.QT_AVAILABLE
except Exception:  # noqa: BLE001
    _QT_OK = False


def _fp_rows(tables, *, version_tag: str = "1"):
    rows = []
    for tbl, has_mod in tables:
        rows.append([tbl, str(int(version_tag) * 10), f"id-{version_tag}", f"2026-01-0{version_tag}T00:00:00" if has_mod else ""])
    return rows


class TestLibraryCachePerformanceAndStale(unittest.TestCase):
    def setUp(self) -> None:
        wlc.clear_fingerprint_cache()

    def tearDown(self) -> None:
        wlc.clear_fingerprint_cache()

    def test_fingerprint_sql_uses_sys_partitions_without_count_star(self) -> None:
        sql = wlc._build_fingerprint_sql(wlc.CATALOG_FINGERPRINT_TABLES)
        self.assertIn("sys.partitions", sql)
        self.assertNotIn("COUNT(*)", sql.upper())

        tree_sql = wlc._build_fingerprint_sql(wlc.PROJECT_TREE_FINGERPRINT_TABLES)
        self.assertIn("sys.partitions", tree_sql)
        self.assertNotIn("COUNT(*)", tree_sql.upper())

    def test_default_ttl_is_at_least_300s_and_expires_after_ttl(self) -> None:
        self.assertGreaterEqual(wlc.FINGERPRINT_TTL_SECONDS, 300.0)
        seen_calls = []
        state = {"tag": "1"}
        now_box = [2000.0]

        def fake_query(db, sql, timeout=999):
            seen_calls.append((db, timeout))
            return _fp_rows(wlc.CATALOG_FINGERPRINT_TABLES, version_tag=state["tag"])

        with mock.patch.object(wlc.time, "monotonic", side_effect=lambda: now_box[0]):
            fp1 = wlc.probe_catalog_fingerprint("MUPLocalDb_DefaultTTL", query_rows=fake_query)
            now_box[0] += 120.0  # 120s < 300s 默认 TTL -> 命中缓存
            state["tag"] = "2"
            fp2 = wlc.probe_catalog_fingerprint("MUPLocalDb_DefaultTTL", query_rows=fake_query)
            self.assertEqual(fp1, fp2)
            self.assertEqual(len(seen_calls), 1)
            now_box[0] += 200.0  # 累计 320s > 300s 默认 TTL -> 重新探测
            fp3 = wlc.probe_catalog_fingerprint("MUPLocalDb_DefaultTTL", query_rows=fake_query)
            self.assertEqual(len(seen_calls), 2)
            self.assertEqual(fp3["Climatologies"]["max_id"], "id-2")

    def test_t4_probe_passes_bounded_timeout_coalesces_within_ttl_and_reprobes_after_expiry(self) -> None:
        """T4: 显式 30s TTL 内合并重复探测；超过 30s 过期后重新打库探测；invalidate 清空 TTL。"""
        seen_calls = []
        state = {"tag": "1"}
        now_box = [1000.0]

        def fake_query(db, sql, timeout=999):
            seen_calls.append((db, timeout))
            return _fp_rows(wlc.CATALOG_FINGERPRINT_TABLES, version_tag=state["tag"])

        with mock.patch.object(wlc.time, "monotonic", side_effect=lambda: now_box[0]):
            fp1 = wlc.probe_catalog_fingerprint("MUPLocalDb_TTL", query_rows=fake_query, ttl_seconds=30.0)
            now_box[0] += 10.0  # 10s < 30s TTL
            state["tag"] = "2"
            fp2 = wlc.probe_catalog_fingerprint("MUPLocalDb_TTL", query_rows=fake_query, ttl_seconds=30.0)
            self.assertIsNotNone(fp1)
            self.assertEqual(fp1, fp2)
            self.assertEqual(len(seen_calls), 1)
            self.assertEqual(seen_calls[0][1], wlc.FINGERPRINT_PROBE_TIMEOUT)

            # 超过 30s 后过期 -> 重新打库并拿到 tag="2" 的最新指纹
            now_box[0] += 25.0  # 累计 35s > 30s TTL
            fp3 = wlc.probe_catalog_fingerprint("MUPLocalDb_TTL", query_rows=fake_query, ttl_seconds=30.0)
            self.assertEqual(len(seen_calls), 2)
            self.assertEqual(fp3["Climatologies"]["max_id"], "id-2")

            # invalidate_catalog_cache 即使在 TTL 内也强制清空缓存
            wlc.invalidate_catalog_cache("MUPLocalDb_TTL")
            fp4 = wlc.probe_catalog_fingerprint("MUPLocalDb_TTL", query_rows=fake_query, ttl_seconds=30.0)
            self.assertEqual(len(seen_calls), 3)
            self.assertIsNotNone(fp4)

        # query_rows without timeout parameter still works via signature fallback
        def fake_no_timeout(db, sql):
            return _fp_rows(wlc.PROJECT_TREE_FINGERPRINT_TABLES, version_tag="2")

        tree_fp = wlc.probe_project_tree_fingerprint("MUPLocalDb_NoKw", query_rows=fake_no_timeout)
        self.assertIsNotNone(tree_fp)
        self.assertEqual(tree_fp["Projects"]["count"], 20)

    def test_main_path_reuses_ttl_once_per_open_and_loads_cache_any(self) -> None:
        """P2-2: 正常读取一次打开只打 1 次指纹并在 30s 内复用；force_refresh=True 绕过 TTL；load_*_cache_any 可读陈旧缓存。"""
        with tempfile.TemporaryDirectory() as tmp:
            old_env = os.environ.get("WU_CACHE_ROOT")
            os.environ["WU_CACHE_ROOT"] = tmp
            try:
                fp_queries = []

                def fake_query(db, sql, timeout=120, var_width=None):
                    if "UNION ALL" in sql:
                        fp_queries.append(db)
                        return _fp_rows(
                            wlc.PROJECT_TREE_FINGERPRINT_TABLES
                            if "Projects" in sql
                            else wlc.CATALOG_FINGERPRINT_TABLES,
                            version_tag="1",
                        )
                    return []

                with mock.patch("mup_weather_import._query_rows", side_effect=fake_query), \
                     mock.patch("mup_project_readback.read_project_tree", return_value=mw.ImportResult(
                         True, mw.ImportCode.OK, "ok",
                         data={"projects": [], "sites": [{"id": "s1", "name": "Site1", "cases": []}], "orphan_cases": []},
                     )):
                    r1, c1 = wlc.read_project_tree_cached("DB_TTL_Open")
                    self.assertFalse(c1)
                    self.assertTrue(r1.ok)
                    self.assertFalse(wlc.last_fingerprint_was_ttl())
                    self.assertEqual(len(fp_queries), 1)

                    # 二次读取命中 TTL（不再多打一次指纹 SQL，且文案准确标注 TTL 内复用指纹）
                    r2, c2 = wlc.read_project_tree_cached("DB_TTL_Open")
                    self.assertTrue(c2)
                    self.assertTrue(wlc.last_fingerprint_was_ttl())
                    self.assertIn("TTL 内复用指纹", r2.message)
                    self.assertEqual(len(fp_queries), 1)

                    any_tree = wlc.load_project_tree_cache_any("DB_TTL_Open")
                    self.assertIsNotNone(any_tree)
                    self.assertEqual(any_tree["tree"]["sites"][0]["name"], "Site1")

                    # force_refresh=True 强制绕过 TTL
                    wlc.read_project_tree_cached("DB_TTL_Open", force_refresh=True)
                    self.assertEqual(len(fp_queries), 2)
            finally:
                if old_env is None:
                    os.environ.pop("WU_CACHE_ROOT", None)
                else:
                    os.environ["WU_CACHE_ROOT"] = old_env


@unittest.skipUnless(_QT_OK, "PySide6 不可用")
class TestStaleWhileRevalidateAndLifecycleQt(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _qt_theme.ensure_qapplication()

    def setUp(self) -> None:
        wlc.clear_fingerprint_cache()

    def test_project_tree_stale_revalidate_max_one_auto_refresh_and_timeout_keeps_cache(self) -> None:
        cached_tree = {
            "tables": {tbl: {"count": 1, "max_id": "1", "max_mod": ""} for tbl, _ in wlc.PROJECT_TREE_FINGERPRINT_TABLES},
            "tree": {
                "projects": [],
                "sites": [{"id": "s1", "name": "CachedSite", "cases": []}],
                "orphan_cases": [],
            },
        }
        changed_fp = {tbl: {"count": 5, "max_id": "5", "max_mod": ""} for tbl, _ in wlc.PROJECT_TREE_FINGERPRINT_TABLES}
        full_reads = []

        def fake_full_read(db, *, force_refresh=False):
            full_reads.append((db, force_refresh))
            res = mw.ImportResult(
                ok=True,
                code="ok",
                message="ok",
                data={
                    "projects": [],
                    "sites": [{"id": "s2", "name": "FreshSite", "cases": []}],
                    "orphan_cases": [],
                },
            )
            return res, False

        widget = _pqt.ProjectTreeWidget(db_getter=lambda: "DB_Reval")
        self.addCleanup(widget.close)

        # Case 1: fingerprint probe returns None (timeout) -> cached UI stays intact
        with mock.patch("wt_library_cache.load_project_tree_cache_any", return_value=cached_tree), \
             mock.patch("wt_library_cache.probe_project_tree_fingerprint", return_value=None):
            widget.refresh_tree()
            # 缓存命中后仍在后台校验：进度条保持可见，校验结束才隐藏。
            self.assertFalse(widget._progress.isHidden())
            deadline = time.monotonic() + 2.0
            while widget._validating and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()
        self.assertTrue(widget._progress.isHidden())
        self.assertIn("CachedSite", widget._tree.topLevelItem(0).child(0).text(0))
        self.assertIn("超时", widget._status_lbl.text())

        # Case 2: mismatch triggers automatic full refresh once; second call does not auto-refresh again
        with mock.patch("wt_library_cache.load_project_tree_cache_any", return_value=cached_tree), \
             mock.patch("wt_library_cache.probe_project_tree_fingerprint", return_value=changed_fp), \
             mock.patch("wt_library_cache.read_project_tree_cached", side_effect=fake_full_read):
            widget.refresh_tree()
            deadline = time.monotonic() + 2.0
            while (widget._validating or widget._loading) and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()
            self.assertEqual(len(full_reads), 1)
            self.assertTrue(widget._progress.isHidden())
            self.assertIn("FreshSite", widget._tree.topLevelItem(0).child(0).text(0))

            # Repeat on same DB: at most 1 auto full refresh
            widget.refresh_tree()
            deadline = time.monotonic() + 2.0
            while (widget._validating or widget._loading) and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()
            self.assertEqual(len(full_reads), 1)

    def test_close_and_dialog_accept_stop_background_timers_cleanly(self) -> None:
        """P2-5: 关闭按钮 accept()/done() 与 closeEvent 均立即停表并置 _closing=True。"""
        cat_dlg = _cqt.LibraryCatalogDialogQt(None, default_db="DB_Accept", auto_refresh=False)
        cat_dlg.catalog._timer.start(50)
        cat_dlg.catalog._search_timer.start(250)
        cat_dlg.accept()
        self.assertTrue(cat_dlg.catalog._closing)
        self.assertFalse(cat_dlg.catalog._timer.isActive())
        self.assertFalse(cat_dlg.catalog._search_timer.isActive())

        tree_dlg = _pqt.ProjectTreeDialogQt(None, default_db="DB_Accept", auto_refresh=False)
        tree_dlg.project_tree._timer.start(50)
        tree_dlg.project_tree._search_timer.start(250)
        tree_dlg.accept()
        self.assertTrue(tree_dlg.project_tree._closing)
        self.assertFalse(tree_dlg.project_tree._timer.isActive())
        self.assertFalse(tree_dlg.project_tree._search_timer.isActive())


if __name__ == "__main__":
    unittest.main()
