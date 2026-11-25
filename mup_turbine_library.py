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
    """一个性能曲线版本（曲线侧事实 + 版本行存在性）。

    `type` 是 WTTypeVersion.Type（0=性能曲线版本、1=噪声版本）：噪声版本只做展示，
    不能当性能曲线版本选用（MUP 性能版本选择按功率曲线 Version 过滤）。
    """
    name: str
    id: str = ""                 # WTTypeVersion.Id（没有版本行时为空）
    type: int = 0                # WTTypeVersion.Type（0=性能、1=噪声；缺行按 0）
    curve_rows: int = 0          # 功率曲线行数（MUP 版本选择的真值侧）
    thrust_rows: int = 0
    densities: list[float] = field(default_factory=list)
    has_curve_rows: bool = False
    has_version_row: bool = False

    @property
    def is_noise(self) -> bool:
        return int(self.type or 0) == 1

    @property
    def has_curves(self) -> bool:
        """两侧齐备（性能版本行 + 功率/推力曲线）才算 MUP 可用版本。"""
        return bool(not self.is_noise and self.has_version_row
                    and self.curve_rows > 0 and self.thrust_rows > 0)

    def label(self) -> str:
        parts = [self.name or "（空版本名）"]
        if self.is_noise:
            parts.append("噪声版本（不参与性能曲线选择）")
            if self.has_curve_rows:
                parts.append("曲线侧同名存在，数据不一致")
            return " · ".join(parts)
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
            "type": int(self.type or 0),
            "is_noise": self.is_noise,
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

    def noise_versions(self) -> list[TurbineVersion]:
        return [version for version in self.versions if version.is_noise]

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
        noise = len(self.noise_versions())
        if noise:
            bits.append("另有 {} 个噪声版本".format(noise))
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
            "noise_version_count": len(self.noise_versions()),
            "versions": [version.to_dict() for version in self.versions],
            "label": self.label(),
        }


def _version_rows_all(db: str) -> dict[str, list[dict]]:
    """一次取全部机型的版本行：WTType_Id → [{"name","id","type"}]（含 Type）。

    噪声版本（Type=1）也读出来但只用于展示；Type 解释复用写者
    `mup_turbine_import._version_row_type`（单一口径）。
    """
    rows = mw._query_rows(
        db, "SELECT WTType_Id, Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion "
            "ORDER BY WTType_Id, Name, Id;")
    out: dict[str, list[dict]] = {}
    for row in rows:
        row = list(row) + [""] * (4 - len(row))
        out.setdefault(_text(row[0]), []).append({
            "name": _text(row[1]), "id": _text(row[2]),
            "type": turbine_io.version_row_type(row[3])})
    return out


def _curve_facts_batch(db: str, collection_ids: list[str]
                       ) -> dict[str, dict[str, tuple[int, list[float]]]]:
    """一次取全部目标集合的曲线事实：collection → Version → (行数, 密度列表)。

    Version 走 UTF-16LE hex 通道（同 mup_turbine_import 口径），避免用户文本里的
    `|` 把 sqlcmd 的列拆错；按 density 分组后用 COUNT(*) 累加行数并收集密度。
    """
    collections = sorted({item for item in collection_ids if item})
    if not collections:
        return {}
    in_list = ",".join(turbine_io._sql_literal(item) for item in collections)
    expr = turbine_io._version_hex_expr("Version")
    rows = mw._query_rows(
        db, "SELECT WTTypeCurveCollection_Id, {expr}, COUNT(*), "
            "CONVERT(varchar(40), CAST(AirDensity AS decimal(18,6))) "
            "FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN ({ids}) "
            "GROUP BY WTTypeCurveCollection_Id, {expr}, AirDensity;".format(
                expr=expr, ids=in_list))
    facts: dict[str, dict[str, tuple[int, list[float]]]] = {}
    for row in rows:
        row = list(row) + [""] * (4 - len(row))
        collection = _text(row[0])
        version = turbine_io._hex_to_text(row[1])
        try:
            count = int(row[2])
        except (TypeError, ValueError):
            raise RuntimeError("曲线行数分组列形状不符: {}".format(row))
        previous = (facts.get(collection) or {}).get(version)
        total = count + (previous[0] if previous else 0)
        densities = previous[1] if previous else []
        try:
            value = float(row[3])
        except (TypeError, ValueError):
            value = None
        if value is not None and value not in densities:
            densities.append(value)
        facts.setdefault(collection, {})[version] = (total, densities)
    for versions in facts.values():
        for _version, (_count, densities) in versions.items():
            densities.sort()
    return facts


def scan(db: str) -> turbine_io.ImportResult:
    """扫描机型库（只读）：`data["entries"]` = [TurbineEntry]（序 = 名称/Id）。

    固定 3 条 SQL（机型 / 全部版本行 / 全部功率+推力曲线分组），不按机型 N+1。
    """
    if not str(db or "").strip():
        return turbine_io.ImportResult(False, turbine_io.ImportCode.INPUT, "目标库不能为空")
    db_name = str(db)
    try:
        rows = mw._query_rows(
            db_name,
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
            "无法读取 {}.dbo.WTType: {}".format(db_name, exc))
    entries: list[TurbineEntry] = []
    for row in rows:
        row = list(row) + [""] * (8 - len(row))
        entries.append(TurbineEntry(
            id=_text(row[0]), name=_text(row[1]),
            turbine_model=_text(row[2]), description=_text(row[3]),
            power_coll_id=_text(row[4]), thrust_coll_id=_text(row[5]),
            rotor_diameter=_float(row[6]), rated_power_mw=_float(row[7]),
            source_db=db_name))
    if not entries:
        return turbine_io.ImportResult(
            True, turbine_io.ImportCode.OK, "机型库扫描完成：0 个机型",
            data={"db": db_name, "entries": [], "entry_count": 0, "version_count": 0})
    try:
        versions_by_type = _version_rows_all(db_name)
        curve_facts = _curve_facts_batch(
            db_name, [item for entry in entries
                      for item in (entry.power_coll_id, entry.thrust_coll_id)])
    except Exception as exc:  # noqa: BLE001 —— 版本/曲线事实读失败如实上报，不静默编造
        return turbine_io.ImportResult(
            False, turbine_io.ImportCode.DB_GUARD,
            "无法读取机型版本/曲线事实: {}".format(exc),
            data={"entries": [item.to_dict() for item in entries]})
    for entry in entries:
        power = curve_facts.get(entry.power_coll_id) or {}
        thrust = curve_facts.get(entry.thrust_coll_id) or {}
        row_by_name: dict[str, dict] = {}
        for item in versions_by_type.get(entry.id) or []:
            key = str(item.get("name") or "")
            previous = row_by_name.get(key)
            # 同名 Type=0/Type=1 并存时，性能行代表版本，噪声行只作展示标注。
            if previous is None or (previous.get("type") == 1 and item.get("type") == 0):
                row_by_name[key] = item
        names: list[str] = []
        for name in (list(power.keys()) + list(thrust.keys()) + list(row_by_name.keys())):
            if name not in names:
                names.append(name)
        for name in sorted(names):
            row = row_by_name.get(name) or {}
            densities = sorted({value for source in (power, thrust)
                                for value in ((source.get(name) or (0, []))[1])})
            entry.versions.append(TurbineVersion(
                name=name,
                id=str(row.get("id") or ""),
                type=int(row.get("type") or 0),
                curve_rows=int((power.get(name) or (0, []))[0]),
                thrust_rows=int((thrust.get(name) or (0, []))[0]),
                densities=densities,
                has_curve_rows=bool(power.get(name) or thrust.get(name)),
                has_version_row=name in row_by_name))
    return turbine_io.ImportResult(
        True, turbine_io.ImportCode.OK,
        "机型库扫描完成：{} 个机型".format(len(entries)),
        data={"db": db_name, "entries": entries,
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
    """二级列表要显示的版本标签（噪声版本/伪版本各自标注）。"""
    labels = []
    for version in entry.versions:
        if version.is_noise:
            labels.append(version.label() + "（不可选用）")
        elif version.has_curves:
            labels.append(version.label())
        else:
            labels.append(version.label() + "（不可用）")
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