# encoding: utf-8
"""MUP 大风场尾流配置与多边形写者（Large Park Wake Effect Writer）：
针对指定综合（WRA Analysis），生成「1 个场区 + 可选多边形」的 SQL/文件写入计划；默认 dry-run。

职责
----
  综合选择器（名称/序号/Id） + 场区参数（HMean/DMean/Z0/HStart/Ibl1/Ibl2/推力曲线） + 可选 GeoJSON
       -> GeoJSON payload fail-closed 校验（单要素 Polygon / 闭合 / 投影米制 / 面积 / 属性存在性 / 风机覆盖）
      -> 校验既有综合与推力曲线（解析 WTTypeCurve.Id）
      -> 判定场区 upsert：按 (WRAAnalysis_Id, LargeParkParameters_Name) 存在性决定 INSERT / UPDATE
      -> 激活 WRAAnalysisParameters.Wake_LargeParkComputation = 1
      -> 多边形文件关联：若传入 GeoJSON，生成 Files 行（Discriminator='MTDWRAAnalysisLargeParkFile'）
         并规划目标路径 <vault>\\DATAFILES\\LARGEPARK\\<fileId>_largePark.json
         （vault = local_<用户>_<GUID> 用户工作区；MUP 只在该根下解析 Files.Path 相对路径）
      -> 原子写入（临时文件 + rename），记录内容 SHA-256，原样拷贝不做坐标转换
      -> 生成单事务 plan.sql 与严格外键逆序回滚脚本 rollback.sql
      -> 写后校验（行数 + 列等值 + 外键关联）

证据锚点与静态推导（参考 H:\\Rea\\rea-main\\_dispatch\\synthesis_page_crawl\\ag_largepark_report.md）
--------------------------------------------------------------------------------------------------
  · 实体与参数模型：
      MTDWRAAnalysisModel.dll -> MTD.WRAAnalysis.Model.Configuration.LargePark.MTDWRAAnalysisLargeParkConfiguration
      MTDWRAAnalysisModel.dll -> MTD.WRAAnalysis.Model.Parameters.MTDWRAAnalysisLargeParkParameters
  · EF 实体映射：
      MTDWRAAnalysisDomainModelContext.dll -> MTD.WRAAnalysis.DomainModel.Context.MTDWRAAnalysisLargeParkConfigurationsMapping
      MTDWRAAnalysisDomainModelContext.dll -> MTD.WRAAnalysis.DomainModel.Context.MTDWRAAnalysisObjectDataContainerMapping
  · GeoJSON 写入与序列化：
      MTDWRAAnalysisServices.dll -> MTD.WRA.Service.Input.MTDWRAAnalysisLargeParkFileWriter
      NetTopologySuite.IO.GeoJSON -> FeatureCollection / AttributesTable / Polygon
  · 属性读取契约（决定「只查存在性、不查数值一致性」）：
      MTDWRAAnalysisServices.dll -> MTD.WRA.Service.Input.MTDWRAAnalysisLargeParkFileReader::Read
          Attributes["Name"|"DMean"|"HMean"] 无条件取键；缺键 -> NetTopologySuite
          AttributesTable::GetValue 抛 ArgumentException（整条综合计算终止）
      MTDWRAAnalysisServices.dll -> MTD.WRA.Service.Execution.MTDWRAAnalysisBlockMainCreateWRInputs::CreateWRLargeParkModel
          DMean/HMean/HStart/Z0/Ibl1/Ibl2 全部取自 LargeParkParameters（DB 行），
          文件里的属性值不进入计算，只用于写回序列化与 UI 显示
  · ViewModel 与排序：
      MTDWRAAnalysisWpf.dll -> MTD.WRAAnalysis.Wpf.ViewModels.WakeEffect.MTDLargeParkWakeEffectConfigurationEditorViewModel
      MTDWRAAnalysisWpf.dll -> MTD.WRAAnalysis.Wpf.ViewModels.WakeEffect.MTDWRAAnalysisWakeEffectLargeParkViewModel
  · 数据库外键：
      FK_WRAAnalysisLargeParkConfiguration_WRAAnalysis: WRAAnalysisLargeParkConfiguration(WRAAnalysis_Id) -> WRAAnalysis(Id)
      FK_WRAAnalysisLargeParkConfiguration_WTTypeCurve: WRAAnalysisLargeParkConfiguration(LargeParkThrustCurve_Id) -> WTTypeCurve(Id)
      FK_Files_WRAAnalysisLargeParkConfiguration: Files(LargeParkFile_Id) -> WRAAnalysisLargeParkConfiguration(Id)

红线
----
  · 默认 dry-run；写库必须 --apply 且 --db 显式；生产库 MUPLocalDb 一律拒绝；副本库白名单 *_verify / *_test / *_sandbox。
  · 绝不启动 MUP、不触碰 HASP/许可证、不点本地/HPC计算、不改 user.config。
  · GeoJSON 原样拷贝，绝不猜测坐标系、绝不做坐标重投影。
  · 单事务 + rollback.sql（FK 逆序删除：Files -> WRAAnalysisLargeParkConfiguration -> Parameters）+ 写后校验。
  · 计划与回滚 SQL 必须纯 ASCII（非 ASCII 走 _sql_text 即 UTF-16LE hex CONVERT，防 CP936 乱码）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

import mup_paths
import mup_file_journal
import mup_weather_import as mw
import mup_vault_write as mvw

DEFAULT_FILE_JOURNAL_NAME = mup_file_journal.DEFAULT_JOURNAL_NAME

__all__ = [
    "LargeParkSpec",
    "LargeParkPolygon",
    "TurbinePoint",
    "LargeParkFilePlan",
    "LargeParkPlan",
    "build_plan",
    "apply_plan",
    "atomic_write",
    "load_polygon_geojson",
    "validate_geojson_payload",
    "validate_turbine_coverage",
    "resolve_analysis",
    "resolve_thrust_curve",
    "inspect_analysis_turbine_coordinates",
    "inspect_largepark_config",
    "inspect_largepark_file",
    "inspect_parameters",
    "run",
    "main",
    "DEFAULT_PARK_NAME",
    "DEFAULT_DATA_ROOT",
    "resolve_file_root",
    "looks_like_workspace",
    "DISC_LARGEPARK_FILE",
]

DISC_LARGEPARK_FILE = "MTDWRAAnalysisLargeParkFile"
DISC_TURBINE_ELEMENT = "MTDElementWindTurbine"
DEFAULT_PARK_NAME = "场区 1"
# MUP 数据根缺省：解析顺序（env → ini → 盘符探测 → 平台默认）归 mup_paths，
# 这里不写死本机盘符。mup_paths.data_root() 即使目录不存在也返回字符串，
# 由使用方按需 isdir 判断。
DEFAULT_DATA_ROOT = mup_paths.data_root()

# MUP 的 GeoJSON 外环是站点投影米制坐标；闭合容差与坐标量级来自场区读侧契约。
CLOSURE_TOLERANCE_M = 1e-6
MIN_PROJECTED_COORD_MAGNITUDE = 1e5
MAX_PROJECTED_COORD_MAGNITUDE = 1e8
MIN_TURBINES_IN_PARK = 2
# MUP GetPointsInLargePark 用 Buffer(1.0)（米）判点包含，边界容差与之保持一致。
BOUNDARY_TOLERANCE_M = 1.0


def looks_like_workspace(path: Path) -> bool:
    """工作区身份：目录名必须是 `local_<用户>_<GUID>`（与 `mup_paths.vault_root` 一致）。

    **不接受「含 SYNTHESIS_FILES/DATAFILES/BIN 之一」作为判据**：base 根
    `H:\\ProgramData\\Meteodyn\\MUP` 自身就有 `DATAFILES`，marker 无法区分 base 与
    用户工作区，用它会让 `--vault-root=<base>` 的误用通过，退回 MUP 读不到的落点。
    先 `resolve()` 再判名：在 `local_*` 里传 `.` / `./` 时也能拿到真实目录名。
    它证明不了“这是当前 MUP 会话用的那个工作区”，那个只能由调用方显式声明。

    公开导出的原因：编排器（`mup_excel_build --mup-vault-root`）要在跑链前用**同一条**
    判据拦下非工作区路径。判据的 owner 在这里——调用方复用，不另写一份 startswith("local_")。
    """
    resolved = Path(path).resolve()
    return resolved.is_dir() and resolved.name.startswith("local_")


# 旧名只作别名（owner 仍是上面的公开名）：历史调用点/测试还按私有名引用，不重复实现。
_looks_like_workspace = looks_like_workspace


def resolve_file_root(data_root: Path | str, vault_root: Optional[Path | str] = None) -> Path:
    """解析 `Files.Path` 相对路径实际所在的基目录（MUP 用户工作区）。

    证据：`MTD.WRA.Service.Input.MTDWRAAnalysisLargeParkFileReader.Read` 以
    `<vault>\\DATAFILES\\LARGEPARK\\<id>_largePark.json` 打开文件；该 vault 是
    `local_<用户>_<GUID>` 工作区，而不是其父目录（数据根 base）。写到 base 根会让
    编辑器抛 FileNotFoundException，并中断整段尾流效应填充（场区列表为空、
    「考虑尾流效应的最大距离」也为空）。

    解析顺序（不做 mtime 猜测，解析不出就失败）：
    1. 显式 `vault_root`（`--vault-root`）——调用方声明的用户工作区，必须是已存在的
       `local_<用户>_<GUID>` 目录；
    2. `data_root` 自身就是 `local_*` 工作区；
    3. `data_root` 是 base 且只有一个 `local_*` 目录候选；
    4. 其余情况（0 个或多个候选）→ `ValueError`。多个工作区时按修改时间挑最新会写进
       别人的工作区；0 个则只能落到已知读不到的 base 根。两种都必须让人显式指定。

    **base 根不会因为恰好带 `SYNTHESIS_FILES`/`DATAFILES`/`BIN` 就被当成工作区**：
    MUP 的读取日志证明相对路径只在 `local_*` 下解析，而 base 自身就有 `DATAFILES`；
    宽恕 base 等于把本次修复撤回，显式 `--vault-root` 同样受此判据约束。
    """
    if vault_root is not None:
        vault = Path(vault_root).resolve()
        if not looks_like_workspace(vault):
            raise ValueError(
                f"--vault-root 不像 MUP 用户工作区（需已存在且目录名为 "
                f"local_<用户>_<GUID>；base 根即使含 DATAFILES 也不接受）: {vault}"
            )
        return vault
    root = Path(data_root).resolve()
    if root.name.startswith("local_") and root.is_dir():
        return root
    candidates = mup_paths.local_dirs(str(root))  # owner 已过滤：只返回目录
    if len(candidates) == 1:
        return Path(candidates[0])
    if not candidates:
        raise ValueError(
            f"{root} 下没有 local_<用户>_<GUID> 用户工作区，无法确定 Files.Path 的落点；"
            "请显式传 --vault-root（MUP 运行日志里 FileNotFoundException 指向的那个目录）"
        )
    listing = "\n".join(f"  - {c}" for c in candidates)
    raise ValueError(
        f"{root} 下有 {len(candidates)} 个用户工作区，无法确定哪个是当前 MUP 会话所用的：\n"
        f"{listing}\n请显式传 --vault-root；按修改时间猜会写进别人的工作区。"
    )


def _lit(value: Optional[str]) -> str:
    """纯字符串/GUID 字面量：None 或空 → NULL；非空用 N'...'。"""
    if value is None or (isinstance(value, str) and value.strip().upper() == "NULL"):
        return "NULL"
    return mw._sql_literal(value)


def _sql_text(value: Optional[str]) -> str:
    """用户可输文本（代码页无关）：委托 mw._sql_text（非 ASCII 转 UTF-16LE hex CONVERT）。"""
    return mw._sql_text(value)


def _num(value: Any) -> str:
    """数值字面量：float/int -> 格式化 SQL 文本。"""
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)):
        # 避免科学计数法溢出，保留合理精度
        return f"{float(value):.6f}".rstrip("0").rstrip(".") if isinstance(value, float) else str(value)
    return str(value)


def _sql_hex(data: bytes) -> str:
    """bytes -> 0x<hex>。"""
    return mw._sql_hex(data)


def _sql_binary(value: Optional[str]) -> str:
    """varbinary 字面量：`0x…` 或裸 hex 都归一到 `0x…`，空/NULL → NULL。

    Files.Hash 是 varbinary。回滚时必须写回原值。两条约束叠加：
      · 走 `_lit` 会拼成 N'0x…'（nvarchar），类型不匹配；
      · **直接 SELECT Hash 的文本通道是有损的**（实测 sqlcmd 输出 `0x` + 原始字节，
        解码后只剩 `0xF6`），所以 `inspect_largepark_file` 必须用
        `CONVERT(varchar(64), Hash, 2)` 取裸 hex，再在这里补 `0x`。
    """
    if value is None:
        return "NULL"
    text = str(value).strip()
    if text == "" or text.upper() == "NULL":
        return "NULL"
    return text if text.lower().startswith("0x") else "0x" + text


def _rows(db: str, sql: str, timeout: int = 120) -> list[list[str]]:
    """查询多行多列结果，以管道符分割列表返回（只读：连接瞬断可安全重试）。"""
    ok, out, err = mw._run_sql(db, "SET NOCOUNT ON;\n" + sql, timeout=timeout,
                               read_only=True)
    if not ok:
        raise RuntimeError(err or out or f"sqlcmd 查询失败: {sql[:200]}")
    rows: list[list[str]] = []
    for line in out.splitlines():
        line_s = line.strip()
        if line_s:
            rows.append([p.strip() for p in line_s.split("|")])
    return rows


@dataclass(frozen=True)
class LargeParkPolygon:
    """通过 payload 校验的单外环；坐标为站点投影米制 [X, Y]。"""
    name: str
    exterior_ring: tuple[tuple[float, float], ...]
    area_m2: float


@dataclass(frozen=True)
class TurbinePoint:
    """综合内的一个风机元素及其投影坐标。"""
    element_id: str
    label: str
    x: float
    y: float


Coord = tuple[float, float]


def _issue(message: str, **detail: Any) -> mw.ImportIssue:
    return mw.ImportIssue(mw.ImportCode.INPUT, message, detail)


def _invalid(message: str, issues: Optional[list[mw.ImportIssue]] = None, **detail: Any) -> mw.ImportResult:
    issue = _issue(message, **detail)
    return mw.ImportResult(False, mw.ImportCode.INPUT, message, issues=issues or [issue])


def _structure_invalid(message: str, **detail: Any) -> mw.ImportResult:
    """把 JSON 能解码但结构不合法的失败与「文件缺失」明确区分。"""
    return _invalid(f"多边形 GeoJSON JSON/结构非法: {message}", **detail)


def _describe(value: Any, limit: int = 180) -> str:
    """给错误代数保留实际值；长 JSON 截断，避免把整个 payload 塞进 Result。"""
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + "..."


def _xy(value: Any) -> Optional[Coord]:
    """接受 JSON 的 [X, Y] 两元素数值数组；拒绝 bool、字符串、NaN 与 inf。"""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    x, y = value
    if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return None
    fx, fy = float(x), float(y)
    if not (math.isfinite(fx) and math.isfinite(fy)):
        return None
    return fx, fy


def load_polygon_geojson(path: Path | str) -> mw.ImportResult:
    """读 GeoJSON 源文件；文件缺失、JSON 解码失败均返回带区分信息的 Result。"""
    source = Path(path)
    if not source.is_file():
        return _invalid(
            f"多边形 GeoJSON 文件缺失（路径不存在或不是文件）: {source}",
            reason="file_missing",
            path=str(source),
        )
    try:
        raw_bytes = source.read_bytes()
    except OSError as exc:
        return _invalid(f"多边形 GeoJSON 文件不可读: {source}: {exc}", reason="file_unreadable", path=str(source))
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _invalid(
            f"多边形 GeoJSON JSON/结构非法: JSON 解析失败: {source}: {exc}",
            reason="json_invalid",
            path=str(source),
        )
    return mw.ImportResult(
        True,
        mw.ImportCode.OK,
        "GeoJSON 文件已解析",
        data={"payload": payload, "raw_bytes": raw_bytes},
    )


def validate_geojson_payload(payload: Any,
                             default_name: str = DEFAULT_PARK_NAME) -> mw.ImportResult:
    """纯 payload 校验：单要素 Polygon / 单外环 / 闭合 / 投影米制 / 非退化面积 / 属性存在性。

    properties.Name 不参与写库，校验结果沿用调用方给定的默认场区名。
    内环（holes）直接拒绝：MUP 取边只用 ExteriorRing，而包含判定是
    Polygon.Buffer(1.0).Intersects（大洞会被保留），两侧口径不一致，写者无法
    忠实复现 MUP 的场区管辖集合，与其静默错算不如 fail-closed；MUP UI 不产生多环文件。
    属性只查存在性与类型（缺失会让 MUP 读取器抛异常），不查与 CLI 参数是否一致。
    """
    if not isinstance(payload, dict):
        return _structure_invalid(
            f"GeoJSON 顶层必须是 FeatureCollection 对象: 实际={_describe(payload)}",
            reason="feature_collection_type",
            actual=_describe(payload),
        )
    top_type = payload.get("type")
    if top_type != "FeatureCollection":
        return _structure_invalid(
            f"GeoJSON 顶层必须是 FeatureCollection: 实际 type={_describe(top_type)}",
            reason="feature_collection_type",
            actual=_describe(top_type),
        )
    features = payload.get("features")
    if not isinstance(features, list):
        return _structure_invalid(
            f"GeoJSON features 必须是数组: 实际={_describe(features)}",
            reason="feature_collection_features",
            actual=_describe(features),
        )
    if len(features) != 1:
        return _structure_invalid(
            f"GeoJSON 仅支持单要素（FeatureCollection.features 长度必须为 1）: 实际={len(features)}",
            reason="single_feature",
            actual=len(features),
        )

    feature = features[0]
    if not isinstance(feature, dict):
        return _structure_invalid(
            f"GeoJSON 唯一要素必须是 Feature 对象: 实际={_describe(feature)}",
            reason="feature_object",
            actual=_describe(feature),
        )
    feature_type = feature.get("type")
    if feature_type != "Feature":
        return _structure_invalid(
            f"GeoJSON 唯一要素 type 必须是 Feature: 实际={_describe(feature_type)}",
            reason="feature_object",
            actual=_describe(feature_type),
        )

    # 属性只校验存在性与类型，不校验取值：MUP 读取器无条件取
    # Attributes["Name"|"DMean"|"HMean"]（MTDWRAAnalysisLargeParkFileReader::Read,
    # RVA 0x8B29/0x8B44/0x8B5B），缺键即 NetTopologySuite AttributesTable::GetValue
    # 抛 ArgumentException("Attribute x not exists!")，整条综合计算终止。
    # 而这三个值不被计算侧消费（MTDWRAAnalysisBlockMainCreateWRInputs::
    # CreateWRLargeParkModel 的 DMean/HMean/Z0/Ibl1/Ibl2 全部取自
    # LargeParkParameters 即 DB 行），所以不与 --park-name/--d-mean/--h-mean 比对。
    properties = feature.get("properties")
    if not isinstance(properties, dict):
        return _structure_invalid(
            f"GeoJSON Feature.properties 必须是对象: 实际={_describe(properties)}",
            reason="attributes_object",
            actual=_describe(properties),
        )
    attribute_name = properties.get("Name")
    if not isinstance(attribute_name, str):
        return _structure_invalid(
            "GeoJSON properties.Name 必须是字符串（MUP 读取器 castclass System.String）: "
            f"实际={_describe(attribute_name)}",
            reason="attribute_name",
            actual=_describe(attribute_name),
        )
    for attribute_key in ("DMean", "HMean"):
        attribute_value = properties.get(attribute_key)
        if (isinstance(attribute_value, bool)
                or not isinstance(attribute_value, (int, float))
                or not math.isfinite(float(attribute_value))):
            return _structure_invalid(
                f"GeoJSON properties.{attribute_key} 必须是有限数值"
                f"（MUP 读取器 unbox.any System.Double）: 实际={_describe(attribute_value)}",
                reason="attribute_number",
                attribute=attribute_key,
                actual=_describe(attribute_value),
            )

    geometry = feature.get("geometry")
    if not isinstance(geometry, dict):
        return _structure_invalid(
            f"GeoJSON geometry 必须是对象: 实际={_describe(geometry)}",
            reason="geometry_object",
            actual=_describe(geometry),
        )
    geom_type = geometry.get("type")
    if geom_type == "MultiPolygon":
        return _structure_invalid(
            "GeoJSON geometry.type=MultiPolygon 不受支持: MUP 读取器强转 IPolygon 会失败，且计算侧只用单个 ExteriorRing",
            reason="multipolygon_unsupported",
            actual=geom_type,
        )
    if geom_type != "Polygon":
        return _structure_invalid(
            f"GeoJSON geometry.type 必须是 Polygon: 实际={_describe(geom_type)}",
            reason="polygon_type",
            actual=_describe(geom_type),
        )

    rings = geometry.get("coordinates")
    if not isinstance(rings, list) or not rings:
        return _structure_invalid(
            f"Polygon.coordinates 必须是非空数组: 实际={_describe(rings)}",
            reason="exterior_ring_type",
            actual=_describe(rings),
        )
    if len(rings) != 1:
        return _structure_invalid(
            "Polygon 只支持单外环，不接受内环（holes）: MUP 取边（GetEdgesFromLargePark）"
            "只用 ExteriorRing，而包含判定（GetPointsInLargePark）用 "
            "Polygon.Buffer(1.0).Intersects 会保留大洞，两侧口径不一致，"
            f"写者无法忠实复现; 实际环数={len(rings)}",
            reason="inner_rings_unsupported",
            actual=len(rings),
        )
    exterior = rings[0]
    if not isinstance(exterior, list):
        return _structure_invalid(
            f"Polygon 外环 coordinates[0] 必须是数组: 实际={_describe(exterior)}",
            reason="exterior_ring_type",
            actual=_describe(exterior),
        )
    if len(exterior) < 4:
        return _structure_invalid(
            f"Polygon 外环有效点不足（含闭合点至少 4 个）: 实际={len(exterior)}",
            reason="ring_point_count",
            actual=len(exterior),
        )

    points: list[Coord] = []
    for index, raw_point in enumerate(exterior):
        point = _xy(raw_point)
        if point is None:
            return _structure_invalid(
                f"Polygon 外环坐标[{index}] 必须是两个有限数值 [X, Y]: 实际={_describe(raw_point)}",
                reason="coordinate_pair",
                index=index,
                actual=_describe(raw_point),
            )
        points.append(point)

    first, last = points[0], points[-1]
    closure_gap = math.hypot(first[0] - last[0], first[1] - last[1])
    if closure_gap > CLOSURE_TOLERANCE_M:
        return _structure_invalid(
            f"Polygon 外环未闭合（容差 {CLOSURE_TOLERANCE_M:g} 米）: "
            f"首点={first}, 尾点={last}, 距离={closure_gap:g}",
            reason="ring_not_closed",
            first=list(first),
            last=list(last),
            closure_gap_m=closure_gap,
        )

    for index, (x, y) in enumerate(points):
        ax, ay = abs(x), abs(y)
        if not (MIN_PROJECTED_COORD_MAGNITUDE <= ax <= MAX_PROJECTED_COORD_MAGNITUDE
                and MIN_PROJECTED_COORD_MAGNITUDE <= ay <= MAX_PROJECTED_COORD_MAGNITUDE):
            return _structure_invalid(
                f"Polygon 坐标[{index}] 疑似经纬度/单位错误: [X, Y]=[{x:g}, {y:g}], "
                f"|X|={ax:g}, |Y|={ay:g}; 要求 |X| 与 |Y| 均在 "
                f"{MIN_PROJECTED_COORD_MAGNITUDE:g}..{MAX_PROJECTED_COORD_MAGNITUDE:g} 米",
                reason="coordinate_magnitude",
                index=index,
                actual=[x, y],
            )

    # 鞋带公式先平移到首点，避免 1e8 量级坐标的乘积相减把小面积抵消掉；
    # 闭合环的重复尾点不参与求和也不会改变面积。
    x0, y0 = points[0]
    shoelace = sum(
        (points[i - 1][0] - x0) * (points[i][1] - y0)
        - (points[i][0] - x0) * (points[i - 1][1] - y0)
        for i in range(1, len(points))
    )
    area_m2 = abs(shoelace) / 2.0
    if area_m2 <= 0.0:
        return _structure_invalid(
            f"Polygon 外环面积必须 > 0（点共线/重复会退化）: 实际面积={area_m2:g} 平方米, "
            f"外环点数={len(points)}",
            reason="degenerate_area",
            area_m2=area_m2,
            actual_points=[list(p) for p in points],
        )

    # 文件的 properties.Name 不参与写库：场区名沿用默认值 / --park-name，保持既有行为。
    park_name = default_name

    polygon = LargeParkPolygon(name=park_name, exterior_ring=tuple(points), area_m2=area_m2)
    return mw.ImportResult(
        True,
        mw.ImportCode.OK,
        "GeoJSON payload 校验通过",
        data={"polygon": polygon},
    )


def _point_on_segment(point: Coord, start: Coord, end: Coord) -> bool:
    """点到线段的距离用于 MUP 的 1 米边界容差。"""
    px, py = point
    x1, y1 = start
    x2, y2 = end
    dx, dy = x2 - x1, y2 - y1
    length_squared = dx * dx + dy * dy
    if length_squared == 0.0:
        return math.hypot(px - x1, py - y1) <= BOUNDARY_TOLERANCE_M
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / length_squared))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy)) <= BOUNDARY_TOLERANCE_M


def _point_in_ring(point: Coord, ring: Sequence[Coord]) -> bool:
    """射线法判定内部；含边界，边界按 1 米容差与 MUP Buffer(1.0) 对齐。"""
    px, py = point
    inside = False
    for i in range(1, len(ring)):
        start, end = ring[i - 1], ring[i]
        if _point_on_segment(point, start, end):
            return True
        x1, y1 = start
        x2, y2 = end
        if (y1 > py) != (y2 > py):
            crossing_x = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < crossing_x:
                inside = not inside
    return inside


def validate_turbine_coverage(polygon: LargeParkPolygon,
                              turbines: Sequence[TurbinePoint]) -> mw.ImportResult:
    """纯坐标校验：场区内（含边界）风机数必须至少为 2。"""
    inside = [t for t in turbines if _point_in_ring((t.x, t.y), polygon.exterior_ring)]
    if len(inside) < MIN_TURBINES_IN_PARK:
        return mw.ImportResult(
            False,
            mw.ImportCode.PRECONDITION,
            f"场区内风机数 = {len(inside)}，要求 ≥ {MIN_TURBINES_IN_PARK}；"
            f"综合元素坐标总数 = {len(turbines)}",
            issues=[mw.ImportIssue(
                mw.ImportCode.PRECONDITION,
                f"场区内风机数 = {len(inside)}，要求 ≥ {MIN_TURBINES_IN_PARK}",
                {"inside_count": len(inside), "total_count": len(turbines)},
            )],
        )
    return mw.ImportResult(
        True,
        mw.ImportCode.OK,
        f"场区内风机数 = {len(inside)}，满足 ≥ {MIN_TURBINES_IN_PARK}",
        data={"inside_count": len(inside)},
    )


def atomic_write(target_path: Path | str, data: bytes) -> str:
    """使用临时文件 + rename 原子写入磁盘，并返回内容 SHA-256 摘要。"""
    target = Path(os.path.realpath(os.path.abspath(str(target_path))))
    target.parent.mkdir(parents=True, exist_ok=True)
    sha256 = hashlib.sha256(data).hexdigest()

    # 临时文件建在同一父目录下，确保在同一文件系统分区，满足原子 rename 条件
    temp_path = target.with_name(f"{target.name}.tmp_{uuid.uuid4().hex}")
    try:
        with open(temp_path, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, target)
    except Exception:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise
    return sha256


@dataclass
class LargeParkSpec:
    """大风场尾流配置导入参数规格。"""
    db: str
    analysis: str
    park_name: str = DEFAULT_PARK_NAME
    h_mean: float = 100.0
    d_mean: float = 100.0
    z0: float = 0.05
    h_start: float = 0.0
    ibl1: float = 0.05
    ibl2: float = 0.3
    thrust_curve: Optional[str] = None
    polygon_geojson: Optional[Path] = None
    data_root: Path = Path(DEFAULT_DATA_ROOT)
    # MUP 用户工作区（local_<用户>_<GUID>）。显式给出时优先，不再从 data_root 推断。
    vault_root: Optional[Path] = None
    # 显式选择非密度推力曲线时的强制开关。MUP 的大风场编辑视图对
    # LargeParkThrustCurve 做 isinst 后要求非空（见 build_plan 里的 IL 注释），
    # 非密度曲线会让 GUI 报 ThrustCurveShouldBeDefined，所以默认拒绝。
    allow_non_density_curve: bool = False

    def validate(self) -> list[mw.ImportIssue]:
        """兼容既有调用方：返回全部规格与 GeoJSON payload 校验问题。"""
        return _evaluate_spec(self).issues


def _spec_issues(spec: LargeParkSpec) -> list[mw.ImportIssue]:
    issues: list[mw.ImportIssue] = []
    if not str(spec.db or "").strip():
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "数据库名 (--db) 不能为空"))
    if not str(spec.analysis or "").strip():
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "目标综合 (--analysis) 不能为空"))
    if not str(spec.park_name or "").strip():
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "场区名称 (--park-name) 不能为空"))
    if spec.h_mean <= 0:
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"平均风机轮毂高度 (--h-mean) 必须大于 0: {spec.h_mean}"))
    if spec.d_mean <= 0:
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"平均风轮直径 (--d-mean) 必须大于 0: {spec.d_mean}"))
    if spec.z0 <= 0:
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"中尺度粗糙度 (--z0) 必须大于 0: {spec.z0}"))
    if spec.h_start < 0:
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"内部边界层起始高度 (--h-start) 不能为负: {spec.h_start}"))
    if spec.ibl1 < 0 or spec.ibl2 < 0:
        issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"内部边界层增长率 (--ibl1, --ibl2) 不能为负: {spec.ibl1}, {spec.ibl2}"))
    return issues


def _evaluate_spec(spec: LargeParkSpec) -> mw.ImportResult:
    """规格与 GeoJSON payload 的解析边界：build_plan 一次读盘、一次结构校验。"""
    issues = _spec_issues(spec)
    raw_bytes: Optional[bytes] = None
    polygon: Optional[LargeParkPolygon] = None

    if spec.polygon_geojson is not None:
        loaded = load_polygon_geojson(spec.polygon_geojson)
        if not loaded.ok:
            issues.extend(loaded.issues)
        else:
            validated = validate_geojson_payload(loaded.data["payload"], spec.park_name)
            if not validated.ok:
                issues.extend(validated.issues)
            else:
                raw_bytes = loaded.data["raw_bytes"]
                polygon = validated.data["polygon"]

    if issues:
        return mw.ImportResult(False, issues[0].code, issues[0].message, issues=issues)
    return mw.ImportResult(
        True,
        mw.ImportCode.OK,
        "输入规格与 GeoJSON payload 校验通过",
        data={"raw_bytes": raw_bytes, "polygon": polygon},
    )


@dataclass
class LargeParkFilePlan:
    """场区多边形物理文件与 Files 表写入计划。"""
    file_id: str
    source_path: Path
    rel_path: str
    target_path: Path
    size_bytes: int
    sha256: str
    md5_hex: str
    discriminator: str = DISC_LARGEPARK_FILE

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_id": self.file_id,
            "source_path": str(self.source_path),
            "rel_path": self.rel_path,
            "target_path": str(self.target_path),
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "md5": self.md5_hex,
            "discriminator": self.discriminator,
        }


@dataclass
class LargeParkPlan:
    """大风场尾流完整执行计划。"""
    spec: LargeParkSpec
    wra_id: str
    wra_name: str
    synthesis_number: int
    case_id: str
    action: str  # "INSERT" | "UPDATE"
    lp_id: str
    thrust_curve_id: Optional[str]
    thrust_curve_info: Optional[dict[str, Any]]
    file_plan: Optional[LargeParkFilePlan]
    sql: str
    rollback_sql: str
    old_values: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wra_id": self.wra_id,
            "wra_name": self.wra_name,
            "synthesis_number": self.synthesis_number,
            "case_id": self.case_id,
            "action": self.action,
            "lp_id": self.lp_id,
            "park_name": self.spec.park_name,
            "parameters": {
                "h_mean": self.spec.h_mean,
                "d_mean": self.spec.d_mean,
                "z0": self.spec.z0,
                "h_start": self.spec.h_start,
                "ibl1": self.spec.ibl1,
                "ibl2": self.spec.ibl2,
            },
            "thrust_curve_id": self.thrust_curve_id,
            "thrust_curve_info": self.thrust_curve_info,
            "file_plan": self.file_plan.to_dict() if self.file_plan else None,
            "sql": self.sql,
            "rollback_sql": self.rollback_sql,
            "old_values": self.old_values,
            "notes": list(self.notes),
        }


def resolve_analysis(db: str, selector: str) -> dict[str, Any]:
    """解析目标综合（支持 GUID、综合序号、综合名称）。未找到时报错并列出可用综合。"""
    sql = (
        "SELECT a.Id, a.Name, a.SynthesisNumber, a.ComputationObject_Id, c.Parent_Id AS Case_Id "
        "FROM dbo.WRAAnalysis a "
        "JOIN dbo.ComputationObject c ON c.Id = a.ComputationObject_Id "
        "ORDER BY a.SynthesisNumber;"
    )
    rows = _rows(db, sql)
    if not rows:
        raise LookupError(f"数据库 {db} 中没有任何 WRAAnalysis 综合记录")

    analyses = [
        {
            "id": r[0],
            "name": r[1],
            "number": int(r[2]),
            "co_id": r[3],
            "case_id": r[4],
        }
        for r in rows
    ]

    target = selector.strip()
    matched = [
        a for a in analyses
        if a["id"].lower() == target.lower()
        or str(a["number"]) == target
        or a["name"] == target
    ]

    if not matched:
        candidates = ", ".join(f"{a['name']}(序号={a['number']}, Id={a['id']})" for a in analyses)
        raise LookupError(f"未找到目标综合 '{selector}'；数据库 {db} 中可用综合: {candidates}")

    return matched[0]


_CURVE_SELECT_BASE = (
    "SELECT "
    "  c.Id AS Curve_Id, "
    "  c.Version AS Curve_Version, "
    "  c.AirDensity, "
    "  c.Discriminator, "
    "  col.Id AS Collection_Id, "
    "  COALESCE(wt.Name, wra_wt.Name, 'UNKNOWN') AS Turbine_Name "
    "FROM dbo.WTTypeCurve c "
    "JOIN dbo.WTTypeCurveCollection col ON c.WTTypeCurveCollection_Id = col.Id "
    "LEFT JOIN dbo.WTType wt ON wt.ThrustCurves_Id = col.Id "
    "LEFT JOIN dbo.WRAWTType wra_wt ON wra_wt.ThrustCurves_Id = col.Id"
)

_CURVE_SELECT_BY_ID = (
    f"{_CURVE_SELECT_BASE} "
    "WHERE c.Id = {lit};"
)

_CURVE_SELECT_AIR_DENSITY = (
    f"{_CURVE_SELECT_BASE} "
    "WHERE c.Discriminator = 'MUPWindTurbineTypeAirDensityCurve' "
    "ORDER BY Turbine_Name, c.AirDensity;"
)

MAX_CURVE_CANDIDATES = 12
_GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _parse_curve_row(r: list[str]) -> dict[str, Any]:
    density = float(r[2]) if len(r) > 2 and r[2] and r[2] != "NULL" else None
    return {
        "id": r[0],
        "version": r[1],
        "air_density": density,
        "discriminator": r[3],
        "collection_id": r[4],
        "turbine_name": r[5],
    }


def _format_curve_candidates(curves: Sequence[dict[str, Any]], max_items: int = MAX_CURVE_CANDIDATES) -> str:
    lines = [
        f"  - {c['id']}: 机型={c['turbine_name']}, 密度={c['air_density']}, 版本={c['version']}"
        for c in curves[:max_items]
    ]
    if len(curves) > max_items:
        remaining = len(curves) - max_items
        lines.append(f"  …另有 {remaining} 条，未列出；请直接传曲线 GUID（--thrust-curve <GUID>）")
    return "\n".join(lines)


def resolve_thrust_curve(db: str, selector: Optional[str]) -> tuple[Optional[str], Optional[dict[str, Any]], list[dict[str, Any]]]:
    """按库解析推力曲线。找不到时抛出包含候选列表的 LookupError。"""
    if not selector or not selector.strip():
        rows = _rows(db, _CURVE_SELECT_AIR_DENSITY)
        curves = [_parse_curve_row(r) for r in rows]
        return None, None, curves

    target = selector.strip()

    # 1. 精确 GUID 匹配：按 Id 查，不带 Discriminator 过滤，只取 1 行，不再拉 47k 行
    if _GUID_RE.match(target):
        rows = _rows(db, _CURVE_SELECT_BY_ID.format(lit=_lit(target)))
        if rows:
            curve = _parse_curve_row(rows[0])
            return curve["id"], curve, []
        # GUID 在库中不存在：拉密度曲线候选并抛 LookupError，点名 GUID 不存在
        density_rows = _rows(db, _CURVE_SELECT_AIR_DENSITY)
        curves = [_parse_curve_row(r) for r in density_rows]
        cands_text = _format_curve_candidates(curves)
        raise LookupError(
            f"推力曲线 GUID '{target}' 在 dbo.WTTypeCurve 中不存在；"
            f"数据库 {db} 中可用候选推力曲线 (共 {len(curves)} 条):\n{cands_text}"
        )

    # 非 GUID：在空气密度曲线中做匹配
    rows = _rows(db, _CURVE_SELECT_AIR_DENSITY)
    curves = [_parse_curve_row(r) for r in rows]

    # 2. 组合文本全称匹配，例如 "WT6250D220-Test (1.225)"
    for c in curves:
        comb1 = f"{c['turbine_name']} ({c['air_density']})"
        comb2 = f"{c['turbine_name']} ({c['air_density']:.3f})" if c["air_density"] is not None else ""
        comb3 = f"{c['turbine_name']} {c['version']}"
        if target.lower() in (comb1.lower(), comb2.lower(), comb3.lower()):
            return c["id"], c, curves

    # 3. 按机型名匹配 (Turbine_Name)
    by_turbine = [c for c in curves if c["turbine_name"].lower() == target.lower()]
    if len(by_turbine) == 1:
        return by_turbine[0]["id"], by_turbine[0], curves
    elif len(by_turbine) > 1:
        cands = _format_curve_candidates(by_turbine)
        raise LookupError(f"推力曲线选择器 '{selector}' 匹配到多个机型曲线候选 (共 {len(by_turbine)} 条)（请指定曲线 GUID 或密度）：\n{cands}")

    # 4. 按版本号匹配 (Version)
    by_version = [c for c in curves if c["version"].lower() == target.lower()]
    if len(by_version) == 1:
        return by_version[0]["id"], by_version[0], curves

    # 未找到，列出全部候选（截断输出）
    cands_all = _format_curve_candidates(curves)
    raise LookupError(f"未找到推力曲线 '{selector}'；数据库 {db} 中可用候选推力曲线 (共 {len(curves)} 条):\n{cands_all}")


def inspect_largepark_config(db: str, wra_id: str, park_name: str) -> Optional[dict[str, Any]]:
    """查询指定综合下是否存在同名场区配置。"""
    sql = (
        "SELECT "
        "  Id, "
        "  LargeParkParameters_Name, "
        "  LargeParkParameters_HMean, "
        "  LargeParkParameters_DMean, "
        "  LargeParkParameters_Z0, "
        "  LargeParkParameters_HStart, "
        "  LargeParkParameters_Ibl1, "
        "  LargeParkParameters_Ibl2, "
        "  LargeParkThrustCurve_Id, "
        "  WRAAnalysis_Id "
        "FROM dbo.WRAAnalysisLargeParkConfiguration "
        f"WHERE WRAAnalysis_Id = {_lit(wra_id)};"
    )
    rows = _rows(db, sql)
    for r in rows:
        name = r[1]
        if name == park_name:
            return {
                "id": r[0],
                "name": r[1],
                "h_mean": float(r[2]),
                "d_mean": float(r[3]),
                "z0": float(r[4]),
                "h_start": float(r[5]),
                "ibl1": float(r[6]),
                "ibl2": float(r[7]),
                "thrust_curve_id": r[8] if r[8] and r[8] != "NULL" else None,
                "wra_id": r[9],
            }
    return None


def inspect_largepark_file(db: str, lp_id: str) -> Optional[dict[str, Any]]:
    """查询指定场区是否已有 Files 记录关联。"""
    # Hash 是 varbinary：直接选它会走「0x + 原始字节」的文本通道，解码有损
    # （实测只剩 0xF6）。用样式 2 取裸 hex，回滚才能原样写回。
    sql = (
        "SELECT Id, Path, RemoteStatus, CONVERT(varchar(64), Hash, 2), Size, "
        "Discriminator, LargeParkFile_Id "
        "FROM dbo.Files "
        f"WHERE LargeParkFile_Id = {_lit(lp_id)};"
    )
    rows = _rows(db, sql)
    if rows:
        r = rows[0]
        return {
            "id": r[0],
            "path": r[1],
            "remote_status": int(r[2]),
            "hash": r[3],
            "size": int(r[4]),
            "discriminator": r[5],
            "large_park_file_id": r[6],
        }
    return None


def inspect_parameters(db: str, wra_id: str) -> int:
    """查询既有综合参数的 Wake_LargeParkComputation 当前值。"""
    sql = f"SELECT Wake_LargeParkComputation FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id = {_lit(wra_id)};"
    rows = _rows(db, sql)
    if rows and rows[0]:
        return int(rows[0][0])
    return 0


def inspect_analysis_turbine_coordinates(db: str, wra_id: str) -> list[TurbinePoint]:
    """只读查询综合快照中风机元素的投影坐标，复用模块既定 _rows 查询通道。"""
    sql = (
        "SELECT e.Id, e.Label, e.Point_X, e.Point_Y "
        "FROM dbo.WRAAnalysisElements wae "
        "JOIN dbo.Elements e ON e.Id = wae.Element_Id "
        f"WHERE wae.WRAAnalysis_Id = {_lit(wra_id)} "
        f"AND e.Discriminator = {_lit(DISC_TURBINE_ELEMENT)} "
        "ORDER BY e.Label;"
    )
    rows = _rows(db, sql)
    turbines: list[TurbinePoint] = []
    for index, row in enumerate(rows):
        if len(row) < 4:
            raise ValueError(f"风机坐标查询结果列数不足: row[{index}]={row!r}")
        try:
            x, y = float(row[2]), float(row[3])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"风机坐标不是有限数值: row[{index}]={row!r}") from exc
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"风机坐标不是有限数值: row[{index}]={row!r}")
        turbines.append(TurbinePoint(element_id=row[0], label=row[1], x=x, y=y))
    return turbines


def _ftp_vault_refusal(vault_root) -> Optional[str]:
    """large-park 多边形落点必须是本地 ``local_<用户>_<GUID>`` 工作区。

    FTP vault 形态（内网路线 C）下没有可用的本地工作区语义；本轮 fail-closed，
    绝不把字节写进 MUP（FTP）读不到的本地目录。
    """
    text = str(vault_root or "").strip()
    if mvw.is_ftp_uri(text):
        return ("--vault-root 是 FTP 地址（{}）：large-park 多边形文件需要本地 "
                "local_<用户>_<GUID> 工作区，本轮不支持 FTP vault 写入；"
                "请改用本地工作区或移除大风场 GeoJSON 输入".format(text))
    if text:
        return None
    if str(os.environ.get(mvw.KIND_ENV) or "").strip().lower() == mvw.KIND_FTP:
        return ("连接配置声明的 vault 类型是 FTP（{}={}）；large-park 多边形文件需要显式 "
                "--mup-vault-root 本地用户工作区，本轮不支持 FTP vault 写入"
                .format(mvw.KIND_ENV, mvw.KIND_FTP))
    for name in ("MUP_VAULT_URI", "MUP_SEND_VAULT_URI"):
        value = str(os.environ.get(name) or "").strip()
        if mvw.is_ftp_uri(value):
            return ("连接配置声明的 vault 是 FTP（{}）；large-park 多边形文件需要显式 "
                    "--mup-vault-root 本地用户工作区，本轮不支持 FTP vault 写入"
                    .format(name))
    return None


def build_plan(spec: LargeParkSpec) -> mw.ImportResult:
    """生成大风场尾流参数与多边形文件计划（纯规划，不执行任何写操作）。"""
    evaluated = _evaluate_spec(spec)
    if not evaluated.ok:
        return evaluated
    raw_bytes: Optional[bytes] = evaluated.data["raw_bytes"]
    polygon: Optional[LargeParkPolygon] = evaluated.data["polygon"]

    # 1. 解析目标综合
    try:
        wra = resolve_analysis(spec.db, spec.analysis)
    except (LookupError, RuntimeError, ValueError) as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))

    wra_id = wra["id"]
    wra_name = wra["name"]
    synthesis_number = wra["number"]
    case_id = wra["case_id"]

    # 1b. 场区覆盖机位：必须在写库计划生成前 fail-closed。
    if polygon is not None:
        try:
            turbines = inspect_analysis_turbine_coordinates(spec.db, wra_id)
        except (RuntimeError, ValueError) as exc:
            return mw.ImportResult(
                False,
                mw.ImportCode.DB_GUARD,
                f"无法读取综合 {wra_id} 的风机元素坐标（fail-closed）: {exc}",
            )
        covered = validate_turbine_coverage(polygon, turbines)
        if not covered.ok:
            return covered

    # 2. 解析推力曲线
    try:
        thrust_curve_id, thrust_curve_info, _ = resolve_thrust_curve(spec.db, spec.thrust_curve)
    except (LookupError, RuntimeError, ValueError) as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))

    # 3. 查询既有状态与 upsert 判定
    try:
        existing_lp = inspect_largepark_config(spec.db, wra_id, spec.park_name)
        old_wake = inspect_parameters(spec.db, wra_id)
    except (RuntimeError, ValueError) as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取目标库写前状态: {exc}")

    if existing_lp is not None:
        action = "UPDATE"
        lp_id = existing_lp["id"]
        old_values = dict(existing_lp)
        old_values["old_wake"] = old_wake
    else:
        action = "INSERT"
        lp_id = str(uuid.uuid4())
        old_values = {"old_wake": old_wake}

    # 4. 多边形文件计划（若指定 GeoJSON）
    file_plan: Optional[LargeParkFilePlan] = None
    try:
        existing_file = inspect_largepark_file(spec.db, lp_id) if action == "UPDATE" else None
    except (RuntimeError, ValueError) as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取目标库多边形文件状态: {exc}")

    if spec.polygon_geojson is not None:
        geojson_path = Path(spec.polygon_geojson)
        if raw_bytes is None or polygon is None:
            return mw.ImportResult(
                False,
                mw.ImportCode.INPUT,
                "多边形 GeoJSON payload 未通过解析，不能生成文件计划",
            )
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        md5_bytes = hashlib.md5(raw_bytes).digest()
        md5_hex = md5_bytes.hex()
        size_bytes = len(raw_bytes)

        if existing_file is not None:
            file_id = existing_file["id"]
            old_values["file"] = dict(existing_file)
        else:
            file_id = str(uuid.uuid4())

        refusal = _ftp_vault_refusal(spec.vault_root)
        if refusal:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD, refusal)
        try:
            file_root = resolve_file_root(spec.data_root, spec.vault_root)
        except (ValueError, OSError) as exc:
            return mw.ImportResult(
                False, mw.ImportCode.INPUT, f"多边形文件落点无法确定: {exc}"
            )
        rel_path = f"DATAFILES\\LARGEPARK\\{file_id}_largePark.json"
        target_path = file_root / "DATAFILES" / "LARGEPARK" / f"{file_id}_largePark.json"

        file_plan = LargeParkFilePlan(
            file_id=file_id,
            source_path=geojson_path,
            rel_path=rel_path,
            target_path=target_path,
            size_bytes=size_bytes,
            sha256=sha256,
            md5_hex=md5_hex,
            discriminator=DISC_LARGEPARK_FILE,
        )

    # 4b. 有效状态判定（硬前置 fail-closed）：生成写 SQL 之前必须拦截缺项
    effective_thrust_id = thrust_curve_id
    if not effective_thrust_id and action == "UPDATE" and existing_lp is not None:
        effective_thrust_id = existing_lp.get("thrust_curve_id")

    effective_file = file_plan if file_plan is not None else (existing_file if action == "UPDATE" else None)

    missing_preconditions: list[str] = []
    if not effective_thrust_id:
        missing_preconditions.append(
            "缺少推力曲线 (LargeParkThrustCurve_Id)：请传 --thrust-curve，或既有场区已有曲线"
        )
    if not effective_file:
        missing_preconditions.append(
            "缺少多边形文件 (Files/MTDWRAAnalysisLargeParkFile)：请传 --polygon-geojson，或既有场区已有文件"
        )

    if missing_preconditions:
        msg = "大风场尾流硬前置不满足 (fail-closed): " + "；".join(missing_preconditions)
        issues = [
            mw.ImportIssue(mw.ImportCode.PRECONDITION, item)
            for item in missing_preconditions
        ]
        return mw.ImportResult(
            False,
            mw.ImportCode.PRECONDITION,
            msg,
            issues=issues,
        )

    # 4c. 非密度曲线闸门
    # MUP 侧语义（已用 1.10.1 DLL IL 取证）：
    #   · FK：LargeParkThrustCurve_Id -> dbo.WTTypeCurve.Id（任意 Discriminator 都满足 FK）。
    #   · 计算侧 MTDWRAAnalysisServices.MTDWRAAnalysisBlockMainCreateWRInputs::CreateWRLargeParkModel
    #     调用 MTDWindTurbineTypeCurve::GetCurveValues()（基类虚方法）⇒ 存的曲线是什么类型就
    #     用它的曲线值，不会因类型不同而崩。
    #   · GUI 侧 MTDWRAAnalysisWpf.MTDWRAAnalysisWakeEffectLargeParkViewModel::SetAndFillFrom
    #     对 get_LargeParkThrustCurve() 做 isinst MTDWindTurbineTypeAirDensityCurve：
    #     非密度曲线 → RepresentativeCurve = null；构造函数注册的校验规则
    #     <.ctor>b__9_3 对它 Assert "ThrustCurveShouldBeDefined"，GUI 亮校验错误；
    #     CreateModelObject 也因 null 跳过 SetThrustCurve（保存不会更新曲线）。
    #   结论：非密度曲线不是受支持的库内状态。显式选择时默认拒绝，只有调用方明确
    #   要求（--allow-non-density-curve）才写，并保留告警。沿用既有场区曲线
    #   （未显式给 --thrust-curve）时不额外拦——那行本来就已是该状态。
    notes: list[str] = []
    if effective_thrust_id and thrust_curve_info is None and action == "UPDATE":
        try:
            tc_rows = _rows(spec.db, _CURVE_SELECT_BY_ID.format(lit=_lit(effective_thrust_id)))
            if tc_rows:
                thrust_curve_info = _parse_curve_row(tc_rows[0])
        except Exception:
            pass

    if thrust_curve_info:
        disc = thrust_curve_info.get("discriminator")
        if disc and disc != "MUPWindTurbineTypeAirDensityCurve":
            explicit_selector = bool(str(spec.thrust_curve or "").strip())
            if explicit_selector and not spec.allow_non_density_curve:
                msg = (
                    f"推力曲线 {effective_thrust_id} 存在，但类型是 {disc}，不是 "
                    "MUPWindTurbineTypeAirDensityCurve。MUP 大风场编辑视图对该曲线做 "
                    "isinst 后要求非空（IL: MTDWRAAnalysisWpf!MTDWRAAnalysisWakeEffect"
                    "LargeParkViewModel::<.ctor>b__9_3 → RuleResult.Assert(..., "
                    "ThrustCurveShouldBeDefined)）：用非密度曲线会在 GUI 报「推力曲线必须"
                    "定义」，保存时也不会更新该曲线。请改用空气密度曲线；确需强制写入加 "
                    "--allow-non-density-curve；沿用既有场区曲线时省略 --thrust-curve。"
                )
                return mw.ImportResult(
                    False, mw.ImportCode.INPUT, msg,
                    issues=[mw.ImportIssue(mw.ImportCode.INPUT, msg)],
                )
            notes.append(
                f"推力曲线 {effective_thrust_id} 的类型是 {disc}，不是 "
                "MUPWindTurbineTypeAirDensityCurve；计算侧 GetCurveValues 会用它，但 "
                "MUP 大风场编辑视图会报 ThrustCurveShouldBeDefined（IL: isinst 失败 → "
                "RepresentativeCurve=null）且保存时不会更新曲线。"
                + ("已按 --allow-non-density-curve 强制写入。" if explicit_selector else
                   "本行是既有场区配置沿用的曲线，未改动该值。")
            )

    # 5. 组装 SQL 与回滚 SQL
    sql_lines = [
        "BEGIN TRANSACTION;",
        f"UPDATE dbo.WRAAnalysisParameters SET Wake_LargeParkComputation = 1 WHERE WRAAnalysis_Id = {_lit(wra_id)};",
    ]

    rollback_lines = [
        "BEGIN TRANSACTION;",
    ]

    # LargeParkConfiguration 语句
    if action == "INSERT":
        sql_lines.append(
            "INSERT INTO dbo.WRAAnalysisLargeParkConfiguration ("
            "Id, LargeParkParameters_Name, LargeParkParameters_HMean, LargeParkParameters_DMean, "
            "LargeParkParameters_Z0, LargeParkParameters_HStart, LargeParkParameters_Ibl1, "
            "LargeParkParameters_Ibl2, LargeParkThrustCurve_Id, WRAAnalysis_Id"
            ") VALUES ("
            f"{_lit(lp_id)}, {_sql_text(spec.park_name)}, {_num(spec.h_mean)}, {_num(spec.d_mean)}, "
            f"{_num(spec.z0)}, {_num(spec.h_start)}, {_num(spec.ibl1)}, "
            f"{_num(spec.ibl2)}, {_lit(thrust_curve_id)}, {_lit(wra_id)}"
            ");"
        )
        rollback_largepark = f"DELETE FROM dbo.WRAAnalysisLargeParkConfiguration WHERE Id = {_lit(lp_id)};"
    else:
        sql_lines.append(
            "UPDATE dbo.WRAAnalysisLargeParkConfiguration SET "
            f"LargeParkParameters_Name = {_sql_text(spec.park_name)}, "
            f"LargeParkParameters_HMean = {_num(spec.h_mean)}, "
            f"LargeParkParameters_DMean = {_num(spec.d_mean)}, "
            f"LargeParkParameters_Z0 = {_num(spec.z0)}, "
            f"LargeParkParameters_HStart = {_num(spec.h_start)}, "
            f"LargeParkParameters_Ibl1 = {_num(spec.ibl1)}, "
            f"LargeParkParameters_Ibl2 = {_num(spec.ibl2)}, "
            f"LargeParkThrustCurve_Id = {_lit(effective_thrust_id)} "
            f"WHERE Id = {_lit(lp_id)};"
        )
        assert existing_lp is not None
        rollback_largepark = (
            "UPDATE dbo.WRAAnalysisLargeParkConfiguration SET "
            f"LargeParkParameters_Name = {_sql_text(existing_lp['name'])}, "
            f"LargeParkParameters_HMean = {_num(existing_lp['h_mean'])}, "
            f"LargeParkParameters_DMean = {_num(existing_lp['d_mean'])}, "
            f"LargeParkParameters_Z0 = {_num(existing_lp['z0'])}, "
            f"LargeParkParameters_HStart = {_num(existing_lp['h_start'])}, "
            f"LargeParkParameters_Ibl1 = {_num(existing_lp['ibl1'])}, "
            f"LargeParkParameters_Ibl2 = {_num(existing_lp['ibl2'])}, "
            f"LargeParkThrustCurve_Id = {_lit(existing_lp['thrust_curve_id'])} "
            f"WHERE Id = {_lit(lp_id)};"
        )

    # Files 表语句
    rollback_file: Optional[str] = None
    if file_plan is not None:
        md5_bytes = bytes.fromhex(file_plan.md5_hex)
        if existing_file is not None:
            sql_lines.append(
                "UPDATE dbo.Files SET "
                f"Path = {_lit(file_plan.rel_path)}, "
                f"RemoteStatus = 0, "
                f"Hash = {_sql_hex(md5_bytes)}, "
                f"Size = {file_plan.size_bytes}, "
                f"Discriminator = {_lit(DISC_LARGEPARK_FILE)} "
                f"WHERE Id = {_lit(file_plan.file_id)};"
            )
            rollback_file = (
                "UPDATE dbo.Files SET "
                f"Path = {_lit(existing_file['path'])}, "
                f"RemoteStatus = {existing_file['remote_status']}, "
                f"Hash = {_sql_binary(existing_file['hash'])}, "
                f"Size = {existing_file['size']}, "
                f"Discriminator = {_lit(existing_file['discriminator'])} "
                f"WHERE Id = {_lit(file_plan.file_id)};"
            )
        else:
            sql_lines.append(
                "INSERT INTO dbo.Files ("
                "Id, Path, RemoteStatus, Hash, Size, Discriminator, LargeParkFile_Id"
                ") VALUES ("
                f"{_lit(file_plan.file_id)}, {_lit(file_plan.rel_path)}, 0, "
                f"{_sql_hex(md5_bytes)}, {file_plan.size_bytes}, "
                f"{_lit(DISC_LARGEPARK_FILE)}, {_lit(lp_id)}"
                ");"
            )
            rollback_file = f"DELETE FROM dbo.Files WHERE Id = {_lit(file_plan.file_id)};"

    sql_lines.append("COMMIT TRANSACTION;")

    # 回滚顺序严格逆序：外键子表 Files -> 父表 LargeParkConfiguration -> Parameters
    if rollback_file:
        rollback_lines.append(rollback_file)
    rollback_lines.append(rollback_largepark)
    rollback_lines.append(
        f"UPDATE dbo.WRAAnalysisParameters SET Wake_LargeParkComputation = {old_wake} WHERE WRAAnalysis_Id = {_lit(wra_id)};"
    )
    rollback_lines.append("COMMIT TRANSACTION;")

    plan = LargeParkPlan(
        spec=spec,
        wra_id=wra_id,
        wra_name=wra_name,
        synthesis_number=synthesis_number,
        case_id=case_id,
        action=action,
        lp_id=lp_id,
        thrust_curve_id=effective_thrust_id,
        thrust_curve_info=thrust_curve_info,
        file_plan=file_plan,
        sql="\n".join(sql_lines),
        rollback_sql="\n".join(rollback_lines),
        old_values=old_values,
        notes=notes,
    )

    return mw.ImportResult(
        True,
        mw.ImportCode.OK,
        f"已成功生成大风场尾流计划（综合: {wra_name}, 场区: {spec.park_name}, 模式: {action}）",
        data={"plan": plan.to_dict(), "plan_obj": plan, "notes": list(notes)},
    )


def _verify(db: str, plan: LargeParkPlan) -> mw.ImportResult:
    """写后校验：校验标志位、场区参数值与多边形文件行。"""
    # 1. 校验标志位
    wake_val = inspect_parameters(db, plan.wra_id)
    if wake_val != 1:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"Wake_LargeParkComputation 校验失败: 期望=1, 实际={wake_val}")

    # 2. 校验场区配置参数
    sql = (
        "SELECT "
        "  LargeParkParameters_HMean, LargeParkParameters_DMean, LargeParkParameters_Z0, "
        "  LargeParkParameters_HStart, LargeParkParameters_Ibl1, LargeParkParameters_Ibl2, "
        "  LargeParkThrustCurve_Id "
        "FROM dbo.WRAAnalysisLargeParkConfiguration "
        f"WHERE Id = {_lit(plan.lp_id)};"
    )
    rows = _rows(db, sql)
    if not rows:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"WRAAnalysisLargeParkConfiguration 未查到行: Id={plan.lp_id}")
    r = rows[0]
    h_mean, d_mean, z0, h_start, ibl1, ibl2 = [float(v) for v in r[:6]]
    tc_id = r[6] if r[6] and r[6] != "NULL" else None

    tol = 1e-3
    if abs(h_mean - plan.spec.h_mean) > tol:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"HMean 校验失败: 期望={plan.spec.h_mean}, 实际={h_mean}")
    if abs(d_mean - plan.spec.d_mean) > tol:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"DMean 校验失败: 期望={plan.spec.d_mean}, 实际={d_mean}")
    if abs(z0 - plan.spec.z0) > tol:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"Z0 校验失败: 期望={plan.spec.z0}, 实际={z0}")
    if abs(h_start - plan.spec.h_start) > tol:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"HStart 校验失败: 期望={plan.spec.h_start}, 实际={h_start}")
    if abs(ibl1 - plan.spec.ibl1) > tol:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"Ibl1 校验失败: 期望={plan.spec.ibl1}, 实际={ibl1}")
    if abs(ibl2 - plan.spec.ibl2) > tol:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"Ibl2 校验失败: 期望={plan.spec.ibl2}, 实际={ibl2}")
    if (tc_id or None) != (plan.thrust_curve_id or None):
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"ThrustCurve_Id 校验失败: 期望={plan.thrust_curve_id}, 实际={tc_id}")

    # 3. 校验 Files 行与物理文件
    if plan.file_plan is not None:
        # MUP 只在用户工作区（local_<用户>_<GUID>）下解析 Files.Path 相对路径；
        # 文件若落到数据根 base 下，编辑器读不到并中断整段尾流效应填充。
        target = Path(os.path.realpath(os.path.abspath(str(plan.file_plan.target_path))))
        if not target.is_file():
            return mw.ImportResult(False, mw.ImportCode.VERIFY, f"多边形文件不在 MUP 用户工作区: {target}")
        if target.stat().st_size != plan.file_plan.size_bytes:
            return mw.ImportResult(
                False, mw.ImportCode.VERIFY,
                f"多边形文件大小不符: 期望={plan.file_plan.size_bytes}, 实际={target.stat().st_size}",
            )
        if hashlib.sha256(target.read_bytes()).hexdigest() != plan.file_plan.sha256:
            return mw.ImportResult(False, mw.ImportCode.VERIFY, f"多边形文件 SHA-256 不符: {target}")
        f_sql = (
            "SELECT Id, Discriminator, LargeParkFile_Id, Size "
            "FROM dbo.Files "
            f"WHERE Id = {_lit(plan.file_plan.file_id)};"
        )
        f_rows = _rows(db, f_sql)
        if not f_rows:
            return mw.ImportResult(False, mw.ImportCode.VERIFY, f"Files 表未查到多边形文件行: Id={plan.file_plan.file_id}")
        fr = f_rows[0]
        if fr[1] != DISC_LARGEPARK_FILE:
            return mw.ImportResult(False, mw.ImportCode.VERIFY, f"Files.Discriminator 不符: 期望={DISC_LARGEPARK_FILE}, 实际={fr[1]}")
        if fr[2] != plan.lp_id:
            return mw.ImportResult(False, mw.ImportCode.VERIFY, f"Files.LargeParkFile_Id 不符: 期望={plan.lp_id}, 实际={fr[2]}")
        if int(fr[3]) != plan.file_plan.size_bytes:
            return mw.ImportResult(False, mw.ImportCode.VERIFY, f"Files.Size 不符: 期望={plan.file_plan.size_bytes}, 实际={fr[3]}")

    return mw.ImportResult(True, mw.ImportCode.OK, "写后校验全部通过")


def _rollback_file(target: Path, prior_bytes: Optional[bytes]) -> Optional[str]:
    """把磁盘恢复到写盘前状态；返回错误文本，成功返回 None。

    原先不存在 → 删除本次新建的文件；原先存在 → 原子写回旧字节。
    不能一律 `unlink`：UPDATE 分支复用同一 `Files.Id` 覆盖同名文件，SQL 回滚后库仍
    指向该路径与旧 Hash，文件被删掉就变成 MUP 侧的 FileNotFoundException。
    """
    if prior_bytes is None:
        # exists() 也放进 try：malformed path / 自定义 Path 可能抛 ValueError，
        # 落在 try 外会让异常穿过 _undo_file()，apply_plan 连 ImportResult 都拿不到。
        try:
            if not target.exists():
                return None
            target.unlink()
        except Exception as exc:  # noqa: BLE001 - 回滚失败要变成消息，不能盖掉原始错误
            return f"删除本次新建文件失败: {exc}"
        return None
    try:
        atomic_write(target, prior_bytes)
    except Exception as exc:  # noqa: BLE001 - 回滚失败要变成消息，不能盖掉原始错误
        return f"恢复写盘前文件字节失败: {exc}"
    return None


def apply_plan(db: str, plan: LargeParkPlan, dry_run: bool = False,
               journal_path: Optional[Path] = None,
               file_journal=None,
               allow_prod: bool = False) -> mw.ImportResult:
    """执行计划：写入多边形文件 + 提交 SQL 事务 + 写后校验 + 失败自动回滚。

    journal_path（P2 收口）：在**任何写盘/写库之前**把计划（含 rollback_sql 与
    file_plan.target_path）原子落盘。调用方（excel 编排器）被 Ctrl-C 时，接口进程
    往往来不及返回结果 JSON；只有这份日志能让清理方拿到撤销面，避免 2026-11-11
    11:24/11:28 那类「中断后留下孤儿 largePark.json」。

    file_journal（P0-3）：统一写盘 journal（FileJournal 实例或路径）。给了就在写
    GeoJSON 之前记录该文件；失败路径先回滚 SQL 再按 journal 撤文件。只撤**本次**记录的
    文件：既有孤儿文件不会被 record_create 覆盖，也不会被误删。
    """
    if dry_run:
        return mw.ImportResult(
            True,
            mw.ImportCode.OK,
            "计划已生成（dry-run 模式，未执行写库与文件写入）",
            data={"plan": plan.to_dict(), "notes": list(plan.notes)},
        )

    if mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if not mw.is_prod_db(db) and not mw.apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许写库白名单列表: {db}")

    try:
        journal = mup_file_journal.as_journal(file_journal)
    except mup_file_journal.FileJournalError as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"文件 journal 不可用，拒绝写库: {exc}")

    written_file: Optional[Path] = None
    prior_file_bytes: Optional[bytes] = None
    file_created = False
    target: Optional[Path] = None
    if plan.file_plan is not None:
        target = Path(plan.file_plan.target_path)
        # 覆盖前的旧字节必须留底：UPDATE 分支的目标文件通常已存在，失败回滚要还原它。
        try:
            prior_file_bytes = target.read_bytes() if target.is_file() else None
        except OSError as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, f"读取待覆盖文件失败，拒绝写盘: {exc}")
        # 只记「本次新建」：UPDATE 分支复用旧文件，清理方删掉它会让库内回滚后的
        # Files 行指向不存在的文件（MUP 打开综合时 FileNotFoundException）。
        file_created = prior_file_bytes is None

    if journal_path is not None:
        payload = {"ok": True, "mode": "apply", "file_created": file_created,
                   "data": {"plan": plan.to_dict()}}
        try:
            atomic_write(journal_path,
                         json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
        except OSError as exc:
            # 写不了恢复日志就不允许开始写库：否则中断后没有任何撤销面。
            return mw.ImportResult(False, mw.ImportCode.INPUT,
                                   f"写中断恢复日志失败，拒绝继续写库: {exc}")

    if plan.file_plan is not None:
        try:
            data = plan.file_plan.source_path.read_bytes()
            if journal is not None:
                # 越界护栏根取工作区（DATAFILES 的父级）；结构异常时退到文件所在目录，
                # 绝不退到盘符根——宁可拦住也不给「删整个目录」的机会。
                try:
                    file_root = target.parents[2]
                except IndexError:
                    file_root = target.parent
                journal.record_write(target, owner="largepark", root=file_root,
                                     digest=hashlib.sha256(data).hexdigest())
            atomic_write(target, data)
            written_file = target
        except mup_file_journal.FileJournalError as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   f"文件 journal 记录失败，拒绝写盘: {exc}")
        except Exception as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, f"原子写入 GeoJSON 文件失败: {exc}")

    def _undo_file() -> str:
        nonlocal file_report
        if written_file is None:
            return ""
        if journal is not None:
            # 统一 journal 撤销：digest 不符（被外部改过）会报 CONFLICT 并保留文件，
            # 不会静默删掉别人写过的东西。
            try:
                report = journal.rollback()
            except (mup_file_journal.FileJournalError, OSError) as exc:
                file_report = {"ok": False, "error": str(exc)}
                return f"；文件 journal 撤销失败（需人工介入）: {exc}"
            file_report = report
            if report.get("ok"):
                return ""
            return "；文件 journal 撤销未完成（需人工介入）: %s" % json.dumps(
                {k: report.get(k) for k in ("conflicts", "failed")}, ensure_ascii=False)
        err = _rollback_file(written_file, prior_file_bytes)
        file_report = {"ok": err is None, "error": err or ""}
        return f"；文件回滚失败（需人工介入）: {err}" if err else ""

    def _undo_sql() -> tuple[bool, str]:
        """执行回滚 SQL；调用本身抛异常也算失败，返回 (ok, 失败说明)。"""
        try:
            rb_ok, rb_out, rb_err = mw._run_sql(db, plan.rollback_sql)
        except Exception as exc:  # noqa: BLE001 - 回滚失败必须变成结果，不能盖掉原始错误
            return False, f"回滚 SQL 调用异常: {exc}"
        return rb_ok, "" if rb_ok else (rb_err or rb_out)

    db_report: dict = {"executed": False, "ok": False, "stdout": "", "stderr": "",
                       "skipped": "尚未执行"}
    file_report: dict = {"ok": True, "skipped": "未写文件"}

    def _fail_with_rollback(code: mw.ImportCode, headline: str) -> mw.ImportResult:
        nonlocal db_report
        """写盘已完成后的任何失败：SQL 与磁盘都必须尝试回到写前状态。"""
        rb_ok, rb_detail = _undo_sql()
        db_report = {"executed": True, "ok": rb_ok, "stdout": "",
                     "stderr": "" if rb_ok else rb_detail, "skipped": ""}
        file_undo = _undo_file()
        payload = {"db_rollback": db_report, "file_journal": file_report,
                   "file_owner": "largepark"}
        if rb_ok:
            return mw.ImportResult(False, code, f"{headline}，已自动执行 SQL 回滚{file_undo}",
                                   data=payload)
        return mw.ImportResult(
            False, code, f"{headline}且自动回滚失败（需人工介入）: {rb_detail}{file_undo}",
            data=payload,
        )

    try:
        ok, out, err = mw._run_sql(db, plan.sql, timeout=120)
    except Exception as exc:  # noqa: BLE001 - 事务可能已提交，必须按已提交处理
        return _fail_with_rollback(mw.ImportCode.DB_WRITE, f"写库调用异常: {exc}")
    if not ok:
        # 事务批次 BEGIN…COMMIT 失败=未提交，只需撤掉本次写的文件。
        file_undo = _undo_file()
        return mw.ImportResult(
            False, mw.ImportCode.DB_WRITE, f"写库事务失败: {err or out}{file_undo}",
            data={"db_rollback": {"executed": False, "ok": True, "stdout": "",
                                  "stderr": "", "skipped": "写库事务未提交"},
                  "file_journal": file_report, "file_owner": "largepark"},
        )

    try:
        verified = _verify(db, plan)
    except Exception as exc:  # noqa: BLE001 - SQL 已提交，校验抛异常也必须回滚
        return _fail_with_rollback(mw.ImportCode.VERIFY, f"写后校验抛出异常: {exc}")
    if not verified.ok:
        detail = f"（{verified.message}）" if verified.message else ""
        return _fail_with_rollback(mw.ImportCode.VERIFY, f"写后校验失败{detail}")

    return mw.ImportResult(
        True,
        mw.ImportCode.OK,
        f"大风场尾流配置导入成功（综合: {plan.wra_name}, 场区: {plan.spec.park_name}）",
        data={"plan": plan.to_dict(), "notes": list(plan.notes), "file_created": file_created,
              "file_journal": str(journal.path) if journal is not None else ""},
    )


def run(spec: LargeParkSpec, dry_run: bool = True,
        journal_path: Optional[Path] = None,
        file_journal=None,
        allow_prod: bool = False) -> mw.ImportResult:
    """高层执行入口。"""
    res = build_plan(spec)
    if not res.ok:
        return res
    plan: LargeParkPlan = res.data["plan_obj"]
    return apply_plan(spec.db, plan, dry_run=dry_run, journal_path=journal_path,
                      file_journal=file_journal, allow_prod=allow_prod)


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="MUP 大风场尾流配置与多边形写者（默认 dry-run，禁止未经允许写库）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--db", required=True, help="目标数据库（如 MUPLocalDb_site_verify）")
    p.add_argument("--analysis", required=True, help="目标综合标识（综合名称如 '综合1'、序号如 '1' 或 GUID）")
    p.add_argument("--park-name", default=DEFAULT_PARK_NAME, help="场区名称")
    p.add_argument("--h-mean", type=float, default=100.0, help="平均风机轮毂高度 (m)")
    p.add_argument("--d-mean", type=float, default=100.0, help="平均风轮直径 (m)")
    p.add_argument("--z0", type=float, default=0.05, help="中尺度粗糙度 z0 (m)")
    p.add_argument("--h-start", type=float, default=0.0, help="内部边界层起始高度 H_start (m)")
    p.add_argument("--ibl1", type=float, default=0.05, help="内部边界层增长率 1")
    p.add_argument("--ibl2", type=float, default=0.3, help="内部边界层增长率 2")
    p.add_argument("--thrust-curve", help="推力曲线选择器（WTTypeCurve GUID、机型名、版本号或组合名）")
    p.add_argument("--allow-non-density-curve", action="store_true", default=False,
                   help="强制接受非 MUPWindTurbineTypeAirDensityCurve 的推力曲线。"
                        "默认拒绝：MUP 大风场编辑视图会报 ThrustCurveShouldBeDefined，"
                        "保存时也不会更新曲线（1.10.1 IL 取证）")
    p.add_argument("--polygon-geojson", type=Path, help="场区多边形 GeoJSON 文件路径")
    p.add_argument("--data-root", type=Path, default=Path(DEFAULT_DATA_ROOT),
                   help="MUP 数据根目录（用于推导 DATAFILES\\LARGEPARK 绝对路径）")
    p.add_argument("--vault-root", default=None,
                   help="MUP 用户工作区根（local_<用户>_<GUID>，MUP 实际读取 Files.Path 的地方）；"
                        "不给则要求 --data-root 下只有一个 local_* 候选，不做 mtime 猜测。"
                        "保持原始字符串：FTP URI 不能被 Path 改写后才报错")
    p.add_argument("--apply", action="store_true", default=False,
                   help="真正提交数据库事务与写盘（默认 dry-run）")
    p.add_argument("--danger-write-prod", action="store_true", default=False,
                   help="允许写生产库 MUPLocalDb（需人工授权）")
    p.add_argument("--journal-path", type=Path, default=None,
                   help="apply 前把计划（含 rollback_sql 与目标文件路径）原子落盘到该文件；"
                        "供调用方在进程被中断时恢复撤销面。日志写失败则拒绝开始写库")
    p.add_argument("--file-journal", type=Path, default=None,
                   help="写盘文件 journal 路径（缺省 %s，落在 --journal-path 同目录或 cwd）；"
                        "记录本次写入的 largePark.json，失败时据此撤销" % DEFAULT_FILE_JOURNAL_NAME)
    p.add_argument("--json", action="store_true", default=False,
                   help="以 JSON 格式打印执行结果")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    spec = LargeParkSpec(
        db=args.db,
        analysis=args.analysis,
        park_name=args.park_name,
        h_mean=args.h_mean,
        d_mean=args.d_mean,
        z0=args.z0,
        h_start=args.h_start,
        ibl1=args.ibl1,
        ibl2=args.ibl2,
        thrust_curve=args.thrust_curve,
        polygon_geojson=args.polygon_geojson,
        data_root=args.data_root,
        vault_root=args.vault_root,
        allow_non_density_curve=args.allow_non_density_curve,
    )

    dry_run = not args.apply
    # P0-3：journal 缺省与 P2 的中断恢复日志同目录（都放在调用方的工作目录里，
    # 便于一次清理）；--journal-path 未给时退到 cwd。
    if args.file_journal is not None:
        journal_path = args.file_journal
    else:
        base = (args.journal_path.parent if args.journal_path is not None
                else Path.cwd())
        journal_path = mup_file_journal.default_journal_path(base)
    res = run(spec, dry_run=dry_run, journal_path=args.journal_path,
              file_journal=journal_path, allow_prod=args.danger_write_prod)
    if args.file_journal is None and res.ok:
        # 只有 CLI 自己派生的 journal 由 CLI 收口（标记 completed，留作审计面）；
        # 编排器 --file-journal 传进来的那份归编排器，写者越权收口会让后续步骤失败时
        # 编排器的级联回滚删不掉本次写下的 largePark.json。
        try:
            res.data["file_journal_completed"] = mup_file_journal.mark_journal_completed(
                journal_path)
        except (mup_file_journal.FileJournalError, OSError) as exc:  # pragma: no cover
            res.data["file_journal_completed"] = {"ok": False, "journal": str(journal_path),
                                                  "error": str(exc)}

    if args.json:
        out_dict = res.to_dict()
        if "plan_obj" in out_dict.get("data", {}):
            del out_dict["data"]["plan_obj"]
        print(json.dumps(out_dict, ensure_ascii=False, indent=2))
    else:
        print("=" * 60)
        mode_str = "[DRY-RUN] 计划已生成（只读计算，未写库与文件）" if dry_run else "[APPLY] 已应用至数据库与磁盘"
        print(f"MUP 大风场尾流写者执行报告: {mode_str}")
        print("=" * 60)
        print(f"结果: {'成功 (OK)' if res.ok else '失败 (FAILED)'}")
        print(f"状态码: {res.code}")
        print(f"说明: {res.message}")
        if res.issues:
            print("问题清单:")
            for iss in res.issues:
                print(f"  - [{iss.code}] {iss.message}")

        plan_data = res.data.get("plan")
        if plan_data:
            print("\n" + "-" * 60)
            print("计划详情 (Plan Details):")
            print(f"  - 目标综合: {plan_data['wra_name']} (序号: {plan_data['synthesis_number']}, Id: {plan_data['wra_id']})")
            print(f"  - 场区名称: {plan_data['park_name']}")
            print(f"  - 操作模式: {plan_data['action']} (场区 Id: {plan_data['lp_id']})")
            p_params = plan_data["parameters"]
            print(f"  - 几何与粗糙度参数: HMean={p_params['h_mean']}m, DMean={p_params['d_mean']}m, Z0={p_params['z0']}m, HStart={p_params['h_start']}m, Ibl1={p_params['ibl1']}, Ibl2={p_params['ibl2']}")
            if plan_data.get("thrust_curve_id"):
                tc = plan_data.get("thrust_curve_info") or {}
                print(f"  - 推力曲线: Id={plan_data['thrust_curve_id']} (机型={tc.get('turbine_name')}, 密度={tc.get('air_density')}, 版本={tc.get('version')})")
            else:
                print("  - 推力曲线: 未指定 (NULL)")
            notes = plan_data.get("notes") or []
            if notes:
                print("  - 注意事项 (Notes):")
                for note in notes:
                    print(f"    ! {note}")

            fp = plan_data.get("file_plan")
            if fp:
                print("\n  [多边形文件计划]")
                print(f"    - 源文件: {fp['source_path']}")
                print(f"    - 相对路径: {fp['rel_path']}")
                print(f"    - 目标物理路径: {fp['target_path']}")
                print(f"    - 文件大小: {fp['size_bytes']} 字节")
                print(f"    - 内容 SHA-256: {fp['sha256']}")
                print(f"    - MD5 (Files.Hash): 0x{fp['md5']}")
            else:
                print("\n  [多边形文件计划]: 无 (未传入 --polygon-geojson，不写 Files 行)")

            print("\n" + "-" * 60)
            print("SQL 写入批次 (Pure ASCII):")
            print(plan_data["sql"])
            print("\n" + "-" * 60)
            print("回滚 SQL 批次 (Pure ASCII):")
            print(plan_data["rollback_sql"])
            print("-" * 60)

    return 0 if res.ok else 1


if __name__ == "__main__":
    sys.exit(main())
