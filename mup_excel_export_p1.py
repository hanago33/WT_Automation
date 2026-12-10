"""MUP Excel 数据等效导出（P1）。

从 MUP 综合计算结果 ``.wrp`` 离线合成两个交付工作簿，全部为数据层读取，零 Excel COM、
零许可调用、零 HPC：

* **17-sheet 综合总表**（平均 + 16 个方向）：sheet 名 ``平均`` / ``0`` / ``22.5`` ...
  ``337.5``；``平均`` 为 39 行元信息 + 表头 + 机位行，方向 sheet 为 33 列机位表。
* **IEC 工作簿**：Ed.4 为 4 张载荷表 + 双段 ``风机 - Ed. 4``；
  Ed.3.1 为 2 张载荷表 + 28 列单平铺 ``风机 - Ed. 3.1``（按 ``DataSense 10`` 分发）。

列语义来自对 ``DEMO (1)_S2.xlsx`` / ``DEMO (1)_S2_IEC.xlsx`` 金样的逐列反推，坐标见
``docs/逆向矩阵展开器落地.md`` §5。所有数值均由 ``.wrp`` data sense 直接读取（不复算、
不插值）；``.wrp`` 没有的项目级元信息（工程名、投影系、经纬度、机型、IEC 等级等）由
``--context`` JSON 传入，缺失时输出 ``-`` 并记入报告，不允许凭猜测填充。

数值格式遵循金样观察：MUP 导出的是"按列显示精度四舍五入后的值"（``ROUND_HALF_UP``），
扇区号则截断取整（112.5 -> 112，67.5 -> 67）。P1 只保证数据/数值/sheet 结构等效，
样式、合并单元格、公式、图表、本地化属 P2。

用法::

    python mup_excel_export_p1.py --wrp <x.wrp> --out-dir out --name "DEMO (1)_S2" \
        --context ctx.json --gold-s2 "DEMO (1)_S2.xlsx" --gold-iec "DEMO (1)_S2_IEC.xlsx"

红线：只读。不加载目标程序集、不起 MUP、不写 Vault、不触 hasp/licence。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import struct
import sys
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Sequence

from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter

import mup_excel_style as style
import mup_matrix_expander as expander

__all__ = [
    "ExportContext",
    "ExportError",
    "SynthesisLayout",
    "build_synthesis_workbook",
    "build_iec_workbook",
    "wrp_iec_norm",
    "export_case",
    "reconcile_workbooks",
]

DIRECTION_SHEET_COLUMNS = 33
AVERAGE_HEADER_ROW = 39
IEC_SPEED_MIN = 2
IEC_SPEED_MAX = 23

SENSE = expander.DATA_SENSE
_SYNTHESIS_RE = re.compile(r"_synthesis_(\d+)\.wrp$", re.IGNORECASE)


class ExportError(Exception):
    """Raised when the .wrp or context cannot produce a faithful workbook."""


# --------------------------------------------------------------------------
# Numeric formatting (the display precision observed in the GUI workbook)
# --------------------------------------------------------------------------


def _quantize(value: float, digits: int) -> int | float:
    """Round half-up to `digits` (double precision, matching MTDFunctionsMath.Round)."""
    return style.round_double_away_from_zero(value, digits)


def _single_repr(value: float) -> str:
    """Shortest decimal string matching .NET `(decimal)(float)value` conversion."""
    target = struct.unpack("<f", struct.pack("<f", float(value)))[0]
    if not math.isfinite(target):
        raise ExportError(f"non-finite value {value!r}")
    return str(style.single_to_decimal(target))


def _quantize_single(value: float, digits: int) -> int | float:
    """Round a `.wrp` single-precision value via MTDFunctionsMath.Round(float, digits)."""
    target = struct.unpack("<f", struct.pack("<f", float(value)))[0]
    if not math.isfinite(target):
        raise ExportError(f"non-finite value {value!r}")
    return style.round_single_away_from_zero(target, digits)


def _sector(value: float) -> int:
    """Sector labels are truncated, not rounded (112.5 -> 112, 67.5 -> 67)."""

    return int(math.floor(float(value) + 1e-9))


def _is_missing(value: Any) -> bool:
    return value is None or (isinstance(value, float) and not math.isfinite(value))


# --------------------------------------------------------------------------
# Context: project-level facts that the .wrp does not carry
# --------------------------------------------------------------------------


@dataclass
class TurbineContext:
    model: str | None = None
    version: str | None = None
    turbulence_class: str | None = None
    power_curve_ref: str | None = None
    longitude: float | None = None
    latitude: float | None = None
    trust: str | None = None
    cut_in_speed: float | None = None
    cut_out_speed: float | None = None
    rotor_diameter: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> TurbineContext:
        data = data or {}
        return cls(
            model=data.get("model"),
            version=data.get("version"),
            turbulence_class=data.get("turbulence_class"),
            power_curve_ref=data.get("power_curve_ref"),
            longitude=data.get("longitude"),
            latitude=data.get("latitude"),
            trust=data.get("trust"),
            cut_in_speed=data.get("cut_in_speed"),
            cut_out_speed=data.get("cut_out_speed"),
            rotor_diameter=data.get("rotor_diameter"),
            extra=data,
        )


@dataclass
class ClimatologyContext:
    element: str | None = None
    object_name: str | None = None
    clim_type: str | None = None
    height: str | None = None
    is_multi_meso: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ClimatologyContext:
        data = data or {}
        return cls(
            element=data.get("element"),
            object_name=data.get("object_name"),
            clim_type=data.get("clim_type"),
            height=data.get("height"),
            is_multi_meso=bool(data.get("is_multi_meso", False)),
        )


@dataclass
class IECContext:
    iec_class: str | None = None
    iref: float | None = None
    wohler: float | None = None
    reference_mast: str | None = None
    cct_class: str | None = None
    air_density: float | None = None
    min_shear: float | None = None
    max_shear: float | None = None
    eta: float | None = None
    vref: float | None = None
    ve50: float | None = None
    edition: str | None = None
    norm: int | None = None
    maximum_inflow_angle: float | None = None
    maximum_air_density: float | None = None
    ed3_min_shear: float | None = None
    ed3_max_shear: float | None = None
    speed_min: int = IEC_SPEED_MIN
    speed_max: int = IEC_SPEED_MAX

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> IECContext:
        data = data or {}
        return cls(
            iec_class=data.get("iec_class"),
            iref=data.get("iref"),
            wohler=data.get("wohler"),
            reference_mast=data.get("reference_mast"),
            cct_class=data.get("cct_class"),
            air_density=data.get("air_density"),
            min_shear=data.get("min_shear"),
            max_shear=data.get("max_shear"),
            eta=data.get("eta"),
            vref=data.get("vref"),
            ve50=data.get("ve50"),
            edition=data.get("edition"),
            norm=data.get("norm"),
            maximum_inflow_angle=data.get("maximum_inflow_angle"),
            maximum_air_density=data.get("maximum_air_density"),
            ed3_min_shear=data.get("ed3_min_shear"),
            ed3_max_shear=data.get("ed3_max_shear"),
            speed_min=int(data.get("speed_min", IEC_SPEED_MIN)),
            speed_max=int(data.get("speed_max", IEC_SPEED_MAX)),
        )


@dataclass
class ExportContext:
    """Project metadata that the .wrp does not store.

    Every field is optional: a missing value is written as ``-`` and reported as a
    context gap instead of being invented.
    """

    case_name: str | None = None
    synthesis: int | None = None
    wra_name: str | None = None
    description: str | None = None
    projection: str | None = None
    reference_density: float | None = None
    reference_density_at: str | None = None
    weighting: str | None = None
    met_mast_label: str | None = None
    met_mast_object: str | None = None
    met_mast_type: str | None = None
    met_mast_height: str | None = None
    climatologies: tuple[ClimatologyContext, ...] = ()
    wake_enabled: bool | None = None
    compute_curtailment: bool = False
    cfd_stability: int | None = None
    turbines: dict[str, TurbineContext] = field(default_factory=dict)
    iec: IECContext = field(default_factory=IECContext)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExportContext:
        clims = tuple(
            ClimatologyContext.from_dict(item)
            for item in (data.get("climatologies") or ())
        )
        return cls(
            case_name=data.get("case_name"),
            synthesis=data.get("synthesis"),
            wra_name=data.get("wra_name"),
            description=data.get("description"),
            projection=data.get("projection"),
            reference_density=data.get("reference_density"),
            reference_density_at=data.get("reference_density_at"),
            weighting=data.get("weighting"),
            met_mast_label=data.get("met_mast_label"),
            met_mast_object=data.get("met_mast_object"),
            met_mast_type=data.get("met_mast_type"),
            met_mast_height=data.get("met_mast_height"),
            climatologies=clims,
            wake_enabled=data.get("wake_enabled"),
            compute_curtailment=bool(data.get("compute_curtailment", False)),
            cfd_stability=data.get("cfd_stability"),
            turbines={
                label: TurbineContext.from_dict(value)
                for label, value in (data.get("turbines") or {}).items()
            },
            iec=IECContext.from_dict(data.get("iec")),
        )

    @classmethod
    def load(cls, path: str | Path | None) -> ExportContext:
        if path is None:
            return cls()
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ExportError(f"{path}: context JSON must be an object")
        return cls.from_dict(data)


# --------------------------------------------------------------------------
# .wrp view helpers
# --------------------------------------------------------------------------


@dataclass
class PointSeries:
    """Per-point reader that tolerates senses absent from a given .wrp."""

    wrp: expander.WrpFile
    index: int
    label: str
    is_turbine: bool

    def value(self, sense: int, direction: float = -1.0, speed: float = -1.0) -> float | None:
        try:
            raw = self.wrp.values(sense, direction, speed)[self.index]
        except (expander.MatrixExpandError, IndexError, ValueError):
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        return None if _is_missing(value) else value

    def dtype(self, sense: int, direction: float = -1.0, speed: float = -1.0) -> int:
        return self.wrp.block(sense, direction, speed).dtype

    def q(self, sense: int, digits: int, direction: float = -1.0, speed: float = -1.0):
        """Display-rounded value; float32 blocks round via their shortest decimal."""

        value = self.value(sense, direction, speed)
        if value is None:
            return None
        if self.dtype(sense, direction, speed) == 0:
            return _quantize_single(value, digits)
        return _quantize(value, digits)

    def per_direction(self, sense: int) -> list[float | None]:
        step = self.wrp.direction_step
        return [self.value(sense, d * step) for d in range(self.wrp.nb_directions)]

    def numbers(self, sense: int) -> list[float]:
        return [v for v in self.per_direction(sense) if v is not None]


_NATURAL_RE = re.compile(r"(\d+)")


def _natural_key(label: str) -> list[Any]:
    """Sort M1/W2/W10 like the GUI instead of lexicographically."""

    return [
        int(part) if part.isdigit() else part.lower()
        for part in _NATURAL_RE.split(str(label))
    ]


def _sorted_labels(wrp: expander.WrpFile) -> list[str]:
    return sorted(wrp.labels, key=_natural_key)


def _points(wrp: expander.WrpFile) -> list[PointSeries]:
    """Return points grouped like MTDFileExportBase::GetForResultPoints (masts then turbines)."""
    turbines = set(wrp.wind_turbine_labels())
    ordered = sorted(
        wrp.labels,
        key=lambda label: (1 if label in turbines else 0, _natural_key(label)),
    )
    return [
        PointSeries(wrp=wrp, index=wrp.label_index(label), label=label,
                    is_turbine=label in turbines)
        for label in ordered
    ]


def _neighbour(points: Sequence[PointSeries], point: PointSeries) -> tuple[str, float, float] | None:
    """Closest turbine from WRP sense 62, then distance/bearing from coordinates.

    MUP's Excel exporter does not search for the nearest point.  It reads the
    precomputed ``ClosestWindTurbine`` UID (data sense 62) and resolves it through
    the point UID (sense 46).  Masts are never candidates.
    """

    if not point.is_turbine:
        return None
    closest_uid = point.value(SENSE["closest_wind_turbine"])
    if closest_uid is None or closest_uid <= 0:
        return None
    target_uid = int(round(closest_uid))
    target = None
    for other in points:
        if other.label == point.label or not other.is_turbine:
            continue
        uid = other.value(SENSE["uid"])
        if uid is not None and int(round(uid)) == target_uid:
            target = other
            break
    if target is None:
        return None
    dx = (target.value(SENSE["coordinate_x"]) or 0.0) - (point.value(SENSE["coordinate_x"]) or 0.0)
    dy = (target.value(SENSE["coordinate_y"]) or 0.0) - (point.value(SENSE["coordinate_y"]) or 0.0)
    distance = math.hypot(dx, dy)
    bearing = math.degrees(math.atan2(dx, dy)) % 360.0
    return (target.label, distance, bearing)


# --------------------------------------------------------------------------
# 17-sheet synthesis workbook
# --------------------------------------------------------------------------


DIRECTION_HEADERS: tuple[str, ...] = (
    "风机类型", "版本", "湍流强度等级", "功率曲线对应风速", "标签",
    "X (m)", "Y (m)", "Z (m)", "H (m)", "经度", "纬度", "信任系数",
    "扇区（度）", "风向偏转（度）", "频率（%）",
    "韦布尔参数A （米/秒）", "韦布尔参数 k  (-)", "能量密度（瓦特/平方米）",
    "年发电量 (兆瓦时/年)", "平均风速(米/秒)", "平均 REWS (米/秒)",
    "考虑尾流效应的发电量（兆瓦时/年）", "考虑尾流效应的平均风速（米/秒）",
    "考虑尾流的平均 REWS (米/秒)", "考虑限功率的年发电量 (兆瓦时/年)",
    "考虑尾流和限功率的年发电量(兆瓦时/年)", "考虑尾流和限功率的平均风速 (m/s)",
    "强风状态下的环境湍流强度", "强风状态下的总体湍流强度", "入流角(度)",
    "风切变指数", "风加速因数", "垂直方向风向偏转（度）",
)

AVERAGE_HEADERS: tuple[str, ...] = (
    "风机类型",
    "版本",
    "湍流强度等级",
    "功率曲线对应风速",
    "标签",
    "X (m)",
    "Y (m)",
    "Z (m)",
    "H (m)",
    "经度",
    "纬度",
    "信任系数",
    "韦布尔参数A (米/秒)",
    "韦布尔参数 k  (-)",
    "能量密度(瓦特/平方米)",
    "年发电量 (兆瓦时/年)",
    "平均风速(米/秒)",
    "平均 REWS (米/秒)",
    "考虑尾流效应的发电量(兆瓦时/年)",
    "考虑尾流效应的平均风速（米/秒）",
    "考虑尾流的平均 REWS (米/秒)",
    "考虑限功率的年发电量 (兆瓦时/年)",
    "考虑尾流和限功率的年发电量(兆瓦时/年)",
    "考虑尾流和限功率的平均风速 (m/s)",
    "容量系数 (-) ",
    "强风状态下的平均环境湍流强度",
    "强风状态下的平均总体湍流强度",
    "50年回归的10分钟平均极风速（米/秒）",
    "50年回归的阵风极风速（米/秒）",
    "尾流效应导致的平均折减率(%)",
    "该点的空气密度(千克/立方米)",
    "平均风切变指数",
    "最大风切变指数",
    "最大风切变指数对应方向扇区(度)",
    "绝对值平均入流角(度)",
    "最大入流角（度）",
    "出现最大入流角的风向扇区 （度）",
    "最近相邻风机的标签",
    "相邻风机的最近距离（米）",
    "叶轮直径（米）",
    "以叶轮直径为单位的相邻风机最近距离（D）",
    "最近相邻风机的方位角（度）",
    "扇区数量",
    "平均垂直方向风向偏转（度）",
    "最大垂直方向风向偏转（度）",
    "出现最大垂直方向风向偏转的扇区（度）",
)


@dataclass
class SynthesisLayout:
    """Column plan for the two synthesis sheet flavours."""

    direction_sheets: bool = True
    average_sheet: bool = True


def _max_and_sector(point: PointSeries, sense: int, digits: int) -> tuple[Any, Any]:
    """Match MTDWRAAnalysisExportExcelResultGlobalPointBase::GetValueMaxAndAssociatedDirection."""
    per_dir = point.per_direction(sense)
    if not per_dir or any(v is None for v in per_dir):
        return ("-", "-")
    best_val: float | None = None
    best_dir = 0
    step = point.wrp.direction_step
    for idx, val in enumerate(per_dir):
        if best_val is None or abs(val) > abs(best_val):
            best_val = val
            best_dir = _sector(idx * step)
    if best_val is None or best_val == 0.0:
        return ("-", "-")
    return (_quantize_single(best_val, digits), best_dir)


def _direction_row(point: PointSeries, angle: float, ctx: ExportContext) -> list[Any]:
    turbine = ctx.turbines.get(point.label, TurbineContext())
    freq = point.value(SENSE["frequency"], angle)
    production = point.value(SENSE["production"], angle)
    wake_production = point.value(SENSE["wake_production"], angle)
    curtailed = point.value(SENSE["curtailed_production"], angle)
    curtailed_wake = point.value(SENSE["curtailed_wake_production"], angle)
    veer = point.value(SENSE["veer"], angle)

    def num(sense: int, digits: int, *, hide_zero: bool = False) -> Any:
        value = point.value(sense, angle)
        if value is None:
            return "-"
        if hide_zero and (value == 0 or not point.is_turbine):
            return "-"
        return point.q(sense, digits, angle)

    # MUP GlobalPointBase: GetNumber(sense 9, digits=2) THEN Round(Single.Parse(s) * 100f, 2)
    freq_pct: Any = "-"
    if freq is not None:
        freq_rounded = float(_quantize_single(freq, 2))
        freq_pct = _quantize_single(freq_rounded * 100.0, 2)

    row: list[Any] = [
        turbine.model,
        turbine.version,
        turbine.turbulence_class,
        turbine.power_curve_ref,
        point.label,
        point.q(SENSE["coordinate_x"], 1),
        point.q(SENSE["coordinate_y"], 1),
        point.q(SENSE["coordinate_z"], 1),
        point.q(SENSE["coordinate_h"], 1),
        turbine.longitude,
        turbine.latitude,
        turbine.trust if point.is_turbine else "-",
        _quantize_single(angle, 1) if not float(angle).is_integer() else int(angle),
        num(SENSE["deviation"], 1),
        freq_pct,
        num(SENSE["weibull_a"], 2),
        num(SENSE["weibull_k"], 3),
        num(SENSE["power_density"], 1),
        "-" if (production is None or production == 0) else _quantize_single(production, 2),
        num(SENSE["wind_speed"], 2),
        "-",
        "-" if (wake_production is None or wake_production == 0) else _quantize_single(wake_production, 2),
        num(SENSE["wake_wind_speed"], 2),
        "-",
        "-" if (curtailed is None or curtailed == 0) else _quantize_single(curtailed, 2),
        "-" if (curtailed_wake is None or curtailed_wake == 0) else _quantize_single(curtailed_wake, 2),
        num(SENSE["curtailed_wake_wind_speed"], 2),
        num(SENSE["turbulence_ambient_strong_wind"], 3),
        num(SENSE["turbulence_total_strong_wind"], 3),
        num(SENSE["inflow_angle"], 1),
        num(SENSE["shear"], 2),
        num(SENSE["speed_up_factor"], 3),
        "-" if (veer is None or not point.is_turbine) else _quantize_single(veer, 3),
    ]
    if len(row) != DIRECTION_SHEET_COLUMNS:
        raise ExportError(f"{point.label}: direction row has {len(row)} columns")
    return row


def _average_row(point: PointSeries, points: Sequence[PointSeries], ctx: ExportContext) -> list[Any]:
    turbine = ctx.turbines.get(point.label, TurbineContext())
    nearest = _neighbour(points, point) if point.is_turbine else None
    rotor_diameter = turbine.rotor_diameter or ((point.value(SENSE["rotor_radius"]) or 0.0) * 2.0)

    def mean(sense: int, digits: int) -> Any:
        value = point.value(sense)
        return "-" if value is None else point.q(sense, digits)

    def mean_or_dash(sense: int, digits: int, *, hide_zero: bool = False) -> Any:
        value = point.value(sense)
        if value is None or (hide_zero and (value == 0 or not point.is_turbine)):
            return "-"
        return point.q(sense, digits)

    capacity = point.value(5) if points else None
    max_shear_val, max_shear_dir = _max_and_sector(point, SENSE["shear"], 2)
    max_inflow_val, max_inflow_dir = _max_and_sector(point, SENSE["inflow_angle"], 1)
    mean_inflow = point.value(SENSE["inflow_angle"])
    mean_veer = point.value(SENSE["veer"])
    if point.is_turbine:
        max_veer_val, max_veer_dir = _max_and_sector(point, SENSE["veer"], 3)
    else:
        max_veer_val, max_veer_dir = "-", "-"

    dist_int = None if not nearest else _quantize(nearest[1], 0)
    dist_diam = (
        "-"
        if (dist_int is None or not rotor_diameter)
        else _quantize(float(dist_int) / float(rotor_diameter), 1)
    )

    row: list[Any] = [
        turbine.model,
        turbine.version,
        turbine.turbulence_class,
        turbine.power_curve_ref,
        point.label,
        point.q(SENSE["coordinate_x"], 1),
        point.q(SENSE["coordinate_y"], 1),
        point.q(SENSE["coordinate_z"], 1),
        point.q(SENSE["coordinate_h"], 1),
        turbine.longitude,
        turbine.latitude,
        turbine.trust if point.is_turbine else "-",
        mean(SENSE["weibull_a"], 2),
        mean(SENSE["weibull_k"], 3),
        mean_or_dash(SENSE["power_density"], 1),
        mean_or_dash(SENSE["production"], 2, hide_zero=True),
        mean_or_dash(SENSE["wind_speed"], 2),
        "-",
        mean_or_dash(SENSE["wake_production"], 2, hide_zero=True),
        mean_or_dash(SENSE["wake_wind_speed"], 2),
        "-",
        mean_or_dash(SENSE["curtailed_production"], 2, hide_zero=True),
        mean_or_dash(SENSE["curtailed_wake_production"], 2, hide_zero=True),
        mean_or_dash(SENSE["curtailed_wake_wind_speed"], 2),
        "-" if (capacity in (None, 0) or not point.is_turbine) else _quantize_single(capacity, 3),
        mean_or_dash(SENSE["turbulence_ambient_strong_wind"], 3),
        mean_or_dash(SENSE["turbulence_total_strong_wind"], 3),
        mean(SENSE["extreme_wind_speed"], 2),
        mean(7, 2),
        "-" if not point.is_turbine else mean_or_dash(29, 1, hide_zero=True),
        mean_or_dash(1, 3),
        mean_or_dash(SENSE["shear"], 2),
        max_shear_val,
        max_shear_dir,
        "-" if mean_inflow is None else _quantize_single(mean_inflow, 1),
        max_inflow_val,
        max_inflow_dir,
        nearest[0] if nearest else "-",
        "-" if dist_int is None else dist_int,
        "-" if not point.is_turbine else _quantize(rotor_diameter, 0),
        dist_diam,
        "-" if not nearest else _quantize(nearest[2], 0),
        point.wrp.nb_directions,
        "-" if (mean_veer is None or not point.is_turbine) else _quantize_single(mean_veer, 3),
        max_veer_val,
        max_veer_dir,
    ]
    if len(row) != len(AVERAGE_HEADERS):
        raise ExportError(f"{point.label}: average row has {len(row)} columns")
    return row


def _resolve_climatologies(points: Sequence[PointSeries], ctx: ExportContext) -> list[ClimatologyContext]:
    if ctx.climatologies:
        return list(ctx.climatologies)
    met = ctx.met_mast_label or next((p.label for p in points if not p.is_turbine), None)
    obj = ctx.met_mast_object or met
    return [
        ClimatologyContext(
            element=met,
            object_name=obj,
            clim_type=ctx.met_mast_type,
            height=ctx.met_mast_height,
        )
    ]


def _write_average_sheet(ws, points: Sequence[PointSeries], ctx: ExportContext) -> None:
    wrp = points[0].wrp
    clims = _resolve_climatologies(points, ctx)
    primary_met = clims[0].element
    synthesis = ctx.synthesis
    wra_label = ctx.wra_name or (f"综合{synthesis}" if synthesis is not None else "")
    model = ctx.case_name or ""
    if synthesis is not None:
        model = f"{model} (综合计算 {synthesis} - {wra_label})".strip()

    ws["A1"] = "建模 : "
    ws["D1"] = model or "-"
    style.set_range_number_format(ws, 1, 1, 1, 4, "@")
    ws["A1"].font = style.FONT_BOLD

    ws["A2"] = "描述 : "
    ws["D2"] = ctx.description if ctx.description is not None else "-"
    style.set_range_number_format(ws, 2, 2, 1, 4, "@")
    ws["A2"].font = style.FONT_BOLD

    ws["A3"] = "投影系 : "
    ws["D3"] = ctx.projection if ctx.projection is not None else "-"
    style.set_range_number_format(ws, 3, 3, 1, 4, "@")
    ws["A3"].font = style.FONT_BOLD

    ws["A5"] = "气象数据"
    style.set_range_number_format(ws, 5, 5, 1, 4, "@", font=style.FONT_ITALIC)
    ws["A5"].font = style.FONT_BOLD_ITALIC

    ws["A6"] = "空气密度（千克/立方米）"
    ws["D6"] = ctx.reference_density if ctx.reference_density is not None else "-"
    ws["E6"] = "at"
    ws["F6"] = ctx.reference_density_at if ctx.reference_density_at is not None else "-"
    style.set_range_number_format(ws, 6, 6, 1, 6, "@")
    ws["A6"].font = style.FONT_BOLD

    ws["A7"] = "权重"
    ws["D7"] = ctx.weighting if ctx.weighting is not None else "-"
    style.set_range_number_format(ws, 7, 7, 1, 4, "@")
    ws["A7"].font = style.FONT_BOLD

    row = 9
    for idx, clim in enumerate(clims, start=1):
        ws.cell(row=row, column=1, value="气象参考" if idx == 1 else f"气象数据 {idx}")
        style.set_range_number_format(ws, row, row, 1, 4, "@", font=style.FONT_ITALIC)
        ws.cell(row=row, column=1).font = style.FONT_BOLD_ITALIC
        row += 1

        ws.cell(row=row, column=1, value="元素 :")
        ws.cell(row=row, column=4, value=clim.element or "-")
        ws.cell(row=row, column=1).font = style.FONT_BOLD
        ws.cell(row=row, column=1).alignment = style.ALIGN_VCENTER
        ws.cell(row=row, column=4).font = style.FONT_DEFAULT
        ws.cell(row=row, column=4).alignment = style.ALIGN_VCENTER
        row += 1

        ws.cell(row=row, column=1, value="气象对象 : ")
        ws.cell(row=row, column=4, value=clim.object_name or clim.element or "-")
        style.set_range_number_format(ws, row, row, 1, 4, "@")
        ws.cell(row=row, column=1).font = style.FONT_BOLD
        row += 1

        ws.cell(row=row, column=1, value="类型 : ")
        ws.cell(row=row, column=4, value=clim.clim_type if clim.clim_type is not None else "-")
        style.set_range_number_format(ws, row, row, 1, 4, "@")
        ws.cell(row=row, column=1).font = style.FONT_BOLD
        row += 1

        ws.cell(row=row, column=1, value="高度 : ")
        ws.cell(row=row, column=4, value=clim.height if clim.height is not None else "-")
        style.set_range_number_format(ws, row, row, 1, 4, "@")
        ws.cell(row=row, column=1).font = style.FONT_BOLD
        row += 2

    ws.cell(row=row, column=1, value="元素")
    style.set_range_number_format(ws, row, row, 1, 4, "@", font=style.FONT_ITALIC)
    ws.cell(row=row, column=1).font = style.FONT_BOLD_ITALIC
    row += 1

    ws.cell(row=row, column=1, value="尾流效应 : ")
    ws.cell(row=row, column=4, value="-" if ctx.wake_enabled is None else str(bool(ctx.wake_enabled)))
    style.set_range_number_format(ws, row, row, 1, 4, "@")
    ws.cell(row=row, column=1).font = style.FONT_BOLD
    row += 2

    # 结果 : CFD list uses direction + CFD stability class (default 2 matches MUP standard CFD).
    stability = 2 if ctx.cfd_stability is None else int(ctx.cfd_stability)
    res_start = row
    res_end = res_start + wrp.nb_directions
    style.set_range_number_format(ws, res_start, res_end, 1, 7, "@")
    ws.cell(row=res_start, column=1, value="结果 :")
    ws.cell(row=res_start, column=1).font = style.FONT_BOLD
    for offset in range(wrp.nb_directions):
        label = f"{_sector((offset + 1) * wrp.direction_step):03d} {stability}"
        ws.cell(row=res_start + offset, column=4, value=label)

    # CalculateWindTurbinesVariableSum sums raw float32 values first, then rounds to 2 decimals.
    raw_prod_values = [
        p.value(SENSE["production"])
        for p in points
        if p.is_turbine and p.value(SENSE["production"]) is not None
    ]
    raw_wake_values = [
        p.value(SENSE["wake_production"])
        for p in points
        if p.is_turbine and p.value(SENSE["wake_production"]) is not None
    ]
    total_production = _quantize_single(sum(raw_prod_values), 2) if raw_prod_values else 0
    total_wake = _quantize_single(sum(raw_wake_values), 2) if raw_wake_values else 0
    reference_speed = next(
        (p.value(SENSE["wind_speed"]) for p in points if p.label == primary_met), None
    )

    tot_row = res_end + 1
    ws.cell(row=tot_row, column=1, value="不考虑尾流和限功率的风电场总发电量： ")
    style.set_range_number_format(ws, tot_row, tot_row, 1, 4, "@")
    ws.cell(row=tot_row, column=1).font = style.FONT_BOLD
    ws.cell(row=tot_row, column=6, value=f"{total_production} 兆瓦时/年")
    ws.cell(row=tot_row, column=6).font = style.FONT_DEFAULT
    ws.cell(row=tot_row, column=6).alignment = style.ALIGN_VCENTER
    tot_row += 1

    ws.cell(row=tot_row, column=1, value="考虑尾流效应的风电场总发电量：  ")
    style.set_range_number_format(ws, tot_row, tot_row, 1, 4, "@")
    ws.cell(row=tot_row, column=1).font = style.FONT_BOLD
    ws.cell(row=tot_row, column=6, value=f"{total_wake} 兆瓦时/年")
    ws.cell(row=tot_row, column=6).font = style.FONT_DEFAULT
    ws.cell(row=tot_row, column=6).alignment = style.ALIGN_VCENTER
    tot_row += 1

    ws.cell(row=tot_row, column=1, value="参考点处的平均风速： ")
    ws.cell(row=tot_row, column=1).font = style.FONT_BOLD
    ws.cell(row=tot_row, column=1).alignment = style.ALIGN_VCENTER
    ws.cell(
        row=tot_row,
        column=6,
        value="-" if reference_speed is None else f"{_quantize_single(reference_speed, 2)} 米/秒",
    )
    ws.cell(row=tot_row, column=6).font = style.FONT_DEFAULT
    ws.cell(row=tot_row, column=6).alignment = style.ALIGN_VCENTER

    ws.row_dimensions[tot_row + 1].height = 14.25
    header_row = tot_row + 2
    for column, header in enumerate(AVERAGE_HEADERS, start=1):
        ws.cell(row=header_row, column=column, value=header)
    first_data_row = header_row + 1
    for offset, point in enumerate(points):
        for column, value in enumerate(_average_row(point, points, ctx), start=1):
            if value is not None:
                ws.cell(row=first_data_row + offset, column=column, value=value)
    last_data_row = first_data_row + len(points) - 1
    style.apply_synthesis_grid_style(
        ws,
        header_row=header_row,
        first_data_row=first_data_row,
        last_data_row=last_data_row,
        num_cols=len(AVERAGE_HEADERS),
        header_height=81.75,
    )


def _direction_sheet_name(angle: float) -> str:
    return str(int(angle)) if float(angle).is_integer() else str(angle)


def build_synthesis_workbook(
    wrp: expander.WrpFile,
    ctx: ExportContext,
    layout: SynthesisLayout | None = None,
) -> Workbook:
    layout = layout or SynthesisLayout()
    points = _points(wrp)
    if not points:
        raise ExportError(f"{wrp.path}: no points to export")

    workbook = Workbook()
    style.set_workbook_default_font(workbook)
    workbook.remove(workbook.active)

    if layout.average_sheet:
        sheet = workbook.create_sheet("平均")
        _write_average_sheet(sheet, points, ctx)

    if layout.direction_sheets:
        for index in range(wrp.nb_directions):
            angle = round(index * wrp.direction_step, 6)
            sheet = workbook.create_sheet(_direction_sheet_name(angle))
            for column, header in enumerate(DIRECTION_HEADERS, start=1):
                sheet.cell(row=2, column=column, value=header)
            for offset, point in enumerate(points):
                for column, value in enumerate(_direction_row(point, angle, ctx), start=1):
                    if value is not None:
                        sheet.cell(row=3 + offset, column=column, value=value)
            style.apply_synthesis_grid_style(
                sheet,
                header_row=2,
                first_data_row=3,
                last_data_row=2 + len(points),
                num_cols=DIRECTION_SHEET_COLUMNS,
                header_height=68.25,
            )

    return workbook


# --------------------------------------------------------------------------
# 5-sheet IEC workbook
# --------------------------------------------------------------------------


IEC_TURBINE_HEADERS: tuple[str, ...] = (
    "标签", "X (m)", "Y (m)", "Z (m)", "H (m)", "等级", "IEC Iref", "Wöhler 指数",
    "IEC湍流强度计算的参考测风点", "地形复杂度系数Cct", "地形复杂度类别",
    "韦布尔参数A (米/秒)", "韦布尔参数 k  (-)", "风流分布分析",
    "风流分布分析 - 韦布尔k值", "强风状态下的平均有效湍流强度", "有效湍流强度",
    "IEC绝对入流角（度）", "以能量为权重的平均绝对入流角（度）", "IEC最小风切变指数",
    "IEC最大风切变指数", "以能量为权重的平均绝对风切变", "最大风切变指数",
    "IEC空气密度(千克/立方米)", "空气密度(千克/立方米)", "风压",
)

IEC_EXTREME_HEADERS: tuple[str, ...] = (
    "标签", "X (m)", "Y (m)", "Z (m)", "H (m)", "等级", "IEC Iref", "Wöhler 指数",
    "IEC湍流强度计算的参考测风点", "地形复杂度系数Cct", "地形复杂度类别", "ETA 系数",
    "IEC Vref (m/s)", "10分钟平均极风速（50年回归期）（米/秒）", "IEC Ve50 (m/s)",
    "3秒钟阵风极风速（50年回归期）（米/秒）", "极限载荷风压",
)

# name -> (sense, speed_multiplier)
IEC_LOAD_SHEETS: tuple[tuple[str, int, bool], ...] = (
    ("IEC4.0版疲劳载荷湍流强度", SENSE["turbulence_effective"], False),
    ("IEC4.0版极限载荷湍流强度", 40, False),
    ("IEC4.0版尾迹中心最大湍流", 84, True),
    ("IEC4.0版极端湍流", 83, True),
)


# IEC 61400-1 Ed. 4 reference wind speeds per class ("S" is project-defined).
CLASS_VREF: dict[str, float] = {"IA": 50.0, "IB": 50.0, "IC": 50.0, "II": 42.5, "III": 37.5}
GUST_FACTOR = 1.4


def _iec_extremes(ctx: ExportContext) -> tuple[Any, Any, Any]:
    iec = ctx.iec
    vref = iec.vref
    if vref is None and iec.iec_class:
        vref = CLASS_VREF.get(iec.iec_class.upper())
    ve50 = iec.ve50
    if ve50 is None and vref is not None:
        ve50 = round(vref * GUST_FACTOR, 6)
    eta = 1.0 if iec.eta is None else iec.eta
    return (
        "-" if eta is None else eta,
        "-" if vref is None else vref,
        "-" if ve50 is None else ve50,
    )


def _iec_speeds(wrp: expander.WrpFile, ctx: ExportContext) -> list[int]:
    cut_ins = [
        t.cut_in_speed
        for t in ctx.turbines.values()
        if t.cut_in_speed is not None
    ]
    cut_outs = [
        t.cut_out_speed
        for t in ctx.turbines.values()
        if t.cut_out_speed is not None
    ]
    s_min = int(min(cut_ins)) if cut_ins else ctx.iec.speed_min
    s_max = int(max(cut_outs)) if cut_outs else ctx.iec.speed_max
    upper = min(s_max, wrp.nb_windspeeds - 1)
    return [speed for speed in range(s_min, upper + 1)]


def _need(value: Any) -> Any:
    return "-" if value is None else value


def _bool_text(value: float | None, *, truth: str = "真", falsehood: str = "假") -> str:
    if value is None:
        return "-"
    return truth if int(round(value)) else falsehood


def _iec4_reference_mast(points: Sequence[PointSeries], ctx: ExportContext) -> str:
    clims = _resolve_climatologies(points, ctx)
    if len(clims) > 1:
        return "组合"
    if ctx.iec.reference_mast:
        return ctx.iec.reference_mast
    if len(clims) == 1 and clims[0].element and not clims[0].is_multi_meso:
        return clims[0].element
    return "默认"


def _write_iec_turbine_sheet(
    ws,
    turbines: Sequence[PointSeries],
    all_points: Sequence[PointSeries],
    ctx: ExportContext,
) -> None:
    iec = ctx.iec
    wra_label = ctx.wra_name or (f"综合{ctx.synthesis}" if ctx.synthesis is not None else "")
    ws["A1"] = (
        f"综合计算 {ctx.synthesis} - {wra_label}"
        if ctx.synthesis is not None
        else (ctx.case_name or "-")
    )
    ws["A4"] = "以疲劳载荷为衡量标准的场址适应性"
    ws["J7"] = "地形复杂程度"
    ws["L7"] = "疲劳载荷"
    for column, label in ((12, "1 - 风流分布"), (16, "2 - 湍流分析"), (18, "3 - 风流倾角"),
                          (20, "4 - 风切变"), (24, "5 - 空气密度")):
        ws.cell(row=9, column=column, value=label)
    for column, header in enumerate(IEC_TURBINE_HEADERS, start=1):
        ws.cell(row=11, column=column, value=header)

    ref_mast = _iec4_reference_mast(all_points, ctx)
    min_shear_val = _quantize(0.05000000074505806 if iec.min_shear is None else iec.min_shear, 2)
    max_shear_val = _quantize(0.25 if iec.max_shear is None else iec.max_shear, 2)
    max_inflow_limit = (
        int(round(iec.maximum_inflow_angle))
        if iec.maximum_inflow_angle is not None else 8
    )
    iec_air_density = _quantize(1.225000023841858 if iec.air_density is None else iec.air_density, 3)

    for offset, point in enumerate(turbines):
        row = 12 + offset
        weibull_k_raw = point.value(SENSE["weibull_k"])
        sense19 = point.value(19)
        sense72 = point.value(72)
        sense73 = point.value(73)
        sense13 = point.value(13)
        sense1 = point.value(1)

        c22 = point.value(22)
        c81 = point.value(81)
        c27 = point.value(27)
        c74 = point.value(74)

        b_dist = _bool_text(c22)
        b_weibull_k = "-" if (weibull_k_raw is None or weibull_k_raw < 1.4) else _bool_text(c81)
        b_turb = _bool_text(c27)
        b_density = _bool_text(c74)

        values: list[Any] = [
            point.label,
            "-" if point.value(SENSE["coordinate_x"]) is None else _quantize(point.value(SENSE["coordinate_x"]), 1),
            "-" if point.value(SENSE["coordinate_y"]) is None else _quantize(point.value(SENSE["coordinate_y"]), 1),
            "-" if point.value(SENSE["coordinate_z"]) is None else _quantize(point.value(SENSE["coordinate_z"]), 1),
            "-" if point.value(SENSE["coordinate_h"]) is None else _quantize(point.value(SENSE["coordinate_h"]), 1),
            _need(iec.iec_class),
            _need(iec.iref),
            _need(iec.wohler),
            ref_mast,
            _need(None if point.value(71) is None else _quantize(point.value(71), 2)),
            style.format_complexity_class(point.value(82)),
            "-" if point.value(SENSE["weibull_a"]) is None else _quantize(point.value(SENSE["weibull_a"]), 2),
            "-" if weibull_k_raw is None else _quantize(weibull_k_raw, 3),
            b_dist,
            b_weibull_k,
            "-" if sense19 is None else _quantize(sense19, 3),
            b_turb,
            int(round(iec.maximum_inflow_angle)) if iec.maximum_inflow_angle is not None else 8,
            "-" if sense72 is None else _quantize(sense72, 1),
            min_shear_val,
            max_shear_val,
            "-" if sense73 is None else _quantize(sense73, 2),
            "-" if sense13 is None else _quantize(sense13, 2),
            iec_air_density,
            "-" if sense1 is None else _quantize(sense1, 3),
            b_density,
        ]
        fail_cols: set[int] = set()
        if b_dist == "假":
            fail_cols.add(14)
        if b_weibull_k == "假":
            fail_cols.add(15)
        if b_turb == "假":
            fail_cols.add(17)
        # 判红阈值必须与同行展示的限值同源（复核 P1-4）：限值非默认时
        # 不能再用 8.0 / 0.05 / 0.25 写死，否则显示与判定自相矛盾。
        if sense72 is not None and sense72 > float(max_inflow_limit):
            fail_cols.add(19)
        if sense73 is not None and not (
            float(min_shear_val) <= sense73 <= float(max_shear_val)
        ):
            fail_cols.add(22)
        if b_density == "假":
            fail_cols.add(26)

        for column, value in enumerate(values, start=1):
            cell = ws.cell(row=row, column=column, value=value)
            cell.alignment = style.ALIGN_LEFT_VCENTER_WRAP if column == 1 else style.ALIGN_CENTER_WRAP
            cell.font = style.FONT_NOT_IEC if column in fail_cols else style.FONT_DEFAULT
            if column in style.FATIGUE_SKY_BLUE_COLS:
                cell.fill = style.FILL_LIGHT_SKY_BLUE
            if column in style.FATIGUE_TEXT_BOOL_COLS and column not in fail_cols:
                cell.number_format = "@"

    # Dynamic offset from WriteSheetHeaderEdition4:
    # CreateTableIECEdition passes (2 + nbTurbines), Header sets row_base = 11 + (2 + nbTurbines) + 4 = 17 + nbTurbines
    ult_base = 17 + len(turbines)
    ws.cell(row=ult_base + 2, column=1, value="以极限载荷为衡量标准的场址适应性")
    ws.cell(row=ult_base + 5, column=10, value="地形复杂程度")
    ws.cell(row=ult_base + 5, column=12, value="极限载荷")
    for column, label in (
        (12, "6 -极风速"),
        (18, "7 - 以极限载荷为衡量标准的湍流强度分析"),
        (19, " 8 - 极端湍流分析"),
        (20, "9 - 最大中心尾流风速标准偏差"),
    ):
        ws.cell(row=ult_base + 7, column=column, value=label)
    for column, header in enumerate(IEC_EXTREME_HEADERS, start=1):
        ws.cell(row=ult_base + 9, column=column, value=header)

    _, vref, _ = _iec_extremes(ctx)
    vref_num = None if vref in ("-", None) else _quantize(float(vref), 3)
    ve50_num = None if vref in ("-", None) else _quantize(float(vref) * float(struct.unpack("<f", struct.pack("<f", 1.4))[0]), 3)
    ult_first = ult_base + 10
    for offset, point in enumerate(turbines):
        row = ult_first + offset
        s8 = point.value(SENSE["extreme_wind_speed"])
        s7 = point.value(7)
        s75 = point.value(75)
        b_ext_wind = _bool_text(point.value(78))
        b_turb_ult = _bool_text(point.value(79))
        b_etm = _bool_text(point.value(26))
        b_cw = _bool_text(point.value(80))

        values = [
            point.label,
            "-" if point.value(SENSE["coordinate_x"]) is None else _quantize(point.value(SENSE["coordinate_x"]), 1),
            "-" if point.value(SENSE["coordinate_y"]) is None else _quantize(point.value(SENSE["coordinate_y"]), 1),
            "-" if point.value(SENSE["coordinate_z"]) is None else _quantize(point.value(SENSE["coordinate_z"]), 1),
            "-" if point.value(SENSE["coordinate_h"]) is None else _quantize(point.value(SENSE["coordinate_h"]), 1),
            _need(iec.iec_class),
            _need(iec.iref),
            _need(iec.wohler),
            ref_mast,
            _need(None if point.value(71) is None else _quantize(point.value(71), 2)),
            style.format_complexity_class(point.value(82)),
            "-" if s75 is None else _quantize(s75, 2),
            _need(vref_num),
            "-" if s8 is None else _quantize(s8, 2),
            _need(ve50_num),
            "-" if s7 is None else _quantize(s7, 2),
            b_ext_wind,
            b_turb_ult,
            b_etm,
            b_cw,
        ]
        fail_cols = set()
        if b_ext_wind == "假":
            fail_cols.add(17)
        if b_turb_ult == "假":
            fail_cols.add(18)
        if b_etm == "假":
            fail_cols.add(19)
        if b_cw == "假":
            fail_cols.add(20)

        for column, value in enumerate(values, start=1):
            cell = ws.cell(row=row, column=column, value=value)
            cell.alignment = style.ALIGN_LEFT_VCENTER_WRAP if column == 1 else style.ALIGN_CENTER_WRAP
            cell.font = style.FONT_NOT_IEC if column in fail_cols else style.FONT_DEFAULT
            if column in style.ULTIMATE_SKY_BLUE_COLS:
                cell.fill = style.FILL_LIGHT_SKY_BLUE
            if column in style.ULTIMATE_TEXT_BOOL_COLS and column not in fail_cols:
                cell.number_format = "@"

    merge_specs = (
        (4, 1, 4, 5),
        (7, 10, 10, 11),
        (7, 12, 8, 26),
        (9, 12, 10, 15),
        (9, 16, 10, 17),
        (9, 18, 10, 19),
        (9, 20, 10, 23),
        (9, 24, 10, 26),
        (ult_base + 2, 1, ult_base + 2, 5),
        (ult_base + 5, 10, ult_base + 8, 11),
        (ult_base + 5, 12, ult_base + 6, 20),
        (ult_base + 7, 12, ult_base + 8, 17),
        (ult_base + 7, 18, ult_base + 9, 18),
        (ult_base + 7, 19, ult_base + 9, 19),
        (ult_base + 7, 20, ult_base + 9, 20),
    )
    style.apply_iec4_header_and_table_styles(ws, len(turbines), ult_base, merge_specs)



IEC31_LOAD_SHEETS: tuple[tuple[str, int, bool], ...] = (
    ("湍流", SENSE["turbulence_effective"], False),
    ("特定极端湍流", SENSE["turbulence_iec"], False),
)

IEC31_TURBINE_HEADERS: tuple[str, ...] = (
    "标签", "X (m)", "Y (m)", "Z (m)", "H (m)", "等级", "IEC Iref",
    "Wöhler 指数", "IEC湍流强度计算的参考测风点", "IEC Vref",
    "50年回归的10分钟平均极风速（米/秒）", "韦布尔参数A (米/秒)", "韦布尔参数 k  (-)",
    "风流分布分析", "强风状态下的平均有效湍流强度", "湍流分析",
    "IEC绝对入流角（度）", "最大入流角绝对值(度)", "出现最大入流角的风向扇区 （度）",
    "IEC最小风切变指数", "IEC最大风切变指数", "最小风切变指数", "最大风切变",
    "IEC空气密度(千克/立方米)", "空气密度(千克/立方米)", "5 - 特定极端湍流分析",
    "地形复杂度系数Cct", "地形复杂度指数Ic",
)


def _wrp_iec_norm(wrp: expander.WrpFile) -> int:
    """Read the first turbine's DataSense 10 IEC edition enum (0..3)."""

    for point in _points(wrp):
        if not point.is_turbine:
            continue
        value = point.value(SENSE["iec_edition"])
        if value is not None:
            return int(round(value))
    raise ExportError(f"{wrp.path}: no turbine DataSense 10 (IECEdition) value")


def wrp_iec_norm(wrp: expander.WrpFile) -> int:
    """公开面：``.wrp`` 里首个风机的 DataSense 10（IEC 版本枚举，0=未计算）。

    导出编排层用它决定「是否请求 IEC 总结」：0 表示综合是按 ``--compute-iec 0``
    建的，没有 IEC 结果，硬导只会得到一张空表或闸门冲突。读不到该字段/没有风机时
    抛 ``ExportError``（调用方不得把「不知道」当成 0）。
    """

    return _wrp_iec_norm(wrp)


def _build_iec31(wrp: expander.WrpFile, ctx: ExportContext) -> Workbook:
    """IEC Ed.3.1: 2 load sheets + one flat 28-column turbine table."""

    points = [point for point in _points(wrp) if point.is_turbine]
    if not points:
        raise ExportError(f"{wrp.path}: no wind turbines for the IEC workbook")
    workbook = Workbook()
    style.set_workbook_default_font(workbook)
    workbook.remove(workbook.active)

    for name, sense, scale_by_speed in IEC31_LOAD_SHEETS:
        sheet = workbook.create_sheet(name)
        sheet.cell(row=1, column=1, value="风速（米/秒）")
        for column, point in enumerate(points, start=2):
            sheet.cell(row=1, column=column, value=point.label)
        for row, speed in enumerate(range(3, 26), start=2):
            sheet.cell(row=row, column=1, value=speed)
            for column, point in enumerate(points, start=2):
                if sense == SENSE["turbulence_iec"]:
                    # Ed.3.1 specific-extreme: max over 16 directions of sense 39, then x V.
                    values = [
                        point.value(sense, direction * point.wrp.direction_step, float(speed))
                        for direction in range(point.wrp.nb_directions)
                    ]
                    values = [value for value in values if value is not None]
                    if not values:
                        continue
                    value = max(values) * speed
                else:
                    value = point.value(sense, -1.0, float(speed))
                    if value is None:
                        continue
                    if scale_by_speed:
                        value *= speed
                sheet.cell(row=row, column=column, value=_quantize(value, 3))

    sheet = workbook.create_sheet("风机 - Ed. 3.1")
    sheet.cell(
        row=1,
        column=1,
        value=f"综合计算 {ctx.synthesis or 1} - 综合{ctx.synthesis or 1} m={ctx.iec.wohler or 1:g}",
    )
    for column, header in enumerate(IEC31_TURBINE_HEADERS, start=1):
        sheet.cell(row=2, column=column, value=header)

    _, vref, _ = _iec_extremes(ctx)
    for offset, point in enumerate(points):
        row = 3 + offset
        ic = point.value(SENSE["site_complexity_ic"])
        inflow_abs = point.value(SENSE["iec_inflow_angle_max"])
        if inflow_abs is not None:
            inflow_abs = abs(_quantize_single(inflow_abs, 1))
        values = [
            point.label,
            point.q(SENSE["coordinate_x"], 1),
            point.q(SENSE["coordinate_y"], 1),
            point.q(SENSE["coordinate_z"], 1),
            point.q(SENSE["coordinate_h"], 1),
            _need(ctx.iec.iec_class),
            _need(None if ctx.iec.iref is None else _quantize(ctx.iec.iref, 3)),
            _need(ctx.iec.wohler),
            _need(ctx.iec.reference_mast),
            _need(None if vref == "-" else _quantize(float(vref), 2)),
            "-" if point.value(SENSE["extreme_wind_speed"]) is None else _quantize_single(point.value(SENSE["extreme_wind_speed"]), 2),
            "-" if point.value(SENSE["weibull_a"]) is None else _quantize_single(point.value(SENSE["weibull_a"]), 2),
            "-" if point.value(SENSE["weibull_k"]) is None else _quantize(point.value(SENSE["weibull_k"]), 3),
            _bool_text(point.value(SENSE["iec_validation_distribution"])),
            "-" if point.value(SENSE["iec_turbulence_effective_strong_wind"]) is None else _quantize_single(point.value(SENSE["iec_turbulence_effective_strong_wind"]), 3),
            _bool_text(point.value(SENSE["iec_validation_turbulence_analysis"])),
            _need(ctx.iec.maximum_inflow_angle),
            "-" if inflow_abs is None else inflow_abs,
            _need(point.value(SENSE["iec_inflow_angle_max_direction"])),
            _need(ctx.iec.ed3_min_shear if ctx.iec.ed3_min_shear is not None else ctx.iec.min_shear),
            _need(ctx.iec.ed3_max_shear if ctx.iec.ed3_max_shear is not None else ctx.iec.max_shear),
            "-" if point.value(SENSE["iec_shear_min"]) is None else _quantize_single(point.value(SENSE["iec_shear_min"]), 2),
            "-" if point.value(SENSE["iec_shear_max"]) is None else _quantize_single(point.value(SENSE["iec_shear_max"]), 2),
            _need(None if ctx.iec.maximum_air_density is None else _quantize(ctx.iec.maximum_air_density, 3)),
            "-" if point.value(SENSE["air_density"]) is None else _quantize_single(point.value(SENSE["air_density"]), 3),
            _bool_text(point.value(SENSE["iec_validation_specific_extreme_turbulence"])),
            "-" if ic is None else _quantize(1.0 + 0.15 * ic, 3),
            "-" if ic is None else _quantize(ic, 3),
        ]
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row=row, column=column, value=value)
            if column in (13, 25):
                cell.number_format = "@"

    workbook.create_sheet("Sheet1")
    return workbook


def build_iec_workbook(wrp: expander.WrpFile, ctx: ExportContext) -> Workbook:
    try:
        norm = _wrp_iec_norm(wrp)
    except ExportError:
        if ctx.iec.norm is None:
            raise
        norm = int(ctx.iec.norm)
    if norm == 0:
        # 0 不是「2.0/3.1/4.0 之外的版本」，而是「IEC 没有计算」（综合按 --compute-iec 0
        # 建的）。此时 Ed3.1 布局只会产出一张空表；先给可执行的结论，而不是让
        # 「context norm 3 vs 0」的冲突消息把真正原因藏起来。
        raise ExportError(
            f"{wrp.path}: WRP DataSense 10 (IECEdition)=0 表示该综合没有计算 IEC"
            "（发送时用了 --compute-iec 0），不能生成 IEC 总结工作簿；"
            "要 IEC 总结请把综合改成 --compute-iec 1 重算，或本次不请求 iec 产物")
    if ctx.iec.norm is not None and int(ctx.iec.norm) != norm:
        raise ExportError(
            f"{wrp.path}: context IEC norm {ctx.iec.norm} conflicts with WRP DataSense 10 ({norm})"
        )
    if norm != 3:
        return _build_iec31(wrp, ctx)
    all_points = _points(wrp)
    points = [point for point in all_points if point.is_turbine]
    if not points:
        raise ExportError(f"{wrp.path}: no wind turbines for the IEC workbook")
    speeds = _iec_speeds(wrp, ctx)

    workbook = Workbook()
    style.set_workbook_default_font(workbook)
    workbook.remove(workbook.active)

    for name, sense, scale_by_speed in IEC_LOAD_SHEETS:
        sheet = workbook.create_sheet(name)
        c1 = sheet.cell(row=1, column=1, value="风速（米/秒）")
        c1.font = style.FONT_DEFAULT
        c1.alignment = style.ALIGN_VCENTER
        for column, point in enumerate(points, start=2):
            hc = sheet.cell(row=1, column=column, value=point.label)
            hc.font = style.FONT_DEFAULT
            hc.alignment = style.ALIGN_VCENTER
        for row, speed in enumerate(speeds, start=2):
            sc = sheet.cell(row=row, column=1, value=speed)
            sc.font = style.FONT_DEFAULT
            sc.alignment = style.ALIGN_VCENTER
            for column, point in enumerate(points, start=2):
                value = point.value(sense, -1.0, float(speed))
                if value is None:
                    continue
                if scale_by_speed:
                    value *= speed
                # IEC load sheets use Math.Round on the double value; the 7-digit
                # Single pre-round used by the matrix writer would shift 31 ties.
                vc = sheet.cell(row=row, column=column, value=_quantize(value, 3))
                vc.font = style.FONT_DEFAULT
                vc.alignment = style.ALIGN_VCENTER

    sheet = workbook.create_sheet("风机 - Ed. 4")
    _write_iec_turbine_sheet(sheet, points, all_points, ctx)
    workbook.create_sheet("Sheet1")
    return workbook


# --------------------------------------------------------------------------
# Export entry point
# --------------------------------------------------------------------------


def export_case(
    wrp: expander.WrpFile,
    ctx: ExportContext,
    out_dir: str | Path,
    name: str,
    *,
    include_iec: bool = True,
) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    synthesis_path = out / f"{name}.xlsx"
    iec_path = out / f"{name}_IEC.xlsx"

    paths = {"synthesis": synthesis_path}
    build_synthesis_workbook(wrp, ctx).save(synthesis_path)
    if include_iec:
        paths["iec"] = iec_path
        build_iec_workbook(wrp, ctx).save(iec_path)
    return paths


# --------------------------------------------------------------------------
# Cell-by-cell reconciliation
# --------------------------------------------------------------------------


@dataclass
class SheetDiff:
    sheet: str
    cells: int = 0
    matched: int = 0
    boundary: int = 0
    mismatched: int = 0
    missing: int = 0
    examples: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sheet": self.sheet,
            "cells": self.cells,
            "matched": self.matched,
            "boundary": self.boundary,
            "mismatched": self.mismatched,
            "missing": self.missing,
            "examples": self.examples,
        }


def _decimals(value: float) -> int:
    """Decimals used by the displayed value, e.g. 2.309 -> 3, 0.31 -> 2."""

    text = repr(float(value))
    if "e" in text or "E" in text:
        return 12
    return len(text.split(".", 1)[1].rstrip("0")) if "." in text else 0


def _within_tick(expected: float, actual: float) -> bool:
    """True when the two values differ by at most one unit of the displayed digit."""

    tick = 10.0 ** -_decimals(expected)
    return abs(float(expected) - float(actual)) <= tick * (1.0 + 1e-9)


def _compare_cell(expected: Any, actual: Any, tolerance: float, digits: int | None) -> bool:
    if expected is None or actual is None:
        return expected is None and actual is None
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        if digits is not None:
            return _quantize(float(expected), digits) == _quantize(float(actual), digits)
        return abs(float(expected) - float(actual)) <= tolerance
    return str(expected) == str(actual)


def reconcile_workbooks(
    expected_path: str | Path,
    actual_path: str | Path,
    *,
    tolerance: float = 1e-9,
    digits: int | None = None,
    max_examples: int = 25,
) -> dict[str, Any]:
    """Compare two workbooks cell by cell.

    ``missing`` counts cells the generated book leaves empty because the value is not
    derivable from the ``.wrp`` (a context gap, reported separately from a mismatch).
    """

    expected = load_workbook(expected_path, data_only=True)
    actual = load_workbook(actual_path, data_only=True)
    sheets: list[SheetDiff] = []
    sheet_names = list(expected.sheetnames)
    missing_sheets = [name for name in sheet_names if name not in actual.sheetnames]
    extra_sheets = [name for name in actual.sheetnames if name not in sheet_names]

    for name in sheet_names:
        diff = SheetDiff(sheet=name)
        if name not in actual.sheetnames:
            diff.missing = expected[name].max_row * expected[name].max_column
            sheets.append(diff)
            continue
        gold_sheet, out_sheet = expected[name], actual[name]
        rows = max(gold_sheet.max_row, out_sheet.max_row)
        columns = max(gold_sheet.max_column, out_sheet.max_column)
        for row in range(1, rows + 1):
            for column in range(1, columns + 1):
                gold = gold_sheet.cell(row=row, column=column).value
                made = out_sheet.cell(row=row, column=column).value
                diff.cells += 1
                if gold is None and made is None:
                    diff.matched += 1
                    continue
                if made is None and gold is not None:
                    diff.missing += 1
                    if len(diff.examples) < max_examples:
                        diff.examples.append({
                            "cell": f"{get_column_letter(column)}{row}",
                            "kind": "missing",
                            "expected": gold,
                        })
                    continue
                if _compare_cell(gold, made, tolerance, digits):
                    diff.matched += 1
                    continue
                if (
                    digits is None
                    and isinstance(gold, (int, float))
                    and isinstance(made, (int, float))
                    and _within_tick(gold, made)
                ):
                    diff.boundary += 1
                    if len(diff.examples) < max_examples:
                        diff.examples.append({
                            "cell": f"{get_column_letter(column)}{row}",
                            "kind": "boundary",
                            "expected": gold,
                            "actual": made,
                        })
                    continue
                diff.mismatched += 1
                if len(diff.examples) < max_examples:
                    diff.examples.append({
                        "cell": f"{get_column_letter(column)}{row}",
                        "kind": "mismatch",
                        "expected": gold,
                        "actual": made,
                    })
        sheets.append(diff)

    totals = {
        "cells": sum(item.cells for item in sheets),
        "matched": sum(item.matched for item in sheets),
        "boundary": sum(item.boundary for item in sheets),
        "mismatched": sum(item.mismatched for item in sheets),
        "missing": sum(item.missing for item in sheets),
    }
    total = totals["cells"] or 1
    return {
        "expected": str(expected_path),
        "actual": str(actual_path),
        "sheets": [item.as_dict() for item in sheets],
        "missing_sheets": missing_sheets,
        "extra_sheets": extra_sheets,
        "totals": totals,
        "match_rate": round(totals["matched"] / total, 6),
        "display_equivalence": round(
            (totals["matched"] + totals["boundary"]) / total, 6
        ),
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export MUP .wrp results to data-equivalent xlsx workbooks (P1)."
    )
    source = parser.add_argument_group("source")
    source.add_argument("--wrp", help="path to a synthesis .wrp")
    source.add_argument("--case", help="CaseGUID or site label (with --synthesis)")
    source.add_argument("--synthesis", type=int, help="synthesis index")
    source.add_argument("--vault", help="MUP local_* Vault root")
    parser.add_argument("--out-dir", required=True, help="directory for the workbooks")
    parser.add_argument("--name", help="output basename (default: <wrp stem>)")
    parser.add_argument("--context", help="project metadata JSON (see module docstring)")
    parser.add_argument("--gold-s2", help="reference 17-sheet workbook for reconciliation")
    parser.add_argument("--gold-iec", help="reference IEC workbook for reconciliation")
    parser.add_argument("--report", help="write the reconciliation summary as JSON")
    parser.add_argument("--tolerance", type=float, default=1e-9)
    parser.add_argument("--digits", type=int, help="compare after rounding both sides")
    return parser


def _resolve_wrp(args: argparse.Namespace) -> Path:
    if args.wrp:
        return Path(args.wrp)
    if args.case or args.synthesis is not None or args.vault:
        return expander.discover_wrp(
            case=args.case, synthesis=args.synthesis, vault=args.vault
        )
    raise ExportError("one of --wrp, --case or --vault is required")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        wrp_path = _resolve_wrp(args)
        wrp = expander.open_wrp(wrp_path)
        ctx = ExportContext.load(args.context)
        if ctx.synthesis is None:
            match = _SYNTHESIS_RE.search(wrp_path.name)
            if match:
                ctx.synthesis = int(match.group(1))
        name = args.name or wrp_path.stem
        paths = export_case(wrp, ctx, args.out_dir, name)
    except (ExportError, expander.MatrixExpandError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"synthesis: {paths['synthesis']}")
    print(f"iec:       {paths['iec']}")

    report: dict[str, Any] = {"wrp": str(wrp_path), "outputs": {k: str(v) for k, v in paths.items()}}
    status = 0
    for key, gold in (("synthesis", args.gold_s2), ("iec", args.gold_iec)):
        if not gold:
            continue
        result = reconcile_workbooks(
            gold, paths[key], tolerance=args.tolerance, digits=args.digits
        )
        report[key] = result
        totals = result["totals"]
        print(
            f"reconcile {key}: {totals['matched']}/{totals['cells']} exact, "
            f"{totals['boundary']} display-boundary, {totals['mismatched']} mismatch, "
            f"{totals['missing']} missing, "
            f"equivalence={result['display_equivalence']:.6f}"
        )
        if totals["mismatched"]:
            status = 1
    if args.report:
        Path(args.report).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"report:    {args.report}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
