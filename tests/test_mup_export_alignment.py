"""Regression tests for MUP 1.10.1 manual export alignment and diff tooling."""

from __future__ import annotations

import json
import math
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import compare_mup_exports as cmp_tool  # noqa: E402
import mup_context_db as context_db  # noqa: E402
import mup_excel_export_p1 as p1  # noqa: E402
import mup_excel_style as style  # noqa: E402
import mup_matrix_expander as expander  # noqa: E402


@dataclass
class _FakeBlock:
    dtype: int = 0


class _FakeWrp:
    """Minimal read-only WrpFile stub implementing the API used by mup_excel_export_p1."""

    def __init__(
        self,
        labels: list[str],
        turbine_labels: set[str],
        nb_directions: int = 16,
        nb_windspeeds: int = 26,
    ) -> None:
        self.path = Path("synthetic.wrp")
        self.labels = list(labels)
        self._turbines = set(turbine_labels)
        self.nb_directions = nb_directions
        self.direction_step = 360.0 / nb_directions
        self.nb_windspeeds = nb_windspeeds
        self._data: dict[tuple[int, float, float], tuple[int, list[object]]] = {}

    def set_block(
        self,
        sense: int,
        values: list[object],
        *,
        direction: float = -1.0,
        speed: float = -1.0,
        dtype: int = 0,
    ) -> None:
        self._data[(int(sense), round(float(direction), 6), round(float(speed), 6))] = (
            dtype,
            list(values),
        )

    def label_index(self, label: str) -> int:
        return self.labels.index(label)

    def wind_turbine_labels(self) -> list[str]:
        return [lbl for lbl in self.labels if lbl in self._turbines]

    def block(self, sense: int, direction: float = -1.0, speed: float = -1.0) -> _FakeBlock:
        key = (int(sense), round(float(direction), 6), round(float(speed), 6))
        if key not in self._data:
            raise expander.MatrixExpandError(f"missing block {key}")
        return _FakeBlock(dtype=self._data[key][0])

    def values(self, sense: int, direction: float = -1.0, speed: float = -1.0) -> list[object]:
        key = (int(sense), round(float(direction), 6), round(float(speed), 6))
        if key not in self._data:
            raise expander.MatrixExpandError(f"missing block {key}")
        return self._data[key][1]


def test_rounding_matches_mtd_functions_math_single_vs_double():
    # CF2 Weibull A raw float32: 5.645f widens in float64 to 5.644999980926514
    raw_f32_widened = 5.644999980926514
    assert style.round_single_away_from_zero(raw_f32_widened, 2) == 5.65
    assert style.round_double_away_from_zero(raw_f32_widened, 2) == 5.64

    # Double midpoint tie on float64 coordinate (CX2 X = 38614057.65)
    assert style.round_double_away_from_zero(38614057.65, 1) == 38614057.7

    # Exact integral values become Python int (matching Excel COM openpyxl readback)
    val = style.round_double_away_from_zero(4270782.042, 1)
    assert val == 4270782 and isinstance(val, int)

    assert style.format_complexity_class(0.0) == "NotComplex"
    assert style.format_complexity_class(1.0) == "L"
    assert style.format_complexity_class(2.0) == "M"
    assert style.format_complexity_class(3.0) == "H"


def test_point_ordering_groups_masts_before_turbines_alphanumerically():
    wrp = _FakeWrp(
        labels=["T10", "CS207057", "T2", "CS207056", "T1"],
        turbine_labels={"T1", "T2", "T10"},
    )
    ordered = [pt.label for pt in p1._points(wrp)]
    assert ordered == ["CS207056", "CS207057", "T1", "T2", "T10"]


def _build_synthetic_site_wrp() -> _FakeWrp:
    # 2 masts + 2 turbines (order shuffled to test GetForResultPoints sorting)
    labels = ["WT2", "CS207057", "WT1", "CS207056"]
    wrp = _FakeWrp(labels=labels, turbine_labels={"WT1", "WT2"}, nb_directions=16)

    # Indices: 0=WT2, 1=CS207057, 2=WT1, 3=CS207056
    wrp.set_block(45, labels)
    wrp.set_block(46, [12, 11, 10, 1])
    wrp.set_block(47, [1.0, 0.0, 1.0, 0.0])
    wrp.set_block(2, [38614057.65, 38615852.808, 38616455.47, 38618997.699], dtype=1)
    wrp.set_block(3, [4270000.04, 4272261.061, 4270782.042, 4271864.532], dtype=1)
    wrp.set_block(4, [210.0, 210.2399, 211.0493, 211.0462], dtype=1)
    wrp.set_block(49, [185.0, 185.0, 185.0, 185.0])
    wrp.set_block(48, [110.0, 0.0, 110.0, 0.0])
    wrp.set_block(10, [3.0, 0.0, 3.0, 0.0])
    # Two turbines whose raw productions round down individually (0.104 + 0.104 = 0.208 -> 0.21 vs 0.10+0.10=0.20)
    wrp.set_block(31, [0.104, 0.0, 0.104, 0.0])
    wrp.set_block(51, [0.204, 0.0, 0.204, 0.0])
    wrp.set_block(44, [5.1, 5.06, 5.1, 5.0567])
    wrp.set_block(50, [5.05, 4.9, 5.06, 4.93])
    wrp.set_block(42, [5.6, 5.59, 5.644999980926514, 5.59])
    wrp.set_block(43, [1.65, 1.66, 1.6575, 1.648])
    wrp.set_block(7, [44.0, 44.28, 44.6289, 43.967])
    wrp.set_block(8, [40.5, 40.69, 41.0395, 38.5])
    wrp.set_block(62, [10.0, 0.0, 12.0, 0.0])
    wrp.set_block(118, [0.04, 0.0, 0.0502, 0.0])
    wrp.set_block(19, [0.105, 0.0, 0.1047, 0.0])
    wrp.set_block(71, [1.0, 0.0, 1.0, 0.0])
    wrp.set_block(72, [0.05, 0.0, 0.0469, 0.0])
    wrp.set_block(73, [0.18, 0.0, 0.1799, 0.0])
    wrp.set_block(13, [0.19, 0.0, 0.1917, 0.0])
    wrp.set_block(1, [1.2, 1.2, 1.2, 1.2])
    wrp.set_block(74, [1.0, 0.0, 1.0, 0.0])
    wrp.set_block(75, [1.0, 0.0, 1.0, 0.0])
    wrp.set_block(22, [0.0, 0.0, 1.0, 0.0])  # WT2 fails distribution
    wrp.set_block(81, [1.0, 0.0, 1.0, 0.0])
    wrp.set_block(27, [1.0, 0.0, 1.0, 0.0])
    wrp.set_block(78, [1.0, 0.0, 1.0, 0.0])
    wrp.set_block(79, [1.0, 0.0, 1.0, 0.0])
    wrp.set_block(26, [0.0, 0.0, 1.0, 0.0])  # WT2 fails ETM
    wrp.set_block(80, [1.0, 0.0, 1.0, 0.0])
    wrp.set_block(82, [1.0, 0.0, 0.0, 0.0])  # WT2=L, WT1=NotComplex

    for d in range(16):
        ang = d * 22.5
        wrp.set_block(9, [0.012, 0.05, 0.014, 0.01], direction=ang)
        wrp.set_block(32, [0.18, 0.18, 0.2 if d == 1 else 0.17, 0.2 if d == 1 else 0.18], direction=ang)
        wrp.set_block(28, [0.05, 0.05, 0.1097 if d == 5 else 0.04, 0.3 if d == 2 else 0.1], direction=ang)
        wrp.set_block(118, [0.04, 0.0, 0.1075 if d == 5 else 0.03, 0.0], direction=ang)

    for spd in range(3, 21):
        val = 0.25 if spd == 3 else 0.065
        wrp.set_block(38, [val, 0.0, val, 0.0], speed=float(spd))
        wrp.set_block(40, [val, 0.0, val, 0.0], speed=float(spd))
        wrp.set_block(84, [0.1, 0.0, 0.2793 if spd == 3 else 0.0911, 0.0], speed=float(spd))
        wrp.set_block(83, [0.2, 0.0, 0.6445 if spd == 3 else 0.0849, 0.0], speed=float(spd))
    return wrp


def test_synthesis_multi_mast_layout_totals_and_styles():
    wrp = _build_synthetic_site_wrp()
    ctx = p1.ExportContext.from_dict({
        "case_name": "测试工程",
        "synthesis": 1,
        "wra_name": "测试工程-m1",
        "description": "自动化测试描述",
        "projection": "CGCS2000",
        "reference_density": 1.225,
        "reference_density_at": "0 m",
        "weighting": "距离平方",
        "met_mast_label": "CS207056",
        "met_mast_object": "CS207056_185_Auto",
        "met_mast_type": "测风塔",
        "met_mast_height": "185 m",
        "climatologies": [
            {"element": "CS207056", "object_name": "CS207056_185_Auto", "clim_type": "测风塔", "height": "185 m"},
            {"element": "CS207057", "object_name": "CS207057_185_Auto", "clim_type": "测风塔", "height": "185 m"},
        ],
        "wake_enabled": True,
        "cfd_stability": 2,
        "turbines": {
            "WT1": {"cut_in_speed": 3, "cut_out_speed": 20},
            "WT2": {"cut_in_speed": 3, "cut_out_speed": 20},
        },
        "iec": {"edition": "4.0", "norm": 3, "iec_class": "IA", "iref": 0.16, "wohler": 1},
    })

    wb = p1.build_synthesis_workbook(wrp, ctx)
    assert wb.sheetnames[0] == "平均"
    assert len(wb.sheetnames) == 17

    ws = wb["平均"]
    assert ws["D1"].value == "测试工程 (综合计算 1 - 测试工程-m1)"
    assert ws["D2"].value == "自动化测试描述"
    assert ws["A15"].value == "气象数据 2"
    assert ws["D16"].value == "CS207057"
    assert ws["D17"].value == "CS207057_185_Auto"
    assert ws["A21"].value == "元素"
    assert ws["A24"].value == "结果 :"
    assert ws["D24"].value == "022 2"
    assert ws["D39"].value == "360 2"

    # Raw sums before rounding: 0.104+0.104 = 0.208 -> 0.21; 0.204+0.204 = 0.408 -> 0.41
    assert ws["F41"].value == "0.21 兆瓦时/年"
    assert ws["F42"].value == "0.41 兆瓦时/年"
    assert ws["F43"].value == "5.06 米/秒"

    assert ws.cell(45, 1).value == "风机类型"
    assert ws.row_dimensions[45].height == 81.75
    assert ws.max_column == 47  # 46 headers + trailing COM border column

    # Row 46=CS207056, Row 47=CS207057, Row 48=WT1, Row 49=WT2
    assert [ws.cell(r, 5).value for r in range(46, 50)] == ["CS207056", "CS207057", "WT1", "WT2"]
    assert ws.cell(48, 6).value == 38616455.5
    assert ws.cell(49, 6).value == 38614057.7
    assert ws.cell(48, 28).value == 41.04
    assert ws.cell(48, 29).value == 44.63
    assert ws.cell(48, 41).value == pytest.approx(round(round(math.hypot(38614057.65 - 38616455.47, 4270000.04 - 4270782.042)) / 220.0, 1))
    assert ws.cell(48, 44).value == 0.05
    assert ws.cell(48, 45).value == 0.108
    assert ws.cell(48, 46).value == 112
    assert ws.cell(46, 44).value == "-"
    assert ws.cell(46, 1).font.bold is True

    # Direction sheet check: frequency rounded to 2 decimals before * 100
    ws0 = wb["0"]
    assert ws0.max_column == 34
    assert [ws0.cell(r, 5).value for r in range(3, 7)] == ["CS207056", "CS207057", "WT1", "WT2"]
    assert ws0.cell(5, 15).value == 1
    assert ws0.cell(6, 15).value == 1
    assert ws0.cell(4, 15).value == 5


def test_iec_ed4_dynamic_speeds_merges_styles_and_sheet1():
    wrp = _build_synthetic_site_wrp()
    ctx = p1.ExportContext.from_dict({
        "case_name": "测试工程",
        "synthesis": 1,
        "wra_name": "测试工程-m1",
        "climatologies": [
            {"element": "CS207056", "object_name": "CS207056_185_Auto", "clim_type": "测风塔", "height": "185 m"},
            {"element": "CS207057", "object_name": "CS207057_185_Auto", "clim_type": "测风塔", "height": "185 m"},
        ],
        "turbines": {
            "WT1": {"cut_in_speed": 3, "cut_out_speed": 20},
            "WT2": {"cut_in_speed": 3, "cut_out_speed": 20},
        },
        "iec": {"edition": "4.0", "norm": 3, "iec_class": "IA", "iref": 0.16, "wohler": 1},
    })

    wb = p1.build_iec_workbook(wrp, ctx)
    assert wb.sheetnames == [
        "IEC4.0版疲劳载荷湍流强度",
        "IEC4.0版极限载荷湍流强度",
        "IEC4.0版尾迹中心最大湍流",
        "IEC4.0版极端湍流",
        "风机 - Ed. 4",
        "Sheet1",
    ]
    ws_load = wb["IEC4.0版尾迹中心最大湍流"]
    assert ws_load.max_row == 19  # header + 3..20
    assert ws_load.cell(2, 1).value == 3
    assert ws_load.cell(19, 1).value == 20
    assert ws_load.cell(2, 2).value == 0.838

    ws_ed4 = wb["风机 - Ed. 4"]
    assert ws_ed4["A1"].value == "综合计算 1 - 测试工程-m1"
    assert len(ws_ed4.merged_cells.ranges) == 15
    assert ws_ed4.cell(12, 9).value == "组合"
    assert ws_ed4.cell(12, 11).value == "NotComplex"
    assert ws_ed4.cell(13, 11).value == "L"
    assert ws_ed4.cell(12, 12).value == 5.64
    assert ws_ed4.cell(12, 18).value == 8
    assert ws_ed4.cell(12, 19).value == 0
    # WT2 failed distribution (col 14) and ETM (ult col 19)
    assert ws_ed4.cell(13, 14).value == "假"
    assert ws_ed4.cell(13, 14).font.color.rgb == "FFFF0000"
    assert ws_ed4.cell(12, 14).value == "真"
    assert ws_ed4.cell(12, 14).number_format == "@"
    assert ws_ed4.cell(12, 14).fill.start_color.rgb == "FF87CEFA"

    # With 2 turbines, ult_base = 17 + 2 = 19 -> title row 21, headers 28, data 29..30
    assert ws_ed4.cell(21, 1).value == "以极限载荷为衡量标准的场址适应性"
    assert ws_ed4.cell(28, 1).value == "标签"
    assert ws_ed4.cell(29, 14).value == 41.04
    assert ws_ed4.cell(29, 16).value == 44.63
    assert ws_ed4.cell(30, 19).value == "假"
    assert ws_ed4.cell(30, 19).font.color.rgb == "FFFF0000"


def test_context_db_populates_multi_mast_design_and_wra_metadata(monkeypatch):
    def fake_query(sql: str, database=None):
        if "[dbo].[WRAAnalysis]" in sql:
            return [["清苑自动化测试-m1", "自定义综合描述", "cfg_1", "0", "0", "1.225", "0"]]
        if "[dbo].[WRAAnalysisClimatologyConfiguration]" in sql:
            return [
                ["cfg_2", "CS207057", "CS207057_185_Auto", "MTDClimatologyMast", "185", "185"],
                ["cfg_1", "CS207056", "CS207056_185_Auto", "MTDClimatologyMast", "185", "185"],
            ]
        if "[dbo].[WTTypeDesign]" in sql:
            return [["WT1", "3.0", "20.0", "220.0"]]
        if "[dbo].[WRAAnalysis_CFDs]" in sql:
            return [["2"]]
        if "FROM dbo.WRAAnalysis w" in sql:
            return [["site_1", "清苑自动化测试", "工程描述", "PROJCS[]", "wra_1", "1", "case_1"]]
        if "FROM dbo.WRAAnalysisElements wae" in sql and "Discriminator" in sql:
            return [
                ["e1", "CS207057", "Mast", "0", "0", "185"],
                ["e2", "CS207056", "Mast", "0", "0", "185"],
                ["e3", "WT1", "WindTurbine", "0", "0", "110"],
            ]
        if "FROM dbo.WRAAnalysisElements wae" in sql and "TurbulenceIntensity" in sql:
            return [["WT1", "ModelX", "v1", "-1", "cert_1"]]
        if "FROM dbo.WTTypeCertification" in sql:
            return [["3", "1", "1", "0", "0.16", "50", "0.2", "0.0", "8", "1.225"]]
        return []

    monkeypatch.setattr(context_db, "_query", fake_query)
    monkeypatch.setattr(context_db, "_projection_parameters", lambda wkt: None)

    build = context_db.build_context("清苑自动化测试", 1)
    assert build.data["wra_name"] == "清苑自动化测试-m1"
    assert build.data["description"] == "自定义综合描述"
    assert build.data["met_mast_label"] == "CS207056"
    assert build.data["met_mast_object"] == "CS207056_185_Auto"
    assert [c["element"] for c in build.data["climatologies"]] == ["CS207056", "CS207057"]
    assert build.data["cfd_stability"] == 2
    assert build.data["iec"]["reference_mast"] == "组合"
    assert build.data["iec"]["speed_min"] == 3
    assert build.data["iec"]["speed_max"] == 20
    assert build.data["turbines"]["WT1"]["rotor_diameter"] == 220.0


def test_compare_mup_exports_tool_detects_identical_and_diff(tmp_path: Path):
    wb1 = Workbook()
    ws1 = wb1.active
    ws1.title = "平均"
    ws1["A1"] = "ok"
    ws1["B1"] = 1.25
    ws1["C1"].number_format = "@"
    p_a = tmp_path / "a.xlsx"
    p_b = tmp_path / "b.xlsx"
    wb1.save(p_a)
    wb1.save(p_b)

    assert cmp_tool.main([str(p_a), str(p_b), "--json"]) == 0

    wb2 = load_workbook(p_b)
    wb2["平均"]["B1"] = "1.25"  # type mismatch (str vs float)
    wb2.save(p_b)

    res = cmp_tool.compare_workbooks(p_a, p_b)
    assert res.total_issues() >= 1
    assert res.sheet_diffs[0].value_diffs[0]["cell"] == "B1"
    assert cmp_tool.main([str(p_a), str(p_b)]) == 1
    assert cmp_tool.main([str(p_a), str(tmp_path / "missing.xlsx")]) == 2


BASELINE_DIR = Path(r"C:\Users\liao\Desktop\202608_Test\清苑自动化测试反馈\对比\人工导出")
FETCH_ROOT = Path(r"C:\Users\liao\Desktop\202608_Test\清苑自动化测试反馈\清苑自动化测试反馈\04-WT输出\_链路中间\_server_fetch")


@pytest.mark.skipif(
    not (BASELINE_DIR.is_dir() and FETCH_ROOT.is_dir()),
    reason="Qingyuan manual baseline fixtures are not available",
)
def test_qingyuan_m1_m4_m10_match_manual_baselines_when_present(tmp_path: Path):
    wrp_files = sorted(FETCH_ROOT.glob("run-1f5cdf99-order-*/*.wrp"))
    assert len(wrp_files) == 3

    wb_ref = load_workbook(BASELINE_DIR / "清苑自动化测试_S1 总表.xlsx")
    ws_ref = wb_ref["平均"]
    turbines = {
        ws_ref.cell(r, 5).value: {
            "model": ws_ref.cell(r, 1).value,
            "version": ws_ref.cell(r, 2).value,
            "turbulence_class": ws_ref.cell(r, 3).value,
            "power_curve_ref": ws_ref.cell(r, 4).value,
            "longitude": ws_ref.cell(r, 10).value,
            "latitude": ws_ref.cell(r, 11).value,
            "trust": None if ws_ref.cell(r, 12).value == "-" else ws_ref.cell(r, 12).value,
            "cut_in_speed": 3,
            "cut_out_speed": 20,
        }
        for r in range(46, 56)
    }
    wb_ref.close()

    specs = (
        (wrp_files[0], 1, "清苑自动化测试-m1", "清苑自动化测试（项目文件夹自动生成；Nomapping m=1）", 1, "S1 总表.xlsx", "S1_IEC m1.xlsx"),
        (wrp_files[1], 2, "清苑自动化测试-m4", "清苑自动化测试（克隆 清苑自动化测试-m1，只改 Wohler 指数）", 4, "S2 总表.xlsx", "S2_IEC m4.xlsx"),
        (wrp_files[2], 3, "清苑自动化测试-m10", "清苑自动化测试（克隆 清苑自动化测试-m1，只改 Wohler 指数）", 10, "S3 总表.xlsx", "S3_IEC m10.xlsx"),
    )
    for wrp_path, syn, wname, desc, wohler, tot_gold, iec_gold in specs:
        ctx = p1.ExportContext.from_dict({
            "case_name": "清苑自动化测试",
            "synthesis": syn,
            "wra_name": wname,
            "description": desc,
            "projection": "CGCS2000 / 3-degree Gauss-Kruger zone 38",
            "reference_density": 1.225,
            "reference_density_at": "0 m",
            "weighting": "距离平方",
            "met_mast_label": "CS207056",
            "met_mast_object": "CS207056_185_Auto",
            "met_mast_type": "测风塔",
            "met_mast_height": "185 m",
            "climatologies": [
                {"element": "CS207056", "object_name": "CS207056_185_Auto", "clim_type": "测风塔", "height": "185 m"},
                {"element": "CS207057", "object_name": "CS207057_185_Auto", "clim_type": "测风塔", "height": "185 m"},
            ],
            "wake_enabled": True,
            "cfd_stability": 2,
            "turbines": turbines,
            "iec": {
                "iec_class": "IA",
                "iref": 0.16,
                "wohler": wohler,
                "reference_mast": "组合",
                "cct_class": "NotComplex",
                "air_density": 1.225,
                "min_shear": 0.05,
                "max_shear": 0.25,
                "edition": "4.0",
                "norm": 3,
                "speed_min": 3,
                "speed_max": 20,
            },
        })
        out = p1.export_case(expander.open_wrp(wrp_path), ctx, tmp_path, f"{wname}_S{syn}")
        assert cmp_tool.compare_workbooks(BASELINE_DIR / f"清苑自动化测试_{tot_gold}", out["synthesis"]).total_issues() == 0
        assert cmp_tool.compare_workbooks(BASELINE_DIR / f"清苑自动化测试_{iec_gold}", out["iec"]).total_issues() == 0
