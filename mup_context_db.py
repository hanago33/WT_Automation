"""Build the P1 Excel ``ExportContext`` from MUP LocalDB.

The .wrp does not carry project-level metadata (site name, projection, turbine
model/version, IEC certification, coordinates in lon/lat).  This module reads the
read-only LocalDB and emits the same JSON accepted by
``mup_excel_export_p1.ExportContext.load``.

Only fields present in LocalDB are invented from DB rows; everything else is
either a documented default or must be supplied through ``overrides``.  Missing
values are listed in ``missing`` instead of being silently guessed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import mup_sql

__all__ = [
    "ContextDBError",
    "ContextBuild",
    "build_context",
    "inverse_transverse_mercator",
    "projected_to_geographic",
    "DEFAULT_SQLCMD",
    "DEFAULT_DATABASE",
    "DEFAULT_DB_NAME",
]

DEFAULT_SQLCMD = mup_sql.DEFAULT_SQLCMD


def _default_server() -> str:
    return mup_sql.sql_server()


def _default_db_name() -> str:
    return mup_sql.default_db_name()


def __getattr__(name: str) -> Any:
    if name == "DEFAULT_DATABASE":
        return _default_server()
    if name == "DEFAULT_DB_NAME":
        return _default_db_name()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# WTTypeCertification.CertificationNorm -> IEC workbook edition.
IEC_EDITIONS = {1: "2.0", 2: "3.1", 3: "4.0"}


class ContextDBError(RuntimeError):
    """LocalDB read failed or returned an unusable row."""


@dataclass
class ContextBuild:
    data: dict[str, Any]
    missing: list[str] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"context": self.data, "missing": self.missing, "diagnostics": self.diagnostics}


def _quote(value: str) -> str:
    return str(value).replace("'", "''")


def _parse_rows(text: str) -> list[list[str]]:
    """读通道行切分（sqlcmd 无表头、| 分隔；空行丢弃、单元格去空白）。"""
    rows: list[list[str]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        rows.append([part.strip() for part in line.split("|")])
    return rows


def _query(sql: str, database: str | None = None) -> list[list[str]]:
    db = database if database is not None else _default_db_name()
    # 底层执行统一走 mup_sql.run_sql（P1-8 唯一 owner）：后端选择/argv/凭据全部
    # 由 mup_sql 决定，本模块只保留 SQL 拼装与 ContextDBError 包装契约。
    try:
        # 只读探针：连接级瞬时失败可安全重试（2026-12-03 内网 sqlcmd failed 事故）。
        ok, out, err = mup_sql.run_sql(db, "SET NOCOUNT ON; " + sql, timeout=20,
                                       read_only=True)
    except RuntimeError as exc:
        raise ContextDBError(
            f"SQL 配置/凭据错误（MUP_SQL_PASSWORD_FILE 或 MUP_SQLCMD 配置非法）: {exc}"
        ) from exc
    if not ok:
        raise ContextDBError(f"sqlcmd failed: {err or out}")
    # 解码语义已随执行上收 mup_sql（UTF-8 优先、GB18030 回退），此处只做行切分。
    return _parse_rows(out)


def _query_many(statements: list[str], database: str | None = None) -> list[list[list[str]]]:
    """批量只读查询：一次子进程跑完多条，返回逐条行表（顺序与入参一致）。

    与 `_query` 同一契约（同一解码、同一行切分、同一 20s 超时），只是把多条
    SELECT 合并到一次 sqlcmd 启动。任一条失败整批抛 ContextDBError——调用方回退
    逐条执行，绝不把「没跑到」当成空结果（空结果在探针里是「对象不存在」）。
    """
    if not statements:
        return []
    db = database if database is not None else _default_db_name()
    try:
        ok, outs, err = mup_sql.run_sql_many(
            db, ["SET NOCOUNT ON; " + str(sql) for sql in statements], timeout=20)
    except RuntimeError as exc:
        raise ContextDBError(
            f"SQL 配置/凭据错误（MUP_SQL_PASSWORD_FILE 或 MUP_SQLCMD 配置非法）: {exc}"
        ) from exc
    if not ok:
        raise ContextDBError(f"sqlcmd failed: {err or '批量查询未完成'}")
    return [_parse_rows(out) for out in outs]


def _float(value: str | None) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def inverse_transverse_mercator(
    x: float,
    y: float,
    central_meridian: float,
    false_easting: float,
    semi_major: float,
    inverse_flattening: float,
    scale_factor: float = 1.0,
) -> tuple[float, float]:
    """Inverse Transverse Mercator (Snyder), accurate to <0.1 m for this use."""

    f = 1.0 / inverse_flattening
    e2 = f * (2.0 - f)
    ep2 = e2 / (1.0 - e2)
    x -= false_easting
    m = y / scale_factor
    mu = m / (semi_major * (1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256))
    e1 = (1 - math.sqrt(1 - e2)) / (1 + math.sqrt(1 - e2))
    phi1 = (
        mu
        + (3 * e1 / 2 - 27 * e1 ** 3 / 32) * math.sin(2 * mu)
        + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * math.sin(4 * mu)
        + (151 * e1 ** 3 / 96) * math.sin(6 * mu)
        + (1097 * e1 ** 4 / 512) * math.sin(8 * mu)
    )
    c1 = ep2 * math.cos(phi1) ** 2
    t1 = math.tan(phi1) ** 2
    n1 = semi_major / math.sqrt(1 - e2 * math.sin(phi1) ** 2)
    r1 = semi_major * (1 - e2) / (1 - e2 * math.sin(phi1) ** 2) ** 1.5
    d = x / (n1 * scale_factor)
    phi = phi1 - (n1 * math.tan(phi1) / r1) * (
        d ** 2 / 2
        - (5 + 3 * t1 + 10 * c1 - 4 * c1 ** 2 - 9 * ep2) * d ** 4 / 24
        + (61 + 90 * t1 + 298 * c1 + 45 * t1 ** 2 - 252 * ep2 - 3 * c1 ** 2) * d ** 6 / 720
    )
    lam = math.radians(central_meridian) + (
        d
        - (1 + 2 * t1 + c1) * d ** 3 / 6
        + (5 - 2 * c1 + 28 * t1 - 3 * c1 ** 2 + 8 * ep2 + 24 * t1 ** 2) * d ** 5 / 120
    ) / math.cos(phi1)
    return math.degrees(lam), math.degrees(phi)


def projected_to_geographic(wkt: str, x: float, y: float) -> tuple[float, float] | None:
    """站点投影坐标 → (经度, 纬度)；WKT 不是可反算的 Transverse_Mercator 时返回 None。

    WKT 的解析（PARAMETER/SPHEROID 抽取）与反算只在这里做一次：元素经纬度、CFD 参数
    快照的 NSParameters_rlat 都从这一个入口取结果，不再各自解析一份 WKT。
    """
    parameters = _projection_parameters(wkt or "")
    if parameters is None:
        return None
    return inverse_transverse_mercator(
        float(x),
        float(y),
        parameters["central_meridian"],
        parameters["false_easting"],
        parameters["semi_major"],
        parameters["inverse_flattening"],
        parameters["scale_factor"],
    )


def _projection_parameters(wkt: str) -> dict[str, float] | None:
    if "Transverse_Mercator" not in wkt:
        return None
    def number(name: str) -> float | None:
        match = re.search(rf'PARAMETER\["{name}",\s*([-+0-9.eE]+)\]', wkt)
        return float(match.group(1)) if match else None

    spheroid = re.search(r'SPHEROID\["[^"]+",\s*([0-9.]+),\s*([0-9.]+)', wkt)
    if not spheroid:
        return None
    return {
        "central_meridian": number("central_meridian") or 0.0,
        "false_easting": number("false_easting") or 0.0,
        "scale_factor": number("scale_factor") or 1.0,
        "semi_major": float(spheroid.group(1)),
        "inverse_flattening": float(spheroid.group(2)),
    }


def _projection_name(wkt: str) -> str | None:
    match = re.match(r'\s*PROJCS\["([^"]+)"', wkt)
    return match.group(1) if match else None


def _iec_class(speed_class: str, turbulence_class: str) -> str | None:
    speed = {"1": "A", "2": "B", "3": "C"}.get(str(speed_class))
    turbulence = {"1": "I", "2": "II", "3": "III"}.get(str(turbulence_class))
    if speed and turbulence:
        return turbulence + speed
    return None


_CLIMATOLOGY_TYPES: dict[str, str] = {
    "MTDClimatologyMast": "测风塔",
    "Mast": "测风塔",
    "MTDClimatologyLidar": "激光雷达",
    "Lidar": "激光雷达",
    "MTDClimatologyMeso": "中尺度",
    "Meso": "中尺度",
    "MTDClimatologyMultiMeso": "多点中尺度",
    "MultiMeso": "多点中尺度",
}


def _safe_optional_query(sql: str, database: str | None = None) -> list[list[str]]:
    """Query optional MUPDB metadata tables; tolerate mocked or older DB schemas."""
    try:
        return _query(sql, database)
    except ContextDBError:
        return []


def _clim_type_label(discriminator: str) -> str:
    text = str(discriminator or "").strip()
    if text in _CLIMATOLOGY_TYPES:
        return _CLIMATOLOGY_TYPES[text]
    for key, label in _CLIMATOLOGY_TYPES.items():
        if key in text:
            return label
    return "测风塔"


def _deep_merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def build_context(
    case: str,
    synthesis: int,
    overrides: dict[str, Any] | None = None,
    database: str | None = None,
) -> ContextBuild:
    case = str(case).strip()
    synthesis = int(synthesis)
    db = database if database is not None else _default_db_name()
    missing: list[str] = []

    site_rows = _query(
        f"""
        SELECT s.Id, s.Name, ISNULL(s.Description, ''), s.Projection,
               w.Id, w.SynthesisNumber, c.Id
        FROM dbo.WRAAnalysis w
        JOIN dbo.ComputationObject co ON co.Id = w.ComputationObject_Id
        JOIN dbo.Cases c ON c.Id = co.Parent_Id
        JOIN dbo.Sites s ON s.Id = c.Parent_Id
        WHERE w.SynthesisNumber = {synthesis}
          AND (c.Id = '{_quote(case)}' OR s.Name = '{_quote(case)}')
        """,
        db,
    )
    if not site_rows:
        raise ContextDBError(f"no LocalDB case/site for case={case!r} synthesis={synthesis}")
    site_id, site_name, site_description, wkt, wra_id = (
        site_rows[0][0], site_rows[0][1], site_rows[0][2], site_rows[0][3], site_rows[0][4]
    )

    wra_meta_rows = _safe_optional_query(
        f"""
        SELECT ISNULL(w.Name, ''), ISNULL(w.Description, ''),
               ISNULL(CAST(w.ReferenceClimatology_Id AS nvarchar(64)), ''),
               p.IEC_IECTurbulenceMethod, p.Global_ComputeCurtailment,
               p.Climatology_ReferenceAirDensity, p.Climatology_ReferenceAirDensityAltitude
        FROM [dbo].[WRAAnalysis] w
        LEFT JOIN [dbo].[WRAAnalysisParameters] p ON p.WRAAnalysis_Id = w.Id
        WHERE w.Id = '{_quote(wra_id)}'
        """,
        db,
    )
    wra_name: str | None = None
    ref_clim_cfg_id = ""
    iec_turb_method: int | None = None
    compute_curtailment = False
    ref_density = 1.225
    ref_density_alt = "0 m"
    if wra_meta_rows and len(wra_meta_rows[0]) >= 3:
        wra_name = wra_meta_rows[0][0].strip() or None
        wra_desc = wra_meta_rows[0][1].strip()
        if wra_desc and wra_desc.upper() != "NULL":
            site_description = wra_desc
        ref_clim_cfg_id = wra_meta_rows[0][2].strip()
        if len(wra_meta_rows[0]) >= 5:
            tm = _float(wra_meta_rows[0][3])
            iec_turb_method = int(round(tm)) if tm is not None else None
            cc = _float(wra_meta_rows[0][4])
            compute_curtailment = bool(int(round(cc))) if cc is not None else False
        if len(wra_meta_rows[0]) >= 7:
            rd = _float(wra_meta_rows[0][5])
            if rd is not None and rd > 0:
                ref_density = rd
            ra = _float(wra_meta_rows[0][6])
            if ra is not None:
                ref_density_alt = f"{ra:g} m"

    element_rows = _query(
        f"""
        SELECT e.Id, e.Label, e.Discriminator, e.Point_X, e.Point_Y, e.Point_HZ
        FROM dbo.WRAAnalysisElements wae
        JOIN dbo.Elements e ON e.Id = wae.Element_Id
        WHERE wae.WRAAnalysis_Id = '{_quote(wra_id)}'
        ORDER BY e.Label
        """,
        db,
    )
    if not element_rows:
        raise ContextDBError(f"no elements for site {site_name!r}")

    type_rows = _query(
        f"""
        SELECT e.Label, ISNULL(t.Name, ''), ISNULL(t.Version, ''),
               t.TurbulenceIntensity, ISNULL(t.Certification_Id, '')
        FROM dbo.WRAAnalysisElements wae
        JOIN dbo.Elements e ON e.Id = wae.Element_Id
        LEFT JOIN dbo.WRAWTType t ON t.Id = wae.WindTurbineType_Id
        WHERE wae.WRAAnalysis_Id = '{_quote(wra_id)}'
        """,
        db,
    )
    types = {row[0]: row for row in type_rows if len(row) >= 5}

    design_rows = _safe_optional_query(
        f"""
        SELECT e.Label, d.CutInSpeed, d.CutOutSpeed, d.RotorDiameter
        FROM [dbo].[WRAAnalysisElements] wae
        JOIN [dbo].[Elements] e ON e.Id = wae.Element_Id
        JOIN [dbo].[WRAWTType] t ON t.Id = wae.WindTurbineType_Id
        JOIN [dbo].[WTTypeDesign] d ON d.Id = t.Design_Id
        WHERE wae.WRAAnalysis_Id = '{_quote(wra_id)}'
        """,
        db,
    )
    designs = {row[0]: row for row in design_rows if len(row) >= 4}

    clim_rows = _safe_optional_query(
        f"""
        SELECT CAST(wac.Id AS nvarchar(64)), e.Label, ISNULL(c.Name, ''),
               ISNULL(c.Discriminator, ''), wac.SelectedHeight, e.Point_HZ
        FROM [dbo].[WRAAnalysis_ClimatologyConfiguration] link
        JOIN [dbo].[WRAAnalysisClimatologyConfiguration] wac
          ON wac.Id = link.WRAAnalysisClimatologyConfiguration_Id
        JOIN [dbo].[Elements] e ON e.Id = wac.Element_Id
        LEFT JOIN [dbo].[Climatologies] c ON c.Id = wac.Climatology_Id
        WHERE link.WRAAnalysis_Id = '{_quote(wra_id)}'
        ORDER BY e.Label
        """,
        db,
    )

    cfd_rows = _safe_optional_query(
        f"""
        SELECT TOP 1 f.Stability
        FROM [dbo].[WRAAnalysis_CFDs] link
        JOIN [dbo].[ComputationObject] co ON co.Id = link.CFD_Id
        JOIN [dbo].[CFD] f ON f.Id = co.CFD_Id
        WHERE link.WRAAnalysis_Id = '{_quote(wra_id)}'
        ORDER BY f.Direction, f.Stability
        """,
        db,
    )
    cfd_stability = int(round(_float(cfd_rows[0][0]))) if cfd_rows and _float(cfd_rows[0][0]) is not None else None

    certification_id = next(
        (row[4] for row in types.values() if len(row) >= 5 and row[4]),
        "",
    )
    cert_rows = (
        _query(
            f"""
            SELECT CertificationNorm, WohlerExponent, SpeedClass, TurbulenceClass,
                   Iref, Vref, MaximumWindShearExponent, MinimumWindShearExponent,
                   MaximumInflowAngle, MaximumAirDensity
            FROM dbo.WTTypeCertification
            WHERE Id = '{_quote(certification_id)}'
            """,
            db,
        )
        if certification_id else []
    )
    cert = cert_rows[0] if cert_rows else []

    projection = _projection_name(wkt) or wkt or None
    parameters = _projection_parameters(wkt or "")
    if parameters is None:
        missing.append("projection: unsupported or missing Transverse_Mercator WKT")

    turbines: dict[str, Any] = {}
    masts: list[tuple[str, float | None]] = []
    cut_ins: list[float] = []
    cut_outs: list[float] = []
    for element in element_rows:
        if len(element) < 6:
            continue
        _id, label, discriminator, px, py, pz = element[:6]
        if "Mast" in discriminator:
            masts.append((label, _float(pz)))
            longitude = latitude = None
            x, y = _float(px), _float(py)
            if x is not None and y is not None:
                geo = projected_to_geographic(wkt or "", x, y)
                if geo is not None:
                    longitude, latitude = round(geo[0], 6), round(geo[1], 6)
            turbines[label] = {"longitude": longitude, "latitude": latitude}
            continue
        if "WindTurbine" not in discriminator:
            continue
        type_row = types.get(label, ["", "", "", "", ""])
        longitude = latitude = None
        x, y = _float(px), _float(py)
        if x is not None and y is not None:
            geo = projected_to_geographic(wkt or "", x, y)
            if geo is not None:
                longitude, latitude = round(geo[0], 6), round(geo[1], 6)
        if longitude is None:
            missing.append(f"turbines.{label}.longitude")
            missing.append(f"turbines.{label}.latitude")
        trust = "默认 (all=1)"
        design_row = designs.get(label)
        cut_in = _float(design_row[1]) if design_row else None
        cut_out = _float(design_row[2]) if design_row else None
        rotor_diam = _float(design_row[3]) if design_row else None
        if cut_in is not None:
            cut_ins.append(cut_in)
        if cut_out is not None:
            cut_outs.append(cut_out)
        t_entry: dict[str, Any] = {
            "model": type_row[1] or None,
            "version": type_row[2] or None,
            "turbulence_class": "未指定" if (_float(type_row[3]) or 0) < 0 else str(type_row[3] or ""),
            "power_curve_ref": "轮毂高度",
            "longitude": longitude,
            "latitude": latitude,
            "trust": trust,
        }
        if cut_in is not None:
            t_entry["cut_in_speed"] = cut_in
        if cut_out is not None:
            t_entry["cut_out_speed"] = cut_out
        if rotor_diam is not None:
            t_entry["rotor_diameter"] = rotor_diam
        turbines[label] = t_entry

    climatologies: list[dict[str, Any]] = []
    if clim_rows:
        ordered_clims = sorted(
            clim_rows,
            key=lambda r: (0 if ref_clim_cfg_id and r[0].strip().lower() == ref_clim_cfg_id.lower() else 1, r[1]),
        )
        for crow in ordered_clims:
            _cid, c_elem, c_obj, c_disc, c_sel_h, c_pt_h = crow[:6]
            h_val = _float(c_sel_h) if _float(c_sel_h) is not None else _float(c_pt_h)
            climatologies.append(
                {
                    "element": c_elem or None,
                    "object_name": c_obj or c_elem or None,
                    "clim_type": _clim_type_label(c_disc),
                    "height": f"{h_val:g} m" if h_val is not None else None,
                    "is_multi_meso": "MultiMeso" in (c_disc or ""),
                }
            )
    elif masts:
        for m_lbl, m_hz in masts:
            climatologies.append(
                {
                    "element": m_lbl,
                    "object_name": m_lbl,
                    "clim_type": "测风塔",
                    "height": f"{m_hz:g} m" if m_hz is not None else None,
                    "is_multi_meso": False,
                }
            )

    mast_label = climatologies[0]["element"] if climatologies else (masts[0][0] if masts else None)
    mast_obj = climatologies[0]["object_name"] if climatologies else mast_label
    # 高度以气象配置的 SelectedHeight 为准（复核 P1-3：DEMO 金样 80 m，
    # 元素 Point_HZ 是 90 m；旧写法在单塔项目会写出错误的表头高度）。
    mast_height_text = (
        climatologies[0]["height"]
        if climatologies and climatologies[0].get("height")
        else (f"{masts[0][1]:g} m" if masts and masts[0][1] is not None else None)
    )
    mast_type_text = climatologies[0]["clim_type"] if climatologies else ("测风塔" if mast_label else None)

    speed_class = cert[2] if len(cert) > 2 else ""
    turbulence_class = cert[3] if len(cert) > 3 else ""
    edition = IEC_EDITIONS.get(int(_float(cert[0]) or 0)) if cert else None
    iec_class = _iec_class(speed_class, turbulence_class)
    iref = _float(cert[4]) if len(cert) > 4 else None
    wohler = _float(cert[1]) if len(cert) > 1 else None
    max_inflow = _float(cert[8]) if len(cert) > 8 else None
    max_density = _float(cert[9]) if len(cert) > 9 else None
    if not iec_class:
        missing.append("iec.iec_class")
    if iref is None:
        missing.append("iec.iref")
    if wohler is None:
        missing.append("iec.wohler")
    if edition is None:
        missing.append("iec.edition")

    ref_mast_iec = "组合" if len(climatologies) > 1 else "默认"
    data: dict[str, Any] = {
        "case_name": site_name,
        "synthesis": synthesis,
        "wra_name": wra_name,
        "description": site_description or "-",
        "projection": projection,
        "reference_density": ref_density,
        "reference_density_at": ref_density_alt,
        "weighting": "距离平方",
        "met_mast_label": mast_label,
        "met_mast_object": mast_obj,
        "met_mast_type": mast_type_text,
        "met_mast_height": mast_height_text,
        "climatologies": climatologies,
        "wake_enabled": True,
        "compute_curtailment": compute_curtailment,
        "turbines": turbines,
        "iec": {
            "iec_class": iec_class,
            "iref": iref,
            "wohler": wohler,
            "reference_mast": ref_mast_iec,
            "edition": edition,
            "cct_class": "NotComplex",
            "air_density": 1.225,
            "min_shear": 0.05,
            "max_shear": 0.25,
            "maximum_inflow_angle": max_inflow,
            "maximum_air_density": max_density,
            "ed3_min_shear": _float(cert[7]) if len(cert) > 7 else None,
            "ed3_max_shear": _float(cert[6]) if len(cert) > 6 else None,
            "norm": int(round(_float(cert[0]) or 0)) if cert else None,
            "speed_min": int(min(cut_ins)) if cut_ins else 2,
            "speed_max": int(max(cut_outs)) if cut_outs else 23,
        },
    }
    if cfd_stability is not None:
        data["cfd_stability"] = cfd_stability
    if overrides:
        data = _deep_merge(data, overrides)
        if "climatologies" not in overrides and data.get("climatologies"):
            first_clim = dict(data["climatologies"][0])
            if "met_mast_label" in overrides:
                first_clim["element"] = data["met_mast_label"]
            if "met_mast_object" in overrides:
                first_clim["object_name"] = data["met_mast_object"]
            if "met_mast_type" in overrides:
                first_clim["clim_type"] = data["met_mast_type"]
            if "met_mast_height" in overrides:
                first_clim["height"] = data["met_mast_height"]
            data["climatologies"][0] = first_clim

    diagnostics = {
        "site_id": site_id,
        "site_name": site_name,
        "wra_id": wra_id,
        "certification_id": certification_id or None,
        "turbines": len(turbines),
        "mast": mast_label,
        "projection_supported": parameters is not None,
    }
    return ContextBuild(data=data, missing=missing, diagnostics=diagnostics)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build P1 Excel context from MUP LocalDB")
    parser.add_argument("--case", required=True, help="CaseGUID or site name")
    parser.add_argument("--synthesis", type=int, required=True)
    parser.add_argument("--overrides", help="JSON with fields LocalDB cannot supply")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    overrides = json.loads(Path(args.overrides).read_text(encoding="utf-8")) if args.overrides else None
    try:
        build = build_context(args.case, args.synthesis, overrides)
    except ContextDBError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2
    Path(args.out).write_text(json.dumps(build.data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] wrote {args.out}")
    if build.missing:
        print("missing: " + ", ".join(build.missing))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
