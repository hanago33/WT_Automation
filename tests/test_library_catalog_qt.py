# -*- coding: utf-8 -*-
"""PySide6 资料库管理与统计界面（wt_library_catalog_qt + BatchToolsWorkbenchQt 第 5 页签）测试。"""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import mup_library_catalog as mlc
import mup_turbine_library as mtl
import wt_theme_qt as _qt_theme

try:
    import wt_library_catalog_qt as _cqt
    import wt_batch_import_qt as _bqt
    from PySide6.QtCore import QPersistentModelIndex, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    _QT_OK = _cqt.QT_AVAILABLE and _bqt.is_qt_available()
except Exception:  # noqa: BLE001
    _QT_OK = False


@unittest.skipUnless(_QT_OK, "PySide6 不可用")
class TestLibraryCatalogQt(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _qt_theme.ensure_qapplication()

    def _sample_backend(self):
        return SimpleNamespace(
            list_weather_catalog=lambda db: [],
            get_weather_detail=lambda db, cid: {
                "id": cid,
                "name": "Mast_Test",
                "heights": [
                    {
                        "id": "h1", "meter": 100.0, "discriminator": "MTDClimatologyHeight",
                        "stability_count": 1, "freq_count": 1, "ti_count": 1,
                        "tisd_count": 1, "ts_count": 1, "corrected_ts_count": 0,
                    }
                ],
                "references": [
                    mlc.ReferenceItem(
                        source_type="wra_config", table="WRAAnalysisClimatologyConfiguration",
                        record_id="r1", label="综合3", site_name="DemoSite", hard=True, note="测试引用",
                    )
                ],
            },
            check_geodata_references=lambda db, gid: [],
            check_turbine_references=lambda db, tid: [],
            get_turbine_curve_series=lambda db, tid, version_name="": [
                {"curve_id": "p1", "mode": "power", "version": "V1", "air_density": 1.225,
                 "points": [(3.0, 120.0), (10.0, 5000.0), (20.0, 5000.0)]},
                {"curve_id": "t1", "mode": "thrust", "version": "V1", "air_density": 1.225,
                 "points": [(3.0, 0.85), (10.0, 0.65), (20.0, 0.20)]},
            ],
            check_references=lambda db, k, i, item_name="": [],
        )

    def _sample_snapshot(self):
        weather = [
            mlc.WeatherCatalogEntry(
                id="w1", name="Mast_Test", heights=[100.0, 125.0],
                has_freq=True, has_ti=True, ref_count=1, owner_login="user1", access_level=2,
            ),
            mlc.WeatherCatalogEntry(
                id="w0", name="Mast_Builtin", heights=[80.0],
                has_freq=True, has_ti=True, ref_count=0, access_level=0,
            ),
        ]
        geodata = [
            mlc.GeoCatalogEntry(
                id="g1", title="DEM_Area", nature=1, kind="file", epsg=4527,
                bounds_wgs84=(114.0, 30.0, 115.0, 31.0), size=1024 * 512, ref_count=0, access_level=2,
            ),
        ]
        turbines = [
            mlc.TurbineCatalogEntry(
                id="t1", name="WT5000", turbine_model="GWH200", rotor_diameter=200.0,
                rated_power_mw=5.0, hub_heights=[120.0, 140.0],
                versions=[mtl.TurbineVersion(name="V1", id="v1", type=0, curve_rows=30, thrust_rows=30, has_curve_rows=True, has_version_row=True)],
                ref_count=0, access_level=2,
            ),
        ]
        stats = mlc.CatalogStatistics(
            db="MUPLocalDb_verify",
            weather_count=2, weather_complete_count=2, weather_unreferenced_count=0,
            terrain_count=1, roughness_count=0, geo_with_footprint_count=1, geo_unreferenced_count=1,
            geo_total_bytes=1024 * 512,
            turbine_count=1, turbine_version_count=1, turbine_with_curves_count=1, turbine_unreferenced_count=1,
            orphan_file_count=3,
        )
        return weather, geodata, turbines, stats

    def _drain_widget(self, widget, timeout_s: float = 3.0) -> None:
        import time
        deadline = time.monotonic() + timeout_s
        while (
            widget._loading
            or widget._orphan_loading
            or widget._validating
            or widget._action_busy
            or widget._pending_detail_tokens
            or widget._pending_action_tokens
            or not widget._q.empty()
        ) and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()

    def test_kpi_cards_filters_and_visualizers(self) -> None:
        w, g, t, s = self._sample_snapshot()
        widget = _cqt.LibraryCatalogWidget(
            db_getter=lambda: "MUPLocalDb_verify",
            project_params={"center_lon": 114.5, "center_lat": 30.5, "radius_km": 12.0},
            catalog_backend=self._sample_backend(),
        )
        self.addCleanup(widget.close)
        widget.resize(1040, 660)
        widget.apply_loaded_snapshot(weather=w, geodata=g, turbines=t, stats=s)
        self._drain_widget(widget)

        self.assertFalse(hasattr(widget, "_seg_btns"))
        self.assertIs(widget._kpi_weather["frame"].property("selectedDomain"), True)
        self.assertIs(widget._kpi_geo["frame"].property("selectedDomain"), False)
        self.assertEqual(widget._btn_health_check.text(), "🩺 资料库体检")

        self.assertEqual(widget._kpi_weather["value"].text(), "2 站")
        self.assertEqual(widget._kpi_geo["value"].text(), "1 条")
        self.assertEqual(widget._kpi_turbine["value"].text(), "1 型")
        self.assertIsInstance(widget._table, _cqt.QTableView)
        model = widget._table.model()
        self.assertEqual(model.rowCount(), 2)
        # 加载后默认无自动选中：按钮禁用、详情清空
        self.assertEqual(widget._table.selectionModel().selectedRows(), [])
        self.assertEqual(widget._weather_height_table.rowCount(), 0)
        self.assertEqual(widget._ref_list.count(), 0)
        self.assertFalse(widget._btn_check_ref.isEnabled())
        self.assertFalse(widget._btn_edit.isEnabled())
        self.assertFalse(widget._btn_delete.isEnabled())

        # 手动选中第 0 行后触发详情加载并启用单项按钮
        widget._table.selectRow(0)
        self._drain_widget(widget)
        self.assertEqual(widget._weather_height_table.rowCount(), 1)
        self.assertEqual(widget._ref_list.count(), 1)
        self.assertTrue(widget._btn_check_ref.isEnabled())
        self.assertTrue(widget._btn_edit.isEnabled())
        self.assertTrue(widget._btn_delete.isEnabled())

        # 无选中条目时，单项操作按钮应禁用且详情清空
        widget._table.clearSelection()
        self.assertFalse(widget._btn_check_ref.isEnabled())
        self.assertFalse(widget._btn_edit.isEnabled())
        self.assertFalse(widget._btn_delete.isEnabled())
        self.assertEqual(widget._weather_height_table.rowCount(), 0)
        self.assertEqual(widget._ref_list.count(), 0)

        # 隐藏内置样本筛选
        widget._hide_builtin_cb.setChecked(True)
        self.assertEqual(model.rowCount(), 1)
        self.assertEqual(model.index(0, 0).data(), "Mast_Test")
        widget._hide_builtin_cb.setChecked(False)

        # 切换地理库 + 预览绘制 + 交互二维地图入口可用
        widget.set_domain(_cqt.DOMAIN_GEODATA)
        self.assertEqual(model.rowCount(), 1)
        self.assertEqual(model.index(0, 0).data(), "DEM_Area")
        widget._table.selectRow(0)
        self._drain_widget(widget)
        self.assertIs(widget._kpi_geo["frame"].property("selectedDomain"), True)
        self.assertEqual(widget._viz_stack.currentIndex(), 1)
        self.assertIn("完全覆盖", widget._geo_preview._status_text)
        self.assertTrue(widget._btn_geo_2d.isEnabled())
        pix_geo = widget._geo_preview.grab()
        self.assertFalse(pix_geo.isNull())
        from unittest.mock import patch
        with patch("wt_environment_view_qt.open_environment_view_qt") as m_open_2d:
            widget._on_open_geo_2d_view()
            m_open_2d.assert_called_once()

        # 切换风机库 + QPainter Power/Ct 曲线渲染 + 鼠标悬浮读数
        widget.set_domain(_cqt.DOMAIN_TURBINE)
        self.assertEqual(model.rowCount(), 1)
        self.assertEqual(model.index(0, 0).data(), "WT5000")
        widget._table.selectRow(0)
        self._drain_widget(widget)
        self.assertIs(widget._kpi_turbine["frame"].property("selectedDomain"), True)
        self.assertEqual(widget._viz_stack.currentIndex(), 2)
        self.assertEqual(widget._curve_chart.series_count(), 2)
        pix_curve = widget._curve_chart.grab()
        self.assertFalse(pix_curve.isNull())
        pt = QPointF(widget._curve_chart.width() / 2.0, widget._curve_chart.height() / 2.0)
        ev = QMouseEvent(
            QMouseEvent.Type.MouseMove,
            pt, pt,
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        )
        widget._curve_chart.mouseMoveEvent(ev)
        self.assertIsNotNone(widget._curve_chart._hover_ws)

    def test_metadata_dialog_collects_updates(self) -> None:
        entry = mlc.TurbineCatalogEntry(id="t1", name="WT_A", turbine_model="M1", country="CN", description="desc")
        dlg = _cqt.CatalogMetadataDialogQt(_cqt.DOMAIN_TURBINE, entry, apply_mode=False)
        self.addCleanup(dlg.close)
        dlg._widgets["name"].setText("WT_A_Renamed")
        dlg._widgets["country"].setText("DE")
        updates = dlg.collect_updates()
        self.assertEqual(updates["name"], "WT_A_Renamed")
        self.assertEqual(updates["country"], "DE")

    def test_batch_workbench_is_focused_four_tabs_and_catalog_is_standalone(self) -> None:
        wb = _bqt.BatchToolsWorkbenchQt(None, initial_tab=0, default_db="MUPLocalDb_verify")
        self.addCleanup(wb.close)
        self.assertEqual(wb._tabs.count(), 4)
        self.assertTrue(wb._btn_run.isVisibleTo(wb))

        cat_dlg = _cqt.LibraryCatalogDialogQt(
            None, default_db="MUPLocalDb_verify", default_vault="D:\\VaultRoot", auto_refresh=False
        )
        self.addCleanup(cat_dlg.close)
        self.assertFalse(hasattr(cat_dlg, "_db_combo"))
        self.assertFalse(hasattr(cat_dlg, "_apply_cb"))
        self.assertIn("MUPLocalDb_verify", cat_dlg._context_lbl.text())
        self.assertIn("D:\\VaultRoot", cat_dlg._context_lbl.text())
        self.assertIs(cat_dlg._write_mode_combo.currentData(), False)
        self.assertFalse(cat_dlg._allow_prod_cb.isEnabled())
        self.assertEqual(cat_dlg._allow_prod_cb.styleSheet(), "")
        cat_dlg._write_mode_combo.setCurrentIndex(1)
        self.assertIs(cat_dlg._write_mode_combo.currentData(), True)
        self.assertTrue(cat_dlg._allow_prod_cb.isEnabled())

    def test_async_selection_discards_stale_and_search_debounced(self) -> None:
        import threading
        import time

        w, g, t, s = self._sample_snapshot()
        gate_first = threading.Event()

        def fake_detail(db, cid):
            if cid == "w1":
                gate_first.wait(timeout=3.0)
                return {
                    "id": cid, "name": "Mast_Test_STALE",
                    "heights": [{"id": "h1", "meter": 100.0, "discriminator": "MTDClimatologyHeight",
                                 "stability_count": 1, "freq_count": 1, "ti_count": 1,
                                 "tisd_count": 1, "ts_count": 1, "corrected_ts_count": 0}],
                    "references": [mlc.ReferenceItem(source_type="wra_config", table="T", record_id="stale", label="STALE_REF", site_name="S")],
                }
            return {
                "id": cid, "name": "Mast_Builtin_FRESH",
                "heights": [
                    {"id": "h2", "meter": 80.0, "discriminator": "MTDClimatologyHeight",
                     "stability_count": 1, "freq_count": 1, "ti_count": 1,
                     "tisd_count": 0, "ts_count": 0, "corrected_ts_count": 0},
                    {"id": "h3", "meter": 120.0, "discriminator": "MTDClimatologyHeight",
                     "stability_count": 1, "freq_count": 1, "ti_count": 1,
                     "tisd_count": 0, "ts_count": 0, "corrected_ts_count": 0},
                ],
                "references": [],
            }

        backend = self._sample_backend()
        backend.get_weather_detail = fake_detail
        widget = _cqt.LibraryCatalogWidget(
            db_getter=lambda: "MUPLocalDb_verify",
            catalog_backend=backend,
        )
        self.addCleanup(widget.close)
        widget.apply_loaded_snapshot(weather=w, geodata=g, turbines=t, stats=s)
        # 选中第 1 行启动慢返回，再快速切换到第 2 行，然后放行第 1 行慢返回
        widget._table.selectRow(0)
        widget._table.selectRow(1)
        gate_first.set()
        self._drain_widget(widget)
        self.assertEqual(widget._weather_height_table.rowCount(), 2)
        self.assertEqual(widget._ref_list.item(0).text(), "✓ 库内无任何引用（自定义条目可安全删除）")

        # 搜索防抖：立即触发 timer 而不阻塞主线程重建
        widget._search_edit.setText("Builtin")
        self.assertTrue(widget._search_timer.isActive())
        deadline = time.monotonic() + 1.5
        while widget._search_timer.isActive() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.02)
        self.app.processEvents()
        self.assertEqual(widget._table.model().rowCount(), 1)
        self.assertEqual(widget._table.model().index(0, 0).data(), "Mast_Builtin")

    def test_large_catalog_virtualized_model_10k_rows(self) -> None:
        import time
        weather = [
            mlc.WeatherCatalogEntry(
                id=f"w{i}", name=f"Mast_{i:05d}", heights=[100.0],
                has_freq=True, has_ti=True, ref_count=i % 12, access_level=2,
            )
            for i in range(10000)
        ]
        stats = mlc.CatalogStatistics(db="MUPLocalDb_verify", weather_count=10000, weather_complete_count=10000)
        detail_calls: list[str] = []
        backend = self._sample_backend()
        orig_detail = backend.get_weather_detail
        backend.get_weather_detail = lambda db, cid: (detail_calls.append(cid) or orig_detail(db, cid))

        widget = _cqt.LibraryCatalogWidget(
            db_getter=lambda: "MUPLocalDb_verify",
            catalog_backend=backend,
        )
        self.addCleanup(widget.close)
        t0 = time.perf_counter()
        widget.apply_loaded_snapshot(weather=weather, geodata=[], turbines=[], stats=stats)
        elapsed = time.perf_counter() - t0
        self._drain_widget(widget)

        model = widget._table.model()
        self.assertEqual(model.rowCount(), 10000)
        self.assertLess(elapsed, 2.0)
        self.assertEqual(model.index(0, 0).data(), "Mast_00000")
        self.assertEqual(model.index(0, 0).data(Qt.ItemDataRole.UserRole), "w0")
        self.assertEqual(model.index(5000, 0).data(), "Mast_05000")
        self.assertEqual(model.index(5000, 0).data(Qt.ItemDataRole.UserRole), "w5000")
        self.assertEqual(model.index(9999, 0).data(), "Mast_09999")
        self.assertEqual(model.index(9999, 0).data(Qt.ItemDataRole.UserRole), "w9999")
        # 10k 行加载后不得自动选中并触发详情查询
        self.assertEqual(detail_calls, [])
        self.assertFalse(widget._btn_check_ref.isEnabled())
        self.assertFalse(widget._btn_edit.isEnabled())
        self.assertFalse(widget._btn_delete.isEnabled())

    def test_no_auto_selection_filters_domains_and_sorting(self) -> None:
        weather = [
            mlc.WeatherCatalogEntry(id="w1", name="beta_mast", heights=[100.0], has_freq=True, has_ti=True, ref_count=10, access_level=2),
            mlc.WeatherCatalogEntry(id="w2", name="Alpha_mast", heights=[80.0], has_freq=False, has_ti=True, ref_count=2, access_level=2),
            mlc.WeatherCatalogEntry(id="w0", name="gamma_builtin", heights=[120.0], has_freq=True, has_ti=True, ref_count=0, access_level=0),
        ]
        geodata = [
            mlc.GeoCatalogEntry(id="g1", title="DEM_Big", nature=1, kind="file", epsg=4527, size=2048 * 1024, ref_count=5, access_level=2),
            mlc.GeoCatalogEntry(id="g2", title="DEM_Small", nature=1, kind="file", epsg=4326, size=100 * 1024, ref_count=1, access_level=2),
        ]
        turbines = [
            mlc.TurbineCatalogEntry(id="t1", name="WT_A", turbine_model="M1", rotor_diameter=180.0, rated_power_mw=5.0, hub_heights=[110.0], ref_count=3, access_level=2),
            mlc.TurbineCatalogEntry(id="t2", name="WT_B", turbine_model="M2", rotor_diameter=220.0, rated_power_mw=6.25, hub_heights=[140.0], ref_count=0, access_level=2),
        ]
        stats = mlc.CatalogStatistics(db="MUPLocalDb_verify", weather_count=3, terrain_count=2, turbine_count=2)
        detail_calls: list[str] = []
        backend = self._sample_backend()
        orig_detail = backend.get_weather_detail
        backend.get_weather_detail = lambda db, cid: (detail_calls.append(cid) or orig_detail(db, cid))

        widget = _cqt.LibraryCatalogWidget(
            db_getter=lambda: "MUPLocalDb_verify",
            catalog_backend=backend,
        )
        self.addCleanup(widget.close)
        widget.apply_loaded_snapshot(weather=weather, geodata=geodata, turbines=turbines, stats=stats)
        self._drain_widget(widget)

        model = widget._table.model()
        self.assertEqual(detail_calls, [])
        self.assertEqual(widget._detail_title.text(), "未选择条目")
        self.assertFalse(widget._btn_edit.isEnabled())

        # selectRow(0) 后触发详情查询
        widget._table.selectRow(0)
        self._drain_widget(widget)
        self.assertEqual(detail_calls, ["w1"])
        self.assertTrue(widget._btn_edit.isEnabled())

        # 排序：文本按 casefold、数值按数值，且排序后清空选中并清详情
        first_persistent = QPersistentModelIndex(model.index(0, 0))
        self.assertEqual(first_persistent.data(), "beta_mast")
        model.sort(0, Qt.SortOrder.AscendingOrder)
        # 持久索引跟随同一条目换行，而不是继续指向第 0 行（codebuddy 复审 P2-3）
        self.assertEqual(first_persistent.data(), "beta_mast")
        self.assertEqual(first_persistent.row(), 1)
        self.assertEqual([model.index(i, 0).data() for i in range(3)], ["Alpha_mast", "beta_mast", "gamma_builtin"])
        self.assertEqual(widget._table.selectionModel().selectedRows(), [])
        self.assertEqual(widget._detail_title.text(), "未选择条目")
        self.assertFalse(widget._btn_edit.isEnabled())

        # 气象引用计数数值排序：0 < 2 < 10（而非字典序 "10" < "2"）
        model.sort(4, Qt.SortOrder.AscendingOrder)
        self.assertEqual([model.index(i, 0).data() for i in range(3)], ["gamma_builtin", "Alpha_mast", "beta_mast"])

        # 筛选组合：仅看未引用
        widget._only_unref_cb.setChecked(True)
        self.assertEqual(model.rowCount(), 1)
        self.assertEqual(model.index(0, 0).data(), "gamma_builtin")
        widget._only_unref_cb.setChecked(False)

        # 切换地理域并按体积数值排序
        widget.set_domain(_cqt.DOMAIN_GEODATA)
        self.assertEqual(model.rowCount(), 2)
        self.assertEqual(model.columnCount(), 8)
        model.sort(4, Qt.SortOrder.AscendingOrder)
        self.assertEqual([model.index(i, 0).data() for i in range(2)], ["DEM_Small", "DEM_Big"])

        # 切换风机域
        widget.set_domain(_cqt.DOMAIN_TURBINE)
        self.assertEqual(model.rowCount(), 2)
        self.assertEqual(model.columnCount(), 7)
        self.assertEqual(model.index(0, 0).data(), "WT_A")
        self.assertEqual(model.index(1, 2).data(), "D220m / 6.25MW")

    def test_refresh_defers_orphan_files_and_health_check_forces_precise(self) -> None:
        import time
        w, g, t, s = self._sample_snapshot()
        calls = []

        def fake_load_snapshot(db, *, use_cache=True, include_orphan_files=False, force_refresh=False):
            calls.append((use_cache, include_orphan_files, force_refresh))
            st = mlc.CatalogStatistics(
                db=db,
                weather_count=len(w), weather_complete_count=2, weather_unreferenced_count=0,
                terrain_count=1, roughness_count=0, geo_with_footprint_count=1, geo_unreferenced_count=1,
                geo_total_bytes=1024 * 512,
                turbine_count=1, turbine_version_count=1, turbine_with_curves_count=1, turbine_unreferenced_count=1,
                orphan_file_count=9 if include_orphan_files else None,
            )
            return mlc.CatalogSnapshot(
                db=db, weather=w, geodata=g, turbines=t, statistics=st,
                from_cache=(not force_refresh and len(calls) > 1),
            )

        backend = self._sample_backend()
        backend.load_catalog_snapshot = fake_load_snapshot
        backend.count_orphan_files = lambda db: 7

        widget = _cqt.LibraryCatalogWidget(
            db_getter=lambda: "MUPLocalDb_verify",
            catalog_backend=backend,
        )
        self.addCleanup(widget.close)

        # 1) 默认刷新：use_cache=True, include_orphan_files=False，异步补全 orphan_file_count=7
        widget.refresh_catalog()
        deadline = time.monotonic() + 3.0
        while (widget._loading or widget._orphan_loading) and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.02)
        self.assertEqual(calls[0], (True, False, False))
        self.assertIn("孤立Files 7", widget._kpi_health["sub"].text())

        # 2) 点击「库体检」：force_refresh=True, include_orphan_files=True
        widget._btn_health_check.click()
        deadline = time.monotonic() + 3.0
        while (widget._loading or widget._orphan_loading) and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.02)
        self.assertEqual(calls[1], (False, True, True))
        self.assertIn("孤立Files 9", widget._kpi_health["sub"].text())

    def test_cold_scan_progress_updates_status_without_clearing_loading(self) -> None:
        import threading
        import time
        w, g, t, s = self._sample_snapshot()
        gate_finish = threading.Event()
        seen_progress: list[str] = []

        def fake_load_with_progress(db, *, use_cache=True, include_orphan_files=False, force_refresh=False, progress=None):
            if progress is not None:
                progress("正在读取 MUPLocalDb_verify 资料库：已完成气象目录（1/3）…")
            gate_finish.wait(timeout=3.0)
            return mlc.CatalogSnapshot(db=db, weather=w, geodata=g, turbines=t, statistics=s, from_cache=False)

        backend = self._sample_backend()
        backend.load_catalog_snapshot = fake_load_with_progress

        widget = _cqt.LibraryCatalogWidget(
            db_getter=lambda: "MUPLocalDb_verify",
            catalog_backend=backend,
        )
        self.addCleanup(widget.close)
        widget.refresh_catalog(force_refresh=True)

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            self.app.processEvents()
            txt = widget._status_lbl.text()
            if "已完成气象目录" in txt:
                seen_progress.append(txt)
                break
            time.sleep(0.01)

        self.assertTrue(seen_progress)
        self.assertTrue(widget._loading)
        self.assertFalse(widget._btn_refresh.isEnabled())
        # 读取期间显示忙碌进度条，完成后隐藏，让用户明确「正在读文件」。
        self.assertFalse(widget._progress.isHidden())

        gate_finish.set()
        self._drain_widget(widget)
        self.assertFalse(widget._loading)
        self.assertTrue(widget._btn_refresh.isEnabled())
        self.assertTrue(widget._progress.isHidden())
        self.assertIn("已加载库", widget._status_lbl.text())

    def test_t5_check_ref_delete_edit_async_nonblocking_token_discard_and_error_handling(self) -> None:
        """T5 & P1-3 & P2-4: 查引用/安全删除/编辑异步立即返回(<50ms)、按钮禁用、陈旧 token 丢弃及异常写状态栏。"""
        import threading
        import time
        from unittest.mock import patch

        w, g, t, s = self._sample_snapshot()
        ref_calls: list[tuple[str, str]] = []
        gate_slow_ref = threading.Event()

        def fake_check_refs(db, domain, item_id, item_name=""):
            ref_calls.append((domain, item_id))
            if item_id == "w1":
                time.sleep(0.3)
                return [
                    mlc.ReferenceItem(
                        source_type="wra", table="WRA", record_id="r1",
                        label="HARD_REF", site_name="S1", hard=True, note="blocked",
                    )
                ]
            if item_id == "w0":
                return []
            raise RuntimeError("backend check_references exploded")

        def fake_delete(db, domain, item_id, *, apply=False, allow_prod=False, out_dir=""):
            time.sleep(0.15)
            return mlc.MutationResult(
                ok=True, code="DRY_RUN", message="已生成删除计划", kind=domain,
                item_id=item_id, apply=apply, plan_dir=str(out_dir or "audit"),
            )

        def fake_rename(db, domain, item_id, updates, *, apply=False, allow_prod=False, out_dir=""):
            time.sleep(0.15)
            return mlc.MutationResult(
                ok=True, code="DRY_RUN", message=f"已改名 {updates.get('name')}",
                kind=domain, item_id=item_id, apply=apply, plan_dir=str(out_dir or "audit"),
            )

        backend = self._sample_backend()
        orig_detail = backend.get_weather_detail
        backend.get_weather_detail = (
            lambda db, cid: {"id": cid, "name": "Mast_Builtin", "heights": [], "references": []}
            if cid == "w0"
            else orig_detail(db, cid)
        )
        backend.check_references = fake_check_refs
        backend.safe_delete_item = fake_delete
        backend.rename_or_update_metadata = fake_rename

        widget = _cqt.LibraryCatalogWidget(
            db_getter=lambda: "MUPLocalDb_verify",
            apply_getter=lambda: False,
            out_dir_getter=lambda: "audit_tmp",
            catalog_backend=backend,
        )
        self.addCleanup(widget.close)
        widget.apply_loaded_snapshot(weather=w, geodata=g, turbines=t, stats=s)
        widget._table.selectRow(0)
        self._drain_widget(widget)

        # 1) 查引用：0.3s 慢查询下 <50ms 立即返回，期间 3 个按钮禁用、状态栏提示“正在查询”，drain 后更新引用列表并恢复按钮
        t0 = time.monotonic()
        widget._on_check_ref_clicked()
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.05)
        self.assertFalse(widget._btn_check_ref.isEnabled())
        self.assertFalse(widget._btn_edit.isEnabled())
        self.assertFalse(widget._btn_delete.isEnabled())
        self.assertIn("正在查询", widget._status_lbl.text())
        self._drain_widget(widget)
        self.assertTrue(widget._btn_check_ref.isEnabled())
        self.assertIn("1 条硬引用", widget._status_lbl.text())

        # 2) 重复点击/快速切换：先触发 w1 慢查引用，随即切换到 w0 -> 旧 w1 结果不得覆盖 w0
        widget._table.selectRow(0)
        self._drain_widget(widget)
        widget._on_check_ref_clicked()
        widget._table.selectRow(1)  # 切到 w0
        self._drain_widget(widget)
        self.assertEqual(widget._ref_list.item(0).text(), "✓ 库内无任何引用（自定义条目可安全删除）")

        # 3) 安全删除：先异步查引用 -> 主线程确认 & _confirm_write_gate -> 后台执行 safe_delete_item
        w0_unlocked = mlc.WeatherCatalogEntry(
            id="w_free", name="Mast_Free", heights=[100.0],
            has_freq=True, has_ti=True, ref_count=0, access_level=2,
        )
        widget.apply_loaded_snapshot(weather=[w0_unlocked], geodata=[], turbines=[], stats=s)
        widget._weather_detail_cache["w_free"] = {"id": "w_free", "name": "Mast_Free", "heights": [], "references": []}
        widget._table.selectRow(0)
        self._drain_widget(widget)

        def fake_refs_slow_free(db, domain, item_id, item_name=""):
            if item_id == "w_free":
                gate_slow_ref.wait(timeout=2.0)
                return []
            raise RuntimeError("boom_ref")

        backend.check_references = fake_refs_slow_free
        gate_slow_ref.clear()
        with patch.object(_cqt.QMessageBox, "question", return_value=_cqt.QMessageBox.StandardButton.Yes) as m_q, \
             patch.object(_cqt.QMessageBox, "information") as m_info:
            t_del0 = time.monotonic()
            widget._on_delete_clicked()
            del_elapsed = time.monotonic() - t_del0
            self.assertLess(del_elapsed, 0.05)
            self.assertFalse(widget._btn_delete.isEnabled())
            self.assertIn("正在查询", widget._status_lbl.text())
            gate_slow_ref.set()
            self._drain_widget(widget)
            m_q.assert_called_once()
            m_info.assert_called_once()
        self.assertTrue(widget._btn_delete.isEnabled())
        self.assertIn("安全删除完成", widget._status_lbl.text())

        # 4) 编辑元数据异步执行并在完成后弹出提示
        class _FakeEditDlg:
            def __init__(self, *args, **kwargs):
                pass
            def exec(self):
                return _cqt.QDialog.DialogCode.Accepted
            def collect_updates(self):
                return {"name": "Mast_Free_Renamed"}

        with patch.object(_cqt, "CatalogMetadataDialogQt", _FakeEditDlg), \
             patch.object(_cqt.QMessageBox, "information") as m_info:
            widget._on_edit_clicked()
            self.assertFalse(widget._btn_edit.isEnabled())
            self.assertIn("正在提交", widget._status_lbl.text())
            self._drain_widget(widget)
            m_info.assert_called_once()
        self.assertTrue(widget._btn_edit.isEnabled())
        self.assertIn("Mast_Free_Renamed", widget._status_lbl.text())

        # 5) worker 异常写回状态栏且恢复按钮（P2-4）
        w_err = mlc.WeatherCatalogEntry(
            id="w_err", name="Mast_Err", heights=[100.0],
            has_freq=True, has_ti=True, ref_count=0, access_level=2,
        )
        widget.apply_loaded_snapshot(weather=[w_err], geodata=[], turbines=[], stats=s)
        widget._table.selectRow(0)
        self._drain_widget(widget)
        widget._on_check_ref_clicked()
        self._drain_widget(widget)
        self.assertTrue(widget._btn_check_ref.isEnabled())
        self.assertIn("查引用失败: boom_ref", widget._status_lbl.text())

    def test_p2_turbine_version_switch_clears_placeholder_even_during_slow_initial_fetch(self) -> None:
        """P2-6: 风机首次加载未返回时立刻切换性能版本，引用栏不得永久停在「正在异步…」。"""
        import threading
        w, g, t, s = self._sample_snapshot()
        gate_v_all = threading.Event()

        def fake_curves(db, tid, version_name=""):
            if version_name == "":
                gate_v_all.wait(timeout=2.0)
            return [
                {"curve_id": f"p_{version_name}", "mode": "power", "version": version_name or "V1",
                 "air_density": 1.225, "points": [(3.0, 120.0), (10.0, 5000.0)]},
            ]

        backend = self._sample_backend()
        backend.get_turbine_curve_series = fake_curves
        backend.check_turbine_references = lambda db, tid: []

        widget = _cqt.LibraryCatalogWidget(
            db_getter=lambda: "MUPLocalDb_verify",
            catalog_backend=backend,
        )
        self.addCleanup(widget.close)
        widget.apply_loaded_snapshot(weather=w, geodata=g, turbines=t, stats=s)
        widget.set_domain(_cqt.DOMAIN_TURBINE)
        widget._table.selectRow(0)
        # 在 "" 全版本尚未返回前，立刻切换到 "V1"
        widget._load_turbine_curves("t1", "V1")
        gate_v_all.set()
        self._drain_widget(widget)
        self.assertNotIn("正在", widget._ref_list.item(0).text())
        self.assertEqual(widget._ref_list.item(0).text(), "✓ 库内无任何引用（自定义条目可安全删除）")

    def test_drain_exception_resets_action_state_and_selection_cancel_updates_status(self) -> None:
        """收尾 1 & 3 & 5: drain 抛异常恢复动作按钮；切行取消读查询清状态；删除重读写入模式。"""
        import threading
        from unittest.mock import patch

        w, g, t, s = self._sample_snapshot()
        apply_flag = {"val": False}
        seen_delete_apply = []
        gate_refs = threading.Event()

        backend = self._sample_backend()
        orig_detail = backend.get_weather_detail
        backend.get_weather_detail = (
            lambda db, cid: {"id": cid, "name": "Mast_Builtin", "heights": [], "references": []}
            if cid == "w0"
            else orig_detail(db, cid)
        )

        def fake_refs_blocking(db, domain, eid, item_name=""):
            gate_refs.wait(timeout=2.0)
            return []

        def fake_safe_delete(db, domain, eid, *, apply=False, allow_prod=False, out_dir=""):
            seen_delete_apply.append(apply)
            return mlc.MutationResult(
                ok=True, code="OK" if apply else "DRY_RUN", message="已执行",
                kind=domain, item_id=eid, apply=apply, plan_dir=str(out_dir or "audit"),
            )

        backend.check_references = fake_refs_blocking
        backend.safe_delete_item = fake_safe_delete

        widget = _cqt.LibraryCatalogWidget(
            db_getter=lambda: "MUPLocalDb_verify",
            apply_getter=lambda: apply_flag["val"],
            out_dir_getter=lambda: "audit_tmp",
            catalog_backend=backend,
        )
        self.addCleanup(widget.close)
        widget.apply_loaded_snapshot(weather=w, geodata=g, turbines=t, stats=s)
        widget._table.selectRow(0)
        self._drain_widget(widget)

        # 收尾 3：点击查引用后立刻切换选中 -> 状态栏显示「已取消上一次查询」，不再残留「正在查询…」
        gate_refs.clear()
        widget._on_check_ref_clicked()
        self.assertIn("正在查询", widget._status_lbl.text())
        widget._table.selectRow(1)
        self.assertEqual(widget._status_lbl.text(), "已取消上一次查询")
        gate_refs.set()
        self._drain_widget(widget)

        # 收尾 1：_drain_queue 处理到会抛异常的 payload -> 复位 _action_busy/_action_is_write/_pending_action_tokens 并恢复按钮
        widget._action_busy = True
        widget._action_is_write = True
        widget._pending_action_tokens.add(999)
        widget._sync_selection_buttons(True)
        self.assertFalse(widget._btn_check_ref.isEnabled())
        widget._q.put(("delete_write_done", object()))  # 刻意非元组触发解包 TypeError 走进 except 兜底
        widget._drain_queue()
        self.assertFalse(widget._action_busy)
        self.assertFalse(widget._action_is_write)
        self.assertEqual(widget._pending_action_tokens, set())
        self.assertTrue(widget._btn_check_ref.isEnabled())
        self.assertTrue(widget._btn_edit.isEnabled())
        self.assertTrue(widget._btn_delete.isEnabled())
        self.assertIn("处理后台结果失败", widget._status_lbl.text())

        # 收尾 5：删除查引用期间由 Dry-Run 改为 Apply -> 确认框文案与 safe_delete_item 都以当前新值为准
        widget._table.selectRow(0)
        self._drain_widget(widget)
        gate_refs.clear()
        apply_flag["val"] = False
        widget._on_delete_clicked()
        apply_flag["val"] = True  # 查询未完成前在 UI 上切到 Apply 模式
        with patch.object(_cqt.QMessageBox, "question", return_value=_cqt.QMessageBox.StandardButton.Yes) as m_q, \
             patch.object(_cqt.QMessageBox, "information"):
            gate_refs.set()
            self._drain_widget(widget)
            m_q.assert_called_once()
            self.assertIn("真正执行数据库 DELETE", m_q.call_args.args[2])
        self.assertEqual(seen_delete_apply, [True])


if __name__ == "__main__":
    unittest.main()
