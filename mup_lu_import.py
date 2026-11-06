# encoding: utf-8
"""LU 损失与不确定性折减写者（P0，模式 B，对标 mup_turbine_import）：

    schema 事实（H:/Program Files/Meteodyn/MeteodynUniverse + MUPLocalDb 只读侦查）
    ---------------------------------------------------------------------------
      · LU 数据确实落在 LocalDB 三张表（item6 报告「未探明落表」过悲观）：
          LUParameters  1 行/综合（或 1 行/模板；WRAAnalysisID 为字符串，无 FK）
          LUValue       N 行/参数行（GroupName/GroupPosition/ValueName/ValuePosition/
                        LossAndUncertaintyValueType/Value/IsComputed/Comment/
                        IsNameEditable/LUParameters_id）
          LUWTInfo      N 行/机型（persistedCurveValue / persistedWindSpeedBinFrequency
                        两个 .NET DataSet blob + CutIn/CutOut）
      · 默认项结构来自 MTDLUComputations.dll 的 MTDLUInitializerHelper
        （InitializeLossesGroupAndItems / InitializeUncertaintyGroupAndItems，CIL 常量
        逐项核对；全部数值 = 0，唯尾流/限功率两项 isComputed=1、取调用方百分比）。
        item6 报告写的「可用率默认 3.0/1.0」在初始化器里不成立（IL 全是 ldc.r4 0）；
        那更像某个已存模板的值，但本机 LocalDB 的 LUParameters 为 0 行，无法观测。
      · 枚举（IL 常量交叉验证）：
          MTDLULossCalculationMethod: Additive=0, Multiplicative=1（模板默认 1）
          MTDLUValueType: Percent=0, Production=1, WindSpeedDev=2,
                          AEPDevProduction=3, AEPDevPercent=4, ProductionGWh=5
      · LUWTInfo 的 bin 频率来自 WRA 结果读取器（GetWindTurbineSpeedBinFrequencies），
        离线不可复现；本写者不写 LUWTInfo，避免编造 blob（见 not_persisted）。

    红线
    ----
      · 默认 dry-run：只产出 plan.json / apply.sql / rollback.sql。
      · 写库必须 --apply，且 --db 显式；默认拒绝 MUPLocalDb（除非 --danger-write-prod）。
      · 单事务 + XACT_ABORT + rollback.sql + 写后校验（行数/数值/文本库内判等）。
      · 不启动 MUP、不触 GUI/HASP、不实跑计算；只读 schema/IL 侦查。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import mup_weather_import as mw  # _sql_text / _sql_text_eq / is_prod_db / apply_ok 公共实现

__all__ = [
    "ImportIssue",
    "ImportResult",
    "LUItem",
    "LUSpec",
    "WritePlan",
    "DEFAULT_LOSS_GROUPS",
    "DEFAULT_UNCERTAINTY_GROUPS",
    "default_items",
    "build_plan",
    "apply_plan",
    "run",
    "main",
]

SQLCMD_DEFAULT = r"C:\Program Files\Microsoft SQL Server\Client SDK\ODBC\110\Tools\Binn\SQLCMD.EXE"
PROD_DB_NAMES = {"MUPLocalDb"}

LOSS_METHOD_ADDITIVE = 0
LOSS_METHOD_MULTIPLICATIVE = 1

VALUE_TYPE_PERCENT = 0
VALUE_TYPE_PRODUCTION = 1
VALUE_TYPE_AEP_DEV_PERCENT = 4

# --- 默认项结构（MTDLUInitializerHelper CIL 顺序 + zh 资源文案）--------------
# 每项：(value_name, value_type, is_computed, computed_key)
#   computed_key = "wake" / "curtailment" -> 运行时替换为百分比；None -> 0.0
# value_name=None 表示 GUI 也传 NULL（IsNameEditable=1）。
DEFAULT_LOSS_GROUPS: list[tuple[str, list[tuple[Optional[str], int, bool, Optional[str]]]]] = [
    ("由于尾流效应导致的折减", [
        ("所有风机的尾流效应", VALUE_TYPE_PRODUCTION, True, "wake"),
        ("未来的尾流效应", VALUE_TYPE_PERCENT, False, None),
    ]),
    ("由于可用性导致的折减", [
        ("风机", VALUE_TYPE_PERCENT, False, None),
        ("配套设施", VALUE_TYPE_PERCENT, False, None),
        ("电网", VALUE_TYPE_PERCENT, False, None),
        ("其他因素", VALUE_TYPE_PERCENT, False, None),
    ]),
    ("由于风机性能导致的折减", [
        ("功率曲线", VALUE_TYPE_PERCENT, False, None),
        ("高风速迟滞现象", VALUE_TYPE_PERCENT, False, None),
        ("风流特性影响", VALUE_TYPE_PERCENT, False, None),
        ("其他因素", VALUE_TYPE_PERCENT, False, None),
    ]),
    ("电损耗", [
        ("电损耗", VALUE_TYPE_PERCENT, False, None),
        ("设备花费", VALUE_TYPE_PERCENT, False, None),
    ]),
    ("环境折减", [
        ("由于结冰导致的性能减退", VALUE_TYPE_PERCENT, False, None),
        ("非结冰导致的性能减退", VALUE_TYPE_PERCENT, False, None),
        ("由于结冰、雷电、冰雹等情况导致的停机", VALUE_TYPE_PERCENT, False, None),
        ("过高或过低的温度", VALUE_TYPE_PERCENT, False, None),
        ("场地的可入性问题以及其他不可抗力事件", VALUE_TYPE_PERCENT, False, None),
        ("风场周围林木生长与砍伐变化", VALUE_TYPE_PERCENT, False, None),
    ]),
    ("由于各种限制导致的折减", [
        ("限功率", VALUE_TYPE_PRODUCTION, True, "curtailment"),
        ("风向扇区管理", VALUE_TYPE_PERCENT, False, None),
        ("电网对功率变化率的限制", VALUE_TYPE_PERCENT, False, None),
        ("与电能买方达成的购电合同中的限制", VALUE_TYPE_PERCENT, False, None),
        ("环境噪声", VALUE_TYPE_PERCENT, False, None),
        ("叶片阴影效应", VALUE_TYPE_PERCENT, False, None),
        ("生态影响（如对鸟类、蝙蝠等生活习性影响）", VALUE_TYPE_PERCENT, False, None),
    ]),
    ("其他折减", [
        ("其他折减因素", VALUE_TYPE_PERCENT, False, None),
    ]),
]

DEFAULT_UNCERTAINTY_GROUPS: list[tuple[str, list[tuple[Optional[str], int, bool, Optional[str]]]]] = [
    ("风数据", [
        ("风流测量/风数据", VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        ("长期校正", VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        ("年际变化", VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        ("未来的气候差异", VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        ("其他与风流有关的不确定性因素", VALUE_TYPE_AEP_DEV_PERCENT, False, None),
    ]),
    ("风流模型", [
        ("垂直方向外推", VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        ("水平方向外推", VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        ("其他与风流建模相关的不确定性因素", VALUE_TYPE_AEP_DEV_PERCENT, False, None),
    ]),
    ("功率转化", [
        ("功率曲线的不确定性", VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        ("其他影响年发电量的不确定性因素", VALUE_TYPE_AEP_DEV_PERCENT, False, None),
    ]),
    ("折减", [
        (None, VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        (None, VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        (None, VALUE_TYPE_AEP_DEV_PERCENT, False, None),
    ]),
    ("其他", [
        (None, VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        (None, VALUE_TYPE_AEP_DEV_PERCENT, False, None),
        (None, VALUE_TYPE_AEP_DEV_PERCENT, False, None),
    ]),
]

# --- 错误代数 -----------------------------------------------------------------
class ImportCode:
    OK = "ok"
    INPUT = "input_invalid"
    DB_GUARD = "db_guard"
    DB_WRITE = "db_write_failed"
    VERIFY = "verify_failed"
    CONFLICT = "already_exists"


@dataclass
class ImportIssue:
    code: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        out = {"code": self.code, "message": self.message}
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass
class ImportResult:
    ok: bool
    code: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    issues: list[ImportIssue] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "code": self.code, "message": self.message,
                "data": self.data, "issues": [i.to_dict() for i in self.issues]}

    def exit_code(self) -> int:
        if self.ok:
            return 0
        return {ImportCode.INPUT: 2, ImportCode.DB_GUARD: 4, ImportCode.DB_WRITE: 4,
                ImportCode.VERIFY: 5, ImportCode.CONFLICT: 6}.get(self.code, 1)


@dataclass
class LUItem:
    group_name: Optional[str]
    group_position: int
    value_name: Optional[str]
    value_position: int
    value_type: int
    value: float
    is_computed: bool
    comment: str = ""
    is_name_editable: bool = False
    item_id: str = ""

    def to_row(self) -> dict:
        return {
            "id": self.item_id,
            "group_name": self.group_name,
            "group_position": self.group_position,
            "value_name": self.value_name,
            "value_position": self.value_position,
            "value_type": self.value_type,
            "value": self.value,
            "is_computed": 1 if self.is_computed else 0,
            "comment": self.comment,
            "is_name_editable": 1 if self.is_name_editable else 0,
        }


@dataclass
class LUSpec:
    analysis: Optional[str] = None          # 综合名或 Id（与 template_name 二选一）
    template_name: Optional[str] = None    # 非空 -> 模板行（IsTemplate=1）
    loss_method: int = LOSS_METHOD_MULTIPLICATIVE
    gross_production: float = 0.0
    production_with_wake: float = 0.0
    production_with_curtailment: float = 0.0
    production_with_wake_and_curtailment: float = 0.0
    wake_loss_percent: Optional[float] = None
    curtailment_loss_percent: Optional[float] = None
    items: Optional[list[LUItem]] = None

    def validate(self) -> list[ImportIssue]:
        issues: list[ImportIssue] = []
        if bool(self.analysis) == bool(self.template_name):
            issues.append(ImportIssue(ImportCode.INPUT,
                                      "--analysis 与 --template-name 必须二选一"))
        if int(self.loss_method) not in (LOSS_METHOD_ADDITIVE, LOSS_METHOD_MULTIPLICATIVE):
            issues.append(ImportIssue(ImportCode.INPUT, "损失计算模式只能是 0(加和)/1(乘积)"))
        if self.analysis or not self.template_name:
            if self.gross_production < 0 or self.production_with_wake < 0 \
                    or self.production_with_curtailment < 0 \
                    or self.production_with_wake_and_curtailment < 0:
                issues.append(ImportIssue(ImportCode.INPUT, "发电量不能为负"))
            if self.gross_production > 0 and self.production_with_wake > self.gross_production:
                issues.append(ImportIssue(ImportCode.INPUT, "有尾流发电量不能大于毛发电量"))
        for pct in (self.wake_loss_percent, self.curtailment_loss_percent):
            if pct is not None and not (0.0 <= float(pct) <= 100.0):
                issues.append(ImportIssue(ImportCode.INPUT, "折减百分比必须在 0~100"))
        return issues

    def computed_losses(self) -> tuple[float, float]:
        """返回 (wake%, curtailment%)；显式百分比优先，否则由产量差反算。"""
        gross = float(self.gross_production or 0.0)
        wake = self.wake_loss_percent
        if wake is None:
            wake = ((gross - float(self.production_with_wake)) / gross * 100.0) if gross > 0 else 0.0
        curtail = self.curtailment_loss_percent
        if curtail is None:
            curtail = ((gross - float(self.production_with_curtailment)) / gross * 100.0) if gross > 0 else 0.0
        return round(float(wake), 6), round(float(curtail), 6)


def default_items(wake_percent: float = 0.0, curtail_percent: float = 0.0) -> list[LUItem]:
    """GUI 首次打开 LU 页时的全套默认项（7 组折减 + 5 组不确定性）。"""
    items: list[LUItem] = []
    for group_pos, (group_name, rows) in enumerate(DEFAULT_LOSS_GROUPS):
        for value_pos, (value_name, value_type, is_computed, key) in enumerate(rows):
            value = 0.0
            if key == "wake":
                value = float(wake_percent)
            elif key == "curtailment":
                value = float(curtail_percent)
            items.append(LUItem(
                group_name=group_name, group_position=group_pos, value_name=value_name,
                value_position=value_pos, value_type=value_type, value=value,
                is_computed=is_computed, comment="",
                is_name_editable=value_name is None))
    for group_pos, (group_name, rows) in enumerate(DEFAULT_UNCERTAINTY_GROUPS):
        for value_pos, (value_name, value_type, is_computed, key) in enumerate(rows):
            items.append(LUItem(
                group_name=group_name, group_position=group_pos, value_name=value_name,
                value_position=value_pos, value_type=value_type, value=0.0,
                is_computed=is_computed, comment="",
                is_name_editable=value_name is None))
    return items


# --- SQL 工具 ----------------------------------------------------------------
def _sqlcmd() -> str:
    configured = os.environ.get("MUP_SQLCMD")
    if configured and Path(configured).is_file():
        return configured
    found = shutil.which("sqlcmd")
    if found:
        return found
    if Path(SQLCMD_DEFAULT).is_file():
        return SQLCMD_DEFAULT
    raise RuntimeError("sqlcmd not found; set MUP_SQLCMD")


def _sql_literal(value: Optional[str]) -> str:
    if value is None:
        return "NULL"
    return "N'" + str(value).replace("'", "''") + "'"


def _sql_float(value: float) -> str:
    return repr(float(value))


def _decode_console(data: bytes) -> str:
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _run_sql(db: str, sql: str, timeout: int = 120) -> tuple[bool, str, str]:
    command = [_sqlcmd(), "-S", os.environ.get("MUP_LOCALDB_SERVER", r"(localdb)\Meteodyn"),
               "-d", db, "-b", "-r1", "-h", "-1", "-W", "-s", "|", "-f", "65001"]
    try:
        proc = subprocess.run(command, input=sql.encode("utf-8"), capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, "", str(exc)
    return (proc.returncode == 0, _decode_console(proc.stdout).strip(),
            _decode_console(proc.stderr).strip())


def _query_rows(db: str, sql: str) -> list[list[str]]:
    ok, out, err = _run_sql(db, "SET NOCOUNT ON;\n" + sql)
    if not ok:
        raise RuntimeError(err or out or "sqlcmd failed")
    return [[p.strip() for p in line.split("|")] for line in out.splitlines() if line.strip()]


def _apply_allowed(db: str) -> bool:
    """白名单与 mup_weather_import.apply_ok 同口径（薄委托，避免第二套判定）。"""
    return mw.apply_ok(db)


def _is_prod(db: str) -> bool:
    return mw.is_prod_db(db)


# --- 计划与写入 --------------------------------------------------------------
@dataclass
class WritePlan:
    spec: LUSpec
    parameters_id: str
    analysis_id: Optional[str]
    items: list[LUItem]
    sql: str
    rollback_sql: str
    not_persisted: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "parameters_id": self.parameters_id,
            "analysis_id": self.analysis_id,
            "template_name": self.spec.template_name,
            "is_template": bool(self.spec.template_name),
            "loss_method": int(self.spec.loss_method),
            "gross_production": float(self.spec.gross_production),
            "production_with_wake": float(self.spec.production_with_wake),
            "production_with_curtailment": float(self.spec.production_with_curtailment),
            "production_with_wake_and_curtailment":
                float(self.spec.production_with_wake_and_curtailment),
            "item_count": len(self.items),
            "loss_item_count": sum(1 for i in self.items if i.value_type != VALUE_TYPE_AEP_DEV_PERCENT),
            "uncertainty_item_count":
                sum(1 for i in self.items if i.value_type == VALUE_TYPE_AEP_DEV_PERCENT),
            "not_persisted": dict(self.not_persisted),
        }


def _resolve_analysis(db: str, selector: str) -> tuple[Optional[str], str]:
    """按 Id 或名称解析 WRAAnalysis（名称走 _sql_text，避免 GBK 改写）。"""
    sql = ("SELECT TOP 1 Id FROM dbo.WRAAnalysis WHERE Id=%s OR Name=%s;"
           % (_sql_literal(selector), mw._sql_text(selector)))
    rows = _query_rows(db, sql)
    if rows and rows[0]:
        return rows[0][0], ""
    return None, "综合不存在（按 Id 与名称均未命中）: " + selector


def build_plan(spec: LUSpec, db: str) -> ImportResult:
    issues = spec.validate()
    if issues:
        return ImportResult(False, ImportCode.INPUT, "输入不合法", issues=issues)

    analysis_id: Optional[str] = None
    if spec.template_name:
        exists = _query_rows(
            db, "SELECT TOP 1 Id FROM dbo.LUParameters WHERE IsTemplate=1 AND TemplateName=%s;"
            % mw._sql_text(spec.template_name))
        if exists:
            return ImportResult(False, ImportCode.CONFLICT,
                                "同名 LU 模板已存在: " + spec.template_name)
    else:
        analysis_id, err = _resolve_analysis(db, str(spec.analysis))
        if not analysis_id:
            return ImportResult(False, ImportCode.DB_GUARD, err)
        exists = _query_rows(
            db, "SELECT TOP 1 Id FROM dbo.LUParameters WHERE WRAAnalysisID=%s;"
            % _sql_literal(analysis_id))
        if exists:
            return ImportResult(False, ImportCode.CONFLICT,
                                "该综合已有 LU 参数行（fail-closed，不覆盖）: " + analysis_id)

    wake_pct, curtail_pct = spec.computed_losses()
    items = spec.items if spec.items is not None else default_items(wake_pct, curtail_pct)
    if not items:
        return ImportResult(False, ImportCode.INPUT, "折减/不确定性项为空")
    params_id = str(uuid.uuid4())
    for item in items:
        item.item_id = item.item_id or str(uuid.uuid4())

    stmts: list[str] = []
    stmts.append(
        "INSERT INTO dbo.LUParameters (Id,LossCalculationMethod,WRAAnalysisID,TemplateName,"
        "IsTemplate,GrossParkProduction,ProductionWithWakeAndCurtailment,"
        "ProductionWithWake,ProductionWithCurtailment) VALUES ("
        f"{_sql_literal(params_id)},{int(spec.loss_method)},"
        f"{_sql_literal(analysis_id)},"
        f"{mw._sql_text(spec.template_name)},{1 if spec.template_name else 0},"
        f"{_sql_float(spec.gross_production)},"
        f"{_sql_float(spec.production_with_wake_and_curtailment)},"
        f"{_sql_float(spec.production_with_wake)},"
        f"{_sql_float(spec.production_with_curtailment)});")
    for item in items:
        row = item.to_row()
        stmts.append(
            "INSERT INTO dbo.LUValue (Id,GroupName,GroupPosition,ValueName,ValuePosition,"
            "LossAndUncertaintyValueType,IsComputed,Comment,IsNameEditable,LUParameters_id,"
            "Value) VALUES ("
            f"{_sql_literal(row['id'])},{mw._sql_text(row['group_name'])},"
            f"{int(row['group_position'])},{mw._sql_text(row['value_name'])},"
            f"{int(row['value_position'])},{int(row['value_type'])},"
            f"{int(row['is_computed'])},{mw._sql_text(row['comment'])},"
            f"{int(row['is_name_editable'])},{_sql_literal(params_id)},"
            f"{_sql_float(row['value'])});")

    sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
           + "\n".join(stmts) + "\nCOMMIT;\n")
    rollback = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                f"DELETE FROM dbo.LUValue WHERE LUParameters_id={_sql_literal(params_id)};\n"
                f"DELETE FROM dbo.LUWTInfo WHERE LUParameters_id={_sql_literal(params_id)};\n"
                f"DELETE FROM dbo.LUParameters WHERE Id={_sql_literal(params_id)};\n"
                "COMMIT;\n")

    plan = WritePlan(
        spec=spec, parameters_id=params_id, analysis_id=analysis_id, items=items,
        sql=sql, rollback_sql=rollback,
        not_persisted={
            "lu_wt_info": "未写：bin 频率来自 WRA 结果读取器（GetWindTurbineSpeedBinFrequencies），离线不可复现",
            "template_name": spec.template_name,
        })
    return ImportResult(True, ImportCode.OK, "写入计划已生成",
                        data={"plan": plan.to_dict(), "plan_obj": plan})


def _verify(db: str, plan: WritePlan) -> ImportResult:
    """写后校验：行数 + 产量数值 + 全部文本列库内判等（绕开 sqlcmd 读通道）。"""
    expected_items = len(plan.items)
    text_checks: list[str] = []
    for item in plan.items:
        expr = ("CASE WHEN %s=1 AND %s=1 THEN 1 ELSE 0 END"
                % (mw._sql_text_eq("GroupName", item.group_name),
                   mw._sql_text_eq("ValueName", item.value_name)))
        text_checks.append("(SELECT %s FROM dbo.LUValue WHERE Id=%s)"
                           % (expr, _sql_literal(item.item_id)))
    select = (
        "(SELECT COUNT(*) FROM dbo.LUParameters WHERE Id=%s),"
        "(SELECT COUNT(*) FROM dbo.LUValue WHERE LUParameters_id=%s),"
        "(SELECT COUNT(*) FROM dbo.LUValue WHERE LUParameters_id=%s AND "
        "IsComputed=1 AND LossAndUncertaintyValueType=%d),"
        "(SELECT COUNT(*) FROM dbo.LUValue WHERE LUParameters_id=%s AND "
        "IsNameEditable=1),"
        "(SELECT CASE WHEN GrossParkProduction=%s AND ProductionWithWake=%s AND "
        "ProductionWithCurtailment=%s AND ProductionWithWakeAndCurtailment=%s THEN 1 ELSE 0 END "
        "FROM dbo.LUParameters WHERE Id=%s)"
    ) % (_sql_literal(plan.parameters_id), _sql_literal(plan.parameters_id),
         _sql_literal(plan.parameters_id), VALUE_TYPE_PRODUCTION,
         _sql_literal(plan.parameters_id),
         _sql_float(plan.spec.gross_production), _sql_float(plan.spec.production_with_wake),
         _sql_float(plan.spec.production_with_curtailment),
         _sql_float(plan.spec.production_with_wake_and_curtailment),
         _sql_literal(plan.parameters_id))
    # 文本判等逐项并入同一行（0/1），SUM == 检查数即全对
    for expr in text_checks:
        select += ",(%s)" % expr
    try:
        rows = _query_rows(db, "SELECT " + select + ";")
        if not rows:
            return ImportResult(False, ImportCode.VERIFY, "写后校验无返回")
        got = [int(v) for v in rows[0]]
    except Exception as exc:
        return ImportResult(False, ImportCode.VERIFY, f"写后校验查询失败: {exc}")

    base_expected = [1, expected_items,
                     sum(1 for i in plan.items
                         if i.is_computed and i.value_type == VALUE_TYPE_PRODUCTION),
                     sum(1 for i in plan.items if i.value_name is None), 1]
    if got[:5] != base_expected:
        return ImportResult(False, ImportCode.VERIFY,
                            f"写后校验不一致: got={got[:5]} expected={base_expected}")
    if sum(got[5:]) != len(text_checks):
        bad = [i for i, v in enumerate(got[5:]) if v != 1]
        return ImportResult(False, ImportCode.VERIFY,
                            f"文本列库内判等失败（{len(bad)}/{len(text_checks)}）",
                            detail={"first_bad_checks": bad[:10]})
    return ImportResult(True, ImportCode.OK, "写后校验通过",
                        data={"counts": base_expected, "text_checks": len(text_checks)})


def apply_plan(db: str, plan: WritePlan, allow_prod: bool = False) -> ImportResult:
    if _is_prod(db) and not allow_prod:
        return ImportResult(False, ImportCode.DB_GUARD,
                            f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if not _apply_allowed(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    ok, out, err = _run_sql(db, plan.sql)
    if not ok:
        return ImportResult(False, ImportCode.DB_WRITE, f"写库失败: {err or out}")
    return _verify(db, plan)


# --- 编排 --------------------------------------------------------------------
def run(spec: LUSpec, db: str, apply: bool, allow_prod: bool = False,
        out_dir: Optional[Path] = None) -> ImportResult:
    if apply and _is_prod(db) and not allow_prod:
        return ImportResult(False, ImportCode.DB_GUARD,
                            f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not _apply_allowed(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")

    planned = build_plan(spec, db)
    if not planned.ok:
        return planned
    plan: WritePlan = planned.data["plan_obj"]

    work = Path(out_dir or (Path.cwd() / "lu_import_out"))
    work.mkdir(parents=True, exist_ok=True)
    (work / "plan.json").write_text(json.dumps({
        "spec": {
            "analysis": spec.analysis, "template_name": spec.template_name,
            "loss_method": spec.loss_method,
            "gross_production": spec.gross_production,
            "production_with_wake": spec.production_with_wake,
            "production_with_curtailment": spec.production_with_curtailment,
            "production_with_wake_and_curtailment": spec.production_with_wake_and_curtailment,
            "wake_loss_percent": spec.wake_loss_percent,
            "curtailment_loss_percent": spec.curtailment_loss_percent,
        },
        "plan": plan.to_dict(),
        "items": [i.to_row() for i in plan.items],
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if not apply:
        return ImportResult(True, ImportCode.OK, "dry-run 完成（未写库）",
                            data={"plan": plan.to_dict(), "out_dir": str(work)})
    applied = apply_plan(db, plan, allow_prod=allow_prod)
    if not applied.ok:
        return ImportResult(False, applied.code, applied.message,
                            data={"plan": plan.to_dict(),
                                  "rollback": str(work / "rollback.sql"),
                                  "out_dir": str(work), "verify": applied.data})
    return ImportResult(True, ImportCode.OK, "写入并校验通过",
                        data={"plan": plan.to_dict(), "verify": applied.data,
                              "out_dir": str(work)})


# --- CLI ---------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="LU 损失与不确定性折减写者（dry-run 默认）")
    p.add_argument("--analysis", help="综合对象名或 Id（与 --template-name 二选一）")
    p.add_argument("--template-name", help="写 LU 模板（IsTemplate=1，与 --analysis 二选一）")
    p.add_argument("--loss-method", type=int, choices=(0, 1), default=1,
                   help="0=加和 / 1=乘积（GUI 默认 1）")
    p.add_argument("--gross", type=float, default=0.0, help="毛发电量（MW 或 GWh，与界面一致）")
    p.add_argument("--with-wake", type=float, default=0.0, help="含尾流发电量")
    p.add_argument("--with-curtailment", type=float, default=0.0, help="含限功率发电量")
    p.add_argument("--with-wake-curtailment", type=float, default=0.0,
                   help="含尾流+限功率发电量")
    p.add_argument("--wake-loss-percent", type=float, help="显式尾流损失百分比（覆盖产量反算）")
    p.add_argument("--curtailment-loss-percent", type=float, help="显式限功率损失百分比")
    p.add_argument("--db", required=True, help="目标数据库名（默认拒绝 MUPLocalDb）")
    p.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    p.add_argument("--danger-write-prod", action="store_true", help="允许写 MUPLocalDb")
    p.add_argument("--out-dir")
    p.add_argument("--json", action="store_true")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    spec = LUSpec(
        analysis=args.analysis, template_name=args.template_name,
        loss_method=args.loss_method, gross_production=args.gross,
        production_with_wake=args.with_wake,
        production_with_curtailment=args.with_curtailment,
        production_with_wake_and_curtailment=args.with_wake_curtailment,
        wake_loss_percent=args.wake_loss_percent,
        curtailment_loss_percent=args.curtailment_loss_percent)
    result = run(spec, args.db, apply=args.apply, allow_prod=args.danger_write_prod,
                 out_dir=Path(args.out_dir) if args.out_dir else None)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        if result.data.get("plan"):
            plan = result.data["plan"]
            print("  parameters_id=" + plan.get("parameters_id", ""))
            print("  items=" + str(plan.get("item_count")) +
                  " (loss=" + str(plan.get("loss_item_count")) +
                  ", uncertainty=" + str(plan.get("uncertainty_item_count")) + ")")
        if result.data.get("verify"):
            print("  verify=" + json.dumps(result.data["verify"], ensure_ascii=False))
        for issue in result.issues:
            print("  issue: " + issue.code + " " + issue.message)
    return result.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
