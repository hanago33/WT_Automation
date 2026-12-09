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
from mup_weather_files import weather_file_kind  # noqa: E402
from mup_weather_import import ImportCode  # noqa: E402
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
            self.assertTrue(row["status"].startswith("就绪"))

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

            tim_file = Path(tmp) / "M01.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            with mock.patch("mup_weather_import.probe_existing_target",
                            return_value={"checked": True, "exists": False, "duplicate": False,
                                          "skip_ok": False, "id": "", "owner_login": "",
                                          "owner_id": "", "reason": ""}), \
                 mock.patch("mup_weather_import.run", autospec=True,
                            return_value=_FakeRes(True, "wx ok")) as m_wx:
                wx_res = bqt.execute_weather_batch(
                    [{"name": "M01", "lon": "117.5", "lat": "27.1", "elev": "800",
                      "height": "100", "tim_path": str(tim_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="skip", out_root=tmp)
            self.assertTrue(wx_res[0]["ok"])
            m_wx.assert_called_once()

            with mock.patch("mup_offline_export.export_case", autospec=True) as m_exp:
                exp_res = bqt.execute_export_batch(
                    [{"case_guid": "guid-1", "syntheses": [1, 2], "prefix": "P1", "products_mode": "all"}],
                    out_root=tmp, vault_root=tmp)
            self.assertTrue(exp_res[0]["ok"])
            self.assertEqual(m_exp.call_count, 2)
            self.assertIs(m_exp.call_args.kwargs["overwrite"], False)

    def test_export_batch_passes_overwrite_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("mup_offline_export.export_case", autospec=True) as m_exp:
                res = bqt.execute_export_batch(
                    [{"case_guid": "guid-1", "syntheses": [1], "prefix": "P1", "products_mode": "all"}],
                    out_root=tmp, vault_root=tmp, overwrite=True)
            self.assertTrue(res[0]["ok"])
            m_exp.assert_called_once()
            self.assertIs(m_exp.call_args.kwargs["overwrite"], True)

    def test_export_batch_rejects_invalid_prefix_before_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            items = [
                {"case_guid": "g1", "syntheses": [1], "prefix": "a/b"},
                {"case_guid": "g2", "syntheses": [1], "prefix": "a:b"},
                {"case_guid": "g3", "syntheses": [1], "prefix": "  带空白  "},
            ]
            with mock.patch("mup_offline_export.export_case", autospec=True) as m_exp:
                res = bqt.execute_export_batch(items, out_root=tmp, vault_root=tmp)
            m_exp.assert_not_called()
            self.assertEqual(len(res), 3)
            for row in res:
                self.assertFalse(row["ok"])
                self.assertEqual(row["code"], "prefix_invalid")
                self.assertIn("导出前缀不可用", row["message"])

    def test_export_batch_rejects_duplicate_prefix_case_insensitive(self):
        with tempfile.TemporaryDirectory() as tmp:
            items = [
                {"case_guid": "g1", "syntheses": [1], "prefix": "P1"},
                {"case_guid": "g2", "syntheses": [1], "prefix": "p1"},
            ]
            with mock.patch("mup_offline_export.export_case", autospec=True) as m_exp:
                res = bqt.execute_export_batch(items, out_root=tmp, vault_root=tmp)
            m_exp.assert_not_called()
            self.assertEqual(len(res), 2)
            self.assertFalse(res[0]["ok"])
            self.assertEqual(res[1]["code"], "prefix_invalid")
            self.assertIn("重复", res[1]["message"])

    def test_export_batch_conflict_becomes_row_failure(self):
        import mup_offline_export as moe

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "mup_offline_export.export_case",
                autospec=True,
                side_effect=moe.OfflineExportError("已有同名产物：a.txt、b.txt、c.txt"),
            ):
                res = bqt.execute_export_batch(
                    [{"case_guid": "g1", "syntheses": [1], "prefix": "P1"}],
                    out_root=tmp, vault_root=tmp,
                )
            self.assertEqual(len(res), 1)
            self.assertFalse(res[0]["ok"])
            self.assertIn("a.txt", res[0]["message"])

    def test_weather_batch_skip_uses_probe_without_calling_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_ret = {
                "checked": True, "exists": True, "duplicate": False,
                "skip_ok": True, "id": "c1", "owner_login": "u1",
                "owner_id": "o1", "reason": "",
            }
            with mock.patch("mup_weather_import.probe_existing_target", return_value=probe_ret), \
                 mock.patch("mup_weather_import.run", autospec=True) as m_wx:
                res = bqt.execute_weather_batch(
                    [{"name": "M01", "lon": "117.5", "lat": "27.1", "elev": "800",
                      "height": "100", "tim_path": os.path.join(tmp, "M01.tim")}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="skip", out_root=tmp)
            self.assertEqual(len(res), 1)
            self.assertTrue(res[0]["ok"])
            self.assertEqual(res[0]["code"], ImportCode.SKIPPED)
            self.assertIn("c1", res[0]["message"])
            m_wx.assert_not_called()

    def test_weather_batch_skip_fail_closed_on_unusable_target(self):
        cases = [
            ({"checked": True, "exists": True, "duplicate": False, "skip_ok": False,
              "id": "c1", "owner_login": "u1", "owner_id": "o1", "reason": "缺高度层"},
             ImportCode.CONFLICT),
            ({"checked": False, "exists": False, "duplicate": False, "skip_ok": False,
              "id": "", "owner_login": "", "owner_id": "", "reason": "连库失败"},
             ImportCode.DB_GUARD),
            ({"checked": True, "exists": True, "duplicate": True, "skip_ok": False,
              "id": "", "owner_login": "", "owner_id": "", "reason": "至少 2 行"},
             ImportCode.CONFLICT),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for probe_ret, expected_code in cases:
                with mock.patch("mup_weather_import.probe_existing_target", return_value=probe_ret), \
                     mock.patch("mup_weather_import.run", autospec=True) as m_wx:
                    res = bqt.execute_weather_batch(
                        [{"name": "M01", "lon": "117.5", "lat": "27.1", "elev": "800",
                          "height": "100", "tim_path": os.path.join(tmp, "M01.tim")}],
                        db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                        allow_prod=False, on_existing="skip", out_root=tmp)
                self.assertFalse(res[0]["ok"])
                self.assertEqual(res[0]["code"], expected_code)
                self.assertTrue(res[0]["message"])
                m_wx.assert_not_called()

    def test_weather_batch_fail_policy_still_calls_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim_file = Path(tmp) / "M01.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            with mock.patch("mup_weather_import.run", autospec=True,
                            return_value=_FakeRes(True, "wx ok")) as m_wx:
                res = bqt.execute_weather_batch(
                    [{"name": "M01", "lon": "117.5", "lat": "27.1", "elev": "800",
                      "height": "100", "tim_path": str(tim_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            self.assertTrue(res[0]["ok"])
            m_wx.assert_called_once()

    def test_weather_batch_routes_internal_tim(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim_file = Path(tmp) / "M01.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            with mock.patch("mup_weather_import.run", autospec=True,
                            return_value=_FakeRes(True, "wx ok")) as m_wx:
                res = bqt.execute_weather_batch(
                    [{"name": "M01", "lon": "117.5", "lat": "27.1", "elev": "800",
                      "height": "100", "tim_path": str(tim_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            self.assertTrue(res[0]["ok"])
            m_wx.assert_called_once()
            _spec, files, _db = m_wx.call_args.args[:3]
            self.assertIsNotNone(files.tim)
            self.assertIsNone(m_wx.call_args.kwargs.get("mast_txt"))

    def test_weather_batch_routes_windographer_text_to_mast_txt(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt_file = Path(tmp) / "M01-tim.txt"
            txt_file.write_text("Date\tMean 10m\tMean 180m\n", encoding="utf-8")
            with mock.patch("mup_tim_convert.convert",
                            return_value={"heights": [10.0, 180.0], "outputs": []}) as m_conv, \
                 mock.patch("mup_weather_import.run", autospec=True,
                            return_value=_FakeRes(True, "wx ok")) as m_wx:
                res = bqt.execute_weather_batch(
                    [{"name": "M01", "lon": "117.5", "lat": "27.1", "elev": "800",
                      "height": "100", "tim_path": str(txt_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            self.assertTrue(res[0]["ok"])
            m_conv.assert_called_once()
            m_wx.assert_called_once()
            spec, files, _db = m_wx.call_args.args[:3]
            self.assertEqual(m_wx.call_args.kwargs.get("mast_txt"), str(txt_file))
            self.assertIsNone(files.tim)
            self.assertEqual(spec.heights, [10.0, 180.0])

    def test_probe_weather_tim_item_marks_text_as_needs_conversion(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt_file = Path(tmp) / "M01-tim.txt"
            txt_file.write_text(
                "Latitude = N 27.1234\n"
                "Longitude = E 117.5678\n"
                "Elevation = 850\n"
                "Date\tMean 100m (m/s)\n"
                "2024-01-01 00:00\t6.5\n",
                encoding="utf-8",
            )
            txt_row = bqt.probe_weather_tim_item(txt_file)
            self.assertEqual(txt_row["tim_kind"], "text")
            self.assertIn("自动转换", txt_row["status"])

            int_file = Path(tmp) / "M01.tim"
            int_file.write_bytes(b"\x0bVERSION2.0\n")
            int_row = bqt.probe_weather_tim_item(int_file)
            self.assertEqual(int_row["tim_kind"], "internal")

    def test_weather_scan_dir_ignores_ti_tisd_cft(self):
        accepted = ["1831 Tim.txt", "M1-tim.txt", "M1_tim.txt"]
        rejected = ["M1-TI.txt", "M1-TISD.txt", "CFT信息.txt", "C1831-tim-2019.txt"]
        for name in accepted:
            self.assertEqual(weather_file_kind(name), "mast-txt")
        for name in rejected:
            self.assertNotIn(weather_file_kind(name), ("tim", "mast-txt"))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            for name in accepted + rejected:
                (p / name).write_text("x", encoding="utf-8")
            found = [f for f in bqt.scan_directory_files(tmp, (".tim", ".txt"))
                     if bqt.is_weather_tim_candidate(f)]
            self.assertEqual([f.name for f in found], accepted)

    def test_probe_weather_from_workdir_reads_runtime_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            coord = root / "03-WT输入" / "01-测风塔及机位点坐标"
            mast_dir = root / "03-WT输入" / "03-测风塔数据" / "M1"
            coord.mkdir(parents=True)
            mast_dir.mkdir(parents=True)
            (coord / "CFT信息.txt").write_text("M1 121.4 31.2 50 125\n", encoding="utf-8")
            tim_file = mast_dir / "M1-tim.txt"
            tim_file.write_text(
                "Latitude = N 31.2\n"
                "Longitude = E 121.4\n"
                "Elevation = 50\n"
                "Date\tCh2_Anem_180.00m_SE_Avg_m/s\n"
                "2024-01-01 00:00\t6.5\n",
                encoding="utf-8",
            )
            rows = bqt.probe_weather_from_workdir(root)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["name"], "M1")
            self.assertEqual(row["lon"], "121.4")
            self.assertEqual(row["lat"], "31.2")
            self.assertEqual(row["elev"], "50")
            self.assertEqual(row["height"], "180")
            self.assertEqual(Path(row["tim_path"]), tim_file)
            self.assertTrue(row["status"].startswith("就绪"))
            self.assertTrue(row["ok"])

    def test_probe_weather_from_workdir_flags_missing_measure_height(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            coord = root / "03-WT输入" / "01-测风塔及机位点坐标"
            mast_dir = root / "03-WT输入" / "03-测风塔数据" / "M1"
            coord.mkdir(parents=True)
            mast_dir.mkdir(parents=True)
            (coord / "CFT信息.txt").write_text("M1 121.4 31.2 50 125\n", encoding="utf-8")
            tim_file = mast_dir / "M1-tim.txt"
            tim_file.write_text(
                "Latitude = N 31.2\n"
                "Longitude = E 121.4\n"
                "Elevation = 50\n"
                "Date\tTemp 2 m\n"
                "2024-01-01 00:00\t12.0\n",
                encoding="utf-8",
            )
            rows = bqt.probe_weather_from_workdir(root)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertNotEqual(row["height"], "125")
            self.assertEqual(row["height"], "")
            self.assertIn("缺测量高度", row["status"])

    def test_weather_measure_height_prefers_config_xml_for_internal_tim(self):
        xml_text = (
            '<?xml version="1.0"?>\n'
            '<XMLSettings>\n'
            '  <Separator>4</Separator> <HeaderLineNumber>3</HeaderLineNumber> '
            '<FirstDataLineNumber>4</FirstDataLineNumber>\n'
            '  <SelectedEncoding>US-ASCII</SelectedEncoding> '
            '<DoesDateAndTimeShareColumn>true</DoesDateAndTimeShareColumn>\n'
            '  <DefaultHeight>140</DefaultHeight> '
            '<DateTimeFormat>yyyy/MM/dd HH:mm</DateTimeFormat>\n'
            '  <Columns>\n'
            '    <ColumnsSettings><Header>Ch1_Anem_140m_Avg_Rivesed [m/s]</Header>'
            '<DataSens>44</DataSens><Height /></ColumnsSettings>\n'
            '    <ColumnsSettings><Header>Ch13_Vane_138m_N_Avg_Rivesed [°]</Header>'
            '<DataSens>92</DataSens><Height /></ColumnsSettings>\n'
            '  </Columns>\n'
            '</XMLSettings>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            tim_file = p / "M1.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            xml_file = p / "M1配置信息.xml"
            xml_file.write_text(xml_text, encoding="utf-8")
            h, note = bqt.weather_measure_height(tim_file, str(xml_file))
            self.assertEqual(h, 140.0)
            self.assertIsInstance(note, str)

    def test_probe_weather_tim_item_uses_config_xml_height(self):
        xml_text = (
            '<?xml version="1.0"?>\n'
            '<XMLSettings>\n'
            '  <Separator>4</Separator> <HeaderLineNumber>3</HeaderLineNumber> '
            '<FirstDataLineNumber>4</FirstDataLineNumber>\n'
            '  <SelectedEncoding>US-ASCII</SelectedEncoding> '
            '<DoesDateAndTimeShareColumn>true</DoesDateAndTimeShareColumn>\n'
            '  <DefaultHeight>140</DefaultHeight> '
            '<DateTimeFormat>yyyy/MM/dd HH:mm</DateTimeFormat>\n'
            '  <Columns>\n'
            '    <ColumnsSettings><Header>Ch1_Anem_140m_Avg_Rivesed [m/s]</Header>'
            '<DataSens>44</DataSens><Height /></ColumnsSettings>\n'
            '  </Columns>\n'
            '</XMLSettings>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            tim_file = p / "M1.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            (p / "M1配置信息.xml").write_text(xml_text, encoding="utf-8")
            row = bqt.probe_weather_tim_item(tim_file)
            self.assertEqual(row["height"], "140")
            self.assertNotIn("测量高度", row["status"])

    def test_probe_weather_tim_item_missing_height_is_empty_not_100(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim_file = Path(tmp) / "M1.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            row = bqt.probe_weather_tim_item(tim_file)
            self.assertEqual(row["height"], "")
            self.assertTrue(row["status"].startswith("缺"))
            self.assertIn("测量高度", row["status"])

    def test_weather_batch_rejects_internal_tim_without_height(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim_file = Path(tmp) / "M1.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            with mock.patch("mup_weather_import.run", autospec=True) as m_wx:
                res = bqt.execute_weather_batch(
                    [{"name": "M1", "lon": "121.4", "lat": "31.2", "elev": "50",
                      "height": "", "tim_path": str(tim_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            m_wx.assert_not_called()
            self.assertFalse(res[0]["ok"])
            self.assertEqual(res[0]["code"], ImportCode.INPUT)
            self.assertIn("缺测量高度", res[0]["message"])

    def test_weather_batch_text_tim_allows_empty_height_and_uses_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt_file = Path(tmp) / "M1-tim.txt"
            txt_file.write_text(
                "Date/Time\tCh2_Anem_180.00m_SE_Avg_m/s\n"
                "2024/01/01 00:00\t6.5\n",
                encoding="utf-8",
            )
            with mock.patch("mup_weather_import.run", autospec=True,
                            return_value=_FakeRes(True, "wx ok")) as m_wx:
                res = bqt.execute_weather_batch(
                    [{"name": "M1", "lon": "121.4", "lat": "31.2", "elev": "50",
                      "height": "", "tim_path": str(txt_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            self.assertTrue(res[0]["ok"])
            m_wx.assert_called_once()
            spec = m_wx.call_args.args[0]
            self.assertEqual(spec.heights, [180.0])
            self.assertNotIn("已被表头覆盖", res[0]["message"])

    def test_weather_batch_rejects_missing_lat_lon(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim_file = Path(tmp) / "M1.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            with mock.patch("mup_weather_import.run", autospec=True) as m_wx:
                res = bqt.execute_weather_batch(
                    [{"name": "M1", "lon": "", "lat": "", "elev": "50",
                      "height": "140", "tim_path": str(tim_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            m_wx.assert_not_called()
            self.assertFalse(res[0]["ok"])
            self.assertEqual(res[0]["code"], ImportCode.INPUT)
            self.assertIn("经纬度", res[0]["message"])

    def test_weather_batch_rejects_invalid_elevation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim_file = Path(tmp) / "M1.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            with mock.patch("mup_weather_import.run", autospec=True) as m_wx:
                res_bad = bqt.execute_weather_batch(
                    [{"name": "M1", "lon": "121.4", "lat": "31.2", "elev": "abc",
                      "height": "140", "tim_path": str(tim_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            m_wx.assert_not_called()
            self.assertFalse(res_bad[0]["ok"])
            self.assertEqual(res_bad[0]["code"], ImportCode.INPUT)
            self.assertIn("海拔", res_bad[0]["message"])

            with mock.patch("mup_weather_import.run", autospec=True,
                            return_value=_FakeRes(True, "wx ok")) as m_wx_ok:
                res_empty = bqt.execute_weather_batch(
                    [{"name": "M1", "lon": "121.4", "lat": "31.2", "elev": "",
                      "height": "140", "tim_path": str(tim_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            self.assertTrue(res_empty[0]["ok"])
            m_wx_ok.assert_called_once()
            self.assertEqual(m_wx_ok.call_args.args[0].elevation, 0.0)

    def test_weather_batch_uses_row_config_path_not_tim_parent(self):
        xml_text = (
            '<?xml version="1.0"?>\n'
            '<XMLSettings>\n'
            '  <Separator>4</Separator> <HeaderLineNumber>1</HeaderLineNumber> '
            '<FirstDataLineNumber>2</FirstDataLineNumber>\n'
            '  <SelectedEncoding>UTF-8</SelectedEncoding> '
            '<DoesDateAndTimeShareColumn>true</DoesDateAndTimeShareColumn>\n'
            '  <DefaultHeight>180</DefaultHeight> '
            '<DateTimeFormat>yyyy/MM/dd HH:mm</DateTimeFormat>\n'
            '  <Columns>\n'
            '    <ColumnsSettings><Header>Ch2_Anem_180.00m_SE_Avg_m/s</Header>'
            '<DataSens>44</DataSens><Height /></ColumnsSettings>\n'
            '  </Columns>\n'
            '</XMLSettings>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            coord = root / "03-WT输入" / "01-测风塔及机位点坐标"
            mast_dir = root / "03-WT输入" / "03-测风塔数据" / "M1"
            cfg_dir = root / "03-WT输入" / "03-测风塔数据" / "配置"
            coord.mkdir(parents=True)
            mast_dir.mkdir(parents=True)
            cfg_dir.mkdir(parents=True)
            (coord / "CFT信息.txt").write_text("M1 121.4 31.2 50 125\n", encoding="utf-8")
            xml_file = cfg_dir / "M1配置信息.xml"
            xml_file.write_text(xml_text, encoding="utf-8")
            tim_file = mast_dir / "M1-tim.txt"
            tim_file.write_text(
                "Date/Time\tCh2_Anem_180.00m_SE_Avg_m/s\n"
                "2024/01/01 00:00\t6.5\n",
                encoding="utf-8",
            )
            rows = bqt.probe_weather_from_workdir(root)
            self.assertEqual(len(rows), 1)
            row_cfg = rows[0]["config_path"]
            self.assertTrue(row_cfg)
            self.assertEqual(Path(row_cfg), xml_file)
            with mock.patch("mup_tim_convert.convert",
                            return_value={"heights": [180.0], "outputs": []}) as m_conv, \
                 mock.patch("mup_weather_import.run", autospec=True,
                            return_value=_FakeRes(True, "wx ok")) as m_wx:
                res = bqt.execute_weather_batch(
                    rows, db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            self.assertTrue(res[0]["ok"])
            m_conv.assert_called_once()
            m_wx.assert_called_once()
            self.assertEqual(m_wx.call_args.kwargs.get("config_xml"), row_cfg)
            self.assertEqual(m_conv.call_args.kwargs.get("config_xml"), row_cfg)

    def test_config_xml_from_rc_owner(self):
        import wt_project_workdir_parser as wp
        self.assertEqual(wp.config_xml_from_rc({"configSource": "file", "configFilePath": "X"}), "X")
        self.assertEqual(wp.config_xml_from_rc({"configSource": "none", "configFilePath": "X"}), "")
        self.assertEqual(wp.config_xml_from_rc({"configSource": "FILE", "configFilePath": " X "}), "X")
        self.assertEqual(wp.config_xml_from_rc({}), "")
        self.assertEqual(wp.config_xml_from_rc({"configSource": "unknown", "configFilePath": "X"}), "")

    def test_probe_row_carries_config_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            coord = root / "03-WT输入" / "01-测风塔及机位点坐标"
            mast_dir = root / "03-WT输入" / "03-测风塔数据" / "M1"
            cfg_dir = root / "03-WT输入" / "03-测风塔数据" / "配置"
            coord.mkdir(parents=True)
            mast_dir.mkdir(parents=True)
            cfg_dir.mkdir(parents=True)
            (coord / "CFT信息.txt").write_text("M1 121.4 31.2 50 125\n", encoding="utf-8")
            xml_file = cfg_dir / "M1配置信息.xml"
            xml_file.write_text("<XMLSettings><DefaultHeight>180</DefaultHeight></XMLSettings>", encoding="utf-8")
            tim_file = mast_dir / "M1-tim.txt"
            tim_file.write_text(
                "Latitude = N 31.2\n"
                "Longitude = E 121.4\n"
                "Elevation = 50\n"
                "Date\tCh2_Anem_180.00m_SE_Avg_m/s\n"
                "2024-01-01 00:00\t6.5\n",
                encoding="utf-8",
            )
            rows = bqt.probe_weather_from_workdir(root)
            self.assertEqual(len(rows), 1)
            self.assertEqual(Path(rows[0]["config_path"]), xml_file)
            self.assertTrue(rows[0]["status"].startswith("就绪"))

    def test_weather_batch_internal_tim_uses_config_xml_for_heights(self):
        xml_text = (
            '<?xml version="1.0"?>\n'
            '<XMLSettings>\n'
            '  <Separator>4</Separator> <HeaderLineNumber>3</HeaderLineNumber> '
            '<FirstDataLineNumber>4</FirstDataLineNumber>\n'
            '  <SelectedEncoding>US-ASCII</SelectedEncoding> '
            '<DoesDateAndTimeShareColumn>true</DoesDateAndTimeShareColumn>\n'
            '  <DefaultHeight>140</DefaultHeight> '
            '<DateTimeFormat>yyyy/MM/dd HH:mm</DateTimeFormat>\n'
            '  <Columns>\n'
            '    <ColumnsSettings><Header>Ch1_Anem_140m_Avg_Rivesed [m/s]</Header>'
            '<DataSens>44</DataSens><Height /></ColumnsSettings>\n'
            '  </Columns>\n'
            '</XMLSettings>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            tim_file = p / "M1.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            cfg_dir = p / "配置"
            cfg_dir.mkdir()
            xml_file = cfg_dir / "M1配置信息.xml"
            xml_file.write_text(xml_text, encoding="utf-8")
            with mock.patch("mup_weather_import.run", autospec=True,
                            return_value=_FakeRes(True, "wx ok")) as m_wx:
                res = bqt.execute_weather_batch(
                    [{"name": "M1", "lon": "121.4", "lat": "31.2", "elev": "50",
                      "height": "", "tim_path": str(tim_file), "config_path": str(xml_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            self.assertTrue(res[0]["ok"])
            self.assertNotIn("缺测量高度", res[0]["message"])
            m_wx.assert_called_once()
            spec = m_wx.call_args.args[0]
            self.assertEqual(spec.heights, [140.0])
            self.assertEqual(m_wx.call_args.kwargs.get("config_xml"), str(xml_file))

    def test_weather_batch_falls_back_to_tim_parent_without_row_config_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            txt_file = p / "M1-tim.txt"
            txt_file.write_text("Date/Time\tMean 180m\n2024/01/01 00:00\t6.5\n", encoding="utf-8")
            xml_file = p / "M1配置信息.xml"
            xml_file.write_text("<XMLSettings><DefaultHeight>180</DefaultHeight></XMLSettings>", encoding="utf-8")
            with mock.patch("mup_tim_convert.convert",
                            return_value={"heights": [180.0], "outputs": []}) as m_conv, \
                 mock.patch("mup_weather_import.run", autospec=True,
                            return_value=_FakeRes(True, "wx ok")) as m_wx:
                res = bqt.execute_weather_batch(
                    [{"name": "M1", "lon": "121.4", "lat": "31.2", "elev": "50",
                      "height": "180", "tim_path": str(txt_file)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            self.assertTrue(res[0]["ok"])
            self.assertEqual(Path(m_conv.call_args.kwargs.get("config_xml")), xml_file)
            self.assertEqual(Path(m_wx.call_args.kwargs.get("config_xml")), xml_file)

    def test_weather_batch_rejects_missing_config_xml_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            tim_file = p / "M1.tim"
            tim_file.write_bytes(b"\x0bVERSION2.0\n")
            missing_xml = p / "does_not_exist.xml"
            with mock.patch("mup_weather_import.run", autospec=True) as m_wx:
                res = bqt.execute_weather_batch(
                    [{"name": "M1", "lon": "121.4", "lat": "31.2", "elev": "50",
                      "height": "140", "tim_path": str(tim_file), "config_path": str(missing_xml)}],
                    db="MUPLocalDb_verify", vault_root=tmp, apply=False,
                    allow_prod=False, on_existing="fail", out_root=tmp)
            m_wx.assert_not_called()
            self.assertFalse(res[0]["ok"])
            self.assertEqual(res[0]["code"], ImportCode.INPUT)
            self.assertIn("按塔配置 XML 已不存在", res[0]["message"])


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

    def test_add_weather_files_reports_skipped(self):
        dlg = bqt.BatchToolsWorkbenchQt(
            None,
            initial_tab=bqt.BatchToolsWorkbenchQt.TAB_WEATHER,
            default_db="MUPLocalDb_verify",
        )
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tim_file = Path(tmp) / "M1.tim"
                tim_file.write_bytes(b"\x0bVERSION2.0\n")
                ti_file = Path(tmp) / "M1-TI.txt"
                ti_file.write_text("ti", encoding="utf-8")
                with mock.patch.object(bqt.QMessageBox, "information") as m_info:
                    dlg.add_weather_files([tim_file, ti_file])
            self.assertEqual(dlg._weather_table.rowCount(), 1)
            m_info.assert_called_once()
            self.assertIn("M1-TI.txt", m_info.call_args.args[2])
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

    def test_export_tab_has_overwrite_checkbox_default_off(self):
        dlg = bqt.BatchToolsWorkbenchQt(None)
        try:
            self.assertTrue(hasattr(dlg, "_export_overwrite_cb"))
            self.assertIs(dlg._export_overwrite_cb.isChecked(), False)
        finally:
            dlg.close()

    def test_vault_combo_editable_candidates_and_non_native_dialog(self):
        dlg = bqt.BatchToolsWorkbenchQt(
            None,
            default_db="MUPLocalDb_verify",
            vault_candidates=[r"D:\vault_a", r"D:\vault_b"],
            vault_suggester=lambda db: "ftp://svc@10.0.0.1:21" if db == "PROD_DB" else "",
        )
        try:
            self.assertTrue(hasattr(dlg, "_vault_combo"))
            self.assertTrue(dlg._vault_combo.isEditable())
            self.assertEqual(dlg._vault_combo.currentText(), "")
            items = [dlg._vault_combo.itemText(i) for i in range(dlg._vault_combo.count())]
            self.assertEqual(items, [r"D:\vault_a", r"D:\vault_b"])

            dlg._db_combo.setCurrentText("PROD_DB")
            self.assertEqual(dlg._vault_combo.currentText(), "ftp://svc@10.0.0.1:21")

            with tempfile.TemporaryDirectory() as tmp:
                with mock.patch.object(bqt.QFileDialog, "getExistingDirectory", return_value=tmp) as m_dir:
                    dlg._pick_vault()
                m_dir.assert_called_once()
                self.assertIn(bqt.QFileDialog.Option.DontUseNativeDialog, m_dir.call_args.args)
                self.assertEqual(dlg._vault_combo.currentText(), tmp)
        finally:
            dlg.close()

    def test_export_scan_vault_runs_async_and_disables_button(self):
        import threading
        import time
        from PySide6.QtWidgets import QApplication

        entered = threading.Event()
        release = threading.Event()
        observed_thread_id = []

        def slow_list_cases(v_root):
            observed_thread_id.append(threading.get_ident())
            entered.set()
            release.wait(timeout=3.0)
            return [{"case": "11111111-2222-3333-4444-555555555555", "syntheses": [1, 2]}]

        dlg = bqt.BatchToolsWorkbenchQt(None, initial_tab=bqt.BatchToolsWorkbenchQt.TAB_EXPORT, default_vault="C:\\fake_vault")
        try:
            app = QApplication.instance()
            with mock.patch("mup_offline_export.list_vault_cases", side_effect=slow_list_cases):
                dlg._export_scan_vault()
                self.assertTrue(entered.wait(timeout=2.0))
                self.assertFalse(dlg._btn_export_scan.isEnabled())
                self.assertIn("正在扫描 Vault", dlg._summary_lbl.text())
                release.set()
                deadline = time.monotonic() + 3.0
                while dlg._scanning_vault and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(0.02)
            self.assertFalse(dlg._scanning_vault)
            self.assertTrue(dlg._btn_export_scan.isEnabled())
            self.assertEqual(dlg._export_table.rowCount(), 1)
            self.assertNotEqual(observed_thread_id[0], threading.get_ident())
        finally:
            release.set()
            dlg.close()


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

    def test_simple_vault_combo_refresh_and_pick_ctx(self):
        from tkinter import ttk
        app = LauncherApp(self.root)
        app._switch_ui_mode("simple")
        self.assertTrue(hasattr(app, "simple_vault_combo"))
        self.assertIsInstance(app.simple_vault_combo, ttk.Combobox)
        self.assertEqual(str(app.simple_vault_combo.cget("state")), "normal")

        rows = [
            {"value": r"D:\vaults\v1", "label": "配置1", "ftp": False},
            {"value": "ftp://svc@10.102.96.50:21", "label": "配置2", "ftp": True},
        ]
        with mock.patch.object(app, "_simple_vault_rows", return_value=rows), \
             mock.patch.object(app, "_datalayer_vault_for_db", return_value="ftp://svc@10.102.96.50:21"):
            app.simple_db_var.set("MUP_MAIN")
        self.assertEqual(
            list(app.simple_vault_combo.cget("values")),
            [r"D:\vaults\v1", "ftp://svc@10.102.96.50:21"],
        )
        self.assertEqual(app.simple_vault_var.get(), "ftp://svc@10.102.96.50:21")

        # 候选获取失败时退化为空列表，不阻断 UI
        with mock.patch.object(app, "_simple_vault_rows", side_effect=RuntimeError("boom")):
            app._simple_refresh_vault_candidates()
        self.assertEqual(tuple(app.simple_vault_combo.cget("values") or ()), ())

        # 点击浏览走自绘选择器并写回 simple_vault_var
        with mock.patch.object(app, "_simple_pick_directory", return_value=r"D:\picked_vault") as m_pick:
            app._simple_pick_vault_ctx()
        m_pick.assert_called_once()
        self.assertEqual(m_pick.call_args.kwargs.get("title"), "选择分步执行共用 Vault 目录")
        self.assertEqual(app.simple_vault_var.get(), r"D:\picked_vault")


if __name__ == "__main__":
    unittest.main()
