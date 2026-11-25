# encoding: utf-8
"""MUP 机型库的**只读**扫描与检索（WTType / WTTypeVersion / WTTypeCurve.Version）。

解决的问题
----------
MUP GUI 的「风机类型」列表里，一个机型下可选哪些**性能曲线版本**，真相在
`dbo.WTTypeCurve.Version`（IL 证据，见 `mup_turbine_import` 模块头）：
`GetAvailableVersions(wttId)` 从功率曲线的 Version 去重，`GetPowerCurves/GetThrustCurves`
按 `curve.Version == version` 过滤。`WTTypeVersion` 只是版本元数据表，**没有曲线引用列**。

因此本模块的扫描结果是「机型 → 版本（含实际曲线条数/密度）」两级视图：
  · `curve_rows`/`densities` 来自曲线侧（MUP 真正会用的那侧）；
  · `version_row` 标记该版本是否有 WTTypeVersion 元数据行；
  · 只有版本行、没有曲线行的「伪版本」会被显式标出来（`has_curves=False`），
    它们在选择后进 MUP 会得到 0 条曲线，不能当可用版本。

本模块只做 `SELECT`，不读 blob、不建对象、不写库。写库仍由
`mup_turbine_import --on-existing add-version/replace` 负责；「直接选用」的存在性判定
委托给 `mup_turbine_import.build_existing_reference_plan`（单一口径 owner）。
"""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from typing import Any, Optional

import mup_environment_library as mel
import mup_turbine_import as turbine_io
import mup_weather_import as mw

__all__ = [
    "TurbineVersion",
    "TurbineEntry",
    "scan",
    "search",
    "resolve",
    "version_labels",
    "main",
]


def _text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.upper() == "NULL" else text


def _float(value: Any, default: float = 0.0) -> float:
    text = _text(value)
    if not text:
        return default
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


@dataclass
class TurbineVersion:
    """一个性能曲线版本（曲线侧事实 + 版本行存在性）。"""
    name: str
    id: str = ""                 # WTTypeVersion.Id（没有版本行时为空）
    curve_rows: int = 0          # 功率曲线行数（MUP 版本选择的真值侧）
    thrust_rows: int = 0
    densities: list[float] = field(default_factory=list)
    has_curve_rows: bool = False
    has_version_row: bool = False

    @property
    def has_curves(self) -> bool:
        """两侧齐备（版本行 + 功率/推力曲线）才算 MUP 可用版本。"""
        return bool(self.has_version_row and self.curve_rows > 0 and self.thrust_rows > 0)

    def label(self) -> str:
        parts = [self.name or "（空版本名）"]
        if self.curve_rows or self.thrust_rows:
            parts.append("功率 {} / 推力 {} 条".format(self.curve_rows, self.thrust_rows))
            if self.densities:
                parts.append("密度 {}".format("、".join(
                    "{:g}".format(value) for value in self.densities)))
        else:
            parts.append("无曲线")
        if not self.has_version_row:
            parts.append("缺版本元数据行")
        return " · ".join(parts)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "id": self.id,
            "curve_rows": int(self.curve_rows),
            "thrust_rows": int(self.thrust_rows),
            "densities": [float(value) for value in self.densities],
            "has_curve_rows": bool(self.has_curve_rows),
            "has_version_row": bool(self.has_version_row),
            "has_curves": self.has_curves,
            "label": self.label(),
        }


@dataclass
class TurbineEntry:
    """库内一个风机类型（WTType）+ 它的版本列表。"""
    id: str
    name: str
    turbine_model: str = ""
    description: str = ""
    rotor_diameter: float = 0.0
    rated_power_mw: float = 0.0
    power_coll_id: str = ""
    thrust_coll_id: str = ""
    versions: list[TurbineVersion] = field(default_factory=list)
    source_db: str = ""

    def usable_versions(self) -> list[TurbineVersion]:
        return [version for version in self.versions if version.has_curves]

    def label(self) -> str:
        bits = [self.name or self.id]
        if self.turbine_model and self.turbine_model != self.name:
            bits.append(self.turbine_model)
        if self.rated_power_mw:
            bits.append("{:g} MW".format(self.rated_power_mw))
        if self.rotor_diameter:
            bits.append("D{:g}".format(self.rotor_diameter))
        usable = len(self.usable_versions())
        bits.append("{} 个可用版本".format(usable) if usable
                    else "无可选版本（缺曲线/元数据）")
        return " · ".join(bits)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "turbine_model": self.turbine_model,
            "description": self.description,
            "rotor_diameter": float(self.rotor_diameter),
            "rated_power_mw": float(self.rated_power_mw),
            "power_coll_id": self.power_coll_id,
            "thrust_coll_id": self.thrust_coll_id,
            "source_db": self.source_db,
            "version_count": len(self.versions),
            "usable_version_count": len(self.usable_versions()),
            "versions": [version.to_dict() for version in self.versions],
            "label": self.label(),
        }


def _version_rows(db: str, wttype_id: str) -> list[dict]:
    rows = mw._query_rows(
        db, "SELECT Name, Id FROM dbo.WTTypeVersion WHERE WTType_Id="
            + turbine_io._sql_literal(wttype_id) + " ORDER BY Name, Id;")
    return [{"name": _text(row[0]), "id": _text(row[1])} for row in rows if len(row) >= 2]


def _curve_facts(db: str, power_coll: str, thrust_coll: str
                 ) -> tuple[dict[str, int], dict[str, int], dict[str, list[float]]]:
    """(功率集合 Version→行数, 推力集合 Version→行数, 两集合 Version→密度列表)。

    一条 SQL 取行数、一条取密度（都按 `Version` 分组）；Version 走 UTF-16LE hex
    通道，避免用户文本里的 `|` 把 sqlcmd 的列拆错（同 mup_turbine_import 口径）。
    """
    collections = [item for item in (power_coll, thrust_coll) if item]
    if not collections:
        return {}, {}, {}
    in_list = ",".join(turbine_io._sql_literal(item) for item in collections)
    expr = turbine_io._version_hex_expr("Version")
    counts_rows = mw._query_rows(
        db, "SELECT WTTypeCurveCollection_Id, {expr}, COUNT(*) FROM dbo.WTTypeCurve "
            "WHERE WTTypeCurveCollection_Id IN ({ids}) "
            "GROUP BY WTTypeCurveCollection_Id, {expr};".format(expr=expr, ids=in_list))
    density_rows = mw._query_rows(
        db, "SELECT WTTypeCurveCollection_Id, {expr}, "
            "CONVERT(varchar(40), CAST(AirDensity AS decimal(18,6))) "
            "FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN ({ids}) "
            "GROUP BY WTTypeCurveCollection_Id, {expr}, AirDensity;".format(
                expr=expr, ids=in_list))
    power: dict[str, int] = {}
    thrust: dict[str, int] = {}
    densities: dict[str, list[float]] = {}
    for row in counts_rows:
        row = list(row) + [""] * (3 - len(row))
        collection = _text(row[0])
        version = turbine_io._hex_to_text(row[1])
        try:
            count = int(row[2])
        except (TypeError, ValueError):
            continue
        target = power if collection == power_coll else thrust
        target[version] = target.get(version, 0) + count
    for row in density_rows:
        row = list(row) + [""] * (3 - len(row))
        version = turbine_io._hex_to_text(row[1])
        try:
            value = float(row[2])
        except (TypeError, ValueError):
            continue
        bucket = densities.setdefault(version, [])
        if value not in bucket:
            bucket.append(value)
    for values in densities.values():
        values.sort()
    return power, thrust, densities


def scan(db: str) -> turbine_io.ImportResult:
    """扫描机型库（只读）：`data["entries"]` = [TurbineEntry]（序 = 名称/Id）。"""
    if not str(db or "").strip():
        return turbine_io.ImportResult(False, turbine_io.ImportCode.INPUT, "目标库不能为空")
    try:
        rows = mw._query_rows(
            db,
            "SELECT t.Id, {name}, ISNULL(t.TurbineModel,''), {desc}, "
            "ISNULL(t.PowerCurves_Id,''), ISNULL(t.ThrustCurves_Id,''), "
            "d.RotorDiameter, d.RatedPower "
            "FROM dbo.WTType t LEFT JOIN dbo.WTTypeDesign d ON d.Id = t.Design_Id "
            "ORDER BY {name}, t.Id;".format(
                name=mel.sql_text_expr("t.Name"),
                desc=mel.sql_text_expr("t.Description")))
    except Exception as exc:  # noqa: BLE001 —— 统一转错误代数
        return turbine_io.ImportResult(
            False, turbine_io.ImportCode.DB_GUARD,
            "无法读取 {}.dbo.WTType: {}".format(db, exc))
    entries: list[TurbineEntry] = []
    for row in rows:
        row = list(row) + [""] * (8 - len(row))
        entry = TurbineEntry(
            id=_text(row[0]), name=_text(row[1]),
            turbine_model=_text(row[2]), description=_text(row[3]),
            power_coll_id=_text(row[4]), thrust_coll_id=_text(row[5]),
            rotor_diameter=_float(row[6]), rated_power_mw=_float(row[7]),
            source_db=str(db))
        try:
            version_rows = _version_rows(db, entry.id)
            power, thrust, densities = _curve_facts(
                db, entry.power_coll_id, entry.thrust_coll_id)
        except Exception as exc:  # noqa: BLE001 —— 单机型读失败如实上报，不静默编造
            return turbine_io.ImportResult(
                False, turbine_io.ImportCode.DB_GUARD,
                "无法读取机型「{}」的版本/曲线事实: {}".format(entry.name, exc),
                data={"entries": [item.to_dict() for item in entries]})
        row_by_name = {item["name"]: item for item in version_rows}
        names: list[str] = []
        for name in (list(power.keys()) + list(thrust.keys()) + list(row_by_name.keys())):
            if name not in names:
                names.append(name)
        for name in sorted(names):
            entry.versions.append(TurbineVersion(
                name=name,
                id=(row_by_name.get(name) or {}).get("id", ""),
                curve_rows=int(power.get(name, 0)),
                thrust_rows=int(thrust.get(name, 0)),
                densities=list(densities.get(name) or []),
                has_curve_rows=bool(power.get(name) or thrust.get(name)),
                has_version_row=name in row_by_name))
        entries.append(entry)
    return turbine_io.ImportResult(
        True, turbine_io.ImportCode.OK,
        "机型库扫描完成：{} 个机型".format(len(entries)),
        data={"db": str(db), "entries": entries,
              "entry_count": len(entries),
              "version_count": sum(len(item.versions) for item in entries)})


def search(entries: list[TurbineEntry], query: str) -> list[TurbineEntry]:
    """机型检索：名称/型号/描述的大小写不敏感子串；空查询 = 全部（保序）。"""
    needle = str(query or "").strip().casefold()
    if not needle:
        return list(entries or [])
    hits = []
    for entry in entries or []:
        haystack = " ".join([entry.name, entry.turbine_model, entry.description])
        if needle in haystack.casefold():
            hits.append(entry)
    return hits


def version_labels(entry: TurbineEntry) -> list[str]:
    """二级列表要显示的版本标签（含可用/伪版本标注）。"""
    labels = []
    for version in entry.versions:
        suffix = "" if version.has_curves else "（不可用）"
        labels.append(version.label() + suffix)
    return labels


def resolve(db: str, type_ref: str, version_ref: str,
            type_id: Optional[str] = None,
            version_id: Optional[str] = None) -> turbine_io.ImportResult:
    """「直接选用」的只读校验：委托写者的两侧一致判定（单一口径 owner）。"""
    return turbine_io.build_existing_reference_plan(
        db, type_ref, version_ref, type_id=type_id, version_id=version_id)


# --- CLI（只读；给人工核查/Launcher 预览调试用）------------------------------
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="扫描 MUP 机型库（WTType / WTTypeVersion / WTTypeCurve.Version，只读）")
    parser.add_argument("--db", required=True, help="目标数据库名（只读）")
    parser.add_argument("--query", help="机型名/型号子串检索（大小写不敏感）")
    parser.add_argument("--verify-type", help="校验「直接选用」的机型名")
    parser.add_argument("--verify-version", help="校验「直接选用」的版本名")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.verify_type:
        result = resolve(args.db, args.verify_type, args.verify_version or "")
        if args.json:
            print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
        else:
            print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        return result.exit_code()
    scanned = scan(args.db)
    if not scanned.ok:
        payload = {"ok": False, "code": scanned.code, "message": scanned.message}
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json
              else "[FAIL] {} {}".format(scanned.code, scanned.message))
        return 2
    entries = search(scanned.data["entries"], args.query or "")
    if args.json:
        print(json.dumps({"ok": True, "db": scanned.data["db"],
                          "count": len(entries),
                          "entries": [entry.to_dict() for entry in entries]},
                         ensure_ascii=False, indent=2, default=str))
    else:
        print("[OK] {} 个机型（{}）".format(len(entries), scanned.data["db"]))
        for entry in entries:
            print("  " + entry.label())
            for label in version_labels(entry):
                print("      - " + label)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())