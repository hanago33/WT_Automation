# encoding: utf-8
"""wt_batch_import_qt & 分步执行上下文/发算测试。"""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import wt_batch_import_qt as bqt  # noqa: E402
from WT_Launcher import LauncherApp  # noqa: E402

_HAS_QT = bqt.is_qt_available()


class _FakeRes:
    def __init__(self, ok=True, message="OK", code="OK"):
        self.ok = ok
        self.message = message
        self.code = code


class BatchHelpersTests(unittest.TestCase):

    def test_scan_directory_files_dedupes_and_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "sub").mkdir()
            (p / "a.tif").write_bytes(b"1")
            (p / "sub" / "b.TIFF").write_bytes(b"2")
            (p / "sub" / "ignore.txt").write_text("x", encoding="utf-8")
            found = bqt.scan_directory_files(tmp, (".tif", ".tiff"))
            self.assertEqual([x.name for x in found], ["a.tif", "b.TIFF"])

    def test_probe_weather_tim_item_parses_header_and_height(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim = Path(tmp) / "M01.tim"
            tim.write_text(
                "Latitude = N 27.1234\n"
                "Longitude = E 117.5678\n"
                "Elevation = 850\n"
                "Date\tMean 100m (m/s)\n"
                "2024-01-01 00:00\t6.5\n",
                encoding="utf-8",
            )
            row = bqt.probe_weather_tim_item(tim)
            self.assertEqual(row["name"], "M01")
            self.assertEqual(row["lat"], "27.1234")
            self.assertEqual(row["lon"], "117.5678")
            self.assertEqual(row["elev"], "850")
            self.assertTrue(row["ok"])

    def test_execute_gis_batch_routes_terrain_and_roughness(self):
        with tempfile.TemporaryDirectory() as tmp:
            items = [
                {"path": os.path.join(tmp, "dem.tif"), "nature": "terrain", "title": "DEM1", "epsg": 4528},
                {"path": os.path.join(tmp, "rgh.tif"), "nature": "roughness", "title": "RGH1", "epsg": 4528},
            ]
            with mock.patch("mup_terrain_import.run", return_value=_FakeRes(True, "terrain ok")) as m_ter, \
                 mock.patch("mup_roughness_import.run_register", return_value=_FakeRes(True, "rough ok")) as m_rgh:
                res = bqt.execute_gis_batch(
                    items, db="MUPLocalDb_verify", vault_root=tmp,
                    apply=False, allow_prod=False, on_existing="skip", out_root=tmp)
            self.assertEqual(len(res), 2)
            self.assertTrue(all(r["ok"] for r in res))
            m_ter.assert_called_once()
            m_rgh.assert_called_once()

    def test_execute_turbine_weather_and_export_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("mup_turbine_import.run", return_value=_FakeRes(True, "wtg ok")) as m_wtg:
                wtg_res = bqt.execute_turbine_batch(
                    [{"path": os.path.join(tmp, "t.wtg"), "name": "WT1", "model": "M1", "version_name": "Cp1"}],
                    db="MUPLocalDb_verify", apply=False, allow_prod=False,
                    on_existing="fail", out_root=tmp)
            self.assertTrue(wtg_res[0]["ok"])
            m_wtg.assert_called_once()

            with mock.patch("mup_weather_import.run", return_value=_FakeRes(True, "wx ok")) as m_wx:
                wx_res = bqt.execute_weather_batch(
                    [{"name": "M01", "lon": "117.5", "lat": "27.1", "elev": "800",
                      "height": "100", "tim_path": os.path.join(tmp, "M01.tim")}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="skip", out_root=tmp)
            self.assertTrue(wx_res[0]["ok"])
            m_wx.assert_called_once()

            with mock.patch("mup_offline_export.export_case") as m_exp:
                exp_res = bqt.execute_export_batch(
                    [{"case_guid": "guid-1", "syntheses": [1, 2], "prefix": "P1", "products_mode": "all"}],
                    out_root=tmp, vault_root=tmp)
            self.assertTrue(exp_res[0]["ok"])
            self.assertEqual(m_exp.call_count, 2)


@unittest.skipUnless(_HAS_QT, "PySide6 不可用，跳过批量工作台 Qt 测试")
class BatchWorkbenchQtTests(unittest.TestCase):

    def test_workbench_tabs_sync_edits_and_blocks_unconfirmed_prod(self):
        dlg = bqt.BatchToolsWorkbenchQt(
            None,
            initial_tab=bqt.BatchToolsWorkbenchQt.TAB_GIS,
            default_db="MUPLocalDb",
            prod_checker=lambda db: db == "MUPLocalDb",
        )
        try:
            self.assertEqual(dlg._tabs.currentIndex(), 0)
            with mock.patch("mup_terrain_import.parse_geotiff") as mp:
                mp.return_value = mock.MagicMock(
                    ok=True, data={"meta_obj": mock.MagicMock(width=100, height=100)})
                with mock.patch("mup_terrain_import.infer_tif_epsg", return_value=(4528, "ok")):
                    dlg.add_gis_files(["C:/data/a.tif"])
            self.assertEqual(dlg._gis_table.rowCount(), 1)
            dlg._gis_table.item(0, 3).setText("自定义地形")
            dlg._sync_edits_from_table(bqt.BatchToolsWorkbenchQt.TAB_GIS)
            self.assertEqual(dlg._gis_rows[0]["title"], "自定义地形")

            # 主库未勾选允许写入时必须弹窗拦截
            with mock.patch.object(bqt.QMessageBox, "critical") as m_crit:
                dlg._on_run()
                m_crit.assert_called_once()
        finally:
            dlg.close()

    def test_send_compute_dialog_probes_subjects_and_queries_real_schema(self):
        dlg = bqt.SendComputeDialogQt(None, kind="cfd", default_db="MUPLocalDb_verify", default_site="SiteA")
        try:
            # 1) 验证 _query_case_subjects 使用真实 dbo.ComputationObject / dbo.CFD / dbo.Cases (Parent_Id) 表结构
            with mock.patch("mup_weather_import._query_rows", return_value=[
                ["cfd-1111", "Dir22", "case-1", "CaseA", "SiteA", "22", "2"]
            ]) as m_q:
                subjects = dlg._query_case_subjects("MUPLocalDb_verify", "SiteA")
                self.assertEqual(len(subjects), 1)
                self.assertEqual(subjects[0]["case_id"], "case-1")
                sql_used = m_q.call_args[0][1]
                self.assertIn("dbo.ComputationObject", sql_used)
                self.assertIn("dbo.CFD", sql_used)
                self.assertIn("cs.Parent_Id", sql_used)

            # 2) 验证 _on_probe 消费 mup_send_host.cfd_preflight 真实字典返回值（含 alreadyHasResults / checks）
            with mock.patch.object(dlg, "_query_case_subjects", return_value=[
                {"id": "cfd-1111", "name": "CFD_1", "case_id": "case-1", "case_name": "CaseA"},
                {"id": "cfd-2222", "name": "CFD_2", "case_id": "case-1", "case_name": "CaseA"},
                {"id": "cfd-3333", "name": "CFD_3", "case_id": "case-1", "case_name": "CaseA"},
            ]), mock.patch("mup_send_host.cfd_preflight", side_effect=[
                {"ok": True, "alreadyHasResults": False, "checks": [{"name": "cfd_outputs", "ok": True}], "warnings": []},
                {"ok": True, "alreadyHasResults": True, "checks": [], "warnings": []},
                {"ok": False, "alreadyHasResults": False, "checks": [{"name": "cfd_datacontainer", "ok": False, "detail": "missing"}], "warnings": []},
            ]):
                dlg._on_probe()
                deadline = time.monotonic() + 5.0
                while dlg._event_q.empty() and time.monotonic() < deadline:
                    time.sleep(0.01)
                dlg._drain_events()
            self.assertEqual(dlg._table.rowCount(), 3)
            self.assertEqual(dlg._table.item(0, 2).text(), "可发送")
            self.assertEqual(dlg._table.item(1, 2).text(), "已有结果(跳过)")
            self.assertEqual(dlg._table.item(2, 2).text(), "阻塞")
            self.assertIn("cfd_datacontainer: missing", dlg._table.item(2, 3).text())
        finally:
            dlg.close()

    def test_workbench_close_event_refused_while_running(self):
        dlg = bqt.BatchToolsWorkbenchQt(None)
        try:
            dlg._running = True
            with mock.patch.object(bqt.QMessageBox, "information") as m_info:
                dlg.close()
                m_info.assert_called_once()
            # offscreen 下 isVisible 始终为 False，用 _running 与 result()==0 + information 调用验证未被 accept
            self.assertTrue(dlg._running)
            self.assertEqual(dlg.result(), 0)
        finally:
            dlg._running = False
            dlg.close()

    def test_workbench_close_event_allowed_when_idle(self):
        dlg = bqt.BatchToolsWorkbenchQt(None)
        dlg._running = False
        with mock.patch.object(bqt.QMessageBox, "information") as m_info:
            dlg.close()
            m_info.assert_not_called()

    def test_send_dialog_close_sets_cancel_while_running(self):
        dlg = bqt.SendComputeDialogQt(None, kind="cfd", default_db="MUPLocalDb_verify")
        dlg._running = True
        with mock.patch.object(bqt.QMessageBox, "question",
                               return_value=bqt.QMessageBox.StandardButton.Yes):
            dlg.reject()
        self.assertTrue(dlg._cancel_event.is_set())
        self.assertTrue(dlg._closing)

    def test_send_dialog_close_declined_keeps_running(self):
        dlg = bqt.SendComputeDialogQt(None, kind="cfd", default_db="MUPLocalDb_verify")
        try:
            dlg._running = True
            with mock.patch.object(bqt.QMessageBox, "question",
                                   return_value=bqt.QMessageBox.StandardButton.No):
                dlg.reject()
            self.assertFalse(dlg._cancel_event.is_set())
            self.assertFalse(dlg._closing)
        finally:
            dlg._running = False
            dlg.close()

    def test_send_dialog_close_idle_accepts_without_question(self):
        dlg = bqt.SendComputeDialogQt(None, kind="cfd", default_db="MUPLocalDb_verify")
        dlg._running = False
        with mock.patch.object(bqt.QMessageBox, "question") as m_q:
            dlg.reject()
            m_q.assert_not_called()
        self.assertTrue(dlg._closing)

    def test_check_db_does_not_block_and_discards_stale(self):
        gate1 = threading.Event()
        gate2 = threading.Event()
        gates = [gate1, gate2]
        messages = ["库可用_1", "STALE_RESULT"]
        calls = []

        def _fake_checker(db, allow):
            idx = len(calls)
            calls.append((db, allow))
            gates[idx].wait(timeout=5.0)
            return {"state": "usable", "message": messages[idx]}

        dlg = bqt.BatchToolsWorkbenchQt(
            None,
            default_db="DB_ONE",
            db_checker=_fake_checker,
        )
        try:
            dlg._check_db()
            self.assertEqual(dlg._db_status_lbl.text(), "检查中…")
            self.assertFalse(dlg._btn_chk.isEnabled())

            gate1.set()
            deadline = time.monotonic() + 5.0
            while dlg._db_check_q.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
            dlg._drain_db_check()
            self.assertEqual(dlg._db_status_lbl.text(), "库可用_1")
            self.assertTrue(dlg._btn_chk.isEnabled())

            # 第二次检查期间修改目标库名，旧结果应被丢弃
            dlg._check_db()
            self.assertEqual(dlg._db_status_lbl.text(), "检查中…")
            dlg._db_combo.setCurrentText("DB_TWO")
            gate2.set()
            deadline = time.monotonic() + 5.0
            while dlg._db_check_q.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
            dlg._drain_db_check()
            self.assertTrue(dlg._btn_chk.isEnabled())
            self.assertNotEqual(dlg._db_status_lbl.text(), "STALE_RESULT")
            self.assertIn(dlg._db_status_lbl.text(), ("检查中…", "未检查"))
        finally:
            gate1.set()
            gate2.set()
            dlg.close()

    def test_probe_runs_off_ui_thread(self):
        gate = threading.Event()
        dlg = bqt.SendComputeDialogQt(
            None, kind="cfd", default_db="MUPLocalDb_verify", default_site="SiteA"
        )
        try:
            def _fake_subjects(db, case_name):
                gate.wait(timeout=5.0)
                return [
                    {"id": "cfd-1111", "name": "CFD_1", "case_id": "case-1", "case_name": "CaseA"},
                    {"id": "cfd-2222", "name": "CFD_2", "case_id": "case-1", "case_name": "CaseA"},
                ]

            def _fake_preflight(*args, **kwargs):
                return {"ok": True, "alreadyHasResults": False, "checks": [], "warnings": []}

            with mock.patch.object(dlg, "_query_case_subjects", side_effect=_fake_subjects), \
                 mock.patch("mup_send_host.cfd_preflight", side_effect=_fake_preflight):
                dlg._on_probe()
                self.assertFalse(dlg._btn_probe.isEnabled())
                self.assertEqual(dlg._table.rowCount(), 0)
                gate.set()
                deadline = time.monotonic() + 5.0
                while dlg._event_q.empty() and time.monotonic() < deadline:
                    time.sleep(0.01)
                dlg._drain_events()
            self.assertEqual(dlg._table.rowCount(), 2)
            self.assertTrue(dlg._btn_probe.isEnabled())
        finally:
            gate.set()
            dlg.close()

    def test_simple_panel_independent_window_buttons_and_mode_names(self):
        from _tk_support import shared_tk_root
        _tk, root = shared_tk_root()
        app = LauncherApp(root)
        app._switch_ui_mode("simple")
        self.assertIn("单步与批处理", app.btn_simple_mode.cget("text"))
        self.assertIn("流程与调试", app.btn_advanced_mode.cget("text"))
        self.assertTrue(hasattr(app, "btn_simple_library_catalog"))
        self.assertTrue(hasattr(app, "btn_simple_project_tree"))
        with mock.patch.object(app, "open_library_catalog") as m_cat, \
             mock.patch.object(app, "open_project_tree_inspector") as m_proj:
            app.btn_simple_library_catalog.invoke()
            m_cat.assert_called_once_with()
            app.btn_simple_project_tree.invoke()
            m_proj.assert_called_once_with()

        with mock.patch("wt_library_catalog_qt.open_library_catalog_qt") as m_qt_cat:
            app.open_library_catalog()
            m_qt_cat.assert_called_once()
        with mock.patch("wt_project_tree_qt.open_project_tree_qt") as m_qt_proj:
            app.open_project_tree_inspector()
            m_qt_proj.assert_called_once()


class SimpleContextBarIntegrationTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from _tk_support import shared_tk_root
        cls.tk, cls.root = shared_tk_root()

    def test_simple_db_context_feeds_default_db_and_fallback_handles_no_qt(self):
        app = LauncherApp(self.root)
        app._switch_ui_mode("simple")
        app.simple_db_var.set("MUPLocalDb_ctx_verify")
        self.assertEqual(app._datalayer_default_db("weather"), "MUPLocalDb_ctx_verify")

        with mock.patch.object(bqt, "is_qt_available", return_value=False), \
             mock.patch.object(app, "_datalayer_dlg") as m_dlg:
            app.open_batch_tools_workbench()
            m_dlg.assert_called_once()


if __name__ == "__main__":
    unittest.main()
