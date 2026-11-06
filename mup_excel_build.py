# encoding: utf-8
"""Excel 驱动建站 P0：薄编排层 mup_excel_build.py（全链脱 GUI 的入口）。

定位（2026-11-05 config-form survey §3.2①②③⑤ + zcode 蓝图 §3.2/§3.3）
--------------------------------------------------------------
用户给一份多 sheet Excel，本模块解析 → 校验 → **按序调既有 9 接口 CLI** →
每步用 chain_manifest 的 readyProbe/outputProbe 做就绪闸 → 汇总 manifest。

三条铁律（编排器自身的红线，先于各接口闸门）：
  · **零自写 SQL**：编排器对库的全部访问只有 `mup_section_readiness` 的只读探针
    （SELECT COUNT(*)，探针 owner 语义不变）；其余一切读写都发生在被调接口内部。
    本模块不 import sqlcmd 封装、不拼任何业务 SQL。
  · **生产库硬拒**：`--db` 命中生产库 MUPLocalDb（大小写不敏感）一律拒绝，连
    dry-run 也拒（规划用途请对副本库做）；`--apply` 还要求库名落在
    *_verify/_test/_sandbox 白名单。守卫函数复用 mup_weather_import 的
    is_prod_db / apply_ok（mup_site_import 同款引用），不改语义、不放宽。
  · **不触发计算**：argv 组装面只覆盖各接口「建对象/挂载」参数；`--danger-write-prod`
    与任何发送计算面不存在于本模块。synthesis 固定走 --seed（表单直建首种子，
    建对象不发送；同 case 无既有综合时按接口自身的 D1 边界 fail-closed）。

失败语义（survey §3.3：不做跨接口总事务）：
  任一步预检/接口退出码/写后探针失败 → 立即停链，manifest 落盘（含每步
  rollback.sql 路径与探针结果）。回滚 = 各接口自己的分段 rollback.sql 由人工按
  manifest 逆序执行；编排器不假装原子，也不替接口回滚。

sheet→接口 1:1 映射（列名 = 各接口 argparse 名，减少转译层）：
  project   → mup_project_import    （project 板块：dbo.Projects 单行工程容器；
                                     P3-3 板块归属裁定，串最前）
  site      → mup_site_import       （project 板块：Sites+Cases+Configurations）
  terrain   → mup_terrain_import    （--mount-stream 站点挂载 或 --tif 全局库）
  weather   → mup_weather_import    （tim/tim-from/TI/TISD）
  turbine   → mup_turbine_import    （.wtg → blob → 12 行）
  element   → mup_element_import    （mast/turbine/result，按调用参数分组合并）
  mapping   → mup_mapping_import    （Quad_* 绘图；manifest 无独立板块，探针直用）
  cfd       → mup_cfd_import        （CFD 对象+参数快照；绝不发送计算）
  synthesis → mup_synthesis_import  （--seed 首种子表单直建）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

import mup_section_readiness as sr
from mup_weather_import import apply_ok, is_prod_db  # 生产库/白名单守卫的唯一口径

BASE_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = BASE_DIR / "chain_manifest.json"

# 编排序 = survey §3.3 v1+v2 顺序；None = manifest 无独立板块（mapping），
# 探针名直接取 PROBES 键（owner 仍是 mup_section_readiness，不新增抽象）。
CHAIN: list[tuple[str, Optional[str], str]] = [
    # (sheet, manifest 板块键(或 None), 该步写后 outputProbe 探针名)
    # P3-3 板块归属裁定：Projects 行（工程容器）与 Sites/Cases 行是同一 GUI「创建一个
    # 新建模」会话里的两件独立库事——project 步串最前先建容器，site 步照旧建站点。
    ("project", "project", "project_rows"),
    ("site", "project", "site_case_rows"),
    ("terrain", "terrain", "terrain_geodata_rows"),
    ("weather", "weather", "weather_climatology_rows"),
    ("turbine", "turbine", "turbine_type_rows"),
    ("element", "element", "element_point_rows"),
    ("mapping", None, "mapping_element_rows"),
    ("cfd", "cfd", "cfd_object_rows"),
    ("synthesis", "comprehensive", "synthesis_seed_rows"),
]

SHEET_ORDER = [item[0] for item in CHAIN]

# Excel 里不允许出现的列名：这些面只归命令行/编排器控制。
RESERVED_COLUMNS = {"db", "apply", "json", "out-dir", "dry-run",
                    "danger-write-prod", "vault-root", "mup-dir"}

EXIT_OK = 0
EXIT_INPUT = 2      # Excel 解析/校验失败、生产库拒绝、无数据行
EXIT_CHAIN = 3      # 预检或某一步失败（停链）


# --- sheet schema（列名 = argparse 名；type: str/int/float/bool/path/enum） ----

def _col(ctype: str, required: bool = False, choices: Optional[tuple] = None,
         note: str = "") -> dict:
    return {"type": ctype, "required": required, "choices": choices, "note": note}


PROJECT_COLUMNS = {
    "name": _col("str", required=True,
                 note="工程名（dbo.Projects.Name，无唯一约束；同名默认拒，replace 仅限副本库）"),
    "access-level": _col("enum", choices=("public", "group", "private"),
                         note="0/1/2 枚举语义未经 GUI 验证（见 mup_project_import 文档）"),
    "latitude": _col("float"), "longitude": _col("float"),
    "replace": _col("bool", note="副本库内删除同名工程后重建"),
}

SITE_COLUMNS = {
    "name": _col("str", required=True, note="站点名（site/terrain/element/... 各 sheet 的 site 列都按它引用）"),
    "description": _col("str"),
    "case-name": _col("str", note="缺省 WT（与接口默认一致）"),
    "access-level": _col("enum", choices=("public", "group", "private")),
    "center-x": _col("float"), "center-y": _col("float"), "radius": _col("float"),
    "wkt-file": _col("path"),
    "replace": _col("bool", note="副本库内删除同名站点后重建"),
}

TERRAIN_COLUMNS = {
    "site": _col("str", note="挂载目标站点名；--mount-stream 行必填"),
    "mount-stream": _col("str", note="OGC 地形流目录名（NASADEM30m / oro:NASADEM / SRTM30m / SRTM90m_Meteodyn）"),
    "tif": _col("path", note="GeoTIFF 路径（全局库模式；与 mount-stream 二选一）"),
    "terrain-name": _col("str"), "target-epsg": _col("int"),
    "access-level": _col("int", choices=(0, 1, 2), note="仅 tif 模式（terrain 接口口径=整数）"),
    "description": _col("str"), "footprint-json": _col("path"),
    "mount-site": _col("bool", note="仅 tif+site：站点缺地形骨架行时同事务自建"),
    "case": _col("str"), "replace": _col("bool"), "require-peer": _col("bool"),
    "wkt-file": _col("path"), "center-x": _col("float"), "center-y": _col("float"),
    "allow-projection-overwrite": _col("bool"),
}

WEATHER_COLUMNS = {
    "name": _col("str", required=True, note="气象对象名；建议与 element sheet 的 mast label 同名（自动风向纽带）"),
    "tim": _col("path"), "tim-from": _col("str"),
    "source-db": _col("str", note="--tim-from 的源库（只读）；缺省=--db 本身，不读生产库"),
    "ti": _col("path"), "tisd": _col("path"),
    "height": _col("float", required=True), "lat": _col("float", required=True),
    "lon": _col("float", required=True), "elev": _col("float"),
    "access-level": _col("enum", choices=("public", "group", "private")),
    "owner-id": _col("str"), "require-freq": _col("bool"),
}

TURBINE_COLUMNS = {
    "wtg": _col("path", required=True), "name": _col("str", required=True),
    "version-name": _col("str", required=True),
    "model": _col("str"), "country": _col("str"), "description": _col("str"),
    "cost-by-kw": _col("float"), "currency": _col("str"),
    "blades": _col("int"), "power-control": _col("int"),
    "cert-norm": _col("int"), "wohler-exponent": _col("int"),
    "speed-class": _col("int"), "turbulence-class": _col("int"),
    "access-level": _col("int", choices=(0, 1, 2)),
    "air-density": _col("float"), "hub-height": _col("float"), "elevation": _col("float"),
    "golden-power": _col("path"), "golden-thrust": _col("path"),
}

ELEMENT_COLUMNS = {
    "kind": _col("enum", required=True, choices=("mast", "turbine", "result"),
                 note="决定进 --mast / --turbine / --result"),
    "label": _col("str", required=True),
    "x": _col("float", required=True), "y": _col("float", required=True),
    "z": _col("float", required=True, note="高度 m"),
    "site": _col("str"), "case": _col("str"), "config": _col("str"),
    "vp-hmin": _col("float"), "vp-hmax": _col("float"), "vp-step": _col("float"),
    "referential": _col("str"),
    "allow-unverified-result-point": _col("bool", note="kind=result 必须为 true（结果点判别值未经 MUP 验收）"),
}

MAPPING_COLUMNS = {
    "site": _col("str"),
    "nw-x": _col("float"), "nw-y": _col("float"),
    "se-x": _col("float"), "se-y": _col("float"),
    "x-min": _col("float"), "x-max": _col("float"),
    "y-min": _col("float"), "y-max": _col("float"),
    "height": _col("float"), "step": _col("float"), "label": _col("str"),
    "hz-coord-type": _col("int"), "config-name": _col("str"),
    "no-link": _col("bool"), "allow-no-reference-element": _col("bool"),
}

CFD_COLUMNS = {
    "site": _col("str"), "case": _col("str"),
    "directions": _col("str", note="如 0,22.5,45（或留空 + climatology 自动解析）"),
    "climatology": _col("str", note="气象对象名（不在 weather sheet 时只告警，接口自会兜底）"),
    "stability": _col("int", note="0-9，越界只告警（判据不在接口 argparse 面）"),
    "convergence-threshold": _col("str"), "min-h-res": _col("str"), "min-v-res": _col("str"),
    "exp-coef-h": _col("str"), "iterations": _col("str"), "threads": _col("str"),
    "convergence-monitoring": _col("str"),
    "auto-cvg": _col("enum", choices=("true", "false")),
    "force-all-iteration": _col("enum", choices=("true", "false")),
    "meso-micro-coupling": _col("str"),
    "turbulence-model": _col("str", note="KL/KEPS，其它值只告警"),
    "set": _col("str", note="k=v 对，分号分隔（如 kl_nfirst=10;kl_ratiomax=100）"),
    "atlas": _col("bool"), "allow-unverified-atlas": _col("bool"),
    "atlas-nb-micro-x": _col("int"), "atlas-nb-micro-y": _col("int"),
    "template-cfd": _col("str"), "job-priority": _col("str"),
    "allow-no-mapping": _col("bool"), "allow-missing-environment": _col("bool"),
    "allow-no-element": _col("bool"),
}

SYNTHESIS_COLUMNS = {
    "site": _col("str"), "case": _col("str"), "name": _col("str"), "description": _col("str"),
    "seed": _col("bool", note="true=表单直建首种子（--seed）；留空/false=必须给 clone-from"),
    "clone-from": _col("str"),
    "configuration": _col("str"), "stability": _col("int"),
    "density": _col("float"), "altitude": _col("float"), "sector-step": _col("float"),
    "height": _col("float"),
    "use-turbulence": _col("bool"), "compute-profiles": _col("bool"),
    "compute-wake": _col("bool"), "compute-curtailment": _col("bool"),
    "compute-temporal": _col("bool"),
    "compute-iec": _col("int", choices=(0, 1)),
    "compute-extreme-wind": _col("int", choices=(0, 1)),
    "reference-climatology": _col("str", note="--seed 必填"),
    "reference-element": _col("str"), "computation-id-from": _col("str"),
    "large-park-z0": _col("float"), "extreme-wind-reference": _col("str"),
    "wind-turbine-type": _col("str"),
}

SHEET_COLUMNS: dict[str, dict[str, dict]] = {
    "project": PROJECT_COLUMNS, "site": SITE_COLUMNS, "terrain": TERRAIN_COLUMNS,
    "weather": WEATHER_COLUMNS, "turbine": TURBINE_COLUMNS, "element": ELEMENT_COLUMNS,
    "mapping": MAPPING_COLUMNS, "cfd": CFD_COLUMNS, "synthesis": SYNTHESIS_COLUMNS,
}

BOOL_TRUE = {"true", "1", "yes", "y", "是"}
BOOL_FALSE = {"false", "0", "no", "n", "否"}


class BuildError(Exception):
    """fail-closed 输入错误（schema/校验/守卫），退出码 2。"""


# --- 解析 --------------------------------------------------------------------

def _norm_header(text: Any) -> str:
    """表头归一：去空白、小写、下划线→连字符（access_level ≡ access-level）。"""
    return str(text or "").strip().lower().replace("_", "-")


def _cell_str(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"none", "null"} else text


def _coerce(column: str, spec: dict, raw: Any, where: str) -> Any:
    """单格取值 + 类型转换；空值返回 None（走接口默认）。非法即抛 BuildError。"""
    if spec["type"] == "bool":
        text = _cell_str(raw).lower()
        if not text:
            return None
        if text in BOOL_TRUE:
            return True
        if text in BOOL_FALSE:
            return False
        raise BuildError("{} 列「{}」不是布尔（接受 true/false/1/0/是/否）: {!r}".format(
            where, column, raw))
    text = _cell_str(raw)
    if not text:
        if spec["required"]:
            raise BuildError("{} 必填列「{}」为空".format(where, column))
        return None
    if spec["type"] == "str":
        return text
    if spec["type"] == "enum":
        value = text.lower()
        if value not in spec["choices"]:
            raise BuildError("{} 列「{}」取值 {!r} 不在允许集合 {}".format(
                where, column, text, list(spec["choices"])))
        return value
    if spec["type"] == "int":
        try:
            value = int(float(text))
        except ValueError:
            raise BuildError("{} 列「{}」不是整数: {!r}".format(where, column, raw))
        if spec["choices"] and value not in spec["choices"]:
            raise BuildError("{} 列「{}」取值 {!r} 不在允许集合 {}".format(
                where, column, value, list(spec["choices"])))
        return value
    if spec["type"] == "float":
        try:
            return float(text)
        except ValueError:
            raise BuildError("{} 列「{}」不是数值: {!r}".format(where, column, raw))
    if spec["type"] == "path":
        return text
    raise BuildError("schema 内部错误：未知列类型 {}".format(spec["type"]))


def _resolve_path(raw: str, base_dirs: list[Path]) -> Path:
    """相对路径按 base_dirs（Excel 目录 → 仓库根）还原成**绝对路径**。

    必须绝对化：被调接口的子进程（weather 的 PowerShell/C# 宿主）按各自工作目录
    解析相对路径，编排器传相对路径会把歧义传染给下游。
    """
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    for base in base_dirs:
        resolved = base / candidate
        if resolved.exists():
            return resolved.resolve()
    return (base_dirs[-1] / candidate).resolve()


def parse_workbook(excel_path: Path) -> tuple[dict[str, list[dict]], list[str], list[Path]]:
    """读 workbook → (tables, warnings, base_dirs)。

    只认 9 个已知 sheet 名；表头行归一后与 SHEET_COLUMNS 对齐，数据行转成
    {列名: 值, _row: 行号}。相对路径列后续按 base_dirs（Excel 目录 → 仓库根）还原。
    """
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - 环境缺依赖
        raise BuildError("需要 openpyxl（requirements.txt 已含）：{}".format(exc))
    try:
        book = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
    except Exception as exc:
        raise BuildError("无法读取 Excel {}: {}".format(excel_path, exc))

    base_dirs = [excel_path.resolve().parent, BASE_DIR]
    tables: dict[str, list[dict]] = {name: [] for name in SHEET_ORDER}
    warnings: list[str] = []
    for sheet_name in book.sheetnames:
        target = _norm_header(sheet_name)
        if target not in SHEET_COLUMNS:
            warnings.append("忽略未知 sheet「{}」".format(sheet_name))
            continue
        known = SHEET_COLUMNS[target]
        raw_rows = [list(r) for r in book[sheet_name].iter_rows(values_only=True)
                    if r is not None and any(v is not None and str(v).strip() != ""
                                             for v in r)]
        if not raw_rows:
            continue
        headers = [_norm_header(v) for v in raw_rows[0]]
        for column in [h for h in headers if h in RESERVED_COLUMNS]:
            warnings.append("sheet「{}」列「{}」由命令行控制，Excel 不接受（已忽略）"
                            .format(sheet_name, column))
        for column in [h for h in headers if h and h not in known
                       and h not in RESERVED_COLUMNS]:
            warnings.append("sheet「{}」未知列「{}」（可能是拼写笔误，已忽略）"
                            .format(sheet_name, column))
        for index, raw in enumerate(raw_rows[1:], start=2):
            row: dict[str, Any] = {"_row": index}
            for column, value in zip(headers, raw):
                if column in known and column not in RESERVED_COLUMNS:
                    try:
                        row[column] = _coerce(column, known[column], value,
                                              "sheet「{}」第 {} 行".format(sheet_name, index))
                    except BuildError as exc:
                        # 单格错误收集进行内（validate_tables 统一上抛），不中断解析——
                        # 一次报全所有行列问题，而不是首个即停。
                        row.setdefault("_errors", []).append(str(exc))
            tables[target].append(row)
    book.close()
    return tables, warnings, base_dirs


# --- 校验 --------------------------------------------------------------------

def _fmt_num(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _resolve_check_path(column: str, raw: Any, row: dict, base_dirs: list[Path],
                        errors: list[str], where: str) -> None:
    """path 列存在性硬校验（文件本体是输入材料，缺了后面接口也必失败）。"""
    path = _resolve_path(str(raw), base_dirs)
    if not path.is_file():
        errors.append("{} 列「{}」文件不存在: {}（相对路径按 Excel 目录/仓库根还原）"
                      .format(where, column, path))


def validate_tables(tables: dict[str, list[dict]], base_dirs: list[Path],
                    query_rows: Optional[Callable] = None,
                    db: Optional[str] = None) -> tuple[list[dict], list[str]]:
    """静态校验 + 跨 sheet 依赖检查（chain_manifest dependsOn 语义的 Excel 侧）。

    返回 (errors, warnings)。依赖规则：site 列引用的名字不在 site sheet →
    谑 site_case_rows 只读探针；探针 missing → 拦截，unknown → 告警。
    """
    errors: list[str] = []
    warnings: list[str] = []
    # 解析期收集的单格错误（类型/必填/枚举）先上抛，再做行级/跨 sheet 校验。
    for sheet_rows in tables.values():
        for row in sheet_rows:
            for message in row.get("_errors") or ():
                errors.append(message)
    site_names = [row.get("name") for row in tables.get("site", []) if row.get("name")]
    default_site = site_names[0] if len(site_names) == 1 else None

    def _probe_site(name: str) -> str:
        """site_case_rows 探针 → ready/missing/unknown（无读通道时 unknown）。"""
        if query_rows is None or not db:
            return "unknown"
        results = sr.run_probe(query_rows, db, "site_case_rows", name)
        return results[0]["status"] if results else "unknown"

    # --- 逐 sheet 行内校验 ---
    for row in tables.get("project", []):
        where = "project 第 {} 行".format(row["_row"])
        if row.get("latitude") is not None and not -90 <= row["latitude"] <= 90:
            errors.append("{} latitude 超出 [-90,90]（接口同款硬约束）".format(where))
        if row.get("longitude") is not None and not -180 <= row["longitude"] <= 180:
            errors.append("{} longitude 超出 [-180,180]（接口同款硬约束）".format(where))

    for row in tables.get("site", []):
        where = "site 第 {} 行".format(row["_row"])
        if row.get("wkt-file"):
            _resolve_check_path("wkt-file", row["wkt-file"], row, base_dirs, errors, where)

    terrain_rows = tables.get("terrain", [])
    for row in terrain_rows:
        where = "terrain 第 {} 行".format(row["_row"])
        has_stream = bool(row.get("mount-stream"))
        has_tif = bool(row.get("tif"))
        if has_stream == has_tif:
            errors.append("{} --mount-stream 与 --tif 必须二选一".format(where))
            continue
        if has_stream and not row.get("site") and not default_site:
            errors.append("{} mount-stream 模式需要 site 列（site sheet 非单站点时不可省）".format(where))
        if has_stream and row.get("access-level") is not None:
            warnings.append("{} mount-stream 模式不支持 access-level 列（已忽略）".format(where))
        if has_tif:
            _resolve_check_path("tif", row["tif"], row, base_dirs, errors, where)
            if row.get("footprint-json"):
                _resolve_check_path("footprint-json", row["footprint-json"], row,
                                    base_dirs, errors, where)
            if row.get("mount-site") and not (row.get("site") or default_site):
                errors.append("{} tif+mount-site 需要 site 列".format(where))

    weather_rows = tables.get("weather", [])
    for row in weather_rows:
        where = "weather 第 {} 行".format(row["_row"])
        sources = [bool(row.get(key)) for key in ("tim", "tim-from", "ti", "tisd")]
        if not any(sources):
            errors.append("{} 至少提供 tim / tim-from / ti / tisd 之一（接口硬约束）".format(where))
        for key in ("tim", "ti", "tisd"):
            if row.get(key):
                _resolve_check_path(key, row[key], row, base_dirs, errors, where)
        if row.get("height") is not None and row["height"] <= 0:
            errors.append("{} height 必须为正数".format(where))
        if row.get("lat") is not None and not -90 <= row["lat"] <= 90:
            errors.append("{} lat 超出 [-90,90]".format(where))
        if row.get("lon") is not None and not -180 <= row["lon"] <= 180:
            errors.append("{} lon 超出 [-180,180]".format(where))
        if row.get("source-db") and is_prod_db(row["source-db"]):
            warnings.append("{} source-db 指向生产库：只读反查 .tim 属接口既有能力，"
                            "确认这是显式意图（编排器不会写它）".format(where))

    turbine_names: list[str] = []
    for row in tables.get("turbine", []):
        where = "turbine 第 {} 行".format(row["_row"])
        _resolve_check_path("wtg", row.get("wtg"), row, base_dirs, errors, where)
        if row.get("golden-power"):
            _resolve_check_path("golden-power", row["golden-power"], row, base_dirs, errors, where)
        if row.get("golden-thrust"):
            _resolve_check_path("golden-thrust", row["golden-thrust"], row, base_dirs, errors, where)
        if row.get("name"):
            turbine_names.append(row["name"])

    for row in tables.get("element", []):
        where = "element 第 {} 行".format(row["_row"])
        if row.get("kind") == "result" and not row.get("allow-unverified-result-point"):
            errors.append("{} kind=result 需要 allow-unverified-result-point=true"
                          "（结果点判别值 MTDElementPoint 属推断，显式确认后才可写）".format(where))

    for row in tables.get("mapping", []):
        where = "mapping 第 {} 行".format(row["_row"])
        corner = [row.get(k) is not None for k in ("nw-x", "nw-y", "se-x", "se-y")]
        bounds = [row.get(k) is not None for k in ("x-min", "x-max", "y-min", "y-max")]
        if any(corner) and any(bounds):
            errors.append("{} 角点式与范围式只能二选一".format(where))
        if not all(corner) and not all(bounds):
            errors.append("{} 角点式（nw/se 各 2 列）或范围式（min/max 各 2 列）必须给全一组".format(where))

    for row in tables.get("cfd", []):
        where = "cfd 第 {} 行".format(row["_row"])
        if row.get("stability") is not None and not 0 <= row["stability"] <= 9:
            warnings.append("{} stability={} 越出 ThermalStability 0-9（不硬拦，接口自会兜底）"
                            .format(where, row["stability"]))
        if row.get("turbulence-model") and str(row["turbulence-model"]).upper() \
                not in ("KL", "KEPS"):
            warnings.append("{} turbulence-model={!r} 不在 KL/KEPS（不硬拦）".format(
                where, row["turbulence-model"]))
        if row.get("climatology") and row["climatology"] not in \
                [r.get("name") for r in weather_rows]:
            warnings.append("{} climatology={!r} 不在 weather sheet（若库内已有该对象可忽略本告警）"
                            .format(where, row["climatology"]))

    for row in tables.get("synthesis", []):
        where = "synthesis 第 {} 行".format(row["_row"])
        if row.get("seed"):
            if not row.get("reference-climatology"):
                errors.append("{} seed=true 需要 reference-climatology（--seed 必填）".format(where))
        elif not row.get("clone-from"):
            errors.append("{} 非 seed 行必须给 clone-from（克隆通道）".format(where))
        if row.get("stability") is not None and not 0 <= row["stability"] <= 9:
            warnings.append("{} stability={} 越出 0-9（不硬拦）".format(where, row["stability"]))
        if row.get("wind-turbine-type") and row["wind-turbine-type"] not in turbine_names:
            warnings.append("{} wind-turbine-type={!r} 不在 turbine sheet（库内已有该机型可忽略）"
                            .format(where, row["wind-turbine-type"]))

    # --- 命名唯一性 ---
    for sheet, key in (("project", "name"), ("site", "name"), ("weather", "name"),
                       ("turbine", "name")):
        seen: dict[str, int] = {}
        for row in tables.get(sheet, []):
            name = row.get(key)
            if not name:
                continue
            if name in seen:
                errors.append("{} 第 {} 行 {}={!r} 与第 {} 行重复（同名对象无二义写法）"
                              .format(sheet, row["_row"], key, name, seen[name]))
            seen[name] = row["_row"]

    # --- 跨 sheet 依赖（site 列引用）：不在 site sheet → 库探针定夺 ---
    for sheet in ("terrain", "element", "mapping", "cfd", "synthesis"):
        for row in tables.get(sheet, []):
            name = row.get("site")
            if not name:
                continue  # 缺省走 default_site / 接口自身解析，此处不管
            if name in site_names:
                continue
            status = _probe_site(str(name))
            if status == "missing":
                errors.append("{} 第 {} 行 site={!r} 不在 site sheet 且库内查不到"
                              "（Sites/Cases 探针 missing，依赖拦截）".format(sheet, row["_row"], name))
            elif status == "unknown":
                warnings.append("{} 第 {} 行 site={!r} 不在 site sheet，库内状态无法判定"
                                "（unknown 不拦：接口自身闸门仍会兜底）".format(sheet, row["_row"], name))

    # --- 缺省 site 列的可行性 ---
    multi_site = len(site_names) > 1
    for sheet in ("terrain", "mapping"):
        for row in tables.get(sheet, []):
            if not row.get("site") and not default_site:
                errors.append("{} 第 {} 行缺 site 列且 site sheet 不是恰好一个站点，无法缺省"
                              .format(sheet, row["_row"]))
    for row in tables.get("cfd", []):
        if not row.get("site") and not default_site:
            errors.append("cfd 第 {} 行缺 site 列且 site sheet 不是恰好一个站点（--site 必填）"
                          .format(row["_row"]))
    for row in tables.get("synthesis", []):
        if not row.get("site") and not default_site:
            errors.append("synthesis 第 {} 行缺 site 列且 site sheet 不是恰好一个站点"
                          .format(row["_row"]))
    if multi_site:
        warnings.append("site sheet 有 {} 个站点：非 site sheet 的 site 列全部显式指定才不缺省"
                        .format(len(site_names)))

    if not any(rows for rows in tables.values()):
        errors.append("workbook 没有任何数据行（{} 个板块 sheet 全空）".format(len(SHEET_ORDER)))

    return errors, warnings


# --- argv 组装（1:1 argparse 名；组装面里没有 --danger-write-prod / 发送计算面） ---

def _flag(argv: list[str], name: str, value: Any) -> None:
    if value is None or value == "":
        return
    argv.extend(["--" + name, str(value)])


def _flag_bool(argv: list[str], name: str, value: Any) -> None:
    if value:
        argv.append("--" + name)


def build_argv(sheet: str, rows: list[dict], db: str, apply: bool,
               default_site: Optional[str], base_dirs: list[Path],
               vault_root: Optional[str], mup_dir: Optional[str]) -> list[list[str]]:
    """sheet 数据行 → 若干条 CLI argv（element 按调用参数分组，其余每行一条）。"""
    calls: list[list[str]] = []

    def _site_of(row: dict) -> Optional[str]:
        return row.get("site") or default_site

    def _path(row: dict, column: str) -> Optional[str]:
        raw = row.get(column)
        return str(_resolve_path(str(raw), base_dirs)) if raw else None

    if sheet == "project":
        # P3-3 裁定：工程容器行（dbo.Projects 单行）由 mup_project_import 落地；
        # 每行一条调用，--latitude/--longitude 缺省 0.0（接口同款默认）。
        for row in rows:
            argv = ["--name", str(row["name"])]
            _flag(argv, "access-level", row.get("access-level"))
            if row.get("latitude") is not None:
                _flag(argv, "latitude", _fmt_num(row["latitude"]))
            if row.get("longitude") is not None:
                _flag(argv, "longitude", _fmt_num(row["longitude"]))
            _flag_bool(argv, "replace", row.get("replace"))
            calls.append(argv)

    elif sheet == "site":
        for row in rows:
            argv = ["--name", str(row["name"])]
            _flag(argv, "description", row.get("description"))
            _flag(argv, "case-name", row.get("case-name"))
            _flag(argv, "access-level", row.get("access-level"))
            _flag(argv, "center-x", row.get("center-x"))
            _flag(argv, "center-y", row.get("center-y"))
            _flag(argv, "radius", row.get("radius"))
            wkt = _path(row, "wkt-file")
            _flag(argv, "wkt-file", wkt)
            _flag_bool(argv, "replace", row.get("replace"))
            calls.append(argv)

    elif sheet == "terrain":
        for row in rows:
            if row.get("mount-stream"):
                argv = ["--mount-stream", str(row["mount-stream"])]
                _flag(argv, "site", _site_of(row))
                _flag(argv, "case", row.get("case"))
                _flag(argv, "wkt-file", _path(row, "wkt-file"))
                _flag(argv, "center-x", row.get("center-x"))
                _flag(argv, "center-y", row.get("center-y"))
                _flag_bool(argv, "mount-site", row.get("mount-site"))
                _flag_bool(argv, "replace", row.get("replace"))
                _flag_bool(argv, "require-peer", row.get("require-peer"))
                _flag_bool(argv, "allow-projection-overwrite",
                           row.get("allow-projection-overwrite"))
            else:
                argv = ["--tif", str(_resolve_path(str(row["tif"]), base_dirs))]
                _flag(argv, "site", _site_of(row))
                _flag(argv, "terrain-name", row.get("terrain-name"))
                _flag(argv, "target-epsg", row.get("target-epsg"))
                _flag(argv, "access-level", row.get("access-level"))
                _flag(argv, "description", row.get("description"))
                _flag(argv, "footprint-json", _path(row, "footprint-json"))
                _flag_bool(argv, "mount-site", row.get("mount-site"))
                _flag(argv, "case", row.get("case"))
                _flag_bool(argv, "replace", row.get("replace"))
                if vault_root:
                    _flag(argv, "vault-root", vault_root)
            calls.append(argv)

    elif sheet == "weather":
        for row in rows:
            argv = ["--name", str(row["name"]), "--height", _fmt_num(row["height"]),
                    "--lat", _fmt_num(row["lat"]), "--lon", _fmt_num(row["lon"])]
            _flag(argv, "elev", row.get("elev"))
            _flag(argv, "access-level", row.get("access-level"))
            _flag(argv, "owner-id", row.get("owner-id"))
            if row.get("tim"):
                _flag(argv, "tim", _path(row, "tim"))
            elif row.get("tim-from"):
                _flag(argv, "tim-from", row["tim-from"])
                # 缺省源库=目标副本库本身：编排默认连生产库的只读反查都不发生。
                _flag(argv, "source-db", row.get("source-db") or db)
            if row.get("ti"):
                _flag(argv, "ti", _path(row, "ti"))
            if row.get("tisd"):
                _flag(argv, "tisd", _path(row, "tisd"))
            _flag_bool(argv, "require-freq", row.get("require-freq"))
            if mup_dir:
                _flag(argv, "mup-dir", mup_dir)
            if vault_root:
                _flag(argv, "vault-root", vault_root)
            calls.append(argv)

    elif sheet == "turbine":
        for row in rows:
            argv = ["--wtg", str(_resolve_path(str(row["wtg"]), base_dirs)),
                    "--name", str(row["name"]), "--version-name", str(row["version-name"])]
            for column in ("model", "country", "description", "currency"):
                _flag(argv, column, row.get(column))
            for column in ("cost-by-kw", "air-density", "hub-height", "elevation"):
                _flag(argv, column, row.get(column))
            for column in ("blades", "power-control", "cert-norm", "wohler-exponent",
                           "speed-class", "turbulence-class", "access-level"):
                _flag(argv, column, row.get(column))
            _flag(argv, "golden-power", _path(row, "golden-power"))
            _flag(argv, "golden-thrust", _path(row, "golden-thrust"))
            calls.append(argv)

    elif sheet == "element":
        # 同 (site,case,config,vp-*,referential,allow-*) 的行合并进一次调用
        # （--mast/--turbine/--result 是 append 参数）。
        groups: dict[tuple, dict] = {}
        order: list[tuple] = []
        for row in rows:
            site = _site_of(row)
            key = (site, row.get("case"), row.get("config"),
                   row.get("vp-hmin"), row.get("vp-hmax"), row.get("vp-step"),
                   row.get("referential"), bool(row.get("allow-unverified-result-point")))
            if key not in groups:
                groups[key] = {"rows": []}
                order.append(key)
            groups[key]["rows"].append(row)
        for key in order:
            site, case, config, hmin, hmax, step, referential, allow_result = key
            argv: list[str] = []
            if site:
                _flag(argv, "site", site)
            _flag(argv, "case", case)
            _flag(argv, "config", config)
            for row in groups[key]["rows"]:
                point = "{},{},{},{}".format(row["label"], _fmt_num(row["x"]),
                                             _fmt_num(row["y"]), _fmt_num(row["z"]))
                kind = row["kind"]
                if kind == "mast":
                    _flag(argv, "mast", point)
                elif kind == "turbine":
                    _flag(argv, "turbine", point)
                else:
                    _flag(argv, "result", point)
            _flag(argv, "referential", referential)
            for name, value in (("vp-hmin", hmin), ("vp-hmax", hmax), ("vp-step", step)):
                _flag(argv, name, value)
            _flag_bool(argv, "allow-unverified-result-point", allow_result)
            calls.append(argv)

    elif sheet == "mapping":
        for row in rows:
            argv: list[str] = []
            _flag(argv, "site", _site_of(row))
            for column in ("nw-x", "nw-y", "se-x", "se-y",
                           "x-min", "x-max", "y-min", "y-max"):
                _flag(argv, column, row.get(column))
            _flag(argv, "height", row.get("height"))
            _flag(argv, "step", row.get("step"))
            _flag(argv, "label", row.get("label"))
            _flag(argv, "hz-coord-type", row.get("hz-coord-type"))
            _flag(argv, "config-name", row.get("config-name"))
            _flag_bool(argv, "no-link", row.get("no-link"))
            _flag_bool(argv, "allow-no-reference-element",
                       row.get("allow-no-reference-element"))
            calls.append(argv)

    elif sheet == "cfd":
        for row in rows:
            argv: list[str] = []
            _flag(argv, "site", _site_of(row))
            _flag(argv, "case", row.get("case"))
            _flag(argv, "directions", row.get("directions"))
            _flag(argv, "climatology", row.get("climatology"))
            _flag(argv, "stability", row.get("stability"))
            for column in ("convergence-threshold", "min-h-res", "min-v-res",
                           "exp-coef-h", "iterations", "threads",
                           "convergence-monitoring", "meso-micro-coupling",
                           "turbulence-model", "template-cfd", "job-priority"):
                _flag(argv, column, row.get(column))
            for column in ("auto-cvg", "force-all-iteration"):
                _flag(argv, column, row.get(column))
            for pair in str(row.get("set") or "").split(";"):
                if pair.strip():
                    _flag(argv, "set", pair.strip())
            _flag_bool(argv, "atlas", row.get("atlas"))
            _flag_bool(argv, "allow-unverified-atlas", row.get("allow-unverified-atlas"))
            _flag(argv, "atlas-nb-micro-x", row.get("atlas-nb-micro-x"))
            _flag(argv, "atlas-nb-micro-y", row.get("atlas-nb-micro-y"))
            _flag_bool(argv, "allow-no-mapping", row.get("allow-no-mapping"))
            _flag_bool(argv, "allow-missing-environment", row.get("allow-missing-environment"))
            _flag_bool(argv, "allow-no-element", row.get("allow-no-element"))
            calls.append(argv)

    elif sheet == "synthesis":
        for row in rows:
            argv: list[str] = []
            _flag(argv, "site", _site_of(row))
            _flag(argv, "case", row.get("case"))
            _flag(argv, "name", row.get("name"))
            _flag(argv, "description", row.get("description"))
            if row.get("seed"):
                argv.append("--seed")
            else:
                _flag(argv, "clone-from", row.get("clone-from"))
            _flag(argv, "configuration", row.get("configuration"))
            _flag(argv, "stability", row.get("stability"))
            for column in ("density", "altitude", "sector-step", "height",
                           "large-park-z0"):
                _flag(argv, column, row.get(column))
            for column in ("use-turbulence", "compute-profiles", "compute-wake",
                           "compute-curtailment", "compute-temporal"):
                _flag_bool(argv, column, row.get(column))
            _flag(argv, "compute-iec", row.get("compute-iec"))
            _flag(argv, "compute-extreme-wind", row.get("compute-extreme-wind"))
            _flag(argv, "reference-climatology", row.get("reference-climatology"))
            _flag(argv, "reference-element", row.get("reference-element"))
            _flag(argv, "computation-id-from", row.get("computation-id-from"))
            _flag(argv, "extreme-wind-reference", row.get("extreme-wind-reference"))
            _flag(argv, "wind-turbine-type", row.get("wind-turbine-type"))
            calls.append(argv)

    else:  # pragma: no cover - SHEET_ORDER 约束
        raise BuildError("未知 sheet {}".format(sheet))
    return calls


# --- 编排 --------------------------------------------------------------------

INTERFACE_SCRIPTS = {
    "project": "mup_project_import.py",
    "site": "mup_site_import.py",
    "terrain": "mup_terrain_import.py",
    "weather": "mup_weather_import.py",
    "turbine": "mup_turbine_import.py",
    "element": "mup_element_import.py",
    "mapping": "mup_mapping_import.py",
    "cfd": "mup_cfd_import.py",
    "synthesis": "mup_synthesis_import.py",
}


# 探针 SQL 里的非 ASCII 无 N 前缀字面量（sqlcmd 通道 varchar 丢码，见 _n_prefix_literals）
_NON_ASCII_LITERAL = re.compile(r"(?<![NnA-Za-z_])'([^'\n]*[^\x00-\x7f][^'\n]*)'")


def _n_prefix_literals(sql: str) -> str:
    """探针 SQL 的非 ASCII 字面量补 N 前缀（通道级修复，不改 SQL 形状）。

    探针 owner（mup_section_readiness._literal）产出无 N 前缀字面量：ASCII 站点名
    （DEMO/test）一直无恙；非 ASCII 站点名走 varchar 字面量被按库排序规则转码成
    '???' → 探针恒 0 行（本机实机复现）。这里对最终 SQL 只补 N 前缀；owner 侧修法
    （_literal 直接产出 N'...'）待上游采纳。含 '' 转义且带非 ASCII 的站点名不在
    覆盖面（会在 run_probe 里以 unknown/0 计数显形，不静默）。
    """
    return _NON_ASCII_LITERAL.sub(lambda m: "N" + m.group(0), sql)


def _run_interface(script: str, argv: list[str], work_dir: Path,
                   runner: Optional[Callable] = None) -> dict:
    """调一个接口 CLI（--json 出口），返回 {exit_code, ok, message, issues, raw}。

    runner 可注入（测试用）；生产实现 = subprocess + sys.executable，cwd 固定脚本
    目录（接口模块按同目录 import 兄弟模块）。
    """
    command = [sys.executable, str(BASE_DIR / script), *argv]
    if runner is not None:
        return runner(script, command, work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(command, capture_output=True, cwd=str(BASE_DIR),
                               timeout=1800, check=False)
    stdout = completed.stdout.decode("utf-8", errors="replace")
    parsed: dict[str, Any] = {}
    try:
        parsed = json.loads(stdout)
    except ValueError:
        start, end = stdout.find("{"), stdout.rfind("}")
        if start >= 0 and end > start:
            try:
                parsed = json.loads(stdout[start:end + 1])
            except ValueError:
                parsed = {}
    ok = bool(parsed.get("ok")) and completed.returncode == 0
    return {"exit_code": completed.returncode, "ok": ok,
            "message": parsed.get("message") or stdout.strip()[-400:],
            "code": parsed.get("code", ""),
            "issues": parsed.get("issues") or [],
            "data": parsed.get("data") or {},
            "stderr": completed.stderr.decode("utf-8", errors="replace")[-2000:]}


def _looks_dependency_shaped(result: dict) -> bool:
    """接口失败是否「前置对象不在」形状（PRECONDITION=7 或报文指名不存在/找不到）。

    仅用于 dry-run 的 expected-dry-run 分类，且必须叠加 produced_earlier 才降级；
    apply 模式一律按真失败停链，不做任何报文猜测。
    """
    if result.get("exit_code") == 7:
        return True
    message = str(result.get("message") or "")
    return ("不存在" in message) or ("找不到" in message)


def _probe_needs_site(output_probe: str) -> bool:
    """探针是否含 site 作用域成员（复合探针展开后任一成员 scope=site 即算）。

    global/none 作用域探针与站点无关，逐站点重复跑同一 SQL 只会制造重复计数；
    只有 site 作用域探针才需要按站点遍历（G1）。
    """
    members = sr.COMPOSITE_PROBES.get(str(output_probe)) or [str(output_probe)]
    return any((sr.probe_spec(m) or {}).get("scope") == "site" for m in members)


def _probe_sites(output_probe: str, sheet: str, rows: list[dict],
                 default_site: Optional[str]) -> list[Optional[str]]:
    """写后探针应跑的站点清单（G1：多站点不再坍缩 None）。

    · 探针不含 site 作用域成员 → [default_site]，跑一次；
    · site sheet 的行本身就是站点：站点名在 name 列（该 sheet 没有 site 列，
      步前预检的 row_sites 口径在这里拿不到站点，写后核验必须另按 name 取）；
    · 其余 sheet 按各行 site 列解析、缺省走 default_site（与步前预检同构）；
    · 一行站点都解析不出 → [default_site]：单站点=现状（default_site 单一）；
      多站点下 default_site=None 时 scope=site 探针按 unknown 如实上报（不再静默 ok）。
    """
    if not _probe_needs_site(output_probe):
        return [default_site]
    if sheet == "site":
        sites = list(dict.fromkeys(str(row["name"]) for row in rows if row.get("name")))
        return sites or [default_site]
    sites = sorted({(row.get("site") or default_site) for row in rows} - {None})
    return sites or [default_site]


def run_chain(excel_path: Path, db: str, apply: bool, out_dir: Path,
              vault_root: Optional[str] = None, mup_dir: Optional[str] = None,
              query_rows: Optional[Callable] = None,
              runner: Optional[Callable] = None) -> dict:
    """主编排：校验 → 全链预检 → 按序调接口 → 探针闸 → manifest。"""
    mode = "apply" if apply else "dry-run"
    tables, parse_warnings, base_dirs = parse_workbook(excel_path)

    base_reader = query_rows or sr.default_query_rows

    def reader(db: str, sql: str) -> list:
        """只读读通道：探针 owner 通道 + 非 ASCII 字面量 N 前缀通道修复。"""
        return base_reader(db, _n_prefix_literals(sql))

    errors, warnings = validate_tables(tables, base_dirs, query_rows=reader, db=db)
    if errors:
        return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "errors": errors, "warnings": parse_warnings + warnings,
                "steps": [], "stopped": "校验失败（fail-closed，未调任何接口）"}

    warnings = parse_warnings + warnings
    site_names = [row["name"] for row in tables["site"] if row.get("name")]
    default_site = site_names[0] if len(site_names) == 1 else None

    # 全链预检：keys 一次给全 → dependsOn 的「生产者在本队列更早位置」降级语义
    # 由 owner（mup_section_readiness）实现，编排器不重新解释依赖。
    # P3-3 后 project/site 两步同属 manifest 板块「project」——去重，避免同一板块
    # 被预检两遍出双份 blocking/advisory。
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    titles = {key: spec.get("title", key) for key, spec in manifest["sections"].items()}
    chain_keys = list(dict.fromkeys(
        section for sheet, section, _ in CHAIN if section and tables[sheet]))
    blocking, advisories = sr.preflight_sections(manifest, chain_keys, db,
                                                 default_site, reader, titles=titles)
    for item in blocking:
        warnings.append("[预检-blocking] " + item["message"])
    for item in advisories:
        warnings.append("[预检-提示] " + item["message"])
    if blocking:
        return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "errors": [], "warnings": warnings, "steps": [],
                "stopped": "全链预检 blocking（{} 项）——见 warnings 逐条边界".format(len(blocking))}

    steps: list[dict] = []
    stopped: Optional[str] = None
    call_index = 0
    # dry-run 专用：依赖「本 workbook 更早 sheet 将创建的对象」的步骤在 dry-run 里
    # 必然解析失败（库态不变），这不是编排错误——单列 expected-dry-run，不告失败。
    produced_earlier: set[str] = set()
    for sheet, section, output_probe in CHAIN:
        rows = tables.get(sheet) or []
        if not rows:
            steps.append({"sheet": sheet, "section": section, "rows": 0, "status": "skipped"})
            continue
        step: dict[str, Any] = {"sheet": sheet, "section": section, "rows": len(rows),
                                "status": "pending", "calls": [], "probes": {}}
        if apply and section:
            # 步前实时预检（apply 才有意义：dry-run 库态不变，全链预检已报过）。
            # 站点作用域探针一问一名（P2-1）：多站点交叉引用时不再把站点坍缩成 None——
            # 那会让全 site 探针 unknown→advisory→cfd 被真放行；改为逐站点各预检一遍，
            # 每条 argv 自己的 site 必须各自过闸，任一站点 blocking 即拦。
            row_sites = sorted({(row.get("site") or default_site) for row in rows} - {None})
            ready_blocking, ready_advisories = [], []
            for probe_site in (row_sites or [default_site]):
                blocking_i, advisories_i = sr.preflight_sections(
                    manifest, [section], db, probe_site, reader, titles=titles)
                ready_blocking.extend(blocking_i)
                ready_advisories.extend(advisories_i)
            step["probes"]["ready"] = [item["message"] for item in
                                       (ready_blocking + ready_advisories)]
            if ready_blocking:
                step["status"] = "failed"
                step["reason"] = "readyProbe blocking：" + ready_blocking[0]["message"]
                steps.append(step)
                stopped = "步骤 {} 就绪预检未过".format(sheet)
                break

        argv_sets = build_argv(sheet, rows, db, apply, default_site, base_dirs,
                               vault_root, mup_dir)
        step_ok = True
        for argv in argv_sets:
            call_index += 1
            work_dir = out_dir / mode / "{}-{}".format(sheet, call_index)
            argv_full = [*argv, "--db", db, "--out-dir", str(work_dir), "--json"]
            if apply:
                argv_full.append("--apply")
            result = _run_interface(INTERFACE_SCRIPTS[sheet], argv_full, work_dir,
                                    runner=runner)
            entry = {"argv": argv_full, "exit_code": result["exit_code"],
                     "ok": result["ok"], "message": result["message"],
                     "code": result["code"]}
            if result.get("issues"):
                entry["issues"] = result["issues"]
            if result.get("data", {}).get("rollback"):
                entry["rollback"] = str(result["data"]["rollback"])
            step["calls"].append(entry)
            if not result["ok"]:
                if not apply and _looks_dependency_shaped(result) and produced_earlier:
                    step["status"] = "expected-dry-run"
                    step["reason"] = ("接口解析不到前置对象（报文：{}）——dry-run 不写库，"
                                      "更早 sheet 将在 apply 模式按序创建"
                                      .format(result["message"][:80]))
                    step_ok = False
                    break
                step["status"] = "failed"
                step["reason"] = "接口退出码 {}：{}".format(result["exit_code"],
                                                          result["message"])
                step_ok = False
                break

        if step_ok and apply:
            # G1 写后探针逐站点（2026-11-06 批次A）：site 作用域探针按本 sheet 各行站点
            # 各跑一遍 output_probe——多站点工作簿曾把站点坍缩成 None（default_site=None），
            # scope=site 探针全 unknown，再被 elif any(unknown) 当 ok 放行，写后核验形同
            # 虚设；单站点保持 default_site 单一（行为不回归）。任一站点 missing 且非 soft
            # → failed；unknown 仍不硬拦（接口自身 verify 已过），但必须如实记入 reason，
            # 不再静默 ok。
            probe_hits: list[tuple[Optional[str], dict]] = []
            for probe_site in _probe_sites(output_probe, sheet, rows, default_site):
                for result_row in sr.run_probe(reader, db, output_probe, probe_site):
                    probe_hits.append((probe_site, result_row))
            step["probes"]["output"] = [
                {"site": site, "probe": r["probe"], "status": r["status"], "count": r["count"]}
                for site, r in probe_hits]
            hard_missing = [(site, r) for site, r in probe_hits
                            if r["status"] == "missing" and not r["soft"]]
            if hard_missing:
                step["status"] = "failed"
                step["reason"] = "写后探针 missing：{}".format("; ".join(
                    "[{}] {}".format(site, r["label"]) for site, r in hard_missing))
                step_ok = False
            else:
                unknowns = [(site, r) for site, r in probe_hits
                            if r["status"] == "unknown"]
                step["status"] = "ok"
                if unknowns:
                    step["reason"] = "写后探针 unknown（接口自身 verify 已过；不拦，见 probes）：{}".format(
                        "; ".join("[{}] {}".format(site, r["probe"])
                                  for site, r in unknowns))
        elif step_ok:
            step["status"] = "ok"
        steps.append(step)
        if step_ok:
            produced_earlier.add(sheet)
            continue
        if apply:
            stopped = "步骤 {} 失败——停链（后续步骤未执行；各步 rollback.sql 见 calls）".format(sheet)
            break
        # dry-run：继续把后续步骤的静态图景跑完（各自独立 dry-run，互不写库）
    if not apply:
        genuine = [s for s in steps if s.get("status") == "failed"]
        if genuine:
            stopped = "dry-run 有 {} 个真实失败步骤（与前置缺对象无关），见 steps".format(len(genuine))
    else:
        genuine = []

    ok = stopped is None
    return {"ok": ok, "mode": mode, "db": db, "excel": str(excel_path),
            "errors": [], "warnings": warnings, "steps": steps,
            "stopped": stopped}


# --- CLI ---------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Excel 驱动建站薄编排层：解析多 sheet Excel → 按序调既有 9 接口 CLI。"
                    "默认 dry-run；--apply 才落库且只接受 *_verify/_test/_sandbox 副本库。")
    parser.add_argument("--excel", required=True, help="多 sheet 工作簿路径")
    parser.add_argument("--db", required=True, help="目标副本库（生产库 MUPLocalDb 硬拒）")
    parser.add_argument("--apply", action="store_true",
                        help="真正按序写库（默认 dry-run：各接口只产 plan/rollback）")
    parser.add_argument("--vault-root", help="副本 vault 根（weather/terrain-tif 需要，"
                                             "不得指向生产 vault）")
    parser.add_argument("--mup-dir", help="MUP 安装目录（weather 的 C# 宿主定位）")
    parser.add_argument("--out-dir", help="manifest 与各步 plan/rollback 产物目录")
    parser.add_argument("--json", action="store_true", help="stdout 输出完整 manifest JSON")
    args = parser.parse_args(argv)

    db = str(args.db).strip()
    if is_prod_db(db):
        print("[FAIL] 生产库 {} 硬拒（含 dry-run）：请先复制副本库，编排器只对副本操作".format(db))
        return EXIT_INPUT
    if args.apply and not apply_ok(db):
        print("[FAIL] --apply 目标库 {} 不在白名单（须以 _verify/_test/_sandbox 结尾）".format(db))
        return EXIT_INPUT

    excel_path = Path(args.excel)
    if not excel_path.is_file():
        print("[FAIL] Excel 不存在: {}".format(excel_path))
        return EXIT_INPUT
    out_dir = Path(args.out_dir) if args.out_dir else \
        Path(tempfile.gettempdir()) / "mup_excel_build" / excel_path.stem

    try:
        report = run_chain(excel_path, db, apply=args.apply, out_dir=out_dir,
                           vault_root=args.vault_root, mup_dir=args.mup_dir)
    except BuildError as exc:
        print("[FAIL] {}".format(exc))
        return EXIT_INPUT

    report["out_dir"] = str(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_file = out_dir / "excel_build_manifest.json"
    manifest_file.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                             encoding="utf-8")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("[INFO] mode={} db={} excel={}".format(report["mode"], db, excel_path))
        for warning in report["warnings"]:
            print("[WARN] " + warning)
        for step in report["steps"]:
            print("[STEP] {:<10} rows={:<3} {}".format(
                step["sheet"], step.get("rows", 0), step.get("status", "")))
            for call in step.get("calls") or []:
                print("         [{}] {}".format(
                    "OK" if call["ok"] else "FAIL", call["message"]))
                if call.get("rollback"):
                    print("           rollback: " + call["rollback"])
            for kind, messages in (step.get("probes") or {}).items():
                for message in messages:
                    print("         probe[{}]: {}".format(kind, message))
            if step.get("reason"):
                print("         reason: " + step["reason"])
        for error in report["errors"]:
            print("[ERR] " + error)
        if report["stopped"]:
            print("[FAIL] " + report["stopped"])
        elif report["ok"]:
            print("[OK] 全链{}完成；manifest: {}".format(
                "写库" if args.apply else "dry-run", manifest_file))
    return EXIT_OK if report["ok"] else \
        (EXIT_INPUT if report["errors"] else EXIT_CHAIN)


if __name__ == "__main__":
    raise SystemExit(main())
