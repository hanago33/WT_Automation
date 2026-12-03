# encoding: utf-8
"""数据层新增 MUP「绘图 Mapping」元素（Elements/MTDElementMapping + 配置挂载）。

背景（2026-11-04 数据层侦察，见
H:\\Rea\\rea-main\\99_synthesis\\2026-11-04-mapping-cfd-datalayer-codex.md；
P3-J：本仓 E:\\My_RF_Project\\MUP_recon\\99_synthesis\\ 下没有这份，引用改绑实存位置）
------------------------------------------------------------------------
MUP「绘图」侧栏的 Mapping **不是** WindResourceMaps（该表本机 0 行），而是一条
`dbo.Elements` 行：Discriminator='MTDElementMapping'，Parent_Id = **Sites.Id**（不是 Case），
几何全部落在 Quad_* 列：

    Quad_Origin_X / Y      = 西南角（X=min, Y=min）
    Quad_Origin_Z          = 高度（GUI 的「高度」）
    Quad_Edge1_X/Y/Z       = (1,0,0) 东向单位向量
    Quad_Edge1_StepLength  = 步长；Quad_Edge1_NbStep = (东南X-西北X)/步长
    Quad_Edge2_X/Y/Z       = (0,1,0) 北向单位向量
    Quad_Edge2_StepLength  = 步长；Quad_Edge2_NbStep = (西北Y-东南Y)/步长
    Quad_HZCoordType       = 1（与两条生产金样一致）

金样（生产 test 站 Mapping(1)）：Origin(43538274, 5130516, 125)、步长 100、
Edge1_NbStep=317（31700 m）、Edge2_NbStep=296（29600 m）→ 西北角(43538274,5160116)、
东南角(43569974,5130516)，与 GUI 显示逐字段吻合。

挂载：`dbo.Configuration_Element` 把元素挂到该 Case 的 `CaseElementConfiguration`
（金样：Mapping 只挂在 CaseElementConfiguration，用户后建的「配置1」不含它）。

UI 校准（2026-11-05，锚点表
H:\\Rea\\rea-main\\99_synthesis\\mup-form-modules-uipath-codebuddy.md）
----------------------------------------------------------------
  · 「绘图」不是独立 tab，是**元素模块里的一个元素类别**：侧栏只有 建模/元素/CFD/综合/载入，
    新建绘图走 元素 → `InterestAreas_Button_Add` → `MBAElementSingleCreatorView`；
    与"元素实体是 Elements 行 + 配置是 Configurations/Configuration_Element"完全一致。
  · 元素属性行锚点 `MBAMappingViewModel_PropertyLine_XMin/_XMax/_YMin/_YMax/_Height/_Step`
    ⇔ 上面的 Quad_* 五元组，所以脚本同时接受角点式与范围式两种输入。
  · 创建器还有「追加高度/删除高度」(`ElementMultipleCreatorView_Button_AddHeight/_DeleteHeight`)
    ⇒ 一张绘图可能有多高度；但库里一行只有一个 `Quad_Origin_Z`，[推断] MUP 用**多行**表达多高度，
    本机没有多高度金样可证 ⇒ 本脚本一次只写一个高度，多次调用即多条 Mapping(n)。

设计（与 mup_site_import.py 同范式）
------------------------------------
  · 默认 dry-run；写库只允许副本库（*_verify / *_test / *_sandbox）。
  · 单事务 + 回滚脚本 + 写后校验（逐列回读比对 + 角点反算）。
  · 写后校验失败时自动执行 rollback.sql 并把回滚结果写进返回负载 data["rollback"]
    （G-1/G-2，zcode 双轮实机：过去非整数跨度会「先落库、校验才拒」且库里留残留行）。
  · 跨度必须是步长的整数倍，否则计划期 input_invalid 硬拒（不 note+取整，见 MappingSpec.validate）。
  · 「站点没有 Case」「站点没有 0-9000 m 测风/风机元素」属前置条件缺失
    → precondition_missing(exit 7)，与「同名已存在」name_exists(exit 6) 分开（P4）。
  · 站点合理性闸门：绘图框四个角点必须全部落在 `Sites.Radius` 内 —— R 是 GUI
    标定的「正方形外接圆」半径（R=(√2/2)·L），所以这是 MUP 自己的几何不变式，
    不是自造启发式。判据与 MUP 完全一致：`MTDElementQuad::IsInsideCircle` 要求四角
    到站点中心的距离 **≤** Radius，**没有容差**；我们过去留 1 m 余量，结果内网
    2026-11-27 一角超 R 0.3 m 被放行，MUP 高程作业 Failed、16 个 CFD 作业 Cancel。
    Radius 缺失时退回粗粒度中心偏移检查。另有前置门：站点的测风塔/风机元素高度须
    落在 0-9000 m（复刻 GUI）。
  · `--on-existing skip`：同名绘图**沿用同一个 Elements 行**（Id/Label 不变），并把
    Quad_* 几何/高度对齐到本次工作簿；与工作簿完全一致时整步 SKIPPED（不写库）。
    旧实现只 `return SKIPPED` 不看几何，重跑时库里的错误框会被原样沿用、高程作业
    反复失败，所以这里必须比对后修正。
  · 同名查重之外，站内已有**坐标与高度完全相同**但 Label 不同的绘图（内网 2026-12-02：
    GUI/早期命名的 ``Mapping1`` 与工作簿的 ``Mapping(1)``）也视为同一张图：skip 下沿用
    该行（label 留空则保留原名，给了不同 label 才改名），fail 下 CONFLICT；同图多于
    一张则不论策略一律 CONFLICT（MUP 判重叠，引擎按元素 Id 找 CFD 结果只命中一张）。
"""
from __future__ import annotations

import argparse
import json
import math
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import mup_weather_import as mw
# 配置解析只在元素侧有一份实现（_require_config：不存在 ⇒ PRECONDITION、读库异常 ⇒ DB_GUARD）。
# 2026-11-16 起本模块不再自己写「配置存在性」SQL，避免两处口径分叉。
import mup_element_import as el

__all__ = ["MappingSpec", "MappingPlan", "build_plan", "apply_plan", "run", "main",
           "same_location_drawings"]

DISC_MAPPING = "MTDElementMapping"
DEFAULT_CONFIG_NAME = "CaseElementConfiguration"
DEFAULT_HZ_COORD_TYPE = 1
ELEMENT_HEIGHT_MIN = 0.0
ELEMENT_HEIGHT_MAX = 9000.0
# MUP 的判据没有容差（Trigonometry::PointInCircle 用 `<=`），这里只留浮点比较噪声。
# 旧值 1.0 m 曾把内网 2026-11-27 的 0.3 m 越界放行，是那次高程作业 Failed 的直接原因。
CORNER_RADIUS_EPSILON_M = 1e-6


def _sql_float(value: float) -> str:
    """float → SQL 字面量（repr 为 shortest round-trip，写 float(53) 无损）。"""
    return repr(float(value))


@dataclass
class MappingSpec:
    site: str
    nw_x: float
    nw_y: float
    se_x: float
    se_y: float
    # 必填：绘图相对地表的高度（Quad_Origin_Z）。美迪问答第12期 Q4：设置值取决于
    # 希望得到哪个高度的风资源图谱（通常轮毂高度），没有跨项目通用的默认值。
    # 旧默认 125.0 是 test 站金样的值，不是模板参数——缺省一律 fail-closed。
    height: Optional[float] = None
    step: float = 100.0
    label: str = ""
    hz_coord_type: int = DEFAULT_HZ_COORD_TYPE
    config_name: str = DEFAULT_CONFIG_NAME
    require_reference_element: bool = True

    @property
    def width(self) -> float:
        return self.se_x - self.nw_x

    @property
    def north_south(self) -> float:
        return self.nw_y - self.se_y

    @classmethod
    def from_bounds(cls, site: str, x_min: float, x_max: float, y_min: float, y_max: float,
                    **kwargs) -> "MappingSpec":
        """按 GUI 属性行的 XMin/XMax/YMin/YMax 给范围（锚点
        `MBAMappingViewModel_PropertyLine_XMin/_XMax/_YMin/_YMax`）。
        库里存的是西南角原点 + 两条边，所以西北角=(XMin,YMax)、东南角=(XMax,YMin)。"""
        return cls(site=site, nw_x=float(x_min), nw_y=float(y_max),
                   se_x=float(x_max), se_y=float(y_min), **kwargs)

    @classmethod
    def from_row(cls, row: dict, site: str = "") -> Optional["MappingSpec"]:
        """Excel mapping 行 → spec（坐标口径与 CLI `_spec_from_args` 同源：范围式优先）。

        只读预检（站内重叠网格）用；写者本体仍从 CLI 参数构造。缺全几何时返回 None，
        让预检沉默而不是猜一个框；真正缺列由 validate_tables / 写者校验负责。
        """
        def num(name: str) -> Optional[float]:
            value = row.get(name)
            if value is None or str(value).strip() == "":
                return None
            return float(value)

        hz = row.get("hz-coord-type")
        step = num("step")
        if step is not None and not (math.isfinite(step) and step > 0):
            return None       # 非法步长由写者 validate() 报 INPUT；预检不猜
        common = dict(
            height=num("height"),
            step=100.0 if step is None else step,
            label=str(row.get("label") or "").strip(),
            hz_coord_type=(int(hz) if hz not in (None, "") else DEFAULT_HZ_COORD_TYPE),
            config_name=(str(row.get("config-name") or "").strip()
                         or DEFAULT_CONFIG_NAME),
        )
        if common["height"] is None or not math.isfinite(common["height"]):
            return None       # 缺高度由写者报 INPUT；没有高度就无法判「同图」
        site = str(site or row.get("site") or "").strip()
        bounds = [num("x-min"), num("x-max"), num("y-min"), num("y-max")]
        if all(value is not None for value in bounds):
            if not all(math.isfinite(value) for value in bounds):
                return None
            # 与 _spec_from_args 同一条权威口径：范围式（属性行）优先。
            return cls.from_bounds(site, bounds[0], bounds[1], bounds[2], bounds[3],
                                   **common)
        corners = [num("nw-x"), num("nw-y"), num("se-x"), num("se-y")]
        if all(value is not None for value in corners):
            if not all(math.isfinite(value) for value in corners):
                return None
            return cls(site=site, nw_x=corners[0], nw_y=corners[1],
                       se_x=corners[2], se_y=corners[3], **common)
        return None

    def nb_steps(self) -> tuple[float, float]:
        """(东西向, 南北向) 的「跨度 / 步长」，未取整。
        取整口径只有这一处解释者：validate() 用它判整数倍，build_plan() 用它落 NbStep。"""
        return (self.width / float(self.step), self.north_south / float(self.step))

    def _span_multiple_issues(self) -> list[mw.ImportIssue]:
        """G-1：跨度不是步长整数倍 ⇒ 输入不合法（不是 note）。"""
        issues: list[mw.ImportIssue] = []
        for name, value in zip(("东西向", "南北向"), self.nb_steps()):
            if not math.isfinite(value):
                continue
            if abs(value - round(value)) <= 1e-6:
                continue
            rounded = int(round(value))
            delta = abs(value - rounded) * float(self.step)
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "%s跨度 %.3f m 不是步长 %s m 的整数倍（%.6f 步）。Quad_Edge*_NbStep 是整数列，"
                "库里只能存 %d 步，反算出的角点会比给定值%s %.3f m：GUI 会显示取整后的角点，"
                "而脚本无法既保留给定角点又保留整数步数。请改角点或步长（就近整倍数：跨度 %.0f m）"
                % (name, value * float(self.step), self.step, value, rounded,
                   "东缘/南缘" if name == "东西向" else "北缘", delta, rounded * float(self.step)),
                {"axis": name, "span_m": value * float(self.step), "step_m": float(self.step),
                 "nb_step_exact": value, "nb_step_rounded": rounded, "corner_delta_m": delta}))
        return issues

    def validate(self) -> list[mw.ImportIssue]:
        issues: list[mw.ImportIssue] = []
        if not str(self.site or "").strip():
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "站点名称/Id 不能为空"))
        for name, value in (("西北角X", self.nw_x), ("西北角Y", self.nw_y),
                            ("东南角X", self.se_x), ("东南角Y", self.se_y),
                            ("步长", self.step)):
            try:
                val = float(value)
                if not math.isfinite(val):
                    issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "%s 不是有限数值: %s" % (name, value)))
            except (ValueError, TypeError):
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "%s 不是数值: %s" % (name, value)))

        try:
            step_val = float(self.step)
            if not (math.isfinite(step_val) and step_val > 0):
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "步长必须大于 0（当前 %s）" % self.step))
        except (ValueError, TypeError):
            pass

        try:
            w = self.width
            ns = self.north_south
            if not (math.isfinite(w) and math.isfinite(ns)) or w <= 0 or ns <= 0:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    "角点顺序不对：需 东南X>西北X 且 西北Y>东南Y（当前宽=%s 高=%s）" % (w, ns)))
            elif float(self.step) > 0 and math.isfinite(float(self.step)):
                issues.extend(self._span_multiple_issues())
        except (ValueError, TypeError):
            pass

        if self.height is None:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "绘图高度（Quad_Origin_Z）必填：元素中的绘图高度是绘图相对地表的高度，"
                "取决于希望得到哪个高度的风资源图谱（美迪问答第12期 Q4，通常取轮毂高度）。"
                "Excel 链从 CFT信息.txt / .wtg 取轮毂高；取不到时须在项目参数预览里手工指定，"
                "不能沿用金样的 125 m。"))
        else:
            try:
                h = float(self.height)
                if not (math.isfinite(h) and ELEMENT_HEIGHT_MIN <= h <= ELEMENT_HEIGHT_MAX):
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT,
                        "高度 %s m 超出 GUI 允许区间 %s-%s" % (self.height, ELEMENT_HEIGHT_MIN, ELEMENT_HEIGHT_MAX)))
            except (ValueError, TypeError):
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "高度不是数值: %s" % (self.height,)))

        try:
            if int(self.hz_coord_type) not in (0, 1, 2):
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "Quad_HZCoordType 只能是 0/1/2（金样=1）"))
        except (ValueError, TypeError):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "Quad_HZCoordType 必须是整数 0/1/2"))
        return issues

    def corners(self) -> list[tuple[float, float]]:
        """四个角点（西北、东北、西南、东南）。"""
        return [(self.nw_x, self.nw_y), (self.se_x, self.nw_y),
                (self.nw_x, self.se_y), (self.se_x, self.se_y)]

    def max_corner_distance(self, center_x: float, center_y: float) -> float:
        """四个角点里离站点中心最远的那个的距离。"""
        return max(math.hypot(x - float(center_x), y - float(center_y))
                   for x, y in self.corners())

    def sanity_issues(self, center_x: float, center_y: float, radius: float) -> list[mw.ImportIssue]:
        """站点合理性闸门：绘图框必须落在站点计算域里，否则判为投影/坐标系/中心填错。

        主规则（Radius > 0）：四个角点全部落在 `Sites.Radius` 以内。
        这不是本脚本自造的启发式，而是 MUP 自己的几何不变式 —— GUI 把 R 标成
        「WT 内圆半径 (R)」（WT_Launcher 属性行）。`wt_spatial_domain_calc`
        早期按 R = (√2/2)·L（正方形外接圆）推导；2026-12-03 起默认再留
        `MIN_CORNER_MARGIN_M`（200 m）余量，所以 R 通常略大于外接圆——判据本身
        不变：「四角都在 R 内」即合法，余量越大越稳。
        2026-11-17 对生产库实测：DEMO 最远角 7637.8 m / R 8000 ✅，
        test 最远角 21685.5 m / R 22185.5 ✅，202608_Test 21235.8 m / R 19237 ❌
        （超 1998.8 m —— 该站 Sites 中心取自 DEM 包围盒中心，与绘图框中心差 2180 m，
        旧闸门 radius×3=57.7 km 完全放行）。

        兜底规则（Radius 缺失/非正）：退回粗粒度中心偏移闸门，
        至少让带号/投影填错（几十~几百 km）仍然失败。
        """
        issues: list[mw.ImportIssue] = []
        cx = (self.nw_x + self.se_x) / 2.0
        cy = (self.nw_y + self.se_y) / 2.0
        try:
            r = float(radius)
        except (TypeError, ValueError):
            r = 0.0
        if not math.isfinite(r) or r <= 0:
            offset = math.hypot(cx - float(center_x), cy - float(center_y))
            limit = max(abs(r) * 3.0, 5000.0) if math.isfinite(r) else 5000.0
            if offset > limit:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    "绘图框中心 (%.1f, %.1f) 距站点中心 (%s, %s) = %.1f m，超过 %.1f m 上限；"
                    "多半是坐标系/带号填错（坐标必须与 Sites.Projection 同投影）" % (
                        cx, cy, center_x, center_y, offset, limit),
                    {"grid_center": [cx, cy], "offset_m": offset, "limit_m": limit,
                     "radius": r}))
            return issues

        far = self.max_corner_distance(center_x, center_y)
        if far > r + CORNER_RADIUS_EPSILON_M:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "绘图框超出站点计算域：最远角点距站点中心 %.1f m，而 Sites.Radius=%.1f m"
                "（R 是站点内圆半径，默认推导=绘图正方形外接圆+200 m 余量；"
                "四角都必须在圆内，MUP 的判据没有容差），"
                "超出 %.1f m。两种成因：绘图框中心 (%.1f, %.1f) 与站点中心 (%s, %s) "
                "不在同一点（跨度按步长取整时必须围绕中心对称收缩），或该站 Radius 是旧值；"
                "请重新生成工作簿/对齐两者后重试" % (
                    far, r, far - r, cx, cy, center_x, center_y),
                {"max_corner_m": far, "radius_m": r, "over_m": far - r,
                 "grid_center": [cx, cy], "site_center": [float(center_x), float(center_y)],
                 "corners": [list(p) for p in self.corners()]}))
        return issues


@dataclass
class MappingPlan:
    spec: MappingSpec
    element_id: str
    site_id: str
    case_id: str
    configuration_id: str
    label: str
    nb_step_x: int
    nb_step_y: int
    origin_x: float
    origin_y: float
    link_configuration: bool
    # "insert" = 新建一行；"update" = --on-existing skip 沿用同名行并按工作簿修正几何。
    mode: str = "insert"
    # update 模式：沿用行的原 Quad_* 值（回滚用）；insert_link 表示本次补挂配置连接行。
    old_values: dict = field(default_factory=dict)
    # adopt 模式：同名查重没命中、但站内已有坐标/高度完全相同的行（不同 Label）。
    # 沿用同一行；工作簿显式给了不同 Label 才改写（配置按 Label 找元素），留空保留原名。
    # 改名前的原文进旧值，回滚脚本还原。
    old_label: Optional[str] = None
    old_label_null: bool = False
    insert_link: bool = False
    notes: list[str] = field(default_factory=list)
    sql: str = ""
    rollback_sql: str = ""

    def to_dict(self) -> dict:
        return {
            "element_id": self.element_id,
            "label": self.label,
            "mode": self.mode,
            "site_id": self.site_id,
            "case_id": self.case_id,
            "configuration_id": self.configuration_id,
            "link_configuration": self.link_configuration,
            "height": self.spec.height,
            "step": self.spec.step,
            "nb_step_x": self.nb_step_x,
            "nb_step_y": self.nb_step_y,
            "origin": [self.origin_x, self.origin_y],
            "north_west": [self.spec.nw_x, self.spec.nw_y],
            "south_east": [self.spec.se_x, self.spec.se_y],
            "hz_coord_type": self.spec.hz_coord_type,
            "notes": self.notes,
        }


def _resolve_site(db: str, key: str,
                  query_rows: Optional[Callable] = None
                  ) -> tuple[Optional[dict], mw.ImportResult]:
    lit = mw._sql_literal
    # 站点名是用户可输中文文本 → Name 分支走 _sql_text；Id 分支只对 ASCII 选择器
    # 保留（GUID/ASCII 形状零变化；非 ASCII 的 N'...' 会被 GBK stdin 通道改写甚至
    # 吞引号炸批次，见 mw._sql_name_or_id）。``query_rows`` 是编排层只读预检的注入
    # 通道（复用调用方已验证的 reader），缺省仍是 sqlcmd 通道。
    rows = (query_rows or mw._query_rows)(
        db,
        "SELECT Id, Name, CenterX, CenterY, ISNULL(Radius,0), LEN(ISNULL(Projection,'')) "
        "FROM dbo.Sites WHERE " + mw._sql_name_or_id("Name", "Id", key) + ";")
    if not rows:
        return None, mw.ImportResult(False, mw.ImportCode.DB_GUARD, "站点不存在: " + str(key))
    r = rows[0]
    return ({"id": r[0], "name": r[1], "center_x": float(r[2]), "center_y": float(r[3]),
             "radius": float(r[4]), "projection_len": int(r[5])},
            mw.ImportResult(True, mw.ImportCode.OK, "站点已定位"))


def _next_label(db: str, site_id: str, wanted: str) -> str:
    if wanted:
        return wanted
    rows = mw._query_rows(
        db,
        "SELECT Label FROM dbo.Elements WHERE Discriminator=" + mw._sql_literal(DISC_MAPPING)
        + " AND Parent_Id=" + mw._sql_literal(site_id) + ";")
    used = {r[0] for r in rows if r}
    index = 1
    while "Mapping(%d)" % index in used:
        index += 1
    return "Mapping(%d)" % index


# 同名绘图回读：Id + 全部 Quad_* + 配置连接行数（回滚旧值 / 是否需要补挂连接）。
_EXISTING_QUAD_COLUMNS = (
    "Id, State, Quad_HZCoordType, Quad_Origin_X, Quad_Origin_Y, Quad_Origin_Z,"
    " Quad_Edge1_X, Quad_Edge1_Y, Quad_Edge1_Z, Quad_Edge1_NbStep, Quad_Edge1_StepLength,"
    " Quad_Edge2_X, Quad_Edge2_Y, Quad_Edge2_Z, Quad_Edge2_NbStep, Quad_Edge2_StepLength")


def _load_existing_quad(db: str, element_id: str,
                        query_rows: Optional[Callable] = None) -> tuple:
    """按 Id 读回同名绘图的实际几何（Label 判等在查重查询里已用 _sql_text 完成）。

    ``query_rows`` 是编排层只读预检的注入通道；缺省仍是 sqlcmd 通道。
    """
    lit = mw._sql_literal
    rows = (query_rows or mw._query_rows)(
        db,
        "SELECT " + _EXISTING_QUAD_COLUMNS
        + ", (SELECT COUNT(*) FROM dbo.Configuration_Element WHERE ElementId="
        + lit(element_id) + ") FROM dbo.Elements WHERE Id=" + lit(element_id) + ";")
    if not rows:
        return None, mw.ImportResult(
            False, mw.ImportCode.DB_GUARD,
            "同名绘图元素在查重与读取之间消失了（可能被并发删除），请重跑")
    row = rows[0]
    if len(row) < 17:
        return None, mw.ImportResult(
            False, mw.ImportCode.DB_GUARD,
            "同名绘图回读列数不足：期望 17，实得 %d（%r）" % (len(row), row))
    return row, None


def _same_quad(row: list, spec: MappingSpec, nb_x: float, nb_y: float) -> bool:
    """库内 Quad_* 是否与本次工作簿完全一致（只有一致才允许真正「跳过不写」）。"""
    def close(value: object, expected: float) -> bool:
        return abs(float(value) - float(expected)) < 1e-6
    try:
        return (int(row[2]) == int(spec.hz_coord_type)
                and close(row[3], spec.nw_x) and close(row[4], spec.se_y)
                and close(row[5], float(spec.height))
                and close(row[6], 1.0) and close(row[7], 0.0) and close(row[8], 0.0)
                and int(row[9]) == int(round(nb_x)) and close(row[10], float(spec.step))
                and close(row[11], 0.0) and close(row[12], 1.0) and close(row[13], 0.0)
                and int(row[14]) == int(round(nb_y)) and close(row[15], float(spec.step)))
    except (TypeError, ValueError, IndexError):
        return False


# 站内全部绘图行：与 _EXISTING_QUAD_COLUMNS 同形（Id,State,Quad_*）+ Label 走 hex 通道。
_SITE_QUADS_SQL = (
    "SELECT " + _EXISTING_QUAD_COLUMNS + ", "
    "CASE WHEN Label IS NULL THEN 'NULL' "
    "ELSE CONVERT(varchar(max), CONVERT(varbinary(max), Label), 2) END "
    "FROM dbo.Elements WHERE Parent_Id={s} AND Discriminator={d} ORDER BY Id;")


def same_location_drawings(db: str, site_id: str, spec: MappingSpec,
                           query_rows=None) -> list[dict]:
    """站内与 spec **坐标与高度完全相同**的绘图行（不管 Label 叫什么）。

    2026-12-02 内网：旧查重只按 Label 相等，于是 GUI/早期命名的 ``Mapping1`` 与
    工作簿的 ``Mapping(1)`` 被当成两张图，重跑又建出一个重叠网格；MUP 判「两个
    坐标相同的绘图必须有不同的绘图高度」，引擎按元素 Id 找 CFD 结果时也只命中
    其中一张（另一张的 Surf 不存在 → source=null）。

    本函数是「同一张图」的唯一判据 owner：`_same_quad`（HZ 类型、原点、两条边、
    步数、步长、高度全部相等）。返回 ``[{id,label,label_is_null}]``；读失败照常
    抛出，由调用方按 fail-closed 处理。
    """
    q = query_rows or mw._query_rows
    rows = q(db, _SITE_QUADS_SQL.format(s=mw._sql_literal(site_id),
                                        d=mw._sql_literal(DISC_MAPPING)))
    nb_x, nb_y = spec.nb_steps()
    found: list[dict] = []
    for row in rows or []:
        if len(row) < 17 or not _same_quad(row, spec, nb_x, nb_y):
            continue
        token = str(row[16] or "").strip()
        is_null = token.upper() == "NULL"
        try:
            label = "" if is_null else el._decode_utf16_hex(token)
        except ValueError:
            label = ""
        found.append({"id": str(row[0]), "label": label, "label_is_null": is_null})
    return found


def _quad_snapshot(row: list) -> dict:
    """回滚用的旧 Quad_* 值（形状不符由调用方转成 db_guard）。"""
    names = ("state", "hz_coord_type", "origin_x", "origin_y", "origin_z",
             "edge1_x", "edge1_y", "edge1_z", "edge1_nbstep", "edge1_step",
             "edge2_x", "edge2_y", "edge2_z", "edge2_nbstep", "edge2_step")
    out: dict = {}
    for index, name in enumerate(names, start=1):
        value = row[index]
        if name in ("state", "hz_coord_type", "edge1_nbstep", "edge2_nbstep"):
            out[name] = int(value)
        else:
            out[name] = float(value)
    return out


def build_plan(spec: MappingSpec, db: str, link_configuration: bool = True,
               on_existing: str = "fail") -> mw.ImportResult:
    issues = spec.validate()
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)
    try:
        site, res = _resolve_site(db, spec.site)
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "无法读取目标库: " + str(exc))
    if not site:
        return res
    if site["projection_len"] == 0:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               "站点无投影（Sites.Projection 为空），绘图坐标无意义；"
                               "先用 mup_site_import.py 建投影")
    issues = spec.sanity_issues(site["center_x"], site["center_y"], site["radius"])
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "绘图坐标未通过站点合理性闸门", issues=issues)

    try:
        case_rows = mw._query_rows(
            db, "SELECT Id FROM dbo.Cases WHERE Parent_Id=" + mw._sql_literal(site["id"])
                + " ORDER BY Name;")
        ref_rows = mw._query_rows(
            db, "SELECT COUNT(*) FROM dbo.Elements WHERE Parent_Id=" + mw._sql_literal(site["id"])
                + " AND Discriminator IN ('MTDElementMast','MTDElementWindTurbine')"
                + " AND Point_HZ BETWEEN " + repr(ELEMENT_HEIGHT_MIN) + " AND "
                + repr(ELEMENT_HEIGHT_MAX) + ";")
        dup = mw._query_rows(
            db, "SELECT Id FROM dbo.Elements WHERE Parent_Id=" + mw._sql_literal(site["id"])
                + " AND Discriminator=" + mw._sql_literal(DISC_MAPPING)
                + " AND Label=" + mw._sql_text(spec.label) + ";") if spec.label else []
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "读取站点从属数据失败: " + str(exc))

    notes: list[str] = []
    if not case_rows:
        # P4：「缺前置条件」不是「库守卫失败」，上层编排要看到的是补 Case，而不是换库名。
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "站点下没有 Case，无法挂载配置：先用站点/案例写入接口补一个 Case 再来",
            issues=[mw.ImportIssue(mw.ImportCode.PRECONDITION,
                                   "站点 %s (Id=%s) 下没有 Case 行" % (site["name"], site["id"]),
                                   {"site_id": site["id"], "missing": "dbo.Cases"})])
    if spec.require_reference_element and int((ref_rows[0] or ["0"])[0] or 0) == 0:
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "站点没有高度落在 0-9000 m 的测风塔/风机元素，GUI 同样拒绝新增绘图；"
            "先写元素（mup_turbine_import.py 等）再来")
    # G-1：非整数跨度已在 spec.validate() 计划期硬拒，这里拿到的必然是整倍数。
    nb_x, nb_y = spec.nb_steps()

    # 2026-12-02（内网重叠网格）：同名查重不够——GUI/早期命名的 Mapping1 与工作簿的
    # Mapping(1) 是同一张图，却会被当成「不存在」而再建一行。这里按几何+高度判「同图」。
    try:
        same_rows = same_location_drawings(db, site["id"], spec)
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               "读取站内绘图几何失败: " + str(exc))
    if len(same_rows) > 1:
        listing = "、".join("「{}」({})".format(row["label"] or "(未命名)", row["id"])
                           for row in same_rows)
        return mw.ImportResult(
            False, mw.ImportCode.CONFLICT,
            "站内已有 {} 张坐标与高度完全相同的绘图：{}。MUP 判它们重叠冲突"
            "（坐标相同的绘图必须有不同的绘图高度），引擎按元素 Id 找 CFD 结果时也只"
            "命中其中一张（另一张的 Surf 不存在 → source=null）。先删掉多余的，只留"
            "CFD 结果里那张（见 send-mapping 预检的 surf_element_ids），再重跑".format(
                len(same_rows), listing))

    existing_row = None
    if dup:
        if on_existing != "skip":
            return mw.ImportResult(False, mw.ImportCode.CONFLICT,
                                   "同名绘图元素已存在: " + spec.label + "（留空 Label 可自动编号）")
        # skip 不能只看名字：旧实现直接 SKIPPED，于是库里上一次写坏的几何被原样沿用，
        # 重跑多少次高程作业都一样失败（内网 2026-11-27）。先读回实际 Quad_* 再决定：
        # 与工作簿完全一致 → 真跳过；不一致 → 沿用同一行、按工作簿修正（旧值进回滚脚本）。
        if len(dup) > 1:
            return mw.ImportResult(
                False, mw.ImportCode.DB_GUARD,
                "同名绘图行不唯一（{} 行），无法确定沿用哪一条: {}".format(len(dup), spec.label))
        existing_row, err = _load_existing_quad(db, str(dup[0][0]))
        if err:
            return err
        other_same = next((row for row in same_rows
                           if row["id"] != str(existing_row[0])), None)
        if other_same is not None:
            return mw.ImportResult(
                False, mw.ImportCode.CONFLICT,
                "同名绘图「{}」的几何与工作簿不同，而站内另有坐标/高度完全相同的绘图"
                "「{}」({})：沿用同名行并改写几何会造出两张重叠网格。先处理这两张图"
                "（保留要用的一张）再重跑".format(
                    spec.label, other_same["label"] or "(未命名)", other_same["id"]))
        if _same_quad(existing_row, spec, nb_x, nb_y):
            return mw.ImportResult(
                True, mw.ImportCode.SKIPPED,
                "同名绘图元素已存在且几何/高度与工作簿一致，按 --on-existing skip 沿用: "
                + spec.label,
                data={"skipped": True, "label": spec.label})
        notes.append("同名绘图几何/高度与工作簿不同：沿用该 Elements 行并按工作簿更新参数"
                     "（不新建；旧值写入 rollback.sql）")
    # 2026-11-16：配置不存在**不再静默降级**成「只写 Elements 行」。挂不上配置的绘图在
    # GUI 里就是「没有配置的元素」，比一次失败的调用更难发现；而且同一件事在
    # mup_element_import._resolve_config 那边是 fail-closed 的，两条路径口径必须一致。
    # 只有显式 --no-link（link_configuration=False）才允许不写连接行。
    configuration_id = ""
    if link_configuration:
        # 连接行挂在计划使用的这个 Case 的配置上（不是「站点任意 Case 里的同名配置」）。
        configuration_id, conf_err = el._require_config(db, case_rows[0][0], spec.config_name)
        if conf_err:
            return mw.ImportResult(
                False, conf_err.code,
                conf_err.message + "；如确实只写元素行、不挂配置，请显式加 --no-link",
                issues=conf_err.issues)

    if existing_row is not None:
        try:
            old = _quad_snapshot(existing_row)
            link_count = int(existing_row[16] or 0)
        except (TypeError, ValueError, IndexError) as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   "同名绘图回读值无法解析: %s" % exc)
        plan = MappingPlan(
            spec=spec, element_id=str(existing_row[0]), site_id=site["id"],
            case_id=case_rows[0][0], configuration_id=configuration_id,
            label=spec.label, nb_step_x=int(round(nb_x)), nb_step_y=int(round(nb_y)),
            origin_x=spec.nw_x, origin_y=spec.se_y,
            link_configuration=bool(link_configuration), mode="update",
            old_values=old, insert_link=bool(link_configuration and link_count == 0),
            notes=notes)
        plan.sql = _update_sql(plan)
        plan.rollback_sql = _rollback_update_sql(plan)
        return mw.ImportResult(
            True, mw.ImportCode.OK,
            "同名绘图已沿用并按工作簿更新几何/高度（未新建）: " + spec.label,
            data={"plan": plan.to_dict(), "plan_obj": plan, "updated": True})

    if same_rows:
        # 同名没命中，但站内已有坐标/高度完全相同的行（2026-12-02 内网重叠网格）。
        adopt = same_rows[0]
        # 工作簿没给 label ⇒ 保留采用行原名（不要为了自动编号把综合/配置正在引用的
        # 那张图改名）；只有工作簿显式给了不同 label 才改名（配置按 Label 找元素）。
        wanted = spec.label or adopt["label"] or _next_label(db, site["id"], "")
        renamed = wanted != (adopt["label"] or "")
        if on_existing != "skip":
            return mw.ImportResult(
                False, mw.ImportCode.CONFLICT,
                "站内已有坐标与高度完全相同的绘图「{}」({})，只是 Label 与工作簿要建的"
                "「{}」不同；MUP 判两张重叠。改法：① 把 mapping 页 label 改成「{}」沿用"
                "（或加 --on-existing skip 让写者沿用它）；② 或改绘图高度/范围另建"
                .format(adopt["label"] or "(未命名)", adopt["id"],
                        spec.label or "(留空=自动编号)", adopt["label"] or "(保持原名)"))
        existing_row, err = _load_existing_quad(db, adopt["id"])
        if err:
            return err
        try:
            old = _quad_snapshot(existing_row)
            link_count = int(existing_row[16] or 0)
        except (TypeError, ValueError, IndexError) as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   "同图绘图回读值无法解析: %s" % exc)
        notes.append(
            "站内已有坐标/高度完全相同的绘图「{}」({})：按 --on-existing skip 沿用同一行{}"
            "（未新建；旧值/原名进回滚脚本），避免再建一张重叠网格"
            .format(adopt["label"] or "(未命名)", adopt["id"],
                    "并改名为「{}」".format(wanted) if renamed else "（保留原名）"))
        plan = MappingPlan(
            spec=spec, element_id=str(existing_row[0]), site_id=site["id"],
            case_id=case_rows[0][0], configuration_id=configuration_id,
            label=wanted, nb_step_x=int(round(nb_x)), nb_step_y=int(round(nb_y)),
            origin_x=spec.nw_x, origin_y=spec.se_y,
            link_configuration=bool(link_configuration), mode="adopt",
            old_values=old, old_label=adopt["label"],
            old_label_null=bool(adopt["label_is_null"]),
            insert_link=bool(link_configuration and link_count == 0),
            notes=notes)
        plan.sql = _update_sql(plan)
        plan.rollback_sql = _rollback_update_sql(plan)
        return mw.ImportResult(
            True, mw.ImportCode.OK,
            "站内已有同图（{}，原名「{}」）：按 --on-existing skip 沿用它{}（未新建）"
            .format(adopt["id"], adopt["label"] or "(未命名)",
                    "并改名为「{}」".format(wanted) if renamed else "并保留原名"),
            data={"plan": plan.to_dict(), "plan_obj": plan, "adopted": True})

    plan = MappingPlan(
        spec=spec, element_id=str(uuid.uuid4()), site_id=site["id"], case_id=case_rows[0][0],
        configuration_id=configuration_id,
        label=_next_label(db, site["id"], spec.label),
        nb_step_x=int(round(nb_x)), nb_step_y=int(round(nb_y)),
        origin_x=spec.nw_x, origin_y=spec.se_y, link_configuration=bool(link_configuration),
        notes=notes)
    plan.sql = _insert_sql(plan)
    plan.rollback_sql = _rollback_sql(plan)
    return mw.ImportResult(True, mw.ImportCode.OK, "绘图写入计划已生成",
                           data={"plan": plan.to_dict(), "plan_obj": plan})


def _insert_sql(plan: MappingPlan) -> str:
    lit = mw._sql_literal
    stmts = [
        "INSERT INTO dbo.Elements (Id,Label,Discriminator,Parent_Id,State,IsFromPostCFD,"
        "Quad_HZCoordType,Quad_Origin_X,Quad_Origin_Y,Quad_Origin_Z,"
        "Quad_Edge1_X,Quad_Edge1_Y,Quad_Edge1_Z,Quad_Edge1_NbStep,Quad_Edge1_StepLength,"
        "Quad_Edge2_X,Quad_Edge2_Y,Quad_Edge2_Z,Quad_Edge2_NbStep,Quad_Edge2_StepLength) VALUES ("
        # Label 是用户可输中文文本（Excel label 列），走 _sql_text；自动编号
        # Mapping(N) 是 ASCII，同形 N'...'（批次B 收口）。
        + lit(plan.element_id) + "," + mw._sql_text(plan.label) + "," + lit(DISC_MAPPING) + ","
        + lit(plan.site_id) + ",0,0,"
        + str(int(plan.spec.hz_coord_type)) + ","
        + _sql_float(plan.origin_x) + "," + _sql_float(plan.origin_y) + ","
        + _sql_float(plan.spec.height) + ","
        + "1,0,0," + str(plan.nb_step_x) + "," + _sql_float(plan.spec.step) + ","
        + "0,1,0," + str(plan.nb_step_y) + "," + _sql_float(plan.spec.step) + ");"
    ]
    if plan.link_configuration:
        stmts.append("INSERT INTO dbo.Configuration_Element (ConfigurationId,ElementId) VALUES ("
                     + lit(plan.configuration_id) + "," + lit(plan.element_id) + ");")
    return ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
            + chr(10).join(stmts) + chr(10) + "COMMIT;" + chr(10))


def _rollback_sql(plan: MappingPlan) -> str:
    lit = mw._sql_literal
    return ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
            + "DELETE FROM dbo.Configuration_Element WHERE ElementId=" + lit(plan.element_id) + ";"
            + chr(10)
            + "DELETE FROM dbo.Elements WHERE Id=" + lit(plan.element_id) + ";" + chr(10)
            + "COMMIT;" + chr(10))


def _update_sql(plan: MappingPlan) -> str:
    """沿用同名 Elements 行、按工作簿改写 Quad_*（不新建）。

    与 INSERT 写同一组列，唯一的区别是 WHERE Id=：Id/Parent_Id/Discriminator 不动，
    配置连接行只在原来一条都没有时补一条（已有连接（无论挂哪个配置）不去动）。
    ``mode="adopt"`` 额外改写 Label：同名查重没命中、但站内已有同图行时，配置按
    Label 找元素，不改名后面 config 步骤就找不到这张图（2026-12-02 内网）。
    """
    lit = mw._sql_literal
    stmts = [
        "UPDATE dbo.Elements SET State=0,"
        + ("Label=" + mw._sql_text(plan.label) + "," if plan.mode == "adopt" else "")
        + "Quad_HZCoordType=" + str(int(plan.spec.hz_coord_type)) + ","
        "Quad_Origin_X=" + _sql_float(plan.origin_x) + ","
        "Quad_Origin_Y=" + _sql_float(plan.origin_y) + ","
        "Quad_Origin_Z=" + _sql_float(plan.spec.height) + ","
        "Quad_Edge1_X=1,Quad_Edge1_Y=0,Quad_Edge1_Z=0,"
        "Quad_Edge1_NbStep=" + str(plan.nb_step_x) + ","
        "Quad_Edge1_StepLength=" + _sql_float(plan.spec.step) + ","
        "Quad_Edge2_X=0,Quad_Edge2_Y=1,Quad_Edge2_Z=0,"
        "Quad_Edge2_NbStep=" + str(plan.nb_step_y) + ","
        "Quad_Edge2_StepLength=" + _sql_float(plan.spec.step)
        + " WHERE Id=" + lit(plan.element_id) + ";"
    ]
    if plan.insert_link:
        stmts.append("INSERT INTO dbo.Configuration_Element (ConfigurationId,ElementId) VALUES ("
                     + lit(plan.configuration_id) + "," + lit(plan.element_id) + ");")
    return ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
            + chr(10).join(stmts) + chr(10) + "COMMIT;" + chr(10))


def _rollback_update_sql(plan: MappingPlan) -> str:
    """回滚：把 Quad_* 还原成读回的旧值；本次补挂的连接行只删自己那条。

    ``mode="adopt"`` 还要把 Label 还原成采用前的原文（原来是 NULL 就写回 NULL）。
    """
    lit = mw._sql_literal
    old = plan.old_values
    stmts = []
    if plan.insert_link:
        stmts.append("DELETE FROM dbo.Configuration_Element WHERE ElementId="
                     + lit(plan.element_id) + " AND ConfigurationId="
                     + lit(plan.configuration_id) + ";")
    stmts.append(
        "UPDATE dbo.Elements SET State=" + str(int(old["state"])) + ","
        + ("Label=" + ("NULL" if plan.old_label_null
                       else mw._sql_text(plan.old_label or "")) + "," if plan.mode == "adopt" else "")
        + "Quad_HZCoordType=" + str(int(old["hz_coord_type"])) + ","
        "Quad_Origin_X=" + _sql_float(old["origin_x"]) + ","
        "Quad_Origin_Y=" + _sql_float(old["origin_y"]) + ","
        "Quad_Origin_Z=" + _sql_float(old["origin_z"]) + ","
        "Quad_Edge1_X=" + _sql_float(old["edge1_x"]) + ","
        "Quad_Edge1_Y=" + _sql_float(old["edge1_y"]) + ","
        "Quad_Edge1_Z=" + _sql_float(old["edge1_z"]) + ","
        "Quad_Edge1_NbStep=" + str(int(old["edge1_nbstep"])) + ","
        "Quad_Edge1_StepLength=" + _sql_float(old["edge1_step"]) + ","
        "Quad_Edge2_X=" + _sql_float(old["edge2_x"]) + ","
        "Quad_Edge2_Y=" + _sql_float(old["edge2_y"]) + ","
        "Quad_Edge2_Z=" + _sql_float(old["edge2_z"]) + ","
        "Quad_Edge2_NbStep=" + str(int(old["edge2_nbstep"])) + ","
        "Quad_Edge2_StepLength=" + _sql_float(old["edge2_step"])
        + " WHERE Id=" + lit(plan.element_id) + ";")
    return ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;" + chr(10)
            + chr(10).join(stmts) + chr(10) + "COMMIT;" + chr(10))


def _verify(db: str, plan: MappingPlan) -> mw.ImportResult:
    lit = mw._sql_literal
    try:
        # P0-5 同族收口：用户可输文本不得以裸列形式进 `|` 分列输出通道。裸 `Label`
        # 列已删除（没有任何 check 用它，含 `|` 的 Label 反而会把读回行拆错位 →
        # 误触发自动回滚）；Label 判等只用末列库内 0/1（_sql_text_eq，site 面 _verify
        # 同口径）——读回的 Label 文本走 sqlcmd 输出通道，CP936 下可能被二次改写，
        # 不足以当证据。
        rows = mw._query_rows(
            db,
            "SELECT Discriminator, Parent_Id, State, Quad_HZCoordType,"
            "Quad_Origin_X, Quad_Origin_Y, Quad_Origin_Z,"
            "Quad_Edge1_X, Quad_Edge1_Y, Quad_Edge1_NbStep, Quad_Edge1_StepLength,"
            "Quad_Edge2_X, Quad_Edge2_Y, Quad_Edge2_NbStep, Quad_Edge2_StepLength,"
            "(SELECT COUNT(*) FROM dbo.Configuration_Element WHERE ElementId="
            + lit(plan.element_id) + "),"
            + mw._sql_text_eq("Label", plan.label)
            + " FROM dbo.Elements WHERE Id=" + lit(plan.element_id) + ";")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验失败: " + str(exc))
    if not rows:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "绘图元素行不存在")
    r = rows[0]
    # 回读形状本身也要断言：列数不足/值不可解析必须是 verify_failed（进而自动回滚），
    # 不能变成 IndexError 冒到调用方 —— 那会让库里留下没有回滚的残留行（P1-A 同族）。
    if len(r) < 17:
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后校验回读列数不足：期望 17，实得 %d（%r）" % (len(r), r))
    try:
        return _check_row(plan, r)
    except (ValueError, TypeError, IndexError) as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后校验回读无法解析: %s（row=%r）" % (exc, r))


def _check_row(plan: MappingPlan, r: list) -> mw.ImportResult:
    """逐列比对 + 角点反算。调用方保证 r 有 17 列（末列=Label 库内判等 0/1，
    裸 Label 列已删，P0-5 同族收口）；
    解析异常由 _verify 转成 verify_failed。"""
    spec = plan.spec

    def num(idx: int) -> float:
        return float(r[idx])

    def integer(idx: int) -> int:
        return int(r[idx])

    checks = {
        # Label 用库内 0/1 判等结果（第 17 列），不过 sqlcmd 文本通道。
        "label": integer(16) == 1,
        "discriminator": r[0] == DISC_MAPPING,
        "parent_is_site": r[1] == plan.site_id,
        "state": integer(2) == 0,
        "hz_coord_type": integer(3) == int(spec.hz_coord_type),
        "origin_x": abs(num(4) - plan.origin_x) < 1e-6,
        "origin_y": abs(num(5) - plan.origin_y) < 1e-6,
        "height": abs(num(6) - float(spec.height)) < 1e-6,
        "edge1_axis": abs(num(7) - 1.0) < 1e-9 and abs(num(8)) < 1e-9,
        "edge1_nbstep": integer(9) == plan.nb_step_x,
        "edge1_step": abs(num(10) - float(spec.step)) < 1e-6,
        "edge2_axis": abs(num(11)) < 1e-9 and abs(num(12) - 1.0) < 1e-9,
        "edge2_nbstep": integer(13) == plan.nb_step_y,
        "edge2_step": abs(num(14) - float(spec.step)) < 1e-6,
        # insert 路径恰好 1 条（no-link 必须 0 条）；update/adopt 沿用行可能本来就挂着
        # 别的配置，只要求「挂上了」，不去改变既有连接关系。
        "config_link": ((integer(15) >= 1) if plan.link_configuration
                        else (integer(15) == 0 or plan.mode in ("update", "adopt"))),
    }
    # 角点反算：Origin + Edge1/Edge2 必须还原用户给定的西北/东南角
    checks["corner_east_edge"] = abs(num(4) + num(10) * integer(9) - spec.se_x) < 1e-6
    checks["corner_north_edge"] = abs(num(5) + num(14) * integer(13) - spec.nw_y) < 1e-6
    if not all(checks.values()):
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                               data={"checks": checks, "row": r})
    return mw.ImportResult(True, mw.ImportCode.OK, "写后校验通过",
                           data={"checks": checks, "element_id": plan.element_id})


def apply_plan(db: str, plan: MappingPlan,
               allow_prod: bool = False) -> mw.ImportResult:
    if mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               "拒绝写生产库 " + db + "；请用副本库，或显式 --danger-write-prod")
    if not mw.is_prod_db(db) and not mw.apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "目标库不在允许列表: " + db)
    ok, out, err = mw._run_sql(db, plan.sql)
    if not ok:
        return mw.ImportResult(False, mw.ImportCode.DB_WRITE, "写库失败: " + (err or out))
    verified = _verify(db, plan)
    if verified.ok:
        return verified
    # G-2（对齐 element 的 E-P2-2）：校验失败说明已提交事务与计划漂移，自动跑 rollback.sql，
    # 并把回滚结果写进负载 —— 过去只落盘不执行，失败路径会在库里留下元素行 + 配置挂载。
    rb_ok, rb_out, rb_err = mw._run_sql(db, plan.rollback_sql)
    data = dict(verified.data or {})
    data["rollback"] = {"executed": True, "ok": bool(rb_ok),
                        "output": (rb_out or "")[-2000:], "error": rb_err}
    # 校验失败的原因必须活着出来：负载被回滚结果顶掉后，编排侧只能看到「失败」两个字。
    data["verify_message"] = verified.message
    detail = "（%s）" % verified.message if verified.message else ""
    if rb_ok:
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后校验失败%s，已自动回滚" % detail, data=data)
    return mw.ImportResult(False, mw.ImportCode.VERIFY,
                           "写后校验失败%s且自动回滚失败（需人工介入）" % detail, data=data)


def run(spec: MappingSpec, db: str, apply: bool = False, link_configuration: bool = True,
        out_dir: Optional[Path] = None,
        allow_prod: bool = False,
        on_existing: str = "fail") -> mw.ImportResult:
    if apply and mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               "拒绝写目标库 " + db + "（生产库；需显式 --danger-write-prod）")
    if apply and not mw.is_prod_db(db) and not mw.apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "拒绝写目标库: " + db)
    work = Path(out_dir or (Path(tempfile.gettempdir()) / "mup_mapping_import"))
    work.mkdir(parents=True, exist_ok=True)
    planned = build_plan(spec, db, link_configuration=link_configuration,
                         on_existing=on_existing)
    if not planned.ok:
        return planned
    if planned.code == mw.ImportCode.SKIPPED:
        return planned
    plan: MappingPlan = planned.data["plan_obj"]
    (work / "plan.json").write_text(json.dumps({"spec": spec.__dict__, "plan": plan.to_dict()},
                                               ensure_ascii=False, indent=2), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")
    if not apply:
        return mw.ImportResult(True, mw.ImportCode.OK, "dry-run 完成（未写库）",
                               data={"plan": plan.to_dict(), "out_dir": str(work),
                                     "rollback": str(work / "rollback.sql")})
    applied = apply_plan(db, plan, allow_prod=allow_prod)
    if not applied.ok:
        return mw.ImportResult(False, applied.code, applied.message,
                               data={"plan": plan.to_dict(), "out_dir": str(work),
                                     "rollback": str(work / "rollback.sql"),
                                     "verify": applied.data})
    return mw.ImportResult(True, mw.ImportCode.OK, "绘图写入并校验通过",
                           data={"plan": plan.to_dict(), "verify": applied.data,
                                 "out_dir": str(work), "rollback": str(work / "rollback.sql")})


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="数据层新增 MUP 绘图 Mapping 元素")
    p.add_argument("--site", required=True, help="站点名称或 Id")
    # 两种写法等价，对应 GUI 的两个位置：侧栏的西北角/东南角，元素属性行的 XMin/XMax/YMin/YMax。
    corner = p.add_argument_group("角点式（侧栏显示：西北角 / 东南角）")
    corner.add_argument("--nw-x", dest="nw_x", type=float, default=None, help="西北角 X")
    corner.add_argument("--nw-y", dest="nw_y", type=float, default=None, help="西北角 Y")
    corner.add_argument("--se-x", dest="se_x", type=float, default=None, help="东南角 X")
    corner.add_argument("--se-y", dest="se_y", type=float, default=None, help="东南角 Y")
    bounds = p.add_argument_group("范围式（属性行锚点 MBAMappingViewModel_PropertyLine_XMin/_XMax/_YMin/_YMax）")
    bounds.add_argument("--x-min", dest="x_min", type=float, default=None, help="XMin")
    bounds.add_argument("--x-max", dest="x_max", type=float, default=None, help="XMax")
    bounds.add_argument("--y-min", dest="y_min", type=float, default=None, help="YMin")
    bounds.add_argument("--y-max", dest="y_max", type=float, default=None, help="YMax")
    p.add_argument("--height", type=float, default=None,
                   help="绘图相对地表的高度 m（Quad_Origin_Z）**必填**：通常取轮毂高度；"
                        "没有跨项目默认值（旧默认 125 只是金样值）")
    p.add_argument("--step", type=float, default=100.0, help="步长 m（两条边同值）")
    p.add_argument("--label", default="", help="留空自动 Mapping(n)")
    p.add_argument("--hz-coord-type", type=int, default=DEFAULT_HZ_COORD_TYPE)
    p.add_argument("--config-name", default=DEFAULT_CONFIG_NAME)
    p.add_argument("--no-link", action="store_true", help="只写 Elements，不挂配置")
    p.add_argument("--allow-no-reference-element", action="store_true",
                   help="跳过「站点须有 0-9000 m 测风/风机元素」的 GUI 前置门")
    p.add_argument("--db", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--danger-write-prod", action="store_true",
                   help="允许写生产库 MUPLocalDb（需人工授权）")
    p.add_argument("--out-dir")
    p.add_argument("--on-existing", dest="on_existing", default="fail",
                   choices=("fail", "skip"),
                   help="同名绘图元素已存在时：fail=拒绝（缺省）/ skip=沿用同一行；"
                        "几何/高度与工作簿一致则整步跳过，不一致则按工作簿原地修正"
                        "（旧值进 rollback.sql）")
    p.add_argument("--json", action="store_true")
    return p


def _spec_from_args(args: argparse.Namespace) -> tuple[Optional[MappingSpec], str]:
    """角点式与范围式二选一；两者都给时按范围式（属性行是权威显示），并提示差异。"""
    common = dict(height=args.height, step=args.step, label=args.label,
                  hz_coord_type=args.hz_coord_type, config_name=args.config_name,
                  require_reference_element=not args.allow_no_reference_element)
    corners = [args.nw_x, args.nw_y, args.se_x, args.se_y]
    bounds = [args.x_min, args.x_max, args.y_min, args.y_max]
    has_corners = all(value is not None for value in corners)
    has_bounds = all(value is not None for value in bounds)
    if has_bounds:
        spec = MappingSpec.from_bounds(args.site, args.x_min, args.x_max,
                                      args.y_min, args.y_max, **common)
        if has_corners and [spec.nw_x, spec.nw_y, spec.se_x, spec.se_y] != corners:
            return spec, ("两种写法都给了且不一致，按范围式 XMin/XMax/YMin/YMax 为准: "
                          "角点式算出 (%s, %s, %s, %s)" % tuple(corners))
        return spec, ""
    if has_corners:
        return MappingSpec(site=args.site, nw_x=args.nw_x, nw_y=args.nw_y,
                           se_x=args.se_x, se_y=args.se_y, **common), ""
    return None, ("必须给全角点式 --nw-x/--nw-y/--se-x/--se-y，"
                  "或全范围式 --x-min/--x-max/--y-min/--y-max")


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    spec, warning = _spec_from_args(args)
    if spec is None:
        print("[FAIL] " + warning)
        return 2
    if warning:
        print("[WARN] " + warning)
    result = run(spec, args.db, apply=args.apply, link_configuration=not args.no_link,
                 out_dir=Path(args.out_dir) if args.out_dir else None,
                 allow_prod=args.danger_write_prod, on_existing=args.on_existing)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        for issue in result.issues:
            print("  " + issue.code + ": " + issue.message)
    return result.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
