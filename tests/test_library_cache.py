# -*- coding: utf-8 -*-
"""Fingerprint metadata SQL, TTL cache, stale-while-revalidate & Qt lifecycle tests (W63)."""

from __future__ import annotations

import os
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import mup_library_catalog as mlc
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

    def test_probe_passes_bounded_timeout_and_coalesces_within_ttl(self) -> None:
        seen_calls = []

        def fake_query(db, sql, timeout=999):
            seen_calls.append((db, timeout))
            return _fp_rows(wlc.CATALOG_FINGERPRINT_TABLES, version_tag="1")

        fp1 = wlc.probe_catalog_fingerprint("MUPLocalDb_TTL", query_rows=fake_query)
        fp2 = wlc.probe_catalog_fingerprint("MUPLocalDb_TTL", query_rows=fake_query)
        self.assertIsNotNone(fp1)
        self.assertEqual(fp1, fp2)
        self.assertEqual(len(seen_calls), 1)
        self.assertEqual(seen_calls[0][1], wlc.FINGERPRINT_PROBE_TIMEOUT)

        # Invalidation drops TTL cache -> next call hits SQL again
        wlc.invalidate_catalog_cache("MUPLocalDb_TTL")
        fp3 = wlc.probe_catalog_fingerprint("MUPLocalDb_TTL", query_rows=fake_query)
        self.assertIsNotNone(fp3)
        self.assertEqual(len(seen_calls), 2)

        # query_rows without timeout parameter still works via signature fallback
        def fake_no_timeout(db, sql):
            return _fp_rows(wlc.PROJECT_TREE_FINGERPRINT_TABLES, version_tag="2")

        tree_fp = wlc.probe_project_tree_fingerprint("MUPLocalDb_NoKw", query_rows=fake_no_timeout)
        self.assertIsNotNone(tree_fp)
        self.assertEqual(tree_fp["Projects"]["count"], 20)

    def test_load_cache_any_and_stale_flag(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            old_env = os.environ.get("WU_CACHE_ROOT")
            os.environ["WU_CACHE_ROOT"] = tmp
            try:
                old_fp = {
                    tbl: {"count": 1, "max_id": "1", "max_mod": ""}
                    for tbl, _ in wlc.CATALOG_FINGERPRINT_TABLES
                }
                new_fp = {
                    tbl: {"count": 2, "max_id": "2", "max_mod": ""}
                    for tbl, _ in wlc.CATALOG_FINGERPRINT_TABLES
                }
                w_item = mlc.WeatherCatalogEntry(id="w1", name="Mast1", heights=[100.0])
                stats = mlc.CatalogStatistics(db="DB_Stale", weather_count=1)
                wlc.save_catalog_cache(
                    "DB_Stale",
                    weather=[w_item],
                    geodata=[],
                    turbines=[],
                    statistics=stats,
                    fingerprint=old_fp,
                )
                any_hit = wlc.load_catalog_cache_any("DB_Stale")
                self.assertIsNotNone(any_hit)
                self.assertEqual(len(any_hit["weather"]), 1)

                with mock.patch("wt_library_cache.probe_catalog_fingerprint", return_value=new_fp):
                    snap = mlc.load_catalog_snapshot("DB_Stale", use_cache=True, stale_ok=True)
                self.assertTrue(snap.from_cache)
                self.assertTrue(snap.stale)
                self.assertEqual(len(snap.weather), 1)

                # Project tree read_project_tree_cached_ex stale handling
                tree_old_fp = {tbl: {"count": 1, "max_id": "1", "max_mod": ""} for tbl, _ in wlc.PROJECT_TREE_FINGERPRINT_TABLES}
                tree_new_fp = {tbl: {"count": 9, "max_id": "9", "max_mod": ""} for tbl, _ in wlc.PROJECT_TREE_FINGERPRINT_TABLES}
                wlc.save_project_tree_cache(
                    "DB_Stale",
                    fingerprint=tree_old_fp,
                    tree_data={"projects": [], "sites": [{"id": "s1", "name": "CachedSite", "cases": []}], "orphan_cases": []},
                )
                with mock.patch("wt_library_cache.probe_project_tree_fingerprint", return_value=tree_new_fp):
                    res, from_cache, stale = wlc.read_project_tree_cached_ex("DB_Stale", stale_ok=True)
                self.assertTrue(res.ok)
                self.assertTrue(from_cache)
                self.assertTrue(stale)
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
            deadline = time.monotonic() + 2.0
            while widget._validating and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()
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
            self.assertIn("FreshSite", widget._tree.topLevelItem(0).child(0).text(0))

            # Repeat on same DB: at most 1 auto full refresh
            widget.refresh_tree()
            deadline = time.monotonic() + 2.0
            while (widget._validating or widget._loading) and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()
            self.assertEqual(len(full_reads), 1)

    def test_close_stops_background_timers_cleanly(self) -> None:
        widget_cat = _cqt.LibraryCatalogWidget(db_getter=lambda: "DB_Close")
        widget_cat._timer.start(50)
        widget_cat._search_timer.start(250)
        widget_cat.close()
        self.assertTrue(widget_cat._closing)
        self.assertFalse(widget_cat._timer.isActive())
        self.assertFalse(widget_cat._search_timer.isActive())

        widget_tree = _pqt.ProjectTreeWidget(db_getter=lambda: "DB_Close")
        widget_tree._timer.start(50)
        widget_tree._search_timer.start(250)
        widget_tree.close()
        self.assertTrue(widget_tree._closing)
        self.assertFalse(widget_tree._timer.isActive())
        self.assertFalse(widget_tree._search_timer.isActive())


if __name__ == "__main__":
    unittest.main()
