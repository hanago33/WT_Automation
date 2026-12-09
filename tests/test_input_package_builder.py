# encoding: utf-8
"""原始输入 → 标准工作包生成器测试（无 GUI、无数据库）。"""

import os
import shutil
import tempfile
import unittest

import openpyxl

import mup_turbine_import
import wt_input_package_builder as B
import wt_project_workdir_parser as P


def _write(path, text, encoding="utf-8", newline=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding=encoding, newline=newline) as handle:
        handle.write(text)
    return path


def _tim_text(lat, lon, swapped=False, start="2024/03/01 00:00",
              end="2024/03/02 23:50", speed_height="180 m",
              dir_height=None):
    speed_header = "Speed {} Synthesized Revised [m/s]".format(speed_height)
    dir_header = "Direction {} Synthesized Revised [°]".format(
        dir_height or speed_height)
    if swapped:
        header = "Date/Time\t{}\t{}\t".format(dir_header, speed_header)
        rows = [
            "{}\t31.9\t10.180".format(start),
            "{}\t205.2\t10.590".format(end),
        ]
    else:
        header = "Date/Time\t{}\t{}\t".format(speed_header, dir_header)
        rows = [
            "{}\t10.180\t31.9".format(start),
            "{}\t10.590\t205.2".format(end),
        ]
    return "\r\n".join([
        "Created 2024/01/01 00:00 by test",
        "",
        "Latitude = N {}".format(lat),
        "Longitude = E {}".format(lon),
        "Elevation = 1 m",
        "Calm threshold = 0 m/s",
        "",
        "Included flags: <Unflagged data>",
        "Excluded flags: ",
        "",
        "Time stamps indicate the beginning of the time step.",
        "",
        header,
    ] + rows) + "\r\n"


def _make_power_xlsx(path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet["A1"] = "功率"
    sheet["B1"] = "风叶直径"
    sheet["C1"] = "功率曲线"
    sheet["E1"] = "当前空气密度"
    sheet["A2"] = 10000
    sheet["B2"] = 230
    sheet["C2"] = "原 429 版"
    sheet["E2"] = 1.215
    sheet["A3"] = " "
    headers = ["标准的", "风速", "特性曲线", "推力系数", "CP曲线",
               "当前空气密度 ", "特性曲线", "推力系数", "CP曲线"]
    for index, value in enumerate(headers, start=1):
        sheet.cell(row=4, column=index, value=value)
    sheet["A5"] = 1.225
    sheet["F5"] = 1.215
    rows = [
        # 风速, 标准功率, 标准推力, 标准Cp, 实际功率, 实际推力, 实际Cp
        ("2.5", "5", "1.048", "0.013", "5", "1.048", "0.013"),
        ("3.0", "120", "0.964", "0.175", "118", "0.964", "0.173"),
        ("4.0", "599", "0.789", "0.368", "592", "0.789", "0.366"),
        ("25.0", "7500", "0.035", "0.429", "7500", "0.041", "0.429"),
    ]
    for offset, values in enumerate(rows, start=5):
        sheet.cell(row=offset, column=2, value=values[0])
        sheet.cell(row=offset, column=3, value=values[1])
        sheet.cell(row=offset, column=4, value=values[2])
        sheet.cell(row=offset, column=5, value=values[3])
        sheet.cell(row=offset, column=7, value=values[4])
        sheet.cell(row=offset, column=8, value=values[5])
        sheet.cell(row=offset, column=9, value=values[6])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    book.save(path)
    book.close()
    return path


def _make_raw_input(root):
    _write(os.path.join(root, "CFT.txt"),
           "CS1801 40392117.321 4338650.957 180\r\n"
           "CS1802 40390128.201 4342815.228 180\r\n")
    _write(os.path.join(root, "JWD.txt"),
           "180CS_F1 40388442.539 4339637.935 180\r\n"
           "180CS_F2 40389232.010 4339726.640 180\r\n")
    # CS1801 故意把风向放在风速前面，验证生成器会按表头换回来。
    _write(os.path.join(root, "CS1801", "CS1801-180m-tim.txt"),
           _tim_text("39.174788", "118.751564", swapped=True),
           encoding="gb18030")
    _write(os.path.join(root, "CS1802", "CS1802-180m-tim.txt"),
           _tim_text("39.212039", "118.727875", swapped=False),
           encoding="gb18030")
    _write(os.path.join(root, "CS1801", "CS1801-180m-TI.txt"),
           "25\r\n1 0.1 0.2\r\n", encoding="gb18030")
    _write(os.path.join(root, "CS1801", "CS1801-180m-TISD.txt"),
           "25\r\n1 0.3 0.4\r\n", encoding="gb18030")
    _write(os.path.join(root, "CS1802", "CS1802-180m-TI.txt"),
           "25\r\n1 0.5 0.6\r\n", encoding="gb18030")
    _write(os.path.join(root, "CS1802", "CS1802-180m-TISD.txt"),
           "25\r\n1 0.7 0.8\r\n", encoding="gb18030")
    _make_power_xlsx(os.path.join(
        root, "功率曲线_WT10000D230_202612091132268948.xlsx"))
    return root


class PowerCurveParseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wt_pkg_curve_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.xlsx = _make_power_xlsx(os.path.join(
            self.tmp, "功率曲线_WT10000D230_202612091132268948.xlsx"))

    def test_metadata_and_two_curves(self):
        curve = B.parse_power_curve_xlsx(self.xlsx)
        self.assertEqual(curve["model"], "WT10000D230")
        self.assertEqual(curve["rated_power"], 10000.0)
        self.assertEqual(curve["rotor_diameter"], 230.0)
        self.assertEqual(curve["standard_density"], 1.225)
        self.assertEqual(curve["actual_density"], 1.215)
        self.assertEqual(curve["standard"]["cp_max"], 0.429)
        self.assertEqual(curve["actual"]["cp_max"], 0.429)
        self.assertEqual(curve["standard"]["points"][0][0], 2.5)
        self.assertEqual(curve["actual"]["points"][1][1], 118.0)


class ScanRawInputTests(unittest.TestCase):
    def test_unrelated_xlsx_is_ignored(self):
        tmp = tempfile.mkdtemp(prefix="wt_pkg_scan_")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        curve = _make_power_xlsx(os.path.join(
            tmp, "功率曲线_WT10000D230_202612091132268948.xlsx"))
        book = openpyxl.Workbook()
        sheet = book.active
        sheet["A1"] = "会议记录"
        sheet["B2"] = "无关内容"
        other = os.path.join(tmp, "会议记录.xlsx")
        book.save(other)
        book.close()
        inventory = B.scan_raw_input(tmp)
        self.assertEqual(inventory.power_curves, [curve])
        self.assertIn(other, inventory.ignored)


class CoordinateTests(unittest.TestCase):
    def test_zone_from_easting(self):
        self.assertEqual(B.zone_from_easting(40392117.321), 40)
        self.assertEqual(B.zone_from_easting(43555697.968), 43)

    def test_full_width_comma(self):
        tmp = tempfile.mkdtemp(prefix="wt_pkg_coord_")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = _write(os.path.join(tmp, "CFT.txt"),
                      "CS1801，40392117.321，4338650.957，180\r\n")
        rows = B.parse_coordinate_file(path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].name, "CS1801")
        self.assertEqual(rows[0].height, 180.0)


class BuildPackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wt_pkg_build_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.raw = _make_raw_input(os.path.join(self.tmp, "原始输入"))
        self.out = os.path.join(self.tmp, "标准工作包")

    def _build(self, **overrides):
        params = dict(density_mode="both", variant="CS", curve_tag="AT",
                      manufacturer="CRRC", cut_in=3.0)
        params.update(overrides)
        return B.build_package(self.raw, self.out, **params)

    def test_layout_and_cft_info_use_each_mast_own_tim(self):
        report = self._build()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["zone"], 40)
        self.assertTrue(os.path.isdir(os.path.join(self.out, "03-WT输入")))
        self.assertTrue(os.path.isdir(os.path.join(self.out, "04-WT输出")))
        info = os.path.join(self.out, "03-WT输入", "测风塔及机位点坐标",
                            "CFT信息.txt")
        with open(info, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("CS1801 118.751564 39.174788 1 180 40392117.321 4338650.957", text)
        self.assertIn("CS1802 118.727875 39.212039 1 180 40390128.201 4342815.228", text)
        self.assertTrue(os.path.isfile(os.path.join(
            self.out, "03-WT输入", "测风塔及机位点坐标", "CFT_CGCS2000 40.txt")))
        self.assertTrue(os.path.isfile(os.path.join(
            self.out, "03-WT输入", "测风塔及机位点坐标", "JWD_CGCS2000 40.txt")))

    def test_tim_column_swap_and_date_range(self):
        report = self._build()
        self.assertTrue(report["ok"], report)
        tim = os.path.join(
            self.out, "03-WT输入", "测风数据", "CS1801",
            "CS1801-20240301-20240303-180m-tim.txt")
        self.assertTrue(os.path.isfile(tim), tim)
        with open(tim, encoding="gb18030") as handle:
            lines = handle.read().splitlines()
        self.assertTrue(lines[12].startswith("Date/Time\tSpeed"))
        cells = lines[13].split("\t")
        self.assertEqual(cells[0], "2024/03/01 00:00")
        self.assertEqual(cells[1], "10.180")
        self.assertEqual(cells[2], "31.9")

    def test_ti_tisd_and_config_xml_are_generated(self):
        report = self._build()
        self.assertTrue(report["ok"], report)
        mast_dir = os.path.join(self.out, "03-WT输入", "测风数据", "CS1801")
        for name in ("CS1801-20240301-20240303-180m-TI.txt",
                     "CS1801-20240301-20240303-180m-TISD.txt",
                     "CS1801配置信息.xml"):
            self.assertTrue(os.path.isfile(os.path.join(mast_dir, name)), name)
        with open(os.path.join(mast_dir, "CS1801配置信息.xml"),
                  encoding="utf-8") as handle:
            xml = handle.read()
        self.assertIn("<DefaultHeight>180</DefaultHeight>", xml)
        self.assertIn("Speed 180 m Synthesized Revised [m/s]", xml)

    def test_wtg_two_densities_drop_2_5_and_cut_out(self):
        report = self._build()
        self.assertTrue(report["ok"], report)
        curve_dir = os.path.join(self.out, "03-WT输入", "功率曲线")
        standard = os.path.join(curve_dir, "WT10000D230CS_AT-Cp0.429_1.225.wtg")
        actual = os.path.join(curve_dir, "WT10000D230CS_AT-Cp0.429_1.215.wtg")
        self.assertTrue(os.path.isfile(standard), standard)
        self.assertTrue(os.path.isfile(actual), actual)
        for path, density in ((standard, 1.225), (actual, 1.215)):
            parsed = mup_turbine_import.parse_wtg(path)
            self.assertTrue(parsed.ok, parsed.message)
            points = parsed.data["points"]
            self.assertEqual(len(points), 3)
            self.assertEqual(points[0]["wind_speed"], 3.0)
            self.assertEqual(points[-1]["wind_speed"], 25.0)
            self.assertAlmostEqual(parsed.data["wtg_meta"]["air_density"], density)
            with open(path, encoding="utf-8") as handle:
                xml = handle.read()
            self.assertIn('ManufacturerName="CRRC"', xml)
            self.assertIn("<Height>180.0</Height>", xml)
            self.assertIn('HighSpeedCutOut="25.0"', xml)

    def test_existing_project_parser_reads_generated_package(self):
        report = self._build()
        self.assertTrue(report["ok"], report)
        summary = P.summarize_project_work_dir(self.out)
        self.assertIsNotNone(summary)
        masts = {mast["mastName"]: mast for mast in summary["masts"]}
        self.assertEqual(masts["CS1801"]["longitude"], "118.751564")
        self.assertEqual(masts["CS1802"]["latitude"], "39.212039")
        self.assertEqual(len(summary["turbine_curves"]), 2)
        # 默认曲线必须是 1.225 标准空气密度（不是排序靠前的 _1.215）。
        self.assertTrue(summary["turbine_curve"].endswith("_1.225.wtg"),
                        summary["turbine_curve"])
        self.assertEqual(summary["cp_version"], "AT-Cp0.429_1.225")
        for item in summary["mast_data"]:
            self.assertTrue(item["tim"].endswith("-tim.txt"))
            self.assertTrue(item["ti"].endswith("-TI.txt"))
            self.assertTrue(item["tis"].endswith("-TISD.txt"))
            self.assertTrue(item["config_xml"].endswith("配置信息.xml"))

    def test_looks_like_raw_input(self):
        self.assertTrue(B.looks_like_raw_input(self.raw))
        report = self._build()
        self.assertTrue(report["ok"], report)
        self.assertFalse(B.looks_like_raw_input(self.out))

    def test_overwrite_requires_flag_and_backs_up(self):
        first = self._build()
        self.assertTrue(first["ok"], first)
        second = self._build()
        self.assertFalse(second["ok"])
        self.assertTrue(any("覆盖" in error for error in second["errors"]))
        third = B.build_package(self.raw, self.out, overwrite=True)
        self.assertTrue(third["ok"], third)
        self.assertTrue(third["backup"])
        self.assertTrue(os.path.isdir(third["backup"]))

    def test_tim_header_heights_corrected_to_cft_hub(self):
        # 现场导出：风速 140 m、风向 138 m，但 CFT 轮毂高 180 m。
        _write(os.path.join(self.raw, "CS1801", "CS1801-180m-tim.txt"),
               _tim_text("39.174788", "118.751564",
                         speed_height="140 m", dir_height="138 m"),
               encoding="gb18030")
        report = self._build()
        self.assertTrue(report["ok"], report)
        self.assertTrue(any("不一致" in warning for warning in report["warnings"]))
        tim = os.path.join(
            self.out, "03-WT输入", "测风数据", "CS1801",
            "CS1801-20240301-20240303-180m-tim.txt")
        with open(tim, encoding="gb18030") as handle:
            lines = handle.read().splitlines()
        self.assertIn("Speed 180 m", lines[12])
        self.assertIn("Direction 180 m", lines[12])
        self.assertNotIn("140", lines[12])
        self.assertNotIn("138", lines[12])
        with open(os.path.join(
                self.out, "03-WT输入", "测风数据", "CS1801",
                "CS1801配置信息.xml"), encoding="utf-8") as handle:
            xml = handle.read()
        self.assertIn("Speed 180 m", xml)
        self.assertIn("Direction 180 m", xml)

    def test_missing_power_curve_is_warning_not_error(self):
        for name in os.listdir(self.raw):
            if name.lower().endswith(".xlsx"):
                os.remove(os.path.join(self.raw, name))
        report = self._build()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["power_curves"], [])
        self.assertTrue(any("项目参数设置" in warning
                            for warning in report["warnings"]), report["warnings"])
        self.assertTrue(os.path.isfile(os.path.join(
            self.out, "03-WT输入", "测风数据", "CS1801",
            "CS1801-20240301-20240303-180m-tim.txt")))

    def test_jwd_mixed_hub_uses_majority(self):
        # 3 个机位 180 m、1 个 160 m → 绘图/曲线轮毂高取 180。
        _write(os.path.join(self.raw, "JWD.txt"),
               "180CS_F1 40388442.539 4339637.935 180\r\n"
               "180CS_F2 40389232.010 4339726.640 180\r\n"
               "180CS_F3 40390153.567 4339814.735 180\r\n"
               "180CS_F4 40391031.494 4339907.110 160\r\n")
        report = self._build()
        self.assertTrue(report["ok"], report)
        self.assertTrue(any("混排" in warning for warning in report["warnings"]))
        curve = os.path.join(
            self.out, "03-WT输入", "功率曲线", "WT10000D230CS_AT-Cp0.429_1.225.wtg")
        with open(curve, encoding="utf-8") as handle:
            xml = handle.read()
        self.assertIn("<Height>180.0</Height>", xml)
        summary = P.summarize_project_work_dir(self.out)
        self.assertEqual(summary["drawing_hub_height"], "180")
        self.assertEqual(summary["drawing_hub_height_source"], "JWD")
        import wt_wizard_defaults as W
        rows = W.preview_param_defaults(summary)
        self.assertEqual(rows["mappingHeight"]["value"], "180")
        self.assertIn("JWD", rows["mappingHeight"]["hint"])
        # ⑤ 人工覆盖仍然优先。
        rows = W.preview_param_defaults(summary, {"mappingHeight": "160"})
        self.assertEqual(rows["mappingHeight"]["value"], "160")


class TargetResolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wt_pkg_resolve_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.project = os.path.join(self.tmp, "项目工作包")
        self.raw = os.path.join(self.project, "00-原始输入")
        _make_raw_input(self.raw)
        os.makedirs(os.path.join(self.project, "03-WT输入", "地形图"))

    def test_project_with_00_raw_input_merges_into_same_root(self):
        resolved = B.resolve_project_target(self.project)
        self.assertEqual(os.path.normcase(resolved["raw_input"]),
                         os.path.normcase(os.path.abspath(self.raw)))
        self.assertEqual(os.path.normcase(resolved["project_root"]),
                         os.path.normcase(os.path.abspath(self.project)))
        self.assertEqual(resolved["mode"], "merge")

    def test_selecting_00_raw_input_itself_uses_parent(self):
        resolved = B.resolve_project_target(self.raw)
        self.assertEqual(os.path.normcase(resolved["project_root"]),
                         os.path.normcase(os.path.abspath(self.project)))
        self.assertEqual(resolved["mode"], "merge")

    def test_plain_raw_folder_falls_back_to_sibling_package(self):
        plain = os.path.join(self.tmp, "随便给的原始输入")
        _make_raw_input(plain)
        resolved = B.resolve_project_target(plain)
        self.assertEqual(resolved["mode"], "create")
        self.assertEqual(os.path.basename(resolved["project_root"]),
                         "自动化工作包")


class MergeIntoProjectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wt_pkg_merge_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.project = os.path.join(self.tmp, "项目工作包")
        self.raw = os.path.join(self.project, "00-原始输入")
        _make_raw_input(self.raw)
        self.terrain = _write(
            os.path.join(self.project, "03-WT输入", "地形图", "keep.tif"),
            "terrain")
        self.output_file = _write(
            os.path.join(self.project, "04-WT输出", "keep.txt"), "result")

    def test_merge_preserves_user_files_and_backs_up_old_generated(self):
        first = B.build_package(self.raw, self.project, overwrite=True)
        self.assertTrue(first["ok"], first)
        self.assertTrue(os.path.isfile(self.terrain))
        self.assertTrue(os.path.isfile(self.output_file))
        generated = os.path.join(
            self.project, "03-WT输入", "测风数据", "CS1801",
            "CS1801-20240301-20240303-180m-tim.txt")
        self.assertTrue(os.path.isfile(generated))
        second = B.build_package(self.raw, self.project, overwrite=True)
        self.assertTrue(second["ok"], second)
        self.assertTrue(second["backup"])
        self.assertTrue(os.path.isdir(os.path.join(
            second["backup"], "03-WT输入", "测风数据", "CS1801")))
        self.assertTrue(os.path.isfile(self.terrain))
        self.assertTrue(os.path.isfile(self.output_file))

    def test_merge_without_overwrite_refuses_existing_generated(self):
        first = B.build_package(self.raw, self.project, overwrite=True)
        self.assertTrue(first["ok"], first)
        second = B.build_package(self.raw, self.project)
        self.assertFalse(second["ok"])
        self.assertTrue(any("覆盖" in error for error in second["errors"]))


class WtgNamingTests(unittest.TestCase):
    def test_density_suffix_does_not_change_model(self):
        standard_model, standard_version = P._parse_wtg_filename(
            r"C:\x\WT10000D230CS_AT-Cp0.429_1.225.wtg")
        actual_model, actual_version = P._parse_wtg_filename(
            r"C:\x\WT10000D230CS_AT-Cp0.429_1.215.wtg")
        self.assertEqual(standard_model, "WT10000D230CS")
        self.assertEqual(actual_model, "WT10000D230CS")
        self.assertEqual(standard_version, "AT-Cp0.429_1.225")
        self.assertEqual(actual_version, "AT-Cp0.429_1.215")

    def test_default_wtg_prefers_standard_density(self):
        actual = r"C:\x\WT10000D230CS_AT-Cp0.429_1.215.wtg"
        standard = r"C:\x\WT10000D230CS_AT-Cp0.429_1.225.wtg"
        # 文件名排序 _1.215 在前，但默认必须挑 1.225。
        self.assertEqual(P._pick_default_wtg([actual, standard]), standard)
        self.assertEqual(P._pick_default_wtg([actual]), actual)


if __name__ == "__main__":
    unittest.main()
