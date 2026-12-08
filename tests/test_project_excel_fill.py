# encoding: utf-8
"""mup_project_excel_fill：项目文件夹 → Excel 全链工作簿的纯映射 / 集成 / Launcher helper 测试。

三组：
  1. 纯映射单测（合成 summary dict，不读真实项目文件夹）；
  2. 示例项目文件夹集成（默认跳过不存在时），验证回读后无 schema 外列且 ok=True；
  3. Launcher 纯 helper（不建 Tk）：默认路径、副本库白名单、退出码文案。
"""
from __future__ import annotations

import math
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mup_excel_build as eb
import mup_project_excel_fill as fill

ROOT = Path(__file__).resolve().parents[1]
# 示例项目文件夹（开发/手工验证用，只读）；不存在时整组跳过，可用环境变量指向别的项目
EXAMPLE_PATH = os.environ.get(
    "WT_EXCEL_CHAIN_EXAMPLE", r"C:\Users\liao\Desktop\202608_Test\202608_Test")


def _point(name, category, x, y, z=125.0):
    return {"name": name, "category": category, "x": x, "y": y, "z": z}


_TIM_DIR = tempfile.mkdtemp(prefix="excel_chain_tim_")


def _tim_file(name, height="180.00"):
    """Windographer 文本导出（真实形态：Tab 分隔，第 13 行列头）。

    真实导出是 12 行文件头 + 第 13 行列头 + 数据行（与 C1832配置信息.xml 的
    HeaderLineNumber=13 / FirstDataLineNumber=14 一致）。早期夹具把通道名首尾相连
    塞在一行里，那是为了测「无分隔符」解析；但风向扇区推导按真实形态读第 13 行，
    所以这里统一成真实布局——两条通道都在同一行列头里，仍能覆盖高度解析。
    """
    path = os.path.join(_TIM_DIR, name)
    lines = [
        "Created 2026/6/25 by Windographer 4.0.27",
        "",
        "Latitude = N 46.337733",
        "Longitude = E 129.723439",
        "Elevation = 101 m",
        "Calm threshold = 0 m/s",
        "",
        "Included flags: <Unflagged data>",
        "Excluded flags: ",
        "",
        "Time stamps indicate the beginning of the time step.",
        "",
        "Date/Time\tCh2_Anem_{h}m_SE_Avg_m/s [m/s]\t"
        "Ch13_Vane_{h}m_N_Avg_Deg []\t".format(h=height),
        # 每 22.5° 至少一条，保证 16 扇区都有数据
        "2023/04/02 00:00\t3.991\t%.1f" % 0.0,
        "2023/04/02 00:10\t4.100\t%.1f" % 30.0,
        "2023/04/02 00:20\t4.200\t%.1f" % 200.0,
    ]
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return path


def _write_dem_tif(path, *, origin_x, origin_y, sx=100.0, sy=100.0,
                   width=120, height=112, nodata=None):
    """合成单波段 float32 GeoTIFF（tiepoint=左上角像元中心，值=1000+row+col*0.01）。

    返回 numpy 数组，供测试按同一约定复算期望值。
    """
    from PIL import Image
    import numpy as np

    values = (1000.0 + np.arange(height)[:, None]
              + np.arange(width)[None, :] * 0.01).astype("float32")
    info = {
        33550: (float(sx), float(sy), 0.0),
        33922: (0.0, 0.0, 0.0, float(origin_x), float(origin_y), 0.0),
    }
    if nodata is not None:
        info[42113] = str(nodata)
    Image.fromarray(values, mode="F").save(path, tiffinfo=info)
    return values


def _bilinear_expected(values, *, origin_x, origin_y, sx, sy, x, y):
    """按 MUP 口径（像元中心 + 四邻双线性）复算期望地面高程。"""
    col_f = (x - origin_x) / sx - 0.5
    row_f = (origin_y - y) / sy - 0.5
    c0 = int(math.floor(col_f))
    r0 = int(math.floor(row_f))
    dc, dr = col_f - c0, row_f - r0
    height, width = values.shape
    c0, c1 = min(max(c0, 0), width - 1), min(max(c0 + 1, 0), width - 1)
    r0, r1 = min(max(r0, 0), height - 1), min(max(r0 + 1, 0), height - 1)
    value = ((1 - dr) * (1 - dc) * values[r0, c0]
             + (1 - dr) * dc * values[r0, c1]
             + dr * (1 - dc) * values[r1, c0]
             + dr * dc * values[r1, c1])
    return round(float(value), 2)


def _summary(**overrides):
    """合成 summary（形状照 summarize_project_work_dir）。"""
    data = {
        "project_name": "SYNTH",
        "work_dir": r"C:\projects\SYNTH",
        "projection_abbrev": "CGCS2000 43",
        "terrain_file": r"C:\projects\SYNTH\03-WT输入\02-地形图\terrain.tif",
        "terrain_name": "terrain",
        "terrain_selection": "crs_4531",
        "turbine_curve": r"C:\projects\SYNTH\04-功率曲线\WT6250D220_A.4.wtg",
        "turbine_type": "WT6250D220_A.4",
        "cp_version": "华润Ⅰ类-0.429",
        "turbine_description": "WT6250D220 (6250 kW)",
        "thrust_curve": "",
        "config_file": "",
        "config_source": "none",
        "roughness_file": "",
        "roughness_index": "ESA2020.txt",
        "roughness_source": "builtin",
        "mast_ids": ["M1", "M2"],
        "masts": [
            {"mastName": "M1", "longitude": "129.1", "latitude": "46.1", "elevation": "101",
             "hubHeight": "125", "utmX": "43555697.968", "utmY": "5133880.894",
             "meteoName": "M1_125_Auto"},
            {"mastName": "M2", "longitude": "129.2", "latitude": "46.2", "elevation": "98",
             "hubHeight": "120", "utmX": "43557000.000", "utmY": "5136000.000",
             "meteoName": "M2_120_Auto"},
        ],
        "mast_data": [
            {"mastName": "M1", "tim": _tim_file("m1-tim.txt"),
             "ti": r"C:\projects\SYNTH\m1-TI.txt", "tis": r"C:\projects\SYNTH\m1-TISD.txt"},
            {"mastName": "M2", "tim": _tim_file("m2-tim.txt"),
             "ti": r"C:\projects\SYNTH\m2-TI.txt", "tis": r"C:\projects\SYNTH\m2-TISD.txt"},
        ],
        "spatial_domain": {"square_domain": {"nw_corner": {"x": 1.0, "y": 2.0},
                                             "se_corner": {"x": 3.0, "y": 4.0}}},
        "domain_center_x": "43552948.938",
        "domain_center_y": "5144983.166",
        "domain_radius_r": "19237",
        "domain_nw_x": "43539346.7",
        "domain_nw_y": "5158585.4",
        "domain_se_x": "43566551.2",
        "domain_se_y": "5131380.9",
        "output_dir": "",
        "output_masts": [],
    }
    data.update(overrides)
    return data


SYNTH_POINTS = [
    _point("M1", "CFT", 43555697.968, 5133880.894),
    _point("M2", "CFT", 43557000.0, 5136000.0),
    _point("JWD1", "JWD", 43557986.525, 5136125.583),
    _point("JWD2", "JWD", 43547911.351, 5144931.285),
]


class TestBuildRowsMapping(unittest.TestCase):
    """纯映射：不读文件、不写盘，只断言行形状与取值来源。"""

    def setUp(self):
        self.rows, self.warnings, self.missing, self.errors = fill.build_rows(
            _summary(), SYNTH_POINTS)

    def test_no_errors(self):
        self.assertEqual(self.errors, [])
        self.assertEqual(set(self.rows), set(fill.GENERATED_SHEETS))

    def test_project_row(self):
        # 地图定位由站点中心按工程 EPSG 反算 WGS84（不再是模板占位值）
        row = self.rows["project"][0]
        self.assertEqual(row["name"], "SYNTH")
        self.assertAlmostEqual(row["latitude"], 46.437824, places=5)
        self.assertAlmostEqual(row["longitude"], 129.688991, places=5)

    def test_site_row_center_radius(self):
        row = self.rows["site"][0]
        self.assertEqual(row["name"], "SYNTH")
        self.assertAlmostEqual(row["center-x"], 43552948.938)
        self.assertAlmostEqual(row["center-y"], 5144983.166)
        self.assertEqual(row["radius"], 19237)
        self.assertEqual(row["epsg"], 4531)
        self.assertIn("SYNTH", row["description"])

    def test_mapping_row_height_prefers_wtg_hub_over_mast_height(self):
        # 内网实测：观风塔测量高 125、风机轮毂 140 → 绘图高度必须是 140
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(turbine_curves=[
                {"wtg": "a.wtg", "model": "WT6250D220_A.4", "version": "华润Ⅰ类-0.429",
                 "air_density": "1.225", "hub_height": "140"}]),
            SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertEqual(rows["mapping"][0]["height"], 140.0)

    def test_mapping_row_height_override_wins(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"mapping_height": "160"})
        self.assertEqual(errors, [])
        self.assertEqual(rows["mapping"][0]["height"], 160.0)

    def test_zone40_project_stamps_4528_on_site(self):
        # 工程投影唯一口径 = 数据声明：40 带坐标 + crs_4528 → site.epsg=4528
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(terrain_selection="crs_4528", terrain_epsg="",
                     domain_center_x="40533190.0", domain_center_y="5130516.0"),
            SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertEqual(rows["site"][0]["epsg"], 4528)
        self.assertEqual(rows["terrain"][0]["target-epsg"], 4528)

    def test_missing_terrain_epsg_falls_back_to_center_band_prefix(self):
        # 内网首跑实测：tif/资料库无 EPSG 声明时旧逻辑直接 error；坐标前缀 40 带
        # 已足以定投影，按 4528 推断并给出告警，不逼用户先手工填。
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(terrain_epsg="", terrain_selection="unique",
                     domain_center_x="40533190.0", domain_center_y="5130516.0"),
            SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertEqual(rows["site"][0]["epsg"], 4528)
        self.assertTrue(any("带号前缀" in w and "4528" in w for w in warnings), warnings)

    def test_geographic_terrain_epsg_does_not_become_project_projection(self):
        """内网 2026-12-07：经纬度 tif（4326）不能当工程投影。

        用户把 NASADEM（EPSG:4326）放进项目文件夹后，site 第 2 行被判
        「EPSG:4326 不在内置模板族」；采样目标也被错误地传成 4326，导致元素
        坐标不换算、全部判越界。工程投影必须按站点坐标带号取 4528；tif 的
        4326 只用于它自身的登记/采样换算。
        """
        try:
            import PIL  # noqa: F401
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest("Pillow/numpy 不可用")
        tmp = tempfile.mkdtemp(prefix="excel_chain_geographic_")
        self.addCleanup(shutil.rmtree, tmp, True)
        tif = os.path.join(tmp, "n35_e115_nasadem.tif")
        _write_dem_tif(tif, origin_x=129.65, origin_y=46.45, sx=0.001, sy=0.001,
                       width=4, height=4)
        summary = _summary(
            terrain_file=tif, terrain_candidates=[tif],
            terrain_epsg="4326", terrain_selection="unique",
            domain_center_x="40390100.0", domain_center_y="5130516.0")
        captured = {}

        def _fake_sample(paths, points, target_epsg=None):
            captured["target_epsg"] = target_epsg
            return {"values": {}, "notes": [], "problems": [], "used_tifs": []}

        with mock.patch.object(fill.terrain_io, "sample_ground_elevations",
                               side_effect=_fake_sample):
            rows, warnings, _missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertEqual(rows["site"][0]["epsg"], 4528)
        # tif 自身的登记投影保持与 GeoKeys 一致（写者要求），不被工程投影顶替。
        self.assertEqual(rows["terrain"][0]["target-epsg"], 4326)
        # 采样目标必须是元素坐标的投影（工程 4528），不是 tif 的 4326。
        self.assertEqual(captured.get("target_epsg"), 4528)
        self.assertTrue(any("经纬度 EPSG:4326" in text and "4528" in text
                            for text in warnings), warnings)

    def test_missing_terrain_epsg_and_unprefixed_center_stays_error(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(terrain_epsg="", terrain_selection="unique",
                     domain_center_x="533190.0", domain_center_y="3164215.0"),
            SYNTH_POINTS)
        self.assertTrue([e for e in errors if "无法确定工程投影" in e], errors)

    def test_resolve_project_epsg_direct_cases(self):
        # 1. 显式平面 target_epsg 优先
        epsg, basis, warns = fill.resolve_project_epsg(
            {"terrain_epsg": 4326, "domain_center_x": 40390100}, target_epsg=4528)
        self.assertEqual(epsg, 4528)
        self.assertEqual(basis, "explicit")
        self.assertEqual(warns, [])

        # 2. 经纬度 tif + 40 带中心 X → 推断 4528 并给出提示
        epsg, basis, warns = fill.resolve_project_epsg(
            {"terrain_epsg": 4326, "domain_center_x": 40390100})
        self.assertEqual(epsg, 4528)
        self.assertEqual(basis, "inferred_from_center_x")
        self.assertTrue(any("4326" in w and "4528" in w for w in warns), warns)

        # 3. 显式经纬度 target_epsg=4326：不能当工程投影；有带号时推断并告警，无带号时返回 None
        epsg, basis, warns = fill.resolve_project_epsg(
            {"domain_center_x": 40390100}, target_epsg=4326)
        self.assertEqual(epsg, 4528)
        self.assertTrue(any("4326" in w and "4528" in w for w in warns), warns)
        epsg_none, basis_none, _ = fill.resolve_project_epsg(
            {"domain_center_x": 533190.0}, target_epsg=4326)
        self.assertIsNone(epsg_none)
        self.assertEqual(basis_none, "geographic_target_unresolved")
        # 且 build_rows 不得把 4326 写进 site 行，必须走经纬度错误分支
        _rows, _w, _m, errs = fill.build_rows(
            _summary(terrain_epsg="", domain_center_x="533190.0"),
            SYNTH_POINTS, overrides={"target_epsg": 4326})
        self.assertTrue(any("不能是经纬度 EPSG:4326" in e for e in errs), errs)

        # 4. 无声明且 X 无带号 → None
        epsg_u, basis_u, _ = fill.resolve_project_epsg(
            {"terrain_epsg": "", "domain_center_x": 533190.0})
        self.assertIsNone(epsg_u)
        self.assertEqual(basis_u, "unresolved")

    def test_mapping_row_height_from_turbine_reference(self):
        # 绘图高度必须来自项目（CFT/.wtg 轮毂高），不能落到金样 125 m
        row = self.rows["mapping"][0]
        self.assertIn("height", row)
        self.assertGreater(row["height"], 0)

    def test_terrain_row_is_tif_mode(self):
        row = self.rows["terrain"][0]
        self.assertEqual(row["site"], "SYNTH")
        self.assertEqual(row["tif"], _summary()["terrain_file"])
        self.assertEqual(row["terrain-name"], "terrain")
        self.assertEqual(row["target-epsg"], 4531)
        self.assertTrue(row["mount-site"])
        self.assertEqual(row["access-level"], 2)
        # 模板行是 mount-stream 模式，必须被清空（否则 validate 判二选一失败）
        self.assertIsNone(row["mount-stream"])

    def test_roughness_row(self):
        row = self.rows["roughness"][0]
        self.assertEqual(row["site"], "SYNTH")
        self.assertEqual(row["source"], fill.DEFAULT_ROUGHNESS_SOURCE)
        self.assertEqual(row["index-file"], "ESA2020.txt")

    def test_roughness_override_uses_manual_source_and_index(self):
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(roughness_source="project",
                     roughness_file=r"C:\projects\SYNTH\03-WT输入\05-粗糙度\MYROUGH.txt",
                     roughness_index="MYROUGH.txt"),
            SYNTH_POINTS,
            {"roughness_source": "WC10_2020", "roughness_index": "MYROUGH.txt"})
        self.assertEqual(errors, [])
        row = rows["roughness"][0]
        self.assertEqual(row["source"], "WC10_2020")
        self.assertEqual(row["index-file"], "MYROUGH.txt")
        self.assertTrue(any("人工指定 WC10_2020" in text for text in warnings), warnings)

    def test_cfd_threads_and_synthesis_parallel_core_overrides(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"cfd_threads": "8", "synthesis_parallel_core": "4"})
        self.assertEqual(errors, [])
        self.assertEqual(rows["cfd"][0]["threads"], "8")
        self.assertEqual(rows["synthesis"][0]["parallel-core"], 4)

    def test_nonpositive_core_overrides_are_errors(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"cfd_threads": "0", "synthesis_parallel_core": "-1"})
        self.assertTrue(any("CFD 计算核数" in text for text in errors), errors)
        self.assertTrue(any("综合并行核数" in text for text in errors), errors)

    def test_weather_rows_per_mast(self):
        rows = self.rows["weather"]
        self.assertEqual([row["name"] for row in rows], ["M1_125_Auto", "M2_120_Auto"])
        # height = 气象测量数据高度（tim 通道），不是轮毂高
        self.assertEqual([row["height"] for row in rows], [180.0, 180.0])
        self.assertAlmostEqual(rows[0]["lat"], 46.1)
        self.assertAlmostEqual(rows[0]["lon"], 129.1)
        self.assertEqual(rows[0]["elev"], 101.0)
        for row in rows:
            # 模板行的 tim-from（按库内气象名反查）必须清掉，否则与 tim/mast-txt 冲突
            self.assertIsNone(row["tim-from"])
            self.assertTrue(row.get("mast-txt") or row.get("tim"))

    def test_weather_windographer_text_uses_mast_txt(self):
        """非内部 .tim 必须走 mast-txt（写者 --tim 只收 VERSION2.0）。"""
        rows = self.rows["weather"]
        self.assertTrue(all(row.get("mast-txt") for row in rows))
        self.assertTrue(all("tim" not in row or row.get("tim") is None for row in rows))
        self.assertTrue(any("mast-txt" in text for text in self.warnings))

    def test_measurement_height_vs_hub_height(self):
        """两列取值来源不同：weather.height=tim 测量高度(180)、元素 z=CFT 塔高(125/120)。

        但**两者本应一致**（厂商问答第12期问题2：不一致时 MUP 综合配置会提醒），
        所以不一致要报「请核对」，不能说成「正常现象」。
        """
        weather = self.rows["weather"]
        self.assertEqual([row["height"] for row in weather], [180.0, 180.0])
        mast_elements = [row for row in self.rows["element"] if row["kind"] == "mast"]
        self.assertEqual([row["z"] for row in mast_elements], [125.0, 120.0])
        mismatch = [t for t in self.warnings if "不一致" in t]
        self.assertEqual(len(mismatch), 2, self.warnings)
        for text in mismatch:
            self.assertIn("本应一致", text)
            self.assertIn("核对", text)
        self.assertFalse(any("正常现象" in text for text in self.warnings), self.warnings)

    def test_unparsable_tim_height_is_error(self):
        handle = tempfile.NamedTemporaryFile(suffix="-tim.txt", delete=False)
        handle.write(b"no channel header here\n")
        handle.close()
        self.addCleanup(lambda: os.path.exists(handle.name) and os.unlink(handle.name))
        summary = _summary(mast_data=[
            {"mastName": "M1", "tim": handle.name, "ti": "", "tis": ""},
            {"mastName": "M2", "tim": handle.name, "ti": "", "tis": ""},
        ])
        _rows, _warnings, _missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertTrue(any("测量高度" in text for text in errors))

    def test_weather_internal_tim_stays_in_tim_column(self):
        handle = tempfile.NamedTemporaryFile(suffix="-tim.txt", delete=False)
        handle.write(b"VERSION2.0\nsome,tim\n")
        handle.close()
        self.addCleanup(lambda: os.path.exists(handle.name) and os.unlink(handle.name))
        summary = _summary(mast_data=[
            {"mastName": "M1", "tim": handle.name, "ti": "", "tis": ""},
            {"mastName": "M2", "tim": handle.name, "ti": "", "tis": ""},
        ])
        rows, _warnings, _missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(rows["weather"][0]["tim"], handle.name)
        self.assertNotIn("mast-txt", rows["weather"][0])
        # 内部 .tim 解码不出测量高度：fail-closed 报错，不拿轮毂高顶替
        self.assertTrue(any("测量高度" in text for text in errors))

    def test_weather_config_xml_is_per_mast(self):
        """config-xml 必须按塔给：summary["config_file"] 只覆盖选中塔，多塔时会漏。"""
        summary = _summary(
            config_file=r"C:\projects\SYNTH\03-WT输入\03-测风塔数据\M1\M1配置信息.xml",
            mast_data=[
                {"mastName": "M1", "tim": _tim_file("m1-tim.txt"), "ti": "", "tis": "",
                 "config_xml": r"C:\projects\SYNTH\03-WT输入\03-测风塔数据\M1\M1配置信息.xml"},
                {"mastName": "M2", "tim": _tim_file("m2-tim.txt"), "ti": "", "tis": "",
                 "config_xml": r"C:\projects\SYNTH\03-WT输入\03-测风塔数据\M2\M2配置信息.xml"},
            ])
        rows, _warnings, _missing, _errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertTrue(rows["weather"][0]["mast-txt"].endswith("m1-tim.txt"))
        self.assertTrue(rows["weather"][0]["config-xml"].endswith("M1配置信息.xml"))
        self.assertTrue(rows["weather"][1]["config-xml"].endswith("M2配置信息.xml"),
                        "M2 必须拿到自己的配置，不能空也不能串用 M1 的")

    def test_weather_config_xml_absent_warns(self):
        """有 mast-txt 却没配置 XML 必须告警（多高度时序会按默认布局猜列）。"""
        summary = _summary(mast_data=[
            {"mastName": "M1", "tim": _tim_file("m1-tim.txt"), "ti": "", "tis": ""},
            {"mastName": "M2", "tim": _tim_file("m2-tim.txt"), "ti": "", "tis": ""},
        ])
        rows, warnings, _missing, _errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertNotIn("config-xml", rows["weather"][0])
        self.assertTrue(any("配置信息.xml" in text and "默认布局" in text
                            for text in warnings), warnings)

    def test_weather_internal_tim_gets_no_config_xml(self):
        """config-xml 仅对 mast-txt 行有效；内部 .tim 行写它会被写者拒。"""
        handle = tempfile.NamedTemporaryFile(suffix="-tim.txt", delete=False)
        handle.write(b"VERSION2.0\nsome,tim\n")
        handle.close()
        self.addCleanup(lambda: os.path.exists(handle.name) and os.unlink(handle.name))
        summary = _summary(mast_data=[
            {"mastName": "M1", "tim": handle.name, "ti": "", "tis": "",
             "config_xml": r"C:\projects\SYNTH\M1配置信息.xml"},
            {"mastName": "M2", "tim": handle.name, "ti": "", "tis": "",
             "config_xml": r"C:\projects\SYNTH\M2配置信息.xml"},
        ])
        rows, _warnings, _missing, _errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(rows["weather"][0]["tim"], handle.name)
        self.assertNotIn("config-xml", rows["weather"][0])

    def test_turbine_row(self):
        row = self.rows["turbine"][0]
        self.assertEqual(row["name"], "WT6250D220_A.4")
        self.assertEqual(row["wtg"], _summary()["turbine_curve"])
        self.assertEqual(row["version-name"], "华润Ⅰ类-0.429")
        self.assertEqual(row["model"], "WT6250D220_A.4")
        self.assertEqual(row["hub-height"], 125.0)
        self.assertEqual(row["air-density"], fill.DEFAULT_AIR_DENSITY)
        # 机型对话框必填项必须显式进工作簿，不能靠写者隐式缺省。
        self.assertEqual(row["blades"], 3)
        self.assertEqual(row["power-control"], 1)
        self.assertEqual(row["cert-norm"], 3)
        self.assertEqual(row["wohler-exponent"], 1)
        self.assertEqual(row["speed-class"], 1)
        self.assertEqual(row["turbulence-class"], 1)
        self.assertEqual(row["access-level"], 2)
        self.assertEqual(row["currency"], "EUR")
        self.assertEqual(row["cost-by-kw"], 0.0)

    def test_turbine_row_uses_wtg_density_and_hub_without_masts(self):
        summary = _summary(
            masts=[],
            turbine_hub_height="125.0",
            turbine_air_density="1.180",
        )
        rows, _warnings, missing, _errors = fill.build_rows(summary, SYNTH_POINTS)
        row = rows["turbine"][0]
        self.assertEqual(row["hub-height"], 125.0)
        self.assertEqual(row["air-density"], 1.18)
        # 无 CFT 条目时轮毂高来自 .wtg，不能再误报「CFT 与 .wtg 都没给」。
        self.assertFalse(any("机型轮毂高" in text for text in missing), missing)

    def test_element_rows_cover_all_points(self):
        rows = self.rows["element"]
        self.assertEqual([row["label"] for row in rows], ["M1", "M2", "JWD1", "JWD2"])
        self.assertEqual([row["kind"] for row in rows], ["mast", "mast", "turbine", "turbine"])
        self.assertEqual([row["z"] for row in rows], [125.0, 120.0, 125.0, 125.0])
        for row in rows:
            self.assertEqual(row["site"], "SYNTH")
        # CFT 用本塔海拔；JWD 没有高程来源（不编造）
        self.assertEqual(rows[0]["ground-elevation"], 101.0)
        self.assertEqual(rows[1]["ground-elevation"], 98.0)
        # 风机：显式清空 ground-elevation 与 pcm，不让模板样例的 50.0 / true 冒充本项目实测
        for row in rows[2:]:
            self.assertIsNone(row["ground-elevation"])
            self.assertIsNone(row["pcm"])
        # 测风塔同样不声明 pcm：模板第 2 行是 true，静默继承就会带着「只有塔有高程」
        # 的半套声明去碰 PCM 键源（风机行必然缺高程，凑不出完整键源）。
        for row in rows[:2]:
            self.assertIsNone(row["pcm"])
        self.assertTrue(any("地面高程：以下元素没有高程来源" in text
                            and "JWD1" in text for text in self.missing), self.missing)

    def test_mast_without_cft_elevation_clears_both_fields(self):
        """CFT信息.txt 的 elev 为空时，测风塔行不能吃模板的 50.0 / pcm=true。"""
        summary = _summary()
        for mast in summary["masts"]:
            mast["elevation"] = ""
        rows, _warnings, missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(errors, [])
        for row in rows["element"]:
            self.assertIsNone(row["ground-elevation"], row)
            self.assertIsNone(row["pcm"], row)
        self.assertTrue(any("地面高程：以下元素没有高程来源" in text
                            and "M1" in text for text in missing), missing)

    def test_turbine_ground_elevation_sampled_from_project_terrain(self):
        """项目地形 tif 覆盖元素时：采样地面高程并自动开启 pcm（零综合首种子键源）。"""
        try:
            import PIL  # noqa: F401
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest("Pillow/numpy 不可用")
        tmp = tempfile.mkdtemp(prefix="excel_chain_dem_")
        self.addCleanup(shutil.rmtree, tmp, True)
        tif = os.path.join(tmp, "dem.tif")
        origin_x, origin_y, scale = 43547000.0, 5145000.0, 100.0
        values = _write_dem_tif(tif, origin_x=origin_x, origin_y=origin_y,
                                sx=scale, sy=scale)
        summary = _summary(terrain_file=tif, terrain_candidates=[tif])
        rows, warnings, missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(errors, [])
        by_label = {row["label"]: row for row in rows["element"]}
        for label, x, y in (("JWD1", 43557986.525, 5136125.583),
                            ("JWD2", 43547911.351, 5144931.285)):
            # 夹具无 GTRasterTypeGeoKey → PixelIsArea：tiepoint 即左上角；
            # MUP 口径是像元中心 + 四邻双线性（NoData 回退中心像元）。
            expected = _bilinear_expected(
                values, origin_x=origin_x, origin_y=origin_y,
                sx=scale, sy=scale, x=x, y=y)
            self.assertAlmostEqual(
                by_label[label]["ground-elevation"], expected, places=2)
        # CFT 自带 elev 优先，不被地形采样覆盖；但全组仍可开启 pcm。
        self.assertEqual(by_label["M1"]["ground-elevation"], 101.0)
        for row in rows["element"]:
            self.assertIs(row["pcm"], True, row)
        self.assertTrue(any("地面高程采样" in text for text in warnings), warnings)
        self.assertFalse(any("地面高程：以下元素没有高程来源" in text
                             for text in missing), missing)
        # 端到端契约：这批行足以让全链预检把「同 Case 既有综合卡」降级为提示。
        blocking = [{"section": "comprehensive", "kind": "blocking",
                     "probe": "synthesis_seed_rows", "message": "查不到"}]
        kept, advisories = eb._downgrade_seed_pcm_blocking(
            rows, blocking, [], default_site="SYNTH")
        self.assertEqual(kept, [])
        self.assertTrue(any(item.get("kind") == "seed_pcm_downgrade"
                            for item in advisories), advisories)

    def test_elevation_ref_tif_samples_without_changing_mount_plan(self):
        """资料库 [文件] 条目只读取回的参考 tif：只采样，不生成/不改 terrain 行。"""
        try:
            import PIL  # noqa: F401
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest("Pillow/numpy 不可用")
        tmp = tempfile.mkdtemp(prefix="excel_chain_ref_dem_")
        self.addCleanup(shutil.rmtree, tmp, True)
        tif = os.path.join(tmp, "ref_dem.tif")
        origin_x, origin_y, scale = 43547000.0, 5145000.0, 100.0
        values = _write_dem_tif(tif, origin_x=origin_x, origin_y=origin_y,
                                sx=scale, sy=scale)
        summary = _summary(terrain_file=None, terrain_candidates=[])
        layers = [{"kind": "library", "selector": "geo-1", "title": "分幅A"}]
        rows, warnings, missing, errors = fill.build_rows(
            summary, SYNTH_POINTS,
            {"terrain_layers": layers, "elevation_tifs": [tif]})
        self.assertEqual(errors, [])
        # 挂载计划原样：仍只有 1 条 geodata 行，参考 tif 不得变成 tif 挂载行。
        self.assertEqual(len(rows["terrain"]), 1)
        self.assertEqual(rows["terrain"][0]["geodata"], "geo-1")
        self.assertIsNone(rows["terrain"][0]["tif"])
        by_label = {row["label"]: row for row in rows["element"]}
        for label, x, y in (("JWD1", 43557986.525, 5136125.583),
                            ("JWD2", 43547911.351, 5144931.285)):
            expected = _bilinear_expected(
                values, origin_x=origin_x, origin_y=origin_y,
                sx=scale, sy=scale, x=x, y=y)
            self.assertAlmostEqual(
                by_label[label]["ground-elevation"], expected, places=2)
        for row in rows["element"]:
            self.assertIs(row["pcm"], True, row)
        self.assertTrue(any("仅采样，不参与挂载" in text for text in warnings),
                        warnings)
        self.assertFalse(any("没有高程来源" in text for text in missing), missing)

    def test_elevation_ref_candidates_not_accepted_are_reported(self):
        """取回路径没进采样池（后缀/存在性不符）要显式告警，不静默当作没给。"""
        summary = _summary(terrain_file=None, terrain_candidates=[])
        layers = [{"kind": "library", "selector": "geo-1", "title": "分幅A"}]
        rows, warnings, missing, errors = fill.build_rows(
            summary, SYNTH_POINTS,
            {"terrain_layers": layers,
             "elevation_tifs": [os.path.join(tempfile.gettempdir(),
                                             "missing_ref.tif")]})
        self.assertEqual(errors, [])
        self.assertTrue(any("全部未被接受" in text for text in warnings), warnings)

    def test_mapping_row_corners(self):
        row = self.rows["mapping"][0]
        self.assertEqual(row["site"], "SYNTH")
        self.assertAlmostEqual(row["nw-x"], 43539346.7)
        self.assertAlmostEqual(row["se-y"], 5131380.9)

    def _square(self):
        return _summary(domain_nw_x="0", domain_nw_y="1000",
                        domain_se_x="250", domain_se_y="750")

    def test_mapping_snaps_span_to_step(self):
        """跨度不是步长整数倍时，两角围绕中心对称内缩（写者要求跨度是步长整数倍）。

        旧实现「NW 不动」会把框中心整体挪开，内网 2026-11-27 因此一角超出站点内圆 R，
        MUP 高程作业 Failed 并 Cancel 全部 CFD。中心必须保持不动。
        """
        rows, warnings, _missing, errors = fill.build_rows(
            self._square(), SYNTH_POINTS, {"mapping_step": 100})
        self.assertEqual(errors, [])
        row = rows["mapping"][0]
        # 原框中心 (125, 875)，跨度 250×250 → 200×200，中心不变
        self.assertAlmostEqual(row["nw-x"], 25.0)
        self.assertAlmostEqual(row["nw-y"], 975.0)
        self.assertAlmostEqual(row["se-x"], 225.0)
        self.assertAlmostEqual(row["se-y"], 775.0)
        self.assertAlmostEqual((row["nw-x"] + row["se-x"]) / 2.0, 125.0)
        self.assertAlmostEqual((row["nw-y"] + row["se-y"]) / 2.0, 875.0)
        self.assertEqual(row["se-x"] - row["nw-x"], 200.0)
        self.assertEqual(row["nw-y"] - row["se-y"], 200.0)
        self.assertTrue(any("取整" in text for text in warnings))

    def test_mapping_snap_keeps_intranet_box_inside_site_circle(self):
        """内网 2026-11-27 数字回归：跨度 5427.5→5400 后四角仍在内圆 R=7373 内。

        站点中心 (40533190.77, 4971257.925)，外扩 2500 m 后边长 10427.5；
        step=100 取整到 10400。对称内缩时最远角 = 7353.9 m（余量 19.1 m）；
        旧做法把中心挪 (−13.8,+13.7) m → 7373.3 m，超 R 0.3 m（MUP 无容差直接判无效）。
        """
        import math
        center_x, center_y = 40533190.77, 4971257.925
        half = 10427.5 / 2.0
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(terrain_selection="crs_4528", terrain_epsg="4528",
                     domain_nw_x=str(center_x - half), domain_nw_y=str(center_y + half),
                     domain_se_x=str(center_x + half), domain_se_y=str(center_y - half),
                     domain_center_x=str(center_x), domain_center_y=str(center_y),
                     domain_radius_r="7373"),
            SYNTH_POINTS, {"mapping_step": 100})
        self.assertEqual(errors, [])
        row = rows["mapping"][0]
        self.assertAlmostEqual((row["nw-x"] + row["se-x"]) / 2.0, center_x)
        self.assertAlmostEqual((row["nw-y"] + row["se-y"]) / 2.0, center_y)
        self.assertEqual(row["se-x"] - row["nw-x"], 10400.0)
        far = max(math.hypot(x - center_x, y - center_y)
                  for x in (row["nw-x"], row["se-x"])
                  for y in (row["nw-y"], row["se-y"]))
        self.assertLessEqual(far, 7373.0 - 15.0, far)

    def test_mapping_untouched_without_step(self):
        rows, _warnings, _missing, errors = fill.build_rows(self._square(), SYNTH_POINTS)
        self.assertEqual(errors, [])
        row = rows["mapping"][0]
        self.assertAlmostEqual(row["se-x"], 250.0)
        self.assertAlmostEqual(row["se-y"], 750.0)

    def test_cfd_row(self):
        row = self.rows["cfd"][0]
        self.assertEqual(row["site"], "SYNTH")
        self.assertEqual(row["stability"], 2)
        self.assertEqual(row["climatology"], "M1_125_Auto")
        # 风向必须显式给出：写者的自动风向靠「气象名 == 塔 label」同名纽带，
        # 而本入口按规则命名 M1_125_Auto ≠ M1，留空会在真库上 fail-closed。
        # 夹具三条数据是 0° / 30° / 200°：0°→扇区 0（终点 22）、30°→扇区 1（终点 45）、
        # 200°→扇区 8（终点 202）；口径 = floor(扇区起点 + 22.5)，与写者一致。
        self.assertEqual(row["directions"], "22,45,202")

    def test_cfd_directions_default_to_16_sectors_without_vane_channel(self):
        """没有风向通道时用 16 风向默认（22.5° 间隔，GUI 口径）+ 告警。

        2026-11-24（综合细节波）改口径：以前留空让写者 fail-closed，但用户日常
        业务就是 16 风向；写者的自动风向仍依赖「气象名 == 塔 label」同名纽带，
        留空在真库上必失败，所以默认值必须由本入口显式给出。
        """
        handle = tempfile.NamedTemporaryFile(suffix="-tim.txt", delete=False)
        handle.write(b"Date/Time\tCh2_Anem_125.00m_SE_Avg_m/s [m/s]\t\n")
        handle.close()
        self.addCleanup(lambda: os.path.exists(handle.name) and os.unlink(handle.name))
        summary = _summary(mast_data=[
            {"mastName": "M1", "tim": handle.name, "ti": "", "tis": ""},
            {"mastName": "M2", "tim": handle.name, "ti": "", "tis": ""},
        ])
        rows, warnings, _missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(rows["cfd"][0]["directions"], fill.DEFAULT_CFD_DIRECTIONS)
        self.assertEqual(len(fill.DEFAULT_CFD_DIRECTIONS.split(",")), 16)
        self.assertTrue(any("默认 16 风向" in text for text in warnings), warnings)

    def test_synthesis_row(self):
        row = self.rows["synthesis"][0]
        self.assertEqual(row["site"], "SYNTH")
        # 2026-12-01 用户口径：首个综合也带 -m1（与 m4/m10 同名规则一致）。
        self.assertEqual(row["name"], "SYNTH-m1")
        self.assertTrue(row["seed"])
        self.assertEqual(row["reference-climatology"], "M1_125_Auto")
        self.assertEqual(row["reference-element"], "M1")
        self.assertEqual(row["element-types"],
                         "JWD1=WT6250D220_A.4;JWD2=WT6250D220_A.4")
        self.assertEqual(row["element-climatology"], "M1=M1_125_Auto;M2=M2_120_Auto")
        # 文件夹里两座塔都有 TI/TISD → 两座塔都显式勾选「使用湍流数据」。
        self.assertEqual(row["element-use-turbulence"], "M1=true;M2=true")
        # element-height 选的是气象高度（写者按 ClimatologyHeights 校验），与 weather.height 同源
        self.assertEqual(row["element-height"], "M1=180;M2=180")
        # 写者判 --element-type 与 --wind-turbine-type 互斥：后者必须留空
        self.assertIsNone(row.get("wind-turbine-type"))

    def test_turbulence_checkbox_only_for_masts_with_ti_and_tisd(self):
        """只有文件夹里同时有 TI 与 TISD 的塔才显式勾选；其余留给写者按库内判定。"""
        summary = _summary(mast_data=[
            {"mastName": "M1", "tim": _tim_file("m1-tim.txt"),
             "ti": r"C:\projects\SYNTH\m1-TI.txt", "tis": r"C:\projects\SYNTH\m1-TISD.txt"},
            {"mastName": "M2", "tim": _tim_file("m2-tim.txt")},
        ])
        rows, warnings, _missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertEqual(rows["synthesis"][0]["element-use-turbulence"], "M1=true")
        self.assertTrue(any("M2" in text and "TI 与 TISD" in text
                            for text in warnings), warnings)

    def test_synthesis_height_overrides_template_default(self):
        """synthesis.height 是「单塔且不给 element-height」才生效的兜底标量。

        模板里它是 80（示例数值，实际业务必然不同）。本入口必须显式覆盖成参考塔的
        气象高度，否则一旦有人删掉 element-height 单元格，80 就会静默顶上。
        """
        row = self.rows["synthesis"][0]
        self.assertEqual(row["height"], 180.0)  # = 参考塔 M1 的 tim 测量高度
        self.assertNotEqual(row["height"], 80)

    def test_synthesis_height_absent_without_measurement(self):
        """解析不出测量高度时不许编一个数：height 留空，由写者 fail-closed。"""
        summary = _summary(mast_data=[
            {"mastName": "M1", "tim": "", "ti": "", "tis": ""},
            {"mastName": "M2", "tim": "", "ti": "", "tis": ""},
        ])
        rows, _warnings, _missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertTrue(any("测量高度" in text for text in errors))
        self.assertNotIn("height", rows["synthesis"][0])

    def test_no_rows_for_dropped_sheets(self):
        for sheet in fill.DROPPED_SHEETS:
            self.assertEqual(self.rows.get(sheet, []), [])

    def test_export_rows_cover_only_first_three_syntheses(self):
        """导出结果步只自动导出综合 1–3；Mapping（第 4 个）不生成导出行。"""
        rows = self.rows["export-result"]
        self.assertEqual([row["synthesis"] for row in rows], [1, 2, 3])
        self.assertEqual([row["name"] for row in rows],
                         ["SYNTH-m1", "SYNTH-m4", "SYNTH-m10"])
        self.assertEqual(rows[0]["products"], "excel,iec,turbulence,frequency")
        self.assertEqual(rows[1]["products"], "excel,iec")
        self.assertEqual(rows[2]["products"], "excel,iec")
        for row in rows:
            self.assertEqual(row["case"], "SYNTH")
            self.assertEqual(row["output-dir"],
                             os.path.join("C:\\projects\\SYNTH", "04-WT输出"))
            self.assertTrue(row["overwrite"])
            self.assertIsNone(row["server-result"],
                              "未声明 vault 形态时留空（本地直读语义）")

    def test_export_rows_honor_server_result_and_output_dir_overrides(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"export_server_result": True,
             "export_output_dir": "D:\\deliver"})
        self.assertEqual(errors, [])
        for row in rows["export-result"]:
            self.assertTrue(row["server-result"])
            self.assertEqual(row["output-dir"], "D:\\deliver")

    def test_nonstandard_layout_has_no_export_rows(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"synthesis_layout_standard": False})
        self.assertEqual(errors, [])
        self.assertEqual(rows.get("export-result"), [])

    def test_overrides_change_names(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"site_name": "站点X", "synthesis_name": "综合Y"})
        self.assertEqual(errors, [])
        self.assertEqual(rows["site"][0]["name"], "站点X")
        self.assertEqual(rows["synthesis"][0]["name"], "综合Y-m1")
        for sheet in ("terrain", "roughness", "element", "mapping", "cfd"):
            self.assertEqual(rows[sheet][0]["site"], "站点X", sheet)

    def test_missing_inputs_are_errors(self):
        summary = _summary(terrain_file="", turbine_curve="", mast_data=[])
        _rows, _warnings, _missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        joined = "\n".join(errors)
        self.assertIn("地形", joined)
        self.assertIn("功率曲线", joined)
        self.assertIn("tim/TI/TISD", joined)

    def test_missing_optional_inputs_only_warn(self):
        _rows, _warnings, missing, errors = fill.build_rows(_summary(), SYNTH_POINTS)
        self.assertEqual(errors, [])
        joined = "\n".join(missing)
        self.assertIn("推力曲线", joined)
        # 内网「测风数据」目录常态只有 tim/TI/TISD，没有配置 XML：那不是缺件，
        # 无 XML 时走自动识别（2026-11-26 用户口径），只告警不记 missing。
        self.assertNotIn("配置 XML", joined)
        # 内置粗糙度源是受支持的默认路径，不属于“缺失材料”：
        # 项目文件夹不需要额外的粗糙度输入文件夹。
        self.assertNotIn("粗糙度", joined)

    def test_no_config_xml_is_not_missing_and_keeps_auto_inference_warning(self):
        """无配置 XML 不得报 missing/error；必须留下「按自动推断、建议核对」的 warning。"""
        summary = _summary(mast_data=[
            {"mastName": "M1", "tim": _tim_file("m1-tim.txt"), "ti": "", "tis": ""},
            {"mastName": "M2", "tim": _tim_file("m2-tim.txt"), "ti": "", "tis": ""},
        ])
        rows, warnings, missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertFalse(any("配置 XML" in text for text in missing), missing)
        self.assertFalse(any("配置XML" in text for text in missing), missing)
        for row in rows["weather"]:
            self.assertNotIn("config-xml", row)      # 留空 → 写者走自动路径
        hints = [text for text in warnings
                 if "配置信息.xml" in text and "默认布局" in text and "核对" in text]
        self.assertEqual(len(hints), 2, warnings)    # 每塔一条，逐塔可核对

    def test_thrust_from_wtg_is_warning_not_missing(self):
        # 数据层「新建风机类型」从同一份 .wtg 解析功率+推力；不该再报缺推力文件。
        rows, warnings, missing, errors = fill.build_rows(
            _summary(thrust_curve_from_wtg=True), SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertNotIn("推力曲线", "\n".join(missing))
        self.assertIn("ThrustCoEfficient", "\n".join(warnings))
        self.assertEqual(rows["turbine"][0]["wtg"],
                         _summary()["turbine_curve"])

    def test_local_roughness_raster_tif_rows_are_used_directly(self):
        """项目自带粗糙度 tif → 直接写 tif 行（登记+挂载），不再退回内置源。

        回归（2026-11-25 内网）：此分支曾只写 source=ESA10m_2020 并在警告里说
        「本地栅格不能直接使用」；MUPDB 的官方 Geoserver 目录为空时第 4 步
        precondition 失败、整条链回滚。写者 --tif 本来就一步完成登记+挂载。
        """
        raster = r"C:\projects\SYNTH\03-WT输入\粗糙度\lc.tif"
        rows, warnings, missing, errors = fill.build_rows(
            _summary(roughness_raster_files=[raster]), SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertNotIn("粗糙度", "\n".join(missing))
        row = rows["roughness"][0]
        self.assertEqual(row["tif"], raster)
        self.assertIsNone(row["source"])
        self.assertEqual(row["title"], "lc")
        self.assertEqual(row["info-type"], "roughvalue")
        self.assertIs(row["replace"], False)
        joined = "\n".join(warnings)
        self.assertIn("使用项目自带的 1 份 tif", joined)
        self.assertNotIn("本地栅格", joined)

    def test_local_roughness_multiple_tifs_stack_in_order(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(roughness_raster_files=[
                r"C:\p\03-WT输入\粗糙度\a.tif",
                r"C:\p\03-WT输入\粗糙度\b.TIFF"]), SYNTH_POINTS)
        self.assertEqual(errors, [])
        rough = rows["roughness"]
        self.assertEqual([row["title"] for row in rough], ["a", "b"])
        self.assertEqual([row["file-order-index"] for row in rough], [0, 1])
        self.assertIsNone(rough[0].get("stack"))
        self.assertTrue(rough[1]["stack"])

    def test_local_roughness_non_geotiff_falls_back_to_source(self):
        """写者只实现 GeoTIFF 登记：.asc 不自动变 tif 行，退回内置源并点名提示。"""
        asc = r"C:\p\03-WT输入\粗糙度\lc.asc"
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(roughness_raster_files=[asc]), SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertEqual(rows["roughness"][0]["source"],
                         fill.DEFAULT_ROUGHNESS_SOURCE)
        joined = "\n".join(warnings)
        self.assertIn("不是 GeoTIFF", joined)
        self.assertIn("lc.asc", joined)

    def test_local_roughness_tif_with_explicit_source_keeps_source(self):
        """人工显式指定库内源时以人工值为准；本地 tif 不覆盖，仍给未挂载提示。"""
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(roughness_raster_files=[r"X:\lc.tif"]), SYNTH_POINTS,
            {"roughness_source": "CLC100m_2018"})
        self.assertEqual(errors, [])
        self.assertEqual(rows["roughness"][0]["source"], "CLC100m_2018")
        self.assertIn("发现 1 份本地栅格但未挂载", "\n".join(warnings))

    def test_roughness_selection_does_not_warn_about_unused_local_raster(self):
        # 已显式选择库内粗糙度条目时，本地 tif 本来就不该用，不再提示。
        _rows, warnings, _missing, errors = fill.build_rows(
            _summary(roughness_raster_files=[r"X:\lc.tif"]), SYNTH_POINTS,
            {"roughness_selections": [{"id": "g-1", "title": "TILE"}]})
        self.assertEqual(errors, [])
        self.assertNotIn("本地栅格", "\n".join(warnings))

    def test_manual_terrain_name_and_epsg_overrides(self):
        # 夹具坐标是 43 带前缀（43552948…），合法覆盖值只能是同带 EPSG:4531；
        # 换带会在预览阶段被「工程投影与坐标不一致」拦下（见 test_band_mismatch_*）。
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"terrain_name": "北区地形", "target_epsg": "4531"})
        self.assertEqual(errors, [])
        self.assertEqual(rows["terrain"][0]["terrain-name"], "北区地形")
        self.assertEqual(rows["terrain"][0]["target-epsg"], 4531)

    def test_band_mismatch_between_projection_and_coordinates_is_error(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"target_epsg": "4528"})   # 40 带 EPSG 配 43 带坐标
        self.assertTrue([e for e in errors if "投影带号与坐标不一致" in e], errors)

    def test_parsed_terrain_epsg_used_when_selection_has_no_number(self):
        # 单份 tif 的 selection 是 "unique"：EPSG 必须取 summary["terrain_epsg"]，
        # 不能留空让写者回落默认。
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(terrain_selection="unique", terrain_epsg="4531"), SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertEqual(rows["terrain"][0]["target-epsg"], 4531)
        self.assertFalse([w for w in warnings if "target-epsg 留空" in w])

    def test_multi_file_ignores_manual_terrain_name(self):
        # 多分幅的 terrain-name 是各幅的库内标题，人工单值只对单幅有意义。
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"terrain_files": [r"X:\a.tif", r"X:\b.tif"], "terrain_name": "统一名"})
        self.assertEqual(errors, [])
        self.assertEqual([row["terrain-name"] for row in rows["terrain"]],
                         ["a", "b"])
        self.assertTrue([w for w in warnings if "忽略人工地形名称" in w], warnings)

    def test_manual_epsg_conflicting_with_tif_geokeys_is_error(self):
        # 写者会以「target-epsg 与 GeoKeys 不一致」拒绝；预览阶段就拦下。
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(terrain_epsg="4531"), SYNTH_POINTS,
            {"target_epsg": "4547"})
        self.assertTrue([e for e in errors if "不一致" in e], errors)

    def test_manual_turbine_name_and_cp_version_overrides(self):
        # 文件名解析不出版本时，预览⑤的人工值必须能落进工作簿。
        rows, _warnings, missing, errors = fill.build_rows(
            _summary(turbine_type="", cp_version=""), SYNTH_POINTS,
            {"turbine_type": "WT5000D220", "cp_version": "A.4-Cp0.409"})
        self.assertEqual(errors, [])
        self.assertNotIn("Cp 版本", "\n".join(missing))
        row = rows["turbine"][0]
        self.assertEqual(row["name"], "WT5000D220")
        self.assertEqual(row["model"], "WT5000D220")
        self.assertEqual(row["version-name"], "A.4-Cp0.409")


class TestMultiVersionTurbineRows(unittest.TestCase):
    """W19：多 .wtg → turbine 同名多行（多版本/多密度）；库内引用模式不写 .wtg 行。"""

    def _curve(self, name, model="WT6250D220", version="Cp0.429", density="1.225"):
        return {"wtg": r"C:\projects\SYNTH\04-功率曲线\{}".format(name),
                "model": model, "version": version, "air_density": density,
                "description": "{} (6250 kW)".format(model), "has_thrust": True}

    def test_multiple_wtg_files_become_ordered_rows(self):
        summary = _summary(turbine_curves=[
            self._curve("WT6250D220_A.4-Cp0.429.wtg", version="Cp0.429"),
            self._curve("WT6250D220_A.4-Cp0.500.wtg", version="Cp0.500"),
            self._curve("WT6250D220_A.4-Cp0.500-d110.wtg", version="Cp0.500",
                        density="1.100"),
        ])
        rows, warnings, _missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(errors, [])
        turbine_rows = rows["turbine"]
        self.assertEqual([row["version-name"] for row in turbine_rows],
                         ["Cp0.429", "Cp0.500", "Cp0.500"])
        self.assertEqual({row["name"] for row in turbine_rows}, {"WT6250D220"})
        self.assertEqual([row["air-density"] for row in turbine_rows],
                         [1.225, 1.225, 1.1])
        self.assertEqual(turbine_rows[1]["wtg"], self._curve(
            "WT6250D220_A.4-Cp0.500.wtg")["wtg"])
        self.assertTrue(any("行序 = 版本建立顺序" in text for text in warnings), warnings)
        for row in turbine_rows:
            self.assertEqual(row["blades"], 3)
            self.assertEqual(row["cert-norm"], 3)

    def test_multiple_models_ignore_single_model_override_with_warning(self):
        summary = _summary(turbine_curves=[
            self._curve("a.wtg", model="WT6250D220", version="v1"),
            self._curve("b.wtg", model="WT5000D180", version="v1"),
        ])
        rows, warnings, _missing, _errors = fill.build_rows(
            summary, SYNTH_POINTS, {"turbine_type": "覆盖机型"})
        self.assertEqual([row["name"] for row in rows["turbine"]],
                         ["WT6250D220", "WT5000D180"])
        self.assertTrue(any("只对单机型项目生效" in text for text in warnings), warnings)

    def test_multiple_versions_ignore_single_version_override_with_warning(self):
        summary = _summary(turbine_curves=[
            self._curve("a.wtg", version="v1"), self._curve("b.wtg", version="v2")])
        rows, warnings, _missing, _errors = fill.build_rows(
            summary, SYNTH_POINTS, {"cp_version": "覆盖版本"})
        self.assertEqual([row["version-name"] for row in rows["turbine"]],
                         ["v1", "v2"])
        self.assertTrue(any("只对单版本项目生效" in text for text in warnings), warnings)

    def test_row_without_version_is_error_naming_file(self):
        summary = _summary(cp_version="", turbine_curves=[
            self._curve("a.wtg", version=""), self._curve("b.wtg", version="v2")])
        _rows, _warnings, _missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertTrue([e for e in errors if "缺 Cp 版本名" in e and "a.wtg" in e],
                        errors)

    def test_library_reference_mode_writes_existing_columns_without_wtg(self):
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(turbine_curve="", turbine_curves=[]), SYNTH_POINTS,
            {"turbine_source": "library", "turbine_type": "WT6250D220-Test",
             "cp_version": "Cp0.429", "turbine_type_id": "type-1",
             "turbine_version_id": "ver-1",
             "turbine_source_db": "MUPLocalDb_turbine_versions_verify"})
        self.assertEqual(errors, [])
        row = rows["turbine"][0]
        self.assertFalse(row.get("wtg"))
        self.assertEqual(row["name"], "WT6250D220-Test")
        self.assertEqual(row["version-name"], "Cp0.429")
        self.assertEqual(row["existing-type"], "WT6250D220-Test")
        self.assertEqual(row["existing-version"], "Cp0.429")
        self.assertEqual(row["existing-type-id"], "type-1")
        self.assertEqual(row["existing-version-id"], "ver-1")
        self.assertTrue(any("--verify-existing" in text and "不写库" in text
                            for text in warnings), warnings)
        self.assertIn("MUPLocalDb_turbine_versions_verify", " ".join(warnings))

    def test_library_reference_mode_requires_type_and_version(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(turbine_curve="", turbine_curves=[]), SYNTH_POINTS,
            {"turbine_source": "library", "turbine_type": "WT1"})
        self.assertTrue([e for e in errors if "机型库引用模式" in e], errors)


class TestMultiVersionWorkbookRoundTrip(unittest.TestCase):
    """多版本行写进工作簿 → 回读 → 链 argv 拆成「建型 + add-version」两次调用。"""

    @staticmethod
    def _mast_data(work):
        """tim 用真实表头夹具（含测量高度），ti/tisd 落空文件：
        build_workbook 会逐列核文件存在性，weather.height 也必须有可识别高度。"""
        rows = []
        for mast, height in (("M1", "125.00"), ("M2", "120.00")):
            paths = {"tim": _tim_file("{}-tim.txt".format(mast.lower()), height=height)}
            for suffix in ("ti", "tisd"):
                path = Path(work) / "{}-{}.txt".format(mast, suffix)
                path.write_text("Date/Time\tValue\n", encoding="utf-8")
                paths[suffix] = str(path)
            rows.append({"mastName": mast, **paths})
        return rows

    def test_rows_survive_workbook_write_and_parse(self):
        import mup_excel_build as eb
        work = Path(tempfile.mkdtemp(prefix="multiversion_"))
        self.addCleanup(lambda: shutil.rmtree(work, ignore_errors=True))
        terrain = work / "terrain.tif"
        terrain.write_text("fixture", encoding="utf-8")
        curves = []
        for name, version in (("WT6250D220_A.4-Cp0.429.wtg", "Cp0.429"),
                              ("WT6250D220_A.4-Cp0.500.wtg", "Cp0.500")):
            path = work / name
            path.write_text("fixture", encoding="utf-8")
            curves.append({"wtg": str(path), "model": "WT6250D220",
                           "version": version, "air_density": "1.225",
                           "has_thrust": True})
        summary = _summary(terrain_file=str(terrain), turbine_curve=curves[0]["wtg"],
                           turbine_curves=curves,
                           mast_data=self._mast_data(work))
        target = work / "out.xlsx"
        with mock.patch.object(fill.wp, "summarize_project_work_dir",
                               return_value=summary), \
                mock.patch.object(fill.wp, "collect_points",
                                  return_value=SYNTH_POINTS):
            result = fill.build_workbook(
                str(work), target,
                overrides={"terrain_files": [str(terrain)],
                           "site_name": "SYNTH", "synthesis_name": "SYNTH"})
        self.assertTrue(result.ok, result.errors)
        tables, warnings, _base = eb.parse_workbook(target)
        self.assertFalse([text for text in warnings if "未知列" in text], warnings)
        turbine_rows = tables["turbine"]
        self.assertEqual([row["version-name"] for row in turbine_rows],
                         ["Cp0.429", "Cp0.500"])
        calls = eb.build_argv("turbine", turbine_rows, "db_verify", False, None,
                              [work], None, None, payload_dir=work,
                              turbine_on_existing="replace")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("--version-name") + 1], "Cp0.429")
        self.assertEqual(calls[0][calls[0].index("--on-existing") + 1], "replace")
        self.assertEqual(calls[1][calls[1].index("--version-name") + 1], "Cp0.500")
        self.assertEqual(calls[1][calls[1].index("--on-existing") + 1], "add-version")

    def test_library_reference_row_round_trips_to_verify_existing(self):
        import mup_excel_build as eb
        work = Path(tempfile.mkdtemp(prefix="libref_"))
        self.addCleanup(lambda: shutil.rmtree(work, ignore_errors=True))
        terrain = work / "terrain.tif"
        terrain.write_text("fixture", encoding="utf-8")
        summary = _summary(terrain_file=str(terrain), turbine_curve="",
                           turbine_curves=[], mast_data=self._mast_data(work))
        target = work / "out.xlsx"
        with mock.patch.object(fill.wp, "summarize_project_work_dir",
                               return_value=summary), \
                mock.patch.object(fill.wp, "collect_points",
                                  return_value=SYNTH_POINTS):
            result = fill.build_workbook(
                str(work), target,
                overrides={"terrain_files": [str(terrain)],
                           "site_name": "SYNTH", "synthesis_name": "SYNTH",
                           "turbine_source": "library",
                           "turbine_type": "WT6250D220-Test",
                           "cp_version": "Cp0.429",
                           "turbine_type_id": "type-1",
                           "turbine_version_id": "ver-1"})
        self.assertTrue(result.ok, result.errors)
        tables, _warnings, _base = eb.parse_workbook(target)
        calls = eb.build_argv("turbine", tables["turbine"], "db_verify", True, None,
                              [work], None, None)
        self.assertEqual(len(calls), 1)
        self.assertIn("--verify-existing", calls[0])
        self.assertNotIn("--wtg", calls[0])
        self.assertEqual(calls[0][calls[0].index("--existing-type-id") + 1], "type-1")
        self.assertEqual(calls[0][calls[0].index("--existing-version-id") + 1], "ver-1")


class TestStandardSynthesisLayout(unittest.TestCase):
    """2026-11-24 综合细节波：生产口径 3×Nomapping（m=1/4/10）+ 1×Mapping。"""

    def test_standard_layout_builds_four_syntheses_and_two_configs(self):
        rows, _warnings, _missing, errors = fill.build_rows(_summary(), SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertEqual([row["name"] for row in rows["synthesis"]],
                         ["SYNTH-m1", "SYNTH-m4", "SYNTH-m10", "SYNTH-Mapping"])
        configs = {row["name"]: row["elements"] for row in rows["config"]}
        self.assertEqual(set(configs), {"Nomapping", "Mapping"})
        self.assertEqual(configs["Nomapping"], "M1,M2,JWD1,JWD2")
        # 两张配置的差别只在绘图：Mapping 的清单**直接带绘图 label**（2026-11-26 起
        # config 排在 mapping 之后）。生产库实测（3fda28d9 case）：Nomapping=2 塔+3 机；
        # Mapping=2 塔+3 机+1 绘图。
        self.assertEqual(configs["Mapping"],
                         configs["Nomapping"] + ",Mapping(1)")
        self.assertEqual(rows["mapping"][0]["label"], "Mapping(1)")
        # mapping 行不再写 config-name：绘图挂默认配置即可，成员关系归 config 页
        # （新顺序下 config 步跑时该自定义配置还不存在，写 config-name 会被写者拒）。
        self.assertIsNone(rows["mapping"][0].get("config-name"))
        seed, clone4, clone10, mapping = rows["synthesis"]
        self.assertTrue(seed["seed"])
        self.assertEqual(seed["configuration"], "Nomapping")
        self.assertEqual(seed["wohler-exponent"], 1)
        self.assertEqual(seed["wake-mapping-computation"], 0)
        for row, wohler in ((clone4, 4), (clone10, 10)):
            self.assertNotIn("seed", row)
            self.assertEqual(row["clone-from"], "SYNTH-m1")
            self.assertEqual(row["wohler-exponent"], wohler)
        self.assertEqual(mapping["configuration"], "Mapping")
        # Mapping 与 -m1 配置不同（含绘图元素），不能克隆 Nomapping 行：它也是
        # seed 行，由写者从 PCM 直建。运行说明文案必须与此一致（不是「其余 3 张克隆」）。
        self.assertTrue(mapping["seed"])
        self.assertNotIn("clone-from", mapping)
        # 2026-11-30 用户口径：「计算绘图尾流响应」默认不勾选（Mapping 行写 0），
        # 用户在项目参数解析/详细设置里显式打开才写 1（见下方开关测试）。
        self.assertEqual(mapping["wake-mapping-computation"], 0)
        self.assertEqual(mapping["mapping-types"], "Mapping(1)=WT6250D220_A.4")

    def test_layout_can_be_disabled_for_compat(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"synthesis_layout_standard": "false"})
        self.assertEqual(errors, [])
        self.assertEqual(len(rows["synthesis"]), 1)
        self.assertEqual(rows["synthesis"][0]["configuration"],
                         "CaseElementConfiguration")
        self.assertNotIn("wohler-exponent", rows["synthesis"][0])
        self.assertEqual(rows["config"], [])
        self.assertNotIn("config-name", rows["mapping"][0])

    def test_config_names_label_and_drawing_type_overridable(self):
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {
                "synthesis_nomapping_config": "NoMap",
                "synthesis_mapping_config": "Map",
                "synthesis_mapping_label": "WRA-1",
                "synthesis_drawing_type": "WT5000D220",
                "synthesis_wohler_list": "1,4,10",
                "synthesis_mapping_wohler": "2",
            })
        self.assertEqual(errors, [])
        self.assertEqual([row["name"] for row in rows["config"]], ["NoMap", "Map"])
        self.assertEqual(
            {row["name"]: row["elements"] for row in rows["config"]}["Map"],
            "M1,M2,JWD1,JWD2,WRA-1")
        self.assertIsNone(rows["mapping"][0].get("config-name"))
        self.assertEqual(rows["mapping"][0]["label"], "WRA-1")
        self.assertEqual(rows["synthesis"][3]["wohler-exponent"], 2)
        # 单机型项目：绘图机型必须=风机元素机型，详细设置里的不同默认值被忽略
        # （2026-12-01 用户口径；否则会出现导入 WT5000D220CS、绘图挂裸名的情况）。
        self.assertEqual(rows["synthesis"][3]["mapping-types"],
                         "WRA-1=WT6250D220_A.4")
        self.assertTrue(any("绘图默认机型" in text and "忽略" in text
                            for text in warnings), warnings)

    def test_drawing_mapping_override_lands_on_mapping_seed(self):
        """item 4「应用于绘图的风机类型」：逐绘图映射盖过 synthesisDrawingType。"""
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {
                "synthesis_drawing_type": "WT5000D220",
                "mapping_types": {"Mapping(1)": "WT6250D220_A.4"},
                "mapping_versions": {"Mapping(1)": "华润Ⅰ类-0.429"},
            })
        self.assertEqual(errors, [])
        mapping = rows["synthesis"][3]
        self.assertEqual(mapping["mapping-types"], "Mapping(1)=WT6250D220_A.4")
        self.assertEqual(mapping["mapping-versions"], "Mapping(1)=华润Ⅰ类-0.429")
        # 其余行不受绘图映射影响
        self.assertEqual(rows["synthesis"][0]["element-types"],
                         "JWD1=WT6250D220_A.4;JWD2=WT6250D220_A.4")

    def test_drawing_type_follows_element_type(self):
        """单机型项目：绘图机型必须与「风机对应的风机类型」一致（2026-12-01）。"""
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"synthesis_drawing_type": "WT5000D220"})
        self.assertEqual(errors, [])
        self.assertEqual(rows["synthesis"][3]["mapping-types"],
                         "Mapping(1)=WT6250D220_A.4")
        self.assertTrue(any("绘图默认机型" in text and "忽略" in text
                            for text in warnings), warnings)
        # 版本：所有风机元素共用 --wt-type-version 时绘图同版本。
        self.assertNotIn("mapping-versions", rows["synthesis"][3])

    def test_drawing_version_follows_element_version(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"synthesis_wt_type_version": "Cp0.429"})
        self.assertEqual(errors, [])
        mapping = rows["synthesis"][3]
        self.assertEqual(mapping["mapping-types"], "Mapping(1)=WT6250D220_A.4")
        self.assertEqual(mapping["mapping-versions"], "Mapping(1)=Cp0.429")

    def test_drawing_version_not_guessed_when_partial(self):
        """逐元素版本只覆盖一部分：绘图版本不猜，留给写者按全局/Top1 回退。"""
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"element_types": {"JWD1": "T1", "JWD2": "T1"},
             "element_versions": {"JWD1": "v1"}})
        self.assertEqual(errors, [])
        mapping = rows["synthesis"][3]
        self.assertEqual(mapping["mapping-types"], "Mapping(1)=T1")
        self.assertNotIn("mapping-versions", mapping)

    def test_mixed_types_require_manual_drawing_type(self):
        """混排（>1 种机型）：不猜绘图机型，生成期就要求人工指定。"""
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"element_types": {"JWD1": "T1", "JWD2": "T2"}})
        self.assertTrue(any("混排" in text and "应用于绘图的风机类型" in text
                            for text in errors), errors)

    def test_mixed_types_manual_drawing_type_wins(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"element_types": {"JWD1": "T1", "JWD2": "T2"},
             "mapping_types": {"Mapping(1)": "T2"}})
        self.assertEqual(errors, [])
        self.assertEqual(rows["synthesis"][3]["mapping-types"],
                         "Mapping(1)=T2")

    def test_unknown_drawing_label_is_error(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"mapping_types": {"NOPE": "T1"}})
        self.assertTrue(any("NOPE" in error and "绘图元素" in error
                            for error in errors), errors)

    def test_drawing_mapping_requires_standard_layout(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {
                "synthesis_layout_standard": "false",
                "mapping_versions": {"Mapping(1)": "v1"},
            })
        self.assertTrue(any("标准版式" in error for error in errors), errors)

    def test_bad_wake_mapping_override_is_error(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"synthesis_wake_mapping_computation": "2"})
        self.assertTrue(any("0 或 1" in error for error in errors), errors)

    def test_manual_element_lists_narrow_both_configs_and_seed_mappings(self):
        """人工元素清单：两张配置按清单建，种子行的逐元素映射同步过滤。

        写者要求 element-types / element-height / element-climatology「恰好覆盖本配置
        的元素」；把全项目的映射原样带到子集配置上会被写者 fail-closed。
        """
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {
                "synthesis_nomapping_elements": "M1, JWD1",
                "synthesis_mapping_elements": ["M1", "JWD2", "Mapping(1)"],
            })
        self.assertEqual(errors, [])
        configs = {row["name"]: row["elements"] for row in rows["config"]}
        self.assertEqual(configs, {"Nomapping": "M1,JWD1",
                                   "Mapping": "M1,JWD2,Mapping(1)"})
        nomapping, _clone4, _clone10, mapping = rows["synthesis"]
        self.assertEqual(nomapping["element-types"], "JWD1=WT6250D220_A.4")
        self.assertEqual(mapping["element-types"], "JWD2=WT6250D220_A.4")
        self.assertEqual(nomapping["element-height"], "M1=180")
        self.assertEqual(mapping["element-height"], "M1=180")
        self.assertEqual(nomapping["element-climatology"], "M1=M1_125_Auto")
        self.assertEqual(mapping["element-climatology"], "M1=M1_125_Auto")
        self.assertEqual(nomapping["reference-element"], "M1")
        self.assertEqual(mapping["reference-element"], "M1")
        self.assertTrue(any("人工清单" in text for text in warnings), warnings)

    def test_manual_element_list_rejections_are_errors(self):
        cases = (
            ({"synthesis_nomapping_elements": "JWD1,JWD2"}, "参考测风塔"),
            ({"synthesis_mapping_elements": "M1,M2,JWD1,JWD2"}, "绘图元素"),
            ({"synthesis_nomapping_elements": "M1,M2,JWD1,JWD2,Mapping(1)"},
             "Nomapping"),
            ({"synthesis_nomapping_elements": "M1,JWD1,NOPE"}, "NOPE"),
            ({"synthesis_mapping_elements": "M1,M1,JWD1,Mapping(1)"}, "重复"),
        )
        for overrides, needle in cases:
            _rows, _warnings, _missing, errors = fill.build_rows(
                _summary(), SYNTH_POINTS, overrides)
            self.assertTrue(
                any(needle in error for error in errors), (overrides, errors))

    def test_manual_element_list_must_include_extreme_reference(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {
                "synthesis_extreme_wind_reference": "M2",
                "synthesis_nomapping_elements": "M1,JWD1",
            })
        self.assertTrue(
            any("极风参照" in error and "M2" in error for error in errors), errors)

    def test_same_config_names_are_error(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {
                "synthesis_nomapping_config": "Same",
                "synthesis_mapping_config": "Same",
            })
        self.assertTrue(any("配置名相同" in error for error in errors), errors)

    def test_bad_wohler_list_is_an_error(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"synthesis_wohler_list": "1,4"})
        self.assertTrue(any("Wohler" in error for error in errors), errors)


class TestSynthesisDetailedSettingsOverrides(unittest.TestCase):
    """2026-11-28 综合详细设置波：尾流/大风场/限功率系数 override → synthesis 行。

    契约：留空 = 不写 override = 写者默认；非法值 fail-closed（errors 非空）。
    """

    OVERRIDES = {
        "synthesis_wake_large_park_computation": "1",
        "synthesis_strong_wind_threshold": "12.5",
        "synthesis_rews_rotor_segments": "12",
        "synthesis_large_park_z0": "0.08",
        "synthesis_iec_turbulence_curtailment_coeff": "0.15",
    }

    def test_override_lands_on_every_synthesis_row(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, self.OVERRIDES)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows["synthesis"]), 4)
        for row in rows["synthesis"]:
            self.assertEqual(row["wake-large-park-computation"], 1)
            self.assertEqual(row["strong-wind-threshold"], 12.5)
            self.assertEqual(row["rews-rotor-segments"], 12)
            self.assertEqual(row["large-park-z0"], 0.08)
            self.assertEqual(row["iec-turbulence-curtailment-coeff"], 0.15)

    def test_absent_overrides_leave_columns_unset(self):
        rows, _warnings, _missing, errors = fill.build_rows(_summary(), SYNTH_POINTS)
        self.assertEqual(errors, [])
        for column in ("wake-large-park-computation", "strong-wind-threshold",
                       "rews-rotor-segments", "large-park-z0",
                       "iec-turbulence-curtailment-coeff"):
            self.assertNotIn(column, rows["synthesis"][0])

    def test_invalid_values_are_errors(self):
        cases = [
            ("synthesis_wake_mapping_computation", "2"),
            ("synthesis_wake_mapping_computation", "inf"),
            ("synthesis_wake_large_park_computation", "2"),
            # "inf" 会走 int(float(...))：必须按非法值报错，不能抛 OverflowError。
            ("synthesis_wake_large_park_computation", "inf"),
            ("synthesis_strong_wind_threshold", "-1"),
            ("synthesis_strong_wind_threshold", "nan"),
            ("synthesis_rews_rotor_segments", "0"),
            ("synthesis_rews_rotor_segments", "2.5"),
            ("synthesis_rews_rotor_segments", "inf"),
            ("synthesis_large_park_z0", "0"),
            ("synthesis_iec_turbulence_curtailment_coeff", "abc"),
            ("synthesis_iec_turbulence_curtailment_coeff", "inf"),
            # 写者 validate() 拒负数，生成期同口径拦下（避免综合步才失败）。
            ("synthesis_iec_turbulence_curtailment_coeff", "-0.1"),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                _rows, _warnings, _missing, errors = fill.build_rows(
                    _summary(), SYNTH_POINTS, {key: value})
                self.assertTrue(errors, (key, value))

    def test_switch_warnings_name_the_missing_sheets(self):
        _rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {
                "synthesis_compute_curtailment": "true",
                "synthesis_wake_large_park_computation": "1",
            })
        self.assertEqual(errors, [])
        text = "\n".join(warnings)
        self.assertIn("curtailment", text)
        self.assertIn("large-park", text)

    def test_wake_mapping_computation_defaults_off_and_user_can_enable(self):
        # 用户口径（2026-11-30）：默认不勾选「计算绘图尾流响应」。
        # 标准版式：Nomapping 种子恒 0、克隆行不写该列、Mapping 行默认 0。
        rows_default, _w, _m, errors = fill.build_rows(_summary(), SYNTH_POINTS)
        self.assertEqual(errors, [])
        seed, clone4, clone10, mapping = rows_default["synthesis"]
        self.assertEqual(seed["wake-mapping-computation"], 0)
        self.assertNotIn("wake-mapping-computation", clone4)
        self.assertNotIn("wake-mapping-computation", clone10)
        self.assertEqual(mapping["wake-mapping-computation"], 0)

        # 显式勾选 → Mapping 行 1；Nomapping 行仍必须是 0（写者 PRECONDITION：
        # 开关=1 的配置必须有绘图元素，Nomapping 配置没有）。
        rows_on, _w, _m, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"synthesis_wake_mapping_computation": "1"})
        self.assertEqual(errors, [])
        self.assertEqual(rows_on["synthesis"][0]["wake-mapping-computation"], 0)
        self.assertEqual(rows_on["synthesis"][3]["wake-mapping-computation"], 1)

        # 单综合（非标准版式）：默认 0；显式 1 时写入 1（配置无绘图元素由写者拦）。
        rows_default, _w, _m, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"synthesis_layout_standard": "false"})
        self.assertEqual(errors, [])
        self.assertEqual(rows_default["synthesis"][0]["wake-mapping-computation"], 0)

        rows_on, _w, _m, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"synthesis_layout_standard": "false",
             "synthesis_wake_mapping_computation": "1"})
        self.assertEqual(errors, [])
        self.assertEqual(rows_on["synthesis"][0]["wake-mapping-computation"], 1)

    def test_blank_density_altitude_omits_columns_and_writer_defaults_1225(self):
        import pathlib
        import mup_excel_build as me
        import mup_synthesis_import as msi

        rows, _w, _m, errors = fill.build_rows(_summary(), SYNTH_POINTS, {})
        self.assertEqual(errors, [])
        seed_row = rows["synthesis"][0]
        self.assertNotIn("density", seed_row)
        self.assertNotIn("altitude", seed_row)

        calls = me.build_argv(
            "synthesis", [seed_row], "MUPLocalDb", False, None,
            [pathlib.Path(".")], None, None)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertNotIn("--density", argv)
        self.assertNotIn("--altitude", argv)
        parse_argv = argv if "--db" in argv else argv + ["--db", "MUPLocalDb"]
        args = msi._build_parser().parse_args(parse_argv)
        self.assertIsNone(args.density)
        self.assertIsNone(args.altitude)
        self.assertEqual(msi.DEFAULT_DENSITY, 1.225)
        self.assertEqual(msi.DEFAULT_ALTITUDE, 0)


class TestSynthesisWtTypeVersionOverride(unittest.TestCase):
    """W14：总控台「机型版本」→ 综合 seed 行的 wt-type-version 列。"""

    def test_standard_layout_writes_version_on_both_seed_rows_only(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"synthesis_wt_type_version": "华润-0.429"})
        self.assertEqual(errors, [])
        seed, clone4, clone10, mapping = rows["synthesis"]
        self.assertEqual(seed["wt-type-version"], "华润-0.429")
        self.assertEqual(mapping["wt-type-version"], "华润-0.429")
        # 克隆行的版本来自克隆源：不写该列（写了会被写者/编排器拒）
        for row in (clone4, clone10):
            self.assertNotIn("wt-type-version", row)

    def test_empty_override_writes_no_column(self):
        rows, _warnings, _missing, errors = fill.build_rows(_summary(), SYNTH_POINTS)
        self.assertEqual(errors, [])
        for row in rows["synthesis"]:
            self.assertNotIn("wt-type-version", row)
        rows, _warnings, _missing, _errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"synthesis_wt_type_version": "   "})
        for row in rows["synthesis"]:
            self.assertNotIn("wt-type-version", row)

    def test_nonstandard_single_seed_row_carries_version(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"synthesis_layout_standard": "false",
             "synthesis_wt_type_version": "Cp0.429"})
        self.assertEqual(errors, [])
        self.assertEqual(len(rows["synthesis"]), 1)
        self.assertEqual(rows["synthesis"][0]["wt-type-version"], "Cp0.429")


class TestMixedElementTypeOverrides(unittest.TestCase):
    """P1-4：预览页签「混排机型/版本」→ synthesis 逐元素列。

    写者要求 element-types 覆盖**全部**风机元素且与 wind-turbine-type 互斥；
    element-versions 只列显式指定项，其余元素继承 wt-type-version。
    """

    def test_partial_type_override_inherits_global_for_rest(self):
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"element_types": {"JWD1": "WT7000X"},
             "element_versions": {"JWD1": "版本甲"},
             "mapping_types": {"Mapping(1)": "WT6250D220_A.4"}})
        self.assertEqual(errors, [])
        seed, clone4, clone10, mapping = rows["synthesis"]
        self.assertEqual(seed["element-types"],
                         "JWD1=WT7000X;JWD2=WT6250D220_A.4")
        self.assertEqual(seed["element-versions"], "JWD1=版本甲")
        self.assertIsNone(seed["wind-turbine-type"])
        # 第二个首种子（Mapping）同样带逐元素设置；克隆行只认克隆源。
        self.assertEqual(mapping["element-types"], seed["element-types"])
        self.assertEqual(mapping["element-versions"], seed["element-versions"])
        for row in (clone4, clone10):
            self.assertNotIn("element-types", row)
            self.assertNotIn("element-versions", row)
        self.assertTrue(any("逐元素混排" in text for text in warnings), warnings)

    def test_full_explicit_types_stay_explicit(self):
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"element_types": {"JWD1": "T1", "JWD2": "T2"},
             "element_versions": {"JWD2": "v2b"},
             "mapping_types": {"Mapping(1)": "T1"}})
        self.assertEqual(errors, [])
        seed = rows["synthesis"][0]
        self.assertEqual(seed["element-types"], "JWD1=T1;JWD2=T2")
        self.assertEqual(seed["element-versions"], "JWD2=v2b")
        self.assertIsNone(seed["wind-turbine-type"])
        self.assertTrue(any("2 种机型" in text for text in warnings), warnings)

    def test_unknown_element_key_is_an_error(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"element_types": {"JWD1": "T1", "OLD9": "T1"}})
        self.assertTrue(any("不存在的元素" in text and "OLD9" in text
                            for text in errors), errors)
        seed = rows["synthesis"][0]
        # 不拼半个列表给写者；errors 已置位，build_workbook 整次拒绝生成。
        self.assertNotIn("element-types", seed)
        self.assertNotIn("wind-turbine-type", seed)

    def test_partial_types_without_global_type_is_an_error(self):
        summary = _summary(turbine_type="", cp_version="")
        _rows, _warnings, _missing, errors = fill.build_rows(
            summary, SYNTH_POINTS, {"element_types": {"JWD1": "T1"}})
        self.assertTrue(any("逐元素机型未覆盖" in text and "JWD2" in text
                            for text in errors), errors)


class TestCfdDetailOverrides(unittest.TestCase):
    """CFD 业务细节：风向 / 热稳定度 / 建模区域参数。"""

    def test_directions_stability_and_modeling_area(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {
                "cfd_directions": "0, 90;180",
                "cfd_stability": "4",
                "cfd_min_h_res": "25",
                "cfd_min_v_res": "10",
                "cfd_exp_coef_h": "1.2",
                "cfd_exp_coef_v": "1.3",
                "cfd_cells_per_axis": "40",
                "cfd_sky_max": "8000",
                "cfd_convergence_threshold": "98",
                "cfd_iterations": "25",
                "cfd_turbulence_model": "KEPS",
                "cfd_meso_micro_coupling": "1",
                "cfd_set": "NSParameters_nfirst=10",
            })
        self.assertEqual(errors, [])
        row = rows["cfd"][0]
        self.assertEqual(row["directions"], "0,90,180")
        self.assertEqual(row["stability"], 4)
        self.assertEqual(row["min-h-res"], "25")
        self.assertEqual(row["min-v-res"], "10")
        self.assertEqual(row["exp-coef-h"], "1.2")
        self.assertEqual(row["convergence-threshold"], "98")
        self.assertEqual(row["iterations"], "25")
        self.assertEqual(row["turbulence-model"], "KEPS")
        self.assertEqual(row["meso-micro-coupling"], "1")
        self.assertEqual(
            row["set"],
            "DAS_ExpansionCoefficient_Vertical=1.3;"
            "DAS_DefaultNbCellsPerAxis=40;DAS_ZSkyMax=8000;"
            "NSParameters_nfirst=10")

    def test_invalid_values_are_errors(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"cfd_directions": "abc", "cfd_stability": "12"})
        self.assertTrue(any("风向" in error for error in errors), errors)
        self.assertTrue(any("热稳定度" in error for error in errors), errors)


class TestExtremeWindOverrides(unittest.TestCase):
    """极风：参照测风对象 + 平均风速（10 分钟）+ 50/100 年回归风速。"""

    def test_reference_type_and_return_speed(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {
                "synthesis_extreme_wind_reference": "M1",
                "synthesis_extreme_wind_type": "0",
                "synthesis_extreme_wind_speed": "37.5",
                "synthesis_extreme_wind_speed_100": "42",
            })
        self.assertEqual(errors, [])
        for row in rows["synthesis"]:
            self.assertEqual(row["extreme-wind-type"], 0)
            self.assertEqual(row["extreme-wind-speed"], 37.5)
            self.assertEqual(row["extreme-wind-speed-100-years"], 42)
            self.assertEqual(row["compute-extreme-wind"], 1)
        # 参照对象是 seed-only：两个首种子行（Nomapping/Mapping）都带，克隆行不带
        self.assertEqual(rows["synthesis"][0]["extreme-wind-reference"], "M1")
        self.assertEqual(rows["synthesis"][3]["extreme-wind-reference"], "M1")
        self.assertNotIn("extreme-wind-reference", rows["synthesis"][1])
        self.assertNotIn("extreme-wind-reference", rows["synthesis"][2])

    def test_reference_without_speed_warns(self):
        _rows, warnings, _missing, _errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"synthesis_extreme_wind_reference": "M2"})
        self.assertTrue(any("50 年回归风速留空" in text for text in warnings), warnings)

    def test_reference_not_in_project_masts_is_error(self):
        """极风参照塔必须与项目文件夹解析出的测风塔同名（内网 W2512960 复发口）。"""
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"synthesis_extreme_wind_reference": "W2512960"})
        self.assertTrue(any("极风参照测风对象" in text and "W2512960" in text
                            for text in errors), errors)
        # 报错要给出可选塔名，用户不用翻文件猜。
        self.assertTrue(any("M1" in text for text in errors), errors)
        # fail-closed：坏值绝不写进任何首种子行。
        for row in rows["synthesis"]:
            self.assertNotIn("extreme-wind-reference", row)


class TestLibrarySelections(unittest.TestCase):
    """资料库扫描/选择：多分幅 → 多行 + stack；覆盖本地文件缺失。"""

    def test_terrain_selections_mount_multiple_tiles(self):
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(terrain_file=""), SYNTH_POINTS,
            {"terrain_selections": [
                {"id": "g-tile-a", "title": "TILE_A"},
                {"id": "g-tile-b", "title": "TILE_B"},
            ]})
        self.assertEqual(errors, [])
        terrain = rows["terrain"]
        self.assertEqual([row["geodata"] for row in terrain],
                         ["g-tile-a", "g-tile-b"])
        self.assertEqual([row["file-order-index"] for row in terrain], [0, 1])
        self.assertIsNone(terrain[0].get("stack"))
        self.assertTrue(terrain[1]["stack"])
        self.assertTrue(all(not row.get("tif") for row in terrain))

    def test_terrain_selection_overrides_existing_local_tif(self):
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"terrain_selections": ["g-tile-a"]})
        self.assertEqual(errors, [])
        self.assertEqual(rows["terrain"],
                         [{"site": "SYNTH", "mount-stream": None,
                           "tif": None, "mount-site": None,
                           "wkt-file": None, "access-level": None,
                           "geodata": "g-tile-a", "file-order-index": 0,
                           "stack": None}])
        self.assertTrue(any("资料库条目 1 个" in w for w in warnings))

    def test_terrain_selection_clears_file_import_only_columns(self):
        """选择行（库内条目模式）必须显式清掉 tif 专属列。

        模板第 2 行的默认值会经 merged=dict(defaults) 合并进每行：
        tif 残留 → validate_tables 判「四选一」失败；
        mount-site / wkt-file 残留 → 判「库内条目模式不支持」；
        access-level 残留 → 只会被判「不支持（已忽略）」并留一条假告警。
        """
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"terrain_selections": ["g-tile-a", "g-tile-b"]})
        self.assertEqual(errors, [])
        for row in rows["terrain"]:
            for key in ("tif", "mount-site", "wkt-file", "access-level"):
                self.assertIn(key, row)
                self.assertIsNone(row[key])

    def test_missing_terrain_without_selection_still_errors(self):
        _rows, _warnings, _missing, errors = fill.build_rows(
            _summary(terrain_file=""), SYNTH_POINTS)
        self.assertTrue(any("资料库地形条目" in e for e in errors), errors)

    def test_roughness_selections_use_geodata_and_shared_index(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"roughness_selections": ["ROUGH_TILE_1",
                                      {"id": "g-rough-2", "title": "ROUGH_TILE_2"}],
             "roughness_index": "ESA2020.txt"})
        self.assertEqual(errors, [])
        rough = rows["roughness"]
        self.assertEqual([row["geodata"] for row in rough],
                         ["ROUGH_TILE_1", "g-rough-2"])
        self.assertEqual([row["file-order-index"] for row in rough], [0, 1])
        self.assertIsNone(rough[0].get("stack"))
        self.assertTrue(rough[1]["stack"])
        self.assertTrue(all(row.get("index-file") == "ESA2020.txt" for row in rough))
        # 模板第 2 行的 source=ESA10m_2020 / replace=True 会经 merged=dict(defaults)
        # 合并进每行：source 与 geodata 互斥、replace 与 stack 互斥 ⇒ 选择行必须
        # 显式清掉（显式 None/False，不是「不写」）。
        self.assertTrue(all(row.get("source") is None for row in rough))
        self.assertTrue(all(row.get("replace") is False for row in rough))

    def test_roughness_selection_never_inherits_default_index_file(self):
        """选择行不得套用全局默认索引文件（W6 复审 P1-1）。

        summary["roughness_index"] 是解析器默认/项目文件推断值（典型 ESA2020.txt）；
        把它硬套到库内条目（如 CLC100m_2018）上，写者会按错表解码数值 →
        只告警不报错 → 粗糙度数值静默错。所以没有人工显式 override 时，
        选择行里根本不该出现 index-file 列。
        """
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(roughness_index="ESA2020.txt"), SYNTH_POINTS,
            {"roughness_selections": ["CLC100m_2018"]})
        self.assertEqual(errors, [])
        rough = rows["roughness"]
        self.assertEqual(len(rough), 1)
        self.assertNotIn("index-file", rough[0])
        self.assertEqual(rough[0]["geodata"], "CLC100m_2018")

    def test_roughness_selection_uses_explicit_index_override(self):
        """人工显式给了对照表（overrides）才写 index-file。"""
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(roughness_index="ESA2020.txt"), SYNTH_POINTS,
            {"roughness_selections": ["CLC100m_2018"],
             "roughness_index": "CLC2018.txt"})
        self.assertEqual(errors, [])
        rough = rows["roughness"]
        self.assertEqual([row.get("index-file") for row in rough], ["CLC2018.txt"])

    def test_non_selection_roughness_row_keeps_default_index_file(self):
        """非选择分支行为不变：默认索引文件照旧写进 index-file。"""
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(roughness_index="ESA2020.txt"), SYNTH_POINTS)
        self.assertEqual(errors, [])
        self.assertEqual(rows["roughness"][0]["index-file"], "ESA2020.txt")

    def test_selection_rows_pass_real_template_validation(self):
        """端到端：选择行写进**真模板**后，回读校验必须零错误。

        模板第 2 行的默认 source=ESA10m_2020 / replace=True 会经
        merged=dict(defaults) 合并进每行：source 与 geodata 二选一、
        replace 与 stack 互斥 ⇒ 之前这条路径必报。走真模板才能验到这层合并。
        """
        work = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(work, ignore_errors=True))
        made = {}
        for name in ("m1-TI.txt", "m1-TISD.txt", "m2-TI.txt", "m2-TISD.txt",
                     "WT6250D220_A.4.wtg"):
            path = work / name
            path.write_text("fixture", encoding="utf-8")
            made[name] = str(path)
        summary = _summary()
        # summary 里的路径是合成的（文件不存在）→ 校验会报「文件不存在」；
        # 这里给它们真文件，让断言聚焦在选择行本身的校验结论上。
        summary["mast_data"] = [
            {"mastName": "M1", "tim": _tim_file("m1-tim.txt"),
             "ti": made["m1-TI.txt"], "tis": made["m1-TISD.txt"]},
            {"mastName": "M2", "tim": _tim_file("m2-tim.txt"),
             "ti": made["m2-TI.txt"], "tis": made["m2-TISD.txt"]},
        ]
        summary["turbine_curve"] = made["WT6250D220_A.4.wtg"]
        rows, _warnings, _missing, errors = fill.build_rows(
            summary, SYNTH_POINTS,
            {"terrain_selections": ["g-tile-a", "g-tile-b"],
             "roughness_selections": ["ROUGH_TILE_1", "ROUGH_TILE_2"]})
        self.assertEqual(errors, [])
        out_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(out_dir, ignore_errors=True))
        target = out_dir / "filled.xlsx"
        fill._write_workbook(fill.DEFAULT_TEMPLATE, target, rows, [])
        tables, _parse_warnings, base_dirs = eb.parse_workbook(target)
        errors, _warnings = eb.validate_tables(
            tables, base_dirs, query_rows=None, db=None)
        self.assertEqual(errors, [])

    def test_selection_rows_survive_previous_workbook_as_template(self):
        """「上一轮生成的工作簿」当模板：选择行不得继承上一轮的文件导入列。

        模板第 2 行 = 上一轮写出来的行：地形是 tif 模式（tif/mount-site/
        access-level 有值）、粗糙度是 source 模式（index-file=ESA2020.txt）。
        写新工作簿时这些默认值会经 merged=dict(defaults) 合并进每一行 ⇒
          · 地形选择行继承 tif → validate 判「四选一」失败；
          · 粗糙度选择行继承 index-file → 写者拿到错的对照表按错表解码。
        本轮修复：库内条目模式（geodata）下这些列显式压空。
        """
        work = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(work, ignore_errors=True))
        made = {}
        for name in ("m1-TI.txt", "m1-TISD.txt", "m2-TI.txt", "m2-TISD.txt",
                     "WT6250D220_A.4.wtg", "terrain.tif"):
            path = work / name
            path.write_text("fixture", encoding="utf-8")
            made[name] = str(path)
        summary = _summary(terrain_file=made["terrain.tif"])
        summary["mast_data"] = [
            {"mastName": "M1", "tim": _tim_file("m1-tim.txt"),
             "ti": made["m1-TI.txt"], "tis": made["m1-TISD.txt"]},
            {"mastName": "M2", "tim": _tim_file("m2-tim.txt"),
             "ti": made["m2-TI.txt"], "tis": made["m2-TISD.txt"]},
        ]
        summary["turbine_curve"] = made["WT6250D220_A.4.wtg"]

        out_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(out_dir, ignore_errors=True))
        # 第一轮：tif 模式 + source 模式（写出带 tif / index-file 的工作簿）
        first_rows, _w, _m, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(errors, [])
        first_book = out_dir / "first.xlsx"
        fill._write_workbook(fill.DEFAULT_TEMPLATE, first_book, first_rows, [])

        # 第二轮：改用资料库条目，并把第一轮的工作簿当模板
        second_rows, _w, _m, errors = fill.build_rows(
            summary, SYNTH_POINTS,
            {"terrain_selections": ["g-tile-a"],
             "roughness_selections": ["CLC100m_2018"]})
        self.assertEqual(errors, [])
        second_book = out_dir / "second.xlsx"
        fill._write_workbook(first_book, second_book, second_rows, [])

        tables, _parse_warnings, base_dirs = eb.parse_workbook(second_book)
        errors, _warnings = eb.validate_tables(
            tables, base_dirs, query_rows=None, db=None)
        self.assertEqual(errors, [])
        terrain_row = tables["terrain"][0]
        for key in ("tif", "mount-site", "wkt-file", "access-level"):
            self.assertFalse(terrain_row.get(key),
                             "地形选择行继承了上一轮的 %s：%r" % (key, terrain_row.get(key)))
        self.assertEqual(terrain_row.get("geodata"), "g-tile-a")
        rough_row = tables["roughness"][0]
        self.assertFalse(rough_row.get("index-file"),
                         "粗糙度选择行继承了上一轮的对照表：%r" % rough_row.get("index-file"))
        self.assertFalse(rough_row.get("source"))
        self.assertEqual(rough_row.get("geodata"), "CLC100m_2018")

    def test_terrain_files_override_builds_multiple_tif_rows(self):
        files = [r"C:\tiles\n25_e085.tif", r"C:\tiles\n25_e090.tif"]
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(terrain_file=""), SYNTH_POINTS,
            {"terrain_files": files})
        self.assertEqual(errors, [])
        terrain = rows["terrain"]
        self.assertEqual([row["tif"] for row in terrain], files)
        self.assertEqual([row["terrain-name"] for row in terrain],
                         ["n25_e085", "n25_e090"])
        self.assertEqual([row["file-order-index"] for row in terrain], [0, 1])
        self.assertIsNone(terrain[0].get("stack"))
        self.assertTrue(terrain[1]["stack"])
        self.assertTrue(all(row["mount-site"] for row in terrain))
        self.assertTrue(any("2 份 .tif" in w for w in warnings))

    def test_selection_list_dedupes_and_ignores_blanks(self):
        self.assertEqual(
            fill._selection_list({"x": ["A", {"id": "A"}, "", {"title": "B"}, None]}, "x"),
            ["A", "B"])

    def test_selection_selector_ignores_label_fallback(self):
        """label 是给人看的展示串，回退到它会让写者按展示串精确匹配必然查不到。"""
        self.assertEqual(fill._selection_selector({"label": "[文件]地形 X · a.tif"}), "")
        self.assertEqual(fill._selection_selector({"id": "G1", "label": "x"}), "G1")
        self.assertEqual(fill._selection_selector({"title": "T1"}), "T1")
        self.assertEqual(fill._selection_list(
            {"x": [{"label": "[文件]地形 X"}]}, "x"), [])


class TestLayerPlan(unittest.TestCase):
    """preview② 有序挂载计划（terrain_layers / roughness_layers）的产行契约。

    列表顺序 = 挂载顺序（项目实测层在前、库内补充在后）；第 1 层不叠加栈。
    """

    def test_terrain_layers_mixed_local_and_library_in_list_order(self):
        plan = [
            {"kind": "local", "path": r"C:\tiles\measured.tif", "title": "实测地形"},
            {"kind": "library", "selector": "G-TILE-1", "title": "库内分幅"},
            {"kind": "local", "path": r"C:\tiles\supplement.tif"},
            # 同路径重复项在 _layer_list 里被去重，不许多出挂载行
            {"kind": "local", "path": r"C:\tiles\measured.tif", "title": "重复"},
        ]
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS, {"terrain_layers": plan})
        self.assertEqual(errors, [])
        terrain = rows["terrain"]
        self.assertEqual(len(terrain), 3)
        self.assertEqual([row["file-order-index"] for row in terrain], [0, 1, 2])
        self.assertIsNone(terrain[0].get("stack"))
        self.assertTrue(all(row["stack"] for row in terrain[1:]))

        measured, library, supplement = terrain
        # 本地层（项目实测）：tif 模式 + 层标题当库内地形名
        self.assertEqual(measured["tif"], r"C:\tiles\measured.tif")
        self.assertEqual(measured["terrain-name"], "实测地形")
        self.assertTrue(measured["mount-site"])
        self.assertEqual(measured["access-level"], 2)
        self.assertEqual(measured["target-epsg"], 4531)
        self.assertIsNone(measured.get("geodata"))
        # 库内层（补充分幅）：geodata 模式，tif 专属列全部压空
        self.assertEqual(library["geodata"], "G-TILE-1")
        self.assertIsNone(library["tif"])
        self.assertIsNone(library["mount-site"])
        self.assertIsNone(library["wkt-file"])
        self.assertIsNone(library["access-level"])
        # 第二份本地层名称回退到文件名去扩展名
        self.assertEqual(supplement["tif"], r"C:\tiles\supplement.tif")
        self.assertEqual(supplement["terrain-name"], "supplement")
        self.assertTrue(any("不再使用" in w for w in warnings), warnings)

    def test_terrain_layers_single_local_keeps_manual_name(self):
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"terrain_layers": [{"kind": "local", "path": r"C:\t\a.tif"}],
             "terrain_name": "北区地形", "target_epsg": "4531"})
        self.assertEqual(errors, [])
        self.assertEqual(rows["terrain"][0]["terrain-name"], "北区地形")
        self.assertEqual(rows["terrain"][0]["target-epsg"], 4531)

    def test_terrain_layers_multi_local_ignores_manual_name(self):
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"terrain_layers": [{"kind": "local", "path": r"C:\t\a.tif"},
                                {"kind": "local", "path": r"C:\t\b.tif"}],
             "terrain_name": "统一名"})
        self.assertEqual(errors, [])
        self.assertEqual([row["terrain-name"] for row in rows["terrain"]],
                         ["a", "b"])
        self.assertTrue(any("忽略人工地形名称" in w for w in warnings), warnings)

    def test_roughness_layers_local_writes_tif_row(self):
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"roughness_layers": [
                {"kind": "local", "path": r"C:\proj\03-WT输入\粗糙度\rough1.tif",
                 "title": "实测粗糙度"},
                {"kind": "library", "selector": "ROUGH-TILE-1",
                 "title": "库内粗糙度分幅"},
            ],
             "roughness_index": "CLC2018.txt",
             "target_epsg": "4531"})
        self.assertEqual(errors, [])
        local, library = rows["roughness"]
        # 本地层：登记+挂载一步（写者 --tif），默认 RoughValue，不强制对照表
        self.assertEqual(local["site"], "SYNTH")
        self.assertIsNone(local["source"])
        self.assertIsNone(local["geodata"])
        self.assertEqual(local["tif"], r"C:\proj\03-WT输入\粗糙度\rough1.tif")
        self.assertEqual(local["title"], "实测粗糙度")
        self.assertEqual(local["target-epsg"], 4531)
        self.assertEqual(local["info-type"], "roughvalue")
        self.assertEqual(local["file-order-index"], 0)
        self.assertIsNone(local.get("stack"))
        self.assertIs(local["replace"], False)
        self.assertNotIn("index-file", local)
        # 库内层：geodata 形状 + 只认人工显式对照表
        self.assertEqual(library["geodata"], "ROUGH-TILE-1")
        self.assertIsNone(library["source"])
        self.assertIs(library["replace"], False)
        self.assertTrue(library["stack"])
        self.assertEqual(library["index-file"], "CLC2018.txt")
        self.assertTrue(any("项目本地 .tif" in w for w in warnings), warnings)
        # 已人工指定目标 EPSG：不应再提示默认 4531
        self.assertFalse([w for w in warnings if "EPSG:4531" in w], warnings)

    def test_roughness_layers_local_without_target_epsg_uses_project_epsg(self):
        # tif 自身没投影声明时用工程 EPSG（同带），不再留空让写者回落 4531
        rows, warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"roughness_layers": [
                {"kind": "local", "path": r"C:\proj\rough1.tif"}]})
        self.assertEqual(errors, [])
        self.assertEqual(rows["roughness"][0]["target-epsg"], 4531)
        self.assertFalse([w for w in warnings if "target-epsg 留空" in w], warnings)

    def test_roughness_layers_degrees_tif_auto_epsg_4326(self):
        """内网回归（2026-11-26）：度坐标粗糙度 tif 不再套默认 4531。

        第 4 步曾因「tif 坐标与 3° 带假东不相容 @(120,42)」失败（exit 2）。
        预览阶段按 tif 角点量级推断 EPSG:4326，写者收到 4326 即直通经纬度。
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "rough_deg.tif")
            _write_dem_tif(path, origin_x=120.0, origin_y=42.0, sx=0.01, sy=0.01,
                           width=4, height=4)
            rows, warnings, _missing, errors = fill.build_rows(
                _summary(), SYNTH_POINTS,
                {"roughness_layers": [{"kind": "local", "path": path}]})
        self.assertEqual(errors, [])
        self.assertEqual(rows["roughness"][0]["target-epsg"], 4326)
        self.assertTrue(any("像经纬度" in w for w in warnings), warnings)

    def test_roughness_manual_epsg_conflicting_with_declared_tif_is_error(self):
        """人工 EPSG 与 tif 声明不一致 → 预览阶段报错（写者同口径会拒）。"""
        try:
            from PIL import Image
            import numpy as np
        except ImportError:
            self.skipTest("Pillow/numpy 不可用")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "geo.tif")
            Image.fromarray(np.zeros((4, 4), dtype="float32"), mode="F").save(
                path, tiffinfo={33550: (0.01, 0.01, 0.0),
                                33922: (0.0, 0.0, 0.0, 120.0, 42.0, 0.0),
                                34735: (1, 1, 0, 2, 1024, 0, 1, 2,
                                        2048, 0, 1, 4326)})
            rows, _warnings, _missing, errors = fill.build_rows(
                _summary(), SYNTH_POINTS,
                {"roughness_layers": [{"kind": "local", "path": path}],
                 "target_epsg": "4531"})
        self.assertEqual(rows["roughness"][0]["target-epsg"], 4531)
        self.assertTrue(any("不一致" in error for error in errors), errors)

    def test_roughness_manual_epsg_conflicting_with_degrees_inference_is_error(self):
        """无投影声明但坐标像经纬度：人工给投影 EPSG 也在预览阶段拦下。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "rough_deg.tif")
            _write_dem_tif(path, origin_x=120.0, origin_y=42.0, sx=0.01, sy=0.01,
                           width=4, height=4)
            rows, _warnings, _missing, errors = fill.build_rows(
                _summary(), SYNTH_POINTS,
                {"roughness_layers": [{"kind": "local", "path": path}],
                 "target_epsg": "4531"})
        self.assertEqual(rows["roughness"][0]["target-epsg"], 4531)
        self.assertTrue(any("角点量级推断" in error for error in errors), errors)

    def test_new_layer_keys_win_over_legacy_selections(self):
        """新旧键同时存在时以有序计划为准（Launcher 迁移期会同时带上旧键）。"""
        rows, _warnings, _missing, errors = fill.build_rows(
            _summary(), SYNTH_POINTS,
            {"terrain_layers": [{"kind": "library", "selector": "NEW-T"}],
             "terrain_selections": ["LEGACY-T"],
             "roughness_layers": [{"kind": "library", "selector": "NEW-R"}],
             "roughness_selections": ["LEGACY-R"]})
        self.assertEqual(errors, [])
        self.assertEqual([row["geodata"] for row in rows["terrain"]], ["NEW-T"])
        self.assertEqual([row["geodata"] for row in rows["roughness"]], ["NEW-R"])

    def test_layer_list_normalizes_and_dedupes(self):
        plan = fill._layer_list({"k": [
            {"kind": "LOCAL", "path": r"C:\t\a.tif"},
            {"kind": "local", "path": r"C:\T\A.TIF"},
            "bad",
            {"kind": "local"},
            {"kind": "library", "selector": "G1"},
            {"kind": "library", "selector": "g1"},
            {"kind": "stream", "x": 1},
        ]}, "k")
        self.assertEqual(plan, [
            {"kind": "local", "path": r"C:\t\a.tif", "title": "a"},
            {"kind": "library", "selector": "G1", "title": "G1"},
        ])


class TestBuildWorkbookLayerInputs(unittest.TestCase):
    """build_workbook 的层输入存在性核验（落盘前报错，不留半成品）。"""

    def test_missing_local_layer_paths_are_errors(self):
        work = Path(tempfile.mkdtemp(prefix="layer_inputs_"))
        self.addCleanup(lambda: shutil.rmtree(work, ignore_errors=True))
        curve = work / "WT6250D220_A.4.wtg"
        curve.write_text("fixture", encoding="utf-8")
        summary = _summary(turbine_curve=str(curve))
        overrides = {
            "terrain_layers": [{"kind": "local", "path": r"C:\nope\terrain.tif"}],
            "roughness_layers": [{"kind": "local", "path": r"C:\nope\rough.tif"}],
        }
        target = work / "out.xlsx"
        # 项目解析走真实解析器；这里只替换它的产物，聚焦层输入核验。
        with mock.patch.object(fill.wp, "summarize_project_work_dir",
                               return_value=summary), \
                mock.patch.object(fill.wp, "collect_points",
                                  return_value=SYNTH_POINTS):
            result = fill.build_workbook(str(work), target, overrides=overrides)
        self.assertFalse(result.ok)
        self.assertIn("地形文件不存在：{}".format(r"C:\nope\terrain.tif"), result.errors)
        self.assertIn("粗糙度文件不存在：{}".format(r"C:\nope\rough.tif"), result.errors)
        self.assertFalse(target.exists())

    def test_missing_roughness_local_path_errors_even_without_terrain_plan(self):
        """旧口径（单份项目 tif）下，粗糙度计划里的本地文件也必须核存在。"""
        work = Path(tempfile.mkdtemp(prefix="layer_inputs_"))
        self.addCleanup(lambda: shutil.rmtree(work, ignore_errors=True))
        terrain = work / "terrain.tif"
        terrain.write_text("fixture", encoding="utf-8")
        curve = work / "WT6250D220_A.4.wtg"
        curve.write_text("fixture", encoding="utf-8")
        summary = _summary(terrain_file=str(terrain), turbine_curve=str(curve))
        target = work / "out.xlsx"
        with mock.patch.object(fill.wp, "summarize_project_work_dir",
                               return_value=summary), \
                mock.patch.object(fill.wp, "collect_points",
                                  return_value=SYNTH_POINTS):
            result = fill.build_workbook(
                str(work), target,
                overrides={"roughness_layers": [
                    {"kind": "local", "path": str(work / "gone.tif")}]})
        self.assertFalse(result.ok)
        self.assertIn("粗糙度文件不存在：{}".format(str(work / "gone.tif")),
                      result.errors)
        self.assertFalse([e for e in result.errors if "地形文件不存在" in e])
        self.assertFalse(target.exists())


class TestBuildWorkbookNoFiles(unittest.TestCase):
    """目录/模板缺失时不抛异常、不写文件。"""

    def test_bad_work_dir(self):
        target = Path(tempfile.mkdtemp()) / "out.xlsx"
        result = fill.build_workbook(r"C:\no\such\dir", target)
        self.assertFalse(result.ok)
        self.assertTrue(result.errors)
        self.assertFalse(target.exists())

    def test_bad_template(self):
        target = Path(tempfile.mkdtemp()) / "out.xlsx"
        result = fill.build_workbook(str(ROOT), target, template=ROOT / "nope.xlsx")
        self.assertFalse(result.ok)
        self.assertFalse(target.exists())


class TestSynthesisTemplateDefaults(unittest.TestCase):
    """综合页不得把模板第 2 行（样例综合行）当成默认值。

    历史上这里只压空个别列：use-turbulence（2026-12-02）、IEC/湍流六列
    （2026-12-03）。2026-12-04 内网又一次证明「列清单」拦不住泄漏——重建 m1 后
    速度网格被写回 0.5/0.2/55、Weibull 被写成 3/0，综合再次失败。现在综合页
    整页不合并模板第 2 行；本类锁定这条不变量。
    """

    def _write(self, rows):
        import openpyxl
        out_dir = Path(tempfile.mkdtemp(prefix="synth_shadow_"))
        self.addCleanup(lambda: shutil.rmtree(out_dir, ignore_errors=True))
        target = out_dir / "out.xlsx"
        fill._write_workbook(fill.DEFAULT_TEMPLATE, target, rows, [])
        book = openpyxl.load_workbook(target, read_only=True)
        self.addCleanup(book.close)
        ws = book["synthesis"]
        header = list(next(ws.iter_rows(min_row=1, max_row=1, values_only=True)))
        out_rows = [dict(zip(header, values))
                    for values in ws.iter_rows(min_row=2, values_only=True)]
        return header, out_rows

    @staticmethod
    def _template_row():
        import openpyxl
        book = openpyxl.load_workbook(fill.DEFAULT_TEMPLATE, read_only=True,
                                      data_only=True)
        try:
            ws = book["synthesis"]
            header = list(next(ws.iter_rows(min_row=1, max_row=1, values_only=True)))
            values = list(next(ws.iter_rows(min_row=2, max_row=2, values_only=True)))
            return dict(zip(header, values))
        finally:
            book.close()

    def test_whole_sample_row_is_not_inherited(self):
        """行里没出现的列一律留空——不管样例行里写的是什么。"""
        rows = [{"site": "DEMO", "name": "综合1"},
                {"site": "DEMO", "name": "综合2"}]
        header, got = self._write({"synthesis": rows})
        self.assertEqual(len(got), 2)
        template = self._template_row()
        for row_in, row_out in zip(rows, got):
            for key, template_value in template.items():
                if template_value in (None, "") or key in row_in:
                    continue
                self.assertIn(row_out.get(key), (None, ""),
                              (key, template_value, row_out.get(key)))

    def test_speed_and_weibull_sample_values_do_not_leak(self):
        """2026-12-04 内网：这几列是重建 m1 后被写回的样例值。"""
        _, got = self._write({"synthesis": [{"site": "DEMO", "name": "综合1"}]})
        row = got[0]
        for column in ("matrix-speed-min", "matrix-speed-step", "matrix-speed-max",
                       "weibull-method-mapping", "weibull-method-points"):
            self.assertIn(row.get(column), (None, ""), (column, row.get(column)))

    def test_engine_flags_and_extreme_wind_sample_values_do_not_leak(self):
        """样例行的 compute-iec 0 / compute-curtailment TRUE / 极风数值同样不可继承。"""
        _, got = self._write({"synthesis": [{"site": "DEMO", "name": "综合1"}]})
        row = got[0]
        for column in ("compute-iec", "compute-curtailment", "compute-extreme-wind",
                       "extreme-wind-type", "extreme-wind-speed",
                       "extreme-wind-speed-100-years", "strong-wind-threshold",
                       "rews-rotor-segments", "parallel-core", "altitude",
                       "stability", "use-turbulence"):
            self.assertIn(row.get(column), (None, ""), (column, row.get(column)))

    def test_explicit_values_survive(self):
        """行里显式给的值（含 None）优先，压空只影响缺键的列。"""
        explicit = {"site": "DEMO", "name": "综合1",
                    "matrix-speed-min": 0.1, "matrix-speed-step": 0.1,
                    "matrix-speed-max": 60.0,
                    "weibull-method-mapping": 2, "weibull-method-points": 3,
                    "iec-turbulence-method": 0, "compute-iec": 1,
                    "use-turbulence": True}
        _, got = self._write({"synthesis": [explicit]})
        row = got[0]
        for key, value in explicit.items():
            self.assertEqual(row.get(key), value, key)

    def test_minimal_row_keeps_seed_layout_explicit(self):
        """综合行自己带的布局字段照常落盘（不是模板默认，是 build_rows 的显式输出）。"""
        explicit = {"site": "DEMO", "name": "综合1", "seed": True,
                    "configuration": "Nomapping", "wake-mapping-computation": 1,
                    "wohler-exponent": 4, "element-height": "M1=80"}
        _, got = self._write({"synthesis": [explicit]})
        row = got[0]
        for key, value in explicit.items():
            self.assertEqual(row.get(key), value, key)


@unittest.skipUnless(os.path.isdir(EXAMPLE_PATH),
                     "示例项目文件夹不存在（可用 WT_EXCEL_CHAIN_EXAMPLE 覆盖）")
class TestExampleProjectWorkbook(unittest.TestCase):
    """示例项目文件夹集成：生成 → 回读 → 断言每个板块都有行且无 schema 外列。"""

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.mkdtemp(prefix="excel_chain_fill_")
        cls.target = Path(cls.temp) / "202608_Test_全链.xlsx"
        cls.result = fill.build_workbook(EXAMPLE_PATH, cls.target)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.temp, ignore_errors=True)

    def test_ok_and_file_written(self):
        self.assertTrue(self.result.ok, "\n".join(self.result.errors))
        self.assertTrue(self.target.is_file())
        self.assertEqual(self.result.workbook_path, self.target)

    def test_every_sheet_has_rows(self):
        # 2026-11-24：标准版式 = 2 行元素配置（Nomapping/Mapping）+ 4 张综合
        # （3×Nomapping m=1/4/10 + 1×Mapping）。
        expected = {"project": 1, "site": 1, "terrain": 1, "roughness": 1,
                    "weather": 2, "turbine": 1, "element": 5, "config": 2,
                    "mapping": 1, "cfd": 1, "synthesis": 4}
        actual = {sheet: len(self.result.rows.get(sheet) or []) for sheet in expected}
        self.assertEqual(actual, expected)

    def test_parse_workbook_has_no_schema_out_columns(self):
        _tables, warnings, _base_dirs = eb.parse_workbook(self.target)
        offenders = [text for text in warnings if "未知列" in text or "未知 sheet" in text]
        self.assertEqual(offenders, [])

    def test_clone_rows_do_not_inherit_template_seed_defaults(self):
        """2026-12-01 内网综合步根因：-m4/-m10 行从模板第 2 行继承了 seed=TRUE、
        reference-climatology=M1、height=80，编排器按 seed 单选通道 → clone-from
        被静默丢弃、实际跑种子通道。生成物里克隆行必须显式压空这些列。"""
        tables, _warnings, _base_dirs = eb.parse_workbook(self.target)
        seeds = [row for row in tables["synthesis"] if row.get("seed")]
        clones = [row for row in tables["synthesis"] if row.get("clone-from")]
        self.assertEqual(len(seeds), 2, seeds)
        self.assertEqual(len(clones), 2, clones)
        for row in seeds:
            self.assertFalse(row.get("clone-from"), row)
        for row in clones:
            self.assertFalse(row.get("seed"), row)
            for column in ("reference-climatology", "reference-element",
                           "wind-turbine-type", "wt-type-version", "height"):
                self.assertIn(row.get(column), (None, ""), (column, row))
            # 2026-12-01 第二处：克隆行必须与克隆源同配置（Nomapping，不含绘图），
            # 且不写绘图响应开关（克隆继承源行 = 0；模板第 2 行的 1 不能继承）。
            self.assertEqual(row.get("configuration"),
                             seeds[0].get("configuration"), row)
            self.assertIsNone(row.get("wake-mapping-computation"), row)

    def test_dropped_sheets_absent(self):
        _tables, _warnings, _base_dirs = eb.parse_workbook(self.target)
        import openpyxl
        book = openpyxl.load_workbook(self.target, read_only=True)
        try:
            for sheet in fill.DROPPED_SHEETS:
                self.assertNotIn(sheet, book.sheetnames)
        finally:
            book.close()

    def test_example_values(self):
        rows = self.result.rows
        self.assertEqual(rows["project"][0]["name"], "202608_Test")
        self.assertEqual(rows["terrain"][0]["target-epsg"], 4531)
        self.assertEqual(rows["weather"][0]["name"], "C1831_125_Auto")
        # 示例项目已对齐：tim 通道高度 = CFT 塔高 = 125 m（用户授权修正测试数据）
        self.assertEqual(rows["weather"][0]["height"], 125.0)  # tim 通道 125.00m
        self.assertEqual(rows["element"][0]["z"], 125.0)       # 测风点相对地表 = 轮毂高
        self.assertEqual(rows["turbine"][0]["version-name"], "华润Ⅰ类-0.429")
        self.assertEqual([row["label"] for row in rows["element"]],
                         ["C1831", "C1832", "JWD1", "JWD2", "JWD3"])
        self.assertEqual(rows["synthesis"][0]["reference-climatology"], "C1831_125_Auto")
        # 两高度一致时不得产生「请核对」告警（这正是本波语义修正要保住的行为）
        self.assertFalse([t for t in self.result.warnings if "不一致" in t],
                         self.result.warnings)
        # synthesis 的气象高度与 weather.height 同源，也必须是 125
        self.assertEqual(rows["synthesis"][0]["element-height"], "C1831=125;C1832=125")

    def test_mapping_span_is_step_multiple(self):
        """模板步长参与映射：跨度必须是它的整数倍，否则写者 input_invalid 硬拒。"""
        row = self.result.rows["mapping"][0]
        for span in (row["se-x"] - row["nw-x"], row["nw-y"] - row["se-y"]):
            self.assertAlmostEqual(span % 100.0, 0.0, places=6)


class TestWorkbookLayout(unittest.TestCase):
    """排版层：只加样式/批注/列宽/冻结/筛选，不改任何单元格值。

    这一层对写者零影响（parse_workbook 用 values_only 读值），但会让工程师打开
    工作簿时分不清「自动化算的」和「模板默认的」——所以取值来源必须显式标色，
    且配色/图例本身要有断言，不能只靠人眼看一眼。
    """

    @classmethod
    def setUpClass(cls):
        import openpyxl
        cls.temp = tempfile.mkdtemp(prefix="excel_chain_style_")
        cls.target = Path(cls.temp) / "layout.xlsx"
        # 直接喂合成行：排版层与「项目文件夹是否在」无关，不依赖示例项目存在。
        rows, _warnings, _missing, errors = fill.build_rows(_summary(), SYNTH_POINTS)
        assert not errors, errors
        fill._write_workbook(fill.DEFAULT_TEMPLATE, cls.target, rows, [])
        cls.book = openpyxl.load_workbook(cls.target)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.book.close()
        except Exception:
            pass
        shutil.rmtree(cls.temp, ignore_errors=True)

    def test_values_unchanged_by_styling(self):
        """排版前后回读值完全一致（样式不得污染 parse_workbook 的结果）。"""
        _tables, warnings, _dirs = eb.parse_workbook(self.target)
        offenders = [t for t in warnings if "未知列" in t or "未知 sheet" in t]
        self.assertEqual(offenders, [])

    def test_header_style_on_every_generated_sheet(self):
        for sheet in fill.GENERATED_SHEETS:
            ws = self.book[sheet]
            head = ws.cell(row=1, column=1)
            self.assertTrue(head.font.b, sheet)
            self.assertEqual(head.fill.start_color.rgb, "00" + fill._HEADER_FILL, sheet)
            self.assertIsNotNone(head.comment, sheet)
            self.assertGreaterEqual(ws.row_dimensions[1].height, 24, sheet)

    def test_first_column_comment_carries_legend(self):
        """图例挂在第一列表头批注里（不能新建 sheet：未知 sheet 是硬错误）。"""
        for sheet in fill.GENERATED_SHEETS:
            text = self.book[sheet].cell(row=1, column=1).comment.text
            self.assertIn("绿底", text, sheet)
            self.assertIn("橙底", text, sheet)
            self.assertIn("灰底", text, sheet)

    def test_freeze_and_filter(self):
        for sheet in fill.GENERATED_SHEETS:
            ws = self.book[sheet]
            self.assertEqual(ws.freeze_panes, "B2", sheet)
            self.assertTrue(ws.auto_filter.ref, sheet)

    def test_no_extra_sheet_created(self):
        self.assertEqual(sorted(self.book.sheetnames), sorted(fill.GENERATED_SHEETS))

    def test_state_colors_are_distinct(self):
        """三种状态三种底色，且空值不上色（否则「空」和「模板默认」看起来一样）。"""
        self.assertEqual(len(set(fill._STATE_FILL.values())), 3)
        self.assertNotIn(fill.STATE_EMPTY, fill._STATE_FILL)

    def test_cell_state_classification(self):
        self.assertEqual(fill._cell_state("name", {"name": "X"}, {}), fill.STATE_WRITTEN)
        self.assertEqual(fill._cell_state("tim-from", {"tim-from": None},
                                          {"tim-from": "testMESO"}), fill.STATE_CLEARED)
        self.assertEqual(fill._cell_state("lat", {}, {"lat": 39.9}), fill.STATE_TEMPLATE)
        self.assertEqual(fill._cell_state("wkt-file", {}, {}), fill.STATE_EMPTY)

    def test_display_width_counts_cjk_as_two(self):
        self.assertEqual(fill._display_width("abc"), 3)
        self.assertEqual(fill._display_width("中"), 2)
        self.assertEqual(fill._display_width(""), 0)

    def test_written_element_cells_never_inherit_template_elevation(self):
        """缺陷只在落盘后可见：_write_workbook 用 merged=dict(defaults) 补键。

        所以断言必须读回磁盘上的工作簿，不能只看 build_rows 的 dict——
        行里缺 ground-elevation / pcm 时，模板第 2 行的 50.0 / true 会灌进来。
        """
        import openpyxl
        summary = _summary()
        for mast in summary["masts"]:
            mast["elevation"] = ""
        rows, warnings, _missing, errors = fill.build_rows(summary, SYNTH_POINTS)
        self.assertEqual(errors, [])
        target = Path(tempfile.mkdtemp(prefix="excel_chain_pcm_")) / "pcm.xlsx"
        self.addCleanup(shutil.rmtree, str(target.parent), True)
        fill._write_workbook(fill.DEFAULT_TEMPLATE, target, rows, warnings)
        book = openpyxl.load_workbook(target, read_only=True)
        self.addCleanup(book.close)
        ws = book["element"]
        header = list(next(ws.iter_rows(min_row=1, max_row=1, values_only=True)))
        col_kind = header.index("kind")
        col_ge = header.index("ground-elevation")
        col_pcm = header.index("pcm")
        seen = []
        for values in ws.iter_rows(min_row=2, values_only=True):
            seen.append(values[col_kind])
            self.assertIsNone(values[col_ge], "{} 行继承了模板 ground-elevation".format(values[col_kind]))
            self.assertIsNone(values[col_pcm], "{} 行继承了模板 pcm".format(values[col_kind]))
        self.assertEqual(sorted(seen), ["mast", "mast", "turbine", "turbine"])


class TestLauncherHelpers(unittest.TestCase):
    """Launcher 纯 helper（不建 Tk）：默认路径 / 副本库白名单 / 退出码文案。"""

    @classmethod
    def setUpClass(cls):
        import WT_Launcher
        cls.app = WT_Launcher.LauncherApp

    def test_default_xlsx_path(self):
        path = self.app._excel_chain_default_xlsx(r"C:\proj\DEMO", "DEMO", "20260101_010101")
        self.assertEqual(path, os.path.join(r"C:\proj\DEMO", "04-WT输出",
                                            "DEMO_全链_20260101_010101.xlsx"))

    def test_default_xlsx_path_falls_back_to_dir_name(self):
        path = self.app._excel_chain_default_xlsx(r"C:\proj\DEMO", "", "S")
        self.assertTrue(os.path.basename(path) == "DEMO_全链_S.xlsx")

    def test_default_out_dir(self):
        path = self.app._excel_chain_default_out_dir(r"C:\proj\DEMO", "20260101")
        self.assertEqual(path, os.path.join(r"C:\proj\DEMO", "04-WT输出",
                                            "excel_chain_20260101"))

    def test_chain_internal_dir_and_reverse(self):
        """2026-12-08 文件隔离：交付目录 → `_链路中间`，可反推回交付目录。"""
        deliver = os.path.join(r"C:\proj\DEMO", "04-WT输出")
        internal = self.app._excel_chain_internal_dir(deliver)
        self.assertEqual(internal, os.path.join(deliver, "_链路中间"))
        self.assertEqual(self.app._excel_chain_deliver_dir_from_internal(internal),
                         deliver)
        # 旧运行（产物目录既是交付又是中间件）：不套子目录，反推也不变。
        self.assertEqual(self.app._excel_chain_deliver_dir_from_internal(deliver),
                         deliver)
        self.assertEqual(self.app._excel_chain_internal_dir(""), "")

    def test_chain_internal_xlsx_lives_under_internal_dir(self):
        deliver = os.path.join(r"C:\proj\DEMO", "04-WT输出")
        path = self.app._excel_chain_internal_xlsx(deliver, "DEMO", "S")
        self.assertEqual(path, os.path.join(deliver, "_链路中间",
                                            "DEMO_全链_S.xlsx"))
        # 交付目录根不再放工作簿（否则与 m1/m4/m10 混放）。
        self.assertFalse(path.startswith(os.path.join(deliver, "DEMO_全链_")))

    def test_copy_db_whitelist(self):
        for good in ("MUPLocalDb_verify", "MUPLocalDb_test", "MUPLocalDb_SANDBOX"):
            self.assertTrue(self.app._excel_chain_copy_db_ok(good), good)
        for bad in ("MUPLocalDb", "", "   ", "MUPLocalDb_test2", None):
            self.assertFalse(self.app._excel_chain_copy_db_ok(bad), bad)

    def test_status_text_mentions_exit_code_and_manifest(self):
        text = self.app._excel_chain_status_text(0, r"C:\out\manifest.json")
        self.assertIn("exit=0", text)
        self.assertIn("manifest.json", text)
        # 没有 manifest 路径时不拼 "manifest=" 段（文案里提到 rollback_summary 是允许的）
        self.assertNotIn("manifest=", self.app._excel_chain_status_text(3, ""))
        for code in (2, 3):
            self.assertIn("exit={}".format(code), self.app._excel_chain_status_text(code))


class TestTimSectorEncoding(unittest.TestCase):
    """参考塔 tim 是 GBK 时，中文「风向」列名也能识别。

    旧实现 `errors="replace"` 把 GBK 字节改成 U+FFFD，_DIR_CHANNEL_HINTS 里的
    中文线索永远匹配不到 → 扇区解析返回 None（CFD 步随后 fail-closed）。
    """

    def _write(self, tmp, encoding):
        lines = ["Created by Windographer"] + [""] * 11 + [
            "Date/Time\tCh2_Anem_100.00m_SE_Avg_m/s [m/s]\t"
            "Ch3_风向_100.00m_Avg [Deg]\t",
            "2023/04/02 00:00\t3.9\t0.0\t",
            "2023/04/02 00:10\t4.0\t30.0\t",
            "2023/04/02 00:20\t4.1\t200.0\t",
        ]
        path = os.path.join(tmp, "mast-tim.txt")
        with open(path, "wb") as fh:
            fh.write(("\n".join(lines) + "\n").encode(encoding))
        return path

    def test_gbk_chinese_direction_header_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, "gb18030")
            sectors = fill.tim_sector_directions(path)
        self.assertIsNotNone(sectors)
        self.assertEqual(len(sectors), 3)

    def test_utf8_direction_header_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, "utf-8")
            sectors = fill.tim_sector_directions(path)
        self.assertIsNotNone(sectors)
        self.assertEqual(len(sectors), 3)


class TestChainSiteEpsgArgv(unittest.TestCase):
    """site 页 epsg → 站点写者 --epsg（全链唯一投影入口，2026-11-27）。"""

    def _argv(self, **row):
        row = dict({"name": "工程", "center-x": 40533190.0,
                    "center-y": 5130516.0, "radius": 8000}, **row)
        calls = eb.build_argv("site", [row], "MUPLocalDb_x_verify", False,
                              "工程", [Path(".")], None, None)
        self.assertEqual(len(calls), 1)
        return calls[0]

    def test_epsg_forwarded(self):
        argv = self._argv(epsg=4528)
        index = argv.index("--epsg")
        self.assertEqual(argv[index + 1], "4528")

    def test_absent_epsg_not_forwarded(self):
        self.assertNotIn("--epsg", self._argv())

    def test_epsg_and_wkt_file_are_exclusive(self):
        errors, _warnings = eb.validate_tables(
            {"site": [dict({"name": "工程", "_row": 1, "epsg": 4528,
                            "wkt-file": "x.wkt"})]}, [Path(".")], None)
        self.assertTrue([e for e in errors if "二选一" in e], errors)


class TestGeneratedSheetsSchema(unittest.TestCase):
    """GENERATED_SHEETS 每个成员都在 SHEET_COLUMNS 中（不要求顺序）。"""

    def test_generated_sheets_subset_of_sheet_columns(self):
        for sheet in fill.GENERATED_SHEETS:
            self.assertIn(
                sheet, eb.SHEET_COLUMNS,
                f"GENERATED_SHEETS member '{sheet}' is not in eb.SHEET_COLUMNS",
            )


if __name__ == "__main__":
    unittest.main()
