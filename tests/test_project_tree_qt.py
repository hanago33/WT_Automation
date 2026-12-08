# -*- coding: utf-8 -*-
"""PySide6 工程站点树与算例计算体检面板（wt_project_tree_qt）测试。"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import wt_theme_qt as _qt_theme

try:
    import wt_project_tree_qt as _pqt
    from PySide6.QtCore import Qt
    _QT_OK = _pqt.QT_AVAILABLE
except Exception:  # noqa: BLE001
    _QT_OK = False


@unittest.skipUnless(_QT_OK, "PySide6 不可用")
class TestProjectTreeQt(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _qt_theme.ensure_qapplication()

    def test_tree_populate_health_detail_and_handoff(self) -> None:
        sent_calls = []
        exported = []
        widget = _pqt.ProjectTreeWidget(
            db_getter=lambda: "MUPLocalDb_verify",
            on_open_send=lambda kind, tok: sent_calls.append((kind, tok)),
            on_switch_export=lambda: exported.append(True),
        )
        self.addCleanup(widget.close)

        tree_data = {
            "projects": [{"id": "p1", "name": "DemoProj", "latitude": 31.2, "longitude": 121.4, "description": "demo"}],
            "sites": [
                {
                    "id": "s1",
                    "name": "SiteAlpha",
                    "center_x": 500000.0,
                    "center_y": 3400000.0,
                    "radius": 20000.0,
                    "projection": "EPSG:4527",
                    "cases": [
                        {"id": "c1", "name": "WT_Main", "center_x": 500000.0, "center_y": 3400000.0, "radius": 20000.0}
                    ],
                }
            ],
            "orphan_cases": [],
        }
        widget.apply_loaded_tree(tree_data, "MUPLocalDb_verify")
        self.assertEqual(widget._kpi_projects["value"].text(), "1 个")
        self.assertEqual(widget._kpi_sites["value"].text(), "1 个")
        self.assertEqual(widget._kpi_cases["value"].text(), "1 个")

        # 选中工况节点 -> 验证环境资料/元素/CFD/综合状态联动展示与发算跳转
        s_root = widget._tree.topLevelItem(1)
        site_it = s_root.child(0)
        case_it = site_it.child(0)

        fake_health = {
            "case_id": "c1",
            "case_name": "WT_Main",
            "site_name": "SiteAlpha",
            "compute": {
                "ok": True,
                "cfd": {"objects": 8, "counts": {"done": 8}, "status": "done"},
                "synthesis": {"objects": 4, "counts": {"done": 2}, "status": "running"},
            },
            "environments": [{"env_type": "MTDSiteOrographyData", "source_type": "File", "label": "dem.tif"}],
            "elements": {"MTDElementWindTurbine": 20, "MTDElementMast": 2},
        }
        with patch("wt_project_tree_qt.fetch_case_health_detail", return_value=fake_health):
            widget._tree.setCurrentItem(case_it)
        self.assertIn("全部完成 (8/8)", widget._cfd_badge.text())
        self.assertIn("计算中/排队 (2/4)", widget._wra_badge.text())
        self.assertEqual(widget._detail_list.count(), 3)
        self.assertTrue(widget._btn_send_cfd.isEnabled())
        self.assertTrue(widget._btn_send_wra.isEnabled())

        widget._btn_send_wra.click()
        self.assertEqual(sent_calls, [("wra", "WT_Main")])
        widget._btn_go_export.click()
        self.assertEqual(exported, [True])

    def test_search_filters_tree_items(self) -> None:
        widget = _pqt.ProjectTreeWidget(db_getter=lambda: "MUPLocalDb_verify")
        self.addCleanup(widget.close)
        widget.apply_loaded_tree({
            "projects": [],
            "sites": [
                {"id": "s1", "name": "NorthWind", "cases": [{"id": "c1", "name": "Case1"}]},
                {"id": "s2", "name": "SouthWind", "cases": [{"id": "c2", "name": "Case2"}]},
            ],
            "orphan_cases": [],
        })
        widget._search_edit.setText("South")
        s_root = widget._tree.topLevelItem(0)
        self.assertEqual(s_root.childCount(), 1)
        self.assertIn("SouthWind", s_root.child(0).text(0))

    def test_standalone_project_tree_dialog_launches_send_and_export(self) -> None:
        dlg = _pqt.ProjectTreeDialogQt(None, default_db="MUPLocalDb_verify", auto_refresh=False)
        self.addCleanup(dlg.close)
        self.assertEqual(dlg._db_combo.currentText(), "MUPLocalDb_verify")
        with patch("wt_batch_import_qt.open_send_compute_qt") as m_send:
            dlg._on_open_send("wra", "CaseAlpha")
            m_send.assert_called_once()
        with patch("wt_batch_import_qt.open_batch_tools_workbench_qt") as m_exp:
            dlg._on_open_export()
            m_exp.assert_called_once()


if __name__ == "__main__":
    unittest.main()
