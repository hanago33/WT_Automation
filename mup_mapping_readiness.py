# encoding: utf-8
"""绘图（Mapping）综合派发前的**只读**数据面预检。

为什么需要这一层（2026-12-02 内网：综合4-Mapping 发出去后引擎抛
「值不能为 null，参数名: source」，综合 1–3 正常）：

引擎侧取证（`H:/Program Files/Meteodyn/MeteodynUniverse/MTDWRAAnalysisServices.dll`，
IL 逐条读过）：
  · `MTDWRAAnalysisBlockMainCreateWRInputs::CreateWRInputsFrom` 把「Element 是
    `MTDElementSurfaceBase`」的元素 Id 收成 surfaceList，只从**首个 CFD**
    （先 `Min(Direction)` 再 `Min(Stability)`）的 `MTDFileCFDResultSurf` 结果里挑文件；
    `ReadFirstCFDSurfResult` 用 `文件名.Split('_')[1]` 与该清单比对，字典键也是这段。
  · `CreateWRPointSurfaceFrom` 用「字典键 == 绘图元素 Id」判定：命中走表面点
    （`CreateWRPointSurface`）；未命中退回 `CreateWRPointMapping` 用 dirmap 网格点。
  · dirmap 只认 `MTDFileCFDResultDirmap` 型结果件（`ReadFirstCFDDirmapResult` 的谓词
    同时要求 `FileExtension==13`）。库里登记的是 `MTDFileCFDResultDR`（金样就是 DR）
    时不命中 → `mappingPointsReadFromDirmap = null` →
    `CreateWRPointMapping` 对它做 `Enumerable.Count(null)` → .NET Framework 抛
    `ArgumentNullException`，消息正是「值不能为 null。参数名: source」。

结论：**Surf 结果必须带着当前绘图元素 Id**（首 CFD 的那一件），否则该综合派发后必崩
且把 WROutputs 写成 `ExecutionStatus=2 + ErrorCode`，之后按现有状态闸门又不会重发。

本模块因此只做一件事：派发前把「首 CFD 的 Surf 元素 Id ↔ 综合引用的绘图元素 Id」
对齐检查出来，给调用方一个可执行的理由（不写库、不改对象、不猜）。

2026-12-03 追加**只读证据面**（都不改变上面的 B4 blocking 判据）：
  · 几何余量：复用 `mup_mapping_import._load_existing_quad` 与 `MappingSpec`，
    输出 `max_corner_m / radius_m / margin_m / step_m / margin_steps / corners`。
    四角 <= `Sites.Radius` 与写者/高程的 `IsInsideCircle` 同口径、无容差；
    `0 <= margin < MIN_CORNER_MARGIN_M`（200 m，用户 2026-12-03 口径）只 warning，
    `margin < 0` 仍由写者/高程硬拒。
  · Surf 元数据：`Files.Path` / `Files.RemoteStatus`；列缺失/读失败降级为仅文件名
    + warning。
  · PostCFD 终态：首 CFD 的 `PostCFDOutputs.ExecutionStatus/ErrorCode/Date`；
    缺失/未完成只 warning（DB 行存在 ≠ 计算节点 `LocalFile` 存在）。
所有 warning 只进 `result["warnings"]` 与每综合 facts 的 `warnings`，不参与 `ok`。

对外只暴露 `mapping_preflight(query_rows, db, synthesis_ids, names=None)`；
`query_rows(db, sql) -> list[list[str]]` 由调用方注入（链内就是本链的只读通道），
读失败抛异常由调用方按 fail-closed 处理——本模块不吞异常（Surf Path/RemoteStatus
与 PostCFD 的**证据面**读取除外，它们降级为 warning）。
"""
from __future__ import annotations

import math
from typing import Any, Callable, Iterable, Optional

# 余量下限与站点推导默认值同源（wt_spatial_domain_calc 是计算域的 owner）。
from wt_spatial_domain_calc import MIN_CORNER_MARGIN_M

__all__ = [
    "mapping_preflight",
    "surf_element_ids",
    "DISC_MAPPING_ELEMENT",
    "DISC_SURF",
    "DISC_DIRMAP",
]

# 综合快照判别（WRAAnalysisElements.Discriminator）
DISC_MAPPING_ELEMENT = "MTDWRAAnalysisMappingConfiguration"
# 站点元素判别（Elements.Discriminator）
DISC_SITE_MAPPING = "MTDElementMapping"
# 结果件判别（Files.Discriminator）
DISC_SURF = "MTDFileCFDResultSurf"
DISC_DIRMAP = "MTDFileCFDResultDirmap"

# 绘图元素 + 站点元素的形状（左连接：元素被删/换 Id 时 Discriminator 为空）。
_MAPPING_ELEMENTS_SQL = (
    "SELECT e.Element_Id, "
    "ISNULL(el.Discriminator, ''), ISNULL(el.Parent_Id, ''), "
    "ISNULL(e.SurfaceZone_Id, ''), ISNULL(e.WindTurbineType_Id, ''), "
    "ISNULL(el.Label, '') "
    "FROM dbo.WRAAnalysisElements e "
    "LEFT JOIN dbo.Elements el ON el.Id = e.Element_Id "
    "WHERE e.WRAAnalysis_Id = {a} "
    "AND e.Discriminator = '{d}' ORDER BY e.Id;"
).format(a="{a}", d=DISC_MAPPING_ELEMENT)

# 首个 CFD：AllCfds 按 (Direction, Stability) 最小取一。
# 注意 WRAAnalysis_CFDs.CFD_Id 存的是 **ComputationObject.Id**（DASCFDObject），
# 不是 dbo.CFD.Id；必须经 ComputationObject.CFD_Id 落到真正的 CFD 行。
_FIRST_CFD_SQL = (
    "SELECT TOP 1 c.Id, c.Direction, c.Stability, co.Id "
    "FROM dbo.WRAAnalysis_CFDs r "
    "JOIN dbo.ComputationObject co ON co.Id = r.CFD_Id "
    "JOIN dbo.CFD c ON c.Id = co.CFD_Id "
    "WHERE r.WRAAnalysis_Id = {a} "
    "ORDER BY c.Direction ASC, c.Stability ASC;"
).format(a="{a}")

# 结果文件元数据：Path/RemoteStatus 是 MTDFileObject 的字段（不是本地绝对路径）。
# 内网/旧库可能没有这两列或读取失败；此时退回 BASIC 查询并只记 warning，不改 B4 判据。
_SURF_FILES_SQL = (
    "SELECT f.DisplayName, ISNULL(f.Path, ''), ISNULL(f.RemoteStatus, '') "
    "FROM dbo.CFDResultFiles crf "
    "JOIN dbo.Files f ON f.Id = crf.FileId "
    "WHERE crf.CFDId = {c} AND f.Discriminator = '{d}' "
    "ORDER BY f.DisplayName;"
).format(c="{c}", d=DISC_SURF)

_SURF_FILES_SQL_BASIC = (
    "SELECT f.DisplayName FROM dbo.CFDResultFiles crf "
    "JOIN dbo.Files f ON f.Id = crf.FileId "
    "WHERE crf.CFDId = {c} AND f.Discriminator = '{d}' "
    "ORDER BY f.DisplayName;"
).format(c="{c}", d=DISC_SURF)

_DIRMAP_FILES_SQL = (
    "SELECT COUNT(*) FROM dbo.CFDResultFiles crf "
    "JOIN dbo.Files f ON f.Id = crf.FileId "
    "WHERE crf.CFDId = {c} AND f.Discriminator = '{d}';"
).format(c="{c}", d=DISC_DIRMAP)

# 首 CFD 的 PostCFD 终态（只读证据；缺失/未知只 warning，不改变 blocking）。
_POST_CFD_SQL = (
    "SELECT TOP 1 "
    "ISNULL(CONVERT(nvarchar(4), o.ExecutionStatus), 'NULL'), "
    "ISNULL(NULLIF(LTRIM(RTRIM(o.ErrorCode)), ''), '0'), "
    "ISNULL(CONVERT(nvarchar(23), o.[Date], 126), '') "
    "FROM dbo.PostCFDOutputs o WHERE o.CFD_Id = {c};"
).format(c="{c}")


def _lit(value: Any) -> str:
    """SQL 字面量（只承载 GUID/判别词，调用方已校验来源；仍转义单引号）。"""
    return "N'" + str(value or "").replace("'", "''") + "'"


def _cell(row: list, index: int) -> str:
    try:
        value = row[index]
    except (IndexError, TypeError):
        return ""
    return "" if value is None else str(value).strip()


def surf_element_ids(names: Iterable[str]) -> list[str]:
    """按引擎口径从 Surf 文件名取元素 Id：`文件名.Split('_')[1]`。

    保持**原样大小写**（引擎用 List.Contains，序数比较，大小写不同也算不命中）；
    比较留给调用方，这里只做与引擎一致的分段。
    """
    out: list[str] = []
    for raw in names or ():
        name = str(raw or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
        parts = name.split("_")
        if len(parts) >= 2 and parts[1].strip():
            out.append(parts[1].strip())
    return out


def _add_warning(facts: dict, message: str) -> None:
    """warning 去重；warning 不参与 ``ok`` 判定。"""
    text = str(message or "").strip()
    if text and text not in facts["warnings"]:
        facts["warnings"].append(text)


def _geometry_evidence(query_rows: Callable[[str, str], list], db: str,
                       element_id: str, site_id: str) -> Optional[dict]:
    """按写者的同一套 Quad_* 回读与 ``MappingSpec`` 角点判据生成只读证据。

    复用 ``mup_mapping_import._load_existing_quad``（不是第二套 _same_quad），
    四角 <= Radius 与写者/高程判据一致。四角直接由库里的 Quad_Origin 与两条
    边向量（``Edge_NbStep × Edge_StepLength``）还原，不假设边一定朝 +X/+Y：
    引擎判的是该元素的实际四边形，朝向不同的旧行若被当成轴对齐矩形就会给出
    错误的余量证据。
    返回 ``None`` 表示元素行/站点行/列不足；异常由调用方降级为 warning。
    """
    if not element_id or not site_id:
        return None
    import mup_mapping_import as mapping_io

    row, _res = mapping_io._load_existing_quad(
        db, element_id, query_rows=query_rows)
    if row is None:
        return None
    try:
        origin_x = float(row[3])
        origin_y = float(row[4])
        edge1_x = float(row[6])
        edge1_y = float(row[7])
        edge2_x = float(row[11])
        edge2_y = float(row[12])
        nb_x = float(row[9])
        step_x = float(row[10])
        nb_y = float(row[14])
        step_y = float(row[15])
    except (IndexError, TypeError, ValueError):
        return None

    # 写者用单一 StepLength 建 Quad；两条边步长不一致/非正或步数为 0 时，
    # 无法把余量折算成步数，按“几何未核实”降级，不猜。
    if (step_x <= 0 or step_y <= 0 or abs(step_x - step_y) > 1e-6
            or nb_x <= 0 or nb_y <= 0):
        return None
    step = step_x
    v1_x = edge1_x * nb_x * step_x
    v1_y = edge1_y * nb_x * step_x
    v2_x = edge2_x * nb_y * step_y
    v2_y = edge2_y * nb_y * step_y
    corners = [
        (origin_x, origin_y),
        (origin_x + v1_x, origin_y + v1_y),
        (origin_x + v2_x, origin_y + v2_y),
        (origin_x + v1_x + v2_x, origin_y + v1_y + v2_y),
    ]
    site_row, _ = mapping_io._resolve_site(
        db, str(site_id), query_rows=query_rows)
    if not site_row:
        return None
    center_x = site_row["center_x"]
    center_y = site_row["center_y"]
    far = max(math.hypot(x - center_x, y - center_y) for x, y in corners)
    radius = float(site_row["radius"])
    margin = radius - far
    return {
        "max_corner_m": round(far, 3),
        "radius_m": round(radius, 3),
        "margin_m": round(margin, 3),
        "step_m": round(step, 3),
        "margin_steps": (round(margin / step, 6) if step > 0 else None),
        "corners": [[round(x, 3), round(y, 3)] for x, y in corners],
    }


def _surf_files_detail(query_rows: Callable[[str, str], list], db: str,
                       cfd_id: str, facts: dict) -> list[dict]:
    """Surf 文件元数据；Path/RemoteStatus 列不可用时降级为仅文件名 + warning。"""
    try:
        rows = query_rows(db, _SURF_FILES_SQL.format(c=_lit(cfd_id))) or []
    except Exception as exc:  # noqa: BLE001 —— 列缺失/读失败只降级，不阻断
        _add_warning(
            facts,
            "Surf 元数据读取降级：Files.Path/RemoteStatus 列不可用或读取失败（{}）；"
            "已退回仅文件名，不影响 B4 的 Surf 元素 Id 判据。".format(exc))
        rows = query_rows(db, _SURF_FILES_SQL_BASIC.format(c=_lit(cfd_id))) or []
        return [{"display_name": _cell(r, 0), "path": "",
                 "remote_status": "", "degraded": True} for r in rows]

    detail = [{"display_name": _cell(r, 0), "path": _cell(r, 1),
               "remote_status": _cell(r, 2)} for r in rows]
    if detail and all(not d["path"] and not d["remote_status"] for d in detail):
        facts["notes"].append(
            "Surf 元数据 Path/RemoteStatus 均为空：只能证明 DB 登记，"
            "不能证明计算节点 LocalFile 存在。")
    return detail


def _post_cfd_facts(query_rows: Callable[[str, str], list], db: str,
                    cfd_id: str) -> dict:
    """首 CFD 的 PostCFD 终态；表/列缺失或读失败返回 checked=False（由调用方警告）。"""
    try:
        rows = query_rows(db, _POST_CFD_SQL.format(c=_lit(cfd_id))) or []
    except Exception as exc:  # noqa: BLE001 —— 只读证据，失败不阻断
        return {"checked": False,
                "error": "{}: {}".format(type(exc).__name__, exc)}
    if not rows:
        return {"checked": True, "row": False, "execution_status": None,
                "error_code": None, "date": ""}
    row = rows[0]
    return {"checked": True, "row": True,
            "execution_status": _cell(row, 0) or None,
            "error_code": _cell(row, 1) or None,
            "date": _cell(row, 2)}


def _inspect(query_rows: Callable[[str, str], list], db: str, synthesis_id: str,
             mapping_rows: list, label: str) -> dict:
    facts: dict = {
        "name": label,
        "mapping_elements": [],
        "first_cfd": None,
        "surf_files": [],
        "surf_files_detail": [],
        "surf_element_ids": [],
        "dirmap_files": 0,
        "post_cfd": None,
        "problems": [],
        "notes": [],
        "warnings": [],
    }
    problems: list[str] = facts["problems"]

    for row in mapping_rows or []:
        element_id = _cell(row, 0)
        facts["mapping_elements"].append({
            "element_id": element_id,
            "element_discriminator": _cell(row, 1),
            "element_parent_id": _cell(row, 2),
            "surface_zone_id": _cell(row, 3),
            "wind_turbine_type_id": _cell(row, 4),
            "label": _cell(row, 5),
        })

    for item in facts["mapping_elements"]:
        label_text = item["label"] or item["element_id"] or "(未命名)"
        if not item["element_id"]:
            problems.append(
                "综合「{}」的绘图元素行没有 Element_Id（{}）；引擎取表面点时会抛 "
                "ArgumentNullException(element)。".format(label, label_text))
        elif not item["element_discriminator"]:
            problems.append(
                "综合「{}」的绘图元素 {}({}) 在站点 Elements 表里不存在（被删或换了 Id）；"
                "引擎取不到表面元素。".format(
                    label, label_text, item["element_id"]))
        elif item["element_discriminator"] != DISC_SITE_MAPPING:
            problems.append(
                "综合「{}」的绘图元素 {}({}) 在站点里的判别是 {}（不是 {}）："
                "引擎不会把它当表面元素。".format(
                    label, label_text, item["element_id"],
                    item["element_discriminator"], DISC_SITE_MAPPING))

    # 几何余量证据（只提示，不阻断）：与写者/高程同一套 Quad_* + MappingSpec
    # 四角判据。margin<0 仍由写者 sanity / 高程硬拒，本预检不新增第二道拦截。
    for item in facts["mapping_elements"]:
        element_id = item["element_id"]
        if not element_id:
            continue
        label_text = item["label"] or element_id
        try:
            geometry = _geometry_evidence(
                query_rows, db, element_id, item["element_parent_id"])
        except Exception as exc:  # noqa: BLE001 —— 证据面失败只 warning
            _add_warning(
                facts,
                "绘图元素 {}({}) 几何余量未核实（{}）；不影响 B4 的 "
                "Surf/Dirmap 判据。".format(
                    label_text, element_id,
                    "{}: {}".format(type(exc).__name__, exc)))
            continue
        if geometry is None:
            _add_warning(
                facts,
                "绘图元素 {}({}) 几何余量未核实（Elements 行或 Sites.Radius "
                "缺失/列不足）；不影响 B4 的 Surf/Dirmap 判据。".format(
                    label_text, element_id))
            continue
        item["geometry"] = geometry
        margin = float(geometry["margin_m"])
        step = float(geometry["step_m"])
        steps = geometry["margin_steps"]
        if margin < 0:
            _add_warning(
                facts,
                "绘图元素 {}({}) 四角已超出 Sites.Radius：最大角点 {:.1f} m > "
                "R {:.1f} m（margin {:.1f} m）。写者/高程的 IsInsideCircle 会硬拒；"
                "本预检只报证据，不新增拦截、不改变 skipped/ok 结论。".format(
                    label_text, element_id, geometry["max_corner_m"],
                    geometry["radius_m"], margin))
        elif margin + 1e-6 < MIN_CORNER_MARGIN_M:
            _add_warning(
                facts,
                "绘图元素 {}({}) 几何余量仅 {:.1f} m（{:.2f} 步），低于建议下限 "
                "{:.0f} m：四角到站点中心最大 {:.1f} m，Sites.Radius={:.1f} m，"
                "步长 {:.1f} m。引擎只在元素创建/高程阶段按四角判 IsInsideCircle"
                "（<= Radius，无容差），未发现“单元完整落入圆内/至少 N 单元”的"
                "约束——几何仍合法，此提示不代表引擎会因此失败；但余量过小会让"
                "后续排障反复怀疑几何设置，建议重新推导计算域或加大 Sites.Radius。"
                .format(label_text, element_id, margin, float(steps),
                        MIN_CORNER_MARGIN_M, geometry["max_corner_m"],
                        geometry["radius_m"], step))

    cfd_rows = query_rows(db, _FIRST_CFD_SQL.format(a=_lit(synthesis_id))) or []
    if not cfd_rows:
        problems.append(
            "综合「{}」没有关联 CFD（dbo.WRAAnalysis_CFDs 为空或链接指向的计算对象已不存在）；"
            "引擎建 WR 输入前就要用首 CFD 的结果。".format(label))
        return facts

    first = cfd_rows[0]
    cfd_id = _cell(first, 0)
    facts["first_cfd"] = {"id": cfd_id, "direction": _cell(first, 1),
                          "stability": _cell(first, 2),
                          "computation_object_id": _cell(first, 3)}

    facts["surf_files_detail"] = _surf_files_detail(
        query_rows, db, cfd_id, facts)
    facts["surf_files"] = [d["display_name"] for d in facts["surf_files_detail"]]
    ids = surf_element_ids(facts["surf_files"])
    facts["surf_element_ids"] = ids

    dirmap_rows = query_rows(db, _DIRMAP_FILES_SQL.format(c=_lit(cfd_id))) or []
    try:
        facts["dirmap_files"] = int((dirmap_rows[0] or ["0"])[0] or 0)
    except (IndexError, TypeError, ValueError):
        facts["dirmap_files"] = 0

    facts["post_cfd"] = _post_cfd_facts(query_rows, db, cfd_id)
    post = facts["post_cfd"]
    if post.get("checked") is False:
        _add_warning(
            facts,
            "综合「{}」含绘图元素，但首 CFD 的 PostCFD 终态未核实（{}）。"
            "DB 行存在 ≠ 计算节点 LocalFile 存在；引擎的 surf not available "
            "locally 条件是本地文件存在 + 文件名含绘图元素 Id。请确认 PostCFD "
            "已完成且 Surf 已落到计算节点。".format(label, post.get("error")))
    elif not post.get("row"):
        _add_warning(
            facts,
            "综合「{}」含绘图元素，但首 CFD 没有 dbo.PostCFDOutputs 行："
            "PostCFD 终态未知。DB 行存在 ≠ 计算节点 LocalFile 存在；引擎的 "
            "surf not available locally 条件是本地文件存在 + 文件名含绘图元素 "
            "Id。请确认 PostCFD 已完成且 Surf 已落到计算节点。".format(label))
    else:
        status = str(post.get("execution_status") or "")
        error_code = str(post.get("error_code") or "")
        if status != "2":
            _add_warning(
                facts,
                "综合「{}」含绘图元素，但首 CFD 的 PostCFD 未完成"
                "（ExecutionStatus={}，ErrorCode={}）。DB 行存在 ≠ 计算节点 "
                "LocalFile 存在；引擎的 surf not available locally 条件是本地"
                "文件存在 + 文件名含绘图元素 Id。请确认 PostCFD 已完成且 Surf "
                "已落到计算节点。".format(label, status or "NULL",
                                          error_code or "NULL"))
        elif error_code not in ("", "0"):
            _add_warning(
                facts,
                "综合「{}」含绘图元素，但首 CFD 的 PostCFD 已终止/带错误码"
                "（ExecutionStatus=2，ErrorCode={}）。DB 行存在 ≠ 计算节点 "
                "LocalFile 存在；引擎的 surf not available locally 条件是本地"
                "文件存在 + 文件名含绘图元素 Id。请先确认 PostCFD 结果可用。".format(
                    label, error_code))
        else:
            facts["notes"].append(
                "首 CFD 的 PostCFD 终态=2 且 ErrorCode 空；仍不能证明计算节点 "
                "LocalFile 存在（引擎按本地文件 + 文件名含绘图元素 Id 取 Surf）。")

    for item in facts["mapping_elements"]:
        element_id = item["element_id"]
        if not element_id or item["element_discriminator"] != DISC_SITE_MAPPING:
            continue  # 已有更具体的「元素缺失/判别不对」问题
        label_text = item["label"] or element_id
        if element_id in ids:
            continue
        # 大小写不同也算不命中（引擎是序数比较）：单独说出来，避免被当成「文件没有」。
        folded = [x for x in ids if x.lower() == element_id.lower()]
        if folded:
            problems.append(
                "综合「{}」的绘图元素 {}({}) 与首 CFD 的 Surf 文件名里的 Id 只有大小写差别"
                "（{}）：引擎按序数比较，会当成没命中并退回 dirmap 网格。".format(
                    label, label_text, element_id, folded[0]))
            continue
        if facts["dirmap_files"]:
            facts["notes"].append(
                "绘图元素 {}({}) 没有 Surf 结果件，引擎会退回首 CFD 的 dirmap 网格"
                "（Dirmap 结果件 {} 件）。".format(label_text, element_id,
                                              facts["dirmap_files"]))
            continue
        seen = "、".join(ids) if ids else "无"
        problems.append(
            "综合「{}」的绘图元素 {}({}) 在首 CFD（Direction={}, Stability={}）的 Surf "
            "结果里没有对应文件，也没有可用的 Dirmap 结果件：派发后引擎会抛"
            "「值不能为 null，参数名: source」（CreateWRPointMapping 对空 dirmap 做 "
            "Enumerable.Count）。已登记 Surf 文件里的绘图元素 Id：{}。"
            "修法：① 用当前绘图元素重算 CFD/后处理，让结果件里出现 "
            "{}_{{风向码}}.surf；② 或把综合的绘图元素改回 Surf 结果里已有的那个元素"
            "。".format(
                label, label_text, element_id, facts["first_cfd"]["direction"],
                facts["first_cfd"]["stability"], seen, element_id))
    return facts


def mapping_preflight(query_rows: Callable[[str, str], list], db: str,
                      synthesis_ids: Iterable[str],
                      names: Optional[dict] = None) -> dict:
    """对每个综合判定「含绘图元素时引擎需要的 Surf/dirmap 前提」。

    返回::

        {"ok": bool,          # 全部含绘图元素的综合都通过
         "checked": int,      # 含绘图元素的综合数
         "not_mapping": int,  # 没有绘图元素、无需检查的综合数
         "problems": [{"synthesis": sid, "message": "..."}],
         "warnings": [{"synthesis": sid, "message": "..."}],
         "syntheses": {sid: {name, mapping_elements, first_cfd, surf_files,
                             surf_files_detail, surf_element_ids, dirmap_files,
                             post_cfd, problems, notes, warnings}}}

    `ok=False` 只表示「派发后引擎必崩」（B4 的 Surf/Dirmap 判据）；几何余量、
    Surf 元数据缺失、PostCFD 终态未知等只进 ``warnings``，不改变 ``ok``。
    **消息只陈述事实**（哪个元素、哪件 Surf、怎么修），是否派发由调用方决定：
    后台 Mapping 通道据此不派发，前台批量只告警。
    """
    names = names or {}
    result: dict = {"ok": True, "checked": 0, "not_mapping": 0,
                    "problems": [], "warnings": [], "syntheses": {}}
    seen: set[str] = set()
    for raw_sid in synthesis_ids or ():
        synthesis_id = str(raw_sid or "").strip()
        if not synthesis_id or synthesis_id in seen:
            continue
        seen.add(synthesis_id)
        label = str(names.get(synthesis_id) or "").strip() or synthesis_id
        rows = query_rows(
            db, _MAPPING_ELEMENTS_SQL.format(a=_lit(synthesis_id))) or []
        if not rows:
            result["not_mapping"] += 1
            continue
        result["checked"] += 1
        facts = _inspect(query_rows, db, synthesis_id, rows, label)
        result["syntheses"][synthesis_id] = facts
        for message in facts["problems"]:
            result["problems"].append(
                {"synthesis": synthesis_id, "message": message})
            result["ok"] = False
        for message in facts["warnings"]:
            result["warnings"].append(
                {"synthesis": synthesis_id, "message": message})
    return result