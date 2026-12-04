# encoding: utf-8
"""针对新建综合新参数扩展的写者与 Excel 编排器测试。

覆盖重点（对齐 spec_zcode 审点）：
1. 有值 → argv / params 覆盖
2. 空值 → 不传 flag / 保持写者默认（防止默认值漂移）
3. 非法值 → fail-closed 拦截（既有 ImportCode.INPUT / BuildError）
4. CLI parser 默认值与参数传递无漂移
"""
from __future__ import annotations

import pathlib
import pytest
import mup_synthesis_import as msi
import mup_excel_build as me
import mup_weather_import as mw


class TestSynthesisSpecValidation:
    """测试 SynthesisSpec 参数校验及 fail-closed 边界。"""

    def test_default_params_are_none(self):
        spec = msi.SynthesisSpec(site="DEMO")
        assert spec.parallel_core is None
        assert spec.wake_mapping_computation is None
        assert spec.wake_large_park_computation is None
        assert spec.strong_wind_threshold is None
        assert spec.rews_rotor_segments is None
        assert spec.extreme_wind_type is None
        assert spec.extreme_wind_speed is None
        assert spec.extreme_wind_speed_100_years is None
        assert spec.iec_turbulence_method is None
        assert spec.iec_alpha_sigma is None
        assert spec.iec_turbulence_curtailment_coeff is None
        assert spec.turbulence_max_coeff is None
        assert spec.turbulence_min_coeff is None
        assert spec.turbulence_power_density_threshold is None
        assert spec.matrix_dir_max is None
        assert spec.matrix_dir_step is None
        assert spec.matrix_speed_max is None
        assert spec.matrix_speed_min is None
        assert spec.matrix_speed_step is None
        assert spec.weibull_method_mapping is None
        assert spec.weibull_method_points is None
        assert not spec.validate()

    def test_valid_custom_params_pass(self):
        spec = msi.SynthesisSpec(
            site="DEMO",
            parallel_core=4,
            wake_mapping_computation=1,
            wake_large_park_computation=1,
            strong_wind_threshold=12.5,
            rews_rotor_segments=15,
            extreme_wind_type=1,
            extreme_wind_speed=42.0,
            extreme_wind_speed_100_years=50.0,
            iec_turbulence_method=1,
            iec_alpha_sigma=0.25,
            iec_turbulence_curtailment_coeff=0.05,
            turbulence_max_coeff=6.0,
            turbulence_min_coeff=0.15,
            turbulence_power_density_threshold=1.8,
            matrix_dir_max=360.0,
            matrix_dir_step=1.0,
            matrix_speed_max=70.0,
            matrix_speed_min=0.2,
            matrix_speed_step=0.2,
            weibull_method_mapping=1,
            weibull_method_points=2,
        )
        assert not spec.validate()

    def test_extreme_wind_sentinel_negative_one_allowed(self):
        spec = msi.SynthesisSpec(site="DEMO", extreme_wind_speed=-1.0)
        assert not spec.validate()

    @pytest.mark.parametrize("kwargs,err_text", [
        ({"parallel_core": 0}, "--parallel-core 必须为正整数"),
        ({"parallel_core": -1}, "--parallel-core 必须为正整数"),
        ({"wake_mapping_computation": 2}, "--wake-mapping-computation 只能是 0 或 1"),
        ({"wake_large_park_computation": -1}, "--wake-large-park-computation 只能是 0 或 1"),
        ({"strong_wind_threshold": -0.5}, "--strong-wind-threshold 必须为非负数"),
        ({"rews_rotor_segments": 0}, "--rews-rotor-segments 必须为正整数"),
        ({"extreme_wind_type": 2}, "--extreme-wind-type 只能是 0 或 1"),
        ({"extreme_wind_speed": -2.0}, "--extreme-wind-speed 必须为非负数（或 -1 哨兵值）"),
        ({"extreme_wind_speed_100_years": -2.0}, "--extreme-wind-speed-100-years 必须为非负数（或 -1 哨兵值）"),
        ({"iec_turbulence_method": -1}, "--iec-turbulence-method 必须为非负整数"),
        ({"iec_alpha_sigma": -0.1}, "--iec-alpha-sigma 必须为非负数"),
        ({"iec_turbulence_curtailment_coeff": -0.1}, "--iec-turbulence-curtailment-coeff 必须为非负数"),
        ({"turbulence_max_coeff": -1.0}, "--turbulence-max-coeff 必须为非负数"),
        ({"turbulence_min_coeff": -0.1}, "--turbulence-min-coeff 必须为非负数"),
        ({"turbulence_power_density_threshold": -0.5}, "--turbulence-power-density-threshold 必须为非负数"),
        ({"matrix_dir_max": 0.0}, "--matrix-dir-max 必须为正数（引擎方向轴必须是完整 360° 圆盘）"),
        ({"matrix_dir_max": 359.0}, "--matrix-dir-max 必须为 360°（当前 359°）：引擎的方向轴是完整 360° 圆盘（0..360-步长）；上限小于 360° 时 351–360° 段没有值，气候/湍流跨方向传递一采样到该段就会失败（综合计算报“发生一个或多个错误”；同 case 手工 GUI 建的综合默认 360° 能算通，全自动 350° 全部失败）。工作簿留空会继承克隆源或 dbo.Parameters 默认键，请显式把 matrix-dir-max 填 360。"),
        ({"matrix_dir_step": 0.0}, "--matrix-dir-step 必须为正数（引擎方向网格只支持 1°）"),
        ({"matrix_speed_max": 0.0}, "--matrix-speed-max 必须为正数"),
        ({"matrix_speed_min": -0.1}, "--matrix-speed-min 必须为非负数"),
        ({"matrix_speed_min": 60.0, "matrix_speed_max": 50.0}, "--matrix-speed-min 必须小于 --matrix-speed-max"),
        ({"matrix_speed_step": 0.0}, "--matrix-speed-step 必须为正数"),
        ({"weibull_method_mapping": -1}, "--weibull-method-mapping 必须为非负整数"),
        ({"weibull_method_points": -1}, "--weibull-method-points 必须为正整数（≥1；默认 3）"),
        # 2026-12-04 内网：0 个拟合点单独即可让综合失败
        ({"weibull_method_points": 0}, "--weibull-method-points 必须为正整数（≥1；默认 3）"),
    ])
    def test_invalid_params_rejected_fail_closed(self, kwargs, err_text):
        spec = msi.SynthesisSpec(site="DEMO", **kwargs)
        issues = spec.validate()
        assert len(issues) == 1
        assert issues[0].code == mw.ImportCode.INPUT
        assert issues[0].message == err_text


class TestSynthesisParser:
    """测试 CLI 命令行解析。"""

    def test_parser_defaults_are_none(self):
        parser = msi._build_parser()
        args = parser.parse_args(["--site", "DEMO", "--db", "MUPLocalDb_verify"])
        assert args.parallel_core is None
        assert args.wake_mapping_computation is None
        assert args.wake_large_park_computation is None
        assert args.strong_wind_threshold is None
        assert args.rews_rotor_segments is None
        assert args.extreme_wind_type is None
        assert args.extreme_wind_speed is None
        assert args.extreme_wind_speed_100_years is None
        assert args.iec_turbulence_method is None
        assert args.iec_alpha_sigma is None
        assert args.iec_turbulence_curtailment_coeff is None
        assert args.turbulence_max_coeff is None
        assert args.turbulence_min_coeff is None
        assert args.turbulence_power_density_threshold is None
        assert args.matrix_dir_max is None
        assert args.matrix_dir_step is None
        assert args.matrix_speed_max is None
        assert args.matrix_speed_min is None
        assert args.matrix_speed_step is None
        assert args.weibull_method_mapping is None
        assert args.weibull_method_points is None

    def test_parser_receives_all_flags(self):
        parser = msi._build_parser()
        cmd = [
            "--site", "DEMO", "--db", "MUPLocalDb_verify",
            "--parallel-core", "3",
            "--wake-mapping-computation", "1",
            "--wake-large-park-computation", "1",
            "--strong-wind-threshold", "11.5",
            "--rews-rotor-segments", "12",
            "--extreme-wind-type", "1",
            "--extreme-wind-speed", "38.5",
            "--extreme-wind-speed-100-years", "48.0",
            "--iec-turbulence-method", "1",
            "--iec-alpha-sigma", "0.22",
            "--iec-turbulence-curtailment-coeff", "0.1",
            "--turbulence-max-coeff", "4.8",
            "--turbulence-min-coeff", "0.18",
            "--turbulence-power-density-threshold", "1.6",
            "--matrix-dir-max", "360.0",
            "--matrix-dir-step", "2.0",
            "--matrix-speed-max", "55.0",
            "--matrix-speed-min", "0.2",
            "--matrix-speed-step", "0.2",
            "--weibull-method-mapping", "2",
            "--weibull-method-points", "3",
        ]
        args = parser.parse_args(cmd)
        assert args.parallel_core == 3
        assert args.wake_mapping_computation == 1
        assert args.wake_large_park_computation == 1
        assert args.strong_wind_threshold == 11.5
        assert args.rews_rotor_segments == 12
        assert args.extreme_wind_type == 1
        assert args.extreme_wind_speed == 38.5
        assert args.extreme_wind_speed_100_years == 48.0
        assert args.iec_turbulence_method == 1
        assert args.iec_alpha_sigma == 0.22
        assert args.iec_turbulence_curtailment_coeff == 0.1
        assert args.turbulence_max_coeff == 4.8
        assert args.turbulence_min_coeff == 0.18
        assert args.turbulence_power_density_threshold == 1.6
        assert args.matrix_dir_max == 360.0
        assert args.matrix_dir_step == 2.0
        assert args.matrix_speed_max == 55.0
        assert args.matrix_speed_min == 0.2
        assert args.matrix_speed_step == 0.2
        assert args.weibull_method_mapping == 2
        assert args.weibull_method_points == 3


class TestExcelOrchestratorSynthesisParams:
    """测试 Excel 编排器 SYNTHESIS_COLUMNS 与 build_argv。"""

    def test_synthesis_columns_registered(self):
        expected_cols = [
            "clear-extreme-wind-reference",
            "parallel-core", "wake-mapping-computation", "wake-large-park-computation",
            "strong-wind-threshold", "rews-rotor-segments", "extreme-wind-type",
            "extreme-wind-speed", "extreme-wind-speed-100-years",
            "iec-turbulence-method", "iec-alpha-sigma",
            "iec-turbulence-curtailment-coeff", "turbulence-max-coeff",
            "turbulence-min-coeff", "turbulence-power-density-threshold",
            "matrix-dir-max", "matrix-dir-step", "matrix-speed-max",
            "matrix-speed-min", "matrix-speed-step",
            "weibull-method-mapping", "weibull-method-points",
        ]
        for col in expected_cols:
            assert col in me.SYNTHESIS_COLUMNS, f"{col} 必须在 SYNTHESIS_COLUMNS 中"

    def test_build_argv_omits_empty_cells(self):
        row = {"site": "DEMO", "name": "综合测试", "seed": True}
        calls = me.build_argv("synthesis", [row], "MUPLocalDb_verify", False, None, [pathlib.Path(".")], None, None)
        assert len(calls) == 1
        argv = calls[0]
        # 空单元格不传任何新 flag
        for flag in ("--parallel-core", "--wake-mapping-computation", "--wake-large-park-computation",
                     "--strong-wind-threshold", "--rews-rotor-segments", "--extreme-wind-type",
                     "--extreme-wind-speed", "--extreme-wind-speed-100-years",
                     "--iec-turbulence-method", "--iec-alpha-sigma",
                     "--iec-turbulence-curtailment-coeff", "--turbulence-max-coeff",
                     "--turbulence-min-coeff", "--turbulence-power-density-threshold",
                     "--matrix-dir-max", "--matrix-dir-step", "--matrix-speed-max",
                     "--matrix-speed-min", "--matrix-speed-step",
                     "--weibull-method-mapping", "--weibull-method-points",
                     "--clear-extreme-wind-reference"):
            assert flag not in argv

    def test_build_argv_appends_flags_when_values_present(self):
        row = {
            "site": "DEMO",
            "name": "综合扩展",
            "seed": True,
            "clear-extreme-wind-reference": True,
            "parallel-core": 2,
            "wake-mapping-computation": 1,
            "wake-large-park-computation": 0,
            "strong-wind-threshold": 15.0,
            "rews-rotor-segments": 20,
            "extreme-wind-type": 1,
            "extreme-wind-speed": 45.0,
            "extreme-wind-speed-100-years": 55.0,
            "iec-turbulence-method": 2,
            "iec-alpha-sigma": 0.3,
            "iec-turbulence-curtailment-coeff": 0.15,
            "turbulence-max-coeff": 5.5,
            "turbulence-min-coeff": 0.25,
            "turbulence-power-density-threshold": 1.7,
            "matrix-dir-max": 360.0,
            "matrix-dir-step": 2.5,
            "matrix-speed-max": 65.0,
            "matrix-speed-min": 0.5,
            "matrix-speed-step": 0.5,
            "weibull-method-mapping": 1,
            "weibull-method-points": 2,
        }
        calls = me.build_argv("synthesis", [row], "MUPLocalDb_verify", False, None, [pathlib.Path(".")], None, None)
        assert len(calls) == 1
        argv = calls[0]
        assert "--clear-extreme-wind-reference" in argv
        assert argv[argv.index("--parallel-core") + 1] == "2"
        assert argv[argv.index("--wake-mapping-computation") + 1] == "1"
        assert argv[argv.index("--wake-large-park-computation") + 1] == "0"
        assert argv[argv.index("--strong-wind-threshold") + 1] == "15.0"
        assert argv[argv.index("--rews-rotor-segments") + 1] == "20"
        assert argv[argv.index("--extreme-wind-type") + 1] == "1"
        assert argv[argv.index("--extreme-wind-speed") + 1] == "45.0"
        assert argv[argv.index("--extreme-wind-speed-100-years") + 1] == "55.0"
        assert argv[argv.index("--iec-turbulence-method") + 1] == "2"
        assert argv[argv.index("--iec-alpha-sigma") + 1] == "0.3"
        assert argv[argv.index("--iec-turbulence-curtailment-coeff") + 1] == "0.15"
        assert argv[argv.index("--turbulence-max-coeff") + 1] == "5.5"
        assert argv[argv.index("--turbulence-min-coeff") + 1] == "0.25"
        assert argv[argv.index("--turbulence-power-density-threshold") + 1] == "1.7"
        assert argv[argv.index("--matrix-dir-max") + 1] == "360.0"
        assert argv[argv.index("--matrix-dir-step") + 1] == "2.5"
        assert argv[argv.index("--matrix-speed-max") + 1] == "65.0"
        assert argv[argv.index("--matrix-speed-min") + 1] == "0.5"
        assert argv[argv.index("--matrix-speed-step") + 1] == "0.5"
        assert argv[argv.index("--weibull-method-mapping") + 1] == "1"
        assert argv[argv.index("--weibull-method-points") + 1] == "2"

    def test_e2e_sample_parses_cleanly(self):
        sample_path = pathlib.Path("samples/e2e_fullchain_sample.xlsx")
        tables, warnings, base_dirs = me.parse_workbook(sample_path)
        assert not warnings
        assert "synthesis" in tables
        assert len(tables["synthesis"]) == 1
        synth = tables["synthesis"][0]
        # 样例刻意用非默认值：这些断言同时证明 Excel→parse→argv 的值没有被
        # 默认值掩盖（只填默认值时，副本库 SELECT 无法区分通路是否真的生效）。
        # 例外：matrix-dir-step 引擎只接受 1，样例保留 1.0（见下方断言）。
        assert synth["parallel-core"] == 3
        assert synth["wake-mapping-computation"] == 1
        assert synth["wake-large-park-computation"] == 0
        assert synth["strong-wind-threshold"] == 12.5
        assert synth["rews-rotor-segments"] == 12
        assert synth["extreme-wind-type"] == 1
        assert synth["extreme-wind-speed"] == 42.5
        assert synth["extreme-wind-speed-100-years"] == 50.5
        assert synth["iec-turbulence-method"] == 1
        assert synth["iec-alpha-sigma"] == 0.25
        assert synth["iec-turbulence-curtailment-coeff"] == 0.15
        assert synth["turbulence-max-coeff"] == 6.0
        assert synth["turbulence-min-coeff"] == 0.3
        assert synth["turbulence-power-density-threshold"] == 2.0
        # 方向轴必须是完整 360° 圆盘（2026-12-03 内网 350/360 对照实验）。
        assert synth["matrix-dir-max"] == 360.0
        # 方向步长不能取非默认值：引擎方向网格只对 1° 自洽（2026-12-03）。
        assert synth["matrix-dir-step"] == 1.0
        assert synth["matrix-speed-max"] == 55.0
        assert synth["matrix-speed-min"] == 0.5
        assert synth["matrix-speed-step"] == 0.2
        assert synth["weibull-method-mapping"] == 3
        assert synth["weibull-method-points"] == 4


class TestSynthesisSpecWhitelistParam:
    """测试高级参数白名单覆盖通道（--param COL=VALUE）的类型与范围校验。"""

    def test_empty_param_valid(self):
        spec = msi.SynthesisSpec(site="DEMO")
        assert not spec.param
        assert not spec.validate()
        assert spec.param_overrides == {}

    def test_valid_whitelist_params_parsed(self):
        spec = msi.SynthesisSpec(
            site="DEMO",
            param=[
                "ExtremeWind_Reference=2",
                "Wake_AlphaMax=42.5",
                "Wake_PointsComputation=0",
            ],
        )
        assert not spec.validate()
        assert spec.param_overrides == {
            "ExtremeWind_Reference": 2,
            "Wake_AlphaMax": 42.5,
            "Wake_PointsComputation": 0,
        }

    def test_bit_values_parsing(self):
        spec = msi.SynthesisSpec(
            site="DEMO",
            param=[
                "Wake_UseWakePropagation=true",
                "Wake_IsSiteOffShore=False",
                "Wake_MappingFollowNorm=1",
            ],
        )
        assert not spec.validate()
        assert spec.param_overrides["Wake_UseWakePropagation"] == 1
        assert spec.param_overrides["Wake_IsSiteOffShore"] == 0
        assert spec.param_overrides["Wake_MappingFollowNorm"] == 1

    def test_unknown_column_rejected_fail_closed(self):
        spec = msi.SynthesisSpec(site="DEMO", param=["Unknown_Column=100"])
        issues = spec.validate()
        assert len(issues) == 1
        assert issues[0].code == mw.ImportCode.INPUT
        assert "未知或不允许覆盖" in issues[0].message

    @pytest.mark.parametrize("item,err_fragment", [
        ("ExtremeWind_Reference=1.5", "期望整数 (int)"),
        ("ExtremeWind_Reference=abc", "期望整数 (int)"),
        ("Wake_AlphaMax=abc", "期望有限数 (real)"),
        ("Wake_AlphaMax=nan", "期望有限数 (real)"),
        ("Wake_AlphaMax=inf", "期望有限数 (real)"),
        ("Wake_PointsComputation=2", "期望布尔位 (bit: 0/1/true/false)"),
        ("Wake_PointsComputation=yes", "期望布尔位 (bit: 0/1/true/false)"),
    ])
    def test_type_mismatch_rejected_fail_closed(self, item, err_fragment):
        spec = msi.SynthesisSpec(site="DEMO", param=[item])
        issues = spec.validate()
        assert len(issues) == 1
        assert issues[0].code == mw.ImportCode.INPUT
        assert err_fragment in issues[0].message

    def test_duplicate_within_param_rejected_fail_closed(self):
        spec = msi.SynthesisSpec(
            site="DEMO",
            param=["Wake_AlphaMax=30.0", "Wake_AlphaMax=40.0"],
        )
        issues = spec.validate()
        assert len(issues) == 1
        assert issues[0].code == mw.ImportCode.INPUT
        assert "重复覆盖列 Wake_AlphaMax" in issues[0].message

    def test_conflict_with_dedicated_flag_rejected_fail_closed(self):
        # 显式给 Dedicated flag + 给 --param
        spec = msi.SynthesisSpec(site="DEMO", parallel_core=4, param=["Global_ParallelCore=4"])
        issues = spec.validate()
        assert len(issues) == 1
        assert issues[0].code == mw.ImportCode.INPUT
        assert "重复覆盖" in issues[0].message
        assert "--parallel-core" in issues[0].message

        # 未给 Dedicated flag 但在 --param 给出该列（白名单排除已有专用 flag 的列）
        spec2 = msi.SynthesisSpec(site="DEMO", param=["Global_ParallelCore=4"])
        issues2 = spec2.validate()
        assert len(issues2) == 1
        assert issues2[0].code == mw.ImportCode.INPUT
        assert "已有专用 flag" in issues2[0].message

    def test_pinned_column_rejected_fail_closed(self):
        spec = msi.SynthesisSpec(site="DEMO", param=["SpeedReductionModel=2"])
        issues = spec.validate()
        assert len(issues) == 1
        assert issues[0].code == mw.ImportCode.INPUT
        assert "PARAM_PINS" in issues[0].message

        spec2 = msi.SynthesisSpec(site="DEMO", param=["Wake_SpeedReductionSuperpositionType=1"])
        issues2 = spec2.validate()
        assert len(issues2) == 1
        assert issues2[0].code == mw.ImportCode.INPUT
        assert "PARAM_PINS" in issues2[0].message

    def test_format_error_rejected_fail_closed(self):
        spec = msi.SynthesisSpec(site="DEMO", param=["Wake_AlphaMax"])
        issues = spec.validate()
        assert len(issues) == 1
        assert issues[0].code == mw.ImportCode.INPUT
        assert "格式错误" in issues[0].message

        spec2 = msi.SynthesisSpec(site="DEMO", param=["=40.0"])
        issues2 = spec2.validate()
        assert len(issues2) == 1
        assert issues2[0].code == mw.ImportCode.INPUT
        assert "列名不能为空" in issues2[0].message


class TestExcelOrchestratorParamsColumn:
    """测试 Excel 编排器对 params 列的拆分与校验。"""

    def test_params_column_registered(self):
        assert "params" in me.SYNTHESIS_COLUMNS
        assert me.SYNTHESIS_COLUMNS["params"]["type"] == "str"

    def test_build_argv_omits_empty_params(self):
        for empty_val in (None, "", "   "):
            row = {"site": "DEMO", "name": "综合1", "params": empty_val}
            calls = me.build_argv("synthesis", [row], "MUPLocalDb_verify", False, None, [pathlib.Path(".")], None, None)
            assert len(calls) == 1
            assert "--param" not in calls[0]

    def test_build_argv_multi_pair_split(self):
        row = {
            "site": "DEMO",
            "name": "综合1",
            "params": "ExtremeWind_Reference=2; Wake_AlphaMax=42.5; Wake_PointsComputation=0;",
        }
        calls = me.build_argv("synthesis", [row], "MUPLocalDb_verify", False, None, [pathlib.Path(".")], None, None)
        assert len(calls) == 1
        argv = calls[0]
        indices = [i for i, x in enumerate(argv) if x == "--param"]
        assert len(indices) == 3
        assert argv[indices[0] + 1] == "ExtremeWind_Reference=2"
        assert argv[indices[1] + 1] == "Wake_AlphaMax=42.5"
        assert argv[indices[2] + 1] == "Wake_PointsComputation=0"

    def test_build_argv_format_error_raises_build_error(self):
        row = {"site": "DEMO", "name": "综合1", "_row": 5, "params": "Wake_AlphaMax42.5"}
        with pytest.raises(me.BuildError, match="第 5 行 params 格式错误"):
            me.build_argv("synthesis", [row], "MUPLocalDb_verify", False, None, [pathlib.Path(".")], None, None)

        row2 = {"site": "DEMO", "name": "综合1", "_row": 6, "params": "=42.5"}
        with pytest.raises(me.BuildError, match="第 6 行 params 格式错误"):
            me.build_argv("synthesis", [row2], "MUPLocalDb_verify", False, None, [pathlib.Path(".")], None, None)


class TestSynthesisWhitelistSQLGeneration:
    """测试白名单内 int/real/bit 生成的 SQL 带有覆盖值。"""

    def test_seed_sql_carries_whitelist_params(self):
        from tests.test_synthesis_import_seed import build as seed_build, seed_spec, insert_of
        spec = seed_spec(param=[
            "ExtremeWind_Reference=2",
            "Wake_AlphaMax=42.5",
            "Wake_PointsComputation=0",
        ])
        res, _ = seed_build(spec)
        assert res.ok, res.message
        plan = res.data["plan_obj"]
        p_map = insert_of(plan.sql, "WRAAnalysisParameters")[0]
        assert p_map["ExtremeWind_Reference"] == "2"
        assert p_map["Wake_AlphaMax"] == "42.5"
        assert p_map["Wake_PointsComputation"] == "0"
        # 未传参数保持默认键
        assert p_map["Climatology_WeightingDistanceExponent"] == "2"

    def test_clone_sql_carries_whitelist_params(self):
        from tests.test_synthesis_import import TestBuildPlan, _split_top
        plan = TestBuildPlan()._build_plan(param=[
            "ExtremeWind_Reference=2",
            "Wake_AlphaMax=42.5",
            "Wake_PointsComputation=0",
        ])
        p_stmt = [ln for ln in plan.sql.splitlines()
                  if ln.startswith("INSERT INTO dbo.WRAAnalysisParameters ")][0]
        names = _split_top(p_stmt[p_stmt.index("(") + 1:p_stmt.index(") VALUES")])
        vals = _split_top(p_stmt[p_stmt.index("VALUES (") + len("VALUES ("):p_stmt.rindex(");")])
        m = dict(zip(names, vals))
        assert m["ExtremeWind_Reference"] == "2"
        assert m["Wake_AlphaMax"] == "42.5"
        assert m["Wake_PointsComputation"] == "0"


class TestTokenMatchesTolerance:
    """写后回读比对容差（P2-1）：real 大数量级小数不假失败，int 仍严格。"""

    def test_real_large_magnitude_rounding_passes(self):
        # real 只有约 7 位十进制有效数字：50500.7 回读为 50500.699
        assert msi._token_matches("50500.699", "50500.7")
        assert msi._token_matches("4000.6998", "4000.7")

    def test_real_small_rounding_passes(self):
        assert msi._token_matches("0.15000001", "0.15")

    def test_integer_tokens_compare_exactly(self):
        # 整数列回读无舍入，不能被相对容差放松
        assert not msi._token_matches("2000000000", "2000000001")
        assert msi._token_matches("2", "2")

    def test_null_stays_strict(self):
        assert msi._token_matches("NULL", "NULL")
        assert not msi._token_matches("0", "NULL")
