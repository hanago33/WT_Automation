# encoding: utf-8
"""mup_largepark_import 单元测试与纯函数/计划形状测试。

硬约束：
  1. 测试不得连接真实数据库（全部查询通过 mock 接管）。
  2. 测试不得写 ProgramData（文件操作严格限制在 tempfile.TemporaryDirectory 内部）。
   3. 覆盖：GeoJSON payload 边界、场区风机覆盖、参数映射、upsert 判定、
      推力曲线解析失败与候选列表、文件路径生成、原子写（tmp 目录）。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_largepark_import as lp
import mup_weather_import as mw

FAKE_DB = "MUPLocalDb_site_verify"
FAKE_WRA_ID = "11111111-2222-3333-4444-555555555555"
FAKE_CASE_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
FAKE_CURVE_ID = "66666666-7777-8888-9999-000000000000"

# 站点投影米制坐标：正方形 [500000, 3050000] .. [503000, 3053000]。
ORIGIN_X = 500000.0
ORIGIN_Y = 3050000.0
SQUARE_RING = [
    [ORIGIN_X, ORIGIN_Y],
    [ORIGIN_X + 3000.0, ORIGIN_Y],
    [ORIGIN_X + 3000.0, ORIGIN_Y + 3000.0],
    [ORIGIN_X, ORIGIN_Y + 3000.0],
    [ORIGIN_X, ORIGIN_Y],
]


# MUP 写出的 Feature 固定带这三项属性（MTDWRAAnalysisLargeParkFileWriter::Write）；
# 读取器无条件取键，因此基准 payload 必须带齐。
DEFAULT_PROPERTIES = {"Name": "场区 1", "DMean": 100.0, "HMean": 100.0}


def _feature_collection(rings=None, geometry_type="Polygon", properties=None):
    """生成 MUP 期望的 GeoJSON FeatureCollection 形状。"""
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": geometry_type,
                    "coordinates": deepcopy(rings if rings is not None else [SQUARE_RING]),
                },
                "properties": deepcopy(DEFAULT_PROPERTIES if properties is None else properties),
            }
        ],
    }


def _polygon(payload=None):
    res = lp.validate_geojson_payload(payload if payload is not None else _feature_collection())
    assert res.ok, res.message
    return res.data["polygon"]


def _mock_analysis_row(wra_id=FAKE_WRA_ID, name="综合1", number=1, co_id="co-1", case_id=FAKE_CASE_ID):
    return [[wra_id, name, str(number), co_id, case_id]]


def _mock_thrust_curves():
    return [
        [
            FAKE_CURVE_ID,
            "Cp0.429",
            "1.225",
            "MUPWindTurbineTypeAirDensityCurve",
            "col-1",
            "WT6250D220-Test",
        ],
        [
            "77777777-0000-0000-0000-000000000001",
            "版本 (1)",
            "1.025",
            "MUPWindTurbineTypeAirDensityCurve",
            "col-2",
            "WT-MultiDensity",
        ],
        [
            "77777777-0000-0000-0000-000000000002",
            "版本 (1)",
            "1.225",
            "MUPWindTurbineTypeAirDensityCurve",
            "col-2",
            "WT-MultiDensity",
        ],
    ]


def _mock_many_thrust_curves(n=200):
    return [
        [
            f"77777777-0000-0000-0000-{i:012d}",
            f"版本 ({i})",
            "1.225",
            "MUPWindTurbineTypeAirDensityCurve",
            f"col-{i}",
            f"WT-Model-{i}",
        ]
        for i in range(1, n + 1)
    ]


class TestLargeParkSpecValidation(unittest.TestCase):
    """测试参数规格合法性校验。"""

    def test_valid_spec(self):
        spec = lp.LargeParkSpec(db=FAKE_DB, analysis="综合1")
        issues = spec.validate()
        self.assertEqual(len(issues), 0)

    def test_empty_db_or_analysis(self):
        spec_bad_db = lp.LargeParkSpec(db="", analysis="综合1")
        self.assertTrue(any("数据库名" in i.message for i in spec_bad_db.validate()))

        spec_bad_analysis = lp.LargeParkSpec(db=FAKE_DB, analysis="")
        self.assertTrue(any("目标综合" in i.message for i in spec_bad_analysis.validate()))

    def test_invalid_numerical_bounds(self):
        spec_h = lp.LargeParkSpec(db=FAKE_DB, analysis="1", h_mean=0)
        self.assertTrue(any("h-mean" in i.message for i in spec_h.validate()))

        spec_d = lp.LargeParkSpec(db=FAKE_DB, analysis="1", d_mean=-10)
        self.assertTrue(any("d-mean" in i.message for i in spec_d.validate()))

        spec_z0 = lp.LargeParkSpec(db=FAKE_DB, analysis="1", z0=0)
        self.assertTrue(any("z0" in i.message for i in spec_z0.validate()))

        spec_hstart = lp.LargeParkSpec(db=FAKE_DB, analysis="1", h_start=-1)
        self.assertTrue(any("h-start" in i.message for i in spec_hstart.validate()))

        spec_ibl = lp.LargeParkSpec(db=FAKE_DB, analysis="1", ibl1=-0.1)
        self.assertTrue(any("ibl1" in i.message for i in spec_ibl.validate()))

    def test_geojson_file_validation(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. 文件不存在
            bad_path = Path(td) / "not_exist.geojson"
            spec_not_found = lp.LargeParkSpec(db=FAKE_DB, analysis="1", polygon_geojson=bad_path)
            self.assertTrue(any("文件缺失" in i.message for i in spec_not_found.validate()))
            self.assertFalse(any("JSON/结构非法" in i.message for i in spec_not_found.validate()))

            # 2. 文件内容非合法 JSON
            bad_json = Path(td) / "bad.geojson"
            bad_json.write_text("NOT_VALID_JSON{{{", encoding="utf-8")
            spec_bad_json = lp.LargeParkSpec(db=FAKE_DB, analysis="1", polygon_geojson=bad_json)
            self.assertTrue(any("JSON/结构非法" in i.message for i in spec_bad_json.validate()))
            self.assertFalse(any("文件缺失" in i.message for i in spec_bad_json.validate()))

            # 3. JSON 合法但结构非法：也必须走 JSON/结构非法分支
            bad_structure = Path(td) / "bad_structure.geojson"
            bad_structure.write_text(
                json.dumps({"type": "FeatureCollection", "features": []}), encoding="utf-8")
            spec_bad_structure = lp.LargeParkSpec(
                db=FAKE_DB, analysis="1", polygon_geojson=bad_structure)
            self.assertTrue(any("仅支持单要素" in i.message and "实际=0" in i.message
                                for i in spec_bad_structure.validate()))

            # 4. 合法 GeoJSON
            good_json = Path(td) / "good.geojson"
            good_json.write_text(json.dumps(_feature_collection()), encoding="utf-8")
            spec_good = lp.LargeParkSpec(db=FAKE_DB, analysis="1", polygon_geojson=good_json)
            self.assertEqual(len(spec_good.validate()), 0)


class TestGeoJsonPayloadValidation(unittest.TestCase):
    """纯 payload 边界：不连库、不写盘、不生成写库计划。"""

    def _assert_rejected(self, payload, text, code=mw.ImportCode.INPUT):
        res = lp.validate_geojson_payload(payload)
        self.assertFalse(res.ok, res.message)
        self.assertEqual(res.code, code)
        self.assertIn(text, res.message)
        self.assertTrue(res.issues)
        self.assertEqual(res.issues[0].code, code)
        return res

    def test_valid_closed_square(self):
        res = lp.validate_geojson_payload(_feature_collection())
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, mw.ImportCode.OK)
        polygon = res.data["polygon"]
        self.assertEqual(polygon.area_m2, 9_000_000.0)
        self.assertEqual(polygon.exterior_ring[0], polygon.exterior_ring[-1])

    def test_top_level_must_be_feature_collection(self):
        self._assert_rejected({"type": "Polygon"}, "顶层必须是 FeatureCollection")
        self._assert_rejected([], "顶层必须是 FeatureCollection")

    def test_multiple_features_rejected(self):
        payload = _feature_collection()
        payload["features"].append(deepcopy(payload["features"][0]))
        self._assert_rejected(payload, "仅支持单要素")
        self.assertIn("实际=2", lp.validate_geojson_payload(payload).message)

    def test_multipolygon_rejected_with_reason(self):
        payload = _feature_collection(geometry_type="MultiPolygon")
        res = self._assert_rejected(payload, "MultiPolygon 不受支持")
        self.assertIn("强转 IPolygon", res.message)
        self.assertIn("ExteriorRing", res.message)

    def test_other_geometry_type_rejected(self):
        self._assert_rejected(
            _feature_collection(geometry_type="LineString"), "实际='LineString'")

    def test_unclosed_ring_rejected(self):
        ring = deepcopy(SQUARE_RING)
        ring[-1] = [ORIGIN_X + 1.0, ORIGIN_Y + 1.0]
        res = self._assert_rejected(_feature_collection([ring]), "外环未闭合")
        self.assertIn("首点=", res.message)
        self.assertIn("尾点=", res.message)
        self.assertEqual(res.issues[0].detail["reason"], "ring_not_closed")

    def test_closure_tolerance_accepts_tiny_float_gap(self):
        ring = deepcopy(SQUARE_RING)
        ring[-1] = [ORIGIN_X + 5e-7, ORIGIN_Y]
        payload = _feature_collection([ring])
        self.assertTrue(lp.validate_geojson_payload(payload).ok)

    def test_three_points_rejected(self):
        ring = [[ORIGIN_X, ORIGIN_Y], [ORIGIN_X + 3000.0, ORIGIN_Y], [ORIGIN_X, ORIGIN_Y]]
        res = self._assert_rejected(_feature_collection([ring]), "至少 4 个")
        self.assertIn("实际=3", res.message)

    def test_lon_lat_rejected(self):
        ring = [[108.0, 31.0], [108.1, 31.0], [108.1, 31.1], [108.0, 31.1], [108.0, 31.0]]
        res = self._assert_rejected(_feature_collection([ring]), "疑似经纬度/单位错误")
        self.assertIn("108", res.message)
        self.assertIn("31", res.message)
        self.assertIn("100000..1e+08", res.message)

    def test_coordinate_magnitude_boundary(self):
        low = [
            [99999.0, 3050000.0], [100000.0, 3050000.0],
            [100000.0, 3053000.0], [99999.0, 3050000.0],
        ]
        self.assertIn("疑似经纬度/单位错误",
                      lp.validate_geojson_payload(_feature_collection([low])).message)
        high = [
            [100000.0, 100000.0], [100000001.0, 100000.0],
            [100000001.0, 100001.0], [100000.0, 100000.0],
        ]
        self.assertIn("疑似经纬度/单位错误",
                      lp.validate_geojson_payload(_feature_collection([high])).message)

    def test_collinear_ring_rejected(self):
        ring = [
            [ORIGIN_X, ORIGIN_Y], [ORIGIN_X + 1000.0, ORIGIN_Y],
            [ORIGIN_X + 2000.0, ORIGIN_Y], [ORIGIN_X + 3000.0, ORIGIN_Y],
            [ORIGIN_X, ORIGIN_Y],
        ]
        res = self._assert_rejected(_feature_collection([ring]), "点共线/重复")
        self.assertIn("面积=0", res.message)

    def test_repeated_points_ring_rejected(self):
        ring = [[ORIGIN_X, ORIGIN_Y]] * 5
        res = self._assert_rejected(_feature_collection([ring]), "点共线/重复")
        self.assertEqual(res.issues[0].detail["area_m2"], 0.0)

    def test_file_name_does_not_override_default_name(self):
        res = lp.validate_geojson_payload(_feature_collection())
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["polygon"].name, lp.DEFAULT_PARK_NAME)

        custom = lp.validate_geojson_payload(_feature_collection(), default_name="场区 7")
        self.assertEqual(custom.data["polygon"].name, "场区 7")

        named = _feature_collection(properties={"Name": "文件中的名字", "DMean": 100.0, "HMean": 100.0})
        self.assertEqual(lp.validate_geojson_payload(named).data["polygon"].name,
                         lp.DEFAULT_PARK_NAME)

    def test_missing_properties_rejected(self):
        payload = _feature_collection()
        payload["features"][0]["properties"] = {}
        res = self._assert_rejected(payload, "properties.Name 必须是字符串")
        self.assertEqual(res.issues[0].detail["reason"], "attribute_name")

    def test_missing_properties_object_rejected(self):
        payload = _feature_collection()
        del payload["features"][0]["properties"]
        res = self._assert_rejected(payload, "Feature.properties 必须是对象")
        self.assertEqual(res.issues[0].detail["reason"], "attributes_object")

    def test_non_string_name_rejected(self):
        payload = _feature_collection(properties={"Name": 1, "DMean": 100.0, "HMean": 100.0})
        self._assert_rejected(payload, "properties.Name 必须是字符串")

    def test_non_numeric_dmean_rejected(self):
        for bad in ("100", None, True):
            payload = _feature_collection(properties={"Name": "场区 1", "DMean": bad, "HMean": 100.0})
            res = self._assert_rejected(payload, "properties.DMean 必须是有限数值")
            self.assertEqual(res.issues[0].detail["attribute"], "DMean")

    def test_missing_hmean_rejected(self):
        payload = _feature_collection(properties={"Name": "场区 1", "DMean": 100.0})
        res = self._assert_rejected(payload, "properties.HMean 必须是有限数值")
        self.assertEqual(res.issues[0].detail["attribute"], "HMean")

    def test_inner_rings_rejected_fail_closed(self):
        # MUP 取边只用 ExteriorRing，包含判定 Buffer(1.0) 却保留大洞；
        # 写者无法忠实复现两侧口径，故拒绝多环而非静默只算外环。
        hole = [
            [ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0],
            [ORIGIN_X + 2000.0, ORIGIN_Y + 1000.0],
            [ORIGIN_X + 2000.0, ORIGIN_Y + 2000.0],
            [ORIGIN_X + 1000.0, ORIGIN_Y + 2000.0],
            [ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0],
        ]
        payload = _feature_collection([SQUARE_RING, hole])
        res = self._assert_rejected(payload, "只支持单外环")
        self.assertEqual(res.issues[0].detail["reason"], "inner_rings_unsupported")
        self.assertEqual(res.issues[0].detail["actual"], 2)

    def test_invalid_coordinate_value_rejected(self):
        ring = deepcopy(SQUARE_RING)
        ring[1] = ["108", 3050000.0]
        self._assert_rejected(_feature_collection([ring]), "坐标[1]")


class TestTurbineCoverage(unittest.TestCase):
    """场区机位数：纯坐标射线法，所有库读取由 mock 提供。"""

    def _turbine(self, label, x, y):
        return lp.TurbinePoint("el-" + label, label, x, y)

    def test_two_turbines_inside_pass(self):
        turbines = [
            self._turbine("WT1", ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0),
            self._turbine("WT2", ORIGIN_X + 2000.0, ORIGIN_Y + 2000.0),
        ]
        res = lp.validate_turbine_coverage(_polygon(), turbines)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["inside_count"], 2)

    def test_boundary_turbine_counts(self):
        turbines = [
            self._turbine("WT1", ORIGIN_X, ORIGIN_Y + 1500.0),
            self._turbine("WT2", ORIGIN_X + 1500.0, ORIGIN_Y),
        ]
        res = lp.validate_turbine_coverage(_polygon(), turbines)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["inside_count"], 2)

    def test_one_turbine_fails_with_count(self):
        turbines = [
            self._turbine("WT1", ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0),
            self._turbine("WT2", ORIGIN_X + 9000.0, ORIGIN_Y + 9000.0),
        ]
        res = lp.validate_turbine_coverage(_polygon(), turbines)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("场区内风机数 = 1", res.message)
        self.assertEqual(res.issues[0].detail["inside_count"], 1)

    def test_zero_turbine_fails_with_count(self):
        res = lp.validate_turbine_coverage(_polygon(), [])
        self.assertFalse(res.ok)
        self.assertIn("场区内风机数 = 0", res.message)

    @mock.patch.object(lp, "_rows")
    def test_inspect_analysis_turbine_coordinates_uses_readonly_select(self, mock_rows):
        mock_rows.return_value = [
            ["el-1", "WT1", "501000.0", "3051000.0"],
            ["el-2", "WT2", "502000.0", "3052000.0"],
        ]
        turbines = lp.inspect_analysis_turbine_coordinates(FAKE_DB, FAKE_WRA_ID)
        self.assertEqual(len(turbines), 2)
        self.assertEqual(turbines[0].x, 501000.0)
        sql = mock_rows.call_args.args[1].upper()
        self.assertIn("SELECT", sql)
        self.assertIn("FROM DBO.WRAANALYSISELEMENTS", sql)
        self.assertIn("E.POINT_X", sql)
        self.assertIn("E.POINT_Y", sql)
        for forbidden in ("INSERT", "UPDATE", "DELETE", "MERGE", "EXEC"):
            self.assertNotIn(forbidden, sql)


class TestThrustCurveResolution(unittest.TestCase):
    """测试推力曲线按库解析逻辑及候选列表展示。"""

    @mock.patch.object(lp, "_rows")
    def test_resolve_by_guid_success(self, mock_rows):
        mock_rows.return_value = _mock_thrust_curves()
        curve_id, info, candidates = lp.resolve_thrust_curve(FAKE_DB, FAKE_CURVE_ID)
        self.assertEqual(curve_id, FAKE_CURVE_ID)
        self.assertEqual(info["turbine_name"], "WT6250D220-Test")
        self.assertEqual(info["air_density"], 1.225)
        # GUID 只查 1 行，candidates 返回空列表，同时验证走 _CURVE_SELECT_BY_ID
        self.assertEqual(len(candidates), 0)
        self.assertIn("c.Id =", mock_rows.call_args[0][1])

    @mock.patch.object(lp, "_rows")
    def test_resolve_by_guid_non_density_type_success(self, mock_rows):
        mock_rows.return_value = [[
            FAKE_CURVE_ID, "Cp0.429", "1.225", "MTDWindTurbineTypeCurve", "col-1", "WT-NonDensity"
        ]]
        curve_id, info, candidates = lp.resolve_thrust_curve(FAKE_DB, FAKE_CURVE_ID)
        self.assertEqual(curve_id, FAKE_CURVE_ID)
        self.assertEqual(len(candidates), 0)
        self.assertEqual(info["discriminator"], "MTDWindTurbineTypeCurve")

    @mock.patch.object(lp, "_rows")
    def test_resolve_by_guid_not_found_truncated_candidates(self, mock_rows):
        # 第 1 次按 GUID 查返回空，第 2 次查密度曲线候选返回 200 条
        mock_rows.side_effect = [[], _mock_many_thrust_curves(200)]
        fake_guid = "99999999-9999-9999-9999-999999999999"
        with self.assertRaises(LookupError) as ctx:
            lp.resolve_thrust_curve(FAKE_DB, fake_guid)
        err = str(ctx.exception)
        self.assertIn(f"推力曲线 GUID '{fake_guid}' 在 dbo.WTTypeCurve 中不存在", err)
        self.assertIn("共 200 条", err)
        cand_lines = [l for l in err.splitlines() if l.strip().startswith("- ")]
        self.assertEqual(len(cand_lines), 12)
        self.assertIn("…另有 188 条，未列出；请直接传曲线 GUID（--thrust-curve <GUID>）", err)

    @mock.patch.object(lp, "_rows")
    def test_resolve_by_turbine_name_single_success(self, mock_rows):
        mock_rows.return_value = _mock_thrust_curves()
        curve_id, info, _ = lp.resolve_thrust_curve(FAKE_DB, "WT6250D220-Test")
        self.assertEqual(curve_id, FAKE_CURVE_ID)
        self.assertEqual(info["version"], "Cp0.429")

    @mock.patch.object(lp, "_rows")
    def test_resolve_by_combined_label_success(self, mock_rows):
        mock_rows.return_value = _mock_thrust_curves()
        curve_id, info, _ = lp.resolve_thrust_curve(FAKE_DB, "WT-MultiDensity (1.225)")
        self.assertEqual(curve_id, "77777777-0000-0000-0000-000000000002")

    @mock.patch.object(lp, "_rows")
    def test_resolve_by_turbine_name_ambiguous_failure(self, mock_rows):
        mock_rows.return_value = _mock_thrust_curves()
        with self.assertRaises(LookupError) as ctx:
            lp.resolve_thrust_curve(FAKE_DB, "WT-MultiDensity")
        err = str(ctx.exception)
        self.assertIn("匹配到多个机型曲线候选", err)
        self.assertIn("77777777-0000-0000-0000-000000000001", err)
        self.assertIn("77777777-0000-0000-0000-000000000002", err)

    @mock.patch.object(lp, "_rows")
    def test_resolve_by_turbine_name_ambiguous_truncated(self, mock_rows):
        rows = [
            [f"77777777-0000-0000-0000-{i:012d}", f"v{i}", "1.225",
             "MUPWindTurbineTypeAirDensityCurve", "col-1", "WT-Ambiguous"]
            for i in range(1, 21)
        ]
        mock_rows.return_value = rows
        with self.assertRaises(LookupError) as ctx:
            lp.resolve_thrust_curve(FAKE_DB, "WT-Ambiguous")
        err = str(ctx.exception)
        self.assertIn("匹配到多个机型曲线候选 (共 20 条)", err)
        cand_lines = [l for l in err.splitlines() if l.strip().startswith("- ")]
        self.assertEqual(len(cand_lines), 12)
        self.assertIn("…另有 8 条，未列出；请直接传曲线 GUID（--thrust-curve <GUID>）", err)

    @mock.patch.object(lp, "_rows")
    def test_resolve_not_found_lists_candidates(self, mock_rows):
        mock_rows.return_value = _mock_thrust_curves()
        with self.assertRaises(LookupError) as ctx:
            lp.resolve_thrust_curve(FAKE_DB, "UNKNOWN_TURBINE_CURVE")
        err = str(ctx.exception)
        self.assertIn("未找到推力曲线 'UNKNOWN_TURBINE_CURVE'", err)
        self.assertIn("可用候选推力曲线 (共 3 条)", err)
        self.assertIn(FAKE_CURVE_ID, err)
        self.assertIn("WT6250D220-Test", err)

    @mock.patch.object(lp, "inspect_analysis_turbine_coordinates", return_value=[])
    @mock.patch.object(lp, "inspect_parameters", return_value=0)
    @mock.patch.object(lp, "inspect_largepark_config", return_value=None)
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(
        FAKE_CURVE_ID,
        {"id": FAKE_CURVE_ID, "turbine_name": "WT", "discriminator": "MTDWindTurbineTypeCurve"},
        []
    ))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_build_plan_non_density_curve_notes_populated(self, mock_a, mock_tc, mock_cfg, mock_param, mock_turb):
        with tempfile.TemporaryDirectory() as tmp:
            gj_path = Path(tmp) / "poly.json"
            gj_path.write_text(json.dumps(_feature_collection()), encoding="utf-8")
            spec = lp.LargeParkSpec(
                db=FAKE_DB,
                analysis="1",
                thrust_curve=FAKE_CURVE_ID,
                polygon_geojson=gj_path,
                data_root=Path(tmp),
                vault_root=Path(tmp) / "local_test_12345678",
                allow_non_density_curve=True,
            )
            (Path(tmp) / "local_test_12345678").mkdir()
            with mock.patch.object(lp, "validate_turbine_coverage", return_value=mw.ImportResult(True, mw.ImportCode.OK, "")):
                res = lp.build_plan(spec)
        self.assertTrue(res.ok, res.message)
        self.assertTrue(len(res.data["notes"]) > 0)
        self.assertTrue(len(res.data["plan"]["notes"]) > 0)
        self.assertIn("MTDWindTurbineTypeCurve", res.data["notes"][0])
        self.assertIn("GetCurveValues", res.data["notes"][0])
        self.assertIn("ThrustCurveShouldBeDefined", res.data["notes"][0])
        self.assertIn("--allow-non-density-curve", res.data["notes"][0])

    @mock.patch.object(lp, "inspect_analysis_turbine_coordinates", return_value=[])
    @mock.patch.object(lp, "inspect_parameters", return_value=0)
    @mock.patch.object(lp, "inspect_largepark_config", return_value=None)
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(
        FAKE_CURVE_ID,
        {"id": FAKE_CURVE_ID, "turbine_name": "WT", "discriminator": "MTDWindTurbineTypeCurve"},
        []
    ))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_build_plan_explicit_non_density_curve_rejected_by_default(self, mock_a, mock_tc, mock_cfg, mock_param, mock_turb):
        """显式选了非密度曲线：默认拒绝（GUI 会报 ThrustCurveShouldBeDefined）。"""
        with tempfile.TemporaryDirectory() as tmp:
            gj_path = Path(tmp) / "poly.json"
            gj_path.write_text(json.dumps(_feature_collection()), encoding="utf-8")
            spec = lp.LargeParkSpec(
                db=FAKE_DB,
                analysis="1",
                thrust_curve=FAKE_CURVE_ID,
                polygon_geojson=gj_path,
                data_root=Path(tmp),
                vault_root=Path(tmp) / "local_test_12345678",
            )
            (Path(tmp) / "local_test_12345678").mkdir()
            with mock.patch.object(lp, "validate_turbine_coverage", return_value=mw.ImportResult(True, mw.ImportCode.OK, "")):
                res = lp.build_plan(spec)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("MUPWindTurbineTypeAirDensityCurve", res.message)
        self.assertIn("ThrustCurveShouldBeDefined", res.message)
        self.assertIn("--allow-non-density-curve", res.message)
        self.assertIsNone(res.data.get("plan"))

    def test_cli_exposes_allow_non_density_flag(self):
        args = lp._build_arg_parser().parse_args(
            ["--db", FAKE_DB, "--analysis", "1", "--allow-non-density-curve"])
        self.assertTrue(args.allow_non_density_curve)

    @mock.patch.object(lp, "_rows")
    @mock.patch.object(lp, "inspect_largepark_file", return_value={"id": "file-1", "path": "p", "remote_status": 0, "hash": "0x12", "size": 10, "discriminator": lp.DISC_LARGEPARK_FILE})
    @mock.patch.object(lp, "inspect_parameters", return_value=1)
    @mock.patch.object(lp, "inspect_largepark_config", return_value={
        "id": "lp-1", "name": "场区 1", "h_mean": 100.0, "d_mean": 100.0, "z0": 0.05,
        "h_start": 0.0, "ibl1": 0.05, "ibl2": 0.3, "thrust_curve_id": FAKE_CURVE_ID, "wra_id": FAKE_WRA_ID,
    })
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(None, None, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_build_plan_update_reusing_non_density_curve_notes_populated(self, mock_a, mock_tc, mock_cfg, mock_param, mock_f, mock_rows):
        mock_rows.return_value = [[
            FAKE_CURVE_ID, "Cp0.429", "1.225", "MTDWindTurbineTypeCurve", "col-1", "WT-NonDensity"
        ]]
        spec = lp.LargeParkSpec(db=FAKE_DB, analysis="1", thrust_curve=None)
        res = lp.build_plan(spec)
        self.assertTrue(res.ok, res.message)
        self.assertTrue(len(res.data["notes"]) > 0)
        self.assertIn("MTDWindTurbineTypeCurve", res.data["notes"][0])


class TestUpsertDecisionAndParameterMapping(unittest.TestCase):
    """测试场区配置按 (WRAAnalysis_Id, LargeParkParameters_Name) 的 upsert 判定与参数映射。"""

    @mock.patch.object(lp, "inspect_parameters", return_value=0)
    @mock.patch.object(lp, "inspect_largepark_config", return_value=None)
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(FAKE_CURVE_ID, {"turbine_name": "WT"}, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_upsert_insert_mode_missing_polygon_precondition_rejected(self, mock_a, mock_tc, mock_cfg, mock_param):
        """INSERT + 有 thrust、无 polygon ⇒ PRECONDITION 失败。"""
        spec = lp.LargeParkSpec(
            db=FAKE_DB,
            analysis="1",
            park_name="场区 2",
            thrust_curve=FAKE_CURVE_ID,
        )
        res = lp.build_plan(spec)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("Files/MTDWRAAnalysisLargeParkFile", res.message)
        self.assertIn("--polygon-geojson", res.message)

    @mock.patch.object(lp, "inspect_analysis_turbine_coordinates")
    @mock.patch.object(lp, "inspect_parameters", return_value=0)
    @mock.patch.object(lp, "inspect_largepark_config", return_value=None)
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(None, None, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_upsert_insert_mode_missing_thrust_precondition_rejected(self, mock_a, mock_tc, mock_cfg, mock_param, mock_coords):
        """INSERT + 有 polygon、无 thrust ⇒ PRECONDITION 失败。"""
        mock_coords.return_value = [
            lp.TurbinePoint("el-1", "WT1", ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0),
            lp.TurbinePoint("el-2", "WT2", ORIGIN_X + 2000.0, ORIGIN_Y + 2000.0),
        ]
        with tempfile.TemporaryDirectory() as td:
            geo_path = Path(td) / "poly.json"
            geo_path.write_bytes(json.dumps(_feature_collection()).encode("utf-8"))
            fake_vault = Path(td) / "local_tester_0"
            (fake_vault / "SYNTHESIS_FILES").mkdir(parents=True)
            spec = lp.LargeParkSpec(
                db=FAKE_DB,
                analysis="1",
                park_name="场区 2",
                polygon_geojson=geo_path,
                data_root=fake_vault.parent,
                vault_root=fake_vault,
            )
            res = lp.build_plan(spec)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
            self.assertIn("LargeParkThrustCurve_Id", res.message)
            self.assertIn("--thrust-curve", res.message)

    @mock.patch.object(lp, "inspect_parameters", return_value=0)
    @mock.patch.object(lp, "inspect_largepark_config", return_value=None)
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(None, None, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_upsert_insert_mode_missing_both_precondition_rejected(self, mock_a, mock_tc, mock_cfg, mock_param):
        """INSERT + 无 thrust、无 polygon ⇒ PRECONDITION 失败（两项都缺）。"""
        spec = lp.LargeParkSpec(
            db=FAKE_DB,
            analysis="1",
            park_name="场区 2",
        )
        res = lp.build_plan(spec)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("LargeParkThrustCurve_Id", res.message)
        self.assertIn("Files/MTDWRAAnalysisLargeParkFile", res.message)

    @mock.patch.object(lp, "inspect_analysis_turbine_coordinates")
    @mock.patch.object(lp, "inspect_parameters", return_value=0)
    @mock.patch.object(lp, "inspect_largepark_config", return_value=None)
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(FAKE_CURVE_ID, {"turbine_name": "WT"}, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_upsert_insert_mode(self, mock_a, mock_tc, mock_cfg, mock_param, mock_coords):
        mock_coords.return_value = [
            lp.TurbinePoint("el-1", "WT1", ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0),
            lp.TurbinePoint("el-2", "WT2", ORIGIN_X + 2000.0, ORIGIN_Y + 2000.0),
        ]
        with tempfile.TemporaryDirectory() as td:
            geo_path = Path(td) / "poly.json"
            geo_path.write_bytes(json.dumps(_feature_collection()).encode("utf-8"))
            fake_vault = Path(td) / "local_tester_0"
            (fake_vault / "SYNTHESIS_FILES").mkdir(parents=True)
            spec = lp.LargeParkSpec(
                db=FAKE_DB,
                analysis="1",
                park_name="场区 2",
                h_mean=120.0,
                d_mean=140.0,
                z0=0.03,
                h_start=5.0,
                ibl1=0.08,
                ibl2=0.25,
                thrust_curve=FAKE_CURVE_ID,
                polygon_geojson=geo_path,
                data_root=fake_vault.parent,
                vault_root=fake_vault,
            )
            res = lp.build_plan(spec)
            self.assertTrue(res.ok, res.message)
            plan: lp.LargeParkPlan = res.data["plan_obj"]

            # 1. 判定为 INSERT 动作
            self.assertEqual(plan.action, "INSERT")
            self.assertTrue(plan.lp_id)

            # 2. SQL 必须包含 Wake_LargeParkComputation = 1 激活
            self.assertIn("Wake_LargeParkComputation = 1", plan.sql)
            self.assertIn(f"WHERE WRAAnalysis_Id = N'{FAKE_WRA_ID}'", plan.sql)

            # 3. SQL 必须包含 INSERT 语句且参数逐列映射
            self.assertIn("INSERT INTO dbo.WRAAnalysisLargeParkConfiguration", plan.sql)
            self.assertIn("120", plan.sql)
            self.assertIn("140", plan.sql)
            self.assertIn("0.03", plan.sql)
            self.assertIn("5", plan.sql)
            self.assertIn("0.08", plan.sql)
            self.assertIn("0.25", plan.sql)
            self.assertIn(f"N'{FAKE_CURVE_ID}'", plan.sql)
            self.assertIn(f"N'{FAKE_WRA_ID}'", plan.sql)

            # 4. 中文场区名称走 UTF-16LE hex CONVERT（纯 ASCII SQL 不受 GBK 代码页污染）
            chinese_hex = "CONVERT(nvarchar(max), 0x%s)" % "场区 2".encode("utf-16-le").hex().upper()
            self.assertIn(chinese_hex, plan.sql)

            # 5. 回滚 SQL 为 DELETE 逆序删除
            self.assertIn(f"DELETE FROM dbo.WRAAnalysisLargeParkConfiguration WHERE Id = N'{plan.lp_id}'", plan.rollback_sql)
            self.assertIn(f"UPDATE dbo.WRAAnalysisParameters SET Wake_LargeParkComputation = 0 WHERE WRAAnalysis_Id = N'{FAKE_WRA_ID}'", plan.rollback_sql)

    @mock.patch.object(lp, "inspect_largepark_file")
    @mock.patch.object(lp, "inspect_parameters", return_value=1)
    @mock.patch.object(lp, "inspect_largepark_config")
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(None, None, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_upsert_update_mode(self, mock_a, mock_tc, mock_cfg, mock_param, mock_file):
        existing_lp_id = "existing-lp-guid-12345"
        mock_cfg.return_value = {
            "id": existing_lp_id,
            "name": "场区 1",
            "h_mean": 100.0,
            "d_mean": 100.0,
            "z0": 0.05,
            "h_start": 0.0,
            "ibl1": 0.05,
            "ibl2": 0.3,
            "thrust_curve_id": FAKE_CURVE_ID,
            "wra_id": FAKE_WRA_ID,
        }
        mock_file.return_value = {
            "id": "existing-file-guid",
            "path": "DATAFILES\\LARGEPARK\\old.json",
            "remote_status": 0,
            "hash": "F6BBB4A343AB0AD274322EDCDB1BC21A",
            "size": 100,
            "discriminator": lp.DISC_LARGEPARK_FILE,
            "large_park_file_id": existing_lp_id,
        }

        spec = lp.LargeParkSpec(
            db=FAKE_DB,
            analysis="综合1",
            park_name="场区 1",
            h_mean=110.0,
            d_mean=130.0,
            z0=0.04,
            h_start=2.0,
            ibl1=0.06,
            ibl2=0.28,
            # 本次不传 thrust_curve 和 polygon_geojson，复用既有状态
        )
        res = lp.build_plan(spec)
        self.assertTrue(res.ok, res.message)
        plan: lp.LargeParkPlan = res.data["plan_obj"]

        # 1. 判定为 UPDATE 动作，且重用既有 lp_id 与推力曲线
        self.assertEqual(plan.action, "UPDATE")
        self.assertEqual(plan.lp_id, existing_lp_id)
        self.assertEqual(plan.thrust_curve_id, FAKE_CURVE_ID)
        self.assertIsNone(plan.file_plan)

        # 2. SQL 包含 UPDATE 语句，保留复用的推力曲线
        self.assertIn("UPDATE dbo.WRAAnalysisLargeParkConfiguration SET", plan.sql)
        self.assertIn("LargeParkParameters_HMean = 110", plan.sql)
        self.assertIn("LargeParkParameters_DMean = 130", plan.sql)
        self.assertIn(f"LargeParkThrustCurve_Id = N'{FAKE_CURVE_ID}'", plan.sql)
        self.assertIn(f"WHERE Id = N'{existing_lp_id}'", plan.sql)

        # 3. 回滚 SQL 为恢复旧值的 UPDATE
        self.assertIn("UPDATE dbo.WRAAnalysisLargeParkConfiguration SET", plan.rollback_sql)
        self.assertIn("LargeParkParameters_HMean = 100", plan.rollback_sql)
        self.assertIn("LargeParkParameters_DMean = 100", plan.rollback_sql)
        self.assertIn(f"LargeParkThrustCurve_Id = N'{FAKE_CURVE_ID}'", plan.rollback_sql)
        self.assertIn(f"WHERE Id = N'{existing_lp_id}'", plan.rollback_sql)

    @mock.patch.object(lp, "inspect_largepark_file", return_value=None)
    @mock.patch.object(lp, "inspect_parameters", return_value=1)
    @mock.patch.object(lp, "inspect_largepark_config")
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(FAKE_CURVE_ID, {"turbine_name": "WT"}, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_upsert_update_mode_missing_file_rejected(self, mock_a, mock_tc, mock_cfg, mock_param, mock_file):
        """UPDATE + 既有缺 file 且本次不传 ⇒ 失败。"""
        existing_lp_id = "existing-lp-guid-12345"
        mock_cfg.return_value = {
            "id": existing_lp_id,
            "name": "场区 1",
            "h_mean": 100.0,
            "d_mean": 100.0,
            "z0": 0.05,
            "h_start": 0.0,
            "ibl1": 0.05,
            "ibl2": 0.3,
            "thrust_curve_id": FAKE_CURVE_ID,
            "wra_id": FAKE_WRA_ID,
        }
        spec = lp.LargeParkSpec(
            db=FAKE_DB,
            analysis="综合1",
            park_name="场区 1",
            thrust_curve=FAKE_CURVE_ID,
            # 不传 polygon_geojson
        )
        res = lp.build_plan(spec)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("Files/MTDWRAAnalysisLargeParkFile", res.message)
        self.assertIn("--polygon-geojson", res.message)


class TestFilePathAndFilesTableGeneration(unittest.TestCase):
    """测试多边形 GeoJSON 传入时的文件路径推导与 Files 表写入计划。"""

    @mock.patch.object(lp, "inspect_analysis_turbine_coordinates")
    @mock.patch.object(lp, "inspect_largepark_file", return_value=None)
    @mock.patch.object(lp, "inspect_parameters", return_value=0)
    @mock.patch.object(lp, "inspect_largepark_config", return_value=None)
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(FAKE_CURVE_ID, {"turbine_name": "WT"}, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_file_plan_generation_with_geojson(self, mock_a, mock_tc, mock_cfg, mock_param,
                                               mock_file, mock_coords):
        mock_coords.return_value = [
            lp.TurbinePoint("el-1", "WT1", ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0),
            lp.TurbinePoint("el-2", "WT2", ORIGIN_X + 2000.0, ORIGIN_Y + 2000.0),
        ]
        with tempfile.TemporaryDirectory() as td:
            geo_path = Path(td) / "poly.json"
            geo_content = _feature_collection(properties={"Name": "场区 1", "DMean": 100.0, "HMean": 100.0})
            geo_bytes = json.dumps(geo_content).encode("utf-8")
            geo_path.write_bytes(geo_bytes)
            expected_sha256 = hashlib.sha256(geo_bytes).hexdigest()
            expected_md5 = hashlib.md5(geo_bytes).hexdigest()

            fake_data_root = Path(td) / "FakeProgramData" / "Meteodyn" / "MUP"
            fake_vault = fake_data_root / "local_tester_33333333-3333-3333-3333-333333333333"
            (fake_vault / "SYNTHESIS_FILES").mkdir(parents=True)

            spec = lp.LargeParkSpec(
                db=FAKE_DB,
                analysis="综合1",
                polygon_geojson=geo_path,
                data_root=fake_data_root,
                vault_root=fake_vault,
            )
            res = lp.build_plan(spec)
            self.assertTrue(res.ok, res.message)
            plan: lp.LargeParkPlan = res.data["plan_obj"]

            # 校验文件计划对象
            self.assertIsNotNone(plan.file_plan)
            fp = plan.file_plan
            self.assertEqual(fp.source_path, geo_path)
            self.assertEqual(fp.size_bytes, len(geo_bytes))
            self.assertEqual(fp.sha256, expected_sha256)
            self.assertEqual(fp.md5_hex, expected_md5)
            self.assertEqual(fp.rel_path, f"DATAFILES\\LARGEPARK\\{fp.file_id}_largePark.json")
            self.assertEqual(fp.target_path, fake_vault / "DATAFILES" / "LARGEPARK" / f"{fp.file_id}_largePark.json")

            # 校验 Files 表 SQL 语句
            self.assertIn("INSERT INTO dbo.Files", plan.sql)
            self.assertIn(f"N'{fp.file_id}'", plan.sql)
            self.assertIn(f"N'{fp.rel_path}'", plan.sql)
            self.assertIn(f"0x{expected_md5.upper()}", plan.sql)
            self.assertIn(f"{len(geo_bytes)}", plan.sql)
            self.assertIn(f"N'{lp.DISC_LARGEPARK_FILE}'", plan.sql)
            self.assertIn(f"N'{plan.lp_id}'", plan.sql)

            # 校验回滚 SQL 必须包含 Files 删除且排在父表删除之前（外键逆序）
            del_file_pos = plan.rollback_sql.find(f"DELETE FROM dbo.Files WHERE Id = N'{fp.file_id}'")
            del_lp_pos = plan.rollback_sql.find(f"DELETE FROM dbo.WRAAnalysisLargeParkConfiguration WHERE Id = N'{plan.lp_id}'")
            self.assertNotEqual(del_file_pos, -1)
            self.assertNotEqual(del_lp_pos, -1)
            self.assertLess(del_file_pos, del_lp_pos, "回滚顺序错误：Files 必须在 WRAAnalysisLargeParkConfiguration 之前删除")
            mock_coords.assert_called_once_with(FAKE_DB, FAKE_WRA_ID)

    @mock.patch.object(lp, "inspect_analysis_turbine_coordinates")
    @mock.patch.object(lp, "inspect_largepark_file")
    @mock.patch.object(lp, "inspect_parameters", return_value=1)
    @mock.patch.object(lp, "inspect_largepark_config")
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(None, None, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_update_with_existing_file_restores_binary_hash(self, mock_a, mock_tc, mock_cfg,
                                                            mock_param, mock_file, mock_coords):
        """回归：综合已有场区文件行 + 这次带多边形 → UPDATE 分支。

        这条分支的 rollback 要写回原 Hash（varbinary）。旧实现里它调了一个不存在的
        `_sql_literal`，只有在「已有 Files 行」时才会 NameError —— 首次 INSERT 永远
        碰不到，因此此前所有测试都绿。现在必须：不抛异常、Hash 用 0x 字面量原样写回。
        """
        existing_lp_id = "existing-lp-guid-12345"
        # inspect_largepark_file 用 CONVERT(varchar, Hash, 2) 取裸 hex（无 0x 前缀）
        old_hash_hex = "F6BBB4A343AB0AD274322EDCDB1BC21A"
        old_hash = "0x" + old_hash_hex
        mock_cfg.return_value = {
            "id": existing_lp_id, "name": "场区 1", "h_mean": 100.0, "d_mean": 100.0,
            "z0": 0.05, "h_start": 0.0, "ibl1": 0.05, "ibl2": 0.3,
            "thrust_curve_id": FAKE_CURVE_ID, "wra_id": FAKE_WRA_ID,
        }
        mock_file.return_value = {
            "id": "existing-file-guid", "path": "DATAFILES\\LARGEPARK\\old_largePark.json",
            "remote_status": 0, "hash": old_hash_hex, "size": 496,
            "discriminator": lp.DISC_LARGEPARK_FILE, "large_park_file_id": existing_lp_id,
        }
        mock_coords.return_value = [
            lp.TurbinePoint("el-1", "WT1", ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0),
            lp.TurbinePoint("el-2", "WT2", ORIGIN_X + 2000.0, ORIGIN_Y + 2000.0),
        ]
        with tempfile.TemporaryDirectory() as td:
            geo_path = Path(td) / "poly.json"
            geo_path.write_bytes(json.dumps(_feature_collection()).encode("utf-8"))
            fake_vault = Path(td) / "FakeProgramData" / "Meteodyn" / "MUP" / "local_tester_0"
            fake_vault.mkdir(parents=True)
            spec = lp.LargeParkSpec(
                db=FAKE_DB, analysis="综合1", polygon_geojson=geo_path,
                data_root=fake_vault.parent, vault_root=fake_vault,
            )
            res = lp.build_plan(spec)
            self.assertTrue(res.ok, res.message)
            plan: lp.LargeParkPlan = res.data["plan_obj"]

            self.assertEqual(plan.action, "UPDATE")
            self.assertEqual(plan.file_plan.file_id, "existing-file-guid")
            self.assertIn("UPDATE dbo.Files SET", plan.sql)
            # 回滚写回原 binary Hash（0x… 原样，不能退化成 N'0x…'）
            self.assertIn(f"Hash = {old_hash}", plan.rollback_sql)
            self.assertNotIn(f"Hash = N'{old_hash}'", plan.rollback_sql)

    @mock.patch.object(lp, "_rows")
    def test_inspect_largepark_file_reads_hash_as_plain_hex(self, mock_rows):
        """回归：Hash 是 varbinary，直接选会走「0x + 原始字节」的有损文本通道
        （实测回读成 0xF6）；必须用 CONVERT(varchar(64), Hash, 2) 取裸 hex。"""
        mock_rows.return_value = [["f-1", "p.json", "0", "F6BBB4A343AB0AD274322EDCDB1BC21A",
                                   "496", lp.DISC_LARGEPARK_FILE, "lp-1"]]
        info = lp.inspect_largepark_file(FAKE_DB, "lp-1")
        sql = " ".join(mock_rows.call_args.args[1].upper().split())
        self.assertIn("CONVERT(VARCHAR(64), HASH, 2)", sql)
        self.assertEqual(info["hash"], "F6BBB4A343AB0AD274322EDCDB1BC21A")

    def test_sql_binary_normalizes_prefix_and_nulls(self):
        self.assertEqual(lp._sql_binary("F6BB"), "0xF6BB")
        self.assertEqual(lp._sql_binary("0xF6BB"), "0xF6BB")
        self.assertEqual(lp._sql_binary(None), "NULL")
        self.assertEqual(lp._sql_binary(""), "NULL")
        self.assertEqual(lp._sql_binary("NULL"), "NULL")

    @mock.patch.object(lp, "inspect_analysis_turbine_coordinates", return_value=[])
    @mock.patch.object(lp, "inspect_largepark_config")
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_build_plan_rejects_insufficient_coverage_before_sql(self, mock_a, mock_cfg, mock_coords):
        with tempfile.TemporaryDirectory() as td:
            geo_path = Path(td) / "poly.json"
            geo_path.write_text(json.dumps(_feature_collection()), encoding="utf-8")
            spec = lp.LargeParkSpec(db=FAKE_DB, analysis="1", polygon_geojson=geo_path,
                                    data_root=Path(td) / "MUP")
            res = lp.build_plan(spec)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
            self.assertIn("场区内风机数 = 0", res.message)
            self.assertNotIn("sql", res.data)
            mock_coords.assert_called_once_with(FAKE_DB, FAKE_WRA_ID)
            mock_cfg.assert_not_called()

    @mock.patch.object(lp, "inspect_analysis_turbine_coordinates",
                       side_effect=RuntimeError("mock read failure"))
    @mock.patch.object(lp, "inspect_largepark_config")
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_build_plan_fails_closed_when_coordinates_unreadable(self, mock_a, mock_cfg, mock_coords):
        with tempfile.TemporaryDirectory() as td:
            geo_path = Path(td) / "poly.json"
            geo_path.write_text(json.dumps(_feature_collection()), encoding="utf-8")
            spec = lp.LargeParkSpec(db=FAKE_DB, analysis="1", polygon_geojson=geo_path,
                                    data_root=Path(td) / "MUP")
            res = lp.build_plan(spec)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
            self.assertIn("fail-closed", res.message)
            mock_cfg.assert_not_called()


class TestAtomicWrite(unittest.TestCase):
    """测试原子文件写入及 SHA-256 计算（使用 tmp 目录，不触碰生产 ProgramData）。"""

    def test_atomic_write_new_and_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "DATAFILES" / "LARGEPARK" / "target_largePark.json"
            data1 = b'{"type": "FeatureCollection", "v": 1}'
            sha1 = lp.atomic_write(target, data1)

            # 1. 验证目标文件已落盘且内容与摘要匹配
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_bytes(), data1)
            self.assertEqual(sha1, hashlib.sha256(data1).hexdigest())

            # 2. 覆盖写入
            data2 = b'{"type": "FeatureCollection", "v": 2, "extra": "xyz"}'
            sha2 = lp.atomic_write(target, data2)
            self.assertEqual(target.read_bytes(), data2)
            self.assertEqual(sha2, hashlib.sha256(data2).hexdigest())

            # 3. 验证目录下没有任何临时残留文件
            parent_files = list(target.parent.iterdir())
            self.assertEqual(len(parent_files), 1)
            self.assertEqual(parent_files[0], target)

    def test_atomic_write_failure_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "test.json"
            data = b"some test bytes"
            # 模拟在 rename 阶段抛异常
            with mock.patch("os.replace", side_effect=OSError("Disk full simulation")):
                with self.assertRaises(OSError):
                    lp.atomic_write(target, data)
            # 临时文件应该已被清理
            self.assertEqual(len(list(Path(td).iterdir())), 0)


class TestSafetyGuards(unittest.TestCase):
    """测试生产库拒绝写门禁与白名单守卫。"""

    def test_prod_db_guard(self):
        plan = lp.LargeParkPlan(
            spec=lp.LargeParkSpec(db="MUPLocalDb", analysis="1"),
            wra_id="a1",
            wra_name="综合1",
            synthesis_number=1,
            case_id="c1",
            action="UPDATE",
            lp_id="lp1",
            thrust_curve_id=None,
            thrust_curve_info=None,
            file_plan=None,
            sql="-- test",
            rollback_sql="-- test",
        )
        res = lp.apply_plan("MUPLocalDb", plan, dry_run=False)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("拒绝写生产库", res.message)

    def test_unauthorized_db_guard(self):
        plan = lp.LargeParkPlan(
            spec=lp.LargeParkSpec(db="UnknownDb", analysis="1"),
            wra_id="a1",
            wra_name="综合1",
            synthesis_number=1,
            case_id="c1",
            action="UPDATE",
            lp_id="lp1",
            thrust_curve_id=None,
            thrust_curve_info=None,
            file_plan=None,
            sql="-- test",
            rollback_sql="-- test",
        )
        res = lp.apply_plan("UnknownDb", plan, dry_run=False)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("不在允许写库白名单", res.message)


class TestFileRootResolution(unittest.TestCase):
    """回归：Files.Path 相对路径只在 MUP 用户工作区（local_*）下解析。

    实测（MUP 1.10.1）：把 `DATAFILES\\LARGEPARK\\<id>_largePark.json` 写到数据根
    base（local_* 的父目录）后，编辑器抛 FileNotFoundException，整段尾流效应填充
    被中断——场区列表为空、「考虑尾流效应的最大距离」也为空。
    """

    def test_resolve_file_root_single_local_workspace(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "MUP"
            local = base / "local_tester_00000000-0000-0000-0000-000000000000"
            (local / "SYNTHESIS_FILES").mkdir(parents=True)
            self.assertEqual(lp.resolve_file_root(base), local)

    def test_resolve_file_root_accepts_vault_dir_directly(self):
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "local_tester_11111111-1111-1111-1111-111111111111"
            (vault / "SYNTHESIS_FILES").mkdir(parents=True)
            self.assertEqual(lp.resolve_file_root(vault), vault)

    def test_explicit_vault_root_wins_over_ambiguous_base(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "MUP"
            (base / "local_a_00000000-0000-0000-0000-000000000000").mkdir(parents=True)
            (base / "local_b_11111111-1111-1111-1111-111111111111").mkdir(parents=True)
            chosen = base / "local_b_11111111-1111-1111-1111-111111111111"
            self.assertEqual(lp.resolve_file_root(base, chosen), chosen)

    def test_explicit_vault_root_must_be_a_workspace(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "local_gone"
            with self.assertRaises(ValueError) as ctx:
                lp.resolve_file_root(Path(td), missing)
            self.assertIn("不像 MUP 用户工作区", str(ctx.exception))

    def test_explicit_vault_root_rejects_plain_directory(self):
        # 安装目录 / UNC 共享 / 随手传的目录：没有 local_* 名也没有 MUP 顶层目录。
        with tempfile.TemporaryDirectory() as td:
            plain = Path(td) / "Program Files" / "Meteodyn"
            plain.mkdir(parents=True)
            with self.assertRaises(ValueError) as ctx:
                lp.resolve_file_root(Path(td), plain)
            self.assertIn("不像 MUP 用户工作区", str(ctx.exception))

    def test_explicit_vault_root_rejects_marker_bearing_base(self):
        """base 根自身含 DATAFILES/BIN/SYNTHESIS_FILES 也不能当 --vault-root。

        实测数据根 `H:\\ProgramData\\Meteodyn\\MUP` 就有 `DATAFILES`；marker 判据会
        放行 base，写者又把文件写回 MUP 读不到的落点（本缺陷的原始形态）。
        """
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "MUP"
            for marker in ("DATAFILES", "SYNTHESIS_FILES", "BIN"):
                (base / marker).mkdir(parents=True)
            with self.assertRaises(ValueError) as ctx:
                lp.resolve_file_root(base, base)
            self.assertIn("不像 MUP 用户工作区", str(ctx.exception))

    def test_explicit_vault_root_accepts_relative_dot_inside_workspace(self):
        # 在 local_* 目录里传 `.`：resolve() 后仍能拿到真实目录名，不能误拒。
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "local_tester_44444444-4444-4444-4444-444444444444"
            vault.mkdir()
            # 公开名是判据 owner；编排器（--mup-vault-root）复用同一个函数。
            self.assertTrue(lp.looks_like_workspace(vault / "."))
            self.assertIs(lp._looks_like_workspace, lp.looks_like_workspace)
            self.assertEqual(lp.resolve_file_root(Path(td), vault / "."), vault)

    def test_looks_like_workspace_accepts_bare_dot_inside_workspace(self):
        """cwd 在 local_* 里时传裸 `.`：resolve() 后必须拿到真实目录名。

        这条专门锁 `resolve()` 本身——`vault / "."` 的 `.name` 在这之前就已经是
        `local_*`，删掉 resolve 也不会红，锁不住最直接的缺陷形态。
        """
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "local_tester_55555555-5555-5555-5555-555555555555"
            vault.mkdir()
            previous = Path.cwd()
            try:
                os.chdir(vault)
                self.assertTrue(lp.looks_like_workspace(Path(".")))
                self.assertEqual(lp.resolve_file_root(Path(".")), vault)
            finally:
                # 必须在 TemporaryDirectory 退出前离开：Windows 不允许删除 cwd。
                os.chdir(previous)

    def test_resolve_file_root_never_falls_back_to_base(self):
        # 0 个候选：只能落到已知读不到的 base 根 → 必须失败，不能静默返回 base。
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "MUP"
            base.mkdir()
            with self.assertRaises(ValueError) as ctx:
                lp.resolve_file_root(base)
            self.assertIn("--vault-root", str(ctx.exception))

    def test_base_with_synthesis_files_is_still_not_a_vault(self):
        """base 恰好带 SYNTHESIS_FILES 也不能当成工作区（日志证明 MUP 只在 local_* 下解析）。"""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "MUP"
            (base / "SYNTHESIS_FILES").mkdir(parents=True)
            with self.assertRaises(ValueError) as ctx:
                lp.resolve_file_root(base)
            self.assertIn("--vault-root", str(ctx.exception))

    def test_local_star_file_is_not_a_workspace_candidate(self):
        """`local_notes.txt` 这种普通文件不是工作区；owner 过滤后应视为 0 个候选。"""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "MUP"
            base.mkdir()
            (base / "local_notes.txt").write_text("not a workspace", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                lp.resolve_file_root(base)
            self.assertIn("没有 local_<用户>", str(ctx.exception))

    def test_resolve_file_root_refuses_to_guess_between_workspaces(self):
        # 多个候选：按 mtime 挑最新会写进别人的工作区 → 必须列出候选并要求显式指定。
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "MUP"
            first = base / "local_a_00000000-0000-0000-0000-000000000000"
            second = base / "local_b_11111111-1111-1111-1111-111111111111"
            (first / "SYNTHESIS_FILES").mkdir(parents=True)
            (second / "SYNTHESIS_FILES").mkdir(parents=True)
            with self.assertRaises(ValueError) as ctx:
                lp.resolve_file_root(base)
            message = str(ctx.exception)
            self.assertIn("2 个用户工作区", message)
            self.assertIn(str(first), message)
            self.assertIn(str(second), message)

    def test_explicit_vault_root_accepts_string(self):
        # --vault-root 以字符串传入（JSON 负载/编排器拼 argv）时也要能解析。
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "local_x"
            vault.mkdir()
            self.assertEqual(lp.resolve_file_root(Path(td), str(vault)), vault)

    @mock.patch.object(lp, "inspect_analysis_turbine_coordinates")
    @mock.patch.object(lp, "inspect_largepark_file", return_value=None)
    @mock.patch.object(lp, "inspect_parameters", return_value=0)
    @mock.patch.object(lp, "inspect_largepark_config", return_value=None)
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(FAKE_CURVE_ID, {"turbine_name": "WT"}, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_plan_targets_user_workspace_under_data_root(self, mock_a, mock_tc, mock_cfg,
                                                          mock_param, mock_file, mock_coords):
        mock_coords.return_value = [
            lp.TurbinePoint("el-1", "WT1", ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0),
            lp.TurbinePoint("el-2", "WT2", ORIGIN_X + 2000.0, ORIGIN_Y + 2000.0),
        ]
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "MUP"
            local = base / "local_tester_22222222-2222-2222-2222-222222222222"
            (local / "SYNTHESIS_FILES").mkdir(parents=True)
            geo_path = Path(td) / "poly.json"
            geo_path.write_bytes(json.dumps(_feature_collection()).encode("utf-8"))
            spec = lp.LargeParkSpec(db=FAKE_DB, analysis="综合1",
                                    polygon_geojson=geo_path, data_root=base)
            res = lp.build_plan(spec)
            self.assertTrue(res.ok, res.message)
            plan: lp.LargeParkPlan = res.data["plan_obj"]
            self.assertEqual(
                plan.file_plan.target_path,
                local / "DATAFILES" / "LARGEPARK" / f"{plan.file_plan.file_id}_largePark.json",
            )
            # Files.Path 仍是相对路径（不能把本地绝对路径写进库）
            self.assertEqual(plan.file_plan.rel_path, f"DATAFILES\\LARGEPARK\\{plan.file_plan.file_id}_largePark.json")

    @mock.patch.object(lp, "_rows")
    @mock.patch.object(lp, "inspect_parameters", return_value=1)
    def test_verify_rejects_geometry_missing_from_workspace(self, mock_param, mock_rows):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "MUP"
            local = base / "local_tester_33333333-3333-3333-3333-333333333333"
            (local / "SYNTHESIS_FILES").mkdir(parents=True)
            geo_path = Path(td) / "poly.json"
            geo_bytes = json.dumps(_feature_collection()).encode("utf-8")
            geo_path.write_bytes(geo_bytes)
            spec = lp.LargeParkSpec(db=FAKE_DB, analysis="综合1",
                                    polygon_geojson=geo_path, data_root=base)
            mock_rows.side_effect = [
                [[100.0, 100.0, 0.05, 0.0, 0.05, 0.3, FAKE_CURVE_ID]],   # 场区参数回读
                [["f-1", lp.DISC_LARGEPARK_FILE, "lp-1", len(geo_bytes)]],  # Files 回读
            ]
            with mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID}), \
                 mock.patch.object(lp, "inspect_largepark_config", return_value=None), \
                 mock.patch.object(lp, "resolve_thrust_curve", return_value=(FAKE_CURVE_ID, {"turbine_name": "WT"}, [])), \
                 mock.patch.object(lp, "inspect_analysis_turbine_coordinates",
                                   return_value=[lp.TurbinePoint("e1", "WT1", ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0),
                                                 lp.TurbinePoint("e2", "WT2", ORIGIN_X + 2000.0, ORIGIN_Y + 2000.0)]):
                res = lp.build_plan(spec)
            self.assertTrue(res.ok, res.message)
            plan: lp.LargeParkPlan = res.data["plan_obj"]
            # 文件尚未写入 → 校验必须失败（旧实现只看数据库，会静默通过）
            verified = lp._verify(FAKE_DB, plan)
            self.assertFalse(verified.ok)
            self.assertEqual(verified.code, mw.ImportCode.VERIFY)
            self.assertIn("不在 MUP 用户工作区", verified.message)
            # 写到正确位置后校验通过
            target = Path(plan.file_plan.target_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(geo_bytes)
            mock_rows.side_effect = [
                [[100.0, 100.0, 0.05, 0.0, 0.05, 0.3, FAKE_CURVE_ID]],
                [["f-1", lp.DISC_LARGEPARK_FILE, plan.lp_id, len(geo_bytes)]],
            ]
            self.assertTrue(lp._verify(FAKE_DB, plan).ok)

    @mock.patch.object(lp, "inspect_analysis_turbine_coordinates")
    @mock.patch.object(lp, "inspect_largepark_file", return_value=None)
    @mock.patch.object(lp, "inspect_parameters", return_value=0)
    @mock.patch.object(lp, "inspect_largepark_config", return_value=None)
    @mock.patch.object(lp, "resolve_thrust_curve", return_value=(FAKE_CURVE_ID, {"turbine_name": "WT"}, []))
    @mock.patch.object(lp, "resolve_analysis", return_value={"id": FAKE_WRA_ID, "name": "综合1", "number": 1, "case_id": FAKE_CASE_ID})
    def test_build_plan_fails_closed_when_vault_unresolvable(self, mock_a, mock_tc, mock_cfg,
                                                             mock_param, mock_file, mock_coords):
        """落点解析不出来时必须返回 INPUT，不能静默把文件写回 base（已知读不到）。"""
        mock_coords.return_value = [
            lp.TurbinePoint("el-1", "WT1", ORIGIN_X + 1000.0, ORIGIN_Y + 1000.0),
            lp.TurbinePoint("el-2", "WT2", ORIGIN_X + 2000.0, ORIGIN_Y + 2000.0),
        ]
        with tempfile.TemporaryDirectory() as td:
            empty_base = Path(td) / "MUP"
            empty_base.mkdir()
            geo_path = Path(td) / "poly.json"
            geo_path.write_bytes(json.dumps(_feature_collection()).encode("utf-8"))
            spec = lp.LargeParkSpec(db=FAKE_DB, analysis="综合1",
                                    polygon_geojson=geo_path, data_root=empty_base)
            res = lp.build_plan(spec)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, mw.ImportCode.INPUT)
            self.assertIn("--vault-root", res.message)
            self.assertNotIn("sql", res.data)


class TestApplyRollback(unittest.TestCase):
    """写盘失败/写后校验失败时，磁盘必须回到写盘前状态。

    UPDATE 分支复用同一 `Files.Id` 覆盖同名文件；SQL 回滚后库仍指向该路径与旧 Hash，
    此时若把文件删掉，MUP 打开综合就会抛 FileNotFoundException。
    """

    def _plan(self, td: Path, *, prior: Optional[bytes]) -> tuple[lp.LargeParkPlan, Path]:
        target = Path(td) / "vault" / "DATAFILES" / "LARGEPARK" / "f-1_largePark.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        if prior is not None:
            target.write_bytes(prior)
        source = Path(td) / "poly.json"
        source.write_bytes(b"NEW")
        file_plan = lp.LargeParkFilePlan(
            file_id="f-1",
            source_path=source,
            rel_path=r"DATAFILES\LARGEPARK\f-1_largePark.json",
            target_path=target,
            size_bytes=3,
            sha256=hashlib.sha256(b"NEW").hexdigest(),
            md5_hex=hashlib.md5(b"NEW").hexdigest(),
        )
        plan = lp.LargeParkPlan(
            spec=lp.LargeParkSpec(db=FAKE_DB, analysis="1"),
            wra_id="a1",
            wra_name="综合1",
            synthesis_number=1,
            case_id="c1",
            action="UPDATE",
            lp_id="lp1",
            thrust_curve_id=None,
            thrust_curve_info=None,
            file_plan=file_plan,
            sql="-- test",
            rollback_sql="-- test",
        )
        return plan, target

    def test_db_write_failure_restores_prior_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=b"OLD")
            with mock.patch.object(mw, "_run_sql", return_value=(False, "", "boom")):
                res = lp.apply_plan(FAKE_DB, plan)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, mw.ImportCode.DB_WRITE)
            self.assertEqual(target.read_bytes(), b"OLD")

    def test_verify_failure_restores_prior_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=b"OLD")
            with mock.patch.object(mw, "_run_sql", return_value=(True, "", "")) as run_sql, \
                 mock.patch.object(lp, "_verify",
                                   return_value=mw.ImportResult(False, mw.ImportCode.VERIFY, "mismatch")):
                res = lp.apply_plan(FAKE_DB, plan)
            self.assertFalse(res.ok)
            self.assertIn("已自动执行 SQL 回滚", res.message)
            self.assertEqual(target.read_bytes(), b"OLD")
            # 回滚必须真的把 rollback_sql 交给数据库，而不是只报一句“已回滚”。
            self.assertEqual(
                run_sql.call_args_list,
                [mock.call(FAKE_DB, plan.sql, timeout=120),
                 mock.call(FAKE_DB, plan.rollback_sql)],
            )

    def test_verify_exception_rolls_back_sql_and_file(self):
        """`_verify` 抛异常时 SQL 已提交：必须回滚 SQL 并还原文件（此前会被异常绕过）。"""
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=b"OLD")
            with mock.patch.object(mw, "_run_sql", return_value=(True, "", "")) as run_sql, \
                 mock.patch.object(lp, "_verify", side_effect=PermissionError("denied")):
                res = lp.apply_plan(FAKE_DB, plan)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, mw.ImportCode.VERIFY)
            self.assertIn("写后校验抛出异常", res.message)
            self.assertIn("已自动执行 SQL 回滚", res.message)
            self.assertEqual(target.read_bytes(), b"OLD")
            self.assertEqual(
                run_sql.call_args_list,
                [mock.call(FAKE_DB, plan.sql, timeout=120),
                 mock.call(FAKE_DB, plan.rollback_sql)],
            )

    def test_db_call_exception_rolls_back_sql_and_file(self):
        """`_run_sql` 自己抛异常时事务可能已提交：同样要回滚 SQL + 还原文件。"""
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=b"OLD")
            with mock.patch.object(mw, "_run_sql",
                                   side_effect=[RuntimeError("sqlcmd not found"),
                                                (True, "", "")]) as run_sql, \
                 mock.patch.object(lp, "_verify") as verify:
                res = lp.apply_plan(FAKE_DB, plan)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, mw.ImportCode.DB_WRITE)
            self.assertIn("写库调用异常", res.message)
            self.assertIn("已自动执行 SQL 回滚", res.message)
            self.assertEqual(target.read_bytes(), b"OLD")
            verify.assert_not_called()
            self.assertEqual(run_sql.call_args_list[1],
                             mock.call(FAKE_DB, plan.rollback_sql))

    def test_verify_failure_removes_newly_created_file(self):
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=None)
            with mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                 mock.patch.object(lp, "_verify",
                                   return_value=mw.ImportResult(False, mw.ImportCode.VERIFY, "mismatch")):
                res = lp.apply_plan(FAKE_DB, plan)
            self.assertFalse(res.ok)
            self.assertFalse(target.exists())

    def test_rollback_file_unlink_non_oserror_reported(self):
        """删除新建文件时非 OSError（如 ValueError）也必须变成消息，不能逃逸。"""
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "new.json"
            target.write_bytes(b"NEW")
            with mock.patch.object(Path, "unlink", side_effect=ValueError("bad path")):
                err = lp._rollback_file(target, None)
            self.assertIsNotNone(err)
            self.assertIn("删除本次新建文件失败", err)
            self.assertIn("bad path", err)

    def test_rollback_file_exists_non_oserror_reported(self):
        """exists() 抛非 OSError 也不能穿过 _undo_file()，必须变成消息。"""
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "new.json"
            target.write_bytes(b"NEW")
            with mock.patch.object(Path, "exists", side_effect=ValueError("stat failed")):
                err = lp._rollback_file(target, None)
            self.assertIsNotNone(err)
            self.assertIn("删除本次新建文件失败", err)
            self.assertIn("stat failed", err)

    def test_rollback_failure_is_reported_not_swallowed(self):
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=b"OLD")
            real_atomic_write = lp.atomic_write

            # 按写入字节识别阶段（不用调用序号）：b"NEW"=正式写盘，b"OLD"=回滚还原。
            def flaky(target_path, data):
                if data == b"NEW":
                    return real_atomic_write(target_path, data)
                raise OSError("disk full")

            with mock.patch.object(mw, "_run_sql", return_value=(False, "", "boom")), \
                 mock.patch.object(lp, "atomic_write", side_effect=flaky):
                res = lp.apply_plan(FAKE_DB, plan)
            self.assertFalse(res.ok)
            self.assertIn("文件回滚失败", res.message)
            self.assertIn("disk full", res.message)

    def test_journal_written_before_any_mutation(self):
        """P2 收口：Ctrl-C 后进程拿不到结果 JSON，日志必须已含 rollback_sql 与目标文件。"""
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=None)
            journal = Path(td) / "largepark_plan.json"
            with mock.patch.object(mw, "_run_sql", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    lp.apply_plan(FAKE_DB, plan, journal_path=journal)
            payload = json.loads(journal.read_text(encoding="utf-8"))
            saved = payload["data"]["plan"]
            self.assertEqual(saved["rollback_sql"], plan.rollback_sql)
            self.assertEqual(saved["file_plan"]["target_path"], str(target))
            self.assertTrue(payload["file_created"], "新文件必须在 journal 里标成本次新建")
            # 日志先于写盘落盘：中断发生时目标文件已经写出来了。
            self.assertTrue(target.is_file())

    def test_success_result_reports_file_created(self):
        """编排器清理方靠 file_created 判断能不能删文件，成功负载必须带上它。"""
        with tempfile.TemporaryDirectory() as td:
            plan, _target = self._plan(Path(td), prior=None)
            with mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                 mock.patch.object(lp, "_verify",
                                   return_value=mw.ImportResult(True, mw.ImportCode.OK, "ok")):
                res = lp.apply_plan(FAKE_DB, plan)
            self.assertTrue(res.ok)
            self.assertIs(res.data.get("file_created"), True)

        with tempfile.TemporaryDirectory() as td:
            plan, _target = self._plan(Path(td), prior=b"OLD")
            with mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                 mock.patch.object(lp, "_verify",
                                   return_value=mw.ImportResult(True, mw.ImportCode.OK, "ok")):
                res = lp.apply_plan(FAKE_DB, plan)
            self.assertTrue(res.ok)
            self.assertIs(res.data.get("file_created"), False)

    def test_journal_marks_update_branch_file_not_created(self):
        """UPDATE/覆盖分支：目标文件本来就在，journal 必须标 file_created=false。"""
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=b"OLD")
            journal = Path(td) / "largepark_plan.json"
            with mock.patch.object(mw, "_run_sql", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    lp.apply_plan(FAKE_DB, plan, journal_path=journal)
            payload = json.loads(journal.read_text(encoding="utf-8"))
            self.assertFalse(payload["file_created"])
            self.assertTrue(target.is_file())

    def test_journal_write_failure_refuses_to_touch_targets(self):
        """写不了恢复日志就不许开始写库/写盘（否则中断后没有任何撤销面）。"""
        with tempfile.TemporaryDirectory() as td:
            plan, target = self._plan(Path(td), prior=None)
            journal = Path(td) / "largepark_plan.json"
            with mock.patch.object(lp, "atomic_write", side_effect=OSError("read-only")), \
                 mock.patch.object(mw, "_run_sql") as run_sql:
                res = lp.apply_plan(FAKE_DB, plan, journal_path=journal)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, mw.ImportCode.INPUT)
            self.assertIn("恢复日志失败", res.message)
            run_sql.assert_not_called()
            self.assertFalse(target.exists())
            self.assertFalse(journal.exists())


class TestFtpVaultGuard(unittest.TestCase):
    """large-park 的多边形落点只支持本地 local_* 工作区；FTP 形态 fail-closed。"""

    def test_ftp_uri_refused(self):
        message = lp._ftp_vault_refusal("ftp://svc@ftp.example:21")
        self.assertIn("FTP", message)
        self.assertIn("local_", message)

    def test_profile_declared_ftp_refused(self):
        env = {"MUP_VAULT_KIND": "ftp"}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertIn("FTP", lp._ftp_vault_refusal(None))
        env = {"MUP_VAULT_URI": "ftp://svc@ftp.example:21"}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("MUP_VAULT_KIND", None)
            self.assertIn("FTP", lp._ftp_vault_refusal(None))

    def test_local_workspace_allowed(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(lp._ftp_vault_refusal(None))
            self.assertIsNone(
                lp._ftp_vault_refusal(r"D:\MUP\local_svc_00000000-0000-0000-0000-000000000000"))


if __name__ == "__main__":
    unittest.main()
